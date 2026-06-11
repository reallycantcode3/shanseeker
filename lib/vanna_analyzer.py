"""Vanna analyzer — second-order Greek positioning.

Vanna = ∂Δ/∂σ. Tracks how dealer delta exposure shifts when implied volatility
moves. Complements gamma analysis with the "what happens if vol changes?" lens.

TRADING INTERPRETATION (the bit that matters):

  Positive vanna position (dealers long vanna):
    - When IV DROPS  → dealer delta DROPS → dealers BUY stock to rebalance
    - When IV RISES  → dealer delta RISES → dealers SELL stock
    - Net effect: dealers fade vol regime changes (vol crush → buying pressure)
    - This is the classic "post-FOMC vol crush rip" mechanic

  Negative vanna position (dealers short vanna):
    - When IV DROPS  → dealer delta RISES → dealers SELL stock
    - When IV RISES  → dealer delta DROPS → dealers BUY stock
    - Net effect: dealers chase vol regime changes (vol spike → buying frenzy)

CONFLUENCE WITH GAMMA:
  +GEX wall + +VEX wall = ironclad magnet (dealers defend it from BOTH angles)
  +GEX wall + -VEX wall = fragile pin (vol shift can break it)
  -GEX zone + +VEX wall = vol crush could trigger violent reversal up

For ShanSeeker's 0-3 DTE focus, vanna decays fast at expiry so its impact is
weaker than gamma. But it's a strong confirming signal for 1-3 DTE plays and
becomes dominant around catalysts (FOMC, earnings, OPEX).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .bullflow import VexSnapshot, VexStrikeRow


@dataclass
class VexAggregate:
    """All expirations collapsed into one row per strike."""
    strike: float
    call_vex: float
    put_vex: float
    net_vex: float


def aggregate_by_strike(snap: VexSnapshot) -> list[VexAggregate]:
    totals: dict[float, dict] = {}
    for s in snap.strikes:
        t = totals.setdefault(s.strike, {"call": 0.0, "put": 0.0, "net": 0.0})
        t["call"] += s.call_vex
        t["put"] += s.put_vex
        t["net"] += s.net_vex
    rows = [
        VexAggregate(strike=k, call_vex=v["call"], put_vex=v["put"], net_vex=v["net"])
        for k, v in totals.items()
    ]
    rows.sort(key=lambda r: r.strike)
    return rows


@dataclass
class VannaWall:
    strike: float
    net_vex: float
    call_vex: float
    put_vex: float
    side: str               # 'call_dominant' or 'put_dominant'
    distance_pct: float     # signed % from spot


@dataclass
class VannaAnalysis:
    ticker: str
    spot_price: float
    as_of: str
    total_net_vex: float
    regime: str                          # 'positive' or 'negative'
    regime_strength: str                 # 'weak' | 'moderate' | 'strong' | 'extreme'
    vol_response: str                    # 'dampens_vol_moves' | 'chases_vol_moves'
    walls_above: list[VannaWall]
    walls_below: list[VannaWall]
    max_pos_wall: Optional[VannaWall]
    max_neg_wall: Optional[VannaWall]
    aggregates: list[VexAggregate] = field(default_factory=list)


def _classify_strength(total: float) -> str:
    a = abs(total)
    if a < 1e6:
        return "weak"
    if a < 1e7:
        return "moderate"
    if a < 1e8:
        return "strong"
    return "extreme"


def _build_walls(aggs: list[VexAggregate], spot: float, top_n: int = 5) -> tuple[list[VannaWall], list[VannaWall]]:
    above: list[VannaWall] = []
    below: list[VannaWall] = []
    for a in aggs:
        if abs(a.net_vex) < 1e4:
            continue
        side = "call_dominant" if a.call_vex >= a.put_vex else "put_dominant"
        dist_pct = (a.strike - spot) / spot * 100 if spot else 0.0
        wall = VannaWall(
            strike=a.strike, net_vex=a.net_vex,
            call_vex=a.call_vex, put_vex=a.put_vex,
            side=side, distance_pct=dist_pct,
        )
        if a.strike >= spot:
            above.append(wall)
        else:
            below.append(wall)
    above.sort(key=lambda w: abs(w.net_vex), reverse=True)
    below.sort(key=lambda w: abs(w.net_vex), reverse=True)
    return above[:top_n], below[:top_n]


def analyze_vanna(snap: VexSnapshot) -> VannaAnalysis:
    """Full vanna analysis for one snapshot."""
    aggs = aggregate_by_strike(snap)
    total = snap.total_net_vex
    regime = "positive" if total >= 0 else "negative"
    vol_response = "dampens_vol_moves" if total >= 0 else "chases_vol_moves"

    walls_above, walls_below = _build_walls(aggs, snap.spot_price)
    max_pos = max((a for a in aggs if a.net_vex > 0), default=None, key=lambda a: a.net_vex)
    max_neg = min((a for a in aggs if a.net_vex < 0), default=None, key=lambda a: a.net_vex)

    def _to_wall(a: VexAggregate | None) -> VannaWall | None:
        if a is None:
            return None
        side = "call_dominant" if a.call_vex >= a.put_vex else "put_dominant"
        dist = (a.strike - snap.spot_price) / snap.spot_price * 100 if snap.spot_price else 0
        return VannaWall(a.strike, a.net_vex, a.call_vex, a.put_vex, side, dist)

    return VannaAnalysis(
        ticker=snap.ticker,
        spot_price=snap.spot_price,
        as_of=snap.as_of,
        total_net_vex=total,
        regime=regime,
        regime_strength=_classify_strength(total),
        vol_response=vol_response,
        walls_above=walls_above,
        walls_below=walls_below,
        max_pos_wall=_to_wall(max_pos),
        max_neg_wall=_to_wall(max_neg),
        aggregates=aggs,
    )


# ---------- GEX × Vanna confluence ----------

@dataclass
class StrikeConfluence:
    """How a single strike's GEX and Vanna stack up.

    `confluence`:
      'reinforcing' = same sign — dealers defend it from both Greeks
      'opposing'    = different signs — fragile level, vol shift can break it
      'gamma_only'  = vanna negligible at this strike
      'vanna_only'  = gamma negligible at this strike
    """
    strike: float
    net_gex: float
    net_vex: float
    confluence: str
    interpretation: str


def strike_confluence(net_gex: float, net_vex: float,
                       gex_threshold: float = 1e8,
                       vex_threshold: float = 1e6) -> StrikeConfluence:
    """Classify the gamma+vanna confluence at a strike."""
    has_gex = abs(net_gex) >= gex_threshold
    has_vex = abs(net_vex) >= vex_threshold

    if not has_gex and not has_vex:
        return StrikeConfluence(0, net_gex, net_vex, "negligible",
                                 "No meaningful dealer positioning at this strike")
    if has_gex and not has_vex:
        return StrikeConfluence(0, net_gex, net_vex, "gamma_only",
                                 "Gamma wall — vol-stable; check IV expectations separately")
    if has_vex and not has_gex:
        return StrikeConfluence(0, net_gex, net_vex, "vanna_only",
                                 "Vanna-driven level — gets activated by IV moves, not spot")

    if net_gex * net_vex > 0:
        # Same sign — both Greeks point dealers in the same direction
        if net_gex > 0:
            interp = ("Reinforced +GEX wall: dealers defend it across spot moves "
                      "AND vol moves. Strong magnet/pin.")
        else:
            interp = ("Reinforced -GEX zone: dealer selling pressure amplified by "
                      "vanna in any vol regime. Strong acceleration zone.")
        return StrikeConfluence(0, net_gex, net_vex, "reinforcing", interp)
    else:
        # Opposing — Greeks disagree, level is fragile to IV shifts
        interp = ("Opposing GEX vs Vanna — pin is fragile. A vol crush or spike "
                  "can flip the dealer hedge direction here.")
        return StrikeConfluence(0, net_gex, net_vex, "opposing", interp)
