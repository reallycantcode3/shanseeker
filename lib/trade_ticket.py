"""Trade Now tickets — package recent fires as actionable trade cards.

Inspired by the "TRADE NOW / ENTRY NOW" card pattern from commercial alert
tools, rebuilt on Mimir's own measured plumbing:

  BUY <TICKER> <STRIKE> C/P   ← pick_contract output stamped at fire
  $X.XX now                   ← option_premium_current (tracker refreshes
                                 every cycle for pending alerts)
  ENTRY NOW / EXTENDED        ← spot's distance from the fire entry zone
  STRONG / MODERATE / ...     ← calibrated-confidence band, labeled by what
                                 the SESSION-CAPPED data actually validated
                                 (90-94 is the proven band; 95+ measured
                                 NEGATIVE so far — labeled, not hidden)
  tags                        ← setup mechanic + aligned smart-money flow
  narrative                   ← the fire's thesis (measured language only —
                                 no "the desk's when" theater)

HONESTY CONTRACT: every field on the card must trace to a measured or live
value. Tier labels reflect session-capped validation, not enthusiasm. A
ticket is a research artifact for paper trading, not advice.

Read-only and hot-path cheap: a handful of SQLite queries, no API calls —
the live premium comes from columns the collector already maintains.
"""
from __future__ import annotations

import time
import logging
from typing import Optional

from .snapshots import connect

log = logging.getLogger("trade_ticket")

# How long a fire stays "actionable" on the rail. Session-capped data puts
# the median time-to-peak at ~91 min; a fire older than this has likely
# already made its move.
TICKET_WINDOW_MIN = 60

# Entry-zone geometry (underlying %). Mirrors the confirm-gate's stop side:
# > +0.30% past entry in trade direction = chasing (EXTENDED);
# > -0.50% against = thesis broken (ticket dropped).
ENTRY_ZONE_PCT = 0.30
INVALIDATED_PCT = 0.50

# Confidence bands, labeled by session-capped validation (2026-06-10):
#   90-94: +0.22% avg session final, edge 2.04 — the proven band
#   85-89: ~breakeven (+0.01%) — tradeable context, not conviction
#   95+:   -0.59% avg session final — saturated scores, NOT yet trustworthy
def _tier(conf: int) -> tuple[str, str]:
    if 90 <= conf <= 94:
        return "STRONG", "90-94 — the session-validated positive band"
    if conf >= 95:
        return "SATURATED", "95+ measured NEGATIVE on session data so far — treat with suspicion"
    return "MODERATE", "85-89 — breakeven band, context not conviction"


_SETUP_TAG = {
    "disp_retrace_15m": "IGNITION 15m",
    "disp_retrace_1h": "IGNITION 1h",
    "pin_magnet": "PIN MAGNET",
    "failed_break": "FAILED BREAK",
    "wall_rejection": "WALL REJECT",
    "gamma_squeeze": "GAMMA SQUEEZE",
    "level_rejection": "LEVEL REJECT",
    "neg_gex_reversal": "NEG-GEX REVERSAL",
    "flip_proximity": "FLIP",
}


def _smart_money(c, ticker: str, direction: str, since: float) -> Optional[str]:
    """Aligned institutional flow in the lookback — Bullflow mega/grenade
    alerts whose call/put side matches the trade direction."""
    want_call = 1 if direction == "bullish" else 0
    row = c.execute(
        """SELECT COUNT(*) AS n, SUM(alert_premium) AS prem,
                  SUM(CASE WHEN alert_type LIKE '%grenade%' OR alert_name LIKE '%grenade%'
                       THEN 1 ELSE 0 END) AS grenades
             FROM flow_alerts
            WHERE underlying = ? AND is_call = ? AND captured_at >= ?
              AND alert_premium >= 500000""",
        (ticker.upper(), want_call, since),
    ).fetchone()
    if not row or not row["n"]:
        return None
    prem_m = (row["prem"] or 0) / 1e6
    tag = f"SMART MONEY ${prem_m:.1f}M"
    if row["grenades"]:
        tag += f" 💥{row['grenades']}"
    return tag


def _ai_verdict(c, ticker: str, since: float) -> Optional[dict]:
    """Most recent confluence-gate verdict for this ticker, if one ran."""
    row = c.execute(
        """SELECT meta_json, created_at FROM ai_notes
            WHERE kind = 'confluence_gate' AND ticker = ? AND created_at >= ?
            ORDER BY created_at DESC LIMIT 1""",
        (ticker.upper(), since),
    ).fetchone()
    if not row:
        return None
    try:
        import json
        meta = json.loads(row["meta_json"] or "{}")
        v = meta.get("verdict")
        if v:
            return {"verdict": v, "confidence": meta.get("confidence")}
    except Exception:
        pass
    return None


def build_tickets(window_min: int = TICKET_WINDOW_MIN, limit: int = 8) -> list[dict]:
    """Assemble Trade Now cards from recent directional fires.

    Inclusion: fired within the window, calibrated conf >= 85, directional
    (bullish/bearish), still pending, has a stamped contract. Exclusion:
    spot has moved > INVALIDATED_PCT against the thesis since fire.
    """
    now = time.time()
    since = now - window_min * 60
    out: list[dict] = []
    with connect() as c:
        rows = c.execute(
            """SELECT * FROM alerts_log
                WHERE fired_at >= ? AND status = 'pending'
                  AND confidence >= 85
                  AND COALESCE(visibility, 'shown') = 'shown'   -- 2026-12-01: quiet signals never become tickets
                  AND direction IN ('bullish','bearish')
                  AND option_symbol_at_fire IS NOT NULL
                ORDER BY fired_at DESC LIMIT ?""",
            (since, limit * 3),   # over-fetch; filters below trim
        ).fetchall()

        for r in rows:
            entry = r["entry_spot"] or 0
            spot = r["current_spot"] or entry
            if entry <= 0:
                continue
            move = (spot - entry) / entry * 100
            fav = move if r["direction"] == "bullish" else -move

            if fav <= -INVALIDATED_PCT:
                continue   # thesis broken — not a "trade now"
            entry_state = "ENTRY NOW" if fav <= ENTRY_ZONE_PCT else "EXTENDED"

            is_call = bool(r["option_is_call_at_fire"])
            premium_now = r["option_premium_current"] or r["option_premium_at_fire"]
            premium_age = (now - (r["option_premium_last_checked"] or r["fired_at"])) / 60
            tier, tier_note = _tier(int(r["confidence"] or 0))

            # Follow-play P&L: peak (what management captures) vs now (what
            # "forgetting" leaves). The 40-print study found held-to-now
            # surrenders ~82% of peak — so surface both on the card.
            entry_prem = r["option_premium_at_fire"]
            peak_prem = r["option_premium_peak"]
            play_now_pct = (((premium_now - entry_prem) / entry_prem * 100)
                            if entry_prem and premium_now else None)
            play_peak_pct = (((peak_prem - entry_prem) / entry_prem * 100)
                             if entry_prem and peak_prem else None)

            tags = []
            st_tag = _SETUP_TAG.get(r["setup_type"])
            if st_tag:
                tags.append(st_tag)
            sm = _smart_money(c, r["ticker"], r["direction"], now - 90 * 60)
            if sm:
                tags.append(sm)

            ai = _ai_verdict(c, r["ticker"], r["fired_at"] - 120)

            stop_pct = INVALIDATED_PCT if r["direction"] == "bullish" else -INVALIDATED_PCT
            out.append({
                "alert_id": r["id"],
                "ticker": r["ticker"],
                "action": "BUY",
                "side": "CALL" if is_call else "PUT",
                "strike": r["option_strike_at_fire"],
                "dte": r["option_dte_at_fire"],
                "symbol": r["option_symbol_at_fire"],
                "premium_now": premium_now,
                "premium_age_min": round(premium_age, 1),
                "premium_source": r["option_premium_source"],
                "play_now_pct": round(play_now_pct) if play_now_pct is not None else None,
                "play_peak_pct": round(play_peak_pct) if play_peak_pct is not None else None,
                "entry_state": entry_state,
                "tier": tier,
                "tier_note": tier_note,
                "confidence": r["confidence"],
                "direction": r["direction"],
                "setup_type": r["setup_type"],
                "tags": tags,
                "ai": ai,
                "thesis": (r["thesis"] or "")[:140],
                "fired_at": r["fired_at"],
                "age_min": round((now - r["fired_at"]) / 60),
                "entry_spot": entry,
                "spot_now": spot,
                "target": r["target_strike"],
                "stop_underlying": round(entry * (1 - stop_pct / 100), 2),
                "horizon": r["horizon"],
            })
            if len(out) >= limit:
                break
    return out
