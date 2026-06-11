"""Day Plan — per-ticker morning game plan, built mechanically from live data.

The proactive sibling of the Trade Now rail: Trade Now reacts to fires;
the Day Plan says BEFORE anything fires "here is each ticker's battlefield
and the playbook for it." No AI calls — every line derives from measured
rules:

  POSITIVE gamma  → pin/mean-revert tape. Walls are magnets. The playbook
                    is FADE THE EDGES — and specifically, fading INTO
                    strength (bearish at the call wall) is the system's only
                    robustly positive macro cell on session-capped data
                    (+0.14%/trade, n=421, 16 days). Chasing breakouts in
                    positive gamma measured -0.81%.
  NEGATIVE gamma  → amplification tape. Walls are accelerators, not magnets.
                    Fading is fighting the dealers; the playbook is GO-WITH
                    displacement through levels, with respect for the speed.

Levels come from the live weekly-filtered GEX book (call/put walls, flip),
chart context (VWAP side, trend) from the cached chart read.

Honesty contract: the bias labels are regime mechanics, not predictions.
Cards say what kind of day the dealer book implies and which measured
setups fit it — never "this will go up."
"""
from __future__ import annotations

import logging
import time
from typing import Optional

log = logging.getLogger("day_plan")

# Indexes lead the plan; single names follow. SPX intentionally absent —
# user doesn't trade it; IWM/SPY/QQQ are the index vehicles here.
PLAN_TICKERS = ["SPY", "QQQ", "IWM", "NVDA", "META", "AAPL",
                "AMZN", "GOOGL", "TSLA", "AVGO"]


def _plan_for(ticker: str) -> Optional[dict]:
    from .snapshots import snapshot_at_or_before
    from .weekly_filter import filter_to_weekly
    from .analyzer import analyze
    from .dealer_regime import classify

    snap = snapshot_at_or_before(ticker, time.time())
    if snap is None:
        return None
    a = analyze(filter_to_weekly(snap))
    if not a or a.spot_price <= 0:
        return None
    regime = classify(ticker=ticker, total_net_gex=a.total_net_gex)

    chart = None
    try:
        from .chart_analyzer import analyze_chart
        chart = analyze_chart(ticker)
    except Exception:
        pass

    spot = a.spot_price
    cw = a.max_pos_wall
    pw = a.max_neg_wall
    neg = a.regime == "negative"

    # ── mechanical playbook ──
    if neg:
        bias = "EXPANSION — go-with, don't fade"
        play = []
        if cw and cw.strike > spot:
            play.append(f"break + hold above {cw.strike:g} accelerates up "
                        f"(wall = accelerator in neg gamma)")
        if pw and pw.strike < spot:
            play.append(f"loss of {pw.strike:g} accelerates down")
        play_text = ("; ".join(play) or
                     "trade displacement continuation through levels")
        avoid = ("fading moves — dealers amplify here; bullish knife-catches "
                 "in neg gamma measured -0.57%/trade")
    else:
        bias = "RANGE — fade the edges toward magnets"
        play = []
        if cw and cw.strike > spot:
            play.append(f"fade strength into {cw.strike:g} call wall "
                        f"({cw.distance_pct:+.1f}%) — bearish-at-the-wall is "
                        f"the measured +EV play in positive gamma")
        if pw and pw.strike < spot:
            play.append(f"long only on confirmed hold of {pw.strike:g} "
                        f"put wall ({pw.distance_pct:+.1f}%)")
        play_text = "; ".join(play) or "pin tape — wait for an edge touch"
        avoid = ("chasing breakouts — bullish-with-the-crowd in positive "
                 "gamma measured -0.81%/trade")

    levels = []
    if pw:
        levels.append({"name": "put wall", "price": pw.strike,
                       "dist_pct": round(pw.distance_pct, 2)})
    if a.gamma_flip and abs(a.flip_distance_pct or 99) <= 5:
        levels.append({"name": "gamma flip", "price": round(a.gamma_flip, 2),
                       "dist_pct": round(a.flip_distance_pct, 2)})
    if cw:
        levels.append({"name": "call wall", "price": cw.strike,
                       "dist_pct": round(cw.distance_pct, 2)})
    if chart and getattr(chart, "vwap", None):
        levels.append({"name": "vwap", "price": round(chart.vwap, 2),
                       "dist_pct": round((chart.vwap - spot) / spot * 100, 2)})
    levels.sort(key=lambda l: l["price"])

    return {
        "ticker": ticker,
        "spot": round(spot, 2),
        "gex_B": round(a.total_net_gex / 1e9, 2),
        "regime": a.regime,
        "regime_strength": a.regime_strength,
        "regime_key": regime.get("regime_key_3d") or regime.get("regime_key"),
        "narrative": regime.get("narrative"),
        "bias": bias,
        "play": play_text,
        "avoid": avoid,
        "levels": levels,
        "trend": getattr(chart, "trend", None) if chart else None,
        "trend_strength": getattr(chart, "trend_strength", None) if chart else None,
        "vwap_position": getattr(chart, "vwap_position", None) if chart else None,
        "rsi_state": getattr(chart, "rsi_state", None) if chart else None,
        "snapshot_age_min": _age_min(getattr(snap, "as_of", None)),
    }


def _age_min(as_of_iso) -> Optional[int]:
    """Minutes since the snapshot's ISO timestamp; None when unparseable."""
    if not as_of_iso:
        return None
    try:
        from datetime import datetime, timezone
        dt = datetime.fromisoformat(str(as_of_iso).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0, round((time.time() - dt.timestamp()) / 60))
    except Exception:
        return None


def build_day_plan(tickers: Optional[list[str]] = None) -> list[dict]:
    """Build the per-ticker plan list. Read-only; one snapshot + cached
    chart read per ticker, no network calls beyond the chart cache's own."""
    out = []
    for t in (tickers or PLAN_TICKERS):
        try:
            p = _plan_for(t)
            if p:
                out.append(p)
        except Exception as e:
            log.debug("day plan failed for %s: %s", t, e)
    return out
