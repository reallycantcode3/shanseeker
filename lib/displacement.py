"""ICT displacement detection for the swing layer.

A *displacement* is a strong, decisive directional candle that breaks a swing
pivot and leaves a Fair Value Gap (FVG) behind — the footprint of institutional
participation, not a liquidity sweep. The setup we actually trade here is the
one Shan likes: price *displaces*, then **bases around the displacement zone for
days-to-weeks** (gathering liquidity, repeatedly tagging the FVG without
invalidating the structural break), and finally **breaks out in the displacement
direction**. Continuation only — we trade WITH the displacement.

Two states are emitted for any qualifying displacement still intact:
  - "coiling"  → displaced, base formed, no break yet (WATCH — alert only)
  - "break"    → base formed AND the latest bar broke out (the actionable trigger)

The detector is STATELESS: it reads the bar series and decides current state.
The whole base history is in the bars, so we don't need to persist coils.

Timeframe-agnostic — feed it daily bars or weekly bars (resample_weekly()).
Wired into swing_setups.py as four setup types so /edge buckets them
independently (per the lesson that bullish vs bearish diverge wildly):
    disp_break_d / disp_coil_d / disp_break_w / disp_coil_w

FVG geometry (3-candle imbalance, displacement = the middle candle d):
    bullish FVG: bars[d+1].l > bars[d-1].h  → gap (bars[d-1].h, bars[d+1].l)
    bearish FVG: bars[d+1].h < bars[d-1].l  → gap (bars[d+1].h, bars[d-1].l)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .insightsentry import Bar


# ---------- config ----------

@dataclass
class DispConfig:
    timeframe: str                       # 'daily' | 'weekly'
    atr_len: int = 14
    body_atr_mult: float = 1.5           # displacement body ≥ this × ATR
    fvg_min_atr: float = 0.15            # FVG must be at least this × ATR (filter micro-gaps)
    swing_lookback: int = 10             # bars back to define the swing pivot the displacement breaks
    base_bars: tuple = (8, 25)           # qualifying base length (min, max) bars
    compression_ratio_max: float = 0.7   # base avg-TR / displacement ATR must be below this
    min_fvg_tags: int = 1                # FVG must be retested at least this many times during the base
    invalidation_buffer: float = 0.5     # × ATR beyond the FVG before the structural break is dead
    break_confirm_atr: float = 0.25      # close must clear the base range by this × ATR to count as a break
    stop_buffer: float = 0.5             # stop placed this × ATR beyond the FVG
    sweep_lookback: int = 3              # bars before the breakout to look for a stop-hunt into the FVG
    # --- volume / demand-zone quality (the expert layer) ---
    vol_lookback: int = 20               # bars before the displacement for the baseline volume
    disp_vol_strong: float = 1.3         # displacement vol ≥ this × baseline → institutional
    disp_vol_min: float = 0.7            # displacement vol below this × baseline → reject (thin, not real)
    vol_dryup_max: float = 0.85          # base vol < this × baseline → accumulation (sellers exhausted)
    break_vol_strong: float = 1.5        # break-bar vol ≥ this × base vol → conviction breakout
    break_vol_ok: float = 1.3
    break_vol_min: float = 0.7           # break-bar vol below this × base vol → reject (likely fakeout)
    shelf_atr: float = 0.3               # base bars whose low/high sits within this × ATR of the base floor


DAILY_CFG = DispConfig("daily", base_bars=(8, 25))
WEEKLY_CFG = DispConfig("weekly", base_bars=(3, 12), swing_lookback=8, sweep_lookback=2)


# ---------- event ----------

@dataclass
class DisplacementEvent:
    direction: str                       # 'bullish' | 'bearish'
    timeframe: str                       # 'daily' | 'weekly'
    state: str                           # 'coiling' | 'break'
    disp_idx: int
    fvg_top: float
    fvg_bottom: float
    base_bars: int
    base_high: float
    base_low: float
    fvg_tags: int
    swept_before_break: bool
    compression_ratio: float
    disp_vol_ratio: float                # displacement volume / pre-displacement baseline
    base_vol_ratio: float                # base volume / pre-displacement baseline (<1 = dry-up)
    break_vol_ratio: float               # break-bar volume / base volume (break state only)
    shelf_tests: int                     # base bars defending the floor (demand-zone touches)
    score: float
    entry: float
    stop: float
    target_1: float
    target_2: float
    rationale: list = field(default_factory=list)


# ---------- indicators ----------

def _atr_series(bars: list[Bar], length: int = 14) -> list[Optional[float]]:
    """Wilder ATR at each bar index (None until enough data)."""
    n = len(bars)
    out: list[Optional[float]] = [None] * n
    if n < length + 1:
        return out
    trs = []  # trs[k] = true range at bar k+1
    for i in range(1, n):
        tr = max(bars[i].h - bars[i].l,
                 abs(bars[i].h - bars[i - 1].c),
                 abs(bars[i].l - bars[i - 1].c))
        trs.append(tr)
    atr = sum(trs[:length]) / length
    out[length] = atr
    for i in range(length + 1, n):
        atr = (atr * (length - 1) + trs[i - 1]) / length
        out[i] = atr
    return out


def _avg_tr(bars: list[Bar]) -> float:
    if len(bars) < 2:
        return (bars[0].h - bars[0].l) if bars else 0.0
    trs = []
    for i in range(1, len(bars)):
        trs.append(max(bars[i].h - bars[i].l,
                       abs(bars[i].h - bars[i - 1].c),
                       abs(bars[i].l - bars[i - 1].c)))
    return sum(trs) / len(trs)


# ---------- weekly resampling ----------

def resample_weekly(daily_bars: list[Bar]) -> list[Bar]:
    """Aggregate daily bars into weekly bars (ISO week buckets)."""
    if not daily_bars:
        return []
    buckets: dict = {}
    order: list = []
    for b in daily_bars:
        y, w, _ = b.t.isocalendar()
        key = (y, w)
        if key not in buckets:
            buckets[key] = [b]
            order.append(key)
        else:
            buckets[key].append(b)
    out: list[Bar] = []
    for key in order:
        grp = buckets[key]
        out.append(Bar(
            t=grp[0].t,
            o=grp[0].o,
            h=max(x.h for x in grp),
            l=min(x.l for x in grp),
            c=grp[-1].c,
            v=sum(x.v for x in grp),
        ))
    return out


# ---------- core detection ----------

def _evaluate(bars: list[Bar], d: int, a: float,
              cfg: DispConfig, last: int) -> Optional[DisplacementEvent]:
    """Evaluate a displacement candidate at index d. Returns an event or None."""
    disp = bars[d]
    body = abs(disp.c - disp.o)
    if body < cfg.body_atr_mult * a:
        return None
    direction = "bullish" if disp.c > disp.o else "bearish"

    # Must break a swing pivot (close beyond the prior N-bar extreme).
    piv_hi = max(b.h for b in bars[d - cfg.swing_lookback:d])
    piv_lo = min(b.l for b in bars[d - cfg.swing_lookback:d])
    if direction == "bullish" and disp.c <= piv_hi:
        return None
    if direction == "bearish" and disp.c >= piv_lo:
        return None

    # FVG across [d-1, d+1] (needs the candle after the displacement).
    if d + 1 > last:
        return None
    prev_, next_ = bars[d - 1], bars[d + 1]
    if direction == "bullish":
        if next_.l <= prev_.h:
            return None
        fvg_bottom, fvg_top = prev_.h, next_.l
    else:
        if next_.h >= prev_.l:
            return None
        fvg_bottom, fvg_top = next_.h, prev_.l
    fvg_size = fvg_top - fvg_bottom
    if fvg_size < cfg.fvg_min_atr * a:
        return None

    # Base = everything after the FVG completes (d+1 .. last).
    base = bars[d + 1:last + 1]
    base_bars = len(base)
    if base_bars < 1:
        return None
    base_high = max(b.h for b in base)
    base_low = min(b.l for b in base)

    # Structural break must still hold (no decisive close back through the FVG).
    buf = cfg.invalidation_buffer * a
    if direction == "bullish":
        if any(b.c < fvg_bottom - buf for b in base):
            return None
    else:
        if any(b.c > fvg_top + buf for b in base):
            return None

    # FVG retests during the base (liquidity gathering — wick into the gap).
    if direction == "bullish":
        tags = sum(1 for b in base if fvg_bottom - buf <= b.l <= fvg_top)
    else:
        tags = sum(1 for b in base if fvg_bottom <= b.h <= fvg_top + buf)

    # Compression — base should be quieter than the displacement itself.
    base_tr = _avg_tr(base)
    compression = base_tr / a if a > 0 else 99.0

    # Break detection — latest bar closes beyond the PRIOR base range.
    prior_base = base[:-1] if base_bars >= 2 else base
    pb_high = max(b.h for b in prior_base)
    pb_low = min(b.l for b in prior_base)
    lastbar = bars[last]
    broke = False
    if direction == "bullish" and lastbar.c > pb_high + cfg.break_confirm_atr * a:
        broke = True
    if direction == "bearish" and lastbar.c < pb_low - cfg.break_confirm_atr * a:
        broke = True

    min_b, max_b = cfg.base_bars

    if broke:
        state = "break"
        # A break is only the loved setup if a real base preceded it.
        if (base_bars - 1) < min_b:
            return None
    else:
        state = "coiling"
        if not (min_b <= base_bars <= max_b):
            return None
        if compression > cfg.compression_ratio_max:
            return None
        if tags < cfg.min_fvg_tags:
            return None

    # Stop-hunt into the FVG just before the breakout (textbook continuation).
    swept = False
    pre = base[:-1]
    recent = pre[-cfg.sweep_lookback:] if pre else []
    if direction == "bullish":
        swept = any(b.l <= fvg_bottom and b.c >= fvg_bottom for b in recent)
    else:
        swept = any(b.h >= fvg_top and b.c <= fvg_top for b in recent)

    # ---- volume / demand-zone analysis (the expert layer) ----
    # Real displacement is institutional → it moves on volume, not a thin drift.
    # A quality base shows volume DRY-UP (sellers exhausted = accumulation), and
    # a real breakout EXPANDS volume. A demand shelf = a floor defended repeatedly.
    pre_window = bars[max(0, d - cfg.vol_lookback):d]
    pre_vol = sum(b.v for b in pre_window) / len(pre_window) if pre_window else 0.0
    cons = base[:-1] if broke and base_bars >= 2 else base   # consolidation bars
    base_vol = sum(b.v for b in cons) / len(cons) if cons else 0.0

    disp_vol_ratio = (disp.v / pre_vol) if pre_vol > 0 else 1.0
    base_vol_ratio = (base_vol / pre_vol) if pre_vol > 0 else 1.0
    break_vol_ratio = (lastbar.v / base_vol) if (broke and base_vol > 0) else 1.0

    # Hard volume gates — keep obvious junk out (only when we have volume data).
    if pre_vol > 0 and disp_vol_ratio < cfg.disp_vol_min:
        return None                       # thin "displacement" — not institutional
    if broke and base_vol > 0 and break_vol_ratio < cfg.break_vol_min:
        return None                       # weak-volume breakout — likely a fakeout

    # Demand shelf: base bars defending the floor (bullish) / ceiling (bearish).
    shelf_band = cfg.shelf_atr * a
    if direction == "bullish":
        shelf_tests = sum(1 for b in cons if abs(b.l - base_low) <= shelf_band)
    else:
        shelf_tests = sum(1 for b in cons if abs(b.h - base_high) <= shelf_band)

    # ---- score (mapped into the ~40-95 band the other detectors use) ----
    score = 45.0
    if min_b <= base_bars <= max_b:
        score += 8
    if compression <= 0.5:
        score += 10
    elif compression <= cfg.compression_ratio_max:
        score += 6
    score += min(8, tags * 3)
    if swept:
        score += 6
    if broke:
        bq = abs(lastbar.c - lastbar.o) / a if a > 0 else 0
        score += min(8, bq * 4)
    score += min(4, (fvg_size / a) * 6 if a > 0 else 0)
    # volume: displacement conviction
    if pre_vol > 0:
        if disp_vol_ratio >= cfg.disp_vol_strong:
            score += 6
        elif disp_vol_ratio >= 1.0:
            score += 3
        elif disp_vol_ratio < 0.8:
            score -= 8
        # base accumulation (dry-up)
        if base_vol_ratio < cfg.vol_dryup_max:
            score += 6
        elif base_vol_ratio < 1.0:
            score += 2
    # volume: breakout conviction
    if broke and base_vol > 0:
        if break_vol_ratio >= cfg.break_vol_strong:
            score += 8
        elif break_vol_ratio >= cfg.break_vol_ok:
            score += 4
        elif break_vol_ratio < 1.0:
            score -= 6
    # demand shelf
    if shelf_tests >= 3:
        score += 5
    elif shelf_tests >= 2:
        score += 3
    score = max(40.0, min(95.0, score))

    # ---- entry / stop / targets (ICT 1:2, plus measured-move extension) ----
    # Stop under the structure that actually defends the breakout: when price
    # bases ABOVE the gap (the loaded setup), the consolidation low/demand shelf
    # is the real invalidation — stopping all the way at the FVG would be a huge,
    # untradeable risk and an unreachable 2R. Only fall back to the FVG edge when
    # price based INSIDE the gap (then the gap itself is the support).
    if direction == "bullish":
        entry = lastbar.c if broke else base_high
        struct = base_low if base_low > fvg_top else fvg_bottom
        stop = struct - cfg.stop_buffer * a
        risk = max(entry - stop, 0.01 * entry)
        target_1 = entry + 2 * risk
        measured = base_high + (base_high - base_low)
        target_2 = max(entry + 3 * risk, measured)
    else:
        entry = lastbar.c if broke else base_low
        struct = base_high if base_high < fvg_bottom else fvg_top
        stop = struct + cfg.stop_buffer * a
        risk = max(stop - entry, 0.01 * entry)
        target_1 = entry - 2 * risk
        measured = base_low - (base_high - base_low)
        target_2 = min(entry - 3 * risk, measured)

    unit = "day" if cfg.timeframe == "daily" else "week"
    rationale = [
        f"{direction.title()} {cfg.timeframe} displacement (body {body / a:.1f}×ATR, "
        f"vol {disp_vol_ratio:.1f}× avg) broke swing pivot",
        f"FVG ${fvg_bottom:.2f}–${fvg_top:.2f} left behind",
        f"Basing {base_bars} {unit} bars at the zone "
        f"(compression {compression:.2f}×, {tags} FVG retest{'s' if tags != 1 else ''})",
    ]
    if pre_vol > 0 and base_vol_ratio < cfg.vol_dryup_max:
        rationale.append(f"Volume dried up in the base ({base_vol_ratio:.2f}× — accumulation)")
    if shelf_tests >= 2:
        floor = base_low if direction == "bullish" else base_high
        rationale.append(f"Demand shelf at ${floor:.2f} defended {shelf_tests}× ")
    if swept:
        rationale.append("Liquidity swept into the FVG before the move")
    if broke:
        rationale.append(f"BROKE OUT on {break_vol_ratio:.1f}× base volume — trigger fired")
        # The backtest's clearest edge: vol-confirmed breaks (+0.29R expectancy,
        # 43% win) vs unconfirmed (−0.40R, 20%). Flag the high-conviction ones.
        if disp_vol_ratio >= cfg.disp_vol_strong and break_vol_ratio >= cfg.break_vol_ok:
            rationale.append("✓ VOLUME-CONFIRMED (displacement + breakout both on heavy volume)")
    else:
        rationale.append("Coiling — watch for the breakout trigger")

    return DisplacementEvent(
        direction=direction, timeframe=cfg.timeframe, state=state,
        disp_idx=d, fvg_top=fvg_top, fvg_bottom=fvg_bottom,
        base_bars=base_bars, base_high=base_high, base_low=base_low,
        fvg_tags=tags, swept_before_break=swept, compression_ratio=compression,
        disp_vol_ratio=disp_vol_ratio, base_vol_ratio=base_vol_ratio,
        break_vol_ratio=break_vol_ratio, shelf_tests=shelf_tests,
        score=score, entry=entry, stop=stop,
        target_1=target_1, target_2=target_2, rationale=rationale,
    )


def detect(bars: list[Bar], cfg: DispConfig) -> Optional[DisplacementEvent]:
    """Find the most recent intact displacement on this bar series, if any."""
    n = len(bars)
    min_needed = cfg.atr_len + cfg.swing_lookback + 5
    if n < min_needed:
        return None
    atr = _atr_series(bars, cfg.atr_len)
    last = n - 1
    _, max_b = cfg.base_bars
    d_lo = max(cfg.swing_lookback, last - max_b - 1)
    d_hi = last - 1   # need d+1 ≤ last for the FVG
    for d in range(d_hi, d_lo - 1, -1):
        a = atr[d]
        if not a or a <= 0:
            continue
        ev = _evaluate(bars, d, a, cfg, last)
        if ev:
            return ev   # most-recent qualifying displacement wins
    return None


def detect_displacement_events(daily_bars: list[Bar]) -> list[DisplacementEvent]:
    """Run daily and (resampled) weekly detection. Returns 0-2 events."""
    events: list[DisplacementEvent] = []
    if not daily_bars:
        return events
    d = detect(daily_bars, DAILY_CFG)   # detect() enforces its own min-bar floor
    if d:
        events.append(d)
    weekly = resample_weekly(daily_bars)
    if len(weekly) >= 35:
        w = detect(weekly, WEEKLY_CFG)
        if w:
            events.append(w)
    return events


# =====================================================================
# INTRADAY DISPLACEMENT — return-to-50% model (0-1 DTE)
# =====================================================================
# Different from the swing breakout model above. The intraday play (per Shan's
# reference tool and ICT canon):
#   1. A big-bodied displacement candle prints on 15m or 1H
#   2. The candle range IS the zone; the midpoint is the 50% (equilibrium /
#      consequent encroachment)
#   3. Three states:
#       - detected:    fresh displacement, price hasn't returned to 50%
#       - approaching: spot within ~0.3% of the 50%  -> NOTIFICATION
#       - triggered:   spot tags 50% in displacement direction -> FIRE ALERT
#   4. Stop just beyond the opposite end of the zone, target 1:2
# Quality gates: body multiple, displacement-candle volume, breaks recent pivot.
# RTH-only by design (caller enforces — collector is RTH-gated already).
# 15m primary entry; 1H as bias confluence ("only take 15m setups whose direction
# agrees with the most-recent 1H displacement bias").


@dataclass
class IntradayDispConfig:
    timeframe: str                       # '15m' | '1h'
    avg_body_bars: int = 20              # bars of avg body to compare against
    body_mult_min: float = 2.5           # qualifying body multiple (3.4× = IWM example)
    vol_lookback: int = 20
    disp_vol_min: float = 1.3            # displacement vol >= this × baseline (institutional)
    swing_lookback: int = 10             # bars back for the pivot the displacement breaks
    approach_pct: float = 0.30           # spot within this % of 50% -> 'approaching'
    trigger_buffer_pct: float = 0.05     # how far past 50% counts as 'triggered'
    stop_buffer_atr: float = 0.25        # stop placed this × ATR beyond zone
    max_age_bars: int = 30               # ignore displacement candles older than this many bars
    atr_len: int = 14


CFG_15M = IntradayDispConfig(timeframe="15m", max_age_bars=30, body_mult_min=2.5)
CFG_1H = IntradayDispConfig(timeframe="1h", avg_body_bars=15, max_age_bars=15,
                             body_mult_min=2.2, swing_lookback=8)


@dataclass
class IntradayDispEvent:
    direction: str
    timeframe: str
    state: str                          # 'detected' | 'approaching' | 'triggered'
    disp_idx: int
    disp_time_unix: float               # the displacement candle's bar timestamp
    zone_top: float
    zone_bottom: float
    fifty_pct: float                    # the entry magnet
    body_mult: float                    # disp body / avg body
    body_size: float
    disp_vol_ratio: float
    spot: float                         # current spot (last bar close)
    distance_to_fifty_pct: float        # current % away from 50% (signed: + = need to move favor)
    age_bars: int                       # bars since the displacement printed
    score: float
    entry: float
    stop: float
    target_1: float
    target_2: float
    rationale: list = field(default_factory=list)


def _avg_body(bars: list[Bar]) -> float:
    if not bars:
        return 0.0
    return sum(abs(b.c - b.o) for b in bars) / len(bars)


def _detect_intraday_disp(bars: list[Bar], cfg: IntradayDispConfig,
                          bias_direction: Optional[str] = None
                          ) -> Optional[IntradayDispEvent]:
    """Find the most recent qualifying intraday displacement & report its state.

    `bias_direction` (optional): if set, only return events whose direction
    matches it (used to filter 15m setups by 1H bias).
    """
    n = len(bars)
    min_needed = cfg.atr_len + cfg.swing_lookback + cfg.avg_body_bars + 2
    if n < min_needed:
        return None
    atr = _atr_series(bars, cfg.atr_len)
    last = n - 1
    spot = bars[last].c
    if spot <= 0:
        return None

    # Search recent bars (most recent first) for a qualifying displacement.
    d_lo = max(cfg.swing_lookback + cfg.avg_body_bars, last - cfg.max_age_bars)
    for d in range(last, d_lo - 1, -1):
        cand = bars[d]
        a = atr[d]
        if not a or a <= 0:
            continue
        body = abs(cand.c - cand.o)
        if body <= 0:
            continue

        # Body multiple vs N preceding bars' avg body
        pre_body = bars[max(0, d - cfg.avg_body_bars):d]
        avg_b = _avg_body(pre_body)
        if avg_b <= 0:
            continue
        mult = body / avg_b
        if mult < cfg.body_mult_min:
            continue

        direction = "bullish" if cand.c > cand.o else "bearish"
        if bias_direction and direction != bias_direction:
            continue

        # Must break a recent swing pivot (close beyond N-bar extreme)
        piv_window = bars[max(0, d - cfg.swing_lookback):d]
        if not piv_window:
            continue
        piv_hi = max(b.h for b in piv_window)
        piv_lo = min(b.l for b in piv_window)
        if direction == "bullish" and cand.c <= piv_hi:
            continue
        if direction == "bearish" and cand.c >= piv_lo:
            continue

        # Volume gate — institutional moves print on volume
        pre_vol_window = bars[max(0, d - cfg.vol_lookback):d]
        pre_vol = (sum(b.v for b in pre_vol_window) / len(pre_vol_window)
                   if pre_vol_window else 0.0)
        disp_vol_ratio = (cand.v / pre_vol) if pre_vol > 0 else 1.0
        if pre_vol > 0 and disp_vol_ratio < cfg.disp_vol_min:
            continue

        # Zone, 50%, distances
        zone_top = max(cand.h, cand.c, cand.o)
        zone_bottom = min(cand.l, cand.c, cand.o)
        # Use the full candle range — the wicks define the liquidity zone
        zone_top = cand.h
        zone_bottom = cand.l
        fifty = (zone_top + zone_bottom) / 2.0

        # If price has come back AND already crossed deeply past the 50% in the
        # opposing direction, the setup is invalidated (a return-to-50% would
        # now require a counter-move; this is no longer the same displacement).
        if direction == "bullish" and spot < zone_bottom:
            continue
        if direction == "bearish" and spot > zone_top:
            continue

        # State machine
        dist_to_fifty_pct = (spot - fifty) / fifty * 100  # signed (relative to 50%)
        # Convert to "distance the price still needs to move toward 50% in favor"
        if direction == "bullish":
            # We want price to PULL BACK DOWN to fifty (entry on retrace).
            # If spot > fifty: pullback needed. If spot <= fifty: triggered/below.
            triggered = spot <= fifty * (1 + cfg.trigger_buffer_pct / 100)
            approaching = (not triggered) and abs(spot - fifty) / fifty * 100 <= cfg.approach_pct
        else:
            triggered = spot >= fifty * (1 - cfg.trigger_buffer_pct / 100)
            approaching = (not triggered) and abs(spot - fifty) / fifty * 100 <= cfg.approach_pct

        if triggered:
            state = "triggered"
        elif approaching:
            state = "approaching"
        else:
            state = "detected"

        # Entry / stop / targets (ICT 1:2). Entry = 50%. Stop = beyond the zone.
        entry = fifty
        if direction == "bullish":
            stop = zone_bottom - cfg.stop_buffer_atr * a
            risk = max(entry - stop, 0.001 * entry)
            target_1 = entry + 2 * risk
            target_2 = entry + 3 * risk
        else:
            stop = zone_top + cfg.stop_buffer_atr * a
            risk = max(stop - entry, 0.001 * entry)
            target_1 = entry - 2 * risk
            target_2 = entry - 3 * risk

        # Score — 50 baseline, boosts for quality
        score = 50.0
        score += min(15, (mult - cfg.body_mult_min) * 8)      # body strength
        if pre_vol > 0:
            score += min(10, (disp_vol_ratio - 1.0) * 12)
        score += min(8, body / a * 4)                          # body/ATR
        if bias_direction == direction:                        # HTF bias alignment
            score += 8
        score = max(40.0, min(95.0, score))

        rationale = [
            f"{direction.title()} {cfg.timeframe} displacement: body "
            f"{mult:.1f}x avg body ({body:.2f}), vol {disp_vol_ratio:.1f}x avg",
            f"Zone ${zone_bottom:.2f} - ${zone_top:.2f}",
            f"50% level: ${fifty:.2f}",
            f"Broke {'swing high' if direction=='bullish' else 'swing low'}",
        ]
        if bias_direction == direction:
            rationale.append("Aligned with 1H bias")
        if state == "approaching":
            rationale.append(f"APPROACHING 50% (spot within {cfg.approach_pct:.1f}%)")
        elif state == "triggered":
            rationale.append(f"TRIGGERED — entry at 50%, stop beyond zone, T1=1:2")

        return IntradayDispEvent(
            direction=direction, timeframe=cfg.timeframe, state=state,
            disp_idx=d, disp_time_unix=cand.t.timestamp(),
            zone_top=zone_top, zone_bottom=zone_bottom, fifty_pct=fifty,
            body_mult=mult, body_size=body, disp_vol_ratio=disp_vol_ratio,
            spot=spot, distance_to_fifty_pct=dist_to_fifty_pct,
            age_bars=last - d, score=score,
            entry=entry, stop=stop, target_1=target_1, target_2=target_2,
            rationale=rationale,
        )
    return None


def resample_to_15m(m5_bars: list[Bar]) -> list[Bar]:
    """Resample 5m bars to 15m. Buckets by floor(ts / 900)."""
    if not m5_bars:
        return []
    buckets: dict = {}
    order: list = []
    for b in m5_bars:
        key = int(b.t.timestamp()) // (15 * 60)
        if key not in buckets:
            buckets[key] = [b]
            order.append(key)
        else:
            buckets[key].append(b)
    out: list[Bar] = []
    for key in order:
        grp = buckets[key]
        out.append(Bar(
            t=grp[0].t, o=grp[0].o,
            h=max(x.h for x in grp), l=min(x.l for x in grp),
            c=grp[-1].c, v=sum(x.v for x in grp),
        ))
    return out


def detect_intraday_displacement(
    bars_15m: list[Bar],
    bars_1h: Optional[list[Bar]] = None,
) -> list[IntradayDispEvent]:
    """Detect intraday displacement on 15m (primary) and 1H (bias).

    Returns up to 2 events: the 15m setup (filtered by 1H bias if 1H found one),
    and the 1H bias itself (for display).
    """
    out: list[IntradayDispEvent] = []
    bias_dir = None
    if bars_1h:
        ev_1h = _detect_intraday_disp(bars_1h, CFG_1H)
        if ev_1h:
            bias_dir = ev_1h.direction
            out.append(ev_1h)
    if bars_15m:
        ev_15 = _detect_intraday_disp(bars_15m, CFG_15M, bias_direction=bias_dir)
        if ev_15:
            out.insert(0, ev_15)   # 15m first (it's the actionable signal)
    return out
