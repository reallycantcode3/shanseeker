"""ShanSeeker configuration."""
from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).parent.parent
# override=True so .env is authoritative: the runtime environment can carry a
# blank/placeholder ANTHROPIC_API_KEY (e.g. set by a parent process) that would
# otherwise shadow the real key in .env when override is False.
load_dotenv(ROOT / ".env", override=True)

BULLFLOW_API_KEY = os.environ.get("BULLFLOW_API_KEY", "")
BULLFLOW_BASE = "https://api.bullflow.io"

INSIGHTSENTRY_API_KEY = os.environ.get("INSIGHTSENTRY_API_KEY", "")

# Anthropic — synthesis layer (morning brief / EOD review / explain-this).
# Synthesis only: Claude explains/summarizes, never an unmeasured trade signal.
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
ANTHROPIC_MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6")
# yfinance fallback for bar data when InsightSentry is unavailable. Off by a
# simple env flag for anyone who'd rather the feed just fail loudly than serve
# backup bars. Default on so the swing layer survives an IS quota cap.
YF_FALLBACK_ENABLED = os.environ.get("YF_FALLBACK_ENABLED", "1") not in ("0", "false", "False", "")
# Monthly spend cap for AI synthesis (USD). For MANUAL /today clicks it's a
# SOFT cap (warns, still allows). For the UNATTENDED 15-min collector pulse it's
# a HARD stop (auto-pulse pauses past the cap). Default $15 covers a full month
# of 15-min market-hours pulses (~$5) + morning briefs + ad-hoc reviews with
# headroom. Override via env (set lower to throttle, higher for more pulses).
AI_MONTHLY_SOFT_CAP_USD = float(os.environ.get("AI_MONTHLY_SOFT_CAP_USD", "15.0"))

# Map ticker → InsightSentry symbol (exchange-prefixed)
INSIGHTSENTRY_SYMBOLS = {
    "SPY":   "AMEX:SPY",
    "QQQ":   "NASDAQ:QQQ",
    "IWM":   "AMEX:IWM",
    "TSLA":  "NASDAQ:TSLA",
    "NVDA":  "NASDAQ:NVDA",
    "AAPL":  "NASDAQ:AAPL",
    "AMZN":  "NASDAQ:AMZN",
    "META":  "NASDAQ:META",
    "GOOGL": "NASDAQ:GOOGL",
    "MSFT":  "NASDAQ:MSFT",
    "PLTR":  "NASDAQ:PLTR",
    "RKLB":  "NASDAQ:RKLB",
    "ASTS":  "NASDAQ:ASTS",
    "IREN":  "NASDAQ:IREN",
    "NFLX":  "NASDAQ:NFLX",
    "HOOD":  "NASDAQ:HOOD",
    "INTC":  "NASDAQ:INTC",
    "OKLO":  "NYSE:OKLO",
    # SPXW (AM-settled weeklies — what day traders use; underlying same as SPX)
    "SPXW":  "CBOE:SPX",
}

# Tickers we display as one thing but query Bullflow under another.
# SPXW and SPX share the same Bullflow GEX data — querying "SPX" returns
# aggregate positioning across PM-settled monthlies + AM-settled weeklies.
BULLFLOW_TICKER_ALIASES = {
    "SPXW": "SPX",
}


def bullflow_ticker(t: str) -> str:
    """Map display ticker to the symbol Bullflow expects in its netgex endpoint."""
    return BULLFLOW_TICKER_ALIASES.get(t.upper(), t.upper())


# Persistent exchange-resolution cache so on-demand tickers (esp. NYSE names not
# in our explicit maps) only get probed once. Written by resolve_symbol().
import json as _json
_SYMBOL_CACHE_PATH = ROOT / "data" / "symbol_cache.json"
_symbol_cache: dict | None = None


def _load_symbol_cache() -> dict:
    global _symbol_cache
    if _symbol_cache is None:
        try:
            _symbol_cache = _json.loads(_SYMBOL_CACHE_PATH.read_text())
        except Exception:
            _symbol_cache = {}
    return _symbol_cache


def cache_symbol(ticker: str, symbol: str) -> None:
    c = _load_symbol_cache()
    c[ticker.upper()] = symbol
    try:
        _SYMBOL_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SYMBOL_CACHE_PATH.write_text(_json.dumps(c, indent=2, sort_keys=True))
    except Exception:
        pass


def is_symbol(ticker: str) -> str:
    """Return the InsightSentry symbol for a ticker. Falls back to NASDAQ guess.

    Resolution order: explicit map → S&P-100 overrides → persistent resolver
    cache → NASDAQ heuristic. The cache is populated by resolve_symbol() the
    first time an unknown ticker is fetched, so NYSE names self-correct.
    """
    t = ticker.upper()
    if t in INSIGHTSENTRY_SYMBOLS:
        return INSIGHTSENTRY_SYMBOLS[t]
    # Premarket scanner universe — explicit NYSE/NASDAQ overrides for S&P 100 names
    try:
        from .universe import EXTRA_EXCHANGE_OVERRIDES
        if t in EXTRA_EXCHANGE_OVERRIDES:
            return EXTRA_EXCHANGE_OVERRIDES[t]
    except ImportError:
        pass
    cached = _load_symbol_cache().get(t)
    if cached:
        return cached
    # Heuristic: most retail-traded tickers live on NASDAQ
    return f"NASDAQ:{t}"


def resolve_symbol(ticker: str, client=None,
                   exchanges: tuple = ("NASDAQ", "NYSE", "AMEX")) -> str:
    """Resolve a ticker to a *verified* InsightSentry symbol, probing exchanges.

    For tickers already in an explicit map / override / cache this is a no-op
    return. For unknown tickers it tries each exchange via the lightweight info
    endpoint and caches the first that responds — so NYSE names like RL/VRT/BE
    resolve correctly instead of defaulting to a wrong NASDAQ guess.

    `client` is an InsightSentryClient (lazy-created if None). On total failure
    it returns the NASDAQ guess without caching, so a transient outage doesn't
    poison the cache.
    """
    t = ticker.upper()
    if t in INSIGHTSENTRY_SYMBOLS:
        return INSIGHTSENTRY_SYMBOLS[t]
    try:
        from .universe import EXTRA_EXCHANGE_OVERRIDES
        if t in EXTRA_EXCHANGE_OVERRIDES:
            return EXTRA_EXCHANGE_OVERRIDES[t]
    except ImportError:
        pass
    cached = _load_symbol_cache().get(t)
    if cached:
        return cached

    if client is None:
        from .insightsentry import InsightSentryClient
        client = InsightSentryClient()
    for ex in exchanges:
        sym = f"{ex}:{t}"
        try:
            client.quote(sym)          # info endpoint 404s for a wrong exchange
            cache_symbol(t, sym)
            return sym
        except Exception:
            continue
    return f"NASDAQ:{t}"               # give up gracefully, don't cache

# BASE watchlist — the fallback when no premarket scan has run today.
# 15 tickers chosen for sector breadth + 0DTE liquidity (matches the premarket
# scanner's daily-pick size). The adaptive weekly_filter handles weekly-only
# names (PLTR, HOOD, MSTR) by widening to 7 DTE automatically.
#
# Breakdown:
#   Indices (2)         — SPY, QQQ           (always-active reference flow)
#   Mag7 core (4)       — AAPL, AMZN, GOOGL, META
#   Tech/semis (4)      — NVDA, TSLA, AMD, AVGO
#   Crypto-adjacent (2) — COIN, MSTR         (BTC-correlated, hot 0DTE)
#   Mid-cap actives (3) — PLTR, HOOD, NFLX
#
# The actual runtime list comes from `current_watchlist()` which prefers
# today's premarket-scan picks if available.
# 2026-12-01 (Shan): the ShanSeeker universe = his Skylit watchlist "Shan"
# (49 names, snapshot from VPS george-shadow shadow.db meta atlas_read._lists.Shan)
# plus SPY + QQQ as index references. Does NOT auto-follow Skylit edits.
SKYLIT_WATCHLIST = [
    "AAPL", "TSLA", "SPCX", "NOW", "RKLB", "RIVN", "PLTR", "ORCL", "NVDA", "MU",
    "ONDS", "MSFT", "META", "INTC", "HOOD", "ASTS", "C", "JPM", "UBER", "GOOGL",
    "AMZN", "WMT", "SHOP", "SBUX", "NFLX", "NBIS", "IREN", "BA", "FIG", "SMCI",
    "CRWV", "FSLR", "HIMS", "DAL", "AAL", "UNH", "AFRM", "PANW", "GME", "AAOI",
    "IBIT", "AVGO", "BRZE", "CHWY", "OSCR", "RBLX", "CNC", "MRNA", "TGT",
]
BASE_WATCHLIST = ["SPY", "QQQ"] + SKYLIT_WATCHLIST

WATCHLIST = {
    "daytrade": BASE_WATCHLIST,
    "swing": [],
}


def current_watchlist() -> list[str]:
    """Return today's runtime watchlist.

    Composition (deduped, order-preserving):
      1. premarket_scan picks (daily_watchlist row) — if today's row exists
         else BASE_WATCHLIST
      2. manual_tickers for today (added via add_tickers CLI / /tickers UI)

    Reading is dynamic so the collector picks up additions every cycle without
    a restart. Manual tickers are ADDED to (not REPLACE) the scan/base list.
    """
    base: list[str] = []
    try:
        from .snapshots import connect
        from datetime import datetime, timezone, timedelta
        now_et = datetime.now(timezone(timedelta(hours=-4)))
        today_str = now_et.strftime("%Y-%m-%d")
        with connect() as c:
            row = c.execute(
                "SELECT tickers_json FROM daily_watchlist WHERE date_str = ?",
                (today_str,),
            ).fetchone()
        # 2026-12-01: premarket-scan picks no longer replace the universe.
        if not base:
            base = list(BASE_WATCHLIST)
        # Union manual_tickers for today
        manual: list[str] = []
        try:
            with connect() as c:
                manual_rows = c.execute(
                    "SELECT ticker FROM manual_tickers WHERE date_str = ? ORDER BY added_at",
                    (today_str,),
                ).fetchall()
            manual = [r["ticker"].upper() for r in manual_rows]
        except Exception:
            pass  # manual_tickers table may not exist yet (pre-migration)
        # Dedupe, preserve order: base first, then manual additions
        seen = set()
        out: list[str] = []
        for t in base + manual:
            if t and t not in seen:
                seen.add(t)
                out.append(t)
        return out
    except Exception:
        return list(BASE_WATCHLIST)


# Module-level ALL_TICKERS — for code that imports it once at startup.
# For runtime-fresh access (per-request), call current_watchlist().
ALL_TICKERS = current_watchlist()

# Polling cadence — Bullflow limit is 25 req/min on netgex/netvex. 2.5s/ticker
# (24/min) left almost no headroom once the 20s position-management thread
# (added 2026-06-10) started spending peakReturn calls from the same key —
# result: 9 netgex 429s + 5 flow-stream connect 429s on 2026-06-11. At 3.0s
# we run 20/min, leaving ~5/min for management + vanna. 18 tickers × 3.0s =
# ~54s full cycle — still 2x faster than the original 110s.
NETGEX_INTERVAL_SEC = 3.0
SNAPSHOT_CYCLE_TARGET_SEC = 40  # full pass through 15 tickers every ~38s

# Storage
DB_PATH = ROOT / "data" / "snapshots.db"
ALERTS_LOG = ROOT / "data" / "flow_alerts.jsonl"

# Market hours (ET)
MARKET_OPEN_HOUR = 9
MARKET_OPEN_MIN = 30
MARKET_CLOSE_HOUR = 16
MARKET_CLOSE_MIN = 0
