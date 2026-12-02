"""SQLite-backed GEX snapshot history.

We store every snapshot keyed by (ticker, captured_at) so we can analyze
how GEX is changing throughout the day.
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Iterator

from .bullflow import GexSnapshot, StrikeRow
from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    captured_at REAL NOT NULL,       -- unix seconds, local capture
    as_of TEXT NOT NULL,             -- ISO string from API
    spot_price REAL NOT NULL,
    total_net_gex REAL NOT NULL,
    total_call_gex REAL NOT NULL,
    total_put_gex REAL NOT NULL,
    strikes_json TEXT NOT NULL       -- full strike array
);

CREATE INDEX IF NOT EXISTS idx_snapshots_ticker_time
  ON snapshots(ticker, captured_at DESC);

CREATE TABLE IF NOT EXISTS flow_alerts (
    id TEXT PRIMARY KEY,
    captured_at REAL NOT NULL,
    underlying TEXT NOT NULL,
    alert_type TEXT NOT NULL,
    alert_name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    is_call INTEGER NOT NULL,
    strike REAL,
    alert_premium REAL NOT NULL,
    average_fill_price REAL NOT NULL,
    timestamp REAL NOT NULL,
    raw_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_alerts_underlying_time
  ON flow_alerts(underlying, captured_at DESC);

CREATE TABLE IF NOT EXISTS alerts_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fired_at REAL NOT NULL,
    ticker TEXT NOT NULL,
    setup_type TEXT NOT NULL,
    direction TEXT NOT NULL,
    horizon TEXT NOT NULL,
    confidence INTEGER NOT NULL,
    target_strike REAL,
    entry_spot REAL NOT NULL,
    thesis TEXT,
    reasons_json TEXT,
    flow_count INTEGER DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    current_spot REAL,
    max_favorable_spot REAL,
    max_adverse_spot REAL,
    current_return_pct REAL,
    max_return_pct REAL,
    min_return_pct REAL,
    resolved_at REAL,
    last_updated REAL
);

CREATE INDEX IF NOT EXISTS idx_alerts_log_fired_at
  ON alerts_log(fired_at DESC);
CREATE INDEX IF NOT EXISTS idx_alerts_log_ticker_status
  ON alerts_log(ticker, status);

-- Setup candidate lifecycle: every setup the detector returns above the
-- 'watching' threshold (calib_conf >= 60) gets a row here, upserted by
-- (ticker, setup_type, direction, target_strike). status moves
-- watching -> fired (linked to alerts_log via fired_alert_id) or
-- watching -> dropped (no re-appearance for 30min). Tracks confidence
-- trajectory and spot-at-first-seen so we can later answer "how long was
-- it watched before it fired" and "did watching predict outcome".
CREATE TABLE IF NOT EXISTS setup_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    setup_type TEXT NOT NULL,
    direction TEXT NOT NULL,
    target_strike REAL,
    horizon TEXT,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    cycles_seen INTEGER DEFAULT 1,
    current_conf INTEGER NOT NULL,
    max_conf_seen INTEGER NOT NULL,
    raw_conf INTEGER,
    calibration_note TEXT,
    vanna_agreement TEXT,
    entry_spot_at_first_seen REAL,
    current_spot REAL,
    status TEXT NOT NULL DEFAULT 'watching',  -- 'watching' | 'fired' | 'dropped'
    fired_at REAL,
    fired_alert_id INTEGER,
    dropped_at REAL,
    conf_history_json TEXT                     -- JSON list of [ts, conf] samples
);
CREATE INDEX IF NOT EXISTS idx_setup_candidates_status
  ON setup_candidates(status, last_seen DESC);
CREATE INDEX IF NOT EXISTS idx_setup_candidates_key
  ON setup_candidates(ticker, setup_type, direction, target_strike, status);

-- Live alert journaling: forward-track every MEGA/grenade flow alert.
-- Filled at alert fire time, then updated periodically via Bullflow peak_return.
CREATE TABLE IF NOT EXISTS alert_journal (
    id TEXT PRIMARY KEY,                  -- matches flow_alerts.id
    captured_at REAL NOT NULL,
    underlying TEXT NOT NULL,
    symbol TEXT NOT NULL,                 -- option OCC symbol
    alert_name TEXT NOT NULL,
    tier TEXT NOT NULL,                   -- mega | grenade | normal
    is_call INTEGER NOT NULL,
    strike REAL NOT NULL,
    dte_at_alert INTEGER,
    direction TEXT NOT NULL,              -- bullish | bearish
    entry_premium REAL NOT NULL,
    target_1_premium REAL NOT NULL,
    target_2_premium REAL NOT NULL,
    stop_premium REAL NOT NULL,
    peak_premium REAL,                    -- highest price hit (from peak_return)
    peak_return_pct REAL,                 -- peak % return at that high
    t1_hit INTEGER DEFAULT 0,             -- 1 if peak >= target_1
    t2_hit INTEGER DEFAULT 0,             -- 1 if peak >= target_2
    stop_inferred INTEGER DEFAULT 0,      -- 1 if peak <= stop (trade likely stopped out)
    last_checked_at REAL,
    status TEXT NOT NULL DEFAULT 'pending',  -- pending | finalized
    finalized_at REAL,
    raw_alert_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_journal_status_captured
  ON alert_journal(status, captured_at DESC);
CREATE INDEX IF NOT EXISTS idx_journal_underlying
  ON alert_journal(underlying, captured_at DESC);
CREATE INDEX IF NOT EXISTS idx_journal_tier
  ON alert_journal(tier, captured_at DESC);

-- Paper trading: Mimir takes the trades it suggests using a fictional bankroll.
CREATE TABLE IF NOT EXISTS paper_account (
    id INTEGER PRIMARY KEY,             -- always 1 (singleton row)
    starting_balance REAL NOT NULL,
    balance REAL NOT NULL,              -- current cash
    realized_pnl REAL NOT NULL DEFAULT 0,
    unrealized_pnl REAL NOT NULL DEFAULT 0,
    total_trades INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0,
    losses INTEGER NOT NULL DEFAULT 0,
    opened_at REAL NOT NULL,
    last_updated REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opened_at REAL NOT NULL,
    closed_at REAL,
    trigger_source TEXT NOT NULL,        -- 'alert_mega'|'alert_grenade'|'setup'|'confluence'
    trigger_ref TEXT,                    -- ID of the alert or setup that triggered
    conviction_label TEXT,               -- 'STANDARD'|'HIGH'|'ULTRA'
    underlying TEXT NOT NULL,
    symbol TEXT,                         -- option OCC symbol (if from alert)
    is_call INTEGER NOT NULL,
    strike REAL NOT NULL,
    dte_at_open INTEGER,
    direction TEXT NOT NULL,             -- 'bullish'|'bearish'
    entry_premium REAL NOT NULL,
    contracts REAL NOT NULL,             -- fractional allowed (paper)
    cost_basis REAL NOT NULL,            -- contracts × entry_premium × 100
    target_1_premium REAL NOT NULL,
    target_2_premium REAL NOT NULL,
    stop_premium REAL NOT NULL,
    realistic_t1 REAL NOT NULL,          -- 80% of T1 (entry + (T1-entry) × 0.8)
    realistic_t2 REAL NOT NULL,
    -- Lifecycle state:
    status TEXT NOT NULL DEFAULT 'open', -- open|partial_t1|closed_t1|closed_t2|closed_sl|closed_time|closed_other
    t1_filled_at REAL,
    t1_fill_price REAL,
    t2_filled_at REAL,
    t2_fill_price REAL,
    sl_filled_at REAL,
    sl_fill_price REAL,
    peak_premium REAL,
    realized_pnl REAL DEFAULT 0,
    unrealized_pnl REAL DEFAULT 0,
    last_checked_at REAL,
    notes TEXT
);
CREATE INDEX IF NOT EXISTS idx_paper_status
  ON paper_positions(status, opened_at DESC);
CREATE INDEX IF NOT EXISTS idx_paper_underlying
  ON paper_positions(underlying, opened_at DESC);

-- Paper decisions — every paper-trade evaluation gets logged here, even skips.
-- This is the visibility layer the user needs: "where is paper firing trades,
-- and where is it choosing not to fire, and why?" Without this, gate-skips
-- are silent — you can't tell whether the engine is broken, too strict, or
-- just disciplined.
CREATE TABLE IF NOT EXISTS paper_decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    decided_at REAL NOT NULL,
    source TEXT NOT NULL,                 -- 'alert_mega'|'alert_grenade'|'setup'|'setup_high_conf'
    trigger_ref TEXT,                     -- alert id / setup id / option symbol
    underlying TEXT NOT NULL,
    direction TEXT,                       -- 'bullish'|'bearish' (null if N/A)
    setup_type TEXT,                      -- pin_magnet/wall_rejection/... or null
    confidence REAL,                      -- the setup conf if relevant
    taken INTEGER NOT NULL,               -- 1 if we opened a position, 0 if skipped
    reason TEXT NOT NULL,                 -- decision.reason — short, human-readable
    conviction TEXT,                      -- STANDARD|HIGH|ULTRA (if taken)
    position_id INTEGER                   -- FK to paper_positions.id (if taken)
);
CREATE INDEX IF NOT EXISTS idx_paper_decisions_recent
  ON paper_decisions(decided_at DESC);
CREATE INDEX IF NOT EXISTS idx_paper_decisions_ticker
  ON paper_decisions(underlying, decided_at DESC);

-- Per-trade management-action log (rich record, 2026-06-23). One row per
-- management decision on a paper position (T1 partial, runner trail, stop,
-- early-profit, time-stop, ...), capturing the live premium + effective stop
-- at that cycle. Lets us reconstruct exactly HOW Mimir handled each trade and
-- compute capture ratio vs the ideal base-hit+runner. Best-effort logging:
-- a failure to record an action must NEVER block the management decision.
CREATE TABLE IF NOT EXISTS paper_management_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id INTEGER NOT NULL,            -- FK to paper_positions.id
    action_at REAL NOT NULL,
    action_type TEXT NOT NULL,               -- T1_partial|T2_close|runner_trail|stop_trail|stop_hardout|fast_collapse|early_profit|time_stop
    trigger_reason TEXT,                     -- short human-readable why
    live_premium REAL,                       -- current mark at the action cycle
    effective_stop REAL,                     -- _effective_stop() at that cycle
    peak_premium_at_action REAL,
    fill_price REAL,                         -- fill if the action sold/closed
    contracts_affected REAL,
    status_before TEXT,
    status_after TEXT,
    realized_pnl_increment REAL,             -- P&L booked by this action
    notes TEXT
);
CREATE INDEX IF NOT EXISTS idx_mgmt_position_action
  ON paper_management_actions(position_id, action_at);

-- Daily watchlist — output of the premarket scanner.
-- One row per scan date; current_watchlist() reads this to pick the runtime universe.
CREATE TABLE IF NOT EXISTS daily_watchlist (
    date_str TEXT PRIMARY KEY,             -- YYYY-MM-DD (US/Eastern)
    generated_at REAL NOT NULL,
    tickers_json TEXT NOT NULL,            -- JSON list of 15 tickers
    scan_report_json TEXT,                 -- full per-ticker scores + signals for the /premarket page
    universe_size INTEGER,                 -- how many we scanned
    method TEXT                            -- 'premarket_scan' | 'manual'
);

-- Manual ticker additions — for the user's per-day picks beyond BASE_WATCHLIST.
-- Augments (not replaces) the daily_watchlist and BASE_WATCHLIST.
-- current_watchlist() unions these in. Persists across premarket-scan overwrites.
CREATE TABLE IF NOT EXISTS manual_tickers (
    date_str TEXT NOT NULL,                -- YYYY-MM-DD (US/Eastern)
    ticker TEXT NOT NULL,                  -- uppercase symbol
    added_at REAL NOT NULL,                -- when user added it
    note TEXT,                             -- optional reason / context
    PRIMARY KEY (date_str, ticker)
);

-- AI synthesis notes — cached output of the Claude synthesis layer (morning
-- brief / EOD review / explain-this). Synthesis only, never a trade signal.
CREATE TABLE IF NOT EXISTS ai_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,              -- 'morning_brief' | 'eod_review' | 'explain'
    ticker TEXT,                     -- NULL for brief/review; set for explain
    created_at REAL NOT NULL,
    model TEXT,
    text TEXT NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    cost_usd REAL,
    meta_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_ai_notes_kind
  ON ai_notes(kind, ticker, created_at DESC);

-- Process heartbeat — liveness + version visibility for the collector and the
-- flow stream. Lets /health show "is it alive, how stale, and is it running
-- old code?" (the stale-collector gap that hid the Vanna/edge changes).
CREATE TABLE IF NOT EXISTS process_heartbeat (
    process TEXT PRIMARY KEY,         -- 'collector' | 'flow_stream'
    pid INTEGER,
    started_at REAL NOT NULL,
    last_beat REAL NOT NULL,
    cycle INTEGER DEFAULT 0,
    status TEXT,                      -- 'started' | 'ok' | 'error'
    meta_json TEXT
);

-- Vanna posture cache — latest 0-7 DTE VEX posture per ticker. Refreshed
-- throttled by the collector (one ticker/cycle) so netvex calls don't compete
-- hard with netgex for the shared 1-req/5s budget. Read at setup-fire time to
-- tag alerts with vanna_agreement (confluence experiment — measured on /edge).
CREATE TABLE IF NOT EXISTS vanna_snapshots (
    ticker TEXT PRIMARY KEY,
    captured_at REAL NOT NULL,
    net_vex_0_7 REAL,
    posture TEXT,                    -- 'long_vanna' | 'short_vanna'
    vol_response TEXT,               -- 'dampens_vol_moves' | 'chases_vol_moves'
    top_nodes_json TEXT
);

-- Signal outcomes — unified forward-tracking for signal types NOT already
-- tracked elsewhere (premarket picks, swing setups). Day-trade setups live in
-- alerts_log; flow alerts live in alert_journal. The edge report aggregates
-- all three. Tracks underlying-price MFE/MAE relative to the signal direction.
CREATE TABLE IF NOT EXISTS signal_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_type TEXT NOT NULL,       -- 'premarket_pick' | 'swing_setup'
    subtype TEXT,                    -- setup_type, or 'hot_add'
    ticker TEXT NOT NULL,
    direction TEXT,                  -- 'bullish' | 'bearish' | 'neutral'
    confidence REAL,
    created_at REAL NOT NULL,
    horizon_hours REAL NOT NULL,     -- how long to track before finalizing
    entry_spot REAL NOT NULL,
    target_1_spot REAL,
    target_2_spot REAL,
    stop_spot REAL,
    -- forward tracking (underlying price)
    current_spot REAL,
    mfe_pct REAL DEFAULT 0,          -- max favorable excursion %, in signal direction
    mae_pct REAL DEFAULT 0,          -- max adverse excursion % (negative)
    peak_favorable_spot REAL,
    peak_adverse_spot REAL,
    t1_hit INTEGER DEFAULT 0,
    t2_hit INTEGER DEFAULT 0,
    stop_hit INTEGER DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'tracking',  -- 'tracking' | 'finalized'
    finalized_at REAL,
    last_checked_at REAL,
    meta_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_signal_outcomes_status
  ON signal_outcomes(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_signal_outcomes_type
  ON signal_outcomes(signal_type, subtype);

-- Earnings calendar cache — refreshed daily by the swing scanner if yfinance
-- is available. Display flag only; no scoring impact. NULL date means we
-- looked but found nothing scheduled.
CREATE TABLE IF NOT EXISTS earnings_calendar (
    ticker TEXT PRIMARY KEY,
    next_earnings_date TEXT,                -- YYYY-MM-DD or NULL
    fetched_at REAL NOT NULL,
    source TEXT
);

-- Swing trades watchlist — user-curated swing setups they want to follow / trade.
-- Distinct from `swing_watchlist` (which is the raw scan output). This table
-- holds the trades the user has explicitly "starred" off a scan plus their
-- lifecycle state (watching → entered → closed/dismissed).
CREATE TABLE IF NOT EXISTS swing_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    setup TEXT NOT NULL,
    direction TEXT NOT NULL,                -- 'bullish' | 'bearish'
    confidence REAL,
    score REAL,
    sector TEXT,
    entry_low REAL,
    entry_high REAL,
    target_1 REAL,
    target_2 REAL,
    stop REAL,
    ideal_dte INTEGER,
    trade_action TEXT,                      -- 'BUY CALL' | 'BUY PUT'
    trade_strike REAL,
    trade_dte INTEGER,
    trade_moneyness TEXT,
    spot_at_add REAL,
    -- Option contract tracking (captured at add-time via Bullflow peakReturn).
    -- These let you see the premium for the suggested strike on /trades and
    -- watch it move over time.
    option_symbol TEXT,                     -- OCC: O:NVDA260612C00250000
    expiration_date TEXT,                   -- YYYY-MM-DD
    premium_at_add REAL,                    -- premium when this row was added
    current_premium REAL,                   -- last refreshed premium
    premium_last_fetched REAL,              -- unix seconds of last refresh
    status TEXT NOT NULL DEFAULT 'watching', -- 'watching' | 'entered' | 'closed' | 'dismissed'
    entered_at REAL,
    entered_price REAL,                     -- premium paid per contract (per share)
    entered_contracts REAL,                 -- # contracts
    closed_at REAL,
    closed_price REAL,
    realized_pnl REAL,
    notes TEXT,
    added_at REAL NOT NULL,
    last_updated REAL NOT NULL,
    reasons_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_swing_trades_status
  ON swing_trades(status, added_at DESC);
CREATE INDEX IF NOT EXISTS idx_swing_trades_ticker
  ON swing_trades(ticker, status);

-- Swing outcomes — per-pick post-hoc scoring. One row per (scan_date, ticker,
-- setup, direction) that we've ever called. The grader walks daily bars after
-- `first_called_at`, watches for hit_t1 / hit_t2 / hit_stop / expired, and
-- writes the result here. Powers the swing edge gate.
CREATE TABLE IF NOT EXISTS swing_outcomes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    first_called_date TEXT NOT NULL,         -- YYYY-MM-DD of first scan that surfaced this pick
    ticker TEXT NOT NULL,
    setup TEXT NOT NULL,
    direction TEXT NOT NULL,                 -- 'bullish' | 'bearish'
    confidence REAL,
    score REAL,
    entry_low REAL, entry_high REAL,
    target_1 REAL, target_2 REAL, stop REAL,
    ideal_dte INTEGER,
    -- Outcome computed by post-hoc grader:
    outcome TEXT,                            -- 'hit_t1' | 'hit_t2' | 'hit_stop' | 'expired' | 'pending'
    hit_t1_date  TEXT,                       -- YYYY-MM-DD if T1 was tagged within window
    hit_t2_date  TEXT,
    hit_stop_date TEXT,
    days_to_outcome INTEGER,                 -- bars from first_called to first event
    max_favorable_pct REAL,                  -- best % move toward target during window
    max_adverse_pct REAL,                    -- worst % move against during window
    bars_observed INTEGER,                   -- how many daily bars went into this grading
    graded_at REAL,
    UNIQUE(first_called_date, ticker, setup, direction)
);
CREATE INDEX IF NOT EXISTS idx_swing_outcomes_bucket
  ON swing_outcomes(setup, direction, outcome);
CREATE INDEX IF NOT EXISTS idx_swing_outcomes_date
  ON swing_outcomes(first_called_date DESC);

-- Swing watchlist — output of the after-hours swing scanner.
-- 1-4 week setups. Separate from daily_watchlist (which is for 0-3 DTE picks)
-- because the swing universe is bigger and the scoring is different.
CREATE TABLE IF NOT EXISTS swing_watchlist (
    date_str TEXT PRIMARY KEY,             -- YYYY-MM-DD (US/Eastern)
    generated_at REAL NOT NULL,
    picks_json TEXT NOT NULL,              -- JSON list of pick dicts (ticker, setup, direction, levels, conf, score)
    report_json TEXT,                      -- full per-ticker report for the /swing page
    universe_size INTEGER,
    method TEXT                            -- 'swing_scan' | 'manual'
);
"""


def _migrate_alert_journal(conn: sqlite3.Connection) -> None:
    """Add columns to alert_journal that came after launch."""
    new_cols = [
        ("gex_agreement", "TEXT"),         # 'agrees' | 'opposes' | 'unknown'
        ("hour_of_day_et", "INTEGER"),     # 0-23, US/Eastern
        ("peak_at_15min", "REAL"),         # peak premium 15min after fire
        ("peak_at_30min", "REAL"),         # peak premium 30min after fire
    ]
    existing = {r[1] for r in conn.execute("PRAGMA table_info(alert_journal)").fetchall()}
    for name, sqltype in new_cols:
        if name not in existing:
            try:
                conn.execute(f"ALTER TABLE alert_journal ADD COLUMN {name} {sqltype}")
            except sqlite3.OperationalError:
                pass


def _migrate_alerts_log(conn: sqlite3.Connection) -> None:
    """Vanna confluence columns added 2026-05-20 (experiment, measured on /edge).
    raw_confidence + calibration columns added 2026-05-29 (empirical recalibration).
    first_touch + timing columns added 2026-05-29 (MFE/MAE order tracking — without
    these we couldn't tell whether a +80% MFE trade went up first or stopped out
    first; every prior win-rate claim was therefore unverifiable)."""
    new_cols = [
        ("vanna_agreement", "TEXT"),     # 'confirms' | 'opposes' | 'neutral'
        ("vanna_posture", "TEXT"),       # 'long_vanna' | 'short_vanna'
        ("raw_confidence", "INTEGER"),   # detector output before calibration
        ("calibration_note", "TEXT"),    # "raw 88 -> 95 (NVDA +10, 15ET +5, ...)"
        ("time_to_mfe_sec", "REAL"),     # seconds from fire to peak favorable
        ("time_to_mae_sec", "REAL"),     # seconds from fire to peak adverse
        ("first_touch", "TEXT"),         # 'favorable' | 'adverse' | 'tie' | 'flat'
        ("would_stop_out", "INTEGER"),   # 1 if adverse 0.5% spot move hit before favorable 0.5%
        ("stop_threshold_pct", "REAL"),  # the spot-% threshold used for would_stop_out
        # --- alert lifecycle (added 2026-06-03) ---
        # Two-layer state machine: system_state is auto-derived from price/GEX,
        # user_state is what the trader has manually marked. Combo matters —
        # "system: invalidated + user: entered" is the highest-priority Discord ping.
        ("system_state", "TEXT"),        # looking_to_enter|active|approaching_target|hit_target|invalidated|stopped_out|expired
        ("user_state", "TEXT"),          # untracked|watching|entered|partial|closed
        ("entered_at", "REAL"),          # unix ts when user marked 'entered'
        ("entry_price_actual", "REAL"),  # user-supplied fill price (optional)
        ("took_t1_at", "REAL"),
        ("took_t1_price", "REAL"),
        ("closed_at", "REAL"),
        ("exit_price_actual", "REAL"),
        ("invalidated_at", "REAL"),
        ("invalidation_reason", "TEXT"), # short human-readable why
        # --- option P&L track (added 2026-06-04) ---
        # Snapshot the option contract + its premium at fire time on EVERY alert.
        # This lets /edge grade by option-dollar return, not just underlying %.
        # Source tag tells us which lookup branch worked (yf live / yf_alt / bs estimate).
        ("option_symbol_at_fire", "TEXT"),     # OCC symbol of the recommended contract
        ("option_premium_at_fire", "REAL"),    # premium $ at fire time
        ("option_premium_source", "TEXT"),     # 'yf'|'yf_alt'|'bs'|'none' — accuracy signal
        ("option_strike_at_fire", "REAL"),
        ("option_is_call_at_fire", "INTEGER"),
        ("option_dte_at_fire", "INTEGER"),
        # Tracking the option's current premium + peak for MFE/MAE in $ space:
        ("option_premium_current", "REAL"),
        ("option_premium_peak", "REAL"),       # max favorable premium seen since fire
        ("option_premium_trough", "REAL"),     # min adverse premium seen since fire
        ("option_premium_last_checked", "REAL"),
        # --- regime context at fire time (added 2026-06-09) ---
        # Stamping IV direction, GEX-sign, and vanna posture per fire so any
        # future regime-edge backtest has the full 3-D context per alert.
        # Empirical 2-D offsets already live in lib/dealer_regime.py; the 3rd
        # (vanna) dimension joins once ~50 fires per cell are available.
        ("iv_regime_at_fire", "TEXT"),         # 'IV_UP' | 'IV_DOWN' | 'IV_FLAT' | 'NA'
        ("gex_sign_at_fire", "TEXT"),          # 'pos' | 'neg' | 'neutral' | 'na'
        ("vanna_posture_at_fire", "TEXT"),     # 'long_vanna' | 'short_vanna' | 'na'
        ("vanna_net_vex_at_fire", "REAL"),     # raw net_vex_0_7 for forensic recompute
        # --- 2026-12-02: context + honest option tracking ---
        ("context_json", "TEXT"),              # lib/signal_context.py snapshot at fire
        ("option_premium_at_result", "REAL"),  # option bid when the plan hit T1 / stop
        ("option_peak_at", "REAL"),            # epoch when option_premium_peak was set
        # --- SESSION-CAPPED (horizon-true) P&L (added 2026-06-10) ---
        # The headline MFE/MAE track up to 8h for 0DTE and across overnight
        # gaps — 67% of measured 0DTE peaks arrived AFTER the option expired.
        # These columns cap the window at what the instrument could actually
        # capture: 0dte = same-day 16:00 ET, weekly = expiry Friday 16:00 ET,
        # swing = unchanged 21d. ALL strategy calibration should use these.
        ("mfe_session_pct", "REAL"),           # peak favorable within tradeable window
        ("mae_session_pct", "REAL"),           # peak adverse within tradeable window
        ("fin_session_pct", "REAL"),           # return at window end (≈ settlement)
        ("time_to_mfe_session_sec", "REAL"),   # fire → session peak
        ("first_touch_session", "TEXT"),       # favorable|adverse|tie|flat within window
        ("would_stop_out_session", "INTEGER"),
        # --- AI trader-vet (added 2026-06-23) ---
        # Claude's take/pass verdict + reasoning on EVERY emitted signal (>=85),
        # so the feed carries trader-style reasoning the user reads. Advisory
        # while AI_GATE_BLOCKING=False — recorded, not (yet) gating.
        ("ai_verdict", "TEXT"),                # 'TAKE' | 'SKIP' | 'WAIT' (raw model verdict)
        ("ai_confidence", "INTEGER"),          # the vet's own 0-100 conviction
        ("ai_reason", "TEXT"),                 # short plain-English rationale
        ("ai_checked_at", "REAL"),             # unix ts the vet ran
        # Package B (2026-12-01): one plan + evidence checklist per signal.
        ("plan_stop", "REAL"),
        ("plan_t1", "REAL"),
        ("plan_rr", "REAL"),
        ("plan_gate", "TEXT"),                 # 'fire' (>=3:1, pushed) | 'track' (<3:1, measured only)
        ("plan_json", "TEXT"),
        ("checklist_json", "TEXT"),
        ("contract_json", "TEXT"),             # chosen contract: symbol, bid, ask, delta, source, tradable
        # 2026-12-01: tags, visibility and plan outcome (data collection)
        ("visibility", "TEXT"),                # 'shown' (high-confidence, pushed) | 'quiet' (collected only)
        ("signal_tag", "TEXT"),                # 'SCALP LONG' | 'SCALP SHORT' | 'BIG LONG' | 'BIG SHORT'
        ("plan_result", "TEXT"),               # 'open' | 't1' | 'stop' | 'close' (horizon ended)
        ("plan_result_at", "REAL"),
        ("plan_r_close", "REAL"),              # R multiple at the result (t1 = +rr, stop = -1)
        ("plan_r_max", "REAL"),                # best excursion in R units
        ("plan_r_min", "REAL"),                # worst excursion in R units
    ]
    existing = {r[1] for r in conn.execute("PRAGMA table_info(alerts_log)").fetchall()}
    for name, sqltype in new_cols:
        if name not in existing:
            try:
                conn.execute(f"ALTER TABLE alerts_log ADD COLUMN {name} {sqltype}")
            except sqlite3.OperationalError:
                pass


def _migrate_setup_candidates(conn: sqlite3.Connection) -> None:
    """Pre-trade confirmation columns added 2026-05-29.

    The watching mechanism used to be observe-only — a setup crossing the fire
    threshold fired immediately ("sudden fires" were 100% of fires in backtest,
    and 56% of MFE-winners would have stopped out FIRST). These columns turn the
    watch phase into a CONFIRMATION GATE: we track spot excursion since the
    candidate was first seen and only let it fire once price has moved favorably
    (confirm_first_touch='favorable') WITHOUT first hitting the adverse stop.
    """
    new_cols = [
        ("confirm_state", "TEXT"),         # 'pending' | 'confirmed' | 'rejected' | 'na'
        ("confirm_fav_pct", "REAL"),       # running max favorable spot excursion since anchor (%)
        ("confirm_adv_pct", "REAL"),       # running max adverse spot excursion since anchor (%)
        ("confirm_first_touch", "TEXT"),   # which threshold crossed first: 'favorable'|'adverse'|'na'
        ("confirmed_at", "REAL"),          # ts when it crossed into 'confirmed'
        ("confirm_anchor_spot", "REAL"),   # excursion baseline — reset to spot when conf
                                           # first crosses the fire bar (2026-06-10);
                                           # NULL = legacy rows anchored at first_seen
    ]
    existing = {r[1] for r in conn.execute("PRAGMA table_info(setup_candidates)").fetchall()}
    for name, sqltype in new_cols:
        if name not in existing:
            try:
                conn.execute(f"ALTER TABLE setup_candidates ADD COLUMN {name} {sqltype}")
            except sqlite3.OperationalError:
                pass


def _migrate_swing_trades(conn: sqlite3.Connection) -> None:
    """Add columns added after the table's original CREATE statement.

    SQLite's CREATE TABLE IF NOT EXISTS is a no-op once a table exists, so we
    need ALTER TABLE ADD COLUMN for any post-launch schema additions.
    """
    new_cols = [
        ("option_symbol", "TEXT"),
        ("expiration_date", "TEXT"),
        ("premium_at_add", "REAL"),
        ("current_premium", "REAL"),
        ("premium_last_fetched", "REAL"),
    ]
    existing = {r[1] for r in conn.execute("PRAGMA table_info(swing_trades)").fetchall()}
    for name, sqltype in new_cols:
        if name not in existing:
            try:
                conn.execute(f"ALTER TABLE swing_trades ADD COLUMN {name} {sqltype}")
            except sqlite3.OperationalError:
                pass  # column already exists (race) — fine


def _migrate_paper_positions(conn: sqlite3.Connection) -> None:
    """Shadow-mode columns added 2026-06-10.

    Shadow positions are the measurement counterfactual: EVERY directional
    fire >= the fire threshold opens one, tagged with the gates that would
    have blocked the real trade. They run through the identical management
    engine but never touch paper_account, never notify, and are excluded
    from every entry-gate query. After ~2 weeks: per-gate counterfactual
    P&L ("the AI gate's skips avoided -$X") becomes a measured number.

    Rich-record columns added 2026-06-23 (entry context + capture-ratio) —
    all additive/nullable, no behavior change. See paper_management_actions
    for the per-action log.
    """
    new_cols = [
        ("is_shadow", "INTEGER DEFAULT 0"),
        ("gate_tags", "TEXT"),      # JSON list of would-have-blocked reasons; [] = clean
        # Rich per-trade record (2026-06-23). Entry context stamped at open;
        # capture-ratio fields computed at close. All nullable -> existing rows
        # backfill as NULL, no behavior change.
        ("alert_id", "INTEGER"),               # fired alerts_log.id (distinct from trigger_ref)
        ("iv_regime_at_fire", "TEXT"),
        ("gex_sign_at_fire", "TEXT"),
        ("vanna_posture_at_fire", "TEXT"),
        ("vanna_net_vex_at_fire", "REAL"),
        ("raw_confidence", "INTEGER"),
        ("calibrated_confidence", "INTEGER"),
        ("calibration_note", "TEXT"),
        ("calibration_mode_at_fire", "TEXT"),  # 'legacy'|'honest' active at fire
        ("ideal_base_hit_pnl", "REAL"),        # capture-ratio fields (set at close)
        ("ideal_runner_pnl", "REAL"),
        ("ideal_outcome_pnl", "REAL"),
        ("base_hit_captured_pct", "REAL"),
        ("total_capture_ratio", "REAL"),
        ("exit_reason", "TEXT"),
        ("final_premium", "REAL"),
        ("last_quote_at", "REAL"),
    ]
    existing = {r[1] for r in conn.execute("PRAGMA table_info(paper_positions)").fetchall()}
    for name, sqltype in new_cols:
        if name not in existing:
            try:
                conn.execute(f"ALTER TABLE paper_positions ADD COLUMN {name} {sqltype}")
            except sqlite3.OperationalError:
                pass


def init_db(path: Path | None = None) -> None:
    # Resolve DB_PATH at call time (NOT as a default arg) so tests can
    # monkeypatch snapshots.DB_PATH for isolation. A default-arg binding would
    # capture the import-time value and silently hit the real DB.
    path = path if path is not None else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path, timeout=10.0) as c:
        # WAL mode = concurrent readers + one writer without "database is locked"
        # blowups. Multiple processes hit this DB at once: collector (snapshots),
        # flow_stream (alerts), web app (reads), AI pulse/CLI (ai_notes).
        # WAL persists on the file; setting it here is idempotent.
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        _migrate_swing_trades(c)
        _migrate_alert_journal(c)
        _migrate_alerts_log(c)
        _migrate_setup_candidates(c)
        _migrate_paper_positions(c)


_INIT_DONE: set = set()


@contextmanager
def connect(path: Path | None = None) -> Iterator[sqlite3.Connection]:
    path = path if path is not None else DB_PATH
    # init once per path per process (council find 2026-06-11): running the
    # full schema script + 5 migrations on EVERY connect doubled connection
    # count and added ms of overhead to every operation, widening every
    # contention window. Tests that monkeypatch DB_PATH still init correctly
    # (new path → not in the set).
    if path not in _INIT_DONE:
        init_db(path)
        _INIT_DONE.add(path)
    # timeout=10s: wait for a contended write instead of instantly raising
    # "database is locked". busy_timeout pragma reinforces it per-connection.
    conn = sqlite3.connect(path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=10000")
    # WAL + synchronous=NORMAL: skip the per-commit fsync (FULL default) —
    # durable at checkpoint, safe against app crash, only at risk on power
    # loss. This system commits constantly; on Windows the per-commit
    # FlushFileBuffers was a material slice of every write-lock hold.
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def save_snapshot(snap: GexSnapshot, captured_at: float | None = None) -> int:
    ts = captured_at if captured_at is not None else time.time()
    strikes_json = json.dumps([asdict(s) for s in snap.strikes])
    with connect() as c:
        cur = c.execute(
            """INSERT INTO snapshots
               (ticker, captured_at, as_of, spot_price, total_net_gex,
                total_call_gex, total_put_gex, strikes_json)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (snap.ticker, ts, snap.as_of, snap.spot_price,
             snap.total_net_gex, snap.total_call_gex, snap.total_put_gex,
             strikes_json),
        )
        return cur.lastrowid


def latest_snapshot(ticker: str) -> GexSnapshot | None:
    with connect() as c:
        row = c.execute(
            """SELECT * FROM snapshots WHERE ticker = ?
               ORDER BY captured_at DESC LIMIT 1""",
            (ticker.upper(),),
        ).fetchone()
    return _row_to_snapshot(row) if row else None


def snapshots_since(ticker: str, since_unix: float) -> list[GexSnapshot]:
    with connect() as c:
        rows = c.execute(
            """SELECT * FROM snapshots WHERE ticker = ? AND captured_at >= ?
               ORDER BY captured_at ASC""",
            (ticker.upper(), since_unix),
        ).fetchall()
    return [_row_to_snapshot(r) for r in rows]


def spot_history_since(ticker: str, since_unix: float) -> list[tuple[float, float]]:
    """Return (captured_at, spot_price) tuples for every snapshot since fire.

    Lightweight (no strike data) — used by alert P&L tracking.
    """
    with connect() as c:
        rows = c.execute(
            """SELECT captured_at, spot_price FROM snapshots
               WHERE ticker = ? AND captured_at >= ?
               ORDER BY captured_at ASC""",
            (ticker.upper(), since_unix),
        ).fetchall()
    return [(r["captured_at"], r["spot_price"]) for r in rows]


def snapshots_today(ticker: str) -> list[tuple[float, GexSnapshot]]:
    """Return all snapshots from today's session for a ticker, oldest first.

    Returns list of (captured_at_unix, snapshot) tuples.
    """
    from datetime import datetime
    import zoneinfo
    et = zoneinfo.ZoneInfo("America/New_York")
    now = datetime.now(et)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    with connect() as c:
        rows = c.execute(
            """SELECT * FROM snapshots WHERE ticker = ?
               AND captured_at >= ?
               ORDER BY captured_at ASC""",
            (ticker.upper(), start_of_day),
        ).fetchall()
    return [(row["captured_at"], _row_to_snapshot(row)) for row in rows]


def snapshot_at_or_before(ticker: str, target_unix: float) -> GexSnapshot | None:
    """Get the most recent snapshot at or before target time."""
    with connect() as c:
        row = c.execute(
            """SELECT * FROM snapshots WHERE ticker = ? AND captured_at <= ?
               ORDER BY captured_at DESC LIMIT 1""",
            (ticker.upper(), target_unix),
        ).fetchone()
    return _row_to_snapshot(row) if row else None


def snapshot_at_open_today(ticker: str) -> GexSnapshot | None:
    """Get the first snapshot taken after today's 9:30 AM ET (market open)."""
    from datetime import datetime
    import zoneinfo
    et = zoneinfo.ZoneInfo("America/New_York")
    now = datetime.now(et)
    open_ts = now.replace(hour=9, minute=30, second=0, microsecond=0).timestamp()
    end_of_day = now.replace(hour=23, minute=59, second=59).timestamp()
    with connect() as c:
        row = c.execute(
            """SELECT * FROM snapshots WHERE ticker = ?
               AND captured_at >= ? AND captured_at <= ?
               ORDER BY captured_at ASC LIMIT 1""",
            (ticker.upper(), open_ts, end_of_day),
        ).fetchone()
    return _row_to_snapshot(row) if row else None


def snapshot_at_prev_close(ticker: str) -> GexSnapshot | None:
    """Get the snapshot closest to (and at/before) the prior trading day's close (4:00 PM ET)."""
    from datetime import datetime, timedelta
    import zoneinfo
    et = zoneinfo.ZoneInfo("America/New_York")
    now = datetime.now(et)
    # Walk back to find the most recent weekday before today
    candidate = now - timedelta(days=1)
    while candidate.weekday() >= 5:  # Sat=5, Sun=6
        candidate -= timedelta(days=1)
    close_ts = candidate.replace(hour=16, minute=5, second=0, microsecond=0).timestamp()
    with connect() as c:
        row = c.execute(
            """SELECT * FROM snapshots WHERE ticker = ?
               AND captured_at <= ?
               ORDER BY captured_at DESC LIMIT 1""",
            (ticker.upper(), close_ts),
        ).fetchone()
    return _row_to_snapshot(row) if row else None


def snapshot_n_days_ago(ticker: str, n_days: int) -> GexSnapshot | None:
    """Get the snapshot closest to N market days ago, at end-of-day."""
    from datetime import datetime, timedelta
    import zoneinfo
    et = zoneinfo.ZoneInfo("America/New_York")
    target_date = datetime.now(et)
    days_back = n_days
    while days_back > 0:
        target_date -= timedelta(days=1)
        if target_date.weekday() < 5:
            days_back -= 1
    target_ts = target_date.replace(hour=16, minute=0, second=0, microsecond=0).timestamp()
    with connect() as c:
        row = c.execute(
            """SELECT * FROM snapshots WHERE ticker = ?
               AND captured_at <= ?
               ORDER BY captured_at DESC LIMIT 1""",
            (ticker.upper(), target_ts),
        ).fetchone()
    return _row_to_snapshot(row) if row else None


def _row_to_snapshot(row: sqlite3.Row) -> GexSnapshot:
    strikes = [StrikeRow(**s) for s in json.loads(row["strikes_json"])]
    return GexSnapshot(
        ticker=row["ticker"],
        spot_price=row["spot_price"],
        as_of=row["as_of"],
        strikes=strikes,
    )


# ---------- flow alerts ----------
def save_flow_alert(alert) -> bool:
    """Save flow alert. Returns False if duplicate (already stored)."""
    from dataclasses import asdict as _asdict
    raw = json.dumps(_asdict(alert))
    with connect() as c:
        try:
            c.execute(
                """INSERT INTO flow_alerts
                   (id, captured_at, underlying, alert_type, alert_name, symbol,
                    is_call, strike, alert_premium, average_fill_price, timestamp, raw_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (alert.id, time.time(), alert.underlying, alert.alert_type,
                 alert.alert_name, alert.symbol, int(alert.is_call),
                 alert.strike, alert.alert_premium, alert.average_fill_price,
                 alert.timestamp, raw),
            )
            return True
        except sqlite3.IntegrityError:
            return False


# ---------- pushed alerts log (setup firings + outcome tracking) ----------

def stamp_alert_plan(alert_id: int, plan: dict | None, checklist: dict | None,
                     visibility: str | None = None, signal_tag: str | None = None) -> None:
    """Package B: store the signal's plan + checklist (+ tag, visibility) on its row."""
    plan = plan or {}
    with connect() as c:
        c.execute(
            """UPDATE alerts_log SET plan_stop=?, plan_t1=?, plan_rr=?, plan_gate=?,
                      plan_json=?, checklist_json=?,
                      visibility=COALESCE(?, visibility), signal_tag=COALESCE(?, signal_tag),
                      plan_result=CASE WHEN ? IS NOT NULL AND ? IS NOT NULL THEN 'open' ELSE plan_result END
                WHERE id=?""",
            (plan.get("stop"), plan.get("t1"), plan.get("rr"), plan.get("gate"),
             json.dumps(plan), json.dumps(checklist or {}), visibility, signal_tag,
             plan.get("stop"), plan.get("t1"), alert_id),
        )


def stamp_alert_contract(alert_id: int, contract: dict | None) -> None:
    with connect() as c:
        c.execute("UPDATE alerts_log SET contract_json=? WHERE id=?",
                  (json.dumps(contract or {}), alert_id))


def stamp_alert_context(alert_id: int, ctx: dict | None) -> None:
    """2026-12-02: store the fire-time context (lib/signal_context.py)."""
    if not alert_id:
        return
    with connect() as c:
        c.execute("UPDATE alerts_log SET context_json=? WHERE id=?", (json.dumps(ctx or {}), alert_id))


def stamp_option_at_result(ticker: str, within_s: float = 900) -> int:
    """2026-12-02: when a plan just resolved (T1 / stop / close), keep the option price
    sampled in the same cycle as its exit value. Runs after update_plan_outcomes."""
    with connect() as c:
        cur = c.execute(
            """UPDATE alerts_log SET option_premium_at_result = option_premium_current
               WHERE ticker=? AND plan_result IN ('t1','stop','close') AND option_premium_at_result IS NULL
                 AND option_premium_current IS NOT NULL AND plan_result_at >= ?""",
            (ticker.upper(), time.time() - within_s))
        return cur.rowcount or 0


def stamp_option_premium_at_fire(alert_id: int, *,
                                   option_symbol: str, premium: float,
                                   source: str, strike: float, is_call: bool,
                                   dte: int) -> None:
    """Store the option contract + its live premium at fire time on the alerts_log row.

    Called from the collector right after log_pushed_alert_with_calibration
    returns a sid. Backfills the option-P&L track for /edge to grade by
    option-dollar return, not just underlying %. Source tag preserves the
    accuracy signal ('yf' / 'yf_alt' / 'bs') so downstream analysis can
    weight or filter as needed.
    """
    if not alert_id or not option_symbol:
        return
    now = time.time()
    with connect() as c:
        c.execute(
            """UPDATE alerts_log SET
                 option_symbol_at_fire = ?,
                 option_premium_at_fire = ?,
                 option_premium_source = ?,
                 option_strike_at_fire = ?,
                 option_is_call_at_fire = ?,
                 option_dte_at_fire = ?,
                 option_premium_current = ?,
                 option_premium_peak = ?,
                 option_premium_trough = ?,
                 option_premium_last_checked = ?
               WHERE id = ?""",
            (option_symbol, float(premium), source,
             float(strike), int(bool(is_call)), int(dte),
             float(premium), float(premium), float(premium), now,
             alert_id),
        )


def update_option_premium_tracking(alert_id: int, current_premium: float) -> None:
    """Recompute option-premium MFE/MAE for a pending alert.
    Updates current + peak + trough columns. Called per cycle alongside
    update_pending_alerts so we get option-$ excursion in parallel to underlying%.
    """
    if not alert_id or current_premium is None or current_premium <= 0:
        return
    now = time.time()
    with connect() as c:
        row = c.execute(
            """SELECT option_premium_peak, option_premium_trough
               FROM alerts_log WHERE id = ?""",
            (alert_id,),
        ).fetchone()
        if row is None:
            return
        new_peak = max(row["option_premium_peak"] or current_premium, current_premium)
        new_trough = min(row["option_premium_trough"] or current_premium, current_premium)
        peak_moved = new_peak > (row["option_premium_peak"] or 0)
        c.execute(
            """UPDATE alerts_log SET
                 option_premium_current = ?,
                 option_premium_peak = ?,
                 option_premium_trough = ?,
                 option_premium_last_checked = ?,
                 option_peak_at = CASE WHEN ? THEN ? ELSE option_peak_at END
               WHERE id = ?""",
            (current_premium, new_peak, new_trough, now, 1 if peak_moved else 0, now, alert_id),
        )


def log_pushed_alert_with_calibration(
    *,
    ticker, setup_type, direction, horizon, confidence,
    target_strike, entry_spot, thesis, reasons=None, flow_count=0,
    dedup_hours: float = 4.0,
    raw_confidence: int | None = None,
    calibration_note: str | None = None,
    visibility: str | None = None,
    signal_tag: str | None = None,
) -> int | None:
    """Variant of log_pushed_alert that also persists calibration metadata.

    Kept as a separate function so existing callers (tests, backfill) don't break.
    """
    sid = log_pushed_alert(
        ticker=ticker, setup_type=setup_type, direction=direction, horizon=horizon,
        confidence=confidence, target_strike=target_strike, entry_spot=entry_spot,
        thesis=thesis, reasons=reasons, flow_count=flow_count, dedup_hours=dedup_hours,
        visibility=visibility, signal_tag=signal_tag,
    )
    if sid is not None and (raw_confidence is not None or calibration_note):
        with connect() as c:
            c.execute(
                "UPDATE alerts_log SET raw_confidence = ?, calibration_note = ? WHERE id = ?",
                (raw_confidence, calibration_note, sid),
            )
    # UNIVERSAL REGIME STAMP (council 2026-06-16): stamp dealer-regime context
    # on EVERY fire here, centrally, so no path can ship a signal without it.
    # Before this, big_print stamped 0% and displacement/fire-on-confirm paths
    # missed it — ~1/3-1/2 of recent signals had no GEX context, gutting the
    # GEX leg. Self-sources the ticker's latest net-GEX (callers needn't pass
    # it); explicit per-path stamps still run and simply overwrite with the
    # same values. Best-effort: never blocks the fire.
    if sid is not None:
        try:
            stamp_alert_regime_auto(sid, ticker)
        except Exception:
            pass
    return sid


def latest_net_gex(ticker: str, max_age_sec: float = 1800) -> float | None:
    """Most recent snapshot's total_net_gex for a ticker, None if stale/absent.
    Lets the regime stamp self-source GEX without the caller threading it."""
    with connect() as c:
        r = c.execute(
            "SELECT total_net_gex, captured_at FROM snapshots WHERE ticker=? "
            "ORDER BY captured_at DESC LIMIT 1", (ticker.upper(),),
        ).fetchone()
    if r and r["total_net_gex"] is not None and (time.time() - r["captured_at"]) <= max_age_sec:
        return float(r["total_net_gex"])
    return None


def stamp_alert_regime_auto(alert_id: int, ticker: str) -> None:
    """Classify + stamp regime for an alert, self-sourcing the ticker's latest
    net-GEX. Catch-all so every fire path gets a regime stamp."""
    from .dealer_regime import classify, stamp_alert_regime
    regime = classify(ticker=ticker, total_net_gex=latest_net_gex(ticker))
    stamp_alert_regime(alert_id, regime)


def log_pushed_alert(
    ticker: str,
    setup_type: str,
    direction: str,
    horizon: str,
    confidence: int,
    target_strike: float | None,
    entry_spot: float,
    thesis: str,
    reasons: list[str] | None = None,
    flow_count: int = 0,
    dedup_hours: float = 4.0,
    visibility: str | None = None,
    signal_tag: str | None = None,
) -> int | None:
    """Insert a new fired alert. Returns id, or None if it's a duplicate of a recent firing.

    Dedup: skip if same (ticker, setup_type, direction, target_strike) fired in dedup_hours.
    """
    now = time.time()
    cutoff = now - dedup_hours * 3600
    with connect() as c:
        # Check for recent duplicate. Target compared with tolerance (2026-06-11):
        # detectors that recompute float targets each cycle (disp_retrace's 50%
        # level: 282.392147 vs 282.390912 four minutes later) defeated exact
        # equality and re-fired the same campaign — inflating fire counts and
        # duplicating shadows. Anything within 0.1% of spot-scale is the same
        # trade thesis.
        existing = c.execute(
            """SELECT id FROM alerts_log
               WHERE ticker = ? AND setup_type = ? AND direction = ?
               AND ABS(COALESCE(target_strike, 0) - COALESCE(?, 0))
                   <= MAX(0.01, COALESCE(?, 0) * 0.001)
               AND fired_at >= ?
               AND (? != 'shown' OR COALESCE(visibility, 'shown') = 'shown')""",
            # 2026-12-01: a QUIET alert never blocks a SHOWN one.
            (ticker.upper(), setup_type, direction, target_strike,
             target_strike, cutoff, visibility or ''),
        ).fetchone()
        if existing:
            return None
        # A6 (2026-12-01): one idea = one alert. Any other setup type on the
        # same ticker + direction within IDEA_DEDUP_MIN is the same idea
        # (one candle used to spawn up to four setups). big_print is an
        # observation and neither blocks nor is blocked.
        if setup_type != "big_print":
            same_idea = c.execute(
                """SELECT id FROM alerts_log
                   WHERE ticker = ? AND setup_type != 'big_print'
                   AND fired_at >= ?
                   AND (? != 'shown' OR COALESCE(visibility, 'shown') = 'shown')""",
                # A2-4: either direction. A same-ticker fire in the last 30 min
                # blocks both repeats and opposite-direction flips. A quiet
                # alert never blocks a shown one.
                (ticker.upper(), now - IDEA_DEDUP_MIN * 60, visibility or ''),
            ).fetchone()
            if same_idea:
                return None
        cur = c.execute(
            """INSERT INTO alerts_log
               (fired_at, ticker, setup_type, direction, horizon, confidence,
                target_strike, entry_spot, thesis, reasons_json, flow_count,
                status, current_spot, max_favorable_spot, max_adverse_spot,
                current_return_pct, max_return_pct, min_return_pct, last_updated,
                visibility, signal_tag)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, 0.0, 0.0, 0.0, ?, ?, ?)""",
            (now, ticker.upper(), setup_type, direction, horizon, confidence,
             target_strike, entry_spot, thesis,
             json.dumps(reasons or []), flow_count,
             entry_spot, entry_spot, entry_spot, now, visibility, signal_tag),
        )
        return cur.lastrowid


# ---------- setup_candidates: watching -> fired -> dropped lifecycle ----------

IDEA_DEDUP_MIN = 30          # A6/A2-4: one alert per ticker per 30 min (no repeats, no flips)
WATCH_THRESHOLD = 60         # below this we don't even log
FIRE_THRESHOLD = 75          # >= this triggers the actual alert
STALE_SECONDS = 30 * 60      # not re-seen for 30 min -> dropped

# ----- Pre-trade confirmation gate -----
# A setup crossing the fire threshold no longer fires immediately. We hold it in
# the watching phase and only let it fire once spot has confirmed the thesis:
# moved CONFIRM_FAVORABLE_PCT in the trade direction BEFORE moving
# CONFIRM_STOP_PCT against it (mirrors the historical first_touch=='favorable'
# winners). The favorable trigger is intentionally smaller than the adverse
# stop — a little confirmation to enter, a big move to invalidate.
REQUIRE_CONFIRMATION = True
CONFIRM_FAVORABLE_PCT = 0.15   # spot must move +0.15% in trade direction to confirm
CONFIRM_STOP_PCT = 0.5         # if spot moves -0.5% adverse first, reject (would_stop_out)

# HONESTY NOTE (2026-06-10): the historical first_touch metric this gate
# "mirrors" used SYMMETRIC ±0.5% thresholds (DEFAULT_STOP_PCT in
# _compute_alert_pnl). The live +0.15/-0.5 asymmetry has never been validated
# against data — re-derive when re-tuning, or validate 0.15 explicitly.

# Excursions re-anchor when a candidate's confidence first crosses this bar —
# a setup watched for an hour before becoming fire-eligible should confirm
# from where price is NOW, not from a stale first-sighting anchor. Must stay
# in sync with shanseeker.FIRE_CONFIDENCE_THRESHOLD.
CONFIRM_ANCHOR_CONF = 85


def _excursion_pct(direction: str | None, entry: float | None, spot: float | None,
                   target_strike: float | None) -> tuple[float, float, bool]:
    """Favorable / adverse spot excursion (%) for a single reading.

    Returns (favorable_pct, adverse_pct, confirmable). For a directional setup,
    favorable = move in the trade direction. For a neutral/pin setup, favorable
    = getting closer to the target strike. If we can't determine a direction
    (neutral with no target), confirmable=False and the gate is bypassed.
    """
    if not entry or entry <= 0 or spot is None:
        return 0.0, 0.0, False
    move = (spot - entry) / entry * 100.0
    d = (direction or "").lower()
    if d == "bullish":
        return move, -move, True
    if d == "bearish":
        return -move, move, True
    # neutral / pin_magnet: favorable = distance-to-target shrinking
    if target_strike:
        dist_entry = abs(target_strike - entry) / entry * 100.0
        dist_now = abs(target_strike - spot) / entry * 100.0
        fav = dist_entry - dist_now
        return fav, -fav, True
    return 0.0, 0.0, False


def upsert_candidate(
    *,
    ticker: str,
    setup_type: str,
    direction: str,
    target_strike: float | None,
    horizon: str,
    current_conf: int,
    raw_conf: int | None,
    calibration_note: str | None,
    vanna_agreement: str | None,
    spot: float,
    now: float | None = None,
) -> int:
    """Insert or update a candidate row. Returns the candidate id.

    Key: (ticker, setup_type, direction, target_strike). If a 'watching' row
    exists, update it (last_seen, current_conf, max_conf_seen, cycles_seen,
    append to conf_history). If 'fired'/'dropped' row is the most recent for
    that key, start a fresh 'watching' row. This is the candidate's PRIMARY
    log — every cycle where a setup is visible writes here.
    """
    now = now if now is not None else time.time()
    with connect() as c:
        # find the most recent row for this key
        existing = c.execute(
            """SELECT id, current_conf, max_conf_seen, cycles_seen, status,
                      conf_history_json, first_seen, entry_spot_at_first_seen,
                      confirm_state, confirm_fav_pct, confirm_adv_pct,
                      confirm_first_touch, confirm_anchor_spot, last_seen
                 FROM setup_candidates
                WHERE ticker=? AND setup_type=? AND direction=?
                ORDER BY last_seen DESC LIMIT 1""",
            # A2-3 (2026-12-01): key is (ticker, setup, direction) within the
            # session. Float targets recomputed every cycle used to spawn a new
            # row per cycle, so those setups could never confirm.
            (ticker.upper(), setup_type, direction),
        ).fetchone()

        # A1 (2026-12-01): a watching row only continues if it was seen
        # recently AND in the same ET session. Anything older is closed and a
        # fresh candidate starts, so no months-old anchor/spot/confirm can
        # carry into today.
        if existing and existing["status"] == "watching" and not _candidate_is_fresh(existing["last_seen"], now):
            c.execute("UPDATE setup_candidates SET status='dropped', dropped_at=? WHERE id=?",
                      (now, existing["id"]))
            existing = None
        if existing and existing["status"] == "watching":
            # update in place
            try:
                hist = json.loads(existing["conf_history_json"] or "[]")
            except Exception:
                hist = []
            hist.append([now, current_conf])
            # cap history at 200 samples to bound storage
            hist = hist[-200:]
            new_max = max(existing["max_conf_seen"], current_conf)

            # ----- confirmation gate: update spot excursion since the anchor -----
            # Anchor = confirm_anchor_spot when set, else first-sighting spot
            # (legacy). RE-ANCHOR (2026-06-10): the first time confidence
            # crosses the fire bar, the excursion baseline resets to current
            # spot and fav/adv restart from 0 — a setup watched for an hour
            # below the bar must confirm from where price is NOW, not from a
            # stale first-sighting anchor it may have already drifted past.
            entry = existing["entry_spot_at_first_seen"]
            anchor = existing["confirm_anchor_spot"] or entry
            new_anchor = existing["confirm_anchor_spot"]
            prev_state = existing["confirm_state"] or "pending"
            prev_fav = existing["confirm_fav_pct"] or 0.0
            prev_adv = existing["confirm_adv_pct"] or 0.0
            if (existing["confirm_anchor_spot"] is None
                    and prev_state in ("pending", "confirmed", "rejected")
                    and (existing["max_conf_seen"] or 0) < CONFIRM_ANCHOR_CONF
                    and current_conf >= CONFIRM_ANCHOR_CONF):
                # Council find 2026-06-11: requiring prev_state=='pending'
                # here let a candidate that confirmed (or rejected) while
                # still BELOW the fire bar carry that stale verdict across
                # the bar — firing immediately on an hour-old confirmation,
                # exactly what re-anchoring was built to prevent. Crossing
                # the bar resets the whole confirmation experiment: fresh
                # anchor, fresh excursions, state back to pending.
                new_anchor = spot
                anchor = spot
                prev_fav, prev_adv = 0.0, 0.0
                prev_state = "pending"
                reanchored = True
            else:
                reanchored = False
            fav, adv, confirmable = _excursion_pct(direction, anchor, spot, target_strike)
            first_touch = None if reanchored else existing["confirm_first_touch"]
            confirmed_at = None
            if not confirmable:
                state = "na"          # can't confirm directionally -> gate is a no-op
                new_fav, new_adv = prev_fav, prev_adv
            else:
                new_fav = max(prev_fav, fav)
                new_adv = max(prev_adv, adv)
                state = prev_state
                if prev_state == "confirmed" and new_adv >= CONFIRM_STOP_PCT:
                    # A1: confirmation is not sticky. Price ran through the
                    # stop after confirming -> the thesis is broken.
                    state = "rejected"
                if prev_state == "pending":
                    fav_crossed = prev_fav < CONFIRM_FAVORABLE_PCT <= new_fav
                    adv_crossed = prev_adv < CONFIRM_STOP_PCT <= new_adv
                    if adv_crossed and not fav_crossed:
                        state, first_touch = "rejected", "adverse"
                    elif fav_crossed and not adv_crossed:
                        state, first_touch, confirmed_at = "confirmed", "favorable", now
                    elif fav_crossed and adv_crossed:
                        # both first crossed this same cycle window -> conservative: reject
                        state, first_touch = "rejected", "adverse"

            c.execute(
                """UPDATE setup_candidates
                      SET last_seen=?, current_conf=?, max_conf_seen=?,
                          cycles_seen=cycles_seen+1, raw_conf=?, target_strike=?,
                          calibration_note=?, vanna_agreement=?,
                          current_spot=?, conf_history_json=?,
                          confirm_state=?, confirm_fav_pct=?, confirm_adv_pct=?,
                          confirm_first_touch=?, confirm_anchor_spot=?,
                          confirmed_at=COALESCE(confirmed_at, ?)
                    WHERE id=?""",
                (now, current_conf, new_max, raw_conf, target_strike, calibration_note,
                 vanna_agreement, spot, json.dumps(hist),
                 state, new_fav, new_adv, first_touch, new_anchor, confirmed_at,
                 existing["id"]),
            )
            return existing["id"]
        else:
            # new candidate (no prior row, OR prior row is fired/dropped -> fresh cycle).
            # First sighting: entry==spot so no excursion yet -> 'pending' (or 'na'
            # if the setup isn't directionally confirmable). It can only fire on a
            # LATER cycle once price has actually moved favorably.
            _, _, confirmable = _excursion_pct(direction, spot, spot, target_strike)
            init_state = "pending" if confirmable else "na"
            # Born at/above the fire bar → anchor at first sighting (equals
            # entry spot, so behavior is identical; setting it just prevents
            # the update branch from re-anchoring later).
            init_anchor = spot if current_conf >= CONFIRM_ANCHOR_CONF else None
            cur = c.execute(
                """INSERT INTO setup_candidates
                   (ticker, setup_type, direction, target_strike, horizon,
                    first_seen, last_seen, cycles_seen, current_conf, max_conf_seen,
                    raw_conf, calibration_note, vanna_agreement,
                    entry_spot_at_first_seen, current_spot, status, conf_history_json,
                    confirm_state, confirm_fav_pct, confirm_adv_pct, confirm_anchor_spot)
                   VALUES (?,?,?,?,?,?,?,1,?,?,?,?,?,?,?,'watching',?,?,0,0,?)""",
                (ticker.upper(), setup_type, direction, target_strike, horizon,
                 now, now, current_conf, current_conf,
                 raw_conf, calibration_note, vanna_agreement,
                 spot, spot, json.dumps([[now, current_conf]]), init_state,
                 init_anchor),
            )
            return cur.lastrowid


def mark_candidate_fired(candidate_id: int, alert_id: int, now: float | None = None) -> None:
    """Link a watching candidate to the alerts_log row it spawned."""
    now = now if now is not None else time.time()
    with connect() as c:
        c.execute(
            """UPDATE setup_candidates
                  SET status='fired', fired_at=?, fired_alert_id=?
                WHERE id=? AND status='watching'""",
            (now, alert_id, candidate_id),
        )


def candidate_confirm_state(candidate_id: int) -> dict:
    """Return the confirmation gate state for a candidate. Used by the collector
    to decide whether a fire-eligible setup has been CONFIRMED by price action
    before it actually fires. Empty dict if the candidate doesn't exist."""
    with connect() as c:
        row = c.execute(
            """SELECT confirm_state, confirm_fav_pct, confirm_adv_pct,
                      confirm_first_touch, cycles_seen, first_seen, confirmed_at
                 FROM setup_candidates WHERE id=?""",
            (candidate_id,),
        ).fetchone()
        return dict(row) if row else {}


def _et_date(ts: float) -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.fromtimestamp(ts, ZoneInfo("America/New_York")).strftime("%Y-%m-%d")


def _candidate_is_fresh(last_seen: float | None, now: float) -> bool:
    """A1: same ET session and seen within STALE_SECONDS."""
    if not last_seen:
        return False
    return (now - last_seen) <= STALE_SECONDS and _et_date(last_seen) == _et_date(now)


def drop_all_watching_candidates(now: float | None = None) -> int:
    """A1: called once at collector startup. Every candidate must be re-seen
    by a detector in this process before it can confirm or fire."""
    now = now if now is not None else time.time()
    with connect() as c:
        cur = c.execute(
            "UPDATE setup_candidates SET status='dropped', dropped_at=? WHERE status='watching'",
            (now,))
        return cur.rowcount


def sweep_stale_candidates(now: float | None = None) -> int:
    """Move watching candidates not re-seen within STALE_SECONDS to 'dropped'.
    Cheap to call every cycle. Returns count moved."""
    now = now if now is not None else time.time()
    cutoff = now - STALE_SECONDS
    with connect() as c:
        cur = c.execute(
            """UPDATE setup_candidates
                  SET status='dropped', dropped_at=?
                WHERE status='watching' AND last_seen < ?""",
            (now, cutoff),
        )
        return cur.rowcount


def fetch_candidates(status: str = "watching", limit: int = 50) -> list[dict]:
    with connect() as c:
        rows = c.execute(
            """SELECT * FROM setup_candidates
                WHERE status=? ORDER BY last_seen DESC LIMIT ?""",
            (status, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def fetch_recent_fired_candidates(hours: float = 6.0, limit: int = 50) -> list[dict]:
    cutoff = time.time() - hours * 3600
    with connect() as c:
        rows = c.execute(
            """SELECT * FROM setup_candidates
                WHERE status='fired' AND fired_at >= ?
                ORDER BY fired_at DESC LIMIT ?""",
            (cutoff, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def set_alert_vanna(alert_id: int, agreement: str, posture: str | None) -> None:
    """Tag a fired alert with its Vanna confluence. TAG ONLY — never touches
    `confidence` or `calibration_note`.

    The previous version re-ran calibrate() here and OVERWROTE the fire-time
    confidence — but with only setup/ticker/hour/vanna params, silently
    dropping the charm multiplier, gex-agreement offset, regime offset, and
    trend cap that were applied at detection. Result: the stored confidence
    was a different number from the one that gated the fire, corrupting every
    downstream bucket/edge analysis. Fire-time confidence is now immutable;
    vanna lives in its own columns and any vanna-adjusted view is computed at
    query time."""
    with connect() as c:
        c.execute(
            """UPDATE alerts_log
                  SET vanna_agreement = ?, vanna_posture = ?
                WHERE id = ?""",
            (agreement, posture, alert_id),
        )


# Default "stop" threshold for the would_stop_out heuristic. A 0.5% adverse
# spot move corresponds to roughly -40% on a typical near-the-money 0DTE
# premium — the same -40% the paper trader uses as its hard stop. If adverse
# crosses this threshold BEFORE favorable does, the trade is "not playable" —
# you'd stop out before capturing the MFE.
DEFAULT_STOP_PCT = 0.5


# Single-snapshot jump beyond this % is treated as a bad-data outlier and
# dropped from the MFE/MAE computation. Today's AVGO showed −15.98% MAE on a
# trade that never actually moved that far — phantom tick from sparse premarket
# print or feed glitch. 5% is a generous ceiling: real liquid-ticker moves in
# ~25s are far smaller; tiered/halted moves are obvious and exceptional.
MAX_SINGLE_SNAPSHOT_JUMP_PCT = 5.0


def _filter_sample_outliers(samples: list[tuple[float, float]],
                              entry: float,
                              max_jump_pct: float = MAX_SINGLE_SNAPSHOT_JUMP_PCT
                              ) -> tuple[list[tuple[float, float]], int]:
    """Drop samples that jump more than `max_jump_pct` from the previous valid
    sample. Anchored on the entry spot for the first comparison so a phantom
    early-print can't poison the entire series.

    Returns (filtered_samples, n_dropped).
    """
    if not samples or entry <= 0:
        return samples, 0
    out = []
    prev_spot = entry
    dropped = 0
    for ts, spot in samples:
        if spot is None or spot <= 0:
            dropped += 1
            continue
        jump_pct = abs(spot - prev_spot) / max(prev_spot, 0.01) * 100
        if jump_pct > max_jump_pct:
            dropped += 1
            continue
        out.append((ts, spot))
        prev_spot = spot
    return out, dropped


def _compute_alert_pnl(direction: str, entry: float,
                        samples: list[tuple[float, float]],
                        target: float | None,
                        fired_at: float | None = None,
                        stop_pct: float = DEFAULT_STOP_PCT) -> dict:
    """Compute MFE / MAE / timing / first_touch from time-ordered spot samples.

    `samples` = list of (timestamp, spot_price) pairs in ASCENDING ts order.
    The last sample is treated as the "current" reading.

    Pre-filter: outlier samples (>5% single-snapshot jump from prior) are
    dropped to prevent bad ticks from poisoning MFE/MAE. See _filter_sample_outliers.

    Returns the existing fields (cur_ret, max_ret, min_ret, max_fav_spot,
    max_adv_spot, target_hit) PLUS the new timing fields:
      - time_to_mfe_sec: seconds from fired_at to first peak-favorable touch
      - time_to_mae_sec: seconds from fired_at to first peak-adverse touch
      - first_touch: which threshold was crossed first ('favorable'|'adverse'|
        'tie'|'flat'). Uses `stop_pct` as the threshold — i.e. did spot move
        +stop_pct% in the favorable direction BEFORE -stop_pct% adverse?
      - would_stop_out: 1 if first_touch == 'adverse', else 0.

    This solves the "did the stop hit first" blind spot. Without it, a trade
    that went -50% then +80% looks identical to one that went +80% then -50%.
    """
    if entry <= 0 or not samples:
        return {}
    # Anomaly filter — drop bad-data spikes before computing MFE/MAE
    samples, dropped = _filter_sample_outliers(samples, entry)
    if dropped:
        import logging as _logging
        _logging.getLogger("mimir.snapshots").debug(
            "alert PnL: dropped %d outlier samples (>%.0f%% jump)",
            dropped, MAX_SINGLE_SNAPSHOT_JUMP_PCT)
    if not samples:
        # All samples filtered out — degenerate. Return a flat-from-entry result.
        return {}
    fired_at = fired_at if fired_at is not None else samples[0][0]
    current_spot = samples[-1][1]

    # --- aggregate MFE / MAE / target_hit (existing behavior) ---
    max_spot = max(s for _, s in samples)
    min_spot = min(s for _, s in samples)

    if direction == "bullish":
        cur_ret = (current_spot - entry) / entry * 100
        max_ret = (max_spot - entry) / entry * 100
        min_ret = (min_spot - entry) / entry * 100
        max_fav_spot, max_adv_spot = max_spot, min_spot
        target_hit = target is not None and max_spot >= target
        fav_thresh = entry * (1 + stop_pct / 100)   # spot needs to rise this much
        adv_thresh = entry * (1 - stop_pct / 100)   # spot drops this much = stopped
        is_favorable = lambda s: s >= fav_thresh
        is_adverse = lambda s: s <= adv_thresh
        peak_fav_spot = max_fav_spot
        peak_adv_spot = max_adv_spot
        peak_fav_match = lambda s: s >= peak_fav_spot
        peak_adv_match = lambda s: s <= peak_adv_spot
    elif direction == "bearish":
        cur_ret = (entry - current_spot) / entry * 100
        max_ret = (entry - min_spot) / entry * 100
        min_ret = (entry - max_spot) / entry * 100
        max_fav_spot, max_adv_spot = min_spot, max_spot
        target_hit = target is not None and min_spot <= target
        fav_thresh = entry * (1 - stop_pct / 100)
        adv_thresh = entry * (1 + stop_pct / 100)
        is_favorable = lambda s: s <= fav_thresh
        is_adverse = lambda s: s >= adv_thresh
        peak_fav_spot = max_fav_spot
        peak_adv_spot = max_adv_spot
        peak_fav_match = lambda s: s <= peak_fav_spot
        peak_adv_match = lambda s: s >= peak_adv_spot
    else:  # neutral — first_touch is meaningless for non-directional setups
        cur_ret = (current_spot - entry) / entry * 100
        up_gain = (max_spot - entry) / entry * 100
        dn_gain = (entry - min_spot) / entry * 100
        if up_gain >= dn_gain:
            max_ret, max_fav_spot = up_gain, max_spot
        else:
            max_ret, max_fav_spot = dn_gain, min_spot
        min_ret = 0.0
        max_adv_spot = entry
        target_hit = False
        return {
            "cur_ret": cur_ret, "max_ret": max_ret, "min_ret": min_ret,
            "max_fav_spot": max_fav_spot, "max_adv_spot": max_adv_spot,
            "target_hit": target_hit,
            "time_to_mfe_sec": None, "time_to_mae_sec": None,
            "first_touch": "flat", "would_stop_out": 0,
            "stop_threshold_pct": stop_pct,
        }

    # --- walk samples in time order to find first-touch and peak timing ---
    time_to_fav_thresh = None       # when did spot first cross +stop_pct favorable?
    time_to_adv_thresh = None       # when did spot first cross -stop_pct adverse?
    time_to_mfe_sec = None          # when was peak favorable first reached?
    time_to_mae_sec = None          # when was peak adverse first reached?
    for ts, s in samples:
        elapsed = ts - fired_at
        if elapsed < 0:
            elapsed = 0
        if time_to_fav_thresh is None and is_favorable(s):
            time_to_fav_thresh = elapsed
        if time_to_adv_thresh is None and is_adverse(s):
            time_to_adv_thresh = elapsed
        if time_to_mfe_sec is None and peak_fav_match(s):
            time_to_mfe_sec = elapsed
        if time_to_mae_sec is None and peak_adv_match(s):
            time_to_mae_sec = elapsed

    if time_to_fav_thresh is None and time_to_adv_thresh is None:
        first_touch = "flat"
    elif time_to_fav_thresh is None:
        first_touch = "adverse"
    elif time_to_adv_thresh is None:
        first_touch = "favorable"
    elif time_to_fav_thresh < time_to_adv_thresh:
        first_touch = "favorable"
    elif time_to_adv_thresh < time_to_fav_thresh:
        first_touch = "adverse"
    else:
        first_touch = "tie"
    would_stop_out = 1 if first_touch == "adverse" else 0

    return {
        "cur_ret": cur_ret,
        "max_ret": max_ret,
        "min_ret": min_ret,
        "max_fav_spot": max_fav_spot,
        "max_adv_spot": max_adv_spot,
        "target_hit": target_hit,
        "time_to_mfe_sec": time_to_mfe_sec,
        "time_to_mae_sec": time_to_mae_sec,
        "first_touch": first_touch,
        "would_stop_out": would_stop_out,
        "stop_threshold_pct": stop_pct,
    }


def horizon_window_end(fired_at: float, horizon: str,
                        contract_dte: int | None = None) -> float:
    """Last moment the alert's instrument could still capture a move.

    When the alert has a STAMPED CONTRACT (option_dte_at_fire), its real
    expiry wins — since the 2026-06-11 expiry fix, a single-name "0dte"
    alert actually trades the nearest Friday weekly, so its tradeable
    window runs to that Friday's close, not today's.

    Horizon fallbacks (no stamped contract):
    0dte   → same-day 16:00 ET
    weekly → next Friday 16:00 ET
    swing  → fired + 21 days
    """
    from datetime import datetime as _dt, timedelta as _td
    try:
        import zoneinfo as _zi
        _et = _zi.ZoneInfo("America/New_York")
    except Exception:
        from datetime import timezone as _tz
        _et = _tz(_td(hours=-4))
    dt = _dt.fromtimestamp(fired_at, _et)
    if contract_dte is not None and 0 <= contract_dte <= 35:
        expiry_day = dt + _td(days=int(contract_dte))
        return expiry_day.replace(hour=16, minute=0, second=0,
                                   microsecond=0).timestamp()
    if horizon == "0dte":
        return dt.replace(hour=16, minute=0, second=0, microsecond=0).timestamp()
    if horizon == "weekly":
        days_to_fri = (4 - dt.weekday()) % 7
        fri = (dt + _td(days=days_to_fri)).replace(hour=16, minute=0,
                                                    second=0, microsecond=0)
        return fri.timestamp()
    return fired_at + 21 * 86400


def compute_session_pnl(direction: str, entry: float,
                         samples: list[tuple[float, float]],
                         target: float | None,
                         fired_at: float, horizon: str,
                         contract_dte: int | None = None) -> dict:
    """Horizon-true variant of _compute_alert_pnl: drops every sample after
    the instrument's tradeable window (the stamped contract's expiry when
    known, else the horizon rule). Returns {} when no sample falls inside
    the window (e.g. a 0DTE fire at 15:59 with the first snapshot at 16:01)."""
    end = horizon_window_end(fired_at, horizon, contract_dte=contract_dte)
    capped = [(ts, s) for ts, s in samples if ts <= end]
    if not capped:
        return {}
    return _compute_alert_pnl(direction, entry, capped, target, fired_at=fired_at)


def update_pending_alerts(ticker: str, current_spot: float) -> int:
    """Update all pending alerts for the ticker by recomputing MFE/MAE from full history.

    For each pending alert: pull every spot snapshot since fired_at, compute
    true max favorable / max adverse excursion from entry, update status.
    Returns count of rows updated.
    """
    now = time.time()
    count = 0
    with connect() as c:
        rows = c.execute(
            """SELECT * FROM alerts_log
               WHERE ticker = ? AND status = 'pending'""",
            (ticker.upper(),),
        ).fetchall()
        for row in rows:
            direction = row["direction"]
            entry = row["entry_spot"] or 0
            target = row["target_strike"]
            horizon = row["horizon"]
            fired_at = row["fired_at"]
            if entry <= 0:
                continue
            # Pull full spot history since this alert fired (timestamps included
            # for first-touch ordering).
            spot_rows = c.execute(
                """SELECT captured_at, spot_price FROM snapshots
                   WHERE ticker = ? AND captured_at >= ?
                   ORDER BY captured_at ASC""",
                (row["ticker"], fired_at),
            ).fetchall()
            samples = [(r["captured_at"], r["spot_price"]) for r in spot_rows]
            # Always append the live spot so the latest tick counts even if no
            # snapshot row exists at exactly this moment.
            samples.append((now, current_spot))

            pnl = _compute_alert_pnl(direction, entry, samples, target, fired_at=fired_at)
            if not pnl:
                continue

            # Status transitions
            status = "pending"
            resolved_at = None
            if pnl["target_hit"]:
                status = "hit_target"
                resolved_at = now
            else:
                age_hours = (now - fired_at) / 3600
                if horizon == "0dte" and age_hours > 8:
                    status = "expired"; resolved_at = now
                elif horizon == "weekly" and age_hours > 24 * 7:
                    status = "expired"; resolved_at = now
                elif horizon == "swing" and age_hours > 24 * 21:
                    status = "expired"; resolved_at = now

            # Horizon-true metrics — same samples, capped at the instrument's
            # tradeable window. This is the series strategy calibration uses.
            spnl = compute_session_pnl(direction, entry, samples, target,
                                        fired_at=fired_at, horizon=horizon,
                                        contract_dte=row["option_dte_at_fire"])
            c.execute(
                """UPDATE alerts_log SET
                     current_spot = ?,
                     current_return_pct = ?,
                     max_return_pct = ?,
                     min_return_pct = ?,
                     max_favorable_spot = ?,
                     max_adverse_spot = ?,
                     status = ?,
                     resolved_at = ?,
                     last_updated = ?,
                     time_to_mfe_sec = ?,
                     time_to_mae_sec = ?,
                     first_touch = ?,
                     would_stop_out = ?,
                     stop_threshold_pct = ?,
                     mfe_session_pct = ?,
                     mae_session_pct = ?,
                     fin_session_pct = ?,
                     time_to_mfe_session_sec = ?,
                     first_touch_session = ?,
                     would_stop_out_session = ?
                   WHERE id = ?""",
                (current_spot, pnl["cur_ret"], pnl["max_ret"], pnl["min_ret"],
                 pnl["max_fav_spot"], pnl["max_adv_spot"],
                 status, resolved_at, now,
                 pnl.get("time_to_mfe_sec"), pnl.get("time_to_mae_sec"),
                 pnl.get("first_touch"), pnl.get("would_stop_out"),
                 pnl.get("stop_threshold_pct"),
                 spnl.get("max_ret"), spnl.get("min_ret"), spnl.get("cur_ret"),
                 spnl.get("time_to_mfe_sec"), spnl.get("first_touch"),
                 spnl.get("would_stop_out"),
                 row["id"]),
            )
            count += 1
            # commit per alert — the first UPDATE otherwise pins the write
            # lock through every remaining alert's history recompute
            c.commit()
    return count


def recompute_all_alert_pnl() -> int:
    """One-shot: recompute MFE/MAE for ALL alerts in the log (pending + resolved)
    using the full snapshot history. Useful after a logic change or backfill.
    Returns count of alerts updated.
    """
    now = time.time()
    count = 0
    with connect() as c:
        rows = c.execute("SELECT * FROM alerts_log ORDER BY fired_at ASC").fetchall()
        for row in rows:
            direction = row["direction"]
            entry = row["entry_spot"] or 0
            target = row["target_strike"]
            horizon = row["horizon"]
            fired_at = row["fired_at"]
            if entry <= 0:
                continue
            spot_rows = c.execute(
                """SELECT captured_at, spot_price FROM snapshots
                   WHERE ticker = ? AND captured_at >= ?
                   ORDER BY captured_at ASC""",
                (row["ticker"], fired_at),
            ).fetchall()
            samples = [(r["captured_at"], r["spot_price"]) for r in spot_rows]
            if not samples:
                continue
            current_spot = samples[-1][1]
            pnl = _compute_alert_pnl(direction, entry, samples, target, fired_at=fired_at)
            if not pnl:
                continue
            # Preserve original status unless target was hit
            status = row["status"]
            resolved_at = row["resolved_at"]
            if pnl["target_hit"] and status == "pending":
                status = "hit_target"
                resolved_at = resolved_at or now
            # Session-capped (horizon-true) metrics — backfillable for every
            # historical alert because the full spot history is retained.
            spnl = compute_session_pnl(direction, entry, samples, target,
                                        fired_at=fired_at, horizon=horizon,
                                        contract_dte=row["option_dte_at_fire"])
            c.execute(
                """UPDATE alerts_log SET
                     current_spot = ?,
                     current_return_pct = ?,
                     max_return_pct = ?,
                     min_return_pct = ?,
                     max_favorable_spot = ?,
                     max_adverse_spot = ?,
                     status = ?,
                     resolved_at = ?,
                     last_updated = ?,
                     time_to_mfe_sec = ?,
                     time_to_mae_sec = ?,
                     first_touch = ?,
                     would_stop_out = ?,
                     stop_threshold_pct = ?,
                     mfe_session_pct = ?,
                     mae_session_pct = ?,
                     fin_session_pct = ?,
                     time_to_mfe_session_sec = ?,
                     first_touch_session = ?,
                     would_stop_out_session = ?
                   WHERE id = ?""",
                (current_spot, pnl["cur_ret"], pnl["max_ret"], pnl["min_ret"],
                 pnl["max_fav_spot"], pnl["max_adv_spot"],
                 status, resolved_at, now,
                 pnl.get("time_to_mfe_sec"), pnl.get("time_to_mae_sec"),
                 pnl.get("first_touch"), pnl.get("would_stop_out"),
                 pnl.get("stop_threshold_pct"),
                 spnl.get("max_ret"), spnl.get("min_ret"), spnl.get("cur_ret"),
                 spnl.get("time_to_mfe_sec"), spnl.get("first_touch"),
                 spnl.get("would_stop_out"),
                 row["id"]),
            )
            count += 1
    return count


def fetch_alerts_log(
    since_unix: float | None = None,
    limit: int = 500,
    ticker: str | None = None,
    status: str | None = None,
) -> list[dict]:
    """Fetch alerts_log rows for the UI."""
    where: list[str] = []
    params: list = []
    if since_unix is not None:
        where.append("fired_at >= ?"); params.append(since_unix)
    if ticker:
        where.append("ticker = ?"); params.append(ticker.upper())
    if status:
        where.append("status = ?"); params.append(status)
    sql = "SELECT * FROM alerts_log"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY fired_at DESC LIMIT ?"
    params.append(limit)
    with connect() as c:
        rows = c.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def alerts_for_ticker(ticker: str, since_unix: float | None = None, limit: int = 100) -> list[dict]:
    where = "WHERE underlying = ?"
    params: list = [ticker.upper()]
    if since_unix is not None:
        where += " AND captured_at >= ?"
        params.append(since_unix)
    params.append(limit)
    with connect() as c:
        rows = c.execute(
            f"""SELECT * FROM flow_alerts {where}
                ORDER BY captured_at DESC LIMIT ?""",
            params,
        ).fetchall()
    return [dict(r) for r in rows]


# ---------- manual ticker management (user-added daily picks) ----------

def _et_today_str() -> str:
    """ET-localized YYYY-MM-DD for the daily key."""
    import zoneinfo as _zi, datetime as _dt
    et = _zi.ZoneInfo("America/New_York")
    return _dt.datetime.now(et).strftime("%Y-%m-%d")


def add_manual_tickers(tickers: list[str], date_str: str | None = None,
                        note: str | None = None) -> list[str]:
    """Add tickers to the manual watchlist for a given day (default: today ET).
    Returns the list of tickers actually added (deduped against existing rows).
    """
    if not tickers:
        return []
    date_str = date_str or _et_today_str()
    now = time.time()
    added = []
    with connect() as c:
        for t in tickers:
            t = (t or "").strip().upper()
            if not t:
                continue
            try:
                c.execute(
                    """INSERT INTO manual_tickers (date_str, ticker, added_at, note)
                       VALUES (?, ?, ?, ?)""",
                    (date_str, t, now, note),
                )
                added.append(t)
            except sqlite3.IntegrityError:
                pass  # already exists for that day
    return added


def remove_manual_ticker(ticker: str, date_str: str | None = None) -> bool:
    """Remove a ticker from the manual watchlist for a given day."""
    date_str = date_str or _et_today_str()
    with connect() as c:
        cur = c.execute(
            "DELETE FROM manual_tickers WHERE date_str = ? AND ticker = ?",
            (date_str, ticker.upper()),
        )
        return cur.rowcount > 0


def clear_manual_tickers(date_str: str | None = None) -> int:
    """Clear ALL manual tickers for a given day. Returns count removed."""
    date_str = date_str or _et_today_str()
    with connect() as c:
        cur = c.execute("DELETE FROM manual_tickers WHERE date_str = ?", (date_str,))
        return cur.rowcount


def get_manual_tickers(date_str: str | None = None) -> list[dict]:
    """Get manual tickers for a given day (default: today). Each dict has
    {ticker, added_at, note}."""
    date_str = date_str or _et_today_str()
    with connect() as c:
        rows = c.execute(
            """SELECT ticker, added_at, note FROM manual_tickers
               WHERE date_str = ? ORDER BY added_at ASC""",
            (date_str,),
        ).fetchall()
    return [dict(r) for r in rows]


# ---------- Plan outcome tracker (2026-12-01, data collection) ----------

def _plan_r(direction: str, entry: float, stop: float, spot: float) -> float | None:
    risk = abs(entry - stop)
    if not risk or risk <= 0:
        return None
    move = (spot - entry) if direction == "bullish" else (entry - spot)
    return round(move / risk, 3)


def update_plan_outcomes(ticker: str, spot: float, now: float | None = None) -> int:
    """For every OPEN plan on this ticker: track best/worst excursion in R and
    record whichever comes first: T1 ('t1') or the stop ('stop'). Plans whose
    horizon ended are finalized by finalize_expired_plans(). Returns # resolved."""
    now = now if now is not None else time.time()
    resolved = 0
    with connect() as c:
        rows = c.execute(
            """SELECT id, direction, entry_spot, plan_stop, plan_t1, plan_rr, plan_r_max, plan_r_min,
                      fired_at, horizon
                 FROM alerts_log WHERE ticker=? AND plan_result='open'""",
            (ticker.upper(),)).fetchall()
        for r in rows:
            if now > horizon_window_end(r["fired_at"], r["horizon"] or "0dte"):
                continue   # finalize_expired_plans closes it at the horizon price
            rr = _plan_r(r["direction"], r["entry_spot"], r["plan_stop"], spot)
            if rr is None:
                continue
            rmax = max(rr, r["plan_r_max"] if r["plan_r_max"] is not None else rr)
            rmin = min(rr, r["plan_r_min"] if r["plan_r_min"] is not None else rr)
            result = None
            bull = r["direction"] == "bullish"
            if r["plan_t1"] is not None and ((bull and spot >= r["plan_t1"]) or (not bull and spot <= r["plan_t1"])):
                result = "t1"
            elif (bull and spot <= r["plan_stop"]) or (not bull and spot >= r["plan_stop"]):
                result = "stop"
            if result:
                c.execute("""UPDATE alerts_log SET plan_result=?, plan_result_at=?, plan_r_close=?,
                                    plan_r_max=?, plan_r_min=? WHERE id=?""",
                          (result, now, rr, rmax, rmin, r["id"]))
                resolved += 1
            else:
                c.execute("UPDATE alerts_log SET plan_r_max=?, plan_r_min=? WHERE id=?",
                          (rmax, rmin, r["id"]))
    return resolved


def finalize_expired_plans(now: float | None = None) -> int:
    """Close OPEN plans whose horizon ended, at the last snapshot spot before the
    horizon end ('close', R at that price)."""
    now = now if now is not None else time.time()
    n = 0
    with connect() as c:
        rows = c.execute(
            """SELECT id, ticker, direction, entry_spot, plan_stop, plan_r_max, plan_r_min,
                      fired_at, horizon FROM alerts_log WHERE plan_result='open'""").fetchall()
    for r in rows:
        end = horizon_window_end(r["fired_at"], r["horizon"] or "0dte")
        if now <= end:
            continue
        snap = snapshot_at_or_before(r["ticker"], end)
        if snap is None or not snap.spot_price:
            continue
        rr = _plan_r(r["direction"], r["entry_spot"], r["plan_stop"], snap.spot_price)
        with connect() as c:
            c.execute("""UPDATE alerts_log SET plan_result='close', plan_result_at=?, plan_r_close=?,
                                plan_r_max=COALESCE(plan_r_max, ?), plan_r_min=COALESCE(plan_r_min, ?)
                          WHERE id=?""", (end, rr, rr, rr, r["id"]))
        n += 1
    return n


# ---------- Scanner speedups (2026-12-01) ----------

def fresh_snapshot(ticker: str, max_age_s: float = 300.0) -> GexSnapshot | None:
    """The collector's latest stored GEX snapshot for `ticker` if it is at most
    `max_age_s` old, else None. Lets the scanners skip a Bullflow call for the
    51 names the collector already tracks."""
    now = time.time()
    with connect() as c:
        r = c.execute("SELECT captured_at FROM snapshots WHERE ticker=? ORDER BY captured_at DESC LIMIT 1",
                      (ticker.upper(),)).fetchone()
    if not r or now - r["captured_at"] > max_age_s:
        return None
    return snapshot_at_or_before(ticker, now)


def netgex_for_scan(client, ticker: str, max_age_s: float = 300.0):
    """(snapshot, used_api) for the scanners: a fresh stored snapshot when the
    collector has one, else ONE Bullflow call (a 429 waits 10 s and retries once)."""
    snap = fresh_snapshot(ticker, max_age_s)
    if snap is not None and snap.strikes:
        return snap, False
    try:
        return client.netgex(ticker), True
    except Exception as e:
        if "429" in str(e):
            time.sleep(10)
            return client.netgex(ticker), True
        raise
