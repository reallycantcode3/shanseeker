"""Live alert journal — forward-track every MEGA/grenade alert.

Pipeline:
  1. CAPTURE — when a flow alert fires (in flow.py), if tier is mega/grenade
     and we have a trade plan, INSERT a row into `alert_journal`.
  2. UPDATE — periodically (in shanseeker.py's cycle) call peak_return for
     every pending entry, refresh peak/T1/T2 status.
  3. FINALIZE — entries older than 60 min get marked 'finalized' and stop polling.

The data this produces is fundamentally different from the alert lab:
  - Lab = historical replay, theoretical peakReturn (best price ever)
  - Journal = forward, real-time, tracks YOUR alerts as they fire
  - After a few weeks you have a personal per-tier per-ticker hit-rate scoreboard

Limitations:
  - peak_return only gives PEAK price, not full bar history. We can't measure
    realistic drawdown / stop hits precisely. We infer 'stop_inferred' when peak
    ever went below entry × 0.5 (the SL level) — imperfect but useful.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from dataclasses import asdict
from typing import Optional

from .snapshots import connect

log = logging.getLogger("journal")

# Tiers we journal (skip 'normal' and 'noise' to keep DB lean + API budget low)
JOURNALABLE_TIERS = {"mega", "grenade"}

# How long to track each entry before finalizing
TRACKING_WINDOW_SEC = 60 * 60   # 60 minutes

# Minimum gap between peak_return polls per entry — prevents over-polling within a cycle
MIN_POLL_GAP_SEC = 90

# Alert dedup window — Bullflow often fires Sizable Sweep + Grenade Trade
# (and sometimes Urgent Repeater too) on the SAME option within seconds.
# Each has a different alert ID but they're not independent signals — they're
# the same block trade triggering multiple detectors. Treat the first as
# canonical and skip later same-symbol entries within this window.
DEDUP_WINDOW_SEC = 60


def _is_duplicate_alert(c: sqlite3.Connection, symbol: str, captured_at: float) -> bool:
    """True if we've journaled the same option symbol within DEDUP_WINDOW_SEC.

    Bullflow fires multiple alert names (Sizable Sweep + Grenade Trade + Urgent
    Repeater) on the same block trade — same option, milliseconds apart. They're
    not independent confirmations; they're the same signal in different
    detectors. The first one wins; the rest are skipped.
    """
    if not symbol:
        return False
    cutoff = captured_at - DEDUP_WINDOW_SEC
    row = c.execute(
        """SELECT id FROM alert_journal
           WHERE symbol = ? AND captured_at >= ? AND captured_at <= ?
           LIMIT 1""",
        (symbol, cutoff, captured_at + 1),
    ).fetchone()
    return row is not None


def _gex_agreement_for_alert(underlying: str, is_call: bool) -> str:
    """Best-effort: does the alert direction agree with current GEX positioning?

    Compares the alert direction (call=bullish / put=bearish) to:
      - Total net GEX sign (positive = dealers magnetize, support bullish bias)
      - Nearest wall direction relative to spot

    Returns 'agrees', 'opposes', or 'unknown'. Captured at journal time so
    later we can answer: "Do GEX-confirmed alerts outperform GEX-opposing ones?"
    """
    try:
        from .snapshots import latest_snapshot
        from .analyzer import analyze
        from .weekly_filter import filter_to_weekly
        raw = latest_snapshot(underlying)
        if raw is None:
            return "unknown"
        snap = filter_to_weekly(raw, max_dte=3, adaptive=True)
        if snap is None or not snap.strikes:
            return "unknown"
        analysis = analyze(snap)
        # Positive regime → dealers magnetize → bullish bias (calls preferred)
        bullish_alert = is_call
        if analysis.regime == "positive" and bullish_alert:
            return "agrees"
        if analysis.regime == "negative" and not bullish_alert:
            return "agrees"
        return "opposes"
    except Exception:
        return "unknown"


def _hour_of_day_et(captured_at: float) -> Optional[int]:
    """Return ET hour (0-23) for the captured_at timestamp."""
    try:
        from datetime import datetime, timezone, timedelta
        et = datetime.fromtimestamp(captured_at, tz=timezone(timedelta(hours=-4)))
        return et.hour
    except Exception:
        return None


def journal_alert(alert_id: str, alert_dict: dict, trade_plan_dict: dict,
                   classification_tier: str) -> bool:
    """INSERT a new journal entry. Returns False if duplicate or noise tier.

    De-duplicates against same-symbol alerts within DEDUP_WINDOW_SEC (the
    same block trade often triggers 2-3 detectors). The first one wins.
    """
    if classification_tier not in JOURNALABLE_TIERS:
        return False
    direction = "bullish" if trade_plan_dict.get("is_call") else "bearish"
    captured_at = (alert_dict.get("captured_at") or alert_dict.get("timestamp")
                    or time.time())
    symbol = alert_dict.get("symbol", "")
    underlying = alert_dict.get("underlying", "")
    is_call = int(bool(trade_plan_dict.get("is_call")))

    # Capture context at journal time so we can analyze later
    gex_agreement = _gex_agreement_for_alert(underlying, bool(is_call))
    hour_et = _hour_of_day_et(captured_at)

    with connect() as c:
        # Symbol-level dedup window: same option, recently journaled → skip
        if _is_duplicate_alert(c, symbol, captured_at):
            log.info("  journal: skipping duplicate %s (same symbol within %ds)",
                     symbol, DEDUP_WINDOW_SEC)
            return False
        try:
            c.execute(
                """INSERT INTO alert_journal
                   (id, captured_at, underlying, symbol, alert_name, tier,
                    is_call, strike, dte_at_alert, direction,
                    entry_premium, target_1_premium, target_2_premium, stop_premium,
                    gex_agreement, hour_of_day_et,
                    status, raw_alert_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (
                    alert_id, captured_at, underlying, symbol,
                    alert_dict.get("alert_name", ""),
                    classification_tier,
                    is_call,
                    float(trade_plan_dict.get("strike") or 0),
                    trade_plan_dict.get("dte"),
                    direction,
                    float(trade_plan_dict.get("entry_premium") or 0),
                    float(trade_plan_dict.get("target_1_premium") or 0),
                    float(trade_plan_dict.get("target_2_premium") or 0),
                    float(trade_plan_dict.get("stop_premium") or 0),
                    gex_agreement, hour_et,
                    json.dumps(alert_dict, default=str),
                ),
            )
        except sqlite3.IntegrityError:
            return False  # duplicate id

    # Push MEGA/grenade flow to Discord (firehose only — institutional flow
    # is signal, not setup, so the proven-edge channel doesn't see it).
    try:
        from .notifier import notify_flow_alert
        notify_flow_alert(
            underlying=underlying,
            tier=classification_tier,
            is_call=bool(is_call),
            strike=float(trade_plan_dict.get("strike") or 0),
            dte=trade_plan_dict.get("dte"),
            premium=float(alert_dict.get("alert_premium") or 0),
            alert_name=alert_dict.get("alert_name", ""),
            gex_agreement=gex_agreement,
        )
    except Exception as e:
        log.debug("  notifier: flow alert push failed: %s", e)
    return True


def _update_entry_from_peak(c, row: sqlite3.Row, peak_price: float) -> None:
    """Apply a fresh peak_price reading to a journal row.

    Also stamps peak_at_15min / peak_at_30min once the trade is past those
    time markers. These let us answer "do alerts peak within the first 15
    min?" — a strong signal of real momentum vs slow grind-up.
    """
    entry = row["entry_premium"]
    t1 = row["target_1_premium"]
    t2 = row["target_2_premium"]
    sl = row["stop_premium"]
    return_pct = ((peak_price - entry) / entry * 100) if entry > 0 else 0
    prev_peak = row["peak_premium"] or 0
    new_peak = max(prev_peak, peak_price)
    t1_hit = 1 if new_peak >= t1 else 0
    t2_hit = 1 if new_peak >= t2 else 0
    stop_inferred = 1 if new_peak <= sl else 0

    now = time.time()
    age_sec = now - row["captured_at"]

    # 15-min mark: stamp once when first observed past 15 min
    peak_15 = row["peak_at_15min"] if "peak_at_15min" in row.keys() else None
    if peak_15 is None and age_sec >= 15 * 60:
        peak_15 = new_peak
    # 30-min mark
    peak_30 = row["peak_at_30min"] if "peak_at_30min" in row.keys() else None
    if peak_30 is None and age_sec >= 30 * 60:
        peak_30 = new_peak

    c.execute(
        """UPDATE alert_journal
           SET peak_premium = ?, peak_return_pct = ?,
               t1_hit = ?, t2_hit = ?, stop_inferred = ?,
               peak_at_15min = COALESCE(peak_at_15min, ?),
               peak_at_30min = COALESCE(peak_at_30min, ?),
               last_checked_at = ?
           WHERE id = ?""",
        (new_peak, return_pct, t1_hit, t2_hit, stop_inferred,
         peak_15, peak_30, now, row["id"]),
    )


def update_pending_journal_entries(client, max_entries: int = 30) -> dict:
    """Refresh peak_return for every pending entry, finalize entries past window.

    Returns a dict of {checked, updated, finalized, errors} for observability.
    """
    now = time.time()
    poll_cutoff = now - MIN_POLL_GAP_SEC
    finalize_cutoff = now - TRACKING_WINDOW_SEC

    stats = {"checked": 0, "updated": 0, "finalized": 0, "errors": 0}

    with connect() as c:
        # Finalize stale entries first
        c.execute(
            """UPDATE alert_journal
               SET status = 'finalized', finalized_at = ?
               WHERE status = 'pending' AND captured_at < ?""",
            (now, finalize_cutoff),
        )
        stats["finalized"] = c.execute(
            "SELECT changes() AS n"
        ).fetchone()["n"]

        # Fetch entries to poll: pending, last checked >MIN_POLL_GAP_SEC ago (or never)
        rows = c.execute(
            """SELECT * FROM alert_journal
               WHERE status = 'pending'
               AND (last_checked_at IS NULL OR last_checked_at < ?)
               ORDER BY captured_at DESC
               LIMIT ?""",
            (poll_cutoff, max_entries),
        ).fetchall()

        # Lock hygiene (council find 2026-06-11): the finalize UPDATE above
        # opened a write transaction that the old code then held across up
        # to 30 sequential Bullflow calls — a 10-60s write lock once per
        # cycle, same sweep pathology fixed in paper_trader. Commit before
        # each network call so the lock is only held for the ms-scale writes.
        for row in rows:
            stats["checked"] += 1
            try:
                c.commit()
                pk = client.peak_return(
                    sym=row["symbol"],
                    old_price=row["entry_premium"],
                    trade_timestamp=row["captured_at"],
                )
                peak = float(pk.get("peakPriceSinceTimestamp") or 0)
                if peak > 0:
                    _update_entry_from_peak(c, row, peak)
                    stats["updated"] += 1
            except Exception as e:
                stats["errors"] += 1
                try:
                    c.rollback()
                except Exception:
                    pass
                log.debug("journal peak_return failed for %s: %s", row["symbol"], e)

    if stats["checked"] or stats["finalized"]:
        log.info("  journal: checked=%d updated=%d finalized=%d errors=%d",
                 stats["checked"], stats["updated"], stats["finalized"], stats["errors"])
    return stats


def fetch_journal(tier: Optional[str] = None, underlying: Optional[str] = None,
                   status: Optional[str] = None, limit: int = 100) -> list[dict]:
    """Fetch journal entries for the /journal page."""
    where = []
    params: list = []
    if tier:
        where.append("tier = ?")
        params.append(tier)
    if underlying:
        where.append("underlying = ?")
        params.append(underlying.upper())
    if status:
        where.append("status = ?")
        params.append(status)
    sql = "SELECT * FROM alert_journal"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY captured_at DESC LIMIT ?"
    params.append(limit)
    with connect() as c:
        rows = c.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def journal_stats(tier: Optional[str] = None) -> dict:
    """Aggregate hit-rate stats per tier (or one tier).

    Returns dict like {"mega": {n, t1_hits, t2_hits, stops, t1_rate, ...}, ...}
    """
    where = "WHERE status = 'finalized'"
    params: list = []
    if tier:
        where += " AND tier = ?"
        params.append(tier)
    with connect() as c:
        rows = c.execute(
            f"""SELECT tier, COUNT(*) AS n,
                       SUM(t1_hit) AS t1, SUM(t2_hit) AS t2,
                       SUM(stop_inferred) AS stops,
                       AVG(peak_return_pct) AS avg_peak_pct,
                       MAX(peak_return_pct) AS best_peak_pct,
                       MIN(peak_return_pct) AS worst_peak_pct
                FROM alert_journal {where}
                GROUP BY tier""",
            params,
        ).fetchall()
    out = {}
    for r in rows:
        n = r["n"] or 0
        out[r["tier"]] = {
            "n": n,
            "t1_hits": r["t1"] or 0,
            "t2_hits": r["t2"] or 0,
            "stops": r["stops"] or 0,
            "t1_rate": (r["t1"] / n) if n else 0,
            "t2_rate": (r["t2"] / n) if n else 0,
            "stop_rate": (r["stops"] / n) if n else 0,
            "avg_peak_pct": r["avg_peak_pct"] or 0,
            "best_peak_pct": r["best_peak_pct"] or 0,
            "worst_peak_pct": r["worst_peak_pct"] or 0,
        }
    return out


def journal_gex_agreement_stats() -> list[dict]:
    """Hit-rate breakdown by GEX agreement (agrees / opposes / unknown).

    The big question we want to answer: do alerts whose direction matches
    GEX positioning outperform those that fight it?
    """
    with connect() as c:
        rows = c.execute(
            """SELECT gex_agreement, COUNT(*) AS n,
                      SUM(t1_hit) AS t1, SUM(t2_hit) AS t2,
                      SUM(stop_inferred) AS stops,
                      AVG(peak_return_pct) AS avg_peak_pct
               FROM alert_journal
               WHERE status = 'finalized' AND gex_agreement IS NOT NULL
               GROUP BY gex_agreement"""
        ).fetchall()
    out = []
    for r in rows:
        n = r["n"] or 0
        out.append({
            "gex_agreement": r["gex_agreement"],
            "n": n,
            "t1_rate": (r["t1"] / n) if n else 0,
            "t2_rate": (r["t2"] / n) if n else 0,
            "stop_rate": (r["stops"] / n) if n else 0,
            "avg_peak_pct": r["avg_peak_pct"] or 0,
        })
    return out


def journal_hour_of_day_stats() -> list[dict]:
    """Hit-rate breakdown by ET hour-of-day.

    Answers: do alerts firing at certain hours perform better? Common pattern:
    early-session alerts (9:30-10:30) often have follow-through; close-zone
    alerts (15:00-16:00) have no time to work.
    """
    with connect() as c:
        rows = c.execute(
            """SELECT hour_of_day_et AS hour, COUNT(*) AS n,
                      SUM(t1_hit) AS t1,
                      AVG(peak_return_pct) AS avg_peak_pct
               FROM alert_journal
               WHERE status = 'finalized' AND hour_of_day_et IS NOT NULL
               GROUP BY hour_of_day_et
               ORDER BY hour_of_day_et"""
        ).fetchall()
    out = []
    for r in rows:
        n = r["n"] or 0
        out.append({
            "hour": r["hour"],
            "n": n,
            "t1_rate": (r["t1"] / n) if n else 0,
            "avg_peak_pct": r["avg_peak_pct"] or 0,
        })
    return out


def journal_per_ticker_stats() -> list[dict]:
    """Per-ticker × tier hit rate table for the /journal UI."""
    with connect() as c:
        rows = c.execute(
            """SELECT underlying, tier, COUNT(*) AS n,
                      SUM(t1_hit) AS t1, SUM(t2_hit) AS t2,
                      SUM(stop_inferred) AS stops,
                      AVG(peak_return_pct) AS avg_peak_pct
               FROM alert_journal
               WHERE status = 'finalized'
               GROUP BY underlying, tier
               ORDER BY underlying, tier"""
        ).fetchall()
    out = []
    for r in rows:
        n = r["n"] or 0
        out.append({
            "underlying": r["underlying"],
            "tier": r["tier"],
            "n": n,
            "t1_rate": (r["t1"] / n) if n else 0,
            "t2_rate": (r["t2"] / n) if n else 0,
            "stop_rate": (r["stops"] / n) if n else 0,
            "avg_peak_pct": r["avg_peak_pct"] or 0,
        })
    return out
