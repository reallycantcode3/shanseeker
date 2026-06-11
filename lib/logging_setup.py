"""Shared logging setup — stdout + rotating file, so overnight runs leave a trail.

Before this, shanseeker.py and flow_stream.py only logged to stdout: if the
collector died at 3am there was zero forensic record. Now every process also
writes to data/logs/<name>.log (5MB × 5 rotations).
"""
from __future__ import annotations

import logging
import logging.handlers
from pathlib import Path

from .config import ROOT

LOG_DIR = ROOT / "data" / "logs"
_FMT = logging.Formatter(
    "%(asctime)s %(levelname)-7s %(name)s %(message)s", "%Y-%m-%d %H:%M:%S"
)


def setup_logging(name: str, level: int = logging.INFO) -> logging.Logger:
    """Configure the root logger with stdout + a rotating file handler.

    Idempotent: safe to call more than once (won't stack duplicate handlers).
    `name` becomes the log filename (data/logs/<name>.log).
    """
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(level)

    # Stream handler (stdout) — add once
    if not any(isinstance(h, logging.StreamHandler)
               and not isinstance(h, logging.handlers.RotatingFileHandler)
               for h in root.handlers):
        sh = logging.StreamHandler()
        sh.setFormatter(_FMT)
        root.addHandler(sh)

    # Rotating file handler — add once per name
    fpath = LOG_DIR / f"{name}.log"
    already = any(
        isinstance(h, logging.handlers.RotatingFileHandler)
        and getattr(h, "_mimir_name", None) == name
        for h in root.handlers
    )
    if not already:
        fh = logging.handlers.RotatingFileHandler(
            fpath, maxBytes=5_000_000, backupCount=5, encoding="utf-8"
        )
        fh.setFormatter(_FMT)
        fh._mimir_name = name  # tag so we don't re-add
        root.addHandler(fh)

    return root
