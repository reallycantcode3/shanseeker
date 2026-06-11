"""Charm-acceleration timing modifiers.

Per deep-research finding #6 (high confidence, unanimous verification):
charm (∂Δ/∂t) accelerates non-linearly into expiration, producing
predictable late-day dealer re-hedging — pinning pressure into the close
in positive gamma, trend acceleration in negative gamma. Effect
concentrates around monthly/quarterly OPEX where OI clusters.

Actionable timing rule (Natenberg + practitioner corroboration):
weight charm-driven signals in the final 90 minutes of expiration
sessions and in the last 2-3 trading days before monthly/quarterly OPEX.

This module exports a single pure function `charm_acceleration_factor`
that returns a multiplier in [1.0, 1.4] for the current moment. Setup
scorers apply it to the GEX component score so charm windows boost the
weight of GEX-driven signals without inflating raw confidence outside
those windows.

Multipliers:
    1.00 — baseline (no special timing pressure)
    1.20 — final 90 min of any RTH session (intraday charm)
    1.30 — final 90 min of a Friday (weekly options expire)
    1.40 — final 90 min of monthly/quarterly OPEX (3rd Friday)

Outside RTH the factor is 1.0 — overnight has no charm pressure to apply.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Optional
import zoneinfo

ET = zoneinfo.ZoneInfo("America/New_York")

# RTH boundaries
_RTH_OPEN = time(9, 30)
_RTH_CLOSE = time(16, 0)
# Final-90-minutes window starts at 14:30 ET
_FINAL_90_START = time(14, 30)


def _is_rth(dt: datetime) -> bool:
    if dt.weekday() >= 5:
        return False
    return _RTH_OPEN <= dt.time() < _RTH_CLOSE


def _is_final_90(dt: datetime) -> bool:
    if not _is_rth(dt):
        return False
    return _FINAL_90_START <= dt.time() < _RTH_CLOSE


def _is_friday(dt: datetime) -> bool:
    return dt.weekday() == 4


def _is_third_friday(dt: datetime) -> bool:
    """Monthly OPEX = third Friday of the month."""
    if not _is_friday(dt):
        return False
    # 3rd Friday means day-of-month between 15-21
    return 15 <= dt.day <= 21


def _is_quarterly_opex(dt: datetime) -> bool:
    """Quarterly OPEX = third Friday of March/June/September/December."""
    return _is_third_friday(dt) and dt.month in (3, 6, 9, 12)


def charm_acceleration_factor(now: Optional[datetime] = None) -> float:
    """Multiplier in [1.0, 1.4] reflecting current charm-driven pressure.

    Apply to GEX-component scores in setup detectors so confidence rises
    when dealer re-hedging is mechanically expected (final 90 min, OPEX
    weeks) and stays neutral otherwise.

    Pure function of time — no side effects, safe to call per-cycle.
    """
    if now is None:
        now = datetime.now(ET)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=ET)
    else:
        now = now.astimezone(ET)

    if not _is_final_90(now):
        # Pre-OPEX days (Mon-Wed of OPEX week) get a small boost too: dealer
        # positioning around the cluster starts adjusting earlier.
        if _opex_week_pre_boost(now):
            return 1.10
        return 1.0

    if _is_quarterly_opex(now):
        return 1.4
    if _is_third_friday(now):
        return 1.4  # monthly OPEX matches quarterly bump in our scoring
    if _is_friday(now):
        return 1.3
    return 1.2


def _opex_week_pre_boost(now: datetime) -> bool:
    """True on Mon/Tue/Wed of monthly OPEX week (week containing 3rd Friday).

    Practitioner heuristic: dealer charm-driven repositioning around major OI
    clusters starts 2-3 days before the actual expiry. Tiny boost (+10%)
    captures that without overcommitting.
    """
    if now.weekday() > 2:  # Mon=0, Tue=1, Wed=2
        return False
    # Find this week's Friday
    days_to_fri = 4 - now.weekday()
    fri = now + timedelta(days=days_to_fri)
    return _is_third_friday(fri)


def charm_window_label(now: Optional[datetime] = None) -> str:
    """Human-readable description of the current charm window for UI/logs."""
    if now is None:
        now = datetime.now(ET)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=ET)
    else:
        now = now.astimezone(ET)

    if _is_quarterly_opex(now) and _is_final_90(now):
        return "Quarterly OPEX final 90 min"
    if _is_third_friday(now) and _is_final_90(now):
        return "Monthly OPEX final 90 min"
    if _is_friday(now) and _is_final_90(now):
        return "Friday final 90 min (weekly expiry)"
    if _is_final_90(now):
        return "RTH final 90 min"
    if _opex_week_pre_boost(now):
        return "OPEX week, pre-expiry day"
    return "Baseline (no charm boost)"
