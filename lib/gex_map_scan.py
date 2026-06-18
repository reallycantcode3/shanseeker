"""GEX map scanner — PM-style scan for the 'pin-cushion with a trap door'
structure: a clean, concentrated POSITIVE-gamma pocket around spot sitting
above a defined NEGATIVE-gamma shelf. The bullish/uptrend-favorable version
(what PLTR showed 2026-06-17): strong positive-gamma support + room to grind
up into an overhead magnet, with a clear risk level (the trap door) below.

This consumes the per-strike, per-expiry GEX we already store. We build the
weekly-window (<=7 DTE — the front expiries that drive intraday structure)
per-strike net-GEX profile and quantify its SHAPE into features, then score
and classify each ticker. It does NOT predict direction; it grades how clean
and tradeable the dealer-positioning map is, the way a PM eyeballs a heatmap.

Score (0-100) = positive-regime (25) + cluster cleanliness (25)
              + structure/support (30) + trap-door definition (20)

Archetypes:
  PIN_CUSHION_BULL  — clean +gamma cluster, spot supported above the trap
                      door, overhead magnet → uptrend-favorable (the target)
  PIN_CUSHION_NEUTRAL — pinned mid-cluster, no clear directional lean
  TRAP_DOOR_RISK    — spot sitting AT/near the negative shelf → fragile
  NEG_GAMMA         — negative-gamma regime, amplifies; not this setup
  MUSH              — gamma too diffuse to read; skip
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, asdict
from typing import Optional

from .analyzer import aggregate_by_strike
from .weekly_filter import filter_to_weekly

log = logging.getLogger("gex_map_scan")

# Tunables — magnitudes are in raw net-GEX units (same as stored).
NEAR_PCT = 0.06          # consider strikes within +/-6% of spot for structure
POS_STRIKE_MIN = 0.10    # a strike counts as a "pos-gamma wall" if its net_gex
                         # is >= this fraction of the single biggest pos strike
TRAP_NEG_MIN = 0.15      # a strike is "trap-door" if net_gex <= -this fraction
                         # of the biggest pos strike (a real negative shelf)
MIN_HEADROOM_PCT = 1.5   # overhead magnet must be >=this % above spot for a
                         # PIN_CUSHION_BULL (room to grind up). Magnet at spot
                         # = a pin, not an uptrend (the GOOGL lesson).


@dataclass
class GexMapScore:
    ticker: str
    spot: float
    score: int
    archetype: str
    king_strike: Optional[float]        # the magnet (max positive gamma)
    king_dist_pct: Optional[float]
    floor_strike: Optional[float]       # nearest pos-gamma support below spot
    trap_strike: Optional[float]        # top of the negative shelf below spot
    trap_dist_pct: Optional[float]
    pocket_lo: Optional[float]
    pocket_hi: Optional[float]
    pos_dominance: float                # pos / (pos+neg) near spot, 0-1
    concentration: float                # band solidity, 0-1
    note: str
    playbook: str = ""                  # how to trade this archetype (fade vs go-with)
    trade: Optional[dict] = None        # the trade map: {bias,entry,target,stop,rr,text}

    def to_dict(self): return asdict(self)


def _build_trade(arch, spot, king, floor, trap, pocket_lo, pocket_hi,
                 upper_magnet, headroom_pct, trap_dist):
    """Turn the structure into a concrete trade map: bias + the three levels
    (entry / target / stop) + reward:risk. Levels come straight off the gamma
    structure, so the plan IS the map. None for un-tradeable archetypes."""
    def rr(entry, target, stop):
        try:
            risk = abs(entry - stop); rew = abs(target - entry)
            return round(rew / risk, 2) if risk > 0 else None
        except Exception:
            return None
    if arch == "PIN_CUSHION_BULL":
        entry = floor.strike if floor else spot   # buy the dip to the floor
        target = upper_magnet.strike if upper_magnet else (king.strike if king else None)
        stop = trap.strike if trap else None
        return {"bias": "LONG", "entry": entry, "target": target, "stop": stop,
                "rr": rr(entry, target, stop) if (entry and target and stop) else None,
                "text": f"Long the {entry:g} floor (or dips), target the {target:g} magnet, "
                        f"stop under the {stop:g} trap door."} if (target and stop) else None
    if arch == "PIN_CUSHION_NEUTRAL":
        lo = floor.strike if floor else pocket_lo
        hi = upper_magnet.strike if upper_magnet else pocket_hi
        return {"bias": "RANGE", "entry": None, "target": None, "stop": None, "rr": None,
                "text": f"Range {lo:g}–{hi:g}: fade strength toward {hi:g}, buy weakness toward "
                        f"{lo:g}. No directional edge — scalp the pin."}
    if arch == "SQUEEZE_RAMP":
        target = upper_magnet.strike if upper_magnet else None
        stop = floor.strike if floor else round(spot * 0.99, 2)
        return {"bias": "LONG (go-with)", "entry": round(spot, 2), "target": target, "stop": stop,
                "rr": rr(spot, target, stop) if target else None,
                "text": f"Go-with on strength above {spot:g} — neg gamma above accelerates rallies; "
                        f"stop on loss of {stop:g}" + (f", next fuel {target:g}." if target else ".")}
    if arch == "AIR_POCKET":
        stop = round(spot * 1.01, 2)
        target = trap.strike if trap else round(spot * 0.97, 2)
        return {"bias": "SHORT (go-with)", "entry": round(spot, 2), "target": target, "stop": stop,
                "rr": rr(spot, target, stop),
                "text": f"Momentum-short on break below {spot:g} — neg gamma below accelerates the "
                        f"drop toward {target:g}; stop back above {stop:g}."}
    if arch == "TRAP_DOOR_RISK":
        lvl = trap.strike if trap else (floor.strike if floor else spot)
        return {"bias": "WAIT", "entry": None, "target": None, "stop": lvl, "rr": None,
                "text": f"Fragile — shelf right under spot ({lvl:g}). Only long on a confirmed hold "
                        f"of {lvl:g}; below it = air pocket. Better as a watch than a trade."}
    return None


def score_gex_map(snap) -> Optional[GexMapScore]:
    """Score one ticker's GEX map. snap is a GexSnapshot. None if no data."""
    spot = getattr(snap, "spot_price", 0) or 0
    if spot <= 0:
        return None
    aggs = aggregate_by_strike(filter_to_weekly(snap))
    # restrict to strikes near spot — the structure that matters intraday
    near = [a for a in aggs if abs(a.strike - spot) / spot <= NEAR_PCT and a.net_gex != 0]
    if len(near) < 4:
        return None
    near.sort(key=lambda a: a.strike)

    pos = [a for a in near if a.net_gex > 0]
    neg = [a for a in near if a.net_gex < 0]
    total_pos = sum(a.net_gex for a in pos)
    total_neg = sum(-a.net_gex for a in neg)
    if total_pos <= 0:
        return GexMapScore(snap.ticker, round(spot, 2), 0, "NEG_VOLATILE",
                           None, None, None, None, None, None, None,
                           0.0, 0.0, "pure negative gamma near spot",
                           playbook="full negative gamma — pure expansion regime; go-with displacement, never fade")
    pos_dominance = total_pos / (total_pos + total_neg + 1e-9)
    big_pos = max(a.net_gex for a in pos)

    # king magnet = biggest positive-gamma strike
    king = max(pos, key=lambda a: a.net_gex)
    king_dist = (king.strike - spot) / spot * 100

    # pocket = the band of meaningful positive-gamma walls around spot
    walls = [a for a in pos if a.net_gex >= big_pos * POS_STRIKE_MIN]
    pocket_lo = min(a.strike for a in walls)
    pocket_hi = max(a.strike for a in walls)

    # SOLIDITY (not HHI): how unbroken-green the pocket band is. The bullish
    # structure is a WIDE contiguous wall of positive gamma (PLTR 131-145), not
    # a single spiked strike — HHI wrongly penalized exactly that. Solidity =
    # positive gamma's share of total |gamma| WITHIN the pocket band; 1.0 = a
    # solid green block, low = red holes breaking it up. n_walls rewards a band
    # of real width over one lonely strike.
    in_pocket = [a for a in near if pocket_lo <= a.strike <= pocket_hi]
    pp = sum(a.net_gex for a in in_pocket if a.net_gex > 0)
    pn = sum(-a.net_gex for a in in_pocket if a.net_gex < 0)
    solidity = pp / (pp + pn + 1e-9)
    n_walls = len(walls)

    # floor = nearest meaningful positive strike at/below spot (support)
    below_pos = [a for a in walls if a.strike <= spot]
    floor = max(below_pos, key=lambda a: a.strike) if below_pos else None

    # trap door = highest strike BELOW spot with a real negative shelf
    neg_below = [a for a in neg if a.strike < spot and a.net_gex <= -big_pos * TRAP_NEG_MIN]
    trap = max(neg_below, key=lambda a: a.strike) if neg_below else None
    trap_dist = (trap.strike - spot) / spot * 100 if trap else None

    # overhead magnet pull = positive gamma at/above spot (room to grind up)
    upside_pull = sum(a.net_gex for a in walls if a.strike >= spot)
    upside_frac = upside_pull / total_pos
    # HEADROOM (added 2026-06-17 per the GOOGL find): the strongest wall ABOVE
    # spot and how far up it is. A huge magnet sitting +0.7% away PINS price to
    # it — that's a pin, not an uptrend. "Room to grind up" needs the overhead
    # magnet meaningfully above spot. GOOGL's +59M wall at +0.7% was being
    # mislabeled BULL; with headroom it's correctly a tight PIN.
    upper_walls = [a for a in walls if a.strike > spot]
    upper_magnet = max(upper_walls, key=lambda a: a.net_gex) if upper_walls else None
    headroom_pct = (upper_magnet.strike - spot) / spot * 100 if upper_magnet else 0.0

    # ---- scoring ----
    s_regime = 25 * min(1.0, max(0.0, (pos_dominance - 0.5) / 0.45))   # 0.5->0, 0.95->25
    # cleanliness = a solid, wide green band: solidity (unbroken) x width (>=3 walls)
    s_clean = 25 * solidity * min(1.0, n_walls / 3.0)
    # structure: spot supported (floor exists & near) + overhead magnet present
    s_struct = 0.0
    if floor is not None:
        s_struct += 12
        if abs(floor.strike - spot) / spot <= 0.02:   # support right under spot
            s_struct += 6
    if upside_frac >= 0.30:   # meaningful positive gamma at/above spot
        s_struct += 12
    # trap-door definition: a clear, not-too-close negative shelf = clean risk
    s_trap = 0.0
    if trap is not None:
        s_trap += 12
        if -6 <= (trap_dist or -99) <= -1.0:   # 1-6% below = a usable stop level
            s_trap += 8
    score = int(round(s_regime + s_clean + s_struct + s_trap))

    # ---- classify ----
    # Two regime families, each with its own valid setups — negative gamma is
    # NOT "skip", it's the GO-WITH / momentum regime (dealers amplify) vs
    # positive gamma's FADE / pin regime (dealers dampen).
    spot_in_pocket = pocket_lo <= spot <= pocket_hi
    # where does the negative gamma sit relative to spot? (drives the neg play)
    neg_above = sum(-a.net_gex for a in neg if a.strike > spot)
    neg_below = sum(-a.net_gex for a in neg if a.strike < spot)

    if pos_dominance >= 0.55:
        # POSITIVE-GAMMA family — fade/pin
        if solidity < 0.65 or n_walls < 3:
            arch, playbook = "MUSH", "structure too diffuse to read — skip"
        elif trap is not None and -1.5 <= (trap_dist or -99) < 0:
            arch, playbook = "TRAP_DOOR_RISK", "shelf right under spot — fragile; only long on a confirmed hold"
        elif (spot_in_pocket and floor is not None and trap is not None
              and headroom_pct >= MIN_HEADROOM_PCT and upside_frac >= 0.25):
            arch, playbook = "PIN_CUSHION_BULL", (
                f"uptrend-favorable: supported, room to grind {headroom_pct:.1f}% "
                f"up into the {upper_magnet.strike:g} magnet; trap door = stop")
        elif spot_in_pocket:
            # clean positive structure but the magnet is at/below spot — a PIN,
            # not a ramp (e.g. GOOGL: +59M wall only +0.7% away → pins fast)
            arch, playbook = "PIN_CUSHION_NEUTRAL", (
                f"tight pin (magnet only {headroom_pct:+.1f}% off spot): mean-revert, "
                f"fade the edges; not enough headroom to be an uptrend setup")
        else:
            arch, playbook = "MUSH", "no clean structure around spot — skip"
    else:
        # NEGATIVE-GAMMA family — go-with/momentum (dealers amplify the move)
        if pos_dominance >= 0.45:
            arch, playbook = "VOLATILE", "balanced/transition regime — moves can whip both ways; trade the break, not the middle"
        elif neg_above >= neg_below * 1.3:
            arch, playbook = "SQUEEZE_RAMP", "bullish go-with: dealers short gamma above — rallies ACCELERATE; chase strength, don't fade"
        elif neg_below >= neg_above * 1.3:
            arch, playbook = "AIR_POCKET", "bearish go-with: dealers short gamma below — breakdowns ACCELERATE; momentum-short, don't catch the knife"
        else:
            arch, playbook = "NEG_VOLATILE", "negative gamma both sides — expansion regime; trade displacement through levels either way"

    note = (f"magnet {king.strike:g} ({king_dist:+.1f}%), "
            f"floor {floor.strike:g} " if floor else "no floor, ")
    note += (f"trap {trap.strike:g} ({trap_dist:+.1f}%)" if trap else "no trap door")
    note += f" | pos-dom {pos_dominance:.0%}, solidity {solidity:.2f} ({n_walls} walls)"

    return GexMapScore(
        ticker=snap.ticker, spot=round(spot, 2), score=score, archetype=arch,
        king_strike=king.strike, king_dist_pct=round(king_dist, 1),
        floor_strike=floor.strike if floor else None,
        trap_strike=trap.strike if trap else None,
        trap_dist_pct=round(trap_dist, 1) if trap_dist is not None else None,
        pocket_lo=pocket_lo, pocket_hi=pocket_hi,
        pos_dominance=round(pos_dominance, 3), concentration=round(solidity, 3),
        note=note, playbook=playbook,
        trade=_build_trade(arch, spot, king, floor, trap, pocket_lo, pocket_hi,
                           upper_magnet, headroom_pct, trap_dist),
    )


def heatmap_grid(snap, n_expiries: int = 3, n_strikes: int = 13) -> Optional[dict]:
    """Build the strike x expiry net-GEX grid behind the heatmap view — the
    nearest `n_expiries` expirations x the `n_strikes` strikes around spot.
    Returns {spot, expiries:[...], strikes:[...desc...], cells:{strike:{exp:netM}}}."""
    spot = getattr(snap, "spot_price", 0) or 0
    strikes_raw = getattr(snap, "strikes", None)
    if spot <= 0 or not strikes_raw:
        return None
    rows = [s if isinstance(s, dict) else {"expiration": s.expiration,
            "strike": s.strike, "net_gex": s.net_gex} for s in strikes_raw]
    exps = sorted({str(r["expiration"]) for r in rows})[:n_expiries]
    # strikes closest to spot, then sorted descending (high at top, like the screenshot)
    all_strikes = sorted({float(r["strike"]) for r in rows})
    near = sorted(all_strikes, key=lambda k: abs(k - spot))[:n_strikes]
    near_sorted = sorted(near, reverse=True)
    cells: dict = {}
    for r in rows:
        k = float(r["strike"]); e = str(r["expiration"])
        if k in near and e in exps:
            cells.setdefault(k, {})[e] = round((r.get("net_gex") or 0) / 1e6, 2)  # $M
    return {"ticker": snap.ticker, "spot": round(spot, 2),
            "expiries": exps, "strikes": near_sorted, "cells": cells}


def scan(tickers: list[str], *, use_db_first: bool = True,
         max_age_sec: float = 1800, client=None, pace_sec: float = 4.0) -> list[GexMapScore]:
    """Score a list of tickers. Prefers a fresh DB snapshot; falls back to a
    live Bullflow netgex call (paced) for names not fresh in the DB."""
    import time
    from .snapshots import snapshot_at_or_before
    out = []
    for t in tickers:
        snap = None
        if use_db_first:
            s = snapshot_at_or_before(t, time.time())
            if s and getattr(s, "strikes", None):
                out_age = None
                # snapshot_at_or_before doesn't carry captured_at; trust it's recent
                snap = s
        if snap is None and client is not None:
            try:
                snap = client.netgex(t)
                time.sleep(pace_sec)
            except Exception as e:
                log.warning("netgex failed for %s: %s", t, e)
                continue
        if snap is None:
            continue
        try:
            sc = score_gex_map(snap)
            if sc:
                out.append(sc)
        except Exception as e:
            log.warning("score failed for %s: %s", t, e)
    out.sort(key=lambda x: -x.score)
    return out


def scan_full(tickers: list[str], *, client=None, pace_sec: float = 4.5) -> list[dict]:
    """Scan + build the heatmap grid in ONE netgex pass per ticker. Returns
    render-ready dicts (score fields + 'grid'). Used by the live API and the
    cached sweeps so a name is fetched only once."""
    import time
    from .snapshots import snapshot_at_or_before
    out = []
    for t in tickers:
        snap = snapshot_at_or_before(t, time.time())
        fresh_db = snap is not None and getattr(snap, "strikes", None)
        if not fresh_db and client is not None:
            try:
                snap = client.netgex(t)
                time.sleep(pace_sec)
            except Exception as e:
                log.warning("netgex failed for %s: %s", t, e)
                continue
        if snap is None or not getattr(snap, "strikes", None):
            continue
        try:
            sc = score_gex_map(snap)
            if not sc:
                continue
            d = sc.to_dict()
            d["grid"] = heatmap_grid(snap)
            out.append(d)
        except Exception as e:
            log.warning("score failed for %s: %s", t, e)
    out.sort(key=lambda x: -x.get("score", 0))
    return out


# ---- cached sweeps (so a 215-name scan isn't re-run on every page load) ----
import json as _json
import time as _time
import threading as _threading
from pathlib import Path as _Path

_CACHE_DIR = _Path(__file__).resolve().parent.parent / "data" / "gex_scan_cache"
_JOBS: dict = {}   # scope -> "running" | "done" ; guards against duplicate sweeps
_JOBS_LOCK = _threading.Lock()


def load_cache(scope: str) -> Optional[dict]:
    p = _CACHE_DIR / f"{scope}.json"
    if not p.exists():
        return None
    try:
        return _json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def run_and_cache(scope: str, tickers: list[str], pace_sec: float = 4.5) -> dict:
    """Run a full scan+grid sweep and persist it. Uses a fresh Bullflow client."""
    from .bullflow import Bullflow
    scored = scan_full(tickers, client=Bullflow(), pace_sec=pace_sec)
    payload = {"scope": scope, "ts": _time.time(), "count": len(scored),
               "n_requested": len(tickers), "scored": scored}
    _CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (_CACHE_DIR / f"{scope}.json").write_text(_json.dumps(payload), encoding="utf-8")
    return payload


def start_sweep(scope: str, tickers: list[str]) -> str:
    """Kick a sweep on a background daemon thread. Returns 'started' or
    'already_running'. Won't launch a duplicate of an in-flight scope."""
    with _JOBS_LOCK:
        if _JOBS.get(scope) == "running":
            return "already_running"
        _JOBS[scope] = "running"

    def _worker():
        try:
            run_and_cache(scope, tickers)
        except Exception as e:
            log.warning("sweep %s failed: %s", scope, e)
        finally:
            with _JOBS_LOCK:
                _JOBS[scope] = "done"

    _threading.Thread(target=_worker, name=f"gex-sweep-{scope}", daemon=True).start()
    return "started"


def sweep_status(scope: str) -> str:
    with _JOBS_LOCK:
        return _JOBS.get(scope, "idle")


# ---- CLI: python -m lib.gex_map_scan [TICKER ...]  (defaults to swing universe) ----
def _main():
    import sys, time
    from .bullflow import Bullflow
    args = [a.upper() for a in sys.argv[1:] if not a.startswith("-")]
    pace = 4.5
    if args:
        tickers = args
    else:
        from .swing_universe import SWING_UNIVERSE
        tickers = SWING_UNIVERSE
    print(f"GEX MAP SCAN — {len(tickers)} tickers (pin-cushion / trap-door structure)\n")
    client = Bullflow()
    res = scan(tickers, client=client, pace_sec=pace)
    bull = [r for r in res if r.archetype == "PIN_CUSHION_BULL"]
    print(f"{'TKR':<6}{'score':>6}  {'archetype':<20}{'spot':>9}  levels")
    for r in res:
        mark = " *" if r.archetype == "PIN_CUSHION_BULL" else "  "
        print(f"{r.ticker:<6}{r.score:>6}{mark}{r.archetype:<20}{r.spot:>9.2f}  {r.note}")
    print(f"\n{len(bull)} uptrend-favorable PIN_CUSHION_BULL setups: "
          + ", ".join(f"{r.ticker}({r.score})" for r in bull))


if __name__ == "__main__":
    _main()
