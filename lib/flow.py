"""Flow alert consumer — connects to Bullflow live SSE stream and stores alerts.

Filters incoming alerts to our watchlist tickers so the DB stays small.
"""
from __future__ import annotations

import logging
import time
from typing import Iterable

from .bullflow import Bullflow, FlowAlert
from .config import ALL_TICKERS
from .snapshots import save_flow_alert
from .flow_quality import classify_alert
from .trade_picker import alert_to_trade_plan
from .journal import journal_alert
from .paper_trader import consider_alert as paper_consider_alert

log = logging.getLogger("flow")


def _maybe_journal(alert: FlowAlert) -> None:
    """If alert is MEGA/grenade tier, snapshot it into alert_journal for forward tracking."""
    alert_dict = {
        "symbol": alert.symbol,
        "alert_name": alert.alert_name,
        "alert_premium": alert.alert_premium,
        "average_fill_price": alert.average_fill_price,
        "is_call": alert.is_call,
        "strike": alert.strike,
        "captured_at": alert.timestamp or alert.received_at,
        "timestamp": alert.timestamp,
        "underlying": alert.underlying,
    }
    cls = classify_alert(alert_dict)
    tier = cls.get("tier", "normal")
    if tier not in ("mega", "grenade"):
        return
    plan = alert_to_trade_plan(alert_dict)
    if plan is None:
        return
    try:
        if journal_alert(alert.id, alert_dict, plan.to_dict(), tier):
            log.info("  📓 JOURNALED [%s] %s — entry $%.2f T1 $%.2f T2 $%.2f SL $%.2f",
                     tier.upper(), plan.contract_label,
                     plan.entry_premium, plan.target_1_premium,
                     plan.target_2_premium, plan.stop_premium)
    except Exception as e:
        log.warning("  journal capture failed: %s", e)

    # Paper trader: also consider taking this trade with the system's $500 bankroll.
    # Note: we don't know the conflict status of the GEX setups here (that requires
    # an analysis lookup), so we pass False — the setup-side hook handles conflicts.
    try:
        paper_consider_alert(alert_dict, tier, plan.to_dict(), is_ticker_conflicted=False)
    except Exception as e:
        log.warning("  paper trade consideration failed: %s", e)


def run_stream(client: Bullflow | None = None, tickers: Iterable[str] = ALL_TICKERS) -> None:
    """Continuously consume the live alert stream, store matching alerts.

    Reconnects on disconnect with exponential backoff (capped at 60s).
    """
    client = client or Bullflow()
    ticker_set = {t.upper() for t in tickers}
    backoff = 2.0
    try:
        from .heartbeat import beat as _hb
    except Exception:
        _hb = None
    alert_count = 0
    last_beat = 0.0
    HEARTBEAT_GAP = 15.0   # throttle DB writes — beat at most every 15s
    while True:
        try:
            log.info("Connecting to live alert stream...")
            if _hb:
                _hb("flow_stream", status="ok", meta={"state": "connected", "alerts": alert_count})
                last_beat = time.time()
            for alert in client.stream_alerts():
                if _hb and (time.time() - last_beat) >= HEARTBEAT_GAP:
                    _hb("flow_stream", status="ok", meta={"state": "streaming", "alerts": alert_count})
                    last_beat = time.time()
                if alert.underlying.upper() not in ticker_set:
                    continue
                if save_flow_alert(alert):
                    alert_count += 1
                    log.info("FLOW %s %s %s %s @ $%.2f premium=$%.0f",
                             alert.alert_name, alert.underlying,
                             "C" if alert.is_call else "P",
                             f"${alert.strike}" if alert.strike else "?",
                             alert.average_fill_price, alert.alert_premium)
                    _maybe_journal(alert)
                    # BIG PRINT layer (2026-06-11): institutional-size single
                    # prints become tracked alerts with an ATM follow play.
                    try:
                        from .big_print import process_big_print
                        process_big_print(alert)
                    except Exception as _e:
                        log.debug("big print check failed: %s", _e)
            # generator exits = stream closed cleanly, reconnect
            log.warning("Alert stream ended cleanly, reconnecting in %.1fs", backoff)
        except Exception as e:
            log.error("Alert stream error: %s — reconnecting in %.1fs", e, backoff)
        time.sleep(backoff)
        backoff = min(60.0, backoff * 1.5)


def recent_alerts_summary(alerts: list[dict], since_minutes: int = 60) -> dict:
    """Aggregate alerts into a flow summary for a ticker."""
    cutoff = time.time() - since_minutes * 60
    recent = [a for a in alerts if a.get("captured_at", 0) >= cutoff]
    bullish = [a for a in recent if a.get("is_call")]
    bearish = [a for a in recent if not a.get("is_call")]
    bull_prem = sum(a.get("alert_premium", 0) for a in bullish)
    bear_prem = sum(a.get("alert_premium", 0) for a in bearish)
    return {
        "window_minutes": since_minutes,
        "total": len(recent),
        "bullish_count": len(bullish),
        "bearish_count": len(bearish),
        "bullish_premium": bull_prem,
        "bearish_premium": bear_prem,
        "net_premium": bull_prem - bear_prem,
        "sentiment": ("bullish" if bull_prem > bear_prem * 1.2
                      else "bearish" if bear_prem > bull_prem * 1.2
                      else "neutral"),
        "alerts": recent,
    }
