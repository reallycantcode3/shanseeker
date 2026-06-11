"""CLI runner for the swing scanner.

Usage:
  python swing_scan_cli.py                 # full scan, default settings
  python swing_scan_cli.py --top 20        # take top 20 picks
  python swing_scan_cli.py --phase2 40     # scan 40 candidates in Phase 2
  python swing_scan_cli.py --tickers NVDA,TSLA,SPY  # subset universe
  python swing_scan_cli.py --dry-run       # Phase 1 only (no GEX API spend)
  python swing_scan_cli.py RL              # on-demand single-ticker scan (any
                                           #   ticker, incl. NYSE names not in
                                           #   the universe — exchange auto-resolved)
"""
from __future__ import annotations

import argparse
import logging
import sys
import time

from lib.swing_scanner import (
    run_swing_scan, scan_single_swing, FINAL_PICKS, PHASE2_CANDIDATES,
)
from lib.swing_universe import SWING_UNIVERSE


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
    )


def _progress(phase: str, done: int, total: int, ticker: str) -> None:
    """Inline progress printer."""
    bar_width = 30
    frac = done / total if total else 0
    filled = int(bar_width * frac)
    bar = "█" * filled + "·" * (bar_width - filled)
    sys.stdout.write(
        f"\r[{phase}] [{bar}] {done}/{total}  {ticker:<6}"
    )
    sys.stdout.flush()
    if done == total:
        sys.stdout.write("\n")


def main() -> int:
    p = argparse.ArgumentParser(description="Run the after-hours swing scan.")
    p.add_argument("ticker", nargs="?", default=None,
                    help="Single ticker to scan on demand (any exchange). "
                         "If given, runs scan_single_swing instead of the full scan.")
    p.add_argument("--top", type=int, default=FINAL_PICKS,
                    help=f"Final picks to surface (default {FINAL_PICKS}).")
    p.add_argument("--phase2", type=int, default=PHASE2_CANDIDATES,
                    help=f"Candidates passed to GEX phase (default {PHASE2_CANDIDATES}).")
    p.add_argument("--tickers", type=str, default=None,
                    help="Comma-separated subset (default: full SWING_UNIVERSE).")
    p.add_argument("--dry-run", action="store_true",
                    help="Phase 1 only — no Bullflow API calls.")
    p.add_argument("--no-earnings", action="store_true",
                    help="Skip earnings calendar refresh (faster).")
    p.add_argument("--verbose", "-v", action="store_true")
    args = p.parse_args()

    _setup_logging(args.verbose)

    # On-demand single-ticker mode.
    if args.ticker:
        t = args.ticker.strip().upper()
        print(f"Scanning {t} (on-demand swing analysis)...")
        res = scan_single_swing(t)
        if res.get("error"):
            print(f"  ERROR: {res['error']}")
            return 1
        print("=" * 72)
        print(f"{t}  close=${res.get('close'):.2f}  ATR={res.get('atr14') or 0:.2f}  "
              f"stack={res.get('ma_stack')}  regime={res.get('regime') or '—'}  "
              f"RS20d={res.get('rs_20d') if res.get('rs_20d') is None else round(res['rs_20d'],1)}")
        if res.get("setup"):
            rr = f"R:R {res['rr']:.1f}" if res.get("rr") else "R:R —"
            print(f"TOP: {res['direction']} {res['setup']} conf={res['confidence']:.0f} "
                  f"DTE={res.get('ideal_dte')} {rr}")
            for r in (res.get("rationale") or [])[:6]:
                print(f"   • {r.encode('ascii', 'replace').decode()}")
            if res.get("trade"):
                tr = res["trade"]
                print(f"   → {tr['action']} ${tr['strike']} ({tr['moneyness']}, "
                      f"{tr['delta_band']}, {tr['dte']}d)")
        else:
            print("No setup fired.")
        others = [s for s in res.get("all_setups", []) if s["type"] != res.get("setup")]
        if others:
            print("Other setups:")
            for s in others:
                print(f"   - {s['direction']} {s['type']} conf={s['confidence']:.0f}")
        return 0

    universe = SWING_UNIVERSE
    if args.tickers:
        universe = [t.strip().upper() for t in args.tickers.split(",") if t.strip()]

    phase2 = 0 if args.dry_run else args.phase2

    t0 = time.time()
    result = run_swing_scan(
        universe=universe,
        final_picks=args.top,
        phase2_candidates=phase2,
        progress_cb=_progress,
        refresh_earnings=not args.no_earnings,
    )
    elapsed = time.time() - t0

    print()
    print("=" * 80)
    print(f"Swing scan complete in {elapsed:.1f}s — date {result['date_str']}, "
          f"universe {result['universe_size']}, picks {len(result['picks'])}")
    print("=" * 80)
    for i, pick in enumerate(result["picks"], 1):
        rr = f"R:R {pick['rr']:.1f}" if pick.get("rr") else "R:R —"
        earnings = " 📅" if pick.get("earnings_in_window") else ""
        print(f"{i:>2}. {pick['ticker']:<6} [{pick['sector']:<11}] "
              f"{(pick['direction'] or '—'):<8} {pick.get('setup') or '—':<24} "
              f"conf={pick['confidence']:>3.0f} score={pick['score']:>5.1f} "
              f"DTE={pick.get('ideal_dte') or '—'}{earnings} {rr}")
        if pick.get("reasons"):
            for r in pick["reasons"][:3]:
                print(f"        • {r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
