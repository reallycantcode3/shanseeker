"""Dealer regime classifier — IV direction × dealer delta sign.

A 2-D classification of the dealer-flow environment, used as a calibration
modifier on raw setup confidence.

Empirical basis: backtested 935 alerts over 25 days (2026-05-14 → 2026-06-09)
against VIX 5d-MA direction × per-ticker total_net_gex sign at fire-time.
Findings (n ≥ 30 buckets only, see backtest output):

  Setup × Direction              Regime          n    hit%   edge   Action
  ─────────────────────────────────────────────────────────────────────────
  disp_retrace_15m bearish       IV_UP/neg       31    90%   2.80   +12 conf
  pin_magnet      bearish        IV_FLAT/pos     20    85%   1.63   +8 conf
  pin_magnet      bearish        IV_UP/pos       11    55%   1.30   +5 conf
  disp_retrace_15m bearish       IV_UP/pos      100    47%   1.13   neutral
  pin_magnet      bullish        IV_DOWN/pos    146    51%   0.87   −5 conf
  pin_magnet      bullish        IV_FLAT/pos     56    55%   0.46   −10 conf (trap)
  failed_break    bullish        IV_UP/pos       49    98%   0.17   −20 conf (trap)
  disp_retrace_15m bullish       IV_UP/pos       68    21%   0.20   −20 conf (trap)
  flip_proximity  bearish        IV_DOWN/pos    162    54%   0.32   already suppressed

Vanna is a third dimension the playbook calls for; we don't have historical
vanna data yet (the cache is INSERT OR REPLACE so only latest-per-ticker is
retained). When we change vanna_snapshots to APPEND and accumulate ~100 fires
per (setup × direction × IV × delta × vanna) cell, we can extend this to 3-D.

The offsets in `_REGIME_OFFSETS` are calibrated to be CONSERVATIVE — even the
strongest cells get at most ±12 confidence. The calibration layer treats this
as ONE input among several (ticker bias, dealer bias, trend, etc.), so we
don't want any single dimension dominating.
"""
from __future__ import annotations

import logging
import time
from datetime import date as _date, datetime, timezone, timedelta
from typing import Optional

log = logging.getLogger("dealer_regime")

# Real ET (2026-06-10) — was a hardcoded UTC-4, which silently breaks when
# DST ends in November.
try:
    import zoneinfo as _zi
    ET = _zi.ZoneInfo("America/New_York")
except Exception:
    ET = timezone(timedelta(hours=-4))

# ─── IV direction (VIX 5d-MA classification) ─────────────────────────────
# 25-day audit: 9 days IV_DOWN, 8 IV_FLAT, 6 IV_UP, 5 NA. So roughly each
# regime fires every 3-5 days. Don't over-tighten the band.
IV_BAND_PCT = 2.0           # % delta vs 5d MA that defines UP / DOWN
_VIX_CACHE: dict[str, tuple[float, float]] = {}   # date_str -> (regime, ts)
_VIX_CACHE_TTL = 600        # 10 min — VIX moves slowly intraday


def current_iv_regime(now: Optional[datetime] = None) -> str:
    """Return 'IV_UP' | 'IV_DOWN' | 'IV_FLAT' | 'NA' (data unavailable).

    Cached for 10 minutes — the VIX 5d-MA doesn't move fast.
    """
    if now is None:
        now = datetime.now(ET)
    today_str = now.strftime("%Y-%m-%d")
    cached = _VIX_CACHE.get(today_str)
    if cached and (time.time() - cached[1]) < _VIX_CACHE_TTL:
        return cached[0]
    try:
        # 2026-12-16: InsightSentry CBOE:VIX daily bars (No-Yahoo rule; was yfinance ^VIX).
        from .insightsentry import InsightSentryClient
        bars = InsightSentryClient().series("CBOE:VIX", bar_type="day", bar_interval=1,
                                           allow_fallback=False)[-10:]
        if len(bars) < 6:
            return "NA"
        closes = [b.c for b in bars]
        current = closes[-1]
        ma5 = sum(closes[-6:-1]) / 5    # 5 prior days, excluding today
        delta_pct = (current - ma5) / ma5 * 100
        if delta_pct > IV_BAND_PCT:
            regime = "IV_UP"
        elif delta_pct < -IV_BAND_PCT:
            regime = "IV_DOWN"
        else:
            regime = "IV_FLAT"
        _VIX_CACHE[today_str] = (regime, time.time())
        return regime
    except Exception as e:
        log.debug("VIX fetch failed: %s", e)
        return "NA"


# ─── Dealer delta sign (from current total_net_gex) ──────────────────────

def delta_sign_from_gex(total_net_gex: Optional[float]) -> str:
    """'pos' if dealers are net long gamma (mean-revert regime), 'neg' if
    net short (trend-amplify). Threshold a small dead zone so floating-point
    noise doesn't flip the sign every cycle."""
    if total_net_gex is None:
        return "na"
    DEAD_ZONE = 1e7    # $10M absolute floor for sign confidence
    if abs(total_net_gex) < DEAD_ZONE:
        return "neutral"
    return "pos" if total_net_gex > 0 else "neg"


# ─── Regime calibration offsets (empirically backtested) ─────────────────
# Key:  (setup_type, direction, iv_regime, gex_sign) → confidence offset
# Cells WITHOUT entries here pass through with no modifier (neutral).
# Conservative — each cell's offset is ≤ half the empirical edge differential
# so we don't overcommit to small-sample patterns.

# RE-VALIDATED 2026-06-10 against SESSION-CAPPED metrics (the original table
# was derived from full-window MFE/MAE, where 67% of 0DTE "edge" arrived after
# the option expired — see mfe_session_pct in alerts_log). Verdicts:
#   +12 disp_retrace_15m bearish IV_UP/neg — REMOVED. Session truth: 19% win,
#       -0.73% avg final, edge 0.53, and the n=81 came from TWO trading days.
#       The "star" cell was an overnight-gap artifact on clustered alerts.
#   +8  pin_magnet bearish IV_FLAT/pos — REMOVED (n=17 / 4 days; session-
#       positive at +0.77% but below the n>=30 & >=5-day bar; re-add if it
#       survives more data).
#   All trap cells below re-validated NEGATIVE or harmless on session data
#   (e.g. pin_magnet bullish IV_FLAT/pos: -2.81% avg final). Traps stay.
# The table is now TRAPS-ONLY: demotion of measured losers, no promotion
# until a boost cell earns n>=30 across >=5 distinct days on session metrics.
_REGIME_OFFSETS: dict[tuple[str, str, str, str], int] = {
    ("disp_retrace_15m", "bullish", "IV_UP",   "pos"): -20,   # session: 22% win, -1.11%
    ("pin_magnet",       "bullish", "IV_FLAT", "pos"): -10,   # session: 38% win, -2.81%
    ("pin_magnet",       "bullish", "IV_DOWN", "pos"): -5,    # session: 47% win, -0.02%
    ("flip_proximity",   "bearish", "IV_DOWN", "pos"): -15,   # session: 52% win, -0.01%
}


def regime_calibration_offset(setup_type: str, direction: str,
                               iv_regime: str, gex_sign: str) -> tuple[int, str]:
    """Return (offset, label). Label is empty when offset is 0."""
    if iv_regime == "NA" or gex_sign in ("na", "neutral"):
        return 0, ""
    key = (setup_type, direction, iv_regime, gex_sign)
    offset = _REGIME_OFFSETS.get(key, 0)
    if offset == 0:
        return 0, ""
    tag = "regime+" if offset > 0 else "regime-"
    return offset, f"{tag}{abs(offset)} ({iv_regime}/{gex_sign})"


# ─── High-level helper for callers (collector, AI gate, UI) ──────────────

def current_vanna_posture(ticker: str) -> tuple[Optional[str], Optional[float]]:
    """Return (posture, net_vex_0_7) for a ticker from the vanna cache.

    posture ∈ {'long_vanna', 'short_vanna'} per the playbook's "positive"/
    "negative" vanna dimension. None if the cache is empty or stale —
    hot-path safe (never triggers an API call).
    """
    try:
        from .vanna_confluence import get_vanna_posture
        p = get_vanna_posture(ticker)
        if not p:
            return None, None
        return p.get("posture"), p.get("net_vex_0_7")
    except Exception:
        return None, None


def classify(*, ticker: str, total_net_gex: Optional[float],
              now: Optional[datetime] = None) -> dict:
    """Return a full regime dict for the given ticker right now.

      {
        'iv_regime':       'IV_UP' | 'IV_DOWN' | 'IV_FLAT' | 'NA',
        'gex_sign':        'pos' | 'neg' | 'neutral' | 'na',
        'vanna_posture':   'long_vanna' | 'short_vanna' | None,
        'vanna_net_vex':   float | None  (raw net VEX 0-7 DTE),
        'regime_key':      short label like 'IV_UP/neg' or '' if unknown,
        'regime_key_3d':   like 'IV_UP/neg/short_vanna' when all dims present,
        'narrative':       one-line playbook-style description,
      }

    The 2-D regime_key is what the calibrator uses today (offsets in
    _REGIME_OFFSETS). The 3-D variant is for the AI gate context — it lets
    Claude reason about the full playbook archetype on every fire, even
    before we have ~50 alerts per cell to build empirical 3-D offsets.
    """
    iv = current_iv_regime(now=now)
    g = delta_sign_from_gex(total_net_gex)
    posture, net_vex = current_vanna_posture(ticker)
    if iv == "NA" or g in ("na", "neutral"):
        key = ""
        narrative = "regime unknown (insufficient data)"
    else:
        key = f"{iv}/{g}"
        narrative = _NARRATIVES.get(key, f"{iv} + {g} dealer gamma")
    # Build the 3-D key + extend narrative with the vanna archetype name
    key_3d = ""
    if key and posture:
        key_3d = f"{key}/{posture}"
        archetype = _PLAYBOOK_3D.get(key_3d)
        if archetype:
            narrative = archetype
    return {"iv_regime": iv, "gex_sign": g,
             "vanna_posture": posture, "vanna_net_vex": net_vex,
             "regime_key": key, "regime_key_3d": key_3d,
             "narrative": narrative,
             "ticker": ticker.upper()}


def stamp_alert_regime(alert_id: int, regime: dict) -> None:
    """Write the regime context onto an alerts_log row at fire time so
    historical analysis can rebuild the full 3-D matrix forever after."""
    try:
        from .snapshots import connect
        with connect() as c:
            c.execute(
                """UPDATE alerts_log
                      SET iv_regime_at_fire = ?,
                          gex_sign_at_fire = ?,
                          vanna_posture_at_fire = ?,
                          vanna_net_vex_at_fire = ?
                    WHERE id = ?""",
                (regime.get("iv_regime"), regime.get("gex_sign"),
                 regime.get("vanna_posture"), regime.get("vanna_net_vex"),
                 int(alert_id)),
            )
    except Exception as e:
        log.debug("stamp_alert_regime failed for #%s: %s", alert_id, e)


# Practitioner 3-D archetype labels — IV direction × dealer delta × vanna posture.
# Sourced from the user's IV-vanna playbook (Karsan-style framework). These are
# DESCRIPTIVE LABELS, not yet calibrated offsets — the AI gate uses them as
# context for Claude to reason about; the 2-D offsets in _REGIME_OFFSETS are
# what actually moves confidence today. Once we have ~50 fires per 3-D cell
# (about a month of collection), we'll backtest these and graduate the
# strongest cells into the offset table.
_PLAYBOOK_3D: dict[str, str] = {
    # IV UP scenarios — vol rising, dealers in volatility-defining flows
    "IV_UP/neg/long_vanna":   "vol-up unstable chop — dealers sell vol impact, "
                              "buy delta hedge; high reversal risk",
    "IV_UP/pos/long_vanna":   "vol-up bearish distribution — both vanna and "
                              "delta force dealer selling; persistent downside",
    "IV_UP/pos/short_vanna":  "vol-up bullish grind — IV forces dealer buying, "
                              "positive delta hedging cushions pullbacks",
    "IV_UP/neg/short_vanna":  "vol-up squeeze regime — IV-driven buying plus "
                              "rising-price reflexive buying; powerful expansion",
    # IV DOWN scenarios — vol compressing, vanna-flow unwind dominant
    "IV_DOWN/pos/short_vanna": "vol-down bullish melt-up — falling IV unwinds "
                               "vanna hedge into delta buying; strongest bullish engine",
    "IV_DOWN/neg/short_vanna": "vol-down extreme squeeze — vanna unwind plus "
                               "negative gamma reflexivity; mechanical buy spiral",
    "IV_DOWN/neg/long_vanna":  "vol-down fragile upside — vanna forces dealer "
                               "selling but negative gamma can flip into rejections",
    "IV_DOWN/pos/long_vanna":  "vol-down slow bearish drift — falling IV reduces "
                               "delta, dealers sell; positive gamma keeps it orderly",
    # IV FLAT scenarios — neither dimension dominates; gamma archetype controls
    "IV_FLAT/pos/long_vanna":  "flat-vol pin regime — magnets dominate, "
                               "breakouts struggle, mean-reverting",
    "IV_FLAT/pos/short_vanna": "flat-vol bullish drift — positive gamma stabilizes, "
                               "vanna provides mild upside bias",
    "IV_FLAT/neg/long_vanna":  "flat-vol coiled — dormant negative gamma can "
                               "amplify any vol shock that arrives",
    "IV_FLAT/neg/short_vanna": "flat-vol primed-squeeze — both dimensions favor "
                               "upside expansion once a catalyst lands",
}


# Practitioner-language descriptions for the 2-D classifier (used when vanna
# is missing). Kept around for backwards compatibility with the UI.
_NARRATIVES: dict[str, str] = {
    "IV_UP/neg":   "expanding vol + negative gamma — dealers amplify moves "
                   "(trend / squeeze friendly, especially bearish)",
    "IV_UP/pos":   "expanding vol + positive gamma — dealers sell into the "
                   "rally; bullish setups face headwind",
    "IV_DOWN/neg": "compressing vol + negative gamma — fragile melt-up "
                   "potential as dealers chase moves into lower vol",
    "IV_DOWN/pos": "compressing vol + positive gamma — calm drift, "
                   "dealers stabilize price (mean-revert friendly)",
    "IV_FLAT/neg": "flat vol + negative gamma — dealers amplify breakouts "
                   "when they happen; otherwise dormant",
    "IV_FLAT/pos": "flat vol + positive gamma — classic pin regime "
                   "(magnets dominate; breakouts struggle)",
}
