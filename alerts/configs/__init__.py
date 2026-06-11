"""Hypothesis-driven Bullflow alert configurations.

Each file in this directory defines one or more `AlertConfig` objects that the
lab will backtest. The convention:

    # alerts/configs/my_hypothesis.py
    from lib.alert_lab import AlertConfig

    CONFIG = AlertConfig(
        name="my_hypothesis",
        hypothesis="One-line bet being tested",
        ...
    )

`CONFIG` (singular) or `CONFIGS` (a list) are both auto-discovered by
`lib.alert_lab.load_configs()`.

Naming: snake_case, descriptive of the bet (not just "config_1").
"""
