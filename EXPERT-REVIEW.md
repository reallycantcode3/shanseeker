# Mimir — Expert Review Brief

**For:** Fable (expert reviewer)
**Date:** 2026-06-09 (post-session snapshot)
**Author:** Shan, with Claude as build partner
**Target:** Read in ~15 min. Disagree with anything you want.

---

## What Mimir is

A solo-developer GEX-based options trading research tool for 0–3 DTE
day-trades (primary) and 1–4 week swings (secondary). Lives on a single
Windows box, single SQLite database, Flask web UI on `:5001`, plus two
worker processes (`shanseeker.py` collector, `flow_stream.py` Bullflow SSE
consumer). Paper trades only — no real-money execution. The point is to
**measure edge** before risking capital.

Stack: Python 3.13, Flask, SQLite (WAL), Bullflow (GEX), InsightSentry
(bars), yfinance (chart fallback + option premiums), Anthropic Sonnet 4.6
(pre-trade AI gate + on-demand analysis), Discord webhooks
(notifications).

Watchlist: 17 tickers — SPY, QQQ, IWM, AAPL, AMZN, GOOGL, META, NVDA,
TSLA, AVGO, COIN, MSTR, PLTR, HOOD, NOW, AMD, ASTS.

---

## The pipeline (one mental model)

```
┌─────────────────┐
│  Bullflow GEX   │  every ~70s per ticker
│  + flow stream  │  + Bullflow SSE for flow alerts (mega/grenade)
└───────┬─────────┘
        │
        ▼
┌─────────────────────────────────────────────────────────────┐
│  process_ticker(snap, client)                                │
│  1. analyze() → GexAnalysis (regime, walls, flip, vol_trigger)│
│  2. multi-window dynamics (cycle, session, prior-day)        │
│  3. detect_setups() — pin_magnet / wall_rejection /          │
│     failed_break / gamma_squeeze / flip_proximity /          │
│     level_rejection / negative_gex_reversal /                │
│     plus intraday displacement (disp_retrace_15m / 1h)       │
│  4. CALIBRATE — raw → calibrated confidence                  │
│      offsets: setup×dir × ticker × hour-of-day × vanna ×     │
│              gex-agreement × regime (IV×GEX-sign) × charm   │
│  5. CONFLICT-RESOLVE — kill mixed-signal noise               │
│  6. FIRE-THRESHOLD GATES                                     │
│      - confidence ≥ 85 (FIRE)                                │
│      - macro-event gate (FOMC/CPI/NFP ±30 min)               │
│      - RTH gate                                              │
│      - SUPPRESS_FIRE_PAIRS (flip_proximity bearish)          │
│      - confirm-gate (price must move +0.15% favorable        │
│        before −0.5% adverse to "confirm" the setup)          │
│  7. LOG ALERT + stamp regime context to alerts_log           │
│                                                              │
│  8. AUTO-PAPER PATH (only if conf ≥ 90):                    │
│      a. pick contract (direction-aware: bull→CALL, bear→PUT) │
│      b. fetch live premium (yf / yf_alt / bs fallback)       │
│      c. AI CONFLUENCE GATE (Sonnet 4.6, structured JSON)     │
│      d. open_high_conf_paper_position checks:                │
│         - not in cooldown (3 consec losses / 1h)             │
│         - not same-day-same-setup-stopped (unless ≥ prior)   │
│         - no open same-direction on ticker                   │
│         - balance ≥ $100                                     │
│         - cost ≤ balance                                     │
│         - cost ≤ $300 (per-contract cap)                     │
│      e. Discord embed ping (open / ai_take / ai_skip)        │
│      f. open paper position                                  │
└─────────────────────────────────────────────────────────────┘
        │
        ▼
┌─────────────────────────────────────────────────────────────┐
│  update_open_positions() — every cycle, per position:        │
│   1. fetch peak (Bullflow) + current (yfinance) premium      │
│   2. effective_stop = max(orig_stop, BE_if_partial,          │
│                            trail_if_peak>=1.30×entry)        │
│   3. if current ≤ eff_stop → close at eff_stop (stop_out)    │
│   4. if current ≤ entry × 0.55 → close (fast_collapse)       │
│   5. if peak ≥ T2 → enter RUNNER mode (no hard close,        │
│                     tighter trail factor 0.85, or 0.90 ≥ 2×) │
│   6. if peak ≥ T1 → sell ½ (T1 partial), runner BE-protected │
│   7. if age ≥ 15m AND peak ≥ 1.25× → take early profit       │
│   8. adaptive time stop: 0DTE = 30m, weekly = 60m            │
└─────────────────────────────────────────────────────────────┘
```

---

## Empirical truths (data-derived, not opinion)

All from a 25-day audit window 2026-05-14 → 2026-06-09, 935 alerts with
forward-tracked MFE/MAE.

### Confidence buckets (after calibration)

| Conf | n | hit% | avg MFE | avg MAE | edge ratio | Verdict |
|---|---|---|---|---|---|---|
| 70–79 | 47 | 85% | +1.55% | -1.15% | 1.35 | ✅ |
| **80–84** | **221** | 44% | +2.08% | **-3.44%** | **0.60** | ❌ noise |
| 85–89 | 186 | 60% | +1.80% | -2.58% | 0.69 | ⚠️ marginal |
| 90–94 | 34 | 62% | +2.42% | -1.76% | **1.37** | ✅ |
| 95+ | 147 | 70% | +1.78% | -1.47% | 1.21 | ✅ |

That's why `FIRE_CONFIDENCE_THRESHOLD = 85` (cuts the 80–84 noise) and
`AUTO_PAPER_CONFIDENCE = 90` (only fires from positive-edge buckets).

### Setup × direction (the suppression decisions)

| Setup | Dir | n | hit% | MFE/MAE | Action |
|---|---|---|---|---|---|
| flip_proximity | bearish | **263** | 50% | **0.53** | hard-suppressed |
| pin_magnet | bullish | 215 | 55% | 0.93 | (allowed, AI gate filters) |
| pin_magnet | bearish | 106 | 70% | 1.02 | ✅ |
| failed_break | bullish | 53 | 98% | **0.17** | exposed inverted-target bug (today fixed) |

### Regime × setup (2-D backtest — IV-direction × dealer-delta sign)

The empirically-validated offsets in `lib/dealer_regime.py`:

| Setup × Dir | Regime | n | hit% | Edge | Offset |
|---|---|---|---|---|---|
| disp_retrace_15m bearish | IV_UP/neg | 31 | 90% | **2.80** | +12 |
| pin_magnet bearish | IV_FLAT/pos | 20 | 85% | **1.63** | +8 |
| pin_magnet bearish | IV_UP/pos | 11 | 55% | 1.30 | +5 |
| pin_magnet bullish | IV_FLAT/pos | 56 | 55% | **0.46** | −10 |
| flip_proximity bearish | IV_DOWN/pos | 162 | 54% | **0.32** | −15 |
| failed_break bullish | IV_UP/pos | 49 | 98% | **0.17** | −20 |
| disp_retrace_15m bullish | IV_UP/pos | 68 | 21% | **0.20** | −20 |

Same setup swings **2.8× → 0.17 edge ratio** across regimes. The signal is
real even with the small sample. Offsets capped at ±20 (≤ half the
empirical edge differential) to avoid overfit.

### Paper-trade results (pre-fix, 25 days)

Only **4 real trades opened in 25 days** before today's fixes:
3 HOOD shorts (alert_grenade flow path) + 1 demo AAPL.
Combined realized P&L: **+$11.05** on a $500 account.

**Root cause uncovered today:** `process_ticker()` referenced `client`
(Bullflow handle) as a free name — every conf≥90 fire today threw
NameError silently and lost the trade. Bug existed since the auto-paper
code was added. The `paper_decisions` table was added today and confirmed
the diagnosis: ~50 conf≥90 fires this week, 0 reached the gate stack
before the fix.

Plus a structural detector bug: 29% of today's fires had **inverted
targets** (bullish target below spot or bearish above). The AI gate
caught and rejected each one individually before any was opened. Fixed in
`_detect_failed_break` today.

---

## Decisions worth challenging

### 1. The AI confluence gate

**What it is:** Every auto-paper-eligible setup (conf ≥ 90) goes through a
Sonnet 4.6 structured-JSON call. AI returns `{verdict: TAKE/SKIP/WAIT,
confidence: 0-100, confluences: [...], concerns: [...], reason: "..."}`.
Trade only opens if `verdict == TAKE`. Fail-open if the AI call errors
(network/quota/parse) — we never let an outage silently disable trading.

**Prompt structure** (`lib/ai_synth.py::_SYS_CONFLUENCE_GATE`):
- TAKE only when ≥ 3 independent confluences AND no high-severity
  concerns.
- SKIP when concerns dominate OR setup conflicts with the dominant
  mechanic (e.g., bullish setup in negative-gamma regime).
- WAIT when reasonable but needs ONE more confirmation.

**Cost:** ~$0.03 per call. ~5–10 calls/day. Soft cap $15/mo set in config.

**What it has done in 1 day:**
- Caught the inverted-target bug across 30+ fires (every rejection said
  "target X is below/above spot Y on a bullish/bearish call —
  directional logic is broken")
- Correctly rejected pin_magnet bullish in extreme negative regime
  ("walls accelerate, don't pin in neg gamma")
- Correctly rejected setup with stop/target inverted on MSFT
- 23 of 23 skipped trades today were good skips when audited

**Critique vectors for Fable:**
- Does the prompt over-rely on Claude's general reasoning vs explicit
  rules? Or is letting it reason about mechanics actually the right call?
- The "≥ 3 confluences" hard floor — too restrictive? Loose enough?
- WAIT verdict — is "yes but needs one more confirmation" actually
  useful, or just SKIP with extra steps?
- Fail-open contract — should it really default-take on AI outage, or
  should it default-skip and be a hard dependency?
- Are we essentially building a "reasoning oracle" gate? Risk of
  drift if Claude versions change.

### 2. The 2-D regime classifier

**What it is:** `IV_UP/IV_DOWN/IV_FLAT` (VIX 5d-MA delta ±2%) × `pos/neg`
(total_net_gex sign) = 6 cells. Each (setup, direction, regime) cell
that has n≥10 and statistically meaningful edge differential gets a
calibration offset (max ±20).

**Where it lives:** `lib/dealer_regime.py::_REGIME_OFFSETS`. Wired into
`lib/confidence_calibration.py::calibrate()`.

**Critique vectors:**
- 25-day window is small. Adding a 26th day could shift any single cell
  noticeably. Especially the ones with n=11 (pin_magnet bearish IV_UP/pos
  = +5). Should I require n=30 before bestowing an offset?
- IV_FLAT is a band (±2%) I made up. Cboe practitioners often use IV
  *change* as a binary or different thresholds. Right band?
- Per-ticker IV would be more accurate than VIX as a proxy. We use VIX
  because it's free; per-ticker IV is one yfinance call per ticker per
  cycle. Worth the cost?
- Using `total_net_gex` sign as "dealer delta" is a simplification.
  Karsan/SpotGamma would distinguish that from net-vex / net-delta /
  net-charm. Are we collapsing too much?

### 3. The 3-D playbook narrative (IV × delta × vanna)

**What it is:** Given the playbook the user shared (IV-vanna dealer-flow
typology), we extended the classifier to include vanna posture (long_vanna
/ short_vanna from net VEX 0-7 DTE). Each (IV × delta × vanna) cell gets
a one-line "archetype" narrative (e.g., "vol-up bearish distribution —
both vanna and delta force dealer selling; persistent downside") that
goes into the AI gate context.

**Where it lives:** `lib/dealer_regime.py::_PLAYBOOK_3D`. The narratives
are interpretations of the user's playbook — we have NOT yet
empirically validated them. Right now they only inform Claude's
reasoning in the gate; no calibration offsets at the 3-D level.

**Critique vectors:**
- The playbook itself has internal inconsistencies vs strict greek math
  (see HANDOFF.md "verifying the playbook" section). We're treating it
  as a "practitioner framework" rather than mathematically derived.
  Is this defensible or wishful?
- Vanna sign convention in the playbook is ambiguous; my narratives may
  apply the convention backwards in some cells.
- Letting Claude reason from the narrative ALONE without empirical
  backing — is that just laundering authority through AI?
- We're stamping vanna context per fire so we CAN backtest the 3rd
  dimension in ~30 days. Should we hold off the narratives until then?

### 4. Paper trade management heuristics

**What it is:** 8 rules running per cycle (`lib/paper_trader.py::update_open_positions`):

1. stop-out at effective_stop (trail-aware)
2. fast-collapse at entry × 0.55
3. T2 → switch to runner mode (trail at peak × 0.85, or 0.90 if peak ≥ 2× entry)
4. T1 partial → sell ½, remainder breakeven-protected
5. early-profit-take at 15m if peak ≥ 1.25× entry
6. adaptive time-stop: 0DTE 30m, weekly 60m
7. trailing stop kicks in at peak ≥ 1.30× entry, factor 0.75
8. charm-acceleration multiplier on GEX-driven setups in final 90 min

**Philosophy:** base hits over home runs, but **runners run** (T2 doesn't
hard-close).

**Critique vectors:**
- Eight rules → many parameters. Are some of these doing nothing? Or
  fighting each other?
- The charm multiplier (×1.1 to ×1.4) is layered on top of the setup
  confidence; this is heuristic, not calibrated against outcomes.
- "Runner mode" assumes the trade keeps moving — but in 0DTE with
  charm decay accelerating, holding past T2 risks giving back to theta.
  Is the 0.85/0.90 tight-enough for 0DTE specifically?
- Time stops (30 / 60 min) — felt right from intuition; no backtest.

### 5. The confirm-gate (pre-fire price-confirmation requirement)

**What it is:** A setup hitting ≥85 conf does NOT fire immediately.
It enters a "confirm_pending" state. Fires only when spot has moved
**+0.15%** in trade direction BEFORE moving **−0.5%** against. If
adverse-first, the setup is rejected ("would_stop_out" — preserved as
training data).

**Empirical basis:** First-touch favorable-vs-adverse was the strongest
predictor of T1 hit rate in the prior history.

**Critique vectors:**
- The +0.15% / -0.5% asymmetry is hand-tuned. Could be wrong for
  different volatility regimes.
- During IV_UP days (today), spot moves 0.5% in 30 seconds; the gate
  may be filtering noise that's actually real signal.
- The gate causes a delay (often 1–5 min from detection to fire). On
  a true momentum move you miss the first part of the move.

---

## Open uncertainties (real questions)

1. **Are we overfitting on 25 days of data?** Most of our edge claims
   ride on it. May 2026 was unusually choppy (VIX 16→23 range). What if
   the actual edge ratios shift 20–30% when we add a quieter month?

2. **The AI gate is a black box that catches real bugs (good!), but...**
   if Sonnet 4.6 is deprecated or Anthropic ships a model that's more
   conservative, our take-rate could change overnight. Should we have a
   "rule-based shadow gate" that runs alongside as a sanity check?

3. **We trust `total_net_gex` sign as "dealer delta proxy".** Reasonable?
   Cleaner would be net-delta from option chain greeks — but that's
   more API calls.

4. **The collector cycle takes ~70s for 17 tickers.** That's too slow
   for 0DTE pin trades that develop in seconds. Should we have a fast-path
   for SPY/QQQ only at 15-30s cadence?

5. **Paper-trade outcomes are still tiny sample (4 → 1 + many today).**
   We're flying on alert MFE/MAE — not on actual paper P&L per setup.
   Will the option-dollar P&L look meaningfully different from
   underlying-% MFE/MAE? Suspect yes for 0DTE (theta drag); haven't
   measured.

6. **No drawdown / position-correlation logic.** We allow up to 3
   simultaneous positions, but they can all be SPY/QQQ/IWM correlated.
   Should size scale down when ticker correlation is high?

7. **The per-expiry GEX layer is built but not consumed.**
   `lib/analyzer.py::analyze_per_expiry()` returns a dict of GexAnalysis
   per DTE bucket. Detectors still use the all-expiries view. Worth
   migrating, but a meaningful refactor.

8. **VIX as a market-wide IV proxy.** Probably fine for index tickers,
   questionable for single-name (NVDA's IV can move very independently
   from VIX). Per-ticker IV would help.

---

## What's working (gut-check on signal)

- **The AI gate caught a real production bug today**: 30+ inverted-target
  failed_break bullish fires that the calibration layer happily passed.
- **The regime-aware narratives match the day's behavior**: SPY/QQQ/IWM in
  `IV_UP/neg/long_vanna` ("vol-up unstable chop") all chopping today.
  NVDA/AAPL in `IV_UP/pos/long_vanna` ("vol-up bearish distribution")
  all rejecting bullish setups.
- **The confidence-bucket discipline holds**: 80–84 cut produced ~30%
  fewer fires today, with the expected positive-edge surface.
- **The Decisions panel** (paper_decisions table) is showing up as
  forensically useful — when the gate skips, you see exactly why.
  This was previously a black hole.

## What might not be working

- **AI gate may be too aggressive on bullish setups in IV_UP regimes.**
  Today: 0 successful bullish auto-paper trades despite high-conf
  bullish fires on NVDA/META/AAPL/GOOGL. Even discounting the
  inverted-target bug, that feels asymmetric.
- **The Vanna narrative is unverified.** It's plumbing for a future
  3-D backtest; today it's just informing Claude's reasoning. Could
  be slightly misleading the AI.
- **Confirm-gate may be losing momentum trades**: 30s-1m delay between
  detect and fire on a fast move.

---

## Specific questions for Fable

1. **Is the gate stack philosophically sound?** Three escalating gates
   (FIRE 85 → AUTO_PAPER 90 → AI confluence) on top of multiple
   structural checks (regime, vanna, confirm-gate, cooldown, $300 cap).
   Is this defensible or are we death-by-a-thousand-cuts'ing our own
   activity?

2. **Are the regime calibration offsets reasonable given n?**
   Specifically the n=11 pin_magnet bearish IV_UP/pos = +5. That's
   tiny for a +5pt offset.

3. **Is the AI gate prompt asking the right questions?** It mentions
   "≥3 independent confluences" — is that the right hard floor, or
   should we let Claude weight rather than count?

4. **Should we treat the playbook's vanna dimension as real today,
   or wait for empirical data?** Currently it's narrative-only (no
   offsets), but it IS being passed to the AI gate which can act on
   it.

5. **Confirm-gate thresholds** (0.15% / 0.5%) — derived from historical
   first-touch data but never re-validated since IV regime changed.
   Worth re-tuning?

6. **Paper-trade management has 8 rules**. Is that too many? Which
   would you cut first?

7. **Cycle cadence (~70s) for 0DTE setups.** Acceptable? Or do we need
   a fast lane for SPY/QQQ?

8. **Anything obvious we're missing?** Looking for the "you're not
   measuring X, and that's the actual edge" critique.

---

## How to dig in

- `HANDOFF.md` — the longer, complete state-of-the-world (623 lines)
- `lib/dealer_regime.py` — regime classifier + offset table
- `lib/ai_synth.py::_SYS_CONFLUENCE_GATE` — the AI gate's prompt
- `lib/confidence_calibration.py` — all the conf offsets in one place
- `lib/setups.py::_detect_failed_break` — recently-fixed target bug
- `lib/paper_trader.py::update_open_positions` — the 8 management rules
- `shanseeker.py::process_ticker` — top-level fire pipeline
- `shanseeker.py::_attempt_auto_paper` — auto-paper logic, shared
  between main detector loop and intraday displacement path
- `web/templates/base.html` — sidebar classifier (active vs observed)

To run from scratch: `Mimir.bat` on the desktop. Three terminals open:
web (Flask :5001), collector (`shanseeker.py`), flow stream
(`flow_stream.py`).

To watch live: `/today` for the active/observed sidebar + diagnostic
strip; `/paper` for the Decisions panel + open positions.

To audit historical alerts vs setup: any query against `alerts_log`
(935 rows). The recent additions (`iv_regime_at_fire`,
`gex_sign_at_fire`, `vanna_posture_at_fire`, `vanna_net_vex_at_fire`)
go forward from this session.

---

**Last thing:** the user's stated philosophy throughout has been
*"intellectual honesty over optimism — tell me what's actually wrong
rather than papering over."* If anything in here looks defensible only
because we wrote the code, please call it out.
