"""Rebuild alerts_log by replaying setup detection over historical snapshots.

WHY THIS EXISTS: alerts_log (the day-trade setup forward-outcome data that
feeds the Edge report + gate) was accidentally cleared by a test with broken DB
isolation on 2026-05-20. That bug is fixed. alerts_log is DERIVED data — every
fired setup can be reconstructed from the retained `snapshots` table (~33k rows).

This replays the SAME pipeline the live collector ran:
    filter_to_weekly -> analyze -> build_multi_window -> detect_setups
    -> resolve_setups -> fire if conf >= FIRE_THRESHOLD (4h dedup)
stamping each fired alert with its HISTORICAL timestamp, then recomputes
MFE/MAE from the forward spot history.

Detection is sampled every SAMPLE_MINUTES of snapshot time per ticker (the live
collector ran ~every 2 min, but the 4h firing dedup means finer sampling adds
nothing — 15-min sampling reproduces the same distinct firings far faster).

Usage:
    python backfill_alerts_log.py               # full rebuild
    python backfill_alerts_log.py --ticker NVDA # one ticker (test first)
    python backfill_alerts_log.py --dry-run     # detect + count, no inserts
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from datetime import datetime

from lib.snapshots import (
    connect, snapshots_since, snapshot_at_or_before,
    snapshot_at_open_today, snapshot_at_prev_close, snapshot_n_days_ago,
    _compute_alert_pnl,
)
from lib.analyzer import analyze, build_multi_window
from lib.setups import detect_setups
from lib.conflict_resolver import resolve_setups
from lib.weekly_filter import filter_to_weekly

log = logging.getLogger("backfill")

FIRE_THRESHOLD = 70          # matches shanseeker.FIRE_CONFIDENCE_THRESHOLD
DEDUP_HOURS = 4.0
SAMPLE_MINUTES = 15          # detection sampling granularity


def _historical_provider(ticker: str, ref_ts: float):
    """History provider scoped to a historical reference time (not now())."""
    def provider(key: str):
        if key == "15m":
            return filter_to_weekly(snapshot_at_or_before(ticker, ref_ts - 15 * 60))
        if key == "1h":
            return filter_to_weekly(snapshot_at_or_before(ticker, ref_ts - 60 * 60))
        if key == "open":
            return filter_to_weekly(snapshot_at_open_today(ticker))
        if key == "prev_close":
            return filter_to_weekly(snapshot_at_prev_close(ticker))
        if key == "3d":
            return filter_to_weekly(snapshot_n_days_ago(ticker, 3))
        if key == "1w":
            return filter_to_weekly(snapshot_n_days_ago(ticker, 5))
        return None
    return provider


def _distinct_tickers() -> list[str]:
    with connect() as c:
        rows = c.execute("SELECT DISTINCT ticker FROM snapshots ORDER BY ticker").fetchall()
    return [r["ticker"] for r in rows]


def _recent_duplicate(c, ticker, setup_type, direction, target_strike, fired_at) -> bool:
    cutoff = fired_at - DEDUP_HOURS * 3600
    row = c.execute(
        """SELECT id FROM alerts_log
           WHERE ticker=? AND setup_type=? AND direction=?
           AND COALESCE(target_strike,0)=COALESCE(?,0)
           AND fired_at >= ? AND fired_at <= ?""",
        (ticker.upper(), setup_type, direction, target_strike, cutoff, fired_at),
    ).fetchone()
    return row is not None


def _insert_alert(c, s, fired_at: float) -> bool:
    """Insert one fired setup with a historical timestamp. Returns True if inserted."""
    if _recent_duplicate(c, s.ticker, s.setup_type, s.direction, s.target_strike, fired_at):
        return False
    c.execute(
        """INSERT INTO alerts_log
           (fired_at, ticker, setup_type, direction, horizon, confidence,
            target_strike, entry_spot, thesis, reasons_json, flow_count,
            status, current_spot, max_favorable_spot, max_adverse_spot,
            current_return_pct, max_return_pct, min_return_pct, last_updated)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?,0.0,0.0,0.0,?)""",
        (fired_at, s.ticker.upper(), s.setup_type, s.direction, s.horizon,
         s.confidence, s.target_strike, s.spot_price, s.thesis,
         json.dumps(s.reasons or []), s.flow_count,
         s.spot_price, s.spot_price, s.spot_price, fired_at),
    )
    return True


def replay_ticker(ticker: str, dry_run: bool = False) -> int:
    """Replay detection for one ticker. Returns number of alerts inserted."""
    snaps = snapshots_since(ticker, 0)   # all snapshots for this ticker, oldest first
    if not snaps:
        return 0
    # Sample every SAMPLE_MINUTES of snapshot time
    inserted = 0
    last_sample_ts = 0.0
    sample_gap = SAMPLE_MINUTES * 60
    # snapshots_since returns GexSnapshot objects without captured_at; re-query times
    with connect() as c:
        time_rows = c.execute(
            "SELECT captured_at FROM snapshots WHERE ticker=? ORDER BY captured_at ASC",
            (ticker.upper(),),
        ).fetchall()
    times = [r["captured_at"] for r in time_rows]
    n = min(len(snaps), len(times))

    with connect() as c:
        for i in range(n):
            ts = times[i]
            if ts - last_sample_ts < sample_gap:
                continue
            last_sample_ts = ts
            raw = snaps[i]
            snap = filter_to_weekly(raw)
            if not snap or not snap.strikes:
                continue
            try:
                analysis = analyze(snap)
                multi = build_multi_window(snap, _historical_provider(ticker, ts))
                dynamics = multi.intraday
                # No historical flow-alert context replay — pass empty (setups that
                # require flow still fire on GEX structure; flow_count just 0).
                setups = detect_setups(analysis, dynamics, [], multi=multi)
                resolved = resolve_setups(setups, ticker=ticker)
            except Exception as e:
                continue
            for s in resolved.actionable:
                if s.confidence < FIRE_THRESHOLD:
                    continue
                if dry_run:
                    inserted += 1
                else:
                    if _insert_alert(c, s, ts):
                        inserted += 1
    return inserted


def recompute_outcomes(ticker: str) -> int:
    """Recompute MFE/MAE + final status for every backfilled alert of a ticker."""
    updated = 0
    with connect() as c:
        rows = c.execute(
            "SELECT * FROM alerts_log WHERE ticker=?", (ticker.upper(),)
        ).fetchall()
        for row in rows:
            entry = row["entry_spot"] or 0
            if entry <= 0:
                continue
            fired_at = row["fired_at"]
            horizon = row["horizon"]
            # Horizon window (seconds) — matches update_pending_alerts expiry rules
            window = {"0dte": 8 * 3600, "weekly": 7 * 24 * 3600,
                      "swing": 21 * 24 * 3600}.get(horizon, 8 * 3600)
            spot_rows = c.execute(
                """SELECT spot_price FROM snapshots
                   WHERE ticker=? AND captured_at >= ? AND captured_at <= ?
                   ORDER BY captured_at ASC""",
                (row["ticker"], fired_at, fired_at + window),
            ).fetchall()
            spots = [r["spot_price"] for r in spot_rows]
            if not spots:
                continue
            current_spot = spots[-1]
            pnl = _compute_alert_pnl(row["direction"], entry, spots, current_spot,
                                      row["target_strike"])
            if not pnl:
                continue
            status = "hit_target" if pnl["target_hit"] else "expired"
            c.execute(
                """UPDATE alerts_log SET
                     current_spot=?, current_return_pct=?, max_return_pct=?,
                     min_return_pct=?, max_favorable_spot=?, max_adverse_spot=?,
                     status=?, resolved_at=?, last_updated=?
                   WHERE id=?""",
                (current_spot, pnl["cur_ret"], pnl["max_ret"],
                 pnl["min_ret"], pnl["max_fav_spot"],
                 pnl["max_adv_spot"], status, fired_at + window, time.time(),
                 row["id"]),
            )
            updated += 1
    return updated


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        datefmt="%H:%M:%S")
    p = argparse.ArgumentParser()
    p.add_argument("--ticker", help="Backfill a single ticker (test first)")
    p.add_argument("--dry-run", action="store_true", help="Count fires, don't insert")
    args = p.parse_args()

    tickers = [args.ticker.upper()] if args.ticker else _distinct_tickers()
    log.info("Backfilling alerts_log for %d ticker(s) (sample=%dm, dedup=%.0fh)%s",
             len(tickers), SAMPLE_MINUTES, DEDUP_HOURS,
             " [DRY RUN]" if args.dry_run else "")

    t0 = time.time()
    total_inserted = 0
    total_outcomes = 0
    for i, tk in enumerate(tickers):
        ins = replay_ticker(tk, dry_run=args.dry_run)
        total_inserted += ins
        out = 0
        if not args.dry_run and ins:
            out = recompute_outcomes(tk)
            total_outcomes += out
        log.info("  [%d/%d] %-6s fired=%d outcomes=%d", i + 1, len(tickers), tk, ins, out)

    log.info("Done in %.1fs. Total alerts %s=%d, outcomes recomputed=%d",
             time.time() - t0, "(would insert)" if args.dry_run else "inserted",
             total_inserted, total_outcomes)


if __name__ == "__main__":
    main()
