"""Edge Gate — the expectancy governor.

This is the discipline layer. It turns the /edge measurements into a verdict on
every (setup_type, direction): is this signal allowed to be ACTIONABLE, or is it
still gathering evidence, or has it proven itself a loser?

The whole tool is reoriented around this single question. We keep COLLECTING
data on everything (so a signal can prove itself over time), but we only ACT on
signals that have demonstrated positive expectancy with a real sample.

Grades:
  PROVEN     — n≥30, win-rate lower-bound ≥ 0.50, MFE:MAE ≥ 1.1.
               Allowed to fire alerts, paper-trade, and appear on /today.
  SUPPRESSED — enough data (n≥20) to know it's negative-expectancy
               (MFE:MAE < 1.0). Hidden from actionable surfaces.
               Example: flip_proximity (89% win but +0.23/−0.55 = ratio 0.42).
  WATCH      — everything else: small sample, borderline, or unmeasured.
               Visible as "gathering evidence," not actionable.

The lesson baked in here: WIN RATE ≠ EDGE. flip_proximity wins 89% of the time
and loses money. The gate ranks by expectancy (win_rate_lb × MFE:MAE), not win
rate, so high-win-rate-negative-expectancy traps get suppressed.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

from .edge_report import daytrade_setup_edge, tracked_signal_edge


# ---- thresholds (strict mode, per user choice 2026-05-20) ----
# Gate is EXPECTANCY-first, not win-rate-first. We learned the hard way that
# win rate lies: flip_proximity wins 68% but has MFE:MAE 0.90 (loses more than
# it wins), while pin_magnet bearish wins 62% with MFE:MAE 1.24 (real edge).
# So PROVEN requires (a) a real sample, (b) positive payoff asymmetry
# (MFE:MAE ≥ 1.1 — wins bigger than losses), and (c) a combined expectancy
# score (win_rate_lb × MFE:MAE) clearing a bar. No standalone win-rate floor.
PROVEN_MIN_N = 30
PROVEN_MIN_RATIO = 1.10
PROVEN_MIN_EXPECTANCY = 0.55   # win_rate_lb × min(MFE:MAE, 3)

SUPPRESS_MIN_N = 20          # need this much data before we condemn a signal
SUPPRESS_MAX_RATIO = 1.00    # MFE:MAE below this with enough n → suppressed

# A signal whose excursion is essentially zero in BOTH directions isn't a
# negative-expectancy loser — it's unmeasured (tracking gap). Treat as WATCH.
UNMEASURED_EPS = 0.05

_CACHE_TTL = 600             # 10 minutes
_cache: dict = {"at": 0.0, "grades": {}}


@dataclass
class EdgeGrade:
    grade: str                 # 'PROVEN' | 'WATCH' | 'SUPPRESSED'
    expectancy: float          # ranking score: win_rate_lb × min(ratio, 3)
    reason: str
    n: int
    win_rate: float
    win_rate_lb: float
    mfe_mae_ratio: Optional[float]

    @property
    def actionable(self) -> bool:
        return self.grade == "PROVEN"


def _expectancy_score(win_rate_lb: float, ratio: Optional[float]) -> float:
    r = ratio if ratio is not None else 0.5
    return win_rate_lb * min(r, 3.0)


def _grade_row(row: dict) -> EdgeGrade:
    """Classify one edge-report row into a grade."""
    n = row.get("n", 0)
    win_lb = row.get("win_rate_lb", 0.0)
    win = row.get("win_rate", 0.0)
    ratio = row.get("mfe_mae_ratio")
    avg_mfe = row.get("avg_mfe") or 0.0
    avg_mae = row.get("avg_mae")

    score = _expectancy_score(win_lb, ratio)

    # Unmeasured guard: excursion never populated → can't judge, keep watching.
    if abs(avg_mfe) < UNMEASURED_EPS and (avg_mae is None or abs(avg_mae) < UNMEASURED_EPS):
        return EdgeGrade("WATCH", score,
                         f"unmeasured excursion (n={n}) — tracking gap",
                         n, win, win_lb, ratio)

    # PROVEN — real sample + positive payoff asymmetry + expectancy bar
    if (n >= PROVEN_MIN_N and ratio is not None and ratio >= PROVEN_MIN_RATIO
            and score >= PROVEN_MIN_EXPECTANCY):
        return EdgeGrade("PROVEN", score,
                         f"n={n}, {win*100:.0f}% win, MFE:MAE {ratio:.2f}, expectancy {score:.2f}",
                         n, win, win_lb, ratio)

    # SUPPRESSED — enough data to know it's negative expectancy
    if n >= SUPPRESS_MIN_N and ratio is not None and ratio < SUPPRESS_MAX_RATIO:
        return EdgeGrade("SUPPRESSED", score,
                         f"negative expectancy: {win*100:.0f}% win but MFE:MAE {ratio:.2f} (n={n})",
                         n, win, win_lb, ratio)

    # WATCH — everything else (small sample / borderline)
    return EdgeGrade("WATCH", score,
                     f"gathering evidence (n={n}, MFE:MAE {ratio:.2f})" if ratio
                     else f"gathering evidence (n={n})",
                     n, win, win_lb, ratio)


def _compute_grades() -> dict:
    """Build {(signal_key, setup_type, direction): EdgeGrade} for all signals."""
    grades: dict = {}
    # Day-trade setups (the actionable watchlist signals)
    for row in daytrade_setup_edge():
        key = ("daytrade_setup", row["subtype"], row.get("direction"))
        grades[key] = _grade_row(row)
    # Swing setups (tracked but typically WATCH until they accumulate)
    for row in tracked_signal_edge("swing_setup"):
        key = ("swing_setup", row["subtype"], row.get("direction"))
        grades[key] = _grade_row(row)
    return grades


def all_grades(force: bool = False) -> dict:
    """Cached grade map. Recomputes every _CACHE_TTL seconds."""
    now = time.time()
    if force or (now - _cache["at"]) > _CACHE_TTL:
        _cache["grades"] = _compute_grades()
        _cache["at"] = now
    return _cache["grades"]


def grade(setup_type: str, direction: Optional[str] = None,
          signal_type: str = "daytrade_setup") -> EdgeGrade:
    """Grade a (setup_type, direction). Falls back to WATCH when we have no data
    yet — an unproven signal is never actionable, but it's not condemned either.
    """
    grades = all_grades()
    key = (signal_type, setup_type, direction)
    if key in grades:
        return grades[key]
    # Try direction-agnostic match (some callers may not pass direction)
    for (st, stype, d), g in grades.items():
        if st == signal_type and stype == setup_type and direction is None:
            return g
    return EdgeGrade("WATCH", 0.0, "no forward data yet", 0, 0.0, 0.0, None)


def is_actionable(setup_type: str, direction: Optional[str] = None,
                  signal_type: str = "daytrade_setup") -> bool:
    """Strict gate: only PROVEN signals are allowed to act."""
    return grade(setup_type, direction, signal_type).actionable


def proven_signals(signal_type: str = "daytrade_setup") -> list[tuple]:
    """Return [(setup_type, direction, EdgeGrade), ...] for all PROVEN signals,
    ranked by expectancy (best first)."""
    out = []
    for (st, stype, d), g in all_grades().items():
        if st == signal_type and g.grade == "PROVEN":
            out.append((stype, d, g))
    out.sort(key=lambda x: -x[2].expectancy)
    return out
