"""Management quality — how much of the ideal base-hit+runner did Mimir capture?

Pure functions (no I/O) so they unit-test without a DB. This grades Mimir's
HANDLING of a trade, separate from whether the signal was good (that's
lib/win_criteria).

The "ideal" outcome is what a PERFECT execution of Shan's base-hit+runner plan
would have realized GIVEN the actual high-water mark (`peak`) the trade reached
in its tradeable window:
  - sell half at the realistic T1 base hit (if the path reached it),
  - ride the runner half and exit it at the best price the path offered (peak).
The runner half is held from ENTRY, so its perfect P&L is (peak - entry); the
base half banks (realistic_t1 - entry). If the path never reached T1, no base
hit was available and the best the plan could do is exit everything at peak.

Because `peak` is the high reached within the managed/tradeable window (the
collector is RTH-only and stops tracking at close/expiry, with a ~60-minute
time-stop), the ideal is bounded by what was actually achievable that session —
not an overnight phantom. By construction realized <= ideal, so
total_capture_ratio is <= 1.0 (and can be negative if the trade lost).

Guard: when the ideal is tiny (< CAPTURE_MIN_IDEAL_USD — e.g. a trade stopped
out before it ever offered a base hit), the ratio is statistically meaningless
noise, so it is returned as None (excluded from averages) rather than a
giant/garbage number that would silently corrupt the scorecard.
"""
from __future__ import annotations

from typing import Optional

CAPTURE_MIN_IDEAL_USD = 10.0


def compute_ideal_outcome(*, entry, realistic_t1, realistic_t2, contracts,
                          peak) -> dict:
    """Perfect base-hit+runner P&L given the actual peak. `realistic_t2` is
    accepted for signature stability but the runner's ideal exit is the peak
    (the best the trail could theoretically achieve), so it isn't used."""
    half = (float(contracts or 0)) / 2.0
    entry = float(entry or 0)
    peak = max(float(peak or 0), entry)        # peak never below entry
    t1 = float(realistic_t1 or 0)
    if t1 > 0 and peak >= t1:
        base = (t1 - entry) * half * 100        # base hit banked at T1
        runner = (peak - entry) * half * 100    # runner half held from entry, exits at peak
    else:
        # base hit never reached — perfect plan exits everything at peak
        base = (peak - entry) * half * 100
        runner = (peak - entry) * half * 100
    return {
        "ideal_base_hit_pnl": base,
        "ideal_runner_pnl": runner,
        "ideal_outcome_pnl": base + runner,
    }


def _ratio(realized: float, ideal: Optional[float]) -> Optional[float]:
    if ideal is None or abs(ideal) < CAPTURE_MIN_IDEAL_USD:
        return None                              # too small to be meaningful
    return realized / ideal


def capture_ratios(realized_pnl: float, ideal: dict) -> dict:
    """Fraction of the ideal captured. None where the ideal is below the guard."""
    realized = float(realized_pnl or 0)
    return {
        "base_hit_captured_pct": _ratio(realized, ideal.get("ideal_base_hit_pnl")),
        "total_capture_ratio": _ratio(realized, ideal.get("ideal_outcome_pnl")),
    }
