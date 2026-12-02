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
  flow      VETO since 2026-12-02 (Shan): passes unless filtered flow points AGAINST the
            trade (opposing score >= FLOW_MIN_SCORE and opposing premium > aligned).
            No flow = pass (106/113 signals on 12-02 had none; index flow is excluded,
            so SPY/QQQ could never pass the old requirement). flow_state records
            aligned / none / opposing so the three can be graded apart.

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


def significant_nodes(analysis):
    from .key_levels import significant_nodes as _sn
    return _sn(analysis)


def _all_levels(analysis, chart_read) -> list[tuple]:
    """(price, label, meaningful?, strong?) from Levels v2 (session + chart + GEX
    map, clustered). Meaningful = premium or confluence; strong = strength >= 3
    or a King / Ceiling / Floor (levels price must clear before any target beyond)."""
    out: list[tuple] = []
    try:
        from .key_levels import build_key_levels
        for l in build_key_levels(analysis, chart_read, max_levels=40):
            label = l.sources if (l.sources and "+" in l.sources) else l.name
            strong = l.strength >= 3 or l.name in ("King", "Ceiling", "Floor")
            out.append((float(l.price), label, l.tier == "premium" or l.strength >= 2, strong))
    except Exception:
        pass
    return out


def _blocker(levels, entry: float, t1_lvl, direction: str):
    """A strong level between entry and T1 caps the trade: it becomes the T1."""
    if t1_lvl is None:
        return None
    lo_b = entry * (1 + SIDE_TOL_BPS / 10000) if direction == "bullish" else t1_lvl[0]
    hi_b = t1_lvl[0] if direction == "bullish" else entry * (1 - SIDE_TOL_BPS / 10000)
    inside = [l for l in levels if l[3] and lo_b < l[0] < hi_b]
    if not inside:
        return t1_lvl
    return min(inside, key=lambda l: l[0]) if direction == "bullish" else max(inside, key=lambda l: l[0])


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
        good = [l for l in ahead if l[2]]
        t1_lvl = min(good or ahead, key=lambda l: l[0]) if ahead else None
        t1_lvl = _blocker(levels, entry, t1_lvl, "bullish")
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
        good = [l for l in ahead if l[2]]
        t1_lvl = max(good or ahead, key=lambda l: l[0]) if ahead else None
        t1_lvl = _blocker(levels, entry, t1_lvl, "bearish")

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
        for price, label, premium, _strong in _all_levels(analysis, chart_read):
            d = (price - entry) / entry * 10000
            side_ok = (d <= LOCATION_BPS) if direction == "bullish" else (d >= -LOCATION_BPS)
            if premium and side_ok and abs(d) <= LOCATION_BPS:
                location_ok, location_note = True, f"{label} {d:+.0f}bps"
                break

    # 2026-12-02: flow is a VETO, not a requirement (see module docstring).
    flow_ok, flow_state, flow_note = True, "none", "no flow (neutral)"
    try:
        from .setups import _flow_summary
        f = _flow_summary(alerts, direction)
        other = "bearish" if direction == "bullish" else "bullish"
        opp_score = _flow_summary(alerts, other)["aligned_score"]
        opp = f["bearish_premium"] if direction == "bullish" else f["bullish_premium"]
        if f["aligned_score"] >= FLOW_MIN_SCORE and f["aligned_premium"] > opp:
            flow_state = "aligned"
        elif opp_score >= FLOW_MIN_SCORE and opp > f["aligned_premium"]:
            flow_ok, flow_state = False, "opposing"
        if f["aligned_score"] or opp_score:
            flow_note = (f"{flow_state}: aligned score {f['aligned_score']:.1f} ${f['aligned_premium']/1e6:.2f}M "
                         f"vs opposing {opp_score:.1f} ${opp/1e6:.2f}M (side unknown)")
    except Exception:
        pass

    # ADR rule (2026-12-01, Shan): calls need a clean close ABOVE the upper ADR
    # line, puts a clean close BELOW the lower one. Required to be SHOWN; it
    # does not change the score (so quiet data shows what the rule adds).
    adr_state = (getattr(chart_read, "adr_state", "") or "") if chart_read is not None else ""
    adr_ok = (direction == "bullish" and adr_state == "above") or              (direction == "bearish" and adr_state == "below")
    adr_note = (getattr(chart_read, "adr_note", "") or "no ADR") if chart_read is not None else "no ADR"

    votes = int(regime_ok) + int(location_ok) + int(flow_ok)
    conf = (70 + 10 * votes) if pa else 0
    return {
        "pa": pa, "regime": regime_ok, "location": location_ok, "flow": flow_ok,
        "regime_note": regime or "unknown", "location_note": location_note, "flow_note": flow_note,
        "flow_state": flow_state,
        "adr": adr_ok, "adr_note": adr_note,
        "votes": votes, "confidence": conf,
    }


def checklist_line(c: dict) -> str:
    mark = lambda b: "Y" if b else "-"
    return (f"Checklist PA {mark(c.get('pa'))} | regime {mark(c.get('regime'))} ({c.get('regime_note')}) | "
            f"location {mark(c.get('location'))} {c.get('location_note') or ''} | flow {mark(c.get('flow'))} | "
            f"ADR {mark(c.get('adr'))} ({c.get('adr_note')})")


def plan_line(p: dict) -> str:
    if not p:
        return "Plan: none"
    rr = f"{p['rr']:.1f}:1" if p.get("rr") is not None else "n/a"
    t1 = f"${p['t1']:.2f} ({p.get('t1_label')})" if p.get("t1") is not None else "none"
    return (f"Plan: entry ${p['entry']:.2f} | stop ${p['stop']:.2f} ({p.get('stop_label')}) | "
            f"T1 {t1} | R:R {rr} | {'FIRE' if p.get('gate') == 'fire' else 'TRACK (<3:1)'}")


# ---------- Tags + visibility (2026-12-01, Shan: "scalp/big long/short", "be more selective") ----------
BIG_ATR_FRACTION = 0.5     # target >= half the ticker's daily ATR away = BIG move
DEFAULT_ATR_PCT = 1.2
SHOW_MIN_VOTES = 3         # shown = every evidence family agrees ...
SHOW_MIN_RR = 3.0          # ... and the plan is >= 3:1. Everything else is collected quietly.


def signal_tag(direction: str, plan: dict, chart_read) -> tuple[str, str]:
    """Return (tag, horizon). SCALP = target inside half a daily ATR -> 0DTE;
    BIG = target at least half a daily ATR away -> weekly (needs time)."""
    side = "LONG" if direction == "bullish" else "SHORT"
    entry, t1 = (plan or {}).get("entry"), (plan or {}).get("t1")
    atr = getattr(chart_read, "atr_pct", None) or DEFAULT_ATR_PCT
    atr = min(max(atr, 0.6), 4.0)   # clamp: split/gap artifacts can read 9%+
    if not entry or t1 is None:
        return f"SCALP {side}", "0dte"
    move = abs(t1 - entry) / entry * 100
    big = move >= BIG_ATR_FRACTION * atr
    return (f"BIG {side}" if big else f"SCALP {side}"), ("weekly" if big else "0dte")


def visibility(checklist_d: dict, plan: dict) -> str:
    # 2026-12-02 (Shan): ADR is GRADED, not required. On 12-02 0 of 140 signals had an ADR
    # clean close AND R:R >= 3 (fades at extremes rarely close beyond the ADR line in the
    # trade direction). The ADR result stays in checklist_json and on /performance.
    votes = (checklist_d or {}).get("votes", 0)
    rr = (plan or {}).get("rr")
    return "shown" if (votes >= SHOW_MIN_VOTES and rr is not None and rr >= SHOW_MIN_RR) else "quiet"
