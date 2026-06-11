"""Deep-analysis helper for backtest_*.json files.

Usage:
    python analyze_backtest.py data/backtest_2026-05-11.json
    python analyze_backtest.py data/backtest_2026-05-11.json data/backtest_2026-05-08.json
"""
from __future__ import annotations

import json
import statistics
import sys
import io
from datetime import datetime, timezone
import zoneinfo
from pathlib import Path

# UTF-8 stdout on Windows so emoji/Greek letters render
if sys.platform == "win32":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8")

ET = zoneinfo.ZoneInfo("America/New_York")


def prem_bucket(p: float) -> str:
    if p < 100_000: return "<$100K"
    if p < 250_000: return "$100-250K"
    if p < 500_000: return "$250-500K"
    if p < 1_000_000: return "$500K-1M"
    return ">=$1M"


def tod_bucket(ts: float) -> str:
    t = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone(ET)
    h = t.hour + t.minute / 60
    if h < 10: return "Open (9:30-10)"
    if h < 12: return "Morning (10-12)"
    if h < 14: return "Midday (12-14)"
    if h < 15.5: return "Afternoon (14-15:30)"
    return "Close (15:30-16)"


def dte_from_symbol(symbol: str, alert_ts: float) -> int | None:
    """Pull OPRA YYMMDD and compute DTE from alert timestamp."""
    import re
    m = re.search(r"(\d{6})[CP]\d{8}$", symbol)
    if not m:
        return None
    try:
        exp = datetime.strptime("20" + m.group(1), "%Y%m%d").date()
        ad = datetime.fromtimestamp(alert_ts, tz=timezone.utc).astimezone(ET).date()
        return (exp - ad).days
    except Exception:
        return None


def dte_bucket(dte: int | None) -> str:
    if dte is None: return "unknown"
    if dte <= 0: return "0DTE"
    if dte <= 5: return "1-5 DTE"
    if dte <= 12: return "6-12 DTE"
    if dte <= 30: return "13-30 DTE"
    return ">30 DTE"


def summarize_bucket(outs: list[dict], get_key, label: str, order: list[str] | None = None):
    print(f"\n=== {label} ===")
    bk: dict[str, list[float]] = {}
    for o in outs:
        k = get_key(o)
        bk.setdefault(k, []).append(o["peak_return_pct"])
    if order is None:
        order = sorted(bk.keys(), key=lambda k: -len(bk[k]))
    print(f"  {'bucket':<22} {'n':>3} {'win%':>7} {'avg':>8} {'med':>8} {'max':>8}")
    for k in order:
        if k not in bk: continue
        vals = bk[k]
        wins = sum(1 for v in vals if v > 0)
        print(f"  {k:<22} {len(vals):>3} {wins/len(vals)*100:>6.1f}% "
              f"{sum(vals)/len(vals):>+7.1f}% {statistics.median(vals):>+7.1f}% {max(vals):>+7.1f}%")


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return
    files = sys.argv[1:]
    all_outs: list[dict] = []
    print("=" * 80)
    for path in files:
        p = Path(path)
        if not p.exists():
            print(f"!! not found: {p}")
            continue
        d = json.load(p.open())
        outs = [o for o in d["outcomes"] if o.get("peak_return_pct") is not None]
        for o in outs:
            o["_date"] = d["date"]
        all_outs.extend(outs)
        scored = len(outs)
        wins = sum(1 for o in outs if o["peak_return_pct"] > 0)
        avg = sum(o["peak_return_pct"] for o in outs) / scored if scored else 0
        med = statistics.median([o["peak_return_pct"] for o in outs]) if scored else 0
        print(f"{d['date']}  scored={scored}  win={wins/scored*100 if scored else 0:.0f}%  "
              f"avg={avg:+.1f}%  med={med:+.1f}%  stream_total={d['total_alerts_in_stream']}")
    print("=" * 80)

    if not all_outs:
        return

    # Enrich with DTE
    for o in all_outs:
        o["_dte"] = dte_from_symbol(o.get("symbol", ""), o.get("timestamp") or 0)

    summarize_bucket(all_outs, lambda o: o["alert_name"], "By alert_name")
    summarize_bucket(all_outs, lambda o: prem_bucket(o["alert_premium"]),
                     "By premium size",
                     order=["<$100K", "$100-250K", "$250-500K", "$500K-1M", ">=$1M"])
    summarize_bucket(all_outs, lambda o: dte_bucket(o["_dte"]), "By DTE",
                     order=["0DTE", "1-5 DTE", "6-12 DTE", "13-30 DTE", ">30 DTE", "unknown"])
    summarize_bucket(all_outs, lambda o: "CALL" if o["is_call"] else "PUT", "By direction")
    summarize_bucket(all_outs, lambda o: tod_bucket(o["timestamp"]), "By time of day",
                     order=["Open (9:30-10)", "Morning (10-12)", "Midday (12-14)",
                            "Afternoon (14-15:30)", "Close (15:30-16)"])
    summarize_bucket(all_outs, lambda o: o["underlying"], "By ticker")

    # Top/bottom rows
    ranked = sorted(all_outs, key=lambda o: -o["peak_return_pct"])
    print(f"\n=== Top 5 trades ===")
    for o in ranked[:5]:
        cp = "C" if o["is_call"] else "P"
        print(f"  {o['_date']} {o['underlying']:<5} {cp} ${o['strike']:.0f} "
              f"{o['alert_name']:<18} prem=${o['alert_premium']/1000:>6.0f}K "
              f"DTE={o['_dte'] if o['_dte'] is not None else '?':>3}  ret={o['peak_return_pct']:>+6.1f}%")
    print(f"\n=== Bottom 5 trades ===")
    for o in ranked[-5:]:
        cp = "C" if o["is_call"] else "P"
        print(f"  {o['_date']} {o['underlying']:<5} {cp} ${o['strike']:.0f} "
              f"{o['alert_name']:<18} prem=${o['alert_premium']/1000:>6.0f}K "
              f"DTE={o['_dte'] if o['_dte'] is not None else '?':>3}  ret={o['peak_return_pct']:>+6.1f}%")

    # Cross-cut: Alert × DTE
    print(f"\n=== Alert × DTE matrix (avg peak return, n in parens) ===")
    alerts = sorted({o["alert_name"] for o in all_outs})
    dtes = ["0DTE", "1-5 DTE", "6-12 DTE", "13-30 DTE", ">30 DTE"]
    print(f"  {'alert':<22} " + " ".join(f"{d:>10}" for d in dtes))
    for a in alerts:
        row = f"  {a:<22} "
        for d in dtes:
            vals = [o["peak_return_pct"] for o in all_outs
                    if o["alert_name"] == a and dte_bucket(o["_dte"]) == d]
            if vals:
                row += f" {sum(vals)/len(vals):>+5.1f}%({len(vals)})".rjust(11)
            else:
                row += " " * 11
        print(row)


if __name__ == "__main__":
    main()
