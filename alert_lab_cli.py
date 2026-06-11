"""Alert Lab CLI runner.

Examples:
    # Run all configs against three historical dates, save to data/alert_lab/
    python alert_lab_cli.py --dates 2026-05-08,2026-05-11,2026-05-14

    # Run only specific configs by name
    python alert_lab_cli.py --dates 2026-05-14 --configs grenade_0_3dte_single_names,sweep_500k_3dte

    # Skip PA-confluence scoring (faster, useful for first run)
    python alert_lab_cli.py --dates 2026-05-14 --no-confluence

    # Override tickers (default: full WATCHLIST.daytrade)
    python alert_lab_cli.py --dates 2026-05-14 --tickers NVDA,TSLA
"""
from __future__ import annotations

import argparse
import logging
import sys

# Force UTF-8 on stdout so unicode chars in hypothesis strings (≤, ≥, ×) render on Windows cp1252 consoles.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except (AttributeError, OSError):
    pass

from lib.alert_lab import load_configs, run_lab, save_results
from lib.config import ALL_TICKERS


def main():
    parser = argparse.ArgumentParser(description="ShanSeeker Alert Lab")
    parser.add_argument("--dates", required=True,
                        help="Comma-separated YYYY-MM-DD dates to backtest")
    parser.add_argument("--configs", default="",
                        help="Comma-separated config names (default: all)")
    parser.add_argument("--tickers", default="",
                        help=f"Comma-separated tickers (default: {','.join(ALL_TICKERS)})")
    parser.add_argument("--no-confluence", action="store_true",
                        help="Skip PA-confluence scoring (faster)")
    parser.add_argument("--quiet", action="store_true", help="Suppress info logs")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )

    dates = [d.strip() for d in args.dates.split(",") if d.strip()]
    tickers = [t.strip().upper() for t in args.tickers.split(",") if t.strip()] or None

    configs = load_configs()
    if args.configs:
        wanted = {c.strip() for c in args.configs.split(",")}
        configs = [c for c in configs if c.name in wanted]
    if not configs:
        print("ERROR: No configs to run. Did you create files in alerts/configs/?", file=sys.stderr)
        sys.exit(1)

    print(f"Running {len(configs)} configs across {len(dates)} dates "
          f"on tickers={tickers or 'ALL'}...")
    print("Configs to test:")
    for c in configs:
        print(f"  - {c.name}: {c.hypothesis}")
    print()

    results = run_lab(configs, dates, tickers=tickers, score_confluence=not args.no_confluence)
    path = save_results(results)
    print(f"\nResults saved to: {path}")
    print(f"View at: http://127.0.0.1:5001/lab\n")

    # Console summary
    print(f"{'Rank':<5} {'Config':<35} {'N':>5} {'Win%':>7} {'AvgR%':>8} {'Conf%':>7} {'Score':>9}")
    print("-" * 80)
    for i, r in enumerate(results, 1):
        print(f"{i:<5} {r.config_name:<35} {r.scored_count:>5} "
              f"{r.win_rate*100:>6.1f}% {r.avg_return:>+7.2f}% "
              f"{r.pa_confluence_rate*100:>6.1f}% {r.composite_score:>9.2f}")


if __name__ == "__main__":
    main()
