# ShanSeeker mechanism review — shared brief (2026-12-01)

You are one member of a desk of options traders/analysts reviewing **how ShanSeeker thinks**, before it restarts.
Judge the education, the mechanisms and the reasoning. **Do not judge or look for results.**

## Hard rule: no outcome data
Do NOT open: `ShanSeeker/data/` (any DB, json, logs), `CALIBRATION_FINDINGS.md`, `alerts_dump.csv`, `alerts_table.txt`,
`backtest_candidates_dump.json`, `analyze_*.py`, `study_winners.py`, `final_summary.py`, `capture_by_trigger.py`,
`exit_logging_*.py`, `query_paper_trades.py`, `_eod_analysis.py`, anything under `tests/`, or any memory/notes folder.
If a code comment or doc quotes win rates, n=, P&L or backtest numbers, ignore the number and judge the logic.
Your argument must stand on trading logic and on the code itself.

## What ShanSeeker is (the thought process)
- A local options **signal generator** for a day trader (0-1 DTE, weeklies up to 7 DTE; a separate swing layer).
  The product is the signal; paper trading is only a tracking experiment that it runs itself.
- Intended order of reasoning: **dealer regime (GEX) -> flow -> price action**, then emit a signal that carries its
  regime context and a management plan. The human trader adds their own confluence before acting.
- Data in: Bullflow net GEX per strike x expiry (+ vanna/VEX), Bullflow live flow alerts (SSE), InsightSentry 1-min/5-min
  bars and quotes (Yahoo fallback), option quotes for contract pricing.
- **Weekly focus mode**: every GEX snapshot is filtered to <=7 DTE expirations before analysis (`lib/weekly_filter.py`).
- Universe from today: SPY, QQQ + the trader's 49-name Skylit watchlist (`lib/config.py`).
- A "win" is defined as a **playable +20% gain on the option contract** inside the tradeable window, not an
  underlying target touch. Intended management: take half at +20-25%, move stop to breakeven, trail the runner,
  never hold 0DTE into expiry.
- Confidence: detectors produce a raw 0-100 score; `lib/confidence_calibration.py` can add offsets ("honest" mode =
  raw score only). Signals fire at >=85 after a **confirm gate** (price must move a little in the signal's favour before
  it fires). The AI confluence layer is now OFF (`AI_CONFLUENCE_ENABLED=False` in `shanseeker.py`).
- Alerts go to the web UI sidebar/feed and to Discord (firehose + "proven" channel).

## The education it is supposed to follow
Read `Claude Projects/IB Strategy/teachings/skylit_academy_condensed.txt` (core) and, if useful,
`skylit_academy_learnings.txt` and `garma_adopted_rules.txt` in the same folder. Key ideas: chart forms the thesis,
Heatseeker (GEX map) confirms or vetoes it and is not a signal generator, flow is evidence and never the trigger;
king node / floor / ceiling / gatekeeper / air pocket; +gamma pins and slows, -gamma speeds up and overshoots;
trade extremes not midpoints; >=3:1 reward-to-risk; skip the first 45 min and lunch; SPX/SPY/QQQ agreement.
These are teaching claims, not proven facts. Where you think the education itself is wrong, say so.

## Code map (repo root `Claude Projects/ShanSeeker/`)
- Orchestrator: `shanseeker.py` (collector loop, fire/confirm gate, auto-paper attempt, position-management thread).
- Flow: `flow_stream.py`, `lib/flow.py`, `lib/flow_quality.py`, `lib/big_print.py`, `lib/bullflow_alerts.py`, `lib/journal.py`.
- GEX / dealer: `lib/analyzer.py`, `lib/weekly_filter.py`, `lib/dealer_regime.py`, `lib/key_levels.py`,
  `lib/loaded_strikes.py`, `lib/gex_flow.py`, `lib/gex_map_scan.py`, `lib/vanna_analyzer.py`, `lib/vanna_confluence.py`, `lib/day_plan.py`.
- Setups / price action: `lib/setups.py`, `lib/displacement.py`, `lib/chart_analyzer.py`, `lib/daily_chart.py`,
  `lib/pa_confluence.py`, `lib/confluence.py`, `lib/checklist.py`, `lib/timing.py`, `lib/conflict_resolver.py`.
- Scoring / emission: `lib/confidence_calibration.py`, `lib/edge_gate.py`, `lib/alert_lifecycle.py`, `lib/signal_tracker.py`, `lib/notifier.py`, `lib/trade_ticket.py`.
- Contracts / management: `lib/trade_picker.py`, `lib/contract_guide.py`, `lib/option_symbol.py`, `lib/paper_trader.py`,
  `lib/win_criteria.py`, `lib/management_quality.py`.
- Swing layer: `lib/swing_*.py` (out of scope unless your lens says otherwise).

## Your report (max ~700 words, markdown, write it to the file path your task gives you)
1. **How it actually thinks** in your area (3-6 bullets, cite `file:line`). Note any place where the code does not do
   what the thought process above says.
2. **Refinements**, ranked, at most 6. For each: what to change, `file:line`, the trading reason (education or
   mechanism), effort (S/M/L), and the risk of the change. Prefer removing or simplifying over adding.
3. **One thing to keep exactly as it is**, and why.
Be concrete. No generic advice. No numbers about performance.
