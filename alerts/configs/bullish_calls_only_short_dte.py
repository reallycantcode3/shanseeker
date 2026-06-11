"""Bullish-direction-only — ≤3 DTE calls only, any quality flow.

ShanSeeker is specifically focused on short-term CALL trades right now. This
config narrows the lab to only what we'd actually trade: short-dated calls.
Filter is intentionally loose on alert name to capture the full call flow,
then we sort by composite score to see which call-flow patterns work best.
"""
from lib.alert_lab import AlertConfig

CONFIG = AlertConfig(
    name="bullish_calls_only_short_dte",
    hypothesis="Any short-DTE call flow on the watchlist — establishes call-side baseline",
    direction="bullish",
    min_premium=100_000,
    max_dte=3,
)
