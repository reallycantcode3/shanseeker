"""Package B (2026-12-01): evidence checklist + one plan per signal.

Replaces the summed 0-100 detector score with one vote per evidence family and
gives every signal ONE plan on the underlying (entry, stop, T1, R:R), per the
education: the chart forms the thesis, GEX confirms or vetoes, flow is evidence,
trade extremes, stops one node beyond, >= 3:1.

Families
  pa        price-action trigger on a CLOSED bar (required: only PA setups pass)
  regime    fade setups in +gamma, go-with setups in -gamma
  location  entry sits at an extreme: a premium key level or a significant GEX
            node within LOCATION_BPS on the deflection side
  flow      aligned, filtered flow outweighs opposing flow (tag, one vote max)

Confidence = 70 + 10 x (regime + location + flow): 70 / 80 / 90 / 100.
The 85 fire bar therefore means "PA trigger + at least 2 of the 3 families".

Plan (underlying)
  deflection  nearest level/node on the support (bullish) or resistance (bearish) side
  stop        the next level/node BEYOND the deflection ("one node beyond"),
              + padding in negative gamma (overshoot); fallback deflection -/+ 0.30%
  t1          the next level/node ahead at least T1_MIN_BPS from entry
  rr          |t1 - entry| / |entry - stop|
  gate        'fire' when rr >= RR_MIN, else 'track' (logged + measured, not pushed)
"""
from __future__ import annotations

from typing import Optional

PA_TYPES = {"level_rejection", "failed_break", "wall_rejection", "neg_gex_reversal",
            "disp_retrace_15m", "disp_retrace_1h"}
FADE_TYPES = {"level_rejection", "failed_break", "wall_rejection", "neg_gex_reversal"}
GO_WITH_TYPES = {"disp_retrace_15m", "disp_retrace_1h"}

LOCATION_BPS = 15          # "at the level"
NODE_MIN_FRACTION = 0.20   # a GEX node counts if |net| >= 20% of the book's biggest node
NODE_WINDOW_PCT = 3.0      # nodes considered within +/-3% of spot
T1_MIN_BPS = 20            # target must be at least this far ahead
STOP_MIN_BPS = 5           # the "next node beyond" must be at least this far past the deflection
NEG_GAMMA_PAD_PCT = 0.10   # Barney overshoot padding on the stop
FALLBACK_STOP_PCT = 0.30
RR_MIN = 3.0
SIDE_TOL_BPS = 5           # a level within 5 bps of entry still counts as on the right side
MIN_RISK_BPS = 10          # stop at least 0.10% from entry (noise floor)
FLOW_MIN_SCORE = 1.5


def significant_nodes(analysis) -> list[tuple[float, float]]:
    """(strike, net_gex) for nodes >= NODE_MIN_FRACTION of the book's largest |net|
    within NODE_WINDOW_PCT of spot. Book-relative, absolute-value ranked."""
    aggs = getattr(analysis, "aggregates", None) or []
    spot = getattr(analysis, "spot_price", 0) or 0
    if not aggs or spot <= 0:
        return []
    near = [a for a in aggs if abs(a.strike - spot) / spot * 100 <= NODE_WINDOW_PCT]
    if not near:
        return []
    biggest = max(abs(a.net_gex) for a in near) or 0
    if biggest <= 0:
        return []
    return [(a.strike, a.net_gex) for a in near if abs(a.net_gex) >= NODE_MIN_FRACTION * biggest]


def _all_levels(analysis, chart_read) -> list[tuple[float, str, bool]]:
    """(price, label, premium?) from key levels + significant GEX nodes."""
    out: list[tuple[float, str, bool]] = []
    try:
        from .key_levels import build_key_levels
        for l in build_key_levels(analysis, chart_read, max_levels=30):
            out.append((float(l.price), l.name, l.tier == "premium"))
    except Exception:
        pass
    for strike, net in significant_nodes(analysis):
        out.append((float(strike), f"{'+' if net >= 0 else '-'}GEX node ${strike:g}", True))
    return out


def build_plan(direction: str, entry: float, analysis, chart_read) -> dict:
    levels = sorted(_all_levels(analysis, chart_read), key=lambda x: x[0])
    neg_gamma = (getattr(analysis, "regime", "") or "") == "negative"
    if entry <= 0:
        return {}
    bps = lambda p: (p - entry) / entry * 10000

    tol = SIDE_TOL_BPS / 10000
    if direction == "bullish":
        # deflection = the closest support AT/BELOW entry (tiny tolerance)
        supports = [l for l in levels if l[0] <= entry * (1 + tol)]
        deflection = max(supports, key=lambda l: l[0]) if supports else None
        defl_px = deflection[0] if deflection else entry
        base = min(defl_px, entry)
        beyond = [l for l in levels if l[0] < base * (1 - STOP_MIN_BPS / 10000)]
        stop_lvl = max(beyond, key=lambda l: l[0]) if beyond else None
        stop = stop_lvl[0] if stop_lvl else base * (1 - FALLBACK_STOP_PCT / 100)
        if neg_gamma:
            stop *= (1 - NEG_GAMMA_PAD_PCT / 100)
        stop = min(stop, entry * (1 - MIN_RISK_BPS / 10000))
        ahead = [l for l in levels if bps(l[0]) >= T1_MIN_BPS]
        t1_lvl = min(ahead, key=lambda l: l[0]) if ahead else None
    else:
        resist = [l for l in levels if l[0] >= entry * (1 - tol)]
        deflection = min(resist, key=lambda l: l[0]) if resist else None
        defl_px = deflection[0] if deflection else entry
        base = max(defl_px, entry)
        beyond = [l for l in levels if l[0] > base * (1 + STOP_MIN_BPS / 10000)]
        stop_lvl = min(beyond, key=lambda l: l[0]) if beyond else None
        stop = stop_lvl[0] if stop_lvl else base * (1 + FALLBACK_STOP_PCT / 100)
        if neg_gamma:
            stop *= (1 + NEG_GAMMA_PAD_PCT / 100)
        stop = max(stop, entry * (1 + MIN_RISK_BPS / 10000))
        ahead = [l for l in levels if bps(l[0]) <= -T1_MIN_BPS]
        t1_lvl = max(ahead, key=lambda l: l[0]) if ahead else None

    t1 = t1_lvl[0] if t1_lvl else None
    risk = abs(entry - stop)
    rr = (abs(t1 - entry) / risk) if (t1 is not None and risk > 0) else None
    return {
        "entry": round(entry, 4),
        "deflection": round(defl_px, 4),
        "deflection_label": deflection[1] if deflection else "entry",
        "stop": round(stop, 4),
        "stop_label": (stop_lvl[1] if stop_lvl else "fallback 0.30%") + (" +neg-gamma pad" if neg_gamma else ""),
        "t1": round(t1, 4) if t1 is not None else None,
        "t1_label": t1_lvl[1] if t1_lvl else None,
        "rr": round(rr, 2) if rr is not None else None,
        "gate": "fire" if (rr is not None and rr >= RR_MIN) else "track",
    }


def checklist(setup_type: str, direction: str, entry: float, analysis, chart_read,
              alerts: Optional[list[dict]]) -> dict:
    regime = (getattr(analysis, "regime", "") or "").lower()
    pa = setup_type in PA_TYPES
    if setup_type in FADE_TYPES:
        regime_ok = regime == "positive"
    elif setup_type in GO_WITH_TYPES:
        regime_ok = regime == "negative"
    else:
        regime_ok = False

    location_ok = False
    location_note = ""
    if entry > 0:
        for price, label, premium in _all_levels(analysis, chart_read):
            d = (price - entry) / entry * 10000
            side_ok = (d <= LOCATION_BPS) if direction == "bullish" else (d >= -LOCATION_BPS)
            if premium and side_ok and abs(d) <= LOCATION_BPS:
                location_ok, location_note = True, f"{label} {d:+.0f}bps"
                break

    flow_ok = False
    flow_note = "no flow"
    try:
        from .setups import _flow_summary
        f = _flow_summary(alerts, direction)
        opp = f["bearish_premium"] if direction == "bullish" else f["bullish_premium"]
        flow_ok = f["aligned_score"] >= FLOW_MIN_SCORE and f["aligned_premium"] > opp
        flow_note = (f"aligned score {f['aligned_score']:.1f}, ${f['aligned_premium']/1e6:.2f}M "
                     f"vs ${opp/1e6:.2f}M opposing (side unknown)")
    except Exception:
        pass

    votes = int(regime_ok) + int(location_ok) + int(flow_ok)
    conf = (70 + 10 * votes) if pa else 0
    return {
        "pa": pa, "regime": regime_ok, "location": location_ok, "flow": flow_ok,
        "regime_note": regime or "unknown", "location_note": location_note, "flow_note": flow_note,
        "votes": votes, "confidence": conf,
    }


def checklist_line(c: dict) -> str:
    mark = lambda b: "Y" if b else "-"
    return (f"Checklist PA {mark(c.get('pa'))} | regime {mark(c.get('regime'))} ({c.get('regime_note')}) | "
            f"location {mark(c.get('location'))} {c.get('location_note') or ''} | flow {mark(c.get('flow'))}")


def plan_line(p: dict) -> str:
    if not p:
        return "Plan: none"
    rr = f"{p['rr']:.1f}:1" if p.get("rr") is not None else "n/a"
    t1 = f"${p['t1']:.2f} ({p.get('t1_label')})" if p.get("t1") is not None else "none"
    return (f"Plan: entry ${p['entry']:.2f} | stop ${p['stop']:.2f} ({p.get('stop_label')}) | "
            f"T1 {t1} | R:R {rr} | {'FIRE' if p.get('gate') == 'fire' else 'TRACK (<3:1)'}")
