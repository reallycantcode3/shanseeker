"""Alert quality classification — derived from 2-day backtest (n=39, 100% wins).

Backtest verdict (peakReturn-scored):
  - DTE is the dominant predictor:
      0DTE     +56% avg
      1-5 DTE  +92% avg  (sweet spot)
      6-12 DTE +34% avg
      13-30    +27% avg
      >30 DTE  +7% avg   (noise floor)
  - Alert-name quality (when held against DTE buckets):
      Grenade Trade       +110% (no long-dated samples)
      Bullflow Repeater   +76%  (very rare, very clean)
      Sizable Sweep       bimodal — strong short-DTE, dead at >30 DTE
      Urgent Repeater     consistent +33%, best at 0DTE
      Position Building   only +12%, the weakest
  - Premium sweet spot $500K-$1M (avg +95%); ≥$1M variance is huge.

This module classifies each alert into one of four tiers:
    mega    : ≥$1M + ≤3 DTE. The "best of the best." Discovered by alert lab
              2026-05-15 (+167% avg peak return across n=5). Distinct loud chime.
    grenade : will-move-price quality. Standard sound chime + visible badge.
    normal  : take-it-or-leave-it. Show normally.
    noise   : long-dated or weak-alert-name. Faded UI, no chime, don't count
              toward setup confidence boosts.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone

# Alert names that have proven their edge — get full weight
HIGH_QUALITY_NAMES = {"Grenade Trade", "Bullflow Repeater"}
# Workhorse signals — fine but not premium
MID_QUALITY_NAMES = {"Sizable Sweep", "Urgent Repeater"}
# Underperformers — get partial weight
LOW_QUALITY_NAMES = {"Position Building Repeater"}


def dte_from_symbol(symbol: str, alert_ts: float | None = None) -> int | None:
    """Pull OPRA YYMMDD and compute DTE relative to alert timestamp (or now)."""
    if not symbol:
        return None
    m = re.search(r"(\d{6})[CP]\d{8}$", symbol)
    if not m:
        return None
    try:
        exp = datetime.strptime("20" + m.group(1), "%Y%m%d").date()
        ref_dt = datetime.fromtimestamp(alert_ts, tz=timezone.utc) if alert_ts else datetime.utcnow().replace(tzinfo=timezone.utc)
        return (exp - ref_dt.date()).days
    except Exception:
        return None


def dte_bucket(dte: int | None) -> str:
    if dte is None: return "unknown"
    if dte <= 0: return "0dte"
    if dte <= 5: return "this_week"
    if dte <= 12: return "next_week"
    if dte <= 30: return "monthly"
    return "leap"


def classify_alert(alert: dict) -> dict:
    """Return enrichment dict for a flow alert.

    Keys returned:
        tier: 'grenade' | 'normal' | 'noise'
        weight: float in [0, 3] — multiplier for setup confidence
        dte: int | None
        bucket: '0dte' / 'this_week' / 'next_week' / 'monthly' / 'leap' / 'unknown'
        reason: short human-readable tier reason
    """
    name = alert.get("alert_name") or ""
    premium = float(alert.get("alert_premium") or 0)
    symbol = alert.get("symbol") or ""
    ts = alert.get("captured_at") or alert.get("timestamp")
    try:
        ts = float(ts) if ts is not None else None
    except (TypeError, ValueError):
        ts = None
    dte = dte_from_symbol(symbol, ts)
    bucket = dte_bucket(dte)

    # ---- TIER classification ----
    tier = "normal"
    reason = ""

    if bucket == "leap":
        # >30 DTE — historically dead. Override regardless of alert name/premium.
        tier = "noise"
        reason = f"LEAP ({dte}d) — historically +7% avg, low signal"
    elif name in LOW_QUALITY_NAMES and bucket not in ("0dte", "this_week"):
        tier = "noise"
        reason = "Position Building at >5 DTE — historically weak"
    # MEGA: ≥$1M premium + ≤3 DTE. Lab finding 2026-05-15: +167% avg peak.
    # Applies regardless of alert name — premium size + DTE is the real signal.
    elif premium >= 1_000_000 and dte is not None and 0 <= dte <= 3:
        tier = "mega"
        reason = f"MEGA: ${premium/1e6:.1f}M premium + {dte}DTE (lab avg +167%)"
    elif name in HIGH_QUALITY_NAMES and premium >= 100_000:
        tier = "grenade"
        reason = f"{name} (avg +90%+ in backtest)"
    elif name == "Sizable Sweep" and premium >= 500_000 and bucket in ("0dte", "this_week"):
        tier = "grenade"
        reason = f"Sizable Sweep ≥$500K + short-dated ({bucket})"
    elif name == "Urgent Repeater" and bucket == "0dte":
        tier = "grenade"
        reason = "Urgent Repeater 0DTE (+54% avg in backtest)"
    elif name == "Sizable Sweep" and bucket == "monthly":
        # Monthly sizable sweeps performed only +33% — borderline
        tier = "normal"
    # Default: normal

    # ---- WEIGHT for setup confidence ----
    # Base by alert name quality
    if name in HIGH_QUALITY_NAMES:
        name_w = 2.0
    elif name in LOW_QUALITY_NAMES:
        name_w = 0.5
    else:
        name_w = 1.0
    # DTE multiplier (the dominant predictor)
    dte_w = {
        "0dte": 1.5,
        "this_week": 2.0,   # sweet spot
        "next_week": 1.0,
        "monthly": 0.7,
        "leap": 0.1,        # almost ignore
        "unknown": 0.6,
    }[bucket]
    # Cap weight so a single huge alert can't dominate
    weight = min(3.0, name_w * dte_w)

    return {
        "tier": tier,
        "weight": weight,
        "dte": dte,
        "bucket": bucket,
        "reason": reason,
    }


def is_grenade(alert: dict) -> bool:
    """Backwards-compat: includes mega tier (any "above-grenade" quality)."""
    t = classify_alert(alert)["tier"]
    return t in ("grenade", "mega")


def is_mega(alert: dict) -> bool:
    return classify_alert(alert)["tier"] == "mega"


def alert_weight(alert: dict) -> float:
    return classify_alert(alert)["weight"]
