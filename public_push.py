"""Push the sanitized ShanSeeker snapshot to the VPS relay for the login-only site.

Every 60 s during 09:00-16:30 ET weekdays, every 10 min otherwise. Reads SHANSEEKER_PUSH_TOKEN and
SHANSEEKER_RELAY_URL from .env (the token is never printed). Kill file: KILL_PUBLIC_PUSH in this folder.
Run: pythonw public_push.py   (test: python public_push.py --once)
"""
import json
import logging
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
ET = ZoneInfo("America/New_York")
log = logging.getLogger("public_push")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def _env():
    out = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


def push_once(env) -> bool:
    from lib.public_export import build_payload
    body = json.dumps(build_payload()).encode()
    req = urllib.request.Request(env["SHANSEEKER_RELAY_URL"].rstrip("/") + "/push", data=body, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "X-Push-Token": env["SHANSEEKER_PUSH_TOKEN"]})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status == 200


def main():
    env = _env()
    once = "--once" in sys.argv
    last_err = None
    while True:
        if (ROOT / "KILL_PUBLIC_PUSH").exists():
            log.info("kill file present - exiting")
            return
        try:
            ok = push_once(env)
            if once:
                print("push ok" if ok else "push failed")
                return
            last_err = None
        except Exception as e:
            msg = f"{type(e).__name__}: {str(e)[:120]}"
            if msg != last_err:
                log.warning("push failed: %s", msg)
                last_err = msg
            if once:
                print("push failed:", msg)
                return
        n = datetime.now(ET)
        active = n.weekday() < 5 and 900 <= n.hour * 100 + n.minute <= 1630
        time.sleep(60 if active else 600)


if __name__ == "__main__":
    main()
