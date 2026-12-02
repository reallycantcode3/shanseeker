"""Strike detail for the Opportunity Scanner (2026-12-02, Shan).

For each phase-2 candidate the scanner already shows one number, "GEX shift %".
This module explains it:

  gex_moves(prev_strikes, now_snap)
      Per-strike net GEX, previous close vs now, on the SAME expirations the
      scanner compares (0-1 DTE, adaptive). King before/after, the biggest
      positive walls above/below spot, and the strikes that moved the most.

  george_oi(ticker)
      Real open-interest change per contract from George's Weekly OI desk
      (get_weekly_oi: matched contracts, current vs previous OCC clearing).
      Biggest adds, biggest cuts, largest open interest per side. OI updates
      once a day, so results are cached per ticker per ET date. Read-only.

  watch_strikes(...)
      A short, labeled list of strikes to watch, nearest to spot first.

OI is positioning, not direction: an add can be a buyer or a seller.
Nothing here raises; failures come back as {"error": ...}.
"""
from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)
ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parent.parent
PROJ = ROOT.parent
CACHE = ROOT / "data" / "cache" / "george_oi"

BAND_PCT = 10.0          # strikes within +-10% of spot
TOP_MOVES = 4
OI_MAX_DIST_PCT = 15.0   # ignore contracts further than this from spot
OI_LOTTO_KEEP = 5000     # keep a below-premium-floor ("penny") add only if this big
SMALL_BOOK_USD = 10e6    # gross |net GEX| under this = shift % is not meaningful


def _fmt(x: float) -> str:
    a = abs(x)
    s = "-" if x < 0 else "+"
    if a >= 1e9:
        return f"{s}{a / 1e9:.2f}B"
    if a >= 1e6:
        return f"{s}{a / 1e6:.0f}M"
    return f"{s}{a / 1e3:.0f}K"


def _by_strike(strikes, spot: float) -> dict[float, float]:
    d: dict[float, float] = defaultdict(float)
    for r in strikes:
        if spot and abs(r.strike / spot - 1) * 100 <= BAND_PCT:
            d[float(r.strike)] += r.net_gex
    return dict(d)


def gross_book(strikes) -> float:
    """Sum of |net GEX| per strike (all strikes given). Used for the small-book guard."""
    d: dict[float, float] = defaultdict(float)
    for r in strikes:
        d[float(r.strike)] += r.net_gex
    return sum(abs(v) for v in d.values())


def gex_moves(prev_strikes, now_snap) -> dict:
    """Per-strike change between the previous-close strikes and now (same expirations)."""
    try:
        spot = float(now_snap.spot_price)
        a = _by_strike(prev_strikes or [], spot)
        b = _by_strike(now_snap.strikes, spot)
        if not b:
            return {"error": "no strikes near spot"}
        king_prev = max(a, key=lambda k: abs(a[k])) if a else None
        king_now = max(b, key=lambda k: abs(b[k]))
        above = [k for k in b if k > spot and b[k] > 0]
        below = [k for k in b if k < spot and b[k] > 0]
        moves = sorted(((b.get(k, 0.0) - a.get(k, 0.0), k) for k in set(a) | set(b)),
                       key=lambda x: -abs(x[0]))[:TOP_MOVES]
        return {
            "spot": round(spot, 2),
            "king_prev": king_prev, "king_now": king_now, "king_now_gex": _fmt(b[king_now]),
            "wall_above": max(above, key=lambda k: b[k]) if above else None,
            "wall_below": max(below, key=lambda k: b[k]) if below else None,
            "neg_below": sorted(k for k in b if k < spot and b[k] < 0 and abs(b[k]) >= 0.25 * abs(b[king_now]))[-2:],
            "moves": [{"strike": k, "change": _fmt(d), "prev": _fmt(a.get(k, 0.0)), "now": _fmt(b.get(k, 0.0)),
                       "up": d > 0} for d, k in moves if abs(d) > 0],
            "gross_now": round(gross_book(now_snap.strikes)),
        }
    except Exception as e:
        return {"error": f"gex moves failed: {e}"}


# ---------------------------------------------------------------- George OI

def _george_cfg() -> dict | None:
    try:
        return json.loads((PROJ / "George Shadow" / "config.json").read_text(encoding="utf-8"))["george"]
    except Exception:
        return None


def _george_call(tool: str, args: dict, timeout: int = 40) -> dict:
    """JSON-RPC tools/call over streamable HTTP (same as George Shadow/poller.py)."""
    import requests
    cfg = _george_cfg()
    if not cfg:
        raise RuntimeError("George config not found")
    r = requests.post(cfg["url"], timeout=timeout,
                      json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                            "params": {"name": tool, "arguments": args}},
                      headers={"Authorization": "Bearer " + cfg["key"],
                               "Accept": "application/json, text/event-stream",
                               "MCP-Protocol-Version": "2025-06-18"})
    r.raise_for_status()
    text = r.content.decode("utf-8")
    payload = next((json.loads(x[5:].strip()) for x in text.splitlines() if x.startswith("data:")), None) \
        if "data:" in text else r.json()
    if not payload or "error" in payload:
        raise RuntimeError(f"{tool}: {(payload or {}).get('error')}")
    return json.loads(payload["result"]["content"][0]["text"])


def _contract(c: dict) -> dict:
    return {"side": "C" if c.get("side") == "CALL" else "P", "strike": c.get("strike"),
            "exp": (c.get("expiration") or "")[5:].replace("-", "/"),
            "d_oi": c.get("deltaOi"), "prev_oi": c.get("previousOi"), "oi": c.get("openInterest"),
            "notional": c.get("buildNotional"), "dist": round(c.get("distancePct") or 0, 1),
            "lotto": bool(c.get("belowPremiumFloor"))}


def _keep(c: dict) -> bool:
    if (c.get("distancePct") or 0) > OI_MAX_DIST_PCT:
        return False
    if c.get("belowPremiumFloor") and abs(c.get("deltaOi") or 0) < OI_LOTTO_KEEP:
        return False
    return True


def parse_weekly_oi(data: dict) -> dict:
    rows = data.get("rows") or []
    if not rows:
        return {"error": (data.get("absence") or {}).get("reason") or "not in George's OI universe"}
    r = rows[0]
    if not r.get("comparisonAvailable"):
        return {"error": r.get("evidenceStatus") or "no OI comparison"}
    inc = [_contract(c) for c in (r.get("increases") or []) if _keep(c)][:5]
    dec = [_contract(c) for c in (r.get("decreases") or []) if _keep(c)][:3]
    lead = ([_contract(c) for c in (r.get("callLeaders") or []) if (c.get("distancePct") or 0) <= OI_MAX_DIST_PCT][:2]
            + [_contract(c) for c in (r.get("putLeaders") or []) if (c.get("distancePct") or 0) <= OI_MAX_DIST_PCT][:2])
    return {"oi_date": r.get("currentOiSessionDate"), "prev_date": r.get("previousOiSessionDate"),
            "call_oi": r.get("callOi"), "put_oi": r.get("putOi"),
            "increases": inc, "decreases": dec, "leaders": lead}


def george_oi(ticker: str) -> dict:
    """OI change for one ticker, cached per ET date. Never raises."""
    day = datetime.now(ET).strftime("%Y-%m-%d")
    f = CACHE / day / f"{ticker.upper()}.json"
    try:
        if f.exists():
            return json.loads(f.read_text())
    except Exception:
        pass
    try:
        out = parse_weekly_oi(_george_call("get_weekly_oi", {"ticker": ticker.upper(), "rank": "INCREASE", "limit": 5}))
    except Exception as e:
        return {"error": f"George OI unavailable: {type(e).__name__}"}
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(out))
    except Exception:
        pass
    return out


def george_oi_many(tickers: list[str], workers: int = 4, budget_s: float = 90) -> dict[str, dict]:
    from concurrent.futures import ThreadPoolExecutor, wait
    t0 = time.time()
    out: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(george_oi, t): t for t in tickers}
        done, pending = wait(futs, timeout=budget_s)
        for fu in done:
            out[futs[fu]] = fu.result()
        for fu in pending:
            out[futs[fu]] = {"error": "George OI timed out"}
    log.info("[scan] George OI for %d tickers in %.0fs", len(tickers), time.time() - t0)
    return out


# ---------------------------------------------------------------- watch list

def watch_strikes(gex: dict, oi: dict, n: int = 5) -> list[dict]:
    """Labeled strikes to watch, nearest to spot first."""
    spot = (gex or {}).get("spot")
    if not spot:
        return []
    tags: dict[float, list[str]] = defaultdict(list)
    if gex.get("king_now") is not None:
        tags[float(gex["king_now"])].append("King")
    if gex.get("wall_above") is not None:
        tags[float(gex["wall_above"])].append("wall above")
    if gex.get("wall_below") is not None:
        tags[float(gex["wall_below"])].append("wall below")
    for k in gex.get("neg_below") or []:
        tags[float(k)].append("-GEX")
    for c in (oi or {}).get("increases") or []:
        if c.get("strike") is not None and not c.get("lotto") and (c.get("dist") or 99) <= 5:
            tags[float(c["strike"])].append(f"{c['side']} OI +{c['d_oi']:,}")
    out = [{"strike": k, "dist_pct": round((k / spot - 1) * 100, 2), "why": " · ".join(dict.fromkeys(v))}
           for k, v in tags.items()]
    out = [x for x in out if abs(x["dist_pct"]) <= 8]
    out.sort(key=lambda x: abs(x["dist_pct"]))
    return out[:n]


def build(prev_strikes, now_snap, oi: dict | None) -> dict:
    gex = gex_moves(prev_strikes, now_snap)
    oi = oi or {}
    return {"gex": gex, "oi": oi, "watch": watch_strikes(gex, oi)}
