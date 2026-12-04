"""Swing-trade manager — auto-paper PROVEN picks + daily lifecycle alerts.

Two responsibilities:

1. **Auto-paper after scan**  → `auto_paper_proven_picks(segments)`
   For every pick in NEW/STILL whose (setup, direction) bucket is PROVEN
   per the swing edge gate, create a `swing_trades` row in `watching` status
   if one doesn't already exist for this scan day. This is the swing analog
   of the day-trade auto-paper-at-conf≥93 path.

2. **Daily refresh + alerts** → `refresh_managed_trades()`
   For every open swing_trade (watching | entered), fetch current spot +
   premium. Detect transitions:
     - watching + spot enters entry_zone → "ENTRY_WINDOW" alert
     - any state + spot hits target_1   → "T1_HIT" alert
     - any state + spot hits target_2   → "T2_HIT" alert
     - any state + spot hits stop       → "STOP_HIT" alert
     - earnings ≤ 7 days                → "EARNINGS_CLOSE" alert
   Alerts are *suggestions*, not auto-actions — swing decisions deserve a
   human eye. We just surface them in a panel on /swing.

This runs in lockstep with the daily scan: CLI `python -m lib.swing_trade_manager`.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Optional

from .snapshots import connect

log = logging.getLogger("swing_trade_manager")

# Number of days in the past we'll dedupe against. If we already added an
# auto-paper row for (ticker, setup, direction) in this window, skip — don't
# re-add on every scan. 5 days = a typical full setup cycle for a swing pick.
AUTO_PAPER_DEDUPE_DAYS = 5

# Earnings cutoff for close-suggestion. Mirrors the swing_enrichment block
# threshold so behavior is consistent.
EARNINGS_CLOSE_DAYS = 7

# Premium refresh: Robinhood mid first (2026-12-03), Yahoo fallback. The contract
# symbol on the row is OCC-format; we pull its price via the existing helper.


# ───────────────────────── auto-paper ─────────────────────────

def _existing_watching(ticker: str, setup: str, direction: str,
                        cutoff_ts: float) -> Optional[int]:
    """Return id of an open swing_trade matching the bucket (any open status),
    or any auto-papered row added in the dedupe window. None if no match."""
    with connect() as c:
        r = c.execute(
            """SELECT id FROM swing_trades
                WHERE ticker = ? AND setup = ? AND direction = ?
                  AND (status IN ('watching','entered')
                       OR added_at >= ?)
                ORDER BY added_at DESC LIMIT 1""",
            (ticker.upper(), setup, direction, cutoff_ts),
        ).fetchone()
    return r["id"] if r else None


def _add_swing_trade_row(pick: dict, *, source: str = "auto_proven") -> int:
    """Insert a new swing_trades row in `watching` status from a scan pick."""
    now = time.time()
    trade = pick.get("trade") or {}
    with connect() as c:
        cur = c.execute(
            """INSERT INTO swing_trades
                (ticker, setup, direction, confidence, score, sector,
                 entry_low, entry_high, target_1, target_2, stop, ideal_dte,
                 trade_action, trade_strike, trade_dte, trade_moneyness,
                 spot_at_add,
                 status, added_at, last_updated, reasons_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'watching',?,?,?)""",
            (pick.get("ticker"), pick.get("setup"), pick.get("direction"),
             pick.get("confidence"), pick.get("score"), pick.get("sector"),
             pick.get("entry_low"), pick.get("entry_high"),
             pick.get("target_1"), pick.get("target_2"),
             pick.get("stop"), pick.get("ideal_dte"),
             trade.get("action"), trade.get("strike"), trade.get("dte"),
             trade.get("moneyness"),
             pick.get("close"),
             now, now,
             json.dumps((pick.get("reasons") or [])[:6])),
        )
        rid = cur.lastrowid
    log.info("auto-papered swing pick #%d %s %s %s (source=%s)",
             rid, pick.get("ticker"), pick.get("setup"),
             pick.get("direction"), source)
    return rid


def auto_paper_proven_picks(segments: dict) -> dict:
    """For each pick in NEW/STILL that's in a PROVEN bucket, create a
    swing_trades row if one doesn't already exist within the dedupe window.

    Returns stats {considered, added, skipped_existing, skipped_grade}.
    """
    stats = {"considered": 0, "added": 0,
             "skipped_existing": 0, "skipped_grade": 0}
    if not segments:
        return stats
    cutoff = time.time() - AUTO_PAPER_DEDUPE_DAYS * 86400

    # Only auto-paper from NEW + STILL_ACTIVE. STALE has already missed
    # the entry window, no point creating a watch row.
    for bucket in ("new", "still_active"):
        for p in segments.get(bucket, []):
            stats["considered"] += 1
            if p.get("edge_grade") != "PROVEN":
                stats["skipped_grade"] += 1
                continue
            existing = _existing_watching(
                p.get("ticker"), p.get("setup"), p.get("direction"), cutoff,
            )
            if existing is not None:
                stats["skipped_existing"] += 1
                continue
            try:
                _add_swing_trade_row(p, source="auto_proven")
                stats["added"] += 1
            except Exception as e:
                log.warning("auto-paper failed for %s: %s", p.get("ticker"), e)
    return stats


# ───────────────────────── auto-enter every actionable pick ─────────────────────────
# 2026-12-03 (Shan: "enter swings on every swing it calls as actionable").
# Actionable = the scan's NEW + STILL_ACTIVE picks that are not SUPPRESSED (measure-only).
# Paper only: 1 contract, bought at the live Robinhood ASK (same fill rule as the intraday
# real paper book), listed strike nearest the scan's strike, first listed expiry at or after
# today + trade DTE. One open swing per ticker. Run by the 09:45 ET weekday task
# (ShanSeeker_SwingEnter_0945 -> `python -m lib.swing_trade_manager enter`).

def _et_now():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York"))


def _market_open_now() -> bool:
    n = _et_now()
    if n.weekday() >= 5:
        return False
    m = n.hour * 60 + n.minute
    return 9 * 60 + 35 <= m <= 15 * 60 + 55


def actionable_picks(segments: dict) -> list[dict]:
    out = []
    for bucket in ("new", "still_active"):
        for p in (segments or {}).get(bucket, []) or []:
            if p.get("suppressed") or p.get("edge_grade") == "SUPPRESSED":
                continue
            if not (p.get("trade") or {}).get("action"):
                continue
            out.append(p)
    return out


def enter_actionable_picks(segments: dict, *, force: bool = False) -> dict:
    """Enter (paper) every actionable pick that has no open swing yet.
    Refuses outside 09:35-15:55 ET on weekdays unless force=True (quotes are stale)."""
    from datetime import date, timedelta
    from .option_symbol import next_friday_at_or_after
    from . import rh_quotes
    stats = {"actionable": 0, "entered": 0, "upgraded": 0, "skipped_open": 0,
             "no_quote": 0, "errors": 0, "rows": []}
    if not force and not _market_open_now():
        stats["refused"] = "market closed (quotes stale)"
        return stats
    picks = actionable_picks(segments)
    stats["actionable"] = len(picks)
    for p in picks:
        ticker = (p.get("ticker") or "").upper()
        trade = p.get("trade") or {}
        try:
            with connect() as c:
                open_rows = [dict(r) for r in c.execute(
                    "SELECT id, status, setup, direction FROM swing_trades "
                    "WHERE ticker = ? AND status IN ('watching','entered') ORDER BY added_at DESC",
                    (ticker,)).fetchall()]
            if any(r["status"] == "entered" for r in open_rows):
                stats["skipped_open"] += 1
                continue
            is_call = "CALL" in (trade.get("action") or "").upper()
            dte = int(trade.get("dte") or p.get("ideal_dte") or 21)
            target = next_friday_at_or_after(date.today() + timedelta(days=dte))
            q = rh_quotes.resolve_contract(ticker, target, is_call, float(trade.get("strike") or 0))
            if not q or not q.get("ask"):
                stats["no_quote"] += 1
                log.info("swing enter: %s no Robinhood quote, skipped", ticker)
                continue
            now = time.time()
            ask = float(q["ask"])
            mid = q.get("mid")
            note = (f"auto_enter {date.today().isoformat()}: RH ask {ask:.2f} "
                    f"(bid {float(q.get('bid') or 0):.2f}, delta {q.get('delta')})")
            same = next((r for r in open_rows if r["status"] == "watching"
                         and r["setup"] == p.get("setup") and r["direction"] == p.get("direction")), None)
            with connect() as c:
                if same:
                    c.execute(
                        """UPDATE swing_trades SET status='entered', entered_at=?, entered_price=?,
                               entered_contracts=1, option_symbol=?, expiration_date=?,
                               trade_strike=?, premium_at_add=?, current_premium=?,
                               premium_last_fetched=?, last_updated=?, notes=? WHERE id=?""",
                        (now, ask, q["symbol"], q["expiry"].isoformat(), q["strike"], ask, mid,
                         now, now, note, same["id"]))
                    rid = same["id"]
                    stats["upgraded"] += 1
                else:
                    cur = c.execute(
                        """INSERT INTO swing_trades
                            (ticker, setup, direction, confidence, score, sector,
                             entry_low, entry_high, target_1, target_2, stop, ideal_dte,
                             trade_action, trade_strike, trade_dte, trade_moneyness, spot_at_add,
                             status, entered_at, entered_price, entered_contracts,
                             option_symbol, expiration_date, premium_at_add, current_premium,
                             premium_last_fetched, added_at, last_updated, reasons_json, notes)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'entered',?,?,1,?,?,?,?,?,?,?,?,?)""",
                        (ticker, p.get("setup"), p.get("direction"), p.get("confidence"),
                         p.get("score"), p.get("sector"), p.get("entry_low"), p.get("entry_high"),
                         p.get("target_1"), p.get("target_2"), p.get("stop"), p.get("ideal_dte"),
                         trade.get("action"), q["strike"], dte, trade.get("moneyness"),
                         p.get("close"), now, ask, q["symbol"], q["expiry"].isoformat(), ask, mid,
                         now, now, now, json.dumps((p.get("reasons") or [])[:6]), note))
                    rid = cur.lastrowid
                    stats["entered"] += 1
            stats["rows"].append({"id": rid, "ticker": ticker, "symbol": q["symbol"], "ask": ask})
            log.info("swing enter #%d %s %s @ %.2f", rid, ticker, q["symbol"], ask)
        except Exception as e:
            stats["errors"] += 1
            log.warning("swing enter %s failed: %s", ticker, e)
    return stats


# ───────────────────────── daily refresh + alerts ─────────────────────────

def _yf_spot(ticker: str) -> Optional[float]:
    try:
        import yfinance as yf
        h = yf.Ticker(ticker).history(period="2d", interval="1d")
        if h is None or h.empty:
            return None
        return float(h["Close"].iloc[-1])
    except Exception:
        return None


def _option_premium(symbol: Optional[str]) -> Optional[float]:
    """Best-effort current premium for an OCC option symbol. Returns None
    if symbol is missing or yfinance can't resolve the chain."""
    if not symbol:
        return None
    try:
        from .option_symbol import current_option_premium_with_source
        price, _ = current_option_premium_with_source(None, symbol, lookback_seconds=300,
                                                       prefer_rh=True)
        return float(price) if price else None
    except Exception:
        return None


def _earnings_days(ticker: str) -> Optional[int]:
    """Days until next earnings announcement, from earnings_calendar table.
    None if no upcoming entry."""
    from datetime import datetime, timezone, timedelta
    et = timezone(timedelta(hours=-4))
    now_dt = datetime.now(et)
    today_str = now_dt.strftime("%Y-%m-%d")
    with connect() as c:
        r = c.execute(
            """SELECT next_earnings_date FROM earnings_calendar
                WHERE ticker = ? AND next_earnings_date >= ?
                ORDER BY next_earnings_date ASC LIMIT 1""",
            (ticker.upper(), today_str),
        ).fetchone()
    if not r:
        return None
    try:
        eday = datetime.strptime(r["next_earnings_date"], "%Y-%m-%d").replace(tzinfo=et)
        return (eday.date() - now_dt.date()).days
    except Exception:
        return None


def _detect_transition(row: dict, spot: float) -> Optional[dict]:
    """Look at where spot is relative to the trade's levels and emit the
    highest-priority alert event, or None if nothing's interesting.

    Priority (first match wins):
      STOP_HIT > T2_HIT > T1_HIT > ENTRY_WINDOW
    """
    direction = row.get("direction")
    e_lo = row.get("entry_low") or 0
    e_hi = row.get("entry_high") or 0
    t1 = row.get("target_1") or 0
    t2 = row.get("target_2") or 0
    stop = row.get("stop") or 0
    status = row.get("status")
    if not (direction and e_lo and e_hi and t1 and stop):
        return None

    if direction == "bullish":
        if spot <= stop:
            return {"event": "STOP_HIT",
                    "reason": f"spot ${spot:.2f} ≤ stop ${stop:.2f}"}
        if spot >= t2:
            return {"event": "T2_HIT",
                    "reason": f"spot ${spot:.2f} ≥ T2 ${t2:.2f}"}
        if spot >= t1:
            return {"event": "T1_HIT",
                    "reason": f"spot ${spot:.2f} ≥ T1 ${t1:.2f}"}
        if status == "watching" and e_lo <= spot <= e_hi:
            return {"event": "ENTRY_WINDOW",
                    "reason": f"spot ${spot:.2f} inside entry zone ${e_lo:.2f}-${e_hi:.2f}"}
    else:  # bearish
        if spot >= stop:
            return {"event": "STOP_HIT",
                    "reason": f"spot ${spot:.2f} ≥ stop ${stop:.2f}"}
        if spot <= t2:
            return {"event": "T2_HIT",
                    "reason": f"spot ${spot:.2f} ≤ T2 ${t2:.2f}"}
        if spot <= t1:
            return {"event": "T1_HIT",
                    "reason": f"spot ${spot:.2f} ≤ T1 ${t1:.2f}"}
        if status == "watching" and e_lo <= spot <= e_hi:
            return {"event": "ENTRY_WINDOW",
                    "reason": f"spot ${spot:.2f} inside entry zone ${e_lo:.2f}-${e_hi:.2f}"}
    return None


def refresh_managed_trades() -> dict:
    """Run a daily lifecycle pass on every open swing_trade.

    For each row:
      1. Refresh current_premium via yfinance.
      2. Compute a transition event (T1/T2/stop/entry).
      3. Check earnings proximity.
      4. Persist current_premium + premium_last_fetched.

    Returns: {checked, premium_refreshed, alerts: [...]} where alerts is a
    list of dicts ready to render on /swing.
    """
    stats = {"checked": 0, "premium_refreshed": 0, "alerts": []}
    now = time.time()
    with connect() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM swing_trades WHERE status IN ('watching','entered') "
            "ORDER BY added_at DESC"
        ).fetchall()]

    for row in rows:
        stats["checked"] += 1
        ticker = row.get("ticker")

        # 1. Premium refresh
        prem = _option_premium(row.get("option_symbol"))
        if prem is not None:
            with connect() as c:
                c.execute(
                    "UPDATE swing_trades SET current_premium = ?, "
                    "premium_last_fetched = ?, last_updated = ? WHERE id = ?",
                    (prem, now, now, row["id"]),
                )
            row["current_premium"] = prem
            stats["premium_refreshed"] += 1

        # 2. Spot transition
        spot = _yf_spot(ticker)
        if spot is None:
            continue
        ev = _detect_transition(row, spot)
        if ev:
            stats["alerts"].append({
                "swing_trade_id": row["id"],
                "ticker": ticker,
                "setup": row.get("setup"),
                "direction": row.get("direction"),
                "event": ev["event"],
                "reason": ev["reason"],
                "spot": spot,
                "current_premium": prem,
                "entry_premium": row.get("entered_price"),
                "status": row.get("status"),
            })

        # 3. Earnings proximity
        edays = _earnings_days(ticker)
        if edays is not None and 0 <= edays <= EARNINGS_CLOSE_DAYS:
            stats["alerts"].append({
                "swing_trade_id": row["id"],
                "ticker": ticker,
                "setup": row.get("setup"),
                "direction": row.get("direction"),
                "event": "EARNINGS_CLOSE",
                "reason": f"earnings in {edays} days — consider closing",
                "spot": spot,
                "current_premium": prem,
                "entry_premium": row.get("entered_price"),
                "status": row.get("status"),
            })

    # Sort alerts by priority: STOP > T2 > T1 > ENTRY > EARNINGS
    priority = {"STOP_HIT": 0, "T2_HIT": 1, "T1_HIT": 2,
                 "ENTRY_WINDOW": 3, "EARNINGS_CLOSE": 4}
    stats["alerts"].sort(key=lambda a: priority.get(a["event"], 99))
    return stats


def open_managed_trades() -> list[dict]:
    """All swing_trades in watching/entered status. For the /swing UI."""
    with connect() as c:
        rows = c.execute(
            "SELECT * FROM swing_trades WHERE status IN ('watching','entered') "
            "ORDER BY added_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


# ───────────────────────── CLI ─────────────────────────

def _main():
    import argparse
    p = argparse.ArgumentParser(description="Swing-trade manager")
    p.add_argument("mode", choices=["refresh", "auto-paper", "alerts", "enter"],
                    help="refresh = daily premium + transitions, "
                         "auto-paper = grade latest scan + add PROVEN, "
                         "alerts = print current alerts")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO,
                         format="%(asctime)s %(levelname)-7s %(message)s")

    if args.mode == "auto-paper":
        from .swing_scanner import latest_swing_report
        from .swing_segments import segment_scan
        from .swing_enrichment import enrich_segments
        r = latest_swing_report()
        seg = segment_scan(r) if r else None
        if seg:
            seg = enrich_segments(seg)
        stats = auto_paper_proven_picks(seg) if seg else {}
        print(f"Auto-paper done: {stats}")
        return

    if args.mode == "enter":
        from .swing_scanner import latest_swing_report
        from .swing_segments import segment_scan
        r = latest_swing_report()
        seg = segment_scan(r) if r else None
        stats = enter_actionable_picks(seg) if seg else {"error": "no scan"}
        print(f"Swing enter done: {stats}")
        return

    if args.mode == "alerts":
        stats = refresh_managed_trades()
        print(f"Checked: {stats['checked']}  Premium refreshed: {stats['premium_refreshed']}")
        print(f"Alerts ({len(stats['alerts'])}):")
        for a in stats["alerts"]:
            print(f"  [{a['event']:<14}] {a['ticker']:<5} {a['setup']:<22} "
                  f"{a['direction']:<7} {a['reason']}")
        return

    # default refresh
    stats = refresh_managed_trades()
    print(f"Refresh: checked={stats['checked']} "
          f"premium_refreshed={stats['premium_refreshed']} "
          f"alerts={len(stats['alerts'])}")
    for a in stats["alerts"]:
        print(f"  [{a['event']:<14}] {a['ticker']:<5} {a['reason']}")


if __name__ == "__main__":
    _main()
