"""Nightly VEX recording + board (2026-12-16, PREREG_VEX_1215). DISPLAY / RECORD ONLY.

- vex_daily  (date_str, ticker) append-only history, one row per name per session. Never overwritten by RTH code.
- vex_runs   one row per run attempt (health line on /swing).
- vex_stats  (date_str, ticker) RV20 + ADV$ written for free by the swing scan from its own daily-bar cache.
- raw archive data/vex_raw/YYYY-MM-DD/TICKER.json.gz, compact [exp, strike, call_vex, put_vex], kept 400 days.

CLI:  python -m lib.vex_scan [--tier swing|pick] [--tickers A,B] [--dry] [--force]
"""
from __future__ import annotations

import argparse
import gzip
import json
import logging
import math
import shutil
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Optional

import requests

from . import vex_engine as ve
from .config import BULLFLOW_API_KEY, BULLFLOW_BASE
from .snapshots import connect

log = logging.getLogger(__name__)

RAW_DIR = Path(__file__).resolve().parent.parent / "data" / "vex_raw"
RAW_KEEP_DAYS = 400
CALL_SPACING_S = 1.35            # ~44 calls/min, under the 60/min/endpoint limit
MAX_429_IN_ROW = 3
MAX_ATTEMPTS_PER_DAY = 3
MAX_429_SLEEP_S = 60.0
DEADLINE_HM = (21, 30)           # nightly hard stop, ET
STATS_MAX_AGE_DAYS = 7

SCHEMA = """
CREATE TABLE IF NOT EXISTS vex_daily (
  date_str TEXT NOT NULL, ticker TEXT NOT NULL, tier TEXT, run_id INTEGER, captured_at REAL, as_of TEXT,
  spot REAL, n_rows INTEGER, n_exp INTEGER, fetch_ms INTEGER, status TEXT, error TEXT, engine_ver INTEGER,
  vol REAL, adv_usd REAL, convention TEXT,
  call_d1_6 REAL, put_d1_6 REAL, gross_d1_6 REAL, call_d7_45 REAL, put_d7_45 REAL, gross_d7_45 REAL,
  call_d46_plus REAL, put_d46_plus REAL, gross_d46_plus REAL,
  c_above REAL, c_below REAL, p_above REAL, p_below REAL,
  net_vex_0_7 REAL, posture_0_7 TEXT, dealer_flow REAL, vp REAL, sigma_frac REAL,
  node_strike REAL, node_sigma REAL, node_share REAL, node_np REAL, node_rank INTEGER,
  k_prereg REAL, k_em_dist REAL, nodes_json TEXT,
  PRIMARY KEY (date_str, ticker)
);
CREATE TABLE IF NOT EXISTS vex_runs (
  run_id INTEGER PRIMARY KEY AUTOINCREMENT, date_str TEXT, tier TEXT, started_at REAL, finished_at REAL,
  n_universe INTEGER, n_ok INTEGER, n_empty INTEGER, n_err INTEGER, n_429 INTEGER, calls INTEGER,
  secs REAL, aborted TEXT, engine_ver INTEGER
);
CREATE TABLE IF NOT EXISTS vex_stats (
  date_str TEXT NOT NULL, ticker TEXT NOT NULL, rv20 REAL, adv_usd REAL, PRIMARY KEY (date_str, ticker)
);
"""

COLS = ["date_str", "ticker", "tier", "run_id", "captured_at", "as_of", "spot", "n_rows", "n_exp", "fetch_ms",
        "status", "error", "engine_ver", "vol", "adv_usd", "convention",
        "call_d1_6", "put_d1_6", "gross_d1_6", "call_d7_45", "put_d7_45", "gross_d7_45",
        "call_d46_plus", "put_d46_plus", "gross_d46_plus", "c_above", "c_below", "p_above", "p_below",
        "net_vex_0_7", "posture_0_7", "dealer_flow", "vp", "sigma_frac",
        "node_strike", "node_sigma", "node_share", "node_np", "node_rank", "k_prereg", "k_em_dist", "nodes_json"]


class RateLimited(Exception):
    pass


def ensure_schema() -> None:
    with connect() as c:
        c.executescript(SCHEMA)


# ---------------------------------------------------------------- inputs

def stats_from_bars(bars) -> tuple[Optional[float], Optional[float]]:
    """(RV20 annualized fraction, ADV$ 20d) from daily bars with .c and .v. Frozen in PREREG addendum."""
    closes = [b.c for b in bars if b.c and b.c > 0]
    if len(closes) < 21:
        return None, None
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - 20, len(closes))]
    m = sum(rets) / len(rets)
    sd = math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1))
    last = bars[-20:]
    adv = sum((b.c or 0) * (b.v or 0) for b in last) / len(last)
    return (sd * math.sqrt(252) if sd > 0 else None), (adv if adv > 0 else None)


def save_stats_from_cache(cache, date_str: str) -> int:
    """Called from the swing scan: RV20/ADV for every ticker its cache already holds (0 extra API calls)."""
    try:
        from .insightsentry import YF_SERVED
    except Exception:
        YF_SERVED = set()
    rows = []
    for t, bars in list(getattr(cache, "_bars", {}).items()):
        if not bars or t.upper() in YF_SERVED:      # No-Yahoo rule: skip backup-feed bars
            continue
        rv, adv = stats_from_bars(bars)
        if rv or adv:
            rows.append((date_str, t.upper(), rv, adv))
    if rows:
        ensure_schema()
        with connect() as c:
            c.executemany("INSERT OR REPLACE INTO vex_stats VALUES (?,?,?,?)", rows)
    return len(rows)


def load_stats(tickers: Iterable[str], as_of: str) -> dict[str, tuple]:
    lo = (date.fromisoformat(as_of) - timedelta(days=STATS_MAX_AGE_DAYS)).isoformat()
    out = {}
    with connect() as c:
        for t, rv, adv in c.execute(
                "SELECT ticker, rv20, adv_usd FROM vex_stats WHERE date_str BETWEEN ? AND ? "
                "ORDER BY date_str", (lo, as_of)):
            out[t] = (rv, adv)          # later dates overwrite earlier
    return {t: out[t] for t in (x.upper() for x in tickers) if t in out}


def fill_missing_stats(tickers: list[str], date_str: str, limit: int = 40) -> int:
    """RV20/ADV for names with no recent vex_stats row (e.g. watchlist extras outside the swing scan).
    InsightSentry only, no Yahoo fallback, at most `limit` calls."""
    have = load_stats(tickers, date_str)
    miss = [t for t in tickers if t.upper() not in have][:limit]
    if not miss:
        return 0
    from .config import is_symbol
    from .insightsentry import InsightSentryClient
    cl = InsightSentryClient()
    rows = []
    for t in miss:
        try:
            bars = cl.series(is_symbol(t), bar_type="day", bar_interval=1, allow_fallback=False)[-60:]
        except Exception as e:
            log.info("[vex] stats bars %s: %s", t, e)
            continue
        rv, adv = stats_from_bars(bars)
        if rv or adv:
            rows.append((date_str, t.upper(), rv, adv))
    if rows:
        with connect() as c:
            c.executemany("INSERT OR REPLACE INTO vex_stats VALUES (?,?,?,?)", rows)
    return len(rows)


def fetch_netvex(ticker: str, session: Optional[requests.Session] = None, timeout: float = 30.0) -> dict:
    s = session or requests
    r = s.get(f"{BULLFLOW_BASE}/v1/data/netvex", params={"ticker": ticker},
              headers={"X-API-Key": BULLFLOW_API_KEY}, timeout=timeout)
    if r.status_code == 429:
        raise RateLimited(r.headers.get("Retry-After") or "")
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")     # never echo the URL (key-free anyway, header auth)
    return r.json()


def archive_raw(date_str: str, ticker: str, raw: dict) -> None:
    d = RAW_DIR / date_str
    d.mkdir(parents=True, exist_ok=True)
    rows = [[r.get("expiration"), r.get("strike"), r.get("call_vex"), r.get("put_vex")]
            for r in raw.get("strikes") or []]
    blob = {"ticker": ticker, "spot": raw.get("spot_price"), "as_of": raw.get("as_of"), "rows": rows}
    with gzip.open(d / f"{ticker}.json.gz", "wt", encoding="utf-8") as f:
        json.dump(blob, f, separators=(",", ":"))


def prune_raw(today: date, keep_days: int = RAW_KEEP_DAYS) -> int:
    n = 0
    if not RAW_DIR.exists():
        return 0
    for d in RAW_DIR.iterdir():
        try:
            if d.is_dir() and (today - date.fromisoformat(d.name)).days > keep_days:
                shutil.rmtree(d)
                n += 1
        except ValueError:
            continue
    return n


# ---------------------------------------------------------------- store / read

def store_row(row: dict) -> None:
    r = dict(row)
    r["nodes_json"] = json.dumps(r.pop("nodes", None) or [], separators=(",", ":"))
    vals = [r.get(k) for k in COLS]
    with connect() as c:
        c.execute(f"INSERT OR REPLACE INTO vex_daily ({','.join(COLS)}) VALUES ({','.join('?' * len(COLS))})", vals)


def _done_today(date_str: str) -> set[str]:
    with connect() as c:
        return {t for (t,) in c.execute("SELECT ticker FROM vex_daily WHERE date_str=? AND status IN ('ok','empty')",
                                        (date_str,))}


def rank_nodes(date_str: str) -> None:
    """node_rank = rank of node_np among eligible nodes that night (1 = biggest)."""
    with connect() as c:
        rows = c.execute("SELECT ticker FROM vex_daily WHERE date_str=? AND node_np IS NOT NULL "
                         "ORDER BY node_np DESC", (date_str,)).fetchall()
        c.execute("UPDATE vex_daily SET node_rank=NULL WHERE date_str=?", (date_str,))
        c.executemany("UPDATE vex_daily SET node_rank=? WHERE date_str=? AND ticker=?",
                      [(i + 1, date_str, t) for i, (t,) in enumerate(rows)])


# ---------------------------------------------------------------- scan

def scan(tickers: list[str], tier: str, should_stop: Callable[[], bool] = lambda: False,
         deadline: Optional[datetime] = None, fetch: Callable[[str], dict] = None,
         sleep: Callable[[float], None] = time.sleep, now: Optional[datetime] = None,
         force: bool = False, archive: bool = True) -> dict:
    """Fetch + store each ticker. Resumes (skips ok/empty rows of this session) unless force."""
    ensure_schema()
    fetch = fetch or fetch_netvex
    now = now or datetime.now(ve.ET)
    session = ve.session_date(None, now)
    date_str = session.isoformat()
    tickers = list(dict.fromkeys(t.upper() for t in tickers))
    done = set() if force else _done_today(date_str)
    todo = [t for t in tickers if t not in done]
    stats = load_stats(todo, date_str)
    t0 = time.time()
    with connect() as c:
        cur = c.execute("INSERT INTO vex_runs (date_str, tier, started_at, n_universe, engine_ver) VALUES (?,?,?,?,?)",
                        (date_str, tier, t0, len(tickers), ve.ENGINE_VER))
        run_id = cur.lastrowid
    st = {"ok": 0, "empty": 0, "error": 0, "n429": 0, "calls": 0, "aborted": None}
    in_row = 0
    for i, t in enumerate(todo):
        if should_stop():
            st["aborted"] = "stop"
            break
        if deadline and datetime.now(ve.ET) >= deadline:
            st["aborted"] = "deadline"
            break
        if i:
            sleep(CALL_SPACING_S)
        f0 = time.time()
        raw = None
        try:
            while True:
                try:
                    st["calls"] += 1
                    raw = fetch(t)
                    in_row = 0
                    break
                except RateLimited as e:
                    st["n429"] += 1
                    in_row += 1
                    if in_row >= MAX_429_IN_ROW:
                        break
                    try:
                        wait = float(str(e)) if str(e) else (15 if in_row == 1 else 45)
                    except ValueError:
                        wait = 15
                    sleep(min(max(wait, 1.0), MAX_429_SLEEP_S))     # retry the SAME ticker
            if raw is None:
                st["aborted"] = "429"
                break
        except Exception as e:
            st["error"] += 1
            store_row({"date_str": date_str, "ticker": t, "tier": tier, "run_id": run_id,
                       "captured_at": time.time(), "status": "error", "error": str(e)[:200],
                       "engine_ver": ve.ENGINE_VER})
            continue
        rv, adv = stats.get(t, (None, None))
        try:
            row = ve.summarize(t, raw, rv, adv, now=now)
        except Exception as e:
            st["error"] += 1
            store_row({"date_str": date_str, "ticker": t, "tier": tier, "run_id": run_id,
                       "captured_at": time.time(), "status": "error", "error": f"engine: {e}"[:200],
                       "engine_ver": ve.ENGINE_VER})
            continue
        row["date_str"] = date_str          # the session we scanned for, not the vendor clock
        row.update({"tier": tier, "run_id": run_id, "captured_at": time.time(),
                    "fetch_ms": int((time.time() - f0) * 1000), "error": None})
        store_row(row)
        if archive:
            try:
                archive_raw(date_str, t, raw)
            except Exception as e:
                log.warning("[vex] raw archive %s failed: %s", t, e)
        st[row["status"]] = st.get(row["status"], 0) + 1
    rank_nodes(date_str)
    with connect() as c:
        c.execute("UPDATE vex_runs SET finished_at=?, n_ok=?, n_empty=?, n_err=?, n_429=?, calls=?, secs=?, aborted=? "
                  "WHERE run_id=?", (None if st["aborted"] else time.time(), st["ok"], st["empty"], st["error"],
                                     st["n429"], st["calls"], round(time.time() - t0, 1), st["aborted"], run_id))
    st.update({"run_id": run_id, "date_str": date_str, "skipped": len(done & set(tickers))})
    return st


def nightly_universe() -> list[str]:
    from .swing_universe import SWING_UNIVERSE
    extra = []
    try:
        from .config import WATCHLIST           # collector day-trade watchlist
        extra = list(WATCHLIST.get("daytrade") or [])
    except Exception:
        pass
    return list(dict.fromkeys([*SWING_UNIVERSE, *extra]))


def run_nightly(should_stop: Callable[[], bool] = lambda: False, now: Optional[datetime] = None) -> Optional[dict]:
    """Collector entry point. Weekdays 16:25-21:30 ET only, max 3 attempts per session, resumes."""
    now = now or datetime.now(ve.ET)
    if now.weekday() >= 5:
        return None
    hm = now.hour * 100 + now.minute
    if not (1625 <= hm < 2130):
        return None
    ensure_schema()
    date_str = now.date().isoformat()
    with connect() as c:
        runs = c.execute("SELECT finished_at, n_err FROM vex_runs WHERE date_str=? AND tier='swing'",
                         (date_str,)).fetchall()
    if any(r[0] for r in runs) or len(runs) >= MAX_ATTEMPTS_PER_DAY:
        return None
    deadline = now.replace(hour=DEADLINE_HM[0], minute=DEADLINE_HM[1], second=0, microsecond=0)
    uni = nightly_universe()
    try:
        fill_missing_stats(uni, date_str)
    except Exception as e:
        log.warning("[vex] fill stats failed: %s", e)
    st = scan(uni, "swing", should_stop=should_stop, deadline=deadline, now=now)
    try:
        prune_raw(now.date())
    except Exception as e:
        log.warning("[vex] prune failed: %s", e)
    log.info("[vex] nightly run %s: %s", date_str, st)
    return st


# ---------------------------------------------------------------- swing hook / board

def swing_hook(picks: list[dict], cache, date_str: str, should_stop=lambda: False) -> None:
    """Pre-save hook in run_swing_scan: save RV/ADV for the whole cache, record VEX for the picks, stamp them
    with the board captured BEFORE the pick (this run's own fetch, taken at scan time). Display only."""
    save_stats_from_cache(cache, date_str)
    now = datetime.now(ve.ET)
    hm = now.hour * 100 + now.minute
    rth = now.weekday() < 5 and 930 <= hm < 1600
    tickers = [p.get("ticker") for p in picks if p.get("ticker")]
    if tickers and not rth:          # intraday rows would make the 16:25 close board skip these names
        scan(tickers, "pick", should_stop=should_stop)
    annotate(picks, before=None if not rth else now.date().isoformat())


def latest_rows(tickers: Optional[Iterable[str]] = None, max_age_days: int = 4) -> dict[str, dict]:
    ensure_schema()
    lo = (datetime.now(ve.ET).date() - timedelta(days=max_age_days)).isoformat()
    q = "SELECT * FROM vex_daily WHERE date_str >= ? AND status='ok' ORDER BY date_str"
    out = {}
    with connect() as c:
        c.row_factory = __import__("sqlite3").Row
        for r in c.execute(q, (lo,)):
            out[r["ticker"]] = dict(r)
    if tickers is not None:
        want = {t.upper() for t in tickers}
        out = {t: r for t, r in out.items() if t in want}
    return out


def annotate(picks: list[dict], rows: Optional[dict] = None, before: Optional[str] = None) -> None:
    """Stamp picks. rows given -> use them. Else latest ok row per ticker (strictly before `before` if set)."""
    if rows is None:
        rows = rows_before([p.get("ticker", "") for p in picks], before) if before else \
            latest_rows([p.get("ticker", "") for p in picks])
    for p in picks:
        p.update(ve.pick_fields(p, rows.get((p.get("ticker") or "").upper())))


def rows_before(tickers: Iterable[str], before: str, max_age_days: int = 5) -> dict[str, dict]:
    """Latest ok row per ticker with date_str < before (a board captured before the pick's session)."""
    ensure_schema()
    lo = (date.fromisoformat(before) - timedelta(days=max_age_days)).isoformat()
    want = {t.upper() for t in tickers if t}
    out = {}
    with connect() as c:
        c.row_factory = __import__("sqlite3").Row
        for r in c.execute("SELECT * FROM vex_daily WHERE date_str >= ? AND date_str < ? AND status='ok' "
                           "ORDER BY date_str", (lo, before)):
            if r["ticker"] in want:
                out[r["ticker"]] = dict(r)
    return out


def annotate_display(picks: list[dict], default_date: Optional[str]) -> None:
    """/swing render: keep the stamp saved with the pick; unstamped picks get the board from BEFORE
    their first call date (never a later board)."""
    todo = [p for p in picks if "vex_date" not in p]
    by_d: dict[str, list] = {}
    for p in todo:
        d = p.get("first_called_date") or default_date
        if d:
            by_d.setdefault(d, []).append(p)
    for d, ps in by_d.items():
        annotate(ps, before=d)


def latest_board(n: int = 25) -> dict:
    """Top VEX nodes of the latest session with a run, plus run health and node persistence."""
    ensure_schema()
    with connect() as c:
        c.row_factory = __import__("sqlite3").Row
        last = c.execute("SELECT * FROM vex_runs ORDER BY run_id DESC LIMIT 1").fetchone()
        d = c.execute("SELECT MAX(date_str) FROM vex_daily WHERE status='ok' AND tier='swing'").fetchone()[0]
        if not d:
            d = c.execute("SELECT MAX(date_str) FROM vex_daily WHERE status='ok'").fetchone()[0]
        if not d:
            return {"date": None, "rows": [], "run": dict(last) if last else None}
        rows = [dict(r) for r in c.execute(
            "SELECT ticker, spot, node_strike, node_sigma, node_share, node_np, node_rank, vp, convention, "
            "posture_0_7, gross_d7_45 FROM vex_daily WHERE date_str=? AND node_rank IS NOT NULL "
            "ORDER BY node_rank LIMIT ?", (d, n))]
        prev = c.execute("SELECT DISTINCT date_str FROM vex_daily WHERE date_str < ? AND status='ok' "
                         "ORDER BY date_str DESC LIMIT 5", (d,)).fetchall()
        hist = {}
        for (pd,) in prev:
            for t, k in c.execute("SELECT ticker, node_strike FROM vex_daily WHERE date_str=?", (pd,)):
                hist.setdefault(t, []).append(k)
        ran = {t: r for t, r in c.execute(
            "SELECT ticker, node_rank FROM vex_daily WHERE date_str=? AND node_rank IS NOT NULL",
            (prev[0][0],)).fetchall()} if prev else {}
    from .swing_universe import SWING_UNIVERSE
    uni = set(SWING_UNIVERSE)
    for r in rows:
        same = 0
        for k in hist.get(r["ticker"], []):
            if k and r["node_strike"] and abs(k / r["node_strike"] - 1) <= 0.02:
                same += 1
            else:
                break
        r["nights"] = same + 1
        r["prev_rank"] = ran.get(r["ticker"])
        r["in_universe"] = r["ticker"] in uni
    return {"date": d, "rows": rows, "run": dict(last) if last else None}


def ticker_history(ticker: str, days: int = 30) -> list[dict]:
    ensure_schema()
    lo = (datetime.now(ve.ET).date() - timedelta(days=days)).isoformat()
    with connect() as c:
        c.row_factory = __import__("sqlite3").Row
        return [dict(r) for r in c.execute(
            "SELECT date_str, spot, vp, dealer_flow, node_strike, node_sigma, node_np, k_prereg, status "
            "FROM vex_daily WHERE ticker=? AND date_str>=? ORDER BY date_str", (ticker.upper(), lo))]


def runs(n: int = 5) -> list[dict]:
    ensure_schema()
    with connect() as c:
        c.row_factory = __import__("sqlite3").Row
        return [dict(r) for r in c.execute("SELECT * FROM vex_runs ORDER BY run_id DESC LIMIT ?", (n,))]


def _main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tier", default="swing")
    ap.add_argument("--tickers", default="")
    ap.add_argument("--dry", action="store_true", help="list the universe and exit")
    ap.add_argument("--force", action="store_true", help="re-fetch tickers already done this session")
    ap.add_argument("--stats", action="store_true", help="fill vex_stats from InsightSentry daily bars first")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    tick = [t.strip().upper() for t in a.tickers.split(",") if t.strip()] or nightly_universe()
    if a.dry:
        print(len(tick), tick[:20])
        return
    if a.stats:
        from .daily_chart import DailyChartCache
        cache = DailyChartCache()
        for t in tick:
            try:
                cache.get_bars(t)
            except Exception as e:
                log.warning("bars %s: %s", t, e)
        print("stats rows:", save_stats_from_cache(cache, ve.session_date(None).isoformat()))
    print(scan(tick, a.tier, force=a.force))


if __name__ == "__main__":
    _main()
