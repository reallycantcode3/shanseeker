"""Sector ETF rotation board + the sector "tide" behind each swing pick (2026-12-15, Shan).

Per sector ETF, once a day (swing scan, 16:15 ET) and on demand:
  flow    Bullflow netPremiumSeries over the last 5 sessions: net call premium minus net put
          premium per day (prints >= $10k / 75 lots only — Bullflow's floor). lean = 5d net /
          5d gross, so XLK and XLB compare on one -1..+1 scale.
  RS      ETF return minus SPY return, 5d and 20d (InsightSentry daily bars).
  trend   20/50/200 MA stack from the same bars.
  tide    3 votes (flow lean, RS 20d, trend). bullish = >=2 bull votes and no bear vote;
          bearish mirrored; otherwise mixed.

Each swing pick gets its sector ETF's tide and whether the pick is WITH or AGAINST it.
This is shown and recorded, NOT added to the score: no evidence yet that the tide helps
(most filters we tested in Nov-Dec failed out of sample). swing_outcomes can grade
with-tide vs against-tide picks once enough resolve.

Run now:  python -m lib.etf_rotation          (computes + stores today's rows, prints the board)
"""
from __future__ import annotations

import json
import logging
import math
import time
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

import requests

from .config import BULLFLOW_API_KEY, BULLFLOW_BASE
from .snapshots import connect

log = logging.getLogger("etf_rotation")
ET = ZoneInfo("America/New_York")

SECTOR_ETFS = {
    "XLK": "Tech", "SMH": "Semis", "XLC": "Comm/Media", "XLY": "Discretionary",
    "XLP": "Staples", "XLF": "Financials", "KRE": "Regional banks", "XLV": "Healthcare",
    "XBI": "Biotech", "XLE": "Energy", "XLI": "Industrials", "XLB": "Materials",
    "XLU": "Utilities", "XLRE": "Real estate",
}

# Stock -> sector ETF. Explicit overrides first, then the swing universe's coarse sector tag.
_OVERRIDE = {
    **{t: "XLC" for t in ("GOOGL", "META", "NFLX", "DIS", "ROKU", "PINS", "SNAP", "SPOT",
                          "RBLX", "RDDT", "ZM")},
    **{t: "XLP" for t in ("COST", "WMT", "PG", "KO", "PEP", "TGT", "DLTR")},
    **{t: "XBI" for t in ("MRNA", "CRSP")},
    **{t: "XLB" for t in ("X", "CLF", "NUE", "FCX", "BHP", "RIO")},
    **{t: "XLY" for t in ("F", "GM", "RIVN", "LCID", "AMZN", "TSLA", "CCL", "NCLH", "MAR", "WYNN")},
    **{t: "XLI" for t in ("UAL", "DAL", "AAL", "LUV")},
}
_BY_SECTOR = {"Tech": "XLK", "Semis": "SMH", "Consumer": "XLY", "Financials": "XLF",
              "Healthcare": "XLV", "Energy": "XLE", "Industrials": "XLI", "Travel": "XLY",
              "Power": "XLU"}

LEAN_MIN = 0.15      # |flow lean| needed for a flow vote
RS_MIN = 1.0         # |RS 20d| in % needed for an RS vote
MIN_GROSS = 2e6      # 5d gross premium below this = too thin for a flow vote (XLY $0.3M showed lean +1.00)

SCHEMA = """CREATE TABLE IF NOT EXISTS etf_rotation (
    date_str TEXT NOT NULL, etf TEXT NOT NULL, computed_at REAL,
    flow_1d REAL, flow_5d REAL, gross_5d REAL, flow_lean REAL,
    rs_5d REAL, rs_20d REAL, trend TEXT, tide TEXT, votes TEXT, daily_json TEXT,
    PRIMARY KEY (date_str, etf))"""


def etf_for(ticker: str) -> Optional[str]:
    """Sector ETF for a stock, None for ETFs themselves, crypto/spec, index and unknowns."""
    t = (ticker or "").upper()
    if t in SECTOR_ETFS:
        return None
    if t in _OVERRIDE:
        return _OVERRIDE[t]
    from .swing_universe import sector_for
    return _BY_SECTOR.get(sector_for(t))


# ---------------------------------------------------------------- inputs

def _sessions_back(n: int, today: datetime) -> str:
    d, k = today.date(), 0
    while k < n:
        d -= timedelta(days=1)
        if d.weekday() < 5:
            k += 1
    return d.isoformat()


def daily_net_flow(etf: str, today: Optional[datetime] = None) -> dict[str, tuple[float, float]]:
    """{YYYY-MM-DD: (net_flow, gross)} for the last ~5 sessions. net = calls net - puts net.
    The series is cumulative over the requested range, so each day = its last point minus the
    previous day's last point."""
    today = today or datetime.now(ET)
    r = requests.get(f"{BULLFLOW_BASE}/v1/data/netPremiumSeries", timeout=40,
                     headers={"X-API-Key": BULLFLOW_API_KEY},
                     params={"ticker": etf, "period": "1D", "sweeps_only": "false",
                             "from": _sessions_back(4, today), "to": today.date().isoformat()})
    r.raise_for_status()
    pts = (r.json() or {}).get("points") or []
    last: dict[str, tuple[float, float]] = {}
    for p in pts:
        ts = p.get("timestamp") or 0
        ts = ts / 1000 if ts > 1e12 else ts
        d = datetime.fromtimestamp(ts, ET).date().isoformat()
        last[d] = (float(p.get("callsNetPremium") or 0), float(p.get("putsNetPremium") or 0))
    out, prev = {}, (0.0, 0.0)
    for d in sorted(last):
        c, pu = last[d]
        dc, dp = c - prev[0], pu - prev[1]
        out[d] = (dc - dp, abs(dc) + abs(dp))
        prev = (c, pu)
    return out


def _ret(bars, n: int) -> Optional[float]:
    if len(bars) <= n or not bars[-1 - n].c:
        return None
    return (bars[-1].c / bars[-1 - n].c - 1) * 100


# ---------------------------------------------------------------- tide

def tide_from(flow_lean: Optional[float], rs_20d: Optional[float], trend: Optional[str],
              gross_5d: Optional[float] = None) -> tuple[str, list[str]]:
    votes = []
    thin = gross_5d is not None and gross_5d < MIN_GROSS
    if flow_lean is not None and math.isfinite(flow_lean) and not thin:
        if flow_lean >= LEAN_MIN:
            votes.append("flow+")
        elif flow_lean <= -LEAN_MIN:
            votes.append("flow-")
    if rs_20d is not None and math.isfinite(rs_20d):
        if rs_20d >= RS_MIN:
            votes.append("rs+")
        elif rs_20d <= -RS_MIN:
            votes.append("rs-")
    if trend == "bullish":
        votes.append("trend+")
    elif trend == "bearish":
        votes.append("trend-")
    bull = sum(v.endswith("+") for v in votes)
    bear = sum(v.endswith("-") for v in votes)
    if bull >= 2 and bear == 0:
        return "bullish", votes
    if bear >= 2 and bull == 0:
        return "bearish", votes
    return "mixed", votes


def compute(today: Optional[datetime] = None) -> list[dict]:
    """One row per sector ETF. Missing inputs leave fields None; never raises for one ETF."""
    from .daily_chart import DailyChartCache
    today = today or datetime.now(ET)
    cache = DailyChartCache()
    spy = cache.get_chart("SPY")
    spy_bars = spy.bars if spy and not spy.error else []
    rows = []
    for etf in SECTOR_ETFS:
        row = {"etf": etf, "name": SECTOR_ETFS[etf], "flow_1d": None, "flow_5d": None,
               "gross_5d": None, "flow_lean": None, "rs_5d": None, "rs_20d": None,
               "trend": None, "daily": {}}
        try:
            daily = daily_net_flow(etf, today)
            if daily:
                days = sorted(daily)[-5:]
                row["daily"] = {d: daily[d] for d in days}
                row["flow_1d"] = daily[days[-1]][0]
                row["flow_5d"] = sum(daily[d][0] for d in days)
                row["gross_5d"] = sum(daily[d][1] for d in days)
                if row["gross_5d"]:
                    row["flow_lean"] = row["flow_5d"] / row["gross_5d"]
        except Exception as e:
            log.warning("[rotation] %s flow failed: %s", etf, e)
        try:
            dc = cache.get_chart(etf)
            if dc and dc.bars and not dc.error:
                row["trend"] = dc.ma_stack
                for n in (5, 20):
                    a, b = _ret(dc.bars, n), _ret(spy_bars, n)
                    row[f"rs_{n}d"] = (a - b) if a is not None and b is not None else None
        except Exception as e:
            log.warning("[rotation] %s bars failed: %s", etf, e)
        row["tide"], row["votes"] = tide_from(row["flow_lean"], row["rs_20d"], row["trend"], row["gross_5d"])
        rows.append(row)
        time.sleep(1.1)   # Bullflow REST: 60/min per endpoint, shared with the lanes
    return rows


def store(rows: list[dict], date_str: str) -> None:
    with connect() as c:
        c.execute(SCHEMA)
        for r in rows:
            c.execute(
                "INSERT OR REPLACE INTO etf_rotation VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (date_str, r["etf"], time.time(), r["flow_1d"], r["flow_5d"], r["gross_5d"],
                 r["flow_lean"], r["rs_5d"], r["rs_20d"], r["trend"], r["tide"],
                 json.dumps(r["votes"]), json.dumps(r["daily"])))


def compute_and_store(today: Optional[datetime] = None) -> list[dict]:
    today = today or datetime.now(ET)
    rows = compute(today)
    store(rows, today.date().isoformat())
    return rows


# ---------------------------------------------------------------- read side

def latest_board() -> dict:
    """Latest stored board + the previous stored day (for 'changed since')."""
    try:
        with connect() as c:
            c.execute(SCHEMA)
            dates = [r[0] for r in c.execute(
                "SELECT DISTINCT date_str FROM etf_rotation ORDER BY date_str DESC LIMIT 2")]
            if not dates:
                return {"date": None, "rows": []}
            def _day(d):
                return {r["etf"]: dict(r) for r in c.execute(
                    "SELECT * FROM etf_rotation WHERE date_str=?", (d,))}
            cur = _day(dates[0])
            prev = _day(dates[1]) if len(dates) > 1 else {}
    except Exception as e:
        log.warning("[rotation] read failed: %s", e)
        return {"date": None, "rows": []}
    rows = []
    for etf, r in cur.items():
        p = prev.get(etf) or {}
        r["name"] = SECTOR_ETFS.get(etf, etf)
        r["votes"] = json.loads(r.get("votes") or "[]")
        r["prev_tide"] = p.get("tide")
        r["lean_change"] = ((r["flow_lean"] - p["flow_lean"])
                            if r.get("flow_lean") is not None and p.get("flow_lean") is not None else None)
        rows.append(r)
    rows.sort(key=lambda r: -(_rank(r)))
    return {"date": dates[0], "prev_date": dates[1] if len(dates) > 1 else None, "rows": rows}


def _rank(r: dict) -> float:
    """Sort key: flow lean (weight 2) + RS 20d in % / 5, clipped. Strongest inflow first."""
    lean = r.get("flow_lean") or 0.0
    rs = max(-5.0, min(5.0, r.get("rs_20d") or 0.0)) / 5
    return 2 * lean + rs


def annotate(picks: list[dict], board: Optional[dict] = None) -> list[dict]:
    """Add sector_etf / etf_tide / etf_align ('with' | 'against' | 'mixed') / etf_lean to each pick."""
    board = board or latest_board()
    by = {r["etf"]: r for r in board.get("rows") or []}
    for p in picks:
        etf = etf_for(p.get("ticker", ""))
        r = by.get(etf) if etf else None
        p["sector_etf"] = etf
        p["etf_tide"] = r.get("tide") if r else None
        p["etf_lean"] = r.get("flow_lean") if r else None
        p["etf_date"] = board.get("date") if r else None
        d, t = p.get("direction"), p["etf_tide"]
        if not t or not d:
            p["etf_align"] = None
        elif t == "mixed":
            p["etf_align"] = "mixed"
        else:
            p["etf_align"] = "with" if t == d else "against"
    return picks


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    rows = compute_and_store()
    for r in sorted(rows, key=lambda r: -_rank(r)):
        f = lambda v, s="{:+.2f}": "—" if v is None else s.format(v)
        print(f"{r['etf']:5} {r['name']:15} tide {r['tide']:8} lean {f(r['flow_lean'])} "
              f"5d ${f(r['flow_5d'] and r['flow_5d']/1e6, '{:+.1f}')}M "
              f"RS20 {f(r['rs_20d'], '{:+.1f}')}% trend {r['trend']} votes {r['votes']}")
