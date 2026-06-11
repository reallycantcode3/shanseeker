"""Swing-pick enrichment — earnings risk + day-trade GEX confluence.

Two layers, both pure functions of stored state:

1. **Earnings risk** — every pick already carries `earnings_days` (set by
   the scanner). We add a `risk_level`:
      'BLOCK'   — earnings ≤ EARNINGS_BLOCK_DAYS (7d default). 4-week swing
                  options through binary news is a different bet entirely.
      'WARN'    — earnings within EARNINGS_WARN_DAYS (8-21d). Visible flag.
      'OK'      — no event in window.
   The UI uses BLOCK to suppress (hide from main sections, list separately).

2. **Day-trade GEX confluence** — for each swing pick, look up the LATEST
   day-trade `snapshots` row for that ticker and any active `setup_candidates`.
   Confluence = the day-trade regime + any pending setup direction AGREES
   with the swing direction. Three levels:
      'STRONG'  — same direction, day-trade has a high-conf candidate too
      'AGREES'  — regime sign matches swing direction
      'NEUTRAL' — no day-trade signal or weak agreement
      'CONFLICTS' — day-trade regime explicitly opposes swing direction

Pulls from snapshots + setup_candidates which both update live, so this is
fresh each /swing page load.
"""
from __future__ import annotations

import logging
from typing import Optional

from .snapshots import connect

log = logging.getLogger("swing_enrichment")

# Earnings windows. Tunable.
EARNINGS_BLOCK_DAYS = 7        # hard-block within 1 week
EARNINGS_WARN_DAYS = 21        # soft-warn 8-21 days

# Day-trade candidate confidence floor — below this we don't count it
# as a confluence signal (noise).
CONFLUENCE_MIN_CANDIDATE_CONF = 70


# ───────── earnings ─────────

def earnings_risk(pick: dict) -> dict:
    """Classify earnings risk for a single pick. Returns:
       {level, reason}  where level ∈ {'OK','WARN','BLOCK'}.
    """
    days = pick.get("earnings_days")
    if days is None or days < 0:
        return {"level": "OK", "reason": ""}
    if days <= EARNINGS_BLOCK_DAYS:
        return {"level": "BLOCK",
                "reason": f"earnings in {days}d (≤{EARNINGS_BLOCK_DAYS}d cutoff)"}
    if days <= EARNINGS_WARN_DAYS:
        return {"level": "WARN",
                "reason": f"earnings in {days}d (within {EARNINGS_WARN_DAYS}d window)"}
    return {"level": "OK", "reason": ""}


# ───────── day-trade confluence ─────────

def _latest_snapshot(ticker: str) -> Optional[dict]:
    """Most recent day-trade snapshot for a ticker. Returns row dict or None."""
    with connect() as c:
        r = c.execute(
            """SELECT ticker, captured_at, spot_price, total_net_gex,
                       total_call_gex, total_put_gex
                  FROM snapshots
                 WHERE ticker = ?
                 ORDER BY captured_at DESC LIMIT 1""",
            (ticker.upper(),),
        ).fetchone()
    return dict(r) if r else None


def _active_candidates(ticker: str) -> list[dict]:
    """Pending day-trade setup_candidates for a ticker, sorted by confidence."""
    with connect() as c:
        rows = c.execute(
            """SELECT setup_type, direction, current_conf, max_conf_seen,
                       target_strike, last_seen
                  FROM setup_candidates
                 WHERE ticker = ? AND status = 'pending'
                   AND current_conf >= ?
                 ORDER BY current_conf DESC""",
            (ticker.upper(), CONFLUENCE_MIN_CANDIDATE_CONF),
        ).fetchall()
    return [dict(r) for r in rows]


def _regime_from_snapshot(snap: dict) -> Optional[str]:
    """Reduce a day-trade snapshot to a single 'positive'/'negative' regime.
    None when net_gex is missing or extremely small (in noise band)."""
    if not snap:
        return None
    ng = snap.get("total_net_gex")
    if ng is None:
        return None
    # 50M abs is the dead zone; below that GEX is too small to signal regime
    if abs(ng) < 50_000_000:
        return None
    return "positive" if ng > 0 else "negative"


def daytrade_confluence(ticker: str, swing_direction: str) -> dict:
    """Compute confluence between this swing pick and day-trade state.

    Returns:
       {
         level: 'STRONG' | 'AGREES' | 'NEUTRAL' | 'CONFLICTS',
         regime: 'positive' | 'negative' | None,
         active_setups: [...],   # day-trade candidates that agree
         reason: short human-readable explanation
       }
    """
    out = {"level": "NEUTRAL", "regime": None, "active_setups": [], "reason": ""}
    snap = _latest_snapshot(ticker)
    regime = _regime_from_snapshot(snap)
    out["regime"] = regime

    cands = _active_candidates(ticker)
    agreeing = [c for c in cands if c.get("direction") == swing_direction]
    out["active_setups"] = agreeing

    # Direction mapping for regime
    #   bullish swing wants positive (call wall magnet — sticky up)
    #   bearish swing wants negative (puts dominant — sticky down)
    regime_agrees = (
        (regime == "positive" and swing_direction == "bullish") or
        (regime == "negative" and swing_direction == "bearish")
    )
    regime_conflicts = regime is not None and not regime_agrees and regime != ""

    if agreeing and regime_agrees:
        out["level"] = "STRONG"
        out["reason"] = (
            f"day-trade regime {regime} + {len(agreeing)} pending "
            f"{swing_direction} candidate(s)"
        )
    elif agreeing:
        out["level"] = "AGREES"
        out["reason"] = f"{len(agreeing)} pending {swing_direction} candidate(s) on day-trade"
    elif regime_agrees:
        out["level"] = "AGREES"
        out["reason"] = f"day-trade regime is {regime}"
    elif regime_conflicts:
        out["level"] = "CONFLICTS"
        out["reason"] = (
            f"day-trade regime is {regime} — pulls against {swing_direction}"
        )
    else:
        out["reason"] = "no day-trade signal"
    return out


# ───────── attach to picks ─────────

def enrich_pick(pick: dict) -> dict:
    """Add earnings + confluence fields to a single pick dict (mutates +
    returns it).  Idempotent."""
    pick["earnings_risk"] = earnings_risk(pick)
    direction = pick.get("direction") or ""
    if direction in ("bullish", "bearish"):
        pick["confluence"] = daytrade_confluence(pick.get("ticker"), direction)
    else:
        pick["confluence"] = {"level": "NEUTRAL", "regime": None,
                              "active_setups": [], "reason": ""}
    return pick


def enrich_segments(segments: dict) -> dict:
    """Walk every pick in NEW/STILL/STALE and attach earnings + confluence.
    Also pulls out earnings-BLOCKED picks into their own bucket so the UI
    can show them separately without polluting the main sections."""
    if not segments:
        return segments
    blocked: list[dict] = []
    for bucket in ("new", "still_active", "stale"):
        kept: list[dict] = []
        for p in segments.get(bucket, []):
            enrich_pick(p)
            if p["earnings_risk"]["level"] == "BLOCK":
                blocked.append(p)
            else:
                kept.append(p)
        segments[bucket] = kept
    segments["earnings_blocked"] = blocked
    segments["counts"]["blocked"] = len(blocked)
    return segments


# ───────── diversity audit (for the audit task) ─────────

def setup_diversity_stats() -> list[dict]:
    """Across all historical scans, count picks per setup × direction with
    average confidence + edge ratio (from swing_outcomes if available).
    Used to answer 'why does base_breakout dominate?'"""
    import json
    with connect() as c:
        scans = c.execute(
            "SELECT picks_json FROM swing_watchlist WHERE method='swing_scan'"
        ).fetchall()
    from collections import defaultdict
    counts: dict[tuple, dict] = defaultdict(
        lambda: {"n": 0, "conf_sum": 0.0, "score_sum": 0.0}
    )
    for r in scans:
        try:
            picks = json.loads(r["picks_json"])
        except Exception:
            continue
        for p in picks:
            k = (p.get("setup"), p.get("direction"))
            if not all(k):
                continue
            counts[k]["n"] += 1
            counts[k]["conf_sum"] += float(p.get("confidence") or 0)
            counts[k]["score_sum"] += float(p.get("score") or 0)
    out = []
    for (setup, direction), d in counts.items():
        n = d["n"]
        out.append({
            "setup": setup,
            "direction": direction,
            "n": n,
            "share_pct": 0,                                        # filled below
            "avg_conf": round(d["conf_sum"] / n, 1) if n else 0,
            "avg_score": round(d["score_sum"] / n, 1) if n else 0,
        })
    total = sum(r["n"] for r in out)
    for r in out:
        r["share_pct"] = round(r["n"] / total * 100, 1) if total else 0
    out.sort(key=lambda r: -r["n"])
    return out
