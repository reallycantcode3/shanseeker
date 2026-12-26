# PREREG: ShanSeeker scalp leads (frozen 2026-12-02 ~13:40 ET, before session 1 of the window)

Shan: "Anything actionable in our log so far?" -> three leads from ONE session (12-02); "Yes, write prereg".

## Where the leads came from (discovery session, EXCLUDED from the test)
12-02: 239 plan signals, 143 shadow option trades (1 contract each) to ~13:00 ET.
- A. Signals fired 09:30-10:15 lost on the stock (-3.7R) and on the options (-$1,032 of -$1,687).
     The same idea appeared independently in the friend's Mimir fork review ("no entries before 10:00").
- B. Replay: premium stop kept + sell when the STOCK hits plan T1. First replay said -$1,052 vs -$1,687, but it
     ignored premium stops that fired BEFORE the stock's T1. Corrected (grade_leads.py rule, 13:45 ET):
     -$1,837 vs -$2,057 current, +$220 = +0.8 % of cost. Below B1's +2 % bar on the discovery day itself.
- C. disp_retrace_1h: +10.8R on 24 signals, but 7.4R came from 3 signals and its options made +$79.

## Window
10 sessions: 12-03, 12-04, 12-07, 12-08, 12-09, 12-10, 12-11, 12-14, 12-15, 12-16.
A session is skipped (and the window extends by one session) if the collector logged no signals for
more than 60 minutes between 09:45 and 15:30 ET. One look: the verdict is read after the 10th session.
The daily grader records numbers only. No rule, exit or setup is changed because of these numbers
before the verdict.

## Population and measures (all from data/snapshots.db, read-only)
- Signal = an alerts_log row with a plan (plan_rr not null), setup_type != big_print, fired 09:30-15:59 ET.
- Stock exit R per signal: T1 first = +plan_rr; stop first = -1; still open at grading = plan_r_close (0 if missing).
- Option trade = the signal's shadow position (paper_positions, trigger_source 'setup_shadow', 1 contract).
  Shadows open on every signal whose contract passes the spread check, shown or quiet, so the 12-02 show-rule
  change does not change this population.
- CURRENT option P&L = realized + unrealized as stored at grading (16:20 ET same day; overnight 2DTE holds are
  marked at that moment, never revisited).
- HYBRID option P&L = CURRENT, except: when the stock hit plan T1 (plan_result 't1') while the position was still
  open, the whole contract exits at that moment at the option bid. Bid = alerts_log.option_premium_at_result when
  that alert's contract is the shadow's contract; otherwise the Robinhood 5-minute mark containing that time minus
  half the spread (spread from the live quote at grading, capped at 15 %; 5 % of mark if no quote).
- Option return = P&L / cost basis.

## Lead A: no entries before 10:15
EARLY = fired 09:30:00-10:14:59 ET; LATE = 10:15:00-15:59:59 ET.
PASS only if all four hold:
- A1 EARLY current option total < 0.
- A2 EARLY option return <= LATE option return minus 3 percentage points.
- A3 EARLY stock R per signal < LATE stock R per signal.
- A4 EARLY option return < LATE option return on at least 6 of the 10 sessions.
Pass -> proposal to Shan: block REAL paper entries and Discord pings before 10:15 (shadows keep running).

## Lead B: hybrid exit (premium stop + sell at the stock's T1)
PASS only if all three hold:
- B1 HYBRID total - CURRENT total >= 2 % of total cost basis (all shadow trades in the window).
- B2 HYBRID beats CURRENT on at least 6 of the 10 sessions.
- B3 B1's difference is still > 0 after removing the single session with the largest improvement.
Pass -> proposal: change the paper exit engine to sell the option when the stock reaches plan T1.

## Lead C: disp_retrace_1h is a real edge
- C1 at least 30 resolved (T1 or stop) disp_retrace_1h signals. Fewer -> INCONCLUSIVE, window extends 10 sessions once.
PASS only if C1 and all of:
- C2 its stock R per signal > 0 AND > the R per signal of all other setups combined.
- C3 its stock R total > 0 after removing its best 3 signals.
- C4 its CURRENT option total > 0 (HYBRID reported, not gated).
Pass -> proposal: give disp_retrace_1h its own shown lane / Discord ping.

## Reported, not gated
Per session: counts, R, CURRENT and HYBRID P&L by bucket; by setup; by DTE (0DTE vs 2DTE); long vs short.

## Known limits (written before the start)
- 5-minute marks are not fills; at_result bids start 12-03 (collector restart 12-02 16:35), so most hybrid exits
  should use the recorded bid.
- The signal engine is not frozen: any setup or plan change in the window is logged in hub 1 and named in the verdict.
- A pass is a proposal, never an automatic switch. Standing rules apply (deploy after the bell, verify first).

Files: grade_leads.py (daily, read-only + paced Robinhood GETs), days/<date>.json, LEADS_STATUS.md.

## Amendment 2026-12-08 08:20 ET (Shan: "just do it now")
Collector commit 38a1292: a paper/shadow trade now needs a Robinhood two-sided quote; the Yahoo fallback is off (skipped decisions logged as no_rh_quote). Applies from session 12-08. Lead C/A/B grading from 12-08 uses RH-quoted contracts only; sessions 12-03..12-07 keep their Yahoo-priced rows (14 disp_retrace_1h trades, -$222) - report both "all rows" and "RH rows only" at the verdict.
