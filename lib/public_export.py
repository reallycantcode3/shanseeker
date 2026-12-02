"""Public-site export (2026-12-01): build the sanitized snapshot for the login-only
ShanSeeker site (Vercel) - shown signals, results and the levels map.

What is NEVER exported: quiet signals, paper trades, raw GEX sizes, flow amounts,
option bid/ask, API keys or account data. Levels carry name / price / distance /
strength only (derived from the map, no node sizes).
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
LEVELS_DIR = ROOT / "data" / "public" / "levels"
ET = ZoneInfo("America/New_York")


def record_levels(ticker: str, analysis, chart_read) -> None:
    """Called by the collector per ticker each cycle. Writes a tiny sanitized
    levels file (atomic). Never raises."""
    try:
        from .key_levels import build_key_levels
        lv = build_key_levels(analysis, chart_read, max_levels=14)
        out = {
            "ticker": ticker.upper(),
            "ts": time.time(),
            "spot": round(float(analysis.spot_price), 2),
            "regime": getattr(analysis, "regime", None),
            "adr_upper": round(chart_read.adr_upper, 2) if chart_read is not None and chart_read.adr_upper else None,
            "adr_lower": round(chart_read.adr_lower, 2) if chart_read is not None and chart_read.adr_lower else None,
            "adr_state": (getattr(chart_read, "adr_state", "") or "") if chart_read is not None else "",
            "levels": sorted(
                ({"name": (l.sources if (l.sources and "+" in l.sources) else l.name),
                  "price": round(float(l.price), 2), "bps": int(l.dist_bps),
                  "strength": int(l.strength), "premium": l.tier == "premium"} for l in lv),
                key=lambda x: -x["price"]),
        }
        LEVELS_DIR.mkdir(parents=True, exist_ok=True)
        p = LEVELS_DIR / f"{ticker.upper()}.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(out))
        os.replace(tmp, p)
    except Exception:
        pass


PRETTY = {"level_rejection": "Level rejection", "failed_break": "Failed break",
          "wall_rejection": "Wall rejection", "neg_gex_reversal": "Reversal",
          "disp_retrace_15m": "Displacement retrace (15m)", "disp_retrace_1h": "Displacement retrace (1h)"}


def _signal(r: dict) -> dict:
    def j(col):
        try:
            return json.loads(r.get(col) or "{}")
        except Exception:
            return {}
    plan, ck, ct = j("plan_json"), j("checklist_json"), j("contract_json")
    p0, pk = r.get("option_premium_at_fire"), r.get("option_premium_peak")
    return {
        "id": r["id"],
        "time": datetime.fromtimestamp(r["fired_at"], ET).strftime("%Y-%m-%d %H:%M"),
        "ticker": r["ticker"], "tag": r.get("signal_tag"), "direction": r["direction"],
        "setup": PRETTY.get(r["setup_type"], r["setup_type"].replace("_", " ")),
        "horizon": r.get("horizon"),
        "entry": plan.get("entry") or r.get("entry_spot"), "stop": plan.get("stop"),
        "stop_label": plan.get("stop_label"), "t1": plan.get("t1"), "t1_label": plan.get("t1_label"),
        "rr": plan.get("rr"),
        "checks": {k: bool(ck.get(k)) for k in ("pa", "regime", "location", "flow", "adr")},
        "contract": (ct.get("symbol") or "").replace("O:", "") or None,
        "delta": ct.get("delta"),
        "result": r.get("plan_result"), "r_close": r.get("plan_r_close"),
        "r_best": r.get("plan_r_max"), "r_worst": r.get("plan_r_min"),
        "option_peak_pct": round((pk / p0 - 1) * 100, 1) if (p0 and pk) else None,
    }


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None


def build_payload(days: int = 14) -> dict:
    from .snapshots import connect
    now = time.time()
    with connect() as c:
        rows = [dict(r) for r in c.execute(
            """SELECT * FROM alerts_log WHERE visibility='shown' AND fired_at >= ?
               ORDER BY fired_at DESC LIMIT 300""", (now - days * 86400,)).fetchall()]
        n_quiet = c.execute("SELECT COUNT(*) FROM alerts_log WHERE visibility='quiet' AND fired_at >= ?",
                            (now - days * 86400,)).fetchone()[0]
        hb = c.execute("SELECT last_beat FROM process_heartbeat WHERE process='collector'").fetchone()
    signals = [_signal(r) for r in rows]
    today = datetime.now(ET).strftime("%Y-%m-%d")

    def summ(items):
        res = [s for s in items if s["result"] and s["result"] != "open"]
        rs = [s["r_close"] for s in res if s["r_close"] is not None]
        opt = [s["option_peak_pct"] for s in items if s["option_peak_pct"] is not None]
        return {"n": len(items), "days": len({s["time"][:10] for s in items}), "resolved": len(res),
                "t1_pct": round(100 * sum(s["result"] == "t1" for s in res) / len(res)) if res else None,
                "stop_pct": round(100 * sum(s["result"] == "stop" for s in res) / len(res)) if res else None,
                "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
                "opt_win_pct": round(100 * sum(o >= 20 for o in opt) / len(opt)) if opt else None}

    by_tag = {}
    for s in signals:
        by_tag.setdefault(s["tag"] or "untagged", []).append(s)
    levels = []
    if LEVELS_DIR.exists():
        for p in sorted(LEVELS_DIR.glob("*.json")):
            try:
                d = json.loads(p.read_text())
                if now - d.get("ts", 0) < 3 * 86400:
                    levels.append(d)
            except Exception:
                pass
    return {
        "generated_at": now,
        "generated_et": datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S ET"),
        "collector_beat_age_s": round(now - hb["last_beat"], 1) if hb else None,
        "today": today,
        "signals_today": [s for s in signals if s["time"].startswith(today)],
        "signals_recent": signals,
        "performance": {"all": summ(signals), "by_tag": {k: summ(v) for k, v in by_tag.items()},
                        "quiet_collected": n_quiet, "window_days": days},
        "levels": levels,
        "premarket": _safe(premarket_export),
        "swing": _safe(swing_export),
        "moc": _safe(moc_export),
        "rules": {"show": "PA trigger + regime + location + flow (3/3), clean close beyond ADR in the trade "
                          "direction, plan R:R >= 3:1",
                  "adr": "ADR = 14-day average daily range; lines at today's open +/- ADR/2"},
    }


# ---------- Scanners + MOC for the public site (2026-12-01) ----------
import re as _re

_MONEY = _re.compile(r"\s*\(?\$?[-+]?[\d,]*\.?\d+\s*[MBK]\b(?:\s*(?:net\s*)?GEX)?\)?", _re.I)


def _clean(s: str) -> str:
    """Strip dollar / GEX size amounts from reason text (no raw vendor numbers on the site)."""
    return " ".join(_MONEY.sub("", str(s)).split())


def premarket_export() -> dict | None:
    """Opportunity scanner (the /premarket page): today's universe, hot adds, ranked candidates with
    the untapped-King read. Counts and distances only, no premium or GEX sizes."""
    from .snapshots import connect
    with connect() as c:
        r = c.execute("SELECT date_str, generated_at, scan_report_json, universe_size FROM daily_watchlist "
                      "ORDER BY date_str DESC LIMIT 1").fetchone()
    if not r or not r["scan_report_json"]:
        return None
    d = json.loads(r["scan_report_json"])
    cands = sorted(d.get("candidates") or [], key=lambda x: -(x.get("pm_score") or 0))[:30]
    rows = []
    for x in cands:
        rows.append({
            "ticker": x.get("ticker"), "score": x.get("pm_score"), "spot": x.get("spot_price"),
            "gap_pct": x.get("gap_pct"), "pm_vol_ratio": x.get("pm_volume_ratio"),
            "mega": x.get("overnight_mega"), "grenade": x.get("overnight_grenade"),
            "king": x.get("king_strike"), "king_dist_pct": x.get("king_distance_pct"),
            "king_untapped": x.get("king_unacquired"), "king_side": x.get("king_direction"),
            "regime": x.get("regime"),
            "reasons": [_clean(s) for s in (x.get("reasons") or [])][:5],
        })
    return {"date": r["date_str"],
            "generated_et": datetime.fromtimestamp(r["generated_at"], ET).strftime("%Y-%m-%d %H:%M ET"),
            "universe": r["universe_size"], "base": d.get("base_tickers") or [],
            "hot_adds": d.get("hot_adds") or [], "candidates": rows}


def swing_export() -> dict | None:
    """Swing scanner picks + the graded track record of past swing calls."""
    from .snapshots import connect
    with connect() as c:
        r = c.execute("SELECT date_str, generated_at, picks_json, universe_size FROM swing_watchlist "
                      "ORDER BY date_str DESC LIMIT 1").fetchone()
        rec = c.execute("SELECT setup, direction, outcome, COUNT(*) n FROM swing_outcomes "
                        "GROUP BY setup, direction, outcome").fetchall()
    if not r:
        return None
    picks = []
    for x in json.loads(r["picks_json"] or "[]"):
        if x.get("suppressed"):
            continue
        t = x.get("trade") or {}
        picks.append({
            "ticker": x.get("ticker"), "sector": x.get("sector"), "setup": x.get("setup"),
            "direction": x.get("direction"), "confidence": x.get("confidence"), "score": x.get("score"),
            "close": x.get("close"), "entry_low": x.get("entry_low"), "entry_high": x.get("entry_high"),
            "t1": x.get("target_1"), "t2": x.get("target_2"), "stop": x.get("stop"), "rr": x.get("rr"),
            "dte": x.get("ideal_dte"), "earnings": bool(x.get("earnings_in_window")),
            "action": t.get("action"), "strike": t.get("strike"), "hold": t.get("hold_horizon"),
            "reasons": [_clean(s) for s in (x.get("reasons") or [])][:5],
        })
    record: dict = {}
    for row in rec:
        k = f"{row['setup']} {row['direction']}"
        record.setdefault(k, {})[row["outcome"]] = row["n"]
    return {"date": r["date_str"],
            "generated_et": datetime.fromtimestamp(r["generated_at"], ET).strftime("%Y-%m-%d %H:%M ET"),
            "universe": r["universe_size"], "picks": picks, "record": record}


def moc_export() -> dict | None:
    """SPX market-on-close read: day move, close marks, tested stats and reads, published imbalance.
    No option quotes and no GEX sizes."""
    try:
        from . import moc
        s = moc.state()
    except Exception:
        return None
    keep = ("day", "now_et", "phase", "last_tick_et", "age_sec", "spx", "prior_close", "day_move_bps",
            "day_move_bps_1530", "marks", "calendar", "bucket", "typical_last10_pts", "reads", "imbalance",
            "stats_asof", "stats_sample", "stats_split", "history")
    out = {k: s.get(k) for k in keep if k in s}
    if isinstance(s.get("letf"), dict):
        out["letf"] = {"total_usd": s["letf"].get("total_usd"), "per_1pct_usd": s["letf"].get("per_1pct_usd"),
                       "asof": s["letf"].get("asof")}
    if isinstance(out.get("imbalance"), dict):
        out["imbalance"] = {k: v for k, v in out["imbalance"].items() if k != "raw"}
    return out
