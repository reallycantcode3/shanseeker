"""Swing-pick segmentation + edge-grade enrichment.

Given a freshly-loaded scan report, classify every pick into one of three
buckets so the /swing page can surface what's actionable today vs. what's
already aged out:

    NEW          — first time this (ticker, setup, direction) appears
                   in the last 7 scans. Top of the page.
    STILL_ACTIVE — repeated pick AND current price is still inside the
                   entry zone. Worth tracking — the call hasn't aged out.
    STALE        — repeated pick BUT current price is past the entry zone
                   by more than STALE_PCT_BEYOND. The window closed.

Also enriches each pick with the EDGE grade (PROVEN / WATCH / SUPPRESSED)
from the swing_outcomes rollup so the user sees per-pick discipline:
high-conviction-but-suppressed-bucket calls get a clear visual demerit.

Pure functions over data — no DB writes here. Pulls history from
swing_watchlist + swing_outcomes; reads current spot via yfinance.
"""
from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timedelta
from typing import Optional

from .snapshots import connect
from .swing_outcomes import bucket_stats

log = logging.getLogger("swing_segments")

# Lookback for "have we called this before?" — scanner runs every 1-2 days,
# so 7 calendar days catches 3-7 prior scans. Wider than that and stale
# repeats from regime-shifted prior weeks pollute the NEW bucket.
SEGMENT_LOOKBACK_DAYS = 7

# How far past the entry zone counts as "missed window". 2% is generous —
# stocks fluctuate within entry bands intraday; >2% sustained means we'd
# be chasing.
STALE_PCT_BEYOND = 2.0

# Edge gate thresholds. Aligned with day-trade governor pattern.
# Two paths to PROVEN (refined 2026-06-08): the original hit-rate × edge AND,
# OR a "high payoff" path where a strong MFE/MAE ratio alone proves edge
# even with mediocre hit-rate. Catches the trend_continuation bullish case
# (36% hit but 1.87 edge — winners 2× the size of losers; positive EV).
EDGE_MIN_N = 5                       # below this n, grade is WATCH regardless
EDGE_PROVEN_HIT_RATE = 0.45          # path A: hit_rate ≥ this AND
EDGE_PROVEN_EDGE_RATIO = 1.20        #         edge_ratio ≥ this
EDGE_PROVEN_HIGH_PAYOFF_RATIO = 1.70  # path B: edge_ratio alone ≥ this → PROVEN
EDGE_SUPPRESSED_EDGE_RATIO = 0.70


def _prior_call_dates_by_key() -> dict[tuple, list[str]]:
    """Build map: (ticker, setup, direction) → [scan_date, ...] sorted asc.
    Only includes scans within SEGMENT_LOOKBACK_DAYS of today.
    """
    cutoff = (datetime.now() - timedelta(days=SEGMENT_LOOKBACK_DAYS)).strftime("%Y-%m-%d")
    out: dict[tuple, list[str]] = {}
    with connect() as c:
        rows = c.execute(
            "SELECT date_str, picks_json FROM swing_watchlist "
            "WHERE method='swing_scan' AND date_str >= ? "
            "ORDER BY date_str ASC",
            (cutoff,),
        ).fetchall()
    for r in rows:
        try:
            picks = json.loads(r["picks_json"])
        except Exception:
            continue
        for p in picks:
            key = (p.get("ticker"), p.get("setup"), p.get("direction"))
            if not all(key):
                continue
            out.setdefault(key, []).append(r["date_str"])
    return out


def _yf_current_spot(ticker: str) -> Optional[float]:
    """Best-effort current spot. Returns None on any failure — caller decides if
    absence makes a pick STILL or STALE.
    2026-12-15: was yfinance, which started returning NaN (cards showed 'drift +nan%');
    Yahoo is off-limits anyway. Now InsightSentry via lib.live_quote. Name kept for callers."""
    try:
        from .live_quote import get_live_quote
        q = get_live_quote(ticker)
        px = float(q.price) if q and q.price is not None else None
        return px if px is not None and math.isfinite(px) and px > 0 else None
    except Exception as e:
        log.debug("spot fetch failed for %s: %s", ticker, e)
        return None


def _classify(pick: dict, prior_dates: list[str], current_spot: Optional[float],
               today: str) -> str:
    """Return 'NEW', 'STILL_ACTIVE', or 'STALE' for a single pick."""
    # NEW: no prior call in the lookback window (the current scan day doesn't
    # count as 'prior' — filter today out of prior_dates)
    earlier = [d for d in prior_dates if d != today]
    if not earlier:
        return "NEW"

    # Stale check requires a current price + entry zone
    if current_spot is None:
        return "STILL_ACTIVE"
    entry_low = pick.get("entry_low") or 0
    entry_high = pick.get("entry_high") or 0
    direction = pick.get("direction")
    if not (entry_low and entry_high and direction):
        return "STILL_ACTIVE"

    # For bullish: stale = price ran above entry_high × (1 + STALE_PCT_BEYOND/100)
    # For bearish: stale = price ran below entry_low × (1 - STALE_PCT_BEYOND/100)
    if direction == "bullish":
        threshold = entry_high * (1 + STALE_PCT_BEYOND / 100)
        if current_spot > threshold:
            return "STALE"
    else:
        threshold = entry_low * (1 - STALE_PCT_BEYOND / 100)
        if current_spot < threshold:
            return "STALE"
    return "STILL_ACTIVE"


def _edge_grade(bucket: dict) -> tuple[str, str]:
    """Wilson-style discipline grade for one (setup, direction) bucket.
    Returns (grade, reason)."""
    n = bucket["n"]
    if n < EDGE_MIN_N:
        return "WATCH", f"n={n} (need ≥{EDGE_MIN_N})"
    hit_rate = bucket["hit_rate"]
    edge = bucket["edge_ratio"]
    # Path A: solid hit-rate + acceptable payoff
    if hit_rate >= EDGE_PROVEN_HIT_RATE and edge >= EDGE_PROVEN_EDGE_RATIO:
        return "PROVEN", f"hit {hit_rate*100:.0f}% · MFE/MAE {edge:.2f} (n={n})"
    # Path B: high-payoff route — even low hit-rate is fine if winners are big
    if edge >= EDGE_PROVEN_HIGH_PAYOFF_RATIO:
        return "PROVEN", f"high payoff · MFE/MAE {edge:.2f} (hit {hit_rate*100:.0f}%, n={n})"
    if edge <= EDGE_SUPPRESSED_EDGE_RATIO:
        return "SUPPRESSED", f"MFE/MAE {edge:.2f} ≤ {EDGE_SUPPRESSED_EDGE_RATIO} (n={n})"
    return "WATCH", f"hit {hit_rate*100:.0f}% · MFE/MAE {edge:.2f} (n={n})"


def edge_grades() -> dict[tuple, dict]:
    """Map (setup, direction) → {grade, reason, ...stats} from outcomes."""
    out: dict[tuple, dict] = {}
    for b in bucket_stats():
        grade, reason = _edge_grade(b)
        key = (b["setup"], b["direction"])
        out[key] = {**b, "grade": grade, "reason": reason}
    return out


def segment_scan(report: dict) -> dict:
    """Take a swing scan report (with .picks) and split into NEW / STILL / STALE
    sections, each enriched with edge grade + current price + drift.

    Returns:
      {
        "today": "YYYY-MM-DD",
        "new":          [pick, ...],
        "still_active": [pick, ...],
        "stale":        [pick, ...],
        "edge_grades":  { (setup,dir): {grade, reason, n, ...}, ... },
        "counts": {"new": N, "still": N, "stale": N, "total": N},
      }
    """
    if not report or not report.get("picks"):
        return {"today": None, "new": [], "still_active": [], "stale": [],
                "edge_grades": {}, "counts": {"new": 0, "still": 0, "stale": 0, "total": 0}}

    today = report.get("date_str") or datetime.now().strftime("%Y-%m-%d")
    prior_map = _prior_call_dates_by_key()
    grades = edge_grades()

    # Pre-fetch current spots in one pass — yf calls are slow
    tickers = sorted({p.get("ticker") for p in report["picks"] if p.get("ticker")})
    spot_map = {t: _yf_current_spot(t) for t in tickers}

    new_b: list[dict] = []
    still_b: list[dict] = []
    stale_b: list[dict] = []

    from types import SimpleNamespace
    from .swing_setups import levels_sane
    for p in report["picks"]:
        # 2026-12-15: hide stored picks with untradeable levels (scans before the
        # detect_swing_setups filter, e.g. NOW disp_coil_w with targets below $0).
        if p.get("setup") and not levels_sane(SimpleNamespace(
                direction=p.get("direction"), entry_zone_low=p.get("entry_low"),
                entry_zone_high=p.get("entry_high"), target_1=p.get("target_1"),
                target_2=p.get("target_2"), stop=p.get("stop"))):
            continue
        key = (p.get("ticker"), p.get("setup"), p.get("direction"))
        prior_dates = prior_map.get(key, [])
        current = spot_map.get(p.get("ticker"))
        seg = _classify(p, prior_dates, current, today)

        # Enrich
        p_out = dict(p)
        p_out["segment"] = seg
        p_out["current_spot"] = current
        p_out["prior_calls"] = max(0, len([d for d in prior_dates if d != today]))
        p_out["first_called_date"] = prior_dates[0] if prior_dates else today

        # Drift % from entry midpoint
        if current and p.get("entry_low") and p.get("entry_high"):
            entry_mid = (p["entry_low"] + p["entry_high"]) / 2
            drift = (current - entry_mid) / entry_mid * 100
            if p.get("direction") == "bearish":
                drift = -drift  # show "favorable for bearish call" as positive
            p_out["drift_pct"] = round(drift, 2)
        else:
            p_out["drift_pct"] = None

        # Edge grade attachment
        eg = grades.get((p.get("setup"), p.get("direction")))
        if eg:
            p_out["edge_grade"] = eg["grade"]
            p_out["edge_reason"] = eg["reason"]
            p_out["edge_n"] = eg["n"]
            p_out["edge_ratio"] = eg["edge_ratio"]
        else:
            p_out["edge_grade"] = "WATCH"
            p_out["edge_reason"] = "no outcomes yet"
            p_out["edge_n"] = 0
            p_out["edge_ratio"] = 0

        if seg == "NEW":
            new_b.append(p_out)
        elif seg == "STILL_ACTIVE":
            still_b.append(p_out)
        else:
            stale_b.append(p_out)

    return {
        "today": today,
        "new": new_b,
        "still_active": still_b,
        "stale": stale_b,
        "edge_grades": {f"{k[0]}|{k[1]}": v for k, v in grades.items()},
        "counts": {
            "new": len(new_b), "still": len(still_b),
            "stale": len(stale_b), "total": len(report["picks"]),
        },
    }
