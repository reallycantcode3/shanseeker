# DISP_LAB_1208: forward log for the disp_retrace_1h expert-team recommendations (frozen 2026-12-08 ~00:15 ET)

Shan: "Have an expert trading team look at it and find the best ways to make these profitable - after that,
create the best ways to log it with their recommendations." Team reports: `Strategy Review/DISP_RETRACE_1207/`
(A options lab, B exits, C filters, D execution; SUMMARY.md). Replaces ALT_DTE_1207 (its contract = leg alt_6d_60).

LOG ONLY. No paper position, signal, exit or PREREG_LEADS_1202 rule changes. Code: `lib/disp_lab.py` (own thread,
read-only Robinhood GETs), hooked in the displacement fire path; tables `disp_lab_fire`, `disp_lab_leg`.

## What is logged per disp_retrace_1h fire (all, shown and quiet)
- Geometry: entry, plan_stop / plan_t1 / plan_rr, risk R, zone top/bottom, 50 %, event stop, event T1 (2R from 50 %),
  displacement far end.
- Filters (C): fire_nth + prev_fire_state (ticker, direction, ET day), spy_aligned / spy_vwap_side, trend + with_trend
  (+1 / -1 / 0), visibility. Time from fired_at.
- Execution (D): lead-C quote_source (rh / yf), every leg's bid/ask/spread_pct/oi/volume/iv/theta at fire, and
  bid+ask again at +30 s / +60 s / +120 s.
- Legs (A, ALT, D): lead_c (the shadow's contract), itm_0d_85 (nearest listed expiry, delta 0.78-0.92), atm_0d_50
  (nearest, 0.44-0.56), itm_4d_70 (3-5 DTE, 0.63-0.77), alt_6d_60 (closest to 6 DTE, 0.50-0.75), short_6d_35 (same
  expiry as alt, 0.28-0.42, vertical check only).
- Moments (B, A): bid+ask of every leg + spot at the FIRST touch (20-s Robinhood stock quote) of plan_t1, +1R, +2R,
  event T1, displacement far end, plan_stop, event stop; when the snapshot grader resolves (grader_t1/stop/close);
  +60 / +120 min; 15:50; 15:55. Peak bid every 2 min. Stock path to 16:00: r_max, r_min, t_r_max, post-T1 max/min,
  r at 60 / 120 min / 15:55.

## Candidates and pass rules (one look each; costs = buy ask, sell bid; RH-quoted legs only)
| # | Candidate (seat) | Look when | PASS if |
|---|---|---|---|
| 1 | Skip 1st fire, trade fire_nth >= 2 (C1) | 40 repeat fires with a lead_c leg | keep - skip >= +0.15 R/sig AND >= 5 pts option %/trade on lead_c AND on alt_6d_60 |
| 2 | Spread gate <= 10 % (C2) / SMR <= 0.20 (D5) | 60 RH legs | gated-in option %/trade > gated-out by >= 5 pts on 2 of 3 leg types, and > 0 |
| 3 | Contract: itm_4d_70 or alt_6d_60 vs lead_c (A1, ALT) | 40 fires | mean return >= 0 AND >= 5 pts over lead_c, exit = sell at plan_t1/plan_stop touch, else 15:55; ex best 3 > 0 |
| 4 | Exit: max(T1, 1R) target (B1) | 40 fires | stock R/sig and lead_c option % both above sell-at-plan_t1; ex best 3 > 0 |
| 5 | Runner to max(T1, 2R) / disp far end on alt_6d_60 (B2, A3) | 40 fires | half at max(T1,1R) + half at 2R/far end/15:50 beats all-at-max(T1,1R) on alt_6d_60, ex best 3 > 0 |
| 6 | Fast-quote stop vs snapshot stop (B5) | 30 stops | fast fill (plan_stop touch spot) better than grader stop by >= 0.15R on average |
| 7 | Entry limit mid+25 % (D2) | 60 RH legs | ask at +30/+60 s <= limit on >= 50 % AND filled set not worse than all-at-ask |
| 8 | Counter-SPY (C3), with-trend (C4), no entries after 14:00 (C5), pre-10:15 fires (A4) | 40 fires per side | stock R and lead_c option both better by >= 0.15R / 5 pts |
| 9 | Debit vertical alt_6d_60 - short_6d_35 (D4) | 40 fires | report only (team expects it to lose to the single leg) |
Sizing by loss-at-stop (D3) is computed at the look from iv/delta/spot (no extra logging).
A pass is a proposal to Shan, never an automatic change. Fewer fires than the look size -> keep logging.

## Not logged here (needs Shan)
- D1: drop the Yahoo fallback (no RH two-sided quote = no trade). 14/49 traded disp_retrace_1h used Yahoo and lost
  -$222 (the whole -$216). Changes the live paper/shadow path and lead C mid-prereg -> Shan decides.

Known limits: one 20-s quote is not a fill; RH quotes after a 429 back-off are missed (moment stamped late or not at
all); a collector restart loses no fires already in the table (resume on start) but a fire inside the restart gap is
missed; legs on thin names can be wide (spread_pct recorded).

## Amendment 2026-12-08 23:45 ET: disp_retrace_15m added (Shan "Do 1 now")
After the Grok/Gemini review (Strategy Review/SHANSEEKER_PROFIT_1208/REPORT.md). Commit 0cdc73c, collector restarted 23:44.
- Every disp_retrace_15m fire is logged the same way (geometry, filters, moments, stock path), column `setup_type`.
- Legs for 15m: itm_0d_85, itm_4d_70, plus lead_c (fewer legs: 15m fires ~4x as often; Robinhood load).
- fire_nth / prev_fire_state count the same setup only (15m and 1h separately).
- Pass rules above apply per setup, graded separately; candidates 3/5/9 (alt_6d_60, runner, vertical) are 1h only.
