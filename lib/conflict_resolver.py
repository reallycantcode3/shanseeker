"""Setup conflict resolution — pick ONE actionable direction per ticker.

The problem: different setup detectors look at different evidence and can
produce contradictory recommendations on the same ticker at the same time
(e.g. wall_rejection BULLISH at conf 75 AND flip_proximity BEARISH at conf 73).
Without resolution, the user is paralyzed.

Resolution rules (strict — only TRUE high-conviction signals pass):
  1. MINIMUM CONFIDENCE: top setup must be ≥ MIN_ACTIONABLE_CONF (78).
     Lower than that = "maybe trade" → suppressed.
  2. DOMINANCE GAP: if both directions have setups, the winner must beat the
     loser by ≥ DOMINANCE_GAP confidence points (10). Otherwise: CONFLICTED.
  3. CONFLICTED tickers get a marker but NO trade recommendation.

After resolution, what comes out the other side is a high-quality "act on this"
list and a separate "watch but don't trade" CONFLICTED list.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


MIN_ACTIONABLE_CONF = 78    # raised from 70 — kills "maybe" trades
DOMINANCE_GAP = 10          # winner must beat loser by this many conf points
SOFT_LIST_MIN_CONF = 70     # still surface these in a softer "watch" list


@dataclass
class ResolvedSetups:
    """The result of resolving conflicts for one ticker.

    actionable: setups that survived all gates — safe to trade
    conflicted: True if directions were too close to call (no actionable surfaced)
    suppressed: setups dropped due to insufficient gap or low conf (for display only)
    """
    ticker: str
    actionable: list = field(default_factory=list)
    conflicted: bool = False
    conflict_reason: str = ""
    suppressed: list = field(default_factory=list)
    dominant_direction: Optional[str] = None
    top_bullish_conf: int = 0
    top_bearish_conf: int = 0


def resolve_setups(setups: list, ticker: str = "") -> ResolvedSetups:
    """Filter a list of setups for ONE ticker down to actionable conviction.

    Returns ResolvedSetups with `actionable` = setups safe to recommend.
    """
    if not setups:
        return ResolvedSetups(ticker=ticker)

    # Use first setup's ticker if not provided
    if not ticker:
        ticker = setups[0].ticker

    # Bucket by direction, sort desc by confidence
    bull = sorted([s for s in setups if s.direction == "bullish"],
                  key=lambda s: -s.confidence)
    bear = sorted([s for s in setups if s.direction == "bearish"],
                  key=lambda s: -s.confidence)
    other = [s for s in setups if s.direction not in ("bullish", "bearish")]

    top_bull_conf = bull[0].confidence if bull else 0
    top_bear_conf = bear[0].confidence if bear else 0

    result = ResolvedSetups(
        ticker=ticker,
        top_bullish_conf=top_bull_conf,
        top_bearish_conf=top_bear_conf,
    )

    # Case A: only one direction has setups → straightforward, just apply min conf
    if bull and not bear:
        if top_bull_conf >= MIN_ACTIONABLE_CONF:
            result.actionable = bull
            result.dominant_direction = "bullish"
        else:
            result.suppressed = bull
            result.conflict_reason = f"Top bullish conf {top_bull_conf} < {MIN_ACTIONABLE_CONF} threshold"
        result.actionable.extend(other)
        return result

    if bear and not bull:
        if top_bear_conf >= MIN_ACTIONABLE_CONF:
            result.actionable = bear
            result.dominant_direction = "bearish"
        else:
            result.suppressed = bear
            result.conflict_reason = f"Top bearish conf {top_bear_conf} < {MIN_ACTIONABLE_CONF} threshold"
        result.actionable.extend(other)
        return result

    # Case B: both directions present → dominance check
    if bull and bear:
        gap = abs(top_bull_conf - top_bear_conf)
        winner_conf = max(top_bull_conf, top_bear_conf)

        # First gate: winner must clear the bar
        if winner_conf < MIN_ACTIONABLE_CONF:
            result.suppressed = bull + bear
            result.conflicted = True
            result.conflict_reason = (
                f"Mixed bull/bear, top conf {winner_conf} < {MIN_ACTIONABLE_CONF} — too uncertain"
            )
            return result

        # Second gate: dominance — winner must beat loser by at least DOMINANCE_GAP
        if gap < DOMINANCE_GAP:
            result.suppressed = bull + bear
            result.conflicted = True
            result.conflict_reason = (
                f"Bull {top_bull_conf} vs Bear {top_bear_conf} — gap {gap} < {DOMINANCE_GAP}, conflicted"
            )
            return result

        # Winner takes all
        if top_bull_conf > top_bear_conf:
            result.actionable = bull
            result.suppressed = bear
            result.dominant_direction = "bullish"
        else:
            result.actionable = bear
            result.suppressed = bull
            result.dominant_direction = "bearish"
        result.actionable.extend(other)
        return result

    # Only neutral/other-direction setups
    result.actionable = other
    return result
