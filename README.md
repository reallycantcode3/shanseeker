# ShanSeeker

UI/feature-experiment fork of **Mimir**. Same GEX + flow engine, polished UI, plus live quotes for any ticker.

> Mimir stays the production build (port 5000). ShanSeeker runs on **port 5001** so they can co-run on one machine.

---

## What's new vs Mimir

- **`lib/live_quote.py`** — `get_live_quote(ticker)` pulls the latest 1-minute close from InsightSentry. Sub-second cache (20s on price, 5min on prev close). Works for **any ticker** (watchlist or not).
- **`/api/quote/<ticker>`** — JSON: `{price, prev_close, change, change_pct, session, time_quality, age_seconds}`. Backs the live ticker-page header.
- **`/api/pulse`** — SPY/QQQ/IWM live quotes, polled every 5s.
- **Sticky topbar + live index pulse strip** — SPY/QQQ/IWM price + change always visible at the top.
- **Session + quality badge** in topbar — `PRE / RTH / POST / CLOSED` + `HIGH / MEDIUM / LOW` quality (from backtest: morning/midday = HIGH, late afternoon = LOW).
- **Live ticker header** — on `/ticker/<X>`, the price & change auto-refresh every 5s with an "Xs ago" age indicator next to the GEX snapshot timestamp.
- **Typeahead search** — focus the search box (or press `/`) → dropdown of recent searches (localStorage) + watchlist filtered by prefix.
- **Smarter `/search` route** — even if Bullflow has no GEX coverage for the symbol, the page still renders with a live price.

Everything else (GEX map, wall composition, contract playbook, setups, checklist, sound alerts, backtest analyzer, flow quality tiers) is identical to Mimir.

---

## Quick start

```bash
pip install -r requirements.txt

# Terminal 1 — GEX snapshot collector
python shanseeker.py

# Terminal 2 — live flow alert consumer
python flow_stream.py

# Terminal 3 — web UI on port 5001
python web/app.py
# open http://127.0.0.1:5001
```

---

## Co-running with Mimir

Both projects share the same Bullflow + InsightSentry API keys (read from `.env`). Bullflow's `netgex` is rate-limited to 1 req/5sec **per key** — so if both Mimir's poller AND ShanSeeker's poller are running, they'll throttle each other.

Pragmatic option: only run one collector at a time. ShanSeeker's UI works fine off Mimir's snapshot DB — copy `The Watcher/data/snapshots.db` → `ShanSeeker/data/snapshots.db` to bootstrap, or just run ShanSeeker's collector when you're experimenting and pause Mimir's during dev.

Live quotes go through InsightSentry (much more generous rate limit), so the pulse strip and live header work even when only one Bullflow collector is running.

---

## API endpoints

| Route | Description |
|---|---|
| `GET /` | Dashboard |
| `GET /ticker/<t>` | Per-ticker drill-down |
| `GET /setups` | Top setups across watchlist |
| `GET /alerts-log` | Fired-alerts journal |
| `GET /backtests` | Saved backtest runs |
| `GET /search?q=<t>` | Search redirect |
| `GET /api/sidebar` | Sidebar payload (setups + tier-classified flow) |
| `GET /api/absurd-movers` | Per-ticker GEX deltas vs 15m + open |
| **`GET /api/quote/<t>`** | **NEW** Live price + change + session |
| **`GET /api/pulse`** | **NEW** SPY/QQQ/IWM live quotes |

---

## Roadmap / candidate enhancements

- Sparklines on dashboard cards (mini intraday charts)
- "Compare mode" — pin 2 tickers side-by-side
- 20-ticker bias-heatmap grid (color = bias at a glance)
- Saved/pinned setups, position-tracking shadow journal
- Earnings calendar overlay (skip flow within 5 days of earnings)
- Auto-refresh full ticker page when a new snapshot lands (websocket)
- Mobile-friendly layout

If something proves out here, port it back to Mimir.
