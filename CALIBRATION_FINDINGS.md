# Confidence Recalibration — Findings (2026-05-29)

Honest scoreboard from 505 resolved alerts in `alerts_log` (fired 2026-05-14 → 2026-05-29). Run `python analyze_alerts.py` to regenerate.

> Caveat on units: `current_return_pct` in `alerts_log` is the option-leveraged proxy the tracker writes — it amplifies the underlying spot move and is **not** a tradeable option P/L. Use the directions (positive / negative / win-rate) as the signal; ignore the magnitudes as if they were portfolio returns.

---

## TL;DR — the raw confidence score was lying

Raw confidence is **non-monotone**. The biggest bucket is the worst:

| bucket | n | final % | win % |
|---|---|---|---|
| 70-74 | 20 | **+47.1** | 85 |
| 75-79 | 3 | -5.2 | 33 |
| **80-84** | **194** | **-19.0** | **38** |
| 85-89 | 155 | +17.9 | 54 |
| 90-94 | 20 | +39.1 | 50 |
| 95-99 | 35 | +18.7 | 54 |
| 100 | 78 | +22.1 | 63 |

A score of 82 *underperforms* a score of 70. The detectors are stacking generic boosts (flow alignment, dynamics, EMA, vanna) into the 80s without those boosts actually predicting outcomes. Anything ≥85 is meaningfully better than 80–84, but 70–74 also wins — likely a self-selection effect (only the highest-quality "weak" setups make it through dedupe).

**Action taken:** a calibration layer in `lib/confidence_calibration.py` rewrites the score using empirical offsets. Raw is preserved in `alerts_log.raw_confidence` so we can re-derive offsets as more data accrues. Calibrated value is what the UI, paper trader, edge gate, and chime threshold see going forward.

---

## What goes right vs. wrong

### Setup × direction
| setup × dir | n | final % | win % | verdict |
|---|---|---|---|---|
| pin_magnet bearish | 89 | **+25.5** | 61 | **PROVEN** |
| pin_magnet bullish | 159 | **+12.0** | 52 | **PROVEN** |
| wall_rejection bullish | 5 | 0.0 | 0 | tracking bug, see below |
| flip_proximity bearish | 252 | -4.0 | 46 | WATCH (slight negative expectancy) |

Pin magnet is the workhorse. Flip proximity bearish has the largest sample but barely breaks even — it gets a -8 calibration offset so it stops floating into 80+ on raw boosts.

### Ticker class — the biggest single signal
| ticker | n | final % | win % | calibration offset |
|---|---|---|---|---|
| NVDA | 34 | +65.8 | 79 | **+10** |
| MSFT | 30 | +36.4 | 77 | **+8** |
| AAPL | 38 | +11.4 | 63 | +5 |
| AVGO | 26 | +36.6 | 92 | +3 |
| GOOGL | 25 | +21.6 | 56 | +3 |
| QQQ | 116 | +19.7 | 32 | +2 |
| SPY | 72 | +3.5 | 51 | 0 |
| META | 30 | +1.6 | 50 | 0 |
| AMZN | 17 | -16.7 | 35 | -8 |
| **TSLA** | **74** | **-58.0** | **34** | **-20** |
| PLTR | (small n, -95% avg) | | | -15 |

TSLA + PLTR are vol-amplified names where pin/flip setups get destroyed. The -20 / -15 offsets effectively suppress them below the 75 chime threshold unless raw is exceptional.

### Hour-of-day (ET) — clear time windows
| hour | n | final % | win % | offset |
|---|---|---|---|---|
| 08 (open) | 69 | +21.6 | 68 | +5 |
| 09 | 42 | +14.0 | 69 | +3 |
| 10 | 37 | +9.2 | 62 | +2 |
| 11 | 44 | +17.2 | 48 | 0 |
| 12 (lunch) | 48 | +5.2 | 40 | -3 |
| **13** | **50** | **-7.9** | **40** | **-8** |
| 14 | 64 | +11.7 | 53 | +3 |
| 15 (close) | 51 | +22.3 | 67 | +5 |
| **16** | **25** | **-27.1** | **24** | **-15** |
| **17** | **19** | **-96.1** | **11** | **-25** |

The 13ET dead zone, the 16/17ET after-hours catastrophe, and the 08/15ET prime windows are the strongest non-ticker signals in the data. After-hours alerts are essentially anti-signal.

### Vanna confluence — the experiment is paying off
| agreement | n | final % | win % | offset |
|---|---|---|---|---|
| confirms | 58 | **+39.8** | **90** | +5 |
| neutral | 49 | +27.1 | 53 | +2 |
| opposes | 90 | +5.0 | 41 | -2 |
| none | 308 | -3.0 | 45 | 0 |

`confirms` posting 90% win rate is enough signal to give a +5 boost. The HANDOFF said the verdict was pending — it's now leaning PROVEN. Keep measuring.

---

## Bugs found and fixed

1. **wall_rejection target_strike was the wall itself** — for bullish rejection spot sits *above* the support wall, so `max_spot ≥ target` is satisfied at firing time. All 5 historical samples instantly marked `hit_target` with `max_return_pct = 0.0`. Fix in `lib/setups.py`: target is now ±0.5% from entry in the rejection direction.
2. **Audio chime race condition** (fixed earlier in this session) — `ctx.resume()` wasn't awaited, so notes scheduled on a still-suspended context never played. `_audioReady()` now returns a Promise that resolves only after `resume()` completes.
3. **First-load chime spam** — alerts had no `alertsInit` guard like setups. On a fresh page load every alert in the 30-min window was treated as new.

---

## Calibration formula

```
calibrated = raw_confidence
           + SETUP_OFFSET[(type, direction)]
           + TICKER_OFFSET[ticker]
           + HOUR_OFFSET[hour_et]
           + VANNA_OFFSET[agreement]
           clamped to [0, 100]
```

A typical NVDA pin_magnet bearish at 15ET with vanna_confirms:
```
raw 75 + setup +5 + NVDA +10 + 15ET +5 + vanna +5 = 100
```

A TSLA flip_proximity bearish at 17ET with no vanna:
```
raw 82 + setup -8 + TSLA -20 + 17ET -25 + vanna 0 = 29  (suppressed)
```

The audit trail lives in `alerts_log.calibration_note` so every alert is explainable.

---

## What I changed

- `lib/confidence_calibration.py` — the offsets table + `calibrate()` function
- `lib/setups.py` — `Setup` gains `raw_confidence` and `calibration_note`; `detect_setups()` calibrates before dedupe
- `lib/snapshots.py` — `alerts_log` migration adds `raw_confidence`, `calibration_note`; new `log_pushed_alert_with_calibration()`; `set_alert_vanna()` re-calibrates when vanna posture is tagged
- `shanseeker.py` — uses calibrated helper, logs raw + note
- `analyze_alerts.py` — the standing returns report (this doc's source data)

## How to use the new view

1. Restart `shanseeker.py` so the calibration kicks in for fired alerts.
2. New alerts will have `raw_confidence` ≠ `confidence` and a `calibration_note` you can inspect via `python analyze_alerts.py` or directly in `alerts_log`.
3. Re-derive offsets in `confidence_calibration.py` when you have ~2-4 weeks of new data — the existing offsets are fitted to the 505-sample window, not the universe.

## What's still WATCH / unknown

- **flip_proximity** at -4% with 252 samples is just barely on the suppress side. The -8 offset is conservative; we may need to outright SUPPRESS in the edge gate after another month.
- **Other setup types** (gamma_squeeze, level_rejection, failed_break, neg_gex_reversal) have 0–2 firings each in the window. They get 0 offset by default. The calibration layer is silent on them until they have a sample.
- **The "return" metric** is still the leverage proxy. A real backtest would need actual option chain prints at fire-time entry and replay against tradeable bid/ask — that's a separate, much bigger build.
