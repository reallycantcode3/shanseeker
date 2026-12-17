"""ShanSeeker — Flask web UI."""
from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path

# Ensure project root on path
ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from flask import Flask, render_template, jsonify, request

from lib.bullflow import Bullflow
from lib.config import ALL_TICKERS, WATCHLIST
from lib.snapshots import (
    latest_snapshot, snapshot_at_or_before, alerts_for_ticker, save_snapshot,
    snapshot_at_open_today, snapshot_at_prev_close, snapshot_n_days_ago,
    snapshots_today, fetch_alerts_log,
)
from lib.analyzer import (
    analyze, compare, build_multi_window, derive_price_targets, derive_key_levels,
    compose_wall, compare_per_expiration,
)
from lib.setups import detect_setups
from lib.chart_analyzer import analyze_chart, combined_thesis
from lib.checklist import build_checklist
from lib.flow import recent_alerts_summary
from lib.contract_guide import contract_guide, all_guides
from lib.flow_quality import classify_alert as _classify_flow_alert
from lib.live_quote import get_live_quote
from lib.loaded_strikes import compute_loaded_strikes
from lib.weekly_filter import filter_to_weekly, WEEKLY_MAX_DTE
from lib.key_levels import build_key_levels, near_levels
# ShanSeeker operates in WEEKLY FOCUS mode — all GEX analysis is scoped to
# strikes expiring within WEEKLY_MAX_DTE days. Backtest: 1-5 DTE +92% avg,
# >30 DTE only +7%. Swing positioning gets a separate view.

app = Flask(__name__, template_folder=str(ROOT / "web" / "templates"),
            static_folder=str(ROOT / "web" / "static"))

# Expose contract guide helpers to all templates
app.jinja_env.globals["contract_guide"] = contract_guide
app.jinja_env.globals["all_contract_guides"] = all_guides
app.jinja_env.globals["WEEKLY_MAX_DTE"] = WEEKLY_MAX_DTE
# Watchlist (for typeahead, mobile menus, etc.)
app.jinja_env.globals["watchlist_all"] = list(ALL_TICKERS)


@app.template_filter("urlencode_nonempty")
def urlencode_nonempty(d):
    """URL-encode a dict, omitting None/empty/falsy values. Used by filter chips."""
    from urllib.parse import urlencode
    if not isinstance(d, dict):
        return ""
    pairs = {k: v for k, v in d.items() if v}
    return urlencode(pairs)


@app.template_filter("datetime_local")
def datetime_local(unix_ts):
    """Render unix timestamp as 'May 8, 2026 · 1:42 PM ET'."""
    from datetime import datetime
    import zoneinfo
    if not unix_ts:
        return "—"
    et = zoneinfo.ZoneInfo("America/New_York")
    dt = datetime.fromtimestamp(float(unix_ts), tz=et)
    return dt.strftime("%b %d · %I:%M %p ET").replace(" 0", " ")


@app.template_filter("time_local")
def time_local(unix_ts):
    """Render unix timestamp as 'HH:MM:SS' in US/Eastern."""
    from datetime import datetime
    import zoneinfo
    if not unix_ts:
        return "—"
    et = zoneinfo.ZoneInfo("America/New_York")
    return datetime.fromtimestamp(float(unix_ts), tz=et).strftime("%H:%M:%S")


def _fmt_gex(v):
    if v is None:
        return "—"
    sign = "+" if v >= 0 else ""
    av = abs(v)
    if av >= 1e9:
        return f"{sign}{v/1e9:.2f}B"
    if av >= 1e6:
        return f"{sign}{v/1e6:.1f}M"
    return f"{sign}{v:.0f}"


def _setup_to_dict(s, analysis=None):
    """Convert a Setup → dict. If `analysis` is provided, also attaches a TradeIdea
    with concrete strike/DTE/stop/target recommendations."""
    out = {
        "ticker": s.ticker,
        "setup_type": s.setup_type,
        "direction": s.direction,
        "horizon": s.horizon,
        "confidence": s.confidence,
        "target_strike": s.target_strike,
        "spot_price": s.spot_price,
        "thesis": s.thesis,
        "reasons": s.reasons,
        "flow_count": s.flow_count,
        "dynamics_note": s.dynamics_note,
    }
    if analysis is not None:
        try:
            from lib.trade_picker import pick_contract
            idea = pick_contract(s, analysis)
            out["trade_idea"] = idea.to_dict()
        except Exception as e:
            # Don't let trade picker failure break the whole summary
            out["trade_idea"] = None
            out["_trade_idea_error"] = str(e)
    return out


def _history_provider(ticker: str):
    """Returns weekly-filtered historical snapshots so dynamics are weekly-native."""
    now = time.time()
    def provider(key: str):
        if key == "15m":
            return filter_to_weekly(snapshot_at_or_before(ticker, now - 15 * 60))
        if key == "1h":
            return filter_to_weekly(snapshot_at_or_before(ticker, now - 60 * 60))
        if key == "open":
            return filter_to_weekly(snapshot_at_open_today(ticker))
        if key == "prev_close":
            return filter_to_weekly(snapshot_at_prev_close(ticker))
        if key == "3d":
            return filter_to_weekly(snapshot_n_days_ago(ticker, 3))
        if key == "1w":
            return filter_to_weekly(snapshot_n_days_ago(ticker, 5))
        return None
    return provider


def _analysis_summary(ticker: str, history_minutes: int = 30) -> dict | None:
    raw_snap = latest_snapshot(ticker)
    # Freshness guard (2026-06-24): latest_snapshot() returns the most recent row
    # at ANY age. A just-added / under-polled ticker (before its first fresh poll)
    # can return a PRIOR-session snapshot and we'd present it as the live board —
    # the ASTS bug (showed spot $91.98 / walls 80-120 from 2026-06-11 while ASTS
    # actually traded ~$69 on 06-24). Only withhold when the snapshot is stale AND
    # its spot no longer matches an independent live quote, so normal overnight /
    # weekend viewing (price effectively unchanged) still renders.
    if raw_snap is not None:
        try:
            from datetime import datetime as _dtg
            _age = time.time() - _dtg.fromisoformat(raw_snap.as_of.replace("Z", "+00:00")).timestamp()
        except Exception:
            _age = 0.0
        if _age > 1800:  # >30 min (watched names poll ~1/min in RTH, so this is off-session/under-polled)
            _live = None
            try:
                from lib.live_quote import get_live_quote
                _lq = get_live_quote(ticker)
                _live = _lq.price if _lq else None
            except Exception:
                _live = None
            _diverged = (_live and raw_snap.spot_price
                         and abs(raw_snap.spot_price - _live) / _live > 0.04)
            if _diverged or (_live is None and _age > 86400):
                app.logger.warning(
                    "stale GEX withheld for %s: snapshot spot=%.2f age=%.0fmin vs live=%s",
                    ticker, raw_snap.spot_price or 0, _age / 60, _live)
                return None
    snap = filter_to_weekly(raw_snap)
    if not snap or not snap.strikes:
        return None
    # Detect if the adaptive fallback widened the filter (weekly-only ticker like PLTR).
    # If the minimum DTE among surviving strikes is > 3, we know we fell back to 7.
    from datetime import datetime as _dt
    adaptive_mode = False
    min_dte = None
    try:
        today = _dt.fromisoformat(snap.as_of.replace("Z", "+00:00")).date()
        dtes = []
        for s in snap.strikes:
            try:
                exp = _dt.strptime(str(s.expiration), "%Y%m%d").date()
                dtes.append((exp - today).days)
            except (ValueError, TypeError):
                pass
        if dtes:
            min_dte = min(dtes)
            adaptive_mode = min_dte > 3
    except Exception:
        pass
    analysis = analyze(snap)
    multi = build_multi_window(snap, _history_provider(ticker))
    dynamics = multi.intraday
    alerts = alerts_for_ticker(ticker, since_unix=time.time() - 6 * 3600)
    # Build wall compositions for the top GEX walls (dashboard summary)
    wc = {}
    for w in (analysis.walls_above + analysis.walls_below)[:6]:
        if w is not None:
            wc[w.strike] = compose_wall(snap, w.strike)
    # Per-expiration deltas from the closest available history snapshot (weekly-filtered)
    ped: list = []
    then = filter_to_weekly(snapshot_at_or_before(ticker, time.time() - 15 * 60))
    if then is not None:
        ped = compare_per_expiration(then, snap)
    setups_all = detect_setups(analysis, dynamics, alerts, multi=multi,
                               wall_compositions=wc, per_exp_deltas=ped)
    # Resolve conflicts — only surface high-conviction, direction-dominant setups
    from lib.conflict_resolver import resolve_setups
    resolved = resolve_setups(setups_all, ticker=ticker)
    setups = resolved.actionable
    targets = derive_price_targets(analysis)
    return {
        "conflict": {
            "conflicted": resolved.conflicted,
            "reason": resolved.conflict_reason,
            "dominant_direction": resolved.dominant_direction,
            "top_bullish_conf": resolved.top_bullish_conf,
            "top_bearish_conf": resolved.top_bearish_conf,
            "suppressed_count": len(resolved.suppressed),
        },
        "adaptive_mode": adaptive_mode,
        "min_dte": min_dte,
        "ticker": ticker,
        "spot": snap.spot_price,
        "as_of": snap.as_of,
        "total_net_gex": analysis.total_net_gex,
        "total_net_gex_fmt": _fmt_gex(analysis.total_net_gex),
        "regime": analysis.regime,
        "regime_strength": analysis.regime_strength,
        "dealer_bias": analysis.dealer_bias,
        "gamma_flip": analysis.gamma_flip,
        "flip_distance_pct": analysis.flip_distance_pct,
        "nearest_wall": (analysis.nearest_wall.strike if analysis.nearest_wall else None),
        "nearest_wall_dist_pct": (analysis.nearest_wall.distance_pct
                                  if analysis.nearest_wall else None),
        "max_pos_wall": (analysis.max_pos_wall.strike if analysis.max_pos_wall else None),
        "max_pos_gex": (analysis.max_pos_wall.net_gex if analysis.max_pos_wall else None),
        "max_neg_wall": (analysis.max_neg_wall.strike if analysis.max_neg_wall else None),
        "max_neg_gex": (analysis.max_neg_wall.net_gex if analysis.max_neg_wall else None),
        "setups": [_setup_to_dict(s, analysis=analysis) for s in setups[:3]],
        "top_setup": _setup_to_dict(setups[0], analysis=analysis) if setups else None,
        "flow_count_6h": len(alerts),
        "bias": targets.bias,
        "target": targets.primary_target,
        "thesis": targets.thesis,
    }


# ---------- routes ----------

@app.route("/")
def index():
    """Dashboard — all tickers at a glance."""
    from lib.config import current_watchlist
    # Use today's runtime watchlist (premarket-scan picks if available, else BASE)
    active_tickers = current_watchlist()
    rows = []
    missing = []   # tickers we tried to scan but got no data — shown as placeholders
    for t in active_tickers:
        summary = _analysis_summary(t)
        if summary:
            summary["tier"] = "daytrade" if t in WATCHLIST["daytrade"] else "swing"
            summary["has_data"] = True
            rows.append(summary)
        else:
            # No snapshot or empty GEX — still show as a placeholder so user knows
            # the ticker is configured but has no usable data right now.
            missing.append({
                "ticker": t,
                "tier": "daytrade" if t in WATCHLIST["daytrade"] else "swing",
                "has_data": False,
                "reason": "No GEX data — Bullflow returned empty strikes or no snapshot captured yet",
            })
    rows.sort(key=lambda r: (r["top_setup"]["confidence"] if r.get("top_setup") else 0),
              reverse=True)
    return render_template("dashboard.html", rows=rows, missing=missing,
                           daytrade=WATCHLIST["daytrade"],
                           swing=WATCHLIST["swing"],
                           active_tickers=active_tickers)


@app.route("/search")
def search():
    """Search for any ticker — fetches fresh GEX + saves snapshot, redirects to ticker page."""
    from flask import redirect, url_for
    q = (request.args.get("q") or "").strip().upper()
    if not q:
        return redirect(url_for("index"))
    # Strip common prefixes / non-alphanumerics
    q = "".join(ch for ch in q if ch.isalnum())
    if not q:
        return redirect(url_for("index"))
    # Warm the live quote cache so the ticker page header shows a price instantly,
    # even if Bullflow doesn't have GEX data for this symbol.
    try:
        get_live_quote(q)
    except Exception:
        pass
    # Try to pull a fresh snapshot
    try:
        snap = Bullflow().netgex(q)
        if not snap.strikes:
            # Fall through to ticker page anyway if we have a live quote — at least
            # the user sees the price + we surface "no GEX coverage"
            if get_live_quote(q) is not None:
                return redirect(url_for("ticker_detail", ticker=q))
            return render_template("not_found.html", ticker=q,
                                   error=f"No GEX data available for {q}"), 404
        save_snapshot(snap)
        return redirect(url_for("ticker_detail", ticker=q))
    except Exception as e:
        msg = str(e)
        if "429" in msg:
            err = ("Bullflow rate limit hit (1 req per 5 sec). "
                   "ShanSeeker is currently polling — try again in a few seconds.")
        else:
            err = f"Failed to fetch GEX for {q}: {msg}"
        # If we already have a cached snapshot, fall through to detail page
        cached = latest_snapshot(q)
        if cached:
            return redirect(url_for("ticker_detail", ticker=q))
        return render_template("not_found.html", ticker=q, error=err), 502


@app.route("/ticker/<ticker>")
def ticker_detail(ticker):
    """Per-ticker drill-down page with full GEX heatmap (WEEKLY FOCUS)."""
    ticker = ticker.upper()
    snap = filter_to_weekly(latest_snapshot(ticker))
    if not snap or not snap.strikes:
        return render_template("not_found.html", ticker=ticker), 404
    analysis = analyze(snap)
    multi = build_multi_window(snap, _history_provider(ticker))
    dynamics = multi.intraday
    alerts = alerts_for_ticker(ticker, since_unix=time.time() - 6 * 3600)
    # --- Wall composition (per-expiration breakdown) for top walls
    wall_comp: dict[float, object] = {}
    comp_targets = []
    if analysis.max_pos_wall: comp_targets.append(analysis.max_pos_wall.strike)
    if analysis.max_neg_wall: comp_targets.append(analysis.max_neg_wall.strike)
    for w in (analysis.walls_above + analysis.walls_below)[:8]:
        if w is not None and w.strike not in comp_targets:
            comp_targets.append(w.strike)
    for strike in comp_targets[:6]:
        wall_comp[strike] = compose_wall(snap, strike)
    # --- Per-expiration deltas over the last 15m (huge 0DTE signal) — weekly-filtered
    per_exp_deltas: list = []
    then_for_exp = filter_to_weekly(snapshot_at_or_before(ticker, time.time() - 15 * 60))
    if then_for_exp is not None:
        per_exp_deltas = compare_per_expiration(then_for_exp, snap)
    # --- Chart read (needed early so setups can use EMA alignment)
    chart_read_for_setups = None
    try:
        chart_read_for_setups = analyze_chart(ticker)
    except Exception:
        pass
    setups = detect_setups(
        analysis, dynamics, alerts, multi=multi,
        wall_compositions=wall_comp,
        per_exp_deltas=per_exp_deltas,
        chart_read=chart_read_for_setups,
    )
    targets = derive_price_targets(analysis)
    levels = derive_key_levels(analysis)

    # --- Loaded Strikes (composite gamma+flow+proximity+urgency scoring)
    loaded_strikes = compute_loaded_strikes(
        analysis=analysis,
        targets=targets,
        alerts=alerts,
        per_exp_deltas=per_exp_deltas,
        max_strikes=8,
    )

    # --- Unified Key Levels (session + chart + GEX) for the reversal-anchor strip
    key_levels = build_key_levels(analysis, chart_read_for_setups)
    near_lvl = near_levels(key_levels, max_bps=25)

    # Build chart data — filter to ±10% of spot for readability, drop noise
    aggs = analysis.aggregates
    spot = snap.spot_price
    relevant_aggs = [a for a in aggs
                     if abs(a.strike - spot) / spot * 100 <= 10
                     and abs(a.net_gex) >= 1e6]
    # Sort by strike ascending so chart reads bottom (low) -> top (high)
    relevant_aggs.sort(key=lambda x: x.strike)
    strikes = [a.strike for a in relevant_aggs]
    net_gex_vals = [a.net_gex for a in relevant_aggs]
    call_gex_vals = [a.call_gex for a in relevant_aggs]
    put_gex_vals = [a.put_gex for a in relevant_aggs]

    # Mark each strike with its level rank for highlighting
    level_lookup = {}
    if levels.king_node:
        level_lookup[levels.king_node.strike] = levels.king_node
    for lvl in levels.resistances + levels.supports:
        level_lookup.setdefault(lvl.strike, lvl)
    strike_ranks = [
        level_lookup[s].rank if s in level_lookup else None
        for s in strikes
    ]

    # GEX Profile data — butterfly view: calls on right, puts on left, cumulative overlay
    # Use the same filtered strikes, sorted ascending
    profile_strikes = strikes
    profile_call_gex = call_gex_vals
    profile_put_gex = put_gex_vals  # already negative (puts are negative GEX)
    # Cumulative net GEX from bottom strike up — locates the gamma flip visually
    cumulative = []
    running = 0.0
    for v in net_gex_vals:
        running += v
        cumulative.append(running)
    # Find gamma flip x-position visually: where cumulative crosses zero
    flip_strike = None
    for i in range(1, len(cumulative)):
        if cumulative[i-1] * cumulative[i] < 0:
            # interpolate
            c0, c1 = cumulative[i-1], cumulative[i]
            s0, s1 = profile_strikes[i-1], profile_strikes[i]
            frac = -c0 / (c1 - c0) if (c1 - c0) != 0 else 0
            flip_strike = s0 + frac * (s1 - s0)
            break
    profile_data = {
        "strikes": profile_strikes,
        "call_gex": profile_call_gex,
        "put_gex": profile_put_gex,
        "net_gex": net_gex_vals,
        "cumulative": cumulative,
        "spot": snap.spot_price,
        "king_strike": levels.king_node.strike if levels.king_node else None,
        "flip_visual_strike": flip_strike,
        "strike_ranks": strike_ranks,
    }

    # Build 2D heatmap data: strike (rows) x expiration (cols)
    # Numeric table style (like Bullflow): each cell has value, formatted string, color intensity
    spot = snap.spot_price
    all_exps = sorted({s.expiration for s in snap.strikes})
    heatmap_grid = {}
    for s in snap.strikes:
        heatmap_grid.setdefault(s.strike, {})[s.expiration] = s.net_gex
    # Focus on strikes within ±10% of spot for readability
    nearby_strikes = sorted([s for s in heatmap_grid.keys()
                              if abs(s - spot) / spot * 100 <= 10],
                             reverse=True)
    # Focus on first ~12 expirations (nearer dated dominate)
    nearby_exps = all_exps[:12]
    # Find max absolute value for intensity scaling
    max_abs = 1.0
    for strike in nearby_strikes:
        for exp in nearby_exps:
            v = abs(heatmap_grid.get(strike, {}).get(exp, 0))
            if v > max_abs:
                max_abs = v
    # Build cells with formatted values + colors
    def _fmt_cell(v: float) -> str:
        if v == 0:
            return ""
        a = abs(v)
        if a >= 1e6:
            s = f"{v/1e6:.1f}M"
        elif a >= 1e3:
            s = f"{v/1e3:.0f}K"
        else:
            s = f"{v:.0f}"
        return s
    def _cell_color(v: float, max_abs: float) -> str:
        if v == 0 or max_abs == 0:
            return "transparent"
        intensity = min(1.0, abs(v) / max_abs)
        # Use a perceptual scale — sqrt to brighten lower magnitudes
        intensity = intensity ** 0.5
        if v > 0:
            return f"rgba(34, 197, 94, {intensity * 0.6:.3f})"
        return f"rgba(239, 68, 68, {intensity * 0.6:.3f})"
    # Find king cell (largest |v|) for highlighting
    king_strike = levels.king_node.strike if levels.king_node else None
    heatmap_rows = []
    for strike in nearby_strikes:
        cells = []
        for exp in nearby_exps:
            v = heatmap_grid.get(strike, {}).get(exp, 0.0)
            cells.append({
                "value": v,
                "text": _fmt_cell(v),
                "color": _cell_color(v, max_abs),
                "is_king": king_strike is not None and strike == king_strike and v != 0 and abs(v) >= max_abs * 0.5,
            })
        heatmap_rows.append({
            "strike": strike,
            "is_above_spot": strike > spot,
            "is_at_spot": abs(strike - spot) < (spot * 0.001),  # within 0.1%
            "cells": cells,
        })
    # Compute "spot row" insertion: find position between two adjacent strikes
    spot_row_idx = None
    for i, row in enumerate(heatmap_rows):
        if row["strike"] < spot:
            spot_row_idx = i
            break
    # Format expirations for display: "MAY 11"
    from datetime import datetime as _dt
    exp_labels = []
    for e in nearby_exps:
        try:
            d = _dt.strptime(e, "%Y%m%d")
            exp_labels.append(d.strftime("%b %d").upper())
        except ValueError:
            exp_labels.append(e)
    # Top GEX nodes: top 3 cells by absolute value
    flat_cells = []
    for strike in nearby_strikes:
        for exp_i, exp in enumerate(nearby_exps):
            v = heatmap_grid.get(strike, {}).get(exp, 0)
            if v != 0:
                flat_cells.append({
                    "strike": strike, "exp": exp, "exp_label": exp_labels[exp_i],
                    "value": v, "abs_val": abs(v),
                })
    flat_cells.sort(key=lambda c: -c["abs_val"])
    top_nodes = flat_cells[:3]
    for node in top_nodes:
        node["formatted"] = _fmt_cell(node["value"])
        node["is_positive"] = node["value"] > 0

    heatmap_data = {
        "rows": heatmap_rows,
        "exp_labels": exp_labels,
        "spot_row_idx": spot_row_idx,
        "spot": spot,
        "top_nodes": top_nodes,
        "max_abs": max_abs,
    }

    # Build intraday evolution data: total GEX + spot over today
    today = snapshots_today(ticker)
    intraday = {
        "times": [],
        "spot": [],
        "total_net_gex": [],
        "max_pos_strike": [],
        "max_neg_strike": [],
    }
    from datetime import datetime
    import zoneinfo
    et = zoneinfo.ZoneInfo("America/New_York")
    for captured_at, ssnap in today:
        t_str = datetime.fromtimestamp(captured_at, tz=et).strftime("%H:%M")
        intraday["times"].append(t_str)
        intraday["spot"].append(ssnap.spot_price)
        intraday["total_net_gex"].append(ssnap.total_net_gex)
        # Find max pos/neg strikes at each point
        pos_strikes = [(s.strike, s.net_gex) for s in ssnap.strikes if s.net_gex > 0]
        neg_strikes = [(s.strike, s.net_gex) for s in ssnap.strikes if s.net_gex < 0]
        intraday["max_pos_strike"].append(
            max(pos_strikes, key=lambda x: x[1])[0] if pos_strikes else None
        )
        intraday["max_neg_strike"].append(
            min(neg_strikes, key=lambda x: x[1])[0] if neg_strikes else None
        )

    # --- Δ GEX by Strike for each intraday window ---
    # Build aggregated-by-strike net GEX maps for "now" and each comparison window
    from lib.analyzer import aggregate_by_strike
    now_by_strike = {a.strike: a.net_gex for a in analysis.aggregates}

    def _delta_for_window(then_snap):
        if then_snap is None:
            return None
        then_by_strike = {a.strike: a.net_gex for a in aggregate_by_strike(then_snap)}
        all_strikes = set(now_by_strike.keys()) | set(then_by_strike.keys())
        rows = []
        for s in all_strikes:
            # focus on strikes within +/- 10% of spot for readability
            if abs(s - snap.spot_price) / snap.spot_price * 100 > 10:
                continue
            then_v = then_by_strike.get(s, 0.0)
            now_v = now_by_strike.get(s, 0.0)
            delta = now_v - then_v
            if abs(delta) < 5e5:
                continue
            rows.append((s, then_v, now_v, delta))
        rows.sort(key=lambda r: r[0])
        return rows

    # Resolve raw snapshots (not just dynamics objects) for delta math
    def _then_snapshot(key):
        if key == "15m":
            return snapshot_at_or_before(ticker, time.time() - 15 * 60)
        if key == "1h":
            return snapshot_at_or_before(ticker, time.time() - 60 * 60)
        if key == "open":
            return snapshot_at_open_today(ticker)
        return None

    delta_windows = {}
    for key in ("15m", "1h", "open"):
        rows = _delta_for_window(_then_snapshot(key))
        if rows:
            delta_windows[key] = {
                "strikes": [r[0] for r in rows],
                "then": [r[1] for r in rows],
                "now": [r[2] for r in rows],
                "delta": [r[3] for r in rows],
            }

    # --- Strike-evolution matrix for heatmap ---
    # Use union of strikes from today's snapshots, restricted to +/-10% of current spot
    evolution = None
    if len(today) >= 2:
        strike_union: set[float] = set()
        for _, ss in today:
            for s in ss.strikes:
                if abs(s.strike - snap.spot_price) / snap.spot_price * 100 <= 8:
                    strike_union.add(s.strike)
        sorted_strikes = sorted(strike_union, reverse=True)  # top of heatmap = high strike
        time_labels = []
        z_matrix = []
        for _, ss in today:
            time_labels.append("")  # filled below
            by_strike = {}
            for r in ss.strikes:
                by_strike[r.strike] = by_strike.get(r.strike, 0.0) + r.net_gex
            z_matrix.append([by_strike.get(s, 0.0) for s in sorted_strikes])
        # Transpose so rows = strikes, cols = time
        z_t = list(map(list, zip(*z_matrix)))
        time_labels = []
        for captured_at, _ in today:
            time_labels.append(datetime.fromtimestamp(captured_at, tz=et).strftime("%H:%M"))
        # Drop strikes that are flat zero across all times to denoise
        keep = []
        keep_z = []
        for i, row in enumerate(z_t):
            if max(abs(v) for v in row) >= 5e5:
                keep.append(sorted_strikes[i])
                keep_z.append(row)
        if keep:
            evolution = {
                "strikes": keep,
                "times": time_labels,
                "z": keep_z,
            }

    # --- Header KPIs: price change vs prev close + grade ---
    prev_close_snap = snapshot_at_prev_close(ticker)
    if prev_close_snap and prev_close_snap.spot_price:
        change_dollar = spot - prev_close_snap.spot_price
        change_pct = change_dollar / prev_close_snap.spot_price * 100
    else:
        change_dollar = None
        change_pct = None

    # Setup grade = top setup confidence, mapped to A+/A/B+/etc.
    top_conf = setups[0].confidence if setups else 0
    if top_conf >= 90:
        grade = "A+"
    elif top_conf >= 80:
        grade = "A"
    elif top_conf >= 70:
        grade = "B+"
    elif top_conf >= 60:
        grade = "B"
    elif top_conf >= 50:
        grade = "C"
    else:
        grade = "—"

    # Heat label based on regime strength
    heat_map = {"weak": "Cool", "moderate": "Warm", "strong": "Hot", "extreme": "Blazing"}
    heat = heat_map.get(analysis.regime_strength, "Neutral")

    # --- Price Ladder: SL, OTE, Spot, PT1, PT2, PT3 ---
    # SL = strongest support (S1), OTE = same (or gamma flip below if exists)
    # PT1/PT2/PT3 = nearest 3 resistances (or supports if bearish)
    ladder_points = []
    if targets.bias == "bullish":
        # SL = nearest support
        sl_level = levels.supports[0] if levels.supports else None
        # Targets = R1, R2, R3 (or king if above)
        ladder_targets = levels.resistances[:3]
    elif targets.bias == "bearish":
        sl_level = levels.resistances[0] if levels.resistances else None
        ladder_targets = levels.supports[:3]
    else:
        sl_level = levels.supports[0] if levels.supports else None
        ladder_targets = levels.resistances[:2] + levels.supports[:1]

    ladder = {
        "spot": spot,
        "sl": sl_level.strike if sl_level else None,
        "sl_reason": sl_level.label if sl_level else "—",
        "targets": [
            {
                "label": f"PT{i+1}",
                "strike": t.strike,
                "rank": t.rank,
                "distance_pct": t.distance_pct,
                "net_gex": t.net_gex,
            } for i, t in enumerate(ladder_targets)
        ],
        "bias": targets.bias,
    }
    # Compute range for ladder min/max
    ladder_prices = [spot]
    if sl_level: ladder_prices.append(sl_level.strike)
    ladder_prices.extend([t.strike for t in ladder_targets])
    if ladder_prices:
        lp_min, lp_max = min(ladder_prices), max(ladder_prices)
        pad = (lp_max - lp_min) * 0.08
        ladder["axis_min"] = lp_min - pad
        ladder["axis_max"] = lp_max + pad
    else:
        ladder["axis_min"] = spot * 0.95
        ladder["axis_max"] = spot * 1.05

    # --- Stats: R:R, Win Prob (proxy), Hold, Heat ---
    rr = None
    if sl_level and ladder_targets:
        risk = abs(spot - sl_level.strike)
        reward = abs(ladder_targets[0].strike - spot)
        if risk > 0:
            rr = reward / risk
    # Win probability proxy: top setup confidence
    win_prob_pct = top_conf
    # Hold = top setup horizon
    horizon_map = {"0dte": "Same day", "weekly": "1-5 days", "swing": "1-3 weeks"}
    hold_label = horizon_map.get(setups[0].horizon, "—") if setups else "—"

    header_stats = {
        "change_dollar": change_dollar,
        "change_pct": change_pct,
        "grade": grade,
        "heat": heat,
        "rr": rr,
        "win_prob": win_prob_pct,
        "hold": hold_label,
        "top_conf": top_conf,
    }

    # --- Chart analysis (rule-based technicals from InsightSentry) ---
    chart_read = chart_read_for_setups  # already fetched above (5min cached)
    chart_alignment = None
    if chart_read is not None:
        try:
            chart_alignment = combined_thesis(chart_read, targets.bias, targets.primary_target)
        except Exception:
            pass

    # --- Confluence checklist (GEX + Chart + Flow + Context) ---
    flow_for_checklist = recent_alerts_summary(alerts, since_minutes=120)
    checklist = build_checklist(
        analysis=analysis,
        levels=levels,
        targets=targets,
        multi=multi,
        chart=chart_read,
        flow_summary=flow_for_checklist,
    )

    # Swing setup card — surface if today's swing scan has this ticker
    swing_pick = None
    try:
        from lib.swing_scanner import latest_swing_report
        sr = latest_swing_report()
        if sr and sr.get("picks"):
            for p in sr["picks"]:
                if p.get("ticker") == ticker:
                    swing_pick = p
                    break
    except Exception:
        pass

    return render_template(
        "ticker.html",
        ticker=ticker,
        snap=snap,
        analysis=analysis,
        header_stats=header_stats,
        ladder=ladder,
        dynamics=dynamics,
        multi=multi,
        alerts=alerts[:30],
        setups=setups,
        targets=targets,
        levels=levels,
        swing_pick=swing_pick,
        chart={
            "strikes": strikes,
            "net_gex": net_gex_vals,
            "call_gex": call_gex_vals,
            "put_gex": put_gex_vals,
            "strike_ranks": strike_ranks,
            "spot": snap.spot_price,
            "flip": analysis.gamma_flip,
            "king_strike": levels.king_node.strike if levels.king_node else None,
        },
        heatmap=heatmap_data,
        intraday=intraday,
        delta_windows=delta_windows,
        evolution=evolution,
        profile=profile_data,
        chart_read=chart_read,
        chart_alignment=chart_alignment,
        checklist=checklist,
        fmt_gex=_fmt_gex,
        wall_comp=wall_comp,
        per_exp_deltas=per_exp_deltas[:20],
        loaded_strikes=loaded_strikes,
        key_levels=key_levels,
        near_levels=near_lvl,
    )


# ============================================================================
# PUBLIC routes — friend-shareable read-only views (Cloudflare Tunnel ready).
# Curated, no parameters, no internal state mutation, disclaimer banner baked in.
# Endpoints intentionally namespaced so they can't conflict with internal pages.
# ============================================================================

def _public_generated_stamp() -> str:
    import datetime as _dt, zoneinfo as _zi
    et = _zi.ZoneInfo("America/New_York")
    return _dt.datetime.now(et).strftime("%Y-%m-%d %H:%M ET")


@app.route("/public")
@app.route("/public/")
def public_landing():
    return render_template("public_landing.html",
                            generated_at=_public_generated_stamp())


@app.route("/public/today")
def public_today():
    """Read-only mirror of /today — PROVEN-edge setups firing now."""
    from lib.edge_gate import grade as edge_grade, proven_signals
    from lib.config import current_watchlist
    watchlist = current_watchlist()
    proven_now, watch_now, ticker_context = [], [], []
    for t in watchlist:
        summary = _analysis_summary(t)
        if not summary:
            continue
        ticker_context.append({
            "ticker": t,
            "spot": summary.get("spot"),
            "regime": summary.get("regime"),
            "total_net_gex_fmt": summary.get("total_net_gex_fmt"),
        })
        for s in summary.get("setups", []):
            g = edge_grade(s["setup_type"], s.get("direction"))
            enriched = dict(s)
            enriched.update({"edge_grade": g.grade, "edge_expectancy": g.expectancy,
                              "edge_n": g.n, "edge_win_rate": g.win_rate,
                              "edge_mfe_mae": g.mfe_mae_ratio,
                              "spot": summary.get("spot")})
            if g.grade == "PROVEN":
                proven_now.append(enriched)
            elif g.grade == "WATCH":
                watch_now.append(enriched)
    proven_now.sort(key=lambda s: -s["edge_expectancy"])
    watch_now.sort(key=lambda s: -s.get("confidence", 0))
    return render_template("public_today.html",
                            proven_now=proven_now, watch_now=watch_now,
                            ticker_context=ticker_context,
                            generated_at=_public_generated_stamp())


@app.route("/public/edge")
def public_edge():
    """Read-only mirror of /edge — full signal scoreboard."""
    from lib.edge_report import build_edge_report
    return render_template("public_edge.html",
                            report=build_edge_report(),
                            generated_at=_public_generated_stamp())


@app.route("/public/swing")
def public_swing():
    """Read-only mirror of /swing — top picks + coiling-at-displacement watch list."""
    from lib.swing_scanner import latest_swing_report
    report = latest_swing_report()
    coiling = _coiling_at_displacement(report)
    return render_template("public_swing.html",
                            scan=report, coiling=coiling,
                            generated_at=_public_generated_stamp())


@app.route("/public/about")
def public_about():
    return render_template("public_about.html",
                            generated_at=_public_generated_stamp())


@app.route("/today")
def today_page():
    """The single command view — proven-edge setups live across the watchlist,
    ranked by measured expectancy.

    This is the home screen. It answers one question: 'what, if anything, has
    proven edge AND is firing right now?' Signals without proven edge are
    deliberately not shown here — they live on /edge (gathering evidence).
    """
    from lib.edge_gate import grade as edge_grade, proven_signals, all_grades
    from lib.config import current_watchlist

    watchlist = current_watchlist()
    proven_now = []        # setups firing right now that have PROVEN edge
    watch_now = []         # firing setups still gathering evidence (WATCH)
    ticker_context = []    # GEX regime per ticker for the context strip

    for t in watchlist:
        summary = _analysis_summary(t)
        if not summary:
            continue
        ticker_context.append({
            "ticker": t,
            "spot": summary.get("spot"),
            "regime": summary.get("regime"),
            "regime_strength": summary.get("regime_strength"),
            "total_net_gex_fmt": summary.get("total_net_gex_fmt"),
            "conflicted": summary.get("conflict", {}).get("conflicted"),
        })
        for s in summary.get("setups", []):
            g = edge_grade(s["setup_type"], s.get("direction"))
            enriched = dict(s)
            enriched["edge_grade"] = g.grade
            enriched["edge_expectancy"] = g.expectancy
            enriched["edge_reason"] = g.reason
            enriched["edge_n"] = g.n
            enriched["edge_win_rate"] = g.win_rate
            enriched["edge_mfe_mae"] = g.mfe_mae_ratio
            enriched["regime"] = summary.get("regime")
            enriched["spot"] = summary.get("spot")
            if g.grade == "PROVEN":
                proven_now.append(enriched)
            elif g.grade == "WATCH":
                watch_now.append(enriched)
            # SUPPRESSED: deliberately not shown on the command view

    proven_now.sort(key=lambda s: -s["edge_expectancy"])
    watch_now.sort(key=lambda s: -s.get("confidence", 0))

    # The proven-edge catalogue (what CAN fire, regardless of whether it is now)
    proven_catalogue = [
        {"setup_type": st, "direction": d, "expectancy": g.expectancy,
         "n": g.n, "win_rate": g.win_rate, "mfe_mae": g.mfe_mae_ratio,
         "reason": g.reason}
        for st, d, g in proven_signals()
    ]

    return render_template(
        "today.html",
        proven_now=proven_now,
        watch_now=watch_now,
        ticker_context=ticker_context,
        proven_catalogue=proven_catalogue,
        watchlist=watchlist,
    )


@app.route("/trend")
def trend_page():
    """Level x block trend-day read (PREREG_TREND_1217). Watch only."""
    return render_template("trend.html")


@app.route("/api/trend")
def api_trend():
    """Live read per ticker (IS bars cached 55 s) + recorded checkpoints. No George call here: the recorder polls."""
    from lib import trend_read
    try:
        return jsonify(_finite_json(trend_read.live_board()))
    except Exception as e:
        log.warning("trend board failed: %s", e)
        return jsonify({"error": str(e)[:200]})


@app.route("/moc")
def moc_page():
    """SPX MOC calculator: what is known about the close, with tested hit rates. No orders, no alerts."""
    return render_template("moc.html")


@app.route("/api/moc")
def api_moc():
    """Reads the moc_* tables and lib/moc_*.json only. No vendor call here (shared Bullflow key)."""
    from lib import moc
    try:
        return jsonify(moc.state())
    except Exception as e:
        return jsonify({"error": str(e)[:200]}), 500


@app.route("/api/moc/imbalance", methods=["POST"])
def api_moc_imbalance():
    """Save today's published MOC imbalance from pasted text (the free public source is not always posted)."""
    from lib import moc
    if not request.is_json:
        return jsonify({"ok": False, "error": "send JSON"}), 400
    text = str((request.get_json(silent=True) or {}).get("text") or "")[:600]
    got = moc.parse_imbalance(text if "MOC" in text.upper() else "MOC " + text)
    if not got:
        return jsonify({"ok": False, "error": "could not read an S&P 500 number"}), 400
    got.update(posted_at=None, raw=" ".join(text.split())[:200])
    moc.save_imbalance(moc._now().strftime("%Y-%m-%d"), got, source="manual")
    return jsonify({"ok": True, "saved": got})


@app.route("/moc/board")
def moc_board_page():
    """MOC strategy board: each strategy's call at its fixed time, graded vs the official close, forward record."""
    return render_template("moc_board.html")


@app.route("/api/moc/board")
def api_moc_board():
    """Reads moc_ticks / moc_imbalance only (lib/moc_board.py). No vendor call."""
    from lib import moc_board
    try:
        return jsonify(moc_board.board())
    except Exception as e:
        return jsonify({"error": str(e)[:200]}), 500


@app.route("/scan")
def gex_scan_page():
    """GEX map scanner — PM-style structural scan with heatmap grids."""
    return render_template("scan.html")


@app.route("/api/gex-scan")
def api_gex_scan():
    """GEX-map scan. ?scope=watchlist (16, instant DB) | core (49) | universe
    (215). Watchlist runs live every call. Core/universe serve the cached
    sweep (they take minutes); refresh them via /api/gex-scan/refresh."""
    from lib.gex_map_scan import scan_full, load_cache, sweep_status
    from lib.config import current_watchlist
    import time as _t
    scope = request.args.get("scope", "watchlist")
    if scope == "watchlist":
        try:
            scored = scan_full(current_watchlist(), client=None)
        except Exception as e:
            app.logger.warning("gex-scan failed: %s", e)
            return jsonify({"scored": [], "error": str(e)})
        return jsonify({"scope": scope, "scored": scored, "ts": _t.time(),
                         "cached": False})
    # core / universe → cached
    cache = load_cache(scope) or {"scored": [], "ts": None, "count": 0}
    cache["scope"] = scope
    cache["cached"] = True
    cache["sweep_status"] = sweep_status(scope)
    return jsonify(cache)


@app.route("/api/gex-scan/refresh", methods=["POST"])
def api_gex_scan_refresh():
    """Kick a background sweep for a scope (core/universe). Returns immediately;
    the page polls /api/gex-scan?scope=… for the result."""
    from lib.gex_map_scan import start_sweep
    from lib.gex_universe import SCOPES
    scope = (request.args.get("scope") or (request.json or {}).get("scope") or "core")
    if scope not in SCOPES:
        return jsonify({"error": f"unknown scope {scope}"}), 400
    status = start_sweep(scope, SCOPES[scope])
    return jsonify({"scope": scope, "status": status})


@app.route("/api/gex-flow/<ticker>")
def api_gex_flow(ticker):
    """Intraday GEX trajectory + rule-based likely-move read for one ticker.
    Powers the expandable detail on Day Plan cards. 5-min cached."""
    from lib.gex_flow import build_gex_flow
    try:
        return jsonify(build_gex_flow(ticker))
    except Exception as e:
        app.logger.warning("gex flow failed for %s: %s", ticker, e)
        return jsonify({"ticker": ticker.upper(), "series": [], "shifts": {},
                         "reads": [], "error": str(e)}), 200


@app.route("/api/big-prints")
def api_big_prints():
    """Recent BIG PRINT alerts (last 2h) — powers the phone-ring sound in
    base.html. Tiny payload, polled with the sidebar refresh."""
    import time as _t
    from lib.snapshots import connect
    try:
        with connect() as c:
            rows = c.execute(
                """SELECT id, ticker, thesis, fired_at FROM alerts_log
                   WHERE setup_type = 'big_print' AND fired_at >= ?
                   ORDER BY id DESC LIMIT 10""",
                (_t.time() - 2 * 3600,),
            ).fetchall()
        return jsonify({"prints": [dict(r) for r in rows]})
    except Exception as e:
        app.logger.warning("big-prints api failed: %s", e)
        return jsonify({"prints": []})


@app.route("/api/day-plan")
def api_day_plan():
    """Per-ticker morning game plan — mechanical playbook from live GEX +
    chart state. No AI calls; rules come from the session-validated edge
    data (fade-the-wall in positive gamma, go-with in negative)."""
    from lib.day_plan import build_day_plan
    try:
        plan = build_day_plan()
    except Exception as e:
        app.logger.warning("day plan build failed: %s", e)
        plan = []
    return jsonify({"plan": plan, "ts": time.time()})


@app.route("/api/game-plan")
def api_game_plan():
    """2026-12-02: game plan cards for SPY, QQQ + the scanner's top names
    (15m pattern + trigger, 1H level event, above/below ladders). Cached 5 min."""
    from lib.game_plan import build as build_game_plan
    try:
        return jsonify(build_game_plan(force=request.args.get("refresh") == "1"))
    except Exception as e:
        app.logger.warning("game plan build failed: %s", e)
        return jsonify({"plans": [], "error": str(e)[:200]})


@app.route("/api/trade-now")
def api_trade_now():
    """Trade Now rail — recent directional fires packaged as actionable
    tickets (contract, live premium, entry state, session-validated tier,
    tags). Read-only; every value comes from columns the collector already
    maintains, so this endpoint makes zero API calls."""
    from lib.trade_ticket import build_tickets
    try:
        tickets = build_tickets()
    except Exception as e:
        app.logger.warning("trade-now build failed: %s", e)
        tickets = []
    # Tag each ticket with whether Mimir is actually IN the trade (vs shadow).
    try:
        markers = _mimir_positions_by_alert([t.get("alert_id") for t in tickets])
        for t in tickets:
            t["mimir"] = markers.get(t.get("alert_id"))
    except Exception as e:
        app.logger.warning("trade-now mimir markers failed: %s", e)
    return jsonify({"tickets": tickets, "ts": time.time()})


@app.route("/setups")
def all_setups():
    """All setups across the watchlist, sorted by confidence."""
    all_setups = []
    for t in ALL_TICKERS:
        summary = _analysis_summary(t)
        if summary:
            for s in summary["setups"]:
                s["tier"] = "daytrade" if t in WATCHLIST["daytrade"] else "swing"
                all_setups.append(s)
    all_setups.sort(key=lambda s: s["confidence"], reverse=True)
    return render_template("setups.html", setups=all_setups)


def _mimir_positions_by_alert(alert_ids):
    """Map alert_id -> Mimir's marker state for the feed (2026-06-23). Batch,
    no N+1. Distinguishes a real position Mimir is IN from a shadow-only
    (advisory) one, so the feed can clearly show which signals Mimir actually
    paper-traded vs merely recorded.

    Links by the alert_id column (positions opened after it was added) OR the
    legacy trigger_ref (= the alert id for setup_high_conf positions opened
    before the column existed). State priority: in > closed(real) > shadow.
    """
    ids = []
    for a in alert_ids or []:
        try:
            ids.append(int(a))
        except (TypeError, ValueError):
            pass
    if not ids:
        return {}
    ph = ",".join("?" for _ in ids)
    str_ids = [str(i) for i in ids]
    rank = {"in": 3, "closed": 2, "shadow": 1}
    out: dict = {}
    from lib.snapshots import connect as _connect
    with _connect() as c:
        rows = c.execute(
            f"""SELECT id, alert_id, trigger_ref, COALESCE(is_shadow,0) AS is_shadow,
                       status, symbol, direction, unrealized_pnl, realized_pnl,
                       total_capture_ratio, closed_at
                FROM paper_positions
                WHERE alert_id IN ({ph})
                   OR (trigger_source='setup_high_conf' AND trigger_ref IN ({ph}))
                ORDER BY opened_at""",
            (*ids, *str_ids),
        ).fetchall()
    for r in rows:
        aid = r["alert_id"]
        if aid is None:
            try:
                aid = int(r["trigger_ref"])
            except (TypeError, ValueError):
                continue
        if r["is_shadow"]:
            state = "shadow"
        elif r["status"] in ("open", "partial_t1"):
            state = "in"
        else:
            state = "closed"
        cur = out.get(aid)
        if cur is None or rank[state] > rank[cur["state"]]:
            out[aid] = {
                "state": state, "position_id": r["id"], "status": r["status"],
                "is_shadow": bool(r["is_shadow"]),
                "unrealized_pnl": r["unrealized_pnl"], "realized_pnl": r["realized_pnl"],
                "total_capture_ratio": r["total_capture_ratio"],
            }
    return out


@app.route("/performance")
def performance_page():
    """2026-12-01: what the collected signals did - shown vs quiet, tag, setup,
    checklist votes, R:R gate, level type, time of day."""
    from lib.edge_report import signal_performance
    days = int(request.args.get("days", 60))
    perf = signal_performance(days=days)
    return render_template("performance.html", perf=perf, days=days)


@app.route("/api/signals.csv")
def signals_csv():
    """Download every plan-era signal with its plan, checklist, tag and outcome."""
    import csv, io
    from lib.snapshots import connect as _connect
    cols = ["id", "fired_at", "ticker", "setup_type", "direction", "horizon", "signal_tag",
            "visibility", "confidence", "entry_spot", "plan_stop", "plan_t1", "plan_rr",
            "plan_gate", "plan_result", "plan_r_close", "plan_r_max", "plan_r_min",
            "option_symbol_at_fire", "option_premium_at_fire", "option_premium_peak",
            "mfe_session_pct", "mae_session_pct", "fin_session_pct", "gex_sign_at_fire",
            "checklist_json", "plan_json", "contract_json", "thesis"]
    with _connect() as c:
        rows = c.execute(f"SELECT {', '.join(cols)} FROM alerts_log WHERE plan_json IS NOT NULL "
                         "ORDER BY fired_at").fetchall()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        w.writerow([r[k] for k in cols])
    from flask import Response
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=shanseeker_signals.csv"})


@app.route("/alerts-log")
def alerts_log_page():
    """Journal of every fired alert with status + return tracking."""
    from collections import defaultdict
    from datetime import datetime, timedelta
    import zoneinfo
    et = zoneinfo.ZoneInfo("America/New_York")

    # Filters
    ticker_filter = request.args.get("ticker") or None
    status_filter = request.args.get("status") or None
    days = int(request.args.get("days", 14))
    since = time.time() - days * 24 * 3600

    rows = fetch_alerts_log(since_unix=since, limit=2000,
                             ticker=ticker_filter, status=status_filter)
    # 2026-12-01: default view = SHOWN (high-confidence) signals plus pre-tag
    # history; ?view=all adds the quietly collected ones, ?view=quiet only those.
    view = request.args.get("view", "shown")
    n_quiet = len([r for r in rows if r.get("visibility") == "quiet"])
    if view == "shown":
        rows = [r for r in rows if r.get("visibility") != "quiet"]
    elif view == "quiet":
        rows = [r for r in rows if r.get("visibility") == "quiet"]
    # Package B (2026-12-01): decode the per-alert plan / checklist / contract /
    # reasons so the log shows the full reasoning behind every signal.
    import json as _json
    for r in rows:
        for col, key in (("plan_json", "plan"), ("checklist_json", "checklist"),
                         ("contract_json", "contract"), ("reasons_json", "reasons")):
            try:
                r[key] = _json.loads(r.get(col) or ("[]" if key == "reasons" else "{}"))
            except Exception:
                r[key] = [] if key == "reasons" else {}
        prem0, peak, cur = (r.get("option_premium_at_fire"), r.get("option_premium_peak"),
                            r.get("option_premium_current"))
        r["opt_peak_pct"] = ((peak / prem0 - 1) * 100) if (prem0 and peak) else None
        r["opt_now_pct"] = ((cur / prem0 - 1) * 100) if (prem0 and cur) else None
        r["why"] = [x for x in (r.get("reasons") or [])
                    if isinstance(x, str) and not x.startswith(("Plan:", "Checklist "))]

    # Bucket by trading day for the P&L summary cards
    by_day = defaultdict(list)
    for r in rows:
        d = datetime.fromtimestamp(r["fired_at"], tz=et).strftime("%Y-%m-%d")
        by_day[d].append(r)

    # Build last-5-day summary
    today = datetime.now(et).date()
    daily_cards = []
    seen = set()
    for r in rows:
        d = datetime.fromtimestamp(r["fired_at"], tz=et).date()
        if d in seen or d > today:
            continue
        seen.add(d)
        if len(daily_cards) >= 5:
            break
        day_alerts = by_day[d.strftime("%Y-%m-%d")]
        scored = [a for a in day_alerts
                  if a["max_return_pct"] is not None
                  and a["status"] != "pending"]
        # Sum of max_return_pct (treating each as a position)
        total_mfe = sum(a["max_return_pct"] or 0 for a in day_alerts) / max(len(day_alerts), 1)
        hits = len([a for a in day_alerts if a["status"] == "hit_target"])
        daily_cards.append({
            "date": d.strftime("%b %d, %Y").upper(),
            "iso_date": d.strftime("%Y-%m-%d"),
            "n_alerts": len(day_alerts),
            "n_hits": hits,
            "n_resolved": len(scored),
            "avg_mfe": total_mfe,
        })

    # Overall stats
    total = len(rows)
    pending = len([r for r in rows if r["status"] == "pending"])
    hit = len([r for r in rows if r["status"] == "hit_target"])
    expired = len([r for r in rows if r["status"] == "expired"])

    # Mark which fired alerts Mimir actually paper-traded ("Mimir IN") vs only
    # shadowed (advisory) — batch, no N+1.
    try:
        mimir_markers = _mimir_positions_by_alert([r["id"] for r in rows])
    except Exception as e:
        app.logger.warning("mimir markers failed: %s", e)
        mimir_markers = {}

    return render_template(
        "alerts_log.html",
        rows=rows, view=view, n_quiet=n_quiet,
        daily_cards=daily_cards,
        total=total, pending=pending, hit=hit, expired=expired,
        days=days,
        ticker_filter=ticker_filter,
        status_filter=status_filter,
        all_tickers=sorted(set(r["ticker"] for r in rows)),
        mimir_markers=mimir_markers,
    )


@app.route("/api/alerts/<int:alert_id>/state", methods=["POST"])
def api_alerts_set_user_state(alert_id):
    """Apply a manual user_state transition. JSON body:
       { "state": "entered" | "partial" | "closed" | "watching",
         "price": <optional float>  // fill price or exit price depending on state }
    """
    from lib.alert_lifecycle import set_user_state, ENTERED, PARTIAL, CLOSED, WATCHING
    data = request.get_json(silent=True) or {}
    state = (data.get("state") or "").lower()
    if state not in (WATCHING, ENTERED, PARTIAL, CLOSED):
        return jsonify({"error": f"invalid state: {state}"}), 400
    price = data.get("price")
    try:
        price = float(price) if price not in (None, "") else None
    except Exception:
        price = None
    kwargs = {}
    if state == ENTERED:   kwargs["entry_price"] = price
    elif state == PARTIAL: kwargs["t1_price"] = price
    elif state == CLOSED:  kwargs["exit_price"] = price
    ok = set_user_state(alert_id, state, **kwargs)
    if not ok:
        return jsonify({"error": "alert not found"}), 404

    # Push to Discord — user-driven transitions (entered / partial / closed / watching)
    # so the channel reflects every action you take in the UI. Per Shan: contract-value
    # tracking starts only at Mimir's entry, so the "entered" ping is when the price
    # field becomes meaningful.
    try:
        from lib.snapshots import connect as _connect
        with _connect() as c:
            row = c.execute("SELECT * FROM alerts_log WHERE id=?", (alert_id,)).fetchone()
        if row is not None:
            from lib.notifier import notify_user_state_change
            notify_user_state_change(
                alert=dict(row), new_user_state=state, price=price,
            )
    except Exception:
        pass

    return jsonify({"status": "ok", "alert_id": alert_id, "user_state": state, "price": price})


@app.route("/api/vex/board")
def api_vex_board():
    """PREREG_VEX_1215 node board (display only, UNTESTED)."""
    from lib import vex_scan as _vs
    n = min(int(request.args.get("n", 50)), 500)
    return jsonify(_finite_json(_vs.latest_board(n)))


@app.route("/api/vex/ticker/<ticker>")
def api_vex_ticker(ticker):
    from lib import vex_scan as _vs
    days = min(int(request.args.get("days", 30)), 400)
    return jsonify(_finite_json({"ticker": ticker.upper(), "rows": _vs.ticker_history(ticker, days)}))


@app.route("/api/vex/status")
def api_vex_status():
    from lib import vex_scan as _vs
    return jsonify(_finite_json({"runs": _vs.runs(5)}))


@app.route("/api/netvex/<ticker>")
def api_netvex(ticker):
    """Test endpoint for /netvex schema verification.

    Hits Bullflow's /netvex endpoint and returns the parsed VexSnapshot plus the
    VannaAnalysis. On the first call after deploy, verify the response fields look
    right (strikes have call_vex/put_vex/net_vex values, regime makes sense).
    If the API returns different field names, edit Bullflow.netvex() in
    lib/bullflow.py — the parser already tolerates 'vex' OR 'vanna' suffixes.
    """
    from lib.bullflow import Bullflow
    from lib.vanna_analyzer import analyze_vanna
    from dataclasses import asdict
    try:
        snap = Bullflow().netvex(ticker.upper())
    except Exception as e:
        return jsonify({"error": str(e), "ticker": ticker.upper()}), 500
    analysis = analyze_vanna(snap)
    return jsonify({
        "ticker": snap.ticker,
        "spot_price": snap.spot_price,
        "as_of": snap.as_of,
        "n_strikes": len(snap.strikes),
        "total_net_vex": snap.total_net_vex,
        "regime": analysis.regime,
        "regime_strength": analysis.regime_strength,
        "vol_response": analysis.vol_response,
        "walls_above": [asdict(w) for w in analysis.walls_above[:3]],
        "walls_below": [asdict(w) for w in analysis.walls_below[:3]],
        "max_pos_wall": asdict(analysis.max_pos_wall) if analysis.max_pos_wall else None,
        "max_neg_wall": asdict(analysis.max_neg_wall) if analysis.max_neg_wall else None,
        "sample_strikes": [
            {"expiration": s.expiration, "strike": s.strike,
             "call_vex": s.call_vex, "put_vex": s.put_vex, "net_vex": s.net_vex}
            for s in snap.strikes[:5]
        ],
    })


@app.route("/lab")
def alert_lab_page():
    """Alert Lab — hypothesis-driven Bullflow alert backtesting + comparison."""
    from lib.alert_lab import latest_results
    return render_template("lab.html", data=latest_results())


# Scan state: shared between background worker and the polling status endpoint.
_PM_SCAN_STATE = {
    "status": "idle",            # idle | running | done | error
    "started_at": None,
    "finished_at": None,
    "error": None,
    "phase": None,               # 'phase1' | 'phase2' | None
    "phase_label": "",
    "done": 0,
    "total": 0,
    "current_ticker": "",
    "progress_pct": 0,
    "eta_sec": None,
    "progress_msg": "",
}
_PM_SCAN_LOCK = __import__("threading").Lock()

# Time budgets (used for ETA + overall % calc).
# Phase 1 is fast (~5-10s on 93 names — chart_analyzer is cached).
# Phase 2 is 5.5s × 30 candidates = 165s, the dominant cost.
_PHASE1_BUDGET_SEC = 15
_PHASE2_BUDGET_SEC = 5.5 * 30


def _scan_progress_cb(phase: str, done: int, total: int, ticker: str):
    """Callback invoked by premarket_scanner after each ticker. Updates state for the UI."""
    now = time.time()
    # Compute overall progress (phase1 = 0-25%, phase2 = 25-100%)
    if phase == "phase1":
        phase_pct = (done / total) if total else 0
        overall_pct = 25 * phase_pct
        eta_sec = _PHASE1_BUDGET_SEC * (1 - phase_pct) + _PHASE2_BUDGET_SEC
        label = "Phase 1: scanning universe for gap, flow, volume…"
    elif phase == "phase2":
        phase_pct = (done / total) if total else 0
        overall_pct = 25 + 75 * phase_pct
        eta_sec = (total - done) * 5.5
        label = "Phase 2: fetching GEX for top candidates (rate-limited)…"
    else:
        overall_pct = 0
        eta_sec = None
        label = phase
    with _PM_SCAN_LOCK:
        _PM_SCAN_STATE.update({
            "phase": phase,
            "phase_label": label,
            "done": done,
            "total": total,
            "current_ticker": ticker,
            "progress_pct": round(overall_pct, 1),
            "eta_sec": int(eta_sec) if eta_sec is not None else None,
            "progress_msg": f"{label} ({done}/{total} · {ticker})",
        })


def _run_pm_scan_background():
    """Worker function — runs the scan and updates global state via callback."""
    from lib.premarket_scanner import run_premarket_scan
    with _PM_SCAN_LOCK:
        if _PM_SCAN_STATE["status"] == "running":
            return
        _PM_SCAN_STATE.update({
            "status": "running",
            "started_at": time.time(),
            "finished_at": None,
            "error": None,
            "phase": "phase1",
            "phase_label": "Starting…",
            "done": 0, "total": 0, "current_ticker": "",
            "progress_pct": 0,
            "eta_sec": _PHASE1_BUDGET_SEC + _PHASE2_BUDGET_SEC,
            "progress_msg": "Starting scan…",
        })
    try:
        run_premarket_scan(progress_cb=_scan_progress_cb)
        with _PM_SCAN_LOCK:
            _PM_SCAN_STATE.update({
                "status": "done",
                "finished_at": time.time(),
                "progress_pct": 100,
                "eta_sec": 0,
                "progress_msg": "Scan complete.",
            })
    except Exception as e:
        with _PM_SCAN_LOCK:
            _PM_SCAN_STATE.update({
                "status": "error",
                "finished_at": time.time(),
                "error": str(e),
                "progress_msg": f"Error: {e}",
            })


@app.route("/tickers", methods=["GET"])
def tickers_page():
    """Manage manual ticker picks for today (or any date)."""
    from lib.snapshots import get_manual_tickers, _et_today_str
    from lib.config import BASE_WATCHLIST, current_watchlist
    date_str = request.args.get("date") or _et_today_str()
    manual = get_manual_tickers(date_str)
    runtime = current_watchlist()
    return render_template(
        "tickers.html",
        manual=manual,
        runtime=runtime,
        base=list(BASE_WATCHLIST),
        date_str=date_str,
    )


@app.route("/api/tickers/add", methods=["POST"])
def api_tickers_add():
    """Add one or more tickers to today's manual list."""
    from lib.snapshots import add_manual_tickers, _et_today_str
    data = request.get_json(silent=True) or request.form
    raw = (data.get("tickers") or "").strip()
    note = (data.get("note") or "").strip() or None
    date_str = (data.get("date") or "").strip() or _et_today_str()
    if not raw:
        return jsonify({"error": "no tickers"}), 400
    # Accept comma- and space-separated input
    parts = []
    for chunk in raw.replace(",", " ").split():
        parts.append(chunk.upper())
    added = add_manual_tickers(parts, date_str=date_str, note=note)
    return jsonify({"added": added, "date": date_str})


@app.route("/api/tickers/remove", methods=["POST"])
def api_tickers_remove():
    """Remove one ticker from today's manual list."""
    from lib.snapshots import remove_manual_ticker, _et_today_str
    data = request.get_json(silent=True) or request.form
    ticker = (data.get("ticker") or "").strip().upper()
    date_str = (data.get("date") or "").strip() or _et_today_str()
    if not ticker:
        return jsonify({"error": "no ticker"}), 400
    ok = remove_manual_ticker(ticker, date_str=date_str)
    return jsonify({"removed": ok, "ticker": ticker})


@app.route("/api/tickers/clear", methods=["POST"])
def api_tickers_clear():
    from lib.snapshots import clear_manual_tickers, _et_today_str
    data = request.get_json(silent=True) or request.form
    date_str = (data.get("date") or "").strip() or _et_today_str()
    n = clear_manual_tickers(date_str=date_str)
    return jsonify({"cleared": n, "date": date_str})


@app.route("/premarket")
@app.route("/opportunity-scanner")   # 2026-12-01: renamed (Shan); /premarket kept for old links
def premarket_page():
    """Premarket scan dashboard — wide scan across S&P 100, picks today's 15."""
    from lib.premarket_scanner import latest_scan_report
    report = latest_scan_report()
    return render_template(
        "premarket.html",
        scan=report,
        scan_state=dict(_PM_SCAN_STATE),
    )


@app.route("/api/feeds")
def api_feeds():
    """Live status of every external data feed — powers the topbar indicator."""
    from lib.feeds import feed_status
    force = request.args.get("force") == "1"
    try:
        feeds = feed_status(force=force)
    except Exception as e:
        return jsonify({"feeds": [], "error": str(e)}), 500
    # Worst-status rollup for a single summary glyph.
    rank = {"down": 4, "quota": 3, "warn": 3, "fallback": 2, "unknown": 1,
            "off": 0, "idle": 0, "ok": 0}
    worst = max((f.get("status", "unknown") for f in feeds), key=lambda s: rank.get(s, 1), default="unknown")
    return jsonify({"feeds": feeds, "worst": worst, "ts": time.time()})


@app.route("/health")
def health():
    """Operational health — process liveness, data freshness, stale-code flag.

    Overall status:
      ok    — collector beat recent AND data fresh AND code not stale
      warn  — data getting stale OR running stale code
      down  — collector hasn't beat in a long while (or never)
    """
    from lib.heartbeat import read_all
    from lib.snapshots import connect

    beats = {b["process"]: b for b in read_all()}

    # Latest snapshot age (independent liveness check)
    with connect() as c:
        row = c.execute("SELECT MAX(captured_at) AS m FROM snapshots").fetchone()
    latest_snap = row["m"] if row and row["m"] else None
    snap_age = (time.time() - latest_snap) if latest_snap else None

    collector = beats.get("collector")
    flow = beats.get("flow_stream")

    # Determine overall status. During market hours we'd expect a beat every
    # ~1-2 min; be lenient (snapshots can lag) — warn at 5 min, down at 15 min.
    status = "ok"
    reasons = []
    coll_age = collector["beat_age_sec"] if collector else None
    data_fresh = snap_age is not None and snap_age < 300

    if coll_age is None:
        # No heartbeat. If snapshots are still flowing, the collector is alive
        # but running PRE-heartbeat code → warn (restart to upgrade), not down.
        if data_fresh:
            status = "warn"
            reasons.append("collector heartbeat missing but data is flowing — "
                           "running pre-heartbeat code; restart to upgrade")
        else:
            status = "down"; reasons.append("collector not running (no heartbeat, no fresh data)")
    elif coll_age > 900:
        status = "down" if not data_fresh else "warn"
        reasons.append(f"collector silent {int(coll_age)}s")
    elif coll_age > 300:
        status = "warn"; reasons.append(f"collector slow ({int(coll_age)}s)")

    if collector and collector.get("stale_code"):
        if status == "ok":
            status = "warn"
        reasons.append("collector running stale code — restart to pick up changes")
    if flow and flow.get("stale_code"):
        reasons.append("flow_stream running stale code")
    if snap_age is not None and snap_age > 900 and status == "ok":
        status = "warn"; reasons.append(f"snapshots stale ({int(snap_age)}s)")

    return jsonify({
        "status": status,
        "reasons": reasons,
        "collector": collector,
        "flow_stream": flow,
        "latest_snapshot_age_sec": int(snap_age) if snap_age is not None else None,
        "checked_at": time.time(),
    })


@app.route("/api/premarket/scan", methods=["POST"])
def api_premarket_scan_start():
    """Kick off a premarket scan in the background. Returns immediately."""
    import threading
    with _PM_SCAN_LOCK:
        if _PM_SCAN_STATE["status"] == "running":
            return jsonify({"status": "already_running",
                            "started_at": _PM_SCAN_STATE["started_at"]}), 409
    t = threading.Thread(target=_run_pm_scan_background, daemon=True)
    t.start()
    return jsonify({"status": "started"})


@app.route("/api/premarket/status")
def api_premarket_status():
    """Poll for scan progress. Frontend hits this every few seconds while running."""
    with _PM_SCAN_LOCK:
        return jsonify(dict(_PM_SCAN_STATE))


# ============================================================================
# Swing scanner (after-hours 1-4 week setups). Mirrors the premarket pattern.
# ============================================================================

_SWING_SCAN_STATE = {
    "status": "idle",
    "started_at": None,
    "finished_at": None,
    "error": None,
    "phase": None,
    "phase_label": "",
    "done": 0,
    "total": 0,
    "current_ticker": "",
    "progress_pct": 0,
    "eta_sec": None,
    "progress_msg": "",
}
_SWING_SCAN_LOCK = __import__("threading").Lock()

# Time budgets for ETA (universe ~194 names).
# earnings refresh ≈ ~30s (one yfinance call per ticker, but cached after first run)
# phase1 ≈ ~25s (InsightSentry daily bars, 8 req/s, cached SPY benchmark)
# phase2 ≈ 5.5s × 30 = 165s (Bullflow netgex rate-limited)
_SWING_EARNINGS_BUDGET_SEC = 30
_SWING_PHASE1_BUDGET_SEC = 30
_SWING_PHASE2_BUDGET_SEC = 5.5 * 30


def _swing_progress_cb(phase: str, done: int, total: int, ticker: str):
    """Called by run_swing_scan after each ticker. Updates state for the UI."""
    if phase == "earnings":
        phase_pct = (done / total) if total else 0
        overall_pct = 5 * phase_pct
        eta_sec = _SWING_EARNINGS_BUDGET_SEC * (1 - phase_pct) + \
                   _SWING_PHASE1_BUDGET_SEC + _SWING_PHASE2_BUDGET_SEC
        label = "Refreshing earnings calendar…"
    elif phase == "phase1":
        phase_pct = (done / total) if total else 0
        overall_pct = 5 + 25 * phase_pct
        eta_sec = _SWING_PHASE1_BUDGET_SEC * (1 - phase_pct) + _SWING_PHASE2_BUDGET_SEC
        label = "Phase 1: daily TA + setups + multi-day flow…"
    elif phase == "phase2":
        phase_pct = (done / total) if total else 0
        overall_pct = 30 + 70 * phase_pct
        eta_sec = (total - done) * 5.5
        label = "Phase 2: fetching swing-window GEX (rate-limited)…"
    else:
        overall_pct = 0
        eta_sec = None
        label = phase
    with _SWING_SCAN_LOCK:
        _SWING_SCAN_STATE.update({
            "phase": phase,
            "phase_label": label,
            "done": done,
            "total": total,
            "current_ticker": ticker,
            "progress_pct": round(overall_pct, 1),
            "eta_sec": int(eta_sec) if eta_sec is not None else None,
            "progress_msg": f"{label} ({done}/{total} · {ticker})",
        })


def _run_swing_scan_background(majors: bool = False):
    from lib.swing_scanner import run_swing_scan
    from lib.swing_universe import SWING_MAJORS
    with _SWING_SCAN_LOCK:
        if _SWING_SCAN_STATE["status"] == "running":
            return
        _SWING_SCAN_STATE.update({
            "status": "running",
            "started_at": time.time(),
            "finished_at": None,
            "error": None,
            "phase": "earnings" if not majors else "phase1",
            "phase_label": "Starting…",
            "done": 0, "total": 0, "current_ticker": "",
            "progress_pct": 0,
            "eta_sec": (90 if majors else
                        (_SWING_EARNINGS_BUDGET_SEC + _SWING_PHASE1_BUDGET_SEC
                         + _SWING_PHASE2_BUDGET_SEC)),
            "progress_msg": ("Starting majors quick-scan…" if majors
                             else "Starting swing scan…"),
        })
    try:
        if majors:
            # Majors quick-scan: ~14 liquid names, 7-14 DTE (weekly to 2 weeks),
            # skip earnings refresh for speed. ~1-1.5 min.
            run_swing_scan(
                universe=SWING_MAJORS,
                phase2_candidates=len(SWING_MAJORS),
                progress_cb=_swing_progress_cb,
                refresh_earnings=False,
                min_dte=7, max_dte=14,
                method="majors_quick",
            )
        else:
            run_swing_scan(progress_cb=_swing_progress_cb)
        with _SWING_SCAN_LOCK:
            _SWING_SCAN_STATE.update({
                "status": "done",
                "finished_at": time.time(),
                "progress_pct": 100,
                "eta_sec": 0,
                "progress_msg": "Swing scan complete.",
            })
    except Exception as e:
        with _SWING_SCAN_LOCK:
            _SWING_SCAN_STATE.update({
                "status": "error",
                "finished_at": time.time(),
                "error": str(e),
                "progress_msg": f"Error: {e}",
            })


def _sector_distribution(picks: list[dict]) -> dict:
    """Count picks per sector — for diversity warnings on the swing page."""
    out: dict[str, int] = {}
    for p in picks:
        s = p.get("sector") or "Other"
        out[s] = out.get(s, 0) + 1
    return out


def _coiling_at_displacement(report) -> list:
    """Mine every candidate's setups for displacement COILING states (watch-only).

    These rarely top the ranked picks (a quiet base scores low on trend/flow), so
    we surface them as a dedicated watch list — the loaded setups Shan wants to
    catch *before* they break.
    """
    if not report or not report.get("report"):
        return []
    out = []
    for cand in report["report"]:
        if cand.get("error"):
            continue
        for s in (cand.get("all_setups") or []):
            st = s.get("type", "")
            if not st.startswith("disp_coil_"):
                continue
            # 2026-12-15: skip coils with untradeable levels (TWLO/NOW/RDDT/AI: targets < $0)
            from types import SimpleNamespace
            from lib.swing_setups import levels_sane
            if not levels_sane(SimpleNamespace(
                    direction=s.get("direction"), entry_zone_low=s.get("entry_low"),
                    entry_zone_high=s.get("entry_high"), target_1=s.get("target_1"),
                    target_2=s.get("target_2"), stop=s.get("stop"))):
                continue
            out.append({
                "ticker": cand.get("ticker"),
                "setup": st,
                "timeframe": "weekly" if st.endswith("_w") else "daily",
                "direction": s.get("direction"),
                "confidence": s.get("confidence"),
                "fvg_top": s.get("fvg_top"),
                "fvg_bottom": s.get("fvg_bottom"),
                "target_1": s.get("target_1"),
                "stop": s.get("stop"),
                "close": cand.get("close"),
                "rationale": s.get("rationale") or [],
            })
    out.sort(key=lambda x: -(x.get("confidence") or 0))
    return out


@app.route("/swing")
def swing_page():
    """Swing scanner dashboard — 1-4 week setups, after-hours scan."""
    from lib.swing_scanner import latest_swing_report
    from lib.swing_segments import segment_scan
    from lib.swing_outcomes import bucket_stats
    import lib.insightsentry as _is
    report = latest_swing_report()
    coiling = _coiling_at_displacement(report)
    sector_dist = _sector_distribution(report["picks"]) if report else {}
    sector_warning = None
    if sector_dist:
        top_sector, top_count = max(sector_dist.items(), key=lambda x: x[1])
        if top_count > 5:
            sector_warning = f"{top_count} of {sum(sector_dist.values())} picks in {top_sector}"

    # Tier 1 (2026-06-08): segment picks into NEW / STILL_ACTIVE / STALE + attach
    # per-bucket edge grade from swing_outcomes. The flat picks panel below
    # is now split into three sections so noise from "AAPL for the 11th day in
    # a row" doesn't drown out genuinely-new ideas.
    # Tier 2 (2026-06-08): enrich each pick with earnings risk + day-trade GEX
    # confluence so a single glance answers "is this safe (earnings) and is
    # the day-trade system agreeing with it?"
    from lib.swing_enrichment import enrich_segments, setup_diversity_stats
    segments = segment_scan(report) if report else None
    if segments:
        segments = enrich_segments(segments)
    outcomes_buckets = bucket_stats()
    diversity = setup_diversity_stats()

    # Tier 3 (2026-06-08): auto-paper any PROVEN-bucket picks not yet tracked,
    # then fetch live alerts (T1 / stop / entry / earnings) for all managed
    # swing trades. Both ops are best-effort — page renders fine even if the
    # underlying yfinance call hiccups.
    from lib.swing_trade_manager import (auto_paper_proven_picks,
                                          refresh_managed_trades,
                                          open_managed_trades)
    try:
        if segments:
            auto_paper_proven_picks(segments)
    except Exception as e:
        log.warning("swing auto-paper failed: %s", e)
    try:
        manager_stats = refresh_managed_trades()
        managed_alerts = manager_stats["alerts"]
    except Exception as e:
        log.warning("swing manager refresh failed: %s", e)
        managed_alerts = []
    managed_trades = open_managed_trades()

    # 2026-12-15: sector ETF rotation strip + each card's sector tide (display only).
    try:
        from lib.etf_rotation import latest_board, annotate
        rotation = latest_board()
        if segments:
            for k in ("new", "still_active", "stale"):
                annotate(segments.get(k) or [], rotation)
    except Exception as e:
        log.warning("etf rotation board failed: %s", e)
        rotation = {"date": None, "rows": []}

    # 2026-12-16 (PREREG_VEX_1215): VEX node board + per-card VEX pill. UNTESTED, display only.
    try:
        from lib import vex_scan as _vs
        vex_board = _vs.latest_board(25)
        if segments:
            for k in ("new", "still_active", "stale"):
                _vs.annotate_display(segments.get(k) or [], (report or {}).get("date_str"))
    except Exception as e:
        log.warning("vex board failed: %s", e)
        vex_board = {"date": None, "rows": [], "run": None}

    return render_template(
        "swing.html",
        rotation=rotation,
        vex_board=vex_board,
        scan=report,
        scan_state=dict(_SWING_SCAN_STATE),
        sector_dist=sector_dist,
        sector_warning=sector_warning,
        coiling=coiling,
        data_fallback=_is.USING_YF_FALLBACK,
        segments=segments,
        outcomes_buckets=outcomes_buckets,
        diversity=diversity,
        managed_alerts=managed_alerts,
        managed_trades=managed_trades,
    )


@app.route("/api/swing/scan-majors", methods=["POST"])
def api_swing_scan_majors_start():
    """Kick off the majors quick-scan (14 liquid names, 7-14 DTE, ~1-1.5 min)."""
    import threading
    with _SWING_SCAN_LOCK:
        if _SWING_SCAN_STATE["status"] == "running":
            return jsonify({"status": "already_running",
                            "started_at": _SWING_SCAN_STATE["started_at"]}), 409
    t = threading.Thread(target=_run_swing_scan_background, kwargs={"majors": True}, daemon=True)
    t.start()
    return jsonify({"status": "started"})


@app.route("/api/swing/scan", methods=["POST"])
def api_swing_scan_start():
    import threading
    with _SWING_SCAN_LOCK:
        if _SWING_SCAN_STATE["status"] == "running":
            return jsonify({"status": "already_running",
                            "started_at": _SWING_SCAN_STATE["started_at"]}), 409
    t = threading.Thread(target=_run_swing_scan_background, daemon=True)
    t.start()
    return jsonify({"status": "started"})


@app.route("/api/swing/status")
def api_swing_status():
    with _SWING_SCAN_LOCK:
        return jsonify(dict(_SWING_SCAN_STATE))


@app.route("/api/swing/latest")
def api_swing_latest():
    """Programmatic JSON of today's swing picks. Used by the ticker page card."""
    from lib.swing_scanner import latest_swing_report
    report = latest_swing_report()
    return jsonify(report or {})


# ============================================================================
# Swing trades watchlist — user-curated picks + lifecycle (watching/entered/closed)
# ============================================================================

def _trade_row_to_dict(row) -> dict:
    """Convert a swing_trades row to a JSON-safe dict."""
    import json as _json
    d = dict(row)
    if d.get("reasons_json"):
        try:
            d["reasons"] = _json.loads(d["reasons_json"])
        except Exception:
            d["reasons"] = []
    else:
        d["reasons"] = []
    d.pop("reasons_json", None)
    return d


@app.route("/api/swing/trades", methods=["GET"])
def api_swing_trades_list():
    """List all watched swing trades (most recent first)."""
    from lib.snapshots import connect
    status_filter = request.args.get("status")
    with connect() as c:
        if status_filter:
            rows = c.execute(
                "SELECT * FROM swing_trades WHERE status = ? ORDER BY added_at DESC",
                (status_filter,),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT * FROM swing_trades ORDER BY added_at DESC"
            ).fetchall()
    return jsonify({"trades": [_trade_row_to_dict(r) for r in rows]})


@app.route("/api/swing/trades/add", methods=["POST"])
def api_swing_trades_add():
    """Add a ticker from the latest swing scan to the trades watchlist.

    Body: {ticker: "NVDA"}. Auto-pulls the pick's setup/levels/trade from the
    most recent saved scan. If the ticker isn't in the scan, returns 404.
    Refuses to duplicate an existing 'watching'/'entered' row for the same ticker.
    """
    import json as _json
    from lib.swing_scanner import latest_swing_report
    from lib.snapshots import connect

    body = request.get_json(silent=True) or {}
    ticker = (body.get("ticker") or "").upper().strip()
    if not ticker:
        return jsonify({"error": "ticker required"}), 400

    sr = latest_swing_report()
    if not sr or not sr.get("picks"):
        return jsonify({"error": "no swing scan available — run one first"}), 404
    pick = None
    for p in sr["picks"]:
        if p.get("ticker") == ticker:
            pick = p
            break
    if not pick:
        return jsonify({"error": f"{ticker} not in latest swing scan"}), 404
    if not pick.get("setup"):
        return jsonify({"error": f"{ticker} has no actionable setup in latest scan"}), 400

    trade = pick.get("trade") or {}

    # Build the OCC option symbol from the suggested strike + DTE so we can
    # track the contract over time. Capture the current premium (best-effort).
    from lib.option_symbol import swing_occ_symbol, current_option_premium, next_friday_at_or_after
    from datetime import date as _date, timedelta as _td
    occ_sym = None
    expiration_date_str = None
    premium = None
    if trade.get("strike") and trade.get("action") and trade.get("dte"):
        try:
            occ_sym = swing_occ_symbol(
                ticker, float(trade["strike"]), trade["action"], int(trade["dte"])
            )
            exp = next_friday_at_or_after(_date.today() + _td(days=int(trade["dte"])))
            expiration_date_str = exp.strftime("%Y-%m-%d")
        except Exception:
            occ_sym = None
        if occ_sym:
            try:
                premium = current_option_premium(Bullflow(), occ_sym, prefer_rh=True)
                if premium is not None and premium <= 0:
                    premium = None
            except Exception:
                premium = None

    with connect() as c:
        # Refuse duplicates of currently-active rows
        existing = c.execute(
            "SELECT id FROM swing_trades WHERE ticker = ? AND status IN ('watching', 'entered')",
            (ticker,),
        ).fetchone()
        if existing:
            return jsonify({"error": "already in watchlist",
                             "trade_id": existing["id"]}), 409

        now = time.time()
        cur = c.execute(
            """INSERT INTO swing_trades
               (ticker, setup, direction, confidence, score, sector,
                entry_low, entry_high, target_1, target_2, stop, ideal_dte,
                trade_action, trade_strike, trade_dte, trade_moneyness,
                spot_at_add,
                option_symbol, expiration_date,
                premium_at_add, current_premium, premium_last_fetched,
                status, added_at, last_updated, reasons_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'watching',?,?,?)""",
            (ticker, pick["setup"], pick.get("direction"),
             pick.get("confidence"), pick.get("score"), pick.get("sector"),
             pick.get("entry_low"), pick.get("entry_high"),
             pick.get("target_1"), pick.get("target_2"), pick.get("stop"),
             pick.get("ideal_dte"),
             trade.get("action"), trade.get("strike"), trade.get("dte"),
             trade.get("moneyness"),
             pick.get("close"),
             occ_sym, expiration_date_str,
             premium, premium, (now if premium is not None else None),
             now, now,
             _json.dumps(pick.get("reasons") or [])),
        )
        trade_id = cur.lastrowid
        row = c.execute("SELECT * FROM swing_trades WHERE id = ?", (trade_id,)).fetchone()

    return jsonify({"status": "added", "trade": _trade_row_to_dict(row)})


@app.route("/api/swing/trades/<int:trade_id>/refresh-premium", methods=["POST"])
def api_swing_trades_refresh_premium(trade_id):
    """Refresh the current premium for an option contract via Bullflow peakReturn.

    Note: Bullflow's netgex is 1 req/5s but peakReturn is 60 req/min. Still,
    don't spam this — UI refreshes one row at a time on click.
    """
    from lib.snapshots import connect
    from lib.option_symbol import current_option_premium
    with connect() as c:
        row = c.execute("SELECT * FROM swing_trades WHERE id = ?",
                         (trade_id,)).fetchone()
        if not row:
            return jsonify({"error": "not found"}), 404
        if not row["option_symbol"]:
            return jsonify({"error": "no option symbol stored — re-add the trade"}), 400

        premium = current_option_premium(Bullflow(), row["option_symbol"], prefer_rh=True)
        if premium is None:
            return jsonify({"error": "could not fetch premium"}), 502

        now = time.time()
        c.execute(
            """UPDATE swing_trades
               SET current_premium = ?, premium_last_fetched = ?, last_updated = ?
               WHERE id = ?""",
            (premium, now, now, trade_id),
        )
        row = c.execute("SELECT * FROM swing_trades WHERE id = ?",
                         (trade_id,)).fetchone()
    return jsonify({"trade": _trade_row_to_dict(row)})


@app.route("/api/swing/trades/refresh-all", methods=["POST"])
def api_swing_trades_refresh_all():
    """Refresh premium for every watching/entered trade. Sequential
    (peakReturn is 60 req/min — safe but doesn't parallelize)."""
    from lib.snapshots import connect
    from lib.option_symbol import current_option_premium
    client = Bullflow()
    refreshed = 0
    failed = 0
    with connect() as c:
        rows = c.execute(
            "SELECT id, option_symbol FROM swing_trades WHERE status IN ('watching','entered') AND option_symbol IS NOT NULL"
        ).fetchall()
        for r in rows:
            p = current_option_premium(client, r["option_symbol"], prefer_rh=True)
            if p is None:
                failed += 1
                continue
            now = time.time()
            c.execute(
                """UPDATE swing_trades SET current_premium=?, premium_last_fetched=?, last_updated=? WHERE id=?""",
                (p, now, now, r["id"]),
            )
            refreshed += 1
    return jsonify({"refreshed": refreshed, "failed": failed, "total": len(rows)})


@app.route("/api/swing/trades/<int:trade_id>/update", methods=["POST"])
def api_swing_trades_update(trade_id):
    """Update lifecycle / notes. Body accepts: status, entered_price,
    entered_contracts, closed_price, notes."""
    from lib.snapshots import connect
    body = request.get_json(silent=True) or {}
    allowed = {"status", "entered_price", "entered_contracts",
                "closed_price", "notes"}
    updates = {k: v for k, v in body.items() if k in allowed}
    if not updates:
        return jsonify({"error": "no valid fields"}), 400

    with connect() as c:
        existing = c.execute("SELECT * FROM swing_trades WHERE id = ?",
                              (trade_id,)).fetchone()
        if not existing:
            return jsonify({"error": "not found"}), 404

        now = time.time()
        # Lifecycle-driven timestamps
        if updates.get("status") == "entered" and not existing["entered_at"]:
            updates["entered_at"] = now
        if updates.get("status") in ("closed", "dismissed") and not existing["closed_at"]:
            updates["closed_at"] = now
        # Realized P&L if we have both entry + close price
        prev_entered_price = existing["entered_price"]
        entry_price = updates.get("entered_price", prev_entered_price)
        close_price = updates.get("closed_price", existing["closed_price"])
        contracts = updates.get("entered_contracts", existing["entered_contracts"]) or 1
        if entry_price and close_price:
            # Per contract; multiplier 100 since options are per-share quoted
            sign = 1 if existing["direction"] == "bullish" else 1  # symmetric (long-only)
            updates["realized_pnl"] = (close_price - entry_price) * 100 * contracts * sign
        updates["last_updated"] = now

        fields = ", ".join(f"{k} = ?" for k in updates.keys())
        values = list(updates.values()) + [trade_id]
        c.execute(f"UPDATE swing_trades SET {fields} WHERE id = ?", values)
        row = c.execute("SELECT * FROM swing_trades WHERE id = ?",
                         (trade_id,)).fetchone()

    return jsonify({"trade": _trade_row_to_dict(row)})


@app.route("/api/swing/trades/<int:trade_id>/delete", methods=["POST"])
def api_swing_trades_delete(trade_id):
    """Hard-delete a trade row. (Use update with status='dismissed' to soft-archive.)"""
    from lib.snapshots import connect
    with connect() as c:
        c.execute("DELETE FROM swing_trades WHERE id = ?", (trade_id,))
    return jsonify({"status": "deleted", "id": trade_id})


@app.route("/api/swing/trades/count")
def api_swing_trades_count():
    """Lightweight count endpoint for the topnav badge."""
    from lib.snapshots import connect
    with connect() as c:
        watching = c.execute(
            "SELECT COUNT(*) AS n FROM swing_trades WHERE status = 'watching'"
        ).fetchone()["n"]
        entered = c.execute(
            "SELECT COUNT(*) AS n FROM swing_trades WHERE status = 'entered'"
        ).fetchone()["n"]
    return jsonify({"watching": watching, "entered": entered, "active": watching + entered})


@app.route("/trades")
def trades_page():
    """User-curated swing trades watchlist with lifecycle controls."""
    from lib.snapshots import connect
    with connect() as c:
        rows = c.execute(
            "SELECT * FROM swing_trades ORDER BY added_at DESC"
        ).fetchall()
    trades = [_trade_row_to_dict(r) for r in rows]
    grouped = {"watching": [], "entered": [], "closed": [], "dismissed": []}
    for t in trades:
        grouped.setdefault(t["status"], []).append(t)
    return render_template("trades.html", grouped=grouped, total=len(trades))


@app.route("/api/swing/chart/<ticker>")
def api_swing_chart(ticker):
    """1H bars + overlay levels for a swing pick's mini chart.

    Returns ~45 days of 1H candles plus the entry/T1/T2/stop levels and a
    21EMA for the green-line support visual. Used by lightweight-charts on
    the /swing page.
    """
    from lib.insightsentry import InsightSentryClient
    from lib.config import is_symbol
    from lib.swing_scanner import latest_swing_report
    ticker = ticker.upper()

    # Lookup setup levels from today's swing scan
    levels = {}
    sr = latest_swing_report()
    if sr and sr.get("picks"):
        for p in sr["picks"]:
            if p.get("ticker") == ticker:
                levels = {
                    "direction": p.get("direction"),
                    "entry_low": p.get("entry_low"),
                    "entry_high": p.get("entry_high"),
                    "target_1": p.get("target_1"),
                    "target_2": p.get("target_2"),
                    "stop": p.get("stop"),
                    "setup": p.get("setup"),
                    "confidence": p.get("confidence"),
                    "fvg_top": p.get("fvg_top"),
                    "fvg_bottom": p.get("fvg_bottom"),
                }
                break

    # Fetch 1H bars from InsightSentry (~45 days = ~315 hourly bars)
    try:
        client = InsightSentryClient()
        bars = client.series(is_symbol(ticker), bar_type="hour", bar_interval=1)
        bars = bars[-315:]
    except Exception as e:
        return jsonify({"error": str(e), "ticker": ticker}), 502

    # Format for lightweight-charts: {time: unix_seconds, open/high/low/close}
    candles = [
        {"time": int(b.t.timestamp()), "open": b.o, "high": b.h, "low": b.l, "close": b.c}
        for b in bars
    ]

    # 21EMA (the green support-line aesthetic)
    ema_line = []
    if bars:
        closes = [b.c for b in bars]
        k = 2 / (21 + 1)
        ema = closes[0]
        for i, b in enumerate(bars):
            ema = closes[i] * k + ema * (1 - k)
            if i >= 20:  # only emit after warm-up
                ema_line.append({"time": int(b.t.timestamp()), "value": ema})

    # Confluence overlay (daily-bar derived): the pullback trendline segment,
    # anchored VWAPs, and the EMA cloud band — projected onto the chart's time
    # axis so the /swing card can visualize WHY a confl_break/confl_coil fired.
    confluence_overlay = None
    try:
        from lib.daily_chart import DailyChartCache
        from lib.confluence import (
            detect_pullback_trendline, pick_anchor_swing_low,
            pick_anchor_swing_high, anchored_vwap, ema_cloud, confluence_at,
        )
        dcc = DailyChartCache()
        dc = dcc.get_chart(ticker)
        if dc and dc.bars and not dc.error:
            dbars = dc.bars
            direction = (levels.get("direction")
                         or ("bullish" if (dc.ma_stack != "bearish") else "bearish"))
            ov: dict = {"direction": direction}
            fit = detect_pullback_trendline(dbars, direction, lookback=22)
            if fit is not None:
                # Two endpoints of the fitted line across the recent window.
                i0 = max(0, len(dbars) - 22)
                i1 = len(dbars) - 1
                p0 = fit.slope * i0 + (fit.current_value - fit.slope * i1)
                ov["trendline"] = {
                    "broke": fit.broke, "slope": fit.slope,
                    "p0": {"time": int(dbars[i0].t.timestamp()), "value": round(p0, 2)},
                    "p1": {"time": int(dbars[i1].t.timestamp()), "value": round(fit.current_value, 2)},
                }
            a_lo = pick_anchor_swing_low(dbars)
            if a_lo is not None:
                ov["avwap_swing_low"] = round(anchored_vwap(dbars, a_lo) or 0, 2) or None
            a_hi = pick_anchor_swing_high(dbars)
            if a_hi is not None:
                ov["avwap_swing_high"] = round(anchored_vwap(dbars, a_hi) or 0, 2) or None
            cl = ema_cloud([b.c for b in dbars], 8, 21)
            if cl:
                ov["ema_cloud"] = {"top": round(cl.top, 2), "bottom": round(cl.bottom, 2),
                                   "bullish": cl.bullish}
            # Support stack at the base (deepest recent pullback close).
            recent = dbars[-12:]
            ref = (min(b.c for b in recent) if direction == "bullish"
                   else max(b.c for b in recent))
            cr = confluence_at(dc, ref, direction)
            ov["support_count"] = cr.count
            ov["supports"] = [{"name": n, "level": round(l, 2)} for n, l, _ in cr.factors]
            confluence_overlay = ov
    except Exception:
        confluence_overlay = None

    # 2026-12-15: NaN is not valid JSON; one NaN (e.g. an empty anchored VWAP) broke
    # every card's chart ("Unexpected token 'N'"). NaN/inf -> null, drop bad bars.
    candles = [c for c in candles
               if all(isinstance(c[k], (int, float)) and math.isfinite(c[k])
                      for k in ("open", "high", "low", "close"))]
    ema_line = [p for p in ema_line if math.isfinite(p["value"])]
    return jsonify(_finite_json({
        "ticker": ticker,
        "candles": candles,
        "ema21": ema_line,
        "levels": levels,
        "confluence": confluence_overlay,
    }))


def _finite_json(o):
    """Copy of o with every NaN/inf float replaced by None (JSON-safe)."""
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {k: _finite_json(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_finite_json(v) for v in o]
    return o


@app.route("/api/swing/ticker/<ticker>")
def api_swing_ticker(ticker):
    """On-demand single-ticker swing scan (any ticker, incl. NYSE names not in
    the universe). Runs daily TA + GEX + every swing detector and returns the
    full pick payload. Exchange is auto-resolved + cached."""
    from lib.swing_scanner import scan_single_swing
    t = ticker.upper()
    try:
        res = scan_single_swing(t)
    except Exception as e:
        return jsonify({"ticker": t, "error": str(e)}), 502
    code = 200 if not res.get("error") else 404
    return jsonify(res), code


@app.route("/paper")
def paper_page():
    """Paper trading dashboard — Mimir's bankroll auto-trading the system's signals.
    Starting balance reads from STARTING_BALANCE in lib/paper_trader.py (currently $1000)."""
    from lib.paper_trader import _account_snapshot, get_or_init_account
    from lib.snapshots import connect
    acct = _account_snapshot()
    with connect() as c:
        # is_shadow=0 everywhere: shadow positions are the measurement track
        # and report separately via shadow_summary below.
        open_pos = [dict(r) for r in c.execute(
            """SELECT * FROM paper_positions WHERE status IN ('open','partial_t1')
               AND COALESCE(is_shadow,0)=0 ORDER BY opened_at DESC"""
        ).fetchall()]
        closed_pos = [dict(r) for r in c.execute(
            """SELECT * FROM paper_positions WHERE status NOT IN ('open','partial_t1')
               AND COALESCE(is_shadow,0)=0 ORDER BY closed_at DESC LIMIT 50"""
        ).fetchall()]
        # Per-trigger-source stats
        trigger_stats = [dict(r) for r in c.execute(
            """SELECT trigger_source, COUNT(*) AS n,
                      SUM(CASE WHEN realized_pnl > 0 THEN 1 ELSE 0 END) AS wins,
                      SUM(CASE WHEN realized_pnl <= 0 THEN 1 ELSE 0 END) AS losses,
                      SUM(realized_pnl) AS total_pnl,
                      AVG(realized_pnl) AS avg_pnl
               FROM paper_positions
               WHERE status NOT IN ('open','partial_t1')
               AND COALESCE(is_shadow,0)=0
               GROUP BY trigger_source"""
        ).fetchall()]
    # Compute win rate
    win_rate = (acct["wins"] / (acct["wins"] + acct["losses"])
                if (acct["wins"] + acct["losses"]) > 0 else 0)

    # Split positions by track: the "Mimir Auto-Track" (every conf>=90 alert at
    # 1 con) vs flow-driven trades. Both surface separately on the paper page
    # so the user can grade them independently.
    auto_open = [p for p in open_pos if p.get("trigger_source") == "setup_high_conf"]
    flow_open = [p for p in open_pos if p.get("trigger_source") != "setup_high_conf"]
    auto_closed = [p for p in closed_pos if p.get("trigger_source") == "setup_high_conf"]

    auto_summary = None
    if auto_open or auto_closed:
        auto_total_cost = sum(p.get("cost_basis") or 0 for p in auto_open)
        auto_unrl = sum(p.get("unrealized_pnl") or 0 for p in auto_open)
        auto_realized = sum(p.get("realized_pnl") or 0 for p in auto_closed)
        auto_wins = sum(1 for p in auto_closed if (p.get("realized_pnl") or 0) > 0)
        auto_losses = sum(1 for p in auto_closed if (p.get("realized_pnl") or 0) <= 0)
        n_resolved = auto_wins + auto_losses
        auto_summary = {
            "n_open": len(auto_open),
            "n_closed": len(auto_closed),
            "wins": auto_wins, "losses": auto_losses,
            "win_rate": (auto_wins / n_resolved) if n_resolved else 0,
            "total_cost_open": auto_total_cost,
            "unrealized_pnl": auto_unrl,
            "realized_pnl": auto_realized,
            "total_pnl": auto_unrl + auto_realized,
        }

    # Decisions visibility — every paper-trade evaluation today (take + skip).
    # This is the user's "where is paper firing, and where is it choosing not
    # to fire" view. Without it the engine looks like it isn't working when
    # really it's just being disciplined.
    import time as _t
    midnight_et = _today_et_midnight_unix()
    with connect() as c:
        decisions_today = [dict(r) for r in c.execute(
            """SELECT * FROM paper_decisions
                WHERE decided_at >= ? ORDER BY decided_at DESC LIMIT 200""",
            (midnight_et,),
        ).fetchall()]
        # Group skip reasons so user sees the dominant gate at a glance.
        skip_buckets = c.execute(
            """SELECT reason, COUNT(*) n FROM paper_decisions
                WHERE decided_at >= ? AND taken = 0
                GROUP BY reason ORDER BY n DESC LIMIT 10""",
            (midnight_et,),
        ).fetchall()
    n_taken = sum(1 for d in decisions_today if d["taken"])
    n_skipped = sum(1 for d in decisions_today if not d["taken"])
    decision_summary = {
        "n_considered": len(decisions_today),
        "n_taken": n_taken,
        "n_skipped": n_skipped,
        "skip_buckets": [dict(r) for r in skip_buckets],
    }

    # Shadow-mode counterfactual report — per-gate P&L of trades the gates
    # blocked. This is how the gates earn (or lose) their place.
    from lib.paper_trader import shadow_summary
    try:
        shadow = shadow_summary()
    except Exception as e:
        app.logger.warning("shadow summary failed: %s", e)
        shadow = None

    return render_template(
        "paper.html",
        account=acct,
        open_positions=open_pos,
        auto_open_positions=auto_open,
        flow_open_positions=flow_open,
        auto_summary=auto_summary,
        closed_positions=closed_pos,
        trigger_stats=trigger_stats,
        win_rate=win_rate,
        decisions_today=decisions_today,
        decision_summary=decision_summary,
        shadow=shadow,
    )


def _today_et_midnight_unix() -> float:
    """Midnight US/Eastern of the current calendar day, as a unix timestamp."""
    from datetime import datetime, timezone, timedelta
    et = timezone(timedelta(hours=-4))
    now = datetime.now(et)
    return datetime(now.year, now.month, now.day, tzinfo=et).timestamp()


@app.route("/api/paper/reset", methods=["POST"])
def api_paper_reset():
    """Reset paper account + delete all positions. Requires confirmation in body."""
    from lib.paper_trader import reset_account, STARTING_BALANCE
    if (request.json or {}).get("confirm") != "RESET":
        return jsonify({"error": "send {\"confirm\":\"RESET\"} to reset"}), 400
    reset_account(STARTING_BALANCE)
    return jsonify({"reset": True, "balance": STARTING_BALANCE})


@app.route("/journal")
def journal_page():
    """Live alert journal — forward outcomes for every MEGA/grenade alert.

    Query params:
      ?tier=mega|grenade
      ?ticker=NVDA
      ?status=pending|finalized
    """
    from lib.journal import (
        fetch_journal, journal_stats, journal_per_ticker_stats,
        journal_gex_agreement_stats, journal_hour_of_day_stats,
    )
    tier = request.args.get("tier") or None
    ticker = request.args.get("ticker") or None
    status = request.args.get("status") or None
    direction = request.args.get("direction") or None
    entries = fetch_journal(tier=tier, underlying=ticker, status=status, limit=200)
    if direction:
        entries = [e for e in entries if e.get("direction") == direction]
    stats = journal_stats()
    ticker_stats = journal_per_ticker_stats()
    gex_stats = journal_gex_agreement_stats()
    hour_stats = journal_hour_of_day_stats()

    # Recalibrated hit rates (T1=+25%, T2=+50%) computed on the fly so old
    # journal entries can be re-scored against the new realistic targets
    # without rewriting them.
    finalized_all = [e for e in entries if e["status"] == "finalized"]
    recalibrated = {"n": 0, "t1": 0, "t2": 0, "avg_peak": 0, "best_peak": None}
    if finalized_all:
        peaks = []
        for e in finalized_all:
            entry_p = e.get("entry_premium") or 0
            peak_p = e.get("peak_premium") or 0
            if entry_p <= 0 or peak_p <= 0:
                continue
            new_t1 = entry_p * 1.25
            new_t2 = entry_p * 1.50
            if peak_p >= new_t1:
                recalibrated["t1"] += 1
            if peak_p >= new_t2:
                recalibrated["t2"] += 1
            peaks.append(e.get("peak_return_pct") or 0)
            recalibrated["n"] += 1
        if peaks:
            recalibrated["avg_peak"] = sum(peaks) / len(peaks)
            recalibrated["best_peak"] = max(peaks)
            recalibrated["t1_rate"] = recalibrated["t1"] / recalibrated["n"]
            recalibrated["t2_rate"] = recalibrated["t2"] / recalibrated["n"]

    pending = [e for e in entries if e["status"] == "pending"]
    finalized = finalized_all
    return render_template(
        "journal.html",
        pending=pending,
        finalized=finalized,
        stats=stats,
        ticker_stats=ticker_stats,
        gex_stats=gex_stats,
        hour_stats=hour_stats,
        recalibrated=recalibrated,
        filters={"tier": tier, "ticker": ticker, "status": status, "direction": direction},
    )


@app.route("/edge")
def edge_page():
    """Signal Edge — unified forward-outcome scoreboard across all signal types.

    Answers the question the whole tool exists to answer: which of our signals
    actually has edge, and how confident can we be given sample size?
    """
    from lib.edge_report import build_edge_report
    # Opportunistic update of tracked signals on page load (rate-limited inside).
    try:
        from lib.signal_tracker import update_tracking
        update_tracking(max_rows=40)
    except Exception:
        pass
    report = build_edge_report()
    # Two scorecards (2026-06-23): signal quality (was the call good) +
    # management quality (did Mimir handle it well) — see edge_report docstrings.
    try:
        from lib.edge_report import signal_quality_report, management_quality_report
        signal_quality = signal_quality_report()
        management_quality = management_quality_report()
    except Exception as e:
        app.logger.warning("scorecards failed to build: %s", e)
        signal_quality = management_quality = None
    return render_template("edge.html", report=report,
                           signal_quality=signal_quality,
                           management_quality=management_quality)


@app.route("/api/signal-quality")
def api_signal_quality():
    """Signal-quality scorecard: playable >=20% base-hit rate per signal.
    'ungraded' = no trusted option premium to grade against (never a loss)."""
    from lib.edge_report import signal_quality_report
    try:
        return jsonify(signal_quality_report())
    except Exception as e:
        app.logger.warning("signal-quality api failed: %s", e)
        return jsonify({"error": str(e)}), 500


@app.route("/api/management-quality")
def api_management_quality():
    """Management-quality scorecard: capture ratio of the ideal base-hit+runner
    on the trades Mimir actually took (real, closed, non-shadow)."""
    from lib.edge_report import management_quality_report
    try:
        return jsonify(management_quality_report())
    except Exception as e:
        app.logger.warning("management-quality api failed: %s", e)
        return jsonify({"error": str(e)}), 500


# ============================================================================
# AI synthesis layer (Claude) — morning brief / EOD review / explain-this.
# Synthesis only: explains + summarizes, never an unmeasured trade signal.
# ============================================================================

def _gather_morning_context() -> dict:
    """Assemble the morning landscape: index regimes, watchlist GEX, premarket
    hot-adds, overnight flow, proven-edge setups firing now."""
    from lib.config import current_watchlist
    from lib.premarket_scanner import latest_scan_report
    from lib.edge_gate import grade as edge_grade
    import datetime as _dt, zoneinfo as _zi
    _et = _zi.ZoneInfo("America/New_York")
    ctx = {"date": _dt.datetime.now(_et).strftime("%Y-%m-%d")}

    # Index posture
    indices = {}
    for t in ("SPY", "QQQ", "IWM"):
        s = _analysis_summary(t)
        if s:
            indices[t] = {"regime": s["regime"], "strength": s["regime_strength"],
                          "spot": s["spot"], "flip": s.get("gamma_flip")}
    ctx["indices"] = indices

    # Premarket hot-adds (if a scan ran)
    scan = latest_scan_report()
    if scan:
        ctx["premarket_hot_adds"] = scan.get("hot_adds", [])
        ctx["premarket_date"] = scan.get("date_str")

    # Per-ticker GEX snapshot for the watchlist + any firing PROVEN setups
    watch = current_watchlist()
    tickers_ctx = []
    proven_firing = []
    for t in watch[:14]:
        s = _analysis_summary(t)
        if not s:
            continue
        entry = {
            "ticker": t, "regime": s["regime"], "strength": s["regime_strength"],
            "spot": s["spot"], "flip": s.get("gamma_flip"),
            "nearest_wall": s.get("nearest_wall"), "max_pos_wall": s.get("max_pos_wall"),
            "max_neg_wall": s.get("max_neg_wall"),
        }
        top = s.get("top_setup")
        if top:
            g = edge_grade(top["setup_type"], top.get("direction"))
            entry["top_setup"] = {"type": top["setup_type"], "dir": top.get("direction"),
                                   "conf": top.get("confidence"), "edge": g.grade}
            if g.grade == "PROVEN":
                proven_firing.append(entry["ticker"] + " " + top["setup_type"])
        tickers_ctx.append(entry)
    ctx["watchlist_gex"] = tickers_ctx
    ctx["proven_edge_firing"] = proven_firing

    # Overnight flow
    from lib.snapshots import connect as _c
    with _c() as c:
        rows = c.execute(
            """SELECT underlying, alert_name, is_call, alert_premium
               FROM flow_alerts WHERE captured_at >= ?
               ORDER BY alert_premium DESC LIMIT 15""",
            (time.time() - 16 * 3600,),
        ).fetchall()
    ctx["overnight_flow"] = [
        {"ticker": r["underlying"], "name": r["alert_name"],
         "dir": "call" if r["is_call"] else "put",
         "premium": r["alert_premium"]} for r in rows
    ]
    return ctx


def _gather_eod_context() -> dict:
    """Assemble today's session: what fired, journal outcomes, edge snapshot."""
    from lib.edge_report import build_edge_report
    from lib.snapshots import connect as _c
    import datetime, zoneinfo
    et = zoneinfo.ZoneInfo("America/New_York")
    start = datetime.datetime.now(et).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()

    ctx = {}
    with _c() as c:
        fired = c.execute(
            """SELECT setup_type, direction, COUNT(*) n
               FROM alerts_log WHERE fired_at >= ? GROUP BY setup_type, direction""",
            (start,),
        ).fetchall()
        ctx["fired_today"] = [dict(r) for r in fired]
        flow = c.execute(
            "SELECT COUNT(*) n FROM flow_alerts WHERE captured_at >= ?", (start,)
        ).fetchone()
        ctx["flow_alerts_today"] = flow["n"] if flow else 0

    report = build_edge_report()
    # Trim to the essentials for the model
    ctx["edge_daytrade"] = [
        {"setup": r["subtype"], "dir": r["direction"], "n": r["n"],
         "win": round(r["win_rate"], 2), "mfe_mae": r.get("mfe_mae_ratio"),
         "conf": r["confidence"]}
        for r in report["daytrade_setups"]
    ]
    ctx["best_edge"] = (report["best"]["subtype"] + " " + str(report["best"]["direction"])) if report.get("best") else None
    return ctx


def _gather_full_review_context() -> dict:
    """Compact digest of ALL extracted intelligence for a comprehensive review.
    Aggregated (not raw rows) to keep token cost ~$0.03-0.05."""
    ctx = _gather_morning_context()   # indices, watchlist_gex, premarket, flow, proven_firing

    # Edge report — the measured truth (the centerpiece of the review)
    try:
        from lib.edge_report import build_edge_report
        er = build_edge_report()
        ctx["edge"] = {
            "daytrade_setups": [
                {"setup": r["subtype"], "dir": r["direction"], "n": r["n"],
                 "win": round(r["win_rate"], 2), "win_lb": round(r["win_rate_lb"], 2),
                 "mfe_mae": r.get("mfe_mae_ratio"), "conf": r["confidence"]}
                for r in er["daytrade_setups"]
            ],
            "flow_alerts": [
                {"tier": r["subtype"], "n": r["n"], "win_t1": round(r["win_rate"], 2),
                 "avg_peak": round(r["avg_mfe"] or 0, 1),
                 "lab_expected": r.get("lab_expected"), "divergence": r.get("divergence")}
                for r in er["flow_alerts"]
            ],
            "best": (er["best"]["subtype"] + " " + str(er["best"]["direction"])) if er.get("best") else None,
            "worst": (er["worst"]["subtype"] + " " + str(er["worst"]["direction"])) if er.get("worst") else None,
            "vanna_confluence": er.get("vanna_confluence", []),
        }
    except Exception as e:
        ctx["edge"] = {"error": str(e)}

    # Swing picks (1-4 week)
    try:
        from lib.swing_scanner import latest_swing_report
        sr = latest_swing_report()
        if sr:
            ctx["swing_picks"] = [
                {"ticker": p["ticker"], "setup": p.get("setup"), "dir": p.get("direction"),
                 "conf": p.get("confidence"), "score": p.get("score")}
                for p in sr.get("picks", [])[:10] if p.get("setup")
            ]
            ctx["swing_scan_method"] = sr.get("method")
    except Exception:
        pass

    # Journal tier hit-rates (forward option-premium outcomes)
    try:
        from lib.journal import journal_stats
        ctx["journal_tier_stats"] = journal_stats()
    except Exception:
        pass

    return ctx


@app.route("/api/ai/status")
def api_ai_status():
    from lib.ai_synth import ai_available
    return jsonify({"available": ai_available()})


@app.route("/api/ai/usage")
def api_ai_usage():
    from lib.ai_synth import budget_status
    return jsonify(budget_status())


@app.route("/api/ai/full-review", methods=["POST"])
def api_ai_full_review():
    from lib.ai_synth import generate_full_review, ai_available
    if not ai_available():
        return jsonify({"error": "ANTHROPIC_API_KEY not set"}), 503
    ctx = _gather_full_review_context()
    result = generate_full_review(ctx)
    if result is None:
        return jsonify({"error": "synthesis failed"}), 502
    return jsonify(result)


@app.route("/api/ai/morning-brief", methods=["POST"])
def api_ai_morning_brief():
    from lib.ai_synth import generate_morning_brief, ai_available
    if not ai_available():
        return jsonify({"error": "ANTHROPIC_API_KEY not set"}), 503
    ctx = _gather_morning_context()
    result = generate_morning_brief(ctx)
    if result is None:
        return jsonify({"error": "synthesis failed — check logs/API key"}), 502
    return jsonify(result)


@app.route("/api/ai/eod-review", methods=["POST"])
def api_ai_eod_review():
    from lib.ai_synth import generate_eod_review, ai_available
    if not ai_available():
        return jsonify({"error": "ANTHROPIC_API_KEY not set"}), 503
    ctx = _gather_eod_context()
    result = generate_eod_review(ctx)
    if result is None:
        return jsonify({"error": "synthesis failed"}), 502
    return jsonify(result)


@app.route("/api/ai/explain/<ticker>", methods=["POST"])
def api_ai_explain(ticker):
    from lib.ai_synth import explain_ticker, ai_available
    from lib.edge_gate import grade as edge_grade
    if not ai_available():
        return jsonify({"error": "ANTHROPIC_API_KEY not set"}), 503
    ticker = ticker.upper()
    s = _analysis_summary(ticker)
    if not s:
        return jsonify({"error": f"no GEX data for {ticker}"}), 404
    # Build per-ticker context including edge grade on the top setup
    ctx = {
        "ticker": ticker, "spot": s["spot"], "regime": s["regime"],
        "regime_strength": s["regime_strength"], "dealer_bias": s.get("dealer_bias"),
        "gamma_flip": s.get("gamma_flip"), "flip_distance_pct": s.get("flip_distance_pct"),
        "nearest_wall": s.get("nearest_wall"), "nearest_wall_dist_pct": s.get("nearest_wall_dist_pct"),
        "max_pos_wall": s.get("max_pos_wall"), "max_neg_wall": s.get("max_neg_wall"),
        "setups": [], "conflicted": s.get("conflict", {}).get("conflicted"),
    }
    for setup in s.get("setups", [])[:3]:
        g = edge_grade(setup["setup_type"], setup.get("direction"))
        ctx["setups"].append({
            "type": setup["setup_type"], "dir": setup.get("direction"),
            "conf": setup.get("confidence"), "thesis": setup.get("thesis"),
            "edge_grade": g.grade, "edge_reason": g.reason,
        })
    result = explain_ticker(ticker, ctx)
    if result is None:
        return jsonify({"error": "synthesis failed"}), 502
    return jsonify(result)


@app.route("/api/ai/rest-of-day/<ticker>", methods=["POST"])
def api_ai_rest_of_day(ticker):
    """On-demand mid-session "Ask Mimir" analysis — the screenshot-style brief.
    Bound to a button on /ticker/<T>. Cached briefly: if a fresh-enough note
    exists, return it without re-spending API credits.
    """
    from lib.ai_synth import rest_of_day_analysis, ai_available, latest_note
    from lib.edge_gate import grade as edge_grade
    if not ai_available():
        return jsonify({"error": "ANTHROPIC_API_KEY not set"}), 503
    ticker = ticker.upper()

    # Soft cache: serve a note <15 min old on this ticker rather than re-asking.
    cached = latest_note("rest_of_day", ticker=ticker)
    if cached and time.time() - cached["created_at"] < 15 * 60:
        return jsonify({**cached, "cached": True})

    s = _analysis_summary(ticker)
    if not s:
        return jsonify({"error": f"no GEX data for {ticker}"}), 404

    # Pull today's HOD/LOD + prev close from yfinance for the road-map
    hod = lod = prev_close = gap_pct = None
    try:
        import yfinance as yf
        h = yf.Ticker(ticker).history(period="2d", interval="1m", prepost=True)
        if h is not None and not h.empty:
            from datetime import datetime as _dt
            today = sorted({d.date() for d in h.index})[-1]
            today_bars = h[h.index.date == today]
            if not today_bars.empty:
                hod = float(today_bars["High"].max())
                lod = float(today_bars["Low"].min())
            prior_dates = sorted({d.date() for d in h.index})[:-1]
            if prior_dates:
                prev_session = h[h.index.date == prior_dates[-1]]
                if not prev_session.empty:
                    prev_close = float(prev_session["Close"].iloc[-1])
                    if hod and prev_close:
                        spot = float(today_bars["Close"].iloc[-1])
                        gap_pct = (spot - prev_close) / prev_close * 100
    except Exception:
        pass

    ctx = {
        "ticker": ticker, "as_of": time.strftime("%Y-%m-%d %H:%M ET"),
        "spot": s["spot"], "hod": hod, "lod": lod,
        "prev_close": prev_close, "gap_pct": gap_pct,
        "regime": s["regime"], "regime_strength": s["regime_strength"],
        "dealer_bias": s.get("dealer_bias"),
        "gamma_flip": s.get("gamma_flip"),
        "flip_distance_pct": s.get("flip_distance_pct"),
        "nearest_wall": s.get("nearest_wall"),
        "nearest_wall_dist_pct": s.get("nearest_wall_dist_pct"),
        "max_pos_wall": s.get("max_pos_wall"),
        "max_neg_wall": s.get("max_neg_wall"),
        "setups": [],
    }
    for setup in s.get("setups", [])[:3]:
        g = edge_grade(setup["setup_type"], setup.get("direction"))
        ctx["setups"].append({
            "type": setup["setup_type"], "dir": setup.get("direction"),
            "conf": setup.get("confidence"),
            "edge_grade": g.grade,
        })

    result = rest_of_day_analysis(ticker, ctx)
    if result is None:
        return jsonify({"error": "synthesis failed"}), 502
    return jsonify(result)


@app.route("/api/ai/latest/<kind>")
def api_ai_latest(kind):
    from lib.ai_synth import latest_note
    ticker = request.args.get("ticker")
    note = latest_note(kind, ticker=ticker)
    return jsonify(note or {})


@app.route("/backtests")
def backtests_index():
    """List saved backtest result files."""
    bt_dir = ROOT / "data"
    files = sorted(bt_dir.glob("backtest_*.json"), reverse=True)
    items = []
    for f in files:
        try:
            with f.open() as fh:
                d = json.load(fh)
            outcomes = d.get("outcomes") or []
            scored = [o for o in outcomes if o.get("peak_return_pct") is not None]
            wins = [o for o in scored if (o.get("peak_return_pct") or 0) > 0]
            avg = sum(o["peak_return_pct"] for o in scored) / len(scored) if scored else 0
            items.append({
                "file": f.name,
                "date": d.get("date"),
                "tickers": d.get("tickers", []),
                "total": len(outcomes),
                "scored": len(scored),
                "wins": len(wins),
                "win_rate": (len(wins) / len(scored) * 100) if scored else 0,
                "avg_return": avg,
            })
        except Exception:
            continue
    return render_template("backtests.html", items=items)


@app.route("/backtests/<filename>")
def backtest_detail(filename):
    bt_path = ROOT / "data" / filename
    if not bt_path.exists() or not filename.startswith("backtest_"):
        return render_template("not_found.html", ticker=filename), 404
    with bt_path.open() as f:
        data = json.load(f)
    return render_template("backtest_detail.html", data=data, filename=filename)


@app.route("/api/candidates")
def api_candidates():
    """The 'Mimir is observing' feed.

    Returns:
      watching: setups currently above the watch threshold (60) but not yet fired.
                These are the near-misses + climbing candidates.
      fired:    setups that crossed the fire threshold in the recent window,
                with the candidate-side context (watch duration, max_conf, etc).

    Each candidate carries enough to render the trajectory chip:
      first_seen, last_seen, current_conf, max_conf_seen, cycles_seen,
      and the conf_history sample list.
    """
    from lib.snapshots import fetch_candidates, fetch_recent_fired_candidates
    import json as _json
    def _shape(rows):
        out = []
        for r in rows:
            try:
                hist = _json.loads(r.get("conf_history_json") or "[]")
            except Exception:
                hist = []
            out.append({
                "id": r["id"],
                "ticker": r["ticker"],
                "setup_type": r["setup_type"],
                "direction": r["direction"],
                "target_strike": r["target_strike"],
                "horizon": r["horizon"],
                "first_seen": r["first_seen"],
                "last_seen": r["last_seen"],
                "cycles_seen": r["cycles_seen"],
                "current_conf": r["current_conf"],
                "max_conf_seen": r["max_conf_seen"],
                "raw_conf": r["raw_conf"],
                "calibration_note": r["calibration_note"],
                "vanna_agreement": r["vanna_agreement"],
                "entry_spot_at_first_seen": r["entry_spot_at_first_seen"],
                "current_spot": r["current_spot"],
                "status": r["status"],
                "fired_at": r["fired_at"],
                "fired_alert_id": r["fired_alert_id"],
                "conf_history": hist,
                "watch_seconds": int((r["fired_at"] or r["last_seen"]) - r["first_seen"]),
                # Pre-trade confirmation gate state (added 2026-05-29):
                # 'pending'   = at/above fire conf but price hasn't confirmed yet (held)
                # 'confirmed' = moved favorably before adverse -> cleared to fire
                # 'rejected'  = hit the adverse stop first -> will never fire
                # 'na'        = no directional thesis -> gate bypassed
                "confirm_state": r.get("confirm_state"),
                "confirm_fav_pct": r.get("confirm_fav_pct"),
                "confirm_adv_pct": r.get("confirm_adv_pct"),
                "confirm_first_touch": r.get("confirm_first_touch"),
            })
        return out
    return jsonify({
        "watching": _shape(fetch_candidates("watching", limit=80)),
        "fired": _shape(fetch_recent_fired_candidates(hours=6.0, limit=40)),
    })


def _sidebar_lifecycle_for(ticker: str, setup_type: str, direction: str):
    """Derive a human-readable lifecycle pill for a sidebar setup card.

    Priority of sources:
      1. Most recent matching alerts_log entry (last 4h) → use system_state + user_state
      2. Most recent matching setup_candidate (last 4h) → use confirm_state
      3. Fallback → 'watching' (we're aware of the setup but it hasn't fired/confirmed yet)

    Returns a dict {state, label, icon, color, alert_id, user_state} that the
    sidebar JS renders as a colored pill under the trade-idea line.
    """
    from lib.snapshots import connect as _connect
    from lib.alert_lifecycle import (
        LOOKING_TO_ENTER, ACTIVE, APPROACHING_TARGET, HIT_TARGET,
        INVALIDATED, STOPPED_OUT, EXPIRED,
        ENTERED, PARTIAL, CLOSED, WATCHING,
    )
    cutoff = time.time() - 4 * 3600
    with _connect() as c:
        # Most recent alert for (ticker, setup_type, direction). status='pending'
        # OR a recent terminal one — terminal status overrides candidate-only state.
        alert = c.execute(
            """SELECT id, system_state, user_state, status, fired_at, target_strike,
                      entry_spot, current_spot, max_favorable_spot, max_adverse_spot
               FROM alerts_log
               WHERE ticker = ? AND setup_type = ? AND direction = ? AND fired_at >= ?
               ORDER BY fired_at DESC LIMIT 1""",
            (ticker.upper(), setup_type, direction, cutoff),
        ).fetchone()
        candidate = None
        if alert is None:
            candidate = c.execute(
                """SELECT id, confirm_state, cycles_seen, current_conf, last_seen, status
                   FROM setup_candidates
                   WHERE ticker = ? AND setup_type = ? AND direction = ? AND last_seen >= ?
                   ORDER BY last_seen DESC LIMIT 1""",
                (ticker.upper(), setup_type, direction, cutoff),
            ).fetchone()

    # Map state → display
    def _make(state, label, icon, color, alert_id=None, user_state=None):
        return {
            "state": state, "label": label, "icon": icon, "color": color,
            "alert_id": alert_id, "user_state": user_state,
        }

    if alert is not None:
        sys_state = alert["system_state"] or ACTIVE
        u_state = alert["user_state"] or "untracked"
        aid = alert["id"]
        # User state overrides for "in trade" / "took T1" / "closed"
        if u_state == ENTERED:
            return _make("entered", "In trade", "✅", "#78e68c", aid, u_state)
        if u_state == PARTIAL:
            return _make("partial", "Took T1", "💰", "#e0a52b", aid, u_state)
        if u_state == CLOSED:
            return _make("closed", "Position closed", "🏁", "#8a92a4", aid, u_state)

        # Otherwise drive from system_state
        if sys_state == LOOKING_TO_ENTER:
            return _make("looking_to_enter", "Looking to enter", "📍", "#9d80ff", aid, u_state)
        if sys_state == APPROACHING_TARGET:
            # "Near target" not "Looking to close": this branch only renders when
            # user_state != entered (the ENTERED override above returns "In trade"),
            # so it always describes a signal NOT in a tracked position — "close"
            # wrongly implied an open position to exit (2026-06-23 fix).
            return _make("approaching_target", "Near target", "🎯", "#e0a52b", aid, u_state)
        if sys_state == HIT_TARGET:
            return _make("hit_target", "Hit target", "🎯", "#78e68c", aid, u_state)
        if sys_state == INVALIDATED:
            return _make("invalidated", "Invalidated", "🛑", "#ff6464", aid, u_state)
        if sys_state == STOPPED_OUT:
            return _make("stopped_out", "Stopped out", "🛑", "#ff6464", aid, u_state)
        if sys_state == EXPIRED:
            return _make("expired", "Expired", "⌛", "#8a92a4", aid, u_state)
        # ACTIVE / default
        return _make("active", "Watching", "👀", "#9d80ff", aid, u_state)

    # No fired alert — fall back to candidate watching phase
    if candidate is not None:
        cs = candidate["confirm_state"] or "pending"
        if cs == "confirmed":
            return _make("confirmed_waiting_fire", "Confirmed (awaiting fire)", "📍", "#e0a52b")
        if cs == "rejected":
            return _make("gate_rejected", "Gate rejected (adverse first)", "🚫", "#8a92a4")
        # pending → still in pre-trade watch
        return _make("watching", "Watching", "👀", "#9d80ff")

    # Nothing in either table — pure detector output, not yet committed
    return _make("watching", "Watching", "👀", "#9d80ff")


def _mimir_position_for(ticker: str, direction: str, alert_id=None):
    """Look up Mimir's open auto-paper-trade position for THIS specific alert.

    Matches by `trigger_ref = str(alert_id)` so a stale position from a prior
    alert (different setup_type, same ticker) doesn't bleed into a new card.
    If alert_id is None (the card represents a pre-fire candidate), no position
    can possibly exist for it — return None.

    Returns a dict with entry, current premium, P&L%, contracts, opened_at — the
    payload the sidebar uses to render "Mimir in @ $X.XX → +Y%".
    """
    if alert_id is None:
        return None
    from lib.snapshots import connect as _connect
    with _connect() as c:
        row = c.execute(
            """SELECT * FROM paper_positions
               WHERE underlying = ? AND direction = ?
               AND status IN ('open','partial_t1')
               AND trigger_source = 'setup_high_conf'
               AND trigger_ref = ?
               ORDER BY opened_at DESC LIMIT 1""",
            (ticker.upper(), direction, str(alert_id)),
        ).fetchone()
    if not row:
        return None
    r = dict(row)
    entry = r.get("entry_premium") or 0
    contracts = r.get("contracts") or 1
    # Prefer current premium derived from unrealized_pnl (most accurate),
    # fall back to peak, then entry.
    unrl = r.get("unrealized_pnl")
    current = None
    if unrl is not None and entry > 0 and contracts:
        # unrealized_pnl = (current - entry) * contracts * 100  →  current = entry + unrl/(contracts*100)
        try:
            current = entry + (unrl / (contracts * 100))
        except Exception:
            current = None
    if current is None:
        current = r.get("peak_premium") or entry
    pnl_pct = ((current - entry) / entry * 100) if entry > 0 else 0
    return {
        "position_id": r["id"],
        "entry_premium": entry,
        "current_premium": current,
        "pnl_pct": pnl_pct,
        "contracts": r.get("contracts"),
        "opened_at": r.get("opened_at"),
        "status": r.get("status"),
        "symbol": r.get("symbol"),
        "strike": r.get("strike"),
        "is_call": bool(r.get("is_call")),
        "conviction": r.get("conviction_label"),
    }


@app.route("/api/sidebar")
def api_sidebar():
    """Live feed: high-confidence setups + recent flow alerts across the watchlist.

    Setups already passed through conflict_resolver in _analysis_summary, so anything
    arriving here is direction-dominant. We further filter to HIGH_CONF for the
    sidebar so it only surfaces TRUE actionable signals.
    """
    HIGH_CONF = 100  # 2026-12-01: sidebar shows only full-checklist (3/3) setups; the rest are collected quietly
    setups_out = []
    seen = set()
    for t in ALL_TICKERS:
        s = _analysis_summary(t)
        if not s:
            continue
        for setup in s["setups"]:
            if setup["confidence"] < HIGH_CONF:
                continue
            k = (setup["ticker"], setup["setup_type"], setup["direction"])
            if k in seen:
                continue
            seen.add(k)
            guide = contract_guide(setup["horizon"])
            lifecycle = _sidebar_lifecycle_for(
                setup["ticker"], setup["setup_type"], setup["direction"]
            )
            alert_id = lifecycle.get("alert_id") if lifecycle else None
            setups_out.append({
                "ticker": setup["ticker"],
                "setup_type": setup["setup_type"],
                "direction": setup["direction"],
                "horizon": setup["horizon"],
                "horizon_label": guide["label"],
                "horizon_tone": guide["tone"],
                "horizon_dte": guide["dte"],
                "horizon_delta": guide["delta"],
                "confidence": setup["confidence"],
                "target_strike": setup["target_strike"],
                "spot_price": setup["spot_price"],
                "thesis": setup["thesis"],
                "trade_idea": setup.get("trade_idea"),
                "alert_id": alert_id,
                "mimir_position": _mimir_position_for(
                    setup["ticker"], setup["direction"], alert_id=alert_id
                ),
                "lifecycle": lifecycle,
            })

    # PARITY GUARANTEE: union in recent high-conf candidates from setup_candidates
    # that DIDN'T survive the current-cycle detection. The collector observed them
    # (and pinged Discord WATCHING) but the snapshot has shifted by the time the
    # sidebar polls. Show them so Discord and sidebar agree.
    try:
        from lib.snapshots import connect as _connect
        recent_cutoff = time.time() - 5 * 60   # last 5 min
        with _connect() as c:
            cand_rows = c.execute(
                """SELECT ticker, setup_type, direction, horizon, target_strike,
                          current_conf, max_conf_seen, current_spot, last_seen
                   FROM setup_candidates
                   WHERE last_seen >= ? AND status = 'watching'
                   AND COALESCE(current_conf, 0) >= ?
                   ORDER BY current_conf DESC""",
                (recent_cutoff, HIGH_CONF),
            ).fetchall()
        for r in cand_rows:
            k = (r["ticker"], r["setup_type"], r["direction"])
            if k in seen:
                continue   # already represented from current-cycle detection
            seen.add(k)
            guide = contract_guide(r["horizon"] or "0dte")
            lifecycle = _sidebar_lifecycle_for(
                r["ticker"], r["setup_type"], r["direction"]
            )
            alert_id = lifecycle.get("alert_id") if lifecycle else None
            setups_out.append({
                "ticker": r["ticker"],
                "setup_type": r["setup_type"],
                "direction": r["direction"],
                "horizon": r["horizon"] or "0dte",
                "horizon_label": guide["label"],
                "horizon_tone": guide["tone"],
                "horizon_dte": guide["dte"],
                "horizon_delta": guide["delta"],
                "confidence": r["current_conf"],
                "target_strike": r["target_strike"],
                "spot_price": r["current_spot"],
                "thesis": "Observed by collector (current cycle no longer detecting)",
                "trade_idea": None,
                "alert_id": alert_id,
                "mimir_position": _mimir_position_for(
                    r["ticker"], r["direction"], alert_id=alert_id
                ),
                "lifecycle": lifecycle,
                "from_candidate_table": True,
            })
    except Exception:
        pass   # soft-fail: candidate union is additive, never break sidebar

    setups_out.sort(key=lambda x: -x["confidence"])
    setups_out = setups_out[:12]   # raised from 8 — accommodate parity union

    # Recent flow alerts across watchlist, last 30 min — classified via lib/flow_quality
    cutoff = time.time() - 30 * 60
    all_alerts = []
    from lib.trade_picker import alert_to_trade_plan
    for t in ALL_TICKERS:
        for a in alerts_for_ticker(t, since_unix=cutoff, limit=20):
            premium = a.get("alert_premium") or 0
            cls = _classify_flow_alert(a)
            # Build mirror trade plan (entry/target/stop in contract premium terms)
            avg_fill = a.get("average_fill_price") or a.get("entry_price") or 0
            tplan = alert_to_trade_plan({
                "symbol": a.get("symbol", ""),
                "alert_name": a["alert_name"],
                "alert_premium": premium,
                "average_fill_price": avg_fill,
                "is_call": bool(a["is_call"]),
                "strike": a["strike"],
                "captured_at": a["captured_at"],
                "underlying": a["underlying"],
            })
            all_alerts.append({
                "id": a.get("id") or f"{a['captured_at']}-{a['underlying']}-{a.get('strike','')}-{premium}",
                "captured_at": a["captured_at"],
                "underlying": a["underlying"],
                "alert_name": a["alert_name"],
                "is_call": bool(a["is_call"]),
                "strike": a["strike"],
                "alert_premium": premium,
                "average_fill_price": avg_fill,
                "dte": cls["dte"],
                "bucket": cls["bucket"],
                "tier": cls["tier"],                # mega | grenade | normal | noise
                "tier_reason": cls["reason"],
                "is_mega": cls["tier"] == "mega",
                "is_grenade": cls["tier"] in ("grenade", "mega"),  # backward compat: mega counts as grenade
                "is_noise": cls["tier"] == "noise",
                "trade_plan": tplan.to_dict() if tplan else None,
            })
    all_alerts.sort(key=lambda a: -a["captured_at"])
    all_alerts = all_alerts[:20]

    try:
        following = _following_quiet()
    except Exception as e:
        app.logger.warning("following list failed: %s", e)
        following = []
    return jsonify({
        "setups": setups_out,
        "alerts": all_alerts,
        "following": following,
        "server_time": time.time(),
    })


def _following_quiet(limit: int = 6) -> list[dict]:
    """2026-12-02 (Shan): today's best QUIET setups - tracked, never notified.
    Best first: still open, more checklist votes, ADR confirmed, higher R:R, newest.
    One row per ticker+direction. Big prints are excluded (flow, not a setup)."""
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo as _Z
    from lib.snapshots import connect
    et = _Z("America/New_York")
    start = _dt.now(et).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    with connect() as c:
        rows = [dict(r) for r in c.execute(
            """SELECT id, fired_at, ticker, setup_type, direction, signal_tag, entry_spot, current_spot,
                      plan_stop, plan_t1, plan_rr, plan_result, checklist_json
               FROM alerts_log WHERE visibility='quiet' AND fired_at >= ? AND setup_type != 'big_print'
               ORDER BY fired_at DESC LIMIT 300""", (start,)).fetchall()]
    pretty = {"level_rejection": "Level rejection", "failed_break": "Failed break", "wall_rejection": "Wall rejection",
              "neg_gex_reversal": "Reversal", "disp_retrace_15m": "Disp. retrace 15m", "disp_retrace_1h": "Disp. retrace 1h"}
    out, seen = [], set()
    for r in rows:
        try:
            ck = json.loads(r.get("checklist_json") or "{}")
        except Exception:
            ck = {}
        if "flow_state" not in ck and not ck.get("flow") and "score 0.0" in (ck.get("flow_note") or ""):
            ck["flow"] = True    # pre-veto row with no flow at all: passes under the 12-02 veto rule
        votes = sum(bool(ck.get(k)) for k in ("regime", "location", "flow"))
        # ADR is graded, not required (2026-12-02), so it is not listed as missing
        missing = [n for k, n in (("regime", "regime"), ("location", "location"),
                                  ("flow", "opposing flow" if ck.get("flow_state") == "opposing" else "flow"))
                   if not ck.get(k)]
        rr = r.get("plan_rr")
        if rr is not None and rr < 3:
            missing.append(f"R:R {rr:.1f}")
        entry, stop, spot = r.get("entry_spot"), r.get("plan_stop"), r.get("current_spot")
        r_now = None
        if entry and stop and spot and entry != stop:
            sign = 1 if r["direction"] == "bullish" else -1
            r_now = round(sign * (spot - entry) / abs(entry - stop), 2)
        out.append({"id": r["id"], "ticker": r["ticker"], "direction": r["direction"],
                    "tag": r.get("signal_tag") or "", "setup": pretty.get(r["setup_type"], r["setup_type"]),
                    "time": _dt.fromtimestamp(r["fired_at"], et).strftime("%H:%M"), "entry": entry, "stop": stop,
                    "t1": r.get("plan_t1"), "rr": rr, "votes": votes, "adr": bool(ck.get("adr")),
                    "result": r.get("plan_result") or "open", "r_now": r_now, "missing": missing})
    # closest to a shown signal first: checklist votes + R:R>=3 (0..4), then ADR, then R:R
    for x in out:
        x["met"] = x["votes"] + int((x["rr"] or 0) >= 3)   # 0..4; ADR shown as a bonus tag only
    out.sort(key=lambda x: (x["result"] != "open", -x["met"], not x["adr"], -(x["rr"] or 0)))
    best = []
    for x in out:
        k = (x["ticker"], x["direction"])
        if k in seen:
            continue
        seen.add(k)
        best.append(x)
        if len(best) >= limit:
            break
    return best


INDEX_TICKERS = {"SPY", "QQQ", "IWM"}


def _absurd_window(ticker: str, now_snap, then_snap, abs_threshold: float = 5e7):
    """Compute per-ticker absurd-movers stats for one comparison window."""
    if then_snap is None:
        return None
    try:
        per_exp = compare_per_expiration(then_snap, now_snap, min_abs_delta=abs_threshold)
    except Exception:
        return None
    by_strike: dict[float, dict] = {}
    for d in per_exp:
        row = by_strike.setdefault(d.strike, {
            "strike": d.strike, "total_delta": 0.0, "zero_dte_delta": 0.0,
        })
        row["total_delta"] += d.delta
        if d.bucket == "0dte":
            row["zero_dte_delta"] += d.delta
    strikes_data = [r for r in by_strike.values()
                    if abs(r["total_delta"]) >= abs_threshold]
    if not strikes_data:
        return None
    total_abs = sum(abs(s["total_delta"]) for s in strikes_data)
    signed_total = sum(s["total_delta"] for s in strikes_data)
    zero_dte_abs = sum(abs(s["zero_dte_delta"]) for s in strikes_data)
    spot = now_snap.spot_price
    # Top strike by |delta|
    top = max(strikes_data, key=lambda s: abs(s["total_delta"]))
    # Classify bull/bear (location + sign aware)
    bull = bear = 0.0
    for s in strikes_data:
        d = s["total_delta"]
        if d > 0:
            bull += abs(d)
        else:
            bear += abs(d)
    return {
        "n_strikes": len(strikes_data),
        "total_abs": total_abs,
        "signed_total": signed_total,
        "zero_dte_share": (zero_dte_abs / total_abs * 100) if total_abs else 0,
        "bull_pct": (bull / (bull + bear) * 100) if (bull + bear) else 0,
        "bear_pct": (bear / (bull + bear) * 100) if (bull + bear) else 0,
        "top_strike": top["strike"],
        "top_delta": top["total_delta"],
        "top_above_spot": top["strike"] > spot,
    }


@app.route("/api/absurd-movers")
def api_absurd_movers():
    """Per-ticker GEX flow summary over the last ~15 min, with bull/bear bias.

    Aggregates absurd strike-level moves into ONE entry per ticker (so SPY's 6
    moving strikes collapse into one chip). Classifies each ticker as bullish/
    bearish/mixed using GEX-positioning logic:

      bullish signal at a strike =
          (strike > spot AND delta > 0)   call wall building above → magnet up
        + (strike < spot AND delta > 0)   support GEX growing below
      bearish signal at a strike =
          (strike > spot AND delta < 0)   call wall collapsing → resistance gone
        + (strike < spot AND delta < 0)   put wall growing below → bearish floor

    Indexes (SPY/QQQ/IWM) are returned in a separate list so they don't crowd
    the per-name view.
    """
    ABS_THRESHOLD = 5e7   # $50M+ in net GEX delta is meaningful at strike level
    PER_TICKER_MIN = 1e8  # $100M+ total to even show the ticker

    def _bias_label(bull_pct: float, bear_pct: float) -> str:
        if bull_pct >= 65: return "bullish"
        if bear_pct >= 65: return "bearish"
        return "mixed"

    singles = []
    indexes = []
    for t in ALL_TICKERS:
        snap = latest_snapshot(t)
        if not snap:
            continue
        then_15m = snapshot_at_or_before(t, time.time() - 15 * 60)
        then_open = snapshot_at_open_today(t)
        w15 = _absurd_window(t, snap, then_15m, ABS_THRESHOLD)
        wopen = _absurd_window(t, snap, then_open, ABS_THRESHOLD)

        # Use the larger window as the "primary" gate — show the ticker if
        # either window has meaningful flow
        primary = w15 if (w15 and w15["total_abs"] >= PER_TICKER_MIN) else (
            wopen if (wopen and wopen["total_abs"] >= PER_TICKER_MIN) else None
        )
        if primary is None:
            continue

        # Overall bias: weighted blend of both windows
        bull_15 = (w15["bull_pct"] if w15 else 0) * (w15["total_abs"] if w15 else 0)
        bear_15 = (w15["bear_pct"] if w15 else 0) * (w15["total_abs"] if w15 else 0)
        bull_o = (wopen["bull_pct"] if wopen else 0) * (wopen["total_abs"] if wopen else 0)
        bear_o = (wopen["bear_pct"] if wopen else 0) * (wopen["total_abs"] if wopen else 0)
        denom = (bull_15 + bear_15 + bull_o + bear_o) or 1
        overall_bull = (bull_15 + bull_o) / denom * 100
        overall_bear = (bear_15 + bear_o) / denom * 100
        bias = _bias_label(overall_bull, overall_bear)

        # 0DTE share: max across windows
        zdte_share = max(
            (w15["zero_dte_share"] if w15 else 0),
            (wopen["zero_dte_share"] if wopen else 0),
        )

        entry = {
            "ticker": t,
            "spot": snap.spot_price,
            "bias": bias,
            "zero_dte_share": zdte_share,
            "win_15m": w15,
            "win_open": wopen,
            # Use the larger window for the headline magnitude sort
            "headline_abs": max(
                (w15["total_abs"] if w15 else 0),
                (wopen["total_abs"] if wopen else 0),
            ),
        }
        (indexes if t in INDEX_TICKERS else singles).append(entry)

    singles.sort(key=lambda m: -m["headline_abs"])
    indexes.sort(key=lambda m: -m["headline_abs"])
    return jsonify({
        "singles": singles[:10],
        "indexes": indexes,
        "server_time": time.time(),
    })


@app.route("/api/quote/<ticker>")
def api_quote(ticker):
    """Live spot quote for any ticker via InsightSentry 1m bars.

    Returns price, prev_close, change, session ('pre'/'rth'/'post'/'closed'),
    and `time_quality` derived from the backtest ('high'/'medium'/'low').
    Sub-second when cache-warm; ~250ms cold. 20s TTL on price, 5min on prev_close.
    """
    q = get_live_quote(ticker.upper())
    if q is None:
        return jsonify({"error": "no quote available", "ticker": ticker.upper()}), 404
    return jsonify(q.to_dict())


@app.route("/api/pulse")
def api_pulse():
    """Index pulse: live SPY / QQQ / IWM quotes for the sticky header strip."""
    out = []
    for t in ("SPY", "QQQ", "IWM"):
        q = get_live_quote(t)
        if q:
            out.append(q.to_dict())
    return jsonify({"pulse": out, "server_time": time.time()})


@app.route("/api/refresh/<ticker>", methods=["POST"])
def api_refresh(ticker):
    """Force a fresh API call for a ticker."""
    ticker = ticker.upper()
    try:
        snap = Bullflow().netgex(ticker)
        save_snapshot(snap)
        return jsonify({"ok": True, "spot": snap.spot_price,
                        "as_of": snap.as_of,
                        "total_net_gex": snap.total_net_gex})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/summary/<ticker>")
def api_summary(ticker):
    s = _analysis_summary(ticker.upper())
    if not s:
        return jsonify({"error": "no snapshot"}), 404
    return jsonify(s)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5001, debug=True)
