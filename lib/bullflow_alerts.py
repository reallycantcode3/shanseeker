"""Bullflow alert management — /create-alert + /custom-alerts wrappers.

STATUS: schema-pending. Bullflow raised the daily alert quota to 5000 (was 1000)
on 2026-06-03. We've built the END-TO-END wiring (create_price_trigger_alert is
called by paper_trader when a position opens, fires graceful no-op if schema
mismatch), but the actual POST body shape is unconfirmed.

To go live:
1. Confirm Bullflow's POST body shape for /create-alert (via their support,
   docs, or a single manual curl).
2. Update `_build_price_trigger_body()` below to match.
3. Flip `CREATE_ALERTS_ENABLED = True`.

Until then, the wiring is silent — create_alert returns None and logs DEBUG.
Paper trader keeps polling-based exits as the fallback (current behavior).
"""
from __future__ import annotations

import logging
import os
import time
from typing import Optional

from .bullflow import Bullflow

log = logging.getLogger("bullflow_alerts")

# Feature flag — flip to True once the request body shape is confirmed against
# a live POST. Until then the wiring fires no-ops.
CREATE_ALERTS_ENABLED = os.getenv("BULLFLOW_CREATE_ALERTS", "0") == "1"

# Best-guess endpoint URL — overridable via env once you confirm.
CREATE_ALERT_PATH = os.getenv("BULLFLOW_CREATE_ALERT_PATH", "/v1/alerts/create")
LIST_ALERTS_PATH = os.getenv("BULLFLOW_LIST_ALERTS_PATH", "/v1/alerts/custom")
DELETE_ALERT_PATH_TMPL = os.getenv("BULLFLOW_DELETE_ALERT_PATH", "/v1/alerts/{id}")

REQUEST_TIMEOUT = 5.0


def _build_price_trigger_body(*, name: str, underlying: str,
                                trigger_price: float, direction: str,
                                expiry_unix: Optional[float] = None,
                                meta: Optional[dict] = None) -> dict:
    """Best-guess POST body for Bullflow /create-alert price-trigger alerts.

    UPDATE THIS function once you confirm the actual schema. Common shapes:

      { "name": "AAPL stop", "underlying": "AAPL", "trigger": 310.50,
        "side": "below", "expiresAt": "2026-06-04T20:00:00Z" }

      { "alert": { "type": "price", "underlying": "AAPL", "level": 310.50,
                    "direction": "down" }, "name": "..." }

      { "type": "PRICE", "symbol": "AAPL", "price": 310.50, "op": "lte" }

    Without confirmed docs we ship a defensive shape that includes the most
    common field names. The endpoint will likely 400 if the shape is wrong;
    we log the 400 body verbatim so you can iterate.
    """
    side = "below" if direction == "bullish" else "above"   # stop levels
    body = {
        "name": name,
        "underlying": underlying.upper(),
        "trigger": float(trigger_price),
        "price": float(trigger_price),
        "side": side,
        "direction": side,
        "type": "price",
        "alertType": "price_trigger",
    }
    if expiry_unix:
        body["expiresAt"] = int(expiry_unix)
        body["expiry"] = int(expiry_unix)
    if meta:
        body["meta"] = meta
    return body


def create_price_trigger_alert(*, name: str, underlying: str,
                                 trigger_price: float, direction: str,
                                 expiry_unix: Optional[float] = None,
                                 meta: Optional[dict] = None,
                                 client: Optional[Bullflow] = None) -> Optional[dict]:
    """Create a Bullflow alert that fires when `underlying` crosses `trigger_price`.

    Returns the parsed JSON response on success, None on no-op (disabled) or
    failure (logged). Never raises — failure must not break the paper trader.

    `direction`: 'bullish' (alert when price drops to stop — protective)
                  'bearish' (alert when price rises to stop)
    """
    if not CREATE_ALERTS_ENABLED:
        log.debug("create_price_trigger_alert disabled (BULLFLOW_CREATE_ALERTS != 1); skip")
        return None
    client = client or Bullflow()
    body = _build_price_trigger_body(
        name=name, underlying=underlying, trigger_price=trigger_price,
        direction=direction, expiry_unix=expiry_unix, meta=meta,
    )
    url = f"{client.base}{CREATE_ALERT_PATH}"
    try:
        r = client.s.post(url, json=body, timeout=REQUEST_TIMEOUT,
                           headers={"Authorization": f"Bearer {client.key}"})
        if r.status_code in (200, 201):
            try:
                return r.json()
            except Exception:
                return {"status": "ok"}
        log.warning("create_price_trigger_alert: %s returned %s — body: %s",
                    url, r.status_code, r.text[:200])
        return None
    except Exception as e:
        log.debug("create_price_trigger_alert exception: %s", e)
        return None


def list_custom_alerts(client: Optional[Bullflow] = None) -> list[dict]:
    """List user-created alerts. Best-guess GET implementation."""
    if not CREATE_ALERTS_ENABLED:
        return []
    client = client or Bullflow()
    try:
        r = client.s.get(f"{client.base}{LIST_ALERTS_PATH}", timeout=REQUEST_TIMEOUT,
                          headers={"Authorization": f"Bearer {client.key}"})
        if r.status_code == 200:
            data = r.json()
            return data if isinstance(data, list) else data.get("alerts", [])
        log.warning("list_custom_alerts: %s returned %s", LIST_ALERTS_PATH, r.status_code)
    except Exception as e:
        log.debug("list_custom_alerts exception: %s", e)
    return []


def delete_alert(alert_id: str, client: Optional[Bullflow] = None) -> bool:
    """Retire an alert. Best-guess DELETE."""
    if not CREATE_ALERTS_ENABLED:
        return False
    client = client or Bullflow()
    try:
        path = DELETE_ALERT_PATH_TMPL.replace("{id}", str(alert_id))
        r = client.s.delete(f"{client.base}{path}", timeout=REQUEST_TIMEOUT,
                             headers={"Authorization": f"Bearer {client.key}"})
        return r.status_code in (200, 204)
    except Exception:
        return False


# Note: netvex moved to Bullflow.netvex() — it's a data endpoint, not an alert mgmt endpoint.
# Use: from lib.bullflow import Bullflow; Bullflow().netvex("NVDA")
