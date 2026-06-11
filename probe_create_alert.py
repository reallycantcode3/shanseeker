"""Bullflow /create-alert schema probe — run during market hours tomorrow.

Approach:
  1. Try N candidate POST body shapes against the create-alert endpoint
  2. Log each (path, body, status, response) verbatim
  3. The first 200/201 tells us the right shape; 400s tell us the missing fields

Usage:
    python probe_create_alert.py

Safety:
  - Each probe uses a unique throwaway name with timestamp
  - We try multiple candidate paths in case /v1/alerts/create isn't the right URL
  - Stops on first 200/201 (the schema we want)
  - Capturing JSON requires the alert key — uses .env BULLFLOW_API_KEY
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime

# Load .env explicitly
from lib.config import BULLFLOW_API_KEY, BULLFLOW_BASE

if not BULLFLOW_API_KEY:
    print("ERROR: BULLFLOW_API_KEY not set in .env")
    sys.exit(1)

import requests

session = requests.Session()
# Bullflow auth is via `key` query param (their existing /v1/data/* endpoints
# use it), NOT Bearer header. The Bearer is harmless but key is required.
session.headers.update({"Authorization": f"Bearer {BULLFLOW_API_KEY}"})
AUTH_PARAMS = {"key": BULLFLOW_API_KEY}

stamp = datetime.now().strftime("%H%M%S")
TEST_UNDERLYING = "SPY"
TEST_TRIGGER = 999.99   # absurd level so the alert never actually fires

# Candidate endpoint paths. Bullflow announcement called it "Custom alert SEND"
# so trying SEND-prefixed variants. Their working endpoints use /v1/streaming/...
# and /v1/data/... — including those namespaces too.
CANDIDATE_PATHS = [
    # /v1/data/* — the namespace where ALL working Bullflow data endpoints live
    "/v1/data/createAlert",
    "/v1/data/createalert",
    "/v1/data/create-alert",
    "/v1/data/customAlert",
    "/v1/data/customalert",
    "/v1/data/customAlerts",
    "/v1/data/sendAlert",
    "/v1/data/alert",
    "/v1/data/alerts",
    "/v1/data/setAlert",
    # Send-prefixed
    "/v1/alerts/send",
    "/v1/send-alert",
    "/v1/custom-alerts/send",
    "/v1/customalerts/send",
    "/v1/notifications/send",
    # Streaming namespace (where SSE alerts live)
    "/v1/streaming/alerts/create",
    "/v1/streaming/alerts/send",
    "/v1/streaming/create-alert",
    # Plain word variants
    "/v1/notification",
    "/v1/notifications",
    "/v1/trigger",
    "/v1/triggers",
    "/v1/triggers/create",
    "/v1/webhooks/alerts",
    # Original candidates (kept for completeness)
    "/v1/alerts/create",
    "/v1/create-alert",
    "/v1/alerts",
    "/v1/custom-alerts",
    "/v1/custom-alerts/create",
    "/v1/alerts/custom",
]

# Candidate body shapes — most common REST patterns first
def _bodies():
    base_name = f"mimir-probe-{stamp}"
    return [
        ("flat-simple",
         {"name": base_name + "-A", "symbol": TEST_UNDERLYING,
          "type": "price_above", "value": TEST_TRIGGER}),
        ("flat-trigger",
         {"name": base_name + "-B", "underlying": TEST_UNDERLYING,
          "trigger": TEST_TRIGGER, "side": "above"}),
        ("flat-direction",
         {"name": base_name + "-C", "underlying": TEST_UNDERLYING,
          "price": TEST_TRIGGER, "direction": "above"}),
        ("nested-trigger",
         {"name": base_name + "-D",
          "trigger": {"underlying": TEST_UNDERLYING, "type": "price",
                       "operator": "gte", "value": TEST_TRIGGER}}),
        ("filters-style",
         {"name": base_name + "-E",
          "filters": {"underlying": TEST_UNDERLYING,
                       "price": {"gte": TEST_TRIGGER}}}),
        ("alertName-style",
         {"alertName": base_name + "-F", "underlyingTicker": TEST_UNDERLYING,
          "priceAbove": TEST_TRIGGER}),
        ("type-symbol-shape",
         {"name": base_name + "-G", "type": "PRICE",
          "symbol": TEST_UNDERLYING, "op": "above", "price": TEST_TRIGGER}),
        ("alertType-shape",
         {"name": base_name + "-H", "alertType": "price_trigger",
          "underlying": TEST_UNDERLYING, "trigger": TEST_TRIGGER,
          "side": "above"}),
    ]


def probe(path: str, label: str, body: dict) -> tuple[int, str]:
    url = f"{BULLFLOW_BASE}{path}"
    try:
        r = session.post(url, params=AUTH_PARAMS, json=body, timeout=8)
        try:
            txt = json.dumps(r.json(), indent=2)
        except Exception:
            txt = r.text
        return r.status_code, txt[:1500]
    except Exception as e:
        return -1, f"EXCEPTION: {e}"


def main():
    print(f"Bullflow probe — base={BULLFLOW_BASE}, key={BULLFLOW_API_KEY[:12]}...")
    print(f"Testing {len(CANDIDATE_PATHS)} paths x {len(_bodies())} body shapes")
    print(f"Probe time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 70)

    winner = None
    response_log = []

    for path in CANDIDATE_PATHS:
        for label, body in _bodies():
            status, response_text = probe(path, label, body)
            tag = f"{path:35} {label:20}"
            response_log.append((tag, status, response_text, body))
            if status in (200, 201):
                print(f"\n>>> SUCCESS <<< {tag} -> {status}")
                print(f"    Body sent: {json.dumps(body, indent=2)}")
                print(f"    Response:  {response_text}")
                winner = (path, label, body, response_text)
                break
            else:
                # Just show status + first line of response
                first_line = response_text.split('\n', 1)[0][:80] if response_text else ""
                print(f"  {tag} -> {status:>4}  {first_line}")
        if winner:
            break
        time.sleep(0.3)   # tiny pause between paths to avoid spamming

    print("\n" + "=" * 70)
    if winner:
        path, label, body, response_text = winner
        print(f"WINNER: path={path}, body shape={label}")
        print(f"Update lib/bullflow_alerts.py:")
        print(f"  CREATE_ALERT_PATH = {path!r}")
        print(f"  _build_price_trigger_body() should output: {json.dumps(body, indent=2)}")
    else:
        print("No 200/201 from any combination. Most informative failures:")
        # Group by status code to see the most common error
        from collections import Counter
        codes = Counter(s for _, s, _, _ in response_log)
        print(f"\nStatus code distribution: {dict(codes)}")
        # Show the most-detailed 400 responses (likely contain schema hints)
        print("\nTop 5 most-informative 400 responses (look for missing-field hints):")
        four_hundreds = [(t, s, txt) for t, s, txt, _ in response_log
                          if s in (400, 422) and txt and len(txt) > 50]
        four_hundreds.sort(key=lambda x: -len(x[2]))
        for tag, status, text in four_hundreds[:5]:
            print(f"\n--- {tag} ({status}) ---")
            print(text[:600])
        # If everything is 404 we have the wrong PATH, not the wrong body
        if codes.get(404, 0) > len(response_log) * 0.7:
            print("\n>>> Most responses are 404 — the endpoint PATH is wrong, not the body.")
            print(">>> Check Bullflow API docs for the correct create-alert URL.")
        elif codes.get(401, 0) > 0 or codes.get(403, 0) > 0:
            print("\n>>> AUTH failure — check that BULLFLOW_API_KEY has create-alert permissions.")


if __name__ == "__main__":
    main()
