"""Empirically-derived confidence calibration.

The raw detector scores in `setups.py` are NOT predictive of outcomes — the
80-84 bucket (the biggest one) actually has -19% avg final return, while 70-74
and 90-94 are both positive. The score doesn't rank.

This module post-processes a raw detector score into a `calibrated_confidence`
using offsets measured from the 505 resolved alerts in `alerts_log` between
2026-05-14 and 2026-05-29. Re-derive these by running `analyze_alerts.py`.

Formula:
    calibrated = raw
               + SETUP_OFFSET[(type, direction)]   # what does this setup actually pay?
               + TICKER_OFFSET[ticker]              # is this name pin-friendly?
               + HOUR_OFFSET[hour_et]               # is this hour tradeable?
               + VANNA_OFFSET[agreement]            # vanna confluence experiment
    clamped to [0, 100].

Offsets are tuned so that a "neutral" alert (PROVEN setup, neutral ticker,
prime hour, no vanna posture) lands roughly on its raw score, and clear
losers (TSLA + 17ET) get pushed below any chime threshold.

Re-derive: when sample grows, re-run analyze_alerts.py and update these tables.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone, timedelta
from typing import Optional


# ---- calibration mode (2026-06-22) ----------------------------------------
# 'legacy' — the offset stack below (setup/ticker/hour/vanna/gex/regime).
# 'honest' — offsets DISABLED; calibrated confidence == raw detector score
#            (still clamped, and the wall_rejection-vs-trend safety cap still
#            applies). Chosen after grading every fire on the canonical metric
#            (playable +20% contract gain, lib/win_criteria):
#              corr(calibrated_conf, win) = -0.11   <- the offsets ANTI-rank
#              corr(raw_conf,        win) = -0.05   <- raw is merely uninformative
#            i.e. the offsets actively push confidence the wrong way. 'honest'
#            stops that harm. Regime-fit was NOT added back as an offset because
#            it does not discriminate the metric either (every gex_sign x
#            direction cell sits at the ~22% base rate, corr -0.04) — adding it
#            would be overfitting noise.
#
# DEFAULT FLIPPED TO 'honest' (2026-06-24) after the full analysis confirmed
# confidence is INVERTED on the playable-win metric (graded WR by band, mean-of-
# day-means over 11 days: 85-89=29.8% > 90-94=15.9% > 95-99=14.5% > 100=9.7%).
# The legacy offset stack is anti-correlated with edge, so we neutralize it:
# 'honest' makes calibrated == raw detector score (the wall-rejection safety cap
# still applies). Confidence gates live firing (FIRE_CONFIDENCE_THRESHOLD=85,
# AUTO_PAPER_CONFIDENCE=85), so this changes which alerts fire — RESTART the
# collector after changing. Set env MIMIR_CALIBRATION_MODE=legacy to revert.
CALIBRATION_MODE = os.environ.get("MIMIR_CALIBRATION_MODE", "honest").strip().lower()


# Setup x direction: based on final-return expectancy.
# pin_magnet bearish +25%, bullish +12% (PROVEN); flip_proximity bearish -4% (WATCH);
# everything else has too small a sample to score.
SETUP_OFFSET: dict[tuple[str, str], int] = {
    ("pin_magnet", "bearish"): +5,
    ("pin_magnet", "bullish"): +2,
    ("flip_proximity", "bearish"): -8,   # 252 samples, slight negative expectancy
    ("flip_proximity", "bullish"): -5,
    ("wall_rejection", "bullish"): 0,    # tracking broken, neutral until fixed
    ("wall_rejection", "bearish"): 0,
    ("gamma_squeeze", "bullish"): 0,
    ("gamma_squeeze", "bearish"): 0,
    ("level_rejection", "bullish"): 0,
    ("level_rejection", "bearish"): 0,
    ("failed_break", "bullish"): 0,
    ("failed_break", "bearish"): 0,
    ("neg_gex_reversal", "bullish"): 0,
    ("neg_gex_reversal", "bearish"): 0,
}


# Ticker class. Derived from `analyze_alerts.py` by-ticker table (n>=10).
# Tier A (strong edge): NVDA, MSFT, AAPL — PROVEN by avg final + Wilson LB.
# Tier B (neutral): AVGO, GOOGL, QQQ, SPY, META — WATCH.
# Tier C (penalty): AMZN. Tier D (suppress): TSLA.
TICKER_OFFSET: dict[str, int] = {
    "NVDA": +10,
    "MSFT": +8,
    "AAPL": +5,
    "AVGO": +3,
    "GOOGL": +3,
    "QQQ": +2,
    "SPY": 0,
    "META": 0,
    "AMZN": -8,
    "TSLA": -20,   # -58% avg, 34% win — hard penalty
    "PLTR": -15,   # tiny sample but -95% avg; conservative pre-emptive penalty
}
# Default for unmeasured tickers: 0 (no penalty, no boost).


# Hour-of-day in ET. From `analyze_alerts.py` by-hour table.
#
# RELABELED 2026-06-10: this table was derived with a crude UTC-5 "ET" while
# the audit window (May-June, EDT = UTC-4) meant every bucket label was off
# by one hour — the bucket called "08ET open hour" actually held 09:xx EDT
# alerts (which is why "open hour" sat at 8 when the open is 9:30). _hour_et
# now uses real America/New_York time, and every key below is shifted +1 so
# the OFFSETS LAND ON THE SAME ALERTS as before — only the labels changed.
# If you re-derive from analyze_alerts.py (also fixed), the buckets line up
# directly with no shift.
# RE-DERIVED 2026-06-10 from SESSION-CAPPED final returns (832 closed-window
# alerts). The old afternoon bonuses (15ET +3, 16ET +5 "PROVEN closing hour")
# were overnight artifacts — afternoon fires "won" the next morning, after a
# 0DTE contract had expired. Session truth: win% declines monotonically all
# afternoon (09: 52% → 15: 31%); 13:00-15:59 is uniformly negative.
#   09: n=157 win=52% fin=-0.23%   |  13: n=133 win=37% fin=-0.56%
#   10: n=110 win=47% fin=-0.05%   |  14: n=114 win=35% fin=-0.47%
#   11: n=61  win=49% fin=+0.31%   |  15: n=150 win=31% fin=-0.24%
#   12: n=82  win=40% fin=-0.30%   |
HOUR_OFFSET: dict[int, int] = {
    8: -5,    # premarket — thin sample, keep mild penalty
    9: 0,     # decent win rate, ~flat expectancy
    10: 0,    # ~flat
    11: +3,   # the only session-positive hour
    12: -5,   # lunch drift
    13: -8,   # negative across n=133
    14: -10,  # negative across n=114
    15: -10,  # 31% win — the old +3 here was an overnight artifact
    16: -10,  # RTH gate blocks fires ≥16:00 anyway
    17: -15,
    18: -25,
    19: -10,
    20: -10,
    21: -10,
    22: -10,
    23: -10,
    0: -10,
    1: -10,
    2: -10,
    3: -10,
    4: -10,
    5: -10,
    6: -10,
    7: -5,
}


# Vanna confluence. The experiment is paying off when there IS a measured posture.
# confirms +40%/90% win, neutral +27%, opposes +5%, none -3%.
# NOTE (2026-06-10): inert on the live fire path — vanna_agreement is always
# None at detection time, and set_alert_vanna no longer re-calibrates post-fire
# (it corrupted fire-time confidence). Kept for offline/analysis use only.
VANNA_OFFSET: dict[str, int] = {
    "confirms": +5,
    "neutral": +2,
    "opposes": -2,
    "none": 0,         # absence of measurement, not a real "no posture"
    None: 0,
}


# GEX/dealer-bias agreement with setup direction.
# NEUTRALIZED 2026-06-10: on session-capped metrics the original +6/-12 was
# ANTI-validated. "agrees" maps to bullish-in-positive-gamma (n=279, 18 days,
# -0.81% avg session final) and bearish-in-negative (n=110, -0.57%); "opposes"
# maps to bearish-in-positive-gamma — the single most robust POSITIVE cell in
# the system (n=421, 16 days, +0.14%). Mechanically that makes sense: positive
# gamma is a pin/mean-revert regime, so fading toward magnets (against the
# "bias") wins and chasing with it loses. The old offsets were derived from
# one day of flow rows + overnight-contaminated outcomes. Set to 0 pending
# more session data — do NOT flip the sign on one month of a choppy tape.
GEX_AGREEMENT_OFFSET: dict[str, int] = {
    "agrees":   0,
    "neutral":  0,
    "opposes":  0,
}


_ET_ZONE = None
try:
    import zoneinfo as _zi
    _ET_ZONE = _zi.ZoneInfo("America/New_York")   # same source as shanseeker.ET
except Exception:
    pass



WALL_VS_TREND_CAP = 80   # A8: below the 85 fire bar, so a counter-trend wall_rejection cannot fire

def _hour_et(ts: Optional[float] = None) -> int:
    if ts is None:
        ts = datetime.now(tz=timezone.utc).timestamp()
    if _ET_ZONE is not None:
        return datetime.fromtimestamp(ts, tz=_ET_ZONE).hour
    # fallback only if tz database is unavailable — matches summer (EDT)
    return (datetime.fromtimestamp(ts, tz=timezone.utc) - timedelta(hours=4)).hour


def gex_agreement(direction: str, dealer_bias: Optional[str]) -> str:
    """Classify a setup's direction vs dealer_bias.

    Returns 'agrees' | 'opposes' | 'neutral'.
    """
    if not dealer_bias or dealer_bias not in ("bullish", "bearish"):
        return "neutral"
    if direction == dealer_bias:
        return "agrees"
    if {direction, dealer_bias} == {"bullish", "bearish"}:
        return "opposes"
    return "neutral"


def calibrate(
    raw_confidence: int,
    setup_type: str,
    direction: str,
    ticker: str,
    vanna_agreement: Optional[str] = None,
    ts: Optional[float] = None,
    dealer_bias: Optional[str] = None,
    trend_direction: Optional[str] = None,
    iv_regime: Optional[str] = None,
    gex_sign: Optional[str] = None,
) -> tuple[int, dict]:
    """Return (calibrated_confidence, breakdown_dict).

    breakdown lets the UI explain why a high-raw alert got knocked down or vice versa.

    `dealer_bias`     — GexAnalysis.dealer_bias ('bullish'/'bearish') if known.
                        When it OPPOSES setup direction we apply GEX_AGREEMENT_OFFSET['opposes'].
    `trend_direction` — 'bullish'/'bearish' from SMA50 slope sign (DailyChart). When
                        a `wall_rejection` fires against the trend, we cap it at 85.
                        Today: 75/76 NVDA bullish wall_rejection candidates at conf 99 lost.
    """
    setup_o = SETUP_OFFSET.get((setup_type, direction), 0)
    ticker_o = TICKER_OFFSET.get(ticker.upper(), 0)
    hour = _hour_et(ts)
    hour_o = HOUR_OFFSET.get(hour, 0)
    vanna_o = VANNA_OFFSET.get(vanna_agreement, 0)
    gex_agree = gex_agreement(direction, dealer_bias)
    gex_o = GEX_AGREEMENT_OFFSET.get(gex_agree, 0)

    # Regime offset (added 2026-06-09) — IV direction × dealer delta sign.
    # Empirically derived from 935-alert backtest. Strongest cells get ±20.
    regime_o, regime_label = 0, ""
    if iv_regime and gex_sign:
        try:
            from .dealer_regime import regime_calibration_offset
            regime_o, regime_label = regime_calibration_offset(
                setup_type, direction, iv_regime, gex_sign,
            )
        except Exception:
            pass

    # Honest mode: disable the (anti-correlated) offset stack — confidence rides
    # on the raw detector score. The safety cap below still applies.
    if CALIBRATION_MODE == "honest":
        setup_o = ticker_o = hour_o = vanna_o = gex_o = regime_o = 0
        regime_label = ""

    total = (raw_confidence + setup_o + ticker_o + hour_o
              + vanna_o + gex_o + regime_o)

    # wall_rejection vs trend cap: a high-conf bullish wall_rejection on a hard
    # downtrend is the worst-of-day signal. Cap pre-clamp at 85.
    wall_cap_applied = False
    if (setup_type == "wall_rejection" and trend_direction
            and trend_direction != direction
            and {trend_direction, direction} == {"bullish", "bearish"}):
        # A8 (2026-12-01): the cap used to be 85 == the fire bar, so it never
        # blocked anything. 80 makes it a real veto.
        if total > WALL_VS_TREND_CAP:
            total = WALL_VS_TREND_CAP
            wall_cap_applied = True

    calibrated = max(0, min(100, total))

    return calibrated, {
        "raw": raw_confidence,
        "mode": CALIBRATION_MODE,
        "setup_offset": setup_o,
        "ticker_offset": ticker_o,
        "hour": hour,
        "hour_offset": hour_o,
        "vanna_offset": vanna_o,
        "gex_agreement": gex_agree,
        "gex_offset": gex_o,
        "regime_offset": regime_o,
        "regime_label": regime_label,
        "trend_direction": trend_direction,
        "wall_cap_applied": wall_cap_applied,
        "calibrated": calibrated,
    }


def calibration_note(breakdown: dict) -> str:
    """Short human-readable explanation: "raw 88 -> 95 (NVDA +10, 15ET +5, vanna +5, pin +5)" """
    parts = []
    raw = breakdown["raw"]
    cal = breakdown["calibrated"]
    deltas = []
    if breakdown["setup_offset"]:
        deltas.append(f"setup {breakdown['setup_offset']:+d}")
    if breakdown["ticker_offset"]:
        deltas.append(f"ticker {breakdown['ticker_offset']:+d}")
    if breakdown["hour_offset"]:
        deltas.append(f"{breakdown['hour']:02d}ET {breakdown['hour_offset']:+d}")
    if breakdown["vanna_offset"]:
        deltas.append(f"vanna {breakdown['vanna_offset']:+d}")
    if breakdown.get("gex_offset"):
        deltas.append(f"gex-{breakdown['gex_agreement']} {breakdown['gex_offset']:+d}")
    if breakdown.get("regime_offset"):
        # regime_label is already a compact "regime+12 (IV_UP/neg)" string
        deltas.append(breakdown["regime_label"])
    if breakdown.get("wall_cap_applied"):
        deltas.append(f"wall_rejection vs {breakdown['trend_direction']} trend -> capped 85")
    if not deltas:
        return f"raw {raw} (no calibration adjustments)"
    return f"raw {raw} -> {cal}  ({', '.join(deltas)})"
