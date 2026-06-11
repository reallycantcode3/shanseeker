"""Confluence Checklist — synthesizes GEX + Chart + Flow + Context into a
pass/fail/neutral grid showing how many indicators agree on the trade direction.

Returns a Checklist object with:
- checks: list of CheckItem (category, name, status, reason)
- score: passes / total
- verdict: HIGH / MIXED / WEAK / CONFLICTED
- watchouts: list of risk flags that don't fail the score but matter
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import pytz

from .analyzer import GexAnalysis, KeyLevels, PriceTargets, MultiWindowDynamics
from .chart_analyzer import ChartRead

ET = pytz.timezone("America/New_York")


@dataclass
class CheckItem:
    category: str        # 'gex' | 'chart' | 'flow' | 'context'
    name: str
    status: str          # 'pass' | 'fail' | 'neutral'
    reason: str


@dataclass
class Watchout:
    severity: str        # 'high' | 'medium' | 'low'
    message: str


@dataclass
class Checklist:
    bias: str            # the direction being evaluated (bullish/bearish/neutral)
    checks: list[CheckItem] = field(default_factory=list)
    watchouts: list[Watchout] = field(default_factory=list)
    passes: int = 0
    fails: int = 0
    neutrals: int = 0
    score_pct: float = 0.0
    verdict: str = ""    # 'HIGH' | 'MIXED' | 'WEAK' | 'CONFLICTED'
    verdict_note: str = ""


def build_checklist(
    analysis: GexAnalysis,
    levels: KeyLevels,
    targets: PriceTargets,
    multi: Optional[MultiWindowDynamics],
    chart: Optional[ChartRead],
    flow_summary: Optional[dict],
) -> Checklist:
    bias = targets.bias
    cl = Checklist(bias=bias)

    # ---------- GEX checks ----------
    # 1. Regime supports direction
    if bias == "bullish":
        if analysis.regime == "positive" and analysis.max_pos_wall and analysis.max_pos_wall.strike > analysis.spot_price:
            cl.checks.append(CheckItem("gex", "Regime supports direction", "pass",
                f"Positive gamma ({analysis.regime_strength}); top wall ${analysis.max_pos_wall.strike:.2f} above spot"))
        elif analysis.regime == "negative":
            cl.checks.append(CheckItem("gex", "Regime supports direction", "neutral",
                f"Negative gamma — bullish setup needs upside breakout, not pin"))
        else:
            cl.checks.append(CheckItem("gex", "Regime supports direction", "fail",
                "Positive gamma but main magnet not above spot"))
    elif bias == "bearish":
        if analysis.regime == "negative":
            cl.checks.append(CheckItem("gex", "Regime supports direction", "pass",
                f"Negative gamma ({analysis.regime_strength}) — moves down amplify"))
        else:
            cl.checks.append(CheckItem("gex", "Regime supports direction", "fail",
                f"Positive gamma — dealers defend dips, fighting bearish setup"))
    else:
        cl.checks.append(CheckItem("gex", "Regime supports direction", "neutral",
            "Neutral bias — no directional GEX confirmation"))

    # 2. Price near a key level
    if levels.king_node and abs(levels.king_node.distance_pct) <= 2.0:
        cl.checks.append(CheckItem("gex", "Price near a key level", "pass",
            f"King node ${levels.king_node.strike:.2f} is {levels.king_node.distance_pct:+.2f}% away"))
    elif levels.resistances and abs(levels.resistances[0].distance_pct) <= 2.0:
        r = levels.resistances[0]
        cl.checks.append(CheckItem("gex", "Price near a key level", "pass",
            f"{r.rank} at ${r.strike:.2f} ({r.distance_pct:+.2f}%)"))
    elif levels.supports and abs(levels.supports[0].distance_pct) <= 2.0:
        s = levels.supports[0]
        cl.checks.append(CheckItem("gex", "Price near a key level", "pass",
            f"{s.rank} at ${s.strike:.2f} ({s.distance_pct:+.2f}%)"))
    else:
        cl.checks.append(CheckItem("gex", "Price near a key level", "neutral",
            "No key wall within 2% — setup may need time to develop"))

    # 3. GEX dynamics — intraday/swing accumulation in the direction
    dyn_intraday = multi.intraday if multi else None
    dyn_swing = multi.swing if multi else None
    if dyn_intraday and dyn_intraday.growing_strikes:
        g = dyn_intraday.growing_strikes[0]
        # bullish: growing GEX above spot is supportive
        if (bias == "bullish" and g.strike > analysis.spot_price) or \
           (bias == "bearish" and g.strike < analysis.spot_price):
            cl.checks.append(CheckItem("gex", "GEX dynamics confirm", "pass",
                f"Growing at ${g.strike:.2f} (Δ {g.delta/1e9:+.2f}B intraday)"))
        else:
            cl.checks.append(CheckItem("gex", "GEX dynamics confirm", "neutral",
                f"Intraday growth at ${g.strike:.2f} but on the wrong side of spot"))
    elif dyn_swing and dyn_swing.growing_strikes:
        g = dyn_swing.growing_strikes[0]
        if (bias == "bullish" and g.strike > analysis.spot_price) or \
           (bias == "bearish" and g.strike < analysis.spot_price):
            days = dyn_swing.elapsed_minutes / 1440 if dyn_swing.elapsed_minutes else 1
            cl.checks.append(CheckItem("gex", "GEX dynamics confirm", "pass",
                f"Multi-day accumulation at ${g.strike:.2f} over {days:.1f}d"))
        else:
            cl.checks.append(CheckItem("gex", "GEX dynamics confirm", "neutral",
                "Swing accumulation on opposite side"))
    else:
        cl.checks.append(CheckItem("gex", "GEX dynamics confirm", "neutral",
            "Not enough snapshot history yet to evaluate dynamics"))

    # ---------- Chart checks ----------
    if chart:
        # 4. Daily trend matches bias
        if bias == "bullish" and chart.trend == "bullish":
            cl.checks.append(CheckItem("chart", "Daily trend matches bias", "pass",
                f"Bullish trend ({chart.trend_strength}); EMA stack {chart.ema_stack}"))
        elif bias == "bearish" and chart.trend == "bearish":
            cl.checks.append(CheckItem("chart", "Daily trend matches bias", "pass",
                f"Bearish trend ({chart.trend_strength}); EMA stack {chart.ema_stack}"))
        elif (bias == "bullish" and chart.trend == "bearish") or \
             (bias == "bearish" and chart.trend == "bullish"):
            cl.checks.append(CheckItem("chart", "Daily trend matches bias", "fail",
                f"Chart trend is {chart.trend}, conflicts with {bias} bias"))
        else:
            cl.checks.append(CheckItem("chart", "Daily trend matches bias", "neutral",
                f"Chart trend {chart.trend} — no strong directional support"))

        # 5. VWAP confirms intraday direction
        if chart.vwap_position == "above" and bias == "bullish":
            cl.checks.append(CheckItem("chart", "VWAP confirms direction", "pass",
                f"Price above VWAP by {abs(chart.vwap_distance_pct):.2f}% — intraday momentum bullish"))
        elif chart.vwap_position == "below" and bias == "bearish":
            cl.checks.append(CheckItem("chart", "VWAP confirms direction", "pass",
                f"Price below VWAP by {abs(chart.vwap_distance_pct):.2f}% — intraday momentum bearish"))
        elif chart.vwap_position == "above" and bias == "bearish":
            cl.checks.append(CheckItem("chart", "VWAP confirms direction", "fail",
                "Price above VWAP but bias is bearish"))
        elif chart.vwap_position == "below" and bias == "bullish":
            cl.checks.append(CheckItem("chart", "VWAP confirms direction", "fail",
                "Price below VWAP but bias is bullish"))
        else:
            cl.checks.append(CheckItem("chart", "VWAP confirms direction", "neutral",
                "VWAP unavailable (outside session?)"))

        # 6. Momentum (RSI + MACD)
        if chart.rsi14 is not None and chart.macd_hist is not None:
            rsi = chart.rsi14
            macd_dir = chart.macd_state
            if bias == "bullish":
                if 50 <= rsi <= 70 and macd_dir == "rising":
                    cl.checks.append(CheckItem("chart", "Momentum confirms", "pass",
                        f"RSI {rsi:.0f} healthy + MACD rising"))
                elif rsi > 70 and macd_dir == "rising":
                    cl.checks.append(CheckItem("chart", "Momentum confirms", "neutral",
                        f"RSI {rsi:.0f} overbought — momentum stretched"))
                elif rsi < 50 or macd_dir == "falling":
                    cl.checks.append(CheckItem("chart", "Momentum confirms", "fail",
                        f"RSI {rsi:.0f}, MACD {macd_dir} — momentum not confirming"))
                else:
                    cl.checks.append(CheckItem("chart", "Momentum confirms", "neutral",
                        f"RSI {rsi:.0f}, MACD {macd_dir}"))
            elif bias == "bearish":
                if 30 <= rsi <= 50 and macd_dir == "falling":
                    cl.checks.append(CheckItem("chart", "Momentum confirms", "pass",
                        f"RSI {rsi:.0f} weakening + MACD falling"))
                elif rsi < 30:
                    cl.checks.append(CheckItem("chart", "Momentum confirms", "neutral",
                        f"RSI {rsi:.0f} oversold — bounce risk"))
                else:
                    cl.checks.append(CheckItem("chart", "Momentum confirms", "fail",
                        f"RSI {rsi:.0f}, MACD {macd_dir} — momentum supports the upside"))
            else:
                cl.checks.append(CheckItem("chart", "Momentum confirms", "neutral",
                    f"RSI {rsi:.0f}, MACD {macd_dir}"))

        # 7. Volume supports
        if chart.volume_state == "heavy":
            cl.checks.append(CheckItem("chart", "Volume supports", "pass",
                f"Volume {chart.volume_ratio:.2f}× 20d avg — institutional participation"))
        elif chart.volume_state == "light":
            cl.checks.append(CheckItem("chart", "Volume supports", "fail",
                f"Volume {chart.volume_ratio:.2f}× — light, may lack conviction"))
        elif chart.volume_state == "normal":
            cl.checks.append(CheckItem("chart", "Volume supports", "neutral",
                f"Volume {chart.volume_ratio:.2f}× — normal"))

    # ---------- Flow checks ----------
    if flow_summary and flow_summary.get("total", 0) > 0:
        bull_p = flow_summary.get("bullish_premium", 0)
        bear_p = flow_summary.get("bearish_premium", 0)
        if bias == "bullish":
            if bull_p > bear_p * 1.5 and flow_summary["bullish_count"] >= 2:
                cl.checks.append(CheckItem("flow", "Flow agrees with direction", "pass",
                    f"{flow_summary['bullish_count']} bullish alerts (${bull_p/1e6:.1f}M) vs {flow_summary['bearish_count']} bearish"))
            elif bear_p > bull_p * 1.5:
                cl.checks.append(CheckItem("flow", "Flow agrees with direction", "fail",
                    f"Flow leaning bearish: ${bear_p/1e6:.1f}M puts vs ${bull_p/1e6:.1f}M calls"))
            else:
                cl.checks.append(CheckItem("flow", "Flow agrees with direction", "neutral",
                    f"Mixed flow: ${bull_p/1e6:.1f}M calls vs ${bear_p/1e6:.1f}M puts"))
        elif bias == "bearish":
            if bear_p > bull_p * 1.5 and flow_summary["bearish_count"] >= 2:
                cl.checks.append(CheckItem("flow", "Flow agrees with direction", "pass",
                    f"{flow_summary['bearish_count']} bearish alerts (${bear_p/1e6:.1f}M)"))
            elif bull_p > bear_p * 1.5:
                cl.checks.append(CheckItem("flow", "Flow agrees with direction", "fail",
                    f"Flow leaning bullish: ${bull_p/1e6:.1f}M calls vs ${bear_p/1e6:.1f}M puts"))
            else:
                cl.checks.append(CheckItem("flow", "Flow agrees with direction", "neutral",
                    "Mixed flow"))
        else:
            cl.checks.append(CheckItem("flow", "Flow agrees with direction", "neutral",
                "Neutral bias — flow check skipped"))
    else:
        cl.checks.append(CheckItem("flow", "Flow agrees with direction", "neutral",
            "No flow alerts captured yet (after-hours or quiet ticker)"))

    # ---------- Context check: time of day ----------
    now_et = datetime.now(ET)
    is_weekday = now_et.weekday() < 5
    minutes_to_close = (16 - now_et.hour) * 60 - now_et.minute
    if not is_weekday:
        cl.checks.append(CheckItem("context", "Time-of-day favorable", "neutral",
            "Weekend — markets closed"))
    elif 0 <= minutes_to_close <= 120 and is_weekday and now_et.hour >= 9:
        cl.checks.append(CheckItem("context", "Time-of-day favorable", "pass",
            "Last 2 hours — gamma effects strongest"))
    elif minutes_to_close < 0 or now_et.hour < 9:
        cl.checks.append(CheckItem("context", "Time-of-day favorable", "neutral",
            "Outside regular trading hours"))
    elif minutes_to_close > 240:
        cl.checks.append(CheckItem("context", "Time-of-day favorable", "neutral",
            "Morning session — gamma pin effects weaker; needs more confluence"))
    else:
        cl.checks.append(CheckItem("context", "Time-of-day favorable", "pass",
            "Afternoon session — solid window for GEX setups"))

    # ---------- Watchouts (risks that don't fail score) ----------
    if chart and chart.rsi14 is not None:
        if chart.rsi14 >= 75:
            cl.watchouts.append(Watchout("medium",
                f"RSI {chart.rsi14:.0f} stretched — bounce/pullback risk before continuation"))
        elif chart.rsi14 <= 25:
            cl.watchouts.append(Watchout("medium",
                f"RSI {chart.rsi14:.0f} extremely oversold — mean reversion bounce risk"))

    if chart and chart.volatility_state == "compression":
        cl.watchouts.append(Watchout("low",
            "Volatility compressed (low ATR / tight bands) — move may take time to develop"))
    elif chart and chart.volatility_state == "expansion":
        cl.watchouts.append(Watchout("low",
            "Volatility expanding — wider stops needed, more whip risk"))

    if chart and chart.last_candle_state in ("rejection_top", "bearish_breakdown") and bias == "bullish":
        cl.watchouts.append(Watchout("high",
            f"Last 5m candle: {chart.last_candle_state.replace('_', ' ')} — immediate caution for bullish entry"))
    elif chart and chart.last_candle_state in ("rejection_bottom", "bullish_breakout") and bias == "bearish":
        cl.watchouts.append(Watchout("high",
            f"Last 5m candle: {chart.last_candle_state.replace('_', ' ')} — immediate caution for bearish entry"))

    if analysis.gamma_flip and analysis.flip_distance_pct is not None:
        if abs(analysis.flip_distance_pct) < 0.5:
            cl.watchouts.append(Watchout("high",
                f"Price within 0.5% of gamma flip ${analysis.gamma_flip:.2f} — regime change risk"))

    # Missing data hints
    if not chart:
        cl.watchouts.append(Watchout("low",
            "No chart read — couldn't fetch bars. Score is GEX + flow only."))
    if not multi or not multi.has_intraday():
        cl.watchouts.append(Watchout("low",
            "No intraday history yet (shanseeker just started) — dynamics check is partial"))

    # ---------- Score + verdict ----------
    cl.passes = sum(1 for c in cl.checks if c.status == "pass")
    cl.fails = sum(1 for c in cl.checks if c.status == "fail")
    cl.neutrals = sum(1 for c in cl.checks if c.status == "neutral")
    total = len(cl.checks)
    cl.score_pct = (cl.passes / total * 100) if total else 0

    if cl.fails >= 2:
        cl.verdict = "CONFLICTED"
        cl.verdict_note = f"{cl.fails} checks failing — wait for cleaner setup"
    elif cl.passes >= total * 0.7:
        cl.verdict = "HIGH"
        cl.verdict_note = f"{cl.passes}/{total} signals aligned — strong confluence"
    elif cl.passes >= total * 0.5:
        cl.verdict = "MIXED"
        cl.verdict_note = f"{cl.passes}/{total} passing, {cl.neutrals} neutral — partial confluence"
    else:
        cl.verdict = "WEAK"
        cl.verdict_note = f"Only {cl.passes}/{total} passing — wait for more alignment"

    return cl
