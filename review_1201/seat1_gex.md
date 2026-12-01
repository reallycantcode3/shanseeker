# Seat 1: GEX / dealer-positioning review (Heatseeker lens)

## 1. How it actually thinks

- **The alerts fire on a different map from the one the UI shows.** The collector analyzes the raw Bullflow book, with every expiry: `shanseeker.py:1335` `client.netgex` goes straight into `process_ticker`, and `:686` runs `analyze(snap)` with no `filter_to_weekly`. The web UI does filter (`web/app.py:174,196`). So the regime sign, walls and flip that gate every alert (and the Discord posts) include monthlies and LEAPs, while the trader is shown the front-week map. `per_exp_deltas` compares a filtered "then" with a raw "now" (`shanseeker.py:703-707`). Also, the filter is **0-3 calendar days, not 7** (`weekly_filter.py:23`). It falls back to 7 only when the 0-3 window is empty. The number of expiries it blends changes by weekday: four on Monday, two on Thursday and Friday.
- **Regime is the sign of the summed book, and the code calls that sign a direction.** `analyzer.py:187` sets `regime`, `:241` sets `dealer_bias = bullish/bearish`, and `:804-811` reads negative gamma as bearish (the "bullish" branch can never run). This breaks "Purple is not bearish." It is defused in scoring (`confidence_calibration.py:169-173`, all offsets are 0) but still shows as a "bias" in the UI.
- **The absolute-value rule holds only in the labels.** `derive_key_levels` picks the king by |net| (`analyzer.py:701`), but no detector uses the king. `pin_magnet` uses `max_pos_wall`, the largest *positive* strike (`setups.py:687-689`). `day_plan` and `gex_flow` use the largest positive and largest negative strikes. `walls_above[0]` is the *largest* wall, not the nearest (`analyzer.py:176`). So `nearest_wall` and the "closest two walls" in `key_levels.py:92` skip gatekeepers that sit between price and the floor or ceiling. Air pockets are never measured.
- **GEX is the trigger, not a confirm or veto, in 4 of 7 detectors.** `pin_magnet` fires on "positive regime and largest + wall within 3%" (`setups.py:687-697`). `wall_rejection` fires on "within 0.5% of the wall" (`:795-805`). `flip_proximity` fires on "within 1.5% of the flip" (`:969-981`). `gamma_squeeze` fires on "a node growing plus 2 flow alerts" (`:881-887`). None of them needs chart structure; the confirm gate is the only price check. `level_rejection`, `failed_break` and `neg_gex_reversal` are the education's order: the chart triggers and GEX adds weight.
- **Sign handling with Bullflow's convention (calls +, puts −):**
  - `side = call_dominant if call_gex >= put_gex` (`analyzer.py:164,211`) is always true when puts are negative, so every wall is labelled "call dominant."
  - `loaded_strikes.py:123-125` uses the *signed* delta, so a negative node that grows is called "shrinking."
  - `compare()` gets this right by using magnitude (`analyzer.py:405-413`).
- **The flip is a cumulative-sum artifact.** It is the first zero crossing of strike-ordered net GEX (`analyzer.py:134-154`), so it moves with whatever expiries and far-OTM strikes are included. `flip_proximity` trades toward it as a target (`setups.py:1049`).
- **There is no SPY/QQQ agreement check.** Nothing compares the indices (the only grep hit is a docstring). SPX is excluded on purpose (`day_plan.py:33`).
- **The vanna posture is a category error.** "Long vanna dampens vol" (`vanna_confluence.py:42-44,145-158`) treats vanna like gamma. Vanna's hedging flow is *directional*, set by which way IV moves. The 3-D narratives contradict it: `dealer_regime.py:238` calls `IV_UP/pos/long_vanna` "bearish distribution". The IV regime is a daily VIX 5-day MA pulled from yfinance (`dealer_regime.py:69`).

**Where the education itself is weak:** Bullflow's colours *assume* dealers are long calls and short puts. On the 49 single names, retail buys calls, so a "+" call node can really be dealer short gamma, which accelerates price instead of pinning it. Trust magnitude over colour more on single names than on SPY and QQQ.

## 2. Refinements (ranked)

1. **Fire alerts on the map the trader reads.** Apply the DTE filter inside `process_ticker` (`shanseeker.py:686`). Replace the "0-3 calendar days" window with *front expiry* for 0DTE detectors and *front 2-3 trading expiries* for weekly ones; the dead `analyze_per_expiry` / `primary_bucket_for_horizon` (`analyzer.py:310-350`) already do this.
   - Reason: "0DTE reads use the current expiry." A Friday weekly node should not be Monday's king.
   - Effort: S.
   - Risk: every score and regime moves, and front-expiry regimes flip more often.
2. **Demote GEX to confirm/veto.** Delete `flip_proximity` and `gamma_squeeze` (`setups.py:93-94`). Make `pin_magnet` a *target provider*, not an emitter. Make `wall_rejection` require a rejection candle at the node, which is already done by `level_rejection` since it includes walls.
   - Reason: "Heatseeker confirms or vetoes; it is not a signal generator." This also settles the magnet-versus-deflection conflict: today both detectors can fire opposite ways on the same wall.
   - Effort: M.
   - Risk: far fewer signals.
3. **Use the absolute-value rule and book-relative sizes.** Pick the king, floor and ceiling by |net| within ±N% of spot. Use thresholds that are a fraction of the ticker's own biggest node, as `gex_flow.py:124-128` and `gex_map_scan.py:37-40` already do, instead of fixed amounts: `1e5` (`analyzer.py:162`), `5e7` (`setups.py:56`) and the `regime_strength` cut-offs `1e7/1e8/1e9` (`analyzer.py:122-131`).
   - Reason: magnitude outranks colour. Today SPY always scores "extreme" and single names always score "weak."
   - Effort: S-M.
   - Risk: thresholds need re-reading.
4. **Settle the negative-gamma contradiction.** `neg_gex_reversal` fades moves in −gamma (`setups.py:287-461`), while `day_plan.py:66-77` and `gex_map_scan.py:233-238` say never fade there. Either remove it, or allow it only as a beach-ball setup: the node is overshot by the Barney padding, then reclaimed.
   - Reason: "Do not fade acceleration."
   - Effort: S.
   - Risk: loses a reversal source.
5. **Measure node change per expiry, sign-safe.** Fix the signed growth in `loaded_strikes.py:123-125`. Base the multi-day "accumulating +15" (`setups.py:729-735`) on `compare_per_expiration` with the *same* expiry, not on window snapshots that also pick up expiry roll-off.
   - Reason: "Real nodes grow; target fresh positioning." Expiry roll-off is not growth.
   - Effort: S.
   - Risk: low.
6. **Put a map stop and R:R on every Setup.** Add an invalidation level one node beyond the deflection node, plus Barney padding. Target the next node of size and skip gatekeepers. Today `wall_rejection` uses a fixed spot ±0.5% (`setups.py:845-846`). Veto below 3:1.
   - Reason: "Stops one node beyond; ≥3:1; trade extremes, not midpoints."
   - Effort: M.
   - Risk: more vetoes, and it adds code.

Small fix: the charm boost set lists `negative_gex_reversal`, but the detector emits `neg_gex_reversal` (`setups.py:137` vs `:384`).

## 3. Keep exactly as is

Keep **`compare_per_expiration` + `_zero_dte_dynamics_at`** (`analyzer.py:591-642`, `setups.py:640-646`). It measures change at a single node in *today's* expiry, and the signs come out right for both + and − nodes. That is "node change over node size" on the expiry a 0DTE trader actually trades. It is also the one piece of the collector path that comes out right despite the missing filter.

## Round 2 — with data

**Nothing in the data contradicts a Package A item. A2 (alerts use the same map the screen shows) is supported.**

Sources and method:
- `alerts_log`, read-only.
- Outcomes are session-capped and direction-adjusted spot moves: `fin_session_pct` (where price closed vs entry, in the trade's favour), `mfe_session_pct` and `first_touch_session`. "Favourable-first" / "adverse-first" means which ±0.5% level price touched first.
- "Ideas" means one row per ticker, setup, direction and day, using the first fire. Fires outside 09:30-16:00 are excluded where I say "RTH".
- Map checks use 70 snapshots (70 ticker-days, 30 days, 22 tickers), each read through `idx_snapshots_ticker_time` with `LIMIT 1`. I did not scan the `snapshots` table.

### 1. Round-1 refinements against the data
1. **Front-expiry map in the collector: confirmed.**
   - The regime stamp `gex_sign_at_fire` is the raw all-expiry sign: it matched the raw sign 38/38 and the 0-3 DTE sign only 28/38.
   - At fire, the raw book has a median of 24 expiries; the 0-3 DTE view has 2, holding a median 23% of the book's absolute GEX. On those maps, the regime sign differs between raw and 0-3 DTE in 14% of cases and between raw and the front expiry in 23%. The largest + wall within ±3% of spot differs between raw and 0-3 DTE in 36%.
   - pin_magnet targets matched the *filtered* largest + wall only during 05-14..05-22, and the *raw* one from 05-27 on.
   - In the raw era, the share of pin ideas tagged weekly or swing rose from 6/70 (7 days) to 63/144 (27 days).
   - Weekly is the worst bucket for GEX-triggered ideas: day-mean close −1.24% (n=83, 27 days), against −0.08% for 0DTE (n=203, 27 days).
2. **Demote GEX to confirm/veto: weakened as a data claim, still holds on logic.**
   - Neither group beats the other. RTH 0DTE GEX-triggered ideas: n=203, 27 days, day-mean close −0.08%. Chart-first ideas (level_rejection, failed_break after 06-09): n=208, 16 days, day-mean −0.21%. Both are near a coin flip on first touch (about 33-35% each way).
   - **Pins mostly did not pin.**
     - The target was touched in 57% of pin ideas. The level the same distance on the *other* side was touched in 50% (n=213, 34 days). The day-level difference is +0.07; it was positive on 18 days and negative on 11.
     - Only 39% of pin ideas closed nearer the target than entry.
     - Targets ≥0.8% away were touched *less* often than their mirror level: 41% vs 59% (n=27, 19 days).
   - flip_proximity: all 36 ideas were bearish (11 days). Day-mean −0.09%; favourable-first 25%, adverse-first 39%. Deleting it is still right.
   - gamma_squeeze: 12 ideas over 3 days, so untestable.
3. **Absolute-value king and book-relative sizes: confirmed for the labels; the outcome effect is untestable.**
   - Pin reasons label SPY "extreme" in 46/47 and QQQ in 41/50.
   - Ideas with the "extreme" label did no better at touching the target before its mirror: +0.04 vs +0.11 for the rest (n=66 over 18 days vs 97 over 24 days).
   - The ±3% king is a negative node in 34% of the sampled maps, so `max_pos_wall` misses the biggest node about a third of the time.
4. **Settle neg_gex_reversal: untestable.**
   - neg_gex_reversal itself: n=9 ideas over 8 days, day-mean +0.16%.
   - In negative gamma, bullish ideas did +0.04% (n=73, 13 days) and bearish −0.09% (n=78, 14 days).
   - Nothing supports "only go-with in −gamma". Fix the contradiction between neg_gex_reversal and day_plan on logic, not because the data demands it.
5. **Node change, sign-safe: confirmed.**
   - The growth bonuses are nearly always on, so they don't separate anything: "multi-day accumulating" appears in 303/424 pin fires and "growing intraday" in 371/424. Neither changed touch rates.
   - Only **0DTE growth at the wall** separates outcomes: 59% of those ideas closed nearer the target, against 32% without it (n=29 over 8 days vs 130 over 20 days). It is thin, but it supports the item I asked to keep.
6. **Map stop and R:R: untestable.** No stop is stored. First touch is a symmetric ±0.5% race, and every GEX detector lands near 1:1 on it.

### 2. New findings
- **The regime findings are all on the wrong map.** `gex_sign_at_fire`, and the dealer_regime trap table built on it, come from the raw book. In positive gamma, bearish ideas did +0.15% (n=133, 15 days) and bullish −0.14% (n=176, 17 days). That is the right shape, but it is not trustworthy until fires are re-stamped on the front-expiry map.
- **pin_magnet fires outside market hours:** 92 of 424 fires came outside 09:30-16:00 (38 before the open, 54 after the close), plus 95 in 09:30-10:15. A detector with no price trigger fires whenever a snapshot arrives. This supports A5.
- **pin_magnet looked better after 06-10.** The target was touched in 58% of ideas vs 33% for the mirror level, and 61% closed nearer the target (n=64, 16 days). Before 06-10 there was no edge (n=150, 18 days). The cause is confounded: the 06-10 calibration traps changed which pins fire, and it is a different stretch of market. This is not an edge.

**What the data cannot tell:**
- It covers one 34-day stretch (May-July) and uses spot moves, not option P&L.
- The chart-first and GEX groups cover different days (16 vs 27).
- Regime stamps exist for only 17 days.
- SPY/QQQ agreement and R:R were never recorded.

### 3. Top 3 refinements now
1. Use the front-expiry map in the collector (A2), then re-stamp the regime before trusting any regime offset.
2. Delete flip_proximity. Make pin_magnet a target only, within about 0.8% of spot, and drop its weekly and swing horizons.
3. Choose the king by absolute size against the ticker's own book. Drop the always-on growth and strength bonuses, and keep only same-expiry 0DTE growth at the node.
