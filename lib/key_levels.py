"""Unified key-level catalog for the active ticker.

Pulls together every magnetic / reactive level a day trader cares about:
  - Session levels:  VWAP, Today H/L, PDH/PDL, PMH/PML
  - Chart levels:    100EMA, 200EMA
  - GEX levels:      gamma flip, closest +GEX and -GEX walls
  - Spot:            current price (for proximity-from-self math)

Each level is normalized into a `KeyLevel` with:
  - signed `dist_bps` from spot (positive = above)
  - `category` for UI grouping
  - `is_resistance` heuristic (above spot now → resists upward moves)

The result is sorted by absolute distance from spot, so "what's closest" is the
first thing you see. Critical for rejection / reversal detection — we ask
'is spot near any key level RIGHT NOW?'
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional, Iterable

from .analyzer import GexAnalysis


@dataclass
class KeyLevel:
    name: str            # short label, e.g. "VWAP", "PDH", "200EMA", "+GEX $450"
    price: float
    dist_bps: int        # signed bps from spot (positive = above)
    category: str        # "session" | "chart" | "gex"
    role: str            # "resistance" | "support"
    tier: str            # "premium" | "standard"
    note: str = ""       # optional explainer
    strength: int = 1    # Levels v2: 1 + premium + extra sources merged into this cluster
    sources: str = ""    # Levels v2: every source merged here, e.g. "PDH + Ceiling +GEX"

    def to_dict(self) -> dict:
        return asdict(self)


# Premium-tier levels: the ones day traders consistently respect.
# Rejection setups at these levels get a confidence bonus.
PREMIUM_NAMES = {"PDH", "PDL", "PMH", "PML", "+GEX wall", "-GEX wall",
                 "Call wall", "Put wall", "VWAP",
                 # Levels v2 (2026-12-01): day extremes + the Heatseeker map
                 "Today H", "Today L", "King", "Floor", "Ceiling", "Gatekeeper",
                 "ADR High", "ADR Low"}

# Levels v2: GEX nodes are ranked by ABSOLUTE size against the ticker's own book.
NODE_WINDOW_PCT = 3.0        # only nodes within +/-3% of spot
NODE_MIN_FRACTION = 0.20     # a node counts at >= 20% of the biggest |net| in the window
GATEKEEPER_FRACTION = 0.25   # a gatekeeper is >= 1/4 of the king, between spot and the king
CLUSTER_BPS = 6              # levels within 6 bps merge into one cluster


def _level(name: str, price: Optional[float], spot: float,
           category: str, note: str = "") -> Optional[KeyLevel]:
    if price is None or price <= 0 or spot <= 0:
        return None
    dist_bps = int(round((price - spot) / spot * 10000))
    role = "resistance" if price >= spot else "support"
    tier = "premium" if name in PREMIUM_NAMES else "standard"
    return KeyLevel(name=name, price=price, dist_bps=dist_bps,
                    category=category, role=role, tier=tier, note=note)


def build_key_levels(
    analysis: GexAnalysis,
    chart_read=None,
    max_levels: int = 12,
) -> list[KeyLevel]:
    """Return all key levels sorted by absolute distance from spot."""
    spot = analysis.spot_price
    out: list[KeyLevel] = []

    # --- Session levels (from chart_read) ---
    if chart_read is not None:
        for name, attr, note in [
            ("VWAP",    "vwap",       "session-anchored average"),
            ("Today H", "today_high", "today's high so far"),
            ("Today L", "today_low",  "today's low so far"),
            ("PDH",     "pdh",        "prior day high"),
            ("PDL",     "pdl",        "prior day low"),
            ("PMH",     "pmh",        "premarket high"),
            ("PML",     "pml",        "premarket low"),
            ("ADR High", "adr_upper", "open + ADR/2 (usual topping range)"),
            ("ADR Low",  "adr_lower", "open - ADR/2 (usual bottoming range)"),
        ]:
            lvl = _level(name, getattr(chart_read, attr, None), spot, "session", note)
            if lvl: out.append(lvl)
        # Chart EMAs
        for name, attr, note in [
            ("100 EMA", "ema100", "100-day exp moving avg"),
            ("200 EMA", "ema200", "200-day exp moving avg — long-term filter"),
        ]:
            lvl = _level(name, getattr(chart_read, attr, None), spot, "chart", note)
            if lvl: out.append(lvl)

    # --- GEX levels (Levels v2, 2026-12-01) ---
    # The gamma flip is a cumulative-sum artifact (moves with whatever expiries
    # are included), so it is no longer a level. Nodes are ranked by |net| and
    # sized against this ticker's own book: King (largest), Floor / Ceiling
    # (largest below / above), Gatekeepers (>= 1/4 king between spot and king),
    # other significant nodes as standard levels.
    for name, price, note in gex_map_levels(analysis):
        lvl = _level(name, price, spot, "gex", note)
        if lvl: out.append(lvl)

    # Cluster: levels within CLUSTER_BPS merge. The highest-priority member names
    # the cluster; strength = 1 + premium + each extra source (confluence).
    prio = {"King": 0, "Ceiling": 1, "Floor": 1, "PDH": 2, "PDL": 2, "Today H": 2, "Today L": 2,
            "Gatekeeper": 3, "PMH": 4, "PML": 4, "VWAP": 4}
    out.sort(key=lambda l: l.price)
    clusters: list[list[KeyLevel]] = []
    for l in out:
        if clusters and abs(l.price - clusters[-1][0].price) / max(spot, 1) * 10000 <= CLUSTER_BPS:
            clusters[-1].append(l)
        else:
            clusters.append([l])
    deduped: list[KeyLevel] = []
    for cl in clusters:
        head = min(cl, key=lambda l: (prio.get(l.name, 9), abs(l.dist_bps)))
        premium = any(l.tier == "premium" for l in cl)
        head.tier = "premium" if premium else head.tier
        head.strength = 1 + int(premium) + (len(cl) - 1)
        head.sources = " + ".join(dict.fromkeys(l.name for l in cl))
        if len(cl) > 1:
            head.note = (head.note + f" | confluence: {head.sources}").strip(" |")
        deduped.append(head)

    # Sort by absolute proximity to spot, return top N
    deduped.sort(key=lambda l: abs(l.dist_bps))
    return deduped[:max_levels]


def significant_nodes(analysis) -> list[tuple[float, float]]:
    """(strike, net) for nodes >= NODE_MIN_FRACTION of the largest |net| within
    NODE_WINDOW_PCT of spot (book-relative, absolute-value ranked)."""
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


def gex_map_levels(analysis) -> list[tuple[str, float, str]]:
    """Heatseeker-style map: King, Ceiling, Floor, Gatekeepers, other nodes."""
    nodes = significant_nodes(analysis)
    spot = getattr(analysis, "spot_price", 0) or 0
    if not nodes or spot <= 0:
        return []
    fmt = lambda n: f"{'+' if n >= 0 else '-'}{abs(n)/1e6:,.0f}M"
    king = max(nodes, key=lambda x: abs(x[1]))
    above = [x for x in nodes if x[0] > spot]
    below = [x for x in nodes if x[0] < spot]
    ceiling = max(above, key=lambda x: abs(x[1])) if above else None
    floor = max(below, key=lambda x: abs(x[1])) if below else None
    out: list[tuple[str, float, str]] = []
    used = set()
    out.append(("King", king[0], f"largest node {fmt(king[1])} ({'pin/slow' if king[1] >= 0 else 'speed/overshoot'})"))
    used.add(king[0])
    for nm, x in (("Ceiling", ceiling), ("Floor", floor)):
        if x and x[0] not in used:
            out.append((nm, x[0], f"largest node {'above' if nm == 'Ceiling' else 'below'} {fmt(x[1])}"))
            used.add(x[0])
    lo, hi = sorted((spot, king[0]))
    for k, n in nodes:
        if k in used:
            continue
        if lo < k < hi and abs(n) >= GATEKEEPER_FRACTION * abs(king[1]):
            out.append(("Gatekeeper", k, f"checkpoint toward the king {fmt(n)}"))
        else:
            out.append(("+GEX node" if n >= 0 else "-GEX node", k, f"node {fmt(n)}"))
        used.add(k)
    return out


def near_levels(levels: Iterable[KeyLevel], max_bps: int = 25) -> list[KeyLevel]:
    """Filter to levels within `max_bps` of spot (positive or negative)."""
    return [l for l in levels if abs(l.dist_bps) <= max_bps]
