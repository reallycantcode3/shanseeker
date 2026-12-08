# ALT_DTE_1207: disp_retrace_1h on a 5-7 DTE, 0.60-delta contract (frozen 2026-12-07 23:45 ET)

Shan: "Would it help if these cons are not 0dte and maybe 4-7dte? whatever the best delta is?" -> "Yes, add it".
Log only. PREREG_LEADS_1202 (lead C contract, exits, grading) is untouched until its 12-16 verdict.

Evidence before the start (shadow 12-02..12-07, disp_retrace_1h): 0DTE -7.3 % (n 31), 1-2DTE +0.3 % (n 29),
same stock R/signal (+0.40 / +0.44). Not a test: picked after looking.

## What is logged (lib/alt_contract.py, table alt_contract_log, collector commit 6a259ae, live 12-08)
- Every disp_retrace_1h fire, traded by lead C or not.
- Contract: listed expiry closest to 6 calendar days (order 6,5,7,4,8,9,10), strike with |delta| nearest 0.60 in 0.50-0.75.
- Entry = Robinhood ASK when logged (same collector cycle as the fire). Exit = Robinhood BID in the cycle the plan
  resolves (T1 / stop / close). Mark + peak bid every 45 s while open. 1 contract.

## Grade (one look, after the 12-16 bell, same signals as lead C sessions 12-08..12-16)
1. Option return % (sum P&L / sum cost) of ALT vs lead C's CURRENT contract on the signals both priced.
2. ALT option total > 0, and > 0 after removing its best 3 signals.
3. ALT beats lead C on at least 5 of the sessions with >= 3 paired signals.
All three -> proposal: disp_retrace_1h trades 5-7 DTE / 0.60 delta (needs a cost cap decision: tickets are ~$300-1,000).
Fewer than 30 resolved ALT rows -> INCONCLUSIVE, keep logging.

Known limits: one-cycle lag on entry/exit (~1 min), RH quotes not fills, wide spreads on thin names count against ALT.

**2026-12-08 00:15: superseded by DISP_LAB_1208.md** (this contract = leg alt_6d_60 in table disp_lab_leg; lib/alt_contract.py removed before it logged any row).
