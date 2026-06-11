"""CLI for on-demand analysis.

Usage:
    python scan.py NVDA               # full analysis for one ticker (live API call)
    python scan.py all                # scan all watchlist tickers
    python scan.py daytrade           # scan only daytrade tier
    python scan.py swing              # scan only swing tier
    python scan.py NVDA --fresh       # force a live API call instead of using cached
    python scan.py NVDA --history 60  # dynamics over last 60 min
"""
from __future__ import annotations

import argparse
import sys
import time
from typing import Optional

from lib.bullflow import Bullflow, GexSnapshot
from lib.config import ALL_TICKERS, WATCHLIST, NETGEX_INTERVAL_SEC
from lib.snapshots import (
    save_snapshot, latest_snapshot, snapshot_at_or_before, alerts_for_ticker,
    snapshot_at_open_today, snapshot_at_prev_close, snapshot_n_days_ago,
)
from lib.analyzer import (
    analyze, compare, build_multi_window, GexAnalysis, GexDynamics, MultiWindowDynamics
)
from lib.setups import detect_setups, Setup


def fetch_or_load(ticker: str, fresh: bool = False) -> GexSnapshot:
    """Pull live or fall back to most recent stored snapshot."""
    if not fresh:
        cached = latest_snapshot(ticker)
        if cached:
            return cached
    snap = Bullflow().netgex(ticker)
    save_snapshot(snap)
    return snap


def build_history_provider(ticker: str):
    """Return a function that resolves a window key to a historical snapshot."""
    now = time.time()
    def provider(key: str):
        if key == "15m":
            return snapshot_at_or_before(ticker, now - 15 * 60)
        if key == "1h":
            return snapshot_at_or_before(ticker, now - 60 * 60)
        if key == "open":
            return snapshot_at_open_today(ticker)
        if key == "prev_close":
            return snapshot_at_prev_close(ticker)
        if key == "3d":
            return snapshot_n_days_ago(ticker, 3)
        if key == "1w":
            return snapshot_n_days_ago(ticker, 5)  # 5 trading days = 1 week
        return None
    return provider


def analyze_ticker(ticker: str, fresh: bool = False, history_minutes: int = 30) -> dict:
    """Full analysis for one ticker with both intraday + multi-day dynamics."""
    snap = fetch_or_load(ticker, fresh=fresh)
    analysis = analyze(snap)

    # Multi-window dynamics (intraday + swing)
    multi = build_multi_window(snap, build_history_provider(ticker))

    # Legacy single-window dynamics — use 15m if available, else best intraday
    dynamics = multi.intraday

    # Flow
    alerts = alerts_for_ticker(ticker, since_unix=time.time() - 6 * 3600)

    # Setups
    setups = detect_setups(analysis, dynamics, alerts, multi=multi)

    return {
        "ticker": ticker.upper(),
        "snapshot": snap,
        "analysis": analysis,
        "dynamics": dynamics,
        "multi": multi,
        "alerts": alerts,
        "setups": setups,
    }


def _fmt_gex(v: float) -> str:
    sign = "+" if v >= 0 else ""
    av = abs(v)
    if av >= 1e9:
        return f"{sign}{v/1e9:.2f}B"
    if av >= 1e6:
        return f"{sign}{v/1e6:.1f}M"
    return f"{sign}{v:.0f}"


def print_ticker_report(result: dict) -> None:
    t = result["ticker"]
    a: GexAnalysis = result["analysis"]
    d: Optional[GexDynamics] = result["dynamics"]
    alerts = result["alerts"]
    setups: list[Setup] = result["setups"]

    print(f"\n{'='*70}")
    print(f"  {t}   spot=${a.spot_price:.2f}   as_of={a.as_of}")
    print(f"{'='*70}")
    print(f"Total Net GEX : {_fmt_gex(a.total_net_gex):>10}   "
          f"Call GEX: {_fmt_gex(a.total_call_gex):>10}   "
          f"Put GEX: {_fmt_gex(a.total_put_gex):>10}")
    print(f"Regime        : {a.regime.upper()} ({a.regime_strength})   "
          f"Dealer bias: {a.dealer_bias}   C/P ratio: {a.call_put_ratio:.2f}")
    if a.gamma_flip is not None:
        print(f"Gamma Flip    : ${a.gamma_flip:.2f} ({a.flip_distance_pct:+.2f}% from spot)")

    if a.max_pos_wall:
        w = a.max_pos_wall
        print(f"Max +GEX wall : ${w.strike:.2f}  ({_fmt_gex(w.net_gex)})  "
              f"{w.distance_pct:+.2f}% from spot")
    if a.max_neg_wall:
        w = a.max_neg_wall
        print(f"Max -GEX wall : ${w.strike:.2f}  ({_fmt_gex(w.net_gex)})  "
              f"{w.distance_pct:+.2f}% from spot")

    print("\n-- Walls above --")
    for w in a.walls_above[:5]:
        print(f"  ${w.strike:>8.2f}  {_fmt_gex(w.net_gex):>10}  {w.side:>15}  "
              f"{w.distance_pct:+.2f}%")
    print("-- Walls below --")
    for w in a.walls_below[:5]:
        print(f"  ${w.strike:>8.2f}  {_fmt_gex(w.net_gex):>10}  {w.side:>15}  "
              f"{w.distance_pct:+.2f}%")

    multi: Optional[MultiWindowDynamics] = result.get("multi")
    if multi and (multi.has_intraday() or multi.has_swing()):
        if multi.has_intraday():
            print(f"\n-- Intraday Dynamics --")
            for label, dyn in [("15min", multi.last_15m), ("1hr", multi.last_1h), ("since open", multi.since_open)]:
                if dyn is None:
                    continue
                print(f"  [{label:>10}]  spot {dyn.spot_change_pct:+.2f}%  "
                      f"totalGEX d{_fmt_gex(dyn.total_net_delta)}")
                if dyn.growing_strikes:
                    g = dyn.growing_strikes[0]
                    print(f"               growing  ${g.strike:>7.2f}  d{_fmt_gex(g.delta)}")
                if dyn.shrinking_strikes:
                    s = dyn.shrinking_strikes[0]
                    print(f"               shrinking ${s.strike:>7.2f}  d{_fmt_gex(s.delta)}")
        if multi.has_swing():
            print(f"\n-- Multi-Day Dynamics (swing) --")
            for label, dyn in [("prev close", multi.vs_prev_close),
                                ("3d ago", multi.vs_3d_ago),
                                ("1w ago", multi.vs_1w_ago)]:
                if dyn is None:
                    continue
                print(f"  [{label:>10}]  spot {dyn.spot_change_pct:+.2f}%  "
                      f"totalGEX d{_fmt_gex(dyn.total_net_delta)}")
                if dyn.growing_strikes:
                    g = dyn.growing_strikes[0]
                    print(f"               accumulating ${g.strike:>7.2f}  "
                          f"{_fmt_gex(g.net_gex_then)} -> {_fmt_gex(g.net_gex_now)}")
                if dyn.shrinking_strikes:
                    s = dyn.shrinking_strikes[0]
                    print(f"               unwinding    ${s.strike:>7.2f}  "
                          f"{_fmt_gex(s.net_gex_then)} -> {_fmt_gex(s.net_gex_now)}")
    elif d:
        print(f"\n-- Dynamics (last {d.elapsed_minutes:.0f} min) --")
        print(f"  Spot: ${d.spot_then:.2f} -> ${d.spot_now:.2f} ({d.spot_change_pct:+.2f}%)")
        print(f"  Total GEX: {_fmt_gex(d.total_net_then)} -> {_fmt_gex(d.total_net_now)}")

    if alerts:
        bull = [x for x in alerts if x["is_call"]]
        bear = [x for x in alerts if not x["is_call"]]
        bull_prem = sum(a["alert_premium"] for a in bull)
        bear_prem = sum(a["alert_premium"] for a in bear)
        print(f"\n-- Flow (last 6 hrs) --")
        print(f"  {len(bull)} bullish (${bull_prem/1e6:.1f}M)   "
              f"{len(bear)} bearish (${bear_prem/1e6:.1f}M)")
        for a_ in alerts[:5]:
            cp = "CALL" if a_["is_call"] else "PUT"
            print(f"    {a_['alert_name']:<20}  {cp} ${a_['strike']}  "
                  f"premium ${a_['alert_premium']/1e3:.0f}K")
    else:
        print("\n-- Flow: no alerts captured yet --")

    if setups:
        print("\n-- SETUPS --")
        for s in setups:
            target_str = f"${s.target_strike:.2f}" if s.target_strike is not None else "—"
            print(f"  [{s.confidence:3d}] {s.setup_type:<16} {s.direction:<8} "
                  f"{s.horizon:<8} target={target_str}")
            print(f"        {s.thesis}")
            for r in s.reasons:
                print(f"          - {r}")
            if s.dynamics_note:
                print(f"          [{s.dynamics_note}]")
    else:
        print("\n-- No setups triggered --")


def main():
    p = argparse.ArgumentParser(description="ShanSeeker — GEX + flow analysis CLI")
    p.add_argument("target", help="ticker symbol, 'all', 'daytrade', or 'swing'")
    p.add_argument("--fresh", action="store_true", help="force live API call instead of cache")
    p.add_argument("--history", type=int, default=30,
                   help="dynamics lookback in minutes (default 30)")
    args = p.parse_args()

    target = args.target.upper()
    if target in ("ALL", "DAYTRADE", "SWING"):
        if target == "ALL":
            tickers = ALL_TICKERS
        elif target == "DAYTRADE":
            tickers = WATCHLIST["daytrade"]
        else:
            tickers = WATCHLIST["swing"]
        client = Bullflow()
        for t in tickers:
            if args.fresh:
                try:
                    snap = client.netgex(t)
                    save_snapshot(snap)
                except Exception as e:
                    print(f"{t}: failed to fetch — {e}")
                    continue
                time.sleep(NETGEX_INTERVAL_SEC)
            result = analyze_ticker(t, fresh=False, history_minutes=args.history)
            print_ticker_report(result)
    else:
        result = analyze_ticker(target, fresh=args.fresh, history_minutes=args.history)
        print_ticker_report(result)


if __name__ == "__main__":
    main()
