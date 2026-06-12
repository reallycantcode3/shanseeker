"""Forward-tracking for signal types not already tracked elsewhere.

Day-trade setups → already tracked in `alerts_log` (MFE/MAE) by the collector.
Flow alerts      → already tracked in `alert_journal` (option premium peak).
This module covers the rest:
    premarket_pick  — was a premarket hot-add actually a good ticker to trade?
    swing_setup     — did the swing detector's call play out over its horizon?

It tracks the UNDERLYING price (not option premium) so we don't need live
option chains for arbitrary strikes. MFE/MAE (max favorable / adverse
excursion) is the honest, exit-agnostic way to judge a signal: how far did it
go in our favor vs against us, regardless of when we'd have exited.

Pipeline mirrors the journal:
  1. record_signal(...)  — INSERT a tracking row when a signal is generated
  2. update_tracking()   — poll current spot, update MFE/MAE/T1/T2/stop
  3. finalize            — rows past their horizon stop polling
"""
from __future__ import annotations

import json
import logging
import time
from typing import Optional

from .snapshots import connect

log = logging.getLogger("signal_tracker")

# Default horizons per signal type (hours)
HORIZON_PREMARKET = 6.5          # one trading session
HORIZON_SWING_DEFAULT = 21 * 24  # 21 days; overridable per-signal via ideal_dte

MIN_POLL_GAP_SEC = 60            # don't re-poll a row more often than this


def _directional_pct(direction: str, entry: float, price: float) -> float:
    """Signed % move in the signal's favor.

    Bullish: positive when price > entry.
    Bearish: positive when price < entry.
    Neutral: absolute move magnitude (always >= 0).
    """
    if entry <= 0:
        return 0.0
    raw = (price - entry) / entry * 100
    if direction == "bearish":
        return -raw
    if direction == "neutral":
        return abs(raw)
    return raw


def record_signal(signal_type: str, ticker: str, direction: str,
                  entry_spot: float,
                  subtype: Optional[str] = None,
                  confidence: Optional[float] = None,
                  target_1_spot: Optional[float] = None,
                  target_2_spot: Optional[float] = None,
                  stop_spot: Optional[float] = None,
                  horizon_hours: Optional[float] = None,
                  meta: Optional[dict] = None,
                  dedup_window_sec: float = 3600) -> Optional[int]:
    """Record a new signal for forward-tracking. Returns row id, or None if
    a duplicate (same type+ticker+subtype within dedup_window_sec) exists.
    """
    if not entry_spot or entry_spot <= 0:
        return None
    if horizon_hours is None:
        horizon_hours = (HORIZON_PREMARKET if signal_type == "premarket_pick"
                          else HORIZON_SWING_DEFAULT)
    now = time.time()
    with connect() as c:
        dup = c.execute(
            """SELECT id FROM signal_outcomes
               WHERE signal_type = ? AND ticker = ?
               AND COALESCE(subtype,'') = COALESCE(?,'')
               AND created_at >= ?
               LIMIT 1""",
            (signal_type, ticker.upper(), subtype, now - dedup_window_sec),
        ).fetchone()
        if dup:
            return None
        cur = c.execute(
            """INSERT INTO signal_outcomes
               (signal_type, subtype, ticker, direction, confidence,
                created_at, horizon_hours, entry_spot,
                target_1_spot, target_2_spot, stop_spot,
                current_spot, peak_favorable_spot, peak_adverse_spot,
                status, last_checked_at, meta_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'tracking',NULL,?)""",
            (signal_type, subtype, ticker.upper(), direction, confidence,
             now, horizon_hours, entry_spot,
             target_1_spot, target_2_spot, stop_spot,
             entry_spot, entry_spot, entry_spot,
             json.dumps(meta or {}, default=str)),
        )
        return cur.lastrowid


def _check_targets(row, current_spot: float) -> tuple[int, int, int]:
    """Return (t1_hit, t2_hit, stop_hit) given the running peak/adverse spots.

    Uses peak_favorable_spot for targets and peak_adverse_spot for the stop so
    that a target counts as hit if price EVER reached it, even if it pulled
    back later — the honest "was it reachable" measure.
    """
    direction = row["direction"]
    t1 = row["target_1_spot"]
    t2 = row["target_2_spot"]
    stop = row["stop_spot"]
    peak_fav = max(row["peak_favorable_spot"] or current_spot, current_spot)
    peak_adv = min(row["peak_adverse_spot"] or current_spot, current_spot)

    def reached(level, fav: bool) -> bool:
        if level is None:
            return False
        if direction == "bullish":
            return (peak_fav >= level) if fav else (peak_adv <= level)
        if direction == "bearish":
            return (peak_adv <= level) if fav else (peak_fav >= level)
        # neutral — treat any target as a magnitude threshold from entry
        return False

    t1_hit = 1 if reached(t1, fav=True) else (row["t1_hit"] or 0)
    t2_hit = 1 if reached(t2, fav=True) else (row["t2_hit"] or 0)
    stop_hit = 1 if reached(stop, fav=False) else (row["stop_hit"] or 0)
    return t1_hit, t2_hit, stop_hit


def update_tracking(max_rows: int = 60, quote_fn=None) -> dict:
    """Poll current spot for every tracking row, update MFE/MAE/targets,
    finalize rows past their horizon.

    quote_fn(ticker) -> price; defaults to live_quote.get_live_quote. Injectable
    for tests.

    Returns {checked, updated, finalized, errors}.
    """
    if quote_fn is None:
        from .live_quote import get_live_quote
        def quote_fn(t):
            q = get_live_quote(t)
            return (q or {}).get("price")

    now = time.time()
    stats = {"checked": 0, "updated": 0, "finalized": 0, "errors": 0}

    with connect() as c:
        # Finalize rows past horizon
        c.execute(
            """UPDATE signal_outcomes
               SET status = 'finalized', finalized_at = ?
               WHERE status = 'tracking'
               AND (created_at + horizon_hours * 3600) < ?""",
            (now, now),
        )
        stats["finalized"] = c.execute("SELECT changes() AS n").fetchone()["n"]

        rows = c.execute(
            """SELECT * FROM signal_outcomes
               WHERE status = 'tracking'
               AND (last_checked_at IS NULL OR last_checked_at < ?)
               ORDER BY created_at DESC LIMIT ?""",
            (now - MIN_POLL_GAP_SEC, max_rows),
        ).fetchall()

        # Lock hygiene (council find 2026-06-11): the finalize UPDATE above
        # opened a write transaction; the quote_fn network calls below used
        # to run inside it, holding the write lock for the whole sweep —
        # the same pathology fixed in paper_trader and journal. Commit
        # before each network call so the lock is only held for writes.
        c.commit()
        # Group unique tickers to minimize quote calls
        ticker_price: dict[str, Optional[float]] = {}
        for row in rows:
            stats["checked"] += 1
            tk = row["ticker"]
            if tk not in ticker_price:
                try:
                    c.commit()   # release the write lock before network I/O
                    ticker_price[tk] = quote_fn(tk)
                except Exception as e:
                    ticker_price[tk] = None
                    stats["errors"] += 1
                    log.debug("quote failed for %s: %s", tk, e)
            price = ticker_price[tk]
            if not price or price <= 0:
                continue

            entry = row["entry_spot"]
            direction = row["direction"]
            peak_fav = max(row["peak_favorable_spot"] or entry, price) if direction != "bearish" \
                else min(row["peak_favorable_spot"] or entry, price)
            peak_adv = min(row["peak_adverse_spot"] or entry, price) if direction != "bearish" \
                else max(row["peak_adverse_spot"] or entry, price)
            # For bearish, "favorable" = price down; recompute cleanly below.

            # Recompute MFE/MAE directionally and track the extreme spots that
            # produced them.
            cur_dir_pct = _directional_pct(direction, entry, price)
            prev_mfe = row["mfe_pct"] or 0
            prev_mae = row["mae_pct"] or 0
            new_mfe = max(prev_mfe, cur_dir_pct)
            new_mae = min(prev_mae, cur_dir_pct)  # most adverse (negative)

            # Track extreme spots for target checks
            if direction == "bullish":
                pf = max(row["peak_favorable_spot"] or entry, price)
                pa = min(row["peak_adverse_spot"] or entry, price)
            elif direction == "bearish":
                pf = min(row["peak_favorable_spot"] or entry, price)
                pa = max(row["peak_adverse_spot"] or entry, price)
            else:
                pf = max(row["peak_favorable_spot"] or entry, price)
                pa = min(row["peak_adverse_spot"] or entry, price)

            # Build a synthetic row-like dict for target check with updated peaks
            check_row = dict(row)
            check_row["peak_favorable_spot"] = pf
            check_row["peak_adverse_spot"] = pa
            t1_hit, t2_hit, stop_hit = _check_targets(check_row, price)

            c.execute(
                """UPDATE signal_outcomes SET
                     current_spot = ?, mfe_pct = ?, mae_pct = ?,
                     peak_favorable_spot = ?, peak_adverse_spot = ?,
                     t1_hit = ?, t2_hit = ?, stop_hit = ?,
                     last_checked_at = ?
                   WHERE id = ?""",
                (price, new_mfe, new_mae, pf, pa,
                 t1_hit, t2_hit, stop_hit, now, row["id"]),
            )
            stats["updated"] += 1

    if stats["checked"] or stats["finalized"]:
        log.info("  signal_tracker: checked=%d updated=%d finalized=%d errors=%d",
                 stats["checked"], stats["updated"], stats["finalized"], stats["errors"])
    return stats
