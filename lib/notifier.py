"""Discord webhook notifier for live signals.

Sends formatted alerts to Discord webhooks when:
  - A new setup fires (alerts_log INSERT)
  - A MEGA/grenade flow alert lands (alert_journal INSERT)
  - An intraday displacement is APPROACHING the 50% level
  - An intraday displacement TRIGGERS (return-to-50%)

Two routing tiers, configured by env var:
  DISCORD_WEBHOOK_FIREHOSE — every fire, your eyes only (the personal channel)
  DISCORD_WEBHOOK_PROVEN   — only PROVEN-edge fires, friend-safe channel

Both are optional. If a webhook is unset, that channel silently no-ops.

Failure is non-blocking: a 5xx from Discord or a network error logs a warning
and returns. Never breaks the collector.

Dedup: an in-memory LRU keyed by (channel, event_key) suppresses repeats within
DEDUP_TTL_SEC. The alerts_log itself already de-dupes within 4h via its own
INSERT logic — this in-memory layer just guards the approaching-displacement
channel which doesn't go through alerts_log.
"""
from __future__ import annotations

import json
import logging
import os
import time
from collections import OrderedDict
from typing import Optional

import requests

log = logging.getLogger("notifier")

WEBHOOK_FIREHOSE = os.getenv("DISCORD_WEBHOOK_FIREHOSE", "").strip()
WEBHOOK_PROVEN = os.getenv("DISCORD_WEBHOOK_PROVEN", "").strip()

# If the two channels are set to the SAME URL (user has only one Discord channel),
# silently dedupe so a PROVEN-grade fire doesn't get posted twice. The firehose
# carries everything anyway; the proven channel only matters when it's a
# separately-subscribed friend-safe channel.
_SAME_CHANNEL = bool(WEBHOOK_FIREHOSE) and WEBHOOK_FIREHOSE == WEBHOOK_PROVEN
if _SAME_CHANNEL:
    WEBHOOK_PROVEN = ""

# Some setups currently fire >1 cycle in a row even for the same trade. The
# alerts_log dedup_hours covers most repeats; this is a belt-and-suspenders.
DEDUP_TTL_SEC = 300
_dedup: "OrderedDict[tuple, float]" = OrderedDict()
_DEDUP_MAX = 500

# Discord embed colors (decimal)
COLOR_BULLISH = 0x78e68c       # green
COLOR_BEARISH = 0xff6464       # red
COLOR_PROVEN = 0xf0c060        # gold (proven-edge)
COLOR_FLOW = 0x9d80ff          # violet (institutional flow)
COLOR_APPROACH = 0xe0a52b      # amber (approaching)

REQUEST_TIMEOUT = 4.0          # seconds; Discord webhooks usually answer fast


def is_enabled() -> bool:
    """True if either webhook is configured."""
    return bool(WEBHOOK_FIREHOSE or WEBHOOK_PROVEN)


def _dedup_check(channel: str, key: tuple) -> bool:
    """Return True if this (channel, key) was seen in the last DEDUP_TTL_SEC.
    Side effect: records the key. Also evicts old entries when oversized."""
    now = time.time()
    full = (channel, key)
    last = _dedup.get(full)
    if last is not None and (now - last) < DEDUP_TTL_SEC:
        return True
    _dedup[full] = now
    _dedup.move_to_end(full)
    while len(_dedup) > _DEDUP_MAX:
        _dedup.popitem(last=False)
    return False


def _post(webhook: str, payload: dict) -> bool:
    """POST to a Discord webhook. Returns True on success, False otherwise.
    Never raises — failure is logged but absorbed."""
    if not webhook:
        return False
    try:
        r = requests.post(webhook, json=payload, timeout=REQUEST_TIMEOUT)
        if r.status_code in (200, 204):
            return True
        # 429 rate-limited: retry-after header in body
        if r.status_code == 429:
            try:
                wait = float(r.json().get("retry_after", 1.0))
            except Exception:
                wait = 1.0
            log.warning("notifier: rate-limited, sleeping %.1fs", wait)
            time.sleep(min(wait, 5.0))
            r = requests.post(webhook, json=payload, timeout=REQUEST_TIMEOUT)
            return r.status_code in (200, 204)
        log.warning("notifier: webhook returned %s: %s", r.status_code, r.text[:200])
        return False
    except requests.RequestException as e:
        log.warning("notifier: webhook failed: %s", e)
        return False


# ---------- formatters ----------

def _setup_embed(*, ticker: str, setup_type: str, direction: str,
                  confidence: int, target_strike: Optional[float],
                  entry_spot: float, thesis: str,
                  edge_grade: Optional[str] = None,
                  edge_expectancy: Optional[float] = None,
                  edge_n: Optional[int] = None,
                  edge_win_rate: Optional[float] = None,
                  reasons: Optional[list] = None,
                  horizon: str = "0dte",
                  alert_id: Optional[int] = None) -> dict:
    # A7 (2026-12-01): no PROVEN / edge label. The grade was computed on
    # underlying target touches each detector set itself (circular) and
    # contradicted the +20% contract win definition.
    edge_grade = edge_n = edge_win_rate = None
    arrow = "▲" if direction == "bullish" else "▼"
    color = COLOR_PROVEN if edge_grade == "PROVEN" else (
        COLOR_BULLISH if direction == "bullish" else COLOR_BEARISH)
    grade_tag = ""
    if edge_grade == "PROVEN":
        grade_tag = " [PROVEN ✓]"
    elif edge_grade == "WATCH":
        grade_tag = " [WATCH]"
    elif edge_grade == "SUPPRESSED":
        grade_tag = " [SUPPRESSED]"

    id_tag = f" #{alert_id}" if alert_id else ""
    title = f"{arrow} {ticker} {setup_type.replace('_', ' ')}{id_tag}{grade_tag}"
    desc = thesis or ""

    fields = [
        {"name": "Direction", "value": direction.title(), "inline": True},
        {"name": "Confidence", "value": str(confidence), "inline": True},
        {"name": "Horizon", "value": horizon, "inline": True},
        {"name": "Entry (spot)", "value": f"${entry_spot:.2f}", "inline": True},
    ]
    if target_strike:
        fields.append({"name": "Target strike", "value": f"${target_strike:.2f}", "inline": True})
    if edge_grade:
        edge_line = edge_grade
        if edge_n is not None and edge_win_rate is not None:
            edge_line = f"{edge_grade} · n={edge_n} · {edge_win_rate*100:.0f}% wr"
        fields.append({"name": "Edge", "value": edge_line, "inline": True})

    if reasons:
        snippet = " · ".join(reasons[:3])[:1024]
        fields.append({"name": "Why", "value": snippet, "inline": False})

    return {
        "title": title[:256],
        "description": desc[:2000] if desc else None,
        "color": color,
        "fields": fields,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "footer": {"text": "ShanSeeker · not financial advice · forward-tracked"},
    }


def _flow_embed(*, underlying: str, tier: str, is_call: bool,
                 strike: float, dte: Optional[int], premium: float,
                 alert_name: str, gex_agreement: Optional[str]) -> dict:
    direction = "CALL" if is_call else "PUT"
    arrow = "▲" if is_call else "▼"
    tier_icon = "💥" if tier == "mega" else "🎯"
    title = f"{tier_icon} {tier.upper()}: {underlying} ${strike:.2f} {direction}"
    desc_parts = []
    if dte is not None:
        desc_parts.append(f"{dte}DTE")
    desc_parts.append(f"${premium:,.0f} premium")
    if gex_agreement:
        desc_parts.append(f"GEX {gex_agreement}")
    if alert_name:
        desc_parts.append(alert_name)

    return {
        "title": title[:256],
        "description": " · ".join(desc_parts),
        "color": COLOR_FLOW,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "footer": {"text": f"{arrow} {direction} flow · institutional"},
    }


def _approach_embed(*, ticker: str, setup_type: str, direction: str,
                    spot: float, fifty_pct: float,
                    zone_bottom: float, zone_top: float,
                    body_mult: float, vol_ratio: float) -> dict:
    arrow = "▲" if direction == "bullish" else "▼"
    tf = "15m" if setup_type.endswith("_15m") else "1h"
    title = f"⏳ APPROACHING — {ticker} {tf} {direction}"
    pct_away = abs(spot - fifty_pct) / fifty_pct * 100
    desc = (f"{arrow} Spot ${spot:.2f} approaching 50% magnet at ${fifty_pct:.2f} "
            f"({pct_away:.2f}% away)")
    return {
        "title": title[:256],
        "description": desc,
        "color": COLOR_APPROACH,
        "fields": [
            {"name": "Zone", "value": f"${zone_bottom:.2f}–${zone_top:.2f}", "inline": True},
            {"name": "Body", "value": f"{body_mult:.1f}× avg", "inline": True},
            {"name": "Vol", "value": f"{vol_ratio:.1f}× avg", "inline": True},
        ],
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "footer": {"text": "ShanSeeker · pre-trigger heads-up"},
    }


# ---------- public API (called from collector + flow_stream) ----------

def notify_setup_fire(*, ticker: str, setup_type: str, direction: str,
                       confidence: int, target_strike: Optional[float],
                       entry_spot: float, thesis: str,
                       reasons: Optional[list] = None,
                       horizon: str = "0dte",
                       alert_id: Optional[int] = None) -> None:
    """Route a fired setup to the right Discord channel(s).

    - Firehose: always notified (every fire — your eyes only)
    - Proven: only when edge_gate.grade returns PROVEN

    Safe to call without webhooks configured (no-ops).
    """
    if not is_enabled():
        return

    # In-memory dedupe (alerts_log dedup_hours=4 also protects us; this is belt+suspenders)
    key = (setup_type, direction, ticker, round(target_strike or 0.0, 2))
    if _dedup_check("setup_fire", key):
        return

    # Look up edge grade for routing + display
    try:
        from .edge_gate import grade as edge_grade_fn
        g = edge_grade_fn(setup_type, direction)
        edge_grade = g.grade
        edge_expectancy = g.expectancy
        edge_n = g.n
        edge_win_rate = g.win_rate
    except Exception:
        edge_grade, edge_expectancy, edge_n, edge_win_rate = None, None, None, None

    embed = _setup_embed(
        ticker=ticker, setup_type=setup_type, direction=direction,
        confidence=confidence, target_strike=target_strike,
        entry_spot=entry_spot, thesis=thesis,
        edge_grade=edge_grade, edge_expectancy=edge_expectancy,
        edge_n=edge_n, edge_win_rate=edge_win_rate,
        reasons=reasons, horizon=horizon, alert_id=alert_id,
    )
    payload = {"embeds": [embed]}

    # Firehose: always
    if WEBHOOK_FIREHOSE:
        _post(WEBHOOK_FIREHOSE, payload)

    # Proven channel: only PROVEN-grade
    if False and WEBHOOK_PROVEN and edge_grade == "PROVEN":  # A7: proven channel off
        _post(WEBHOOK_PROVEN, payload)


def notify_setup_watching(*, ticker: str, setup_type: str, direction: str,
                            confidence: int, target_strike: Optional[float],
                            entry_spot: float, thesis: str = "",
                            horizon: str = "0dte") -> None:
    """Push a "👀 WATCHING" Discord ping when a high-conf candidate is first seen.

    This bridges the gap between sidebar detection (what ShanSeeker SEES) and the
    fire-to-alerts_log event (what ShanSeeker COMMITS). Without this, users see UI
    sidebar entries with no corresponding Discord ping until/unless the
    confirm-gate eventually passes.

    Routed to firehose only. Same dedup window as setup_fire so we don't
    re-ping the same (ticker, setup, direction) every cycle.
    """
    if not WEBHOOK_FIREHOSE:
        return
    key = (setup_type, direction, ticker, round(target_strike or 0.0, 2))
    if _dedup_check("setup_watching", key):
        return

    arrow = "▲" if direction == "bullish" else "▼"
    color = COLOR_BULLISH if direction == "bullish" else COLOR_BEARISH
    title = f"👀 WATCHING — {arrow} {ticker} {setup_type.replace('_', ' ')}"

    fields = [
        {"name": "Direction", "value": direction.title(), "inline": True},
        {"name": "Confidence", "value": str(confidence), "inline": True},
        {"name": "Horizon", "value": horizon, "inline": True},
        {"name": "Spot", "value": f"${entry_spot:.2f}", "inline": True},
    ]
    if target_strike:
        fields.append({"name": "Target", "value": f"${target_strike:.2f}", "inline": True})

    embed = {
        "title": title[:256],
        "description": (thesis or "")[:1500],
        "color": color,
        "fields": fields,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "footer": {"text": "ShanSeeker · candidate observed · awaiting confirm-gate"},
    }
    _post(WEBHOOK_FIREHOSE, {"embeds": [embed]})


def notify_flow_alert(*, underlying: str, tier: str, is_call: bool,
                       strike: float, dte: Optional[int], premium: float,
                       alert_name: str = "",
                       gex_agreement: Optional[str] = None) -> None:
    """Push grenade-tier flow alerts to the firehose channel.
    Per Shan 2026-06-03: MEGA tier flow is excluded from Discord (too noisy /
    not actionable as a trade signal); grenade kept because it's the more
    actionable institutional flow tier. Proven channel never sees flow at all."""
    if not is_enabled() or tier != "grenade":
        return
    key = (tier, underlying, is_call, round(strike, 2))
    if _dedup_check("flow_alert", key):
        return
    embed = _flow_embed(underlying=underlying, tier=tier, is_call=is_call,
                         strike=strike, dte=dte, premium=premium,
                         alert_name=alert_name, gex_agreement=gex_agreement)
    if WEBHOOK_FIREHOSE:
        _post(WEBHOOK_FIREHOSE, {"embeds": [embed]})


def notify_approaching_displacement(*, ticker: str, setup_type: str,
                                     direction: str, spot: float,
                                     fifty_pct: float, zone_bottom: float,
                                     zone_top: float, body_mult: float,
                                     vol_ratio: float) -> None:
    """Heads-up that spot is approaching a displacement 50% magnet.
    Firehose only — too noisy for the friend channel."""
    if not WEBHOOK_FIREHOSE:
        return
    key = (setup_type, direction, ticker, round(fifty_pct, 2))
    if _dedup_check("approach", key):
        return
    embed = _approach_embed(
        ticker=ticker, setup_type=setup_type, direction=direction,
        spot=spot, fifty_pct=fifty_pct,
        zone_bottom=zone_bottom, zone_top=zone_top,
        body_mult=body_mult, vol_ratio=vol_ratio,
    )
    _post(WEBHOOK_FIREHOSE, {"embeds": [embed]})


def _mimir_paper_for_alert(alert: dict) -> Optional[dict]:
    """Look up ShanSeeker's open auto-paper position matching this alert.
    Returns {entry, current, pnl_pct, pnl_dollars, contracts, strike, is_call}
    or None if no matching open position.
    """
    ticker = (alert.get("ticker") or "").upper()
    direction = alert.get("direction")
    if not ticker or not direction:
        return None
    try:
        from .snapshots import connect as _connect
        with _connect() as c:
            row = c.execute(
                """SELECT entry_premium, contracts, unrealized_pnl, peak_premium,
                          strike, is_call
                   FROM paper_positions
                   WHERE underlying = ? AND direction = ?
                   AND trigger_source = 'setup_high_conf'
                   AND status IN ('open','partial_t1')
                   ORDER BY opened_at DESC LIMIT 1""",
                (ticker, direction),
            ).fetchone()
        if not row:
            return None
        entry = row["entry_premium"] or 0
        contracts = row["contracts"] or 1
        unrl = row["unrealized_pnl"]
        current = None
        if unrl is not None and entry > 0 and contracts:
            current = entry + (unrl / (contracts * 100))
        if current is None:
            current = row["peak_premium"] or entry
        pnl_pct = ((current - entry) / entry * 100) if entry > 0 else 0
        pnl_dollars = (current - entry) * 100 * contracts
        return {
            "entry": entry, "current": current,
            "pnl_pct": pnl_pct, "pnl_dollars": pnl_dollars,
            "contracts": contracts, "strike": row["strike"],
            "is_call": bool(row["is_call"]),
        }
    except Exception:
        return None


def notify_user_state_change(*, alert: dict, new_user_state: str,
                               prev_user_state: Optional[str] = None,
                               price: Optional[float] = None) -> None:
    """Fire a Discord ping when the trader manually transitions an alert's user_state.

    Triggered from the UI button click in /api/alerts/<id>/state. Covers:
      - watching (👀)
      - entered (✅ ShanSeeker entered)
      - partial (💰 Took T1)
      - closed (🏁 Closed)
    """
    if not WEBHOOK_FIREHOSE:
        return
    icon_map = {
        "watching": ("👀", 0x9d80ff, "SHANSEEKER WATCHING"),
        "entered":  ("✅", 0x78e68c, "SHANSEEKER ENTERED"),
        "partial":  ("💰", 0xe0a52b, "TOOK T1 — PARTIAL"),
        "closed":   ("🏁", 0x8a92a4, "POSITION CLOSED"),
    }
    if new_user_state not in icon_map:
        return
    icon, color, label = icon_map[new_user_state]
    arrow = "▲" if alert.get("direction") == "bullish" else "▼"
    aid = alert.get("id")
    id_tag = f" #{aid}" if aid else ""
    title = (f"{icon} {label} — {arrow} {alert.get('ticker','?')} "
             f"{(alert.get('setup_type') or '').replace('_',' ')}{id_tag}")

    fields = [
        {"name": "Direction", "value": (alert.get("direction") or "?").title(), "inline": True},
    ]
    if price is not None and price > 0:
        # Per Shan: contract value tracking starts at ShanSeeker entry, not watching
        field_label = "Entry price" if new_user_state == "entered" else (
            "T1 fill" if new_user_state == "partial" else
            "Exit price" if new_user_state == "closed" else "Price")
        fields.append({"name": field_label, "value": f"${price:.2f}", "inline": True})

    # Show entry_spot context regardless
    entry_spot = alert.get("entry_spot")
    if entry_spot:
        fields.append({"name": "Entry (spot)", "value": f"${entry_spot:.2f}", "inline": True})
    target = alert.get("target_strike")
    if target:
        fields.append({"name": "Target", "value": f"${target:.2f}", "inline": True})

    # If ShanSeeker has a paper position on this trade, surface the contract P&L
    mp = _mimir_paper_for_alert(alert)
    if mp:
        cp = "C" if mp["is_call"] else "P"
        fields.append({"name": "ShanSeeker contract",
                        "value": f"${mp['strike']:.0f}{cp} x {mp['contracts']:g}", "inline": True})
        fields.append({"name": "Premium",
                        "value": f"${mp['entry']:.2f} → ${mp['current']:.2f}", "inline": True})
        sign = "+" if mp["pnl_dollars"] >= 0 else ""
        fields.append({"name": "ShanSeeker P&L",
                        "value": f"{sign}{mp['pnl_pct']:.1f}% ({sign}${mp['pnl_dollars']:.2f})",
                        "inline": True})

    embed = {
        "title": title[:256],
        "color": color,
        "fields": fields,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "footer": {"text": "ShanSeeker lifecycle · user action"},
    }
    _post(WEBHOOK_FIREHOSE, {"embeds": [embed]})


def notify_lifecycle_transition(*, alert: dict, prev_state: Optional[str],
                                  new_state: str, reason: Optional[str] = None) -> None:
    """Push an alert lifecycle transition to Discord. Firehose only — these are
    your personal trade-management pings, not for the friend channel.

    Bumps priority when user_state == 'entered' (you're IN the trade and the
    thesis is changing — front-row pings).
    """
    if not WEBHOOK_FIREHOSE:
        return
    user_state = (alert.get("user_state") or "untracked")
    in_trade = user_state in ("entered", "partial")

    # State -> emoji + color (matches the sidebar lifecycle pill icons)
    state_icon = {
        "looking_to_enter": "📍",
        "approaching_target": "🎯",   # "Looking to close"
        "hit_target":       "🎯",
        "invalidated":      "🛑",
        "stopped_out":      "🛑",
    }.get(new_state, "🔔")
    state_color = {
        "looking_to_enter": 0x9d80ff,
        "approaching_target": 0xe0a52b,
        "hit_target":       0x78e68c,
        "invalidated":      0xff6464,
        "stopped_out":      0xff6464,
    }.get(new_state, 0x9d80ff)

    prefix = "🚨 IN-TRADE — " if in_trade else ""
    aid = alert.get("id")
    id_tag = f" #{aid}" if aid else ""
    title = (f"{state_icon} {prefix}{alert.get('ticker','?')} "
             f"{alert.get('setup_type','?').replace('_',' ')}{id_tag} → {new_state.replace('_',' ').upper()}")

    fields = [
        {"name": "From", "value": prev_state or "—", "inline": True},
        {"name": "To", "value": new_state, "inline": True},
        {"name": "Direction", "value": (alert.get("direction") or "?").title(), "inline": True},
    ]
    entry = alert.get("entry_spot")
    target = alert.get("target_strike")
    if entry:
        fields.append({"name": "Entry (spot)", "value": f"${entry:.2f}", "inline": True})
    if target:
        fields.append({"name": "Target", "value": f"${target:.2f}", "inline": True})
    cur = alert.get("current_spot")
    if cur:
        fields.append({"name": "Spot now", "value": f"${cur:.2f}", "inline": True})
    if in_trade:
        u_entry = alert.get("entry_price_actual")
        if u_entry:
            fields.append({"name": "Your fill", "value": f"${u_entry:.2f}", "inline": True})

    # If ShanSeeker holds a paper position on this trade, include the live contract P&L.
    # Per Shan: contract value tracking starts at ShanSeeker's entry, never during the
    # watching/looking-to-enter phase. So this only appears once ShanSeeker is actually in.
    mp = _mimir_paper_for_alert(alert)
    if mp:
        cp = "C" if mp["is_call"] else "P"
        sign = "+" if mp["pnl_dollars"] >= 0 else ""
        fields.append({"name": "ShanSeeker contract",
                        "value": f"${mp['strike']:.0f}{cp} x {mp['contracts']:g}", "inline": True})
        fields.append({"name": "Premium",
                        "value": f"${mp['entry']:.2f} → ${mp['current']:.2f}", "inline": True})
        fields.append({"name": "ShanSeeker P&L",
                        "value": f"{sign}{mp['pnl_pct']:.1f}% ({sign}${mp['pnl_dollars']:.2f})",
                        "inline": True})

    desc = reason or ""
    embed = {
        "title": title[:256],
        "description": desc[:2000] if desc else None,
        "color": state_color,
        "fields": fields,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "footer": {"text": "ShanSeeker lifecycle" + (" · you're in this trade" if in_trade else "")},
    }
    # @here ping only when user is in the trade AND it's invalidated/stopped
    payload = {"embeds": [embed]}
    if in_trade and new_state in ("invalidated", "stopped_out"):
        payload["content"] = "@here heads-up — thesis broke on a position you marked as entered"

    _post(WEBHOOK_FIREHOSE, payload)


def test_webhooks() -> dict:
    """Manual smoke test — fires a small message to each configured webhook.
    Returns {channel: success_bool}. Used by the setup CLI."""
    out = {"firehose": None, "proven": None, "same_channel": _SAME_CHANNEL}
    msg = {
        "content": "👋 ShanSeeker notifier test — if you see this, the webhook works.",
    }
    if WEBHOOK_FIREHOSE:
        out["firehose"] = _post(WEBHOOK_FIREHOSE, msg)
    if WEBHOOK_PROVEN:
        out["proven"] = _post(WEBHOOK_PROVEN, msg)
    return out


# ════════════════════════════════════════════════════════════════════
# Paper-trade lifecycle notifications (added 2026-06-09)
# Every event in the auto-paper trade lifecycle pushes a Discord embed:
#
#   ai_skip     — AI confluence gate rejected the trade (silent skip)
#   ai_take     — AI gate approved + position is about to open
#   open        — paper position opened
#   t1_partial  — first target hit; sold 50%, remainder breakeven-protected
#   trail_armed — peak crossed 1.30× entry; trailing stop active
#   runner_on   — peak reached T2 → switched to runner-mode trail
#   stop_out    — current price hit effective stop (trail or hard)
#   fast_stop   — fast-collapse exit (current ≤ entry × 0.55)
#   time_stop   — adaptive time stop fired (0DTE=30m, weekly=60m)
#   early_take  — early-profit protect fired (15min+, peak ≥ 1.25× entry)
#
# Dedup happens per (alert_id, event) so a single trade can't spam the
# same event twice. Trade-watching (the alert fire itself) is handled by
# the existing notify_setup_fire path, so we don't duplicate it here.
# ════════════════════════════════════════════════════════════════════

PAPER_EVENT_META = {
    "ai_skip":     ("🛑", 0x8a92a4, "AI GATE — SKIP"),
    "ai_wait":     ("⏸️", 0xe0a52b, "AI GATE — WAIT"),
    "ai_take":     ("🤖", 0x9d80ff, "AI GATE — TAKE"),
    "open":        ("✅", 0x78e68c, "PAPER OPENED"),
    "t1_partial":  ("💰", 0xe0a52b, "T1 PARTIAL — sold ½, runner BE"),
    "trail_armed": ("📈", 0x9d80ff, "TRAILING STOP ARMED"),
    "runner_on":   ("🏃", 0xf0c060, "RUNNER MODE — T2 reached"),
    "stop_out":    ("🛑", 0xff6464, "STOPPED OUT"),
    "fast_stop":   ("⚡", 0xff6464, "FAST COLLAPSE — bailed"),
    "time_stop":   ("⏱️", 0x8a92a4, "TIME STOP — closed at peak×0.80"),
    "early_take":  ("🎯", 0x78e68c, "EARLY PROFIT — took quick win"),
}


def notify_paper_event(*, event: str, ticker: str, direction: str,
                        setup_type: Optional[str] = None,
                        symbol: Optional[str] = None,
                        position_id: Optional[int] = None,
                        alert_id: Optional[int] = None,
                        entry_premium: Optional[float] = None,
                        current_premium: Optional[float] = None,
                        peak_premium: Optional[float] = None,
                        effective_stop: Optional[float] = None,
                        target_1: Optional[float] = None,
                        target_2: Optional[float] = None,
                        contracts: Optional[float] = None,
                        cost_basis: Optional[float] = None,
                        realized_pnl: Optional[float] = None,
                        confidence: Optional[float] = None,
                        ai_confidence: Optional[float] = None,
                        ai_reason: Optional[str] = None,
                        reason: Optional[str] = None,
                        ) -> bool:
    """Push a single paper-trade lifecycle event to Discord. Best-effort —
    NEVER raises (a webhook outage must never disable trading).

    Returns True if at least one webhook was hit, False otherwise.
    """
    if not WEBHOOK_FIREHOSE or event not in PAPER_EVENT_META:
        return False
    # dedup per (alert/pos, event) — open/T1/stop should each fire once per trade
    key = ("paper_event", event, position_id or alert_id or ticker, direction)
    if _dedup_check("firehose", key):
        return False

    icon, color, label = PAPER_EVENT_META[event]
    arrow = "▲" if direction == "bullish" else "▼"
    setup_str = (setup_type or "").replace("_", " ")
    pos_tag = f" #pos{position_id}" if position_id else (f" #a{alert_id}" if alert_id else "")
    title = f"{icon} {label} · {arrow} {ticker} {setup_str}{pos_tag}"

    fields = []
    if confidence is not None:
        fields.append({"name": "Conf", "value": str(int(confidence)), "inline": True})
    if ai_confidence is not None:
        fields.append({"name": "AI conf", "value": str(int(ai_confidence)), "inline": True})
    if entry_premium is not None:
        fields.append({"name": "Entry $", "value": f"${entry_premium:.2f}", "inline": True})
    if current_premium is not None:
        fields.append({"name": "Current $", "value": f"${current_premium:.2f}", "inline": True})
    if peak_premium is not None:
        fields.append({"name": "Peak $", "value": f"${peak_premium:.2f}", "inline": True})
    if effective_stop is not None:
        fields.append({"name": "Eff stop $", "value": f"${effective_stop:.2f}", "inline": True})
    if target_1 is not None:
        fields.append({"name": "T1 $", "value": f"${target_1:.2f}", "inline": True})
    if target_2 is not None:
        fields.append({"name": "T2 $", "value": f"${target_2:.2f}", "inline": True})
    if contracts is not None:
        fields.append({"name": "Contracts", "value": f"{contracts:g}", "inline": True})
    if cost_basis is not None:
        fields.append({"name": "Cost", "value": f"${cost_basis:.2f}", "inline": True})
    if realized_pnl is not None:
        sign = "+" if realized_pnl >= 0 else ""
        fields.append({"name": "Realized P&L",
                        "value": f"{sign}${realized_pnl:.2f}", "inline": True})
    if symbol:
        fields.append({"name": "Symbol",
                        "value": f"`{symbol}`", "inline": False})

    desc_lines = []
    if reason:
        desc_lines.append(reason)
    if ai_reason and event.startswith("ai_"):
        desc_lines.append(f"_AI: {ai_reason}_")
    desc = "\n".join(desc_lines)

    embed = {
        "title": title[:256],
        "description": desc[:1500],
        "color": color,
        "fields": fields,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "footer": {"text": f"ShanSeeker paper · {event}"},
    }
    try:
        return _post(WEBHOOK_FIREHOSE, {"embeds": [embed]})
    except Exception as e:
        log.debug("notify_paper_event suppressed: %s", e)
        return False
