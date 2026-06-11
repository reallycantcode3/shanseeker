"""Live flow alert consumer entry point.

Run alongside shanseeker.py:
    python flow_stream.py
"""
from __future__ import annotations

from lib.logging_setup import setup_logging
from lib.heartbeat import start as hb_start
from lib.flow import run_stream

if __name__ == "__main__":
    setup_logging("flow_stream")
    hb_start("flow_stream")
    run_stream()
