"""ShanSeeker Paper Trader — $500 bankroll, takes the trades the system suggests.

ALGO (designed by claude, tunable):

  Trigger sources, in descending conviction tier:

    ULTRA (15% size, max $75):
      A MEGA flow alert fires AND a high-conf (≥80) actionable setup is firing
      on the same ticker in the SAME direction within 10 min.
      → highest possible conviction, maximum allocation.

    HIGH (10% size, max $50):
      A MEGA flow alert (≥$1M + ≤3 DTE) on its own.
      OR a high-conf actionable setup (≥85, conflict-resolved) on its own.
      Strong but unconfirmed.

    STANDARD (5% size, max $25):
      A grenade flow alert (not MEGA) with no conflicting GEX context.
      OR an actionable setup with conf 78-84 (lowest tier).

  Hard gates (skip the trade if any fails):
    - Ticker is CONFLICTED (mixed bull/bear) → no trade
    - Already have an open position in same underlying same direction → no double-up
    - Account balance < $100 → pause new trades
    - More than 3 open positions concurrently → wait
    - Single-contract cost > MAX_ENTRY_DOLLARS ($300) → too rich, skip

  Lifecycle (managed by update_open_positions):
    - peak_return polled each cycle (90s+ between polls per position)
    - When realistic_t1 hit AND no partial yet:
        sell 50% at realistic_t1 (entry + (T1-entry) × 0.8)
        → status: partial_t1
        → realized_pnl += (realistic_t1 - entry) × (contracts/2) × 100
    - When realistic_t2 hit:
        sell remaining 50% at realistic_t2
        → status: closed_t2
    - When peak <= stop (entry × 0.5):
        close all at stop level
        → status: closed_sl
        → realized_pnl includes the SL loss on the remaining contracts
    - After 60 min: force close at last known peak (use 80% of peak gain to be realistic)
        → status: closed_time

This is intentionally NOT optimized — it's the system's honest first attempt at
auto-trading. Iterating on this algo with paper P&L feedback IS the value.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Optional

from .snapshots import connect

log = logging.getLogger("paper")

# Account configuration
STARTING_BALANCE = 1000.0
MIN_BALANCE_TO_TRADE = 100.0
MAX_CONCURRENT_POSITIONS = 3
# SURVIVAL SIZE CAP (council blueprint, 2026-06-16, ranked action #1 — the only
# sample-independent, edge-independent change). The real ledger lost 11 of 13
# trades and shadows showed single positions hitting ~60% of book; at a ~42%
# base win rate that sizing is ruin regardless of any edge. Cap every position
# at <=10% of CURRENT book, with the old $300 as an additional absolute ceiling
# (the more conservative of the two binds). On a $1000 book the 10% rule binds
# at $100 — restrictive by design: a trade too big to size at <=10% is a trade
# this account shouldn't take. See _entry_cap().
MAX_ENTRY_PCT = 0.10              # max single-position cost as fraction of book
MAX_ENTRY_DOLLARS = 300.0         # absolute ceiling (min(book*pct, this) wins)


def _entry_cap(balance: float) -> float:
    """Max single-position dollar cost: the more conservative of 10%-of-book
    and the absolute $300 ceiling."""
    return min(balance * MAX_ENTRY_PCT, MAX_ENTRY_DOLLARS)

# Sizing tiers (% of current balance)
SIZE_ULTRA = 0.15
SIZE_HIGH = 0.10
SIZE_STANDARD = 0.05
SIZE_CAP_ULTRA = 75.0
SIZE_CAP_HIGH = 50.0
SIZE_CAP_STANDARD = 25.0

# Tracking config — defaults; per-position window is set adaptively below.
TRACKING_WINDOW_SEC = 60 * 60
# 90 → 15 (2026-06-10): management now runs on a dedicated 20s thread in the
# collector; this per-position floor just prevents back-to-back double polls.
MIN_POLL_GAP_SEC = 15
REALISTIC_FRACTION = 0.80    # exit at 80% of the way to the target

# ---------- Pro-trader risk rules (added 2026-06-03; refined 2026-06-04) ----------
# Daily loss kill removed (2026-06-04): paper trading, more shots = more data.
# Same-day-same-setup blocker now allows re-take WHEN the new conf is >= the
# prior fire's conf. Otherwise we'd miss legitimate higher-conviction re-entries.
CONSECUTIVE_LOSS_COOLDOWN = 3       # 3 losses in a row → pause (still useful for noise filtering)
COOLDOWN_DURATION_SEC = 60 * 60     # 1 hour cooldown after the trigger
SAME_DAY_SAME_SETUP_REQUIRE_HIGHER_CONF = True   # re-take iff new conf >= prior stopped-out conf

# ---------- Trade management (added 2026-06-08, ported from trader playbook) ----------
# ShanSeeker manages live positions like a disciplined options trader:
#   1. BREAKEVEN_AFTER_T1   — after T1 partial fills, the remaining half can
#      never become a loss. Stop ratchets to entry.
#   2. TRAILING_STOP_TRIGGER — once peak ≥ entry × this, stop ratchets to
#      peak × TRAILING_STOP_FACTOR. Protects extended winners.
#   3. EARLY_PROFIT_PROTECT — if age ≥ this and peak ≥ entry × multiplier but
#      T1 hasn't filled yet, take what's on the table (peak * realistic frac).
#   4. Adaptive time stop by horizon — 0DTE positions can't afford 60 min of
#      theta. Weekly positions can wait it out.

BREAKEVEN_AFTER_T1 = True            # raise effective stop to entry after T1
# ─── Base-hit philosophy retune (2026-06-08) ───
# Goal: more consistent winners, smaller wins, never give back a gain.
# Trail starts EARLIER (1.30 instead of 1.50) so we lock 30%-gain wins.
# Trail factor TIGHTER (0.75 instead of 0.65) so we keep 75% of the move.
# Early-profit fires EARLIER (15 min, 1.25×) so a quick +25% becomes a real win
# instead of grinding back to flat. The 25-day audit's HOOD #2 trade
# (entry $0.61, peak $0.61, closed_time $0) is the exact case this fixes.
TRAILING_STOP_TRIGGER = 1.30         # peak ≥ entry × 1.30 → start trailing
TRAILING_STOP_FACTOR = 0.75          # trail at peak × 0.75 (locks 75% of move)
EARLY_PROFIT_PROTECT_AGE_SEC = 15 * 60   # 15 min in
EARLY_PROFIT_PROTECT_MULT = 1.25     # if peak ≥ 1.25× entry but no T1 yet → take it
# 30 → 60 min (2026-06-10): session-capped data says 0DTE favorable peaks
# arrive at p25=39m / p50=91m / p75=165m — a 30-min stop exited before ~80%
# of winners peaked. 60 min captures the p25-p50 band while limiting theta
# bleed; revisit toward 90 once option-dollar P&L per hold-time accumulates
# (option_premium_* columns have been tracking since 6/4).
TIME_STOP_0DTE_SEC = 60 * 60
TIME_STOP_WEEKLY_SEC = 60 * 60       # 60 min — unchanged
# Hard fast-collapse exit — if current price < entry × this, market-close even
# if "peak never recovered above stop" hasn't tripped yet.
FAST_STOP_FRACTION = 0.55            # 45% drawdown from entry → out

# ─── Stale-quote protection (added 2026-06-10) ───
# When we can't get a real current quote (yfinance down, contract missing from
# the chain), we previously substituted current=peak — which, since peak only
# ratchets UP, made `current <= eff_stop` nearly unsatisfiable and silently
# DISABLED stops for the outage's duration. New contract: no usable quote →
# skip exit decisions that cycle; if the drought lasts past this window,
# force-close at the effective stop (the price a resting stop order would
# plausibly have filled at) rather than keep pretending we can manage it.
STALE_QUOTE_FORCE_CLOSE_SEC = 300    # 5 min without a real quote → force-close
_STALE_SINCE: dict[int, float] = {}  # position_id → first stale-cycle timestamp

# Bullflow peakReturn only knows contracts from ITS flow universe — shadows
# on names it never alerted (e.g. MSFT) 400 forever. Stop asking after this
# many consecutive failures; the live-quote ratchet maintains the peak.
PEAK_FAIL_GIVEUP = 5
USE_BULLFLOW_PEAK = False   # A2-1: live-quote peaks only
_PEAK_FAIL_COUNT: dict[str, int] = {}   # symbol → consecutive peak-fetch failures

# ─── Runner mode (NEW 2026-06-08) ───
# When peak hits T2, instead of hard-closing we switch to "runner" trail —
# tighter factor (0.85) on the now-locked T2 gain, no time stop. This lets
# the rare 100%+ trade actually run to its conclusion. Once peak ≥ entry ×
# RUNNER_TRAIL_TIGHTEN we tighten further (peak × 0.90) so once we're up
# 100% we only give back 10% of additional move.
RUNNER_ENABLED = True
RUNNER_TRAIL_FACTOR = 0.85           # post-T2 trail multiplier
RUNNER_TRAIL_TIGHTEN = 2.00          # peak ≥ entry × 2.0 → tighten to 0.90
RUNNER_TRAIL_TIGHT_FACTOR = 0.90


def _plan_stop_hit(row) -> str | None:
    """B2: return a reason if the underlying crossed the alert's plan_stop."""
    try:
        aid = row["alert_id"]
        if not aid:
            return None
        from .snapshots import connect
        with connect() as c2:
            a = c2.execute("SELECT plan_stop, direction FROM alerts_log WHERE id=?", (aid,)).fetchone()
            if not a or a["plan_stop"] is None:
                return None
            sp = c2.execute("SELECT spot_price FROM snapshots WHERE ticker=? ORDER BY captured_at DESC LIMIT 1",
                            (row["underlying"],)).fetchone()
        if not sp or not sp["spot_price"]:
            return None
        spot, stop = float(sp["spot_price"]), float(a["plan_stop"])
        if a["direction"] == "bullish" and spot <= stop:
            return f"spot ${spot:.2f} <= plan stop ${stop:.2f}"
        if a["direction"] == "bearish" and spot >= stop:
            return f"spot ${spot:.2f} >= plan stop ${stop:.2f}"
    except Exception:
        return None
    return None


# A4 (2026-12-01): 0DTE discipline.
ZERO_DTE_FLATTEN_HHMM = 1545     # flatten anything expiring today at 15:45 ET
ZERO_DTE_LAST_ENTRY_HHMM = 1500  # no new same-day-expiry entries after 15:00 ET


def _et_hhmm(ts: float | None = None) -> int:
    import zoneinfo, datetime as _dt
    n = _dt.datetime.fromtimestamp(ts or time.time(), zoneinfo.ZoneInfo("America/New_York"))
    return n.hour * 100 + n.minute


def _expiry_from_symbol(symbol: str | None):
    """OCC-style 'O:GOOGL261202C00330000' or 'GOOGL261202C00330000' -> date."""
    import re, datetime as _dt
    m = re.search(r"(\d{6})[CP]\d{8}$", symbol or "")
    if not m:
        return None
    try:
        return _dt.datetime.strptime(m.group(1), "%y%m%d").date()
    except ValueError:
        return None


def _expires_today(symbol: str | None) -> bool:
    import zoneinfo, datetime as _dt
    exp = _expiry_from_symbol(symbol)
    if exp is None:
        return False
    today = _dt.datetime.now(zoneinfo.ZoneInfo("America/New_York")).date()
    return exp <= today


def _time_stop_for(dte_at_open) -> float:
    """Time-stop window in seconds, by position horizon.

    0DTE (dte ≤ 0): 30 min — theta accelerates last 2 hours of session.
    Weekly+      : 60 min — original behavior.
    """
    try:
        d = int(dte_at_open) if dte_at_open is not None else 1
    except (TypeError, ValueError):
        d = 1
    return TIME_STOP_0DTE_SEC if d <= 0 else TIME_STOP_WEEKLY_SEC


def _effective_stop(row) -> float:
    """The stop a real trader would have right now on this position.

    Rules, highest wins:
      1. Original stop_premium (the floor — never go below this).
      2. Breakeven-after-T1: if status='partial_t1', stop is at least entry.
      3. Trailing stop: if peak ≥ entry × TRAILING_STOP_TRIGGER, stop is at
         least peak × TRAILING_STOP_FACTOR.
      4. Runner trail: once peak ≥ realistic_t2, switch to tighter trail
         (RUNNER_TRAIL_FACTOR or _TIGHT_FACTOR depending on size of move).
         This lets the rare 2x+ trade actually run instead of getting hard-
         closed at the T2 number — the "base hits + let runners run" rule.
    """
    base = float(row["stop_premium"] or 0)
    entry = float(row["entry_premium"] or 0)
    peak = float(row["peak_premium"] or 0)
    t2 = float(row["realistic_t2"] or 0)
    eff = base
    if BREAKEVEN_AFTER_T1 and row["status"] == "partial_t1":
        eff = max(eff, entry)
    if peak >= entry * TRAILING_STOP_TRIGGER:
        eff = max(eff, peak * TRAILING_STOP_FACTOR)
    # Runner mode — only kicks in once peak has reached T2
    if RUNNER_ENABLED and t2 > 0 and peak >= t2:
        factor = (RUNNER_TRAIL_TIGHT_FACTOR if peak >= entry * RUNNER_TRAIL_TIGHTEN
                  else RUNNER_TRAIL_FACTOR)
        eff = max(eff, peak * factor)
    return eff


# ---------- Account management ----------

def get_or_init_account() -> dict:
    """Return the singleton account row, creating it on first call."""
    with connect() as c:
        row = c.execute("SELECT * FROM paper_account WHERE id = 1").fetchone()
        if row:
            return dict(row)
        now = time.time()
        c.execute(
            """INSERT INTO paper_account
               (id, starting_balance, balance, realized_pnl, unrealized_pnl,
                total_trades, wins, losses, opened_at, last_updated)
               VALUES (1, ?, ?, 0, 0, 0, 0, 0, ?, ?)""",
            (STARTING_BALANCE, STARTING_BALANCE, now, now),
        )
        return dict(c.execute("SELECT * FROM paper_account WHERE id = 1").fetchone())


def reset_account(balance: float = STARTING_BALANCE) -> None:
    """Reset account + delete all positions (for fresh starts / testing)."""
    now = time.time()
    with connect() as c:
        c.execute("DELETE FROM paper_positions")
        c.execute("DELETE FROM paper_account")
        c.execute(
            """INSERT INTO paper_account
               (id, starting_balance, balance, opened_at, last_updated)
               VALUES (1, ?, ?, ?, ?)""",
            (balance, balance, now, now),
        )


def _account_snapshot() -> dict:
    """Return account + open-positions summary."""
    acct = get_or_init_account()
    with connect() as c:
        # is_shadow=0: shadows never debited the balance, so counting their
        # unrealized P&L into equity/return made the displayed account a
        # fiction (council find 2026-06-11).
        open_rows = c.execute(
            """SELECT * FROM paper_positions WHERE status IN ('open','partial_t1')
               AND COALESCE(is_shadow,0)=0"""
        ).fetchall()
        unrealized = sum((r["unrealized_pnl"] or 0) for r in open_rows)
    acct["open_positions"] = len(open_rows)
    acct["unrealized_pnl"] = unrealized
    acct["equity"] = acct["balance"] + unrealized
    acct["total_return_pct"] = (
        (acct["equity"] - acct["starting_balance"]) / acct["starting_balance"] * 100
    )
    return acct


def _open_position_count() -> int:
    # is_shadow=0: shadow positions are measurement artifacts and must never
    # consume real-track capacity or block real entries (applies to every
    # gate query below as well).
    with connect() as c:
        return c.execute(
            """SELECT COUNT(*) AS n FROM paper_positions
               WHERE status IN ('open','partial_t1') AND COALESCE(is_shadow,0)=0"""
        ).fetchone()["n"]


def _today_midnight_unix() -> float:
    """ET midnight today (for daily-window queries)."""
    import zoneinfo, datetime as _dt
    et = zoneinfo.ZoneInfo("America/New_York")
    n = _dt.datetime.now(et)
    return _dt.datetime(n.year, n.month, n.day, tzinfo=et).timestamp()


def _today_realized_pnl() -> float:
    """Sum of realized P&L for positions CLOSED today."""
    midnight = _today_midnight_unix()
    with connect() as c:
        row = c.execute(
            """SELECT COALESCE(SUM(realized_pnl), 0) AS pnl
               FROM paper_positions
               WHERE closed_at IS NOT NULL AND closed_at >= ?
               AND COALESCE(is_shadow,0)=0""",
            (midnight,),
        ).fetchone()
    return float(row["pnl"] or 0.0)


def _consecutive_recent_losses(window_sec: float = 3 * 3600) -> int:
    """Count the streak of losing closes at the tail of the last `window_sec`.
    A pro pauses after N losses in a row regardless of how they were spaced."""
    with connect() as c:
        rows = c.execute(
            """SELECT realized_pnl FROM paper_positions
               WHERE closed_at IS NOT NULL AND closed_at >= ?
               AND COALESCE(is_shadow,0)=0
               ORDER BY closed_at DESC LIMIT 10""",
            (time.time() - window_sec,),
        ).fetchall()
    streak = 0
    for r in rows:
        if (r["realized_pnl"] or 0) <= 0:
            streak += 1
        else:
            break
    return streak


def _same_day_stopped_out(ticker: str, setup_type: str, direction: str,
                            new_conf: Optional[int] = None) -> tuple[bool, Optional[int]]:
    """Has a paper position with this exact (ticker, setup_type, direction)
    closed as a loss earlier today? Returns (blocked, prior_conf).

    Block rule (refined 2026-06-04):
      - If new_conf is None: block as before (caller didn't supply the conf)
      - If new_conf >= prior_stopped_conf: DON'T block (legit higher-conviction re-entry)
      - Else: block

    Returns the prior fire's confidence so the caller can log why.
    """
    midnight = _today_midnight_unix()
    with connect() as c:
        row = c.execute(
            """SELECT a.confidence AS prior_conf
               FROM paper_positions pp
               JOIN alerts_log a ON CAST(pp.trigger_ref AS INTEGER) = a.id
               WHERE pp.underlying = ?
               AND pp.direction = ?
               AND a.setup_type = ?
               AND COALESCE(pp.is_shadow,0)=0
               AND pp.closed_at IS NOT NULL
               AND pp.closed_at >= ?
               AND pp.status IN ('closed_sl', 'closed_time', 'closed_other')
               AND (pp.realized_pnl IS NULL OR pp.realized_pnl <= 0)
               ORDER BY a.confidence DESC LIMIT 1""",
            (ticker.upper(), direction, setup_type, midnight),
        ).fetchone()
    if row is None:
        return False, None
    prior_conf = row["prior_conf"]
    if not SAME_DAY_SAME_SETUP_REQUIRE_HIGHER_CONF:
        return False, prior_conf   # gate fully disabled
    if new_conf is None:
        return True, prior_conf    # no conf supplied — be conservative
    return (new_conf < prior_conf), prior_conf


def _in_cooldown() -> tuple[bool, str]:
    """Pro-trader cooldown gate: consecutive losses (daily-loss kill removed 2026-06-04)."""
    streak = _consecutive_recent_losses()
    if streak >= CONSECUTIVE_LOSS_COOLDOWN:
        # Check if cooldown is still active (last loss within COOLDOWN_DURATION_SEC)
        with connect() as c:
            last = c.execute(
                """SELECT closed_at FROM paper_positions
                   WHERE closed_at IS NOT NULL AND (realized_pnl IS NULL OR realized_pnl <= 0)
                   AND COALESCE(is_shadow,0)=0
                   ORDER BY closed_at DESC LIMIT 1"""
            ).fetchone()
        if last and (time.time() - last["closed_at"]) < COOLDOWN_DURATION_SEC:
            mins_left = int((COOLDOWN_DURATION_SEC - (time.time() - last["closed_at"])) / 60)
            return True, (f"COOLDOWN: {streak} consecutive losses, "
                          f"~{mins_left}min remaining before re-enable")
    return False, ""


def _has_open_same_direction(underlying: str, direction: str) -> bool:
    with connect() as c:
        row = c.execute(
            """SELECT id FROM paper_positions
               WHERE underlying = ? AND direction = ?
               AND status IN ('open','partial_t1')
               AND COALESCE(is_shadow,0)=0 LIMIT 1""",
            (underlying.upper(), direction),
        ).fetchone()
    return row is not None


# ---------- Decision logging (visibility) ----------

def log_decision(*, source: str, underlying: str, direction: Optional[str],
                  reason: str, taken: bool, conviction: Optional[str] = None,
                  position_id: Optional[int] = None,
                  setup_type: Optional[str] = None,
                  confidence: Optional[float] = None,
                  trigger_ref: Optional[str] = None) -> None:
    """Record one paper-trade decision (take or skip) for the Paper page.

    Silent skips are the #1 cause of 'is paper trading working?' confusion.
    Every fork in the road logs here so the user can audit 'we considered N
    trades today, took K, skipped N-K, here's why each was skipped'.
    """
    try:
        with connect() as c:
            c.execute(
                """INSERT INTO paper_decisions
                    (decided_at, source, trigger_ref, underlying, direction,
                     setup_type, confidence, taken, reason, conviction, position_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (time.time(), source, trigger_ref, underlying.upper(), direction,
                 setup_type, confidence, 1 if taken else 0, reason[:300],
                 conviction, position_id),
            )
    except Exception as e:
        log.warning("paper_decisions log failed (non-fatal): %s", e)


# ---------- Trade decision + entry ----------

@dataclass
class TradeDecision:
    """The result of asking the algo whether to take a trade."""
    take: bool
    reason: str
    conviction: str = "STANDARD"     # STANDARD | HIGH | ULTRA
    size_pct: float = SIZE_STANDARD
    size_cap: float = SIZE_CAP_STANDARD


def decide_alert_trade(alert_dict: dict, tier: str, conflicted: bool) -> TradeDecision:
    """Decide whether to take a paper trade based on a flow alert."""
    if conflicted:
        return TradeDecision(False, "Ticker has conflicting GEX setup direction")
    if tier == "mega":
        # MEGA alert → HIGH tier by default; gets upgraded to ULTRA in decide_combined()
        return TradeDecision(True, f"MEGA tier alert (${alert_dict.get('alert_premium',0)/1e6:.1f}M)",
                              conviction="HIGH", size_pct=SIZE_HIGH, size_cap=SIZE_CAP_HIGH)
    if tier == "grenade":
        return TradeDecision(True, "Grenade tier alert",
                              conviction="STANDARD", size_pct=SIZE_STANDARD, size_cap=SIZE_CAP_STANDARD)
    return TradeDecision(False, f"Tier '{tier}' not actionable")


def decide_setup_trade(setup, conflicted: bool) -> TradeDecision:
    """Decide whether to take a paper trade based on a setup.

    EDGE GATE (strict, 2026-05-20): a setup only paper-trades if its measured
    forward expectancy is PROVEN — n≥30, win-rate-lb≥50%, MFE:MAE≥1.1. Confidence
    score alone is NOT sufficient; we learned confidence ≠ edge (flip_proximity
    wins 89% but has negative expectancy). Unproven/suppressed setups still get
    recorded to alerts_log for ongoing measurement — they just don't trade.
    """
    if conflicted:
        return TradeDecision(False, "Ticker conflicted")

    # The gate is the governor. Only PROVEN edge is allowed to act.
    try:
        from .edge_gate import grade as edge_grade
        g = edge_grade(setup.setup_type, setup.direction)
        if g.grade != "PROVEN":
            return TradeDecision(
                False,
                f"Edge gate: {setup.setup_type} {setup.direction} is {g.grade} ({g.reason})")
    except Exception:
        # If the gate can't be evaluated, fail closed (don't trade unproven signals).
        return TradeDecision(False, "Edge gate unavailable — not trading unproven setup")

    # Among PROVEN signals, size by confidence as a secondary lever.
    if setup.confidence >= 85:
        return TradeDecision(True, f"PROVEN edge + high conf ({setup.setup_type}, conf {setup.confidence})",
                              conviction="HIGH", size_pct=SIZE_HIGH, size_cap=SIZE_CAP_HIGH)
    return TradeDecision(True, f"PROVEN edge ({setup.setup_type}, conf {setup.confidence})",
                          conviction="STANDARD", size_pct=SIZE_STANDARD, size_cap=SIZE_CAP_STANDARD)


def upgrade_to_ultra_if_confluence(decision: TradeDecision, underlying: str,
                                     direction: str, lookback_sec: int = 600) -> TradeDecision:
    """If we're already about to trade AND a recent MEGA alert agrees, upgrade to ULTRA.

    Confluence = HIGH-tier setup signal + recent MEGA alert in same direction = best signal.
    """
    if not decision.take:
        return decision
    if decision.conviction == "ULTRA":
        return decision
    # Look back for a recent MEGA alert in same direction
    cutoff = time.time() - lookback_sec
    with connect() as c:
        row = c.execute(
            """SELECT id FROM alert_journal
               WHERE underlying = ? AND tier = 'mega'
               AND is_call = ? AND captured_at >= ?
               LIMIT 1""",
            (underlying.upper(), 1 if direction == "bullish" else 0, cutoff),
        ).fetchone()
    if row:
        decision.conviction = "ULTRA"
        decision.size_pct = SIZE_ULTRA
        decision.size_cap = SIZE_CAP_ULTRA
        decision.reason = decision.reason + " + recent MEGA alert (CONFLUENCE)"
    return decision


def _can_open_new_position(entry_premium: float, balance: float) -> tuple[bool, str]:
    """Check all hard gates."""
    if balance < MIN_BALANCE_TO_TRADE:
        return False, f"Balance ${balance:.2f} below ${MIN_BALANCE_TO_TRADE} minimum"
    if _open_position_count() >= MAX_CONCURRENT_POSITIONS:
        return False, f"Already {MAX_CONCURRENT_POSITIONS} positions open"
    contract_cost = entry_premium * 100
    if contract_cost > MAX_ENTRY_DOLLARS:
        return False, (f"Contract cost ${contract_cost:.0f} exceeds "
                        f"${MAX_ENTRY_DOLLARS:.0f} max per-contract cap")
    return True, "OK"


def open_position(
    underlying: str,
    symbol: str,
    is_call: bool,
    strike: float,
    dte: Optional[int],
    direction: str,
    entry_premium: float,
    target_1_premium: float,
    target_2_premium: float,
    stop_premium: float,
    trigger_source: str,
    trigger_ref: str,
    decision: TradeDecision,
) -> Optional[int]:
    """Open a new paper position. Returns position id, or None if gated.

    All gate-skips also write to `paper_decisions` so the Paper page can
    surface why an alert didn't produce a trade.
    """
    if _has_open_same_direction(underlying, direction):
        msg = f"already open same-direction position on {underlying}"
        log.info("  paper: skipping %s %s — %s", underlying, direction, msg)
        log_decision(source=trigger_source, underlying=underlying,
                      direction=direction, reason=msg, taken=False,
                      trigger_ref=trigger_ref)
        return None

    acct = get_or_init_account()
    balance = acct["balance"]
    if entry_premium <= 0:
        log_decision(source=trigger_source, underlying=underlying,
                      direction=direction, reason="entry_premium <= 0", taken=False,
                      trigger_ref=trigger_ref)
        return None

    can_open, reason = _can_open_new_position(entry_premium, balance)
    if not can_open:
        log.info("  paper: %s gated — %s", underlying, reason)
        log_decision(source=trigger_source, underlying=underlying,
                      direction=direction, reason=reason, taken=False,
                      trigger_ref=trigger_ref)
        return None

    # Sizing: target_dollar = min(balance × size_pct, size_cap)
    target_dollar = min(balance * decision.size_pct, decision.size_cap)
    contracts = round(target_dollar / (entry_premium * 100), 4)
    if contracts <= 0:
        log_decision(source=trigger_source, underlying=underlying,
                      direction=direction, reason="size too small (0 contracts)",
                      taken=False, trigger_ref=trigger_ref)
        return None
    cost_basis = contracts * entry_premium * 100

    realistic_t1 = entry_premium + (target_1_premium - entry_premium) * REALISTIC_FRACTION
    realistic_t2 = entry_premium + (target_2_premium - entry_premium) * REALISTIC_FRACTION

    now = time.time()
    with connect() as c:
        cur = c.execute(
            """INSERT INTO paper_positions
               (opened_at, trigger_source, trigger_ref, conviction_label,
                underlying, symbol, is_call, strike, dte_at_open, direction,
                entry_premium, contracts, cost_basis,
                target_1_premium, target_2_premium, stop_premium,
                realistic_t1, realistic_t2, status, last_checked_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)""",
            (now, trigger_source, trigger_ref, decision.conviction,
             underlying.upper(), symbol, int(bool(is_call)), strike, dte, direction,
             entry_premium, contracts, cost_basis,
             target_1_premium, target_2_premium, stop_premium,
             realistic_t1, realistic_t2, now),
        )
        pos_id = cur.lastrowid
        # Debit balance + bump trade count
        c.execute(
            """UPDATE paper_account
               SET balance = balance - ?, total_trades = total_trades + 1, last_updated = ?
               WHERE id = 1""",
            (cost_basis, now),
        )
    log.info("  paper: OPEN #%d [%s] %s %s$%g %s %s contracts=%g cost=$%.2f conv=%s",
             pos_id, decision.conviction, underlying, "C" if is_call else "P",
             strike, direction.upper(), trigger_source, contracts, cost_basis, decision.conviction)
    log_decision(source=trigger_source, underlying=underlying, direction=direction,
                  reason=decision.reason, taken=True,
                  conviction=decision.conviction, position_id=pos_id,
                  trigger_ref=trigger_ref)
    return pos_id


def entry_gate_tags(*, underlying: str, direction: str,
                     setup_type: Optional[str], confidence: Optional[int],
                     entry_premium: float) -> list[str]:
    """Evaluate every real-entry gate WITHOUT mutating anything. Returns the
    list of gates that would block — empty list means a real entry would be
    allowed. This is the shadow-mode tagger: the same checks
    open_high_conf_paper_position enforces, expressed as observations."""
    tags: list[str] = []
    in_cd, _ = _in_cooldown()
    if in_cd:
        tags.append("cooldown")
    if setup_type:
        blocked, _prior = _same_day_stopped_out(
            underlying, setup_type, direction, new_conf=confidence)
        if blocked:
            tags.append("same_day_stopped")
    if _has_open_same_direction(underlying, direction):
        tags.append("same_direction_open")
    acct = get_or_init_account()
    cost = entry_premium * 100
    if acct["balance"] < MIN_BALANCE_TO_TRADE:
        tags.append("balance_min")
    elif cost > acct["balance"]:
        tags.append("balance_insufficient")
    if cost > _entry_cap(acct["balance"]):
        tags.append("cost_cap")
    return tags


# Entry-context fields stamped on every opened position (rich record, 2026-06-23).
# Order MUST match the INSERT column order in the open_* functions below.
_ENTRY_CTX_FIELDS = (
    "alert_id", "iv_regime_at_fire", "gex_sign_at_fire", "vanna_posture_at_fire",
    "vanna_net_vex_at_fire", "raw_confidence", "calibrated_confidence",
    "calibration_note", "calibration_mode_at_fire",
)


def _entry_ctx_values(entry_context: Optional[dict], trigger_ref=None) -> tuple:
    """Entry-context values in `_ENTRY_CTX_FIELDS` column order.

    Defaults `alert_id` from a numeric `trigger_ref` when not supplied (the
    high-conf + shadow paths pass the fired alerts_log.id as trigger_ref).
    """
    ctx = dict(entry_context or {})
    if ctx.get("alert_id") is None and trigger_ref is not None:
        try:
            ctx["alert_id"] = int(trigger_ref)
        except (TypeError, ValueError):
            pass
    return tuple(ctx.get(f) for f in _ENTRY_CTX_FIELDS)


def open_shadow_position(
    *,
    underlying: str, symbol: str, is_call: bool, strike: float,
    dte: Optional[int], direction: str, entry_premium: float,
    target_1_premium: float, target_2_premium: float, stop_premium: float,
    trigger_ref: str, gate_tags: list[str], entry_context: Optional[dict] = None,
) -> Optional[int]:
    """Open a SHADOW position — the measurement counterfactual.

    Identical contract/targets/stops to a real entry and managed by the same
    update_open_positions engine, but: never touches paper_account, never
    notifies, never autolinks, and is excluded from every entry-gate query.
    `gate_tags` records which gates would have blocked the real trade
    ([] = clean: this shadow mirrors a real position). After enough sample,
    GROUP BY tag over closed shadows = per-gate counterfactual P&L.
    """
    if entry_premium <= 0:
        return None
    import json as _json
    realistic_t1 = entry_premium + (target_1_premium - entry_premium) * REALISTIC_FRACTION
    realistic_t2 = entry_premium + (target_2_premium - entry_premium) * REALISTIC_FRACTION
    now = time.time()
    with connect() as c:
        # one shadow per alert — dedupe on trigger_ref
        dup = c.execute(
            """SELECT id FROM paper_positions
               WHERE COALESCE(is_shadow,0)=1 AND trigger_ref=? LIMIT 1""",
            (str(trigger_ref),),
        ).fetchone()
        if dup:
            return None
        cur = c.execute(
            """INSERT INTO paper_positions
               (opened_at, trigger_source, trigger_ref, conviction_label,
                underlying, symbol, is_call, strike, dte_at_open, direction,
                entry_premium, contracts, cost_basis,
                target_1_premium, target_2_premium, stop_premium,
                realistic_t1, realistic_t2, status, last_checked_at,
                is_shadow, gate_tags,
                alert_id, iv_regime_at_fire, gex_sign_at_fire, vanna_posture_at_fire,
                vanna_net_vex_at_fire, raw_confidence, calibrated_confidence,
                calibration_note, calibration_mode_at_fire)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'open',?,1,?,?,?,?,?,?,?,?,?,?)""",
            (now, "setup_shadow", str(trigger_ref), "SHADOW",
             underlying.upper(), symbol, int(bool(is_call)), strike, dte, direction,
             entry_premium, 1.0, entry_premium * 100,
             target_1_premium, target_2_premium, stop_premium,
             realistic_t1, realistic_t2, now,
             _json.dumps(gate_tags),
             *_entry_ctx_values(entry_context, trigger_ref)),
        )
        pos_id = cur.lastrowid
    log.info("  paper(SHADOW): OPEN #%d %s %s$%g %s premium=$%.2f tags=%s ref=%s",
             pos_id, underlying, "C" if is_call else "P", strike,
             direction.upper(), entry_premium,
             ",".join(gate_tags) or "CLEAN", trigger_ref)
    return pos_id


def shadow_summary(days: float = 30.0) -> dict:
    """Per-gate counterfactual report over closed shadow positions.

    For each gate tag: how many blocked-trade shadows closed, their total and
    average P&L. Positive total = the gate is BLOCKING WINNERS (costing
    money); negative = the gate is correctly avoiding losers. 'CLEAN' rows
    mirror real entries and benchmark the strategy itself.
    """
    import json as _json
    since = time.time() - days * 86400
    out: dict = {"by_tag": {}, "clean": None, "open_count": 0, "days": days}
    with connect() as c:
        out["open_count"] = c.execute(
            """SELECT COUNT(*) AS n FROM paper_positions
               WHERE COALESCE(is_shadow,0)=1 AND status IN ('open','partial_t1')"""
        ).fetchone()["n"]
        rows = c.execute(
            """SELECT gate_tags, realized_pnl FROM paper_positions
               WHERE COALESCE(is_shadow,0)=1 AND closed_at IS NOT NULL
               AND opened_at >= ?""",
            (since,),
        ).fetchall()
    agg: dict[str, list[float]] = {}
    clean: list[float] = []
    for r in rows:
        pnl = r["realized_pnl"] or 0.0
        try:
            tags = _json.loads(r["gate_tags"] or "[]")
        except Exception:
            tags = []
        if not tags:
            clean.append(pnl)
        for t in tags:
            agg.setdefault(t, []).append(pnl)
    for t, pnls in sorted(agg.items()):
        wins = sum(1 for p in pnls if p > 0)
        out["by_tag"][t] = {
            "n": len(pnls), "wins": wins,
            "total_pnl": round(sum(pnls), 2),
            "avg_pnl": round(sum(pnls) / len(pnls), 2),
        }
    if clean:
        out["clean"] = {
            "n": len(clean), "wins": sum(1 for p in clean if p > 0),
            "total_pnl": round(sum(clean), 2),
            "avg_pnl": round(sum(clean) / len(clean), 2),
        }
    return out


def open_high_conf_paper_position(
    *,
    underlying: str, symbol: str, is_call: bool, strike: float,
    dte: Optional[int], direction: str, entry_premium: float,
    target_1_premium: float, target_2_premium: float, stop_premium: float,
    trigger_ref: str, entry_context: Optional[dict] = None,
) -> Optional[int]:
    """Paper-trade a single contract on a fired high-conf setup.

    Different rules from `open_position`: this is the "shadow" track that takes
    EVERY conf>=90 setup at exactly 1 contract — no sizing logic, no edge gate.
    The goal is forward-measuring whether high-conf alerts work in real option
    P&L, not just underlying %.

    Bypasses:
      - sizing (forces contracts = 1)
      - MAX_ENTRY_DOLLARS (1 contract may still exceed $300; the same check
        applies on the high-conf path below)
      - MAX_CONCURRENT_POSITIONS (this track is separate from the main paper one
        in spirit; we still respect same-direction-already-open to avoid pyramiding)

    Still respects:
      - minimum balance (don't trade if account is empty)
      - same-direction de-dupe (don't open 2 NVDA bull positions at once)
    """
    if entry_premium <= 0:
        log_decision(source="setup_high_conf", underlying=underlying,
                      direction=direction, reason="entry_premium <= 0", taken=False,
                      trigger_ref=trigger_ref)
        return None

    # PRO GATES (added 2026-06-03) — these match how a seasoned trader manages
    # same-day exposure + tilt. Any one of them blocks new entries.
    in_cd, cd_reason = _in_cooldown()
    if in_cd:
        log.info("  high-conf paper: %s %s GATED — %s", underlying, direction, cd_reason)
        log_decision(source="setup_high_conf", underlying=underlying,
                      direction=direction, reason=cd_reason, taken=False,
                      trigger_ref=trigger_ref)
        return None
    # Resolve setup_type + current alert's confidence so the same-day re-take
    # gate can compare. Per Shan 2026-06-04: allow re-take if new conf >= prior.
    setup_type_for_gate = None
    new_conf_for_gate = None
    try:
        with connect() as c:
            arow = c.execute(
                "SELECT setup_type, confidence FROM alerts_log WHERE id=?",
                (int(trigger_ref),),
            ).fetchone()
            if arow:
                setup_type_for_gate = arow["setup_type"]
                new_conf_for_gate = arow["confidence"]
    except (TypeError, ValueError):
        pass
    if setup_type_for_gate:
        blocked, prior_conf = _same_day_stopped_out(
            underlying, setup_type_for_gate, direction, new_conf=new_conf_for_gate,
        )
        if blocked:
            msg = (f"same setup stopped out today at conf={prior_conf}, "
                   f"new conf={new_conf_for_gate} not higher")
            log.info("  high-conf paper: %s %s %s SKIPPED — %s",
                     underlying, setup_type_for_gate, direction, msg)
            log_decision(source="setup_high_conf", underlying=underlying,
                          direction=direction, reason=msg, taken=False,
                          setup_type=setup_type_for_gate,
                          confidence=new_conf_for_gate, trigger_ref=trigger_ref)
            return None
        elif prior_conf is not None:
            log.info("  high-conf paper: %s %s %s RE-TAKE allowed — new conf=%s >= prior %s",
                     underlying, setup_type_for_gate, direction,
                     new_conf_for_gate, prior_conf)

    if _has_open_same_direction(underlying, direction):
        msg = f"already open same-direction position on {underlying}"
        log.info("  high-conf paper: skipping %s %s — %s", underlying, direction, msg)
        log_decision(source="setup_high_conf", underlying=underlying,
                      direction=direction, reason=msg, taken=False,
                      setup_type=setup_type_for_gate,
                      confidence=new_conf_for_gate, trigger_ref=trigger_ref)
        return None
    acct = get_or_init_account()
    if acct["balance"] < MIN_BALANCE_TO_TRADE:
        msg = f"balance ${acct['balance']:.2f} below ${MIN_BALANCE_TO_TRADE} minimum"
        log.info("  high-conf paper: %s", msg)
        log_decision(source="setup_high_conf", underlying=underlying,
                      direction=direction, reason=msg, taken=False,
                      setup_type=setup_type_for_gate,
                      confidence=new_conf_for_gate, trigger_ref=trigger_ref)
        return None

    contracts = 1.0
    cost_basis = entry_premium * 100   # one contract = 100 shares
    if cost_basis > acct["balance"]:
        msg = f"cost ${cost_basis:.0f} > balance ${acct['balance']:.2f}"
        log.info("  high-conf paper: %s", msg)
        log_decision(source="setup_high_conf", underlying=underlying,
                      direction=direction, reason=msg, taken=False,
                      setup_type=setup_type_for_gate,
                      confidence=new_conf_for_gate, trigger_ref=trigger_ref)
        return None
    _cap = _entry_cap(acct["balance"])
    if cost_basis > _cap:
        msg = f"cost ${cost_basis:.0f} > ${_cap:.0f} cap (<=10% of ${acct['balance']:.0f} book)"
        log.info("  high-conf paper: %s", msg)
        log_decision(source="setup_high_conf", underlying=underlying,
                      direction=direction, reason=msg, taken=False,
                      setup_type=setup_type_for_gate,
                      confidence=new_conf_for_gate, trigger_ref=trigger_ref)
        return None

    realistic_t1 = entry_premium + (target_1_premium - entry_premium) * REALISTIC_FRACTION
    realistic_t2 = entry_premium + (target_2_premium - entry_premium) * REALISTIC_FRACTION

    now = time.time()
    with connect() as c:
        cur = c.execute(
            """INSERT INTO paper_positions
               (opened_at, trigger_source, trigger_ref, conviction_label,
                underlying, symbol, is_call, strike, dte_at_open, direction,
                entry_premium, contracts, cost_basis,
                target_1_premium, target_2_premium, stop_premium,
                realistic_t1, realistic_t2, status, last_checked_at,
                alert_id, iv_regime_at_fire, gex_sign_at_fire, vanna_posture_at_fire,
                vanna_net_vex_at_fire, raw_confidence, calibrated_confidence,
                calibration_note, calibration_mode_at_fire)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?,
                       ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (now, "setup_high_conf", str(trigger_ref), "AUTO_1C",
             underlying.upper(), symbol, int(bool(is_call)), strike, dte, direction,
             entry_premium, contracts, cost_basis,
             target_1_premium, target_2_premium, stop_premium,
             realistic_t1, realistic_t2, now,
             *_entry_ctx_values(entry_context, trigger_ref)),
        )
        pos_id = cur.lastrowid
        c.execute(
            """UPDATE paper_account
               SET balance = balance - ?, total_trades = total_trades + 1, last_updated = ?
               WHERE id = 1""",
            (cost_basis, now),
        )
    log.info("  paper(HIGH-CONF): OPEN #%d %s %s$%g %s premium=$%.2f cost=$%.2f ref=%s",
             pos_id, underlying, "C" if is_call else "P", strike,
             direction.upper(), entry_premium, cost_basis, trigger_ref)
    log_decision(source="setup_high_conf", underlying=underlying,
                  direction=direction, reason=f"high-conf auto-paper @ ${entry_premium:.2f}",
                  taken=True, conviction="AUTO_1C", position_id=pos_id,
                  setup_type=setup_type_for_gate, confidence=new_conf_for_gate,
                  trigger_ref=trigger_ref)
    # Auto-link: ShanSeeker entered → mirror onto alert user_state + push Discord
    _autolink_alert_state(trigger_ref, "entered", price=entry_premium)
    # Dedicated paper-event Discord ping (richer than the user_state ping)
    try:
        from .notifier import notify_paper_event
        notify_paper_event(
            event="open", ticker=underlying, direction=direction,
            setup_type=setup_type_for_gate, symbol=symbol,
            position_id=pos_id,
            alert_id=int(trigger_ref) if str(trigger_ref).isdigit() else None,
            entry_premium=entry_premium,
            target_1=target_1_premium, target_2=target_2_premium,
            effective_stop=stop_premium,
            contracts=contracts, cost_basis=cost_basis,
            confidence=new_conf_for_gate,
        )
    except Exception as _e:
        log.debug("paper-open discord push failed: %s", _e)

    # Pro-trader exit-speed: ask Bullflow to alert us when the underlying hits
    # the stop level (so we don't wait for the next polling cycle to see it).
    # No-ops silently until BULLFLOW_CREATE_ALERTS=1 is set + schema confirmed.
    try:
        from .bullflow_alerts import create_price_trigger_alert, CREATE_ALERTS_ENABLED
        if CREATE_ALERTS_ENABLED:
            # Stop alert: for bullish call we want a ping when underlying drops to
            # the equivalent of stop_premium (cheap underlying-side proxy: -0.5%).
            # For bearish: +0.5% from entry. This is our hard-stop proxy.
            from .snapshots import connect as _conn
            with _conn() as cc:
                # Fetch current spot to compute the stop trigger
                row = cc.execute(
                    "SELECT spot_price FROM snapshots WHERE ticker=? "
                    "ORDER BY captured_at DESC LIMIT 1",
                    (underlying.upper(),),
                ).fetchone()
            spot = row["spot_price"] if row else None
            if spot:
                stop_pct = 0.005   # 0.5% adverse — matches the paper hard stop
                if direction == "bullish":
                    stop_trigger = spot * (1 - stop_pct)
                    tgt_trigger = strike  # the call's target strike is a useful ping
                else:
                    stop_trigger = spot * (1 + stop_pct)
                    tgt_trigger = strike
                create_price_trigger_alert(
                    name=f"ShanSeeker #{pos_id} stop {underlying}",
                    underlying=underlying, trigger_price=stop_trigger,
                    direction=direction,
                    meta={"position_id": pos_id, "kind": "stop"},
                )
                create_price_trigger_alert(
                    name=f"ShanSeeker #{pos_id} target {underlying}",
                    underlying=underlying, trigger_price=tgt_trigger,
                    direction="bearish" if direction == "bullish" else "bullish",
                    meta={"position_id": pos_id, "kind": "target"},
                )
    except Exception as e:
        log.debug("    paper: Bullflow alert-creation failed (non-fatal): %s", e)
    return pos_id


# ---------- Auto-link: ShanSeeker paper position ↔ alert user_state ----------

def _autolink_alert_state(trigger_ref, new_user_state: str,
                            price: Optional[float] = None) -> None:
    """When ShanSeeker auto-paper opens/transitions/closes a position, mirror that
    onto the source alert's user_state so the lifecycle, Discord pings, and UI
    pills all reflect what ShanSeeker actually did. Eliminates the need for the user
    to click the UI buttons — ShanSeeker IS the user for these trades.

    `trigger_ref` is the alert_id stored on the paper position when it was opened.
    """
    if not trigger_ref:
        return
    try:
        alert_id = int(trigger_ref)
    except (TypeError, ValueError):
        return
    try:
        from .alert_lifecycle import set_user_state
        kwargs = {}
        if new_user_state == "entered":
            kwargs["entry_price"] = price
        elif new_user_state == "partial":
            kwargs["t1_price"] = price
        elif new_user_state == "closed":
            kwargs["exit_price"] = price
        set_user_state(alert_id, new_user_state, **kwargs)
    except Exception as e:
        log.debug("    autolink: set_user_state failed for #%s: %s", trigger_ref, e)

    # Push Discord ping mirroring the autonomous transition
    try:
        from .snapshots import connect as _connect
        from .notifier import notify_user_state_change
        with _connect() as c:
            row = c.execute("SELECT * FROM alerts_log WHERE id=?", (alert_id,)).fetchone()
        if row is not None:
            notify_user_state_change(
                alert=dict(row), new_user_state=new_user_state, price=price,
            )
    except Exception as e:
        log.debug("    autolink: discord push failed for #%s: %s", trigger_ref, e)


# ---------- Lifecycle: update open positions ----------

def record_management_action(
    c, *, position_id: int, action_type: str, trigger_reason: Optional[str] = None,
    live_premium: Optional[float] = None, effective_stop: Optional[float] = None,
    peak_premium_at_action: Optional[float] = None, fill_price: Optional[float] = None,
    contracts_affected: Optional[float] = None, status_before: Optional[str] = None,
    status_after: Optional[str] = None, realized_pnl_increment: Optional[float] = None,
    notes: Optional[str] = None,
) -> None:
    """Best-effort audit log of ONE management decision (rich record, 2026-06-23).

    A failure here MUST NEVER block a management decision or touch the money
    path: the close/partial write has already committed before this is called;
    this only appends a forensic row to paper_management_actions. Wrapped so a
    logging error logs at WARNING and is swallowed (capture is secondary to
    correct management).
    """
    try:
        c.execute(
            """INSERT INTO paper_management_actions
               (position_id, action_at, action_type, trigger_reason, live_premium,
                effective_stop, peak_premium_at_action, fill_price, contracts_affected,
                status_before, status_after, realized_pnl_increment, notes)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (position_id, time.time(), action_type, trigger_reason, live_premium,
             effective_stop, peak_premium_at_action, fill_price, contracts_affected,
             status_before, status_after, realized_pnl_increment, notes),
        )
        c.commit()
    except Exception as e:
        log.warning("    paper: management-action log failed for #%s (%s): %s",
                    position_id, action_type, e)
        try:
            c.rollback()
        except Exception:
            pass


def _close_position_partial(c, row, fill_price: float, fill_kind: str, now: float, *,
                            action_type: str = "T1_partial",
                            trigger_reason: Optional[str] = None,
                            live_premium: Optional[float] = None,
                            effective_stop: Optional[float] = None,
                            peak: Optional[float] = None) -> None:
    """Apply partial T1 fill — sell 50% at fill_price, leave 50% open."""
    is_shadow = bool(row["is_shadow"]) if "is_shadow" in row.keys() else False
    sell_contracts = row["contracts"] * 0.5
    proceeds = sell_contracts * fill_price * 100
    realized_increment = (fill_price - row["entry_premium"]) * sell_contracts * 100
    # Pro behavior: after T1 fills, raise the stop on the remaining 50% to ENTRY
    # premium (breakeven). Worst case is now scratched, not the original full loss.
    # Locks in the realized T1 profit + protects against the position round-tripping.
    # Was `TRAIL_STOP_AFTER_T1` — a constant that NEVER EXISTED. Every T1
    # partial raised NameError here, swallowed at debug level by the caller:
    # T1 partials (and the breakeven protection behind them) never executed
    # in production until 2026-06-10. Found the moment the except was
    # promoted to warning.
    if BREAKEVEN_AFTER_T1:
        new_stop = max(row["stop_premium"], row["entry_premium"])
    else:
        new_stop = row["stop_premium"]
    c.execute(
        """UPDATE paper_positions
           SET status = 'partial_t1',
               t1_filled_at = ?, t1_fill_price = ?,
               stop_premium = ?,
               realized_pnl = COALESCE(realized_pnl, 0) + ?,
               last_checked_at = ?
           WHERE id = ?""",
        (now, fill_price, new_stop, realized_increment, now, row["id"]),
    )
    if not is_shadow:
        c.execute(
            """UPDATE paper_account
               SET balance = balance + ?,
                   realized_pnl = realized_pnl + ?,
                   last_updated = ?
               WHERE id = 1""",
            (proceeds, realized_increment, now),
        )
    # Commit the position+account pair atomically and release the write lock
    # BEFORE autolink opens its own connection (see _close_position_full).
    c.commit()
    log.info("    paper%s: #%d partial fill @ %s $%.2f → +$%.2f realized",
             "(SHADOW)" if is_shadow else "", row["id"], fill_kind, fill_price,
             realized_increment)
    record_management_action(
        c, position_id=row["id"], action_type=action_type,
        trigger_reason=trigger_reason or f"{fill_kind} partial — sold half, runner breakeven-protected",
        live_premium=live_premium if live_premium is not None else fill_price,
        effective_stop=effective_stop, peak_premium_at_action=peak,
        fill_price=fill_price, contracts_affected=sell_contracts,
        status_before=row["status"], status_after="partial_t1",
        realized_pnl_increment=realized_increment)
    # Auto-link: T1 filled → mirror onto alert user_state + Discord 💰 ping.
    # No-op if this paper position didn't come from a setup-fire (flow-driven
    # positions don't have a matching alerts_log row by id). Shadows are
    # silent — they never mirror state or ping.
    if row["trigger_source"] == "setup_high_conf" and not is_shadow:
        _autolink_alert_state(row["trigger_ref"], "partial", price=fill_price)


def _close_position_full(c, row, fill_price: float, status: str, now: float, *,
                         action_type: Optional[str] = None,
                         trigger_reason: Optional[str] = None,
                         live_premium: Optional[float] = None,
                         effective_stop: Optional[float] = None,
                         peak: Optional[float] = None) -> None:
    """Close out fully (for T2 / SL / time). Handles partial state correctly."""
    is_shadow = bool(row["is_shadow"]) if "is_shadow" in row.keys() else False
    # If already partial_t1, only the remaining 50% is closing
    if row["status"] == "partial_t1":
        remaining = row["contracts"] * 0.5
    else:
        remaining = row["contracts"]
    proceeds = remaining * fill_price * 100
    realized_increment = (fill_price - row["entry_premium"]) * remaining * 100
    # Determine which fill field to update
    if status == "closed_t2":
        upd = "t2_filled_at = ?, t2_fill_price = ?"
    elif status == "closed_sl":
        upd = "sl_filled_at = ?, sl_fill_price = ?"
    else:
        upd = "sl_filled_at = ?, sl_fill_price = ?"  # time-close uses sl_fill_price as exit
    c.execute(
        f"""UPDATE paper_positions
           SET status = ?,
               {upd},
               realized_pnl = COALESCE(realized_pnl, 0) + ?,
               unrealized_pnl = 0,
               closed_at = ?,
               last_checked_at = ?
           WHERE id = ?""",
        (status, now, fill_price, realized_increment, now, now, row["id"]),
    )
    # Win/loss on the TOTAL position P&L (T1 partial included), not just this
    # final fill. A trade that banked T1 then breakeven-stopped the runner is
    # a WIN — the old per-fill check booked it as a loss, and the cooldown
    # gate (3 consecutive "losses" → 1h pause) was being fed those false
    # losses by winning trades.
    total_realized = (row["realized_pnl"] or 0) + realized_increment
    win = total_realized > 0
    if not is_shadow:
        c.execute(
            """UPDATE paper_account
               SET balance = balance + ?,
                   realized_pnl = realized_pnl + ?,
                   wins = wins + ?, losses = losses + ?,
                   last_updated = ?
               WHERE id = 1""",
            (proceeds, realized_increment, 1 if win else 0, 0 if win else 1, now),
        )
    # COMMIT THE PAIR ATOMICALLY, RIGHT HERE (council finds, 2026-06-11):
    # 1. The positions UPDATE + account UPDATE must land together — leaving
    #    them uncommitted risks a later error committing half (a close whose
    #    proceeds never reached the balance = money vanishing from the ledger).
    # 2. _autolink_alert_state below opens a NEW connection on this same
    #    thread; with our transaction still holding the WAL write lock, that
    #    inner write could never succeed — it stalled the full 10s
    #    busy_timeout while blocking every other process, then failed
    #    silently. Committing first releases the lock and makes the autolink
    #    actually work for the first time.
    c.commit()
    # Stop asking Bullflow for this contract's peak once nothing holds it.
    _PEAK_FAIL_COUNT.pop(row["symbol"], None)
    log.info("    paper%s: #%d CLOSED %s @ $%.2f → final realized $%.2f (win=%s)",
             "(SHADOW)" if is_shadow else "", row["id"], status, fill_price,
             realized_increment, win)
    record_management_action(
        c, position_id=row["id"], action_type=action_type or status,
        trigger_reason=trigger_reason,
        live_premium=live_premium if live_premium is not None else fill_price,
        effective_stop=effective_stop,
        peak_premium_at_action=peak if peak is not None else row["peak_premium"],
        fill_price=fill_price, contracts_affected=remaining,
        status_before=row["status"], status_after=status,
        realized_pnl_increment=realized_increment)
    # Capture ratio (Phase 2, 2026-06-23) — how much of the ideal base-hit+runner
    # this trade's MANAGEMENT realized. Read-derive only: never touches
    # realized_pnl/balance (the money path already committed above). Best-effort.
    try:
        from .management_quality import compute_ideal_outcome, capture_ratios
        peak_val = peak if peak is not None else (row["peak_premium"] or row["entry_premium"])
        ideal = compute_ideal_outcome(
            entry=row["entry_premium"], realistic_t1=row["realistic_t1"],
            realistic_t2=row["realistic_t2"], contracts=row["contracts"], peak=peak_val)
        caps = capture_ratios(total_realized, ideal)
        c.execute(
            """UPDATE paper_positions
               SET ideal_base_hit_pnl=?, ideal_runner_pnl=?, ideal_outcome_pnl=?,
                   base_hit_captured_pct=?, total_capture_ratio=?,
                   exit_reason=?, final_premium=?, last_quote_at=?
               WHERE id=?""",
            (ideal["ideal_base_hit_pnl"], ideal["ideal_runner_pnl"],
             ideal["ideal_outcome_pnl"], caps["base_hit_captured_pct"],
             caps["total_capture_ratio"], action_type or status, fill_price, now,
             row["id"]))
        c.commit()
    except Exception as e:
        log.warning("    paper: capture-ratio compute failed for #%s: %s", row["id"], e)
        try:
            c.rollback()
        except Exception:
            pass
    # Auto-link: full close → mirror onto alert user_state + Discord 🏁 ping.
    # Shadows are silent.
    if row["trigger_source"] == "setup_high_conf" and not is_shadow:
        _autolink_alert_state(row["trigger_ref"], "closed", price=fill_price)


def _update_unrealized(c, row, current_peak: float, now: float,
                        mark: Optional[float] = None) -> None:
    """Ratchet peak_premium and mark unrealized P&L.

    `mark` is the CURRENT tradeable price — that's what unrealized P&L uses.
    Peak is the most OPTIMISTIC possible mark (the old code marked at peak and
    called it conservative — backwards); it's kept only as the trail anchor.
    When `mark` is None (quote unavailable this cycle) we ratchet the peak but
    leave the previous unrealized value untouched rather than inventing one.
    """
    if row["status"] == "partial_t1":
        remaining = row["contracts"] * 0.5
    else:
        remaining = row["contracts"]
    prev_peak = row["peak_premium"] or 0
    new_peak = max(prev_peak, current_peak)
    if mark is not None and mark > 0:
        unrealized = (mark - row["entry_premium"]) * remaining * 100
        c.execute(
            """UPDATE paper_positions
               SET peak_premium = ?, unrealized_pnl = ?, last_checked_at = ?
               WHERE id = ?""",
            (new_peak, unrealized, now, row["id"]),
        )
    else:
        c.execute(
            """UPDATE paper_positions
               SET peak_premium = ?, last_checked_at = ?
               WHERE id = ?""",
            (new_peak, now, row["id"]),
        )


def update_open_positions(client) -> dict:
    """Manage every open position like a disciplined options trader.

    Order of checks per position (first match wins):
      1. Fetch peak (Bullflow) + current (yfinance) prices.
      2. Update peak_premium + unrealized P&L.
      3. Stop-out — current price ≤ effective stop (which respects breakeven
         after T1 + trailing stop on peak). The original peak-based SL check
         never fired because peak only ratchets up; we now compare CURRENT.
      4. Fast-collapse exit — current ≤ entry × FAST_STOP_FRACTION (gap protection).
      5. T2 — peak (or current) ≥ realistic_t2 → close.
      6. T1 partial — peak ≥ realistic_t1 → sell half, status → partial_t1
         (after this, breakeven kicks in via _effective_stop).
      7. Early profit protection — age ≥ EARLY threshold AND peak ≥ entry × MULT
         AND no T1 yet → take peak × REALISTIC_FRACTION.
      8. Adaptive time stop — 0DTE: 30 min, weekly: 60 min.
    """
    from lib.option_symbol import current_option_premium_with_source
    now = time.time()
    poll_cutoff = now - MIN_POLL_GAP_SEC
    stats = {"checked": 0, "partials": 0, "closes": 0, "errors": 0,
             "stops": 0, "trails": 0, "early_takes": 0, "time_stops": 0}

    with connect() as c:
        rows = c.execute(
            """SELECT * FROM paper_positions
               WHERE status IN ('open','partial_t1')
               AND (last_checked_at IS NULL OR last_checked_at < ?)
               ORDER BY opened_at DESC""",
            (poll_cutoff,),
        ).fetchall()

        for row in rows:
            stats["checked"] += 1
            try:
                # LOCK HYGIENE (2026-06-11): commit before this position's
                # network fetches. Without this, the first write of the sweep
                # opened a transaction that stayed live through every
                # subsequent position's multi-second API calls — a 20-60s
                # write lock every 20s that produced ~100 "database is
                # locked" failures across collector + flow_stream today.
                # Committing per-iteration shrinks lock-held time to the
                # millisecond write bursts.
                c.commit()
                # ── 1. Peak (Bullflow) — outage-safe ──
                # A failed peak fetch used to `continue`, skipping ALL risk
                # checks for the position that cycle. Now we fall back to the
                # stored peak (floored at entry) and keep managing.
                # Contracts Bullflow's peakReturn doesn't know return 400
                # forever (e.g. MSFT shadows it never saw in flow) — after a
                # few consecutive failures stop asking; the current-quote
                # ratchet below keeps the peak honest.
                fetched_peak = 0.0
                # A2-1 (2026-12-01): Bullflow peakReturn is OFF. Its "peak since
                # open" booked fake +25..+94% peaks on ~1/3 of paper trades within
                # 60 s (entries are priced on the live mid). The peak now
                # ratchets only from live quotes (step 2 below).
                if USE_BULLFLOW_PEAK and _PEAK_FAIL_COUNT.get(row["symbol"], 0) < PEAK_FAIL_GIVEUP:
                    try:
                        pk = client.peak_return(
                            sym=row["symbol"], old_price=row["entry_premium"],
                            trade_timestamp=row["opened_at"],
                        )
                        fetched_peak = float(pk.get("peakPriceSinceTimestamp") or 0)
                        _PEAK_FAIL_COUNT.pop(row["symbol"], None)
                    except Exception as _pe:
                        n_fail = _PEAK_FAIL_COUNT.get(row["symbol"], 0) + 1
                        _PEAK_FAIL_COUNT[row["symbol"]] = n_fail
                        (log.warning if n_fail <= 2 else log.debug)(
                            "    paper: #%d peak fetch failed ×%d (%s)%s",
                            row["id"], n_fail, _pe,
                            " — giving up, using quote ratchet" if n_fail >= PEAK_FAIL_GIVEUP else "")
                peak = max(fetched_peak, float(row["peak_premium"] or 0),
                           float(row["entry_premium"] or 0))

                # ── 2. Current price (yfinance) — REAL drawdown detector ──
                # Only a same-expiry live quote ('yf') counts. 'yf_alt' quotes
                # a DIFFERENT expiry (extra time value masks a 0DTE collapse)
                # and 'bs' is synthetic — both are treated as missing data.
                # NEVER substitute peak for current: peak only ratchets up, so
                # current<=eff_stop would become unsatisfiable and stops would
                # silently turn off (the pre-2026-06-10 behavior).
                # B8 (2026-12-01): mark on the live Robinhood BID first (what a
                # sell would get); Yahoo same-expiry mid is the fallback.
                current, src = None, None
                try:
                    from .rh_quotes import option_quote as _rh_q
                    _q = _rh_q(row["symbol"])
                    if _q and _q.get("bid", 0) > 0:
                        current, src = float(_q["bid"]), "rh"
                except Exception:
                    pass
                if current is None:
                    current, src = current_option_premium_with_source(
                        client, row["symbol"], lookback_seconds=120,
                    )
                if not current or current <= 0 or src not in ("yf", "rh"):
                    current = None

                if current is None:
                    stale_since = _STALE_SINCE.setdefault(row["id"], now)
                    stale_for = now - stale_since
                    _update_unrealized(c, row, peak, now, mark=None)
                    if stale_for >= STALE_QUOTE_FORCE_CLOSE_SEC:
                        fresh = c.execute(
                            "SELECT * FROM paper_positions WHERE id=?", (row["id"],),
                        ).fetchone()
                        eff_stop = _effective_stop(fresh)
                        log.warning("    paper: #%d %s FORCE-CLOSE — no usable quote "
                                    "for %ds (src=%r); closing at eff_stop=$%.2f",
                                    fresh["id"], fresh["underlying"], int(stale_for),
                                    src, eff_stop)
                        _close_position_full(c, fresh, eff_stop, "closed_other", now,
                                             action_type="force_close_stale",
                                             trigger_reason=f"no usable quote {int(stale_for)}s (src={src!r})",
                                             effective_stop=eff_stop, peak=peak)
                        stats["closes"] += 1
                        _STALE_SINCE.pop(row["id"], None)
                    else:
                        log.warning("    paper: #%d %s quote stale %ds (src=%r) — "
                                    "skipping exit checks this cycle",
                                    row["id"], row["underlying"], int(stale_for), src)
                    continue
                _STALE_SINCE.pop(row["id"], None)

                # Fold the live quote into the peak ratchet — without this,
                # a position whose Bullflow peak feed is dead (400s) keeps
                # peak frozen at entry, so T1 partials and the trailing stop
                # can NEVER arm for it.
                peak = max(peak, current)

                # ── 3. Ratchet peak + mark-to-market at CURRENT ──
                _update_unrealized(c, row, peak, now, mark=current)

                # Re-read after _update_unrealized so peak_premium is fresh.
                fresh = c.execute(
                    "SELECT * FROM paper_positions WHERE id=?", (row["id"],),
                ).fetchone()
                age_sec = now - fresh["opened_at"]
                entry = fresh["entry_premium"]
                # Size actually still open — after a T1 partial only half the
                # contracts remain. The notify math below previously used full
                # contracts, overstating closed P&L 2x on partial positions
                # (the DB writes in _close_position_full were always correct).
                remaining_contracts = (fresh["contracts"] * 0.5
                                       if fresh["status"] == "partial_t1"
                                       else fresh["contracts"])

                # ── 4. Effective stop — respects breakeven + trail ──
                eff_stop = _effective_stop(fresh)
                if current <= eff_stop:
                    # Distinguish trail-stop from hard-stop in the log + status.
                    is_trail = eff_stop > fresh["stop_premium"]
                    label = "trailing" if is_trail else "hard"
                    log.info("    paper: #%d %s STOP-OUT (%s) — current=$%.2f ≤ eff_stop=$%.2f "
                             "(orig=$%.2f, peak=$%.2f)",
                             fresh["id"], fresh["underlying"], label,
                             current, eff_stop, fresh["stop_premium"], fresh["peak_premium"] or 0)
                    # Fill at CURRENT, not eff_stop. A triggered stop is a
                    # market order — when price gaps through the level you get
                    # the gapped price, not your stop price. Filling at
                    # eff_stop overstated every stopped exit.
                    _close_position_full(c, fresh, current, "closed_sl", now,
                                         action_type="stop_trail" if is_trail else "stop_hardout",
                                         trigger_reason=f"{label} stop hit (eff_stop=${eff_stop:.2f})",
                                         live_premium=current, effective_stop=eff_stop, peak=peak)
                    stats["closes"] += 1
                    stats["stops"] += 1
                    if is_trail: stats["trails"] += 1
                    try:
                        from .notifier import notify_paper_event
                        realized = (current - entry) * remaining_contracts * 100
                        if not fresh["is_shadow"]: notify_paper_event(
                            event="stop_out", ticker=fresh["underlying"],
                            direction=fresh["direction"], symbol=fresh["symbol"],
                            position_id=fresh["id"],
                            entry_premium=entry, current_premium=current,
                            peak_premium=fresh["peak_premium"], effective_stop=eff_stop,
                            realized_pnl=realized,
                            reason=f"{label} stop hit",
                        )
                    except Exception as _e:
                        log.debug("stop discord push failed: %s", _e)
                    continue

                # ── 5. Fast-collapse — current crashed past hard limit ──
                if current <= entry * FAST_STOP_FRACTION:
                    log.info("    paper: #%d %s FAST-COLLAPSE — current=$%.2f ≤ entry×%.2f",
                             fresh["id"], fresh["underlying"], current, FAST_STOP_FRACTION)
                    _close_position_full(c, fresh, current, "closed_sl", now,
                                         action_type="fast_collapse",
                                         trigger_reason=f"collapsed to {current/entry*100:.0f}% of entry",
                                         live_premium=current, effective_stop=eff_stop, peak=peak)
                    stats["closes"] += 1
                    stats["stops"] += 1
                    try:
                        from .notifier import notify_paper_event
                        realized = (current - entry) * remaining_contracts * 100
                        if not fresh["is_shadow"]: notify_paper_event(
                            event="fast_stop", ticker=fresh["underlying"],
                            direction=fresh["direction"], symbol=fresh["symbol"],
                            position_id=fresh["id"],
                            entry_premium=entry, current_premium=current,
                            peak_premium=fresh["peak_premium"], realized_pnl=realized,
                            reason=f"price collapsed to {current/entry*100:.0f}% of entry",
                        )
                    except Exception as _e:
                        log.debug("fast-stop discord push failed: %s", _e)
                    continue

                # ── 6. T2 reached → RUNNER MODE (not hard close) ──
                # Pre-2026-06-08 we hard-closed at realistic_t2 here. Under
                # the base-hits-plus-runners philosophy, T2 is no longer an
                # exit — it's where the trail tightens (handled by
                # _effective_stop). Position closes when the runner trail
                # (peak × 0.85 or × 0.90 once 2x+) gets hit by current price,
                # which fires in the stop-out block above. We log a one-shot
                # milestone the first time peak crosses T2 so /paper shows it.
                t2 = fresh["realistic_t2"]
                if RUNNER_ENABLED and t2 and peak >= t2:
                    # sqlite3.Row has no .get() — indexing only. The .get() call
                    # here used to raise AttributeError every cycle for any T2+
                    # position, silently killing T1/early/time checks below.
                    if not (fresh["notes"] or "").startswith("T2"):
                        runner_factor = (RUNNER_TRAIL_TIGHT_FACTOR
                                          if peak >= entry * RUNNER_TRAIL_TIGHTEN
                                          else RUNNER_TRAIL_FACTOR)
                        c.execute(
                            "UPDATE paper_positions SET notes = ? WHERE id = ?",
                            (f"T2 reached @ ${peak:.2f} — runner mode (×{runner_factor})",
                             fresh["id"]),
                        )
                        log.info("    paper: #%d %s T2 reached @ $%.2f — runner mode, "
                                 "trailing peak × %.2f",
                                 fresh["id"], fresh["underlying"], peak, runner_factor)
                        record_management_action(
                            c, position_id=fresh["id"], action_type="runner_on",
                            trigger_reason=f"peak ${peak:.2f} >= T2 ${t2:.2f} — trail ×{runner_factor:.2f}",
                            live_premium=current, effective_stop=peak * runner_factor,
                            peak_premium_at_action=peak,
                            status_before=fresh["status"], status_after=fresh["status"])
                        try:
                            from .notifier import notify_paper_event
                            if not fresh["is_shadow"]: notify_paper_event(
                                event="runner_on", ticker=fresh["underlying"],
                                direction=fresh["direction"], symbol=fresh["symbol"],
                                position_id=fresh["id"],
                                entry_premium=entry, current_premium=current,
                                peak_premium=peak,
                                target_2=fresh["realistic_t2"],
                                effective_stop=peak * runner_factor,
                                reason=f"T2 hit. Trailing peak × {runner_factor:.2f} — letting it run.",
                            )
                        except Exception as _e:
                            log.debug("runner discord push failed: %s", _e)
                    # Fall through; runner trail handled by _effective_stop next cycle
                elif peak >= (t2 or 0) > 0:
                    # Runner mode disabled — preserve legacy hard-close behavior
                    _close_position_full(c, fresh, t2, "closed_t2", now,
                                         action_type="T2_close",
                                         trigger_reason=f"peak ${peak:.2f} >= realistic_t2 ${t2:.2f}",
                                         live_premium=current, peak=peak)
                    stats["closes"] += 1
                    continue

                # ── 7. T1 partial — sell half, then breakeven kicks in ──
                # Fill convention: a resting limit at realistic_t1 fills when
                # price trades through it (peak >= level). Touch-fills are the
                # standard optimistic limit-order assumption; realistic_t1
                # already discounts the raw target by REALISTIC_FRACTION.
                # A2-1: T1 triggers on the LIVE quote reaching it, not on a peak.
                if fresh["status"] == "open" and current >= fresh["realistic_t1"]:
                    _close_position_partial(c, fresh, fresh["realistic_t1"], "T1", now,
                                            action_type="T1_partial",
                                            trigger_reason=f"peak ${peak:.2f} >= realistic_t1 ${fresh['realistic_t1']:.2f}",
                                            live_premium=current, effective_stop=eff_stop, peak=peak)
                    stats["partials"] += 1
                    log.info("    paper: #%d %s T1 hit @ $%.2f — remainder now BREAKEVEN-protected",
                             fresh["id"], fresh["underlying"], fresh["realistic_t1"])
                    try:
                        from .notifier import notify_paper_event
                        t1_realized = (fresh["realistic_t1"] - entry) * (fresh["contracts"] * 0.5) * 100
                        if not fresh["is_shadow"]: notify_paper_event(
                            event="t1_partial", ticker=fresh["underlying"],
                            direction=fresh["direction"], symbol=fresh["symbol"],
                            position_id=fresh["id"],
                            entry_premium=entry, current_premium=current,
                            peak_premium=peak,
                            target_1=fresh["realistic_t1"], target_2=fresh["realistic_t2"],
                            realized_pnl=t1_realized,
                            reason="Sold ½ at T1 — runner is breakeven-protected",
                        )
                    except Exception as _e:
                        log.debug("t1 discord push failed: %s", _e)
                    continue

                # ── 8. Early profit protection ──
                if (fresh["status"] == "open"
                        and age_sec >= EARLY_PROFIT_PROTECT_AGE_SEC
                        and peak >= entry * EARLY_PROFIT_PROTECT_MULT):
                    # Exit at CURRENT — this is a market-out decision made now,
                    # not a fill we somehow got near the peak. (The old
                    # peak-derived take_at could book an exit price the market
                    # no longer offers.)
                    take_at = current
                    log.info("    paper: #%d %s EARLY-PROFIT — age=%dm peak=%.0f%% gain; "
                             "T1 not hit, taking at current $%.2f",
                             fresh["id"], fresh["underlying"], int(age_sec/60),
                             (peak/entry - 1) * 100, take_at)
                    _close_position_full(c, fresh, take_at, "closed_other", now,
                                         action_type="early_profit",
                                         trigger_reason=f"age {int(age_sec/60)}m, peak +{(peak/entry-1)*100:.0f}% pre-T1",
                                         live_premium=current, effective_stop=eff_stop, peak=peak)
                    stats["closes"] += 1
                    stats["early_takes"] += 1
                    try:
                        from .notifier import notify_paper_event
                        realized = (take_at - entry) * fresh["contracts"] * 100
                        if not fresh["is_shadow"]: notify_paper_event(
                            event="early_take", ticker=fresh["underlying"],
                            direction=fresh["direction"], symbol=fresh["symbol"],
                            position_id=fresh["id"],
                            entry_premium=entry, current_premium=current,
                            peak_premium=peak, realized_pnl=realized,
                            reason=f"age={int(age_sec/60)}m, peak +{(peak/entry-1)*100:.0f}% — "
                                   f"taking base hit before theta erodes it",
                        )
                    except Exception as _e:
                        log.debug("early-take discord push failed: %s", _e)
                    continue

                # ── 8a. B2 (2026-12-01): thesis stop on the UNDERLYING. If spot
                # trades through the plan's stop (one node beyond the deflection),
                # the idea is wrong whatever the option shows. ──
                _ps = _plan_stop_hit(fresh)
                if _ps:
                    fill = current
                    log.info("    paper: #%d %s THESIS STOP (%s) @ $%.2f",
                             fresh["id"], fresh["underlying"], _ps, fill)
                    _close_position_full(c, fresh, fill, "closed_sl", now,
                                         action_type="thesis_stop",
                                         trigger_reason=_ps,
                                         live_premium=current, effective_stop=eff_stop, peak=peak)
                    stats["closes"] += 1
                    stats["stops"] += 1
                    continue

                # ── 8b. A4 (2026-12-01): never hold into expiry. Any position
                # whose contract expires today is flattened at 15:45 ET. ──
                if _expires_today(fresh["symbol"]) and _et_hhmm() >= ZERO_DTE_FLATTEN_HHMM:
                    fill = current
                    log.info("    paper: #%d %s EXPIRY FLATTEN 15:45 @ $%.2f",
                             fresh["id"], fresh["underlying"], fill)
                    _close_position_full(c, fresh, fill, "closed_time", now,
                                         action_type="expiry_flatten",
                                         trigger_reason="0DTE flatten 15:45 ET",
                                         live_premium=current, effective_stop=eff_stop, peak=peak)
                    stats["closes"] += 1
                    stats["time_stops"] += 1
                    continue

                # ── 9. Time stop — base position only. A4: the runner (after
                # the T1 partial, or once peak reached T2) exits on its trail
                # or the expiry flatten, never on the clock. ──
                _is_runner = (fresh["status"] == "partial_t1"
                              or (RUNNER_ENABLED and fresh["realistic_t2"]
                                  and peak >= fresh["realistic_t2"]))
                ts_window = _time_stop_for(fresh["dte_at_open"])
                if age_sec >= ts_window and not _is_runner:
                    # Exit at CURRENT — a time stop is "get me out now", and
                    # now trades at current. The old peak-anchored fill
                    # (entry + 80% of peak excursion) booked exits the market
                    # wasn't offering anymore.
                    fill = current
                    log.info("    paper: #%d %s TIME-STOP (%dm window, age=%dm) @ $%.2f",
                             fresh["id"], fresh["underlying"], int(ts_window/60),
                             int(age_sec/60), fill)
                    _close_position_full(c, fresh, fill, "closed_time", now,
                                         action_type="time_stop",
                                         trigger_reason=f"{int(ts_window/60)}m time stop (age {int(age_sec/60)}m)",
                                         live_premium=current, effective_stop=eff_stop, peak=peak)
                    stats["closes"] += 1
                    stats["time_stops"] += 1
                    try:
                        from .notifier import notify_paper_event
                        realized = (fill - entry) * remaining_contracts * 100
                        if not fresh["is_shadow"]: notify_paper_event(
                            event="time_stop", ticker=fresh["underlying"],
                            direction=fresh["direction"], symbol=fresh["symbol"],
                            position_id=fresh["id"],
                            entry_premium=entry, current_premium=current,
                            peak_premium=peak, realized_pnl=realized,
                            reason=f"{int(ts_window/60)}m time stop ({int(age_sec/60)}m age) — closed at current",
                        )
                    except Exception as _e:
                        log.debug("time-stop discord push failed: %s", _e)
                    continue

            except Exception as e:
                stats["errors"] += 1
                # ROLL BACK before continuing (council find 2026-06-11): an
                # exception can land BETWEEN the positions UPDATE and the
                # account UPDATE inside a close helper. Without this rollback,
                # the next iteration's commit would permanently persist the
                # half-applied pair — a position marked closed whose proceeds
                # never reached the balance. Rollback discards any partial
                # writes since the last (atomic, in-helper) commit.
                try:
                    c.rollback()
                except Exception:
                    pass
                # WARNING, not debug — a swallowed exception here means a live
                # position went unmanaged this cycle. Two production bugs
                # (client NameError, Row.get AttributeError) hid in this
                # except at debug level.
                log.warning("  paper update FAILED for #%d %s: %s",
                            row["id"], row["symbol"], e, exc_info=True)

    if stats["checked"] or stats["closes"]:
        log.info("  paper: checked=%d partials=%d closes=%d "
                 "(stops=%d trails=%d early=%d time=%d) errors=%d",
                 stats["checked"], stats["partials"], stats["closes"],
                 stats["stops"], stats["trails"], stats["early_takes"],
                 stats["time_stops"], stats["errors"])
    return stats


# ---------- Public entry points called from flow.py / shanseeker.py ----------

def consider_alert(alert_dict: dict, tier: str, plan_dict: dict,
                    is_ticker_conflicted: bool = False) -> Optional[int]:
    """Called by flow.py when a flow alert fires. Decide + open if approved.

    Every decision (take OR skip) is logged to `paper_decisions` so the Paper
    page can show what's happening behind the scenes.
    """
    decision = decide_alert_trade(alert_dict, tier, is_ticker_conflicted)
    underlying = alert_dict.get("underlying", "")
    direction = "bullish" if plan_dict.get("is_call") else "bearish"
    trigger_ref = alert_dict.get("symbol", "")
    if not decision.take:
        log_decision(source=f"alert_{tier}", underlying=underlying,
                      direction=direction, reason=decision.reason, taken=False,
                      trigger_ref=trigger_ref)
        return None
    decision = upgrade_to_ultra_if_confluence(decision, underlying, direction)
    return open_position(
        underlying=alert_dict.get("underlying", ""),
        symbol=alert_dict.get("symbol", ""),
        is_call=bool(plan_dict.get("is_call")),
        strike=float(plan_dict.get("strike") or 0),
        dte=plan_dict.get("dte"),
        direction=direction,
        entry_premium=float(plan_dict.get("entry_premium") or 0),
        target_1_premium=float(plan_dict.get("target_1_premium") or 0),
        target_2_premium=float(plan_dict.get("target_2_premium") or 0),
        stop_premium=float(plan_dict.get("stop_premium") or 0),
        trigger_source=f"alert_{tier}",
        trigger_ref=alert_dict.get("symbol", ""),
        decision=decision,
    )
