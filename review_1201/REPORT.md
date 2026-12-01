# ShanSeeker restart review: what to refine (2026-12-01)

A desk of five reviewers looked at **how ShanSeeker thinks**: the GEX/dealer trader, flow trader, price-action trader,
risk manager and a signal-architecture skeptic. They were given the Skylit Academy education, the code and the design
intent, and **no results data**. Seat reports: `seat1_gex.md` … `seat5_arch.md`.

Claims marked ✔ were checked in the code by the lead after the reviews.

## The one-line verdict
ShanSeeker runs the education **backwards**. The education says *chart forms the thesis, GEX confirms or vetoes, flow is
evidence and never the trigger*. In the code, GEX and flow **trigger** signals and price action is a loose afterthought.
The fix is mostly deleting and gating, not adding.

## Package A: bugs to fix before trusting any signal (small effort, all seats agree)

| # | Fix | Why | Where |
|---|---|---|---|
| A1 | **Stop stale fires.** Delete the fire-on-confirm fallback. Clear watching candidates at startup. Start a fresh candidate each session. Re-check the confirm at fire time instead of keeping it "sticky". | It fires setups the detector no longer sees, at an old spot. This caused today's GOOGL alert (spot 16% away). After any restart, yesterday's late confirms fire on the first 09:30 cycle. ✔ | `shanseeker.py:1185-1262`, `:1373`; `snapshots.py:1155, 1204-1216` |
| A2 | **Alerts use the same map the screen shows.** Apply the weekly filter in the collector. Use the front expiry for 0DTE signals. | The collector analyzes the full all-expiry chain, while only the web UI filters. The filter is also **0-3 days, not 7**. ✔ | `shanseeker.py:682-686`, `weekly_filter.py:23` |
| A3 | **Flow is never a trigger.** Remove the flow→paper-trade path and the "mega upsizes to ULTRA" rule. Make big_print an observation (no fire at 88). | The education says it directly. The feed has no buy/sell side, so it can't tell bought from sold. ✔ | `flow.py:51-72`, `paper_trader.py:472`, `big_print.py:53,195-205` |
| A4 | **No 0DTE into expiry.** No new 0DTE entries after ~15:00. Flatten at 15:45. The runner exits on its trail, not on a 60-minute clock. | Fires are allowed until 16:00 and the manager stops at 16:00, with no flatten step. | `shanseeker.py:624-631, 1436-1445`, `paper_trader.py:1583` |
| A5 | **Time gate on every fire path.** No fires 09:30-10:15 or 12:00-13:30. Delete the late-day "charm" score multiplier. | This is an education rule with no code today. The multiplier boosts long-premium 0DTE signals in the worst-theta hour and breaks gamma_squeeze's own cap. | `setups.py:138-146, 898-913` |
| A6 | **One idea = one message.** Drop the WATCHING and looking_to_enter pings. Send each terminal lifecycle ping once. Dedup fires by ticker + direction. | One idea currently produces 4-6 Discord/sidebar messages. | `shanseeker.py:748`, `alert_lifecycle.py:312`, `snapshots.py:1037` |
| A7 | **Remove the "PROVEN … n= wr" label.** | It grades on underlying target touches that each detector sets itself (closer target = more "wins"). That is circular, and it contradicts the +20% contract win. | `notifier.py:145-148, 262`, `edge_report.py:66-74` |
| A8 | **Make the wall-vs-trend cap a real veto.** | The cap is 85, which equals the fire bar, so it blocks nothing. ✔ | `confidence_calibration.py:259-264` |

## Package B: make it think like the education (medium effort, a redesign)

1. **GEX confirms or vetoes, it doesn't trigger.** Delete `flip_proximity` and `gamma_squeeze`. Make `pin_magnet` a target source only (today it buys midpoints into a +gamma pin, which the education lists as a no-trade). `wall_rejection` must see a rejection candle at the node. *(GEX, PA)*
2. **Every signal carries one plan.** The stop sits one node beyond the deflection node (with padding on −gamma nodes) and T1 is the next opposing node. It fires only if R:R ≥ 3 at the actual fire price. On the option: half off at +25%, then breakeven, then trail, with a −50% disaster stop. Contract, stop, T1 and R:R go in the Discord post. Today a signal carries four different stops and R:R gates nothing. *(Risk, PA, GEX)*
3. **Flow becomes a tag, not points.** Show "supports / challenges / unknown side" on the signal. Count each print once (one block sets off 2-3 Bullflow alerts), drop >7 DTE and deep-ITM prints, and treat SPY/QQQ puts as hedges. *(Flow, Arch)*
4. **Replace the 0-100 sum with an evidence checklist.** One vote each for regime fit, location (extreme vs midpoint), price-action trigger, and flow on the right side. Today the scores add up to 110-143 and are cut at 100, and correlated inputs are counted 2-4 times. *(Arch)*
5. **Price-action definitions.** Read only closed RTH bars, with no premarket bar or partial bar. A rejection must touch the level and close back. Set tolerance in dollars per ticker, not 25 bps. A failed_break needs a real break and a reclaim. Confirm on a closed 5m bar back through the level, not a +0.15% move away from the extreme (which chases). *(PA)*
6. **Send disp_retrace through the same gates** (resolver, confirm, macro, time). Use RTH-only bars, the real entry spot, and 3R instead of 2R. *(PA, Arch)*
7. **Dealer-map hygiene.** Pick king, floor and ceiling by absolute size near spot, and size thresholds against each ticker's own book (today SPY always reads "extreme" and single names "weak"). Fix the signed "shrinking" bug for negative nodes. Settle `neg_gex_reversal` (it fades −gamma moves, which day_plan forbids). *(GEX)*
8. **Contract tradability.** Pick the strike from the listed chain inside the delta band, with a minimum premium and a maximum spread. Fix the Thursday weekly that lands at 8 DTE. *(Risk)*

## Package C: cleanup
Delete the AI gate code and `ai_*` events, the calibration offset stack and the `MIMIR_CALIBRATION_MODE` switch, unused imports and constants, `lib/bullflow_alerts.py`, and the "GEX agrees" flow label (regime is behaviour, not direction). Also decide whether to keep the 15-minute Claude pulse; it still spends money.

## Keep exactly as is
- Node change in today's expiry (`compare_per_expiration`, `_zero_dte_dynamics_at`): it reads the sign correctly on both + and − nodes.
- Conflict resolver "both sides close → CONFLICTED, no trade". The fix is to route *every* path through it.
- The stale-quote rule: it never makes up a price, and stops fill at the current price.
- Fire-time records can't be changed and stamp regime in one place. That is what makes honest review possible.
- Flow never reaches the "proven" channel.

## Where the education itself is weak (GEX seat)
Bullflow's colours *assume* dealers are long calls and short puts. On single names, retail buys calls, so a "+" call node
can really be dealer short gamma, which accelerates price instead of pinning it. Trust size over colour more on the 49
single names than on SPY/QQQ. Also, vanna is treated like gamma ("long vanna dampens vol"), but vanna flow is directional
with IV.

## Suggested order
A1-A8 first: about half a day, all small, and they fix wrong behaviour without changing the strategy.
Then B1 + B2 together: they are the core of "chart → GEX veto → flow evidence" and need a fresh forward look afterwards,
because every threshold resets. Then the rest of B, then C.

---

# Round 2: the same desk, with the data (34 trading days, 2026-05-14 .. 07-02 + 12-01)

Package A was applied and went live at 14:55 ET on 12-01 (commit below). No reviewer found a Package A item that the
data says is wrong. Seat details are in the `## Round 2` sections of each seat file.

## Package A, checked against the data
| Item | Verdict | Evidence (n, days) |
|---|---|---|
| A1 stale fires | **Confirmed, worse than thought** | All 17 non-displacement fallback fires (11 days) used a candidate from an earlier session; today's AAPL/GOOGL candidates were ~152 days old. The fallback was also a hidden route for 200 of 653 displacement fires. |
| A2 same map | **Confirmed** | The fire-time regime stamp is the raw all-expiry sign (38/38). The raw map pushed pin_magnet into weekly/swing horizons, the worst bucket (day-mean −1.24%, n=83, 27 days). Regime offsets were all built on the raw map. |
| A3 flow not a trigger | **Confirmed** | Flow-triggered paper trades averaged negative (n=19). Keep logging big_print: bearish big_print was the best group (8 of 12 days positive). It is still logged, now at confidence 70. |
| A4 0DTE expiry | **Confirmed for overnight carry** (4 trades, mean −53%). Entries after 15:00 were not worse, and the runner change is unsupported but harmless. |
| A5 time gate | **Charm removal confirmed. Open and lunch blocks weakened.** 16 of 17 gamma_squeeze fires existed only because of the charm multiplier, and 1 of 17 won. Open fires were no worse on first touch (+1.5 pts) but worse on end-of-window return on 18 of 30 days. 10:15-12:00 is the best window on every measure. |
| A6 one message | **Confirmed** | 1.70 alerts per idea. Also 333 opposite-direction flips on one ticker within 30 min (26 days); A6 does not block those yet. |
| A7 PROVEN label | **Confirmed, stronger** | edge_gate's logic grades pin_magnet bearish PROVEN with 0 playable wins in 16, and grades the best group (bearish big_print) SUPPRESSED. |
| A8 wall cap | Not separately testable. |

## New findings the data added
1. **Paper P&L is not trustworthy yet (risk seat, biggest).** About a third of paper trades booked a fake peak on their first
   check: 157 of 505 shadows on 14 of 16 days, and 31 of 56 real trades. Each sold half or all within 60 s against a
   "peak" of +25% or more (median +94%), and 112 closed at exactly entry. The peak comes from Bullflow `peakReturn` while
   entries use the Yahoo mid. Fix: trigger T1 and trails on the live quote, not the Bullflow peak.
2. **Confidence does not rank anything.** Within a day: +0.03 vs session outcome (30 days), −0.12 vs the +20% win (14
   days). The 100 band is the worst, and 13.8% of alerts sit at 100. This supports B4 (checklist).
3. **level_rejection's target sits behind the entry.** All 23 fires were graded hit_target, with 0 of 20 contract wins.
4. **Candidate key churn.** wall_rejection made 3,275 candidates and flip_proximity 253, with 0 ever confirming, because
   the float target changes every cycle.
5. **Flow direction is weak.** Calls vs puts: 52% hit (n=2,864, 33 days). SPY/QQQ flow points the wrong way (40% at 60 min,
   n=394). Prints over 7 DTE carry nothing (47%). 95% of the tape is your own `Shan`/`Indexes` screeners.
6. **Where the paper money went.** 0DTE −22% (n=211, 15 days) vs 1-7 DTE −3% (n=116, 11 days). Contracts at $3 or more
   lost $27.4k of the $29.5k total. Contracts under $1 mostly produced the fake exits.
7. Pins mostly don't pin: target touched 57% vs 50% for the mirror level on the other side (n=213, 34 days).
   92 of 424 pin_magnet fires were outside market hours.

## Suggested next package (A2: small, data-backed)
1. T1 and trails on the live quote, not Bullflow `peakReturn`. Re-grade paper history after the fix.
2. Fix level_rejection's target side.
3. Key candidates on (ticker, setup, direction, session) instead of a float target.
4. Block opposite-direction flips on one ticker within 30 min.
5. Keep index flow and prints over 7 DTE out of the flow read.
6. Decide on the open/lunch blocks: keep them as an education test, or drop the lunch block and keep only 09:30-10:15.
Then Package B, starting with the checklist (B4) and one plan per signal (B2).
