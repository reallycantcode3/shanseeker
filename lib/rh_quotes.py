"""Read-only Robinhood option quotes for ShanSeeker (Package B8, 2026-12-01).

Same pattern as George Shadow/rh_exec/boogey_quotes.py:
- READ-ONLY. GETs to quotes/, options/instruments/ and marketdata/options/ only, with the saved
  token (~/.tokens/robinhood.pickle). Never logs in, never touches orders, accounts or settings.
  The token is never printed or logged.
- Paced: at least MIN_GAP_S between calls (the live executor shares this Robinhood account).
  429 or any error -> back off BACKOFF_S and return None (callers fall back to Yahoo).
  401 -> disabled for the life of the process (logged once).
"""
from __future__ import annotations

import json
import logging
import os
import pickle
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date

log = logging.getLogger("rh_quotes")

RH = "https://api.robinhood.com/"
ALLOWED = ("quotes/", "options/instruments/", "marketdata/options/")
TOKEN_PATH = os.path.expanduser("~/.tokens/robinhood.pickle")
MIN_GAP_S = 0.5
BACKOFF_S = 60.0
CHUNK = 25

_lock = threading.Lock()
_last_call = 0.0
_hold_until = 0.0
_disabled = False
_inst_cache: dict[str, str | None] = {}


class RHUnavailable(Exception):
    pass


def _get(path: str, params: dict | None = None) -> dict:
    global _last_call, _hold_until, _disabled
    if _disabled:
        raise RHUnavailable("disabled (401)")
    url = path if path.startswith("http") else RH + path
    if not url.startswith(RH) or not any(url[len(RH):].startswith(a) for a in ALLOWED):
        raise ValueError("refused: not a quote/instrument endpoint")
    with _lock:
        now = time.time()
        if now < _hold_until:
            raise RHUnavailable("backing off")
        wait = _last_call + MIN_GAP_S - now
        if wait > 0:
            time.sleep(wait)
        _last_call = time.time()
    try:
        d = pickle.load(open(TOKEN_PATH, "rb"))
    except Exception as e:
        raise RHUnavailable(f"no token ({type(e).__name__})")
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "Authorization": "%s %s" % (d["token_type"], d["access_token"]),
        "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            _disabled = True
            log.warning("rh_quotes: Robinhood 401 - RH quotes disabled for this process")
        else:
            _hold_until = time.time() + BACKOFF_S
            log.warning("rh_quotes: HTTP %s - backing off %ds", e.code, int(BACKOFF_S))
        raise RHUnavailable(f"http {e.code}")
    except Exception as e:
        _hold_until = time.time() + BACKOFF_S
        raise RHUnavailable(type(e).__name__)


def parse_occ(symbol: str):
    """'O:GOOGL261202C00330000' -> ('GOOGL', date(2026,12,2), 'C', 330.0)."""
    m = re.match(r"^(?:O:)?([A-Z.]+?)(\d{6})([CP])(\d{8})$", symbol or "")
    if not m:
        return None
    t, ymd, right, k = m.groups()
    exp = date(2000 + int(ymd[:2]), int(ymd[2:4]), int(ymd[4:6]))
    return t, exp, right, int(k) / 1000.0


def _md(urls: list[str]) -> dict[str, dict]:
    out = {}
    for i in range(0, len(urls), CHUNK):
        res = _get("marketdata/options/", {"instruments": ",".join(urls[i:i + CHUNK])}).get("results") or []
        for m in res:
            if not m:
                continue
            bid = float(m.get("bid_price") or 0)
            ask = float(m.get("ask_price") or 0)
            out[m.get("instrument")] = {
                "bid": bid, "ask": ask,
                "mid": round((bid + ask) / 2, 4) if ask > 0 else None,
                "delta": float(m["delta"]) if m.get("delta") else None,
                "iv": float(m["implied_volatility"]) if m.get("implied_volatility") else None,
                # 2026-12-08 (DISP_LAB): extra market-data fields, read-only additions
                "theta": float(m["theta"]) if m.get("theta") else None,
                "oi": int(float(m["open_interest"])) if m.get("open_interest") not in (None, "") else None,
                "volume": int(float(m["volume"])) if m.get("volume") not in (None, "") else None,
            }
    return out


def option_quote(symbol: str) -> dict | None:
    """Live bid/ask/mid/delta for one OCC contract, or None."""
    p = parse_occ(symbol)
    if not p:
        return None
    t, exp, right, strike = p
    try:
        if symbol not in _inst_cache:
            page = _get("options/instruments/", {
                "chain_symbol": t, "expiration_dates": exp.isoformat(),
                "type": "call" if right == "C" else "put",
                "strike_price": "%.4f" % strike, "state": "active"})
            url = None
            for r in page.get("results") or []:
                if abs(float(r["strike_price"]) - strike) < 1e-6:
                    url = r.get("url")
                    break
            _inst_cache[symbol] = url
        url = _inst_cache[symbol]
        if not url:
            return None
        q = _md([url]).get(url)
        if q and q.get("ask", 0) > 0:
            q["source"] = "rh"
            return q
    except RHUnavailable:
        return None
    except Exception as e:
        log.debug("rh option_quote %s failed: %s", symbol, e)
    return None


def option_quotes(symbols: list[str]) -> dict[str, dict]:
    """2026-12-02: live bid/ask/mid for several OCC contracts in one market-data call
    (instrument URLs are cached after the first lookup). Missing symbols are left out."""
    urls: dict[str, str] = {}
    for sym in symbols:
        p = parse_occ(sym)
        if not p:
            continue
        t, exp, right, strike = p
        try:
            if sym not in _inst_cache:
                page = _get("options/instruments/", {
                    "chain_symbol": t, "expiration_dates": exp.isoformat(),
                    "type": "call" if right == "C" else "put",
                    "strike_price": "%.4f" % strike, "state": "active"})
                _inst_cache[sym] = next((x.get("url") for x in page.get("results") or []
                                         if abs(float(x["strike_price"]) - strike) < 1e-6), None)
            if _inst_cache[sym]:
                urls[sym] = _inst_cache[sym]
        except RHUnavailable:
            return {}
        except Exception as e:
            log.debug("rh instrument %s failed: %s", sym, e)
    if not urls:
        return {}
    try:
        md = _md(list(urls.values()))
    except RHUnavailable:
        return {}
    return {sym: md[u] for sym, u in urls.items() if u in md and (md[u].get("bid") or md[u].get("ask"))}


def pick_by_delta(ticker: str, expiry: date, is_call: bool, spot: float,
                  target: float = 0.40, lo: float = 0.30, hi: float = 0.55,
                  window_pct: float = 6.0) -> dict | None:
    """Choose the listed strike whose |delta| is closest to `target` inside [lo, hi].
    Returns {strike, bid, ask, mid, delta, iv, source} or None."""
    try:
        urls: dict[str, float] = {}
        cursor = None
        for _ in range(6):   # pages
            params = {"chain_symbol": ticker.upper(), "expiration_dates": expiry.isoformat(),
                      "type": "call" if is_call else "put", "state": "active"}
            page = _get(cursor or "options/instruments/", None if cursor else params)
            for r in page.get("results") or []:
                k = float(r["strike_price"])
                if spot > 0 and abs(k - spot) / spot * 100 <= window_pct:
                    urls[r["url"]] = k
            cursor = page.get("next")
            if not cursor:
                break
        if not urls:
            return None
        md = _md(list(urls))
        best = None
        for u, q in md.items():
            d = abs(q.get("delta") or 0)
            if not (lo <= d <= hi) or not q.get("ask"):
                continue
            score = abs(d - target)
            if best is None or score < best[0]:
                best = (score, u, q)
        if not best:
            return None
        _, u, q = best
        q = dict(q, strike=urls[u], source="rh")
        return q
    except RHUnavailable:
        return None
    except Exception as e:
        log.debug("rh pick_by_delta %s failed: %s", ticker, e)
        return None


def resolve_contract(ticker: str, target_expiry: date, is_call: bool, strike: float,
                     max_weeks: int = 5) -> dict | None:
    """2026-12-03 (swing auto-enter): the first listed expiry on/after `target_expiry`
    (Fridays, up to `max_weeks` on) and the listed strike nearest `strike`, with its live quote.
    Returns {symbol, expiry, strike, bid, ask, mid, delta, iv, source} or None."""
    from datetime import timedelta
    try:
        week = target_expiry
        tries = []
        for _ in range(max_weeks + 1):
            tries += [week, week - timedelta(days=1)]   # Friday, then Thursday (holiday weeks)
            week = week + timedelta(days=7)
        for exp in tries:
            if exp < target_expiry - timedelta(days=1):
                continue
            params = {"chain_symbol": ticker.upper(), "expiration_dates": exp.isoformat(),
                      "type": "call" if is_call else "put", "state": "active"}
            best = None
            cursor = None
            for _p in range(4):
                page = _get(cursor or "options/instruments/", None if cursor else params)
                for r in page.get("results") or []:
                    k = float(r["strike_price"])
                    d = abs(k - strike)
                    if best is None or d < best[0]:
                        best = (d, k, r.get("url"))
                cursor = page.get("next")
                if not cursor:
                    break
            if best:
                _, k, url = best
                q = _md([url]).get(url) or {}
                sym = "O:%s%s%s%08d" % (ticker.upper(), exp.strftime("%y%m%d"),
                                         "C" if is_call else "P", int(round(k * 1000)))
                _inst_cache[sym] = url
                return dict(q, symbol=sym, expiry=exp, strike=k, source="rh")
    except RHUnavailable:
        return None
    except Exception as e:
        log.debug("rh resolve_contract %s failed: %s", ticker, e)
    return None


def chain(ticker: str, expiry: date, is_call: bool, spot: float, window_pct: float = 12.0) -> list[dict]:
    """2026-12-08 (DISP_LAB): every listed strike within window_pct of spot for one expiry, with its live
    quote. [{symbol, url, strike, bid, ask, mid, delta, iv, theta, oi, volume}] ([] on any miss)."""
    try:
        urls: dict[str, float] = {}
        cursor = None
        params = {"chain_symbol": ticker.upper(), "expiration_dates": expiry.isoformat(),
                  "type": "call" if is_call else "put", "state": "active"}
        for _ in range(6):
            page = _get(cursor or "options/instruments/", None if cursor else params)
            for r in page.get("results") or []:
                k = float(r["strike_price"])
                if spot > 0 and abs(k - spot) / spot * 100 <= window_pct:
                    urls[r["url"]] = k
            cursor = page.get("next")
            if not cursor:
                break
        if not urls:
            return []
        md = _md(list(urls))
        out = []
        for u, k in urls.items():
            q = md.get(u)
            if not q:
                continue
            sym = "O:%s%s%s%08d" % (ticker.upper(), expiry.strftime("%y%m%d"), "C" if is_call else "P",
                                     int(round(k * 1000)))
            _inst_cache[sym] = u
            out.append(dict(q, symbol=sym, url=u, strike=k))
        return out
    except RHUnavailable:
        return []
    except Exception as e:
        log.debug("rh chain %s %s failed: %s", ticker, expiry, e)
        return []


def has_expiry(ticker: str, expiry: date, is_call: bool) -> bool:
    page = _get("options/instruments/", {"chain_symbol": ticker.upper(), "expiration_dates": expiry.isoformat(),
                                         "type": "call" if is_call else "put", "state": "active"})
    return bool(page.get("results"))


def stock_quotes(tickers: list[str]) -> dict[str, float]:
    """2026-12-08 (DISP_LAB): last trade price per ticker from Robinhood quotes/ (read-only). {} on any miss."""
    out: dict[str, float] = {}
    tickers = sorted({t.upper() for t in tickers if t})
    try:
        for i in range(0, len(tickers), 50):
            res = _get("quotes/", {"symbols": ",".join(tickers[i:i + 50])}).get("results") or []
            for q in res:
                if q and q.get("symbol"):
                    px = q.get("last_trade_price") or q.get("last_extended_hours_trade_price")
                    if px:
                        out[q["symbol"].upper()] = float(px)
    except RHUnavailable:
        return out
    except Exception as e:
        log.debug("rh stock_quotes failed: %s", e)
    return out
