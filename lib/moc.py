"""SPX MOC calculator (2026-12-01). Read-only: evidence and arithmetic for the last 30 minutes of the SPX session.

Study behind every number: Claude Projects/Strategy Review/MOC_1201 (PREREG.md, RESULTS.md, research.md).

Two sides, kept apart on purpose (one shared Bullflow key, 25 req/min per endpoint):
- COLLECTOR calls maybe_poll(client). Between 15:30 and 16:00 ET it polls SPX FIRST, every POLL_SEC, with every
  vendor we have (Bullflow GEX + spot, InsightSentry prior close, Robinhood option quotes, the public imbalance post),
  and the rest of the universe slows to UNIVERSE_INTERVAL_IN_WINDOW so the Bullflow budget still fits.
  One more poll 16:05-16:20 records the official close.
- WEB calls state(). It reads the moc_* tables and the two JSON tables in lib/ only. No vendor call in Flask.

It explains and never decides: no order code, no fire path, no alert. A poll failure never raises into the collector.
"""
from __future__ import annotations

import html as _html
import json
import logging
import re
import time
import zoneinfo
from datetime import date, datetime, timedelta
from pathlib import Path

log = logging.getLogger("moc")

ET = zoneinfo.ZoneInfo("America/New_York")
TICKER = "SPXW"                      # display ticker; config maps it to SPX (Bullflow) and CBOE:SPX (InsightSentry)
POLL_SEC = 15.0                      # SPX cadence inside the window
UNIVERSE_INTERVAL_IN_WINDOW = 4.0    # other tickers: 15/min, + SPX 4/min = 19/min on the netgex endpoint (limit 25)
WINDOW_START = (15, 30)
WINDOW_END = (16, 0)
CLOSE_FROM = (16, 5, 0)              # one "close" poll 16:05-16:20: the index is final a few minutes after 16:00
CLOSE_UNTIL = (16, 20, 0)             # (12-01: 7,404.74 at 16:01, official 7,404.20)
IMB_FROM = (15, 50, 20)              # the public post lands 15:50:30-15:51:30
IMB_UNTIL = (16, 10, 0)
IMB_RETRY_SEC = 30.0
IMB_URL = "https://t.me/s/financialjuice?q=MOC+Imbalance"
DIRECTION_LABELS = ("PASS", "LEAD")      # only these labels may show a direction arrow on the page
HERE = Path(__file__).resolve().parent

DDL = """
CREATE TABLE IF NOT EXISTS moc_ticks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,               -- ET date
    captured_at REAL NOT NULL,       -- unix seconds
    et TEXT NOT NULL,                -- HH:MM:SS ET
    phase TEXT NOT NULL,             -- window | close
    spx REAL,
    prior_close REAL,
    payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_moc_ticks_day ON moc_ticks(day, captured_at);
CREATE TABLE IF NOT EXISTS moc_imbalance (
    day TEXT PRIMARY KEY,
    captured_at REAL NOT NULL,
    sp500_musd REAL, ndx_musd REAL, dow_musd REAL, mag7_musd REAL,
    posted_at TEXT, raw TEXT, source TEXT
);
"""

_schema_done: set = set()
_last_poll = 0.0
_last_imb_try = 0.0
_close_done_day: str | None = None
_prior_close_cache: dict = {}


# ------------------------------------------------------------------ time
def _now(now: datetime | None = None) -> datetime:
    return now.astimezone(ET) if now is not None else datetime.now(ET)


def phase(now: datetime | None = None) -> str:
    """'window' 15:30-16:00 ET on weekdays, 'close' 16:05-16:20, else 'off'. No holiday calendar."""
    n = _now(now)
    if n.weekday() >= 5:
        return "off"
    t = (n.hour, n.minute, n.second)
    if (*WINDOW_START, 0) <= t < (*WINDOW_END, 0):
        return "window"
    if CLOSE_FROM <= t < CLOSE_UNTIL:
        return "close"
    return "off"


def in_window(now: datetime | None = None) -> bool:
    return phase(now) == "window"


def universe_interval(default_sec: float, now: datetime | None = None) -> float:
    """Seconds between universe tickers: slower inside the window so SPX polls fit the Bullflow limit."""
    return max(default_sec, UNIVERSE_INTERVAL_IN_WINDOW) if in_window(now) else default_sec


# ------------------------------------------------------------------ pure calculations
def load_table(name: str) -> dict:
    return json.loads((HERE / name).read_text(encoding="utf8"))


def letf_flow(move_pct: float, funds: list[dict]) -> dict:
    """Leveraged / inverse ETF rebalance into the close: assets x (L^2 - L) x index move (Cheng & Madhavan 2009).
    Same sign as the day's move for long AND inverse funds. Dollars."""
    rows = []
    for f in funds:
        mult = f["lev"] ** 2 - f["lev"]
        rows.append({"ticker": f["ticker"], "lev": f["lev"], "aum_usd_m": f["aum_usd_m"],
                     "usd": f["aum_usd_m"] * 1e6 * mult * move_pct / 100.0})
    return {"total_usd": sum(r["usd"] for r in rows),
            "per_1pct_usd": sum(f["aum_usd_m"] * 1e6 * (f["lev"] ** 2 - f["lev"]) * 0.01 for f in funds),
            "funds": rows}


def calendar_flags(d: date) -> dict:
    """Month-end / quarter-end are 'likely': the next weekday is assumed to be a session (holidays ignored)."""
    nxt = d + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    prv = d - timedelta(days=1)
    while prv.weekday() >= 5:
        prv -= timedelta(days=1)
    third_fri = d.weekday() == 4 and 15 <= d.day <= 21
    me = nxt.month != d.month
    return {"month_end": me, "quarter_end": me and d.month in (3, 6, 9, 12), "first_day_of_month": prv.month != d.month,
            "monthly_expiry": third_fri, "quad_witching": third_fri and d.month in (3, 6, 9, 12)}


def gex_summary(strikes: list, spot: float, day: str, band_pct: float = 1.0) -> dict | None:
    """Today's-expiry (0DTE) net GEX within +/- band_pct of spot. strikes: dicts or StrikeRow objects."""
    key = day.replace("-", "")
    rows = []
    for s in strikes:
        g = (lambda k: s[k]) if isinstance(s, dict) else (lambda k: getattr(s, k))
        if str(g("expiration")).replace("-", "")[:8] != key:
            continue
        k = float(g("strike"))
        if spot and abs(k - spot) / spot * 100 <= band_pct:
            rows.append((k, float(g("net_gex"))))
    if not rows:
        return None
    net = sum(v for _, v in rows)
    top = sorted(rows, key=lambda kv: -abs(kv[1]))[:5]
    return {"net": net, "sign": "positive" if net > 0 else "negative", "n": len(rows),
            "top": [{"strike": k, "net": v} for k, v in top],
            "biggest_below": max((r for r in rows if r[0] <= spot), key=lambda kv: abs(kv[1]), default=(None, 0))[0],
            "biggest_above": max((r for r in rows if r[0] > spot), key=lambda kv: abs(kv[1]), default=(None, 0))[0]}


def bucket_for(move_bps: float, stats: dict) -> dict | None:
    for b in stats.get("buckets", []):
        if b["lo"] <= move_bps < b["hi"]:
            return b
    return None


def contract_math(spot: float, strike_spx: float, right: str, bid: float, ask: float, typical_pts: float,
                  mult: float = 1.0) -> dict:
    """What an option bought at the ask needs by the close. strike_spx is in SPX points; mult = 10 for XSP premiums
    (an XSP premium of 0.27 = 2.7 SPX points). No recommendation: arithmetic only."""
    prem_pts = ask * mult
    if right == "P":
        breakeven = strike_spx - prem_pts
        need = spot - breakeven
    else:
        breakeven = strike_spx + prem_pts
        need = breakeven - spot
    return {"right": right, "strike_spx": strike_spx, "bid": bid, "ask": ask, "cost_usd": round(ask * 100, 2),
            "breakeven_spx": round(breakeven, 2), "needs_pts": round(need, 2),
            "typical_pts": round(typical_pts, 2),
            "needs_vs_typical": round(need / typical_pts, 2) if typical_pts else None,
            "spread_pct": round((ask - bid) / ask * 100, 1) if ask else None}


def parse_imbalance(text: str) -> dict | None:
    """'MOC IMBALANCE S&P 500: 2030.2 MLN NASDAQ 100: 1748.9 MLN DOW 30: 880.4 MLN MAG 7: 1580.6 MLN' -> $M numbers."""
    if "MOC" not in text.upper():
        return None
    out = {}
    for key, pat in (("sp500_musd", r"S&P\s*500"), ("ndx_musd", r"NASDAQ\s*100"), ("dow_musd", r"DOW\s*30"), ("mag7_musd", r"MAG\s*7")):
        m = re.search(pat + r"\s*:\s*([-+]?\s*\$?[\d,]+(?:\.\d+)?)\s*(MLN|BLN|B|M)?", text, flags=re.I)
        if m:
            v = float(re.sub(r"[,$\s+]", "", m.group(1)))
            if (m.group(2) or "").upper() in ("BLN", "B"):
                v *= 1000.0
            out[key] = v
    return out if "sp500_musd" in out else None


def find_imbalance(page_html: str, day: str) -> dict | None:
    """The newest MOC post dated `day` (ET day; posts are stamped UTC, 20:50 or 17:50 on half days) in the page."""
    best = None
    for blk in page_html.split("tgme_widget_message_wrap")[1:]:
        times = re.findall(r'<time[^>]*datetime="([^"]+)"', blk)
        if not times or not times[-1].startswith(day):
            continue
        text = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", blk)))
        i = text.upper().find("MOC")
        if i < 0:
            continue
        got = parse_imbalance(text[i:i + 220])
        if got:
            got.update(posted_at=times[-1], raw=text[i:i + 160].strip())
            best = got
    return best


def marks(ticks: list[dict]) -> dict:
    """Reference prices from the day's ticks: the tick nearest each clock time (within 25 s), jump, close."""
    def near(hh, mm):
        best, gap = None, 26.0
        for t in ticks:
            h, m, s = (int(x) for x in t["et"].split(":"))
            g = abs((h * 3600 + m * 60 + s) - (hh * 3600 + mm * 60))
            if t.get("spx") and g < gap:
                best, gap = t, g
        return best["spx"] if best else None
    out = {"p1530": near(15, 30), "p1550": near(15, 50), "p1552": near(15, 52)}
    cl = [t for t in ticks if t["phase"] == "close" and t.get("spx")]
    out["close"] = cl[-1]["spx"] if cl else None
    a, b = out["p1550"], out["p1552"]
    out["jump_pts"] = round(b - a, 2) if a and b else None
    out["jump_bps"] = round((b - a) / a * 1e4, 2) if a and b else None
    return out


def reads(day_move_bps: float | None, jump_bps: float | None, stats: dict, et: str) -> list[dict]:
    """Each tested rule that applies right now, with its honest label. direction: +1 up, -1 down, 0 none."""
    out = []
    for r in stats.get("rules", []):
        d, active = 0, False
        if r["kind"] == "with_day" and day_move_bps:
            d, active = (1 if day_move_bps > 0 else -1), et >= r.get("from", "15:30")
        elif r["kind"] == "against_day" and day_move_bps:
            d, active = (-1 if day_move_bps > 0 else 1), et >= r.get("from", "15:30")
        elif r["kind"] == "with_jump" and jump_bps is not None and abs(jump_bps) >= r.get("min_bps", 2.0):
            d, active = (1 if jump_bps > 0 else -1), True
        # Arrows only for rules a test supports (PASS / LEAD). EXPLORATORY = found by looking: logged, no arrow.
        out.append({**r, "direction": d if r["status"] in DIRECTION_LABELS else 0, "applies_now": active})
    return out


# ------------------------------------------------------------------ storage
def _conn():
    from . import snapshots
    return snapshots.connect()


def _ensure(c) -> None:
    key = c.execute("PRAGMA database_list").fetchone()[2]
    if key not in _schema_done:
        c.executescript(DDL)
        _schema_done.add(key)


def save_tick(day: str, et: str, ph: str, spx: float | None, prior_close: float | None, payload: dict,
              captured_at: float | None = None) -> None:
    with _conn() as c:
        _ensure(c)
        c.execute("INSERT INTO moc_ticks (day, captured_at, et, phase, spx, prior_close, payload_json) VALUES (?,?,?,?,?,?,?)",
                  (day, captured_at or time.time(), et, ph, spx, prior_close, json.dumps(payload)))


def save_imbalance(day: str, d: dict, source: str = "financialjuice") -> None:
    with _conn() as c:
        _ensure(c)
        c.execute("INSERT OR REPLACE INTO moc_imbalance (day, captured_at, sp500_musd, ndx_musd, dow_musd, mag7_musd, posted_at, raw, source)"
                  " VALUES (?,?,?,?,?,?,?,?,?)",
                  (day, time.time(), d.get("sp500_musd"), d.get("ndx_musd"), d.get("dow_musd"), d.get("mag7_musd"),
                   d.get("posted_at"), d.get("raw"), source))


def ticks_for(day: str) -> list[dict]:
    with _conn() as c:
        _ensure(c)
        rows = c.execute("SELECT et, phase, spx, prior_close, captured_at, payload_json FROM moc_ticks WHERE day=? ORDER BY captured_at",
                         (day,)).fetchall()
    return [{"et": r[0], "phase": r[1], "spx": r[2], "prior_close": r[3], "captured_at": r[4], **json.loads(r[5])} for r in rows]


def imbalance_for(day: str) -> dict | None:
    with _conn() as c:
        _ensure(c)
        r = c.execute("SELECT sp500_musd, ndx_musd, dow_musd, mag7_musd, posted_at, raw, source FROM moc_imbalance WHERE day=?",
                      (day,)).fetchone()
    return dict(zip(("sp500_musd", "ndx_musd", "dow_musd", "mag7_musd", "posted_at", "raw", "source"), r)) if r else None


def history(limit: int = 30) -> list[dict]:
    """One line per recorded day: day move at 15:50, the last 10 minutes, the jump, the imbalance. Forward log."""
    with _conn() as c:
        _ensure(c)
        days = [r[0] for r in c.execute("SELECT DISTINCT day FROM moc_ticks ORDER BY day DESC LIMIT ?", (limit,))]
    out = []
    for d in days:
        tk = ticks_for(d)
        m = marks(tk)
        pc = next((t["prior_close"] for t in tk if t.get("prior_close")), None)
        imb = imbalance_for(d)
        row = {"day": d, **m, "prior_close": pc, "imbalance_sp500_musd": imb["sp500_musd"] if imb else None}
        if pc and m["p1550"]:
            row["day_move_bps_1550"] = round((m["p1550"] - pc) / pc * 1e4, 1)
        if m["p1550"] and m["close"]:
            row["last10_pts"] = round(m["close"] - m["p1550"], 2)
            row["last10_bps"] = round((m["close"] - m["p1550"]) / m["p1550"] * 1e4, 2)
            if row.get("day_move_bps_1550"):
                row["faded_day"] = (row["last10_bps"] * row["day_move_bps_1550"]) < 0
        if m["p1552"] and m["close"] and m["jump_bps"]:
            row["after_jump_bps"] = round((m["close"] - m["p1552"]) / m["p1552"] * 1e4, 2)
            row["jump_continued"] = (row["after_jump_bps"] * m["jump_bps"]) > 0
        out.append(row)
    return out


# ------------------------------------------------------------------ collector side
def _prior_close(day: str) -> float | None:
    """SPX prior close from InsightSentry daily bars (cached for the day). Never the live bar."""
    if day in _prior_close_cache:
        return _prior_close_cache[day]
    try:
        from .config import is_symbol
        from .insightsentry import InsightSentryClient
        bars = InsightSentryClient().series(is_symbol(TICKER), bar_type="day", bar_interval=1, extended=False)
        prev = [b for b in bars if b.t.astimezone(ET).strftime("%Y-%m-%d") < day]
        if prev:
            _prior_close_cache.clear()
            _prior_close_cache[day] = float(prev[-1].c)
            return _prior_close_cache[day]
    except Exception as e:
        log.debug("moc prior close failed: %s", e)
    return None


def _option_quotes(spot: float, day: str) -> list[dict]:
    """Robinhood bid/ask for the at-the-money XSP put and call expiring today (read-only helper, already paced)."""
    out = []
    try:
        from . import rh_quotes
        k = round(spot / 10.0)                       # XSP strikes are whole points = 10 SPX points
        d = date.fromisoformat(day)
        for right in ("P", "C"):
            sym = "XSP%s%s%08d" % (d.strftime("%y%m%d"), right, int(k * 1000))
            q = rh_quotes.option_quote(sym)
            if q and q.get("ask"):
                out.append({"symbol": sym, "root": "XSP", "right": right, "strike": float(k), "strike_spx": k * 10.0,
                            "bid": q.get("bid"), "ask": q.get("ask"), "delta": q.get("delta"), "mult": 10.0})
    except Exception as e:
        log.debug("moc option quotes failed: %s", e)
    return out


def _fetch_imbalance(day: str) -> dict | None:
    import requests
    r = requests.get(IMB_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
    r.raise_for_status()
    return find_imbalance(r.text, day)


def poll(client, now: datetime | None = None, ph: str | None = None) -> dict | None:
    """One SPX poll with every vendor. Stores a tick; returns the payload. Raises nothing."""
    n = _now(now)
    day, et = n.strftime("%Y-%m-%d"), n.strftime("%H:%M:%S")
    ph = ph or phase(n)
    payload: dict = {"src": {}}
    spot = None
    try:
        snap = client.netgex(TICKER)                 # Bullflow: SPX spot + strike map
        spot = float(snap.spot_price) or None
        payload["as_of"] = snap.as_of
        payload["gex"] = gex_summary(snap.strikes, spot, day) if spot else None
        payload["src"]["bullflow"] = "ok"
    except Exception as e:
        payload["src"]["bullflow"] = "failed: %s" % str(e)[:80]
    pc = _prior_close(day)
    payload["src"]["insightsentry"] = "ok" if pc else "no prior close"
    if spot:
        payload["options"] = _option_quotes(spot, day)
        payload["src"]["robinhood"] = "ok" if payload["options"] else "no quote"
    try:
        save_tick(day, et, ph, spot, pc, payload)
    except Exception as e:
        log.warning("moc tick not saved: %s", e)
    return payload


def maybe_poll(client, now: datetime | None = None) -> bool:
    """Call often from the collector. Polls SPX when due: every POLL_SEC inside 15:30-16:00 ET, once for the close,
    and looks for the public imbalance post from 15:50:20. Returns True when an SPX poll ran. Never raises."""
    global _last_poll, _last_imb_try, _close_done_day
    try:
        n = _now(now)
        ph = phase(n)
        if ph == "off":
            return False
        day, did = n.strftime("%Y-%m-%d"), False
        t = (n.hour, n.minute, n.second)
        if IMB_FROM <= t < IMB_UNTIL and time.time() - _last_imb_try >= IMB_RETRY_SEC:
            _last_imb_try = time.time()
            try:
                if imbalance_for(day) is None:
                    got = _fetch_imbalance(day)
                    if got:
                        save_imbalance(day, got)
                        log.info("  MOC imbalance %s: S&P 500 %+.0fM (%s)", day, got["sp500_musd"], got.get("posted_at"))
            except Exception as e:
                log.debug("moc imbalance fetch failed: %s", e)
        if ph == "window" and time.time() - _last_poll >= POLL_SEC:
            _last_poll = time.time()
            p = poll(client, n, ph)
            did = True
            if p and p.get("gex"):
                log.info("  MOC SPX poll %s gex0dte=%s", n.strftime("%H:%M:%S"), p["gex"]["sign"])
        elif ph == "close" and _close_done_day != day:
            _close_done_day = day
            poll(client, n, ph)
            did = True
            log.info("  MOC close recorded for %s", day)
        return did
    except Exception as e:                       # a calculator problem must never stop the collector
        log.warning("moc.maybe_poll failed: %s", e)
        return False


# ------------------------------------------------------------------ web side (DB + static tables only)
def state(now: datetime | None = None, day: str | None = None) -> dict:
    n = _now(now)
    day = day or n.strftime("%Y-%m-%d")
    stats, letf = load_table("moc_stats.json"), load_table("moc_letf.json")
    tk = ticks_for(day)
    last = tk[-1] if tk else None
    m = marks(tk)
    pc = next((t["prior_close"] for t in reversed(tk) if t.get("prior_close")), None)
    spx = last["spx"] if last else None
    move_bps = round((spx - pc) / pc * 1e4, 1) if spx and pc else None
    move_1530 = round((m["p1530"] - pc) / pc * 1e4, 1) if m["p1530"] and pc else None
    b = bucket_for(move_1530 if move_1530 is not None else (move_bps or 0.0), stats) if (move_bps is not None) else None
    et = last["et"][:5] if last else n.strftime("%H:%M")
    typical10 = (b or {}).get("med_abs_last10_bps")
    typical_pts = round(typical10 * spx / 1e4, 1) if typical10 and spx else None
    opts = []
    for o in (last or {}).get("options") or []:
        if spx and typical_pts and o.get("ask"):
            opts.append({**o, **contract_math(spx, o["strike_spx"], o["right"], o.get("bid") or 0.0, o["ask"], typical_pts, o.get("mult", 1.0))})
    return {
        "day": day, "now_et": n.strftime("%H:%M:%S"), "phase": phase(n),
        "last_tick_et": last["et"] if last else None,
        "age_sec": round(time.time() - last["captured_at"]) if last else None,
        "spx": spx, "prior_close": pc, "day_move_bps": move_bps, "day_move_bps_1530": move_1530,
        "marks": m, "gex": (last or {}).get("gex"), "sources": (last or {}).get("src"),
        "letf": {**letf_flow((move_bps or 0.0) / 100.0, letf["funds"]), "asof": letf["asof"]} if move_bps is not None else None,
        "calendar": calendar_flags(n.date()),
        "bucket": b, "typical_last10_pts": typical_pts,
        "reads": reads(move_bps, m["jump_bps"], stats, et),
        "options": opts,
        "imbalance": imbalance_for(day),
        "stats_asof": stats.get("asof"), "stats_sample": stats.get("sample"), "stats_split": stats.get("split_note"),
        "history": history(20),
        "n_ticks": len(tk),
    }
