# Round 2: the same desk, now with data (2026-12-01)

Your round-1 report (your `seatN_*.md`) judged mechanisms only. Now test **your own observations and refinements**
against what ShanSeeker actually recorded. The question: **does anything change?** Confirm, weaken or reverse each
point, and add anything new the data shows. Package A from `REPORT.md` is being applied to the code right now
(lead is editing `shanseeker.py`, `lib/snapshots.py`, `lib/flow.py`, `lib/big_print.py`, `lib/setups.py`,
`lib/notifier.py`, `lib/alert_lifecycle.py`, `lib/confidence_calibration.py`, `lib/paper_trader.py`). Read code from
your round-1 memory or `git show HEAD:<path>`, not the working tree. If the data says a Package A item is WRONG, say so
at the top of your section in bold.

## Data access (read-only)
- DB: `C:\Users\Shan\Desktop\Claude Projects\ShanSeeker\data\snapshots.db` (30 GB, live collector writing).
  Open ONLY with `sqlite3.connect('file:...snapshots.db?mode=ro', uri=True, timeout=30)`. Never write.
- **Do not scan the `snapshots` table** (the bulk of the 30 GB). If you need GEX maps, query one ticker and a narrow
  time range through `idx_snapshots_ticker_time`. Everything else is small.
- Useful tables:
  - `alerts_log` (~1,850 fired signals, 2026-05-14 .. 07-02 plus 12-01; 34 trading days). Key columns: `fired_at`, `ticker`,
    `setup_type`, `direction`, `horizon`, `confidence`, `raw_confidence`, `entry_spot`, `target_strike`, `reasons_json`,
    `flow_count`, `status`, session-capped outcome columns **`mfe_session_pct`, `mae_session_pct`, `fin_session_pct`,
    `first_touch_session`, `would_stop_out_session`** (use these, not the full-window `max_return_pct` columns, which
    span overnight gaps), option columns `option_premium_at_fire`, `option_premium_peak`, `option_premium_source`,
    `option_dte_at_fire`, regime stamps `gex_sign_at_fire` / `iv_regime_at_fire` (values are `'pos'/'neg'/'neutral'`,
    only from ~06-10 on).
  - `paper_positions` (579, from 06-09): entries, exits, `status`, `realized_pnl`, `is_shadow`, `gate_tags`, `exit_reason`,
    `alert_id`, `trigger_source`. `paper_management_actions` has every exit decision.
  - `setup_candidates` (watching → fired/dropped; confirm-gate fields), `flow_alerts` (4,000 raw Bullflow alerts,
    `raw_json`), `alert_journal` (flow alerts tracked on premium, `peak_return_pct`, `t1_hit`, `stop_inferred`,
    `hour_of_day_et`), `signal_outcomes`.
- Docs that contain earlier findings (now allowed): `CALIBRATION_FINDINGS.md`, `EXPERT-REVIEW.md`, `HANDOFF.md`.
- Known measurement facts: the "playable +20% contract" win is in `lib/win_criteria.py`; only a minority of alerts
  have a trusted premium (`option_premium_source` in 'yf'), so premium-based grading is thin. `failed_break` rows
  before 2026-06-09 were produced by a bug, so exclude them. Treat `bs` premium as synthetic.

## Statistical discipline (required)
- Report **n and the number of distinct trading days** for every number. A result carried by 1-3 days is a day effect,
  not an edge: show a per-day breakdown or a day-level mean when a claim rests on it.
- Prefer session-capped outcomes and day-level means. Compare against a sensible baseline (e.g. all alerts of the same
  horizon, or the opposite direction) rather than zero.
- This is ~34 days of one regime period. Say what the data **cannot** tell you.

## Your output
Append a section `## Round 2 — with data` to the end of your own `seatN_*.md` (max ~600 words):
1. Each round-1 refinement: **confirmed / weakened / reversed / untestable**, one line of evidence each (numbers with n, days).
2. Anything new the data shows in your area (max 3 items).
3. Your top 3 refinements now, in order.
Then reply with only: the file path, and one line per change from round 1 ("no change" is a valid answer).
