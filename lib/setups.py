"""Setup detection — pin break, wall rejection, magnetic pull, gamma squeeze.

A Setup is a structured trade idea that combines:
  - GEX positioning (where the dealer hedging pressure exists)
  - Price location (where we are vs that pressure)
  - Flow confirmation (smart money betting in that direction)
  - Dynamics (is the positioning growing or fading)

Each setup is tagged with:
  - direction: bullish / bearish
  - horizon: 0dte, week, swing
  - confidence: 0..100
  - reasoning: human-readable thesis
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .analyzer import (
    GexAnalysis, GammaWall, GexDynamics, MultiWindowDynamics,
    WallComposition, StrikeExpDelta,
)


@dataclass
class Setup:
    ticker: str
    setup_type: str       # 'pin_magnet', 'wall_rejection', 'wall_break', 'gamma_squeeze', 'flip_proximity'
    direction: str        # 'bullish' or 'bearish'
    horizon: str          # '0dte', 'weekly', 'swing'
    confidence: int       # 0..100 — CALIBRATED score after detect_setups() runs
    target_strike: Optional[float]
    spot_price: float
    thesis: str           # one-line setup description
    reasons: list[str] = field(default_factory=list)
    flow_count: int = 0
    bullish_flow_premium: float = 0.0
    bearish_flow_premium: float = 0.0
    dynamics_note: str = ""
    raw_confidence: int = 0     # what the detector originally produced (pre-calibration)
    calibration_note: str = ""  # human-readable breakdown ("raw 88 -> 95 (NVDA +10, ...)")
    detector_score: int = 0     # B4: the old summed detector score, kept for the record only
    checklist: dict = field(default_factory=dict)   # B4: evidence-family votes
    plan: dict = field(default_factory=dict)        # B2: entry/stop/T1/R:R/gate


# Thresholds — tune over time
PROXIMITY_PCT = 1.5          # within X% of a wall is "near"
TIGHT_PROXIMITY_PCT = 0.5    # within X% is "at" the wall

# Squeeze ceiling — per Cboe primary research (2024). Maximum OMM gamma impact
# on daily realized vol is +3.3pp; on 30-min vol +6.4pp. A pure squeeze read
# (negative regime + growing GEX + matching flow) is a B-grade signal at best;
# A+ trades require independent confluence (calibration adds those on top).
# Originally the detector could produce raw 75 + calibration → 95; we now hard-
# cap the DETECTOR output at 75 so the calibrated max is more honest (≤ ~90).
GAMMA_SQUEEZE_CONF_CEILING = 75
MIN_WALL_GEX = 5e7           # minimum |net_gex| to be a meaningful wall
FLOW_CONFIRMATION_MIN = 2    # at least N aligned alerts to boost confidence


def _near(spot: float, strike: float, pct: float) -> bool:
    if spot <= 0:
        return False
    return abs(strike - spot) / spot * 100 <= pct


def detect_setups(
    analysis: GexAnalysis,
    dynamics: Optional[GexDynamics] = None,
    recent_alerts: Optional[list[dict]] = None,
    multi: Optional[MultiWindowDynamics] = None,
    wall_compositions: Optional[dict[float, WallComposition]] = None,
    per_exp_deltas: Optional[list[StrikeExpDelta]] = None,
    chart_read=None,
) -> list[Setup]:
    """Run all setup detectors and return a list of candidate setups.

    `wall_compositions` — map of strike → WallComposition for the major walls.
        Setups use this to ASSIGN horizon based on where the wall's GEX lives
        across expirations (not just how close to spot it is).
    `per_exp_deltas` — per-(strike,expiration) deltas. Used to detect when a
        wall is growing IN TODAY'S EXP specifically (huge 0DTE intraday signal).
    `chart_read` — optional ChartRead so setups can boost confidence when a
        target strike sits within 0.5% of 100EMA or 200EMA.
    """
    out: list[Setup] = []
    # Resolve which dynamics flavor to use per setup type
    intraday = multi.intraday if multi else dynamics
    swing = multi.swing if multi else None
    wc = wall_compositions or {}
    ped = per_exp_deltas or []
    # B1 (2026-12-01): GEX confirms or vetoes, it does not trigger.
    # pin_magnet, gamma_squeeze and flip_proximity no longer emit signals
    # (GEX nodes feed every plan's stop/target instead, lib/signal_plan.py).
    out.extend(_detect_wall_rejection(analysis, intraday, recent_alerts, wc, ped, chart_read))
    out.extend(_detect_negative_gex_reversal(analysis, recent_alerts, chart_read))
    out.extend(_detect_level_rejection(analysis, recent_alerts, chart_read))
    out.extend(_detect_failed_break(analysis, recent_alerts, chart_read))
    # WEEKLY FOCUS — swing_accumulation skipped (snapshots are filtered to ≤7 DTE,
    # so multi-day accumulation in long-dated strikes isn't visible). Re-enable
    # for a future swing-only view.
    # out.extend(_detect_swing_accumulation(analysis, swing, recent_alerts, chart_read))
    # Apply empirical CALIBRATION before dedupe — so dedupe picks the highest
    # calibrated (not the highest raw, which can be a TSLA 13ET alert that the
    # data says is a coin flip). See lib/confidence_calibration.py for the
    # offsets and analyze_alerts.py for the data they're derived from.
    from .confidence_calibration import calibrate, calibration_note
    # Pull GEX dealer bias + chart trend so the calibrator can penalize setups
    # whose direction fights either of them. Both are optional — None safely
    # results in no offset.
    dealer_bias = getattr(analysis, "dealer_bias", None) if analysis is not None else None
    trend_direction = None
    if chart_read is not None:
        t = getattr(chart_read, "trend", None)
        if t in ("bullish", "bearish"):
            trend_direction = t

    # Dealer-regime context — IV direction × GEX sign. Computed once per cycle
    # (the inner functions cache so it's cheap to call). Passed to calibrate()
    # for empirically-validated regime offsets and surfaced on each Setup for
    # the AI gate context.
    iv_regime = None
    gex_sign = None
    try:
        from .dealer_regime import current_iv_regime, delta_sign_from_gex
        iv_regime = current_iv_regime()
        gex_sign = delta_sign_from_gex(getattr(analysis, "total_net_gex", None))
    except Exception:
        pass
    # Charm-acceleration boost (added 2026-06-08, per deep-research #6) —
    # applied to GEX-DRIVEN setups only, not chart/level setups. In the
    # final 90 min and around OPEX, dealer charm-driven re-hedging predictably
    # accelerates the setup's underlying mechanic. We multiply the raw score
    # before calibration, capped per setup type, so calibration still has
    # the dominant say on what fires.
    GEX_DRIVEN_TYPES = {"pin_magnet", "wall_rejection", "wall_break",
                         "gamma_squeeze", "flip_proximity",
                         "negative_gex_reversal"}
    try:
        from .timing import charm_acceleration_factor
        cf = 1.0  # A5 (2026-12-01): charm score multiplier removed
    except Exception:
        cf = 1.0
    # B1/B3/B4 (2026-12-01): every setup is scored by the evidence checklist,
    # not by summed detector points (flow is one vote, never the margin).
    # wall_rejection must show a closed-bar rejection candle in its direction.
    from .signal_plan import checklist as _checklist, checklist_line as _cl_line
    _last = (getattr(chart_read, "last_candle_state", "") or "").lower() if chart_read is not None else ""
    _kept = []
    for s in out:
        if s.setup_type == "wall_rejection":
            need = "rejection_top" if s.direction == "bearish" else "rejection_bottom"
            if _last != need:
                continue
        s.detector_score = s.confidence
        s.checklist = _checklist(s.setup_type, s.direction, s.spot_price, analysis,
                                 chart_read, recent_alerts)
        s.confidence = s.checklist["confidence"]
        s.reasons = [_cl_line(s.checklist)] + list(s.reasons or [])
        _kept.append(s)
    out = _kept
    for s in out:
        s.raw_confidence = s.confidence
        if cf > 1.0 and s.setup_type in GEX_DRIVEN_TYPES:
            s.confidence = min(100, int(s.confidence * cf))
        cal, breakdown = calibrate(
            raw_confidence=s.confidence,
            setup_type=s.setup_type,
            direction=s.direction,
            ticker=s.ticker,
            vanna_agreement=None,  # vanna is tagged AFTER firing; recalibrated then
            dealer_bias=dealer_bias,
            trend_direction=trend_direction,
            iv_regime=iv_regime,
            gex_sign=gex_sign,
        )
        s.confidence = cal
        s.calibration_note = calibration_note(breakdown)

    # de-dupe by (type, direction, target) keeping highest CALIBRATED confidence
    seen: dict = {}
    for s in out:
        k = (s.setup_type, s.direction, s.target_strike)
        if k not in seen or s.confidence > seen[k].confidence:
            seen[k] = s
    return sorted(seen.values(), key=lambda s: s.confidence, reverse=True)


# ---------- LEVEL REJECTION (day-trader reversal at any key level) ----------

def _detect_level_rejection(a: GexAnalysis, alerts: Optional[list[dict]],
                            chart_read=None) -> list[Setup]:
    """Rejection at a key level = high-conviction reversal signal.

    Fires when ALL of:
      1. Spot is within 25 bps of at least one key level (VWAP, PDH/PDL, EMAs,
         γ flip, +/-GEX wall, etc.)
      2. The last 5-minute candle is a rejection_top or rejection_bottom
      3. Direction matches (rejection_top + level above → bearish fade;
         rejection_bottom + level below → bullish bounce)

    Confidence:
      - base 65
      - +12 if multiple levels stack within 25 bps (confluence)
      - +8 if RIGHT at the level (≤10 bps)
      - +flow alignment via _flow_summary
      - +volume-confirmation bonus if volume_state == 'heavy'
    """
    if chart_read is None:
        return []
    last_candle = (chart_read.last_candle_state or "").lower()
    if last_candle not in ("rejection_top", "rejection_bottom"):
        return []

    # Lazy import — keep setups.py importable without the key_levels module
    from .key_levels import build_key_levels, near_levels

    levels = build_key_levels(a, chart_read)
    near = near_levels(levels, max_bps=25)
    if not near:
        return []

    # Direction implied by candle:
    #   rejection_top  = price wicked UP then closed down → BEARISH fade
    #   rejection_bottom = price wicked DOWN then closed up → BULLISH bounce
    direction = "bearish" if last_candle == "rejection_top" else "bullish"

    # The level being rejected from must be on the correct side of spot:
    #   bearish rejection requires a RESISTANCE level (above or at spot)
    #   bullish rejection requires a SUPPORT level (below or at spot)
    candidates = [l for l in near if
                  (direction == "bearish" and l.dist_bps >= -5) or
                  (direction == "bullish" and l.dist_bps <= 5)]
    # B5 (2026-12-01): the closed rejection bar must actually TOUCH the level
    # (within 5 bps) and CLOSE back on the trade side of it.
    hi = getattr(chart_read, "last_bar_high", None)
    lo = getattr(chart_read, "last_bar_low", None)
    cl = getattr(chart_read, "last_bar_close", None)
    if hi is None or lo is None or cl is None:
        return []
    if direction == "bearish":
        candidates = [l for l in candidates if hi >= l.price * (1 - 0.0005) and cl < l.price]
    else:
        candidates = [l for l in candidates if lo <= l.price * (1 + 0.0005) and cl > l.price]
    if not candidates:
        return []
    primary = min(candidates, key=lambda l: abs(l.dist_bps))

    # Score
    score = 65
    reasons = [
        f"5m {last_candle.replace('_', ' ')} at {primary.name} ${primary.price:.2f} "
        f"({primary.dist_bps:+d} bps)",
        f"Direction: {direction.upper()} (fade {'into' if direction == 'bearish' else 'off'} the level)",
    ]
    # PREMIUM-tier levels (PDH/PDL/PMH/PML/walls/VWAP) get extra weight — they hold more often.
    if primary.tier == "premium":
        score += 10
        reasons.append(f"⭐ Premium-tier level — {primary.name} historically respected")
    if len(near) >= 2:
        score += 12
        others = [l.name for l in near if l is not primary][:3]
        reasons.append(f"Confluence: {len(near)} levels within 25 bps "
                       f"({', '.join(others) if others else ''})")
    # Premium-tier confluence (e.g. PDH + Call wall stacked) is the gold-standard
    premium_near = [l for l in near if l.tier == "premium"]
    if len(premium_near) >= 2:
        score += 8
        reasons.append(f"💎 {len(premium_near)} premium-tier levels stacked")
    if abs(primary.dist_bps) <= 10:
        score += 8
        reasons.append("Spot pinned at the level (≤10 bps)")
    # Volume confirmation
    if getattr(chart_read, "volume_state", "") == "heavy":
        score += 5
        reasons.append("Heavy volume on the rejection candle")
    # VWAP context
    vwap_pos = getattr(chart_read, "vwap_position", "") or ""
    if direction == "bullish" and vwap_pos == "above":
        score += 3
        reasons.append("Above VWAP — bullish session context")
    elif direction == "bearish" and vwap_pos == "below":
        score += 3
        reasons.append("Below VWAP — bearish session context")
    # Flow alignment
    flow = _flow_summary(alerts, direction)
    if flow["aligned_score"] >= 1.5:
        score += min(15, int(flow["aligned_score"] * 4))
        gtag = f" · {flow['grenade_count']}💥" if flow["grenade_count"] else ""
        reasons.append(f"Flow agrees: {flow['aligned_count']} {direction} alerts "
                       f"(qscore {flow['aligned_score']:.1f}{gtag})")

    # A2-2 (2026-12-01): the target is the NEXT key level in the trade
    # direction (beyond the rejected cluster), not the rejected level itself,
    # which sits behind the entry and graded every fire as an instant "hit".
    if direction == "bearish":
        ahead = [l for l in levels if l.dist_bps <= -25]
        target_level = max(ahead, key=lambda l: l.dist_bps) if ahead else None
    else:
        ahead = [l for l in levels if l.dist_bps >= 25]
        target_level = min(ahead, key=lambda l: l.dist_bps) if ahead else None
    if target_level is None:
        return []   # no level to aim at = no trade
    reasons.append(f"Target: next level {target_level.name} ${target_level.price:.2f}")

    # Cap and emit. Horizon is intraday — rejection plays are 0DTE or this-week.
    horizon = "0dte" if abs(primary.dist_bps) <= 15 else "weekly"
    thesis = (f"{a.ticker} REJECTION {direction.upper()} at {primary.name} "
              f"${primary.price:.2f} — fade the touch")

    return [Setup(
        ticker=a.ticker,
        setup_type="level_rejection",
        direction=direction,
        horizon=horizon,
        confidence=min(100, score),
        target_strike=target_level.price,
        spot_price=a.spot_price,
        thesis=thesis,
        reasons=reasons,
        flow_count=flow["total_count"],
        bullish_flow_premium=flow["bullish_premium"],
        bearish_flow_premium=flow["bearish_premium"],
        dynamics_note=f"level={primary.category}",
    )]


# ---------- NEGATIVE GEX REVERSAL (dealer amplification of bounce/rejection) ----------

def _detect_negative_gex_reversal(a: GexAnalysis, alerts: Optional[list[dict]],
                                   chart_read=None) -> list[Setup]:
    """Reversal in a negative gamma regime — dealer amplification works BOTH ways.

    In negative GEX, dealers are SHORT gamma: their hedging AMPLIFIES all moves.
    This creates two high-conviction reversal scenarios:

      BULLISH — rejection_bottom near a put wall or air pocket bottom:
        Dealers must re-hedge upward as price bounces → they BUY, amplifying the move.
        Target: gamma flip (regime recovery) or nearest +GEX call wall above.

      BEARISH — rejection_top at a call wall in negative GEX:
        Price failed to reclaim positive territory → falls back into the air pocket.
        Dealers re-hedge DOWNWARD → sell pressure amplified.
        Target: next negative wall below or gamma flip below spot.

    Both scenarios are higher velocity than positive-regime setups because dealers
    chase the move rather than fighting it.
    """
    if a.regime != "negative" or chart_read is None or a.spot_price <= 0:
        return []

    last_candle = (chart_read.last_candle_state or "").lower()
    if last_candle not in ("rejection_top", "rejection_bottom"):
        return []

    spot = a.spot_price
    out: list[Setup] = []

    def _wall_near(walls, max_pct=0.75):
        return next((w for w in walls if abs(w.strike - spot) / spot * 100 <= max_pct), None)

    # ---- BULLISH: rejection_bottom near a put wall / air pocket low ----
    if last_candle == "rejection_bottom":
        put_walls = [w for w in a.walls_below if w.net_gex < 0]
        near_wall = _wall_near(put_walls)
        if near_wall is None and a.max_neg_wall and a.max_neg_wall.strike <= spot:
            if abs(a.max_neg_wall.strike - spot) / spot * 100 <= 0.75:
                near_wall = a.max_neg_wall

        score = 62
        reasons = [
            f"Negative gamma regime ({a.regime_strength}) — dealers SHORT gamma, amplify ALL moves",
            "rejection_bottom candle: dealers must re-hedge UPWARD → bounce amplified by dealer buying",
        ]
        if near_wall:
            score += 15
            reasons.append(
                f"Bounce from put wall ${near_wall.strike:.2f} "
                f"({near_wall.net_gex/1e9:.2f}B) — air pocket zone tested and held"
            )

        # Target: gamma flip is ideal (crossing it restores positive regime)
        target_strike = None
        if a.gamma_flip and a.gamma_flip > spot:
            flip_dist_pct = (a.gamma_flip - spot) / spot * 100
            target_strike = a.gamma_flip
            if flip_dist_pct <= 1.5:
                score += 12
                reasons.append(
                    f"Gamma flip ${a.gamma_flip:.2f} only {flip_dist_pct:.1f}% away — "
                    f"crossing it restores POSITIVE regime (dealers flip to dampening)"
                )
            else:
                reasons.append(
                    f"Target: gamma flip ${a.gamma_flip:.2f} ({flip_dist_pct:.1f}% up) — regime recovery"
                )
        else:
            pos_above = [w for w in a.walls_above if w.net_gex > 0]
            if pos_above:
                tw = min(pos_above, key=lambda w: w.distance_pct)
                target_strike = tw.strike
                reasons.append(f"Target: +GEX call wall ${tw.strike:.2f} ({tw.distance_pct:.1f}%)")

        if a.regime_strength in ("strong", "extreme"):
            score += 8
            reasons.append("Strong negative regime — dealer amplification effect more powerful")

        if getattr(chart_read, "volume_state", "") == "heavy":
            score += 5
            reasons.append("Heavy volume on the bounce candle")
        if getattr(chart_read, "rsi_state", "") == "oversold":
            score += 5
            reasons.append("RSI oversold — exhaustion + reversal setup")

        flow = _flow_summary(alerts, "bullish")
        if flow["aligned_score"] >= 1.5:
            score += min(15, int(flow["aligned_score"] * 4))
            gtag = f" · {flow['grenade_count']}💥" if flow["grenade_count"] else ""
            reasons.append(
                f"Bullish flow confirms: {flow['aligned_count']} alerts "
                f"(qscore {flow['aligned_score']:.1f}{gtag})"
            )

        if score >= 65:
            out.append(Setup(
                ticker=a.ticker,
                setup_type="neg_gex_reversal",
                direction="bullish",
                horizon="0dte",
                confidence=min(100, score),
                target_strike=target_strike,
                spot_price=spot,
                thesis=f"{a.ticker} NEG-GEX BOUNCE — dealer amplification of reversal upward",
                reasons=reasons,
                flow_count=flow["total_count"],
                bullish_flow_premium=flow["bullish_premium"],
                bearish_flow_premium=flow["bearish_premium"],
                dynamics_note=f"neg_gex({a.regime_strength})",
            ))

    # ---- BEARISH: rejection_top at call wall, falling back into negative GEX ----
    if last_candle == "rejection_top":
        pos_walls_above = [w for w in a.walls_above if w.net_gex > 0]
        near_wall = _wall_near(pos_walls_above)
        if near_wall is None:
            return out  # bearish case requires being at a positive call wall

        score = 62
        reasons = [
            f"Negative gamma regime ({a.regime_strength}) — dealers amplify DOWNSIDE",
            f"Rejection at call wall ${near_wall.strike:.2f} "
            f"({near_wall.net_gex/1e9:.2f}B) — failed to reclaim positive territory",
            "Falling back into negative GEX air pocket — dealers re-sell to stay hedged",
        ]

        target_strike = None
        if a.gamma_flip and a.gamma_flip < spot:
            target_strike = a.gamma_flip
            reasons.append(
                f"Below gamma flip ${a.gamma_flip:.2f} — confirmed negative regime, "
                f"acceleration toward next put wall"
            )
        elif a.walls_below:
            target_strike = a.walls_below[0].strike
            reasons.append(f"Falling toward ${target_strike:.2f} wall")

        if a.regime_strength in ("strong", "extreme"):
            score += 8
            reasons.append("Strong negative regime — dealer selling pressure amplified")

        if getattr(chart_read, "volume_state", "") == "heavy":
            score += 5
            reasons.append("Heavy volume on the rejection candle")
        if getattr(chart_read, "rsi_state", "") == "overbought":
            score += 5
            reasons.append("RSI overbought — exhaustion confirms rejection")

        flow = _flow_summary(alerts, "bearish")
        if flow["aligned_score"] >= 1.5:
            score += min(15, int(flow["aligned_score"] * 4))
            gtag = f" · {flow['grenade_count']}💥" if flow["grenade_count"] else ""
            reasons.append(
                f"Bearish flow confirms: {flow['aligned_count']} alerts "
                f"(qscore {flow['aligned_score']:.1f}{gtag})"
            )

        if score >= 65:
            out.append(Setup(
                ticker=a.ticker,
                setup_type="neg_gex_reversal",
                direction="bearish",
                horizon="0dte",
                confidence=min(100, score),
                target_strike=target_strike,
                spot_price=spot,
                thesis=f"{a.ticker} NEG-GEX REJECTION at call wall — dealer acceleration downward",
                reasons=reasons,
                flow_count=flow["total_count"],
                bullish_flow_premium=flow["bullish_premium"],
                bearish_flow_premium=flow["bearish_premium"],
                dynamics_note=f"neg_gex({a.regime_strength})",
            ))

    return out


# ---------- FAILED BREAK (intraday extreme print → reversal) ----------

def _detect_failed_break(a: GexAnalysis, alerts: Optional[list[dict]],
                          chart_read=None) -> list[Setup]:
    """Failed breakout/breakdown — price spiked the extreme, can't hold.

    Fires when:
      - Today's H (or L) was made within the last 45 min
      - Spot has retraced ≥ 0.15% from that extreme
      - Current candle structure isn't continuation (no fresh push back)
      - There's at least ONE premium-tier level (PDH/PMH/Call wall/etc.)
        being failed, OR the extreme itself is acting as the failed level.

    Direction:
      Failed UPSIDE break  → BEARISH (price made high, now reversing)
      Failed DOWNSIDE break → BULLISH (price made low, now reversing)
    """
    if chart_read is None or a.spot_price <= 0:
        return []
    spot = a.spot_price

    out: list[Setup] = []

    def _emit_failed(direction: str, extreme_price: float, extreme_label: str,
                      mins_since: int, retrace_pct: float):
        # Lazy import to keep setups.py decoupled
        from .key_levels import build_key_levels, near_levels
        levels = build_key_levels(a, chart_read)
        # The "failed level" is the price the move tried to break.
        # Find any premium-tier level within 0.4% of the extreme that the failure aligns with.
        breached_premium = [l for l in levels
                             if l.tier == "premium"
                             and abs(l.price - extreme_price) / spot * 100 <= 0.4]
        # B5 (2026-12-01): a failed break needs a REAL break: the extreme
        # printed beyond a premium level and spot is now back inside it.
        if direction == "bearish":
            breached_premium = [l for l in breached_premium
                                if l.price < extreme_price and spot < l.price]
        else:
            breached_premium = [l for l in breached_premium
                                if l.price > extreme_price and spot > l.price]
        if not breached_premium:
            return
        score = 60
        reasons = [
            f"{extreme_label} ${extreme_price:.2f} made {mins_since}m ago, "
            f"spot has retraced {retrace_pct:+.2f}% from it",
            f"Direction: {direction.upper()} — failed {'breakout' if direction == 'bearish' else 'breakdown'}",
        ]
        if mins_since <= 15:
            score += 10
            reasons.append("Extreme just printed — reversal still fresh")
        if breached_premium:
            score += 12
            names = ", ".join(l.name for l in breached_premium[:2])
            reasons.append(f"⭐ Failed a premium-tier level ({names})")

        # GEX WALL AT EXTREME — highest-conviction boost.
        # Positive call wall above → dealers were SELLING the high → canonical bearish failed break.
        # Negative put wall below → air pocket bounce → dealers amplify the recovery.
        gex_wall_at_extreme = None
        search_walls = (a.walls_above + a.walls_below) if hasattr(a, 'walls_above') else []
        for w in search_walls:
            if abs(w.strike - extreme_price) / spot * 100 <= 0.4:
                gex_wall_at_extreme = w
                break
        if gex_wall_at_extreme:
            if gex_wall_at_extreme.net_gex > 0 and direction == "bearish":
                score += 15
                reasons.append(
                    f"🎯 Extreme AT positive call wall ${gex_wall_at_extreme.strike:.2f} "
                    f"({gex_wall_at_extreme.net_gex/1e9:.2f}B) — dealers were SELLING the touch"
                )
            elif gex_wall_at_extreme.net_gex < 0 and direction == "bullish":
                score += 12
                reasons.append(
                    f"🎯 Low AT negative put wall ${gex_wall_at_extreme.strike:.2f} "
                    f"({gex_wall_at_extreme.net_gex/1e9:.2f}B) — air pocket bounce, dealers amplify recovery"
                )
            elif gex_wall_at_extreme.net_gex < 0 and direction == "bearish":
                score += 8
                reasons.append(
                    f"High near negative GEX zone ${gex_wall_at_extreme.strike:.2f} "
                    f"— failed break against dealer amplification = strong reversal"
                )
        # If we're at/near another premium level on the OPPOSITE side, that's the catch
        catch_levels = [l for l in near_levels(levels, max_bps=30)
                         if (direction == "bearish" and l.role == "support")
                         or (direction == "bullish" and l.role == "resistance")]
        if not catch_levels:
            # No nearby catch level — this is "open air" momentum reversal
            pass
        # Last candle confirmation (rejection_top for bearish, rejection_bottom for bullish)
        lc = (chart_read.last_candle_state or "").lower()
        if direction == "bearish" and lc in ("rejection_top", "bearish_breakdown"):
            score += 8
            reasons.append(f"Confirming candle: {lc.replace('_', ' ')}")
        if direction == "bullish" and lc in ("rejection_bottom", "bullish_breakout"):
            score += 8
            reasons.append(f"Confirming candle: {lc.replace('_', ' ')}")
        if getattr(chart_read, "volume_state", "") == "heavy":
            score += 5
            reasons.append("Heavy volume on the failure")
        # RSI extreme = bonus exhaustion signal
        rsi_state = getattr(chart_read, "rsi_state", "")
        if direction == "bearish" and rsi_state == "overbought":
            score += 5
            reasons.append("RSI overbought — exhaustion confirms")
        if direction == "bullish" and rsi_state == "oversold":
            score += 5
            reasons.append("RSI oversold — exhaustion confirms")
        # Flow alignment
        flow = _flow_summary(alerts, direction)
        if flow["aligned_score"] >= 1.5:
            score += min(15, int(flow["aligned_score"] * 4))
            gtag = f" · {flow['grenade_count']}💥" if flow["grenade_count"] else ""
            reasons.append(f"Flow agrees: {flow['aligned_count']} {direction} alerts "
                           f"(qscore {flow['aligned_score']:.1f}{gtag})")
        if score < 65:
            return  # not strong enough — discard

        # BUG FIX (2026-06-09): target_strike must be on the CORRECT SIDE of spot.
        # The old fallback (extreme_price) was today's LOW for bullish setups —
        # meaning a "bullish failed_break" had a target BELOW spot, structurally
        # impossible to win. AI gate correctly rejected 30+ such fires today.
        # New fallback chain, in order of preference:
        #   1. catch_levels[0]  — nearest premium-tier level in trade direction
        #   2. nearest GEX wall in trade direction (within 5%)
        #   3. ATR-derived target: spot × (1 ± 0.5%)  (a base-hit move)
        # Reject the setup if NONE of these produce a target on the correct side.
        def _target_for_bullish():
            if catch_levels: return catch_levels[0].price
            for w in getattr(a, 'walls_above', []) or []:
                if w.strike > spot and (w.strike - spot) / spot <= 0.05:
                    return w.strike
            return spot * 1.005
        def _target_for_bearish():
            if catch_levels: return catch_levels[0].price
            for w in getattr(a, 'walls_below', []) or []:
                if w.strike < spot and (spot - w.strike) / spot <= 0.05:
                    return w.strike
            return spot * 0.995
        target = _target_for_bullish() if direction == "bullish" else _target_for_bearish()
        # Sanity: target MUST be on the trade-direction side of spot
        if direction == "bullish" and target <= spot:
            return  # would be an inverted-target fire — discard
        if direction == "bearish" and target >= spot:
            return

        out.append(Setup(
            ticker=a.ticker,
            setup_type="failed_break",
            direction=direction,
            horizon="0dte",  # reversals are intraday
            confidence=min(100, score),
            target_strike=target,
            spot_price=spot,
            thesis=f"{a.ticker} FAILED {'BREAKOUT' if direction == 'bearish' else 'BREAKDOWN'} "
                   f"at {extreme_label} ${extreme_price:.2f} — reversal",
            reasons=reasons,
            flow_count=flow["total_count"],
            bullish_flow_premium=flow["bullish_premium"],
            bearish_flow_premium=flow["bearish_premium"],
            dynamics_note=f"extreme_age={mins_since}m",
        ))

    # Failed UPSIDE break
    th = chart_read.today_high
    msh = chart_read.minutes_since_today_high
    if th is not None and msh is not None and msh <= 45:
        retrace_pct = (spot - th) / th * 100
        if retrace_pct <= -0.15:  # spot is ≥0.15% below the extreme = real retrace
            _emit_failed("bearish", th, "Today H", msh, retrace_pct)
    # Failed DOWNSIDE break
    tl = chart_read.today_low
    msl = chart_read.minutes_since_today_low
    if tl is not None and msl is not None and msl <= 45:
        retrace_pct = (spot - tl) / tl * 100
        if retrace_pct >= 0.15:
            _emit_failed("bullish", tl, "Today L", msl, retrace_pct)

    return out


# ---------- shared helpers for new signals ----------

def _zero_dte_dynamics_at(strike: float, per_exp_deltas: list[StrikeExpDelta]) -> Optional[StrikeExpDelta]:
    """Return the 0DTE-bucket delta at this strike, if it moved meaningfully."""
    candidates = [d for d in per_exp_deltas
                  if abs(d.strike - strike) < 1e-6 and d.bucket == "0dte"]
    if not candidates:
        return None
    return max(candidates, key=lambda d: abs(d.delta))


def _ema_alignment_bonus(strike: Optional[float], chart_read) -> tuple[int, list[str]]:
    """If target strike sits within 0.5% of EMA100/200, add confidence + reason."""
    if not strike or chart_read is None:
        return 0, []
    bonus = 0
    notes: list[str] = []
    for ema_value, label, weight in [
        (getattr(chart_read, "ema200", None), "200EMA", 8),
        (getattr(chart_read, "ema100", None), "100EMA", 5),
    ]:
        if ema_value is None or ema_value <= 0:
            continue
        dist_pct = abs(strike - ema_value) / ema_value * 100
        if dist_pct <= 0.5:
            bonus += weight
            notes.append(f"{label} confluence: target ${strike:.2f} sits within {dist_pct:.2f}% of {label} (${ema_value:.2f})")
    return bonus, notes


def _resolve_horizon(default: str, composition: Optional[WallComposition]) -> tuple[str, Optional[str]]:
    """Override a setup's default horizon using wall composition. Returns (horizon, note)."""
    if composition is None:
        return default, None
    cls = composition.horizon_class
    if cls == default:
        return default, None
    return cls, f"Horizon overridden to {cls.upper()} — wall is {composition.dominant.pct:.0f}% in {composition.dominant.label}"


# ---------- setup detectors ----------

def _detect_pin_magnet(a: GexAnalysis, d: Optional[GexDynamics], alerts: Optional[list[dict]],
                       swing: Optional[GexDynamics] = None,
                       wc: Optional[dict] = None,
                       ped: Optional[list[StrikeExpDelta]] = None,
                       chart_read=None) -> list[Setup]:
    """Positive gamma regime + price approaching a major +GEX strike = magnetic pull."""
    out: list[Setup] = []
    if a.regime != "positive" or a.max_pos_wall is None:
        return out
    wall = a.max_pos_wall
    if abs(wall.net_gex) < MIN_WALL_GEX:
        return out
    dist_pct = (wall.strike - a.spot_price) / a.spot_price * 100 if a.spot_price else 0
    abs_dist = abs(dist_pct)
    if abs_dist > 3.0:
        return out  # too far to be magnetic

    direction = "bullish" if wall.strike > a.spot_price else "bearish"
    # Default by-distance horizon
    default_horizon = "0dte" if abs_dist < 0.8 else "weekly"
    # Override using wall composition (where the GEX actually lives across expirations)
    composition = (wc or {}).get(wall.strike) if wc else None
    horizon, horizon_override_note = _resolve_horizon(default_horizon, composition)

    base = 50
    reasons = [
        f"Positive gamma regime ({a.regime_strength}); dealers dampen moves",
        f"Largest +GEX wall at ${wall.strike:.2f} ({wall.net_gex/1e9:.2f}B net GEX)",
        f"Price ${a.spot_price:.2f} is {dist_pct:+.2f}% from the magnet",
    ]
    score = base
    if abs_dist < 0.8:
        score += 15
        reasons.append("Price within 0.8% of the wall — strong pull window")
    elif abs_dist < 1.5:
        score += 8

    if a.regime_strength == "extreme":
        score += 10
    elif a.regime_strength == "strong":
        score += 5

    if d and d.growing_strikes:
        for g in d.growing_strikes[:3]:
            if abs(g.strike - wall.strike) < 0.01:
                score += 10
                reasons.append(f"Wall is GROWING intraday: +{g.delta/1e9:.2f}B over {d.elapsed_minutes:.0f}m")

    # Multi-day accumulation bonus — same wall growing day-over-day = much stronger
    if swing and swing.growing_strikes:
        for g in swing.growing_strikes[:5]:
            if abs(g.strike - wall.strike) < 0.01:
                score += 15
                days = swing.elapsed_minutes / 1440 if swing.elapsed_minutes else 0
                reasons.append(f"Wall accumulating {days:.1f}d: {g.net_gex_then/1e9:+.2f}B → {g.net_gex_now/1e9:+.2f}B")
                break

    flow = _flow_summary(alerts, direction)
    if flow["aligned_score"] >= 1.5:  # ~1 high-quality short-DTE alert or 2 mids
        score += min(18, int(flow["aligned_score"] * 4))
        gtag = f" · {flow['grenade_count']}💥" if flow["grenade_count"] else ""
        reasons.append(f"Flow confirms: {flow['aligned_count']} aligned (qscore {flow['aligned_score']:.1f}{gtag}), "
                       f"${flow['aligned_premium']/1e6:.1f}M premium")
    elif flow["noise_count"] >= 3:
        reasons.append(f"⚠ {flow['noise_count']} long-dated/weak flow alerts — discounted")

    # Per-expiration dynamics — 0DTE growing in the wall is a strong intraday signal
    z = _zero_dte_dynamics_at(wall.strike, ped or [])
    if z is not None:
        if z.direction == "growing":
            score += 12
            reasons.append(f"0DTE GEX at wall GROWING: {z.net_gex_then/1e9:+.2f}B → {z.net_gex_now/1e9:+.2f}B (Δ {z.delta/1e9:+.2f}B today's exp)")
        elif z.direction == "shrinking":
            score -= 8
            reasons.append(f"⚠ 0DTE GEX at wall SHRINKING (Δ {z.delta/1e9:+.2f}B) — pin loosening for today")
        elif z.direction == "flipped":
            score -= 12
            reasons.append(f"⚠ 0DTE GEX at wall FLIPPED sign — same-day positioning unwound")

    # Wall composition annotation
    if composition is not None:
        for note in composition.notes[:1]:
            reasons.append(note)
        if horizon_override_note:
            reasons.append(horizon_override_note)

    # EMA confluence boost
    ema_bonus, ema_notes = _ema_alignment_bonus(wall.strike, chart_read)
    score += ema_bonus
    reasons.extend(ema_notes)

    out.append(Setup(
        ticker=a.ticker,
        setup_type="pin_magnet",
        direction=direction,
        horizon=horizon,
        confidence=min(100, score),
        target_strike=wall.strike,
        spot_price=a.spot_price,
        thesis=f"{a.ticker} positive gamma pin — magnet to ${wall.strike:.2f}",
        reasons=reasons,
        flow_count=flow["total_count"],
        bullish_flow_premium=flow["bullish_premium"],
        bearish_flow_premium=flow["bearish_premium"],
        dynamics_note=_dynamics_summary(d),
    ))
    return out


def _detect_wall_rejection(a: GexAnalysis, d: Optional[GexDynamics], alerts: Optional[list[dict]],
                            wc: Optional[dict] = None,
                            ped: Optional[list[StrikeExpDelta]] = None,
                            chart_read=None) -> list[Setup]:
    """Price hitting a major wall from one side in positive regime = expect rejection back."""
    out: list[Setup] = []
    if a.regime != "positive" or a.nearest_wall is None:
        return out
    wall = a.nearest_wall
    if abs(wall.net_gex) < MIN_WALL_GEX:
        return out
    dist_pct = wall.distance_pct
    if not _near(a.spot_price, wall.strike, TIGHT_PROXIMITY_PCT):
        return out

    # Rejection direction = away from the wall
    direction = "bearish" if dist_pct >= 0 else "bullish"
    base = 55
    reasons = [
        f"Price ${a.spot_price:.2f} pinned at wall ${wall.strike:.2f} ({dist_pct:+.2f}%)",
        f"Wall size: {wall.net_gex/1e9:.2f}B {wall.side.replace('_', ' ')}",
        f"Positive gamma regime ({a.regime_strength}) — dealers reject moves AWAY from pin",
    ]
    score = base + (10 if a.regime_strength in ("strong", "extreme") else 0)

    flow = _flow_summary(alerts, direction)
    if flow["aligned_score"] >= 1.5:
        score += min(22, int(flow["aligned_score"] * 5))
        gtag = f" · {flow['grenade_count']}💥" if flow["grenade_count"] else ""
        reasons.append(f"Flow leans {direction}: {flow['aligned_count']} alerts (qscore {flow['aligned_score']:.1f}{gtag}), "
                       f"${flow['aligned_premium']/1e6:.1f}M")

    composition = (wc or {}).get(wall.strike) if wc else None
    horizon, horizon_override_note = _resolve_horizon("0dte", composition)
    z = _zero_dte_dynamics_at(wall.strike, ped or [])
    if z is not None:
        if z.direction == "growing":
            score += 10
            reasons.append(f"0DTE GEX at the touch GROWING: Δ {z.delta/1e9:+.2f}B today's exp")
        elif z.direction == "shrinking":
            score -= 8
            reasons.append(f"⚠ 0DTE GEX SHRINKING here — rejection thesis weakening")
    if composition is not None:
        for note in composition.notes[:1]:
            reasons.append(note)
        if horizon_override_note:
            reasons.append(horizon_override_note)
    ema_bonus, ema_notes = _ema_alignment_bonus(wall.strike, chart_read)
    score += ema_bonus
    reasons.extend(ema_notes)

    # Target = ~50bp AWAY from the wall in the rejection direction. Using
    # wall.strike as target was a bug: for bullish rejection spot is above the
    # wall, so max_spot >= target is satisfied at firing time and the alert
    # instantly resolved with MFE=0. (Discovered 2026-05-29 — all 5 historical
    # wall_rejection samples had 0/0/0 excursion as a result.)
    sign = 1 if direction == "bullish" else -1
    rejection_target = a.spot_price * (1 + sign * 0.005)

    out.append(Setup(
        ticker=a.ticker,
        setup_type="wall_rejection",
        direction=direction,
        horizon=horizon,
        confidence=min(100, score),
        target_strike=rejection_target,
        spot_price=a.spot_price,
        thesis=f"{a.ticker} rejection from ${wall.strike:.2f} wall — fade the touch (target ${rejection_target:.2f})",
        reasons=reasons,
        flow_count=flow["total_count"],
        bullish_flow_premium=flow["bullish_premium"],
        bearish_flow_premium=flow["bearish_premium"],
        dynamics_note=_dynamics_summary(d),
    ))
    return out


def _detect_gamma_squeeze(a: GexAnalysis, d: Optional[GexDynamics], alerts: Optional[list[dict]],
                          swing: Optional[GexDynamics] = None,
                          chart_read=None) -> list[Setup]:
    """Negative regime + growing call GEX + bullish flow stacking = potential squeeze setup.

    Also fires for the bearish mirror: growing put GEX + bearish flow in negative regime.

    Confidence ceiling (added 2026-06-08): capped at GAMMA_SQUEEZE_CONF_CEILING
    per Cboe primary research showing maximum OMM gamma impact on daily realized
    vol is only +3.3pp (over 30 min: +6.4pp). Squeeze setups based on dealer
    flow alone can't justify A+ confidence — real A+ trades need independent
    confluence (volume, flow tier, trend, charm window), which the calibration
    layer adds on top.
    """
    out: list[Setup] = []
    if a.regime != "negative" or d is None:
        return out

    flow = _flow_summary(alerts, None)
    # Bullish squeeze: growing GEX at strikes above spot + bullish flow
    growing_above = [g for g in d.growing_strikes if g.strike > a.spot_price]
    if growing_above and flow["bullish_count"] >= FLOW_CONFIRMATION_MIN:
        target = max(growing_above, key=lambda g: abs(g.delta))
        score = 55
        reasons = [
            f"Negative gamma regime — dealers chase moves (volatility amplifier)",
            f"GEX growing at ${target.strike:.2f} (+{target.delta/1e9:.2f}B over {d.elapsed_minutes:.0f}m)",
            f"Bullish flow stacking: {flow['bullish_count']} alerts, ${flow['bullish_premium']/1e6:.1f}M",
        ]
        if d.spot_change_pct > 0.2:
            score += 10
            reasons.append(f"Price already rising: {d.spot_change_pct:+.2f}% in window")
        # Apply charm boost — in negative regime, charm acceleration into the
        # close magnifies dealer chasing. Boost only inside charm windows.
        try:
            from .timing import charm_acceleration_factor, charm_window_label
            cf = 1.0  # A5 (2026-12-01): charm score multiplier removed
            if cf > 1.0:
                score = int(min(GAMMA_SQUEEZE_CONF_CEILING, score * cf))
                reasons.append(f"{charm_window_label()} (charm ×{cf:.2f})")
        except Exception:
            pass
        out.append(Setup(
            ticker=a.ticker,
            setup_type="gamma_squeeze",
            direction="bullish",
            horizon="weekly",
            confidence=min(GAMMA_SQUEEZE_CONF_CEILING, score),
            target_strike=target.strike,
            spot_price=a.spot_price,
            thesis=f"{a.ticker} gamma squeeze setup — accumulating call GEX above spot",
            reasons=reasons,
            flow_count=flow["total_count"],
            bullish_flow_premium=flow["bullish_premium"],
            bearish_flow_premium=flow["bearish_premium"],
            dynamics_note=_dynamics_summary(d),
        ))

    # Bearish mirror
    growing_below = [g for g in d.growing_strikes if g.strike < a.spot_price]
    if growing_below and flow["bearish_count"] >= FLOW_CONFIRMATION_MIN:
        target = max(growing_below, key=lambda g: abs(g.delta))
        score = 55
        reasons = [
            f"Negative gamma regime — dealers amplify downside",
            f"Put GEX growing at ${target.strike:.2f} ({target.delta/1e9:.2f}B over {d.elapsed_minutes:.0f}m)",
            f"Bearish flow stacking: {flow['bearish_count']} alerts, ${flow['bearish_premium']/1e6:.1f}M",
        ]
        if d.spot_change_pct < -0.2:
            score += 10
            reasons.append(f"Price already falling: {d.spot_change_pct:+.2f}% in window")
        try:
            from .timing import charm_acceleration_factor, charm_window_label
            cf = 1.0  # A5 (2026-12-01): charm score multiplier removed
            if cf > 1.0:
                score = int(min(GAMMA_SQUEEZE_CONF_CEILING, score * cf))
                reasons.append(f"{charm_window_label()} (charm ×{cf:.2f})")
        except Exception:
            pass
        out.append(Setup(
            ticker=a.ticker,
            setup_type="gamma_squeeze",
            direction="bearish",
            horizon="weekly",
            confidence=min(GAMMA_SQUEEZE_CONF_CEILING, score),
            target_strike=target.strike,
            spot_price=a.spot_price,
            thesis=f"{a.ticker} bearish gamma cascade — put GEX building below spot",
            reasons=reasons,
            flow_count=flow["total_count"],
            bullish_flow_premium=flow["bullish_premium"],
            bearish_flow_premium=flow["bearish_premium"],
            dynamics_note=_dynamics_summary(d),
        ))
    return out


def _detect_flip_proximity(a: GexAnalysis, d: Optional[GexDynamics], alerts: Optional[list[dict]],
                            chart_read=None) -> list[Setup]:
    """Price near the gamma flip = regime change risk. Big move potential if breached."""
    out: list[Setup] = []
    if a.gamma_flip is None or a.flip_distance_pct is None:
        return out
    if abs(a.flip_distance_pct) > 1.5:
        return out

    # Positive regime + flip below spot within 1.5%: teetering on the edge → bearish risk
    # Negative regime + flip above spot within 1.5%: regime recovery in play → bullish
    if a.regime == "positive" and a.flip_distance_pct < 0:
        direction = "bearish"
        thesis_dir = "losing positive gamma support — dealers flip from dampening to amplifying"
    elif a.regime == "negative" and a.flip_distance_pct > 0:
        direction = "bullish"
        thesis_dir = "recovering into positive territory — dealers flip from amplifying to dampening"
    else:
        return out

    # Flip proximity is a REGIME CHANGE signal — not just a level touch.
    # Base score reflects how close to the flip we are.
    abs_flip_dist = abs(a.flip_distance_pct)
    if abs_flip_dist <= 0.3:
        score = 72   # at the flip — regime already tipping
    elif abs_flip_dist <= 0.75:
        score = 65   # very close
    else:
        score = 58   # approaching within 1.5%

    reasons = [
        f"Gamma flip at ${a.gamma_flip:.2f} ({a.flip_distance_pct:+.2f}% from spot) — "
        f"{'within touching distance' if abs_flip_dist <= 0.5 else 'nearby'}",
        f"Current regime: {a.regime} ({a.regime_strength})",
        f"Crossing the flip = {thesis_dir}",
    ]

    # Regime strength: stronger regime = flip cross is more violent
    if a.regime_strength in ("strong", "extreme"):
        score += 8
        reasons.append(
            f"{a.regime_strength.title()} {a.regime} regime — flip cross will unleash "
            f"{'amplification' if direction == 'bearish' else 'damping'} effect immediately"
        )
    elif a.regime_strength == "moderate":
        score += 4

    # Very tight to flip = "at the inflection" bonus
    if abs_flip_dist <= 0.15:
        score += 8
        reasons.append("Price essentially AT the flip — dealer regime is in flux right now")

    # Candle confirmation at the flip makes it much higher conviction
    if chart_read is not None:
        lc = (chart_read.last_candle_state or "").lower()
        if direction == "bearish" and lc in ("rejection_top", "bearish_breakdown"):
            score += 10
            reasons.append(f"Candle confirms: {lc.replace('_', ' ')} at the flip — breakdown underway")
        elif direction == "bullish" and lc in ("rejection_bottom", "bullish_breakout"):
            score += 10
            reasons.append(f"Candle confirms: {lc.replace('_', ' ')} off the flip — recovery underway")

    flow = _flow_summary(alerts, direction)
    if flow["aligned_score"] >= 1.5:
        score += min(20, int(flow["aligned_score"] * 5))
        gtag = f" · {flow['grenade_count']}💥" if flow["grenade_count"] else ""
        reasons.append(
            f"Flow agrees: {flow['aligned_count']} {direction} alerts "
            f"(qscore {flow['aligned_score']:.1f}{gtag})"
        )

    ema_bonus, ema_notes = _ema_alignment_bonus(a.gamma_flip, chart_read)
    score += ema_bonus
    reasons.extend(ema_notes)

    thesis = (
        f"{a.ticker} {'LOSING' if direction == 'bearish' else 'RECLAIMING'} gamma flip "
        f"${a.gamma_flip:.2f} — regime change {'to volatility' if direction == 'bearish' else 'to stability'}"
    )

    out.append(Setup(
        ticker=a.ticker,
        setup_type="flip_proximity",
        direction=direction,
        horizon="0dte",
        confidence=min(100, score),
        target_strike=a.gamma_flip,
        spot_price=a.spot_price,
        thesis=thesis,
        reasons=reasons,
        flow_count=flow["total_count"],
        bullish_flow_premium=flow["bullish_premium"],
        bearish_flow_premium=flow["bearish_premium"],
        dynamics_note=_dynamics_summary(d),
    ))
    return out


def _detect_swing_accumulation(a: GexAnalysis, swing: Optional[GexDynamics],
                                alerts: Optional[list[dict]],
                                chart_read=None) -> list[Setup]:
    """Multi-day GEX accumulation at a strike = institutional positioning building.

    Look for: strikes where net GEX has grown significantly over multiple days,
    indicating sustained accumulation in one direction.
    """
    out: list[Setup] = []
    if swing is None or not swing.growing_strikes:
        return out
    if swing.elapsed_minutes < 360:  # need at least 6 hours of history to call it "swing"
        return out

    days = swing.elapsed_minutes / 1440

    for g in swing.growing_strikes[:3]:
        if abs(g.delta) < 5e7:
            continue
        # Is this strike above or below spot?
        side = "above" if g.strike > a.spot_price else "below"
        # Call accumulation above spot = bullish swing
        # Put accumulation below spot = bearish swing
        if g.net_gex_now > 0 and side == "above":
            direction = "bullish"
        elif g.net_gex_now < 0 and side == "below":
            direction = "bearish"
        elif g.net_gex_now > 0 and side == "below":
            # Growing positive GEX below = stronger support
            direction = "bullish"
        else:
            continue

        dist_pct = (g.strike - a.spot_price) / a.spot_price * 100
        score = 55
        reasons = [
            f"Multi-day GEX accumulation at ${g.strike:.2f} {side} spot ({dist_pct:+.2f}%)",
            f"Net GEX over ~{days:.1f}d: {g.net_gex_then/1e9:+.2f}B → {g.net_gex_now/1e9:+.2f}B (Δ {g.delta/1e9:+.2f}B)",
            f"Current regime: {a.regime} ({a.regime_strength})",
        ]
        if abs(dist_pct) < 5:
            score += 10
            reasons.append("Strike within 5% — actionable swing target")
        if a.regime_strength in ("strong", "extreme"):
            score += 5

        flow = _flow_summary(alerts, direction)
        if flow["aligned_score"] >= 1.5:
            score += min(18, int(flow["aligned_score"] * 4))
            gtag = f" · {flow['grenade_count']}💥" if flow["grenade_count"] else ""
            reasons.append(f"Flow agrees: {flow['aligned_count']} {direction} alerts (qscore {flow['aligned_score']:.1f}{gtag}), "
                           f"${flow['aligned_premium']/1e6:.1f}M")

        ema_bonus, ema_notes = _ema_alignment_bonus(g.strike, chart_read)
        score += ema_bonus
        reasons.extend(ema_notes)

        out.append(Setup(
            ticker=a.ticker,
            setup_type="swing_accumulation",
            direction=direction,
            horizon="swing",
            confidence=min(100, score),
            target_strike=g.strike,
            spot_price=a.spot_price,
            thesis=f"{a.ticker} swing target ${g.strike:.2f} — {days:.1f}d of GEX accumulation",
            reasons=reasons,
            flow_count=flow["total_count"],
            bullish_flow_premium=flow["bullish_premium"],
            bearish_flow_premium=flow["bearish_premium"],
            dynamics_note=f"Δ{days:.1f}d total={swing.total_net_delta/1e9:+.2f}B",
        ))
    return out


# ---------- flow helpers ----------

# A2-5: flow allowed into the directional read.
FLOW_INDEX_EXCLUDE = {"SPY", "QQQ", "IWM", "SPX", "SPXW", "XSP", "NDX", "RUT", "DIA"}
FLOW_MAX_DTE = 7


def _flow_summary(alerts: Optional[list[dict]], direction: Optional[str]) -> dict:
    """Summarize flow alerts for a ticker, with backtest-derived quality weights.

    Each alert gets a `weight` (0..3) based on DTE bucket × alert-name quality from
    `lib.flow_quality.classify_alert`. Weighted counts feed `aligned_score`, which is
    what setup detectors use to size the confidence boost. Raw counts/premium are
    preserved for display.
    """
    if not alerts:
        return {"total_count": 0, "bullish_count": 0, "bearish_count": 0,
                "aligned_count": 0, "bullish_premium": 0.0, "bearish_premium": 0.0,
                "aligned_premium": 0.0, "aligned_score": 0.0,
                "grenade_count": 0, "noise_count": 0}
    # Lazy import so this module stays cheap to import for backtesting
    from .flow_quality import classify_alert

    bull_c = bear_c = 0
    bull_premium = bear_premium = 0.0
    bull_score = bear_score = 0.0
    grenade_c = noise_c = 0
    for a in alerts:
        is_call = bool(a.get("is_call"))
        prem = float(a.get("alert_premium") or 0)
        cls = classify_alert(a)
        w = cls["weight"]
        # A2-5 (2026-12-01): index flow (mostly hedging; pointed the wrong way
        # in the data) and prints over 7 DTE (no information) are left out of
        # the directional read.
        _und = str(a.get("underlying") or a.get("ticker") or "").upper()
        _dte = cls.get("dte")
        if _und in FLOW_INDEX_EXCLUDE or (_dte is not None and _dte > FLOW_MAX_DTE):
            continue
        if cls["tier"] == "grenade":
            grenade_c += 1
        elif cls["tier"] == "noise":
            noise_c += 1
            # Noise barely counts toward score
        if is_call:
            bull_c += 1
            bull_premium += prem
            bull_score += w
        else:
            bear_c += 1
            bear_premium += prem
            bear_score += w
    if direction == "bullish":
        aligned_c, aligned_p, aligned_s = bull_c, bull_premium, bull_score
    elif direction == "bearish":
        aligned_c, aligned_p, aligned_s = bear_c, bear_premium, bear_score
    else:
        aligned_c, aligned_p, aligned_s = 0, 0.0, 0.0
    return {
        "total_count": bull_c + bear_c,
        "bullish_count": bull_c,
        "bearish_count": bear_c,
        "aligned_count": aligned_c,
        "aligned_score": aligned_s,            # NEW — quality-weighted
        "bullish_premium": bull_premium,
        "bearish_premium": bear_premium,
        "aligned_premium": aligned_p,
        "grenade_count": grenade_c,            # NEW — for display
        "noise_count": noise_c,
    }


def _dynamics_summary(d: Optional[GexDynamics]) -> str:
    if d is None or d.elapsed_minutes < 0.5:
        return ""
    parts = [f"Δ{d.elapsed_minutes:.0f}m"]
    if d.growing_strikes:
        g = d.growing_strikes[0]
        parts.append(f"growing@${g.strike:.2f} {g.delta/1e9:+.2f}B")
    if d.shrinking_strikes:
        s = d.shrinking_strikes[0]
        parts.append(f"shrinking@${s.strike:.2f} {s.delta/1e9:+.2f}B")
    return " | ".join(parts)
