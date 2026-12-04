"""OCC option symbol construction and live-premium fetch.

OCC symbol format: O:TICKER YYMMDD C/P SSSSSSSS
  - YYMMDD: expiration date (2-digit year)
  - C or P: call or put
  - SSSSSSSS: 8-digit strike (integer × 1000, left-padded with zeros)
    e.g. $250.50 → 250500 → "00250500"

Helpers:
  - swing_occ_symbol(...)        → build symbol from a swing pick's params
  - next_friday_at_or_after(...) → snap a target date to the next valid Friday expiry
  - current_option_premium(...)  → fetch a recent premium via Bullflow peakReturn
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta
from typing import Optional

log = logging.getLogger("option_symbol")


# Tickers with DAILY (Mon-Fri) expirations. Everything else on the watchlist
# is a single-name equity with Friday weeklies only — building a Tuesday
# expiry for META produces a contract that doesn't exist, the live-quote
# lookup finds only the wrong expiry (yf_alt), and the entry policy rightly
# refuses to trade it. That was every "no live same-expiry quote" skip on
# non-index names (found 2026-06-11).
DAILY_EXPIRY_TICKERS = {"SPY", "QQQ", "IWM"}

_EXPIRY_CACHE: dict[str, tuple[list[date], float]] = {}   # ticker -> (listed expiries, ts)
_EXPIRY_CACHE_TTL = 6 * 3600


def listed_expiries(ticker: str) -> list[date]:
    """The ticker's actually-listed option expiries per yfinance, cached 6h.
    Empty list when the lookup fails (caller falls back to weekday rules)."""
    t = ticker.upper()
    cached = _EXPIRY_CACHE.get(t)
    if cached and (time.time() - cached[1]) < _EXPIRY_CACHE_TTL:
        return cached[0]
    out: list[date] = []
    try:
        import yfinance as yf
        from datetime import datetime as _dt
        for s in (yf.Ticker(t).options or ()):
            try:
                out.append(_dt.strptime(s, "%Y-%m-%d").date())
            except ValueError:
                pass
        out.sort()
        # Only cache NON-EMPTY listings: yfinance returns an empty tuple
        # (without raising) when rate-limited, and caching that for 6h would
        # degrade all expiry snapping to weekday rules for the session.
        if out:
            _EXPIRY_CACHE[t] = (out, time.time())
    except Exception as e:
        log.debug("listed_expiries failed for %s: %s", t, e)
    return out


def nearest_listed_expiry(ticker: str, target: date) -> date:
    """The first expiry that ACTUALLY EXISTS at/after `target` for this
    ticker. Source of truth is the live option listing (also handles
    exchange holidays); fallback is the weekday rule: daily-expiry ETFs get
    the target as-is, single names snap to the next Friday."""
    for d in listed_expiries(ticker):
        if d >= target:
            return d
    if ticker.upper() in DAILY_EXPIRY_TICKERS:
        # next weekday at/after target
        out = target
        while out.weekday() >= 5:
            out += timedelta(days=1)
        return out
    return next_friday_at_or_after(target)


def next_friday_at_or_after(target_date: date) -> date:
    """Return the first Friday on or after target_date.

    Most US equity options expire on Fridays. Index options have additional
    Monday/Wednesday expiries but Friday is the universal one — closest match
    to any DTE target.
    """
    days_until_friday = (4 - target_date.weekday()) % 7  # Friday = 4
    return target_date + timedelta(days=days_until_friday)


def _format_strike(strike: float) -> str:
    """Encode a strike price as the 8-digit OCC suffix."""
    return f"{int(round(strike * 1000)):08d}"


def occ_symbol(ticker: str, expiry: date, is_call: bool, strike: float) -> str:
    """Build a full OCC symbol string."""
    cp = "C" if is_call else "P"
    return f"O:{ticker.upper()}{expiry.strftime('%y%m%d')}{cp}{_format_strike(strike)}"


def swing_occ_symbol(ticker: str, strike: float, action: str,
                      ideal_dte: int, today: Optional[date] = None) -> str:
    """Build an OCC symbol for a swing pick (BUY CALL or BUY PUT).

    Snaps the target DTE to the nearest Friday at or after today+ideal_dte —
    i.e. picks the first weekly/monthly expiry that gives at least the
    requested holding window.
    """
    today = today or date.today()
    target = today + timedelta(days=ideal_dte)
    expiry = next_friday_at_or_after(target)
    is_call = "CALL" in (action or "").upper()
    return occ_symbol(ticker, expiry, is_call, strike)


def _parse_occ_symbol(occ_sym: str) -> Optional[tuple[str, date, bool, float]]:
    """Reverse-parse an OCC symbol back into (ticker, expiry, is_call, strike).
    Returns None if the format doesn't match."""
    s = occ_sym
    if s.startswith("O:"):
        s = s[2:]
    # Find first digit — separates ticker from YYMMDD
    for i, ch in enumerate(s):
        if ch.isdigit():
            ticker = s[:i]
            rest = s[i:]
            break
    else:
        return None
    if len(rest) < 6 + 1 + 8:   # YYMMDD + C/P + 8-digit strike = 15 chars
        return None
    try:
        yymmdd = rest[:6]
        expiry = datetime.strptime("20" + yymmdd, "%Y%m%d").date()
        cp = rest[6]
        is_call = cp == "C"
        strike = int(rest[7:15]) / 1000.0
        return (ticker, expiry, is_call, strike)
    except (ValueError, TypeError, IndexError):
        return None


# Chain cache: (ticker, expiry) → (chain, fetched_at). With shadow mode the
# management loop can hold 10+ concurrent positions; positions on the same
# ticker+expiry must share one chain fetch per sweep or the 20s loop becomes
# continuous Yahoo polling. 20s TTL matches the management cadence.
_CHAIN_CACHE: dict[tuple[str, str], tuple[object, float]] = {}
# 20 → 30s (2026-06-11): at 20s the TTL exactly matched the management
# cadence — a guaranteed miss every sweep, i.e. zero cache value. 30s lets
# consecutive sweeps share one Yahoo fetch per (ticker, expiry).
_CHAIN_TTL_SEC = 30


def _premium_via_yfinance(occ_sym: str) -> Optional[float]:
    """Fetch live option price via yfinance option chain.

    More reliable than Bullflow's peakReturn for swing-watchlist purposes
    because peakReturn is designed for *return tracking from an entry*, not
    live quotes. yfinance returns lastPrice/bid/ask straight from Yahoo's
    options chain.

    Prefers lastPrice; falls back to bid/ask midpoint. Returns None on failure.
    """
    try:
        import yfinance as yf
    except ImportError:
        return None
    parsed = _parse_occ_symbol(occ_sym)
    if not parsed:
        return None
    ticker, expiry, is_call, strike = parsed
    try:
        cache_key = (ticker, expiry.strftime("%Y-%m-%d"))
        cached = _CHAIN_CACHE.get(cache_key)
        if cached and (time.time() - cached[1]) < _CHAIN_TTL_SEC:
            chain = cached[0]
        else:
            t = yf.Ticker(ticker)
            try:
                chain = t.option_chain(expiry.strftime("%Y-%m-%d"))
            except Exception:
                return None
            _CHAIN_CACHE[cache_key] = (chain, time.time())
            # bound the cache — one entry per (ticker, expiry) is small, but
            # don't let a long-running process accumulate stale keys forever.
            # Snapshot to a list first: this dict is mutated from multiple
            # threads (collector + mgmt + Flask) and iterating it live can
            # raise "dictionary changed size during iteration".
            if len(_CHAIN_CACHE) > 64:
                try:
                    items = list(_CHAIN_CACHE.items())
                    oldest = min(items, key=lambda kv: kv[1][1])[0]
                    _CHAIN_CACHE.pop(oldest, None)
                except (RuntimeError, ValueError):
                    pass
        df = chain.calls if is_call else chain.puts
        match = df[df["strike"] == strike]
        if match.empty:
            # Fall back to the nearest strike — but ONLY within a tight bound
            # (council find 2026-06-11): the unbounded version could return a
            # contract several strikes away tagged as a trusted 'yf' quote.
            # On a collapsing 0DTE whose strike Yahoo trimmed from the chain,
            # that richer neighbor's premium kept `current <= eff_stop` from
            # ever firing — silently disabling the stop on exactly the
            # position that needed it. Beyond the bound, return None and let
            # the stale-quote machinery take over (its conservatism is the
            # honest answer).
            df_copy = df.copy()
            df_copy["dist"] = (df_copy["strike"] - strike).abs()
            match = df_copy.nsmallest(1, "dist")
            if match.empty:
                return None
            max_dist = max(0.51, strike * 0.002)   # float-repr wiggle, not a neighbor
            if float(match.iloc[0]["dist"]) > max_dist:
                return None
        row = match.iloc[0]
        # Prefer bid/ask MIDPOINT over lastPrice. lastPrice is the most recent
        # TRADE — on an illiquid strike that can be hours old, sitting above a
        # stop level while the live market has collapsed. The quote (bid/ask)
        # is current even when nothing has traded. lastPrice is only a
        # fallback when the book is empty/one-sided.
        last = float(row.get("lastPrice") or 0)
        bid = float(row.get("bid") or 0)
        ask = float(row.get("ask") or 0)
        if bid > 0 and ask > 0:
            return (bid + ask) / 2
        if last > 0:
            return last
        if ask > 0:
            return ask
        if bid > 0:
            return bid
        return None
    except Exception as e:
        log.debug("yfinance option chain failed for %s: %s", occ_sym, e)
        return None


def _bs_estimate(spot: float, strike: float, days_to_expiry: float,
                  is_call: bool, iv_annual: float = 0.30,
                  risk_free: float = 0.045) -> Optional[float]:
    """Black-Scholes estimate. Use ONLY when no live quote available.

    Returns the BS theoretical price for a European option. Reasonably close
    to mid for ATM/near-ATM options on liquid names. Falls apart on deep OTM
    where assumptions don't hold; in that range we floor at $0.01.
    """
    import math
    if spot <= 0 or strike <= 0 or days_to_expiry < 0 or iv_annual <= 0:
        return None
    # For 0DTE during regular hours, T can be a few hours. Use 1/365 minimum.
    T = max(days_to_expiry / 365.0, 1.0 / 365.0 / 6.5)   # ~min 1hr
    try:
        sigma = iv_annual
        d1 = (math.log(spot / strike) + (risk_free + 0.5 * sigma * sigma) * T) / (sigma * math.sqrt(T))
        d2 = d1 - sigma * math.sqrt(T)
        # Standard normal CDF via erf
        N = lambda x: 0.5 * (1 + math.erf(x / math.sqrt(2)))
        if is_call:
            price = spot * N(d1) - strike * math.exp(-risk_free * T) * N(d2)
        else:
            price = strike * math.exp(-risk_free * T) * N(-d2) - spot * N(-d1)
        return max(0.01, price)
    except Exception:
        return None


def current_option_premium(client, occ_sym: str,
                            lookback_seconds: int = 600,
                            prefer_rh: bool = False) -> Optional[float]:
    """Backward-compatible wrapper — returns just the price (drop the source tag).
    Use `current_option_premium_with_source` for the source-aware return.
    """
    price, _ = current_option_premium_with_source(client, occ_sym, lookback_seconds,
                                                  prefer_rh=prefer_rh)
    return price


def _premium_via_rh(occ_sym: str) -> Optional[float]:
    """2026-12-03: Robinhood bid/ask mid for one contract (read-only, paced, see
    lib/rh_quotes.py). None on any miss so callers fall through to Yahoo."""
    try:
        from .rh_quotes import option_quote
        q = option_quote(occ_sym)
    except Exception:
        return None
    if not q:
        return None
    mid = q.get("mid")
    return float(mid) if mid and mid > 0 else None


def current_option_premium_with_source(client, occ_sym: str,
                            lookback_seconds: int = 600,
                            spot_for_fallback: Optional[float] = None,
                            iv_for_fallback: Optional[float] = None,
                            prefer_rh: bool = False) -> tuple[Optional[float], str]:
    """Fetch a current option premium with multi-source fallback.

    Returns (price, source_tag) where source_tag is one of:
      'rh'      → Robinhood bid/ask mid (only when prefer_rh=True; swing callers)
      'yf'      → yfinance live quote (most accurate)
      'yf_alt'  → yfinance but for a different expiry than requested
      'bs'      → Black-Scholes estimate (fallback when yfinance has no chain)
      ''        → couldn't get any price

    The source tag lets the caller decide whether to trust the price (e.g.,
    don't auto-paper-trade on a BS estimate — but DO record it for analysis).

    `spot_for_fallback` + `iv_for_fallback` enable the BS path. Without them
    we can't compute an estimate and fall through to None.
    """
    parsed = _parse_occ_symbol(occ_sym)
    if not parsed:
        return None, ""
    ticker, expiry, is_call, strike = parsed

    # Swing callers ask for Robinhood first (2026-12-03); Yahoo stays the fallback.
    if prefer_rh:
        rh = _premium_via_rh(occ_sym)
        if rh:
            return rh, "rh"

    # Primary: yfinance with the exact requested expiry
    price = _premium_via_yfinance(occ_sym)
    if price and price > 0:
        return price, "yf"

    # Secondary: yfinance with the NEAREST listed expiry (handles 0DTE-missing
    # case). Uses the 6h-cached listing — the old version hit Yahoo's expiry
    # endpoint fresh on every miss, +1 uncached call per dead contract per
    # management sweep.
    try:
        listed = listed_expiries(ticker)
        if listed:
            alt_expiry = min(listed, key=lambda d: abs((d - expiry).days))
            if alt_expiry != expiry:
                alt_sym = occ_symbol(ticker, alt_expiry, is_call, strike)
                alt_price = _premium_via_yfinance(alt_sym)
                if alt_price and alt_price > 0:
                    return alt_price, "yf_alt"
    except Exception as e:
        log.debug("yfinance alt-expiry lookup failed for %s: %s", occ_sym, e)

    # Tertiary: Black-Scholes estimate
    if spot_for_fallback is not None and spot_for_fallback > 0:
        iv = iv_for_fallback or 0.30   # 30% IV default for tech / index names
        dte = max(0.0, (expiry - _today_date()).days + 0.5)   # half-day for intraday
        bs = _bs_estimate(spot_for_fallback, strike, dte, is_call, iv_annual=iv)
        if bs and bs > 0:
            return bs, "bs"
    return None, ""


def date_from(s: str):
    """Helper: 'YYYY-MM-DD' → date, or None."""
    try:
        from datetime import datetime as _dt
        return _dt.strptime(s, "%Y-%m-%d").date()
    except Exception:
        return None


def _today_date():
    from datetime import date as _date
    return _date.today()
