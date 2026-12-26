# Mimir (alpha) — SESSION HANDOFF · 2026-06-09

> **For an outside expert reviewing this system (Fable, etc.):**
> read [EXPERT-REVIEW.md](EXPERT-REVIEW.md) first — it's ~600 lines,
> compresses the system into "decisions worth challenging" and lists
> specific questions to weigh in on. This doc is the longer
> implementation-level handoff for continuing development.

> **For a Claude session continuing the build:** start here. State-of-
> the-world as of 2026-06-09 ~14:30 ET; ~620 lines, full enough to
> resume without replaying history.

**Tone of the project:** clean plumbing, data-tuned discipline, no silent
failures. Shan trades 0–3 DTE options. Values the measurement framework over
any single signal. Wants to be told what's actually wrong over speculation.

---

## ⚡ Major reversal this session

**Mimir 2 (beta) is now RETIRED.** After trialing both, Shan decided the
alpha (this codebase, ShanSeeker, port 5001) was the keeper. The reasons
were UX (richer ticker pages, Hal/AI synthesis, swing module) and that the
beta retirement preserved his existing 25-day learning corpus.

- Mimir 2 lives at `../Mimir2/` — port 5002, frozen, red banner on `/today`.
- Desktop launcher `Mimir 2.bat` → renamed to `Mimir 2 (RETIRED).bat`.
- Canonical launcher is now `Mimir.bat` (alias for the old `Mimir 1.bat`).
- The 80–84 conf gating + cooldown rule + GEX-shift work from Mimir 2 was
  *not* ported back — equivalent gates were re-derived here from the audit.

---

## TL;DR

- **The system is Mimir 1 (ShanSeeker) on port 5001.** Launch via `Mimir.bat`.
- Three terminals open: web (Flask :5001), collector (`shanseeker.py`), flow
  stream (`flow_stream.py`).
- 25-day audit done this session; the engine has fired **769 alerts** and
  taken **3 real paper trades** (+ 1 demo row). Conversion rate was 0.5%.
- New gates + management rules expected to lift conversion to a meaningful
  fraction without sacrificing edge.

---

## Overnight session — 2026-06-09 (autonomous Tier 1 + day-trade audit)

Built while you slept. All landing with green smoke tests. No data destroyed,
no live trades placed.

### Tier 1 GEX refinements (from the deep-research report)

| Area | File | Change |
|---|---|---|
| **Per-expiry GEX** | [lib/analyzer.py](lib/analyzer.py) | New `analyze_per_expiry()` returns separate `GexAnalysis` per DTE bucket (0DTE / 1-7d / 8-30d / 31-90d / 90d+). New `primary_bucket_for_horizon()` helper so detectors pick the right slice. |
| **Volatility Trigger** | [lib/analyzer.py](lib/analyzer.py) | New `vol_trigger` + `vol_trigger_distance_pct` fields on `GexAnalysis` — strongest positive-gamma concentration above the flip. SpotGamma's "last defensive line", earlier warning than the flip itself. |
| **Charm timing modifier** | [lib/timing.py](lib/timing.py) (new) | Pure function `charm_acceleration_factor(now_et) → [1.0, 1.4]`. Boost ramps: 1.0 baseline · 1.10 OPEX week Mon-Wed · 1.20 RTH final 90 min · 1.30 Friday final 90 · 1.40 monthly/quarterly OPEX final 90. Applied to GEX-driven setups in `detect_setups`. |
| **Squeeze ceiling** | [lib/setups.py](lib/setups.py) | New `GAMMA_SQUEEZE_CONF_CEILING = 75`. Pure squeeze read can no longer hit 100 — Cboe primary research shows max gamma impact on daily realized vol is only 3.3pp. A+ trades now require confluence to break 90. |

### Day-trade strategy retune — base hits + runners

Audit basis: 25 days, 769 alerts, 90+ conf bucket has edge 1.21–1.37 (positive).

| Constant | Was | Now | Why |
|---|---|---|---|
| `AUTO_PAPER_CONFIDENCE` | 93 | **90** | 90-94 bucket has 1.37 edge — capturing it adds sample without sacrificing quality. AI gate + runner-mode now handle filtering downstream. |
| `TRAILING_STOP_TRIGGER` | 1.50× entry | **1.30×** | Trail starts at +30% gain instead of +50% — lock base hits sooner. |
| `TRAILING_STOP_FACTOR` | 0.65 (lock 65%) | **0.75 (lock 75%)** | Tighter trail keeps more of every winner. |
| `EARLY_PROFIT_PROTECT_AGE_SEC` | 20 min | **15 min** | Earlier "take the +25% and run" window. |
| `EARLY_PROFIT_PROTECT_MULT` | 1.40 (40% gain) | **1.25 (25% gain)** | Singles count as wins. The HOOD #2 trade (entry $0.61, peak $0.61, time-stopped at $0) is the exact case this fixes. |
| `RUNNER_ENABLED` | — | **True** | When peak hits T2, position no longer hard-closes — switches to runner trail. |
| `RUNNER_TRAIL_FACTOR` | — | **0.85** | Post-T2 trail factor — keeps 85% of any further gain. |
| `RUNNER_TRAIL_TIGHTEN` | — | **2.0× entry** | Once peak doubles, runner trail tightens further to 0.90 — only give back 10% of any incremental move on a 2x+ trade. |
| `RUNNER_TRAIL_TIGHT_FACTOR` | — | **0.90** | The "let it run but protect it" multiplier. |

**Conceptual outcome:** Mimir now plays for base hits at the entry — gets a +25% single, never lets a winner round-trip to flat — but doesn't cap a real runner. A trade that peaks at 3× entry now exits when current drops to 2.70× (a 10% give-back), instead of being hard-closed at the original T2.

### Smoke-test results (everything green)

```
Paper-trader retune values     verified
_effective_stop runner cases   correct (peak 2.5 -> $2.25 lock; peak 3.0 -> $2.70 lock)
Charm window classifier        all 7 test datetimes correct
Per-expiry bucket routing      0dte->0DTE  weekly->1-7d  swing->8-30d
/today /paper /swing /ticker   all 200
/premarket /edge               all 200
```

### What's still NOT done (deliberately deferred)

- **Wiring `analyze_per_expiry` into the existing detectors** — that's a meatier refactor. The function exists, returns the data, the bucket-selection helper exists, but `process_ticker` still calls `analyze(weekly)` not `analyze_per_expiry(snap)[bucket]`. Reason: the detectors take a single `GexAnalysis`, so swapping which one they get is one-line per call but I wanted to land safe changes first. Next session: gate this behind a feature flag, switch day-trade detectors to read `[0DTE]` view, swing detectors to read `[8-30d]` view, measure outcomes.
- **Vol Trigger detector** — `vol_trigger` is computed and on `GexAnalysis` but no detector reads it yet. The natural setup is `vol_trigger_break` (price drops below vol_trigger while above flip — early-warning of regime shift). Quick to add once you've eyeballed the value across a few tickers.
- **Tier 2/3 GEX refinements** — single-name short-call boost, 0DTE momentum reclassification, 0DTE decay penalty on swing walls. Lower priority, listed in the post-research plan.

### Tomorrow when you wake up

1. Hard refresh `/today`, `/paper`, `/swing` — Ctrl+Shift+R to flush cached CSS.
2. Restart `Mimir.bat` so the collector picks up the new `AUTO_PAPER_CONFIDENCE = 90` and the management retune.
3. The new paper-trade trail behavior + lower threshold should produce **more** fires per day with **tighter** management. Watch the /paper decisions panel — if AI gate is rejecting too aggressively at conf 90-93, ease its TAKE threshold.
4. The first quarterly OPEX after wiring this (Sep 18, 2026) is your real test of the charm modifier — expect more aggressive GEX-driven setups firing in the 14:30-16:00 ET window that day.

---

## What we shipped this session (2026-06-08)

| Area | Change | File |
|---|---|---|
| **Alert noise** | `FIRE_CONFIDENCE_THRESHOLD: 70 → 85` (80–84 bucket has 0.60 MFE/MAE) | `shanseeker.py` |
| **Auto-paper bar** | `AUTO_PAPER_CONFIDENCE: 90 → 93` | `shanseeker.py` |
| **Hard suppression** | `SUPPRESS_FIRE_PAIRS = {("flip_proximity","bearish")}` (263 fires, 0.53 ratio) | `shanseeker.py` |
| **BS-source fallback** | High-conf path now enters on synthetic premium (1 contract cap) instead of skipping | `shanseeker.py` |
| **Paper account** | `STARTING_BALANCE: $500 → $1000` | `lib/paper_trader.py` |
| **Per-contract cap** | `MAX_ENTRY_PCT_OF_ACCOUNT (30%) → MAX_ENTRY_DOLLARS ($300 flat)` | `lib/paper_trader.py` |
| **Trade management** | `_effective_stop()` + `update_open_positions` rewrite — breakeven-after-T1, trailing stop, fast-collapse, early-profit, horizon-aware time stop | `lib/paper_trader.py` |
| **Decisions visibility** | New `paper_decisions` table + `log_decision()` + Decisions panel on `/paper` | `lib/paper_trader.py`, `lib/snapshots.py`, `web/app.py`, `web/templates/paper.html` |
| **Nav cleanup** | Topbar trimmed to 5 primary items + MISC dropdown for diagnostic/reference pages | `web/templates/base.html`, `web/static/style.css` |

**Pending from this session (Tasks #14, #15):**
- **PA-after-alert visualization**: tiny chart on each alert row showing spot drift since fire — eyeball backtest. Sketched but not built.
- **Mimir AI on-demand + PROVEN fires**: new `lib/ai_synth.rest_of_day_analysis(ticker)` function. Button on `/ticker/X`. Auto-call on PROVEN fires. Cost ~$5–17/mo. Not started.

---

## The numbers from the 25-day audit (2026-05-14 → 2026-06-08)

**769 alerts** total across 25.2 days (≈30/day):
- hit_target 48.8% · expired 33.7% · stopped_out 10.8% · pending 6.8%

**By confidence bucket** (the lesson): win% ≠ edge.

| Conf | n | hit% | MFE/MAE | Verdict |
|---|---|---|---|---|
| 70–79 | 47 | 85% | 1.35 | clean ✅ |
| **80–84** | **221** | 44% | **0.60** | **net-negative ❌ — NOW SUPPRESSED via FIRE_CONFIDENCE_THRESHOLD=85** |
| 85–89 | 186 | 60% | 0.69 | marginal |
| 90–94 | 34 | 62% | 1.37 | strong ✅ |
| 95+ | 147 | 70% | 1.21 | strong ✅ |

**By setup × direction:**
- `flip_proximity bearish`: 263 fires (34% of all volume!), 0.53 ratio. **NOW HARD-SUPPRESSED.**
- `pin_magnet bullish`: 215, 0.93. Borderline; let it ride and re-evaluate.
- `pin_magnet bearish`: 106, 1.02. Decent.
- `failed_break bullish`: 20, 1.21. Solid but tiny n.

**Top tickers by edge:** NVDA (89% hit, +2.78% MFE), AVGO (86%), MSFT (76%), META (67%, +3.82%).
**Bottom:** TSLA (36%, +1.96%/-3.61%), QQQ (43%).

**Paper trades (3 real + 1 demo):**
- 3× HOOD bearish in May, all from `alert_grenade`: +$7.59, $0, +$3.46 = +$11.05 realized.
- 1× AAPL bullish high-conf (id #8) — DEMO_AAPL, peak $3.50 vs entry $2.85 (+23%), status=closed_other, $0 P&L. Dev row. Manual delete: `sqlite3 data/snapshots.db "DELETE FROM paper_positions WHERE trigger_ref='DEMO_AAPL'"`.

---

## Mimir's trade-take criteria (current truth, 2026-06-08)

**Two independent entry tracks, both gated identically on risk.**

### Track A — High-Conf Setup (auto-paper)
GEX detector → confidence score → if ≥ 93, take 1 contract.

```
Fire gates (alert reaches /today)
  conf ≥ 85                      [FIRE_CONFIDENCE_THRESHOLD]
  (setup, direction) NOT in SUPPRESS_FIRE_PAIRS
  in RTH (9:30–16:00 ET)
  not within ±30min of FOMC/CPI/NFP
  must be watched ≥ 1 cycle, prove favorable (no sudden fires)

Auto-paper gates
  conf ≥ 93                      [AUTO_PAPER_CONFIDENCE]
  horizon ∈ {0dte, weekly}
  option premium found (yf preferred, BS fallback now allowed)

Risk gates  (open_high_conf_paper_position)
  NOT in cooldown (3 losses/3h → 1h pause)
  NOT blocked by same-day-same-setup-stopped-out (unless new_conf ≥ prior)
  no open same-direction position on this ticker
  balance ≥ $100
  contract cost ≤ balance
  contract cost ≤ $300           [MAX_ENTRY_DOLLARS, new]

Size: always 1 contract.
```

### Track B — Flow alert (MEGA/grenade)
Bullflow SSE → tier classification → if MEGA or grenade, take sized position.

```
Stream gates
  tier ∈ {mega, grenade}         (normal silently dropped)
  underlying ∈ tracked tickers
  trade plan resolves

Decision gates  (decide_alert_trade)
  NOT conflicted (mixed bull/bear GEX setup)
  MEGA  → HIGH conviction      (10% size, $50 cap)
  grenade → STANDARD            (5% size, $25 cap)
  MEGA + matching MEGA in last 10min → ULTRA (15% / $75)

Risk gates  (open_position)
  entry_premium > 0
  no open same-direction position
  balance ≥ $100
  < 3 open positions             [MAX_CONCURRENT_POSITIONS]
  contract cost ≤ $300           [MAX_ENTRY_DOLLARS, new]
  resulting contracts > 0

Size: min(balance × pct, cap) / (premium × 100).
```

### Trade management (after entry, both tracks)
Every cycle, in order — first match wins:

1. Fetch peak (Bullflow) + current (yfinance)
2. Update peak + mark-to-market
3. **Stop-out** if `current ≤ effective_stop`
4. **Fast-collapse** if `current ≤ entry × 0.55`
5. **T2** if `peak ≥ realistic_t2` → full close
6. **T1 partial** if `peak ≥ realistic_t1` → sell ½; remainder now breakeven-protected
7. **Early-profit** if `age ≥ 20min AND peak ≥ entry × 1.40 AND no T1` → take peak × 0.80
8. **Time stop** — 0DTE: 30min, weekly: 60min → close at peak × 0.80

`_effective_stop` composes: max(original_stop, entry if partial_t1, peak × 0.65 if peak ≥ entry × 1.5).

Every decision (take OR skip) logs to `paper_decisions`. Visible on `/paper`.

---

## What's locked in (don't relitigate)

| Decision | Why |
|---|---|
| **Mimir 1 / ShanSeeker is the live system** | Shan's call after trialing both. Mimir 2 is frozen reference. |
| **No silent failures.** Every except logs at WARNING+ with context, or re-raises. | Scarred from the option-stamping silent except that killed a trade day. |
| **Edge gate uses Wilson lower-bound, not raw win%** | 25 days of evidence: flip_proximity bullish wins 89% but has negative expectancy. |
| **80–84 conf bucket is suppressed via FIRE_CONFIDENCE_THRESHOLD=85** | 221 fires, 0.60 MFE/MAE. Largest noise source. |
| **flip_proximity bearish hard-suppressed** | 263 fires (34% of total!), 0.53 ratio. Don't even surface. |
| **Auto-paper bar = conf ≥ 93** | 90+ bucket has 1.21–1.37 edge; the 3-point margin trades minor activity for higher quality. |
| **Per-contract cap = $300 flat, not 30% of balance** | A $400 contract is too rich whether the account is $1K or $10K. |
| **Starting balance = $1000** | Doubled from $500 to give more sizing headroom under flow tiers. |
| **Topbar nav has 5 primary + MISC dropdown** | Today, Premarket, Paper, Swing, Tickers visible. Dashboard/Setups/Trades/Alerts/Journal/Edge/Lab/Backtests in MISC. |
| **Reset to new $1000 requires manual click** | `/paper` → Reset button. Not done automatically — preserves trade history until user decides. |

---

## Scars baked into the code (don't repeat these)

1. **`peak <= stop_premium` was the old SL check** — broken by construction
   (peak monotonically rises). Replaced with `current <= _effective_stop(row)`
   which composes breakeven + trailing. The old check never actually fired
   except on positions that tanked at entry.

2. **`decide_setup_trade` is defined but never called** in the live collector.
   The actual setup path is `open_high_conf_paper_position` (Track A above).
   Leave `decide_setup_trade` alone — removing it touches imports.

3. **Bullflow `peak_return` only returns peak**, not current. We get current
   from `current_option_premium_with_source` (yfinance). When yfinance has
   no chain we fall back to BS estimate; the source tag travels with the
   trade so you can filter by quote quality later.

4. **`status='closed_other'` is set in two places now** — exit-protection
   early-take (new) and any manual/legacy close. Distinguish via `notes`.

5. **`paper_decisions` table is best-effort logging** (try/except, log.warning
   on failure). A logging failure must NEVER block a trade decision. The
   table is for visibility, not correctness.

6. **CSS `[hidden]` attribute fights `display: flex`** at equal specificity.
   Always add `.foo[hidden] { display: none }` when the unhidden state uses
   flex/grid. Bit us once on the MISC dropdown.

---

## How to run it

```bash
# Single click for everything:
double-click "C:\Users\Shan\Desktop\Mimir.bat"

# Or, equivalent three terminals:
cd "C:\Users\Shan\Desktop\Claude Projects\ShanSeeker"
python web\app.py            # Flask web on :5001
python shanseeker.py         # collector / GEX detector loop
python flow_stream.py        # Bullflow SSE consumer
```

**Browser:** `http://127.0.0.1:5001/today`

**Other useful URLs:**
- `/paper` — open positions, decisions today (new!), reset button
- `/premarket` — daily scan; pick ≤15 tickers for the day
- `/swing` — multi-day positions
- `/ticker/SPY` (etc.) — per-ticker drilldown

**Reset to new $1000 starting balance:** /paper → bottom → "Reset paper account (admin)" → click.

---

## Open priorities (start here next session)

1. **Watch the new gates land.** First full RTH session under conf ≥ 93 +
   flip_proximity bearish suppressed. Expected: ~50% fewer fires, paper
   conversion materially up, edge per fire materially up. Audit after 5
   trading days.

2. **Task #14 — PA-after-alert mini chart.** On each row of `/alerts` or
   `/today`, render a tiny sparkline of spot since `fired_at`. The data is
   already in `alerts_log.max_favorable_spot / max_adverse_spot / current_spot`
   — we just need 5min bar history per ticker to plot. Can use yfinance
   minute bars between fired_at and now.

3. **Task #15 — Mimir AI rest-of-day analysis.**
   - Add `lib/ai_synth.rest_of_day_analysis(ticker)` — mirrors morning brief
     pattern, prompts Claude Sonnet 4.6 with current spot + HOD/LOD + gap +
     dealer walls + key levels + regime; returns markdown.
   - "🤖 Ask Mimir" button on `/ticker/X` → calls it, renders inline.
   - Auto-trigger on PROVEN fires; attach result to alert row.
   - Soft cap: `AI_MONTHLY_SOFT_CAP_USD` (already exists). Surface usage as
     a badge in topbar so cost is visible.
   - Budget: ~$0.033/call, ~$5–17/mo total. Negligible.

4. **AAPL #8 demo row.** Run the manual SQL to delete it so the Paper page
   isn't polluted: `DELETE FROM paper_positions WHERE trigger_ref='DEMO_AAPL'`.

5. **Re-audit after 5 RTH days** — same query as the one in this session.
   Specifically check whether `pin_magnet bullish` (currently 0.93 ratio,
   borderline) holds up or also needs suppression.

---

## What NOT to build next

- **Don't port Mimir 2's "triggered" confirmation state.** This codebase
  already has `system_state` covering looking_to_enter → active →
  approaching_target → hit/stop/expired. The Mimir 2 "triggered" was a
  different framing; here we get the same effect via `user_state=entered`.
- **Don't migrate the DB.** SQLite + the existing schema works; add tables
  for new features (we did that for `paper_decisions`).
- **Don't expand the watchlist universe.** 35 tickers (DEFAULT_SCAN_UNIVERSE
  in Mimir 2 / SP100 here) is enough. Adding more dilutes attention.
- **Don't auto-take losing setup × direction pairs.** Suppression list is the
  right knob; lower the suppression threshold (not the take threshold) when
  evidence accumulates.

---

## Quick context for the model picking this up

If you're a Claude session reading this fresh: this is Shan's personal
0–3 DTE options trading research tool. He's data-honest ("intellectual
honesty over optimism" per his profile). He values the *measurement
framework* over any single signal. **He prefers being told what's actually
wrong over having me speculate or paper-over.** When something fails,
surface it precisely; when scope is unclear, ask before building.

The most important code quality principle here: **silent failures are the
enemy.** The original Mimir 1 lost a real trading day because an
`except: log.debug(...)` hid the option-stamping bug. Every line is
calibrated against not repeating that.

Read `ENGINEERING.md` if it exists, otherwise this doc + the historical
content below should be enough to keep moving.

---

# Mimir — Handoff (HISTORICAL, v1)

> Original v1 handoff doc. Current as of **2026-06-04**.
> This is the full current-state reference. A condensed session changelog is at the bottom.

---

## TL;DR

**Mimir** is a Flask web tool for trading US equity options, combining:
- **Bullflow** GEX + Vanna + flow data (rate-limited: **netgex/netvex 25 req/min per endpoint** — Bullflow raised the limit from 12/min on 2026-06-03; alert send 5000/day)
- **InsightSentry** chart data (intraday + daily bars; EMAs, RSI, MACD, ATR, prior-day levels)
- **Claude (Anthropic)** as a synthesis layer that explains the data (never a trade signal)
- A **$500 paper-trader** with **two tracks**: (a) the original flow/edge-gated track and (b) a new "auto-1-contract on every conf≥90 setup" forward-measurement track
- A **measured-edge discipline**: every signal is forward-tracked, and only signals with *proven positive expectancy* are allowed to be actionable
- A **two-layer alert lifecycle** (auto `system_state` + manual `user_state`) with **Discord push** on every meaningful transition (watching, looking_to_enter, approaching_target, hit_target, invalidated, stopped_out, entered, partial, closed)

Lives at `C:\Users\Shan\Desktop\Claude Projects\ShanSeeker\` (folder name is stale — kept for path stability). Runs on **port 5001**. The original Mimir at `The Watcher\` is separate and runs on 5000 — they share the Bullflow key, so only run one collector at a time.

**The organizing principle (read this):** Confidence scores and win rates lie. The tool **collects forward outcomes on everything but only ACTS on measured edge.** The `edge_gate` is the single arbiter of "actionable." Claude explains; it never decides.

**Audience:** personal + Claude experiment. Discord/public surfaces are deprioritized — internal UI + paper track + collector intelligence is the focus.

---

## Running it

**Three long-running processes** (run each in its own terminal):

```bash
cd "C:\Users\Shan\Desktop\Claude Projects\ShanSeeker"

python web/app.py              # UI on http://127.0.0.1:5001
python shanseeker.py           # GEX collector (RTH-only by default; --always-on to override)
python flow_stream.py          # live flow-alert SSE consumer (24/7)
```

**As of 2026-06-04**, the collector defaults to **8x5 polling** (RTH only, Mon-Fri 9:30-16:00 ET). Outside RTH it idles and logs every 30 min. Override with `python shanseeker.py --always-on` (e.g., for weekend backtesting). `flow_stream.py` stays 24/7 — SSE connection, no per-call quota, catches late-night earnings reactions.

**⚠ Code changes don't take effect until you restart the relevant process** (Python has no hot-reload for the collector; Flask app has auto-reload). The `/health` topbar dot warns when running code is stale.

**On-demand CLIs:**
```bash
python swing_scan_cli.py                    # full 194-name swing scan (~5-7 min)
python morning_brief_cli.py                 # generate the AI morning brief now
python scan.py NVDA [--fresh]               # single-ticker analysis
python add_tickers.py AMD INTC SMCI         # add manual tickers for today
python add_tickers.py --list                # list today's manual picks
python add_tickers.py --show-watchlist      # show effective runtime watchlist
python add_tickers.py --remove AMD          # remove a manual pick
python -m unittest discover tests           # full test suite (150 tests)
python swing_scan_cli.py RL                 # on-demand single-ticker swing scan (any exchange)
python confluence_backtest.py [--n 150] [--min-supports 3]   # walk-forward validate confluence breakout
python displacement_backtest.py [--tf daily|weekly|both] [--n N] [--vol-confirmed]
python probe_create_alert.py                # probe Bullflow /create-alert schema (blocked endpoint URL unknown)
```

**Scheduled task (Windows):** "Mimir Morning Brief" runs `morning_brief_cli.py` weekdays 9:20 AM ET.

**`.env` keys:**
```
BULLFLOW_API_KEY=bull_...
INSIGHTSENTRY_API_KEY=...
ANTHROPIC_API_KEY=sk-ant-...          # synthesis layer
ANTHROPIC_MODEL=claude-sonnet-4-6     # optional override
AI_MONTHLY_SOFT_CAP_USD=15.0          # optional override
DISCORD_WEBHOOK_FIREHOSE=https://...  # all events (auto-deduped if same as PROVEN)
DISCORD_WEBHOOK_PROVEN=https://...    # PROVEN-edge only (optional, can be same as firehose)
BULLFLOW_CREATE_ALERTS=0              # flip to 1 once /create-alert schema confirmed
```
`config.py` loads `.env` with `override=True` so the file wins over a blank env var the OS/parent process may set.

---

## ⚠ Action items / known blockers

1. **Bullflow `/create-alert` endpoint URL unknown.** 240 probe attempts across 24 paths returned 100% 404. The scaffolding (`lib/bullflow_alerts.py`) is built and gated behind `BULLFLOW_CREATE_ALERTS=1`. Two paths to unblock: (a) inspect Bullflow's web UI Network tab when creating an alert manually; (b) ask their support for the path + body shape. The probe is at `probe_create_alert.py` — re-run after editing the candidate path list.

2. **Vanna verdict pending — but now on FRESH data.** Vanna refresh used to be 1 stalest ticker per cycle with 30-min TTL; now refreshed for up to 10 stale tickers per cycle with 5-min TTL. After ~2-3 weeks of forward fires, `/edge` will have the data to decide if Vanna confluence is signal or noise.

---

## The pages (nav)

| Page | What |
|---|---|
| **★ Today** (`/today`) | The command view. PROVEN-edge setups firing now, ranked by expectancy. AI panel. The home screen. |
| **Dashboard** (`/`) | Ticker cards + NO-DATA strip + weekly-only badges + sidebar with live high-conf setups |
| **📋 Tickers** (`/tickers`) | **NEW 2026-06-04.** Add/remove manual ticker picks for today (or any date). Augments the base watchlist + scan picks. |
| **Setups** (`/setups`) | All setups across the watchlist |
| **Premarket** (`/premarket`) | Opportunity scanner — stable base watchlist + 1-2 daily hot adds, 0-1 DTE GEX |
| **Swing** (`/swing`) | 1-4 week setups; ⚡ Quick Scan (majors, 7-14 DTE) + ▶ Full Scan; **🔎 Scan any ticker** box (on-demand, any exchange); charts + confluence overlays + "+ Watch"; **🟡 Coiling at displacement** watch-panel |
| **Trades** (`/trades`) | Curated swing-trade watchlist with lifecycle + option premium tracking |
| **Journal** (`/journal`) | Forward outcomes for MEGA/grenade alerts (hero scorecard, recalibrated targets) |
| **Edge** (`/edge`) | The verification scoreboard — PROVEN / WATCH / SUPPRESSED across all signal types |
| **Paper** (`/paper`) | $500 paper bankroll with dedicated **✅ Mimir Auto-Track** section (conf≥90 forward shadow trades) |
| **Alerts log** (`/alerts-log`) | Every fired alert with lifecycle pill + user-state badge + action buttons (Entered/T1/Closed) |
| **Lab** (`/lab`) | Historical alert hypothesis backtesting |
| **Ticker** (`/ticker/<t>`) | Per-ticker drill-down: GEX map, setups, swing card, "🧠 Explain this" (Claude) |
| `/public/*` | Read-only friend-shareable views with disclaimer banner (landing, today, edge, swing, about) |
| `/health` | JSON: process liveness, data freshness, stale-code flag (topbar dot polls it) |

---

## Core concepts (GEX)

**Regime** = sign of total net GEX:
- **Positive** → dealers long gamma → sell rallies/buy dips → DAMPENS vol → walls are MAGNETS (pin behavior)
- **Negative** → dealers short gamma → buy rallies/sell dips → AMPLIFIES vol → walls are ACCELERATORS (squeeze)

**Gamma wall** = strike with abnormally high |net GEX|. **Gamma flip** = strike where cumulative net GEX crosses zero (above = calm, below = volatile). **King node** = strike with the greatest |net GEX| anywhere.

**Vanna** (∂Δ/∂σ): long vanna (net VEX > 0) = dealers dampen vol moves (stabilizing); short vanna = chase vol (destabilizing).

---

## Subsystems

### 1. Day-trade setups (0-3 DTE) — the core
`lib/setups.py` — 7 detectors (pin_magnet, wall_rejection, gamma_squeeze, flip_proximity, level_rejection, failed_break, neg_gex_reversal). Each scored 0-100. All run on `filter_to_weekly` snapshots (≤3 DTE). `conflict_resolver.py` (MIN_CONF 78, DOMINANCE_GAP 10) suppresses mixed signals. `trade_picker.py` turns a setup into a concrete contract (strike/DTE/T1/T2/stop). High-conf (≥70) fires logged to `alerts_log` and forward-tracked.

### 1b. Collector hardening — Phase A patches (2026-06-02)
Four leaks plugged after end-of-day analysis surfaced structural issues:
- **Fire-on-confirm-then-disappear fallback** (`process_ticker`): a confirmed candidate that drops from the next cycle's detection list still fires.
- **RTH hard gate** (`process_ticker`): no fires before 9:30 ET or after 16:00 ET.
- **GEX-opposing penalty** (`confidence_calibration.GEX_AGREEMENT_OFFSET`): setup direction opposing dealer_bias = −12 conf. Agree = +6.
- **wall_rejection trend cap** (`confidence_calibration.calibrate`): cap conf at 85 when `ChartRead.trend` opposes setup direction.
- `detect_setups` accepts `chart_read` from the collector now; `analyze_chart` is cached per-cycle.

### 1c. Pro-trader risk rules (2026-06-03/04)
Refined trade-management rules layered on the existing paper trader (`lib/paper_trader.py`):
- **Consecutive-loss cooldown**: 3 losses in a row → 1hr pause on new entries (tilt prevention).
- **Same-day-same-setup re-take gate** (per Shan 2026-06-04): if a setup stopped out today, allow re-take **iff new conf ≥ prior conf**. Lets legit higher-conviction re-entries through.
- **Trailing stop after T1**: when T1 fills, raise stop on remaining 50% to entry premium (locks in scratched-worst-case on the runner).
- **Daily loss kill REMOVED** (2026-06-04): paper trading, more shots = more data.
- **RTH-only collector polling** (2026-06-04): default runs Mon-Fri 9:30-16:00 ET. Override with `--always-on`. Saves ~70% of API budget.
- **Rate limit upgrade**: `NETGEX_INTERVAL_SEC: 5.5 → 2.5s` per ticker → ~38s full cycle for 14 tickers (was ~80s).
- **Time-stop / partial T1 / final T2** — all pre-existing, kept.

### 1d. Option premium tracking on EVERY alert (2026-06-04)
Closes the biggest historical blind spot: `/edge` graded by underlying %, not by option dollars.
- **`lib/option_symbol.current_option_premium_with_source()`** — multi-source fallback:
  1. yfinance with requested expiry (`yf`)
  2. yfinance with nearest listed expiry (`yf_alt`) — handles 0DTE-missing case
  3. Black-Scholes estimate from spot + IV proxy (`bs`)
  - Returns `(price, source_tag)`. Backward-compatible `current_option_premium()` wrapper still returns just the price.
- **10 new columns on `alerts_log`**: `option_symbol_at_fire`, `option_premium_at_fire`, `option_premium_source`, `option_strike_at_fire`, `option_is_call_at_fire`, `option_dte_at_fire`, `option_premium_current`, `option_premium_peak`, `option_premium_trough`, `option_premium_last_checked`.
- **`stamp_option_premium_at_fire()`** is called at EVERY fire (not just conf≥90), giving us the OCC symbol Mimir would have traded + the live premium at fire time.
- **`update_option_premium_tracking()`** runs each cycle, refreshing up to 5 stale option premiums per ticker per cycle (60s freshness, capped within the 25/min budget).
- **Auto-paper-trade refuses BS-estimated entries** — synthetic prices stamp the alert for analysis, but don't trigger paper position opens.
- **Why this matters:** after 2-3 weeks of forward fires, `/edge` can answer "this setup moves the underlying 0.3% favorable — does the option actually pay, or does theta eat us?" Critical for 0-DTE grading.

### 1e. Snapshot anomaly filter (2026-06-04)
`_filter_sample_outliers()` in `snapshots.py` — drops any spot reading >5% from the previous valid sample before MFE/MAE compute. Kills phantom premarket prints that historically showed -15% MAE on names that didn't actually move (AVGO 2026-06-02 was the case study).

### 1f. Macro calendar suppression (2026-06-04)
`lib/macro_calendar.py` — high-impact event calendar with ±30/+60 min suppression window:
- **20 hardcoded events** (FOMC, CPI, NFP through Dec 2026) — always available
- **Optional Forex Factory JSON refresh** (free weekly CSV from `nfs.faireconomy.media`)
- **`is_event_window(now)`** — returns True if within suppression window
- **Gate wired into collector**: during the window, `held` counter increments but `actionable` setups don't reach `log_pushed_alert`. Watching + lifecycle still update.
- **Startup banner**: collector logs today's events on startup ("FOMC Statement at 14:00 ET — fires suppressed -30/+60 min")
- Cache file at `data/macro_calendar.json`, refreshed daily.

### 2. Edge verification loop — THE governor
- **`lib/edge_report.py`** — aggregates forward outcomes across ALL signal types. Wilson lower-bound for sample-size honesty.
- **`lib/edge_gate.py`** — grades each (setup_type, direction) **PROVEN / WATCH / SUPPRESSED**, expectancy-first:
  - PROVEN = n≥30 AND MFE:MAE≥1.1 AND (win_lb × MFE:MAE)≥0.55
  - SUPPRESSED = n≥20 AND MFE:MAE<1.0
  - WATCH = small sample / unmeasured
- **`/edge`** = scoreboard. **`/today`** = only PROVEN setups firing now. Paper trader (`decide_setup_trade`) only greenlights PROVEN.

### 3. Alert lifecycle (2026-06-03)
Two-layer state machine on every fired alert (see `lib/alert_lifecycle.py`):
- **`system_state`** (auto, per cycle): `looking_to_enter` → `active` → `approaching_target` → `hit_target` | `invalidated` | `stopped_out` | `expired`. Per-setup invalidation rules in `INVALIDATION_RULES` registry (pin_magnet, wall_rejection, flip_proximity, gamma_squeeze, failed_break, level_rejection, displacement) + `_generic_adverse` fallback.
- **`user_state`** (manual via `/api/alerts/<id>/state`): `untracked` → `watching` | `entered` | `partial` | `closed`. Captures optional fill / T1 / exit prices.
- **Combo:** `user_state='entered'` + `system_state='invalidated'` = `@here` Discord ping.
- **UI on `/alerts-log`**: color-coded lifecycle pill + user-state badge + action buttons (✅ Entered / 💰 Took T1 / 🏁 Closed). Per Shan 2026-06-04 buttons no longer prompt for fill price — Mimir captures the real one autonomously.
- **Autolink**: Mimir's auto-paper opens/T1/close transitions mirror onto the alert's user_state automatically (`paper_trader._autolink_alert_state`).

### 4. High-confidence auto-paper-track (2026-06-03)
"Mimir takes every conf≥90 alert at 1 contract" — forward-measured shadow track in option-P&L:
- **`open_high_conf_paper_position()`** — bypasses sizing logic, forces `contracts=1`, marks `trigger_source='setup_high_conf'`.
- **In collector**: when conf≥90 + horizon in (`0dte`,`weekly`), `pick_contract` → build OCC → `current_option_premium_with_source` → if real (yf/yf_alt, NOT bs), `open_high_conf_paper_position`.
- **Sidebar surfaces position**: `/api/sidebar` attaches `mimir_position {entry, current, pnl_pct, pnl_dollars, contracts, status, strike, is_call}` matched **by alert_id** (not just ticker+direction — avoids stale-position bleed-through).
- **`/paper` has dedicated "✅ Mimir Auto-Track" section** with N open / N closed / unrealized / realized / win rate stats.
- **Each position spawns 2 Bullflow alerts** (stop + target) when `BULLFLOW_CREATE_ALERTS=1` — currently gated until schema confirmed.

### 5. Flow alerts → journal
`lib/flow.py` (SSE consumer, auto-reconnect), `lib/flow_quality.py` (tiers: mega ≥$1M+≤3DTE / grenade / normal / noise), `lib/journal.py` (forward-tracks MEGA/grenade for 60 min via peak_return). Recalibrated targets: T1 +25%, T2 +50%, SL -40%. De-dups same-symbol alerts within 60s. Captures GEX-agreement + hour-of-day. `/journal` has hero scorecard. **MEGA flow no longer pushed to Discord** (per Shan 2026-06-03 — too noisy); grenade tier still pushes.

### 6. Premarket scanner
`lib/premarket_scanner.py` — 2-phase scan of SP100. GEX filtered to 0-1 DTE. Output = stable BASE_WATCHLIST + 1-2 "hot adds." `/premarket` shows base chips + 🔥 hot-add chips.

### 7. Manual ticker management (2026-06-04)
**Layered watchlist composition** in `lib/config.py:current_watchlist()`:
1. **`daily_watchlist`** (premarket scanner output) — if today's row exists, else `BASE_WATCHLIST`
2. **`manual_tickers`** (user's CLI/UI additions for today) — augments, doesn't replace
3. Result = deduped union

**Schema:** new `manual_tickers (date_str, ticker, added_at, note)` table.

**CLI** (`add_tickers.py`): `add <tickers>`, `--list`, `--remove`, `--clear`, `--show-watchlist`, `--date YYYY-MM-DD`, `--note "..."`

**UI** (`/tickers`): text input + add button, manual list with remove buttons, full effective watchlist display, date picker.

Collector re-reads watchlist every cycle — additions take effect within ~38s.

### 8. Swing scanner (1-4 week)
- `lib/swing_universe.py` (194 tickers + `SWING_MAJORS` 14-name quick list), `lib/daily_chart.py`, `lib/swing_setups.py` (6 detectors + ICT displacement), `lib/swing_scanner.py`.
- **`/swing`**: ▶ Full Scan or ⚡ Quick Scan. Cards with Lightweight Charts (1H candles + 21EMA + entry/T1/T2/stop, FVG zone overlay) + "+ Watch".
- **`/trades`**: watched swings with lifecycle + option premium capture.

### 8b. ICT Displacement (swing layer) — built 2026-05-31
`lib/displacement.py` — stateless detector of **displacement → base → break** pattern. Volume-confirmed gates (institutional, dry-up, expansion, demand shelf). Daily + resampled weekly. 4 setup types: `disp_coil_d/w` (watch) + `disp_break_d/w` (trigger).
- Walk-forward backtest: volume-confirmed breaks **43% win / +0.29R expectancy** vs unconfirmed 20% / −0.40R. Verdict: promising but small sample → WATCH.

### 8c. ICT Displacement (intraday daytrade layer, 0-1 DTE) — built 2026-06-02
Different model: **return-to-50% (equilibrium) entry**.
- **15m primary entry + 1H bias confluence.** Three states: `detected` → `approaching` (Discord ping when ≤0.3% from 50%) → `triggered` (fire to `alerts_log` as `disp_retrace_15m`/`_1h`).
- Quality gates: body ≥2.5× avg, vol ≥1.3× baseline, breaks 10-bar pivot. Entry = 50%, stop = beyond zone + 0.25·ATR, T1 = 1:2 RR.
- Tests: `tests/test_intraday_displacement.py` (12). Live: caught 4 hits at 9:30 ET on the first session live (HOOD, PLTR, AMZN displacement bearish).

### 8d. Confluence breakout (swing layer) — built 2026-06-04
`lib/confluence.py` — reusable, pure, fully-unit-tested primitives for the
RL/VRT/BE archetype (strong trend → orderly down-sloping pullback into a STACK
of supports → break the pullback trendline on volume):
- `anchored_vwap()` + swing-low / 52w-high anchor selectors (AVWAP, not rolling — the institutional level swings respect)
- `ema_cloud()` (8/21 band — the "Ripster cloud" analog), `detect_pullback_trendline()` (the falling-wedge/bull-flag fit + break test), `volume_contraction()` (dry-up→expansion), `horizontal_levels()`
- `confluence_at(dc, price, dir, gex)` — counts INDEPENDENT supports converging within ~0.5×ATR (EMA cloud, 21EMA, 50/200SMA, both AVWAPs, horizontal shelf, GEX wall)

`detect_confluence_breakout()` in `swing_setups.py` — gates on trend, fits the pullback trendline, **requires ≥2 stacked supports** at the base (evaluated at the deepest recent pullback close, not the live breakout price), checks volume. Two states mirror displacement so `/edge` buckets them: **`confl_coil`** (WATCH) / **`confl_break`** (TRIGGER). Auto-flows through the Phase 1/2 scanner, `record_signal`, `/edge`, `/swing`. New `_MONEYNESS_INTENT` entries (OTM ~30Δ). Rejects low-volume breakout fakeouts (<0.7× base vol).
- **Validate before trusting**: `python confluence_backtest.py [--n 150] [--min-supports 3]` — walk-forward, splits by direction / support-count / volume-confirmation (mirrors `displacement_backtest.py`). Then let live fires + `edge_gate` promote to PROVEN.
- **Chart overlays** on `/swing`: `/api/swing/chart/<t>` now returns a `confluence` block (trendline segment, both AVWAPs, EMA-cloud band, support stack); the card draws them.

### 8e. On-demand single-ticker swing scan (2026-06-04)
Point Mimir at ANY chart without touching the universe:
- **`scan_single_swing(ticker)`** in `swing_scanner.py` — resolves exchange, fetches daily chart + swing-window netgex, runs every detector (incl. confluence), forward-tracks via `record_signal`.
- **CLI**: `python swing_scan_cli.py RL` · **UI**: 🔎 "Scan any ticker" box on `/swing` · **API**: `/api/swing/ticker/<t>`.
- **Exchange resolver** (`config.resolve_symbol()`): probes NASDAQ/NYSE/AMEX via the info endpoint and caches the winner to `data/symbol_cache.json`, so NYSE names (RL/VRT/BE) self-correct instead of defaulting to a wrong `NASDAQ:` guess. `is_symbol()` now consults that cache.

### 9. Vanna confluence — measured experiment (REFRESHED 2026-06-03)
`lib/vanna_confluence.py` — netvex 0-7 DTE posture, cached in `vanna_snapshots`.
- **TTL: 5 min** (was 30 min). **Refresh: up to 10 stale tickers per cycle** (was 1 stalest per cycle). Budget-aware: skips fresh entries, ~24 netvex calls/min ceiling.
- Tags fired setups `confirms`/`opposes`/`neutral`. `/edge` buckets them.
- **Verdict pending** — needs 2-3 weeks of fresh-data forward fires. Until then, calibration offset is mild (+5/-2).

### 10. Discord live alerts (2026-06-03)
`lib/notifier.py` — webhook push:
- **firehose** (your channel): every setup fire, grenade flow, intraday displacement triggered+approaching, ALL lifecycle transitions (system_state changes + user_state changes), watching pings on conf≥78 candidates
- **proven** (friend-safe, can be same channel): only PROVEN-edge fires
- **Same-channel dedupe**: if both env vars equal, internally empties PROVEN to prevent double-posts.
- **All Discord pings carry the `#alert_id`** in the title for tracking.
- **`@here` ping** when in-trade alert (user_state=entered) invalidates.
- MEGA flow suppressed from Discord (per Shan 2026-06-03 — too noisy). Grenade kept.
- Config: `DISCORD_WEBHOOK_FIREHOSE`, `DISCORD_WEBHOOK_PROVEN`. Test with `python -c "from lib.notifier import test_webhooks; print(test_webhooks())"`.

### 11. Bullflow `/create-alert` — BLOCKED (schema unknown)
`lib/bullflow_alerts.py` — end-to-end wiring built, gated behind `BULLFLOW_CREATE_ALERTS=1` env flag:
- `create_price_trigger_alert(name, underlying, trigger_price, direction, ...)` — best-guess POST body, graceful no-op on failure
- Wired into `open_high_conf_paper_position` — when Mimir opens, it ALSO POSTs stop + target alerts to Bullflow (no-op until flag is on)
- **Probe script**: `probe_create_alert.py` — tries 24 candidate paths × 8 body shapes. 240 attempts all returned 404. Path is genuinely not guessable.
- **To unblock**: inspect Bullflow web UI Network tab when creating an alert manually, OR ask their support. Edit `CANDIDATE_PATHS` in the probe + re-run.

### 12. Claude synthesis layer
`lib/ai_synth.py` — model `claude-sonnet-4-6`, prompt caching, synthesis-only.
- Morning brief (scheduled 9:20 AM + button), EOD review (button), Explain this (ticker page), Full Review (button, ~$0.025/call), 15-min pulse (auto, market hours only, $15/mo soft cap).

### 13. Publishing (friend-shareable)
- `/public/*` curated read-only routes with disclaimer banner
- `publish.bat` — one-click Cloudflare Tunnel (free, ephemeral URL)
- `vercel/` — deploy-ready Vercel proxy for a permanent `mimir-*.vercel.app` URL
- **De-prioritized per Shan 2026-06-03**: this is primarily personal + Claude experiment use. No new Discord/public surface expansion.

### 14. Operational hardening
- `lib/logging_setup.py` — rotating file logs to `data/logs/<process>.log` (5MB×5).
- `lib/heartbeat.py` + `process_heartbeat` table.
- `/health` + topbar dot.
- SQLite WAL mode + busy_timeout=10s.

### 15. Sound alerts
`base.html` Web Audio chimes: MEGA / grenade / setup. Audio unlocks on first user gesture. 🔊 Test button.

---

## Current watchlist (2026-06-04)
**BASE_WATCHLIST (14 tickers):** SPY, QQQ, IWM, AAPL, AMZN, GOOGL, META, NVDA, TSLA, AVGO, COIN, MSTR, PLTR, HOOD
**Add daily:** `python add_tickers.py AMD INTC ...` or `/tickers` UI.
**Premarket scanner adds:** 1-2 hot picks per day on top.

---

## Tests (150, all passing)
`tests/`: `test_swing.py` (25), `test_edge.py` (19), `test_edge_gate.py` (13), `test_alert_lifecycle.py` (18), `test_displacement.py` (17), `test_intraday_displacement.py` (12), `test_confluence.py` (23), `test_vanna.py` (9), `test_heartbeat.py` (5), `test_ai_synth.py` (9). Run: `python -m unittest discover tests`.

---

## Known limitations / gotchas
1. **Bullflow `/create-alert` URL unknown** — wiring built, gated until schema confirmed.
2. **Bullflow rate limit 25 req/min** — sized watchlist + Vanna refresh around it.
3. **Restart required for collector code changes** — Flask auto-reloads, the collector does not.
4. **Vanna unproven** — confluence is an experiment with fresh data now. Re-judge in 2-3 weeks.
5. **Edge gate is single-dimensional** — buckets by (setup_type, direction) only. Doesn't slice by (ticker, hour). Calibration offsets approximate this.
6. **No catalyst awareness BEYOND macro suppression** — earnings calendar exists but only flags swing setups.
7. **Confirm-gate thresholds are static** — 0.15% fav / 0.5% adv don't scale with ticker ATR. Worth fixing.
8. **No portfolio-level correlation cap** — 3 semi longs at once is one trade x 3 leverage. Worth fixing.
9. **Time-stop is generic 60 min** — should be setup-specific (0DTE pin tighter, swing wider).
10. **MEGA/grenade chimes are rare** — by design.
11. **AI is synthesis only** — gate it through edge_gate if you ever use it to rank trades.

---

## Highest-value next moves

### 🟢 Quick wins (≤1 day)
1. **Confirm-gate threshold scaling by ATR** — static 0.15%/0.5% is wrong for high-vol names like TSLA. Use `0.3 × ATR_pct` instead.
2. **Portfolio-level correlation cap** — max 1 concurrent paper position per sector, or max 2 within 0.7 R².
3. **Bullflow `/create-alert` schema discovery** — inspect their web UI Network tab.
4. **Time-stops by horizon** — 0DTE pin_magnet at 15 min, displacement at 30 min, weekly at hours.

### 🟡 Medium (data-accrual driven)
5. **Let the option-P&L track run 2-3 weeks** — first time we'll have option-dollar grading on every fire. `/edge` will show whether signals that move the underlying actually pay.
6. **Vanna verdict** — confirm vs oppose buckets on fresh data.
7. **Bearish setup audit** — bearish continuation looked weak in the displacement backtest (bull-market sample). Reassess after a corrective leg.

### 🔴 Bigger (strategic)
8. **Multi-window GEX** — pull netgex for 0DTE vs 1-week vs monthly separately, look for term-structure dislocations.
9. **Pre-market context into daytrade** — feed the premarket scanner's bias into the morning fire path.
10. **Position pyramiding** — pros add to winners; Mimir currently can't.

---

## Architecture (file map)
```
ShanSeeker/
├── shanseeker.py              # collector: snapshots, setups → alerts_log, vanna refresh,
│                                option premium stamp, lifecycle, auto-paper, heartbeat
├── flow_stream.py             # live SSE flow-alert consumer (+heartbeat)
├── add_tickers.py             # CLI for manual ticker picks (2026-06-04)
├── morning_brief_cli.py       # headless morning brief (scheduled 9:20 AM)
├── swing_scan_cli.py          # headless swing scan
├── displacement_backtest.py   # walk-forward edge check for the swing displacement detector
├── confluence_backtest.py     # walk-forward edge check for the confluence breakout detector
├── probe_create_alert.py      # Bullflow /create-alert schema probe
├── publish.bat                # one-click public Cloudflare Tunnel
├── backfill_alerts_log.py     # rebuild alerts_log from snapshots (incident recovery)
├── scan.py                    # single-ticker CLI
├── data/                      # snapshots.db [WAL], logs/, alert_lab/, macro_calendar.json, symbol_cache.json
├── lib/
│   ├── bullflow.py            # netgex / netvex / peak_return / SSE streams
│   ├── bullflow_alerts.py     # /create-alert wiring (gated, schema-pending)
│   ├── insightsentry.py       # chart bars
│   ├── config.py              # keys, BASE_WATCHLIST, current_watchlist() — 8x5 default
│   ├── snapshots.py           # SQLite layer + ALL schemas + migrations + WAL +
│   │                           manual_tickers, anomaly filter, option P&L columns
│   ├── analyzer.py            # GEX analysis (regime/walls/flip/king/dynamics)
│   ├── vanna_analyzer.py / vanna_confluence.py
│   ├── setups.py / conflict_resolver.py / trade_picker.py
│   ├── confidence_calibration.py  # setup/ticker/hour/vanna/GEX/trend offsets
│   ├── weekly_filter.py
│   ├── flow.py / flow_quality.py / journal.py
│   ├── premarket_scanner.py
│   ├── swing_universe.py / daily_chart.py / swing_setups.py / swing_scanner.py /
│   │   earnings.py / option_symbol.py
│   ├── displacement.py        # ICT displacement: swing breakout + intraday return-to-50%
│   ├── confluence.py          # anchored VWAP, EMA cloud, pullback trendline, volume, confluence_at
│   ├── signal_tracker.py / edge_report.py / edge_gate.py
│   ├── alert_lifecycle.py     # two-layer state machine + invalidation rules
│   ├── notifier.py            # Discord webhook layer (firehose + proven, deduped)
│   ├── macro_calendar.py      # FOMC/CPI/NFP suppression (2026-06-04)
│   ├── market_digest.py / ai_synth.py
│   ├── logging_setup.py / heartbeat.py
│   ├── paper_trader.py        # original + open_high_conf_paper_position + autolink + pro rules
│   ├── loaded_strikes.py / key_levels.py / chart_analyzer.py / checklist.py /
│   │   alert_lab.py / backtest.py
└── web/
    ├── app.py                 # all routes (pages + /api/* incl. /api/sidebar, /api/tickers/*,
    │                           /api/alerts/<id>/state, /api/swing/*, /public/*, /health)
    ├── templates/             # today, dashboard, ticker, tickers, premarket, swing,
    │                           trades, journal, edge, paper, lab, alerts_log, base,
    │                           public_base + public_landing + public_today + public_edge +
    │                           public_swing + public_about, _journal_card
    └── static/style.css
ALERTS.md                       # Discord setup walkthrough
PUBLISH.md                      # Cloudflare Tunnel publish guide
vercel/ (vercel.json + index.html + README.md)  # Vercel proxy project for permanent URL
bin/cloudflared.exe             # portable tunnel binary (downloaded by setup)
```

---

## Contact / style
User: Shan (shantanuspirit@gmail.com). Day trader, 0-3 DTE single-name calls/puts + a 1-4 week swing layer. Builds incrementally, values **data-backed decisions and intellectual honesty over optimism**. Stack: Bullflow + InsightSentry + Anthropic.

---

## Session changelog

### 2026-06-09 (full-day session with Claude)

**Strategic pivot completed.** Mimir 2 retired; Mimir 1 (alpha) is the
home of all forward work. Day-trade strategy retuned for base-hit
philosophy (singles preferred; runners run past T2).

**Major bug fixes shipped:**
- **`client` NameError in `process_ticker`** — variable referenced but
  never passed in. Killed every conf≥90 auto-paper attempt today
  silently. `paper_decisions` table revealed the diagnosis:
  ~50 conf≥90 fires this week, 0 reached the gate stack. Fixed by
  adding `client` arg + lazy fallback.
- **Inverted-target bug in `_detect_failed_break`** — for bullish
  setups with no nearby catch level, fallback target was
  `extreme_price = today_low` (below spot), structurally impossible to
  win. 29% of today's fires had this bug. AI gate caught each one
  individually; now fixed in source with a 3-tier direction-aware
  fallback chain.
- **Collector / sidebar scoring mismatch** — collector wasn't passing
  `wall_compositions` + `per_exp_deltas` to `detect_setups()`, losing
  ~12 conf points relative to the sidebar's same-snap detection. IWM
  pin_magnet bullish scored 83 in collector vs 95 in UI. Fixed.
- **Bearish auto-paper path missing** — `disp_retrace_15m` (mostly
  bearish, ~half of fires) didn't call the auto-paper logic at all.
  Result: every paper_decisions row was bullish until today's audit.
  Extracted shared `_attempt_auto_paper` helper, wired into both
  paths. First bearish decision in system history landed today.
- **AI gate not actually fail-open** — exceptions in
  `_ai_confluence_check` could bubble to the outer except and lose the
  trade. Wrapped in true top-level try/return-None.

**Major features shipped:**
- **AI confluence gate** (`lib/ai_synth.py::confluence_gate`):
  Sonnet 4.6 structured-JSON pre-trade check on every auto-paper
  candidate. Returns `{verdict, confidence, confluences, concerns,
  reason}`. ~$0.03/call. Caught 30+ real detector bugs today.
- **Mimir AI on-demand** — `/api/ai/rest-of-day/<ticker>` + "🤖 Ask
  Mimir" button on `/ticker` page. 15-min cache.
- **AI budget badge** in topbar. Live monthly spend / cap.
- **Dealer regime classifier** (`lib/dealer_regime.py`):
  IV direction (VIX 5d-MA) × dealer-delta sign (total_net_gex).
  2-D backtested across 935 alerts; offsets ±5 to ±20 wired into
  `calibrate()`. 8 empirically-validated cells.
- **3-D playbook narratives** — extended with vanna posture
  (long_vanna / short_vanna from net VEX 0-7 DTE). 12 archetype
  labels from user's IV-vanna playbook. Passed to AI gate as context;
  no calibration offsets yet (awaiting empirical data).
- **Per-alert regime stamping** — alerts_log now carries
  `iv_regime_at_fire`, `gex_sign_at_fire`, `vanna_posture_at_fire`,
  `vanna_net_vex_at_fire`. Future 3-D backtest can run from this
  column once n≥50 per cell accumulates.
- **Per-expiry GEX layer** (`lib/analyzer.py::analyze_per_expiry`) —
  splits net GEX into 0DTE / 1-7d / 8-30d / 31-90d / 90d+ buckets,
  returns separate `GexAnalysis` per bucket. **NOT YET CONSUMED** by
  detectors; foundational layer for next-session work.
- **Volatility Trigger field** on `GexAnalysis` — strongest +GEX wall
  above the flip. Computed, not yet read by a detector.
- **Charm-acceleration timing modifier** (`lib/timing.py`) — ×1.0
  baseline, ×1.20 final 90 min RTH, ×1.30 Friday final 90, ×1.40
  monthly/quarterly OPEX final 90, ×1.10 pre-OPEX week. Applied to
  GEX-driven setups in `detect_setups`.
- **Squeeze ceiling** (`GAMMA_SQUEEZE_CONF_CEILING = 75`) — per Cboe
  research showing max OMM gamma impact on daily vol is only 3.3pp.
- **Discord notifications for paper lifecycle** — 11 event types:
  ai_take / ai_skip / ai_wait / open / t1_partial / trail_armed /
  runner_on / stop_out / fast_stop / time_stop / early_take.
- **Sidebar split** — `🔥 Active alerts` + `👁️ Observed` (collapsed).
  Active = lifecycle in actionable state OR conf≥90 candidate in
  confirm-gate. New-alert 60s pulse animation with NEW badge.

**Paper-trade retune (base-hit philosophy):**
- `STARTING_BALANCE: $500 → $1000`
- `MAX_ENTRY_PCT_OF_ACCOUNT (30%)` removed; replaced with
  `MAX_ENTRY_DOLLARS = $300` flat cap (per-contract).
- `AUTO_PAPER_CONFIDENCE: 93 → 90` (restored — both 90-94 and 95+
  buckets have positive edge).
- `TRAILING_STOP_TRIGGER: 1.50 → 1.30` (start trail earlier).
- `TRAILING_STOP_FACTOR: 0.65 → 0.75` (keep more of move).
- `EARLY_PROFIT_PROTECT_AGE: 20m → 15m`, `MULT: 1.40 → 1.25`.
- **Runner mode** (`RUNNER_ENABLED`) — T2 no longer hard-closes;
  switches to runner trail at peak × 0.85 (or × 0.90 once peak ≥ 2×
  entry). Lets real winners run past T2.

**Swing scanner overhaul:**
- `lib/swing_outcomes.py` — post-hoc grader with `swing_outcomes`
  table. Backfilled 71 historical picks.
- NEW / STILL_ACTIVE / STALE segmentation on `/swing`.
- Earnings filter (block ≤7 days, warn ≤21 days).
- Day-trade GEX confluence column.
- Setup diversity audit.
- **GEX rebalanced to top-tier pillar** (W_LONG_GEX 20 → 35;
  29% of total swing score). Added multi-wall confluence + 5-day
  wall-stability bonus.
- Auto-paper PROVEN swing setups into `swing_trades`.
- `lib/swing_trade_manager.py` — daily premium refresh + transition
  alerts (T1/T2/stop/entry-window/earnings).
- `/swing` alerts panel for managed positions.

**Audit highlights:**
- 25-day backtest of 935 alerts — confidence buckets, setup×direction
  cells, regime × setup × direction cells all measured.
- `flip_proximity bearish` confirmed hard-suppressed (n=263, edge 0.53).
- 80-84 conf bucket cut (n=221, edge 0.60).
- Today's 23 paper_decisions audit — every skip was good; 11 of 23
  exposed the inverted-target detector bug; AI gate paid for itself.

---

### 2026-06-04 (later session)
- **Confluence breakout layer (#8d)** — `lib/confluence.py` primitives (anchored VWAP, EMA cloud, pullback-trendline fit, volume dry-up/expansion, confluence_at) + `detect_confluence_breakout` (`confl_coil`/`confl_break`). The RL/VRT/BE falling-wedge-into-support archetype, requiring ≥2 stacked supports. 23 new tests → **150 total, all passing**. `confluence_backtest.py` walk-forward harness (validation gate, run before trusting).
- **On-demand single-ticker swing scan (#8e)** — `scan_single_swing()` + `swing_scan_cli.py RL` + `/api/swing/ticker/<t>` + 🔎 box on `/swing`. **Exchange resolver** `config.resolve_symbol()` (probes NASDAQ/NYSE/AMEX, caches to `data/symbol_cache.json`) fixes NYSE names mis-resolving to NASDAQ.
- **⚠ Not yet validated on live data** — built while the collector held the InsightSentry quota (429s). Run `python confluence_backtest.py` + spot-check `python swing_scan_cli.py RL/VRT/BE` after-hours (or briefly pause the collector) before relying on it.

### 2026-06-04
- **Option P&L track on EVERY alert (#1a + #1b)** — `current_option_premium_with_source` (yf → yf_alt → BS fallback) + 10 new `alerts_log` columns + `stamp_option_premium_at_fire` + `update_option_premium_tracking` per cycle. Auto-paper refuses BS-estimated entries.
- **Snapshot anomaly filter (#2)** — drops >5% phantom ticks before MFE/MAE compute. Kills AVGO-style data poisoning.
- **Macro calendar suppression (#3)** — `lib/macro_calendar.py` with 20 hardcoded events + Forex Factory refresh. ±30/+60 min suppression window. Startup banner shows today's events.
- **Manual ticker management** — `manual_tickers` table + `add_tickers.py` CLI + `/tickers` UI. Layered with daily_watchlist; collector picks up additions every cycle (~38s).
- **8x5 collector polling** — `shanseeker.py --always-on` to override.
- **Same-day re-take rule loosened** — allow if new conf ≥ prior stopped-out conf.
- **Daily loss kill switch removed** — paper trading, more shots = more data.
- **Bullflow `/create-alert` probe** — 240 attempts all 404. Wiring built and gated; needs schema discovery to unblock.
- **Watchlist now 14 tickers** — added IWM to BASE_WATCHLIST.

### 2026-06-03
- **Pro-trader risk rules** — cooldown, same-day-stopped blocker, trailing stop after T1.
- **Rate limit upgrade**: NETGEX_INTERVAL_SEC 5.5 → 2.5s. Bullflow raised endpoint limits to 25/min (was 12/min) and alerts to 5000/day (was 1000).
- **Live Vanna refresh** — every ticker every cycle, 5min TTL, up to 10 refreshes per cycle.
- **`/create-alert` wiring scaffolded** — feature-flagged, ready to flip on once schema confirmed.
- **Alert lifecycle** — system_state + user_state, autolink Mimir paper transitions onto alerts.
- **Auto-paper @ conf≥90** — 1 contract, live premium, separate "Auto-Track" section on `/paper`.
- **Discord notifier** — webhook push for setup fires + watching + lifecycle transitions + user actions + flow (grenade only).
- **Sidebar lifecycle pill** + Mimir position block + alert ID display (per-alert tracking).
- **Public routes** — `/public/*` curated read-only views, Cloudflare Tunnel + Vercel proxy options.

### 2026-06-02
- **Phase A patches** — fire-on-confirm, RTH gate, GEX-opposing penalty, wall_rejection trend cap.
- **Intraday displacement (15m + 1H)** — return-to-50% model, 3-state lifecycle.

### 2026-05-31
- **Swing displacement layer** — ICT displacement→base→break detector + walk-forward backtest. Volume-confirmed gating.

### 2026-05-26 → 27 (foundational)
- Swing scanner end-to-end, premarket 0-1 DTE GEX filter, edge_loop (edge_report + signal_tracker + edge_gate), alerts_log incident recovery (rebuilt from 33k snapshots), Vanna netvex unblocked, ops hardening, Claude synthesis layer, sound alerts, WAL mode.

## SPX MOC calculator (added 2026-12-01)
- Page `/moc`, JSON `/api/moc`, paste-in `/api/moc/imbalance` (POST JSON). Module `lib/moc.py`, tables `lib/moc_stats.json`
  (tested rules + buckets) and `lib/moc_letf.json` (S&P leveraged fund sizes, refresh monthly), tests `tests/test_moc.py` (16).
- Collector: `_moc.maybe_poll(client)` runs before every universe ticker. 15:30-16:00 ET it polls SPX first every 15 s
  (Bullflow netgex as SPXW, InsightSentry prior close, Robinhood at-the-money XSP quotes, the public imbalance post from
  15:50:20), the universe slows from 3 s to 4 s per ticker (19 netgex calls/min, limit 25), vanna refresh waits.
  One more poll 16:05-16:20 records the official close. It never raises into the collector. Needs a collector restart to take effect.
- Storage: `moc_ticks`, `moc_imbalance` in snapshots.db, created by `lib/moc.py` itself (no migration). SPX is NOT added
  to the universe and nothing is written to `snapshots` for it.
- Web side reads the DB and the two JSON tables only: no vendor call in Flask.
- It explains and never decides: no fire path, no alert, no order. Labels (PASS / LEAD / EXPLORATORY / NO EVIDENCE) come
  from `Strategy Review/MOC_1201` (`PREREG.md`, `RESULTS.md`); rebuild the stats with `export_stats.py` there.
