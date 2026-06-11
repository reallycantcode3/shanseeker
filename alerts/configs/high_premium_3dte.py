"""ANY alert ≥$1M premium + ≤3 DTE.

Pure premium-size filter — ignore the alert name entirely. The hypothesis is
that a million-dollar bet on a short-dated contract is informative regardless
of how Bullflow labeled it. Tests whether premium size alone is sufficient
signal vs the curated alert-name taxonomy.
"""
from lib.alert_lab import AlertConfig

CONFIG = AlertConfig(
    name="high_premium_3dte",
    hypothesis="Any alert ≥$1M + ≤3 DTE outperforms — premium size is the real signal",
    min_premium=1_000_000,
    max_dte=3,
)
