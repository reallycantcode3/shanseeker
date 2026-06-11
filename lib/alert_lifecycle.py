"""Alert lifecycle state machine.

Two orthogonal layers (see HANDOFF "Alert lifecycle"):

  system_state  — auto-derived from price action + GEX. The collector recomputes
                  this each cycle in `compute_system_state()`. Drives Discord
                  transition notifications.
  user_state    — manual marks from the trader: entered / partial / closed.
                  Set via API calls from the UI buttons.

The two combine — `system_state=invalidated` + `user_state=entered` is the
highest-priority alert ("you're in the trade and the thesis just broke").

`system_state` is COMPUTED per cycle, not stored as a persisted state machine —
that means if the price recovers from a transient invalidation we won't
ratchet (we don't lock the state). This is intentional for now; if it causes
noise we can add hysteresis later.
"""
from __future__ import annotations

import time
from typing import Optional, Callable

from .snapshots import connect


# ---------- state constants ----------

# System states (auto)
LOOKING_TO_ENTER = "looking_to_enter"
ACTIVE = "active"
APPROACHING_TARGET = "approaching_target"
HIT_TARGET = "hit_target"
INVALIDATED = "invalidated"
STOPPED_OUT = "stopped_out"
EXPIRED = "expired"

SYSTEM_STATES = (LOOKING_TO_ENTER, ACTIVE, APPROACHING_TARGET,
                 HIT_TARGET, INVALIDATED, STOPPED_OUT, EXPIRED)
TERMINAL_SYSTEM_STATES = (HIT_TARGET, INVALIDATED, STOPPED_OUT, EXPIRED)

# User states (manual)
UNTRACKED = "untracked"
WATCHING = "watching"
ENTERED = "entered"
PARTIAL = "partial"
CLOSED = "closed"

USER_STATES = (UNTRACKED, WATCHING, ENTERED, PARTIAL, CLOSED)


# ---------- timing constants ----------

LOOKING_TO_ENTER_WINDOW_SEC = 600    # 10 min after fire = still "looking to enter"
APPROACHING_TARGET_PCT = 0.75        # ≥75% of distance entry→target covered
ALERT_EXPIRY_SEC = 6 * 3600          # 6h horizon for 0DTE; setups beyond -> expired
ADVERSE_STOP_PCT = 0.5               # 0.5% adverse from entry = stopped_out


# ---------- invalidation rules ----------

def _invalidate_pin_magnet(alert: dict, spot: float, analysis=None) -> Optional[str]:
    """Pin magnet — target is the magnet strike. Invalidated when spot moves
    >0.6% AWAY from entry in the wrong direction."""
    entry = alert["entry_spot"]
    if not entry or entry <= 0:
        return None
    adverse_pct = (entry - spot) / entry * 100 if alert["direction"] == "bullish" \
        else (spot - entry) / entry * 100
    if adverse_pct > 0.6:
        return f"spot moved {adverse_pct:.2f}% adverse from entry — pin thesis broken"
    return None


def _invalidate_wall_rejection(alert: dict, spot: float, analysis=None) -> Optional[str]:
    """Wall rejection — invalidated when spot CLOSES through the wall (didn't reject)."""
    target = alert.get("target_strike")
    if not target:
        return _generic_adverse(alert, spot)
    # For a bullish wall_rejection, the +GEX wall above is the target. Invalidation
    # = spot rallies BEYOND that wall (no rejection).
    if alert["direction"] == "bullish":
        if spot > target * 1.003:   # 0.3% past
            return f"spot ${spot:.2f} closed through +GEX wall ${target:.2f} — no rejection"
    else:
        if spot < target * 0.997:
            return f"spot ${spot:.2f} closed through -GEX wall ${target:.2f} — no rejection"
    return None


def _invalidate_flip_proximity(alert: dict, spot: float, analysis=None) -> Optional[str]:
    """Flip proximity — invalidated when spot crosses gamma_flip in the wrong direction."""
    entry = alert["entry_spot"]
    target = alert.get("target_strike")  # target is the flip side we're moving toward
    if not entry:
        return None
    # Generic adverse for now (flip-specific check needs current analysis.gamma_flip)
    return _generic_adverse(alert, spot, threshold_pct=0.3)


def _invalidate_gamma_squeeze(alert: dict, spot: float, analysis=None) -> Optional[str]:
    """Gamma squeeze — invalidated if dealer regime flips back to positive
    (squeeze fuel is gone). Without live analysis fall back to adverse threshold."""
    if analysis is not None:
        regime = getattr(analysis, "regime", None)
        # gamma_squeeze fires in negative regime; flip back to positive kills it
        if regime == "positive":
            return "dealer regime flipped back to positive — squeeze fuel gone"
    return _generic_adverse(alert, spot, threshold_pct=1.0)


def _invalidate_failed_break(alert: dict, spot: float, analysis=None) -> Optional[str]:
    """Failed break — invalidated if the level breaks AGAIN with conviction."""
    return _generic_adverse(alert, spot, threshold_pct=0.5)


def _invalidate_level_rejection(alert: dict, spot: float, analysis=None) -> Optional[str]:
    return _generic_adverse(alert, spot, threshold_pct=0.4)


def _invalidate_displacement_retrace(alert: dict, spot: float, analysis=None) -> Optional[str]:
    """Intraday displacement retrace — invalidated if spot exits the zone in the
    wrong direction by >0.3%. The zone bounds aren't stored on the alert directly;
    we use a generic adverse threshold (1% gives the 50% pullback some breathing room)."""
    return _generic_adverse(alert, spot, threshold_pct=1.0)


def _generic_adverse(alert: dict, spot: float,
                      threshold_pct: float = 0.8) -> Optional[str]:
    """Fallback: directional adverse excursion past a threshold."""
    entry = alert["entry_spot"]
    if not entry or entry <= 0:
        return None
    if alert["direction"] == "bullish":
        adverse_pct = (entry - spot) / entry * 100
    elif alert["direction"] == "bearish":
        adverse_pct = (spot - entry) / entry * 100
    else:
        return None
    if adverse_pct > threshold_pct:
        return f"adverse excursion {adverse_pct:.2f}% > {threshold_pct}% threshold"
    return None


# Registry: setup_type -> rule function. Setup-specific first, fallback at lookup time.
INVALIDATION_RULES: dict[str, Callable] = {
    "pin_magnet": _invalidate_pin_magnet,
    "wall_rejection": _invalidate_wall_rejection,
    "flip_proximity": _invalidate_flip_proximity,
    "gamma_squeeze": _invalidate_gamma_squeeze,
    "failed_break": _invalidate_failed_break,
    "level_rejection": _invalidate_level_rejection,
    "neg_gex_reversal": _invalidate_gamma_squeeze,    # same rule
    "disp_retrace_15m": _invalidate_displacement_retrace,
    "disp_retrace_1h": _invalidate_displacement_retrace,
}


# ---------- system_state computation ----------

def compute_system_state(alert: dict, spot: float, analysis=None,
                          now: Optional[float] = None) -> tuple[str, Optional[str]]:
    """Return (new_system_state, invalidation_reason_or_None) for an alert.

    Terminal states are sticky once recorded — we don't un-terminate. Other
    states are recomputed fresh each call from current price.

    Order of checks (first hit wins):
      1. Already terminal → no change
      2. hit_target (favorable peak >= target)
      3. stopped_out (adverse > ADVERSE_STOP_PCT and we didn't already hit target)
      4. invalidated (setup-specific rule)
      5. expired (age > horizon)
      6. approaching_target (covered >=75% of entry→target distance)
      7. looking_to_enter (age < 10 min)
      8. active (default)
    """
    now = now or time.time()

    cur = (alert.get("system_state") or "").lower()
    if cur in TERMINAL_SYSTEM_STATES:
        return cur, alert.get("invalidation_reason")

    entry = alert.get("entry_spot")
    direction = (alert.get("direction") or "").lower()
    target = alert.get("target_strike")
    fired_at = alert.get("fired_at") or now

    if not entry or entry <= 0 or not direction:
        return ACTIVE, None

    age = now - fired_at

    # 2. hit_target — based on tracked peak favorable, not just current spot
    if target:
        peak_fav = alert.get("max_favorable_spot") or spot
        if direction == "bullish" and peak_fav >= target:
            return HIT_TARGET, None
        if direction == "bearish":
            peak_fav_low = alert.get("max_favorable_spot") or spot
            if peak_fav_low <= target:
                return HIT_TARGET, None

    # 3. stopped_out — peak adverse exceeded the hard stop %
    peak_adv = alert.get("max_adverse_spot") or spot
    if direction == "bullish":
        adv_pct = (entry - peak_adv) / entry * 100
    else:
        adv_pct = (peak_adv - entry) / entry * 100
    if adv_pct > ADVERSE_STOP_PCT:
        return STOPPED_OUT, f"adverse excursion {adv_pct:.2f}% exceeded {ADVERSE_STOP_PCT}% stop"

    # 4. invalidated — setup-specific rule
    setup_type = alert.get("setup_type", "")
    rule = INVALIDATION_RULES.get(setup_type, _generic_adverse)
    try:
        reason = rule(alert, spot, analysis)
    except Exception:
        reason = None
    if reason:
        return INVALIDATED, reason

    # 5. expired
    if age > ALERT_EXPIRY_SEC:
        return EXPIRED, None

    # 6. approaching_target
    if target:
        if direction == "bullish":
            total_dist = target - entry
            covered = max(0, spot - entry)
        else:
            total_dist = entry - target
            covered = max(0, entry - spot)
        if total_dist > 0 and (covered / total_dist) >= APPROACHING_TARGET_PCT:
            return APPROACHING_TARGET, None

    # 7. looking_to_enter — fresh alert, spot near entry
    if age < LOOKING_TO_ENTER_WINDOW_SEC:
        # tighter rule: also require spot within 0.3% of entry
        if abs(spot - entry) / entry * 100 < 0.3:
            return LOOKING_TO_ENTER, None

    return ACTIVE, None


# ---------- DB layer ----------

def update_alert_system_state(alert_id: int, new_state: str,
                               invalidation_reason: Optional[str] = None,
                               now: Optional[float] = None) -> Optional[str]:
    """Persist a system_state change. Returns the PREVIOUS state (so caller can
    detect transitions for Discord notifications). Returns None if no row found."""
    now = now or time.time()
    with connect() as c:
        row = c.execute("SELECT system_state FROM alerts_log WHERE id=?",
                         (alert_id,)).fetchone()
        if row is None:
            return None
        prev = row["system_state"]
        if prev == new_state:
            return prev   # no change

        sets = ["system_state = ?"]
        vals = [new_state]
        if new_state == INVALIDATED:
            sets.append("invalidated_at = ?")
            vals.append(now)
            if invalidation_reason:
                sets.append("invalidation_reason = ?")
                vals.append(invalidation_reason)
        c.execute(f"UPDATE alerts_log SET {', '.join(sets)} WHERE id = ?",
                   (*vals, alert_id))
        return prev


def set_user_state(alert_id: int, new_user_state: str, *,
                    entry_price: Optional[float] = None,
                    exit_price: Optional[float] = None,
                    t1_price: Optional[float] = None,
                    now: Optional[float] = None) -> bool:
    """Apply a user transition. Returns True on success."""
    if new_user_state not in USER_STATES:
        raise ValueError(f"invalid user_state: {new_user_state}")
    now = now or time.time()
    sets = ["user_state = ?"]
    vals: list = [new_user_state]
    if new_user_state == ENTERED:
        sets.append("entered_at = ?"); vals.append(now)
        if entry_price is not None:
            sets.append("entry_price_actual = ?"); vals.append(entry_price)
    elif new_user_state == PARTIAL:
        sets.append("took_t1_at = ?"); vals.append(now)
        if t1_price is not None:
            sets.append("took_t1_price = ?"); vals.append(t1_price)
    elif new_user_state == CLOSED:
        sets.append("closed_at = ?"); vals.append(now)
        if exit_price is not None:
            sets.append("exit_price_actual = ?"); vals.append(exit_price)
    with connect() as c:
        cur = c.execute(f"UPDATE alerts_log SET {', '.join(sets)} WHERE id = ?",
                         (*vals, alert_id))
        return cur.rowcount > 0


# ---------- transition notifications ----------

# Which transitions warrant a Discord ping? Highest priority is invalidation
# when the user is in the trade (they need to know NOW).
TRANSITION_PRIORITY = {
    # First-fire → looking_to_enter (the "Mimir saw the entry zone" ping)
    (None, LOOKING_TO_ENTER):      "looking_to_enter",
    (ACTIVE, LOOKING_TO_ENTER):    "looking_to_enter",
    # Approaching target
    (ACTIVE, APPROACHING_TARGET):  "approaching_target",
    (LOOKING_TO_ENTER, APPROACHING_TARGET): "approaching_target",
    # Hit target (terminal-positive)
    (ACTIVE, HIT_TARGET):          "hit_target",
    (LOOKING_TO_ENTER, HIT_TARGET): "hit_target",
    (APPROACHING_TARGET, HIT_TARGET): "hit_target",
    # Invalidated (terminal-negative)
    (None, INVALIDATED):           "invalidated",
    (ACTIVE, INVALIDATED):         "invalidated",
    (LOOKING_TO_ENTER, INVALIDATED): "invalidated",
    (APPROACHING_TARGET, INVALIDATED): "invalidated",
    # Stopped out (terminal-negative)
    (ACTIVE, STOPPED_OUT):         "stopped_out",
    (LOOKING_TO_ENTER, STOPPED_OUT): "stopped_out",
}


def update_lifecycle_for_ticker(ticker: str, current_spot: float,
                                  analysis=None,
                                  now: Optional[float] = None) -> list[dict]:
    """For every still-pending alert on this ticker, recompute system_state.
    Persist any changes and return a list of TRANSITION dicts so the caller
    (collector) can decide which to push to Discord.

    Returns: [
        {"alert": <full alert row as dict>,
         "prev_state": "active",
         "new_state": "invalidated",
         "transition_tag": "invalidated",
         "reason": "..."},
        ...
    ]
    """
    now = now or time.time()
    transitions: list[dict] = []
    with connect() as c:
        rows = c.execute(
            """SELECT * FROM alerts_log
               WHERE ticker = ? AND (status = 'pending' OR system_state IS NULL
                                      OR system_state NOT IN ('hit_target','invalidated','stopped_out','expired'))
               AND fired_at >= ?""",
            (ticker.upper(), now - 8 * 3600),   # only look at the last 8h of alerts
        ).fetchall()
        for r in rows:
            a = dict(r)
            new_state, reason = compute_system_state(a, current_spot, analysis, now=now)
            prev = a.get("system_state")
            if new_state == prev:
                continue
            # Persist
            sets = ["system_state = ?"]
            vals: list = [new_state]
            if new_state == INVALIDATED:
                sets.append("invalidated_at = ?"); vals.append(now)
                if reason:
                    sets.append("invalidation_reason = ?"); vals.append(reason)
            c.execute(f"UPDATE alerts_log SET {', '.join(sets)} WHERE id = ?",
                       (*vals, a["id"]))
            tag = is_notifiable_transition(prev, new_state)
            if tag:
                transitions.append({
                    "alert": a, "prev_state": prev, "new_state": new_state,
                    "transition_tag": tag, "reason": reason,
                })
    return transitions


def is_notifiable_transition(prev_state: Optional[str], new_state: str) -> Optional[str]:
    """Return a short tag identifying the transition type if it should fire a
    Discord notification, else None."""
    key = (prev_state, new_state)
    if key in TRANSITION_PRIORITY:
        return TRANSITION_PRIORITY[key]
    # Wildcard: any transition INTO invalidated/stopped/hit/approaching from a
    # non-terminal prev is notifiable
    if (prev_state not in TERMINAL_SYSTEM_STATES
            and new_state in (INVALIDATED, HIT_TARGET, STOPPED_OUT, APPROACHING_TARGET)):
        return new_state
    return None
