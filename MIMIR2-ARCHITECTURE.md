# Mimir 2 — Architecture Spec (Phase 0)

> The clean re-architecture of Mimir. Status: **design**, no code yet.
> Approach locked 2026-06-05. This doc is the foundation — read before building.

---

## Why we're doing this

Mimir 1 works and encodes real, hard-won domain knowledge — but the *plumbing*
is tangled: a monolithic collector loop, a monolithic web app, scattered feed
sourcing with inline fallbacks, and one file holding every DB schema. The tangle
is why bugs hide (the silent option-stamping `debug`-except cost us a full red
day of data). We're rebuilding the plumbing **without throwing away the brain.**

**Non-negotiable principle:** preserve embedded knowledge. The detectors, the
edge governor, the GEX semantics, and the data-tuned calibration are the value.
We port them into clean seams; we do **not** re-derive them from blank files.

---

## Decisions locked (2026-06-05)

| Decision | Choice |
|---|---|
| **Approach** | Clean skeleton + deliberate **port**. Strangler migration. |
| **Location** | New sibling dir `Claude Projects\Mimir2\` with its own git repo. |
| **Stack** | **Python, modernized** — FastAPI (async, typed, WebSocket-native) for API/services. Server-rendered views with Jinja + **HTMX everywhere** (partial refresh, no JS framework). |
| **Daily view** | **Split workspaces: 0DTE vs Swing**, persistent mode toggle in the topbar. Nav + sidebar adapt to the active mode. |
| **v1 scope** | Full port of Mimir 1's pages, but I **prune as I go** — anything that doesn't earn its weight gets called out with a veto question to Shan before deletion. |
| **Old Mimir** | Keeps running on :5001 throughout the build; new Mimir on :5002. Cut over at parity. |
| **Data** | **Versioned by engine generation.** Legacy data tagged `alpha` (frozen, kept as historical context — collected under buggy code). New Mimir writes `beta`. Every tracked signal/outcome carries `engine_version`. `edge_gate` becomes version-aware: grades on `beta`, shows `alpha` as reference. |
| **WS budget** | MEGA gives 12 WS slots. Stream: **SPY, QQQ, IWM + 9 most-traded by recent flow premium** (likely NVDA, TSLA, AAPL, AMZN, META, GOOGL, AVGO, COIN, MSTR). Tail (HOOD, PLTR) stays on unlimited REST. |

---

## Target architecture (layers, strict dependency direction)

Dependencies point **downward only**. The domain core knows nothing about
HTTP, the DB, or which vendor the bars came from.

```
┌──────────────────────────────────────────────────────────────┐
│  app/        FastAPI — API routes + server-rendered pages       │  (delivery)
│              feed-status, /today, /swing, /edge, /paper, …      │
├──────────────────────────────────────────────────────────────┤
│  services/   Orchestration: collector service, swing scanner,   │  (use cases)
│              scheduler, notifier, paper engine                  │
├──────────────────────────────────────────────────────────────┤
│  domain/     PURE logic, no I/O: GEX analysis, detectors,       │  (the brain)
│              edge governor, calibration, lifecycle, scoring     │
├──────────────────────────────────────────────────────────────┤
│  data/       Repositories + models + migrations (engine_version │  (persistence)
│              aware). No raw SQL above this layer.               │
├──────────────────────────────────────────────────────────────┤
│  feeds/      DataProvider abstraction: InsightSentry (REST+WS), │  (integration)
│              Bullflow, yfinance. Quota/rate/health aware.       │
├──────────────────────────────────────────────────────────────┤
│  core/       Config (typed), logging, clock, errors, the bar/   │  (foundation)
│              snapshot value types shared everywhere             │
└──────────────────────────────────────────────────────────────┘
```

Proposed package (final dir name TBD — see Open Decisions):

```
mimir/
├── core/        config.py · logging.py · clock.py · types.py (Bar, Snapshot, …) · errors.py
├── feeds/       base.py (DataProvider protocol) · insightsentry_rest.py · insightsentry_ws.py
│                bullflow.py · yfinance_fallback.py · registry.py · health.py
├── data/        models.py · repositories/ · migrations/ · db.py
├── domain/      gex/ · detectors/ (daytrade + swing, shared primitives) · edge/ · calibration/
│                lifecycle.py · scoring.py · contracts.py (TradeIdea, etc.)
├── services/    collector.py · swing_scanner.py · paper_engine.py · notifier.py · scheduler.py
├── app/         main.py (FastAPI) · routers/ · templates/ · static/
└── tests/
```

---

## The piece that unlocks everything: the feed layer

The #1 source of tangle (and the MEGA WebSocket opportunity). One interface,
pluggable sources, health + quota as first-class.

```python
class DataProvider(Protocol):
    name: str
    def bars(self, symbol, timeframe, lookback) -> list[Bar]: ...      # REST
    async def stream_bars(self, symbols, timeframe) -> AsyncIterator[Bar]: ...  # WS
    def health(self) -> FeedHealth: ...        # ok | quota | warn | down (+ detail, reset)
```

- **InsightSentry**: REST **and** WebSocket (MEGA gives 12 WS symbols + unlimited
  REST + 80 req/min). The collector streams 5m bars over WS instead of polling —
  kills the REST burn that capped us, lowers latency.
- **Registry** picks the source per request, honors quota state, and **records
  health** (the topbar feed-status from Mimir 1 becomes a native output here, not
  a bolt-on).
- **yfinance** stays a *declared, visible* fallback behind a flag — never a silent
  substitution. Its status is always shown.
- **Quota awareness baked in**: a `quota_exceeded` response sets a typed block
  state with reset time; eligible calls route around it deterministically.

---

## Data model + engine versioning (`alpha` / `beta`)

- Every row in the **tracking** tables (`signals`, `signal_outcomes`, `alerts`,
  `paper_positions`) carries `engine_version TEXT` — `'alpha'` for migrated legacy
  data, `'beta'` for new Mimir.
- **Migration**: copy Mimir 1's `signal_outcomes` / `alerts_log` / edge history
  into the new schema tagged `alpha`. Operational tables (snapshots, candidates)
  start fresh.
- **edge_gate becomes version-aware**: it can grade on `beta` only, `alpha+beta`
  pooled, or weight `beta` higher. Default early on: **show both, gate on `beta`,
  display `alpha` as historical context** — because alpha was collected under code
  with known bugs (broken option-$ stamping, etc.), so it's a reference, not truth.
- This cleanly answers "do we trust old verdicts?" — no, but we don't lose them.

---

## Port inventory (old → new)

**PORT (lift-and-shift the proven brain, with its tests):**
- `analyzer.py` → `domain/gex/` (regime, walls, flip, king, vanna)
- `setups.py`, `swing_setups.py`, `displacement.py`, `confluence.py` → `domain/detectors/`
- `edge_report.py`, `edge_gate.py`, `signal_tracker.py` → `domain/edge/` (+ version-aware)
- `confidence_calibration.py` → `domain/calibration/` (offsets are data-tuned — keep)
- `option_symbol.py` (OCC + BS + premium fallback), `weekly_filter.py`, `trade_picker.py`
- `flow_quality.py`, `macro_calendar.py`, `earnings.py`
- `displacement_backtest.py`, `confluence_backtest.py` → `tests/backtests/`
- The **philosophy**: measured-edge gating, two-layer lifecycle, option-$ grading

**REBUILD (wrong abstraction / tangled):**
- `shanseeker.py` → `services/collector.py` — staged pipeline, WS-first, per-stage
  error handling, no silent excepts (every failure logs at the right level)
- `snapshots.py` → `data/` — models + repositories + real migrations
- feed sourcing (IS/Bullflow/yf scattered) → `feeds/` (the DataProvider layer)
- `web/app.py` monolith → `app/routers/` blueprints, API ≠ pages
- `config.py` coupling → `core/config.py` typed settings
- day-trade vs swing parallel machinery → shared `domain/detectors` primitives

**RETHINK (concept good, implementation can improve):**
- paper trader (two tracks) → `services/paper_engine.py`
- notifier/Discord → `services/notifier.py` (event-driven)
- AI synth layer → `services/` (clearly gated through edge_gate per the rule)

---

## Phased plan (strangler — old stays live throughout)

- **Phase 0 — this doc.** Architecture + interfaces + port list + data design. ← we are here
- **Phase 1 — Skeleton**: package, `core/` (typed config, logging, types), `feeds/`
  DataProvider with InsightSentry REST+**WS** and health, `data/` layer + migrations.
  *Observability and feed-status are in from line one.*
- **Phase 2 — Port the domain core**: GEX + detectors + edge + calibration, with
  their existing tests moved over green. Mostly mechanical into clean seams.
- **Phase 3 — Collector service** on the new provider (WebSocket streaming of 5m).
- **Phase 4 — Web/API** as FastAPI routers + server-rendered views at parity with
  the pages you use most (Today, Swing, Edge, Paper, feed-status).
- **Phase 5 — Migrate `alpha` data, parallel-run, cut over**, retire Mimir 1.

---

## Open decisions (need Shan)

1. **Where does it live?** New sibling dir (`Claude Projects\Mimir2\`) or a fresh
   git repo? (Recommend: new dir + new git repo — clean history.)
2. **Name/port** for parallel-run (e.g., new on :5002 while old holds :5001).
3. **Views in v1**: which pages must reach parity first? (Recommend: Today, Swing,
   Edge, Paper, feed-status — the daily-driver set.)
4. **HTMX vs plain Jinja** for the server-rendered layer (both fine; HTMX gives the
   live-updating feel without a JS framework).
5. **WebSocket symbol budget**: 12 WS symbols < 14-name base watchlist — pick the
   12 to stream; tail stays on (now-unlimited) REST.

---

## What this buys us

- The **brain is preserved** (detectors, edge governor, calibration) — no re-learning.
- The **plumbing is clean**: no silent excepts, no monoliths, no scattered feeds.
- **WebSocket-first** collector ends the REST burn and lowers latency.
- **Feed health + quota** are native, not bolted on.
- **`alpha`/`beta` versioning** keeps history without trusting buggy-era data.
- Old Mimir keeps running the whole time — **zero downtime, cut over at parity.**
```
