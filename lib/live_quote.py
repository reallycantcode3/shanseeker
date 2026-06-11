"""Live quote helper — returns a fresh spot price for any ticker.

Uses InsightSentry's 1-minute bars (~200ms, ~8 req/s budget) so off-watchlist
tickers always show a current price without waiting for the Bullflow netgex
poller. Falls back gracefully if the symbol is unmapped.

Caches:
  - 1-minute bar:      20 seconds per ticker (live price)
  - Daily prev close:  5 minutes per ticker (changes only at session boundary)
"""
from __future__ import annotations

import time
from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Optional

import pytz

from .insightsentry import InsightSentryClient
from .config import is_symbol

ET = pytz.timezone("America/New_York")


@dataclass
class LiveQuote:
    ticker: str
    symbol: str
    price: float
    prev_close: Optional[float]
    change: Optional[float]
    change_pct: Optional[float]
    timestamp: float          # unix seconds of the last bar
    age_seconds: float
    session: str              # 'pre' | 'rth' | 'post' | 'closed'
    time_quality: str         # 'high' | 'medium' | 'low' — backtested signal quality at this hour

    def to_dict(self) -> dict:
        return asdict(self)


# In-process caches
_BAR_CACHE: dict[str, tuple[float, dict]] = {}    # ticker -> (cached_at, raw_bar)
_PREV_CACHE: dict[str, tuple[float, float]] = {}  # ticker -> (cached_at, prev_close)
BAR_TTL = 20      # seconds — live price
PREV_TTL = 300    # seconds — prev close


# Backtest-derived (5-08 + 5-11, n=39):
#   Open/Morning   avg +63 to +111%  -> HIGH
#   Midday         avg +46%          -> HIGH
#   Early afternoon avg +11%         -> MEDIUM
#   Close hour     avg +3%           -> LOW
def _classify_session_and_quality(dt_et: datetime) -> tuple[str, str]:
    if dt_et.weekday() >= 5:
        return "closed", "low"
    h = dt_et.hour + dt_et.minute / 60
    if h < 9.5:
        return "pre", "medium"
    if h < 13.5:
        return "rth", "high"
    if h < 15.0:
        return "rth", "medium"
    if h < 16:
        return "rth", "low"
    if h < 20:
        return "post", "low"
    return "closed", "low"


def _resolve_symbol(ticker: str) -> str:
    sym = is_symbol(ticker)
    return sym or ticker  # fall back to raw ticker — InsightSentry will 404 if invalid


def get_live_quote(ticker: str) -> Optional[LiveQuote]:
    """Return a LiveQuote or None if InsightSentry has nothing for this symbol."""
    ticker = ticker.upper()
    now = time.time()
    sym = _resolve_symbol(ticker)
    client = None

    # last 1-min bar
    cached = _BAR_CACHE.get(ticker)
    if cached and now - cached[0] < BAR_TTL:
        bar = cached[1]
    else:
        try:
            client = client or InsightSentryClient()
            bars = client.series(sym, bar_type="minute", bar_interval=1, extended=True)
        except Exception:
            return None
        if not bars:
            return None
        last = bars[-1]
        bar = {"price": last.c, "ts": last.t.timestamp(), "dt": last.t}
        _BAR_CACHE[ticker] = (now, bar)

    # prev close
    prev_close: Optional[float] = None
    pc = _PREV_CACHE.get(ticker)
    if pc and now - pc[0] < PREV_TTL:
        prev_close = pc[1]
    else:
        try:
            client = client or InsightSentryClient()
            daily = client.series(sym, bar_type="day", bar_interval=1, extended=False)
            if len(daily) >= 2:
                prev_close = daily[-2].c
                _PREV_CACHE[ticker] = (now, prev_close)
        except Exception:
            pass  # prev close is best-effort

    change = (bar["price"] - prev_close) if prev_close else None
    change_pct = (change / prev_close * 100) if (change is not None and prev_close) else None
    session, quality = _classify_session_and_quality(bar["dt"])

    return LiveQuote(
        ticker=ticker, symbol=sym,
        price=bar["price"],
        prev_close=prev_close,
        change=change,
        change_pct=change_pct,
        timestamp=bar["ts"],
        age_seconds=max(0.0, now - bar["ts"]),
        session=session,
        time_quality=quality,
    )
