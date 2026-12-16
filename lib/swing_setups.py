"""Swing setup detectors — 6 patterns for 1-4 week options trades.

These are SEPARATE from the day-trade `setups.py` detectors. The day-trade
detectors (pin_magnet, wall_rejection, etc.) operate on filter_to_weekly
(≤3 DTE) snapshots and use 5m bars. These swing detectors operate on
filter_to_swing (14-30 DTE) snapshots and use daily bars.

Each detector returns a SwingSetup with:
  - setup_type      — which pattern fired
  - direction       — bullish | bearish
  - confidence      — 0-100
  - entry_zone      — (low, high) suggested entry price band
  - target_1        — primary target price level
  - target_2        — extended target
  - stop            — invalidation level
  - ideal_dte       — suggested option expiry (14 / 21 / 28)
  - rationale       — list of human-readable reasons
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

from .daily_chart import DailyChart
from .analyzer import GexAnalysis


@dataclass
class SwingSetup:
    setup_type: str
    direction: str                  # 'bullish' | 'bearish'
    confidence: float               # 0-100
    entry_zone_low: Optional[float] = None
    entry_zone_high: Optional[float] = None
    target_1: Optional[float] = None
    target_2: Optional[float] = None
    stop: Optional[float] = None
    ideal_dte: int = 21
    rationale: list = field(default_factory=list)
    # Displacement-only: the FVG zone, surfaced for the chart overlay.
    fvg_top: Optional[float] = None
    fvg_bottom: Optional[float] = None

    @property
    def risk_reward(self) -> Optional[float]:
        """R:R based on entry midpoint, target_1, and stop."""
        if self.entry_zone_low is None or self.entry_zone_high is None:
            return None
        entry = (self.entry_zone_low + self.entry_zone_high) / 2
        if self.target_1 is None or self.stop is None:
            return None
        reward = abs(self.target_1 - entry)
        risk = abs(entry - self.stop)
        if risk <= 0:
            return None
        return reward / risk


# ---------- helpers ----------

def _atr_target(price: float, atr: float, mult: float, direction: str) -> float:
    return price + mult * atr if direction == "bullish" else price - mult * atr


def _atr_stop(price: float, atr: float, mult: float, direction: str) -> float:
    return price - mult * atr if direction == "bullish" else price + mult * atr


def _entry_zone(price: float, atr: float, direction: str,
                 narrow: float = 0.25, wide: float = 0.50) -> tuple[float, float]:
    """Tight entry zone around current price ± fraction of ATR."""
    if direction == "bullish":
        return (price - narrow * atr, price + wide * atr)
    return (price - wide * atr, price + narrow * atr)


# ---------- individual detectors ----------

def detect_pullback_to_ma(dc: DailyChart) -> Optional[SwingSetup]:
    """Strong uptrend + price pulling back to 20EMA or 50SMA, not broken.

    Classic Minervini/O'Neil setup. Best when MA stack bullish, RSI 40-55
    (cooled from overbought but not weak), and price within 2% of the MA.
    """
    if not dc.close or not dc.atr14 or not dc.ema21 or not dc.sma50:
        return None
    if dc.ma_stack != "bullish":
        return None
    if dc.rsi14 is None or dc.rsi14 < 35 or dc.rsi14 > 60:
        return None
    # Distance to 20EMA / 50SMA — pullback if close is within 2% of either, above it.
    dist_ema = (dc.close - dc.ema21) / dc.ema21 * 100
    dist_sma = (dc.close - dc.sma50) / dc.sma50 * 100
    pulled_to_ema = -0.5 <= dist_ema <= 2.5
    pulled_to_sma = -0.5 <= dist_sma <= 2.5
    if not (pulled_to_ema or pulled_to_sma):
        return None

    conf = 55
    rationale = ["Uptrend MA stack (20>50>200)"]
    if pulled_to_ema:
        conf += 10
        rationale.append(f"Pullback to 20EMA (close {dist_ema:+.1f}% from EMA)")
    if pulled_to_sma:
        conf += 8
        rationale.append(f"Pullback to 50SMA (close {dist_sma:+.1f}% from SMA)")
    if 42 <= dc.rsi14 <= 55:
        conf += 8
        rationale.append(f"RSI {dc.rsi14:.0f} — cooled, room to run")
    if dc.macd_hist is not None and dc.macd_hist > 0:
        conf += 5
        rationale.append("MACD histogram still positive")
    if dc.in_base:
        conf += 5
        rationale.append("Tight consolidation forming")

    setup = SwingSetup(
        setup_type="pullback_to_ma",
        direction="bullish",
        confidence=min(95, conf),
        ideal_dte=21,
        rationale=rationale,
    )
    setup.entry_zone_low, setup.entry_zone_high = _entry_zone(dc.close, dc.atr14, "bullish")
    setup.target_1 = _atr_target(dc.close, dc.atr14, 2.0, "bullish")
    setup.target_2 = _atr_target(dc.close, dc.atr14, 3.5, "bullish")
    setup.stop = _atr_stop(dc.close, dc.atr14, 1.2, "bullish")
    return setup


def detect_base_breakout(dc: DailyChart) -> Optional[SwingSetup]:
    """Tight base near 52-week high — pre-breakout or just-broke-out setup.

    Tight = base_tightness < 8%, near_52w_high True, trend stack bullish.
    """
    if not dc.close or not dc.atr14:
        return None
    if not dc.in_base and not dc.near_52w_high:
        return None
    if dc.ma_stack == "bearish":
        return None

    conf = 50
    rationale = []
    if dc.in_base and dc.base_tightness is not None:
        conf += 15
        rationale.append(f"Tight base ({dc.base_tightness:.1f}% range last 20d)")
    if dc.near_52w_high and dc.pct_from_52w_high is not None:
        conf += 15
        rationale.append(f"Near 52w high ({dc.pct_from_52w_high:+.1f}%)")
    if dc.ma_stack == "bullish":
        conf += 10
        rationale.append("MA stack bullish")
    if dc.rsi14 is not None and 50 <= dc.rsi14 <= 70:
        conf += 5
        rationale.append(f"RSI {dc.rsi14:.0f} — strong but not extended")

    setup = SwingSetup(
        setup_type="base_breakout",
        direction="bullish",
        confidence=min(95, conf),
        ideal_dte=21,
        rationale=rationale,
    )
    # Entry zone: near base high. Anchor T1/T2/stop to that entry, not the
    # current close (a tight base near highs makes base_high > close, so
    # measuring targets from close compresses R:R artificially).
    if dc.in_base and len(dc.bars) >= 20:
        win = dc.bars[-20:]
        base_high = max(b.h for b in win)
        setup.entry_zone_low = base_high * 0.998
        setup.entry_zone_high = base_high * 1.01
        anchor = base_high
    else:
        setup.entry_zone_low, setup.entry_zone_high = _entry_zone(dc.close, dc.atr14, "bullish")
        anchor = dc.close
    setup.target_1 = _atr_target(anchor, dc.atr14, 2.5, "bullish")
    setup.target_2 = _atr_target(anchor, dc.atr14, 4.5, "bullish")
    setup.stop = _atr_stop(anchor, dc.atr14, 1.5, "bullish")
    return setup


def detect_oversold_bounce(dc: DailyChart) -> Optional[SwingSetup]:
    """RSI<35 daily + price at/near major support (50sma, 200sma, or 52w-low band).

    Mean-reversion swing trade. Best when accompanied by bullish RSI divergence.
    """
    if not dc.close or not dc.atr14 or dc.rsi14 is None:
        return None
    if dc.rsi14 > 38:
        return None

    conf = 50
    rationale = [f"RSI {dc.rsi14:.0f} oversold"]
    if dc.rsi_divergence == "bullish":
        conf += 18
        rationale.append("Bullish RSI divergence")
    # Support proximity
    near_200 = (dc.sma200 and abs(dc.close - dc.sma200) / dc.close * 100 < 3)
    near_52wlow = (dc.lo_52w and (dc.close - dc.lo_52w) / dc.lo_52w * 100 < 8)
    if near_200:
        conf += 12
        rationale.append("At 200SMA support")
    if near_52wlow:
        conf += 8
        rationale.append("Near 52w low — extreme value zone")
    if dc.ma_stack == "bullish":
        # Counter-trend within longer uptrend — best kind of oversold bounce.
        conf += 8
        rationale.append("Within longer uptrend (mean-reversion play)")

    setup = SwingSetup(
        setup_type="oversold_bounce",
        direction="bullish",
        confidence=min(95, conf),
        ideal_dte=21,
        rationale=rationale,
    )
    setup.entry_zone_low, setup.entry_zone_high = _entry_zone(dc.close, dc.atr14, "bullish")
    setup.target_1 = _atr_target(dc.close, dc.atr14, 1.5, "bullish")
    setup.target_2 = _atr_target(dc.close, dc.atr14, 3.0, "bullish")
    setup.stop = _atr_stop(dc.close, dc.atr14, 1.0, "bullish")
    return setup


def detect_trend_continuation(dc: DailyChart) -> Optional[SwingSetup]:
    """Clean trend with HH/HL structure + MACD momentum.

    Symmetric — fires bullish or bearish depending on trend direction.
    """
    if not dc.close or not dc.atr14:
        return None
    if dc.ma_stack not in ("bullish", "bearish"):
        return None
    direction = "bullish" if dc.ma_stack == "bullish" else "bearish"
    net_hhll = dc.higher_highs - dc.lower_lows
    if direction == "bullish" and net_hhll < 2:
        return None
    if direction == "bearish" and net_hhll > -2:
        return None
    # MACD confirms direction (loose gate — HH/LL dominance can carry the
    # setup alone if it's overwhelming, since steady linear trends sometimes
    # show MACD histograms near zero as fast/slow EMAs converge).
    macd_ok = True
    if dc.macd_hist is not None:
        if direction == "bullish" and dc.macd_hist < -0.5 and abs(net_hhll) < 6:
            macd_ok = False
        if direction == "bearish" and dc.macd_hist > 0.5 and abs(net_hhll) < 6:
            macd_ok = False
    if not macd_ok:
        return None

    conf = 55
    rationale = [f"{direction.title()} trend continuation"]
    rationale.append(f"HH/LL net {net_hhll:+d} in last 20d")
    if dc.macd_hist is not None:
        rationale.append(f"MACD hist {dc.macd_hist:+.3f}")
    if dc.sma50_slope_pct is not None:
        if direction == "bullish" and dc.sma50_slope_pct >= 2:
            conf += 10
            rationale.append(f"50SMA slope strong ({dc.sma50_slope_pct:+.1f}%)")
        elif direction == "bearish" and dc.sma50_slope_pct <= -2:
            conf += 10
            rationale.append(f"50SMA slope strong ({dc.sma50_slope_pct:+.1f}%)")
    if dc.rsi14 is not None:
        if direction == "bullish" and 55 <= dc.rsi14 <= 72:
            conf += 5
            rationale.append(f"RSI {dc.rsi14:.0f} — strong, room left")
        elif direction == "bearish" and 28 <= dc.rsi14 <= 45:
            conf += 5
            rationale.append(f"RSI {dc.rsi14:.0f} — weak, room left")

    setup = SwingSetup(
        setup_type="trend_continuation",
        direction=direction,
        confidence=min(95, conf),
        ideal_dte=28,
        rationale=rationale,
    )
    setup.entry_zone_low, setup.entry_zone_high = _entry_zone(dc.close, dc.atr14, direction)
    setup.target_1 = _atr_target(dc.close, dc.atr14, 2.5, direction)
    setup.target_2 = _atr_target(dc.close, dc.atr14, 4.0, direction)
    setup.stop = _atr_stop(dc.close, dc.atr14, 1.5, direction)
    return setup


def detect_reversal_divergence(dc: DailyChart) -> Optional[SwingSetup]:
    """RSI divergence at extreme — bearish at top, bullish at bottom.

    Counter-trend; only fires when divergence is detected AND price is near
    an extreme (52w levels or stretched from 50sma).
    """
    if not dc.close or not dc.atr14 or not dc.rsi_divergence:
        return None
    direction = "bullish" if dc.rsi_divergence == "bullish" else "bearish"

    # Need price to be at an extreme for the divergence to matter.
    stretched = False
    if dc.sma50:
        d50 = (dc.close - dc.sma50) / dc.sma50 * 100
        if direction == "bearish" and d50 > 8:
            stretched = True
        elif direction == "bullish" and d50 < -8:
            stretched = True
    at_extreme = (direction == "bearish" and dc.near_52w_high) or \
                  (direction == "bullish" and dc.near_52w_low)
    if not (stretched or at_extreme):
        return None

    conf = 55
    rationale = [f"{dc.rsi_divergence.title()} RSI divergence"]
    if at_extreme:
        conf += 12
        rationale.append("At 52w extreme")
    if stretched:
        conf += 8
        rationale.append("Stretched from 50SMA")
    if dc.rsi14 is not None:
        if direction == "bearish" and dc.rsi14 >= 65:
            conf += 5
            rationale.append(f"RSI {dc.rsi14:.0f} overbought")
        elif direction == "bullish" and dc.rsi14 <= 35:
            conf += 5
            rationale.append(f"RSI {dc.rsi14:.0f} oversold")

    setup = SwingSetup(
        setup_type="reversal_divergence",
        direction=direction,
        confidence=min(90, conf),
        ideal_dte=21,
        rationale=rationale,
    )
    setup.entry_zone_low, setup.entry_zone_high = _entry_zone(dc.close, dc.atr14, direction)
    setup.target_1 = _atr_target(dc.close, dc.atr14, 2.0, direction)
    setup.target_2 = _atr_target(dc.close, dc.atr14, 3.5, direction)
    setup.stop = _atr_stop(dc.close, dc.atr14, 1.2, direction)
    return setup


def detect_displacement_setups(dc: DailyChart) -> list[SwingSetup]:
    """ICT displacement → base → break, on daily AND weekly bars.

    Returns up to two SwingSetups (one per timeframe) typed so /edge buckets
    them independently:
        disp_break_d / disp_coil_d / disp_break_w / disp_coil_w

    "coiling" = displaced + basing at the zone (watch only).
    "break"   = base formed AND the latest bar broke out (the trigger).
    Continuation only — direction follows the displacement.
    """
    from .displacement import detect_displacement_events

    out: list[SwingSetup] = []
    if not dc.bars:
        return out
    for ev in detect_displacement_events(dc.bars):
        tf = "w" if ev.timeframe == "weekly" else "d"
        prefix = "disp_break_" if ev.state == "break" else "disp_coil_"
        setup_type = prefix + tf
        setup = SwingSetup(
            setup_type=setup_type,
            direction=ev.direction,
            confidence=ev.score,
            ideal_dte=28 if ev.timeframe == "weekly" else 21,
            rationale=list(ev.rationale),
        )
        # Narrow entry band around the trigger price (break close, or base edge).
        setup.entry_zone_low = ev.entry * 0.998
        setup.entry_zone_high = ev.entry * 1.002
        setup.target_1 = ev.target_1
        setup.target_2 = ev.target_2
        setup.stop = ev.stop
        setup.fvg_top = ev.fvg_top
        setup.fvg_bottom = ev.fvg_bottom
        out.append(setup)
    return out


def detect_confluence_breakout(dc: DailyChart,
                               gex: Optional[GexAnalysis] = None
                               ) -> Optional[SwingSetup]:
    """Multi-factor pullback-continuation breakout (the RL/VRT/BE archetype).

    A strong trend pulls back in an *orderly, down-sloping* consolidation
    (falling wedge / bull flag) into a STACK of supports — the EMA cloud, an
    anchored VWAP, a prior horizontal shelf, the 50SMA — with volume drying up,
    and then breaks the pullback trendline. The signal is the CONFLUENCE: one MA
    touch is noise; three independent supports converging at one price is edge.

    Emits two states (mirroring the displacement engine so /edge buckets them):
        confl_coil   — shape + confluence + dry-up present, trendline not yet
                       broken  → WATCH
        confl_break  — the latest bar closed through the trendline on expanding
                       volume  → the actionable TRIGGER

    Continuation only — direction follows the prevailing trend. GEX is optional;
    when present, a wall in the trend direction counts as one more support.
    """
    from .confluence import (
        detect_pullback_trendline, volume_contraction, confluence_at,
    )

    if not dc.close or not dc.atr14 or not dc.bars or len(dc.bars) < 35:
        return None

    # Trend direction — bullish stack or a clean rising 50SMA above which we sit.
    if dc.ma_stack == "bullish":
        direction = "bullish"
    elif dc.ma_stack == "bearish":
        direction = "bearish"
    elif (dc.sma50 and dc.sma50_slope_pct is not None
          and dc.close > dc.sma50 * 0.97 and dc.sma50_slope_pct > 1):
        # Clearly-rising 50SMA; a pullback may tag or slightly undercut it.
        direction = "bullish"
    elif (dc.sma50 and dc.sma50_slope_pct is not None
          and dc.close < dc.sma50 * 1.03 and dc.sma50_slope_pct < -1):
        direction = "bearish"
    else:
        return None

    fit = detect_pullback_trendline(dc.bars, direction, lookback=22)
    if fit is None or not fit.pullback_shape_ok:
        return None

    broke = fit.broke

    # Confluence is measured where price sits in the pullback relative to the
    # support stack: the current close while coiling (price is IN the pullback),
    # or the last base close before a breakout bar (price has since left the
    # stack). Using the live breakout close, or an outlier deep low, both miss
    # the supports the pullback actually tested.
    ref_price = dc.close
    if broke and len(dc.bars) >= 2:
        ref_price = dc.bars[-2].c
    conf_res = confluence_at(dc, ref_price, direction, gex=gex)
    if conf_res.count < 2:
        return None  # the entire thesis is convergence — one support isn't enough

    vol = volume_contraction(dc.bars, base_window=10, baseline_window=20)

    # A real breakout expands volume; reject obvious low-volume fakeouts.
    if broke and vol is not None and vol.base_vol > 0 and vol.breakout_expansion < 0.7:
        return None
    # A healthy coil shows volume dry-up; if it's clearly rising, it's not basing.
    if not broke and vol is not None and vol.dryup_ratio > 1.2:
        return None

    # Pullback swing range (last ~18 bars) for stop placement + measured move.
    win = dc.bars[-18:]
    pull_high = max(b.h for b in win)
    pull_low = min(b.l for b in win)
    atr = dc.atr14

    # ---- score (40-95 band, like the other detectors) ----
    score = 45.0
    score += min(24, (conf_res.count - 1) * 8)        # the headline: stacked supports
    if vol is not None:
        if vol.dried_up:
            score += 6
        if broke and vol.expanded:
            score += 8
        elif broke and vol.breakout_expansion < 1.0:
            score -= 4
    if dc.ma_stack in ("bullish", "bearish"):
        score += 6
    if dc.sma50_slope_pct is not None and abs(dc.sma50_slope_pct) >= 2:
        score += 4
    if broke:
        score += 6
    score = max(40.0, min(95.0, score))

    # ---- entry / stop / targets ----
    if direction == "bullish":
        struct = pull_low - 0.5 * atr
        if broke:
            entry = dc.close
            setup_low, setup_high = dc.close - 0.2 * atr, dc.close + 0.4 * atr
        else:
            entry = fit.current_value          # the breakout trigger price
            setup_low, setup_high = fit.current_value * 0.998, fit.current_value * 1.012
        stop = struct
        risk = max(entry - stop, 0.01 * entry)
        target_1 = entry + 2 * risk
        measured = pull_high + (pull_high - pull_low)
        target_2 = max(entry + 3.5 * risk, measured)
    else:
        struct = pull_high + 0.5 * atr
        if broke:
            entry = dc.close
            setup_low, setup_high = dc.close - 0.4 * atr, dc.close + 0.2 * atr
        else:
            entry = fit.current_value
            setup_low, setup_high = fit.current_value * 0.988, fit.current_value * 1.002
        stop = struct
        risk = max(stop - entry, 0.01 * entry)
        target_1 = entry - 2 * risk
        measured = pull_low - (pull_high - pull_low)
        target_2 = min(entry - 3.5 * risk, measured)

    state_word = "BROKE the trendline" if broke else "coiling under the trendline"
    rationale = [
        f"{direction.title()} pullback-continuation — {state_word}",
        f"{fit.rationale}",
        f"{conf_res.count} supports converge near ${ref_price:.2f}: "
        f"{', '.join(conf_res.names)}",
    ]
    if vol is not None and vol.dried_up:
        rationale.append(f"Volume dried up in the base ({vol.dryup_ratio:.2f}× — accumulation)")
    if broke and vol is not None and vol.expanded:
        rationale.append(f"✓ Broke out on {vol.breakout_expansion:.1f}× base volume")
    elif not broke:
        rationale.append("Watch for the trendline break trigger")

    setup = SwingSetup(
        setup_type="confl_break" if broke else "confl_coil",
        direction=direction,
        confidence=score,
        ideal_dte=21,
        rationale=rationale,
    )
    setup.entry_zone_low, setup.entry_zone_high = setup_low, setup_high
    setup.target_1 = target_1
    setup.target_2 = target_2
    setup.stop = stop
    return setup


def detect_gamma_squeeze_extended(dc: DailyChart, gex: GexAnalysis) -> Optional[SwingSetup]:
    """Negative-regime + heavy long-dated walls + accumulating flow direction.

    The swing analog of `gamma_squeeze`: dealers short gamma in the 14-30 DTE
    window mean any sustained move forces hedging that compounds.
    """
    if not dc.close or not dc.atr14:
        return None
    if gex.regime != "negative":
        return None

    direction = None
    if gex.max_pos_wall and gex.max_pos_wall.distance_pct > 0 and abs(gex.max_pos_wall.net_gex) > 5e7:
        direction = "bullish"
        wall = gex.max_pos_wall
    elif gex.max_neg_wall and gex.max_neg_wall.distance_pct < 0 and abs(gex.max_neg_wall.net_gex) > 5e7:
        direction = "bearish"
        wall = gex.max_neg_wall
    else:
        return None

    # Want the chart to agree directionally
    if direction == "bullish" and dc.ma_stack == "bearish":
        return None
    if direction == "bearish" and dc.ma_stack == "bullish":
        return None

    conf = 60
    rationale = [
        f"Negative GEX regime (squeeze potential)",
        f"Heavy {wall.side} at ${wall.strike:.2f} ({wall.distance_pct:+.1f}%)",
    ]
    if direction == "bullish" and dc.macd_hist is not None and dc.macd_hist > 0:
        conf += 8
        rationale.append("MACD already turning up")
    if direction == "bearish" and dc.macd_hist is not None and dc.macd_hist < 0:
        conf += 8
        rationale.append("MACD already turning down")
    if dc.higher_highs >= 3 and direction == "bullish":
        conf += 5
        rationale.append("HH structure intact")
    if dc.lower_lows >= 3 and direction == "bearish":
        conf += 5
        rationale.append("LL structure intact")

    setup = SwingSetup(
        setup_type="gamma_squeeze_extended",
        direction=direction,
        confidence=min(90, conf),
        ideal_dte=28,
        rationale=rationale,
    )
    setup.entry_zone_low, setup.entry_zone_high = _entry_zone(dc.close, dc.atr14, direction)
    # T1 = the wall strike; T2 = beyond it
    setup.target_1 = wall.strike
    setup.target_2 = _atr_target(wall.strike, dc.atr14, 1.5, direction)
    setup.stop = _atr_stop(dc.close, dc.atr14, 1.5, direction)
    return setup


# ---------- aggregator ----------

def detect_swing_setups(dc: DailyChart,
                         gex: Optional[GexAnalysis] = None) -> list[SwingSetup]:
    """Run all swing detectors and return any that fired.

    GEX is optional (Phase 1 of the scanner runs without it for cheap pre-rank).
    """
    setups: list[SwingSetup] = []
    detectors = [
        detect_pullback_to_ma,
        detect_base_breakout,
        detect_oversold_bounce,
        detect_trend_continuation,
        detect_reversal_divergence,
    ]
    for fn in detectors:
        try:
            s = fn(dc)
            if s:
                setups.append(s)
        except Exception:
            pass
    try:
        setups.extend(detect_displacement_setups(dc))
    except Exception:
        pass
    # Confluence breakout runs with or without GEX — GEX is just one of several
    # supports it stacks. When gex is present it's passed through as a factor.
    try:
        s = detect_confluence_breakout(dc, gex=gex)
        if s:
            setups.append(s)
    except Exception:
        pass
    if gex is not None:
        try:
            s = detect_gamma_squeeze_extended(dc, gex)
            if s:
                setups.append(s)
        except Exception:
            pass
    # 2026-12-15: drop setups whose levels can't be traded (TWLO/NOW weekly coil had
    # targets below $0 and a 60-98% stop; QQQ gamma squeeze had T1 inside the entry
    # zone, R:R 0). 8 of 164 graded calls failed this, none ever resolved.
    setups = [s for s in setups if levels_sane(s)]
    # Sort by confidence
    setups.sort(key=lambda x: -x.confidence)
    return setups


MAX_STOP_PCT = 0.20   # stop more than 20% from the entry midpoint = not a swing trade


def levels_sane(s: "SwingSetup") -> bool:
    """True when entry/targets/stop are finite, positive and on the right sides:
    bullish stop < entry zone < T1 <= T2, bearish mirrored, stop within MAX_STOP_PCT."""
    vals = (s.entry_zone_low, s.entry_zone_high, s.target_1, s.stop)
    if any(v is None or not math.isfinite(v) or v <= 0 for v in vals):
        return False
    t2 = s.target_2
    if t2 is not None and (not math.isfinite(t2) or t2 <= 0):
        return False
    lo, hi = s.entry_zone_low, s.entry_zone_high
    mid = (lo + hi) / 2
    if s.direction == "bullish":
        ok = s.stop < lo and s.target_1 > hi and (t2 is None or t2 >= s.target_1)
    elif s.direction == "bearish":
        ok = s.stop > hi and s.target_1 < lo and (t2 is None or t2 <= s.target_1)
    else:
        return False
    return ok and abs(mid - s.stop) / mid <= MAX_STOP_PCT


@dataclass
class SwingTradeIdea:
    """Concrete swing-contract recommendation derived from a SwingSetup.

    Distinct from `TradeIdea` (day-trade picker) — different DTE bands,
    moneyness rules, and hold horizons. Lives here to keep the swing
    pipeline self-contained.
    """
    setup_type: str
    direction: str                  # 'bullish'/'bearish'
    confidence: float
    action: str                     # 'BUY CALL' or 'BUY PUT'
    underlying: str
    underlying_price: float
    suggested_strike: float
    moneyness: str                  # 'ATM' | 'OTM ~X%' | 'ITM ~X%'
    delta_band: str                 # '~30Δ' / '~50Δ' guidance
    ideal_dte: int
    target_1: Optional[float]
    target_2: Optional[float]
    stop_underlying: Optional[float]
    risk_reward: Optional[float]
    hold_horizon: str
    sizing_note: str
    rationale: str
    fast_thesis: str


def _swing_strike_increment(ticker: str, price: float) -> float:
    """Strike increment for a ticker at a given price. Mirrors trade_picker logic
    but kept here to avoid importing the day-trade picker."""
    from .trade_picker import STRIKE_INCREMENTS, DEFAULT_INCREMENT
    t = ticker.upper()
    inc = STRIKE_INCREMENTS.get(t, DEFAULT_INCREMENT)
    if t in ("NVDA", "TSLA") and price >= 400:
        inc = 10.0
    if t in ("AAPL", "AMZN", "GOOGL", "MSFT") and price >= 400:
        inc = 5.0
    return inc


def _snap(price: float, ticker: str) -> float:
    inc = _swing_strike_increment(ticker, price)
    return round(price / inc) * inc


# Per-setup moneyness intent: how aggressive/conservative the strike pick is.
_MONEYNESS_INTENT = {
    "pullback_to_ma":          ("OTM", 0.02, "~30Δ"),
    "base_breakout":           ("OTM", 0.03, "~30Δ"),
    "trend_continuation":      ("OTM", 0.025, "~30Δ"),
    "oversold_bounce":         ("ATM", 0.0, "~50Δ"),
    "reversal_divergence":     ("ATM", 0.0, "~45Δ"),
    "gamma_squeeze_extended":  ("OTM", 0.035, "~25Δ"),
    "disp_break_d":            ("OTM", 0.025, "~30Δ"),
    "disp_break_w":            ("OTM", 0.030, "~30Δ"),
    "disp_coil_d":             ("OTM", 0.020, "~30Δ"),
    "disp_coil_w":             ("OTM", 0.025, "~30Δ"),
    "confl_break":             ("OTM", 0.025, "~30Δ"),
    "confl_coil":              ("OTM", 0.020, "~30Δ"),
}


def pick_swing_contract(setup: SwingSetup, ticker: str,
                         underlying_price: Optional[float] = None) -> Optional[SwingTradeIdea]:
    """Convert a SwingSetup into a concrete buy-the-option recommendation.

    Strike choice: OTM (~30Δ) for breakouts/momentum continuation,
    ATM (~50Δ) for reversals where hit rate matters more than payoff.
    """
    if not underlying_price:
        if setup.entry_zone_low and setup.entry_zone_high:
            underlying_price = (setup.entry_zone_low + setup.entry_zone_high) / 2
        else:
            return None
    if underlying_price <= 0:
        return None

    intent, offset_frac, delta_band = _MONEYNESS_INTENT.get(
        setup.setup_type, ("ATM", 0.0, "~50Δ")
    )

    # Target raw strike (before snapping)
    if intent == "OTM":
        if setup.direction == "bullish":
            raw_strike = underlying_price * (1 + offset_frac)
        else:
            raw_strike = underlying_price * (1 - offset_frac)
    elif intent == "ITM":
        if setup.direction == "bullish":
            raw_strike = underlying_price * (1 - offset_frac)
        else:
            raw_strike = underlying_price * (1 + offset_frac)
    else:  # ATM
        raw_strike = underlying_price

    strike = _snap(raw_strike, ticker)
    action = "BUY CALL" if setup.direction == "bullish" else "BUY PUT"
    diff_pct = (strike - underlying_price) / underlying_price * 100

    if abs(diff_pct) < 0.3:
        moneyness = "ATM"
    elif setup.direction == "bullish":
        moneyness = f"OTM ~{abs(diff_pct):.1f}%" if strike > underlying_price else f"ITM ~{abs(diff_pct):.1f}%"
    else:
        moneyness = f"OTM ~{abs(diff_pct):.1f}%" if strike < underlying_price else f"ITM ~{abs(diff_pct):.1f}%"

    hold_horizon = {
        14: "1-2 weeks",
        21: "2-3 weeks",
        28: "3-4 weeks",
    }.get(setup.ideal_dte, f"~{setup.ideal_dte} days")

    sizing_note = "Size 1-2% account risk per trade — defined-risk via stop"

    fast_thesis = f"{setup.direction.title()} {setup.setup_type.replace('_', ' ')}"

    rationale_bits = []
    if intent == "OTM":
        rationale_bits.append("OTM for asymmetric payoff on the move")
    elif intent == "ATM":
        rationale_bits.append("ATM for delta capture on the reversal")
    rationale_bits.append(f"{setup.ideal_dte}d gives the thesis room to play out")
    rationale = " · ".join(rationale_bits)

    return SwingTradeIdea(
        setup_type=setup.setup_type,
        direction=setup.direction,
        confidence=setup.confidence,
        action=action,
        underlying=ticker.upper(),
        underlying_price=underlying_price,
        suggested_strike=strike,
        moneyness=moneyness,
        delta_band=delta_band,
        ideal_dte=setup.ideal_dte,
        target_1=setup.target_1,
        target_2=setup.target_2,
        stop_underlying=setup.stop,
        risk_reward=setup.risk_reward,
        hold_horizon=hold_horizon,
        sizing_note=sizing_note,
        rationale=rationale,
        fast_thesis=fast_thesis,
    )


def best_setup(setups: list[SwingSetup],
                min_confidence: float = 60,
                dominance_gap: float = 8) -> Optional[SwingSetup]:
    """Return the top setup if it clears min_confidence and isn't conflicted.

    Conflict: if a bull AND a bear setup both fire, the winner must beat the
    losing-direction's top by `dominance_gap` confidence points. Else None.
    """
    if not setups:
        return None
    top = setups[0]
    if top.confidence < min_confidence:
        return None
    other_dir = "bearish" if top.direction == "bullish" else "bullish"
    other_top = next((s for s in setups if s.direction == other_dir), None)
    if other_top and (top.confidence - other_top.confidence) < dominance_gap:
        return None
    return top
