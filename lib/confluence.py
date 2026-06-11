"""Confluence primitives for the swing layer.

The thesis (from Shan's reference charts — RL, VRT, BE): the highest-quality
swing-continuation trade is a strong uptrend that pulls back in an *orderly,
down-sloping* consolidation (falling wedge / bull flag) into a STACK of
supports — the EMA cloud, an anchored VWAP, a prior horizontal shelf, a rising
50SMA — and then breaks the pullback trendline on expanding volume.

A single moving-average touch is weak. *Several independent supports converging
at the same price* is the signal. This module computes those independent
factors as pure functions on daily bars so:
  - they're cheap, deterministic, and unit-testable (no API, no I/O),
  - they can enrich ANY detector, not just one,
  - `detect_confluence_breakout` (swing_setups.py) can ask "how many supports
    converge at this pullback low, and did price just break the trendline?"

Nothing here decides a trade. It measures geometry. The edge_gate decides.

Primitives:
  anchored_vwap(bars, anchor_idx)          — VWAP from an anchor bar to the end
  pick_anchor_swing_low / _high            — anchor selectors (start-of-leg / extreme)
  ema_cloud(closes, fast, slow)            — the band between two EMAs + posture
  detect_pullback_trendline(bars, dir)     — fit the wedge/flag line + break test
  volume_contraction(bars, ...)            — dry-up in the base + breakout expansion
  horizontal_levels(bars, ...)             — recent pivot-cluster price shelves
  confluence_at(dc, price, dir, gex)       — which supports converge near `price`
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, TYPE_CHECKING

from .insightsentry import Bar

if TYPE_CHECKING:                       # avoid a runtime import cycle
    from .daily_chart import DailyChart
    from .analyzer import GexAnalysis


# ---------- small indicators (self-contained for testability) ----------

def _ema_series(values: list[float], length: int) -> list[float]:
    if not values:
        return []
    k = 2 / (length + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def _atr(bars: list[Bar], length: int = 14) -> Optional[float]:
    if len(bars) < length + 1:
        return None
    trs = []
    for i in range(1, len(bars)):
        b, prev_c = bars[i], bars[i - 1].c
        trs.append(max(b.h - b.l, abs(b.h - prev_c), abs(b.l - prev_c)))
    atr = sum(trs[:length]) / length
    for t in trs[length:]:
        atr = (atr * (length - 1) + t) / length
    return atr


def _pivots(bars: list[Bar], kind: str, width: int = 2,
            start: int = 0) -> list[int]:
    """Indices of local pivot highs/lows (width bars on each side).

    `start` lets callers restrict the search to a recent window.
    """
    out: list[int] = []
    n = len(bars)
    for i in range(max(width, start), n - width):
        window = bars[i - width: i + width + 1]
        if kind == "high":
            if bars[i].h >= max(b.h for b in window):
                out.append(i)
        else:
            if bars[i].l <= min(b.l for b in window):
                out.append(i)
    return out


# ---------- anchored VWAP ----------

def anchored_vwap(bars: list[Bar], anchor_idx: int) -> Optional[float]:
    """Volume-weighted average price from `anchor_idx` through the last bar.

    Uses the typical price (H+L+C)/3 per bar. Returns None if there is no
    volume in the window (some feeds give 0-volume bars) or the index is bad.
    """
    if anchor_idx < 0 or anchor_idx >= len(bars):
        return None
    num = 0.0
    den = 0.0
    for b in bars[anchor_idx:]:
        tp = (b.h + b.l + b.c) / 3.0
        num += tp * b.v
        den += b.v
    if den <= 0:
        return None
    return num / den


def pick_anchor_swing_low(bars: list[Bar], lookback: int = 120,
                          width: int = 3) -> Optional[int]:
    """Anchor = the most significant swing low that started the current up-leg.

    We take the lowest low among recent pivot lows in the lookback window — the
    base the current advance launched from. AVWAP anchored there is the
    average price every buyer of the leg paid; pullbacks that hold it are
    institutional accumulation, not distribution.
    """
    if len(bars) < width * 2 + 2:
        return None
    start = max(0, len(bars) - lookback)
    piv = _pivots(bars, "low", width=width, start=start)
    if not piv:
        return None
    return min(piv, key=lambda i: bars[i].l)


def pick_anchor_swing_high(bars: list[Bar], lookback: int = 120,
                           width: int = 3) -> Optional[int]:
    """Anchor = the most significant recent swing high (for pullbacks FROM a top
    and for bearish flags). AVWAP from the high is the average price of the
    distribution; a bearish flag that respects it from below is real supply."""
    if len(bars) < width * 2 + 2:
        return None
    start = max(0, len(bars) - lookback)
    piv = _pivots(bars, "high", width=width, start=start)
    if not piv:
        return None
    return max(piv, key=lambda i: bars[i].h)


# ---------- EMA cloud ----------

@dataclass
class EmaCloud:
    fast: float                  # latest fast EMA
    slow: float                  # latest slow EMA
    top: float                   # max(fast, slow)
    bottom: float                # min(fast, slow)
    bullish: bool                # fast > slow (cloud green / supportive)
    price_in_cloud: bool         # close between bottom and top
    holding_above: bool          # close >= top (bull pullback held the cloud)
    holding_below: bool          # close <= bottom (bear flag capped by the cloud)


def ema_cloud(closes: list[float], fast: int = 8, slow: int = 21,
              price: Optional[float] = None) -> Optional[EmaCloud]:
    """The band between a fast and slow EMA — Shan's 'Ripster MTF cloud' analog.

    A pullback that bounces from the TOP of a bullish cloud is the textbook
    continuation entry; one that closes back inside/below it is suspect.
    """
    if len(closes) < slow + 1:
        return None
    f = _ema_series(closes, fast)[-1]
    s = _ema_series(closes, slow)[-1]
    top, bottom = max(f, s), min(f, s)
    px = price if price is not None else closes[-1]
    return EmaCloud(
        fast=f, slow=s, top=top, bottom=bottom,
        bullish=f > s,
        price_in_cloud=bottom <= px <= top,
        holding_above=px >= top,
        holding_below=px <= bottom,
    )


# ---------- pullback trendline (wedge / flag / channel) ----------

@dataclass
class TrendlineFit:
    direction: str               # 'bullish' | 'bearish' (the breakout direction)
    slope: float                 # price units per bar (signed)
    current_value: float         # trendline price at the last bar index
    broke: bool                  # last close cleared the trendline in `direction`
    touches: int                 # pivots the line was fit through
    span_bars: int               # bars from first to last pivot
    pullback_shape_ok: bool      # the line slopes the RIGHT way for a pullback
    rationale: str = ""


def _linreg(xs: list[float], ys: list[float]) -> tuple[float, float]:
    """Ordinary least-squares slope, intercept."""
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return 0.0, my
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * mx
    return slope, intercept


def detect_pullback_trendline(bars: list[Bar], direction: str,
                              lookback: int = 25, width: int = 2,
                              break_buffer_atr: float = 0.1,
                              ) -> Optional[TrendlineFit]:
    """Fit the consolidation trendline and test whether price just broke it.

    bullish: connect the *lower-highs* of the pullback (descending resistance).
             A break = the last close clears the line to the upside.
    bearish: connect the *higher-lows* of a bear flag (ascending support).
             A break = the last close clears the line to the downside.

    `pullback_shape_ok` flags whether the line slopes the way a genuine
    pullback should (down-into-strength for bullish, up-into-weakness for
    bearish). A rising-highs line on a 'bullish' call isn't a pullback.
    """
    n = len(bars)
    if n < lookback:
        return None
    atr = _atr(bars[-(lookback + 15):]) or 0.0
    last = n - 1
    start = n - lookback
    kind = "high" if direction == "bullish" else "low"
    piv = _pivots(bars, kind, width=width, start=start)
    # Drop pivots too close to the right edge (need them to define the line,
    # not BE the breakout bar).
    piv = [i for i in piv if i <= last - 1]
    if len(piv) < 2:
        return None

    xs = [float(i) for i in piv]
    ys = [bars[i].h if kind == "high" else bars[i].l for i in piv]
    slope, intercept = _linreg(xs, ys)
    current_value = slope * last + intercept

    last_close = bars[last].c
    buf = break_buffer_atr * atr
    if direction == "bullish":
        broke = last_close > current_value + buf
        shape_ok = slope <= 0.0001 * (ys[0] if ys else 1)   # flat or descending highs
    else:
        broke = last_close < current_value - buf
        shape_ok = slope >= -0.0001 * (ys[0] if ys else 1)  # flat or ascending lows

    span = piv[-1] - piv[0]
    shape_word = "descending" if slope < 0 else ("ascending" if slope > 0 else "flat")
    rationale = (f"{shape_word} {kind}s trendline through {len(piv)} pivots "
                 f"(now ${current_value:.2f})")
    return TrendlineFit(
        direction=direction, slope=slope, current_value=current_value,
        broke=broke, touches=len(piv), span_bars=span,
        pullback_shape_ok=shape_ok, rationale=rationale,
    )


# ---------- volume contraction / expansion ----------

@dataclass
class VolumeProfile:
    baseline_vol: float          # avg vol of the impulse window before the base
    base_vol: float              # avg vol of the consolidation
    dryup_ratio: float           # base_vol / baseline_vol (<1 = healthy dry-up)
    last_vol: float              # most recent bar's volume
    breakout_expansion: float    # last_vol / base_vol (>1 = conviction)
    dried_up: bool
    expanded: bool


def volume_contraction(bars: list[Bar], base_window: int = 10,
                       baseline_window: int = 20,
                       dryup_max: float = 0.9,
                       expansion_min: float = 1.3) -> Optional[VolumeProfile]:
    """Healthy pullback = volume dries up in the base; a real break expands it.

    Generalizes the displacement engine's volume logic into a reusable check.
    `base_window` = the consolidation bars; `baseline_window` = the impulse
    bars immediately before the base.
    """
    n = len(bars)
    if n < base_window + baseline_window + 1:
        return None
    base = bars[-base_window:]
    baseline = bars[-(base_window + baseline_window):-base_window]
    base_vol = sum(b.v for b in base) / len(base)
    baseline_vol = sum(b.v for b in baseline) / len(baseline)
    if baseline_vol <= 0:
        return None
    last_vol = bars[-1].v
    dryup_ratio = base_vol / baseline_vol
    breakout_expansion = (last_vol / base_vol) if base_vol > 0 else 1.0
    return VolumeProfile(
        baseline_vol=baseline_vol, base_vol=base_vol, dryup_ratio=dryup_ratio,
        last_vol=last_vol, breakout_expansion=breakout_expansion,
        dried_up=dryup_ratio < dryup_max,
        expanded=breakout_expansion >= expansion_min,
    )


# ---------- horizontal levels ----------

def horizontal_levels(bars: list[Bar], lookback: int = 120, width: int = 3,
                      cluster_atr: float = 0.6) -> list[float]:
    """Recent pivot-cluster price shelves (support/resistance the market remembers).

    Returns level prices (cluster centroids), strongest (most-touched) first.
    """
    n = len(bars)
    if n < width * 2 + 2:
        return []
    atr = _atr(bars[-(lookback + 15):]) or 0.0
    start = max(0, n - lookback)
    pts: list[float] = []
    for i in _pivots(bars, "high", width=width, start=start):
        pts.append(bars[i].h)
    for i in _pivots(bars, "low", width=width, start=start):
        pts.append(bars[i].l)
    if not pts:
        return []
    tol = cluster_atr * atr if atr > 0 else (sum(pts) / len(pts)) * 0.01
    pts.sort()
    clusters: list[list[float]] = [[pts[0]]]
    for p in pts[1:]:
        if p - clusters[-1][-1] <= tol:
            clusters[-1].append(p)
        else:
            clusters.append([p])
    # centroid + touch count, strongest first
    scored = [(sum(c) / len(c), len(c)) for c in clusters]
    scored.sort(key=lambda x: -x[1])
    return [lvl for lvl, _ in scored]


# ---------- confluence aggregation ----------

@dataclass
class ConfluenceResult:
    price: float
    direction: str
    atr: float
    tol: float                                  # tolerance band used (price units)
    factors: list = field(default_factory=list)  # list of (name, level, dist_pct)
    levels: list = field(default_factory=list)    # convenience: the converging prices

    @property
    def count(self) -> int:
        return len(self.factors)

    @property
    def names(self) -> list:
        return [f[0] for f in self.factors]


def confluence_at(dc: "DailyChart", price: float, direction: str,
                  gex: "Optional[GexAnalysis]" = None,
                  tol_atr: float = 0.5) -> ConfluenceResult:
    """How many INDEPENDENT supports converge within ~tol_atr×ATR of `price`?

    For bullish setups the supports we want clustered BELOW/AT price:
        EMA cloud top, 21EMA, 50SMA, 200SMA, anchored VWAP (swing-low + 52w-high),
        a horizontal shelf, and a +GEX wall acting as a magnet/floor.
    Bearish mirrors (resistance clustered AT/ABOVE price).

    The convergence count is the signal — three supports stacked at one price is
    a far better pullback entry than one MA touch.
    """
    atr = dc.atr14 or (price * 0.02)
    tol = tol_atr * atr
    factors: list[tuple] = []

    def _add(name: str, level: Optional[float]):
        if level is None or level <= 0:
            return
        if abs(price - level) <= tol:
            factors.append((name, level, (price - level) / price * 100))

    closes = [b.c for b in dc.bars] if dc.bars else []

    # Moving averages
    _add("21EMA", dc.ema21)
    _add("50SMA", dc.sma50)
    _add("200SMA", dc.sma200)

    # EMA cloud (8/21) — count the cloud edge nearest price
    cloud = ema_cloud(closes, 8, 21, price=price) if closes else None
    if cloud:
        edge = cloud.bottom if direction == "bullish" else cloud.top
        _add("EMA cloud", edge)

    # Anchored VWAPs
    if dc.bars:
        a_lo = pick_anchor_swing_low(dc.bars)
        if a_lo is not None:
            _add("AVWAP (swing low)", anchored_vwap(dc.bars, a_lo))
        a_hi = pick_anchor_swing_high(dc.bars)
        if a_hi is not None:
            _add("AVWAP (52w high)", anchored_vwap(dc.bars, a_hi))

    # Horizontal shelf
    if dc.bars:
        for lvl in horizontal_levels(dc.bars)[:4]:
            if abs(price - lvl) <= tol:
                _add("horizontal shelf", lvl)
                break

    # GEX wall as support (bullish) / resistance (bearish)
    if gex is not None:
        if direction == "bullish" and getattr(gex, "max_pos_wall", None):
            _add("+GEX wall", gex.max_pos_wall.strike)
        elif direction == "bearish" and getattr(gex, "max_neg_wall", None):
            _add("-GEX wall", gex.max_neg_wall.strike)

    return ConfluenceResult(
        price=price, direction=direction, atr=atr, tol=tol,
        factors=factors, levels=[f[1] for f in factors],
    )
