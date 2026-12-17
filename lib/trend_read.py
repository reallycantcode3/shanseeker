"""Level x block trend-day read (2026-12-17, PREREG_TREND_1217). WATCH ONLY: no trades, alerts or paper.

Prereg: Strategy Review/TREND_READ_1217/PREREG_TREND_1217.md (frozen).
- SPX blocks: George get_block_sniper ^SPX, 0DTE, polled every 3 min into trend_blocks.
- SPY/QQQ blocks: ShanSeeker's Bullflow flow_alerts, split by contract type.
- Level: 15-min opening range (09:30-09:44) from InsightSentry 1-min bars. No Yahoo.
- Reads at 10:00 (primary) and 10:30, graded after 16:05 against the trend-day definition.

CLI:  python -m lib.trend_read loop     (records until 16:10 ET, then exits)
      python -m lib.trend_read read     (prints the live board)
      python -m lib.trend_read grade [YYYY-MM-DD]
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import requests

from . import config as _config  # noqa: F401  (loads .env: GEORGE_URL/GEORGE_KEY)
from .snapshots import connect

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")

TICKERS = {"SPX": {"is": "CBOE:SPX", "min_flow": 1e6},
           "SPY": {"is": "AMEX:SPY", "min_flow": 5e5},
           "QQQ": {"is": "NASDAQ:QQQ", "min_flow": 5e5}}
CHECKPOINTS = ("10:00", "10:30")
OR_MINUTES = 15
FLOW_RATIO = 1.5
TREND_RANGE_X = 1.2
TREND_CLOSE_PCT = 0.20
POLL_S = 180
POLL_WINDOW_MIN = 5
GAP_MAX_S = 600
ENGINE_VER = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS trend_blocks (
  date_str TEXT, recorded_at TEXT, ticker TEXT, strike REAL, side TEXT, size INTEGER, notional REAL,
  premium REAL, spot REAL, side_read TEXT, side_lean TEXT, ask_lots INTEGER, bid_lots INTEGER, mid_lots INTEGER,
  severity TEXT, score REAL, captured_at REAL,
  PRIMARY KEY (recorded_at, ticker, strike, side, size)
);
CREATE TABLE IF NOT EXISTS trend_polls (
  ticker TEXT, polled_at REAL, n INTEGER, truncated INTEGER, ok INTEGER, error TEXT
);
CREATE TABLE IF NOT EXISTS trend_reads (
  date_str TEXT, ticker TEXT, checkpoint TEXT, computed_at REAL, spot REAL, or_hi REAL, or_lo REAL,
  prev_close REAL, level_side TEXT, call_notional REAL, put_notional REAL, n_calls INTEGER, n_puts INTEGER,
  flow_side TEXT, call TEXT, heaviest_strike REAL, coverage_ok INTEGER, detail_json TEXT,
  close REAL, day_hi REAL, day_lo REAL, adr20 REAL, trend_day TEXT, hit INTEGER, follow INTEGER,
  graded_at REAL, engine_ver INTEGER,
  PRIMARY KEY (date_str, ticker, checkpoint)
);
"""


def ensure_schema() -> None:
    with connect() as c:
        c.executescript(SCHEMA)


# ---------------------------------------------------------------- George

def george_call(tool: str, args: dict, timeout: float = 30) -> dict:
    url, key = os.environ.get("GEORGE_URL", ""), os.environ.get("GEORGE_KEY", "")
    if not (url and key):
        raise RuntimeError("GEORGE_URL/GEORGE_KEY missing in .env")
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    r = requests.post(url, json=body, timeout=timeout, headers={
        "Authorization": "Bearer " + key, "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": "2025-06-18"})
    if r.status_code != 200:
        raise RuntimeError(f"george HTTP {r.status_code}")
    text = r.content.decode("utf-8")
    payload = None
    if "data:" in text:
        for line in text.splitlines():
            if line.startswith("data:"):
                payload = json.loads(line[5:].strip())
                break
    else:
        payload = r.json()
    if not payload or "error" in payload:
        raise RuntimeError(f"george {tool}: {str((payload or {}).get('error'))[:120]}")
    return json.loads(payload["result"]["content"][0]["text"])


def block_row(e: dict, today: str) -> Optional[tuple]:
    """George event -> trend_blocks row (0DTE only)."""
    if e.get("expiration") != today or e.get("side") not in ("C", "P"):
        return None
    cl = ((e.get("nbboSide") or {}).get("cluster") or {})
    return (today, e.get("recordedAt"), "SPX", e.get("strike"), e.get("side"), e.get("size"), e.get("notional"),
            e.get("recordedPremium"), e.get("underlyingPrice"), e.get("sideRead"), e.get("sideLean"),
            cl.get("askLots"), cl.get("bidLots"), cl.get("midLots"), e.get("severity"), e.get("score"), time.time())


def poll_blocks(call: Callable = george_call, window_min: int = POLL_WINDOW_MIN) -> int:
    ensure_schema()
    today = datetime.now(ET).date().isoformat()
    try:
        d = call("get_block_sniper", {"ticker": "^SPX", "windowMinutes": window_min, "limit": 50})
    except Exception as e:
        with connect() as c:
            c.execute("INSERT INTO trend_polls VALUES ('SPX',?,0,0,0,?)", (time.time(), str(e)[:200]))
        raise
    rows = [r for r in (block_row(e, today) for e in d.get("events") or []) if r]
    with connect() as c:
        c.executemany(f"INSERT OR IGNORE INTO trend_blocks VALUES ({','.join('?' * 17)})", rows)
        c.execute("INSERT INTO trend_polls VALUES ('SPX',?,?,?,1,NULL)",
                  (time.time(), len(rows), int(bool(d.get("hasMore")))))
    return len(rows)


# ---------------------------------------------------------------- data

_BAR_CACHE: dict = {}


def _series(ticker: str, bar_type: str, ttl: float):
    """InsightSentry bars with a small cache and 3 tries on 429 (the collector shares the key). No Yahoo."""
    key = (ticker, bar_type)
    hit = _BAR_CACHE.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    from .insightsentry import InsightSentryClient
    err = None
    for i in range(3):
        try:
            bars = InsightSentryClient().series(TICKERS[ticker]["is"], bar_type=bar_type, bar_interval=1,
                                                allow_fallback=False)
            _BAR_CACHE[key] = (time.time(), bars)
            return bars
        except Exception as e:
            err = e
            if "429" not in str(e):
                break
            time.sleep(3 * (i + 1))
    if hit:                                   # serve the last good copy rather than nothing
        return hit[1]
    raise err


def _bars_1m(ticker: str):
    return _series(ticker, "minute", 55)


def _daily(ticker: str):
    return _series(ticker, "day", 3600)


def session_bars(bars, day: date) -> list:
    """Regular-session 1-min bars of `day` (bar time = minute start, 09:30..15:59)."""
    out = []
    for b in bars:
        t = b.t.astimezone(ET)
        if t.date() == day and (9, 30) <= (t.hour, t.minute) <= (15, 59):
            out.append(b)
    return out


def prev_close(bars, day: date) -> Optional[float]:
    prior = [b for b in bars if b.t.astimezone(ET).date() < day and b.t.astimezone(ET).hour < 16]
    return prior[-1].c if prior else None


def adr20(daily, day: date) -> Optional[float]:
    prior = [b for b in daily if b.t.astimezone(ET).date() < day][-20:]
    if len(prior) < 10:
        return None
    return sum(b.h - b.l for b in prior) / len(prior)


def spx_flow(day: str, before: Optional[datetime] = None) -> list[dict]:
    """Recorded SPX 0DTE blocks of `day` with print time < before."""
    ensure_schema()
    with connect() as c:
        c.row_factory = sqlite3.Row
        rows = [dict(r) for r in c.execute("SELECT * FROM trend_blocks WHERE date_str=? ORDER BY recorded_at",
                                           (day,))]
    if before:
        cut = before.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%S")
        rows = [r for r in rows if (r["recorded_at"] or "")[:19] < cut]
    return rows


def etf_flow(ticker: str, day: date, before: Optional[datetime] = None) -> list[dict]:
    """Bullflow flow_alerts for SPY/QQQ in the session, as block-like rows (side by contract type)."""
    start = datetime(day.year, day.month, day.day, 9, 30, tzinfo=ET).timestamp()
    end = (before or datetime(day.year, day.month, day.day, 16, 0, tzinfo=ET)).timestamp()
    out = []
    with connect() as c:
        for sym, is_call, strike, prem, ts in c.execute(
                "SELECT symbol, is_call, strike, alert_premium, timestamp FROM flow_alerts "
                "WHERE underlying=? AND timestamp>=? AND timestamp<?", (ticker, start, end)):
            out.append({"recorded_at": datetime.fromtimestamp(ts, ET).isoformat(), "strike": strike,
                        "side": "C" if is_call else "P", "notional": prem or 0, "size": None,
                        "side_read": "unread", "side_lean": None, "ask_lots": None, "bid_lots": None,
                        "mid_lots": None, "symbol": sym})
    return out


def poll_coverage(day: str, until: datetime) -> bool:
    """True if SPX polls had no gap > GAP_MAX_S between 09:30 and `until`."""
    d = date.fromisoformat(day)
    start = datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET).timestamp()
    end = until.timestamp()
    with connect() as c:
        ts = [t for (t,) in c.execute("SELECT polled_at FROM trend_polls WHERE ticker='SPX' AND ok=1 AND "
                                      "polled_at BETWEEN ? AND ? ORDER BY polled_at", (start - 300, end + 300))]
    if not ts:
        return False
    pts = [start] + [t for t in ts if start <= t <= end] + [end]
    return ts[0] <= start + GAP_MAX_S and all(b - a <= GAP_MAX_S for a, b in zip(pts, pts[1:]))


# ---------------------------------------------------------------- the read (pure)

def summarize_side(blocks: list[dict], side: str) -> dict:
    rows = [b for b in blocks if b.get("side") == side]
    reads = {"bought": 0, "sold": 0, "two-way": 0, "unread": 0}
    for b in rows:
        k = b.get("side_read") or "unread"
        reads[k if k in reads else "unread"] += 1
    heavy = max(rows, key=lambda b: b.get("notional") or 0) if rows else None
    lots = lambda k: sum((b.get(k) or 0) for b in rows)
    return {"n": len(rows), "notional": sum(b.get("notional") or 0 for b in rows), "reads": reads,
            "ask_lots": lots("ask_lots"), "bid_lots": lots("bid_lots"), "mid_lots": lots("mid_lots"),
            "heaviest_strike": heavy.get("strike") if heavy else None,
            "heaviest_notional": heavy.get("notional") if heavy else None,
            "heaviest_premium": heavy.get("premium") if heavy else None,
            "first_big": next((b.get("recorded_at") for b in rows if (b.get("notional") or 0) >= 1e6), None)}


def compute_read(ticker: str, bars: list, blocks: list[dict], pclose: Optional[float],
                 min_flow: float) -> dict:
    """bars = this session's 1-min bars up to the checkpoint; blocks = blocks printed before it."""
    out = {"ticker": ticker, "spot": bars[-1].c if bars else None, "prev_close": pclose,
           "or_hi": None, "or_lo": None, "level_side": "NONE", "flow_side": "NONE", "call": "NONE"}
    if len(bars) >= OR_MINUTES:
        orb = bars[:OR_MINUTES]
        out["or_hi"], out["or_lo"] = max(b.h for b in orb), min(b.l for b in orb)
        if len(bars) > OR_MINUTES:
            last = bars[-1].c
            out["level_side"] = "UP" if last > out["or_hi"] else "DOWN" if last < out["or_lo"] else "NONE"
    calls, puts = summarize_side(blocks, "C"), summarize_side(blocks, "P")
    out.update({"calls": calls, "puts": puts, "call_notional": calls["notional"], "put_notional": puts["notional"]})
    tot = calls["notional"] + puts["notional"]
    if tot >= min_flow:
        if calls["notional"] >= FLOW_RATIO * puts["notional"]:
            out["flow_side"] = "UP"
        elif puts["notional"] >= FLOW_RATIO * calls["notional"]:
            out["flow_side"] = "DOWN"
    if out["level_side"] != "NONE" and out["level_side"] == out["flow_side"]:
        out["call"] = out["level_side"]
    side = calls if out["call"] == "UP" else puts if out["call"] == "DOWN" else None
    out["heaviest_strike"] = side["heaviest_strike"] if side else None
    return out


def grade(day_bars: list, adr: Optional[float], call: str, checkpoint_price: Optional[float]) -> dict:
    if not day_bars or not adr:
        return {}
    hi, lo, close = max(b.h for b in day_bars), min(b.l for b in day_bars), day_bars[-1].c
    rng = hi - lo
    pos = (close - lo) / rng if rng else 0.5
    td = "NONE"
    if rng >= TREND_RANGE_X * adr:
        td = "UP" if pos >= 1 - TREND_CLOSE_PCT else "DOWN" if pos <= TREND_CLOSE_PCT else "NONE"
    g = {"close": close, "day_hi": hi, "day_lo": lo, "adr20": adr, "trend_day": td, "hit": None, "follow": None}
    if call in ("UP", "DOWN"):
        g["hit"] = int(td == call)
        if checkpoint_price:
            g["follow"] = int((close - checkpoint_price) * (1 if call == "UP" else -1) > 0)
    return g


# ---------------------------------------------------------------- record / grade / board

def _cp_dt(day: date, cp: str) -> datetime:
    h, m = map(int, cp.split(":"))
    return datetime(day.year, day.month, day.day, h, m, tzinfo=ET)


def _blocks(ticker: str, day: date, before: Optional[datetime]) -> list[dict]:
    return spx_flow(day.isoformat(), before) if ticker == "SPX" else etf_flow(ticker, day, before)


def record_checkpoint(ticker: str, day: date, cp: str, bars_all=None) -> dict:
    ensure_schema()
    cut = _cp_dt(day, cp)
    bars_all = bars_all if bars_all is not None else _bars_1m(ticker)
    sb = [b for b in session_bars(bars_all, day) if b.t.astimezone(ET) < cut]
    r = compute_read(ticker, sb, _blocks(ticker, day, cut), prev_close(bars_all, day), TICKERS[ticker]["min_flow"])
    cov = poll_coverage(day.isoformat(), cut) if ticker == "SPX" else True
    detail = {k: r[k] for k in ("calls", "puts")}
    with connect() as c:
        c.execute("INSERT OR IGNORE INTO trend_reads (date_str, ticker, checkpoint, computed_at, spot, or_hi, or_lo, "
                  "prev_close, level_side, call_notional, put_notional, n_calls, n_puts, flow_side, call, "
                  "heaviest_strike, coverage_ok, detail_json, engine_ver) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (day.isoformat(), ticker, cp, time.time(), r["spot"], r["or_hi"], r["or_lo"], r["prev_close"],
                   r["level_side"], r["call_notional"], r["put_notional"], r["calls"]["n"], r["puts"]["n"],
                   r["flow_side"], r["call"], r["heaviest_strike"], int(cov), json.dumps(detail), ENGINE_VER))
    return r


def grade_day(day: date) -> int:
    ensure_schema()
    n = 0
    with connect() as c:
        todo = c.execute("SELECT ticker, checkpoint, call, spot FROM trend_reads WHERE date_str=? AND graded_at IS NULL",
                         (day.isoformat(),)).fetchall()
    cache = {}
    for ticker, cp, call, spot in todo:
        if ticker not in cache:
            try:
                cache[ticker] = (session_bars(_bars_1m(ticker), day), adr20(_daily(ticker), day))
            except Exception as e:
                log.warning("[trend] grade bars %s: %s", ticker, e)
                cache[ticker] = ([], None)
        sb, adr = cache[ticker]
        if not sb or sb[-1].t.astimezone(ET).hour * 60 + sb[-1].t.astimezone(ET).minute < 15 * 60 + 55:
            continue                                   # session not complete yet
        g = grade(sb, adr, call, spot)
        if not g:
            continue
        with connect() as c:
            c.execute("UPDATE trend_reads SET close=?, day_hi=?, day_lo=?, adr20=?, trend_day=?, hit=?, follow=?, "
                      "graded_at=? WHERE date_str=? AND ticker=? AND checkpoint=?",
                      (g["close"], g["day_hi"], g["day_lo"], g["adr20"], g["trend_day"], g["hit"], g["follow"],
                       time.time(), day.isoformat(), ticker, cp))
        n += 1
    return n


_BOARD_CACHE: dict = {}


def live_board(max_age_s: float = 60) -> dict:
    """Current read per ticker (as of now) + today's recorded checkpoints + recent graded days. Cached 60 s."""
    hit = _BOARD_CACHE.get("b")
    if hit and time.time() - hit[0] < max_age_s:
        return hit[1]
    ensure_schema()
    now = datetime.now(ET)
    day = now.date()
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    live = []
    for t in TICKERS:
        try:
            ba = _bars_1m(t)
            sb = session_bars(ba, day)
            r = compute_read(t, sb, _blocks(t, day, None), prev_close(ba, day), TICKERS[t]["min_flow"])
            r["as_of"] = sb[-1].t.astimezone(ET).strftime("%H:%M") if sb else None
            live.append(r)
        except Exception as e:
            live.append({"ticker": t, "error": str(e)[:120]})
    with connect() as c:
        c.row_factory = sqlite3.Row
        reads = [dict(r) for r in c.execute("SELECT * FROM trend_reads WHERE date_str=? ORDER BY checkpoint, ticker",
                                            (day.isoformat(),))]
        hist = [dict(r) for r in c.execute(
            "SELECT * FROM trend_reads WHERE date_str<? AND checkpoint='10:00' ORDER BY date_str DESC, ticker LIMIT 30",
            (day.isoformat(),))]
        last_poll = c.execute("SELECT MAX(polled_at) FROM trend_polls WHERE ok=1").fetchone()[0]
        big = [dict(r) for r in c.execute(
            "SELECT recorded_at, strike, side, notional, side_read FROM trend_blocks WHERE date_str=? "
            "ORDER BY notional DESC LIMIT 3", (day.isoformat(),))]
    for r in reads + hist:
        try:
            r["detail"] = json.loads(r.pop("detail_json") or "{}")
        except Exception:
            r["detail"] = {}
    out = {"date": day.isoformat(), "now": now.strftime("%H:%M"), "live": live, "reads": reads, "history": hist,
           "last_poll": datetime.fromtimestamp(last_poll, ET).strftime("%H:%M:%S") if last_poll else None,
           "big_blocks": big}
    _BOARD_CACHE["b"] = (time.time(), out)
    return out


# ---------------------------------------------------------------- loop

def run_loop(should_stop: Callable[[], bool] = lambda: False, exit_after_grade: bool = False) -> None:
    """Weekdays: poll SPX blocks every 3 min 09:25-16:00, record 10:00/10:30 reads, grade after 16:05."""
    ensure_schema()
    graded = None
    while not should_stop():
        now = datetime.now(ET)
        hm = now.hour * 100 + now.minute
        if now.weekday() < 5:
            if 925 <= hm < 1600:
                try:
                    poll_blocks()
                except Exception as e:
                    log.warning("[trend] poll failed: %s", e)
            for cp in CHECKPOINTS:
                h, m = map(int, cp.split(":"))
                if (h * 100 + m) + 1 <= hm < 1600:
                    with connect() as c:
                        have = {t for (t,) in c.execute("SELECT ticker FROM trend_reads WHERE date_str=? AND checkpoint=?",
                                                        (now.date().isoformat(), cp))}
                    for t in TICKERS:
                        if t not in have:
                            try:
                                record_checkpoint(t, now.date(), cp)
                            except Exception as e:
                                log.warning("[trend] read %s %s: %s", t, cp, e)
            if hm >= 1605 and graded != now.date():
                try:
                    log.info("[trend] graded %d reads", grade_day(now.date()))
                    graded = now.date()
                except Exception as e:
                    log.warning("[trend] grade failed: %s", e)
                if exit_after_grade:
                    return
        for _ in range(POLL_S):
            if should_stop():
                return
            time.sleep(1)


def _main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "read"
    if cmd == "loop":
        run_loop(exit_after_grade=True)
    elif cmd == "grade":
        d = date.fromisoformat(sys.argv[2]) if len(sys.argv) > 2 else datetime.now(ET).date()
        print("graded", grade_day(d))
    else:
        print(json.dumps(live_board(0), indent=1, default=str)[:4000])


if __name__ == "__main__":
    _main()
