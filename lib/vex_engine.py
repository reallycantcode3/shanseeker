"""VEX (vanna exposure) engine: pure math, no I/O (2026-12-16, PREREG_VEX_1215).

Design: Strategy Review/VEX_ENGINE_1215/DESIGN.md + seat_quant.md. Prereg: PREREG_VEX_1215.md (frozen).
Everything here is DISPLAY / RECORD ONLY. Nothing feeds the swing score, rank or alerts until the verdict
(first look 2027-04-15). Wording: "VEX node", never "magnet" or "target".

Bullflow netvex facts (checked 12-15):
  vex = vanna x OI x 100 x spot, per +1 IV point, in $ of stock delta. Holder-signed (calls and puts share a sign
  pattern), so net_vex = call + put is NOT dealer vanna. We store 4 moneyness buckets so any dealer convention can
  be rebuilt later without a re-pull. Display convention: ETFs/indices A = C - P (same as netgex); single stocks
  B = -(C + P). That choice is an assumption, not a measurement.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timedelta
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

ENGINE_VER = 1
ET = ZoneInfo("America/New_York")

WIN_LO, WIN_HI = 7, 45           # swing window, calendar DTE
BAND_SIGMA = 0.25                # strike band width in sigma
NODE_MIN_SIGMA, NODE_MAX_SIGMA = 0.5, 2.0
NODE_MIN_SHARE = 0.08            # band must hold >= 8% of window gross |VEX|
NODE_MIN_NP = 0.003              # band dealer $ x typical IV move >= 0.3% of ADV$
IV_MOVE_FRAC = 0.10              # "typical IV move" = 10% of the ticker's own vol, in points
K_EM_LIMIT = 2.0                 # prereg K: strikes within +/- 2 EM

INDEX_LIKE = {"SPY", "QQQ", "IWM", "DIA", "SPX", "NDX", "RUT", "XSP", "TLT", "GLD", "SLV", "GDX", "USO",
              "ARKK", "SMH", "SOXX", "XBI", "IBB", "KRE", "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP",
              "XLU", "XLB", "XLRE", "XLC", "UVXY", "EEM", "FXI", "HYG", "KWEB", "XOP", "XRT"}


# ---------------------------------------------------------------- dates

def session_date(as_of: Optional[str], now: Optional[datetime] = None) -> date:
    """Trading session the board belongs to, in ET. Before 09:30 ET (or on a weekend) it is the previous
    weekday's session. Fixes the UTC bug in vanna_confluence._filter_vex_0_7 (after 19:00 ET = 'tomorrow')."""
    if as_of:
        try:
            dt = datetime.fromisoformat(as_of.replace("Z", "+00:00")).astimezone(ET)
        except ValueError:
            dt = (now or datetime.now(ET)).astimezone(ET)
    else:
        dt = (now or datetime.now(ET)).astimezone(ET)
    d = dt.date()
    if dt.hour * 60 + dt.minute < 9 * 60 + 30:
        d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _exp_date(e) -> Optional[date]:
    s = str(e).replace("-", "")
    try:
        return date(int(s[:4]), int(s[4:6]), int(s[6:8]))
    except (ValueError, IndexError):
        return None


# ---------------------------------------------------------------- rows

def clean_rows(raw_strikes: Iterable[dict], session: date) -> list[tuple[int, float, float, float]]:
    """[(dte, strike, call_vex, put_vex)] with expired rows (exp <= session) dropped."""
    out = []
    for r in raw_strikes or []:
        ed = _exp_date(r.get("expiration"))
        if ed is None or ed <= session:
            continue
        try:
            k = float(r["strike"])
            c = float(r.get("call_vex") or 0.0)
            p = float(r.get("put_vex") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(k) and math.isfinite(c) and math.isfinite(p)):
            continue
        out.append(((ed - session).days, k, c, p))
    return out


def window(rows, lo: int, hi: int):
    return [r for r in rows if lo <= r[0] <= hi]


def is_index_like(ticker: str) -> bool:
    return ticker.upper() in INDEX_LIKE


def dealer_value(ticker: str, call: float, put: float) -> float:
    """Dealer $ flow per -1 IV point under the display convention (+ = dealers buy if IV falls)."""
    return (call - put) if is_index_like(ticker) else -(call + put)


# ---------------------------------------------------------------- aggregates

def summarize(ticker: str, raw: dict, vol: Optional[float], adv_usd: Optional[float],
              now: Optional[datetime] = None) -> dict:
    """One ticker's board -> the row stored in vex_daily (minus run bookkeeping).

    vol: annualized volatility as a fraction (ATM IV if known, else 20d realized vol). adv_usd: 20d avg $ volume.
    """
    ses = session_date(raw.get("as_of"), now)
    spot = float(raw.get("spot_price") or 0.0)
    rows = clean_rows(raw.get("strikes") or [], ses)
    out = {"ticker": ticker.upper(), "date_str": ses.isoformat(), "as_of": raw.get("as_of"), "spot": spot,
           "n_rows": len(rows), "n_exp": len({r[0] for r in rows}), "vol": vol, "adv_usd": adv_usd,
           "convention": "A" if is_index_like(ticker) else "B", "engine_ver": ENGINE_VER}
    for name, lo, hi in (("d1_6", 1, 6), ("d7_45", WIN_LO, WIN_HI), ("d46_plus", 46, 10_000)):
        w = window(rows, lo, hi)
        out[f"call_{name}"] = sum(r[2] for r in w)
        out[f"put_{name}"] = sum(r[3] for r in w)
        out[f"gross_{name}"] = sum(abs(r[2]) + abs(r[3]) for r in w)
    w = window(rows, WIN_LO, WIN_HI)
    out.update(buckets(w, spot))
    # existing 0-7 posture (C+P), now with history
    p07 = window(rows, 0, 7)
    net07 = sum(r[2] + r[3] for r in p07)
    out["net_vex_0_7"] = net07
    out["posture_0_7"] = ("long_vanna" if net07 > 0 else "short_vanna") if p07 else None

    flow = dealer_value(ticker, out["call_d7_45"], out["put_d7_45"])
    out["dealer_flow"] = flow
    iv_pts = vol * 100 if vol and math.isfinite(vol) and vol > 0 else None
    d_iv = IV_MOVE_FRAC * iv_pts if iv_pts else None
    out["vp"] = (flow * d_iv / adv_usd) if (d_iv and adv_usd and adv_usd > 0) else None

    t_w = _weighted_dte(w)
    sig = (vol * math.sqrt(t_w / 365.0)) if (vol and t_w) else None      # fractional 1-sigma move to window
    out["sigma_frac"] = sig
    out["nodes"] = nodes(ticker, w, spot, sig, out["gross_d7_45"], d_iv, adv_usd) if sig else []
    best = next((n for n in out["nodes"] if n["eligible"]), None)
    out["node_strike"] = best["strike"] if best else None
    out["node_sigma"] = best["sigma_dist"] if best else None
    out["node_share"] = best["share"] if best else None
    out["node_np"] = best["np"] if best else None
    k, k_em = prereg_k(w, spot, sig)
    out["k_prereg"], out["k_em_dist"] = k, k_em
    out["status"] = "ok" if w else "empty"
    return out


def buckets(w, spot: float) -> dict:
    b = {"c_above": 0.0, "c_below": 0.0, "p_above": 0.0, "p_below": 0.0}
    for _, k, c, p in w:
        side = "above" if k >= spot else "below"
        b[f"c_{side}"] += c
        b[f"p_{side}"] += p
    return b


def _weighted_dte(w) -> Optional[float]:
    tot = sum(abs(r[2]) + abs(r[3]) for r in w)
    if not tot:
        return None
    return sum(r[0] * (abs(r[2]) + abs(r[3])) for r in w) / tot


def nodes(ticker: str, w, spot: float, sig: float, gross: float, d_iv: Optional[float],
          adv_usd: Optional[float], top: int = 10) -> list[dict]:
    """Top bands (0.25 sigma wide) by |dealer VEX|. eligible = 0.5-2 sigma from spot, >= 8% share, >= 0.3% ADV."""
    if not (spot > 0 and sig and sig > 0 and gross):
        return []
    width = BAND_SIGMA * sig
    bands: dict[int, list] = {}
    for _, k, c, p in w:
        i = math.floor((k / spot - 1) / width)
        b = bands.setdefault(i, [0.0, 0.0, 0.0, 0.0])   # call, put, sum|.|*k, sum|.|
        b[0] += c
        b[1] += p
        a = abs(c) + abs(p)
        b[2] += a * k
        b[3] += a
    out = []
    for i, (c, p, ak, a) in bands.items():
        dv = dealer_value(ticker, c, p)
        strike = ak / a if a else spot * (1 + (i + 0.5) * width)
        dist = (strike / spot - 1) / sig
        share = (abs(c) + abs(p)) / gross
        np_ = (abs(dv) * d_iv / adv_usd) if (d_iv and adv_usd) else None
        elig = (NODE_MIN_SIGMA <= abs(dist) <= NODE_MAX_SIGMA and share >= NODE_MIN_SHARE
                and np_ is not None and np_ >= NODE_MIN_NP)
        out.append({"strike": round(strike, 2), "lo": round(spot * (1 + i * width), 2),
                    "hi": round(spot * (1 + (i + 1) * width), 2), "call": c, "put": p, "dealer": dv,
                    "sigma_dist": round(dist, 3), "share": round(share, 4),
                    "np": None if np_ is None else round(np_, 5), "eligible": elig})
    out.sort(key=lambda n: -abs(n["dealer"]))
    return out[:top]


def prereg_k(w, spot: float, sig: Optional[float]) -> tuple[Optional[float], Optional[float]]:
    """PREREG H2 K: strike with the largest |sum of net VEX over the 7-45 window| within +/- 2 EM."""
    if not (spot > 0 and sig):
        return None, None
    by_k: dict[float, float] = {}
    for _, k, c, p in w:
        by_k[k] = by_k.get(k, 0.0) + c + p
    cand = [(abs(v), k) for k, v in by_k.items() if abs(k / spot - 1) <= K_EM_LIMIT * sig]
    if not cand:
        return None, None
    _, k = max(cand)
    return k, round((k / spot - 1) / sig, 3)


# ---------------------------------------------------------------- swing pick fields

def pick_fields(pick: dict, row: Optional[dict]) -> dict:
    """Display fields for a swing pick from the board captured before it (None-filled when missing)."""
    f = {"vex_date": None, "vex_vp": None, "vex_node_strike": None, "vex_node_sigma": None,
         "vex_node_np": None, "vex_node_between": None, "vex_k": None, "vex_side": None,
         "vex_flow": None, "vex_convention": None}
    if not row or row.get("status") != "ok":
        return f
    f.update({"vex_date": row.get("date_str"), "vex_vp": row.get("vp"),
              "vex_node_strike": row.get("node_strike"), "vex_node_sigma": row.get("node_sigma"),
              "vex_node_np": row.get("node_np"), "vex_k": row.get("k_prereg"),
              "vex_flow": row.get("dealer_flow"), "vex_convention": row.get("convention")})
    lo, hi, t1 = pick.get("entry_low"), pick.get("entry_high"), pick.get("target_1")
    node = row.get("node_strike")
    if node and lo and hi and t1:
        mid = (lo + hi) / 2
        if min(mid, t1) < node < max(mid, t1):
            f["vex_node_between"] = "node between entry and T1"
    k, kd, d = row.get("k_prereg"), row.get("k_em_dist"), pick.get("direction")
    spot = row.get("spot")
    if k is None or kd is None or not spot or d not in ("bullish", "bearish"):
        f["vex_side"] = None
    elif abs(kd) < 0.25:
        f["vex_side"] = "neutral"
    else:
        toward_up = k > spot
        f["vex_side"] = "with" if (toward_up == (d == "bullish")) else "against"
    return f
