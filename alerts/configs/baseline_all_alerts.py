"""Baseline — every alert that fires on the watchlist.

This is the control group. Every other config should beat this one's composite
score, otherwise filtering isn't adding any alpha.
"""
from lib.alert_lab import AlertConfig

CONFIG = AlertConfig(
    name="baseline_all_alerts",
    hypothesis="No filtering — all alerts on watchlist tickers. Control group.",
)
