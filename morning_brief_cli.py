"""Generate the morning brief headlessly — for a 9:20 AM ET scheduled run.

Gathers the same context the /today AI panel uses (index regimes, watchlist GEX,
premarket hot-adds, overnight flow, PROVEN-edge setups firing) and calls Claude
to synthesize it, persisting to the ai_notes table. The /today page then shows
the cached brief instantly when you open it.

Schedule it (Windows Task Scheduler, local machine time — assumed ET):

    schtasks /Create /SC WEEKLY /D MON,TUE,WED,THU,FRI /ST 09:20 ^
      /TN "Mimir Morning Brief" ^
      /TR "python \"C:\\Users\\Shan\\Desktop\\Claude Projects\\ShanSeeker\\morning_brief_cli.py\""

Run once now to test:

    python morning_brief_cli.py
"""
from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

# Make this runnable from any working directory (Task Scheduler launches in
# system32) — put the project root on sys.path before importing lib/web.
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lib.logging_setup import setup_logging
from lib.snapshots import init_db


def main() -> int:
    init_db()
    setup_logging("morning_brief")
    log = logging.getLogger("morning_brief")

    from lib.ai_synth import ai_available, generate_morning_brief
    if not ai_available():
        log.error("ANTHROPIC_API_KEY not set — cannot generate brief.")
        return 1

    # Reuse the exact context-gathering the web route uses. Importing web.app
    # does NOT start the Flask server (that's behind __main__), it just gives us
    # the helper functions.
    try:
        from web.app import _gather_morning_context
    except Exception as e:
        log.error("Could not import context gatherer: %s", e)
        return 1

    t0 = time.time()
    log.info("Gathering morning context...")
    try:
        ctx = _gather_morning_context()
    except Exception as e:
        log.error("Context gathering failed: %s", e)
        return 1

    log.info("Calling Claude for synthesis...")
    result = generate_morning_brief(ctx)
    if result is None:
        log.error("Synthesis returned None — check API key / logs.")
        return 1

    log.info("Morning brief generated in %.1fs (%d in / %d out, ~$%.4f):",
             time.time() - t0, result.get("input_tokens", 0),
             result.get("output_tokens", 0), result.get("cost_usd", 0))
    # Echo the brief to stdout/log so the scheduled-task history shows it
    for line in result["text"].splitlines():
        log.info("  %s", line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
