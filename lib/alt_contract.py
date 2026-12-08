"""ALT_DTE_1207: log-only second contract for disp_retrace_1h signals (Shan, 2026-12-07).

Question: do disp_retrace_1h signals pay better on a 5-7 DTE, ~0.60 delta option than on the
lead-C contract (nearest expiry, ~0.40 delta)? Evidence before the start (shadow 12-02..12-07):
0DTE -7.3 % vs 1-2DTE +0.3 % on the same stock edge.

LOG ONLY. Nothing here opens a paper position, changes a signal, or touches PREREG_LEADS_1202
(its contracts, exits and grading are frozen to 12-16). One row per signal in alt_contract_log:
- at fire: listed expiry closest to 6 calendar days (4-10 allowed), listed strike with |delta|
  nearest 0.60 inside 0.50-0.75, Robinhood ask (entry) and bid;
- every cycle while open: Robinhood bid (mark, peak);
- when the plan resolves (alerts_log.plan_result t1 / stop / close): Robinhood bid = exit.
Read-only Robinhood GETs via lib/rh_quotes (paced, shared token). Never blocks the collector.
"""
from __future__ import annotations

import logging
import time
from datetime import date, timedelta

from .snapshots import connect

log = logging.getLogger("alt_contract")

SETUP = "disp_retrace_1h"
DTE_ORDER = (6, 5, 7, 4, 8, 9, 10)
DELTA_TARGET, DELTA_LO, DELTA_HI = 0.60, 0.50, 0.75
LOG_WINDOW_S = 15 * 60        # only pick up fires from the last 15 min (entry price must be near fire)
REFRESH_S = 45

DDL = """
CREATE TABLE IF NOT EXISTS alt_contract_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_id INTEGER NOT NULL UNIQUE,
    ticker TEXT NOT NULL,
    setup TEXT,
    direction TEXT,
    fired_at REAL,
    logged_at REAL,
    symbol TEXT,
    expiry TEXT,
    dte INTEGER,
    strike REAL,
    delta REAL,
    iv REAL,
    bid_fire REAL,
    ask_fire REAL,
    lead_c_symbol TEXT,
    lead_c_ask REAL,
    mark_bid REAL,
    mark_at REAL,
    peak_bid REAL,
    peak_at REAL,
    result TEXT,
    result_at REAL,
    bid_at_result REAL,
    status TEXT,
    note TEXT
)"""

_ready = False
_expiry_cache: dict[tuple, date | None] = {}
_last_refresh: dict[str, float] = {}


def _ensure():
    global _ready
    if _ready:
        return
    with connect() as c:
        c.execute(DDL)
    _ready = True


def _pick_expiry(ticker: str, is_call: bool) -> date | None:
    """Listed expiry closest to 6 calendar days out (4-10). Cached per ticker per day."""
    from . import rh_quotes
    key = (ticker, is_call, date.today())
    if key in _expiry_cache:
        return _expiry_cache[key]
    found = None
    for d in DTE_ORDER:
        exp = date.today() + timedelta(days=d)
        if exp.weekday() >= 5:
            continue
        page = rh_quotes._get("options/instruments/", {
            "chain_symbol": ticker.upper(), "expiration_dates": exp.isoformat(),
            "type": "call" if is_call else "put", "state": "active"})
        if page.get("results"):
            found = exp
            break
    _expiry_cache[key] = found
    return found


def _log_one(row) -> None:
    from . import rh_quotes
    ticker = row["ticker"]
    is_call = (row["direction"] or "").lower().startswith("bull")
    now = time.time()
    rec = {"alert_id": row["id"], "ticker": ticker, "setup": row["setup_type"],
           "direction": row["direction"], "fired_at": row["fired_at"], "logged_at": now,
           "lead_c_symbol": row["option_symbol_at_fire"], "lead_c_ask": row["option_premium_at_fire"],
           "status": "open", "note": None}
    try:
        exp = _pick_expiry(ticker, is_call)
        spot = row["entry_spot"] or 0
        q = rh_quotes.pick_by_delta(ticker, exp, is_call, spot, target=DELTA_TARGET,
                                    lo=DELTA_LO, hi=DELTA_HI, window_pct=12.0) if exp else None
        if q and q.get("ask"):
            sym = "O:%s%s%s%08d" % (ticker.upper(), exp.strftime("%y%m%d"), "C" if is_call else "P",
                                    int(round(q["strike"] * 1000)))
            rec.update(symbol=sym, expiry=exp.isoformat(), dte=(exp - date.today()).days,
                       strike=q["strike"], delta=q.get("delta"), iv=q.get("iv"),
                       bid_fire=q.get("bid"), ask_fire=q["ask"],
                       mark_bid=q.get("bid"), mark_at=now, peak_bid=q.get("bid"), peak_at=now)
        else:
            rec.update(status="no_contract", note="no 4-10 DTE expiry" if not exp else "no strike in delta band")
    except Exception as e:
        rec.update(status="no_contract", note=f"error {type(e).__name__}")
    cols = ",".join(rec)
    with connect() as c:
        c.execute(f"INSERT OR IGNORE INTO alt_contract_log ({cols}) VALUES ({','.join('?' * len(rec))})",
                  tuple(rec.values()))
    log.info("    alt-contract #%s %s %s ask %s (%s)", row["id"], ticker, rec.get("symbol"),
             rec.get("ask_fire"), rec["status"])


def run_for_ticker(ticker: str) -> None:
    """Collector hook: log new disp_retrace_1h fires on this ticker, then re-mark open rows."""
    try:
        _ensure()
        now = time.time()
        with connect() as c:
            new = c.execute(
                """SELECT a.id, a.ticker, a.setup_type, a.direction, a.fired_at, a.entry_spot,
                          a.option_symbol_at_fire, a.option_premium_at_fire
                     FROM alerts_log a LEFT JOIN alt_contract_log x ON x.alert_id = a.id
                    WHERE a.ticker = ? AND a.setup_type = ? AND a.fired_at >= ? AND x.id IS NULL""",
                (ticker.upper(), SETUP, now - LOG_WINDOW_S)).fetchall()
        for r in new:
            _log_one(r)
        with connect() as c:
            rows = c.execute(
                """SELECT x.id, x.symbol, x.peak_bid, a.plan_result, a.plan_result_at
                     FROM alt_contract_log x JOIN alerts_log a ON a.id = x.alert_id
                    WHERE x.ticker = ? AND x.status = 'open' AND x.symbol IS NOT NULL""",
                (ticker.upper(),)).fetchall()
        if not rows:
            return
        resolved = any(r["plan_result"] in ("t1", "stop", "close") for r in rows)
        if not resolved and now - _last_refresh.get(ticker, 0) < REFRESH_S:
            return      # a resolution is always priced in the same cycle
        _last_refresh[ticker] = now
        from .rh_quotes import option_quotes
        quotes = option_quotes(sorted({r["symbol"] for r in rows}))
        with connect() as c:
            for r in rows:
                q = quotes.get(r["symbol"])
                bid = q.get("bid") if q else None
                if bid is None:
                    continue
                peak = max(bid, r["peak_bid"] or 0)
                c.execute("UPDATE alt_contract_log SET mark_bid=?, mark_at=?, peak_bid=?, "
                          "peak_at=CASE WHEN ? > COALESCE(peak_bid,0) THEN ? ELSE peak_at END WHERE id=?",
                          (bid, now, peak, bid, now, r["id"]))
                if r["plan_result"] in ("t1", "stop", "close"):
                    c.execute("UPDATE alt_contract_log SET result=?, result_at=?, bid_at_result=?, "
                              "status='done' WHERE id=?", (r["plan_result"], now, bid, r["id"]))
    except Exception as e:
        log.debug("    alt-contract failed for %s: %s", ticker, e)


def summary() -> list[dict]:
    """Rows with P&L per 1 contract: exit = bid_at_result (done) else mark_bid."""
    _ensure()
    with connect() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM alt_contract_log ORDER BY fired_at")]
    for r in rows:
        exitp = r["bid_at_result"] if r["status"] == "done" else r["mark_bid"]
        r["pnl"] = round(((exitp or 0) - r["ask_fire"]) * 100, 2) if r.get("ask_fire") and exitp is not None else None
    return rows
