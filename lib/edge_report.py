"""Unified Signal Edge report — does any of our signal generation actually work?

This is the feedback loop. It aggregates forward outcomes across every signal
type Mimir produces, into ONE honest scoreboard:

  day-trade setups  ← alerts_log (underlying MFE/MAE, target_hit)
  flow alerts       ← alert_journal (option premium peak_return, T1/T2)
  premarket picks   ← signal_outcomes (underlying MFE/MAE)
  swing setups      ← signal_outcomes (underlying MFE/MAE)

Design principles (learned the hard way from the MEGA-tier reality check):
  - Report SAMPLE SIZE prominently. n=5 is a rumor, not evidence.
  - Use Wilson lower bound so small samples are appropriately humble.
  - MFE/MAE over win-rate-alone: how far in favor vs against, exit-agnostic.
  - Flag DIVERGENCE: when live results contradict the backtest/lab thesis.
"""
from __future__ import annotations

import math
from typing import Optional

from .snapshots import connect


# Backtest/lab expectations to check live results against (for divergence flags)
LAB_EXPECTATIONS = {
    # signal_type/subtype : expected avg favorable move (%) the thesis implied
    "flow_alert/mega": 167.0,       # lab claimed +167% premium peak
    "flow_alert/grenade": 90.0,
}


def wilson_lower_bound(wins: int, n: int, z: float = 1.96) -> float:
    """Wilson score lower bound for a binomial proportion (95% by default).

    The honest "how good is this REALLY given small n" win rate. With n=5 and
    4 wins (80%), the lower bound is ~38% — reminding us not to trust it yet.
    """
    if n <= 0:
        return 0.0
    p = wins / n
    denom = 1 + z * z / n
    centre = p + z * z / (2 * n)
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return max(0.0, (centre - margin) / denom)


def confidence_label(n: int) -> str:
    """Qualitative confidence based on sample size."""
    if n == 0:
        return "no data"
    if n < 10:
        return "anecdotal"
    if n < 30:
        return "emerging"
    if n < 100:
        return "solid"
    return "strong"


# ---------- day-trade setups (alerts_log) ----------

def daytrade_setup_edge() -> list[dict]:
    """Aggregate alerts_log (day-trade setups) by setup_type × direction.

    Win = status 'hit_target'. We only count resolved rows (hit_target/expired)
    so still-pending alerts don't dilute the rate.
    """
    with connect() as c:
        rows = c.execute(
            """SELECT setup_type, direction,
                      COUNT(*) AS n_total,
                      SUM(CASE WHEN status='hit_target' THEN 1 ELSE 0 END) AS hits,
                      SUM(CASE WHEN status IN ('hit_target','expired') THEN 1 ELSE 0 END) AS resolved,
                      AVG(max_return_pct) AS avg_mfe,
                      AVG(min_return_pct) AS avg_mae,
                      AVG(confidence) AS avg_conf
               FROM alerts_log
               GROUP BY setup_type, direction
               ORDER BY setup_type, direction"""
        ).fetchall()
    out = []
    for r in rows:
        resolved = r["resolved"] or 0
        hits = r["hits"] or 0
        out.append({
            "signal_type": "daytrade_setup",
            "subtype": r["setup_type"],
            "direction": r["direction"],
            "n": resolved,
            "n_total": r["n_total"] or 0,
            "wins": hits,
            "win_rate": (hits / resolved) if resolved else 0,
            "win_rate_lb": wilson_lower_bound(hits, resolved),
            "avg_mfe": r["avg_mfe"] or 0,
            "avg_mae": r["avg_mae"] or 0,
            "mfe_mae_ratio": (abs(r["avg_mfe"] / r["avg_mae"]) if r["avg_mae"] else None),
            "avg_conf": r["avg_conf"] or 0,
            "metric_unit": "underlying %",
            "confidence": confidence_label(resolved),
        })
    return out


# ---------- flow alerts (alert_journal) ----------

def flow_alert_edge() -> list[dict]:
    """Aggregate alert_journal by tier. Metric is OPTION PREMIUM peak_return.

    Win = recalibrated T1 hit (+25% premium). Computed on the fly so historical
    rows are scored against the realistic target, not the old +50% fiction.
    """
    with connect() as c:
        rows = c.execute(
            """SELECT tier,
                      COUNT(*) AS n,
                      AVG(peak_return_pct) AS avg_peak,
                      MAX(peak_return_pct) AS best_peak,
                      entry_premium, peak_premium
               FROM alert_journal
               WHERE status='finalized'
               GROUP BY tier"""
        ).fetchall()
        # Need per-row recalibrated win count
        detail = c.execute(
            """SELECT tier, entry_premium, peak_premium, peak_return_pct
               FROM alert_journal WHERE status='finalized'"""
        ).fetchall()
    # Recalibrated win counts per tier (peak >= entry * 1.25)
    tier_wins: dict[str, int] = {}
    tier_n: dict[str, int] = {}
    for d in detail:
        tier = d["tier"]
        tier_n[tier] = tier_n.get(tier, 0) + 1
        ep = d["entry_premium"] or 0
        pp = d["peak_premium"] or 0
        if ep > 0 and pp >= ep * 1.25:
            tier_wins[tier] = tier_wins.get(tier, 0) + 1
    out = []
    for r in rows:
        tier = r["tier"]
        n = tier_n.get(tier, 0)
        wins = tier_wins.get(tier, 0)
        avg_peak = r["avg_peak"] or 0
        # Divergence vs lab
        lab_key = f"flow_alert/{tier}"
        lab_expected = LAB_EXPECTATIONS.get(lab_key)
        divergence = None
        if lab_expected and n > 0:
            divergence = avg_peak - lab_expected  # negative = underperforming the lab
        out.append({
            "signal_type": "flow_alert",
            "subtype": tier,
            "direction": "—",
            "n": n,
            "wins": wins,
            "win_rate": (wins / n) if n else 0,
            "win_rate_lb": wilson_lower_bound(wins, n),
            "avg_mfe": avg_peak,           # premium peak %
            "avg_mae": None,
            "best": r["best_peak"] or 0,
            "metric_unit": "option premium %",
            "lab_expected": lab_expected,
            "divergence": divergence,
            "confidence": confidence_label(n),
        })
    return out


# ---------- tracked signals (signal_outcomes) ----------

def tracked_signal_edge(signal_type: str) -> list[dict]:
    """Aggregate signal_outcomes for premarket_pick or swing_setup by subtype."""
    with connect() as c:
        rows = c.execute(
            """SELECT subtype, direction,
                      COUNT(*) AS n,
                      SUM(CASE WHEN status='finalized' THEN 1 ELSE 0 END) AS finalized_n,
                      SUM(t1_hit) AS t1, SUM(t2_hit) AS t2, SUM(stop_hit) AS stops,
                      AVG(mfe_pct) AS avg_mfe, AVG(mae_pct) AS avg_mae,
                      AVG(confidence) AS avg_conf
               FROM signal_outcomes
               WHERE signal_type = ?
               GROUP BY subtype, direction
               ORDER BY subtype, direction""",
            (signal_type,),
        ).fetchall()
    out = []
    for r in rows:
        n = r["n"] or 0
        t1 = r["t1"] or 0
        # "Win" for tracked signals = T1 reached (favorable target hit)
        out.append({
            "signal_type": signal_type,
            "subtype": r["subtype"],
            "direction": r["direction"],
            "n": n,
            "finalized_n": r["finalized_n"] or 0,
            "wins": t1,
            "win_rate": (t1 / n) if n else 0,
            "win_rate_lb": wilson_lower_bound(t1, n),
            "t1_rate": (t1 / n) if n else 0,
            "t2_rate": ((r["t2"] or 0) / n) if n else 0,
            "stop_rate": ((r["stops"] or 0) / n) if n else 0,
            "avg_mfe": r["avg_mfe"] or 0,
            "avg_mae": r["avg_mae"] or 0,
            "mfe_mae_ratio": (abs(r["avg_mfe"] / r["avg_mae"]) if r["avg_mae"] else None),
            "avg_conf": r["avg_conf"] or 0,
            "metric_unit": "underlying %",
            "confidence": confidence_label(n),
        })
    return out


# ---------- Vanna confluence (experiment) ----------

def vanna_confluence_edge() -> list[dict]:
    """Aggregate day-trade setups by Vanna agreement (confirms/opposes/neutral).

    The question: do Vanna-CONFIRMED setups outperform Vanna-OPPOSED ones?
    If confirms shows materially higher win rate / MFE:MAE than opposes across a
    real sample, Vanna earns its place as a confluence input. If not, we drop it.
    """
    with connect() as c:
        rows = c.execute(
            """SELECT vanna_agreement,
                      COUNT(*) AS n_total,
                      SUM(CASE WHEN status='hit_target' THEN 1 ELSE 0 END) AS hits,
                      SUM(CASE WHEN status IN ('hit_target','expired') THEN 1 ELSE 0 END) AS resolved,
                      AVG(max_return_pct) AS avg_mfe,
                      AVG(min_return_pct) AS avg_mae
               FROM alerts_log
               WHERE vanna_agreement IS NOT NULL
               GROUP BY vanna_agreement"""
        ).fetchall()
    out = []
    for r in rows:
        resolved = r["resolved"] or 0
        hits = r["hits"] or 0
        out.append({
            "vanna_agreement": r["vanna_agreement"],
            "n": resolved,
            "n_total": r["n_total"] or 0,
            "win_rate": (hits / resolved) if resolved else 0,
            "win_rate_lb": wilson_lower_bound(hits, resolved),
            "avg_mfe": r["avg_mfe"] or 0,
            "avg_mae": r["avg_mae"] or 0,
            "mfe_mae_ratio": (abs(r["avg_mfe"] / r["avg_mae"]) if r["avg_mae"] else None),
            "confidence": confidence_label(resolved),
        })
    # Order: confirms, neutral, opposes
    order = {"confirms": 0, "neutral": 1, "opposes": 2}
    out.sort(key=lambda x: order.get(x["vanna_agreement"], 9))
    return out


# ---------- the two scorecards (2026-06-23) ----------
# Deliberately SEPARATE: signal quality answers "was the call good?" (did the
# contract offer a capturable >=20% base hit), management quality answers "did
# Mimir handle it well?" (capture ratio of the ideal base-hit+runner). Keeping
# them apart prevents the conflation that hid the truth on earlier projects —
# a good signal badly managed, or a bad signal, look identical in one P&L number.

def signal_quality_report() -> dict:
    """Of every fired signal, what fraction offered a capturable >=20% base hit?

    Win = lib.win_criteria.win_status (playable +20% premium). Ungraded rows
    (no trusted yf/yf_alt premium) are reported separately and NEVER counted as
    losses — a missing measurement is not a loss.
    """
    from .win_criteria import win_status
    with connect() as c:
        rows = c.execute(
            """SELECT setup_type, direction, option_premium_at_fire,
                      option_premium_peak, option_premium_source,
                      first_touch_session, would_stop_out_session,
                      first_touch, would_stop_out
               FROM alerts_log
               WHERE status IN ('hit_target','expired')"""
        ).fetchall()

    def _blank():
        return {"n_total": 0, "n_graded": 0, "wins": 0}
    overall = _blank()
    by_key: dict = {}
    for r in rows:
        w = win_status(r)
        d = by_key.setdefault(f"{r['setup_type']} {r['direction']}", _blank())
        for agg in (overall, d):
            agg["n_total"] += 1
            if w is not None:
                agg["n_graded"] += 1
                if w:
                    agg["wins"] += 1

    def _finish(d):
        g, tot = d["n_graded"], d["n_total"]
        ung = tot - g
        return {
            "n_total": tot, "n_graded": g, "n_ungraded": ung,
            "ungraded_pct": (ung / tot * 100) if tot else 0.0,
            "playable_win_pct": (d["wins"] / g * 100) if g else None,
            "playable_win_lb_pct": (wilson_lower_bound(d["wins"], g) * 100) if g else None,
        }
    return {"overall": _finish(overall),
            "by_setup": {k: _finish(v) for k, v in sorted(by_key.items())}}


def management_quality_report() -> dict:
    """On trades Mimir actually took (real, non-shadow, closed): how much of the
    ideal base-hit+runner did its handling capture?

    Rows whose capture ratio is NULL (ideal too small to grade — see
    lib.management_quality) are excluded from avg_capture but still counted in
    n_closed, so the average can't be silently corrupted by tiny-ideal noise.
    """
    with connect() as c:
        rows = c.execute(
            """SELECT trigger_source, status, realized_pnl, total_capture_ratio
               FROM paper_positions
               WHERE COALESCE(is_shadow,0)=0 AND closed_at IS NOT NULL"""
        ).fetchall()

    def _blank():
        return {"n_closed": 0, "wins": 0, "pnl": 0.0, "caps": []}
    overall = _blank()
    by_key: dict = {}
    for r in rows:
        d = by_key.setdefault(f"{r['trigger_source']} / {r['status']}", _blank())
        pnl = r["realized_pnl"] or 0.0
        for agg in (overall, d):
            agg["n_closed"] += 1
            agg["pnl"] += pnl
            if pnl > 0:
                agg["wins"] += 1
            if r["total_capture_ratio"] is not None:
                agg["caps"].append(r["total_capture_ratio"])

    def _finish(d):
        n, caps = d["n_closed"], d["caps"]
        return {
            "n_closed": n,
            "win_rate": (d["wins"] / n * 100) if n else 0.0,
            "avg_realized_pnl": (d["pnl"] / n) if n else 0.0,
            "n_capture_graded": len(caps),
            "avg_capture_pct": (sum(caps) / len(caps) * 100) if caps else None,
        }
    return {"overall": _finish(overall),
            "by_bucket": {k: _finish(v) for k, v in sorted(by_key.items())}}


# ---------- combined ----------

def build_edge_report() -> dict:
    """Assemble the full edge report across all signal types."""
    daytrade = daytrade_setup_edge()
    flow = flow_alert_edge()
    premarket = tracked_signal_edge("premarket_pick")
    swing = tracked_signal_edge("swing_setup")

    # Headline: total signals tracked + a one-line "what's working"
    all_underlying = daytrade + premarket + swing
    total_tracked = sum(s["n"] for s in (daytrade + flow + premarket + swing))

    # Best/worst edge among underlying-% signals with a real sample AND a
    # meaningful favorable move. A 100% "win rate" with ~0% MFE is hollow
    # (the target was trivially close / excursion never populated) — exclude it.
    candidates = [s for s in all_underlying
                  if s["n"] >= 5 and (s.get("avg_mfe") or 0) >= 0.15]
    # Rank by a combined edge score: win-rate floor × MFE:MAE asymmetry.
    def _edge_score(s):
        ratio = s.get("mfe_mae_ratio") or 0.5
        return s["win_rate_lb"] * min(ratio, 3.0)
    best = max(candidates, key=_edge_score, default=None)
    worst = min(candidates, key=_edge_score, default=None)

    # Divergence flags from flow alerts
    divergences = [s for s in flow if s.get("divergence") is not None and s["divergence"] < -50]

    vanna = vanna_confluence_edge()

    return {
        "daytrade_setups": daytrade,
        "flow_alerts": flow,
        "premarket_picks": premarket,
        "swing_setups": swing,
        "vanna_confluence": vanna,
        "total_tracked": total_tracked,
        "best": best,
        "worst": worst,
        "divergences": divergences,
    }


# ---------- Signal performance (2026-12-01): plan-era signals, shown vs quiet ----------

OPTION_TRACKING_FIXED_TS = 1796274000.0   # 2026-12-03 00:00 ET: RH-bid option tracking live from this session


def signal_performance(days: int = 60) -> dict:
    """Group plan-era signals (those with a plan) and score them on the plan
    (T1 before stop, R multiples) and on the option (+20% peak).
    Returns {"groups": {name: [row, ...]}, "n": total, "days": distinct days}."""
    import json as _json
    import time as _time
    from datetime import datetime as _dt
    from zoneinfo import ZoneInfo as _Z
    from .snapshots import connect as _connect
    et = _Z("America/New_York")
    since = _time.time() - days * 86400
    with _connect() as c:
        rows = [dict(r) for r in c.execute(
            """SELECT * FROM alerts_log WHERE plan_result IS NOT NULL AND fired_at >= ?""",
            (since,)).fetchall()]
    for r in rows:
        d = _dt.fromtimestamp(r["fired_at"], et)
        r["_day"] = d.strftime("%Y-%m-%d")
        hm = d.hour * 100 + d.minute
        r["_time"] = ("09:30-10:15" if hm < 1015 else "10:15-12:00" if hm < 1200 else
                      "12:00-14:00" if hm < 1400 else "14:00-15:00" if hm < 1500 else "15:00-16:00")
        try:
            ck = _json.loads(r.get("checklist_json") or "{}")
        except Exception:
            ck = {}
        r["_votes"] = f"{ck.get('votes', '?')}/3"
        r["_flow"] = ck.get("flow_state") or ("aligned (old rule)" if ck.get("flow") else "none/opposing (old rule)")
        r["_adr"] = ("ADR confirmed" if ck.get("adr") else
                     ("ADR not confirmed" if "adr" in ck else "pre-ADR"))
        try:
            pl = _json.loads(r.get("plan_json") or "{}")
        except Exception:
            pl = {}
        lab = (pl.get("deflection_label") or "none").split(" +")[0]
        r["_level"] = lab.split(" $")[0]
        p0, pk = r.get("option_premium_at_fire"), r.get("option_premium_peak")
        # 2026-12-02: option tracking before 12-03 was Yahoo-delayed and stopped at the target,
        # so option figures count only signals from 12-03 on (RH bid tracking + exit price).
        good_opt = r["fired_at"] >= OPTION_TRACKING_FIXED_TS
        r["_opt_peak"] = ((pk / p0 - 1) * 100) if (p0 and pk and good_opt) else None
        px = r.get("option_premium_at_result")
        r["_opt_exit"] = ((px / p0 - 1) * 100) if (p0 and px and good_opt) else None
        try:
            cx = _json.loads(r.get("context_json") or "{}")
        except Exception:
            cx = {}
        def yn(v, yes, no):
            return "—" if v is None else (yes if v else no)
        r["_c_vwap"] = yn(cx.get("with_vwap"), "with VWAP side", "against VWAP side")
        r["_c_spy"] = yn(cx.get("spy_aligned"), "SPY same side", "SPY against")
        r["_c_trend"] = ("daily trend sideways" if cx.get("trend") == "sideways" else
                         yn(cx.get("with_trend"), "with daily trend", "against daily trend"))
        r["_c_king"] = yn(cx.get("toward_king"), "toward King", "away from King")
        r["_c_gamma"] = cx.get("gamma_regime") or "—"
        au = cx.get("adr_used_pct")
        r["_c_adr_used"] = "—" if au is None else ("<50% of ADR" if au < 50 else "50-100% of ADR" if au <= 100 else ">100% of ADR")
        r["_c_scan"] = ("scanner hot add" if cx.get("scan_pick") else
                        "scanner top 30" if (cx.get("scan_rank") or 99) <= 30 else
                        "not ranked" if "scan_pick" in cx else "—")
        r["_c_gp"] = ("no 15m pattern" if "gp_pattern" not in cx and cx else
                      yn(cx.get("gp_agrees"), "15m pattern agrees", "15m pattern against"))
        lean = cx.get("oi_lean")
        r["_c_oi"] = ("—" if not lean else "OI mixed" if lean == "mixed" else
                      ("OI adds with trade" if (lean == "calls") == (r["direction"] == "bullish") else "OI adds against"))
        r["_c_rsi"] = cx.get("rsi_state") or "—"
        r["_c_vol"] = cx.get("volume_state") or "—"
        r["_c_pd"] = cx.get("pd_zone") or "—"

    def summarize(items):
        res = [x for x in items if x["plan_result"] != "open"]
        rs = [x["plan_r_close"] for x in res if x.get("plan_r_close") is not None]
        best = [x["plan_r_max"] for x in items if x.get("plan_r_max") is not None]
        opt = [x["_opt_peak"] for x in items if x["_opt_peak"] is not None]
        ex = [x["_opt_exit"] for x in items if x["_opt_exit"] is not None]
        n = len(items)
        return {
            "n": n, "days": len({x["_day"] for x in items}), "resolved": len(res),
            "open": n - len(res),
            "t1_pct": (100 * sum(x["plan_result"] == "t1" for x in res) / len(res)) if res else None,
            "stop_pct": (100 * sum(x["plan_result"] == "stop" for x in res) / len(res)) if res else None,
            "avg_r": (sum(rs) / len(rs)) if rs else None,
            "avg_best_r": (sum(best) / len(best)) if best else None,
            "opt_n": len(opt),
            "opt_win_pct": (100 * sum(o >= 20 for o in opt) / len(opt)) if opt else None,
            "opt_avg_peak": (sum(opt) / len(opt)) if opt else None,
            "opt_avg_exit": (sum(ex) / len(ex)) if ex else None,
            "opt_exit_n": len(ex),
        }

    groups = {}
    for title, key in (("Shown vs quiet", "visibility"), ("Tag", "signal_tag"),
                       ("Setup", "setup_type"), ("Checklist votes", "_votes"),
                       ("ADR clean close", "_adr"),
                       ("Flow state", "_flow"),
                       ("Plan gate (R:R)", "plan_gate"), ("Deflection level", "_level"),
                       ("Time of day (ET)", "_time"),
                       # 2026-12-02: fire-time context (context_json), from 12-02 PM on
                       ("VWAP side vs trade", "_c_vwap"), ("SPY vs trade", "_c_spy"),
                       ("Daily trend vs trade", "_c_trend"), ("King direction", "_c_king"),
                       ("Gamma regime", "_c_gamma"), ("ADR used at fire", "_c_adr_used"),
                       ("Opportunity Scanner", "_c_scan"), ("Game plan 15m pattern", "_c_gp"),
                       ("George OI lean", "_c_oi"), ("RSI state", "_c_rsi"), ("Volume", "_c_vol"),
                       ("Prior-day zone", "_c_pd")):
        buckets = {}
        for r in rows:
            buckets.setdefault(r.get(key) or "—", []).append(r)
        groups[title] = sorted(
            ([k, summarize(v)] for k, v in buckets.items()), key=lambda kv: -kv[1]["n"])
    return {"groups": groups, "n": len(rows), "days": len({r["_day"] for r in rows}),
            "all": summarize(rows) if rows else None}
