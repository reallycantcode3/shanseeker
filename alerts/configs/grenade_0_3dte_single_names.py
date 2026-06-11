"""Grenade Trade + ≤3 DTE single-name focus.

Our `flow_quality.classify_alert()` already calls these "grenade" tier based on
backtest evidence (+85.7% avg peak return). This config asks: does the grenade
classification hold up specifically on our trimmed single-name watchlist?

If composite score is high, our grenade tier is well-calibrated.
If composite score is low, we may need to retune flow_quality.
"""
from lib.alert_lab import AlertConfig

CONFIG = AlertConfig(
    name="grenade_0_3dte_single_names",
    hypothesis="Grenade Trade alerts on ≤3 DTE single names → highest hit rate × peak return",
    alert_names=["Grenade Trade"],
    min_premium=250_000,
    max_dte=3,
)
