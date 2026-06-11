"""Walk-forward historical validation for the displacement detector.

Replays detect() bar-by-bar over real InsightSentry history (no look-ahead):
at each bar we run the detector on bars[:i+1]; when a fresh `break` fires we
record the trade and simulate it forward (stop just beyond the FVG, T1 = 1:2),
measuring whether T1 was hit before the stop, plus MFE/MAE in R multiples.

Splits results by timeframe, direction, and VOLUME CONFIRMATION so we can see
whether the expert volume layer actually separates winners from losers. Also
prints the best real examples (ticker / break date / FVG / outcome).

Usage:
    python displacement_backtest.py                 # daily + weekly, ~80 names
    python displacement_backtest.py --tf weekly --n 120
    python displacement_backtest.py --vol-confirmed  # only volume-confirmed breaks
"""
from __future__ import annotations

import argparse
import sys

from lib.daily_chart import DailyChartCache
from lib.displacement import detect, resample_weekly, DAILY_CFG, WEEKLY_CFG
from lib.swing_universe import SWING_UNIVERSE


DAILY_HORIZON = 15    # ~3 trading weeks
WEEKLY_HORIZON = 6    # ~6 weeks


def simulate(bars, i, ev, horizon):
    """Simulate the trade forward from bar i (the break bar). Returns
    (outcome, mfe_R, mae_R). Conservative: if a bar tags both stop and T1,
    assume the stop hit first (loss)."""
    entry, stop, t1, direction = ev.entry, ev.stop, ev.target_1, ev.direction
    risk = abs(entry - stop)
    if risk <= 0:
        return "skip", 0.0, 0.0
    fwd = bars[i + 1:i + 1 + horizon]
    mfe = 0.0
    mae = 0.0
    outcome = "open"
    for b in fwd:
        if direction == "bullish":
            mfe = max(mfe, b.h - entry)
            mae = min(mae, b.l - entry)
            hit_stop, hit_t1 = b.l <= stop, b.h >= t1
        else:
            mfe = max(mfe, entry - b.l)
            mae = min(mae, entry - b.h)
            hit_stop, hit_t1 = b.h >= stop, b.l <= t1
        if hit_stop:
            outcome = "loss"
            break
        if hit_t1:
            outcome = "win"
            break
    return outcome, mfe / risk, mae / risk


def run(timeframe, cfg, horizon, universe, vol_only):
    trades = []
    cache = DailyChartCache()
    for n, ticker in enumerate(universe):
        try:
            daily = cache.get_bars(ticker)
        except Exception:
            continue
        if not daily or len(daily) < 60:
            continue
        bars = daily if timeframe == "daily" else resample_weekly(daily)
        if len(bars) < 50:
            continue
        start = cfg.atr_len + cfg.swing_lookback + cfg.base_bars[0] + 2
        seen = set()   # (disp_idx, direction) — record each break once
        for i in range(start, len(bars) - horizon):
            ev = detect(bars[:i + 1], cfg)
            if not ev or ev.state != "break":
                continue
            key = (ev.disp_idx, ev.direction)
            if key in seen:
                continue
            seen.add(key)
            vol_conf = ev.disp_vol_ratio >= 1.3 and ev.break_vol_ratio >= 1.3
            if vol_only and not vol_conf:
                continue
            outcome, mfe_r, mae_r = simulate(bars, i, ev, horizon)
            if outcome == "skip":
                continue
            trades.append({
                "ticker": ticker, "tf": timeframe, "dir": ev.direction,
                "date": bars[i].t.strftime("%Y-%m-%d"), "outcome": outcome,
                "mfe_r": mfe_r, "mae_r": mae_r, "score": ev.score,
                "vol_conf": vol_conf, "fvg": (ev.fvg_bottom, ev.fvg_top),
                "disp_vol": ev.disp_vol_ratio, "break_vol": ev.break_vol_ratio,
                "base_bars": ev.base_bars,
            })
        sys.stdout.write(f"\r  scanned {n + 1}/{len(universe)} ({len(trades)} breaks)")
        sys.stdout.flush()
    print()
    return trades


def summarize(label, trades):
    resolved = [t for t in trades if t["outcome"] in ("win", "loss")]
    n = len(resolved)
    if n == 0:
        print(f"  {label}: no resolved trades")
        return
    wins = sum(1 for t in resolved if t["outcome"] == "win")
    wr = wins / n
    avg_mfe = sum(t["mfe_r"] for t in trades) / len(trades)
    avg_mae = sum(t["mae_r"] for t in trades) / len(trades)
    ratio = abs(avg_mfe / avg_mae) if avg_mae else float("inf")
    # Expectancy in R, with the 1:2 target (win=+2R, loss=-1R as a coarse proxy)
    exp_r = wr * 2 - (1 - wr) * 1
    print(f"  {label}: n={n}  win={wr*100:.0f}%  "
          f"avgMFE={avg_mfe:+.2f}R  avgMAE={avg_mae:+.2f}R  MFE:MAE={ratio:.2f}  "
          f"expectancy~{exp_r:+.2f}R")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tf", choices=["daily", "weekly", "both"], default="both")
    ap.add_argument("--n", type=int, default=80, help="universe size")
    ap.add_argument("--vol-confirmed", action="store_true",
                    help="only volume-confirmed breaks (disp & break vol ≥1.3×)")
    args = ap.parse_args()

    universe = SWING_UNIVERSE[:args.n]
    tfs = [("daily", DAILY_CFG, DAILY_HORIZON)] if args.tf == "daily" else \
          [("weekly", WEEKLY_CFG, WEEKLY_HORIZON)] if args.tf == "weekly" else \
          [("daily", DAILY_CFG, DAILY_HORIZON), ("weekly", WEEKLY_CFG, WEEKLY_HORIZON)]

    all_trades = []
    for tf, cfg, horizon in tfs:
        print(f"\n=== {tf.upper()} (horizon {horizon} bars, {len(universe)} names) ===")
        trades = run(tf, cfg, horizon, universe, args.vol_confirmed)
        all_trades += trades
        summarize(f"{tf} ALL", trades)
        summarize(f"{tf} bullish", [t for t in trades if t["dir"] == "bullish"])
        summarize(f"{tf} bearish", [t for t in trades if t["dir"] == "bearish"])
        summarize(f"{tf} volume-confirmed", [t for t in trades if t["vol_conf"]])
        summarize(f"{tf} NOT vol-confirmed", [t for t in trades if not t["vol_conf"]])

    # Best real examples (highest MFE in R)
    print("\n=== Top 12 examples by MFE (R) ===")
    for t in sorted(all_trades, key=lambda x: -x["mfe_r"])[:12]:
        vc = "+vol" if t["vol_conf"] else " -- "
        print(f"  {t['ticker']:6} {t['tf']:6} {t['dir']:7} {t['date']}  "
              f"{t['outcome']:5} MFE={t['mfe_r']:+.1f}R MAE={t['mae_r']:+.1f}R  "
              f"{vc} conf={t['score']:.0f} base={t['base_bars']}b "
              f"FVG ${t['fvg'][0]:.2f}-${t['fvg'][1]:.2f}")


if __name__ == "__main__":
    main()
