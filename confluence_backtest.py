"""Walk-forward historical validation for the confluence breakout detector.

Replays detect_confluence_breakout() bar-by-bar over real InsightSentry daily
history (no look-ahead): at each bar we rebuild the DailyChart from bars[:i+1]
and run the detector; when a fresh `confl_break` fires we simulate it forward
(stop = pullback structure, T1 = 1:2) and measure win/loss + MFE/MAE in R.

Splits results by direction and — the whole point — by how many independent
supports converged and whether volume confirmed, so we can see if the
confluence layer actually separates winners from losers BEFORE we trust it
live. Mirrors displacement_backtest.py.

Usage:
    python confluence_backtest.py                 # ~80 names
    python confluence_backtest.py --n 150
    python confluence_backtest.py --min-supports 3   # only 3+ stacked supports
"""
from __future__ import annotations

import argparse
import sys

from lib.daily_chart import DailyChartCache, compute_daily_chart
from lib.swing_setups import detect_confluence_breakout
from lib.confluence import confluence_at, volume_contraction
from lib.swing_universe import SWING_UNIVERSE


HORIZON = 21           # ~1 month of trading bars (matches ideal_dte)
WARMUP = 80            # bars needed before the 50-slope gate is meaningful


def simulate(bars, i, setup, horizon):
    """Simulate the trade forward from the break bar i. Returns
    (outcome, mfe_R, mae_R). If a bar tags both stop and T1, assume stop first."""
    entry = (setup.entry_zone_low + setup.entry_zone_high) / 2
    stop, t1, direction = setup.stop, setup.target_1, setup.direction
    if entry is None or stop is None or t1 is None:
        return "skip", 0.0, 0.0
    risk = abs(entry - stop)
    if risk <= 0:
        return "skip", 0.0, 0.0
    fwd = bars[i + 1:i + 1 + horizon]
    mfe = mae = 0.0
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
            outcome = "loss"; break
        if hit_t1:
            outcome = "win"; break
    return outcome, mfe / risk, mae / risk


def run(universe, horizon, min_supports):
    trades = []
    cache = DailyChartCache()
    for n, ticker in enumerate(universe):
        try:
            daily = cache.get_bars(ticker)
        except Exception:
            continue
        if not daily or len(daily) < WARMUP + horizon + 5:
            continue
        cooldown = 0
        for i in range(WARMUP, len(daily) - horizon):
            if cooldown > 0:
                cooldown -= 1
                continue
            window = daily[:i + 1]
            dc = compute_daily_chart(window, ticker)
            setup = detect_confluence_breakout(dc)
            if setup is None or setup.setup_type != "confl_break":
                continue
            # Re-derive the confluence count + volume confirmation for bucketing.
            recent = window[-12:]
            ref = (min(b.c for b in recent) if setup.direction == "bullish"
                   else max(b.c for b in recent))
            cr = confluence_at(dc, ref, setup.direction)
            if cr.count < min_supports:
                continue
            vp = volume_contraction(window, base_window=10, baseline_window=20)
            vol_conf = bool(vp and vp.dried_up and vp.expanded)
            outcome, mfe_r, mae_r = simulate(daily, i, setup, horizon)
            if outcome == "skip":
                continue
            trades.append({
                "ticker": ticker, "dir": setup.direction,
                "date": daily[i].t.strftime("%Y-%m-%d"), "outcome": outcome,
                "mfe_r": mfe_r, "mae_r": mae_r, "conf": setup.confidence,
                "supports": cr.count, "support_names": cr.names,
                "vol_conf": vol_conf,
            })
            cooldown = horizon   # independent trades only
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
    exp_r = wr * 2 - (1 - wr) * 1
    print(f"  {label}: n={n}  win={wr*100:.0f}%  "
          f"avgMFE={avg_mfe:+.2f}R  avgMAE={avg_mae:+.2f}R  MFE:MAE={ratio:.2f}  "
          f"expectancy~{exp_r:+.2f}R")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=80, help="universe size")
    ap.add_argument("--min-supports", type=int, default=2,
                    help="minimum converging supports to count a break (default 2)")
    args = ap.parse_args()

    universe = SWING_UNIVERSE[:args.n]
    print(f"\n=== CONFLUENCE BREAKOUT (horizon {HORIZON} bars, {len(universe)} names, "
          f"min supports {args.min_supports}) ===")
    trades = run(universe, HORIZON, args.min_supports)

    summarize("ALL", trades)
    summarize("bullish", [t for t in trades if t["dir"] == "bullish"])
    summarize("bearish", [t for t in trades if t["dir"] == "bearish"])
    summarize("volume-confirmed", [t for t in trades if t["vol_conf"]])
    summarize("NOT vol-confirmed", [t for t in trades if not t["vol_conf"]])
    summarize("2 supports", [t for t in trades if t["supports"] == 2])
    summarize("3+ supports", [t for t in trades if t["supports"] >= 3])

    print("\n=== Top 12 examples by MFE (R) ===")
    for t in sorted(trades, key=lambda x: -x["mfe_r"])[:12]:
        vc = "+vol" if t["vol_conf"] else " -- "
        print(f"  {t['ticker']:6} {t['dir']:7} {t['date']}  {t['outcome']:5} "
              f"MFE={t['mfe_r']:+.1f}R MAE={t['mae_r']:+.1f}R  {vc} "
              f"conf={t['conf']:.0f} supports={t['supports']} "
              f"[{', '.join(t['support_names'])}]")


if __name__ == "__main__":
    main()
