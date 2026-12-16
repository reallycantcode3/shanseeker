"""Swing-pick post-hoc grader.

Builds the data the swing edge gate needs. For every pick the scanner has
ever surfaced, walks daily bars after the first-called date and records
which of {hit_t1, hit_t2, hit_stop, expired} fired first.

This is the SWING analog of `signal_outcomes` (day-trade). It is the only
honest way to know whether a setup × direction bucket actually works — raw
"hit T1 sometimes" win-rate without payoff context is the noise we already
got burned on in day-trade (the conf 80-84 lesson).

Run shapes:
  - python -m lib.swing_outcomes backfill   → grade EVERY historical pick
  - python -m lib.swing_outcomes nightly    → grade only pending/new picks
  - lib.swing_outcomes.grade_one(...)       → grade a single pick (testable)
  - lib.swing_outcomes.bucket_stats()       → per-(setup,direction) rollup

Grading window: 30 calendar days from first_called_date. Real swing trades
are 1-4 weeks; 30 days is generous enough to catch slow movers without
contaminating outcomes with regime-change noise.

Source of truth for bars: InsightSentry daily (was yfinance until 2026-12-16). Best-effort — a ticker that 404s
gets `outcome='pending'` rather than crashing the run, so the grader is
idempotent.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from .snapshots import connect

log = logging.getLogger("swing_outcomes")

ET = timezone(timedelta(hours=-4))

# How many calendar days we observe a pick before marking 'expired'.
# Picks are 1-4 week ideas; 30 gives a margin for slow movers without
# contaminating outcomes with month-out regime change.
OBSERVATION_DAYS = 30


_IS_BARS_CACHE: dict = {}


def _yf_daily_bars(ticker: str, start_date: str, end_date: str):
    """Daily OHLC bars for the observation window [start_date, end_date).

    2026-12-16: InsightSentry daily bars (No-Yahoo rule; was yfinance). Name kept for callers.
    Returns a list of {date, high, low, close} dicts in chronological order, None on hard failure.
    One fetch per ticker per process (a backfill grades many picks of the same ticker).
    """
    from zoneinfo import ZoneInfo
    t = ticker.upper()
    key = (t, datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d"))   # fresh bars every ET day
    bars = _IS_BARS_CACHE.get(key)
    if bars is None:
        try:
            from .config import is_symbol
            from .insightsentry import InsightSentryClient
            bars = InsightSentryClient().series(is_symbol(t), bar_type="day", bar_interval=1,
                                                allow_fallback=False)
        except Exception as e:
            log.debug("IS daily bars fetch failed for %s: %s", t, e)
            return None
        _IS_BARS_CACHE.clear() if len(_IS_BARS_CACHE) > 2000 else None
        _IS_BARS_CACHE[key] = bars
    out = []
    for b in bars or []:
        d = b.t.strftime("%Y-%m-%d")
        if start_date <= d < end_date and b.h and b.l and b.c:
            out.append({"date": d, "high": float(b.h), "low": float(b.l), "close": float(b.c)})
    return out or None


def _grade_path(direction: str, entry_mid: float, t1: float, t2: float,
                stop: float, bars: list,
                entry_low: Optional[float] = None,
                entry_high: Optional[float] = None,
                window_complete: bool = True) -> dict:
    """Walk daily bars in order. First event wins.

    For bullish: T1 hit when bar.high ≥ T1; stop hit when bar.low ≤ stop.
    For bearish: T1 hit when bar.low  ≤ T1; stop hit when bar.high ≥ stop.

    If the SAME bar's high AND low straddle T1 and stop both (rare for
    well-spaced levels but possible on big swing days), we credit the stop —
    a real trader wouldn't have been filled at T1 in that ambiguous case.
    Conservative grading reflects honest expectancy.

    REALISM FIXES (2026-06-10):
      1. ENTRY-TOUCH REQUIRED — picks are limit-zone entries; grading starts
         at the first bar whose range overlaps [entry_low, entry_high]. A
         pick that never trades back into its zone is 'no_fill', not a win
         or a loss. The old grader assumed an instant fill at entry_mid,
         crediting T1s on gap-and-go moves nobody could have entered and
         stop-outs on trades that never existed.
      2. PENDING vs EXPIRED — 'expired' only after the full OBSERVATION_DAYS
         window has elapsed. A 4-day-old pick with no touch is 'pending'.
         The old grader marked young picks 'expired', censoring them into
         the loss-ish bucket.
    """
    # ── entry-touch gate ──
    if entry_low and entry_high:
        lo, hi = min(entry_low, entry_high), max(entry_low, entry_high)
        fill_idx = None
        for i, b in enumerate(bars):
            if b["low"] <= hi and b["high"] >= lo:
                fill_idx = i
                break
        if fill_idx is None:
            return {
                "outcome": "no_fill" if window_complete else "pending",
                "hit_t1_date": None, "hit_t2_date": None, "hit_stop_date": None,
                "days_to_outcome": None,
                "max_favorable_pct": 0.0, "max_adverse_pct": 0.0,
                "bars_observed": len(bars),
            }
        bars = bars[fill_idx:]
    if direction == "bullish":
        hit_t1_fn = lambda b: b["high"] >= t1
        hit_t2_fn = lambda b: b["high"] >= t2
        hit_stop_fn = lambda b: b["low"] <= stop
        favorable_fn = lambda b: (b["high"] - entry_mid) / entry_mid * 100
        adverse_fn = lambda b: (b["low"] - entry_mid) / entry_mid * 100
    else:
        hit_t1_fn = lambda b: b["low"] <= t1
        hit_t2_fn = lambda b: b["low"] <= t2
        hit_stop_fn = lambda b: b["high"] >= stop
        favorable_fn = lambda b: (entry_mid - b["low"]) / entry_mid * 100
        adverse_fn = lambda b: (entry_mid - b["high"]) / entry_mid * 100

    mfe = 0.0
    mae = 0.0
    hit_t1_date = hit_t2_date = hit_stop_date = None
    outcome = "expired"
    days_to_outcome = None

    for i, b in enumerate(bars):
        mfe = max(mfe, favorable_fn(b))
        mae = min(mae, adverse_fn(b))
        # First-touch grading: stop > T1 priority in the ambiguous bar case.
        if hit_stop_fn(b) and hit_t1_date is None:
            hit_stop_date = b["date"]
            outcome = "hit_stop"
            days_to_outcome = i + 1
            break
        if hit_t1_fn(b) and hit_t1_date is None:
            hit_t1_date = b["date"]
            days_to_outcome = i + 1
            outcome = "hit_t1"
            # Don't break — continue to see if T2 hits later in window
        if hit_t2_fn(b) and hit_t2_date is None and hit_t1_date is not None:
            hit_t2_date = b["date"]
            outcome = "hit_t2"
            days_to_outcome = i + 1
            break

    # A young pick that hasn't resolved isn't 'expired' — it's still live.
    if outcome == "expired" and not window_complete:
        outcome = "pending"

    return {
        "outcome": outcome,
        "hit_t1_date": hit_t1_date,
        "hit_t2_date": hit_t2_date,
        "hit_stop_date": hit_stop_date,
        "days_to_outcome": days_to_outcome,
        "max_favorable_pct": round(mfe, 2),
        "max_adverse_pct": round(mae, 2),
        "bars_observed": len(bars),
    }


def grade_one(pick: dict, first_called_date: str) -> Optional[dict]:
    """Grade a single pick. `pick` is a row from picks_json with:
        ticker, setup, direction, entry_low/high, target_1/2, stop, confidence, score.

    Returns the outcome dict, or None if bars couldn't be fetched.
    """
    ticker = pick.get("ticker")
    direction = pick.get("direction")
    if not ticker or direction not in ("bullish", "bearish"):
        return None
    entry_low = pick.get("entry_low") or 0
    entry_high = pick.get("entry_high") or 0
    t1 = pick.get("target_1") or 0
    t2 = pick.get("target_2") or 0
    stop = pick.get("stop") or 0
    if not (entry_low and entry_high and t1 and stop):
        return None
    entry_mid = (entry_low + entry_high) / 2

    start_date = first_called_date
    end_dt = datetime.strptime(first_called_date, "%Y-%m-%d") + timedelta(days=OBSERVATION_DAYS)
    end_date = end_dt.strftime("%Y-%m-%d")
    window_complete = datetime.now(timezone.utc) >= end_dt.replace(tzinfo=timezone.utc)

    bars = _yf_daily_bars(ticker, start_date, end_date)
    if bars is None:
        return None
    if not bars:
        # ticker resolved but no bars — could be holiday window; mark pending.
        return {"outcome": "pending", "bars_observed": 0,
                "max_favorable_pct": 0, "max_adverse_pct": 0,
                "days_to_outcome": None,
                "hit_t1_date": None, "hit_t2_date": None, "hit_stop_date": None}

    return _grade_path(direction, entry_mid, t1, t2, stop, bars,
                        entry_low=entry_low, entry_high=entry_high,
                        window_complete=window_complete)


def _iter_picks_with_first_dates():
    """Yield (first_called_date, pick) for every (ticker, setup, direction) the
    scanner has ever surfaced. First call wins — if AAPL base_breakout bullish
    appeared on 11 scans, we grade the May-18 entry levels, not the latest.
    """
    with connect() as c:
        scans = sorted([dict(r) for r in c.execute(
            "SELECT date_str, picks_json FROM swing_watchlist "
            "WHERE method='swing_scan' ORDER BY date_str ASC"
        ).fetchall()], key=lambda s: s["date_str"])

    seen: set[tuple] = set()
    for s in scans:
        try:
            picks = json.loads(s["picks_json"])
        except Exception:
            log.warning("bad picks_json on %s", s["date_str"])
            continue
        for p in picks:
            key = (p.get("ticker"), p.get("setup"), p.get("direction"))
            if not all(key) or key in seen:
                continue
            seen.add(key)
            yield s["date_str"], p


def upsert_outcome(first_called_date: str, pick: dict, outcome: dict) -> None:
    """Persist a graded pick. Uses UNIQUE (date,ticker,setup,direction) — re-runs
    are idempotent (latest grading wins for that bucket)."""
    now = time.time()
    with connect() as c:
        c.execute(
            """INSERT INTO swing_outcomes
                (first_called_date, ticker, setup, direction, confidence, score,
                 entry_low, entry_high, target_1, target_2, stop, ideal_dte,
                 outcome, hit_t1_date, hit_t2_date, hit_stop_date,
                 days_to_outcome, max_favorable_pct, max_adverse_pct,
                 bars_observed, graded_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(first_called_date, ticker, setup, direction)
               DO UPDATE SET
                 outcome=excluded.outcome,
                 hit_t1_date=excluded.hit_t1_date,
                 hit_t2_date=excluded.hit_t2_date,
                 hit_stop_date=excluded.hit_stop_date,
                 days_to_outcome=excluded.days_to_outcome,
                 max_favorable_pct=excluded.max_favorable_pct,
                 max_adverse_pct=excluded.max_adverse_pct,
                 bars_observed=excluded.bars_observed,
                 graded_at=excluded.graded_at""",
            (first_called_date, pick.get("ticker"), pick.get("setup"),
             pick.get("direction"), pick.get("confidence"), pick.get("score"),
             pick.get("entry_low"), pick.get("entry_high"),
             pick.get("target_1"), pick.get("target_2"),
             pick.get("stop"), pick.get("ideal_dte"),
             outcome["outcome"], outcome["hit_t1_date"], outcome["hit_t2_date"],
             outcome["hit_stop_date"], outcome["days_to_outcome"],
             outcome["max_favorable_pct"], outcome["max_adverse_pct"],
             outcome["bars_observed"], now),
        )


def backfill(*, only_missing: bool = False, sleep_s: float = 0.3) -> dict:
    """Grade every (ticker, setup, direction) the scanner has ever surfaced.

    `only_missing=True` skips picks already graded (useful for incremental
    nightly runs). The default re-grades everything (catches mid-window
    refreshes — a pick from yesterday may have hit T1 today).

    `sleep_s` paces yfinance to avoid rate-limit grouchiness.
    """
    stats = {"graded": 0, "skipped": 0, "errors": 0,
             "by_outcome": {"hit_t1": 0, "hit_t2": 0, "hit_stop": 0,
                             "expired": 0, "pending": 0, "no_fill": 0}}

    if only_missing:
        with connect() as c:
            # Unresolved states get re-graded on nightly runs: pending/no_fill
            # can still resolve, and hit_t1 can upgrade to hit_t2.
            existing = {(r["first_called_date"], r["ticker"], r["setup"], r["direction"])
                          for r in c.execute(
                            "SELECT first_called_date,ticker,setup,direction "
                            "FROM swing_outcomes WHERE outcome NOT IN "
                            "('pending','no_fill','hit_t1')"
                          ).fetchall()}
    else:
        existing = set()

    for first_date, pick in _iter_picks_with_first_dates():
        key = (first_date, pick.get("ticker"), pick.get("setup"), pick.get("direction"))
        if key in existing:
            stats["skipped"] += 1
            continue
        try:
            outcome = grade_one(pick, first_date)
            if outcome is None:
                stats["errors"] += 1
                continue
            upsert_outcome(first_date, pick, outcome)
            stats["graded"] += 1
            stats["by_outcome"][outcome["outcome"]] = (
                stats["by_outcome"].get(outcome["outcome"], 0) + 1
            )
            log.info("graded %s %s %s (%s) → %s  MFE=%.2f%% MAE=%.2f%%",
                     pick.get("ticker"), pick.get("setup"), pick.get("direction"),
                     first_date, outcome["outcome"],
                     outcome["max_favorable_pct"], outcome["max_adverse_pct"])
        except Exception as e:
            log.warning("grade failed %s: %s", pick.get("ticker"), e)
            stats["errors"] += 1
        time.sleep(sleep_s)
    return stats


def bucket_stats() -> list[dict]:
    """Per-(setup, direction) rollup. Returns rows ranked by n desc with:
        n, hit_t1_n, hit_stop_n, expired_n, avg_mfe, avg_mae, edge_ratio.
    Powers the swing-edge gate downstream.
    """
    with connect() as c:
        rows = c.execute(
            """SELECT setup, direction,
                   COUNT(*) n,
                   SUM(CASE WHEN outcome IN ('hit_t1','hit_t2') THEN 1 ELSE 0 END) hit_t1_n,
                   SUM(CASE WHEN outcome='hit_t2' THEN 1 ELSE 0 END) hit_t2_n,
                   SUM(CASE WHEN outcome='hit_stop' THEN 1 ELSE 0 END) hit_stop_n,
                   SUM(CASE WHEN outcome='expired' THEN 1 ELSE 0 END) expired_n,
                   SUM(CASE WHEN outcome='no_fill' THEN 1 ELSE 0 END) no_fill_n,
                   AVG(CASE WHEN outcome != 'no_fill' THEN max_favorable_pct END) avg_mfe,
                   AVG(CASE WHEN outcome != 'no_fill' THEN max_adverse_pct END) avg_mae
              FROM swing_outcomes
             WHERE outcome != 'pending'
             GROUP BY setup, direction
             ORDER BY n DESC""").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        mfe = d["avg_mfe"] or 0
        mae = d["avg_mae"] or 0
        d["edge_ratio"] = round(mfe / abs(mae), 2) if mae else 0
        # Rates over FILLED picks only — a no_fill is a missed idea, not a
        # win or a loss; mixing it in deflates hit rates dishonestly.
        n_filled = d["n"] - (d["no_fill_n"] or 0)
        d["n_filled"] = n_filled
        d["hit_rate"] = round(d["hit_t1_n"] / n_filled, 3) if n_filled else 0
        out.append(d)
    return out


# ───────── CLI ─────────

def _main():
    import argparse
    p = argparse.ArgumentParser(description="Swing-pick outcome grader")
    p.add_argument("mode", choices=["backfill", "nightly", "stats"],
                    help="backfill = re-grade everything · nightly = only new · stats = print rollup")
    p.add_argument("--sleep", type=float, default=0.3,
                    help="seconds between yfinance calls")
    args = p.parse_args()

    logging.basicConfig(level=logging.INFO,
                         format="%(asctime)s %(levelname)-7s %(message)s")

    if args.mode == "stats":
        print(f"  {'setup':<22} {'dir':<8} {'n':>4} {'hit%':>5} {'stop':>5} "
              f"{'exp':>5} {'avgMFE':>8} {'avgMAE':>8} {'edge':>5}")
        print("  " + "-" * 80)
        for r in bucket_stats():
            print(f"  {r['setup']:<22} {r['direction']:<8} {r['n']:>4} "
                  f"{r['hit_rate']*100:>4.0f}% {r['hit_stop_n']:>5} {r['expired_n']:>5} "
                  f"{r['avg_mfe']:>+7.2f}% {r['avg_mae']:>+7.2f}% {r['edge_ratio']:>5.2f}")
        return

    only_missing = (args.mode == "nightly")
    stats = backfill(only_missing=only_missing, sleep_s=args.sleep)
    print(f"\nGrading complete:")
    print(f"  graded:  {stats['graded']}")
    print(f"  skipped: {stats['skipped']}")
    print(f"  errors:  {stats['errors']}")
    print(f"  by outcome: {stats['by_outcome']}")


if __name__ == "__main__":
    _main()
