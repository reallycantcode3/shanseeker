"""Swing scanner — after-hours scan for 1-4 week options setups.

Mirrors the structure of `premarket_scanner.py` but tuned for swings:

  Phase 1 (no Bullflow API; uses InsightSentry daily bars):
    - Daily TA: trend quality, MA stack, HH/LL, RSI, MACD, ATR
    - Relative strength vs SPY (5d + 20d)
    - Multi-day flow (last 5 trading days) aggregated by direction
    - Cheap setup detection (without GEX context)
    - IV-cheapness proxy (ATR/spot percentile vs own 1y history)

    Phase 1 score (max 95):
      trend_quality (25) + setup_pattern (25) + multi_day_flow (20)
      + relative_strength (15) + iv_cheapness (10)
    → top 30 candidates by score.

  Phase 2 (selective Bullflow netgex):
    - Filter chain to 14-30 DTE swing window
    - Re-run setup detectors with GEX context (enables gamma_squeeze_extended)
    - Score long-dated GEX confluence with the setup direction (20)
    - Earnings flag (display only; no score impact per user choice)

    Final score (max ~115) → top 15 ranked swing candidates.

Total wall-clock time at ~150 tickers + 30 GEX candidates ≈ 5-7 minutes
(InsightSentry has ~8 req/s so Phase 1 is ~25s; Bullflow rate-limited to
1 req/5s means Phase 2 is ~165s; plus chart compute overhead).

The user said it's OK if it takes a while — runs after hours where the
extra time doesn't matter.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone, timedelta
from typing import Optional

from .bullflow import Bullflow
from .snapshots import connect
from .swing_universe import SWING_UNIVERSE, SHARE_CLASS_EQUIVALENTS, sector_for
from .flow_quality import classify_alert
from .daily_chart import DailyChartCache, DailyChart, relative_strength, trend_quality_score
from .swing_setups import detect_swing_setups, SwingSetup, pick_swing_contract
from .weekly_filter import filter_to_swing
from .analyzer import analyze, GexAnalysis
from .earnings import days_until_earnings, refresh_earnings_cache

log = logging.getLogger("swing_scan")

# Scoring weights (max points per component) — rebalanced 2026-06-08.
# Three pillars (structure / volume / GEX) ≈ equal share, ancillary stuff
# (relative strength + IV) demoted to small modifiers.
#
#   Structure: trend 25 + setup 25 = 50
#   Volume:    multiday flow 25
#   GEX:       long-gex 35
#   Modifiers: RS 5 + IV 5 = 10
#   ─────────────────────────────────
#   Total:                         120
#
# GEX going from 20 → 35 makes it the biggest single component. That matches
# how a swing trader actually thinks: where are the dealer walls + flip
# levels relative to my setup, and is the structure stable across last week?
W_TREND = 25
W_SETUP = 25
W_MULTIDAY_FLOW = 25
W_REL_STRENGTH = 5
W_IV_CHEAPNESS = 5
W_LONG_GEX = 35
SCORE_MAX = W_TREND + W_SETUP + W_MULTIDAY_FLOW + W_REL_STRENGTH + W_IV_CHEAPNESS + W_LONG_GEX

# Phase 1 → Phase 2 cutoff
PHASE2_CANDIDATES = 30
PHASE1_WORKERS = 4      # 2026-12-01: parallel daily-chart fetches
PHASE2_SPACING_S = 2.0   # 2026-12-01: was 5.5 (trial-key limit)
FINAL_PICKS = 15

# Multi-day flow window — 5 trading days (~7 calendar days)
MULTIDAY_FLOW_HOURS = 7 * 24


# ---------- dataclass ----------

@dataclass
class SwingSignals:
    """Per-ticker swing signals. Mirrors TickerSignals in the premarket scanner."""
    ticker: str
    sector: str = "Other"
    # Daily chart summary
    close: Optional[float] = None
    atr14: Optional[float] = None
    rsi14: Optional[float] = None
    ma_stack: Optional[str] = None
    sma50_slope_pct: Optional[float] = None
    pct_from_52w_high: Optional[float] = None
    pct_from_52w_low: Optional[float] = None
    iv_proxy_percentile: Optional[float] = None
    in_base: bool = False
    rsi_divergence: Optional[str] = None
    # Relative strength
    rs_5d: Optional[float] = None
    rs_20d: Optional[float] = None
    # Multi-day flow
    flow_5d_mega_bull: int = 0
    flow_5d_mega_bear: int = 0
    flow_5d_grenade_bull: int = 0
    flow_5d_grenade_bear: int = 0
    flow_5d_normal_bull: int = 0
    flow_5d_normal_bear: int = 0
    flow_5d_net_direction: Optional[str] = None    # 'bullish' / 'bearish' / 'mixed' / None
    flow_5d_total_premium: float = 0.0
    # Setup
    top_setup_type: Optional[str] = None
    top_setup_direction: Optional[str] = None
    top_setup_confidence: float = 0.0
    top_setup_ideal_dte: Optional[int] = None
    setup_entry_low: Optional[float] = None
    setup_entry_high: Optional[float] = None
    setup_target_1: Optional[float] = None
    setup_target_2: Optional[float] = None
    setup_stop: Optional[float] = None
    setup_rr: Optional[float] = None
    setup_fvg_top: Optional[float] = None            # displacement setups only
    setup_fvg_bottom: Optional[float] = None
    all_setups: list = field(default_factory=list)   # list of dicts
    # GEX context (Phase 2)
    regime: Optional[str] = None
    nearest_wall_strike: Optional[float] = None
    nearest_wall_dist_pct: Optional[float] = None
    max_pos_wall_strike: Optional[float] = None
    max_neg_wall_strike: Optional[float] = None
    gamma_flip: Optional[float] = None
    flip_distance_pct: Optional[float] = None
    # Earnings
    earnings_in_window: bool = False
    earnings_days: Optional[int] = None
    # Scoring breakdown
    score_trend: float = 0
    score_setup: float = 0
    score_flow: float = 0
    score_rs: float = 0
    score_iv: float = 0
    score_gex: float = 0
    swing_score: float = 0
    reasons: list = field(default_factory=list)
    error: Optional[str] = None
    phase2_scanned: bool = False

    def to_dict(self) -> dict:
        return asdict(self)


# ---------- helpers ----------

def _today_et_date_str() -> str:
    et = datetime.now(timezone(timedelta(hours=-4)))
    return et.strftime("%Y-%m-%d")


def _alert_direction(alert_row: dict) -> str:
    """Bullish if call, bearish if put. (Day-trader convention — sweeps in the
    direction of premium spent.)"""
    return "bullish" if alert_row.get("is_call") else "bearish"


# ---------- scoring components ----------

def _setup_score(top: Optional[SwingSetup]) -> tuple[float, str]:
    """0-25 based on the top setup's confidence (or 0 if no setup fired)."""
    if top is None:
        return 0, ""
    # Linear scale from conf 50 (0pts) to conf 95 (25pts)
    pts = max(0, min(W_SETUP, (top.confidence - 50) / 45 * W_SETUP))
    return pts, f"{top.setup_type} {top.direction} conf {top.confidence:.0f}"


def _multiday_flow_score(sig: SwingSignals,
                          setup_direction: Optional[str]) -> tuple[float, str]:
    """0-20 based on multi-day institutional positioning.

    Counts MEGA/grenade/normal alerts the last 5 days, weights bull vs bear.
    Bonus when flow direction agrees with the setup; penalty when it conflicts.
    """
    raw_bull = sig.flow_5d_mega_bull * 12 + sig.flow_5d_grenade_bull * 5 + sig.flow_5d_normal_bull * 1
    raw_bear = sig.flow_5d_mega_bear * 12 + sig.flow_5d_grenade_bear * 5 + sig.flow_5d_normal_bear * 1
    net = raw_bull - raw_bear
    total = raw_bull + raw_bear
    if total == 0:
        return 0, ""

    # Set net_direction tag based on dominance (≥60% of activity in one direction)
    if raw_bull >= raw_bear * 1.5 and raw_bull >= 5:
        sig.flow_5d_net_direction = "bullish"
    elif raw_bear >= raw_bull * 1.5 and raw_bear >= 5:
        sig.flow_5d_net_direction = "bearish"
    else:
        sig.flow_5d_net_direction = "mixed"

    # Magnitude → up to 20 pts (cap at raw 60 for full credit)
    magnitude = min(W_MULTIDAY_FLOW, abs(net) / 60 * W_MULTIDAY_FLOW)

    if setup_direction is None:
        # No setup yet — just raw magnitude
        return magnitude * 0.6, f"5d flow net {net:+.0f} ({sig.flow_5d_net_direction})"
    if sig.flow_5d_net_direction == setup_direction:
        return magnitude, f"5d flow agrees ({sig.flow_5d_net_direction} {net:+.0f})"
    if sig.flow_5d_net_direction == "mixed":
        return magnitude * 0.4, f"5d flow mixed ({net:+.0f})"
    # Direction conflict — flow disagrees with setup
    return magnitude * 0.2, f"5d flow CONFLICTS ({sig.flow_5d_net_direction} vs setup {setup_direction})"


def _rs_score(rs_5d: Optional[float], rs_20d: Optional[float],
               setup_direction: Optional[str]) -> tuple[float, str]:
    """0-15 based on directional outperformance vs SPY.

    For bullish setups, positive RS is good. For bearish, negative RS is good.
    """
    if rs_5d is None and rs_20d is None:
        return 0, ""
    # Composite — weight 20d more (signal not noise)
    composite = 0.0
    components = 0
    if rs_5d is not None:
        composite += rs_5d
        components += 1
    if rs_20d is not None:
        composite += rs_20d * 1.5
        components += 1.5
    if components == 0:
        return 0, ""
    composite /= components

    if setup_direction == "bearish":
        composite = -composite  # invert so underperformance scores

    if composite >= 5:
        return W_REL_STRENGTH, f"RS {composite:+.1f}% vs SPY (strong)"
    if composite >= 2:
        return 10, f"RS {composite:+.1f}% vs SPY"
    if composite >= 0:
        return 4, f"RS {composite:+.1f}% vs SPY (slight)"
    return 0, ""


def _iv_cheapness_score(iv_pct: Optional[float]) -> tuple[float, str]:
    """0-10. Lower IV proxy percentile = cheaper premium = better long-options entry.

    Most swing trades buy calls or puts, so we want low IV (cheap premium).
    """
    if iv_pct is None:
        return 0, ""
    if iv_pct < 20:
        return W_IV_CHEAPNESS, f"IV proxy in {iv_pct:.0f}th pct — premium cheap"
    if iv_pct < 35:
        return 7, f"IV proxy {iv_pct:.0f}th pct"
    if iv_pct < 50:
        return 4, f"IV proxy {iv_pct:.0f}th pct"
    return 0, ""


def _long_gex_score(gex: GexAnalysis, setup_direction: Optional[str],
                     ticker: Optional[str] = None) -> tuple[float, str]:
    """0-35 for swing-window GEX confluence with the setup direction.

    Reweighted 2026-06-08. GEX is now one of the three top pillars (alongside
    structure + volume) — points distribution:

      Wall in direction (proximity × magnitude × confluence)   up to  16
      Dealer bias / regime alignment                           up to   6
      Gamma flip alignment (squeeze / breakdown setup)         up to   6
      Multi-wall confluence (≥2 walls same side w/in 8%)              4
      Wall stability over last 5 days (snapshot history)              4
      ────────────────────────────────────────────────────────────────
      MAX                                                            35
    """
    if not gex or not setup_direction:
        return 0, ""
    score = 0.0
    reasons = []

    # ─── 1. Primary wall in setup direction (up to 16) ───
    primary_wall = None
    if setup_direction == "bullish" and gex.max_pos_wall:
        wall = gex.max_pos_wall
        if wall.distance_pct > 0 and wall.distance_pct < 8:
            primary_wall = wall
            primary_sign = "+"
    elif setup_direction == "bearish" and gex.max_neg_wall:
        wall = gex.max_neg_wall
        if wall.distance_pct < 0 and abs(wall.distance_pct) < 8:
            primary_wall = wall
            primary_sign = "-"

    if primary_wall:
        mag = abs(primary_wall.net_gex)
        # Tighter tiers — swing trader cares about really big walls.
        if mag > 1e9:
            w_pts = 12
        elif mag > 5e8:
            w_pts = 9
        elif mag > 1e8:
            w_pts = 6
        else:
            w_pts = 3
        # Proximity bonus: <2% from spot = +4, <5% = +2
        dist = abs(primary_wall.distance_pct)
        if dist < 2:    w_pts += 4
        elif dist < 5:  w_pts += 2
        w_pts = min(16, w_pts)
        score += w_pts
        reasons.append(f"{primary_sign}GEX wall ${primary_wall.strike:.2f} "
                       f"({primary_wall.distance_pct:+.1f}%, {w_pts}pts)")

    # ─── 2. Dealer bias / regime alignment (up to 6) ───
    if gex.dealer_bias == setup_direction:
        score += 6
        reasons.append(f"Dealer bias {gex.dealer_bias}")
    elif gex.regime == "negative":
        # Negative regime is squeeze fuel either way; smaller bonus
        score += 3
        reasons.append("Negative regime (squeeze potential)")

    # ─── 3. Gamma flip alignment (up to 6) ───
    if gex.gamma_flip and gex.flip_distance_pct is not None:
        if setup_direction == "bullish" and gex.flip_distance_pct < 0 and abs(gex.flip_distance_pct) < 5:
            # Closer to flip = bigger squeeze potential
            pts = 6 if abs(gex.flip_distance_pct) < 2 else 4
            score += pts
            reasons.append(f"Below flip ${gex.gamma_flip:.2f} — squeeze setup")
        elif setup_direction == "bearish" and gex.flip_distance_pct > 0 and gex.flip_distance_pct < 5:
            pts = 6 if gex.flip_distance_pct < 2 else 4
            score += pts
            reasons.append(f"Above flip ${gex.gamma_flip:.2f} — breakdown setup")

    # ─── 4. Multi-wall confluence (+4) ───
    # If there are ≥2 walls on the same side of spot within 8%, structure is
    # stacked — much higher conviction than a lone wall.
    if hasattr(gex, "strikes") and gex.strikes and gex.spot:
        spot = gex.spot
        same_side = 0
        for s in gex.strikes:
            if not getattr(s, "net_gex", None):
                continue
            if abs((s.strike - spot) / spot * 100) > 8:
                continue
            if setup_direction == "bullish" and s.strike > spot and s.net_gex > 1e8:
                same_side += 1
            elif setup_direction == "bearish" and s.strike < spot and s.net_gex < -1e8:
                same_side += 1
        if same_side >= 2:
            score += 4
            reasons.append(f"{same_side}-wall confluence in direction")

    # ─── 5. Wall stability over last 5 days (+4) ───
    # Pulls historical snapshots for the same ticker. If the same dominant
    # strike has been the king for ≥3 of the last 5 sessions, structure has
    # held — that's worth a swing-horizon bonus.
    if ticker and primary_wall:
        try:
            stable = _wall_held_recently(ticker, primary_wall.strike,
                                          n_days=5, min_hits=3)
            if stable:
                score += 4
                reasons.append("wall held ≥3/5 prior sessions")
        except Exception:
            pass

    # ─── 6. Charm-acceleration multiplier (added 2026-06-08) ───
    # Per deep research: charm pressure boosts GEX-driven signals in final
    # 90 min of session and around OPEX. Applied as a multiplier on the
    # raw GEX score, then capped at W_LONG_GEX. Outside charm windows the
    # factor is 1.0 so this is a no-op for most cycles.
    try:
        from .timing import charm_acceleration_factor
        cf = charm_acceleration_factor()
        if cf > 1.0 and score > 0:
            boosted = score * cf
            if boosted > score:
                reasons.append(f"charm ×{cf:.2f} acceleration window")
            score = min(W_LONG_GEX, boosted)
    except Exception:
        pass

    score = min(W_LONG_GEX, score)
    reason = " | ".join(reasons)
    return score, reason


def _wall_held_recently(ticker: str, strike: float, *, n_days: int = 5,
                         min_hits: int = 3, tol_pct: float = 0.5) -> bool:
    """True if `strike` (±tol_pct%) has been the dominant net-GEX strike in at
    least `min_hits` of the last `n_days` sessions. Cheap query against the
    snapshots table — one row per ticker per day at most.
    """
    import json, time
    from .snapshots import connect
    cutoff = time.time() - n_days * 86400
    with connect() as c:
        rows = c.execute(
            """SELECT strikes_json FROM snapshots
                WHERE ticker = ? AND captured_at >= ?
                ORDER BY captured_at DESC""",
            (ticker.upper(), cutoff),
        ).fetchall()
    if len(rows) < min_hits:
        return False
    hits = 0
    tol = strike * (tol_pct / 100)
    # We only need one snapshot per day; if multiple per day we just take the
    # first occurrence.
    for r in rows:
        try:
            strikes = json.loads(r["strikes_json"])
        except Exception:
            continue
        if not strikes:
            continue
        # Find the strike with max |net_gex|
        try:
            king = max(strikes, key=lambda x: abs(float(x.get("net_gex") or 0)))
            king_strike = float(king.get("strike") or 0)
        except Exception:
            continue
        if abs(king_strike - strike) <= tol:
            hits += 1
            if hits >= min_hits:
                return True
    return False


# ---------- multi-day flow collection ----------

def _collect_multiday_flow(ticker: str, since_unix: float, sig: SwingSignals) -> None:
    """Populate sig.flow_5d_* counts from flow_alerts table."""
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
        direction = _alert_direction(a)
        sig.flow_5d_total_premium += a.get("alert_premium") or 0
        if tier == "mega":
            if direction == "bullish":
                sig.flow_5d_mega_bull += 1
            else:
                sig.flow_5d_mega_bear += 1
        elif tier == "grenade":
            if direction == "bullish":
                sig.flow_5d_grenade_bull += 1
            else:
                sig.flow_5d_grenade_bear += 1
        elif tier == "normal":
            if direction == "bullish":
                sig.flow_5d_normal_bull += 1
            else:
                sig.flow_5d_normal_bear += 1


# ---------- Phase 1 ----------

def _phase1_scan(universe: list[str], since_unix: float,
                  cache: DailyChartCache, spy_chart: DailyChart,
                  progress_cb=None) -> list[SwingSignals]:
    """Cheap signals: daily chart + RS + multi-day flow + setup detection (no GEX)."""
    # 2026-12-01: 4 tickers at a time (was one by one). The per-scan chart
    # cache is keyed by ticker, so workers never write the same entry.
    from concurrent.futures import ThreadPoolExecutor
    import threading
    total = len(universe)
    done = [0]
    lock = threading.Lock()

    def _tick(ticker):
        with lock:
            done[0] += 1
            n = done[0]
        if progress_cb:
            try:
                progress_cb("phase1", n, total, ticker)
            except Exception:
                pass

    def _one(ticker: str) -> SwingSignals:
        sig = SwingSignals(ticker=ticker.upper(), sector=sector_for(ticker))
        try:
            dc = cache.get_chart(ticker)
            if dc.error:
                sig.error = dc.error
                _tick(ticker)
                return sig

            # Stash chart summary
            sig.close = dc.close
            sig.atr14 = dc.atr14
            sig.rsi14 = dc.rsi14
            sig.ma_stack = dc.ma_stack
            sig.sma50_slope_pct = dc.sma50_slope_pct
            sig.pct_from_52w_high = dc.pct_from_52w_high
            sig.pct_from_52w_low = dc.pct_from_52w_low
            sig.iv_proxy_percentile = dc.iv_proxy_percentile
            sig.in_base = dc.in_base
            sig.rsi_divergence = dc.rsi_divergence

            # Relative strength vs SPY
            sig.rs_5d = relative_strength(dc, spy_chart, window=5)
            sig.rs_20d = relative_strength(dc, spy_chart, window=20)

            # Multi-day flow
            _collect_multiday_flow(ticker, since_unix, sig)

            # Setup detection (no GEX in Phase 1)
            setups = detect_swing_setups(dc, gex=None)
            sig.all_setups = [
                {
                    "type": s.setup_type, "direction": s.direction,
                    "confidence": s.confidence, "ideal_dte": s.ideal_dte,
                    "target_1": s.target_1, "target_2": s.target_2, "stop": s.stop,
                    "entry_low": s.entry_zone_low, "entry_high": s.entry_zone_high,
                    "fvg_top": s.fvg_top, "fvg_bottom": s.fvg_bottom,
                    "rationale": s.rationale,
                }
                for s in setups
            ]
            top = setups[0] if setups else None
            if top:
                sig.top_setup_type = top.setup_type
                sig.top_setup_direction = top.direction
                sig.top_setup_confidence = top.confidence
                sig.top_setup_ideal_dte = top.ideal_dte
                sig.setup_entry_low = top.entry_zone_low
                sig.setup_entry_high = top.entry_zone_high
                sig.setup_target_1 = top.target_1
                sig.setup_target_2 = top.target_2
                sig.setup_stop = top.stop
                sig.setup_rr = top.risk_reward
                sig.setup_fvg_top = top.fvg_top
                sig.setup_fvg_bottom = top.fvg_bottom

            # Earnings flag
            days = days_until_earnings(ticker)
            if days is not None:
                sig.earnings_days = days
                sig.earnings_in_window = 0 <= days <= 30

            # Phase 1 score components
            score_trend, trend_reasons = trend_quality_score(dc)
            sig.score_trend = score_trend
            sig.reasons.extend(trend_reasons)

            sig.score_setup, setup_reason = _setup_score(top)
            if setup_reason:
                sig.reasons.append(setup_reason)

            sig.score_flow, flow_reason = _multiday_flow_score(
                sig, top.direction if top else None
            )
            if flow_reason:
                sig.reasons.append(flow_reason)

            sig.score_rs, rs_reason = _rs_score(
                sig.rs_5d, sig.rs_20d, top.direction if top else None
            )
            if rs_reason:
                sig.reasons.append(rs_reason)

            sig.score_iv, iv_reason = _iv_cheapness_score(sig.iv_proxy_percentile)
            if iv_reason:
                sig.reasons.append(iv_reason)

            sig.swing_score = (
                sig.score_trend + sig.score_setup + sig.score_flow
                + sig.score_rs + sig.score_iv
            )
        except Exception as e:
            sig.error = str(e)
        _tick(ticker)
        return sig

    with ThreadPoolExecutor(max_workers=PHASE1_WORKERS) as ex:
        results: list[SwingSignals] = list(ex.map(_one, universe))
    return results


# ---------- Phase 2 ----------

def _phase2_scan(client: Bullflow, cache: DailyChartCache,
                  candidates: list[SwingSignals], top_n: int,
                  progress_cb=None, min_dte: int = 14, max_dte: int = 30) -> list[SwingSignals]:
    """For top-N Phase 1 candidates, fetch netgex and score swing-window GEX.

    DTE window is parameterized: full swing scan uses 14-30; the majors
    quick-scan uses 7-14 (weekly to 2 weeks).
    """
    top = candidates[:top_n]
    total = len(top)
    for i, sig in enumerate(top):
        sig.phase2_scanned = True
        _used_api = True
        try:
            # 2026-12-01: reuse the collector's fresh snapshot when there is one
            from .snapshots import netgex_for_scan
            raw, _used_api = netgex_for_scan(client, sig.ticker)
            swing_snap = filter_to_swing(raw, min_dte=min_dte, max_dte=max_dte)
            if not swing_snap or not swing_snap.strikes:
                sig.error = (sig.error or "") + " | no GEX strikes in swing window"
                continue
            gex = analyze(swing_snap)
            sig.regime = gex.regime
            sig.gamma_flip = gex.gamma_flip
            sig.flip_distance_pct = gex.flip_distance_pct
            if gex.nearest_wall:
                sig.nearest_wall_strike = gex.nearest_wall.strike
                sig.nearest_wall_dist_pct = gex.nearest_wall.distance_pct
            if gex.max_pos_wall:
                sig.max_pos_wall_strike = gex.max_pos_wall.strike
            if gex.max_neg_wall:
                sig.max_neg_wall_strike = gex.max_neg_wall.strike

            # Re-run setups WITH GEX so gamma_squeeze_extended can fire
            dc = cache.get_chart(sig.ticker)
            setups = detect_swing_setups(dc, gex=gex)
            sig.all_setups = [
                {
                    "type": s.setup_type, "direction": s.direction,
                    "confidence": s.confidence, "ideal_dte": s.ideal_dte,
                    "target_1": s.target_1, "target_2": s.target_2, "stop": s.stop,
                    "entry_low": s.entry_zone_low, "entry_high": s.entry_zone_high,
                    "fvg_top": s.fvg_top, "fvg_bottom": s.fvg_bottom,
                    "rationale": s.rationale,
                }
                for s in setups
            ]
            top_setup = setups[0] if setups else None
            if top_setup:
                # If a new setup beat the Phase 1 top (e.g. gamma_squeeze_extended fired)
                # update the top-setup fields.
                if top_setup.confidence >= sig.top_setup_confidence:
                    sig.top_setup_type = top_setup.setup_type
                    sig.top_setup_direction = top_setup.direction
                    sig.top_setup_confidence = top_setup.confidence
                    sig.top_setup_ideal_dte = top_setup.ideal_dte
                    sig.setup_entry_low = top_setup.entry_zone_low
                    sig.setup_entry_high = top_setup.entry_zone_high
                    sig.setup_target_1 = top_setup.target_1
                    sig.setup_target_2 = top_setup.target_2
                    sig.setup_stop = top_setup.stop
                    sig.setup_rr = top_setup.risk_reward
                    sig.setup_fvg_top = top_setup.fvg_top
                    sig.setup_fvg_bottom = top_setup.fvg_bottom
                    # Recompute setup-pattern points
                    sig.score_setup, _ = _setup_score(top_setup)

            # Long-dated GEX confluence — pass ticker so wall-stability check
            # can pull historical snapshots
            sig.score_gex, gex_reason = _long_gex_score(
                gex, sig.top_setup_direction, ticker=sig.ticker,
            )
            if gex_reason:
                sig.reasons.append(gex_reason)

            # Final score
            sig.swing_score = (
                sig.score_trend + sig.score_setup + sig.score_flow
                + sig.score_rs + sig.score_iv + sig.score_gex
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
    candidates.sort(key=lambda s: -s.swing_score)
    return candidates


# ---------- persistence ----------

def _canonical_ticker(t: str) -> str:
    return SHARE_CLASS_EQUIVALENTS.get(t.upper(), t.upper())


def _dedupe_share_classes(ranked: list[SwingSignals]) -> list[SwingSignals]:
    seen: set[str] = set()
    keep: list[SwingSignals] = []
    for sig in ranked:
        canon = _canonical_ticker(sig.ticker)
        if canon in seen:
            log.info("[swing] de-dup: dropping %s (canonical %s already picked)",
                     sig.ticker, canon)
            continue
        seen.add(canon)
        keep.append(sig)
    return keep


def _save_swing_watchlist(date_str: str, picks: list[dict], report: list[dict],
                           universe_size: int, method: str = "swing_scan") -> None:
    with connect() as c:
        c.execute(
            """INSERT OR REPLACE INTO swing_watchlist
               (date_str, generated_at, picks_json, report_json, universe_size, method)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (date_str, time.time(),
             json.dumps(picks, default=str),
             json.dumps(report, default=str),
             universe_size, method),
        )


def latest_swing_report() -> Optional[dict]:
    """Return today's swing scan if it exists, else most recent."""
    today = _today_et_date_str()
    with connect() as c:
        row = c.execute(
            "SELECT * FROM swing_watchlist WHERE date_str = ?", (today,)
        ).fetchone()
        if row is None:
            row = c.execute(
                "SELECT * FROM swing_watchlist ORDER BY date_str DESC LIMIT 1"
            ).fetchone()
    if row is None:
        return None
    return {
        "date_str": row["date_str"],
        "generated_at": row["generated_at"],
        "picks": json.loads(row["picks_json"]),
        "report": json.loads(row["report_json"]) if row["report_json"] else [],
        "universe_size": row["universe_size"],
        "method": row["method"],
    }


# ---------- on-demand single-ticker scan ----------

def scan_single_swing(ticker: str, client: Optional[Bullflow] = None,
                      min_dte: int = 14, max_dte: int = 30,
                      record: bool = True) -> dict:
    """Run the full swing analysis on ONE ticker, on demand.

    The point: let the user point Mimir at any chart (e.g. a NYSE name like
    RL/VRT/BE that isn't in SWING_UNIVERSE) and get the same daily TA + GEX +
    setup detection — including the new confluence breakout — without adding it
    to the universe. Resolves the exchange first (so NYSE names work), fetches
    daily bars + swing-window netgex, runs every detector, and returns a pick
    dict shaped like run_swing_scan's picks (plus the full setup list).

    Each on-demand scan is still forward-tracked via record_signal (record=True)
    so ad-hoc picks accrue edge data exactly like the universe scan.
    """
    from .config import resolve_symbol
    from .insightsentry import InsightSentryClient

    t = ticker.upper()
    out: dict = {"ticker": t, "error": None}

    # Resolve exchange (caches NYSE names so the daily-chart fetch hits right).
    is_client = InsightSentryClient()
    try:
        resolve_symbol(t, client=is_client)
    except Exception:
        pass  # is_symbol falls back to the NASDAQ guess; fetch may still work

    cache = DailyChartCache(client=is_client)
    spy_chart = cache.get_chart("SPY")
    dc = cache.get_chart(t)
    if dc.error:
        out["error"] = dc.error
        return out

    # GEX (swing window) — best-effort; detectors still run without it.
    gex = None
    client = client or Bullflow()
    try:
        raw = client.netgex(t)
        swing_snap = filter_to_swing(raw, min_dte=min_dte, max_dte=max_dte)
        if swing_snap and swing_snap.strikes:
            gex = analyze(swing_snap)
    except Exception as e:
        out["gex_error"] = str(e)

    setups = detect_swing_setups(dc, gex=gex)
    top = setups[0] if setups else None

    days = days_until_earnings(t)
    rs_5d = relative_strength(dc, spy_chart, window=5)
    rs_20d = relative_strength(dc, spy_chart, window=20)

    trade = None
    if top:
        try:
            idea = pick_swing_contract(top, t, underlying_price=dc.close)
            if idea:
                trade = {
                    "action": idea.action, "strike": idea.suggested_strike,
                    "moneyness": idea.moneyness, "delta_band": idea.delta_band,
                    "dte": idea.ideal_dte, "hold_horizon": idea.hold_horizon,
                    "rationale": idea.rationale, "fast_thesis": idea.fast_thesis,
                }
        except Exception:
            pass

    out.update({
        "close": dc.close, "atr14": dc.atr14, "rsi14": dc.rsi14,
        "ma_stack": dc.ma_stack, "sma50_slope_pct": dc.sma50_slope_pct,
        "pct_from_52w_high": dc.pct_from_52w_high,
        "regime": gex.regime if gex else None,
        "rs_5d": rs_5d, "rs_20d": rs_20d,
        "earnings_days": days, "earnings_in_window": (days is not None and 0 <= days <= 30),
        "setup": top.setup_type if top else None,
        "direction": top.direction if top else None,
        "confidence": top.confidence if top else 0.0,
        "ideal_dte": top.ideal_dte if top else None,
        "entry_low": top.entry_zone_low if top else None,
        "entry_high": top.entry_zone_high if top else None,
        "target_1": top.target_1 if top else None,
        "target_2": top.target_2 if top else None,
        "stop": top.stop if top else None,
        "rr": top.risk_reward if top else None,
        "rationale": top.rationale if top else [],
        "trade": trade,
        "all_setups": [
            {"type": s.setup_type, "direction": s.direction,
             "confidence": s.confidence, "ideal_dte": s.ideal_dte,
             "target_1": s.target_1, "target_2": s.target_2, "stop": s.stop,
             "entry_low": s.entry_zone_low, "entry_high": s.entry_zone_high,
             "rr": s.risk_reward, "rationale": s.rationale}
            for s in setups
        ],
    })

    if record and top and dc.close:
        try:
            from .signal_tracker import record_signal
            record_signal(
                signal_type="swing_setup", subtype=top.setup_type, ticker=t,
                direction=top.direction, entry_spot=dc.close,
                confidence=top.confidence, target_1_spot=top.target_1,
                target_2_spot=top.target_2, stop_spot=top.stop,
                horizon_hours=(top.ideal_dte or 21) * 24,
                meta={"source": "single_scan"},
            )
        except Exception as e:
            log.warning("[swing] single-scan signal recording failed: %s", e)

    return out


# ---------- public entry point ----------

def run_swing_scan(
    universe: Optional[list[str]] = None,
    final_picks: int = FINAL_PICKS,
    phase2_candidates: int = PHASE2_CANDIDATES,
    client: Optional[Bullflow] = None,
    progress_cb=None,
    refresh_earnings: bool = True,
    min_dte: int = 14,
    max_dte: int = 30,
    method: str = "swing_scan",
) -> dict:
    """Run the full after-hours swing scan.

    Returns the saved report dict. Designed for a background thread.
    `progress_cb(phase, done, total, current_ticker)` is called after every
    ticker in both phases for live UI progress.
    """
    universe = universe or SWING_UNIVERSE
    client = client or Bullflow()
    since_unix = time.time() - MULTIDAY_FLOW_HOURS * 3600

    # Refresh earnings calendar (best-effort; cache-aware, won't refetch fresh rows).
    if refresh_earnings:
        try:
            log.info("[swing] Refreshing earnings cache (best-effort yfinance)...")
            def _earn_progress(d, t, tk):
                if progress_cb:
                    try:
                        progress_cb("earnings", d, t, tk)
                    except Exception:
                        pass
            refresh_earnings_cache(universe, progress_cb=_earn_progress)
        except Exception as e:
            log.warning("[swing] Earnings refresh skipped: %s", e)

    # Build the chart cache once and prime SPY first (used for RS calc)
    cache = DailyChartCache()
    log.info("[swing] Priming SPY chart for RS benchmark...")
    spy_chart = cache.get_chart("SPY")
    if spy_chart.error:
        log.warning("[swing] SPY chart failed: %s — RS scores will be zero", spy_chart.error)

    log.info("[swing] Phase 1: scanning %d tickers (daily TA + flow + setups)...",
             len(universe))
    t0 = time.time()
    candidates = _phase1_scan(universe, since_unix, cache, spy_chart, progress_cb=progress_cb)
    candidates.sort(key=lambda s: -s.swing_score)
    log.info("[swing] Phase 1 done in %.1fs. Top 5: %s",
             time.time() - t0,
             [(c.ticker, round(c.swing_score, 1)) for c in candidates[:5]])

    log.info("[swing] Phase 2: fetching swing-window netgex for top %d...",
             phase2_candidates)
    t0 = time.time()
    candidates = _phase2_scan(client, cache, candidates, phase2_candidates,
                               progress_cb=progress_cb, min_dte=min_dte, max_dte=max_dte)
    log.info("[swing] Phase 2 done in %.1fs.", time.time() - t0)

    deduped = _dedupe_share_classes(candidates)

    # MEASURED SUPPRESSION (2026-06-10): buckets the outcome grader marks
    # SUPPRESSED (e.g. trend_continuation bearish: 1-for-13, 92% stop rate)
    # no longer consume actionable top-N slots. Up to 3 still ride along
    # flagged `suppressed` so the grader keeps accumulating evidence — same
    # philosophy as day-trade shadow mode: measure, don't just ban.
    try:
        from .swing_segments import edge_grades as _edge_grades
        _grades = _edge_grades()
    except Exception as _e:
        log.debug("[swing] edge grades unavailable (%s) — no suppression", _e)
        _grades = {}

    def _is_suppressed(c) -> bool:
        g = _grades.get((c.top_setup_type, c.top_setup_direction))
        return bool(g and g.get("grade") == "SUPPRESSED")

    actionable = [c for c in deduped if not _is_suppressed(c)]
    suppressed_riders = [c for c in deduped if _is_suppressed(c)][:3]
    selected = actionable[:final_picks] + suppressed_riders
    if suppressed_riders:
        log.info("[swing] %d suppressed-bucket candidate(s) demoted to "
                 "measure-only: %s", len(suppressed_riders),
                 ", ".join(f"{c.ticker} {c.top_setup_type} {c.top_setup_direction}"
                            for c in suppressed_riders))

    log.info("[swing] Top %d picks (after dedup + suppression):", final_picks)
    for c in selected:
        log.info("    %s %s %s conf=%.0f score=%.1f%s  %s",
                 c.ticker, c.top_setup_direction or "—",
                 c.top_setup_type or "—",
                 c.top_setup_confidence, c.swing_score,
                 " [SUPPRESSED/measure-only]" if _is_suppressed(c) else "",
                 " | ".join(c.reasons[:3]))

    picks = []
    for c in selected:
        # Reconstruct a SwingSetup to feed the trade picker
        trade = None
        if c.top_setup_type and c.top_setup_direction:
            try:
                # For the majors quick-scan (max_dte<=14), clamp the suggested
                # contract DTE to the weekly-2-week window so the trade idea
                # matches the GEX window we actually analyzed.
                _ideal = c.top_setup_ideal_dte or 21
                if max_dte <= 14:
                    _ideal = min(_ideal, max_dte)
                fake = SwingSetup(
                    setup_type=c.top_setup_type,
                    direction=c.top_setup_direction,
                    confidence=c.top_setup_confidence,
                    entry_zone_low=c.setup_entry_low,
                    entry_zone_high=c.setup_entry_high,
                    target_1=c.setup_target_1,
                    target_2=c.setup_target_2,
                    stop=c.setup_stop,
                    ideal_dte=_ideal,
                )
                idea = pick_swing_contract(fake, c.ticker, underlying_price=c.close)
                if idea:
                    trade = {
                        "action": idea.action,
                        "strike": idea.suggested_strike,
                        "moneyness": idea.moneyness,
                        "delta_band": idea.delta_band,
                        "dte": idea.ideal_dte,
                        "hold_horizon": idea.hold_horizon,
                        "rationale": idea.rationale,
                        "fast_thesis": idea.fast_thesis,
                    }
            except Exception:
                pass
        picks.append({
            "ticker": c.ticker,
            "sector": c.sector,
            "setup": c.top_setup_type,
            "direction": c.top_setup_direction,
            "confidence": c.top_setup_confidence,
            "score": c.swing_score,
            # Component breakdown — surfaces the 3-pillar weighting on cards
            "score_trend": c.score_trend,
            "score_setup": c.score_setup,
            "score_flow": c.score_flow,
            "score_gex": c.score_gex,
            "score_rs": c.score_rs,
            "score_iv": c.score_iv,
            "score_max_trend": W_TREND,
            "score_max_setup": W_SETUP,
            "score_max_flow": W_MULTIDAY_FLOW,
            "score_max_gex": W_LONG_GEX,
            "score_max_total": SCORE_MAX,
            "ideal_dte": c.top_setup_ideal_dte,
            "entry_low": c.setup_entry_low,
            "entry_high": c.setup_entry_high,
            "target_1": c.setup_target_1,
            "target_2": c.setup_target_2,
            "stop": c.setup_stop,
            "rr": c.setup_rr,
            "fvg_top": c.setup_fvg_top,
            "fvg_bottom": c.setup_fvg_bottom,
            "close": c.close,
            "atr14": c.atr14,
            "regime": c.regime,
            "earnings_in_window": c.earnings_in_window,
            "earnings_days": c.earnings_days,
            "reasons": c.reasons[:5],
            "trade": trade,
            # Measure-only rider from a SUPPRESSED outcome bucket — graded
            # by swing_outcomes like everything else, but not actionable.
            "suppressed": _is_suppressed(c),
        })

    report = [c.to_dict() for c in candidates]
    date_str = _today_et_date_str()

    # Guard: a total data outage (every fetch failed — e.g. InsightSentry quota
    # exhausted AND yfinance fallback also down) yields picks with no close and
    # no setup. Don't clobber a good prior report with that empty husk — keep
    # serving the last good scan instead of showing "$— / no setup" everywhere.
    has_data = any(p.get("close") for p in picks)
    if not has_data:
        prior = latest_swing_report()
        if prior and any(p.get("close") for p in prior.get("picks", [])):
            log.warning("[swing] scan produced no data (provider outage) — "
                        "keeping prior good report from %s, not overwriting.",
                        prior.get("date_str"))
            return {
                "date_str": date_str, "picks": [], "universe_size": len(universe),
                "n_candidates": len(candidates), "report": report,
                "error": "no_data", "kept_prior": prior.get("date_str"),
            }
    # 2026-12-15: sector ETF rotation board + each pick's sector tide (display/record only,
    # not scored). Failure here must never block the scan save.
    try:
        from .etf_rotation import compute_and_store, annotate, latest_board
        compute_and_store()
        annotate(picks, latest_board())
    except Exception as e:
        log.warning("[swing] etf rotation failed: %s", e)
    # 2026-12-16 (PREREG_VEX_1215): record VEX for the picks + RV/ADV for the cached universe, stamp
    # display-only VEX fields. NOT scored, NOT ranked. Failure must never block the save.
    try:
        from .vex_scan import swing_hook
        swing_hook(picks, cache, date_str)
    except Exception as e:
        log.warning("[swing] vex hook failed: %s", e)
    _save_swing_watchlist(date_str, picks, report, len(universe), method=method)

    # Record each pick for forward edge-tracking (underlying MFE/MAE over the
    # setup's DTE horizon). This is how we'll learn whether the swing detectors
    # actually have edge — not just whether they fire.
    try:
        from .signal_tracker import record_signal
        for p in picks:
            if not p.get("setup") or not p.get("direction") or not p.get("close"):
                continue
            horizon_h = (p.get("ideal_dte") or 21) * 24
            record_signal(
                signal_type="swing_setup",
                subtype=p["setup"],
                ticker=p["ticker"],
                direction=p["direction"],
                entry_spot=p["close"],
                confidence=p.get("confidence"),
                target_1_spot=p.get("target_1"),
                target_2_spot=p.get("target_2"),
                stop_spot=p.get("stop"),
                horizon_hours=horizon_h,
                meta={"score": p.get("score"), "sector": p.get("sector")},
            )
    except Exception as e:
        log.warning("[swing] signal recording failed: %s", e)

    return {
        "date_str": date_str,
        "picks": picks,
        "universe_size": len(universe),
        "n_candidates": len(candidates),
        "report": report,
    }
