# Seat 4: risk manager / options execution

## 1. How it actually thinks (contracts and management)

- **Strike choice has no delta and no liquidity check.** Reversal setups pick the ATM strike (`trade_picker.py:129-146`). `flip_proximity` picks the strike at the gamma flip (`:134-139`) and `pin_magnet` picks the midpoint toward the magnet (`:148-154`). Strikes are rounded to a hard-coded increment table that covers 14 names; every other name defaults to $1 (`:28-51`). The guide's delta bands ("30-45Δ", "25-35Δ OTM", `contract_guide.py:401,416`) are labels only. Nothing computes delta, sets a minimum premium or limits the bid/ask spread. A $0.02 far-OTM contract can pass every gate.
- **The option plan is a constant 0.5 delta applied to underlying distances.** T1 is capped at ±0.45% of spot and converted to premium with delta 0.5. T2 is twice that, and the stop is the nearest wall converted the same way (`shanseeker.py:240-281`). The same underlying move becomes a very different premium percentage depending on the contract's price. On an ATM 0DTE index option T1 lands far above the intended +20-25%. On a weekly it lands near it. On a cheap contract the `max(0.01, …)` floors make the stop one tick away. The stated "half at +20-25%" rule is not what the code encodes.
- **Each signal has four different stops.**
  - The picker uses the nearest wall in the direction of the stop: the deflection node itself, not one node beyond it (`trade_picker.py:83-117`).
  - The guide says -50% or -40% of premium (`contract_guide.py:407,422`).
  - The Trade Now ticket uses ±0.5% from the entry spot (`trade_ticket.py:172,200`).
  - Paper trading uses the wall converted at 0.5 delta, or -45% when that is missing (`shanseeker.py:280-281`, `paper_trader.py:134`).

  R:R is computed in the picker (`trade_picker.py:233-236`) but never gates anything. The UI colours ≥2 as good (`ticker.html:210`), not ≥3. The Discord fire embed carries spot, target strike and thesis only: no contract, premium, stop or T1 (`notifier.py:137-152`).
- **Management ignores the stated intent in three places.**
  - The runner is time-stopped at 60 minutes, even though a comment says runner mode has no time stop (`paper_trader.py:155-156` vs `:1583-1584`). The `_time_stop_for` docstring says 30 minutes; the code uses 60 (`:168` vs `:130`).
  - "Early profit" closes the whole position at the current price, without checking that the current price is above entry (`:1548-1555`).
  - Fires are allowed until 16:00 (`shanseeker.py:624-631,767`). The management thread stops at 16:00 (`:1441`) and there is no flatten step. A 0DTE opened late can therefore be held into expiry, and a leftover position is force-closed the next day at a made-up `eff_stop` (`paper_trader.py:1355-1367`).
- **The quote rules are mostly honest but uneven.** Entries and exits require an exact-expiry Yahoo quote (`shanseeker.py:228`, `paper_trader.py:1348`). Stops fill at the current price, not the stop level (`:1414`). But:
  - "yf" also covers a stale `lastPrice` when the book is empty (`option_symbol.py:226-233`).
  - The T1 partial triggers on the Bullflow print peak (`paper_trader.py:1322-1336,1522`), while stops use the Yahoo mid.
  - `win_criteria` trusts `yf_alt` (`win_criteria.py:242`), the different-expiry quote that the entry rule rejects.
  - The flow path opens trades at the whale's own average fill, with `conflicted=False` hard-coded and fractional contracts (`flow.py:51-56`, `trade_picker.py:321-338`, `paper_trader.py:559`). That makes flow the trigger, which the education says it should never be.

## 2. Refinements (ranked)

1. **One plan, built once and sent with every signal.**
   - **Change:**
     - Thesis stop on the underlying: one node beyond the deflection node, plus overshoot padding on -gamma nodes.
     - T1 at the next opposing node.
     - Mark the signal "watch", not "trade", unless node-to-node R:R is ≥3:1.
     - Manage the option on premium: half off at +25%, then a breakeven stop, then a trailing stop on the runner. Add a catastrophic stop at -50% of premium.
     - Replace `shanseeker.py:239-281`, `trade_picker.py:83-117,233-236`, `contract_guide.py:407,422` and `trade_ticket.py:172,200`. Add the contract, premium, stop, T1 and R:R to `notifier.py:137-152`.
   - **Why:** the education says stops break one node beyond and targets go node to node at ≥3:1, and the win is defined on the option.
   - **Effort:** M.
   - **Risk:** fewer signals. A far thesis stop can cost more than 50% of premium, which the catastrophic stop caps.
2. **0DTE expiry discipline.**
   - **Change:** no new 0DTE entries after about 15:00. Flatten all 0DTE at 15:45 in `_position_mgmt_loop` (`shanseeker.py:1436-1445`). Exit the runner on its trailing stop or at the flatten time, not on a 60-minute clock (`paper_trader.py:1583`). Make the weekly guide ("hold 1-3 sessions", `contract_guide.py:417`) and the 60-minute weekly time stop agree.
   - **Why:** the stated rule is never to hold 0DTE into expiry, and theta and gamma risk peak in the last hour.
   - **Effort:** S.
   - **Risk:** low.
3. **Contract tradability gate.**
   - **Change:**
     - Pick the strike from the listed chain, inside the guide's delta band, using the chain's implied volatility.
     - Reject contracts below a minimum premium or with a spread above a set percentage of mid.
     - Remove the increment table (`trade_picker.py:28-51,120-169`).
     - Fix the weekly expiry: on Thursday, `today+2` lands on the next Friday, 8 DTE (`shanseeker.py:201-202,895-896`).
   - **Why:** a $0.02 contract is all spread and tick size. Its stop, T1 and "+20% win" are meaningless.
   - **Effort:** M.
   - **Risk:** fewer fires stamped on illiquid names.
4. **Quote honesty.**
   - **Change:**
     - Tag a stale-`lastPrice` fallback as untrusted (`option_symbol.py:228-229`).
     - Record bid and ask at entry, and mark exits at the bid.
     - Trigger the T1 partial on the live bid, not the print peak (`paper_trader.py:1522`).
     - Remove `yf_alt` from `TRUSTED_SOURCES` (`win_criteria.py:242`).
   - **Why:** on cheap 0DTE contracts the spread is a large share of premium. Optimistic fills overstate every exit.
   - **Effort:** S-M.
   - **Risk:** fewer signals can be graded, and graded results get worse. That is the honest direction.
5. **Remove the flow-alert paper path.**
   - **Change:** remove `flow.py:51-56` → `paper_trader.consider_alert` (`:1645-1676`). Keep the journal.
   - **Why:** flow is evidence, never the trigger. This path also enters at a stale third-party fill, skips the conflict check and sizes fractional lots.
   - **Effort:** S.
   - **Risk:** one measurement track is lost.
6. **Delete "early profit".**
   - **Change:** delete `paper_trader.py:1547-1580`.
   - **Why:** once T1 is +25% of premium (refinement 1) this rule is redundant. Today it can book a loss under a "profit" label.
   - **Effort:** S.
   - **Risk:** none material.

## 3. Keep exactly as it is

**The stale-quote rule** (`paper_trader.py:1338-1375`): it never substitutes the peak for the current price. It skips exit decisions when there is no same-expiry quote and force-closes after 5 minutes. It fills stops at the current price, not the stop level (`:1410-1414`). This is the one place where the system refuses to make up a price. Without it, every outage silently turns stops off.

## Round 2 — with data

**The data does not contradict any Package A item. A3 (flow path) cannot be tested, and A4's runner clause cannot be confirmed (details below).**

**Sample.** `paper_positions` closed between 06-09 and 07-02 (plus 12-01): 505 shadows (16 days), 56 real setup trades (15 days) and 19 flow trades (13 days). Returns are percent of cost basis, one contract per shadow. All of this is one June regime.

**A new finding comes before everything else: phantom peaks.** 157 of 505 shadows (31%, on 14 of 16 days) were sold in part or in full within 60 seconds of opening, with a recorded peak of at least +25%. The same happened to 31 of 56 real trades and 6 of 19 flow trades.
- The median "peak" in these cases is +94%, and the p90 is +422%.
- 112 of them closed at exactly the entry price, about 25 seconds after opening, as a "trailing stop".
- 25 of them booked a T1 partial off a peak that never traded after entry.

The peak comes from Bullflow `peakReturn` (`paper_trader.py:1322-1336`), while the entry comes from the Yahoo mid. Peaks this large point to a time-window mismatch rather than the bid/ask spread. One candidate is the float-seconds `trade_timestamp` (`bullflow.py:216-229`); this is a hypothesis I have not verified. It hits cheap contracts hardest: 16 of 20 under $0.20 and 78 of 115 between $0.20 and $1. **Until this is fixed, the paper ledger does not measure management for about a third of trades.** All numbers marked "clean" below exclude these trades.

### Round-1 refinements, checked

1. **One plan with a 3:1 gate: confirmed. The "half at +25%" part is weakened.**
   - Planned targets and stops are far from the intent. For 0DTE contracts under $1, the planned T1 has a median of +101-244% on premium and the planned stop a median of -95 to -98% (n=124, 13 days). The real stop is fast-collapse.
   - Taking half at +25% helps only a little: the clean mean moves from -14.7% to -13.1%, better on 11 of 16 days, and the peaks behind it are themselves suspect.
   - The losing side dominates. Hard stops average -37% (n=108, 9 days) and -18% (n=65, 7 days). Clean trailing exits average +8.5% (n=64, 8 days) and +21.5% (n=30, 5 days).
   - So the realized reward-to-risk is far below 3:1. The entry gate is the lever, not the profit-taking rule.
2. **0DTE discipline: the carry problem is confirmed; the time of day and the runner clause are not.**
   - 0DTE was carried overnight 4 times (5 rows, 4 days), averaging -53%.
   - 0DTE opened at or after 15:00 did no worse than earlier entries: -20% (n=14, 8 days) vs -22% (n=197, 14 days).
   - Runners stopped by the 60-minute clock were all winners (+36%, n=11, 7 days). The alert's later peak beat the exit in only 2 of 17 matched cases (5 days). There is no evidence that the clock cuts runners.
3. **Tradability gate: confirmed, but for a different reason.** Contracts under $1 are mostly phantom trades, not real losers. The money drain is contracts at $3 or more: -23.9% clean (n=173, 15 days, negative on 14 of 15 days), which is -$27.4k of -$29.5k. A minimum premium alone would not fix that. The spread was never recorded, so its cost cannot be tested.
4. **Quote honesty: confirmed strongly** (the phantom peaks above). A smaller point: `yf_alt` is counted as trusted for 38 alerts over 3 days.
5. **Remove the flow paper path: untestable.** There are 19 trades over 13 days (mean -12.5%, median -2.4%). The fractional lot sizes (0.08-0.65 contracts) are confirmed. The case rests on the trading logic, not on the data.
6. **Delete "early profit": confirmed.** 2 of 10 exits booked at or below entry (one at -37%) over 2 days.
7. **The stale-quote rule stays, with one caveat.** It force-closed 7 trades (2 days, around a collector outage) at the planned stop. That booked -72% to -100% because the stop was the $0.01 floor. The rule is honest; the stop it was given was not a real stop.

### New in my area
- **Phantom peaks**, described above.
- **0DTE vs weeklies in option P&L.** Clean 0DTE: -22.1% (n=211, 15 days, day-mean -29.8%). Clean 1-7 DTE: -3.1% (n=116, 11 days). The 1-7 DTE sample covers fewer days, so read this as a direction, not a measurement.
- **Sizing.** With fixed 1-lot sizing, the dollar result is just the result of the expensive contracts. Sizing should be based on dollars at the stop.

### What the data cannot tell us
- The spread or fill cost: no bid or ask was stored.
- Whether a +25% half-exit could actually be filled: the peaks are contaminated.
- Anything outside June.

### Top 3 now
1. **Fix the peak source before reading any paper result.** Ratchet the peak only from the live quote taken after entry, and trigger T1 and the trailing stop on the bid. Then re-measure.
2. **One plan per signal.** A real stop one node beyond the deflection node, a -50% disaster stop, a 3:1 gate at the fire price, and size by dollars at risk.
3. **0DTE: never carry to the next day, and treat 0DTE as the weaker horizon.** Record bid and ask at entry, and pick contracts from the listed chain.
