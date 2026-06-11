"""Daily-bar TA built for the swing scanner.

Separate from `chart_analyzer.py` which is intraday-focused (5m + 1m bars,
VWAP, today's H/L, premarket levels). This module operates on DAILY bars
because 1-4 week swings care about daily and weekly structure, not 5-min noise.

Computed per ticker:
  - bars                 — 250 daily bars (~1 year)
  - sma20 / sma50 / sma200, ema21
  - rsi14 (daily)
  - macd_line / macd_signal / macd_hist (daily)
  - atr14 (daily)
  - hi_52w / lo_52w + pct_from_each
  - avg_vol_20d
  - trend descriptors: 50sma_slope, ma_stack, hh_count, ll_count
  - relative_strength vs SPY (5d, 20d return-difference)
  - in_base (tight consolidation last 15-30d) + base_tightness
  - rsi_divergence (bullish/bearish/none) over last ~25 bars
  - iv_proxy (ATR / spot — used as a cheap "volatility cheapness" gauge)

Caching: an InsightSentry session-scoped cache so the scanner doesn't refetch
SPY's 250-day series 150 times.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from .insightsentry import InsightSentryClient, Bar
from .config import is_symbol


# ---------- low-level indicators (operate on float lists) ----------

def _sma(values: list[float], length: int) -> Optional[float]:
    if len(values) < length:
        return None
    return sum(values[-length:]) / length


def _sma_series(values: list[float], length: int) -> list[Optional[float]]:
    """SMA at each bar (None until enough data)."""
    out: list[Optional[float]] = []
    for i in range(len(values)):
        if i + 1 < length:
            out.append(None)
        else:
            out.append(sum(values[i + 1 - length: i + 1]) / length)
    return out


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
    avg_gain = sum(gains[:length]) / length
    avg_loss = sum(losses[:length]) / length
    for i in range(length, len(gains)):
        avg_gain = (avg_gain * (length - 1) + gains[i]) / length
        avg_loss = (avg_loss * (length - 1) + losses[i]) / length
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def _rsi_series(closes: list[float], length: int = 14) -> list[Optional[float]]:
    """Per-bar RSI — needed for divergence detection."""
    out: list[Optional[float]] = [None] * len(closes)
    if len(closes) < length + 1:
        return out
    gains, losses = [0.0], [0.0]
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    avg_gain = sum(gains[1:length + 1]) / length
    avg_loss = sum(losses[1:length + 1]) / length
    if avg_loss == 0:
        out[length] = 100.0
    else:
        rs = avg_gain / avg_loss
        out[length] = 100 - (100 / (1 + rs))
    for i in range(length + 1, len(closes)):
        avg_gain = (avg_gain * (length - 1) + gains[i]) / length
        avg_loss = (avg_loss * (length - 1) + losses[i]) / length
        if avg_loss == 0:
            out[i] = 100.0
        else:
            rs = avg_gain / avg_loss
            out[i] = 100 - (100 / (1 + rs))
    return out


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
    # Wilder's smoothing
    atr = sum(trs[:length]) / length
    for t in trs[length:]:
        atr = (atr * (length - 1) + t) / length
    return atr


# ---------- dataclass ----------

@dataclass
class DailyChart:
    ticker: str
    bars: list[Bar] = field(default_factory=list)
    # Indicators (latest values)
    close: Optional[float] = None
    sma20: Optional[float] = None
    sma50: Optional[float] = None
    sma200: Optional[float] = None
    ema21: Optional[float] = None
    rsi14: Optional[float] = None
    rsi_series: list[Optional[float]] = field(default_factory=list)
    macd_line: Optional[float] = None
    macd_signal: Optional[float] = None
    macd_hist: Optional[float] = None
    atr14: Optional[float] = None
    # Range context
    hi_52w: Optional[float] = None
    lo_52w: Optional[float] = None
    pct_from_52w_high: Optional[float] = None       # negative = below high
    pct_from_52w_low: Optional[float] = None        # positive = above low
    # Volume context
    avg_vol_20d: Optional[float] = None
    # Trend descriptors
    sma50_slope_pct: Optional[float] = None         # slope of 50sma last 20 bars, % of price
    ma_stack: Optional[str] = None                  # 'bullish' / 'bearish' / 'mixed'
    higher_highs: int = 0                           # count of new 20-day highs in last 20 bars
    lower_lows: int = 0
    # Volatility / IV proxy
    iv_proxy: Optional[float] = None                # ATR/close — proxy for IV cheapness vs price
    iv_proxy_percentile: Optional[float] = None     # ATR/close relative to its own 252-bar history
    # Pattern flags
    in_base: bool = False
    base_tightness: Optional[float] = None          # range_pct over last 20 bars (lower = tighter)
    rsi_divergence: Optional[str] = None            # 'bullish' / 'bearish' / None
    near_52w_high: bool = False                     # within 5% of 52w high
    near_52w_low: bool = False
    error: Optional[str] = None


# ---------- compute ----------

def compute_daily_chart(bars: list[Bar], ticker: str) -> DailyChart:
    """Compute everything in DailyChart from raw bars. No API calls here."""
    dc = DailyChart(ticker=ticker.upper(), bars=bars)
    if len(bars) < 30:
        dc.error = f"insufficient bars ({len(bars)})"
        return dc

    closes = [b.c for b in bars]
    highs = [b.h for b in bars]
    lows = [b.l for b in bars]
    vols = [b.v for b in bars]

    dc.close = closes[-1]
    dc.sma20 = _sma(closes, 20)
    dc.sma50 = _sma(closes, 50)
    dc.sma200 = _sma(closes, 200)
    dc.ema21 = _ema(closes, 21)[-1] if len(closes) >= 21 else None
    dc.rsi14 = _rsi(closes, 14)
    dc.rsi_series = _rsi_series(closes, 14)
    m_line, m_sig, m_hist = _macd(closes)
    dc.macd_line, dc.macd_signal, dc.macd_hist = m_line, m_sig, m_hist
    dc.atr14 = _atr(bars, 14)

    # 52-week range (252 trading days). Fall back to whatever we have.
    window_252 = bars[-252:] if len(bars) >= 252 else bars
    dc.hi_52w = max(b.h for b in window_252)
    dc.lo_52w = min(b.l for b in window_252)
    if dc.close and dc.hi_52w:
        dc.pct_from_52w_high = (dc.close - dc.hi_52w) / dc.hi_52w * 100
        dc.near_52w_high = dc.pct_from_52w_high >= -5
    if dc.close and dc.lo_52w and dc.lo_52w > 0:
        dc.pct_from_52w_low = (dc.close - dc.lo_52w) / dc.lo_52w * 100
        dc.near_52w_low = dc.pct_from_52w_low <= 5

    # Volume avg (20d)
    if len(vols) >= 20:
        dc.avg_vol_20d = sum(vols[-20:]) / 20

    # SMA50 slope over last 20 bars, normalized to % of price.
    sma50_series = _sma_series(closes, 50)
    s_now = sma50_series[-1]
    s_then = sma50_series[-21] if len(sma50_series) >= 21 else None
    if s_now is not None and s_then is not None and s_then > 0:
        dc.sma50_slope_pct = (s_now - s_then) / s_then * 100

    # MA stack — price > 20 > 50 > 200 is full bullish.
    if dc.close and dc.sma20 and dc.sma50 and dc.sma200:
        if dc.close > dc.sma20 > dc.sma50 > dc.sma200:
            dc.ma_stack = "bullish"
        elif dc.close < dc.sma20 < dc.sma50 < dc.sma200:
            dc.ma_stack = "bearish"
        else:
            dc.ma_stack = "mixed"

    # HH/LL counts — over the last 20 bars, count bars that made a new 20-day high or low.
    look = 20
    if len(bars) >= 40:
        for i in range(len(bars) - look, len(bars)):
            prior_high = max(b.h for b in bars[i - look: i])
            prior_low = min(b.l for b in bars[i - look: i])
            if bars[i].h > prior_high:
                dc.higher_highs += 1
            if bars[i].l < prior_low:
                dc.lower_lows += 1

    # ATR/price — a proxy for "is premium cheap?". Lower is cheaper.
    if dc.atr14 and dc.close and dc.close > 0:
        dc.iv_proxy = dc.atr14 / dc.close
        # Percentile of current iv_proxy in its own 252-bar trailing history
        if len(bars) >= 30:
            history = []
            for i in range(15, len(bars)):
                window = bars[max(0, i - 14): i + 1]
                atr_i = _atr(window, min(14, len(window) - 1))
                if atr_i and bars[i].c > 0:
                    history.append(atr_i / bars[i].c)
            if history:
                below = sum(1 for h in history if h < dc.iv_proxy)
                dc.iv_proxy_percentile = below / len(history) * 100

    # Base detection — last 20 bars, range as % of median price.
    if len(bars) >= 20:
        win = bars[-20:]
        win_high = max(b.h for b in win)
        win_low = min(b.l for b in win)
        win_mid = (win_high + win_low) / 2
        if win_mid > 0:
            range_pct = (win_high - win_low) / win_mid * 100
            dc.base_tightness = range_pct
            # Base = tight (<8%) AND not breaking out yet (close not at extreme)
            if range_pct < 8 and dc.close is not None:
                pos = (dc.close - win_low) / (win_high - win_low) if win_high > win_low else 0.5
                # In-base if price is in middle 70% of the range
                if 0.15 <= pos <= 0.85:
                    dc.in_base = True

    # RSI divergence — compare last two swing pivots in price vs RSI.
    dc.rsi_divergence = _detect_rsi_divergence(closes, dc.rsi_series)

    return dc


def _detect_rsi_divergence(closes: list[float],
                            rsi_series: list[Optional[float]],
                            lookback: int = 25) -> Optional[str]:
    """Naive divergence: compare last two 5-bar pivots in price vs RSI.

    Bullish: price makes lower low, RSI makes higher low (oversold + losing momentum on the downside)
    Bearish: price makes higher high, RSI makes lower high

    Returns 'bullish', 'bearish', or None.
    """
    if len(closes) < lookback or len(rsi_series) < lookback:
        return None
    window_closes = closes[-lookback:]
    window_rsi = rsi_series[-lookback:]

    # Find local pivots (simple 5-bar local extrema)
    def _pivots(values, kind):
        pivots = []  # list of (index, value)
        for i in range(2, len(values) - 2):
            if values[i] is None:
                continue
            window = values[i - 2: i + 3]
            if any(v is None for v in window):
                continue
            if kind == "low" and values[i] == min(window):
                pivots.append((i, values[i]))
            elif kind == "high" and values[i] == max(window):
                pivots.append((i, values[i]))
        return pivots

    # Bullish check (compare last two lows)
    price_lows = _pivots(window_closes, "low")
    rsi_lows = _pivots(window_rsi, "low")
    if len(price_lows) >= 2 and len(rsi_lows) >= 2:
        p1, p2 = price_lows[-2], price_lows[-1]
        # Find rsi values at those same indices
        r1 = window_rsi[p1[0]]
        r2 = window_rsi[p2[0]]
        if r1 is not None and r2 is not None:
            if p2[1] < p1[1] and r2 > r1:
                return "bullish"

    # Bearish check
    price_highs = _pivots(window_closes, "high")
    if len(price_highs) >= 2:
        p1, p2 = price_highs[-2], price_highs[-1]
        r1 = window_rsi[p1[0]]
        r2 = window_rsi[p2[0]]
        if r1 is not None and r2 is not None:
            if p2[1] > p1[1] and r2 < r1:
                return "bearish"

    return None


# ---------- session-scoped fetch + cache ----------

class DailyChartCache:
    """Per-scan cache so multiple modules can share fetched bars.

    Instantiate one of these for each scan run. Pass it to the scanner;
    daily bar fetches go through it and SPY is fetched once.
    """
    def __init__(self, client: Optional[InsightSentryClient] = None,
                 history_days: int = 250):
        self.client = client or InsightSentryClient()
        self.history_days = history_days
        self._bars: dict[str, list[Bar]] = {}
        self._charts: dict[str, DailyChart] = {}

    def get_bars(self, ticker: str) -> list[Bar]:
        t = ticker.upper()
        if t in self._bars:
            return self._bars[t]
        symbol = is_symbol(t)
        try:
            bars = self.client.series(symbol, bar_type="day", bar_interval=1)
            bars = bars[-self.history_days:]
        except Exception as e:
            bars = []
            # Stash empty so we don't retry every call
            self._bars[t] = bars
            raise
        self._bars[t] = bars
        return bars

    def get_chart(self, ticker: str) -> DailyChart:
        t = ticker.upper()
        if t in self._charts:
            return self._charts[t]
        try:
            bars = self.get_bars(t)
            dc = compute_daily_chart(bars, t)
        except Exception as e:
            dc = DailyChart(ticker=t, error=str(e))
        self._charts[t] = dc
        return dc


# ---------- relative strength helper ----------

def relative_strength(ticker_chart: DailyChart, spy_chart: DailyChart,
                       window: int = 20) -> Optional[float]:
    """% return of ticker minus % return of SPY over `window` daily bars.

    Positive = ticker outperformed SPY. The bedrock swing-trader signal.
    """
    tb = ticker_chart.bars
    sb = spy_chart.bars
    if len(tb) < window + 1 or len(sb) < window + 1:
        return None
    t_then = tb[-window - 1].c
    t_now = tb[-1].c
    s_then = sb[-window - 1].c
    s_now = sb[-1].c
    if t_then <= 0 or s_then <= 0:
        return None
    t_ret = (t_now - t_then) / t_then * 100
    s_ret = (s_now - s_then) / s_then * 100
    return t_ret - s_ret


def trend_quality_score(dc: DailyChart) -> tuple[float, list[str]]:
    """Score the swing-trade trend quality 0-25.

    Components:
      MA stack alignment (10)        — bullish or bearish stack of 20/50/200
      SMA50 slope direction (5)      — >0.5% over 20 bars = trending
      HH/LL bias (5)                 — clear directional structure
      Distance from 50sma (5)        — close above/below 50sma in the trend direction

    Returns (score, reasons). Direction is implicit in the structure — bear and
    bull setups should both score well if the trend is clean in their direction.
    """
    score = 0.0
    reasons: list[str] = []
    if dc.ma_stack == "bullish":
        score += 10
        reasons.append("MA stack bullish (20>50>200)")
    elif dc.ma_stack == "bearish":
        score += 10
        reasons.append("MA stack bearish (20<50<200)")
    if dc.sma50_slope_pct is not None:
        if abs(dc.sma50_slope_pct) >= 2:
            score += 5
            reasons.append(f"50SMA slope {dc.sma50_slope_pct:+.1f}%")
        elif abs(dc.sma50_slope_pct) >= 0.5:
            score += 3
    # HH/LL bias
    net = dc.higher_highs - dc.lower_lows
    if abs(net) >= 4:
        score += 5
        reasons.append(f"HH/LL net {net:+d} in last 20 bars")
    elif abs(net) >= 2:
        score += 3
    # Distance from 50sma — close above/below means trend is intact
    if dc.close and dc.sma50:
        d = (dc.close - dc.sma50) / dc.sma50 * 100
        if abs(d) >= 1 and abs(d) <= 15:  # not too far (overextended)
            score += 5
        elif abs(d) >= 0.3:
            score += 2
    return score, reasons
