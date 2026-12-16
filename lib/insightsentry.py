"""InsightSentry REST client — minimal version for chart analysis.

Ultra plan notes:
- bar_type=tick is blocked → use bar_type=second + interval=5 if you need fine-grained
- Authorization: Bearer <JWT>
- ~8 req/s safety margin
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable

import requests
import pytz

from .config import INSIGHTSENTRY_API_KEY

ET = pytz.timezone("America/New_York")
log = logging.getLogger("insightsentry")

# Bar types we can serve from the free yfinance fallback when InsightSentry is
# unavailable (esp. quota_exceeded). Intraday minute/second bars are NOT here —
# the live collector needs real-time data yfinance can't reliably give.
_YF_INTERVAL = {
    ("day", 1): ("1d", "2y"),
    ("week", 1): ("1wk", "5y"),
    ("hour", 1): ("1h", "60d"),
}
# Module flag flipped True the first time we fall back, so the UI can warn that
# data is coming from the backup source.
USING_YF_FALLBACK = False
# 2026-12-16: bare tickers whose bars were served by the yfinance backup this process (No-Yahoo audits).
YF_SERVED: set = set()
# When InsightSentry reports quota_exceeded it also returns the reset epoch.
# We cache it here so fallback-eligible calls skip InsightSentry entirely until
# then — no point burning a 2s retry on every call for a hard quota cap.
QUOTA_BLOCKED_UNTIL = 0.0


def quota_blocked() -> bool:
    return time.time() < QUOTA_BLOCKED_UNTIL


@dataclass
class Bar:
    t: datetime  # ET-localized
    o: float
    h: float
    l: float
    c: float
    v: float


class InsightSentryClient:
    def __init__(self, api_key: str = INSIGHTSENTRY_API_KEY,
                 base_url: str = "https://api.insightsentry.com"):
        if not api_key:
            raise ValueError("INSIGHTSENTRY_API_KEY missing — check .env")
        self.base = base_url.rstrip("/")
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {api_key}"})
        self._last_call = 0.0
        self._min_interval = 0.12

    def _get(self, path: str, **params) -> dict:
        global QUOTA_BLOCKED_UNTIL
        elapsed = time.time() - self._last_call
        if elapsed < self._min_interval:
            time.sleep(self._min_interval - elapsed)
        r = self.s.get(f"{self.base}{path}", params=params, timeout=20)
        self._last_call = time.time()
        if r.status_code == 429:
            # Distinguish a hard quota cap from a transient per-second limit.
            # A quota cap won't clear on a 2s retry — record the reset epoch and
            # bail immediately so callers fall back to yfinance without wasting
            # 2s on every single call.
            try:
                body = r.json()
            except Exception:
                body = {}
            if body.get("error") == "quota_exceeded":
                reset = body.get("reset_time")
                if reset:
                    QUOTA_BLOCKED_UNTIL = float(reset) / 1000.0  # ms → s
                r.raise_for_status()
            else:
                time.sleep(2)
                r = self.s.get(f"{self.base}{path}", params=params, timeout=20)
                self._last_call = time.time()
        r.raise_for_status()
        return r.json()

    def series(self, symbol: str, bar_type: str = "minute",
               bar_interval: int = 5, extended: bool = False,
               allow_fallback: bool = True) -> list[Bar]:
        """Intraday bars. bar_type: minute, hour, day, week. extended for pre/post market.

        For analysis bar types (day/week/hour) we fall back to yfinance when
        InsightSentry fails or returns nothing — most often `quota_exceeded`.
        This keeps the swing scanner, charts, and daily TA alive on the free
        backup feed. Minute/second bars re-raise (the live collector must know).
        """
        fallback_ok = allow_fallback and (bar_type, bar_interval) in _YF_INTERVAL
        # Quota is hard-capped until a known reset — skip InsightSentry entirely
        # for fallback-eligible bars instead of failing once per call.
        if fallback_ok and quota_blocked():
            fb = self._yf_series(symbol, bar_type, bar_interval, reason="quota_exceeded")
            if fb:
                return fb
        try:
            d = self._get(
                f"/v3/symbols/{symbol}/series",
                bar_type=bar_type, bar_interval=bar_interval,
                extended=str(extended).lower(),
            )
            bars = self._parse_bars(d.get("series", []))
            if bars:
                return bars
            # Empty payload — treat like a failure for fallback-eligible types.
            if fallback_ok:
                fb = self._yf_series(symbol, bar_type, bar_interval)
                if fb:
                    return fb
            return bars
        except Exception as e:
            if fallback_ok:
                fb = self._yf_series(symbol, bar_type, bar_interval, reason=str(e)[:120])
                if fb:
                    return fb
            raise

    @staticmethod
    def _yf_series(symbol: str, bar_type: str, bar_interval: int,
                   reason: str = "empty") -> list[Bar]:
        """Daily/weekly/hourly bars from yfinance (free backup feed).

        Strips the exchange prefix (yfinance uses bare tickers, which also
        sidesteps NASDAQ/NYSE resolution). Returns [] on any failure so the
        caller can decide what to do. Disabled entirely via YF_FALLBACK_ENABLED=0.
        """
        global USING_YF_FALLBACK
        from .config import YF_FALLBACK_ENABLED
        if not YF_FALLBACK_ENABLED:
            return []
        interval, period = _YF_INTERVAL[(bar_type, bar_interval)]
        yf_sym = symbol.split(":")[-1].upper()
        try:
            import yfinance as yf
            df = yf.Ticker(yf_sym).history(period=period, interval=interval,
                                           auto_adjust=True)
        except Exception as e:
            log.warning("[yf-fallback] %s failed: %s", yf_sym, e)
            return []
        if df is None or df.empty:
            return []
        out: list[Bar] = []
        for ts, row in df.iterrows():
            try:
                t = ts.to_pydatetime()
                t = t.astimezone(ET) if t.tzinfo else ET.localize(t)
                out.append(Bar(
                    t=t, o=float(row["Open"]), h=float(row["High"]),
                    l=float(row["Low"]), c=float(row["Close"]),
                    v=float(row.get("Volume") or 0),
                ))
            except (KeyError, ValueError, TypeError):
                continue
        out.sort(key=lambda b: b.t)
        if out:
            YF_SERVED.add(yf_sym)
        if out and not USING_YF_FALLBACK:
            USING_YF_FALLBACK = True
            log.warning("[yf-fallback] InsightSentry unavailable (%s) — serving "
                        "%s %s bars from yfinance backup.", reason, yf_sym, bar_type)
        return out

    def history(self, symbol: str, bar_type: str, bar_interval: int,
                start_year_month: str) -> list[Bar]:
        """Historical bars. start_year_month is 'YYYY-MM'."""
        d = self._get(
            f"/v3/symbols/{symbol}/history",
            bar_type=bar_type, bar_interval=bar_interval,
            start_date=start_year_month,
        )
        return self._parse_bars(d.get("series", []))

    def quote(self, symbol: str) -> dict:
        return self._get(f"/v3/symbols/{symbol}/info")

    @staticmethod
    def _parse_bars(series: list[dict]) -> list[Bar]:
        out: list[Bar] = []
        for b in series:
            try:
                t = datetime.fromtimestamp(float(b["time"]), tz=timezone.utc).astimezone(ET)
                out.append(Bar(
                    t=t,
                    o=float(b["open"]),
                    h=float(b["high"]),
                    l=float(b["low"]),
                    c=float(b["close"]),
                    v=float(b.get("volume") or 0),
                ))
            except (KeyError, ValueError, TypeError):
                continue
        out.sort(key=lambda b: b.t)
        return out
