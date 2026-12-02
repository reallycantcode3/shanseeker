"""Earnings calendar — flag-only (no scoring penalty per user choice).

Strategy:
  1. Per-ticker next-earnings date is cached in `earnings_calendar` table.
  2. `refresh_earnings_cache(tickers)` re-fetches stale (>20h) rows via yfinance.
  3. The swing scanner optionally calls refresh at start, then reads via
     `next_earnings_date(ticker)` for each pick.
  4. Every API path has a graceful fallback — if yfinance is missing or a
     ticker fetch errors, we set NULL and the scanner shows no flag.

The flag is purely informational: a 📅 chip + days-to-earnings. User decides
whether to play through, fade, or sit out earnings windows.
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta
from typing import Optional

from .snapshots import connect

log = logging.getLogger("earnings")

CACHE_TTL_SECONDS = 20 * 3600   # refresh once a day


# ---------- in-memory cache for fast lookup during a single scan ----------

_MEMORY_CACHE: dict[str, Optional[date]] = {}


def set_earnings_cache(mapping: dict[str, Optional[date]]) -> None:
    """Bulk-load in-memory cache. Bypasses DB; used for tests."""
    _MEMORY_CACHE.clear()
    _MEMORY_CACHE.update({k.upper(): v for k, v in mapping.items()})


def _from_db(ticker: str) -> tuple[Optional[date], Optional[float]]:
    """Return (date_or_None, fetched_at_unix_or_None) from DB."""
    with connect() as c:
        row = c.execute(
            "SELECT next_earnings_date, fetched_at FROM earnings_calendar WHERE ticker = ?",
            (ticker.upper(),),
        ).fetchone()
    if not row:
        return None, None
    d_str = row["next_earnings_date"]
    fetched = row["fetched_at"]
    if not d_str:
        return None, fetched
    try:
        return datetime.strptime(d_str, "%Y-%m-%d").date(), fetched
    except (ValueError, TypeError):
        return None, fetched


def _write_db(ticker: str, d: Optional[date], source: str = "yfinance") -> None:
    with connect() as c:
        c.execute(
            """INSERT OR REPLACE INTO earnings_calendar
               (ticker, next_earnings_date, fetched_at, source)
               VALUES (?, ?, ?, ?)""",
            (ticker.upper(),
             d.strftime("%Y-%m-%d") if d else None,
             time.time(),
             source),
        )


def next_earnings_date(ticker: str) -> Optional[date]:
    """Next earnings date or None. Reads in-memory cache then DB."""
    t = ticker.upper()
    if t in _MEMORY_CACHE:
        return _MEMORY_CACHE[t]
    d, _ = _from_db(t)
    _MEMORY_CACHE[t] = d
    return d


def days_until_earnings(ticker: str, today: Optional[date] = None) -> Optional[int]:
    d = next_earnings_date(ticker)
    if d is None:
        return None
    ref = today or date.today()
    delta = (d - ref).days
    if delta < -7:
        # Older than a week — stale entry, treat as unknown
        return None
    return delta


# ---------- yfinance fetch (optional, fully fallback-safe) ----------

def _fetch_one_yf(ticker: str) -> Optional[date]:
    """One ticker's next earnings via yfinance. Returns None on any failure."""
    try:
        import yfinance as yf
    except ImportError:
        return None
    try:
        t = yf.Ticker(ticker.upper())
        cal = t.calendar
        # yfinance API varies by version. Try multiple shapes.
        candidates = []
        if cal is None:
            return None
        if isinstance(cal, dict):
            # Newer versions return dict with 'Earnings Date': [date(...), ...]
            for key in ("Earnings Date", "earnings_date", "earningsDate"):
                v = cal.get(key)
                if v:
                    candidates = v if isinstance(v, list) else [v]
                    break
        else:
            # DataFrame shape
            try:
                row = cal.loc["Earnings Date"]
                # Pandas series; values may be Timestamps
                candidates = [x for x in row.tolist() if x is not None]
            except Exception:
                pass
        for c in candidates:
            try:
                if hasattr(c, "date"):
                    return c.date()
                if isinstance(c, date):
                    return c
                # String parse
                return datetime.strptime(str(c)[:10], "%Y-%m-%d").date()
            except (ValueError, TypeError, AttributeError):
                continue
        return None
    except Exception as e:
        log.debug("yfinance earnings fetch failed for %s: %s", ticker, e)
        return None


def refresh_earnings_cache(tickers: list[str], max_age_seconds: int = CACHE_TTL_SECONDS,
                            progress_cb=None) -> dict[str, Optional[date]]:
    """Refresh stale earnings entries for the given tickers.

    Only re-fetches tickers whose DB row is older than max_age_seconds (or
    missing). Returns the full mapping so callers can also populate memory.

    Failures are silent — that ticker simply gets None / keeps stale value.
    """
    try:
        import yfinance  # noqa: F401
    except ImportError:
        log.info("[earnings] yfinance not installed — earnings flags disabled.")
        return {}

    now = time.time()
    out: dict[str, Optional[date]] = {}
    total = len(tickers)
    # 2026-12-01: stale names are fetched 4 at a time (was one by one).
    stale = []
    for t in tickers:
        existing, fetched = _from_db(t)
        if fetched and (now - fetched) < max_age_seconds:
            out[t.upper()] = existing
        else:
            stale.append(t)
    if stale:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as ex:
            for t, d in zip(stale, ex.map(_fetch_one_yf, stale)):
                _write_db(t, d)
                out[t.upper()] = d
    for i, t in enumerate(tickers):
        if progress_cb:
            try:
                progress_cb(i + 1, total, t)
            except Exception:
                pass
    # Populate memory for the rest of this process
    _MEMORY_CACHE.update(out)
    log.info("[earnings] cache refreshed for %d tickers, %d have dates",
             len(out), sum(1 for v in out.values() if v))
    return out
