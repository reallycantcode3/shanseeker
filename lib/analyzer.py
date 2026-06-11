"""GEX analysis: regime, gamma walls, price proximity, dynamics.

CORE CONCEPTS (for me to remember in future sessions):

REGIME — sign of total net GEX
  positive net GEX = dealers net long gamma
    -> sell rallies, buy dips
    -> dampens volatility, creates PIN behavior
    -> big GEX strikes act as MAGNETS

  negative net GEX = dealers net short gamma
    -> buy rallies, sell dips
    -> amplifies volatility, creates VELOCITY behavior
    -> big GEX strikes act as ACCELERATORS once breached

GAMMA WALL — strike with abnormally high |net_gex|
  positive wall = call gamma dominant
    -> in pos regime: price magnet from below, resistance from above
    -> in neg regime: if broken to upside, dealers must chase = squeeze

  negative wall = put gamma dominant
    -> in pos regime: support from above (pin)
    -> in neg regime: if broken to downside, dealers sell more = crash

GAMMA FLIP — strike where cumulative net GEX crosses zero
  Above flip: positive gamma territory (calm)
  Below flip: negative gamma territory (volatile)
  Trading through flip = regime change for dealer hedging

DYNAMICS (growing/shrinking GEX at a strike) — interpretation depends on regime:
  + regime + growing GEX  = magnet getting STRONGER
  + regime + shrinking GEX = pin LOOSENING
  - regime + growing GEX  = accelerator getting STRONGER if breached
  - regime + shrinking GEX = volatility expectation FADING at level
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

from .bullflow import GexSnapshot, StrikeRow


# ---------- aggregations ----------

@dataclass
class StrikeAggregate:
    """All expirations collapsed into one row per strike."""
    strike: float
    call_gex: float
    put_gex: float
    net_gex: float


def aggregate_by_strike(snap: GexSnapshot) -> list[StrikeAggregate]:
    """Collapse all expirations into per-strike totals."""
    totals: dict[float, dict] = {}
    for s in snap.strikes:
        t = totals.setdefault(s.strike, {"call": 0.0, "put": 0.0, "net": 0.0})
        t["call"] += s.call_gex
        t["put"] += s.put_gex
        t["net"] += s.net_gex
    rows = [
        StrikeAggregate(strike=k, call_gex=v["call"], put_gex=v["put"], net_gex=v["net"])
        for k, v in totals.items()
    ]
    rows.sort(key=lambda r: r.strike)
    return rows


def aggregate_by_expiration(snap: GexSnapshot) -> dict[str, float]:
    """Total net GEX per expiration. Useful to see which expiry is driving positioning."""
    out: dict[str, float] = {}
    for s in snap.strikes:
        out[s.expiration] = out.get(s.expiration, 0.0) + s.net_gex
    return out


# ---------- regime + walls ----------

@dataclass
class GammaWall:
    strike: float
    net_gex: float
    call_gex: float
    put_gex: float
    side: str            # 'call_dominant' or 'put_dominant'
    distance_pct: float  # signed % from spot (positive = above)


@dataclass
class GexAnalysis:
    ticker: str
    spot_price: float
    as_of: str
    total_net_gex: float
    total_call_gex: float
    total_put_gex: float
    regime: str                          # 'positive' or 'negative'
    regime_strength: str                 # 'weak', 'moderate', 'strong', 'extreme'
    dealer_bias: str                     # 'bullish' or 'bearish' (sign of total net GEX)
    call_put_ratio: float
    gamma_flip: Optional[float]          # strike where cumulative net GEX flips sign
    flip_distance_pct: Optional[float]   # signed distance from spot
    walls_above: list[GammaWall]         # top walls above spot
    walls_below: list[GammaWall]         # top walls below spot
    nearest_wall: Optional[GammaWall]
    nearest_wall_distance_pct: Optional[float]
    max_pos_wall: Optional[GammaWall]    # biggest call-dominant strike
    max_neg_wall: Optional[GammaWall]    # biggest put-dominant strike
    aggregates: list[StrikeAggregate] = field(default_factory=list)
    # Volatility Trigger (SpotGamma definition) — the highest positive-gamma
    # concentration ABOVE the gamma flip. Adopted 2026-06-08 per deep-research
    # finding: Vol Trigger is an earlier regime-shift warning than the flip
    # alone. When spot breaks below this level, dealers' hedging "defensive
    # line" is broken even though the math regime hasn't technically flipped.
    vol_trigger: Optional[float] = None
    vol_trigger_distance_pct: Optional[float] = None


def _classify_strength(total_net_gex: float) -> str:
    """Crude magnitude classifier. Tune later based on observed values per ticker."""
    a = abs(total_net_gex)
    if a < 1e7:
        return "weak"
    if a < 1e8:
        return "moderate"
    if a < 1e9:
        return "strong"
    return "extreme"


def find_gamma_flip(aggs: list[StrikeAggregate]) -> Optional[float]:
    """Find the strike where cumulative net GEX (sorted ascending by strike) crosses zero.

    Above the flip strike, positioning is positive gamma. Below it, negative.
    """
    sorted_aggs = sorted(aggs, key=lambda a: a.strike)
    cumulative = 0.0
    prev_cum = 0.0
    prev_strike = None
    for a in sorted_aggs:
        prev_cum = cumulative
        cumulative += a.net_gex
        if prev_strike is not None and ((prev_cum < 0 and cumulative >= 0) or
                                        (prev_cum > 0 and cumulative <= 0)):
            # linear interpolate between prev_strike and a.strike
            if cumulative == prev_cum:
                return a.strike
            frac = -prev_cum / (cumulative - prev_cum)
            return prev_strike + frac * (a.strike - prev_strike)
        prev_strike = a.strike
    return None


def _build_walls(aggs: list[StrikeAggregate], spot: float, top_n: int = 5) -> tuple[list[GammaWall], list[GammaWall]]:
    """Return (walls_above, walls_below) sorted by proximity to spot."""
    above: list[GammaWall] = []
    below: list[GammaWall] = []
    for a in aggs:
        if abs(a.net_gex) < 1e5:  # tiny rows
            continue
        side = "call_dominant" if a.call_gex >= a.put_gex else "put_dominant"
        dist_pct = (a.strike - spot) / spot * 100 if spot else 0.0
        wall = GammaWall(
            strike=a.strike, net_gex=a.net_gex,
            call_gex=a.call_gex, put_gex=a.put_gex,
            side=side, distance_pct=dist_pct,
        )
        if a.strike >= spot:
            above.append(wall)
        else:
            below.append(wall)
    # rank by absolute GEX magnitude then take top
    above.sort(key=lambda w: abs(w.net_gex), reverse=True)
    below.sort(key=lambda w: abs(w.net_gex), reverse=True)
    return above[:top_n], below[:top_n]


def analyze(snap: GexSnapshot) -> GexAnalysis:
    """Full GEX analysis for one snapshot."""
    aggs = aggregate_by_strike(snap)
    total_net = snap.total_net_gex
    total_call = snap.total_call_gex
    total_put = snap.total_put_gex
    regime = "positive" if total_net >= 0 else "negative"
    cp_ratio = (total_call / abs(total_put)) if total_put else float("inf")

    walls_above, walls_below = _build_walls(aggs, snap.spot_price)
    nearest = None
    nearest_dist = None
    if walls_above and walls_below:
        a, b = walls_above[0], walls_below[0]
        if abs(a.distance_pct) <= abs(b.distance_pct):
            nearest, nearest_dist = a, a.distance_pct
        else:
            nearest, nearest_dist = b, b.distance_pct
    elif walls_above:
        nearest, nearest_dist = walls_above[0], walls_above[0].distance_pct
    elif walls_below:
        nearest, nearest_dist = walls_below[0], walls_below[0].distance_pct

    # Find biggest +GEX and -GEX strikes
    max_pos = max((a for a in aggs if a.net_gex > 0), default=None, key=lambda a: a.net_gex)
    max_neg = min((a for a in aggs if a.net_gex < 0), default=None, key=lambda a: a.net_gex)

    def _to_wall(a: StrikeAggregate | None) -> GammaWall | None:
        if a is None:
            return None
        side = "call_dominant" if a.call_gex >= a.put_gex else "put_dominant"
        dist = (a.strike - snap.spot_price) / snap.spot_price * 100 if snap.spot_price else 0
        return GammaWall(a.strike, a.net_gex, a.call_gex, a.put_gex, side, dist)

    flip = find_gamma_flip(aggs)
    flip_dist = (flip - snap.spot_price) / snap.spot_price * 100 if flip and snap.spot_price else None

    # Volatility Trigger — strongest positive-gamma concentration ABOVE the flip
    # (or ABOVE spot if no flip exists). This is SpotGamma's "last defensive
    # line" — broken before regime mathematically flips. See deep-research
    # finding #2 (high confidence, 3-0 verification).
    vol_trigger = None
    vol_trigger_dist = None
    if snap.spot_price:
        above_floor = max(flip or snap.spot_price, snap.spot_price)
        pos_above_floor = [a for a in aggs if a.net_gex > 0 and a.strike >= above_floor]
        if pos_above_floor:
            top = max(pos_above_floor, key=lambda a: a.net_gex)
            vol_trigger = top.strike
            vol_trigger_dist = (top.strike - snap.spot_price) / snap.spot_price * 100

    return GexAnalysis(
        ticker=snap.ticker,
        spot_price=snap.spot_price,
        as_of=snap.as_of,
        total_net_gex=total_net,
        total_call_gex=total_call,
        total_put_gex=total_put,
        regime=regime,
        regime_strength=_classify_strength(total_net),
        dealer_bias="bullish" if total_net >= 0 else "bearish",
        call_put_ratio=cp_ratio,
        gamma_flip=flip,
        flip_distance_pct=flip_dist,
        walls_above=walls_above,
        walls_below=walls_below,
        nearest_wall=nearest,
        nearest_wall_distance_pct=nearest_dist,
        max_pos_wall=_to_wall(max_pos),
        max_neg_wall=_to_wall(max_neg),
        aggregates=aggs,
        vol_trigger=vol_trigger,
        vol_trigger_distance_pct=vol_trigger_dist,
    )


# ──────────────────────────────────────────────────────────────────
# Per-expiry GEX (added 2026-06-08, per deep-research finding #1).
# 0DTE drives 59-62% of SPX volume (Cboe 2025) and compresses dealer
# hedging into the current session. All-expiry blends systematically
# dilute the dominant intraday signal. Compute separate GexAnalysis
# views per DTE bucket so day-trade detectors can score the 0DTE
# bucket primarily and swing detectors can score 8-30d primarily.
# ──────────────────────────────────────────────────────────────────

# Bucket boundaries — calendar days from today
DTE_BUCKETS = (
    ("0DTE",   0,   0),     # expires today
    ("1-7d",   1,   7),     # this week + next
    ("8-30d",  8,   30),    # the swing sweet spot
    ("31-90d", 31,  90),    # monthly/quarterly OPEX
    ("90d+",   91,  10000), # LEAPs, structural positioning
)


def _strike_dte(strike_row: StrikeRow, today_yyyymmdd: str) -> Optional[int]:
    """Days-to-expiry for one StrikeRow. None if expiration is malformed.
    Uses calendar days (not trading days) to match how dealer hedging horizons
    are quoted in the literature.
    """
    try:
        from datetime import date
        exp = str(strike_row.expiration).strip()
        # Bullflow ships YYYYMMDD strings; handle the few rare YYYY-MM-DD shapes too
        if "-" in exp:
            y, m, d = exp.split("-")[:3]
        else:
            y, m, d = exp[:4], exp[4:6], exp[6:8]
        ty, tm, td = today_yyyymmdd[:4], today_yyyymmdd[4:6], today_yyyymmdd[6:8]
        return (date(int(y), int(m), int(d)) - date(int(ty), int(tm), int(td))).days
    except Exception:
        return None


def _filter_to_bucket(snap: GexSnapshot, bucket_lo: int, bucket_hi: int,
                      today_yyyymmdd: str) -> GexSnapshot:
    """Build a new GexSnapshot containing only strikes whose DTE falls in
    [bucket_lo, bucket_hi]. Used by analyze_per_expiry — never mutates input."""
    kept = []
    for s in snap.strikes:
        dte = _strike_dte(s, today_yyyymmdd)
        if dte is None:
            continue
        if bucket_lo <= dte <= bucket_hi:
            kept.append(s)
    return GexSnapshot(ticker=snap.ticker, spot_price=snap.spot_price,
                       as_of=snap.as_of, strikes=kept)


def analyze_per_expiry(snap: GexSnapshot,
                       today_yyyymmdd: Optional[str] = None
                       ) -> dict[str, Optional[GexAnalysis]]:
    """Return one GexAnalysis per DTE bucket plus an "all" key for the
    aggregate. Missing buckets (no strikes in range) get value None.

    Day-trade detectors should consult result["0DTE"] (or ["1-7d"]) — that's
    where the meaningful intraday hedging pressure actually lives.

    Swing detectors should consult result["8-30d"] + ["31-90d"] — those
    represent committed positioning that will persist past today's session.
    """
    if today_yyyymmdd is None:
        import datetime
        today_yyyymmdd = datetime.date.today().strftime("%Y%m%d")
    out: dict[str, Optional[GexAnalysis]] = {"all": analyze(snap)}
    for label, lo, hi in DTE_BUCKETS:
        bucket_snap = _filter_to_bucket(snap, lo, hi, today_yyyymmdd)
        if not bucket_snap.strikes:
            out[label] = None
        else:
            try:
                out[label] = analyze(bucket_snap)
            except Exception:
                out[label] = None
    return out


def primary_bucket_for_horizon(horizon: str) -> str:
    """Which DTE bucket's GexAnalysis a given horizon's detectors should use.

    Per the deep research: 0DTE strikes drive intraday dealer hedging in a way
    aggregated GEX dilutes; weekly/monthly strikes drive swing-horizon flows.
    """
    if horizon in ("0dte",):
        return "0DTE"
    if horizon in ("weekly",):
        return "1-7d"
    if horizon in ("swing",):
        return "8-30d"
    return "all"


# ---------- dynamics: compare snapshots over time ----------

@dataclass
class StrikeDelta:
    strike: float
    net_gex_then: float
    net_gex_now: float
    delta: float            # now - then
    pct_change: float       # delta / |then|


@dataclass
class GexDynamics:
    """How GEX has changed between two snapshots."""
    ticker: str
    elapsed_minutes: float
    spot_then: float
    spot_now: float
    spot_change_pct: float
    total_net_then: float
    total_net_now: float
    total_net_delta: float
    growing_strikes: list[StrikeDelta]    # net_gex magnitude grew
    shrinking_strikes: list[StrikeDelta]  # net_gex magnitude shrank
    new_walls: list[StrikeDelta]          # strikes that didn't exist before


def compare(then: GexSnapshot, now: GexSnapshot, top_n: int = 5) -> GexDynamics:
    """Compare two GEX snapshots to surface what's changing."""
    aggs_then = {a.strike: a for a in aggregate_by_strike(then)}
    aggs_now = {a.strike: a for a in aggregate_by_strike(now)}

    deltas: list[StrikeDelta] = []
    new_walls: list[StrikeDelta] = []

    for strike, now_agg in aggs_now.items():
        then_agg = aggs_then.get(strike)
        if then_agg is None:
            if abs(now_agg.net_gex) > 1e6:
                new_walls.append(StrikeDelta(
                    strike=strike, net_gex_then=0.0, net_gex_now=now_agg.net_gex,
                    delta=now_agg.net_gex, pct_change=float("inf"),
                ))
            continue
        delta = now_agg.net_gex - then_agg.net_gex
        pct = (delta / abs(then_agg.net_gex)) if then_agg.net_gex else float("inf")
        deltas.append(StrikeDelta(
            strike=strike, net_gex_then=then_agg.net_gex, net_gex_now=now_agg.net_gex,
            delta=delta, pct_change=pct,
        ))

    # Growing: same-sign and magnitude increasing
    growing = [d for d in deltas
               if d.net_gex_then * d.net_gex_now > 0
               and abs(d.net_gex_now) > abs(d.net_gex_then)]
    growing.sort(key=lambda d: abs(d.delta), reverse=True)

    # Shrinking: same-sign and magnitude decreasing
    shrinking = [d for d in deltas
                 if d.net_gex_then * d.net_gex_now > 0
                 and abs(d.net_gex_now) < abs(d.net_gex_then)]
    shrinking.sort(key=lambda d: abs(d.delta), reverse=True)

    new_walls.sort(key=lambda d: abs(d.delta), reverse=True)

    # parse ISO times if possible, else assume just structural diff
    elapsed = 0.0
    try:
        from datetime import datetime
        t_then = datetime.fromisoformat(then.as_of.replace("Z", "+00:00"))
        t_now = datetime.fromisoformat(now.as_of.replace("Z", "+00:00"))
        elapsed = (t_now - t_then).total_seconds() / 60.0
    except Exception:
        pass

    spot_change = ((now.spot_price - then.spot_price) / then.spot_price * 100
                   if then.spot_price else 0.0)

    return GexDynamics(
        ticker=now.ticker,
        elapsed_minutes=elapsed,
        spot_then=then.spot_price,
        spot_now=now.spot_price,
        spot_change_pct=spot_change,
        total_net_then=then.total_net_gex,
        total_net_now=now.total_net_gex,
        total_net_delta=now.total_net_gex - then.total_net_gex,
        growing_strikes=growing[:top_n],
        shrinking_strikes=shrinking[:top_n],
        new_walls=new_walls[:top_n],
    )


# ---------- expiration-aware wall composition ----------

@dataclass
class ExpBucket:
    """One bucket in a wall's expiration composition."""
    key: str              # '0dte', 'this_week', 'next_week', 'beyond'
    label: str            # '0DTE', 'This Week', 'Next Week', 'Beyond'
    net_gex: float
    pct: float            # share of the wall's total |GEX|
    n_expirations: int


@dataclass
class WallComposition:
    """How a wall's GEX is distributed across expirations.

    `horizon_class` ('0dte' / 'weekly' / 'swing') is the recommendation for
    what kind of contract this wall supports — based on where the GEX lives,
    not just how close to spot the wall is.
    """
    strike: float
    total_net_gex: float
    buckets: list[ExpBucket]
    dominant: ExpBucket
    horizon_class: str        # '0dte' / 'weekly' / 'swing'
    notes: list[str] = field(default_factory=list)


def _bucket_for_expiration(exp_yyyymmdd: str, today_yyyymmdd: str) -> str:
    """Bucket an expiration string into 0dte / this_week / next_week / beyond.

    Uses calendar days for simplicity (not trading days). Buckets:
      0dte       = same day as today
      this_week  = within 1..5 calendar days
      next_week  = within 6..12 days
      beyond     = 13+ days
    """
    try:
        from datetime import datetime
        today = datetime.strptime(today_yyyymmdd, "%Y%m%d")
        exp = datetime.strptime(exp_yyyymmdd, "%Y%m%d")
    except (ValueError, TypeError):
        return "beyond"
    dte = (exp - today).days
    if dte <= 0:
        return "0dte"
    if dte <= 5:
        return "this_week"
    if dte <= 12:
        return "next_week"
    return "beyond"


def compose_wall(snap: GexSnapshot, strike: float, today_yyyymmdd: Optional[str] = None) -> WallComposition:
    """Decompose a wall's GEX across expiration buckets.

    Use this to tell apart a 0DTE pin (GEX concentrated in today's exp) from a
    swing-grade wall (GEX spread across multiple weeks).
    """
    if today_yyyymmdd is None:
        try:
            from datetime import datetime
            # snap.as_of is ISO-8601, e.g. '2026-05-12T17:41:26'
            t = datetime.fromisoformat(snap.as_of.replace("Z", "+00:00"))
            today_yyyymmdd = t.strftime("%Y%m%d")
        except Exception:
            from datetime import datetime
            today_yyyymmdd = datetime.utcnow().strftime("%Y%m%d")

    rows = [r for r in snap.strikes if abs(r.strike - strike) < 1e-6]
    if not rows:
        return WallComposition(
            strike=strike, total_net_gex=0.0,
            buckets=[], dominant=ExpBucket("beyond", "Beyond", 0.0, 0.0, 0),
            horizon_class="weekly",
        )

    bucket_keys = [("0dte", "0DTE"), ("this_week", "This Week"),
                   ("next_week", "Next Week"), ("beyond", "Beyond")]
    by_bucket: dict[str, dict] = {k: {"net": 0.0, "n": 0} for k, _ in bucket_keys}
    for r in rows:
        b = _bucket_for_expiration(r.expiration, today_yyyymmdd)
        by_bucket[b]["net"] += r.net_gex
        by_bucket[b]["n"] += 1

    total_abs = sum(abs(v["net"]) for v in by_bucket.values()) or 1.0
    total_net = sum(v["net"] for v in by_bucket.values())

    buckets: list[ExpBucket] = []
    for k, label in bucket_keys:
        v = by_bucket[k]
        buckets.append(ExpBucket(
            key=k, label=label,
            net_gex=v["net"],
            pct=abs(v["net"]) / total_abs * 100,
            n_expirations=v["n"],
        ))

    dominant = max(buckets, key=lambda b: b.pct)

    # Horizon classification:
    #   0dte:  >50% of |GEX| in today's exp
    #   swing: <30% in 0dte AND >40% in next_week+beyond combined
    #   weekly: everything in between (default)
    pct_0dte = next((b.pct for b in buckets if b.key == "0dte"), 0)
    pct_far = sum(b.pct for b in buckets if b.key in ("next_week", "beyond"))
    if pct_0dte >= 50:
        horizon_class = "0dte"
    elif pct_0dte < 30 and pct_far >= 40:
        horizon_class = "swing"
    else:
        horizon_class = "weekly"

    notes = []
    if pct_0dte >= 70:
        notes.append(f"Wall is {pct_0dte:.0f}% 0DTE — same-day-only positioning")
    elif pct_0dte >= 40:
        notes.append(f"Significant 0DTE concentration ({pct_0dte:.0f}%) — intraday-sensitive")
    if pct_far >= 60:
        notes.append(f"{pct_far:.0f}% lives in next week+ — swing-grade wall")

    return WallComposition(
        strike=strike,
        total_net_gex=total_net,
        buckets=buckets,
        dominant=dominant,
        horizon_class=horizon_class,
        notes=notes,
    )


# ---------- per-expiration dynamics (huge for 0DTE reads) ----------

@dataclass
class StrikeExpDelta:
    """How a single strike+expiration cell changed between two snapshots."""
    strike: float
    expiration: str
    bucket: str               # 0dte / this_week / next_week / beyond
    net_gex_then: float
    net_gex_now: float
    delta: float
    direction: str            # 'growing' / 'shrinking' / 'flipped'


def compare_per_expiration(then: GexSnapshot, now: GexSnapshot,
                            today_yyyymmdd: Optional[str] = None,
                            min_abs_delta: float = 5e6) -> list[StrikeExpDelta]:
    """Compute deltas at the (strike, expiration) granularity — not aggregated.

    A wall that is "growing" in aggregate but actually losing 0DTE positioning
    while gaining weekly positioning tells a very different story than aggregate-only
    can show.
    """
    if today_yyyymmdd is None:
        try:
            from datetime import datetime
            t = datetime.fromisoformat(now.as_of.replace("Z", "+00:00"))
            today_yyyymmdd = t.strftime("%Y%m%d")
        except Exception:
            from datetime import datetime
            today_yyyymmdd = datetime.utcnow().strftime("%Y%m%d")

    then_map: dict[tuple[float, str], float] = {}
    for r in then.strikes:
        then_map[(r.strike, r.expiration)] = then_map.get((r.strike, r.expiration), 0.0) + r.net_gex
    now_map: dict[tuple[float, str], float] = {}
    for r in now.strikes:
        now_map[(r.strike, r.expiration)] = now_map.get((r.strike, r.expiration), 0.0) + r.net_gex

    out: list[StrikeExpDelta] = []
    all_keys = set(then_map.keys()) | set(now_map.keys())
    for k in all_keys:
        strike, exp = k
        t_val = then_map.get(k, 0.0)
        n_val = now_map.get(k, 0.0)
        delta = n_val - t_val
        if abs(delta) < min_abs_delta:
            continue
        if t_val * n_val < 0:
            direction = "flipped"
        elif abs(n_val) > abs(t_val):
            direction = "growing"
        else:
            direction = "shrinking"
        out.append(StrikeExpDelta(
            strike=strike,
            expiration=exp,
            bucket=_bucket_for_expiration(exp, today_yyyymmdd),
            net_gex_then=t_val,
            net_gex_now=n_val,
            delta=delta,
            direction=direction,
        ))
    # Sort by absolute delta descending
    out.sort(key=lambda d: abs(d.delta), reverse=True)
    return out


# ---------- key levels for chart annotation ----------

@dataclass
class KeyLevel:
    rank: str            # 'KING', 'R1'..'R5', 'S1'..'S5'
    strike: float
    net_gex: float
    call_gex: float
    put_gex: float
    distance_pct: float
    side: str            # 'above', 'below', 'at_spot'
    label: str           # 'Resistance 1', 'Support 2', 'King Node', etc.


@dataclass
class KeyLevels:
    """Structured key levels for chart annotation and analysis.

    - king_node: strike with greatest |net_gex| anywhere in the chain
    - resistances: top 5 walls above spot, ranked by proximity (R1 = closest)
    - supports: top 5 walls below spot, ranked by proximity (S1 = closest)
    - all_levels: combined for chart annotation (deduplicated)
    """
    ticker: str
    spot_price: float
    king_node: Optional[KeyLevel]
    resistances: list[KeyLevel]
    supports: list[KeyLevel]

    @property
    def all_levels(self) -> list[KeyLevel]:
        out: list[KeyLevel] = []
        seen_strikes: set[float] = set()
        if self.king_node:
            out.append(self.king_node)
            seen_strikes.add(self.king_node.strike)
        for level in self.resistances + self.supports:
            if level.strike not in seen_strikes:
                out.append(level)
                seen_strikes.add(level.strike)
        return out


def derive_key_levels(a: GexAnalysis, min_wall_gex: float = 1e7,
                      max_walls_per_side: int = 5) -> KeyLevels:
    """Find the king node + ranked resistance/support levels.

    King node = strike with largest |net_gex| in the entire chain.
    Resistances/Supports = walls above/below spot, ranked by proximity.
    """
    aggs = a.aggregates
    spot = a.spot_price

    # King node — largest absolute net GEX anywhere
    king = None
    if aggs:
        king_agg = max(aggs, key=lambda x: abs(x.net_gex))
        if abs(king_agg.net_gex) >= min_wall_gex:
            king_side = "above" if king_agg.strike > spot else ("below" if king_agg.strike < spot else "at_spot")
            dist = (king_agg.strike - spot) / spot * 100 if spot else 0
            king = KeyLevel(
                rank="KING",
                strike=king_agg.strike,
                net_gex=king_agg.net_gex,
                call_gex=king_agg.call_gex,
                put_gex=king_agg.put_gex,
                distance_pct=dist,
                side=king_side,
                label="King Node",
            )

    # Resistances above spot — rank by proximity (closest first)
    above = [agg for agg in aggs
             if agg.strike > spot and abs(agg.net_gex) >= min_wall_gex]
    above.sort(key=lambda x: x.strike)  # ascending = closest first
    resistances = []
    for i, agg in enumerate(above[:max_walls_per_side]):
        if king and agg.strike == king.strike:
            continue
        rank = f"R{len(resistances) + 1}"
        dist = (agg.strike - spot) / spot * 100
        resistances.append(KeyLevel(
            rank=rank, strike=agg.strike, net_gex=agg.net_gex,
            call_gex=agg.call_gex, put_gex=agg.put_gex,
            distance_pct=dist, side="above",
            label=f"Resistance {len(resistances) + 1}",
        ))

    # Supports below spot — rank by proximity (closest first)
    below = [agg for agg in aggs
             if agg.strike < spot and abs(agg.net_gex) >= min_wall_gex]
    below.sort(key=lambda x: -x.strike)  # descending = closest first
    supports = []
    for i, agg in enumerate(below[:max_walls_per_side]):
        if king and agg.strike == king.strike:
            continue
        rank = f"S{len(supports) + 1}"
        dist = (agg.strike - spot) / spot * 100
        supports.append(KeyLevel(
            rank=rank, strike=agg.strike, net_gex=agg.net_gex,
            call_gex=agg.call_gex, put_gex=agg.put_gex,
            distance_pct=dist, side="below",
            label=f"Support {len(supports) + 1}",
        ))

    return KeyLevels(
        ticker=a.ticker, spot_price=spot,
        king_node=king, resistances=resistances, supports=supports,
    )


# ---------- price targets + key levels ----------

@dataclass
class PriceTargets:
    """Derived directional thesis + key levels from GEX positioning.

    Logic:
    - Bias = sign of total net GEX + dealer hedging behavior
    - Primary target = strongest magnetic strike near spot (regime-dependent)
    - Support = strongest +GEX wall below spot (positive regime defends down)
               OR most negative -GEX strike below spot (negative regime acceleration risk)
    - Resistance = strongest +GEX wall above spot (positive regime caps up)
                  OR negative gamma zone above flip (could squeeze)
    - Expected range = +/- the distance to the closer of the two adjacent walls
    """
    ticker: str
    spot_price: float
    bias: str                    # 'bullish', 'bearish', 'neutral'
    bias_reasoning: str
    primary_target: Optional[float]
    primary_target_reasoning: str
    secondary_target: Optional[float]
    key_support: Optional[float]
    support_reasoning: str
    key_resistance: Optional[float]
    resistance_reasoning: str
    expected_range_low: Optional[float]
    expected_range_high: Optional[float]
    thesis: str                  # 1-line synthesized view


def derive_price_targets(a: GexAnalysis) -> PriceTargets:
    """Synthesize directional thesis and key levels from the analysis."""
    spot = a.spot_price

    # Bias logic
    if a.regime == "positive":
        if a.max_pos_wall and a.max_pos_wall.strike > spot:
            bias = "bullish"
            bias_reason = (f"Positive gamma ({a.regime_strength}); largest +GEX wall "
                           f"${a.max_pos_wall.strike:.2f} above spot acts as magnet up")
        elif a.max_pos_wall and a.max_pos_wall.strike < spot:
            bias = "neutral"
            bias_reason = (f"Positive gamma ({a.regime_strength}) but main magnet "
                           f"${a.max_pos_wall.strike:.2f} sits BELOW spot — pin risk down")
        else:
            bias = "neutral"
            bias_reason = f"Positive gamma ({a.regime_strength}); no dominant wall direction"
    else:  # negative
        if a.dealer_bias == "bearish":
            bias = "bearish"
            bias_reason = (f"Negative gamma ({a.regime_strength}); dealers short gamma — "
                           f"moves DOWN amplify (puts dominant)")
        else:
            bias = "bullish"
            bias_reason = f"Negative gamma ({a.regime_strength}); moves up can squeeze"

    # Primary target — closest major +GEX wall in bias direction
    primary = None
    primary_reason = ""
    if bias == "bullish":
        candidates = [w for w in a.walls_above if w.net_gex > 0]
        if candidates:
            primary = max(candidates, key=lambda w: abs(w.net_gex))
            primary_reason = (f"${primary.strike:.2f} — top +GEX wall above spot "
                              f"({primary.net_gex/1e9:+.2f}B), {primary.distance_pct:+.2f}%")
    elif bias == "bearish":
        candidates = [w for w in a.walls_below if w.net_gex < 0]
        if candidates:
            primary = min(candidates, key=lambda w: w.net_gex)
            primary_reason = (f"${primary.strike:.2f} — top -GEX zone below spot "
                              f"({primary.net_gex/1e9:.2f}B), {primary.distance_pct:+.2f}%")
        elif a.walls_below:
            primary = a.walls_below[0]
            primary_reason = f"${primary.strike:.2f} — largest GEX zone below"

    primary_strike = primary.strike if primary else None

    # Secondary target — next wall further in bias direction
    secondary = None
    if bias == "bullish" and len(a.walls_above) > 1:
        ws = [w for w in a.walls_above if (not primary or w.strike != primary.strike)]
        if ws:
            secondary = max(ws, key=lambda w: abs(w.net_gex)).strike
    elif bias == "bearish" and len(a.walls_below) > 1:
        ws = [w for w in a.walls_below if (not primary or w.strike != primary.strike)]
        if ws:
            secondary = min(ws, key=lambda w: w.net_gex).strike

    # Support — biggest +GEX wall below spot (defends in + regime)
    support = None
    support_reason = ""
    pos_below = [w for w in a.walls_below if w.net_gex > 0]
    if pos_below:
        s = max(pos_below, key=lambda w: w.net_gex)
        support = s.strike
        support_reason = (f"${s.strike:.2f} — +GEX support ({s.net_gex/1e9:+.2f}B), "
                          f"{s.distance_pct:+.2f}%")
    elif a.gamma_flip and a.gamma_flip < spot:
        support = a.gamma_flip
        support_reason = f"${a.gamma_flip:.2f} — gamma flip (regime change risk below)"

    # Resistance — biggest +GEX wall above spot
    resistance = None
    resistance_reason = ""
    pos_above = [w for w in a.walls_above if w.net_gex > 0]
    if pos_above:
        r = max(pos_above, key=lambda w: w.net_gex)
        resistance = r.strike
        resistance_reason = (f"${r.strike:.2f} — +GEX cap ({r.net_gex/1e9:+.2f}B), "
                             f"{r.distance_pct:+.2f}%")
    elif a.gamma_flip and a.gamma_flip > spot:
        resistance = a.gamma_flip
        resistance_reason = f"${a.gamma_flip:.2f} — gamma flip (resistance unless broken)"

    # Expected range — tighter of (nearest wall up, nearest wall down)
    nearest_up = (a.walls_above[0].strike if a.walls_above else None)
    nearest_down = (a.walls_below[0].strike if a.walls_below else None)
    range_low = nearest_down
    range_high = nearest_up

    # Build one-line thesis
    if bias == "bullish" and primary_strike:
        thesis = f"{a.ticker} biased BULLISH toward ${primary_strike:.2f}"
    elif bias == "bearish" and primary_strike:
        thesis = f"{a.ticker} biased BEARISH toward ${primary_strike:.2f}"
    elif primary_strike:
        thesis = f"{a.ticker} pinning near ${primary_strike:.2f}"
    else:
        thesis = f"{a.ticker} no dominant directional thesis"

    return PriceTargets(
        ticker=a.ticker,
        spot_price=spot,
        bias=bias,
        bias_reasoning=bias_reason,
        primary_target=primary_strike,
        primary_target_reasoning=primary_reason,
        secondary_target=secondary,
        key_support=support,
        support_reasoning=support_reason,
        key_resistance=resistance,
        resistance_reasoning=resistance_reason,
        expected_range_low=range_low,
        expected_range_high=range_high,
        thesis=thesis,
    )


# ---------- multi-window dynamics: intraday + multi-day ----------

@dataclass
class MultiWindowDynamics:
    """GEX changes across multiple time windows.

    Intraday windows show short-term momentum (daytrade signal).
    Multi-day windows show structural positioning shifts (swing signal).
    """
    ticker: str
    last_15m: Optional[GexDynamics] = None
    last_1h: Optional[GexDynamics] = None
    since_open: Optional[GexDynamics] = None
    vs_prev_close: Optional[GexDynamics] = None
    vs_3d_ago: Optional[GexDynamics] = None
    vs_1w_ago: Optional[GexDynamics] = None

    @property
    def intraday(self) -> Optional[GexDynamics]:
        """Best available intraday window for setup logic."""
        return self.last_15m or self.last_1h or self.since_open

    @property
    def swing(self) -> Optional[GexDynamics]:
        """Best available multi-day window for setup logic."""
        return self.vs_prev_close or self.vs_3d_ago or self.vs_1w_ago

    def has_intraday(self) -> bool:
        return any([self.last_15m, self.last_1h, self.since_open])

    def has_swing(self) -> bool:
        return any([self.vs_prev_close, self.vs_3d_ago, self.vs_1w_ago])


def build_multi_window(now: GexSnapshot, history_provider) -> MultiWindowDynamics:
    """Build all available time-window comparisons.

    history_provider is a callable that takes a window key string and returns
    a GexSnapshot or None. Window keys: '15m', '1h', 'open', 'prev_close',
    '3d', '1w'.
    """
    mw = MultiWindowDynamics(ticker=now.ticker)
    for key, attr in [
        ("15m", "last_15m"),
        ("1h", "last_1h"),
        ("open", "since_open"),
        ("prev_close", "vs_prev_close"),
        ("3d", "vs_3d_ago"),
        ("1w", "vs_1w_ago"),
    ]:
        then = history_provider(key)
        if then is not None:
            setattr(mw, attr, compare(then, now))
    return mw
