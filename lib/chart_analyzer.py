"""Rule-based chart analysis for ShanSeeker.

Pulls intraday + daily bars from InsightSentry, computes technical features,
and produces a structured 'chart read' that can be combined with GEX analysis.

Outputs (ChartRead):
- trend (bullish/bearish/sideways) from EMA alignment
- momentum (rising/falling) from RSI + MACD histogram
- volume context (above/below avg, spike?)
- volatility (squeeze/expansion/normal)
- VWAP position
- Key levels: PDH, PDL, PMH, PML, recent swing high/low
- Candle structure read (last 3 candles)
- Synthesized one-line read
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

import pytz

from .insightsentry import InsightSentryClient, Bar
from .config import is_symbol

ET = pytz.timezone("America/New_York")


# ---------- indicators ----------

def _ema(values: list[float], length: int) -> list[float]:
    if not values:
        return []
    k = 2 / (length + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def _rsi(closes: list[float], length: int = 14) -> Optional[float]:
    if len(closes) < length + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    # Wilder's smoothing
    avg_gain = sum(gains[:length]) / length
    avg_loss = sum(losses[:length]) / length
    for i in range(length, len(gains)):
        avg_gain = (avg_gain * (length - 1) + gains[i]) / length
        avg_loss = (avg_loss * (length - 1) + losses[i]) / length
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def _macd(closes: list[float], fast: int = 12, slow: int = 26, signal: int = 9):
    if len(closes) < slow + signal:
        return None, None, None
    ema_fast = _ema(closes, fast)
    ema_slow = _ema(closes, slow)
    macd_line = [f - s for f, s in zip(ema_fast, ema_slow)]
    sig_line = _ema(macd_line, signal)
    hist = [m - s for m, s in zip(macd_line, sig_line)]
    return macd_line[-1], sig_line[-1], hist[-1]


def _atr(bars: list[Bar], length: int = 14) -> Optional[float]:
    if len(bars) < length + 1:
        return None
    trs = []
    for i in range(1, len(bars)):
        b = bars[i]
        prev_c = bars[i - 1].c
        tr = max(b.h - b.l, abs(b.h - prev_c), abs(b.l - prev_c))
        trs.append(tr)
    # Simple average of last `length`
    return sum(trs[-length:]) / length


def _vwap(bars: list[Bar]) -> Optional[float]:
    """Session VWAP from session bars (assumes bars are today's regular hours)."""
    num = 0.0
    den = 0.0
    for b in bars:
        if b.v <= 0:
            continue
        typical = (b.h + b.l + b.c) / 3
        num += typical * b.v
        den += b.v
    return num / den if den else None


def _session_bars_today(bars: list[Bar]) -> list[Bar]:
    """Filter to today's bars between 9:30 and 16:00 ET (or in-progress today)."""
    today = datetime.now(ET).date()
    out = []
    for b in bars:
        if b.t.date() != today:
            continue
        # regular session 9:30 - 16:00
        if (b.t.hour, b.t.minute) >= (9, 30) and (b.t.hour, b.t.minute) < (16, 0):
            out.append(b)
    return out


def _premarket_bars_today(bars: list[Bar]) -> list[Bar]:
    today = datetime.now(ET).date()
    out = []
    for b in bars:
        if b.t.date() != today:
            continue
        if (b.t.hour, b.t.minute) < (9, 30):
            out.append(b)
    return out


# ---------- dataclasses ----------

@dataclass
class ChartRead:
    ticker: str
    symbol: str
    spot: float

    # Trend
    trend: str                    # 'bullish' | 'bearish' | 'sideways'
    trend_strength: str           # 'weak' | 'moderate' | 'strong'
    ema_stack: str                # e.g., '9>21>50' or '50>21>9' etc.
    ema9: Optional[float] = None
    ema21: Optional[float] = None
    ema50: Optional[float] = None
    ema100: Optional[float] = None
    ema200: Optional[float] = None
    # Proximity to long-term EMAs (% distance from spot; positive = spot above EMA)
    ema100_distance_pct: Optional[float] = None
    ema200_distance_pct: Optional[float] = None
    near_ema100: bool = False     # within NEAR_EMA_PCT of EMA100
    near_ema200: bool = False
    ema_proximity_note: str = ""  # human-readable proximity flag

    # Momentum
    rsi14: Optional[float] = None
    rsi_state: str = ""           # 'overbought' | 'oversold' | 'neutral'
    macd_hist: Optional[float] = None
    macd_state: str = ""          # 'rising' | 'falling' | 'flat'

    # Volume
    volume_today: Optional[float] = None
    avg_volume_20d: Optional[float] = None
    volume_ratio: Optional[float] = None
    volume_state: str = ""        # 'heavy' | 'normal' | 'light'

    # Volatility
    atr_pct: Optional[float] = None
    volatility_state: str = ""    # 'expansion' | 'compression' | 'normal'

    # VWAP
    vwap: Optional[float] = None
    vwap_position: str = ""       # 'above' | 'below' | 'at'
    vwap_distance_pct: Optional[float] = None

    # Key levels
    pdh: Optional[float] = None   # prior day high
    pdl: Optional[float] = None   # prior day low
    pmh: Optional[float] = None   # premarket high
    pml: Optional[float] = None   # premarket low
    today_high: Optional[float] = None
    today_low: Optional[float] = None
    # Minutes since today's high/low was made — for failed-breakout detection.
    # Small numbers mean "we just printed the extreme and could be reversing."
    minutes_since_today_high: Optional[int] = None
    minutes_since_today_low: Optional[int] = None

    # Candle structure (last 3 5-min candles)
    last_candle_state: str = ""   # 'bullish_engulfing' | 'rejection_top' | etc.
    last_bar_high: Optional[float] = None   # B5: last CLOSED RTH 5m bar
    last_bar_low: Optional[float] = None
    last_bar_close: Optional[float] = None
    # ADR (2026-12-01, Shan): 14-day average daily range; lines at today's open +/- ADR/2.
    adr: Optional[float] = None
    adr_upper: Optional[float] = None
    adr_lower: Optional[float] = None
    adr_state: str = ""            # 'above' | 'below' | '' (clean-close break still holding)
    adr_note: str = ""

    # Combined read
    read_lines: list[str] = field(default_factory=list)
    summary: str = ""


# ---------- main analyzer ----------

# Simple in-memory cache: ticker -> (timestamp, ChartRead)
_CACHE: dict[str, tuple[float, ChartRead]] = {}
_LAST_BARS: dict[str, tuple] = {}   # ticker -> (ts, m5 extended bars, daily bars)
CACHE_TTL_SECONDS = 300  # 5 min


def analyze_chart(ticker: str, force_refresh: bool = False) -> Optional[ChartRead]:
    """Pull bars and build a chart read for one ticker. Cached 5 min."""
    ticker = ticker.upper()
    now = time.time()
    if not force_refresh:
        cached = _CACHE.get(ticker)
        if cached and now - cached[0] < CACHE_TTL_SECONDS:
            return cached[1]

    sym = is_symbol(ticker)
    try:
        c = InsightSentryClient()
        # 5-min intraday + extended for premarket
        m5_bars = c.series(sym, bar_type="minute", bar_interval=5, extended=True)
        # Daily for trend + PDH/PDL
        daily_bars = c.series(sym, bar_type="day", bar_interval=1, extended=False)
    except Exception:
        return None

    if not m5_bars or not daily_bars:
        return None
    # 2026-12-02: keep the raw bars for lib/game_plan.py (15m/1H patterns) - no extra API calls
    _LAST_BARS[ticker] = (now, m5_bars, daily_bars)

    spot = m5_bars[-1].c if m5_bars else daily_bars[-1].c

    # Trend (from daily EMAs)
    daily_closes = [b.c for b in daily_bars]
    ema9 = _ema(daily_closes, 9)[-1] if len(daily_closes) >= 9 else None
    ema21 = _ema(daily_closes, 21)[-1] if len(daily_closes) >= 21 else None
    ema50 = _ema(daily_closes, 50)[-1] if len(daily_closes) >= 50 else None
    ema100 = _ema(daily_closes, 100)[-1] if len(daily_closes) >= 100 else None
    ema200 = _ema(daily_closes, 200)[-1] if len(daily_closes) >= 200 else None

    # EMA proximity — "approaching" = within 1% of the EMA from either side
    NEAR_EMA_PCT = 1.0
    ema100_dist_pct = ((spot - ema100) / ema100 * 100) if ema100 else None
    ema200_dist_pct = ((spot - ema200) / ema200 * 100) if ema200 else None
    near_ema100 = ema100_dist_pct is not None and abs(ema100_dist_pct) <= NEAR_EMA_PCT
    near_ema200 = ema200_dist_pct is not None and abs(ema200_dist_pct) <= NEAR_EMA_PCT
    ema_prox_parts = []
    if near_ema200:
        side = "from above" if (ema200_dist_pct or 0) > 0 else "from below"
        ema_prox_parts.append(f"PRICE AT 200EMA ${ema200:.2f} ({ema200_dist_pct:+.2f}%) {side} — key magnet/rejection zone")
    if near_ema100:
        side = "from above" if (ema100_dist_pct or 0) > 0 else "from below"
        ema_prox_parts.append(f"Price near 100EMA ${ema100:.2f} ({ema100_dist_pct:+.2f}%) {side}")
    ema_proximity_note = " · ".join(ema_prox_parts)

    ema_stack = ""
    trend = "sideways"
    trend_strength = "weak"
    above_200 = None  # is spot above or below the 200 EMA?
    if ema9 and ema21 and ema50:
        # Short-term EMA stack
        if ema9 > ema21 > ema50:
            short_stack = "9>21>50"
            short_trend = "bullish"
        elif ema9 < ema21 < ema50:
            short_stack = "9<21<50"
            short_trend = "bearish"
        else:
            short_stack = "mixed"
            short_trend = "sideways"
        # Incorporate 200 EMA as long-term filter
        if ema200:
            above_200 = spot > ema200
            full_stack = short_stack + (" >200" if above_200 else " <200")
            ema_stack = full_stack
            # Trend = short trend agreed-with by 200 EMA position
            if short_trend == "bullish" and above_200:
                trend = "bullish"
            elif short_trend == "bearish" and not above_200:
                trend = "bearish"
            elif short_trend == "bullish" and not above_200:
                # short-term bullish but below 200 = counter-trend rally
                trend = "sideways"
                ema_stack += " (counter-trend)"
            elif short_trend == "bearish" and above_200:
                trend = "sideways"
                ema_stack += " (counter-trend)"
            else:
                trend = "sideways"
        else:
            ema_stack = short_stack
            trend = short_trend
        # Strength = price distance from EMA21 in ATR units
        atr_d = _atr(daily_bars, 14)
        if atr_d and atr_d > 0:
            dist_atrs = abs(spot - ema21) / atr_d
            if dist_atrs > 2:
                trend_strength = "strong"
            elif dist_atrs > 1:
                trend_strength = "moderate"
            else:
                trend_strength = "weak"

    # Momentum (daily RSI + MACD)
    rsi14 = _rsi(daily_closes, 14)
    rsi_state = "neutral"
    if rsi14 is not None:
        if rsi14 >= 70:
            rsi_state = "overbought"
        elif rsi14 <= 30:
            rsi_state = "oversold"

    macd_line, macd_sig, macd_hist = _macd(daily_closes)
    macd_state = ""
    if macd_hist is not None:
        macd_state = "rising" if macd_hist > 0 else "falling" if macd_hist < 0 else "flat"

    # Volume (daily)
    if len(daily_bars) >= 21:
        avg_vol_20 = sum(b.v for b in daily_bars[-21:-1]) / 20
        vol_today = daily_bars[-1].v
        vol_ratio = vol_today / avg_vol_20 if avg_vol_20 else None
        vol_state = ("heavy" if vol_ratio and vol_ratio >= 1.5
                     else "light" if vol_ratio and vol_ratio < 0.7
                     else "normal")
    else:
        avg_vol_20 = vol_today = vol_ratio = None
        vol_state = ""

    # Volatility — ATR % of price
    atr_d = _atr(daily_bars, 14)
    atr_pct = (atr_d / spot * 100) if atr_d and spot else None
    # Bollinger-style compression detection — use stddev of last 20 closes
    vol_state_label = "normal"
    if len(daily_closes) >= 20:
        last20 = daily_closes[-20:]
        mean = sum(last20) / 20
        var = sum((c - mean) ** 2 for c in last20) / 20
        std = math.sqrt(var)
        bb_width_pct = (std * 2 / mean * 100) if mean else 0
        # Compare to typical 5% as a rough heuristic
        if bb_width_pct < 1.5:
            vol_state_label = "compression"
        elif bb_width_pct > 5:
            vol_state_label = "expansion"

    # VWAP (today's session)
    session_today = _session_bars_today(m5_bars)
    if not session_today:
        # Outside market hours — use latest session day
        latest_date = max((b.t.date() for b in m5_bars), default=None)
        if latest_date:
            session_today = [b for b in m5_bars if b.t.date() == latest_date
                             and (b.t.hour, b.t.minute) >= (9, 30)
                             and (b.t.hour, b.t.minute) < (16, 0)]
    vwap = _vwap(session_today) if session_today else None
    vwap_pos = ""
    vwap_dist = None
    if vwap and spot:
        vwap_pos = "above" if spot > vwap else "below" if spot < vwap else "at"
        vwap_dist = (spot - vwap) / vwap * 100

    # Today high/low
    today_high = max((b.h for b in session_today), default=None)
    today_low = min((b.l for b in session_today), default=None)
    # When was the extreme made? Used for failed-break detection.
    minutes_since_today_high: Optional[int] = None
    minutes_since_today_low: Optional[int] = None
    if session_today and today_high is not None:
        last_t = session_today[-1].t
        peak_t = max((b.t for b in session_today if b.h == today_high), default=None)
        if peak_t:
            minutes_since_today_high = int((last_t - peak_t).total_seconds() // 60)
    if session_today and today_low is not None:
        last_t = session_today[-1].t
        trough_t = max((b.t for b in session_today if b.l == today_low), default=None)
        if trough_t:
            minutes_since_today_low = int((last_t - trough_t).total_seconds() // 60)

    # PDH / PDL (prior daily bar)
    pdh = pdl = None
    # 2026-12-02: the last daily bar dated BEFORE today. daily_bars[-2] was only right once
    # today's bar existed; before the open it pointed at the day before yesterday.
    _today = m5_bars[-1].t.date()
    _prior = [b for b in daily_bars if b.t.date() < _today]
    if _prior:
        pdh = _prior[-1].h
        pdl = _prior[-1].l

    # Premarket high/low
    pre = _premarket_bars_today(m5_bars)
    pmh = max((b.h for b in pre), default=None)
    pml = min((b.l for b in pre), default=None)

    # Last candle structure — examine last 3 5-min bars
    last_candle_state = ""
    # B5 (2026-12-01): classify only CLOSED regular-hours bars. The old code
    # read m5_bars[-1], the bar still forming (or a premarket bar).
    from datetime import timedelta as _td
    _now = datetime.now(ET)
    _closed = [b for b in m5_bars
               if b.t.date() == _now.date()
               and (9, 30) <= (b.t.hour, b.t.minute) < (16, 0)
               and b.t + _td(minutes=5) <= _now]
    if len(_closed) >= 2:
        last = _closed[-1]
        prev = _closed[-2]
        rng = last.h - last.l
        # a "rejection" needs a real bar: at least 0.05% of price
        if rng > 0 and rng >= last.c * 0.0005:
            body = abs(last.c - last.o) / rng
            upper_wick = (last.h - max(last.c, last.o)) / rng
            lower_wick = (min(last.c, last.o) - last.l) / rng
            if body > 0.6 and last.c > last.o and last.c > prev.h:
                last_candle_state = "bullish_breakout"
            elif body > 0.6 and last.c < last.o and last.c < prev.l:
                last_candle_state = "bearish_breakdown"
            elif upper_wick > 0.5 and last.c < last.o:
                last_candle_state = "rejection_top"
            elif lower_wick > 0.5 and last.c > last.o:
                last_candle_state = "rejection_bottom"
            elif body < 0.3:
                last_candle_state = "indecision"

    # ADR (2026-12-01, Shan): "need a clean close above upper ADR for calls,
    # below lower ADR for puts". ADR = mean high-low of the last 14 COMPLETED
    # days; lines = today's RTH open +/- ADR/2. adr_state is 'above' / 'below'
    # once a closed RTH 5m bar closed beyond the line with a body >= 60% of
    # its range, and the latest closed bar is still beyond it.
    adr = adr_upper = adr_lower = None
    adr_state, adr_note = "", ""
    try:
        done = [b for b in daily_bars if b.t.date() < datetime.now(ET).date()]
        if len(done) >= 14:
            adr = sum(b.h - b.l for b in done[-14:]) / 14
        rth_today = [b for b in m5_bars if b.t.date() == datetime.now(ET).date()
                     and (9, 30) <= (b.t.hour, b.t.minute) < (16, 0)]
        if adr and rth_today:
            day_open = rth_today[0].o
            adr_upper, adr_lower = day_open + adr / 2, day_open - adr / 2
            def _clean(b, up):
                rng = b.h - b.l
                if rng <= 0 or abs(b.c - b.o) / rng < 0.60:
                    return False
                return (b.c > adr_upper and b.c > b.o) if up else (b.c < adr_lower and b.c < b.o)
            if _closed:
                last_c = _closed[-1].c
                if last_c > adr_upper and any(_clean(b, True) for b in _closed):
                    adr_state = "above"
                elif last_c < adr_lower and any(_clean(b, False) for b in _closed):
                    adr_state = "below"
            adr_note = (f"ADR {adr:.2f} | upper {adr_upper:.2f} / lower {adr_lower:.2f}"
                        + (f" | clean close {adr_state}" if adr_state else " | inside ADR"))
    except Exception:
        pass

    # Build read lines
    lines = []
    if ema_stack and trend != "sideways":
        lines.append(f"Daily trend {trend} ({trend_strength}) — EMA stack {ema_stack}")
    elif trend == "sideways":
        lines.append(f"Daily trend SIDEWAYS — EMA stack {ema_stack or 'mixed'}")
    if ema200:
        rel = "ABOVE" if above_200 else "BELOW"
        pct = (spot - ema200) / ema200 * 100
        lines.append(f"Price {rel} 200 EMA (${ema200:.2f}, {pct:+.2f}%) — long-term {'bullish' if above_200 else 'bearish'} structure")
    if ema_proximity_note:
        lines.append("⚠ " + ema_proximity_note)

    if rsi14 is not None:
        lines.append(f"RSI {rsi14:.0f} ({rsi_state})")

    if macd_hist is not None:
        lines.append(f"MACD histogram {macd_state} ({macd_hist:+.3f})")

    if vol_ratio:
        lines.append(f"Volume {vol_ratio:.2f}× 20-day avg ({vol_state})")

    if vwap and vwap_dist is not None:
        lines.append(f"Price {vwap_pos} VWAP by {abs(vwap_dist):.2f}% (${vwap:.2f})")

    if vol_state_label != "normal":
        lines.append(f"Volatility {vol_state_label.upper()} (ATR {atr_pct:.2f}%)" if atr_pct else f"Volatility {vol_state_label}")

    if last_candle_state:
        lines.append(f"Last 5m candle: {last_candle_state.replace('_', ' ')}")

    # Key level summary
    level_bits = []
    if today_high and today_low:
        level_bits.append(f"Today range ${today_low:.2f}–${today_high:.2f}")
    if pdh and pdl:
        level_bits.append(f"PDH ${pdh:.2f} · PDL ${pdl:.2f}")
    if pmh and pml:
        level_bits.append(f"PMH ${pmh:.2f} · PML ${pml:.2f}")
    if level_bits:
        lines.append(" · ".join(level_bits))

    # One-line summary synthesis
    summary_parts = []
    if trend == "bullish":
        summary_parts.append(f"Bullish daily trend ({trend_strength})")
    elif trend == "bearish":
        summary_parts.append(f"Bearish daily trend ({trend_strength})")
    else:
        summary_parts.append("Sideways daily structure")
    if vwap_pos:
        summary_parts.append(f"{vwap_pos} VWAP")
    if rsi_state != "neutral":
        summary_parts.append(rsi_state)
    if vol_state == "heavy":
        summary_parts.append("heavy volume")
    summary = ". ".join(summary_parts) + "."

    read = ChartRead(
        ticker=ticker,
        symbol=sym,
        spot=spot,
        trend=trend,
        trend_strength=trend_strength,
        ema_stack=ema_stack,
        ema9=ema9, ema21=ema21, ema50=ema50, ema100=ema100, ema200=ema200,
        ema100_distance_pct=ema100_dist_pct,
        ema200_distance_pct=ema200_dist_pct,
        near_ema100=near_ema100,
        near_ema200=near_ema200,
        ema_proximity_note=ema_proximity_note,
        rsi14=rsi14, rsi_state=rsi_state,
        macd_hist=macd_hist, macd_state=macd_state,
        volume_today=vol_today, avg_volume_20d=avg_vol_20, volume_ratio=vol_ratio,
        volume_state=vol_state,
        atr_pct=atr_pct, volatility_state=vol_state_label,
        vwap=vwap, vwap_position=vwap_pos, vwap_distance_pct=vwap_dist,
        pdh=pdh, pdl=pdl, pmh=pmh, pml=pml,
        today_high=today_high, today_low=today_low,
        minutes_since_today_high=minutes_since_today_high,
        minutes_since_today_low=minutes_since_today_low,
        last_candle_state=last_candle_state,
        last_bar_high=(_closed[-1].h if len(_closed) >= 1 else None),
        last_bar_low=(_closed[-1].l if len(_closed) >= 1 else None),
        last_bar_close=(_closed[-1].c if len(_closed) >= 1 else None),
        adr=adr, adr_upper=adr_upper, adr_lower=adr_lower,
        adr_state=adr_state, adr_note=adr_note,
        read_lines=lines,
        summary=summary,
    )
    _CACHE[ticker] = (now, read)
    return read


def combined_thesis(chart: ChartRead, gex_bias: str, gex_target: Optional[float]) -> dict:
    """Cross-reference chart trend with GEX bias to surface alignment / conflict."""
    aligned = False
    if gex_bias == "bullish" and chart.trend == "bullish":
        aligned = True
    elif gex_bias == "bearish" and chart.trend == "bearish":
        aligned = True

    conflict = False
    if gex_bias == "bullish" and chart.trend == "bearish":
        conflict = True
    elif gex_bias == "bearish" and chart.trend == "bullish":
        conflict = True

    if aligned:
        verdict = "ALIGNED"
        note = f"Chart trend matches GEX bias ({chart.trend})"
    elif conflict:
        verdict = "CONFLICTED"
        note = f"GEX is {gex_bias} but chart trend is {chart.trend}"
    else:
        verdict = "NEUTRAL"
        note = f"GEX {gex_bias}, chart {chart.trend} — no strong signal"

    return {"verdict": verdict, "note": note}
