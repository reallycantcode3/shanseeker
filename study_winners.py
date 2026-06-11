"""Empirical answer to "what does an actual winner look like?"

The calibration layer scores alerts on MFE-MAE expectancy — but first_touch
tracking showed 56% of MFE-winners would have stopped out FIRST. So that
calibration is grading the wrong thing. This script grades the right thing:

A WINNER is an alert where first_touch == 'favorable' AND current_return_pct > 0.5%.
A LOSER is where would_stop_out == 1, OR final < -0.5%.
A CHOP is anything else (small move, flat tape).

Then for each contextual feature (ticker, hour, setup, vanna, distance from
target, flow_count), compute the WIN RATE compared to the population baseline.
Lift = win_rate(feature) / baseline_win_rate. Features with lift > 1.5 and
sufficient n (>=10) are the ones Mimir should be looking for.

This is descriptive (what the data says), not prescriptive (we're not auto-
applying these). The user reads it, decides what to act on, and we wire the
chosen filters into the firing gate.

Run: `python study_winners.py`
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timezone, timedelta

from lib.snapshots import connect


def wilson_lb(wins: int, n: int, z: float = 1.96) -> float:
    if n == 0: return 0.0
    p = wins / n
    denom = 1 + z*z/n
    centre = p + z*z/(2*n)
    margin = z * math.sqrt(p*(1-p)/n + z*z/(4*n*n))
    return max(0.0, (centre - margin) / denom)


def _hour_et(ts: float) -> int:
    return (datetime.fromtimestamp(ts, tz=timezone.utc) - timedelta(hours=5)).hour


def classify(r: dict) -> str:
    """WIN: actually playable + positive final.
       LOSS: stopped out OR finished negative.
       CHOP: small move, not actionable either way."""
    ft = r.get("first_touch")
    final = r.get("current_return_pct") or 0
    if r.get("would_stop_out") == 1:
        return "LOSS"
    if final < -0.5:
        return "LOSS"
    if ft == "favorable" and final > 0.5:
        return "WIN"
    return "CHOP"


def fetch_resolved() -> list[dict]:
    with connect() as c:
        return [dict(r) for r in c.execute(
            "select * from alerts_log where status in ('hit_target','expired') "
            "and first_touch is not null"
        ).fetchall()]


def hour_bucket(h: int) -> str:
    if 8 <= h < 11: return "OPEN_08-10"
    if 11 <= h < 13: return "MID_11-12"
    if 13 <= h < 14: return "LUNCH_13"
    if 14 <= h < 16: return "CLOSE_14-15"
    if 16 <= h < 18: return "AHRS_16-17"
    return "OFF_18+"


def feature_lift(rows: list[dict], feature_fn, label: str, baseline: float, min_n: int = 8):
    """Tabulate win rate by feature value, vs baseline."""
    buckets: dict = defaultdict(list)
    for r in rows:
        buckets[feature_fn(r)].append(r)
    out = []
    for k, v in buckets.items():
        if len(v) < min_n: continue
        wins = sum(1 for x in v if classify(x) == "WIN")
        losses = sum(1 for x in v if classify(x) == "LOSS")
        chops = sum(1 for x in v if classify(x) == "CHOP")
        n = len(v)
        wr = wins / n
        lb = wilson_lb(wins, n)
        lift = wr / baseline if baseline > 0 else 0
        out.append((k, n, wins, losses, chops, wr*100, lb*100, lift))
    return sorted(out, key=lambda x: x[7], reverse=True), label


def print_table(title, table_label, rows):
    table, _ = rows
    print(f"\n{'='*8} {title} {'='*8}")
    print("{:<22}{:<6}{:<6}{:<6}{:<6}{:<10}{:<10}{:<8}".format(
        table_label, "n", "wins", "loss", "chop", "win%", "winLB%", "lift"))
    print("-"*78)
    for k, n, w, l, ch, wr, lb, lift in table:
        flag = " **" if lift >= 1.5 and lb >= 30 else (" XX" if lift <= 0.6 else "")
        print(f"{str(k):<22}{n:<6}{w:<6}{l:<6}{ch:<6}{wr:<10.0f}{lb:<10.1f}{lift:<6.2f}{flag}")


def main():
    rows = fetch_resolved()
    n = len(rows)
    wins = sum(1 for r in rows if classify(r) == "WIN")
    losses = sum(1 for r in rows if classify(r) == "LOSS")
    chops = sum(1 for r in rows if classify(r) == "CHOP")
    baseline = wins / n if n else 0

    print("="*60)
    print(f"  WINNERS STUDY — n={n} resolved alerts")
    print("="*60)
    print(f"  WIN  (playable, final > +0.5%):    {wins:<4} ({wins/n*100:.1f}%)  <- BASELINE")
    print(f"  LOSS (stopped out or final <-0.5%): {losses:<4} ({losses/n*100:.1f}%)")
    print(f"  CHOP (small move, between):         {chops:<4} ({chops/n*100:.1f}%)")
    print(f"\n  Baseline win rate: {baseline*100:.1f}%")
    print(f"  Goal: identify features where win% >= {baseline*100*1.5:.0f}% (lift >=1.5x) with Wilson LB >=30%")
    print(f"\n  Legend: ** = high-lift feature worth filtering ON; XX = anti-feature worth filtering OUT")

    # Ticker
    print_table("BY TICKER", "ticker",
                feature_lift(rows, lambda r: r["ticker"], "ticker", baseline, min_n=10))

    # Setup × direction
    print_table("BY SETUP x DIRECTION", "setup x dir",
                feature_lift(rows, lambda r: f"{r['setup_type']} {r['direction']}",
                             "setup x dir", baseline, min_n=10))

    # Hour bucket
    print_table("BY HOUR BUCKET (ET)", "hour bucket",
                feature_lift(rows, lambda r: hour_bucket(_hour_et(r["fired_at"])),
                             "hour bucket", baseline, min_n=10))

    # Vanna
    print_table("BY VANNA AGREEMENT", "vanna",
                feature_lift(rows, lambda r: r.get("vanna_agreement") or "none",
                             "vanna", baseline, min_n=10))

    # Horizon
    print_table("BY HORIZON", "horizon",
                feature_lift(rows, lambda r: r.get("horizon") or "?",
                             "horizon", baseline, min_n=10))

    # Distance from target at entry (relevant for pin_magnet — already AT target?)
    def dist_bucket(r):
        if not r.get("target_strike") or not r.get("entry_spot"):
            return "no_target"
        d = abs(r["target_strike"] - r["entry_spot"]) / r["entry_spot"] * 100
        if d < 0.1: return "AT_target_<0.1%"
        if d < 0.3: return "near_<0.3%"
        if d < 0.7: return "mid_<0.7%"
        if d < 1.5: return "far_<1.5%"
        return "very_far_>=1.5%"
    print_table("BY DISTANCE TO TARGET", "dist@entry",
                feature_lift(rows, dist_bucket, "dist@entry", baseline, min_n=10))

    # Flow count
    def flow_bucket(r):
        f = r.get("flow_count") or 0
        if f == 0: return "no_flow"
        if f < 3: return "1-2"
        if f < 6: return "3-5"
        return "6+"
    print_table("BY FLOW COUNT", "flow_count",
                feature_lift(rows, flow_bucket, "flow_count", baseline, min_n=10))

    # Calibrated conf bucket — does our current score actually predict WINS?
    def conf_bucket(r):
        c = r.get("confidence") or 0
        return f"{(c//5)*5}-{(c//5)*5+4}"
    print_table("BY CALIBRATED CONF (does our score predict WINS?)", "calib_conf",
                feature_lift(rows, conf_bucket, "calib_conf", baseline, min_n=10))

    # COMBO: ticker + hour bucket — the highest-resolution rule
    print_table("BY TICKER x HOUR (only combos with n>=8)", "ticker x hour",
                feature_lift(rows,
                             lambda r: f"{r['ticker']} {hour_bucket(_hour_et(r['fired_at']))}",
                             "ticker x hour", baseline, min_n=8))

    # COMBO: setup x ticker
    print_table("BY SETUP x TICKER (n>=8)", "setup-ticker",
                feature_lift(rows,
                             lambda r: f"{r['setup_type']} {r['direction']} {r['ticker']}",
                             "setup-ticker", baseline, min_n=8))

    # The winner profile: top 20 winning alerts side by side
    winners = [r for r in rows if classify(r) == "WIN"]
    winners.sort(key=lambda r: r["current_return_pct"], reverse=True)
    print(f"\n{'='*8} TOP 20 ACTUAL WINNERS (playable, ordered by final return) {'='*8}")
    print("{:<18}{:<7}{:<24}{:<5}{:<10}{:<7}{:<7}{:<10}".format(
        "when","ticker","setup x dir","conf","hour","MFE","final","vanna"))
    for r in winners[:20]:
        dt = datetime.fromtimestamp(r["fired_at"], tz=timezone.utc).strftime("%m-%d %H:%M")
        et = _hour_et(r["fired_at"])
        sd = f"{r['setup_type']} {r['direction']}"
        print(f"{dt:<18}{r['ticker']:<7}{sd:<24}{r['confidence']:<5}{et:02d}ET      "
              f"{r['max_return_pct']:>+5.1f}  {r['current_return_pct']:>+5.1f}  "
              f"{(r.get('vanna_agreement') or '-'):<10}")

    print(f"\n{'='*8} TAKEAWAYS {'='*8}")
    print("Read the **-marked features. Filter ON those, filter OFF the XX ones.")
    print("If you only fire on ** × ** combinations, the noise drops dramatically.")


if __name__ == "__main__":
    main()
