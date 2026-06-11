"""Vanna confluence — a SECOND dealer-positioning lens, measured for edge.

netvex (Bullflow Vanna exposure) came online 2026-05-20 (was 404 in earlier
sessions). Vanna = ∂delta/∂vol: how dealer hedging flows shift as IV moves.

  Long vanna  (net VEX > 0) → dealers buy as vol falls / sell as vol rises
                             → DAMPENS vol → stabilizing → favors pin/mean-revert
  Short vanna (net VEX < 0) → dealers chase vol moves
                             → AMPLIFIES vol → favors momentum/squeeze

We do NOT trust this as a signal on faith. We tag each fired setup with whether
Vanna CONFIRMS or OPPOSES it, then the edge report tells us — in a few weeks —
whether Vanna-confirmed setups actually outperform. If they don't, we drop it.

Scoped to 0-7 DTE (the weeklies pool). Note Vanna is near-zero on true 0DTE and
concentrates around 2-7 DTE, so it informs the weekly part of the pool most.

API discipline: netvex shares netgex's 1-req/5s budget, so posture is CACHED per
ticker (30-min TTL) and read from cache at setup-fire time — never an API call
in the hot path. The collector refreshes one stalest ticker per cycle.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Optional

from .bullflow import VexSnapshot, VexStrikeRow
from .vanna_analyzer import analyze_vanna
from .snapshots import connect

log = logging.getLogger("vanna")

SWING_MIN_DTE = 0
SWING_MAX_DTE = 7
CACHE_TTL_SEC = 1800   # 30 minutes

# Setup classes by which Vanna regime should help them.
# Stabilizing (long-vanna-favorable): pin / mean-reversion behavior.
STABILIZING_SETUPS = {"pin_magnet", "wall_rejection", "flip_proximity"}
# Destabilizing (short-vanna-favorable): momentum / squeeze / breakout behavior.
DESTABILIZING_SETUPS = {"gamma_squeeze", "neg_gex_reversal", "failed_break"}


def _filter_vex_0_7(snap: VexSnapshot) -> VexSnapshot:
    """Keep only 0-7 DTE strikes (the weeklies window)."""
    try:
        today = datetime.fromisoformat(snap.as_of.replace("Z", "+00:00")).date()
    except (ValueError, AttributeError, TypeError):
        today = datetime.now(timezone.utc).date()
    keep: list[VexStrikeRow] = []
    for r in snap.strikes:
        try:
            exp = datetime.strptime(str(r.expiration), "%Y%m%d").date()
        except (ValueError, TypeError):
            continue
        dte = (exp - today).days
        if SWING_MIN_DTE <= dte <= SWING_MAX_DTE:
            keep.append(r)
    return VexSnapshot(ticker=snap.ticker, spot_price=snap.spot_price,
                       as_of=snap.as_of, strikes=keep)


def compute_posture(vexsnap: VexSnapshot) -> Optional[dict]:
    """Compute the 0-7 DTE Vanna posture for a ticker. Returns dict or None."""
    filtered = _filter_vex_0_7(vexsnap)
    if not filtered.strikes:
        return None
    analysis = analyze_vanna(filtered)
    posture = "long_vanna" if analysis.total_net_vex >= 0 else "short_vanna"
    # Top nodes for context (biggest |net_vex| strikes)
    nodes = sorted(analysis.aggregates, key=lambda a: -abs(a.net_vex))[:3]
    top_nodes = [{"strike": n.strike, "net_vex": n.net_vex} for n in nodes]
    return {
        "net_vex_0_7": analysis.total_net_vex,
        "posture": posture,
        "vol_response": analysis.vol_response,
        "top_nodes": top_nodes,
    }


def refresh_vanna(ticker: str, client) -> Optional[dict]:
    """Fetch netvex for a ticker, compute 0-7 DTE posture, cache it. Returns the
    posture dict (or None on failure). One netvex API call."""
    try:
        snap = client.netvex(ticker.upper())
    except Exception as e:
        log.debug("netvex failed for %s: %s", ticker, e)
        return None
    posture = compute_posture(snap)
    if posture is None:
        return None
    with connect() as c:
        c.execute(
            """INSERT OR REPLACE INTO vanna_snapshots
               (ticker, captured_at, net_vex_0_7, posture, vol_response, top_nodes_json)
               VALUES (?,?,?,?,?,?)""",
            (ticker.upper(), time.time(), posture["net_vex_0_7"],
             posture["posture"], posture["vol_response"],
             json.dumps(posture["top_nodes"])),
        )
    return posture


def get_vanna_posture(ticker: str, max_age_sec: float = CACHE_TTL_SEC) -> Optional[dict]:
    """Read cached posture for a ticker. Returns None if missing or stale —
    NEVER triggers an API call (hot-path safe)."""
    with connect() as c:
        row = c.execute(
            "SELECT * FROM vanna_snapshots WHERE ticker = ?", (ticker.upper(),)
        ).fetchone()
    if not row:
        return None
    if (time.time() - row["captured_at"]) > max_age_sec:
        return None
    return {
        "net_vex_0_7": row["net_vex_0_7"],
        "posture": row["posture"],
        "vol_response": row["vol_response"],
        "captured_at": row["captured_at"],
    }


def stalest_ticker(tickers: list[str], ttl: float = CACHE_TTL_SEC) -> Optional[str]:
    """Return the ticker whose cached posture is most stale (or never fetched).
    Used by the collector to refresh one ticker per cycle."""
    now = time.time()
    with connect() as c:
        rows = {r["ticker"]: r["captured_at"]
                for r in c.execute("SELECT ticker, captured_at FROM vanna_snapshots").fetchall()}
    # Prefer never-fetched tickers; else the oldest beyond TTL
    never = [t for t in tickers if t.upper() not in rows]
    if never:
        return never[0]
    stale = [(rows[t.upper()], t) for t in tickers
             if (now - rows[t.upper()]) > ttl]
    if not stale:
        return None
    stale.sort()
    return stale[0][1]


def vanna_agreement(setup_type: str, posture: Optional[str]) -> str:
    """Does the Vanna posture confirm or oppose this setup type?

    Long vanna (stabilizing) confirms pin/mean-reversion setups, opposes momentum.
    Short vanna (destabilizing) confirms momentum/squeeze setups, opposes pin.
    Returns 'confirms' | 'opposes' | 'neutral'.
    """
    if not posture:
        return "neutral"
    if setup_type in STABILIZING_SETUPS:
        return "confirms" if posture == "long_vanna" else "opposes"
    if setup_type in DESTABILIZING_SETUPS:
        return "confirms" if posture == "short_vanna" else "opposes"
    return "neutral"
