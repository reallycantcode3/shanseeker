# Seat 5: adversarial quant / signal architect (score to emitted alert)

## 1. How it actually thinks

- **There is no GEX -> flow -> price order.** Seven detectors run side by side and each adds up its own points (`lib/setups.py:91-97`). The chart-first ones (`level_rejection` :172, `failed_break` :466) run in any dealer regime. Flow counts any call as bullish and any put as bearish, whatever side of the market the print hit (`setups.py:1168-1175`). It also adds up to +15/+18/+20/+22 (:258, :739, :1027, :816), which is enough to push a setup over 85. So flow can be the trigger.
- **The fire path ignores the weekly focus.** `shanseeker.py:682-683` runs `analyze(snap)` and `build_multi_window` on the raw full chain, and `_history_provider` (:634-650) is not filtered either. Only the web sidebar filters (`web/app.py:124-139, 174`). That means the regime sign, walls and scores behind a Discord fire are not the ones the sidebar shows.
- **"Confidence" is a count of tags, not a probability.** The highest sums the detectors can reach are 110-143, then `min(100, …)` cuts them off. In the last 90 minutes a charm multiplier of x1.2-1.4 scales the whole score, flow and EMA bonuses included (`setups.py:143-146`). `gamma_squeeze` gets the multiplier twice (:898-907 and :145), which breaks its own 75 ceiling, and that is the only way it can reach 85. The `GEX_DRIVEN_TYPES` set lists `negative_gex_reversal` and `wall_break`, but the detectors emit `neg_gex_reversal` (:384) and no `wall_break` at all. Inputs that move together are counted again and again:
  - 15-min wall growth and 0DTE wall growth come from the same window (:722 and :747).
  - Level-rejection's premium / 2-level / 2-premium / at-level bonuses all describe one cluster (:227-242).
  - One 5-minute rejection candle can create up to four setups of different types (level_rejection, neg_gex_reversal, failed_break, flip_proximity).
  
  The conflict resolver's 10-point gap (`conflict_resolver.py:111`) is meaningless once two scores are both capped at 100.
- **Calibration does nothing in honest mode.** Every offset is set to zero (`confidence_calibration.py:251-252`). The wall-vs-trend "cap" is 85, which equals the fire bar (`:264` vs `shanseeker.py:788`), so it never blocks a fire.
- **Old state survives restarts and fires.**
  - The confirm gate keeps the highest excursions and only ever leaves `pending` (`snapshots.py:1204-1216`). A confirmed setup stays confirmed even after price runs through the 0.5% stop.
  - `upsert_candidate` reuses any `watching` row, however old (:1155).
  - The sweep only runs after a full cycle and never runs off-hours (`shanseeker.py:1373, 1497-1528`).
  - The fire-on-confirm fallback fires setups the detector no longer sees, using `cd['current_spot']` (:1216). That is the months-old spot. It then auto-papers a strike picked off that spot (:1246-1258). This is today's fire with spot 16% away.
- **The displacement path skips the macro gate, the confirm gate and the conflict resolver** (`shanseeker.py:969-1137`). Its Discord post shows the raw `ev.score`, not the calibrated number that decided the fire (:1098).

## 2. Refinements (ranked)

1. **Remove the stale-fire paths.**
   - What to change: delete the fire-on-confirm fallback (`shanseeker.py:1185-1262`). In `upsert_candidate` (`snapshots.py:1155`), start a fresh row when `last_seen` is older than `STALE_SECONDS` or from a previous session. Sweep all `watching` rows inside `main()` before the first cycle. At fire time, require that the current spot still sits on the confirmed side and the stop was never touched; no sticky `max()`.
   - Trading reason: a signal must describe the market as it is now. A thesis the detector no longer sees is not a signal.
   - Effort: S.
   - Risk: you lose a few signals where the detector flickered off for one cycle. That loss is intended.
2. **Run one analysis and one fire function for every path.**
   - What to change: apply `filter_to_weekly` to `snap` and to history in the collector, ideally through one function shared with `web/app.py:144`. Send displacement fires through the same RTH / macro / confirm / resolver gates. Post the number that gated the fire.
   - Trading reason: the sidebar, Discord and paper should be describing the same dealer map.
   - Effort: S-M.
   - Risk: the mix of setups that fire will change, since the regime sign and walls move. That is the intended design.
3. **Replace the 0-100 sum with an evidence-family checklist.**
   - What to change: count one vote per family: regime fit, location (extreme vs midpoint), price-action trigger, and flow on the correct side. Delete the charm multiplier (`setups.py:138-146, 898-907, 937-944`) and the duplicate bonuses listed above. Flow becomes a tag and can no longer push a setup over the bar. Fire on GEX regime + PA trigger; show the family flags instead of a fake percentage.
   - Trading reason: the education says Heatseeker confirms or vetoes and flow is evidence. Adding points breaks both rules.
   - Effort: M.
   - Risk: it resets every threshold, so it needs a fresh forward look.
4. **Delete dead code and dangerous toggles.**
   - What to change:
     - Remove the AI gate code (`shanseeker.py:57-80, 302-347, 380-424, 455-621`) and the `ai_*` paper events (`notifier.py:585-587`).
     - Remove the unused imports (`shanseeker.py:32-36`: decide_setup_trade, upgrade_to_ultra_if_confluence, open_position, log_pushed_alert; the top-level pick_contract import is a duplicate).
     - Remove the unused constants and dead branches: `snapshots.FIRE_THRESHOLD=75`, `SOFT_LIST_MIN_CONF`, `_detect_swing_accumulation`, `VANNA_OFFSET` and `GEX_AGREEMENT_OFFSET` (inert or all zero), and the neutral branch of `_excursion_pct`.
     - Remove the whole offset stack together with the `MIMIR_CALIBRATION_MODE` env var, which can quietly switch back on offsets the module's own notes call anti-ranking.
     - Make the wall-vs-trend cap a real veto, or delete it.
     - The Claude pulse still runs every 15 minutes (`shanseeker.py:1558-1582`); decide whether to keep it.
   - Effort: S.
   - Risk: low.
5. **One idea should produce one message.** Today a single idea can produce:
   - a WATCHING ping at ≥78 (`shanseeker.py:748`), with a 300 s in-memory dedup. It pings again on every cycle longer than 5 minutes and after every restart.
   - a FIRE post to the firehose (+ the proven channel).
   - a `None→looking_to_enter` lifecycle ping in the same cycle (`alert_lifecycle.py:312`).
   - repeated approaching / looking pings, because states are deliberately non-sticky (:14-17) and there is no dedup.
   - paper-event pings.
   - more fires from sibling detectors on the same candle, because the dedup key includes `setup_type` (`snapshots.py:1037`).
   
   What to change: drop the WATCHING and looking_to_enter pings. Send terminal lifecycle pings only, once each. Dedup fires by ticker + direction within a window, merging the reasons.
   - Effort: S-M.
   - Risk: less "activity" in the feed. That is the point.
6. **Stop printing "PROVEN … n= wr" on alerts.**
   - What to change: remove the PROVEN routing and the Edge field from embeds (`notifier.py:145-148, 262`), or regrade on the contract-+20% metric (`win_criteria`). The same applies to lifecycle `HIT_TARGET`.
   - Trading reason: `edge_gate` grades on whether the underlying touched the target (`edge_report.py:66-74`), and each detector sets its own target (`setups.py:846`, :589, spot x1.005). The grading is circular: a closer target means more "wins", which means PROVEN. It also contradicts the stated definition of a win.
   - Effort: S.
   - Risk: the friend channel goes quiet until a real grade exists.

## 3. Keep exactly as is

The fire-time record cannot be changed after the fire, and the regime stamp is written in one central place (`snapshots.py:975-987`; `set_alert_vanna` only tags, :1325-1336). Every alert keeps the exact number and context that gated it. That is the only reason a review like this one can be honest. Do not let any later path rewrite it.

## Round 2 — with data

Scope of the data: `alerts_log`, 1,816 alerts over 33 days (05-14..07-02), with pre-06-09 `failed_break` rows removed. Session-capped outcomes are used throughout, and averages are day-level means.

The data does not show any Package A item to be wrong. One caution on A3, which is not my seat: bearish `big_print` was the best session group (day-mean fin +0.63%, n57, 8 of 12 days positive; playable win 53%, n45 over 11 days). All of it falls in one three-week stretch, and bullish `big_print` was negative. So demote it on mechanism grounds, but keep logging it so it can still be graded.

### 1. Round-1 refinements against the data

1. **Stale-fire paths: confirmed, and worse than I described.**
   - The fallback fired 217 times on 21 days.
   - Every non-displacement fallback fire (17 of 17, on 11 days) came from a candidate last seen in an earlier session. These are overnight carry-overs that fire at the next open; 28 fallback fires happened before 09:45.
   - Today's two fallback fires came from candidates first seen about 152 days earlier. Their entries were 12% and 20% away from the snapshot spot (AAPL 309.16 vs 351.06, GOOGL 359.73 vs 299.87).
   - The "sticky confirm" part is **weakened**. Only 16 of 477 confirmed fires (11 days) went out after the excursion had fallen back below +0.15%, and the median fire happens in the same cycle as the confirmation.
2. **One analysis and one fire path: partly confirmed.**
   - The weekly-filter mismatch cannot be tested, because alerts do not store which expiries fed them.
   - Displacement trigger fires, compared with confirmed main fires on the same 17 days: session stop-out 61% (n451) vs 38% (n424), and first touch favorable 29% vs 28%.
   - The entry recorded for a displacement fire is the 50% level, not the market price: median 0.17% from the snapshot spot, 90th percentile 0.71%. 24 of the 31 alerts with an entry more than 1% from spot are displacement fires.
3. **Replace the 0-100 sum: confirmed.**
   - Within each day, the rank correlation between calibrated confidence and the session result averages +0.03 (30 days, 19 positive). Against the playable +20% win it is −0.12 (14 days, 5 positive). Raw confidence gives +0.09 (21 days) and −0.08 (14 days).
   - The top of the scale is the worst band. At 100: fin −0.63% (n250, 31 days), win 13.7% (n123). At 85-89: fin −0.49% (n556, 29 days), win 28.8% (n183).
   - Saturation: 13.8% of all alerts sit at 100, including `pin_magnet` 37% (n421) and `failed_break` 28% (n302).
4. **Delete dead code: untestable.** It is a code-hygiene item and nothing in the data argues against it.
5. **One idea, one message: confirmed.**
   - The 1,816 alerts form 1,066 ticker+direction clusters (alerts chained within 30 minutes): 1.70 alerts per idea overall, and 1.63 after 06-09 (16 days). 56% of all alerts sit in a cluster with more than one alert.
   - Most of the extras are the same setup type firing again after its target drifted past the 0.1% dedup tolerance. `disp_retrace_15m` added 288 extras over 10 days, `flip_proximity` 202 over 6 days, and `failed_break` 65 over 14 days.
   - Three days (05-28, 06-08, 06-09) carry 370 of the 750 extras. The remaining 380 are spread over 25 days.
   - Discord sends are not logged, so the actual number of messages cannot be counted.
6. **PROVEN label: confirmed, and stronger.**
   - I re-applied `edge_gate`'s grading logic to the current table.
   - Two groups grade PROVEN. `flip_proximity` bearish has a 50% hit rate with a median target only 0.14% away, and no premium grades at all. `pin_magnet` bearish has 0 playable wins in 16 graded alerts over 8 days.
   - Meanwhile the best session group, bearish `big_print`, grades SUPPRESSED.
   - The hit rate follows how close the detector puts its own target: `level_rejection` targets sit a median 0.17% away and hit 100% (n11); `neg_gex_reversal` targets sit 1.85% away and hit 0% (n10).

### 2. New from the data

- **The fallback is also a hidden displacement route.** 200 of the 653 displacement fires (19 days) came through it, firing on "approaching" candidates before the 50% trigger was reached. On the same 17 days these early fires had a lower stop-out rate than real trigger fires (50% vs 61%). Deleting the fallback (A1) also deletes this route. If early displacement entries are wanted, they need their own explicit rule.
- **The confirm gate does not improve first touch.**
  - Confirmed main fires had a favorable first touch 28% of the time, the same as ungated displacement fires (29%).
  - `pin_magnet` before the gate: 35% favorable and 34% stopped (n296, 11 days). After the gate: 25% and 49% (n114, 22 days). These are different days, so this is not proof.
  - The median fire comes +0.21% after the anchor, which means the gate is chasing.
- **The ticker flips direction.** There were 333 pairs of opposite-direction fires on the same ticker within 30 minutes, across 26 days. The conflict resolver only works inside a single cycle.

What the data cannot tell me: these are about 33 days of one May-July regime. Only 534 alerts on 16 days have trusted premium grades. Every before/after comparison mixes the change with the change in days.

### 3. Top 3 now

1. **Delete the fallback and make candidates fresh each session (A1).** Stale fires happen every morning, not only after restarts.
2. **Make each idea one alert.** Dedup by ticker + direction within 30 minutes regardless of target drift, and block an opposite-direction fire inside that window.
3. **Remove the 0-100 number and the PROVEN labels and use the evidence checklist.** The number does not rank outcomes, and the top band does worst.
