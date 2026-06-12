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
    """Bullflow health from the freshness of the collector's latest snapshot
    — ZERO API calls. The old version burned a real netgex("SPY") every
    2 min from the Flask process against the same 25 req/min key the
    collector hot loop needs (council find 2026-06-11): the health check
    was itself contributing to the 429s it existed to report."""
    try:
        from .snapshots import connect
        with connect() as c:
            row = c.execute("SELECT MAX(captured_at) AS ts FROM snapshots").fetchone()
        if not row or not row["ts"]:
            return {"status": "warn", "detail": "no snapshots yet"}
        age = time.time() - row["ts"]
        if age < 180:
            return {"status": "ok", "detail": f"snapshot {int(age)}s old"}
        if age < 30 * 60:
            return {"status": "warn", "detail": f"snapshot {int(age/60)}m old"}
        return {"status": "warn", "detail": f"stale {int(age/3600)}h (off-hours?)"}
    except Exception as e:
        return {"status": "down", "detail": str(e)[:90]}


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
