"""Alert Lab — hypothesis-driven Bullflow alert configuration + backtesting.

The lab lets you express a candidate alert as a Python config, run it through
Bullflow's historical replay over multiple dates, score by peak return AND
price-action confluence (did one of our reversal setups fire near the alert?),
and compare configs side-by-side to decide which to promote to live alerts.

Workflow:
    1. Write a config in `alerts/configs/<name>.py` (subclass of AlertConfig)
    2. python alert_lab_cli.py --dates 2026-05-08,2026-05-11,2026-05-14
    3. Open http://127.0.0.1:5001/lab to see the comparison
    4. Promote winners via /create-alert (Phase B, after schema confirmed)
"""
