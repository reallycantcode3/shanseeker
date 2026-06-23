"""Returns / performance report across every alert ever logged.

Run: `python analyze_alerts.py` (optionally `--since 2026-05-01` or `--ticker TSLA`).

This is the honest scoreboard. It reads alerts_log directly — no inference, no
assumptions. Final return = `current_return_pct` once status moves to
hit_target/expired. MFE = peak favorable, MAE = peak adverse, both in the same
option-leveraged units the tracker writes.

Sections:
  1. Headline — total alerts, resolved %, gross expectancy, win rate.
  2. By setup × direction — the existing "edge gate" view but with FINAL return,
     not just MFE/MAE which both fire on a chop bar.
  3. By ticker — which underlyings the system has edge on vs which destroy it.
  4. By hour-of-day (ET) — when alerts work and when they're noise.
  5. By confidence bucket — does the current score actually rank outcomes?
     (Spoiler: 80-84 is the worst bucket, so no.)
  6. By vanna agreement — is the confluence experiment paying off?
  7. Top 10 winners / losers — concrete examples to inspect.

This is forward-looking infrastructure too: re-run it weekly to see calibration
drift, and the multipliers in `lib/confidence_calibration.py` are derived from
this same data.
"""
from __future__ import annotations

import argparse
import math
from collections import defaultdict
from datetime import datetime, timezone, timedelta

from lib.snapshots import connect
from lib.win_criteria import win_status, is_graded


def wilson_lb(wins: int, n: int, z: float = 1.96) -> float:
    """Lower bound of Wilson score interval — sample-size-honest win rate."""
    if n == 0:
        return 0.0
    p = wins / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (centre - margin) / denom)


# failed_break's target logic was inverted before this date (bullish targets
# BELOW spot — structurally impossible to "win" honestly; the 98% hit rate was
# the bug measuring itself). All failed_break rows fired before the fix are
# void and excluded from every table. 2026-06-09 00:00 ET.
FAILED_BREAK_FIX_TS = datetime(2026, 6, 9, 4, 0, tzinfo=timezone.utc).timestamp()


def _fetch(since_ts: float | None, ticker: str | None) -> list[dict]:
    where = ["current_return_pct is not null", "status in ('hit_target','expired')",
             # exclude pre-fix failed_break (see FAILED_BREAK_FIX_TS)
             f"not (setup_type = 'failed_break' and fired_at < {FAILED_BREAK_FIX_TS})"]
    args: list = []
    if since_ts:
        where.append("fired_at >= ?")
        args.append(since_ts)
    if ticker:
        where.append("ticker = ?")
        args.append(ticker.upper())
    # NOTE (2026-06-10): current_return_pct / max_return_pct track up to 8h
    # for 0DTE INCLUDING overnight gaps — 67% of measured 0DTE peaks arrived
    # after the option expired. The *_session columns cap at the instrument's
    # tradeable window (0dte: same-day 16:00 ET). ALL calibration re-derives
    # should rank on fin_session_pct / mfe_session_pct, not the full-window
    # columns — rankings INVERT between the two (see 2026-06-10 session).
    sql = f"""
        select fired_at, ticker, setup_type, direction, confidence,
               target_strike, entry_spot, current_return_pct,
               max_return_pct, min_return_pct, status, vanna_agreement,
               first_touch, would_stop_out, time_to_mfe_sec, time_to_mae_sec,
               mfe_session_pct, mae_session_pct, fin_session_pct,
               time_to_mfe_session_sec, first_touch_session
        from alerts_log
        where {' and '.join(where)}
        order by fired_at desc
    """
    with connect() as c:
        return [dict(r) for r in c.execute(sql, args).fetchall()]


try:
    import zoneinfo as _zi
    _ET_ZONE = _zi.ZoneInfo("America/New_York")
except Exception:
    _ET_ZONE = None


def _hour_et(ts: float) -> int:
    # Real America/New_York hour (2026-06-10) — the old crude UTC-5 shifted
    # every summer bucket label by one hour. Must stay in lockstep with
    # confidence_calibration._hour_et: this script derives the table that
    # module applies.
    if _ET_ZONE is not None:
        return datetime.fromtimestamp(ts, tz=_ET_ZONE).hour
    return (datetime.fromtimestamp(ts, tz=timezone.utc) - timedelta(hours=4)).hour


def _agg(rows: list[dict], keyfn) -> list[tuple]:
    g: dict = defaultdict(list)
    for r in rows:
        g[keyfn(r)].append(r)
    out = []
    for k, v in g.items():
        n = len(v)
        wins = sum(1 for r in v if r["current_return_pct"] > 0.05)
        losses = sum(1 for r in v if r["current_return_pct"] < -0.05)
        avg_final = sum(r["current_return_pct"] for r in v) / n * 100
        avg_mfe = sum(r["max_return_pct"] for r in v) / n * 100
        avg_mae = sum(r["min_return_pct"] for r in v) / n * 100
        # expectancy: (win_rate × avg_win) - (loss_rate × |avg_loss|)
        win_returns = [r["current_return_pct"] for r in v if r["current_return_pct"] > 0]
        loss_returns = [r["current_return_pct"] for r in v if r["current_return_pct"] < 0]
        avg_win = sum(win_returns) / len(win_returns) * 100 if win_returns else 0
        avg_loss = sum(loss_returns) / len(loss_returns) * 100 if loss_returns else 0
        wp = wins / n
        wlb = wilson_lb(wins, n)
        out.append((k, n, avg_final, wp * 100, wlb * 100, avg_win, avg_loss, avg_mfe, avg_mae))
    return out


def _print_table(title: str, header: tuple, rows: list[tuple], sort_idx: int = 2, fmt=None):
    print(f"\n{'='*8} {title} {'='*8}")
    print(("{:<22}" * len(header)).format(*header))
    rows = sorted(rows, key=lambda r: r[sort_idx] if r[sort_idx] is not None else -1e9, reverse=True)
    for r in rows:
        cells = []
        for i, v in enumerate(r):
            if isinstance(v, float):
                cells.append(f"{v:+.1f}" if i not in (1,) else f"{v:.0f}")
            else:
                cells.append(str(v))
        print(("{:<22}" * len(header)).format(*cells))


def verdict(n: int, avg_final: float, wlb: float) -> str:
    """One-word verdict mirroring edge_gate's spirit but expectancy-first."""
    if n < 15:
        return "WATCH"
    if avg_final < -5:
        return "SUPPRESS"
    if n >= 30 and avg_final >= 5 and wlb >= 40:
        return "PROVEN"
    return "WATCH"


def playable_win_report(since_ts: float | None, ticker: str | None) -> None:
    """Scoreboard on the CANONICAL win metric: playable +20% contract-price gain.

    Win = option premium peaked >= +20% within the tradeable window AND price did
    not go adverse/stop first (lib.win_criteria.win_status). Only rows with a
    trusted premium stamp (yf/yf_alt) are gradeable — the rest are 'ungraded'
    (excluded, never counted as losses). This is the metric the system grades on
    now; 'hit_target' below is the legacy underlying-target proxy, kept for
    contrast.
    """
    where = ["status in ('hit_target','expired')",
             f"not (setup_type='failed_break' and fired_at < {FAILED_BREAK_FIX_TS})"]
    args: list = []
    if since_ts:
        where.append("fired_at >= ?"); args.append(since_ts)
    if ticker:
        where.append("ticker = ?"); args.append(ticker.upper())
    sql = f"""select setup_type, direction, confidence, raw_confidence,
                     option_premium_at_fire, option_premium_peak, option_premium_source,
                     first_touch_session, would_stop_out_session, first_touch, would_stop_out
              from alerts_log where {' and '.join(where)}"""
    with connect() as c:
        rows = [dict(r) for r in c.execute(sql, args).fetchall()]
    for r in rows:
        r["win"] = win_status(r)
    graded = [r for r in rows if r["win"] is not None]
    if not graded:
        print("\nNo premium-graded rows for playable-win (no trusted option premium stamped).")
        return

    def bucket(cf):
        if cf < 85: return "<85"
        if cf < 90: return "85-89"
        if cf < 95: return "90-94"
        if cf < 100: return "95-99"
        return "100"

    print(f"\n{'='*8} PLAYABLE WIN (>=20% contract gain, session-capped) {'='*8}")
    print(f"resolved={len(rows)}  premium-graded={len(graded)}  ungraded={len(rows)-len(graded)} "
          f"({(len(rows)-len(graded))/len(rows)*100:.0f}% blind)")
    wins = sum(1 for r in graded if r["win"])
    print(f"overall playable-win rate: {wins/len(graded)*100:.0f}%  ({wins}/{len(graded)})")
    # correlation: does confidence rank the new metric?
    cf = [r["confidence"] for r in graded]; w = [1 if r["win"] else 0 for r in graded]
    n = len(graded); mc = sum(cf)/n; mw = sum(w)/n
    cov = sum((a-mc)*(b-mw) for a, b in zip(cf, w))
    sc = math.sqrt(sum((a-mc)**2 for a in cf)); sw = math.sqrt(sum((b-mw)**2 for b in w))
    if sc and sw:
        print(f"corr(confidence, playable_win) = {cov/(sc*sw):+.3f}  "
              f"(if this isn't clearly positive, the score doesn't rank wins)")

    g: dict = defaultdict(list)
    for r in graded: g[bucket(r["confidence"])].append(r)
    print(f"\n{'band':<8}{'n':>5}{'playable_win%':>15}")
    for b in ["<85", "85-89", "90-94", "95-99", "100"]:
        v = g.get(b)
        if not v: continue
        print(f"{b:<8}{len(v):>5}{sum(1 for r in v if r['win'])/len(v)*100:>14.0f}%")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="YYYY-MM-DD (UTC) earliest fired_at")
    ap.add_argument("--ticker", help="filter to one ticker")
    args = ap.parse_args()

    since_ts = None
    if args.since:
        since_ts = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()

    rows = _fetch(since_ts, args.ticker)
    if not rows:
        print("No resolved alerts match the filter.")
        return

    # 1. Headline
    n = len(rows)
    wins = sum(1 for r in rows if r["current_return_pct"] > 0.05)
    losses = sum(1 for r in rows if r["current_return_pct"] < -0.05)
    avg_final = sum(r["current_return_pct"] for r in rows) / n * 100
    first = datetime.fromtimestamp(min(r["fired_at"] for r in rows), tz=timezone.utc).date()
    last = datetime.fromtimestamp(max(r["fired_at"] for r in rows), tz=timezone.utc).date()
    print("="*60)
    print(f"  ALERTS PERFORMANCE -- {first} to {last}")
    print("="*60)
    print(f"  Resolved alerts:     {n}")
    print(f"  Wins (>+5%):         {wins}  ({wins/n*100:.1f}%)")
    print(f"  Losses (<-5%):       {losses}  ({losses/n*100:.1f}%)")
    print(f"  Pushes:              {n - wins - losses}")
    print(f"  Avg final return:    {avg_final:+.2f}%  (option-leveraged units)")
    print(f"  Wilson LB win rate:  {wilson_lb(wins, n)*100:.1f}%")
    print(f"  Note: 'return' here = current_return_pct as the tracker writes it (a")
    print(f"        leverage-proxy on the spot move, NOT a tradeable option P/L).")

    # 2. By setup × direction
    h = ("setup×dir", "n", "final%", "win%", "win_LB%", "avg_win%", "avg_loss%", "MFE%", "MAE%")
    g = _agg(rows, lambda r: f"{r['setup_type']} {r['direction']}")
    table = [(k, n_, af, wp, wlb, aw, al, mfe, mae) for (k, n_, af, wp, wlb, aw, al, mfe, mae) in g]
    # add verdict column
    table_v = [(*row, verdict(row[1], row[2], row[4])) for row in table]
    print(f"\n{'='*8} BY SETUP x DIRECTION {'='*8}")
    print("{:<26}{:<6}{:<10}{:<8}{:<10}{:<12}{:<12}{:<10}{:<10}{:<10}".format(
        "setup x dir","n","final%","win%","win_LB%","avg_win%","avg_loss%","MFE%","MAE%","verdict"))
    for row in sorted(table_v, key=lambda r: r[2], reverse=True):
        k, n_, af, wp, wlb, aw, al, mfe, mae, v = row
        print(f"{k:<26}{n_:<6}{af:>+8.1f}  {wp:>5.0f}   {wlb:>6.1f}    {aw:>+8.1f}    {al:>+8.1f}    {mfe:>+6.1f}    {mae:>+6.1f}    {v}")

    # 3. By ticker (n>=10)
    g = _agg(rows, lambda r: r["ticker"])
    print(f"\n{'='*8} BY TICKER (n>=10) {'='*8}")
    print("{:<10}{:<6}{:<10}{:<8}{:<10}{:<12}{:<10}".format("ticker","n","final%","win%","win_LB%","avg_loss%","verdict"))
    for k, n_, af, wp, wlb, aw, al, mfe, mae in sorted(g, key=lambda r: r[2], reverse=True):
        if n_ < 10: continue
        v = verdict(n_, af, wlb)
        print(f"{k:<10}{n_:<6}{af:>+8.1f}  {wp:>5.0f}   {wlb:>6.1f}    {al:>+8.1f}    {v}")

    # 4. By hour-of-day
    g = _agg(rows, lambda r: _hour_et(r["fired_at"]))
    print(f"\n{'='*8} BY HOUR-OF-DAY (ET, n>=5) {'='*8}")
    print("{:<8}{:<6}{:<10}{:<8}{:<10}".format("hour","n","final%","win%","verdict"))
    for k, n_, af, wp, wlb, aw, al, mfe, mae in sorted(g, key=lambda r: r[0]):
        if n_ < 5: continue
        v = verdict(n_, af, wlb)
        print(f"{k:02d}ET    {n_:<6}{af:>+8.1f}  {wp:>5.0f}   {wlb:>6.1f}    {v}")

    # 5. By confidence bucket
    def conf_bucket(r):
        c = r["confidence"]
        if c < 70: return "60-69"
        if c < 75: return "70-74"
        if c < 80: return "75-79"
        if c < 85: return "80-84"
        if c < 90: return "85-89"
        if c < 95: return "90-94"
        if c < 100: return "95-99"
        return "100"
    g = _agg(rows, conf_bucket)
    print(f"\n{'='*8} BY RAW CONFIDENCE BUCKET {'='*8}")
    print("(if this isn't monotone in final%, the score is broken)")
    print("{:<10}{:<6}{:<10}{:<8}{:<10}".format("bucket","n","final%","win%","win_LB%"))
    for k, n_, af, wp, wlb, *_ in sorted(g, key=lambda r: r[0]):
        print(f"{k:<10}{n_:<6}{af:>+8.1f}  {wp:>5.0f}   {wlb:>6.1f}")

    # 6. By vanna agreement
    g = _agg(rows, lambda r: r["vanna_agreement"] or "none")
    print(f"\n{'='*8} BY VANNA AGREEMENT {'='*8}")
    print("{:<12}{:<6}{:<10}{:<8}".format("agreement","n","final%","win%"))
    for k, n_, af, wp, *_ in sorted(g, key=lambda r: r[2], reverse=True):
        print(f"{k:<12}{n_:<6}{af:>+8.1f}  {wp:>5.0f}")

    # 6b. FIRST-TOUCH AUDIT — the playability filter. Without this every "win"
    # is suspect because we couldn't tell whether MFE or MAE happened first.
    print(f"\n{'='*8} FIRST-TOUCH (playability) {'='*8}")
    print("Did spot move +0.5% favorable BEFORE -0.5% adverse? If not, the trade")
    print("would have stopped out before capturing the MFE. (stop_pct = 0.5%)")
    print()
    by_ft: dict = {"favorable": [], "adverse": [], "tie": [], "flat": [], None: []}
    for r in rows:
        ft = r.get("first_touch")
        by_ft.setdefault(ft, []).append(r)
    print("{:<14}{:<6}{:<12}{:<10}{:<10}".format("first_touch","n","avg_final%","avg_MFE%","avg_MAE%"))
    for ft in ("favorable", "adverse", "tie", "flat", None):
        v = by_ft.get(ft) or []
        if not v: continue
        n_ = len(v)
        af = sum(r["current_return_pct"] for r in v)/n_*100
        amfe = sum(r["max_return_pct"] for r in v)/n_*100
        amae = sum(r["min_return_pct"] for r in v)/n_*100
        label = ft if ft else "untracked"
        print(f"{label:<14}{n_:<6}{af:>+8.1f}    {amfe:>+6.1f}    {amae:>+6.1f}")

    # The brutal cut: of the "winners" by MFE, how many were stopped out first?
    big_mfe = [r for r in rows if r["max_return_pct"] is not None and r["max_return_pct"] >= 0.10]
    if big_mfe:
        stopped = [r for r in big_mfe if r.get("would_stop_out") == 1]
        print(f"\nOf alerts with MFE >= +10%: {len(big_mfe)} total, "
              f"{len(stopped)} would have stopped out FIRST "
              f"({len(stopped)/len(big_mfe)*100:.0f}% of 'winners' unplayable)")

    # Playable expectancy: filter out stopped-out + recompute headline
    playable = [r for r in rows if r.get("would_stop_out") != 1 and r.get("first_touch") != "adverse"]
    if playable:
        np = len(playable)
        wp = sum(1 for r in playable if r["current_return_pct"] > 0.05)
        avgp = sum(r["current_return_pct"] for r in playable)/np*100
        print(f"\nPLAYABLE-only headline (first_touch != adverse): "
              f"n={np}, win={wp/np*100:.0f}%, avg_final={avgp:+.1f}%")
        print(f"(vs unfiltered headline: n={n}, win={wins/n*100:.0f}%, avg_final={avg_final:+.1f}%)")

    # 7. Top winners / losers
    by_final = sorted(rows, key=lambda r: r["current_return_pct"], reverse=True)
    print(f"\n{'='*8} TOP 10 WINNERS (by final return) {'='*8}")
    print("{:<18}{:<8}{:<26}{:<6}{:<10}{:<10}".format("when","ticker","setup x dir","conf","strike","final%"))
    for r in by_final[:10]:
        dt = datetime.fromtimestamp(r["fired_at"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
        sd = f"{r['setup_type']} {r['direction']}"
        strike = f"{r['target_strike']:.1f}" if r['target_strike'] else "-"
        print(f"{dt:<18}{r['ticker']:<8}{sd:<26}{r['confidence']:<6}{strike:<10}{r['current_return_pct']*100:+.1f}")
    print(f"\n{'='*8} TOP 10 LOSERS (by final return) {'='*8}")
    print("{:<18}{:<8}{:<26}{:<6}{:<10}{:<10}".format("when","ticker","setup x dir","conf","strike","final%"))
    for r in by_final[-10:]:
        dt = datetime.fromtimestamp(r["fired_at"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
        sd = f"{r['setup_type']} {r['direction']}"
        strike = f"{r['target_strike']:.1f}" if r['target_strike'] else "-"
        print(f"{dt:<18}{r['ticker']:<8}{sd:<26}{r['confidence']:<6}{strike:<10}{r['current_return_pct']*100:+.1f}")

    # Canonical win metric (playable +20% contract gain) — the one we grade on now.
    playable_win_report(since_ts, args.ticker)

    print("\nDone. Re-run anytime to refresh.")


if __name__ == "__main__":
    main()
