"""Backtest CLI.

Usage:
    python backtest_cli.py 2026-05-08
    python backtest_cli.py 2026-05-08 --tickers NVDA,TSLA,SPY
    python backtest_cli.py 2026-05-08 --max 50
    python backtest_cli.py 2026-05-08 --no-score    # skip peak_return calls
"""
from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

from lib.backtest import backtest_day


def main():
    p = argparse.ArgumentParser(description="ShanSeeker — flow backtest")
    p.add_argument("date", help="replay date YYYY-MM-DD (>= 2025-06-01)")
    p.add_argument("--tickers", help="comma-separated list (default: full watchlist)")
    p.add_argument("--max", type=int, default=None, help="cap on alerts to score")
    p.add_argument("--no-score", action="store_true",
                   help="skip peak_return scoring (faster, no outcome data)")
    p.add_argument("--speed", type=float, default=500.0, help="replay speed multiplier")
    p.add_argument("--save", help="write result JSON to this path")
    p.add_argument("--quiet", action="store_true")
    args = p.parse_args()

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )

    tickers = [t.strip().upper() for t in args.tickers.split(",")] if args.tickers else None
    result = backtest_day(
        date=args.date,
        tickers=tickers,
        speed=args.speed,
        max_alerts=args.max,
        score_alerts=not args.no_score,
    )
    print()
    print(result.summary())

    if args.save:
        path = Path(args.save)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w") as f:
            from dataclasses import asdict
            json.dump({
                "date": result.date,
                "tickers": result.tickers_filter,
                "elapsed_seconds": result.elapsed_seconds,
                "total_alerts_in_stream": result.total_alerts_in_stream,
                "outcomes": [asdict(o) for o in result.outcomes],
                "by_alert_name": result.by_alert_name(),
                "by_ticker": result.by_ticker(),
            }, f, indent=2)
        print(f"\nSaved to {path}")


if __name__ == "__main__":
    main()
