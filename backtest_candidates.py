"""Backtest the candidate-lifecycle hypothesis on historical snapshots.

The candidate-tracking feature only started logging on 2026-05-29. To validate
the "watch -> fire" lifecycle pre-launch (and answer "does longer watching
predict better outcomes"), we replay the detect_setups() pipeline against the
~37k historical snapshots.

Run: `python backtest_candidates.py [--since YYYY-MM-DD] [--ticker NVDA]`

For each ticker, the script:
  1. Pulls all snapshots in time order.
  2. For each snapshot, runs analyze() + detect_setups() with conflict
     resolution + CALIBRATION (so scores match what the live system would emit).
     We pass dynamics=None and recent_alerts=[] — that means flow boosts and
     multi-window context are missing, so the SIMULATED scores skew slightly
     LOWER than production. That's fine: it gives us a conservative estimate
     of how often a candidate appears, and tighter watch-duration bounds.
  3. Tracks an in-memory candidate state keyed by (setup_type, direction,
     target_strike), with the same upsert semantics as upsert_candidate().
  4. On crossing 75, emits a synthetic "fire" event with the watch duration.

Outputs:
  - Total simulated candidates vs simulated fires
  - Sudden fires (watched < 60s) vs gradual fires
  - Watch-duration histogram
  - Cross-reference simulated fires against real alerts_log fires:
    do longer-simulated-watch alerts have better final returns?

This is a pure post-hoc reasoning tool — it does NOT touch the live
setup_candidates table. The live data starts accruing the moment the collector
restarts with the new schema.
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import datetime, timezone, timedelta

from lib.snapshots import connect
from lib.analyzer import analyze
from lib.setups import detect_setups
from lib.conflict_resolver import resolve_setups
from lib.snapshots import _row_to_snapshot  # internal, but we need it
from lib.snapshots import WATCH_THRESHOLD, FIRE_THRESHOLD


def _fmt_dur(sec: float) -> str:
    if sec < 60: return f"{int(sec)}s"
    if sec < 3600: return f"{sec/60:.1f}m"
    return f"{sec/3600:.1f}h"


def replay_ticker(ticker: str, since_ts: float | None) -> dict:
    """Replay one ticker's snapshot history through the detect pipeline.

    Returns a dict with:
      candidates: list of synthetic candidate records (each with
        first_seen, last_seen, max_conf, fired (bool), fire_ts, watch_seconds,
        cycles, final_max_conf, conf_trajectory).
      total_snapshots_processed
    """
    with connect() as c:
        sql = "SELECT * FROM snapshots WHERE ticker = ?"
        args: list = [ticker.upper()]
        if since_ts:
            sql += " AND captured_at >= ?"
            args.append(since_ts)
        sql += " ORDER BY captured_at ASC"
        rows = c.execute(sql, args).fetchall()

    # In-memory candidate state: key -> dict
    live: dict[tuple, dict] = {}
    history: list[dict] = []
    processed = 0

    def _close(key: tuple, reason: str, ts: float):
        rec = live.pop(key, None)
        if rec is None:
            return
        rec["closed_reason"] = reason
        rec["watch_seconds"] = (rec.get("fire_ts") or ts) - rec["first_seen"]
        history.append(rec)

    for row in rows:
        try:
            snap = _row_to_snapshot(row)
            analysis = analyze(snap)
        except Exception:
            continue
        ts = row["captured_at"]
        processed += 1
        try:
            # NOTE: dynamics=None, recent_alerts=[] — see module docstring.
            setups = detect_setups(analysis, None, [])
            resolved = resolve_setups(setups, ticker=ticker)
            actionable = resolved.actionable
        except Exception:
            continue

        seen_keys = set()
        for s in actionable:
            if s.confidence < WATCH_THRESHOLD:
                continue
            key = (s.setup_type, s.direction, round(s.target_strike or 0, 2))
            seen_keys.add(key)
            existing = live.get(key)
            if existing is None:
                live[key] = {
                    "ticker": ticker,
                    "setup_type": s.setup_type,
                    "direction": s.direction,
                    "target_strike": s.target_strike,
                    "first_seen": ts,
                    "last_seen": ts,
                    "first_conf": s.confidence,
                    "max_conf": s.confidence,
                    "cycles": 1,
                    "fired": False,
                    "fire_ts": None,
                    "fire_conf": None,
                    "conf_trajectory": [(ts, s.confidence)],
                }
                if s.confidence >= FIRE_THRESHOLD:
                    live[key]["fired"] = True
                    live[key]["fire_ts"] = ts
                    live[key]["fire_conf"] = s.confidence
                    _close(key, "fired_immediate", ts)
            else:
                existing["last_seen"] = ts
                existing["max_conf"] = max(existing["max_conf"], s.confidence)
                existing["cycles"] += 1
                existing["conf_trajectory"].append((ts, s.confidence))
                # cap trajectory to bound memory
                existing["conf_trajectory"] = existing["conf_trajectory"][-50:]
                if not existing["fired"] and s.confidence >= FIRE_THRESHOLD:
                    existing["fired"] = True
                    existing["fire_ts"] = ts
                    existing["fire_conf"] = s.confidence
                    _close(key, "fired_after_watching", ts)

        # Close stale candidates (not seen this snapshot AND last_seen > 30min ago)
        stale_cutoff = ts - 30 * 60
        for key in list(live.keys()):
            if key not in seen_keys and live[key]["last_seen"] < stale_cutoff:
                _close(key, "dropped_stale", ts)

    # Anything still live at the end is incomplete — record as ongoing
    final_ts = rows[-1]["captured_at"] if rows else 0
    for key in list(live.keys()):
        _close(key, "still_watching_at_eof", final_ts)

    return {"candidates": history, "processed": processed}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", help="YYYY-MM-DD UTC")
    ap.add_argument("--ticker", help="single ticker; default = all distinct tickers in snapshots")
    args = ap.parse_args()

    since_ts = None
    if args.since:
        since_ts = datetime.strptime(args.since, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()

    if args.ticker:
        tickers = [args.ticker.upper()]
    else:
        with connect() as c:
            tickers = [r[0] for r in c.execute(
                "SELECT DISTINCT ticker FROM snapshots ORDER BY ticker").fetchall()]

    print(f"Replaying {len(tickers)} ticker(s)" + (f" since {args.since}" if args.since else "") + "...")
    all_candidates: list[dict] = []
    total_snaps = 0
    for t in tickers:
        r = replay_ticker(t, since_ts)
        all_candidates.extend(r["candidates"])
        total_snaps += r["processed"]
        print(f"  {t}: {r['processed']} snapshots -> {len(r['candidates'])} candidates "
              f"({sum(1 for c in r['candidates'] if c['fired'])} fired)")

    print(f"\nTotal: {total_snaps} snapshots replayed, {len(all_candidates)} candidates simulated.")
    fired = [c for c in all_candidates if c["fired"]]
    not_fired = [c for c in all_candidates if not c["fired"]]
    print(f"  Fired: {len(fired)}   Not-fired (watched but didn't cross 75): {len(not_fired)}")

    if fired:
        print("\n=== WATCH-DURATION BEFORE FIRING ===")
        durations = [c["watch_seconds"] for c in fired if c["watch_seconds"] is not None]
        sudden = [d for d in durations if d < 60]
        short = [d for d in durations if 60 <= d < 300]
        med = [d for d in durations if 300 <= d < 1800]
        long_ = [d for d in durations if d >= 1800]
        print(f"  Sudden (<1m):     {len(sudden):<4}  ({len(sudden)/len(durations)*100:.0f}%)")
        print(f"  Short (1-5m):     {len(short):<4}  ({len(short)/len(durations)*100:.0f}%)")
        print(f"  Medium (5-30m):   {len(med):<4}  ({len(med)/len(durations)*100:.0f}%)")
        print(f"  Long (>=30m):     {len(long_):<4}  ({len(long_)/len(durations)*100:.0f}%)")
        if durations:
            durations_sorted = sorted(durations)
            mid = durations_sorted[len(durations_sorted)//2]
            print(f"  Median watch duration: {_fmt_dur(mid)}")
            print(f"  Mean: {_fmt_dur(sum(durations)/len(durations))}  Max: {_fmt_dur(max(durations))}")

    if not_fired:
        print("\n=== NEAR-MISSES (watched but never crossed 75) ===")
        # By ticker
        by_t = defaultdict(int)
        peak_dist = defaultdict(int)
        for c in not_fired:
            by_t[c["ticker"]] += 1
            peak_dist[c["max_conf"]//5*5] += 1
        print("  Top tickers with near-misses:")
        for t, n in sorted(by_t.items(), key=lambda x: -x[1])[:10]:
            print(f"    {t}: {n}")
        print("  Peak-conf distribution (where they topped out):")
        for bucket in sorted(peak_dist.keys()):
            print(f"    {bucket}-{bucket+4}: {peak_dist[bucket]}")

    # Cross-reference simulated fires with real alerts_log fires for outcome correlation
    print("\n=== CROSS-REF SIMULATED FIRES vs REAL OUTCOMES ===")
    # Build a lookup of real fired alerts to find final returns
    with connect() as c:
        real_rows = c.execute(
            "SELECT ticker, setup_type, direction, target_strike, fired_at, current_return_pct, status "
            "FROM alerts_log WHERE status IN ('hit_target','expired') AND current_return_pct IS NOT NULL"
        ).fetchall()
    real_idx: dict[tuple, list[tuple[float, float]]] = defaultdict(list)
    for r in real_rows:
        k = (r["ticker"], r["setup_type"], r["direction"], round(r["target_strike"] or 0, 2))
        real_idx[k].append((r["fired_at"], r["current_return_pct"]))

    matched = []
    for c in fired:
        k = (c["ticker"], c["setup_type"], c["direction"], round(c["target_strike"] or 0, 2))
        for (rts, ret) in real_idx.get(k, []):
            # match if simulated fire is within 10 min of a real fire (same setup, same key)
            if abs(rts - c["fire_ts"]) < 600:
                matched.append((c["watch_seconds"], ret * 100))
                break
    if matched:
        print(f"  Matched {len(matched)} simulated fires to real outcomes")
        # Bucket by watch duration
        buckets = [
            ("sudden <1m", [r for d, r in matched if d < 60]),
            ("1-5m",       [r for d, r in matched if 60 <= d < 300]),
            ("5-30m",      [r for d, r in matched if 300 <= d < 1800]),
            (">=30m",      [r for d, r in matched if d >= 1800]),
        ]
        print(f"\n  Final-return by simulated watch duration:")
        print(f"  {'bucket':<14}{'n':<6}{'avg final %':<14}{'win %':<10}")
        for label, returns in buckets:
            if not returns: continue
            avg = sum(returns)/len(returns)
            wins = sum(1 for r in returns if r > 5)
            print(f"  {label:<14}{len(returns):<6}{avg:+12.1f}  {wins/len(returns)*100:>6.0f}")
    else:
        print("  No simulated fires matched real alerts_log entries (possible if since-window is too narrow).")

    # Save full candidate dump
    out_path = "backtest_candidates_dump.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump([{**c, "conf_trajectory": c["conf_trajectory"][:20]} for c in all_candidates],
                  f, default=str, indent=1)
    print(f"\nFull dump: {out_path}")


if __name__ == "__main__":
    main()
