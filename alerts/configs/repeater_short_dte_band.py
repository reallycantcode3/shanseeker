"""Plain Repeater — but only ≤5 DTE.

Tests whether the standard Repeater outperforms when we constrain to short-DTE.
Bullflow surfaces repeaters across all DTEs; we suspect the long-dated ones drag
the average down. This config isolates the short-DTE repeater band.
"""
from lib.alert_lab import AlertConfig

CONFIG = AlertConfig(
    name="repeater_short_dte_band",
    hypothesis="Repeater alerts ≤5 DTE strongly outperform all-DTE repeaters",
    alert_names=["Bullflow Repeater", "Repeater"],
    min_premium=100_000,
    max_dte=5,
)
