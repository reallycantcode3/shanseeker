# Seat 3: price action and entry timing

## 1. How it actually thinks

- **There is no time-of-day rule anywhere.** The only hour penalty is `HOUR_OFFSET`, and honest mode sets it to zero (`confidence_calibration.py:251-253`). The RTH gate (`shanseeker.py:624-631`) allows 9:30 sharp. `failed_break` fires in **both directions** for most of the first 45 minutes, because today's H and L are both "made within 45 min" (`setups.py:621-633`). The charm multiplier works the other way: it *raises* GEX setups by 1.2-1.4x after 14:30 (`setups.py:138-146`). For `gamma_squeeze` that multiplier is applied a second time, on top of the 75 cap the detector already applied with its own charm bump (`setups.py:900-913`), so the cap is beaten exactly when theta is worst.
- **Candles are read from a bar that has not closed, then cached.** `last_candle_state` uses `m5_bars[-1]` from an `extended=True` series (`chart_analyzer.py:210, 380-398`). That bar is the one still forming, and it can even be a premarket bar. It stays cached for 5 min (`:194`). "Rejection" means wick > 50% of the bar with nothing else checked: no minimum range, and no requirement that the wick touched the level. "Heavy volume on the rejection candle" (`setups.py:244-246`) is actually today's partial *daily* volume against the 20-day average (`chart_analyzer.py:307-313`). The RSI "exhaustion" check uses daily RSI.
- **Level proximity is loose, and there are no extremes or stops.** `level_rejection` accepts anything within 25 bps (`setups.py:200`). `wall_rejection` fires on proximity alone (within 0.5%) with no candle at all (`setups.py:801`). The education's tolerance is about ±$0.50 on SPY, so both are several times wider. `failed_break` does not need anything to have broken: any 0.15% pullback from a fresh high counts (`setups.py:623-626`). It also scores a `bearish_breakdown` candle as "confirmation" (`:548`), which is chasing. No detector in `setups.py` produces a stop. `trade_picker.py:236` computes R:R, but nothing gates on it. `pin_magnet` buys between spot and the wall, which is a midpoint trade and a +gamma pin, both on the education's no-trade list. `trade_picker.py:150-151` even picks the midpoint strike.
- **The confirm gate chases.** A setup confirms on +0.15% from the anchor and is rejected on -0.5% (`snapshots.py:1077-1078`). It then fires at the current spot, which is a polled maximum and is always further away than the anchor. A fade at a level therefore enters further from the extreme, with less room to target. The reject line is a flat 0.5%, not the setup's own invalidation level.
- **Stale state can fire, especially after a restart.** The fire-on-confirm fallback fires candidates "no longer detected this cycle" (`shanseeker.py:1191-1232`). It uses the old `current_spot` as entry and never checks the resolver's current direction. `sweep_stale_candidates` runs only at the *end* of a cycle (`:1373`), and the collector does nothing outside RTH (`:1497`). So yesterday's candidates confirmed in the last 30 minutes fire on the **first 9:30 cycle**, using yesterday's spot as entry.
- **Opposite-direction conflicts get through two side doors.** `pin_magnet` (toward the wall) and `wall_rejection` (away from it) can fire opposite directions off the same wall, the magnet-vs-deflection contradiction left unresolved. The resolver catches this only on the main path. The `disp_retrace` path (`shanseeker.py:1018-1137`) skips the resolver, the confirm gate and the macro gate. It also logs entry at the 50% level rather than the real spot (`:1062`). Its "triggered" state covers the whole lower half of the zone (`displacement.py:572`), and its 15m bars include premarket (`shanseeker.py:991-992`). Measured against thin premarket bodies, the opening drive almost always counts as a "displacement", so this path fires around 9:45-10:30.

## 2. Refinements (ranked)

1. **Delete the fire-on-confirm fallback** (`shanseeker.py:1185-1262`) and call `sweep_stale_candidates()` once at startup. *Reason:* a setup the detector no longer sees has no thesis; firing it at an old spot after a restart is the worst stale-state path. *Effort:* S. *Risk:* a few late confirms are lost.
2. **Every setup carries an entry, stop and target, and fires only if R:R ≥ 3 at the actual fire price.** The stop is the rejected level, extreme or zone edge plus a buffer. The target is the next opposing node. Replace the +0.15% confirm with a structural one: a closed 5m bar back through the level (the Clinic's "stop order at the reclaim"). Reject when that level breaks, not at a flat 0.5%. *Where:* `setups.py` detectors, `snapshots.py:1197-1216`, `trade_picker.py:236`. *Reason:* "trade extremes, never midpoints" and the 3:1 floor. This one gate also blocks the chase. *Effort:* M. *Risk:* far fewer fires, which is the point.
3. **Add a time gate to all three fire paths: no fires 9:30-10:15 or 12:00-13:30 ET. Delete the charm multiplier** (`setups.py:138-146`, `900-907`, `937-944`). *Reason:* this is an education rule with no code behind it today, and the multiplier inflates late-day 0DTE long-premium signals. *Effort:* S. *Risk:* low.
4. **Fix the candle and level definitions.**
   - Classify only closed RTH bars (`chart_analyzer.py:380`).
   - A rejection needs `bar.h >= level - tol` and a close back below the level (mirror it for bottoms).
   - Use tolerance in dollars per ticker, not 25 bps.
   - Remove the daily volume and daily RSI bonuses from the intraday detectors.
   - `failed_break` must require a print beyond a premium level and then a close back inside. Stop scoring `*_breakdown`/`*_breakout` as confirmation.

   *Effort:* S-M. *Risk:* the detectors become rarer, and the old numbers are no longer comparable.
5. **Send `disp_retrace` through the same resolver, confirm, macro and time gates.** Build the 15m bars from RTH bars only, skip the forming bar (`displacement.py:509`), and record the real spot as entry. Raise the 2R target to 3R (`displacement.py:590`). *Effort:* M. *Risk:* this path currently carries most bearish fires, so bearish flow will thin out.
6. **Demote `pin_magnet` and `flip_proximity` to context so they can no longer fire. Stop keying candidates on float targets.** Targets built from spot or the interpolated flip change every cycle (`setups.py:846, 589, 595, 1049, 343`). The upsert matches on exact target equality (`snapshots.py:1149-1150`), so `wall_rejection`, `flip_proximity` and fallback-target `failed_break` can almost never confirm. Key on (ticker, type, direction, session) instead. Two related target bugs:
   - `level_rejection` sets its target to the rejected level itself (`setups.py:274`), which is behind the trade.
   - `alert_lifecycle.py:77-87` still reads the `wall_rejection` target as the wall, so a winning trade gets marked "invalidated".

   *Effort:* S. *Risk:* `pin_magnet` disappears from the feed.

## 3. Keep exactly as it is

The resolver's **"both sides close → CONFLICTED, no trade"** rule (`conflict_resolver.py:110-117`). It is the code version of "divergence is a warning, not an opportunity" and "no trade is a valid outcome". The fix is to make every fire path go through it, not to loosen it.

## Round 2: with data

**Package A, item A5: the data does not support the 09:30-10:15 block.** Opening fires were no worse on first touch than 10:15-12:00 fires. Compared day by day, the difference was +1.5 points, and the open was worse on only 12 of 28 days. The open is worse only on end-of-window return (-0.74 points, worse on 18 of 30 days). The lunch block is neutral. The rest of A5 holds: delete the charm multiplier, and the late session is the weakest window. Every other part of A1 that I can test also holds.

*How to read the numbers.* Session-capped columns only. Rows before 06-09 dropped for `failed_break`, and 12-01 dropped. "fav1st" is how often price first touched +0.5% before -0.5% (`first_touch_session`). "fin" is the end-of-window return of the underlying in the trade's direction. "win" is the +20% contract win, graded on the 534 rows that have a real premium. Format: n / number of trading days.

### 1. Round-1 refinements
- **R1, delete the fire-on-confirm fallback: CONFIRMED.**
  - It fired 213 times on 20 days, 198 of them `disp_retrace`. 28 fired between 09:30 and 09:40. 15 came from candidates first seen on an earlier day (10 days). Win rate 6 of 29.
  - It looks better than main-path `disp_15m` (fav1st 47% vs 28%), but that rests on two days. Without 06-08 and 06-09 the two are equal: fav1st 30% vs 30%, day-level fin -0.33 vs -0.32 (15 days).
- **R2, structural confirm plus R:R at the fire price: CONFIRMED that it chases; mixed on cost.**
  - 98% of 462 main-path confirmed fires (22 days) entered at least 0.15% past the anchor. The median was +0.22%.
  - Fires that chased 0.3% or more (n=207, 21 days) have worse day-level fin: -1.27 for 0.3-0.6% and -0.62 above 0.6%, against -0.43 for 0.15-0.3% (n=452).
  - But their fav1st (50-53% vs 44%) and wins (25-27% vs 17%) are not worse. Chasing costs the end-of-day return, not the first move.
  - R:R ≥ 3 cannot be tested, because no stop is recorded.
- **R3, time gate: WEAKENED for the open and lunch; CONFIRMED for the charm multiplier and the late session.**

  | Window | Fires / days | fav1st | Avg favourable move | Wins |
  |---|---|---|---|---|
  | 09:30-10:15 | 441 / 33 | 44% | n/a | 42/190 |
  | 10:15-12:00 | 468 / 30 | 42% | +0.89 | 33/183 |
  | Lunch | 202 / 25 | 41% | n/a | 14/44 |
  | Last 90 min | 307 / 29 | 35% | +0.30 | 14/75 |

  `gamma_squeeze`: 16 of its 17 fires came in the last 90 minutes. Each had raw 75 and fired at 90-97 only because of the charm multiplier. It won 1 of 17, on 3 days.
- **R4, candle and level definitions: CONFIRMED where I can test them.**
  - `level_rejection`: all 23 fires (10 days) have the target behind the entry. All 23 were graded `hit_target`, yet contract wins are 0 of 20 and day-level fin is positive on 0 of 10 days.
  - `failed_break` firing both ways in the open is rarer than I said: 7 ticker-days on 5 days (17 fires), and those did fine.
  - The closed-bar rule cannot be tested; bars are not stored.
- **R5, send `disp_retrace` through the gates: CONFIRMED for the gates; WEAKENED on "opening drive".**
  - Opening bodies are not inflated: the median body multiple is 5.4 at the open vs 5.5 in 10:15-12:00.
  - Bearish `disp_15m` at the open was the *best* cell: n=71, 15 days, day-level fin +0.50, positive on 8 of 15 days.
  - Bullish `disp_15m` is weak in every window: fav1st 28-32% over 16 days.
  - 304 of the 561 `disp_15m` fires came on 06-08 and 06-09.
  - `disp_15m` and `failed_break` fired opposite ways on one ticker within 30 minutes on 14 days, which shows the resolver being bypassed.
- **R6, demote `pin_magnet` and `flip_proximity`, and fix candidate-key churn: CONFIRMED strongly.**
  - Since 06-01, `wall_rejection` produced 3,275 candidates, 2,969 of them seen only once: 0 confirmed and 0 fired in 23 days.
  - `flip_proximity` produced 253 candidates, 251 seen once, 0 confirmed.
  - `pin_magnet` in the open: n=95, 30 days, day-level fin -0.94, positive on 13 of 30 days. In 10:15-12:00: n=56, 20 days, day-level fin +0.16.
  - `pin_magnet` fired both directions on one ticker within 30 minutes on 11 days.

### 2. New
1. **Opposite-direction fires on one ticker within 30 minutes are common but did not cost anything.** There were 341 of 1,608 RTH fires (24 days). They did no worse than the rest: fav1st 40% vs 41%, fin +0.08 vs -0.36. It is a noise problem, not a demonstrated loss.
2. **Direction matters more than the clock for `disp_retrace`.** Bullish is weak in every window; bearish holds up everywhere.
3. **10:15-12:00 is the best window on every measure.** Compared day by day against it, every other window has lower day-level fin. The data points to a core window more than to two blackout windows.

**What the data cannot tell us:** 33 days, May to July, one regime. fin is the underlying's move, not the option's. Premium grading is thin. Stops and bars were never stored, so the R:R and candle definitions cannot be tested.

### 3. Top 3 now
1. **Fix the bugs:** key candidates by session, put `level_rejection`'s target on the right side, and delete the fire-on-confirm fallback. Together these make `wall_rejection` and `flip_proximity` dead, `level_rejection` graded as wins, and stale fires possible.
2. **Confirm on structure and gate R:R at the fire price,** with a chase cap: no fire more than about 0.3% past the anchor, or past one third of the way to the target.
3. **Delete the charm multiplier and stop new 0DTE fires after 14:30.** Treat 10:15-12:00 as the core window. Keep the 09:30-10:15 block as a test, not a settled rule, and split `disp_retrace` by direction.
