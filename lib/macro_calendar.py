"""Macro economic calendar — suppress fires around FOMC / CPI / PPI / NFP.

Why: high-impact macro events trigger sharp vol expansion that breaks both the
confirm-gate (false adverse-first signals) and the trade thesis (regime can
flip in 30 seconds). Even a great pin_magnet setup at 13:55 ET before a 14:00
FOMC announcement is a near-guaranteed loser if you enter just before.

What this does:
  - Hardcoded list of known scheduled events (FOMC dates published months ahead,
    CPI/PPI/NFP follow predictable monthly cadences)
  - Optional Forex Factory JSON refresh (free, weekly cadence)
  - `is_event_window(now)` returns True if `now` is within ±30 min of an event
  - `current_or_imminent_event(now)` returns the event dict or None
  - `events_today()` lists all events for today

Hardcoded events are the safety net; they always work. Forex Factory adds
broader coverage when available. Both sources merge into a single in-memory list.

Usage in shanseeker.py:
    from lib.macro_calendar import is_event_window, current_or_imminent_event
    if is_event_window():
        log.info("[macro gate] suppressing fires — %s", current_or_imminent_event())
        continue   # skip the fire path
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

log = logging.getLogger("mimir.macro")

ET = timezone(timedelta(hours=-4))

# Suppression window: ± minutes around the event
SUPPRESS_BEFORE_MIN = 30
SUPPRESS_AFTER_MIN = 60   # asymmetric — vol stays elevated post-event

# Cache file for FF JSON (refresh once a day, persist between restarts)
CACHE_PATH = Path(__file__).resolve().parents[1] / "data" / "macro_calendar.json"
CACHE_TTL_HOURS = 24


# Hardcoded fallback: known high-impact US macro events. Edit when new ones
# are scheduled. Times are ET. Last updated 2026-06-04.
# CPI/PPI/NFP usually 8:30 ET; FOMC announcement 14:00 ET, presser 14:30 ET.
HARDCODED_EVENTS = [
    # FOMC meetings — schedule from federalreserve.gov; June + remaining 2026
    {"date": "2026-06-04", "time": "14:00", "name": "FOMC Statement", "impact": "high"},
    {"date": "2026-06-04", "time": "14:30", "name": "FOMC Press Conference", "impact": "high"},
    {"date": "2026-07-30", "time": "14:00", "name": "FOMC Statement", "impact": "high"},
    {"date": "2026-09-17", "time": "14:00", "name": "FOMC Statement", "impact": "high"},
    {"date": "2026-11-05", "time": "14:00", "name": "FOMC Statement", "impact": "high"},
    {"date": "2026-12-17", "time": "14:00", "name": "FOMC Statement", "impact": "high"},
    # CPI — typically 2nd Wed of the month, 8:30 ET
    {"date": "2026-06-11", "time": "08:30", "name": "CPI", "impact": "high"},
    {"date": "2026-07-15", "time": "08:30", "name": "CPI", "impact": "high"},
    {"date": "2026-08-12", "time": "08:30", "name": "CPI", "impact": "high"},
    {"date": "2026-09-10", "time": "08:30", "name": "CPI", "impact": "high"},
    {"date": "2026-10-15", "time": "08:30", "name": "CPI", "impact": "high"},
    {"date": "2026-11-12", "time": "08:30", "name": "CPI", "impact": "high"},
    {"date": "2026-12-10", "time": "08:30", "name": "CPI", "impact": "high"},
    # NFP — 1st Fri of the month, 8:30 ET
    {"date": "2026-06-05", "time": "08:30", "name": "Non-Farm Payrolls", "impact": "high"},
    {"date": "2026-07-02", "time": "08:30", "name": "Non-Farm Payrolls", "impact": "high"},
    {"date": "2026-08-07", "time": "08:30", "name": "Non-Farm Payrolls", "impact": "high"},
    {"date": "2026-09-04", "time": "08:30", "name": "Non-Farm Payrolls", "impact": "high"},
    {"date": "2026-10-02", "time": "08:30", "name": "Non-Farm Payrolls", "impact": "high"},
    {"date": "2026-11-06", "time": "08:30", "name": "Non-Farm Payrolls", "impact": "high"},
    {"date": "2026-12-04", "time": "08:30", "name": "Non-Farm Payrolls", "impact": "high"},
]


def _event_to_unix(ev: dict) -> Optional[float]:
    """Parse a HARDCODED_EVENTS entry into a unix timestamp."""
    try:
        date_str = ev["date"]
        time_str = ev.get("time", "08:30")
        dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M")
        return dt.replace(tzinfo=ET).timestamp()
    except Exception as e:
        log.debug("macro: bad event entry %s: %s", ev, e)
        return None


def _try_refresh_from_ff() -> list[dict]:
    """Attempt to fetch Forex Factory's free weekly JSON. Returns [] on any
    failure — Forex Factory has changed URLs before and may again."""
    try:
        import requests
        url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
        r = requests.get(url, timeout=8)
        if r.status_code != 200:
            return []
        data = r.json()
        out = []
        for item in data:
            if str(item.get("impact", "")).lower() != "high":
                continue
            country = item.get("country", "")
            if country not in ("USD", "US"):
                continue
            # FF uses ISO datetime in UTC, e.g. "2026-06-04T18:00:00-04:00"
            try:
                # Normalize date + time
                date_str = item.get("date", "")[:10]
                time_str = item.get("date", "")[11:16]
                if not date_str:
                    continue
                out.append({
                    "date": date_str, "time": time_str or "08:30",
                    "name": item.get("title", "Event"),
                    "impact": "high", "source": "ff",
                })
            except Exception:
                continue
        return out
    except Exception as e:
        log.debug("macro: FF refresh failed (this is fine, we have hardcoded list): %s", e)
        return []


def _load_cache() -> tuple[list[dict], float]:
    """Load cached event list + last-refresh ts."""
    try:
        if CACHE_PATH.exists():
            with open(CACHE_PATH, encoding="utf-8") as f:
                data = json.load(f)
            return data.get("events", []), float(data.get("refreshed_at", 0))
    except Exception:
        pass
    return [], 0.0


def _save_cache(events: list[dict]) -> None:
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(CACHE_PATH, "w", encoding="utf-8") as f:
            json.dump({"refreshed_at": time.time(), "events": events}, f, indent=2)
    except Exception as e:
        log.debug("macro: cache save failed: %s", e)


def _merge_events(hardcoded: list[dict], external: list[dict]) -> list[dict]:
    """Union, dedup by (date, time, name)."""
    seen = set()
    out = []
    for e in hardcoded + external:
        k = (e.get("date"), e.get("time"), e.get("name", "").upper())
        if k in seen:
            continue
        seen.add(k)
        out.append(e)
    out.sort(key=lambda e: (e.get("date", ""), e.get("time", "")))
    return out


_events_cache = None
_events_cache_loaded_at = 0.0


def _events() -> list[dict]:
    """Lazy-loaded merged event list, refreshed daily."""
    global _events_cache, _events_cache_loaded_at
    now = time.time()
    if _events_cache is None or (now - _events_cache_loaded_at) > 3600:
        cached, refreshed_at = _load_cache()
        if cached and (now - refreshed_at) < CACHE_TTL_HOURS * 3600:
            external = cached
        else:
            external = _try_refresh_from_ff()
            if external:
                _save_cache(external)
        _events_cache = _merge_events(HARDCODED_EVENTS, external)
        _events_cache_loaded_at = now
    return _events_cache


def is_event_window(now: Optional[datetime] = None) -> bool:
    """Are we within the suppression window of a high-impact macro event?"""
    n = (now or datetime.now(ET)).timestamp()
    for ev in _events():
        ts = _event_to_unix(ev)
        if ts is None:
            continue
        delta_min = (n - ts) / 60.0
        if -SUPPRESS_BEFORE_MIN <= delta_min <= SUPPRESS_AFTER_MIN:
            return True
    return False


def current_or_imminent_event(now: Optional[datetime] = None) -> Optional[dict]:
    """Return the event causing suppression right now, or None."""
    n = (now or datetime.now(ET)).timestamp()
    for ev in _events():
        ts = _event_to_unix(ev)
        if ts is None:
            continue
        delta_min = (n - ts) / 60.0
        if -SUPPRESS_BEFORE_MIN <= delta_min <= SUPPRESS_AFTER_MIN:
            return {**ev, "minutes_from_event": round(delta_min, 1)}
    return None


def events_today(now: Optional[datetime] = None) -> list[dict]:
    """All high-impact events scheduled for today (ET). For pre-market plans."""
    n = now or datetime.now(ET)
    today_str = n.strftime("%Y-%m-%d")
    return [e for e in _events() if e.get("date") == today_str]


def next_event(now: Optional[datetime] = None) -> Optional[dict]:
    """Next upcoming high-impact event (any day)."""
    n = (now or datetime.now(ET)).timestamp()
    upcoming = []
    for ev in _events():
        ts = _event_to_unix(ev)
        if ts is not None and ts > n:
            upcoming.append((ts, ev))
    if not upcoming:
        return None
    upcoming.sort(key=lambda x: x[0])
    ts, ev = upcoming[0]
    return {**ev, "minutes_until": round((ts - n) / 60.0, 1)}
