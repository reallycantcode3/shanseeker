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

    def to_dict(self) -> dict:
        return asdict(self)


# Premium-tier levels: the ones day traders consistently respect.
# Rejection setups at these levels get a confidence bonus.
PREMIUM_NAMES = {"PDH", "PDL", "PMH", "PML", "+GEX wall", "-GEX wall",
                 "Call wall", "Put wall", "VWAP"}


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

    # --- GEX levels ---
    if analysis.gamma_flip:
        lvl = _level("γ FLIP", analysis.gamma_flip, spot, "gex",
                     "regime change strike")
        if lvl: out.append(lvl)
    # Closest two walls each side, named by side so day traders recognize them.
    # +GEX wall above spot = "Call wall" (dealer call supply zone).
    # -GEX wall below spot = "Put wall" (dealer put demand zone).
    for w in (analysis.walls_above[:2] if analysis.walls_above else []):
        if w.net_gex >= 0:
            name, note = "Call wall", f"+{w.net_gex/1e9:.2f}B call gamma above spot"
        else:
            name, note = "-GEX wall", f"{w.net_gex/1e9:.2f}B put gamma above spot"
        lvl = _level(name, w.strike, spot, "gex", note)
        if lvl: out.append(lvl)
    for w in (analysis.walls_below[:2] if analysis.walls_below else []):
        if w.net_gex < 0:
            name, note = "Put wall", f"{w.net_gex/1e9:.2f}B put gamma below spot"
        else:
            name, note = "+GEX wall", f"+{w.net_gex/1e9:.2f}B call gamma below spot"
        lvl = _level(name, w.strike, spot, "gex", note)
        if lvl: out.append(lvl)

    # De-dupe by price (within 0.05% — different sources sometimes land on same level)
    deduped: list[KeyLevel] = []
    for l in out:
        if any(abs(l.price - d.price) / max(spot, 1) * 100 < 0.05 for d in deduped):
            continue
        deduped.append(l)

    # Sort by absolute proximity to spot, return top N
    deduped.sort(key=lambda l: abs(l.dist_bps))
    return deduped[:max_levels]


def near_levels(levels: Iterable[KeyLevel], max_bps: int = 25) -> list[KeyLevel]:
    """Filter to levels within `max_bps` of spot (positive or negative)."""
    return [l for l in levels if abs(l.dist_bps) <= max_bps]
