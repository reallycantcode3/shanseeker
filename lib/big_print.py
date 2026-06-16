"""BIG PRINT detector — single institutional-size prints from the flow stream.

Replicates the "BIG PRINT — BUY & FORGET" alert pattern (George Trading Bot
style) on our own Bullflow stream:

    🚨 BIG PRINT — TSLA $390C — 1,403 lots ($0.86M), 1DTE fast-money
    ▶ follow play: ATM same-expiry CALL @ live premium

What we derive from each Bullflow alert:
    lots  = alert_premium / (average_fill_price × 100)
    dte   = OCC symbol expiry − today
    class = 0-1 DTE → "fast-money", ≤7 → "weekly positioning", else "dated"

HONESTY NOTES (differences from the tool being replicated):
  1. DIRECTION IS AN ASSUMPTION. The feed carries premium + fill price, not
     aggressor side — a giant call print could be bought (bullish) OR sold
     (call overwrite). We assume bought, same as George's bot does; the
     thesis text says so. The outcome tracking will tell us if the
     assumption pays.
  2. UNVALIDATED. Every big print logs to alerts_log as setup_type
     'big_print' at fixed confidence 88 — tracked with full MFE/MAE +
     session-capped metrics, visible on Trade Now, but BELOW the auto-paper
     bar (95). It earns promotion with data, not with a screenshot.
  3. COVERAGE = whatever the user's Bullflow screener ("Shan" custom alert)
     streams. Index prints (SPY/QQQ/IWM/SPX) only appear if that screener
     includes them — that's Bullflow-side config, not code.
"""
from __future__ import annotations

import logging
import time
from datetime import date, datetime
from typing import Optional

log = logging.getLogger("big_print")

# Thresholds — RESHAPED 2026-06-11 PM after a $4.08M TSLA print stayed
# silent (only 750 lots — expensive contract — and the original rule
# required premium AND lots). Two ways in, mirroring how size actually
# expresses conviction:
#   DOLLARS, NOT LOTS, are the quality signal (40-print follow-play study,
#   2026-06-16): >=$1M-premium prints' ATM follow-play held +33% while
#   >=2000-lot prints held -28%. Lots is ANTI-predictive — the huge-lot
#   prints are cheap OTM "campaigns" that expire worthless; the expensive,
#   fewer-lot prints (deep-ITM, real positioning) hold value. So:
#   WHALE tier  — >=$1M premium: the quality print, qualifies on its own.
#   CAMPAIGN tier — >=$600k AND >=1000 lots: broad institutional positioning,
#                   lower follow-play quality, kept for measurement.
# The old pure-high-lots-low-dollar path is RETIRED (it admitted the trash).
WHALE_PREMIUM = 1_000_000       # >=$1M = WHALE tier (the +33% follow-play bucket)
CAMPAIGN_PREMIUM = 600_000      # campaign floor (raised from $400k — <$1M held -19%)
CAMPAIGN_LOTS = 1_000
FIXED_CONFIDENCE = 88           # tracked + visible, below the 95 auto-paper bar
DEDUP_HOURS = 4.0


def _rth_now() -> bool:
    import zoneinfo
    et = zoneinfo.ZoneInfo("America/New_York")
    n = datetime.now(et)
    if n.weekday() >= 5:
        return False
    return (n.hour, n.minute) >= (9, 30) and n.hour < 16


def _latest_spot(ticker: str) -> Optional[float]:
    from .snapshots import connect
    with connect() as c:
        r = c.execute(
            """SELECT spot_price, captured_at FROM snapshots
               WHERE ticker = ? ORDER BY captured_at DESC LIMIT 1""",
            (ticker.upper(),),
        ).fetchone()
    if r and (time.time() - r["captured_at"]) < 20 * 60:
        return float(r["spot_price"])
    return None


def process_big_print(alert) -> Optional[int]:
    """Check one streamed flow alert; if it qualifies as a BIG PRINT, log a
    tracked alerts_log entry (with ATM follow-play contract stamped) and
    return its id. None when it doesn't qualify / dedupes. Never raises."""
    try:
        return _process(alert)
    except Exception as e:
        log.warning("big print processing failed: %s", e)
        return None


def _process(alert) -> Optional[int]:
    premium = float(alert.alert_premium or 0)
    fill = float(alert.average_fill_price or 0)
    if fill <= 0:
        return None
    lots = premium / (fill * 100)
    is_whale = premium >= WHALE_PREMIUM
    is_campaign = premium >= CAMPAIGN_PREMIUM and lots >= CAMPAIGN_LOTS
    if not (is_whale or is_campaign):
        return None
    print_tier = "WHALE" if is_whale else "CAMPAIGN"
    if not _rth_now():
        return None

    from .option_symbol import (_parse_occ_symbol, occ_symbol,
                                 nearest_listed_expiry,
                                 current_option_premium_with_source)
    parsed = _parse_occ_symbol(alert.symbol)
    if not parsed:
        return None
    ticker, expiry, is_call, strike = parsed
    dte = (expiry - date.today()).days
    if dte < 0 or dte > 30:
        return None
    klass = ("fast-money" if dte <= 1
             else "weekly positioning" if dte <= 7 else "dated positioning")
    direction = "bullish" if is_call else "bearish"
    horizon = "0dte" if dte <= 1 else "weekly"

    spot = _latest_spot(ticker)
    if not spot:
        return None

    thesis = (f"BIG PRINT [{print_tier}]: {lots:,.0f} lots {ticker} {strike:g}"
              f"{'C' if is_call else 'P'} {expiry} (${premium/1e6:.2f}M, "
              f"{dte}DTE {klass}) — assuming BOUGHT → {direction} "
              f"(side inferred; MANAGE the follow-play, don't hold to expiry)")
    reasons = [
        f"{print_tier}: ${premium/1e6:.2f}M premium "
        f"({'≥$1M whale' if is_whale else '≥$600k campaign'})",
        f"{lots:,.0f} lots (fill ${fill:.2f}) — note: $ is the quality signal, "
        f"not lots",
        f"{dte}DTE = {klass}",
        "SET & MANAGE: follow-play study shows held-to-expiry surrenders ~82% "
        "of peak; sell the move",
        "direction assumes the print was bought — unverified",
    ]

    # TARGET MUST BE ON THE CORRECT SIDE OF SPOT (review find 2026-06-11):
    # a deep-ITM print's strike sits on the wrong side (e.g. a 450P whale
    # with spot at 388 → "bearish target 450" = instantly "hit"), poisoning
    # outcome tracking exactly like the old failed_break inverted-target
    # bug. Wrong-side strike → no price target; MFE/MAE still tracks.
    target = strike
    if (direction == "bullish" and strike <= spot) or \
       (direction == "bearish" and strike >= spot):
        target = None

    # NULL-target dedup guard (council find 2026-06-11): log_pushed_alert's
    # tolerance dedup coalesces NULL targets to 0, so a wrong-side print
    # (target=None) never dedupes against its right-side sibling from the
    # same campaign. Enforce our own campaign-level dedup: one big_print
    # alert per (ticker, direction) per DEDUP_HOURS regardless of target.
    from .snapshots import connect, log_pushed_alert_with_calibration
    with connect() as c:
        dup = c.execute(
            """SELECT id FROM alerts_log
               WHERE ticker = ? AND setup_type = 'big_print' AND direction = ?
               AND fired_at >= ? LIMIT 1""",
            (ticker.upper(), direction, time.time() - DEDUP_HOURS * 3600),
        ).fetchone()
    if dup:
        log.info("big print %s %s deduped against campaign alert #%d",
                 ticker, direction, dup["id"])
        return None
    sid = log_pushed_alert_with_calibration(
        ticker=ticker, setup_type="big_print", direction=direction,
        horizon=horizon, confidence=FIXED_CONFIDENCE,
        target_strike=target, entry_spot=spot,
        thesis=thesis, reasons=reasons, flow_count=1,
        dedup_hours=DEDUP_HOURS,
        raw_confidence=FIXED_CONFIDENCE,
        calibration_note="big_print fixed-conf 88 (unvalidated — earns "
                          "promotion via tracked outcomes)",
    )
    if sid is None:
        return None   # dedup — same print campaign already alerted

    # ATM follow play on the SAME expiry — the tradeable echo of the print.
    try:
        from .snapshots import stamp_option_premium_at_fire
        play_expiry = nearest_listed_expiry(ticker, expiry)
        play_strike = round(spot)   # chain lookup snaps to nearest listed strike
        play_sym = occ_symbol(ticker, play_expiry, is_call, play_strike)
        play_premium, src = current_option_premium_with_source(None, play_sym)
        if play_premium and play_premium > 0:
            stamp_option_premium_at_fire(
                sid, option_symbol=play_sym, premium=play_premium, source=src,
                strike=play_strike, is_call=is_call,
                dte=(play_expiry - date.today()).days)
    except Exception as e:
        log.debug("big print ATM play stamp failed: %s", e)

    log.info("🚨 BIG PRINT %s: %s — alert id=%d", ticker, thesis, sid)

    # Discord ping through the standard fire notifier (firehose channel).
    try:
        from .notifier import notify_setup_fire
        notify_setup_fire(
            ticker=ticker, setup_type="big_print", direction=direction,
            confidence=FIXED_CONFIDENCE, target_strike=strike,
            entry_spot=spot, thesis=thesis, reasons=reasons,
            horizon=horizon, alert_id=sid,
        )
    except Exception as e:
        log.debug("big print notify failed: %s", e)
    return sid
