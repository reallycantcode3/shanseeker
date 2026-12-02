"""Context recorded with every signal (2026-12-02, Shan: "record more parameters
so we can see which of these were better / worse").

build_context() runs at fire time in the collector and returns a flat dict that
is stored on alerts_log.context_json. Everything comes from data the collector
already holds (chart read, GEX analysis, SPY's cached chart read, today's scan
report, cached George OI, the game-plan read). No new API calls except what
those caches already make. Never raises.

Fields (all optional; missing = not measured):
  time_bucket, minutes_since_open
  vwap_side, vwap_dist_pct, with_vwap          trade direction vs ticker VWAP
  spy_vwap_side, spy_aligned                   market tailwind (SPY vs its VWAP)
  trend, trend_strength, with_trend            daily EMA trend vs trade direction
  rsi14, rsi_state, volume_ratio, volume_state, atr_pct, volatility_state
  adr_used_pct                                 today's range as % of the 14d ADR
  adr_pos                                      spot between ADR Low (0) and ADR High (1)
  pd_zone                                      above PDH / inside / below PDL
  from_high_pct, from_low_pct, min_since_high, min_since_low
  candle                                       last closed 5m candle read
  gamma_regime, king_dist_pct, toward_king     trade points at the King node or away
  scan_rank, scan_score, scan_pick             today's Opportunity Scanner rank; pick = a daily hot add
  gp_pattern, gp_bias, gp_status, gp_picture_bias, gp_agrees
  oi_lean                                      George OI adds near spot: calls / puts / mixed
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

log = logging.getLogger("signal_context")
ET = ZoneInfo("America/New_York")


def _bucket(hm: int) -> str:
    return ("09:30-10:15" if hm < 1015 else "10:15-12:00" if hm < 1200 else
            "12:00-14:00" if hm < 1400 else "14:00-15:00" if hm < 1500 else "15:00-16:00")


def _r(x, n=2):
    try:
        return round(float(x), n)
    except Exception:
        return None


def build_context(ticker: str, direction: str, spot: float, chart_read=None, analysis=None) -> dict:
    ctx: dict = {}
    long_ = direction == "bullish"
    try:
        now = datetime.now(ET)
        hm = now.hour * 100 + now.minute
        ctx["time_bucket"] = _bucket(hm)
        ctx["minutes_since_open"] = max(0, (now.hour * 60 + now.minute) - (9 * 60 + 30))
    except Exception:
        pass

    cr = chart_read
    if cr is not None:
        try:
            ctx["vwap_side"] = cr.vwap_position or None
            ctx["vwap_dist_pct"] = _r(cr.vwap_distance_pct)
            if cr.vwap_position in ("above", "below"):
                ctx["with_vwap"] = (cr.vwap_position == "above") == long_
            ctx["trend"], ctx["trend_strength"] = cr.trend, cr.trend_strength
            if cr.trend in ("bullish", "bearish"):
                ctx["with_trend"] = (cr.trend == "bullish") == long_
            ctx["rsi14"], ctx["rsi_state"] = _r(cr.rsi14, 1), cr.rsi_state or None
            ctx["volume_ratio"], ctx["volume_state"] = _r(cr.volume_ratio), cr.volume_state or None
            ctx["atr_pct"], ctx["volatility_state"] = _r(cr.atr_pct), cr.volatility_state or None
            if cr.adr and cr.today_high and cr.today_low:
                ctx["adr_used_pct"] = _r((cr.today_high - cr.today_low) / cr.adr * 100, 0)
            if cr.adr_upper and cr.adr_lower and cr.adr_upper > cr.adr_lower:
                ctx["adr_pos"] = _r((spot - cr.adr_lower) / (cr.adr_upper - cr.adr_lower))
            if cr.pdh and cr.pdl:
                ctx["pd_zone"] = "above PDH" if spot > cr.pdh else "below PDL" if spot < cr.pdl else "inside PD range"
            if cr.today_high:
                ctx["from_high_pct"] = _r((spot / cr.today_high - 1) * 100)
            if cr.today_low:
                ctx["from_low_pct"] = _r((spot / cr.today_low - 1) * 100)
            ctx["min_since_high"] = cr.minutes_since_today_high
            ctx["min_since_low"] = cr.minutes_since_today_low
            ctx["candle"] = cr.last_candle_state or None
        except Exception as e:
            log.debug("context chart %s: %s", ticker, e)

    try:   # market tailwind: SPY vs its VWAP (cached chart read; no new call within 5 min)
        from .chart_analyzer import analyze_chart
        spy = analyze_chart("SPY") if ticker.upper() != "SPY" else cr
        if spy is not None and spy.vwap_position in ("above", "below"):
            ctx["spy_vwap_side"] = spy.vwap_position
            ctx["spy_aligned"] = (spy.vwap_position == "above") == long_
    except Exception:
        pass

    if analysis is not None:
        try:
            ctx["gamma_regime"] = getattr(analysis, "regime", None)
            from .key_levels import significant_nodes
            nodes = significant_nodes(analysis)
            if nodes:
                king = max(nodes, key=lambda x: abs(x[1]))[0]
                ctx["king_dist_pct"] = _r((king / spot - 1) * 100)
                ctx["toward_king"] = (king > spot) == long_
        except Exception as e:
            log.debug("context gex %s: %s", ticker, e)

    try:
        from .premarket_scanner import latest_scan_report
        rep = latest_scan_report() or {}
        if rep.get("date_str") == datetime.now(ET).strftime("%Y-%m-%d"):
            ranked = sorted(rep.get("report") or [], key=lambda x: -(x.get("pm_score") or 0))
            for i, x in enumerate(ranked):
                if (x.get("ticker") or "").upper() == ticker.upper():
                    ctx["scan_rank"], ctx["scan_score"] = i + 1, _r(x.get("pm_score"), 1)
                    break
            ctx["scan_pick"] = ticker.upper() in [t.upper() for t in rep.get("hot_adds") or []]   # daily hot add, not the base list
    except Exception:
        pass

    try:
        from .game_plan import plan_for
        gp = plan_for(ticker)
        if gp:
            pat = gp.get("pattern") or {}
            ctx["gp_pattern"] = pat.get("name")
            ctx["gp_bias"] = pat.get("bias")
            ctx["gp_status"] = pat.get("status")
            ctx["gp_picture_bias"] = (gp.get("picture") or {}).get("bias")
            if pat.get("bias") in ("bull", "bear"):
                ctx["gp_agrees"] = (pat["bias"] == "bull") == long_
    except Exception as e:
        log.debug("context game plan %s: %s", ticker, e)

    try:   # George OI lean from today's cache only (strike_detail writes it); never a network call here
        from .strike_detail import CACHE
        f = CACHE / datetime.now(ET).strftime("%Y-%m-%d") / f"{ticker.upper()}.json"
        if f.exists():
            oi = json.loads(f.read_text())
            near = [c for c in oi.get("increases") or [] if (c.get("dist") or 99) <= 5 and not c.get("lotto")]
            calls = sum(c.get("d_oi") or 0 for c in near if c.get("side") == "C")
            puts = sum(c.get("d_oi") or 0 for c in near if c.get("side") == "P")
            if calls or puts:
                ctx["oi_lean"] = "calls" if calls >= 2 * puts else "puts" if puts >= 2 * calls else "mixed"
    except Exception:
        pass
    return {k: v for k, v in ctx.items() if v is not None}
