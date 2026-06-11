"""Process heartbeat + stale-code detection.

Each long-running process (collector, flow stream) calls start() once and
beat() each cycle. /health reads these to show liveness and — crucially —
whether the running process started BEFORE the newest source edit, meaning
it's executing stale code (the exact failure that left Vanna/edge dormant
while snapshots kept flowing).
"""
from __future__ import annotations

import json
import os
import time
from typing import Optional

from .snapshots import connect
from .config import ROOT


def start(process: str, meta: Optional[dict] = None) -> None:
    """Mark a process as freshly started (resets started_at + cycle)."""
    now = time.time()
    with connect() as c:
        c.execute(
            """INSERT OR REPLACE INTO process_heartbeat
               (process, pid, started_at, last_beat, cycle, status, meta_json)
               VALUES (?,?,?,?,?, 'started', ?)""",
            (process, os.getpid(), now, now, 0, json.dumps(meta or {})),
        )


def beat(process: str, cycle: Optional[int] = None, status: str = "ok",
         meta: Optional[dict] = None) -> None:
    """Update last_beat (and optionally cycle/status). Preserves started_at."""
    now = time.time()
    with connect() as c:
        row = c.execute(
            "SELECT started_at, cycle FROM process_heartbeat WHERE process = ?",
            (process,),
        ).fetchone()
        started = row["started_at"] if row else now
        cyc = cycle if cycle is not None else (row["cycle"] if row else 0)
        c.execute(
            """INSERT OR REPLACE INTO process_heartbeat
               (process, pid, started_at, last_beat, cycle, status, meta_json)
               VALUES (?,?,?,?,?,?,?)""",
            (process, os.getpid(), started, now, cyc, status,
             json.dumps(meta or {})),
        )


def newest_source_mtime() -> float:
    """Latest mtime across all source files. If a process started before this,
    it's running stale code."""
    latest = 0.0
    candidates = list((ROOT / "lib").glob("*.py"))
    candidates += [ROOT / "shanseeker.py", ROOT / "flow_stream.py", ROOT / "web" / "app.py"]
    for p in candidates:
        try:
            latest = max(latest, p.stat().st_mtime)
        except OSError:
            pass
    return latest


def read_all() -> list[dict]:
    """All heartbeats enriched with beat_age_sec + stale_code flag."""
    now = time.time()
    nsm = newest_source_mtime()
    with connect() as c:
        rows = c.execute("SELECT * FROM process_heartbeat").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["beat_age_sec"] = now - r["last_beat"]
        # Running code is stale if the process started before the newest edit.
        d["stale_code"] = bool(r["started_at"] < nsm)
        try:
            d["meta"] = json.loads(r["meta_json"]) if r["meta_json"] else {}
        except (ValueError, TypeError):
            d["meta"] = {}
        d.pop("meta_json", None)
        out.append(d)
    return out
