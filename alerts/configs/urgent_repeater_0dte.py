"""Urgent Repeater on 0DTE.

A "Repeater" = same strike hit again by smart money. "Urgent" adds the
time-pressure signal. 0DTE filtering ensures we're scoring same-day decay
bets, where dealer gamma is highest.

If this scores high, the urgency tag adds real alpha vs plain repeater.
"""
from lib.alert_lab import AlertConfig

CONFIG = AlertConfig(
    name="urgent_repeater_0dte",
    hypothesis="Urgent Repeater alerts on 0DTE = highest single-name hit rate",
    alert_names=["Urgent Repeater", "Bullflow Repeater"],
    min_premium=100_000,
    max_dte=0,
)
