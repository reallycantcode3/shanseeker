# Seat 2: options flow trader

## 1. How it actually thinks about flow

- **The feed has no side.** A Bullflow SSE alert carries only `symbol, alertName, alertPremium, averageFillPrice, timestamp, alertType` (`lib/bullflow.py:82-93, 256-267`). It has no bid/ask side, open/close, legs, size, OI or spot at execution. Everything about direction downstream is assumed.
- **Calls are treated as bullish and puts as bearish, everywhere.** This happens in `lib/setups.py:1160-1170` (`_flow_summary`), `lib/flow.py:129-130` (the checklist and UI summary), `lib/journal.py:121` and `lib/big_print.py:116`. Only `big_print` admits it in text: "assuming BOUGHT, unverified" (`big_print.py:15-19, 125`). Spreads, overwrites, hedges and closes all count as directional bets. SPY/QQQ put flow is mostly hedging, yet it scores as bearish evidence.
- **Flow is a trigger in four places, against the education.** The education says flow is "never the trigger".
  - A mega or grenade alert opens a paper position on its own (`flow.py:54-72` -> `paper_trader.py:426-437`). That path skips the edge gate, the confirm gate and the timing rules, and `is_ticker_conflicted=False` is hard-coded (`flow.py:70`). It also enters at the whale's own fill price.
  - `big_print` writes a fired alert at a fixed confidence of 88. That is above the fire bar (`shanseeker.py:43`, 85), and the alert goes to Discord directly (`big_print.py:165-203`), skipping the confirm gate, conflict resolver and timing. Its comment, "below the auto-paper bar (95)", is stale: `AUTO_PAPER_CONFIDENCE` is 85 (`shanseeker.py:55`).
  - `gamma_squeeze` cannot fire without 2 or more same-colour alerts (`setups.py:887, 926`). That is a raw count, so noise-tier alerts count too.
  - A mega alert upsizes any trade to ULTRA (`paper_trader.py:472-497`).
- **In setups, flow is a score boost that can decide the fire.** The boost is up to +15 to +22 points (`setups.py:257, 373, 436, 567, 738, 815, 1026, 1108`). For example, `level_rejection` reaches the 85 bar with flow plus one other factor. There is no penalty for opposing flow: `bearish_flow_premium` is carried for display only. So the education's rule "when price and flow disagree, reduce or pass" is not implemented.
- **The same print is counted several times.** One block often triggers Sizable Sweep, Grenade Trade and Urgent Repeater together. `journal.py:47-67` dedups those within 60 s, but `_flow_summary` and `recent_alerts_summary` sum every alert (`setups.py:1159`, `flow.py:128`). One print can therefore pass `aligned_score >= 1.5` and the squeeze rule's "2 alerts" by itself. Repeater alerts re-fire by design, and the same print can arrive twice as both an `algo` and a `custom` alert, since `alertType` is stored but never used.
  - One $1M 0-3 DTE print fans out into five paths: journal, a Discord flow ping, a paper trade, a big_print alert, and 6 h of setup boosts.
- **Thresholds are absolute dollars and ignore moneyness and the weekly focus.** `mega` means $1M or more at 3 DTE or less for any ticker (`flow_quality.py:98`). That is routine in SPY and huge in a mid-cap. Deep-ITM prints are often stock replacement or spread legs, and they count fully. GEX is filtered to 7 DTE or less, but flow is not: LEAPs still feed raw counts and premium (squeeze gate, checklist). The 6 h window has no decay (`shanseeker.py:685`), so a 09:35 print still votes at 15:00.
- **`journal._gex_agreement_for_alert`** (`journal.py:91-97`) maps a positive regime to calls and a negative regime to puts. The education says regime is behaviour, not direction. This label is printed on Discord flow cards as "GEX agrees" (`notifier.py:175`), even though calibration already zeroed it out (`confidence_calibration.py:159-173`).
- **`lib/bullflow_alerts.py` is not flow.** It is a flag-off stub that creates price-trigger alerts with a guessed schema. `lib/confluence.py` holds swing-layer geometry and makes no use of flow.

## 2. Refinements (ranked)

1. **Remove flow as a trigger.**
   - Change: delete the `paper_consider_alert` call (`flow.py:66-72`) and the ULTRA upgrade (`paper_trader.py:472`). Turn `big_print` into an observation row: confidence below 85, no `notify_setup_fire` (`big_print.py:53, 195-205`).
   - Reason: the education says flow is never the trigger, and the side is unknown.
   - Effort: S. Risk: fewer paper trades, and the big_print tracking history becomes non-comparable.
2. **Stop scoring flow as directional points.**
   - Change: replace the `aligned_score` boosts (all `setups.py` lines above) and the squeeze flow gate with a neutral evidence line on the signal: "flow: supports / challenges / unknown-side", plus a "weakens if" note. At most, allow a small capped nudge that can never be the margin across 85.
   - Reason: a print shows "what traded, never who, why, or open vs close", and ask side is not bullish.
   - Effort: M. Risk: squeeze setups need a non-flow confirmation, or they die.
3. **Collapse prints before any counting.**
   - Change: reuse the `journal.py:50` dedup idea (same symbol within 60 s, across algo and custom) inside `_flow_summary` and `recent_alerts_summary`. Count Repeater bursts once.
   - Reason: one block is one piece of evidence.
   - Effort: S. Risk: low.
4. **Filter what flow is allowed to say.**
   - Change: drop prints over 7 DTE (and over 1 DTE for 0DTE setups), deep-ITM prints (strike vs latest spot, as `big_print._latest_spot` already does), and SPY/QQQ puts from directional use. Add decay over the 6 h window. Scale the mega cutoff per ticker (index vs single name).
   - Effort: M. Risk: the thresholds become new tuning knobs.
5. **Delete `_gex_agreement_for_alert` and its Discord label** (`journal.py:70-99`, `notifier.py:175`).
   - Reason: it teaches that regime equals direction.
   - Effort: S. Risk: none.
6. **Delete `lib/bullflow_alerts.py`**, or rename it so nobody confuses it with the flow stream.
   - Effort: S. Risk: none, because it is flag-off.

## 3. Keep exactly as is

Flow never reaches the "proven" Discord channel (`notifier.py:314-318`), and the setup confidence is the only thing that routes there. This is the one place where the code already treats institutional flow as context rather than a signal, and it keeps unverifiable, side-blind prints away from the trader's highest-trust feed.

## Round 2 — with data

**Nothing in the data says a Package A item is wrong.** A3 (flow is never a trigger) holds.

Data used: `alerts_log` outcomes are session-capped (`fin_session_pct` is signed in the direction of the signal), with `failed_break` rows before 06-09 excluded. Option outcomes use the `yf` premium source only.

### 1. Round-1 refinements against the data

1. **Flow never triggers: confirmed.**
   - Flow-triggered paper trades: `alert_mega` n=11 over 8 days, average -$2.03; `alert_grenade` n=8 over 6 days, average -$6.47.
   - `big_print` is no better than the system's other alerts:
     - Session-final: -0.07% (n=126, 14 days) vs -0.20% for all other 0DTE-horizon alerts (n=1,393, 34 days). Day means are -0.18 vs -0.08.
     - Option +20% (yf): 52/102 vs 152/338.
   - Nothing here earns big_print a fire at 88.
2. **Flow as a tag, not points: confirmed, with a caveat.**
   - Pooled GEX detectors look better when boosted: session-final -0.01% (n=183, 24 days) vs -0.23% (n=696, 34 days).
   - That gap is composition, not flow:
     - Paired by day and direction, the median gap is -0.10 and boosted wins 17 of 36 cells.
     - Paired by day, ticker and direction, the mean gap is -0.52 and boosted wins 7 of 15.
     - The day-level average is carried by 06-02 and 06-03, which have n=2 boosted rows each.
   - Boosted `pin_magnet` gets stopped more often: 43% vs 33%, MAE -1.96 vs -1.19 (n=54 over 19 days vs n=317 over 32 days).
   - The caveat: option +20% (yf), paired by day, is +8.6 points better when boosted (better on 9 days, worse on 4, n=153 vs 190 over 17 days). That is weak evidence, but enough to keep flow visible as a tag rather than delete it.
3. **Collapse duplicate prints: weakened.**
   - Bullflow's own multi-detector fan-out is rare: only 26 of the 178 prints that include an algo alert set off more than one alert within 60 s.
   - The duplication comes from the custom screeners re-firing on the same contract. 309 multi-alert clusters hold 21% of all alerts, mostly `Shan` (198 clusters) and `Indexes` (85).
   - Deduping changes no fire decision. All 199 flow-boosted rows still clear `aligned_score >= 1.5`, because a single short-dated print already clears it.
4. **Filter what flow may say: index part confirmed and widened; deep-ITM part weakened.**
   - Index prints (SPY/QQQ) point the wrong way more often than not:
     - Hit rate in the assumed direction is 47% at 30 min (n=420, 12 days) and 40% at 60 min.
     - Index calls hit 36% at 60 min (n=231, 11 days).
     - Calls-minus-puts is negative on 8 of 11 days at 30 min.
   - Over 7 DTE carries no information: 47% hit (n=159, 31 days). A ≤7 DTE filter would remove 37 of the 199 boosts.
   - Deep-ITM prints are no worse than ATM on spot direction (56% vs 50% hit at 30 min, n=824 over 24 days vs n=1,799 over 33 days).
   - Per-ticker size is confirmed. The `mega` journal rows have a median peak of +3.8% (n=197, 22 days), against +14.8% for `grenade` (n=47, 22 days). Also, 116 of the 304 mega rows are SPY `Indexes` prints from a single day (06-17).
5. **Delete the "GEX agrees" label: confirmed.**
   - Journal median peak is +4.0% for "agrees" (n=136, 24 days) and +5.4% for "opposes" (n=93, 20 days).
6. **Delete `bullflow_alerts.py`: untestable.** There is no data on it; no change.

### 2. New findings

- **The flow tape is mostly the trader's own screeners.**
  - Of 4,003 alerts, 95% come from the custom screeners `Shan` (3,007) and `Indexes` (801). Only 195 are Bullflow algo alerts.
  - The quality tiers are keyed on algo names, so custom alerts fall to the default name weight. In practice, "flow agrees" means "the trader's screener hit".
- **Calls vs puts says almost nothing about direction.**
  - All prints, collapsed to one per contract per 60 s: 52% hit at 30 min (n=2,864, 33 days) and 51% at the close.
  - Calls-minus-puts by day is positive on 15 of 26 days at 30 min and 12 of 25 at the close.
  - Put big-prints beat call big-prints: session-final +0.17 vs -0.26, n=57 over 12 days vs n=69 over 14. But bearish beat bullish across every detector in this period, so that is a regime effect, not an edge in put prints.
- **The journal cannot grade the stop.**
  - `stop_inferred` is 0 on all 351 rows. No peak ever falls below -10%, and 107 of the 304 mega rows have no peak at all.
  - The journal records only the best price within 60 minutes, so it is upward-biased and says nothing about drawdown.

**What this data cannot tell us:** the feed has no side, so bought cannot be separated from sold. The sample is 34 days from one May–July regime. The custom screeners cover only 20-21 of those days.

### 3. Top 3 refinements now

1. **Flow is never a trigger (A3).** Unchanged.
2. **Flow becomes a tag, and some flow gets no directional reading at all.** Drop all index flow (calls and puts) and all prints over 7 DTE from the direction read.
3. **Make "flow supports" mean more than one print.** Use one vote per contract and a per-ticker premium floor in place of the absolute $1M `mega` rule. Deduping alone is cosmetic.
