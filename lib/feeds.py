"""Live data-feed status — powers the topbar feed indicator.

Reports the real, current state of every external feed Mimir depends on so the
status is *shown*, not asserted. Distinguishes the states that actually matter:

  ok       — responding normally
  quota    — API is UP but our plan quota is spent (NOT an outage — a usage cap)
  warn     — degraded / rate-limited / partial
  fallback — yfinance is actively serving backup bars right now
  idle     — yfinance fallback enabled but not currently in use
  off      — feed/fallback disabled by config
  down     — not reachable / erroring
  unknown  — not yet checked

Results are cached (TTL) so polling the topbar across tabs doesn't hammer the
APIs. InsightSentry's quota state is read from the cached block flag with NO
network call once known — so a capped quota isn't re-pinged needlessly.
"""
from __future__ import annotations

import datetime
import logging
import time

log = logging.getLogger("feeds")

_TTL = 120.0
_CACHE: dict = {"ts": 0.0, "data": None}


def _check_insightsentry() -> dict:
    import lib.insightsentry as isy
    # If we already know the quota is capped, report it without a network call.
    if isy.quota_blocked():
        when = datetime.datetime.fromtimestamp(isy.QUOTA_BLOCKED_UNTIL).strftime("%b %d")
        return {"status": "quota", "detail": f"plan quota spent — resets {when} (API is up)"}
    from .config import INSIGHTSENTRY_API_KEY
    if not INSIGHTSENTRY_API_KEY:
        return {"status": "down", "detail": "no API key"}
    try:
        import requests
        r = requests.get(
            "https://api.insightsentry.com/v3/symbols/NASDAQ:AAPL/info",
            headers={"Authorization": f"Bearer {INSIGHTSENTRY_API_KEY}"}, timeout=8,
        )
        if r.status_code == 429:
            try:
                body = r.json()
            except Exception:
                body = {}
            if body.get("error") == "quota_exceeded":
                rt = body.get("reset_time")
                if rt:
                    isy.QUOTA_BLOCKED_UNTIL = float(rt) / 1000.0
                    when = datetime.datetime.fromtimestamp(float(rt) / 1000.0).strftime("%b %d")
                else:
                    when = "?"
                return {"status": "quota", "detail": f"plan quota spent — resets {when} (API is up)"}
            return {"status": "warn", "detail": "rate-limited (429)"}
        r.raise_for_status()
        return {"status": "ok", "detail": f"{int(r.elapsed.total_seconds() * 1000)}ms"}
    except Exception as e:
        return {"status": "down", "detail": str(e)[:90]}


def _check_bullflow() -> dict:
    try:
        from .bullflow import Bullflow
        b = Bullflow()
        t0 = time.time()
        raw = b.netgex("SPY")
        n = len(getattr(raw, "strikes", []) or []) if raw else 0
        if n > 0:
            return {"status": "ok", "detail": f"{int((time.time() - t0) * 1000)}ms · {n} strikes"}
        return {"status": "warn", "detail": "responded but no strikes"}
    except Exception as e:
        msg = str(e)
        st = "warn" if ("429" in msg or "rate" in msg.lower() or "quota" in msg.lower()) else "down"
        return {"status": st, "detail": msg[:90]}


def _check_anthropic() -> dict:
    # Don't burn a paid call just to health-check — report configuration state.
    from .config import ANTHROPIC_API_KEY, ANTHROPIC_MODEL
    if not ANTHROPIC_API_KEY:
        return {"status": "down", "detail": "no API key"}
    return {"status": "ok", "detail": f"configured ({ANTHROPIC_MODEL}) — not pinged"}


def _check_yfinance() -> dict:
    import lib.insightsentry as isy
    from .config import YF_FALLBACK_ENABLED
    if not YF_FALLBACK_ENABLED:
        return {"status": "off", "detail": "fallback disabled (YF_FALLBACK_ENABLED=0)"}
    if isy.USING_YF_FALLBACK:
        return {"status": "fallback", "detail": "ACTIVE — serving backup bars (InsightSentry unavailable)"}
    return {"status": "idle", "detail": "standby — not in use"}


def feed_status(force: bool = False) -> list[dict]:
    """Return per-feed status dicts, cached for _TTL seconds."""
    now = time.time()
    if not force and _CACHE["data"] and (now - _CACHE["ts"]) < _TTL:
        return _CACHE["data"]
    data = [
        {"name": "InsightSentry", "abbr": "IS", "role": "price/bars", **_check_insightsentry()},
        {"name": "Bullflow", "abbr": "BF", "role": "GEX/flow", **_check_bullflow()},
        {"name": "Anthropic", "abbr": "AI", "role": "synthesis", **_check_anthropic()},
        {"name": "yfinance", "abbr": "YF", "role": "bar fallback", **_check_yfinance()},
    ]
    for d in data:
        d["checked_at"] = now
    _CACHE.update(ts=now, data=data)
    return data
