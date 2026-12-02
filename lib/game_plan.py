"""Game plan cards (2026-12-02, Shan): a short, mechanical plan per top name.

    SPY
    Double bottom on the 15m. Confirmed. Above 739.78 is the trigger.
    Bigger picture: swept yesterday's low on the 1H, above 733.44.
    above 741.23 -> 742.56 -> 750.00
    below 740.24 -> 737.33 -> 736.50

  1. 15m pattern   - pivots on 15m bars (resampled from the 5m extended bars the
                     chart read already pulls). Bullish: double bottom, inverse
                     head and shoulders, bull flag. Bearish mirrors: double top,
                     head and shoulders, bear flag. Status Forming / Confirmed,
                     a trigger (neckline / flag edge), an invalidation and a
                     measured-move target.
  2. 1H picture    - the most important level event on 1H candles: last week's
                     high/low broken, yesterday's high/low swept (wick through,
                     close back) or held, premarket high/low swept. Names the
                     level that has to hold.
  3. Ladders       - the 3 nearest levels above and below spot from the Levels v2
                     set (King / Ceiling / Floor / Gatekeepers, PDH/PDL, PMH/PML,
                     ADR, VWAP), last week's high/low, the pattern's trigger and
                     target, and round numbers. Levels within 4 bps merge.

Honesty: these are mechanical chart reads, not a tested edge. Every plan is
logged (game_plans table) the first time it appears and whenever the pattern,
status or trigger changes, so it can be graded later. Nothing here trades.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

log = logging.getLogger("game_plan")
ET = ZoneInfo("America/New_York")

INDEXES = ["SPY", "QQQ"]
TOP_N = 6                 # scanner names after the indexes
CACHE_S = 300
PIVOT_K = 2               # bars each side for a pivot
LOOKBACK_15 = 52          # ~2 sessions of extended 15m bars
RECENT_15 = 16            # pattern's last point must be within the last 4 hours of bars
MERGE_BPS = 4
MIN_HEIGHT_PCT = 0.15     # pattern height (neckline to low) at least this % of price
MIN_POLE_PCT = 0.30       # flag pole at least this % of price


@dataclass
class B:                  # minimal bar (also used mirrored for bearish patterns)
    t: datetime
    o: float
    h: float
    l: float
    c: float


# ---------------------------------------------------------------- bars

def resample(bars, minutes: int) -> list[B]:
    out: list[B] = []
    key = None
    for b in bars:
        t = b.t
        k = (t.date(), (t.hour * 60 + t.minute) // minutes)
        if k != key:
            start = t.replace(minute=(k[1] * minutes) % 60, hour=(k[1] * minutes) // 60, second=0, microsecond=0)
            out.append(B(start, b.o, b.h, b.l, b.c))
            key = k
        else:
            x = out[-1]
            x.h, x.l, x.c = max(x.h, b.h), min(x.l, b.l), b.c
    return out


def _mirror(bars: list[B]) -> list[B]:
    return [B(b.t, -b.o, -b.l, -b.h, -b.c) for b in bars]


def _atr(bars: list[B], n: int = 20) -> float:
    xs = [b.h - b.l for b in bars[-n:]]
    return sum(xs) / len(xs) if xs else 0.0


def pivots(bars: list[B], k: int = PIVOT_K) -> tuple[list[int], list[int]]:
    hi, lo = [], []
    for i in range(k, len(bars) - k):
        win = bars[i - k:i + k + 1]
        if bars[i].h == max(b.h for b in win) and bars[i].h > max(b.h for b in bars[i - k:i]):
            hi.append(i)
        if bars[i].l == min(b.l for b in win) and bars[i].l < min(b.l for b in bars[i - k:i]):
            lo.append(i)
    return hi, lo


# ---------------------------------------------------------------- 15m patterns (bullish form)

def _double_bottom(bars, hi, lo, atr, tol):
    n = len(bars)
    for j in range(len(lo) - 1, 0, -1):
        i2 = lo[j]
        if n - 1 - i2 > RECENT_15:
            return None
        for i1 in reversed(lo[:j]):
            if i2 - i1 < 4:
                continue
            l1, l2 = bars[i1].l, bars[i2].l
            if abs(l1 - l2) > tol:
                continue
            neck = max(b.h for b in bars[i1:i2 + 1])
            base = min(l1, l2)
            if neck - max(l1, l2) < max(1.0 * atr, abs(neck) * MIN_HEIGHT_PCT / 100):
                continue
            if any(b.c < base - tol for b in bars[i2 + 1:]):
                continue          # broke the lows after the second bottom: no pattern
            return {"name": "Double bottom", "anchor": i2, "trigger": neck, "invalid": base,
                    "target": neck + (neck - base)}
    return None


def _inverse_hs(bars, hi, lo, atr, tol):
    n = len(bars)
    for j in range(len(lo) - 1, 1, -1):
        c = lo[j]
        if n - 1 - c > RECENT_15:
            return None
        b_, a_ = lo[j - 1], lo[j - 2]
        A, Bh, C = bars[a_].l, bars[b_].l, bars[c].l
        if not (Bh < min(A, C) - 0.5 * atr and abs(A - C) <= 1.5 * tol):
            continue
        neck = max(max(x.h for x in bars[a_:b_ + 1]), max(x.h for x in bars[b_:c + 1]))
        if neck - Bh < abs(neck) * MIN_HEIGHT_PCT / 100:
            continue
        if any(x.c < Bh for x in bars[c + 1:]):
            continue
        return {"name": "Inverse head and shoulders", "anchor": c, "trigger": neck, "invalid": Bh,
                "target": neck + (neck - Bh)}
    return None


def _bull_flag(bars, hi, lo, atr, tol):
    n = len(bars)
    if n < 10 or atr <= 0:
        return None
    # pole top = highest high of the last 12 bars, at least 2 bars old
    win = range(max(0, n - 12), n - 2)
    if not win:
        return None
    top = max(win, key=lambda i: bars[i].h)
    bot = min(range(max(0, top - 6), top + 1), key=lambda i: bars[i].l)
    pole = bars[top].h - bars[bot].l
    if pole < max(2.0 * atr, abs(bars[top].h) * MIN_POLE_PCT / 100) or top - bot < 1:
        return None
    flag = bars[top + 1:]
    if len(flag) < 2:
        return None
    if min(b.l for b in flag) < bars[top].h - 0.5 * pole:
        return None               # retraced more than half the pole: not a flag
    edge = max(b.h for b in flag[:-1]) if len(flag) > 2 else bars[top].h
    edge = min(edge, bars[top].h)
    return {"name": "Bull flag", "anchor": n - 1, "trigger": edge, "invalid": min(b.l for b in flag),
            "target": edge + pole}


def find_pattern(b15: list[B]) -> Optional[dict]:
    """Most recent clean pattern, bullish or bearish, or None."""
    bars = b15[-LOOKBACK_15:]
    if len(bars) < 12:
        return None
    atr = _atr(bars)
    spot = bars[-1].c
    tol = max(0.35 * atr, abs(spot) * 0.0008)
    found = []
    for bias, bb in (("bull", bars), ("bear", _mirror(bars))):
        hi, lo = pivots(bb)
        for fn in (_inverse_hs, _double_bottom, _bull_flag):
            p = fn(bb, hi, lo, atr, tol)
            if p:
                last = bb[-1].c
                p["status"] = "Confirmed" if last > p["trigger"] else "Forming"
                if bias == "bear":
                    p = {**p, "trigger": -p["trigger"], "invalid": -p["invalid"], "target": -p["target"],
                         "name": {"Double bottom": "Double top", "Inverse head and shoulders": "Head and shoulders",
                                  "Bull flag": "Bear flag"}[p["name"]]}
                p["bias"] = bias
                found.append(p)
    if not found:
        return None
    # prefer the most recent anchor; on a tie prefer confirmed, then H&S > double > flag
    rank = {"Inverse head and shoulders": 0, "Head and shoulders": 0, "Double bottom": 1, "Double top": 1}
    found.sort(key=lambda p: (-p["anchor"], p["status"] != "Confirmed", rank.get(p["name"], 2)))
    return found[0]


# ---------------------------------------------------------------- 1H picture

def _prior_week(daily, today) -> tuple[Optional[float], Optional[float]]:
    monday = today - timedelta(days=today.weekday())
    wk = [b for b in daily if monday - timedelta(days=7) <= b.t.date() < monday]
    return (max(b.h for b in wk), min(b.l for b in wk)) if wk else (None, None)


def bigger_picture(spot: float, chart, h1_today: list[B], pwh, pwl) -> dict:
    pdh, pdl = getattr(chart, "pdh", None), getattr(chart, "pdl", None)
    pmh, pml = getattr(chart, "pmh", None), getattr(chart, "pml", None)

    def swept_low(lvl):
        return lvl and any(b.l < lvl and b.c > lvl for b in h1_today) and spot > lvl

    def swept_high(lvl):
        return lvl and any(b.h > lvl and b.c < lvl for b in h1_today) and spot < lvl

    if pwh and spot > pwh:
        return {"text": "broke last week's high on the 1H", "side": "above", "level": pwh, "bias": "bull"}
    if pwl and spot < pwl:
        return {"text": "lost last week's low on the 1H", "side": "below", "level": pwl, "bias": "bear"}
    if swept_low(pdl):
        return {"text": "swept yesterday's low on the 1H", "side": "above", "level": pdl, "bias": "bull"}
    if swept_high(pdh):
        return {"text": "swept yesterday's high on the 1H", "side": "below", "level": pdh, "bias": "bear"}
    if pdh and spot > pdh:
        return {"text": "above yesterday's high on the 1H", "side": "above", "level": pdh, "bias": "bull"}
    if pdl and spot < pdl:
        return {"text": "below yesterday's low on the 1H", "side": "below", "level": pdl, "bias": "bear"}
    if swept_low(pml):
        return {"text": "swept premarket low on the 1H", "side": "above", "level": pml, "bias": "bull"}
    if swept_high(pmh):
        return {"text": "swept premarket high on the 1H", "side": "below", "level": pmh, "bias": "bear"}
    if pdh and pdl:
        return {"text": f"inside yesterday's range {pdl:.2f}-{pdh:.2f} on the 1H", "side": None, "level": None,
                "bias": "neutral"}
    return {"text": "no clear 1H level event", "side": None, "level": None, "bias": "neutral"}


# ---------------------------------------------------------------- ladders

def _round_step(spot: float) -> float:
    return 5.0 if spot >= 200 else 1.0 if spot >= 20 else 0.5


def ladders(spot: float, named: list[tuple[float, str]], n: int = 3) -> tuple[list[dict], list[dict]]:
    step = _round_step(spot)
    cands = [(p, lbl) for p, lbl in named if p and p > 0]
    base = round(spot / step) * step
    cands += [(base + k * step, "round") for k in range(-6, 7)]
    cands.sort()
    merged: list[list] = []
    for p, lbl in cands:
        if merged and abs(p - merged[-1][0]) / spot * 1e4 <= MERGE_BPS:
            if lbl != "round" and merged[-1][1] == "round":
                merged[-1] = [p, lbl]                    # a named level wins over a round number
            elif lbl != "round" and lbl not in merged[-1][1]:
                merged[-1][1] += " + " + lbl
        else:
            merged.append([p, lbl])
    gap = spot * 0.0005
    above = [{"price": round(p, 2), "label": l} for p, l in merged if p > spot + gap][:n]
    below = [{"price": round(p, 2), "label": l} for p, l in reversed(merged) if p < spot - gap][:n]
    return above, below


# ---------------------------------------------------------------- one ticker

def plan_for(ticker: str) -> Optional[dict]:
    from . import chart_analyzer as ca
    chart = ca.analyze_chart(ticker)
    raw = ca._LAST_BARS.get(ticker.upper())
    if chart is None or not raw:
        return None
    _, m5, daily = raw
    spot = float(m5[-1].c)
    today = datetime.now(ET).date()
    b15 = resample(m5, 15)
    h1_today = [b for b in resample(m5, 60) if b.t.date() == today]
    pwh, pwl = _prior_week(daily, today)

    pat = find_pattern(b15)
    pic = bigger_picture(spot, chart, h1_today, pwh, pwl)

    named: list[tuple[float, str]] = []
    try:
        from .snapshots import snapshot_at_or_before
        from .weekly_filter import filter_to_weekly
        from .analyzer import analyze
        from .key_levels import build_key_levels
        snap = snapshot_at_or_before(ticker, time.time())
        if snap is not None and time.time() - _snap_ts(snap) < 3 * 3600:
            a = analyze(filter_to_weekly(snap))
            if a and a.spot_price > 0:
                for lv in build_key_levels(a, chart, max_levels=30):
                    named.append((float(lv.price), lv.sources or lv.name))
    except Exception as e:
        log.debug("levels %s: %s", ticker, e)
    for p, lbl in ((pwh, "last week H"), (pwl, "last week L"), (chart.pdh, "PDH"), (chart.pdl, "PDL"),
                   (chart.pmh, "PMH"), (chart.pml, "PML")):
        if p:
            named.append((float(p), lbl))
    if pat:
        named.append((pat["trigger"], "trigger"))
        named.append((pat["target"], "measured move"))
    above, below = ladders(spot, named)

    if pat:
        word = "Above" if pat["bias"] == "bull" else "Below"
        line = f"{pat['name']} on the 15m. {pat['status']}. {word} {pat['trigger']:.2f} is the trigger."
    else:
        r = b15[-8:]
        line = (f"No clean 15m pattern. Range {min(b.l for b in r):.2f}-{max(b.h for b in r):.2f} "
                f"over the last 2 hours.") if r else "No 15m bars yet."
    big = f"Bigger picture: {pic['text']}" + (f", {pic['side']} {pic['level']:.2f}." if pic.get("level") else ".")
    return {"ticker": ticker.upper(), "spot": round(spot, 2), "as_of": m5[-1].t.strftime("%H:%M"),
            "line": line, "big": big, "pattern": pat, "picture": pic, "above": above, "below": below,
            "agree": bool(pat and pat["bias"] == pic["bias"])}


def _snap_ts(snap) -> float:
    try:
        return datetime.fromisoformat(str(snap.as_of).replace("Z", "+00:00")).timestamp()
    except Exception:
        return time.time()


# ---------------------------------------------------------------- top names + cache + log

def top_names() -> list[str]:
    names = list(INDEXES)
    try:
        from .premarket_scanner import latest_scan_report
        rep = latest_scan_report() or {}
        for r in sorted(rep.get("report") or [], key=lambda x: -(x.get("pm_score") or 0)):
            t = (r.get("ticker") or "").upper()
            if t and t not in names:
                names.append(t)
            if len(names) >= len(INDEXES) + TOP_N:
                break
    except Exception as e:
        log.debug("top names: %s", e)
    return names


_LOCK = threading.Lock()
_CACHE: dict = {"ts": 0.0, "data": None}
_LAST_GOOD: dict[str, dict] = {}


def _log_plans(plans: list[dict]) -> None:
    """Keep every distinct plan (first of the day + each pattern/status/trigger change) for grading."""
    try:
        from .snapshots import connect
        day = datetime.now(ET).strftime("%Y-%m-%d")
        with connect() as c:
            c.execute("""CREATE TABLE IF NOT EXISTS game_plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT, date_str TEXT, ticker TEXT, built_at REAL,
                sig TEXT, spot REAL, plan_json TEXT)""")
            for p in plans:
                pat = p.get("pattern") or {}
                sig = f"{pat.get('name')}|{pat.get('status')}|{round(pat.get('trigger') or 0, 2)}|{p['picture'].get('text')}"
                last = c.execute("SELECT sig FROM game_plans WHERE date_str=? AND ticker=? ORDER BY id DESC LIMIT 1",
                                 (day, p["ticker"])).fetchone()
                if not last or last[0] != sig:
                    c.execute("INSERT INTO game_plans (date_str, ticker, built_at, sig, spot, plan_json) VALUES (?,?,?,?,?,?)",
                              (day, p["ticker"], time.time(), sig, p["spot"], json.dumps(p, default=str)))
    except Exception as e:
        log.debug("game plan log failed: %s", e)


def build(force: bool = False) -> dict:
    with _LOCK:
        if not force and _CACHE["data"] and time.time() - _CACHE["ts"] < CACHE_S:
            return _CACHE["data"]
    from concurrent.futures import ThreadPoolExecutor
    names = top_names()

    def one(t):
        try:
            return plan_for(t)
        except Exception as e:
            log.warning("game plan %s failed: %s", t, e)
            return None
    with ThreadPoolExecutor(max_workers=4) as ex:
        got = list(ex.map(one, names))
    plans = []
    for t, p in zip(names, got):
        if p:
            _LAST_GOOD[t] = p
            plans.append(p)
        elif t in _LAST_GOOD:            # bars refused (InsightSentry 429): keep the last plan, marked stale
            plans.append({**_LAST_GOOD[t], "stale": True})
    data = {"built_et": datetime.now(ET).strftime("%H:%M ET"), "names": names, "plans": plans,
            "note": "Mechanical chart reads, not a tested edge. OI/flow not included."}
    _log_plans(plans)
    with _LOCK:
        _CACHE.update(ts=time.time(), data=data)
    return data
