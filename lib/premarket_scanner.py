"""Premarket scanner — picks today's 15-ticker watchlist from the S&P 100 universe.

Three-phase scan:

  Phase 1 (fast, no GEX API): cheap signals from already-available data
    - Gap % from prev close (InsightSentry daily + 1m bars)
    - Premarket volume vs 20-day avg
    - Overnight smart-money flow (alerts captured by flow_stream.py last night)
    → Composite "phase1_score". Take top 30 candidates.

  Phase 2 (selective GEX): fetch Bullflow netgex only for top 30
    - Total net GEX shift vs the most recent prior snapshot (overnight change)
    - Spot proximity to a major +GEX wall or gamma flip
    → Adds to score → final ranked list

  Phase 3: persist top 15 to `daily_watchlist`, render the report

  Total wall-clock time at S&P 100 + 30 GEX candidates ≈ 3-4 min.

The scoring is intentionally explainable: every ticker gets a breakdown of
which signals contributed how many points, surfaced on the /premarket page.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone, timedelta
from typing import Optional

from .bullflow import Bullflow
from .snapshots import connect, latest_snapshot, snapshot_at_prev_close
from .universe import SP100, SHARE_CLASS_EQUIVALENTS
from .flow_quality import classify_alert

log = logging.getLogger("premarket")

# Scoring weights (max points per component)
W_GAP = 30
W_FLOW = 25
W_GEX_SHIFT = 20
W_KING_TARGET = 20         # NEW — king node not yet acquired in today's range
W_PM_VOL = 15
W_GEX_PROXIMITY = 10

# Phase 1 → Phase 2 cutoff
PHASE2_CANDIDATES = 30
PHASE1_WORKERS = 4      # 2026-12-01: parallel chart fetches
PHASE2_SPACING_S = 2.0   # 2026-12-01: was 5.5 (trial-key limit)

# Final-pick policy (changed 2026-05-18):
#   The premarket scanner used to pick a fresh top-15 every day, churning the
#   runtime watchlist constantly. Now it returns a STABLE base list + a small
#   number of hot adds from the scan ranking. This keeps the daily journal,
#   paper trader, and ticker pages consistent day-to-day while still surfacing
#   the most opportunistic non-base names.
HOT_ADDS = 2                # how many top-ranked non-base tickers to add
FINAL_PICKS = None          # kept for backwards-compat in callers; not used now

# Premarket GEX is 0-1 DTE only — dealer positioning that matters TODAY lives
# in front-week strikes, not in monthlies that won't be touched. Adaptive
# fallback (in filter_to_weekly) widens to 7 DTE if a name has no 0-1 DTE
# expiries (weekly-only tickers like PLTR, HOOD, MSTR).
PREMARKET_DTE_MAX = 1

# Overnight flow window: last close → now (~16h)
OVERNIGHT_HOURS = 16


@dataclass
class TickerSignals:
    """Per-ticker signals collected during the scan, scored to a pm_score."""
    ticker: str
    # Phase 1 inputs
    prev_close: Optional[float] = None
    pm_price: Optional[float] = None
    gap_pct: Optional[float] = None
    pm_volume: Optional[float] = None
    avg_volume_20d: Optional[float] = None
    pm_volume_ratio: Optional[float] = None
    overnight_mega: int = 0
    overnight_grenade: int = 0
    overnight_normal: int = 0
    overnight_total_premium: float = 0.0
    # Phase 1: today's session extremes (from chart_analyzer, used in Phase 2)
    today_high: Optional[float] = None
    today_low: Optional[float] = None
    # Phase 2 inputs (filled only for top candidates)
    current_net_gex: Optional[float] = None
    prev_close_net_gex: Optional[float] = None
    gex_shift_pct: Optional[float] = None
    nearest_wall_dist_pct: Optional[float] = None
    spot_price: Optional[float] = None
    # King-node target (Phase 2)
    king_strike: Optional[float] = None
    king_net_gex: Optional[float] = None
    king_distance_pct: Optional[float] = None
    king_unacquired: bool = False           # True if king is outside today's range
    king_direction: Optional[str] = None    # 'above' or 'below' today's range
    regime: Optional[str] = None
    # Scoring
    score_gap: float = 0
    score_pm_vol: float = 0
    score_flow: float = 0
    score_gex_shift: float = 0
    score_gex_proximity: float = 0
    score_king: float = 0
    pm_score: float = 0
    reasons: list = field(default_factory=list)
    error: Optional[str] = None
    phase2_scanned: bool = False
    # 2026-12-02: strike detail (lib/strike_detail.py) - where GEX moved, George OI adds, strikes to watch
    strike_detail: Optional[dict] = None
    small_book: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


# ---------- Phase 1: cheap signals ----------

def _today_et_date_str() -> str:
    """Today's date in US/Eastern as YYYY-MM-DD."""
    et = datetime.now(timezone(timedelta(hours=-4)))  # EDT in May
    return et.strftime("%Y-%m-%d")


def _gap_score(gap_pct: Optional[float]) -> tuple[float, str]:
    """30 max points for gap strength."""
    if gap_pct is None:
        return 0, ""
    a = abs(gap_pct)
    if a >= 3:
        return W_GAP, f"Strong gap {gap_pct:+.2f}%"
    if a >= 2:
        return 22, f"Gap {gap_pct:+.2f}%"
    if a >= 1.5:
        return 15, f"Gap {gap_pct:+.2f}%"
    if a >= 0.75:
        return 6, f"Mild gap {gap_pct:+.2f}%"
    return 0, ""


def _pm_volume_score(ratio: Optional[float]) -> tuple[float, str]:
    """15 max points for premarket volume unusualness."""
    if ratio is None:
        return 0, ""
    if ratio >= 3:
        return W_PM_VOL, f"PM volume {ratio:.1f}x avg — unusual"
    if ratio >= 2:
        return 10, f"PM volume {ratio:.1f}x avg"
    if ratio >= 1.5:
        return 5, f"PM volume {ratio:.1f}x avg"
    return 0, ""


def _flow_score(mega: int, grenade: int, normal: int) -> tuple[float, str]:
    """25 max points for overnight smart-money positioning."""
    raw = (mega * 12) + (grenade * 6) + (normal * 1)
    score = min(W_FLOW, raw)
    if mega:
        reason = f"{mega} MEGA + {grenade} grenade overnight flow"
    elif grenade:
        reason = f"{grenade} grenade overnight alerts"
    elif normal:
        reason = f"{normal} normal-tier alerts overnight"
    else:
        reason = ""
    return score, reason


def _gex_shift_score(shift_pct: Optional[float]) -> tuple[float, str]:
    """20 max points for overnight GEX positioning change."""
    if shift_pct is None:
        return 0, ""
    a = abs(shift_pct)
    if a >= 100:
        return W_GEX_SHIFT, f"GEX shifted {shift_pct:+.0f}% vs prev close"
    if a >= 50:
        return 14, f"GEX shifted {shift_pct:+.0f}%"
    if a >= 20:
        return 8, f"GEX shifted {shift_pct:+.0f}%"
    return 0, ""


def _gex_proximity_score(dist_pct: Optional[float]) -> tuple[float, str]:
    """10 max points for spot being near a key GEX level."""
    if dist_pct is None:
        return 0, ""
    a = abs(dist_pct)
    if a <= 0.5:
        return W_GEX_PROXIMITY, f"Spot at major wall ({dist_pct:+.2f}%)"
    if a <= 1.0:
        return 5, f"Spot near wall ({dist_pct:+.2f}%)"
    return 0, ""


def _king_target_score(unacquired: bool, distance_pct: Optional[float],
                        direction: Optional[str], regime: Optional[str],
                        king_strike: Optional[float],
                        today_high: Optional[float],
                        today_low: Optional[float]) -> tuple[float, str]:
    """20 max points for an unacquired king node in striking distance.

    The thesis: king node = strike with greatest |net_gex|. In positive regime,
    dealers magnetize price toward it. If today's range hasn't yet touched the
    king and it's within ~2%, there's a directional bias to test it intraday.

    Boosted 1.5× in positive regime where the magnet behavior is strongest.
    """
    if not unacquired or distance_pct is None:
        return 0, ""
    a = abs(distance_pct)
    if a <= 0.5:
        base = W_KING_TARGET           # 20
    elif a <= 1.0:
        base = 15
    elif a <= 2.0:
        base = 10
    elif a <= 3.0:
        base = 5
    else:
        return 0, ""                   # too far for an intraday magnet thesis

    # Positive regime amplifies the pin magnet; negative regime turns it into an
    # accelerator zone (still useful, but less reliable as a target).
    if regime == "positive":
        score = min(W_KING_TARGET, int(base * 1.5))
        regime_tag = " [POS regime — strong magnet]"
    else:
        score = base
        regime_tag = ""

    # Build a helpful reason
    extreme = today_high if direction == "above" else today_low
    extreme_label = "today H" if direction == "above" else "today L"
    if king_strike and extreme:
        reason = (f"King ${king_strike:.2f} not yet hit "
                  f"({extreme_label} ${extreme:.2f}, {distance_pct:+.2f}% to king)"
                  + regime_tag)
    else:
        reason = f"King unacquired, {distance_pct:+.2f}% away" + regime_tag
    return score, reason


# ---------- Phase 1 signal collection ----------

def _collect_overnight_flow(ticker: str, since_unix: float) -> tuple[int, int, int, float]:
    """Count overnight MEGA / grenade / normal alerts for one ticker."""
    mega = grenade = normal = 0
    total_premium = 0.0
    with connect() as c:
        rows = c.execute(
            """SELECT * FROM flow_alerts
               WHERE underlying = ? AND captured_at >= ?""",
            (ticker.upper(), since_unix),
        ).fetchall()
    for r in rows:
        a = dict(r)
        cls = classify_alert(a)
        tier = cls.get("tier", "normal")
        total_premium += a.get("alert_premium") or 0
        if tier == "mega":
            mega += 1
        elif tier == "grenade":
            grenade += 1
        elif tier == "normal":
            normal += 1
    return mega, grenade, normal, total_premium


def _collect_chart_signals(ticker: str) -> dict:
    """Use chart_analyzer + InsightSentry to get gap %, PM volume, today's H/L.

    Returns dict with: prev_close, pm_price, gap_pct, pm_volume, avg_volume_20d,
    pm_volume_ratio, today_high, today_low. None for any unavailable.
    """
    out = {
        "prev_close": None, "pm_price": None, "gap_pct": None,
        "pm_volume": None, "avg_volume_20d": None, "pm_volume_ratio": None,
        "today_high": None, "today_low": None,
    }
    try:
        from .live_quote import get_live_quote
        q = get_live_quote(ticker)
        if q:
            out["pm_price"] = q.get("price")
    except Exception:
        pass
    try:
        from .chart_analyzer import analyze_chart
        # analyze_chart caches per ticker; force_refresh=False is fine for a scan
        chart = analyze_chart(ticker)
        if chart is not None:
            # Approximate prev_close via Today H/L position vs spot — not perfect, but
            # gap = (pm_price - prev_close) / prev_close. We need prev_close.
            # chart.pdh is prior-day high, chart.pdl is prior-day low. We can use
            # midpoint as a rough prev close proxy if not available directly.
            # Better: most chart_analyzer impls cache prev_close on the read.
            prev_close = getattr(chart, "prev_close", None)
            if prev_close is None and chart.pdh and chart.pdl:
                # Rough proxy: prev close near pdh+pdl mid (this is approximate)
                prev_close = (chart.pdh + chart.pdl) / 2
            if prev_close and out["pm_price"]:
                out["prev_close"] = prev_close
                out["gap_pct"] = (out["pm_price"] - prev_close) / prev_close * 100
            # Volume signals
            out["avg_volume_20d"] = getattr(chart, "avg_volume_20d", None)
            today_vol = getattr(chart, "volume_today", None)
            if today_vol and out["avg_volume_20d"]:
                # PM ratio rough proxy: today's volume so far vs daily avg
                out["pm_volume"] = today_vol
                out["pm_volume_ratio"] = today_vol / out["avg_volume_20d"]
            # Today's H/L — used in Phase 2 for king-target detection
            out["today_high"] = getattr(chart, "today_high", None)
            out["today_low"] = getattr(chart, "today_low", None)
    except Exception as e:
        log.debug("  chart signals for %s failed: %s", ticker, e)
    return out


def _phase1_scan(universe: list[str], since_unix: float,
                 progress_cb=None) -> list[TickerSignals]:
    """Run Phase 1 on every ticker in the universe. Returns scored signals.

    `progress_cb(phase, done, total, current_ticker)` is called after each ticker
    so the UI can render a live progress bar.
    """
    # 2026-12-01: 4 tickers at a time (was one by one, ~1.4 s each). Each worker
    # scores one ticker exactly as before; order is restored afterwards.
    from concurrent.futures import ThreadPoolExecutor
    import threading
    total = len(universe)
    done = [0]
    lock = threading.Lock()

    def _one(ticker: str) -> TickerSignals:
        sig = TickerSignals(ticker=ticker.upper())
        try:
            chart = _collect_chart_signals(ticker)
            sig.prev_close = chart["prev_close"]
            sig.pm_price = chart["pm_price"]
            sig.gap_pct = chart["gap_pct"]
            sig.pm_volume = chart["pm_volume"]
            sig.avg_volume_20d = chart["avg_volume_20d"]
            sig.pm_volume_ratio = chart["pm_volume_ratio"]
            sig.today_high = chart["today_high"]
            sig.today_low = chart["today_low"]
            mega, grenade, normal, prem = _collect_overnight_flow(ticker, since_unix)
            sig.overnight_mega = mega
            sig.overnight_grenade = grenade
            sig.overnight_normal = normal
            sig.overnight_total_premium = prem

            # Score components
            sig.score_gap, gap_reason = _gap_score(sig.gap_pct)
            sig.score_pm_vol, pmv_reason = _pm_volume_score(sig.pm_volume_ratio)
            sig.score_flow, flow_reason = _flow_score(mega, grenade, normal)
            for r in (gap_reason, pmv_reason, flow_reason):
                if r:
                    sig.reasons.append(r)
            sig.pm_score = sig.score_gap + sig.score_pm_vol + sig.score_flow
        except Exception as e:
            sig.error = str(e)
        with lock:
            done[0] += 1
            n = done[0]
        if progress_cb:
            try:
                progress_cb("phase1", n, total, ticker)
            except Exception:
                pass
        return sig

    with ThreadPoolExecutor(max_workers=PHASE1_WORKERS) as ex:
        results: list[TickerSignals] = list(ex.map(_one, universe))
    return results


# ---------- Phase 2: selective GEX ----------

def _phase2_scan(client: Bullflow, candidates: list[TickerSignals], top_n: int,
                 progress_cb=None) -> list[TickerSignals]:
    """For top-N phase1 candidates, fetch netgex and add GEX-shift + proximity scores."""
    from .weekly_filter import filter_to_weekly
    top = candidates[:top_n]
    total = len(top)
    for i, sig in enumerate(top):
        sig.phase2_scanned = True
        _used_api = True
        try:
            # 2026-12-01: reuse the collector's fresh snapshot when there is one
            from .snapshots import netgex_for_scan
            raw_snap, _used_api = netgex_for_scan(client, sig.ticker)
            # Premarket only cares about 0-1 DTE positioning — filter out the
            # noise from weeks/months of expirations. Adaptive fallback handles
            # weekly-only-options tickers (PLTR, HOOD, MSTR).
            snap = filter_to_weekly(raw_snap, max_dte=PREMARKET_DTE_MAX, adaptive=True)
            if not snap or not snap.strikes:
                sig.error = (sig.error or "") + " | no GEX strikes (0-1 DTE)"
                continue
            sig.current_net_gex = snap.total_net_gex
            sig.spot_price = snap.spot_price

            # GEX shift comparison — must be apples-to-apples. Filter prev_snap
            # to the SAME expirations as today's filtered snap so we're
            # comparing the same contracts' positioning change overnight.
            prev_snap_raw = snapshot_at_prev_close(sig.ticker)
            prev_strikes_matched = []
            from . import strike_detail as _sd
            gross = max(_sd.gross_book(snap.strikes), 0.0)
            sig.small_book = gross < _sd.SMALL_BOOK_USD
            if prev_snap_raw is not None:
                today_expirations = {s.expiration for s in snap.strikes}
                prev_strikes_matched = [s for s in prev_snap_raw.strikes
                                         if s.expiration in today_expirations]
                if prev_strikes_matched:
                    prev_total = sum(s.net_gex for s in prev_strikes_matched)
                    gross = max(gross, _sd.gross_book(prev_strikes_matched))
                    sig.small_book = gross < _sd.SMALL_BOOK_USD
                    # 2026-12-02: base = max(|prev|, 25% of the gross book). A near-zero
                    # previous total (ORCL -$15K) made -6049%; a sign flip is now bounded.
                    base = max(abs(prev_total), 0.25 * gross)
                    if base > 0:
                        shift_pct = (snap.total_net_gex - prev_total) / base * 100
                        sig.prev_close_net_gex = prev_total
                        sig.gex_shift_pct = shift_pct
                        if sig.small_book:
                            sig.reasons.append(f"GEX shifted {shift_pct:+.0f}% (small book, not scored)")
                        else:
                            score, reason = _gex_shift_score(shift_pct)
                            sig.score_gex_shift = score
                            if reason:
                                sig.reasons.append(reason)
            try:
                sig.strike_detail = _sd.build(prev_strikes_matched, snap, None)
            except Exception as e:
                log.debug("strike detail %s failed: %s", sig.ticker, e)

            # Wall proximity — analyze the snap to find nearest wall + king node
            from .analyzer import analyze, derive_key_levels
            analysis = analyze(snap)
            sig.regime = analysis.regime
            if analysis.nearest_wall is not None:
                sig.nearest_wall_dist_pct = analysis.nearest_wall.distance_pct
                score, reason = _gex_proximity_score(sig.nearest_wall_dist_pct)
                sig.score_gex_proximity = score
                if reason:
                    sig.reasons.append(reason)

            # King-node target: is the day's biggest GEX strike unacquired by today's range?
            key_levels = derive_key_levels(analysis)
            king = key_levels.king_node
            if king and sig.today_high is not None and sig.today_low is not None and snap.spot_price > 0:
                sig.king_strike = king.strike
                sig.king_net_gex = king.net_gex
                if king.strike > sig.today_high:
                    sig.king_unacquired = True
                    sig.king_direction = "above"
                    sig.king_distance_pct = (king.strike - snap.spot_price) / snap.spot_price * 100
                elif king.strike < sig.today_low:
                    sig.king_unacquired = True
                    sig.king_direction = "below"
                    sig.king_distance_pct = (king.strike - snap.spot_price) / snap.spot_price * 100
                # else: king already inside today's range → no signal
                score, reason = _king_target_score(
                    sig.king_unacquired, sig.king_distance_pct,
                    sig.king_direction, sig.regime, sig.king_strike,
                    sig.today_high, sig.today_low,
                )
                sig.score_king = score
                if reason:
                    sig.reasons.append(reason)

            # Total Phase 2 contribution
            sig.pm_score = (
                sig.score_gap + sig.score_pm_vol + sig.score_flow
                + sig.score_gex_shift + sig.score_gex_proximity + sig.score_king
            )
        except Exception as e:
            sig.error = (sig.error or "") + f" | netgex failed: {e}"
        if progress_cb:
            try:
                progress_cb("phase2", i + 1, total, sig.ticker)
            except Exception:
                pass
        # 2026-12-01: paid Bullflow key = 60/min per endpoint (shared with the
        # collector + VPS). 2 s spacing, and no wait when the snapshot came
        # from the database. (Was 5.5 s: the old trial key's 1-per-5 s limit.)
        if i < total - 1 and _used_api:
            time.sleep(PHASE2_SPACING_S)
    # 2026-12-02: George OI change per contract for the phase-2 names (cached per day, 4 at a time)
    try:
        from . import strike_detail as _sd
        names = [s.ticker for s in top if s.strike_detail]
        oi_map = _sd.george_oi_many(names) if names else {}
        for s in top:
            if s.strike_detail is not None and s.ticker in oi_map:
                s.strike_detail["oi"] = oi_map[s.ticker]
                s.strike_detail["watch"] = _sd.watch_strikes(s.strike_detail.get("gex") or {}, oi_map[s.ticker])
    except Exception as e:
        log.warning("[scan] George OI step failed: %s", e)
    # Sort by final score
    candidates.sort(key=lambda s: -s.pm_score)
    return candidates


# ---------- Persistence ----------

def _canonical_ticker(t: str) -> str:
    """Map a ticker to its canonical share class. GOOG → GOOGL etc."""
    return SHARE_CLASS_EQUIVALENTS.get(t.upper(), t.upper())


def _dedupe_share_classes(ranked: list[TickerSignals]) -> list[TickerSignals]:
    """Walk a score-ranked list and drop alternate share classes whose canonical
    sibling has already been picked. Returns the deduped list (same objects).

    Example: if GOOGL ranks #4 and GOOG ranks #19, GOOG gets dropped because
    GOOGL was picked first. Logged when this happens.
    """
    seen_canonical: set[str] = set()
    keep: list[TickerSignals] = []
    for sig in ranked:
        canon = _canonical_ticker(sig.ticker)
        if canon in seen_canonical:
            log.info("[scan] de-dup: dropping %s (same underlying as %s already picked)",
                     sig.ticker, canon)
            continue
        seen_canonical.add(canon)
        keep.append(sig)
    return keep


def _save_daily_watchlist(date_str: str, tickers: list[str], report: list[dict], universe_size: int):
    with connect() as c:
        c.execute(
            """INSERT OR REPLACE INTO daily_watchlist
               (date_str, generated_at, tickers_json, scan_report_json, universe_size, method)
               VALUES (?, ?, ?, ?, ?, 'premarket_scan')""",
            (date_str, time.time(), json.dumps(tickers),
             json.dumps(report, default=str), universe_size),
        )


def latest_scan_report() -> Optional[dict]:
    """Return today's scan report if it exists, else most recent."""
    today = _today_et_date_str()
    with connect() as c:
        row = c.execute(
            "SELECT * FROM daily_watchlist WHERE date_str = ?", (today,)
        ).fetchone()
        if row is None:
            row = c.execute(
                "SELECT * FROM daily_watchlist ORDER BY date_str DESC LIMIT 1"
            ).fetchone()
    if row is None:
        return None
    # scan_report_json may be one of two shapes:
    #   OLD: bare list of candidate dicts (pre-2026-05-18)
    #   NEW: dict with {candidates, base_tickers, hot_adds}
    report_raw = json.loads(row["scan_report_json"]) if row["scan_report_json"] else []
    if isinstance(report_raw, dict):
        candidates_list = report_raw.get("candidates", [])
        base_tickers = report_raw.get("base_tickers", [])
        hot_adds = report_raw.get("hot_adds", [])
    else:
        # Legacy shape — treat all tickers as if they came from the scan
        candidates_list = report_raw
        base_tickers = []
        hot_adds = []
    return {
        "date_str": row["date_str"],
        "generated_at": row["generated_at"],
        "tickers": json.loads(row["tickers_json"]),
        "report": candidates_list,
        "base_tickers": base_tickers,
        "hot_adds": hot_adds,
        "universe_size": row["universe_size"],
        "method": row["method"],
    }


# ---------- Public entry point ----------

def run_premarket_scan(
    universe: Optional[list[str]] = None,
    hot_adds: int = HOT_ADDS,
    phase2_candidates: int = PHASE2_CANDIDATES,
    client: Optional[Bullflow] = None,
    progress_cb=None,
    final_picks=None,        # deprecated; kept for backwards-compat
) -> dict:
    """Run the full scan. Returns the saved report dict.

    The result is structured as: BASE_WATCHLIST (stable) + top `hot_adds`
    highest-scoring tickers from the scan that aren't already in BASE. This
    keeps the runtime watchlist consistent day-to-day while still surfacing
    the most opportunistic 1-2 names each morning.

    Designed to be called from a Flask background thread (takes ~3 min).
    """
    from .config import BASE_WATCHLIST
    universe = universe or SP100
    client = client or Bullflow()
    since_unix = time.time() - OVERNIGHT_HOURS * 3600

    log.info("[scan] Phase 1: scanning %d tickers for cheap signals...", len(universe))
    t0 = time.time()
    candidates = _phase1_scan(universe, since_unix, progress_cb=progress_cb)
    candidates.sort(key=lambda s: -s.pm_score)
    log.info("[scan] Phase 1 done in %.1fs. Top 5: %s",
             time.time() - t0,
             [(c.ticker, c.pm_score) for c in candidates[:5]])

    log.info("[scan] Phase 2: fetching netgex (0-1 DTE) for top %d candidates...", phase2_candidates)
    t0 = time.time()
    candidates = _phase2_scan(client, candidates, phase2_candidates, progress_cb=progress_cb)
    log.info("[scan] Phase 2 done in %.1fs.", time.time() - t0)

    # De-duplicate share classes (GOOG vs GOOGL etc.) before picking hot adds.
    deduped = _dedupe_share_classes(candidates)

    # Stable BASE + top `hot_adds` non-base picks from the scan ranking.
    base = [t.upper() for t in BASE_WATCHLIST]
    base_set = set(base)
    base_canonical = {_canonical_ticker(t) for t in base}
    hot_picks: list[str] = []
    for c in deduped:
        if c.ticker in base_set:
            continue
        if _canonical_ticker(c.ticker) in base_canonical:
            continue                              # alt share class of a BASE name
        if c.pm_score <= 0:
            continue                              # don't pad with junk
        hot_picks.append(c.ticker)
        if len(hot_picks) >= hot_adds:
            break

    picks = base + hot_picks

    log.info("[scan] BASE (%d) + %d hot adds: %s",
             len(base), len(hot_picks), hot_picks)
    for tk in hot_picks:
        sig = next((c for c in deduped if c.ticker == tk), None)
        if sig:
            log.info("    %s score=%.1f  %s", sig.ticker, sig.pm_score,
                     " | ".join(sig.reasons[:3]))

    # Report still includes everyone (for transparency on what didn't make it).
    # Persist BASE vs hot_adds split so the UI can render them distinctly.
    report_payload = {
        "candidates": [c.to_dict() for c in candidates],
        "base_tickers": base,
        "hot_adds": hot_picks,
    }
    date_str = _today_et_date_str()
    _save_daily_watchlist(date_str, picks, report_payload, len(universe))

    # Record hot-adds for forward edge-tracking (intraday underlying MFE/MAE).
    # Direction comes from the king-target bias when available (king above today's
    # range = bullish magnet; below = bearish), else neutral (track realized range).
    try:
        from .signal_tracker import record_signal
        for tk in hot_picks:
            sig = next((c for c in deduped if c.ticker == tk), None)
            if sig is None or not sig.spot_price:
                continue
            if sig.king_unacquired and sig.king_direction == "above":
                direction = "bullish"
            elif sig.king_unacquired and sig.king_direction == "below":
                direction = "bearish"
            else:
                direction = "neutral"
            # Intraday targets from king strike (if directional) else ±1 ATR-ish band
            t1 = sig.king_strike if sig.king_unacquired else None
            record_signal(
                signal_type="premarket_pick",
                subtype="hot_add",
                ticker=tk,
                direction=direction,
                entry_spot=sig.spot_price,
                confidence=sig.pm_score,
                target_1_spot=t1,
                horizon_hours=6.5,
                meta={"pm_score": sig.pm_score, "regime": sig.regime,
                      "king_unacquired": sig.king_unacquired},
            )
    except Exception as e:
        log.warning("[scan] signal recording failed: %s", e)

    return {
        "date_str": date_str,
        "tickers": picks,
        "base_tickers": base,
        "hot_adds": hot_picks,
        "universe_size": len(universe),
        "n_candidates": len(candidates),
        "report": report_payload["candidates"],
    }
