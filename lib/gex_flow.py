"""Intraday GEX flow — how the dealer book has MOVED today, per ticker.

The Day Plan says where the battlefield is; this says how it's shifting.
Built from the snapshots the collector already stores every ~2 min: we
sample the day at a fixed step, run the same weekly-filtered analysis on
each sample, and extract the trajectory:

    spot, total net GEX, call wall (strike + size), put wall (strike + size)

From the trajectory we derive SHIFTS (since open + last hour) and a
rule-based LIKELY-MOVE read. The rules are dealer mechanics, the same ones
the session data validated — not predictions:

  net GEX building positive   → pinning strengthening; range compresses
                                 toward the heaviest wall
  net GEX bleeding / negative → stabilization dying; expansion risk rises
  call wall migrating UP      → dealers re-striking higher = upside grind
                                 has room; old ceiling becomes pavement
  put wall growing (size)     → floor thickening below
  spot near a SHRINKING wall  → break more likely (the magnet is dissolving)
  spot near a GROWING wall    → rejection more likely (magnet strengthening)

Cost: one strikes_json parse per sample (~26 samples at 15-min step) —
done on demand per ticker and cached for 5 minutes.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

log = logging.getLogger("gex_flow")

SAMPLE_STEP_MIN = 15
_CACHE: dict[str, tuple[dict, float]] = {}
_CACHE_TTL = 300


def _sampled_rows(ticker: str) -> list:
    """Today's RTH snapshot rows, thinned to ~one per SAMPLE_STEP_MIN."""
    from datetime import datetime
    import zoneinfo
    from .snapshots import connect
    et = zoneinfo.ZoneInfo("America/New_York")
    now = datetime.now(et)
    open_ts = now.replace(hour=9, minute=30, second=0, microsecond=0).timestamp()
    with connect() as c:
        rows = c.execute(
            """SELECT * FROM snapshots WHERE ticker = ? AND captured_at >= ?
               ORDER BY captured_at ASC""",
            (ticker.upper(), open_ts),
        ).fetchall()
    out, last_ts = [], 0.0
    for r in rows:
        if r["captured_at"] - last_ts >= SAMPLE_STEP_MIN * 60:
            out.append(r)
            last_ts = r["captured_at"]
    # always include the latest reading
    if rows and (not out or rows[-1]["captured_at"] != out[-1]["captured_at"]):
        out.append(rows[-1])
    return out


def _point(row) -> Optional[dict]:
    from .snapshots import _row_to_snapshot
    from .weekly_filter import filter_to_weekly
    from .analyzer import analyze
    try:
        a = analyze(filter_to_weekly(_row_to_snapshot(row)))
    except Exception:
        return None
    cw, pw = a.max_pos_wall, a.max_neg_wall
    return {
        "ts": row["captured_at"],
        "spot": round(a.spot_price, 2),
        "net_gex_B": round(a.total_net_gex / 1e9, 3),
        "call_wall": cw.strike if cw else None,
        "call_wall_M": round(cw.net_gex / 1e6) if cw else None,
        "put_wall": pw.strike if pw else None,
        "put_wall_M": round(pw.net_gex / 1e6) if pw else None,
    }


def _shifts(series: list[dict]) -> dict:
    """Open→now and last-hour deltas across the trajectory."""
    if len(series) < 2:
        return {}
    first, last = series[0], series[-1]
    hour_ago_ts = last["ts"] - 3600
    base_1h = next((p for p in series if p["ts"] >= hour_ago_ts), first)
    out = {
        "net_gex_open_B": first["net_gex_B"],
        "net_gex_now_B": last["net_gex_B"],
        "net_gex_d_open": round(last["net_gex_B"] - first["net_gex_B"], 3),
        "net_gex_d_1h": round(last["net_gex_B"] - base_1h["net_gex_B"], 3),
        "spot_d_open_pct": round((last["spot"] - first["spot"]) / first["spot"] * 100, 2),
    }
    if first.get("call_wall") and last.get("call_wall"):
        out["call_wall_from_to"] = (first["call_wall"], last["call_wall"])
        out["call_wall_moved"] = last["call_wall"] - first["call_wall"]
    if first.get("put_wall") and last.get("put_wall"):
        out["put_wall_from_to"] = (first["put_wall"], last["put_wall"])
        out["put_wall_moved"] = last["put_wall"] - first["put_wall"]
    # wall size trend over the last hour (strength building vs dissolving)
    if base_1h.get("call_wall_M") and last.get("call_wall_M"):
        out["call_wall_size_d_1h_M"] = last["call_wall_M"] - base_1h["call_wall_M"]
    if base_1h.get("put_wall_M") and last.get("put_wall_M"):
        out["put_wall_size_d_1h_M"] = last["put_wall_M"] - base_1h["put_wall_M"]
    return out


# Selectivity gates (tightened 2026-06-11 per Shan: "even more selective").
# A read that fires on noise trains the user to ignore all reads. Silence
# is a valid output — the panel says nothing unless the shift is large
# relative to THIS ticker's own book.
MIN_SAMPLES_FOR_READS = 5      # don't editorialize a 3-point line
READS_MAX = 2                  # at most the two strongest observations
WALL_MIGRATE_MIN_PCT = 0.5     # wall must re-strike ≥0.5% of spot to count
PROXIMITY_PCT = 0.45           # "at the wall" means really at it
WALL_SIZE_MIN_REL = 0.12       # size change ≥12% of the wall itself
WALL_SIZE_MIN_ABS_M = 10       # ...and ≥$10M absolute


def _gex_speak_threshold(sh: dict) -> float:
    """Net-GEX delta (B) that counts as a real shift for this ticker: 20% of
    its own opening book, floored at 0.05B. SPY at -2.5B must move ~0.5B to
    speak; a 0.1B single name speaks at 0.05B."""
    return max(0.05, abs(sh.get("net_gex_open_B") or 0) * 0.20)


def _likely_read(series: list[dict], sh: dict) -> list[str]:
    """Rule-based 'what this shift usually means'. Mechanics, not prophecy.
    SELECTIVE BY DESIGN: every read has a magnitude gate scaled to the
    ticker's own book; most cards most of the time should say nothing."""
    if not series or not sh or len(series) < MIN_SAMPLES_FOR_READS:
        return []
    last = series[-1]
    spot = last["spot"]
    ng_now, d1h = last["net_gex_B"], sh.get("net_gex_d_1h", 0)
    # (priority, text) — emit the strongest two only
    scored: list[tuple[int, str]] = []

    # 1. proximity + wall strength — the most tradeable read, highest priority
    for side, key, size_key in (("call wall", "call_wall", "call_wall_size_d_1h_M"),
                                  ("put wall", "put_wall", "put_wall_size_d_1h_M")):
        lvl = last.get(key)
        if not lvl or not spot:
            continue
        dist = abs(lvl - spot) / spot * 100
        if dist > PROXIMITY_PCT:
            continue
        sized = sh.get(size_key)
        wall_m = abs(last.get(key + "_M") or 0)
        if sized is None or wall_m <= 0:
            continue
        significant = (abs(sized) >= WALL_SIZE_MIN_ABS_M
                       and abs(sized) >= wall_m * WALL_SIZE_MIN_REL)
        if not significant:
            continue   # spot at the wall but the wall isn't doing anything: silence
        growing = (side == "call wall" and sized > 0) or (side == "put wall" and sized < 0)
        if growing:
            scored.append((0, f"spot AT {side} {lvl:g} and it's GROWING "
                              f"({sized:+d}M/1h) — rejection/defense more likely"))
        else:
            scored.append((0, f"spot AT {side} {lvl:g} and it's DISSOLVING "
                              f"({sized:+d}M/1h) — break more likely"))

    # 2. net-gex trajectory — only when the move is big for THIS book
    thr = _gex_speak_threshold(sh)
    if d1h <= -thr and ng_now < 0:
        scored.append((1, f"net GEX negative AND bleeding ({d1h:+.2f}B/1h vs "
                          f"{thr:.2f}B bar) — amplification growing; expansion "
                          f"moves get larger, not smaller"))
    elif d1h >= thr and ng_now < 0:
        scored.append((1, f"net GEX negative but recovering ({d1h:+.2f}B/1h) — "
                          f"amplification fading; violent phase may be ending"))
    elif d1h >= thr:
        scored.append((1, f"positive GEX building ({d1h:+.2f}B/1h) — pinning "
                          f"strengthening; range compresses toward the heaviest wall"))
    elif d1h <= -thr:
        scored.append((1, f"positive cushion bleeding ({d1h:+.2f}B/1h) — a cross "
                          f"into negative kills the pin and expands ranges"))

    # 3. wall migration — only a real re-strike (≥0.5% of spot)
    for name, moved_key, ft_key, up_text, dn_text in (
        ("call wall", "call_wall_moved", "call_wall_from_to",
         "dealers re-striking higher; upside grind has room",
         "ceiling lowering onto price"),
        ("put wall", "put_wall_moved", "put_wall_from_to",
         "floor rising under price",
         "floor receding; less support below"),
    ):
        moved = sh.get(moved_key)
        if not moved or not spot or abs(moved) / spot * 100 < WALL_MIGRATE_MIN_PCT:
            continue
        frm, to = sh[ft_key]
        direction_text = up_text if moved > 0 else dn_text
        arrow = "UP" if moved > 0 else "DOWN"
        scored.append((2, f"{name} migrated {arrow} {frm:g}→{to:g} — {direction_text}"))

    scored.sort(key=lambda x: x[0])
    return [t for _, t in scored[:READS_MAX]]


def build_gex_flow(ticker: str) -> dict:
    """Full intraday GEX-flow payload for one ticker (5-min cached)."""
    t = ticker.upper()
    cached = _CACHE.get(t)
    if cached and time.time() - cached[1] < _CACHE_TTL:
        return cached[0]
    rows = _sampled_rows(t)
    series = [p for p in (_point(r) for r in rows) if p]
    sh = _shifts(series)
    out = {
        "ticker": t,
        "series": series,
        "shifts": sh,
        "reads": _likely_read(series, sh),
        "n_samples": len(series),
    }
    _CACHE[t] = (out, time.time())
    return out
