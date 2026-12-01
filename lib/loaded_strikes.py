"""Loaded Strikes — composite score per strike across 4 components.

Each candidate strike gets a 0-100 score broken into:
  - gamma     (size of this strike's |GEX| as share of book)        weight 35
  - flow      (aligned recent flow premium near this strike)        weight 20
  - proximity (closer to spot = more actionable)                    weight 25
  - urgency   (0DTE concentration + growing/shrinking dynamics)     weight 20

Each strike is also classified into a role:
  - TARGET   = primary +GEX magnet above spot (or below for bearish bias)
  - PATH     = at spot or in the line between spot and TARGET
  - BARRIER  = significant wall on opposite side of move
  - (no tag) = ordinary candidate

Status:
  - BUILDING — GEX growing at this strike in the recent dynamics window
  - QUIET    — sizable GEX but flat dynamics
"""
from __future__ import annotations

from dataclasses import dataclass, asdict, field
from typing import Optional

from .analyzer import GexAnalysis, PriceTargets, StrikeExpDelta


@dataclass
class ScoreBreakdown:
    gamma: float        # 0..35
    flow: float         # 0..20
    proximity: float    # 0..25
    urgency: float      # 0..20

    @property
    def total(self) -> int:
        return int(round(self.gamma + self.flow + self.proximity + self.urgency))

    def to_dict(self) -> dict:
        d = asdict(self)
        d["total"] = self.total
        return d


@dataclass
class LoadedStrike:
    strike: float
    net_gex: float
    is_call_dominant: bool
    distance_bps: int            # signed bps from spot (e.g. +38 = 0.38% above)
    pct_of_book_gex: float       # 0..100
    breakdown: ScoreBreakdown
    score: int                   # = breakdown.total
    status: str                  # 'BUILDING' | 'QUIET'
    role: Optional[str]          # 'TARGET' | 'PATH' | 'BARRIER' | None
    note: str                    # short human-readable subtitle
    zero_dte_share: float        # 0..100
    dynamics_direction: str      # 'growing' | 'shrinking' | 'flat'
    dynamics_delta: float

    def to_dict(self) -> dict:
        d = asdict(self)
        d["breakdown"] = self.breakdown.to_dict()
        return d


# --------- weights (must sum to 100) ---------
W_GAMMA = 35
W_FLOW = 20
W_PROX = 25
W_URG = 20


def _proximity_score(strike: float, spot: float) -> tuple[float, int]:
    """Decay from 25 (at spot) to 0 (>=5% away). Returns (score, distance_bps)."""
    if spot <= 0:
        return 0.0, 0
    dist_pct = (strike - spot) / spot * 100
    distance_bps = int(round(dist_pct * 100))  # 1% = 100bps
    abs_pct = abs(dist_pct)
    if abs_pct >= 5:
        return 0.0, distance_bps
    # Smooth decay: 25 at 0%, ~12 at 1%, ~5 at 2.5%, 0 at 5%
    score = W_PROX * (1 - (abs_pct / 5)) ** 1.5
    return max(0.0, min(W_PROX, score)), distance_bps


def _gamma_score(strike_abs_gex: float, max_abs_in_book: float) -> float:
    if max_abs_in_book <= 0:
        return 0.0
    return W_GAMMA * (strike_abs_gex / max_abs_in_book)


def _flow_score(strike: float, alerts: Optional[list[dict]], spot: float) -> float:
    """Flow alerts within +/- 2% of the strike count; weighted by classified quality."""
    if not alerts or spot <= 0:
        return 0.0
    from .flow_quality import classify_alert
    aligned_weight = 0.0
    for a in alerts:
        a_strike = a.get("strike")
        if not a_strike:
            continue
        if abs(a_strike - strike) / spot * 100 > 2.0:
            continue
        cls = classify_alert(a)
        aligned_weight += cls["weight"]
    # 1 grenade-grade alert (w=3) at this strike = full 20 points
    return min(W_FLOW, aligned_weight * 6.5)


def _urgency_score(strike: float, per_exp_deltas: Optional[list[StrikeExpDelta]],
                   zero_dte_share: float) -> tuple[float, str, float]:
    """0DTE share + recent growing/shrinking dynamics. Returns (score, direction, delta)."""
    # 0DTE share contributes up to 10 of the 20 points
    dte_pts = min(10.0, zero_dte_share / 10)  # 100% 0DTE = 10 pts
    # Dynamics direction at this strike (across all expirations) contributes the rest
    direction = "flat"
    total_delta = 0.0
    mag_change = 0.0
    if per_exp_deltas:
        for d in per_exp_deltas:
            if abs(d.strike - strike) < 1e-6:
                total_delta += d.delta
                # B7 (2026-12-01): growth = MAGNITUDE change, sign-safe. A
                # negative node getting more negative is growing, not shrinking.
                mag_change += abs(d.net_gex_now) - abs(d.net_gex_then)
        if abs(mag_change) > 0:
            direction = "growing" if mag_change > 0 else "shrinking"
    dyn_pts = 0.0
    if direction == "growing":
        dyn_pts = 10.0
    elif direction == "shrinking":
        dyn_pts = 4.0  # not zero — movement still = information
    return dte_pts + dyn_pts, direction, total_delta


def _zero_dte_share_at_strike(strike: float,
                              per_exp_deltas: Optional[list[StrikeExpDelta]]) -> float:
    """Share of ABSOLUTE strike-level activity that's in today's expiration."""
    if not per_exp_deltas:
        return 0.0
    total = sum(abs(d.delta) for d in per_exp_deltas
                if abs(d.strike - strike) < 1e-6)
    if total <= 0:
        return 0.0
    z = sum(abs(d.delta) for d in per_exp_deltas
            if abs(d.strike - strike) < 1e-6 and d.bucket == "0dte")
    return (z / total) * 100


def _classify_role(strike: float, spot: float, targets: Optional[PriceTargets],
                   is_top_wall: bool) -> Optional[str]:
    if targets is None:
        return None
    pt1 = targets.primary_target
    sl = targets.key_support
    res = targets.key_resistance
    # TARGET = primary price target (regardless of bias)
    if pt1 is not None and abs(strike - pt1) < 0.01:
        return "TARGET"
    # at-spot or between spot and the target = PATH
    if pt1 is not None:
        lo, hi = (spot, pt1) if pt1 > spot else (pt1, spot)
        if lo - 0.01 <= strike <= hi + 0.01:
            return "PATH"
    if abs(strike - spot) / max(spot, 1) * 100 < 0.15:
        return "PATH"  # essentially at spot
    # BARRIER = strong opposite-side level (support if target is up, resistance if down)
    if sl is not None and abs(strike - sl) < 0.01:
        return "BARRIER"
    if res is not None and abs(strike - res) < 0.01:
        return "BARRIER"
    if is_top_wall and pt1 and ((pt1 > spot and strike < spot) or (pt1 < spot and strike > spot)):
        return "BARRIER"
    return None


def compute_loaded_strikes(
    analysis: GexAnalysis,
    targets: Optional[PriceTargets],
    alerts: Optional[list[dict]],
    per_exp_deltas: Optional[list[StrikeExpDelta]],
    max_strikes: int = 8,
    proximity_window_pct: float = 5.0,
) -> list[LoadedStrike]:
    """Score every meaningful strike within `proximity_window_pct` of spot.

    Returns top `max_strikes` sorted by composite score, descending.
    """
    spot = analysis.spot_price
    if spot <= 0 or not analysis.aggregates:
        return []
    # Pool of candidate strikes — within window AND non-trivial GEX
    candidates = [a for a in analysis.aggregates
                  if abs(a.strike - spot) / spot * 100 <= proximity_window_pct
                  and abs(a.net_gex) >= 1e7]  # at least $10M to even rank
    if not candidates:
        return []
    book_max = max(abs(a.net_gex) for a in candidates)
    book_total = sum(abs(a.net_gex) for a in candidates)
    top_wall_strike = max(candidates, key=lambda a: abs(a.net_gex)).strike

    out: list[LoadedStrike] = []
    for a in candidates:
        s = a.strike
        # Components
        g = _gamma_score(abs(a.net_gex), book_max)
        prox, dist_bps = _proximity_score(s, spot)
        zdte_share = _zero_dte_share_at_strike(s, per_exp_deltas)
        urg, direction, dyn_delta = _urgency_score(s, per_exp_deltas, zdte_share)
        flow = _flow_score(s, alerts, spot)

        breakdown = ScoreBreakdown(gamma=g, flow=flow, proximity=prox, urgency=urg)
        score = breakdown.total
        status = "BUILDING" if direction == "growing" else "QUIET"

        # Role tag
        role = _classify_role(s, spot, targets, is_top_wall=(s == top_wall_strike))

        # Subtitle
        pct_of_book = abs(a.net_gex) / book_total * 100 if book_total else 0
        note_parts = []
        if abs(s - spot) / spot * 100 < 0.1:
            note_parts.append("at spot")
        if pct_of_book >= 5:
            note_parts.append(f"{pct_of_book:.0f}% of book GEX")
        if a.call_gex > abs(a.put_gex) * 1.5:
            note_parts.append("Call-side concentration") if pct_of_book < 5 else None
        elif a.put_gex < -abs(a.call_gex) * 1.5:
            note_parts.append("Put-side concentration") if pct_of_book < 5 else None
        note = " · ".join(filter(None, note_parts)) or "Concentration"

        out.append(LoadedStrike(
            strike=s,
            net_gex=a.net_gex,
            is_call_dominant=(a.call_gex >= abs(a.put_gex)),
            distance_bps=dist_bps,
            pct_of_book_gex=pct_of_book,
            breakdown=breakdown,
            score=score,
            status=status,
            role=role,
            note=note,
            zero_dte_share=zdte_share,
            dynamics_direction=direction,
            dynamics_delta=dyn_delta,
        ))
    out.sort(key=lambda x: -x.score)
    return out[:max_strikes]
