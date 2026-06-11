"""Sizable Sweep ≥$500K + ≤3 DTE.

Sweeps split an order across exchanges to fill fast → urgent positioning.
Our flow_quality currently calls $500K+ sweeps with ≤5 DTE a "grenade." This
config tightens to ≤3 DTE to see if the shorter band has stronger PA confluence.
"""
from lib.alert_lab import AlertConfig

CONFIG = AlertConfig(
    name="sweep_500k_3dte",
    hypothesis="Sizable Sweep ≥$500K + ≤3 DTE wins more often than longer-DTE sweeps",
    alert_names=["Sizable Sweep"],
    min_premium=500_000,
    max_dte=3,
)
