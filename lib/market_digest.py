"""Lean short-term (0-3 DTE) market digest — for the 15-min Claude pulse.

Lib-only (no Flask import) so the collector can build it directly each cycle.
Mirrors the collector's own per-ticker analysis (filter_to_weekly → analyze →
detect_setups → resolve → edge grade) but produces a compact dict, not the full
ticker-page payload. Anchored on what's ACTIONABLE now on the short-term board.
"""
from __future__ import annotations

import time
from typing import Optional

from .config import current_watchlist
from .snapshots import (
    latest_snapshot, alerts_for_ticker, connect,
    snapshot_at_or_before, snapshot_at_open_today, snapshot_at_prev_close,
    snapshot_n_days_ago,
)
from .analyzer import analyze, build_multi_window
from .setups import detect_setups
from .conflict_resolver import resolve_setups
from .weekly_filter import filter_to_weekly

INDICES = ("SPY", "QQQ", "IWM")


def _history_provider(ticker: str):
    now = time.time()
    def provider(key: str):
        if key == "15m":
            return filter_to_weekly(snapshot_at_or_before(ticker, now - 15 * 60))
        if key == "1h":
            return filter_to_weekly(snapshot_at_or_before(ticker, now - 60 * 60))
        if key == "open":
            return filter_to_weekly(snapshot_at_open_today(ticker))
        if key == "prev_close":
            return filter_to_weekly(snapshot_at_prev_close(ticker))
        if key == "3d":
            return filter_to_weekly(snapshot_n_days_ago(ticker, 3))
        if key == "1w":
            return filter_to_weekly(snapshot_n_days_ago(ticker, 5))
        return None
    return provider


def _ticker_digest(ticker: str) -> Optional[dict]:
    raw = latest_snapshot(ticker)
    snap = filter_to_weekly(raw)
    if not snap or not snap.strikes:
        return None
    try:
        analysis = analyze(snap)
        multi = build_multi_window(snap, _history_provider(ticker))
        alerts = alerts_for_ticker(ticker, since_unix=time.time() - 6 * 3600)
        setups = detect_setups(analysis, multi.intraday, alerts, multi=multi)
        resolved = resolve_setups(setups, ticker=ticker)
    except Exception:
        return None

    d = {
        "ticker": ticker,
        "spot": round(snap.spot_price, 2),
        "regime": analysis.regime,
        "strength": analysis.regime_strength,
        "flip": round(analysis.gamma_flip, 2) if analysis.gamma_flip else None,
        "nearest_wall": (round(analysis.nearest_wall.strike, 2)
                         if analysis.nearest_wall else None),
        "nearest_wall_pct": (round(analysis.nearest_wall_distance_pct, 2)
                             if analysis.nearest_wall_distance_pct is not None else None),
        "conflicted": resolved.conflicted,
        "top_setup": None,
    }
    if resolved.actionable:
        s = resolved.actionable[0]
        try:
            from .edge_gate import grade as edge_grade
            g = edge_grade(s.setup_type, s.direction)
            grade_str = g.grade
        except Exception:
            grade_str = "WATCH"
        d["top_setup"] = {
            "type": s.setup_type, "dir": s.direction, "conf": s.confidence,
            "target": round(s.target_strike, 2) if s.target_strike else None,
            "edge": grade_str,
        }
    return d


def _recent_flow(since_minutes: int = 60) -> list[dict]:
    cutoff = time.time() - since_minutes * 60
    with connect() as c:
        rows = c.execute(
            """SELECT underlying, alert_name, is_call, alert_premium
               FROM flow_alerts WHERE captured_at >= ?
               ORDER BY alert_premium DESC LIMIT 10""",
            (cutoff,),
        ).fetchall()
    return [{"ticker": r["underlying"], "name": r["alert_name"],
             "dir": "call" if r["is_call"] else "put",
             "premium": r["alert_premium"]} for r in rows]


def short_term_digest(tickers: Optional[list[str]] = None) -> dict:
    """Compact 0-3 DTE board state for the pulse. ~watchlist size dict."""
    watch = tickers or current_watchlist()

    indices = {}
    for t in INDICES:
        d = _ticker_digest(t)
        if d:
            indices[t] = {"regime": d["regime"], "strength": d["strength"],
                          "spot": d["spot"], "flip": d["flip"]}

    names = []
    proven_firing = []
    for t in watch[:14]:
        d = _ticker_digest(t)
        if not d:
            continue
        names.append(d)
        ts = d.get("top_setup")
        if ts and ts.get("edge") == "PROVEN":
            proven_firing.append(f"{t} {ts['type']} {ts['dir']}")

    return {
        "as_of_unix": time.time(),
        "indices": indices,
        "watchlist": names,
        "proven_edge_firing": proven_firing,
        "recent_flow_60m": _recent_flow(60),
    }
