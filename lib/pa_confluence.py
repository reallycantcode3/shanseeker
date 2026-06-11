"""Price-action confluence scorer — does a flow alert fire when the GEX setup agrees?

For each alert in a backtest, we look up the nearest GEX snapshot (must be within
15 min) and check whether the alert's direction aligns with a high-conviction
GEX-derived setup at that moment. Confluence rate = % of alerts that fired during
genuine GEX-aligned moments.

A high confluence rate means the alert config is firing during the RIGHT moments,
not just any moment. This is the signal we ultimately want to maximize.

Limitations (v1):
  - Only checks GEX-derived signals (regime, wall position, flip distance).
  - Does NOT include chart-derived setups (rejection candles, failed breaks).
    Adding those requires a chart-replay engine we'll build in Phase D.
  - Skips alerts where the nearest snapshot is >15 min stale.

Even with these limits, GEX-only confluence is a meaningful filter — alerts that
fire when GEX agrees with direction historically outperform random-time alerts.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from .analyzer import analyze, GexAnalysis
from .backtest import AlertOutcome
from .snapshots import snapshot_at_or_before
from .alert_lab import ConfigResult

log = logging.getLogger("pa_confluence")

# Max staleness — snapshots older than this are skipped (no confluence call)
MAX_SNAPSHOT_AGE_SEC = 15 * 60   # 15 min

# Proximity thresholds for "near" a wall/flip in PA-confluence terms
WALL_NEAR_PCT = 1.5    # within 1.5% of a wall counts as "near"
FLIP_NEAR_PCT = 1.5


def gex_supports_direction(a: GexAnalysis, is_call: bool) -> tuple[bool, str]:
    """Return (supported, reason). True if GEX context agrees with the alert direction."""
    spot = a.spot_price
    if spot <= 0:
        return False, "no spot"

    direction_label = "bullish (call)" if is_call else "bearish (put)"

    # 1. Pin-magnet confluence: positive regime + biggest +GEX wall in alert direction
    if a.regime == "positive" and a.max_pos_wall:
        wall_above = a.max_pos_wall.strike > spot
        if is_call and wall_above:
            dist = a.max_pos_wall.distance_pct
            if 0 < dist <= 3.0:
                return True, f"+GEX magnet ${a.max_pos_wall.strike:.2f} above spot ({dist:+.1f}%)"
        if not is_call and not wall_above:
            dist = a.max_pos_wall.distance_pct
            if -3.0 <= dist < 0:
                return True, f"+GEX magnet ${a.max_pos_wall.strike:.2f} below spot ({dist:+.1f}%)"

    # 2. Flip recovery / flip risk
    if a.gamma_flip and a.flip_distance_pct is not None:
        flip_d = a.flip_distance_pct
        if a.regime == "negative" and is_call and 0 < flip_d <= FLIP_NEAR_PCT:
            return True, f"neg regime + flip ${a.gamma_flip:.2f} above ({flip_d:+.2f}%) — recovery in play"
        if a.regime == "positive" and not is_call and -FLIP_NEAR_PCT <= flip_d < 0:
            return True, f"pos regime + flip ${a.gamma_flip:.2f} below ({flip_d:+.2f}%) — breakdown risk"

    # 3. Air-pocket reversal: negative regime + price near a put wall (call alert = bounce)
    if a.regime == "negative" and is_call and a.max_neg_wall:
        if a.max_neg_wall.strike <= spot:
            dist_pct = (a.max_neg_wall.strike - spot) / spot * 100
            if abs(dist_pct) <= WALL_NEAR_PCT:
                return True, f"neg regime + price testing put wall ${a.max_neg_wall.strike:.2f} ({dist_pct:+.1f}%)"

    # 4. Acceleration: negative regime + alert direction matches dealer bias
    if a.regime == "negative":
        if not is_call and a.dealer_bias == "bearish":
            return True, f"neg regime + dealer bias bearish — sell amplification matches put"
        # Bullish in neg regime → only via flip/wall logic above

    return False, f"GEX context does not align with {direction_label}"


def score_confluence(results: list[ConfigResult], dated_outcomes_by_config: dict[str, list[tuple[str, AlertOutcome]]]) -> list[ConfigResult]:
    """Mutate each ConfigResult in place with confluence_count and confluence_rate.

    Args:
        results: list of ConfigResult to enrich
        dated_outcomes_by_config: map of config_name → list of (date, AlertOutcome) that matched

    For each matched alert, we look up the nearest snapshot in our DB at the
    alert's timestamp, run GEX analysis, and check direction confluence.
    """
    for result in results:
        matched = dated_outcomes_by_config.get(result.config_name, [])
        confluence_count = 0
        checked = 0
        for date_str, outcome in matched:
            ts = outcome.timestamp
            if not ts:
                continue
            snap = snapshot_at_or_before(outcome.underlying, ts)
            if snap is None:
                continue
            # Staleness check — parse snap.as_of (ISO) and compare to alert ts
            try:
                snap_ts = datetime.fromisoformat(snap.as_of.replace("Z", "+00:00")).timestamp()
                if ts - snap_ts > MAX_SNAPSHOT_AGE_SEC:
                    continue
            except (ValueError, AttributeError):
                continue
            checked += 1
            a = analyze(snap)
            supported, _reason = gex_supports_direction(a, outcome.is_call)
            if supported:
                confluence_count += 1

        result.pa_confluence_count = confluence_count
        result.pa_confluence_rate = (confluence_count / checked) if checked else 0.0
        # Boost composite score with confluence — alerts that also align with GEX get a 1.5x bonus
        # at 100% confluence, scaling linearly. Configs with no checkable data are not penalized.
        if checked > 0:
            confluence_multiplier = 1.0 + (0.5 * result.pa_confluence_rate)
            result.composite_score = result.composite_score * confluence_multiplier

    # Re-sort by updated composite score
    results.sort(key=lambda r: -r.composite_score)
    return results
