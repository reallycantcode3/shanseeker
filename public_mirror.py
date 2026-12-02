"""Mirror the real ShanSeeker pages to the login-only friends site (2026-12-01).

Fetches pages + the GET data endpoints their JavaScript calls from the running local app
(http://127.0.0.1:5001), injects a read-only layer into every HTML page, and pushes only the files
that changed to the VPS relay (/mbatch). The Vercel site serves them behind its login.

Read-only layer (injected at the top of <head>):
  - any non-GET fetch / form POST is blocked with a "read-only shared view" note
  - setInterval polling is slowed to >= 60 s (data refreshes once a minute anyway)
  - a thin banner: "Shared view - read-only - data as of HH:MM ET"

Schedule: core pages + data every 60 s in 09:00-16:30 ET weekdays (10 min otherwise); ticker pages
rotate 6 per cycle (all 51 about every 9 min); swing drill-downs and style.css every 30 min.
Kill file: KILL_PUBLIC_MIRROR. Run: pythonw public_mirror.py   (test: python public_mirror.py --once)
"""
import base64
import hashlib
import json
import logging
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
ET = ZoneInfo("America/New_York")
LOCAL = "http://127.0.0.1:5001"
MAX_ITEM = 4 * 1024 * 1024          # Vercel function response limit is 4.5 MB
BATCH_BYTES = 12 * 1024 * 1024
log = logging.getLogger("public_mirror")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

CORE = [
    "/", "/today", "/moc", "/performance", "/paper", "/opportunity-scanner", "/premarket", "/swing", "/scan",
    "/alerts-log", "/alerts-log?view=shown", "/alerts-log?view=quiet", "/alerts-log?view=all",
    "/alerts-log?days=1", "/alerts-log?days=1&view=all",
    "/api/sidebar", "/api/pulse", "/api/trade-now", "/api/day-plan", "/api/candidates", "/api/big-prints",
    "/api/absurd-movers", "/api/feeds", "/api/moc", "/api/swing/status", "/api/premarket/status",
    "/api/ai/usage", "/api/ai/status", "/api/ai/latest/pulse", "/api/swing/trades/count",
    "/api/swing/trades?status=watching", "/api/gex-scan?scope=watchlist", "/api/gex-scan?scope=core",
    "/api/gex-scan?scope=universe", "/api/game-plan", "/health",
]
PER_TICKER = ["/ticker/{t}", "/api/quote/{t}", "/api/gex-flow/{t}", "/api/ai/latest/explain?ticker={t}"]
SLOW = ["/static/style.css"]
SWING_PER_PICK = ["/api/swing/ticker/{t}", "/api/swing/chart/{t}"]

SHIM = """<script>/* ShanSeeker shared view: read-only */
(function(){
  var _si = window.setInterval; window.setInterval = function(f, ms){ var a = [].slice.call(arguments, 2); return _si.apply(window, [f, Math.max(ms || 0, 60000)].concat(a)); };
  function note(){ try { var n = document.getElementById('ss-ro-note'); if(!n){ n = document.createElement('div'); n.id='ss-ro-note';
    n.style.cssText='position:fixed;bottom:16px;left:50%;transform:translateX(-50%);background:#e0a52b;color:#111;padding:8px 14px;border-radius:8px;font:600 13px system-ui;z-index:99999';
    document.body.appendChild(n);} n.textContent='Shared view is read-only'; n.style.display='block'; setTimeout(function(){ n.style.display='none'; }, 2200); } catch(e){} }
  var _f = window.fetch; window.fetch = function(u, o){ var m = ((o && o.method) || 'GET').toUpperCase();
    if (m !== 'GET' && m !== 'HEAD') { note(); return Promise.resolve(new Response(JSON.stringify({ok:false, error:'read-only shared view'}), {status:403, headers:{'Content-Type':'application/json'}})); }
    return _f.apply(window, arguments); };
  document.addEventListener('submit', function(e){ var f = e.target; if ((f.method || 'get').toLowerCase() !== 'get') { e.preventDefault(); note(); } }, true);
  document.addEventListener('DOMContentLoaded', function(){ var b = document.createElement('div');
    b.style.cssText='background:#1b2030;color:#9aa3b5;font:12px ui-monospace,Menlo,monospace;padding:4px 12px;text-align:center;border-bottom:1px solid #2a3142';
    b.innerHTML='Shared view &middot; read-only &middot; data as of __ASOF__ &middot; <a href="#" style="color:#9aa3b5" id="ss-out">sign out</a>';
    document.body.insertBefore(b, document.body.firstChild);
    document.getElementById('ss-out').onclick = function(){ _f('/api/login', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({action:'logout'})}).then(function(){ location.replace('/login.html'); }); return false; };
  });
})();</script>"""


def _env():
    out = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"')
    return out


def key(path_q: str) -> str:
    return hashlib.sha1(path_q.encode()).hexdigest()


def fetch_local(path_q: str):
    try:
        with urllib.request.urlopen(LOCAL + path_q, timeout=60) as r:
            if r.status != 200:
                return None
            return r.headers.get("Content-Type", "application/octet-stream"), r.read()
    except Exception as e:
        log.debug("local %s failed: %s", path_q, e)
        return None


def transform(ct: str, body: bytes) -> bytes:
    if "text/html" not in ct:
        return body
    html = body.decode("utf-8", "replace")
    shim = SHIM.replace("__ASOF__", datetime.now(ET).strftime("%H:%M ET"))
    i = html.lower().find("<head>")
    html = html[:i + 6] + shim + html[i + 6:] if i >= 0 else shim + html
    return html.encode("utf-8")


class Mirror:
    def __init__(self, env):
        self.env = env
        self.sent: dict[str, str] = {}     # key -> sha1 of body last pushed
        self.rot = 0
        self.last_slow = 0.0

    def tickers(self):
        from lib.config import current_watchlist
        return current_watchlist()

    def swing_picks(self):
        d = fetch_local("/api/swing/latest")
        try:
            return [p["ticker"] for p in json.loads(d[1]).get("picks", [])][:20] if d else []
        except Exception:
            return []

    def cycle(self, full=False):
        paths = list(CORE)
        tk = self.tickers()
        n = len(tk) if full else 6
        for i in range(n):
            t = tk[(self.rot + i) % len(tk)]
            paths += [p.format(t=t) for p in PER_TICKER]
        self.rot = (self.rot + n) % max(len(tk), 1)
        if full or time.time() - self.last_slow > 1800:
            paths += SLOW + [p.format(t=t) for t in self.swing_picks() for p in SWING_PER_PICK]
            self.last_slow = time.time()
        items, size = [], 0
        for pq in paths:
            got = fetch_local(pq)
            if not got:
                continue
            ct, body = got
            if len(body) > MAX_ITEM:
                log.info("skip %s (%d KB > 4 MB)", pq, len(body) // 1024)
                continue
            h = hashlib.sha1(body).hexdigest()
            k = key(pq)
            if self.sent.get(k) == h and "text/html" not in ct:
                continue          # unchanged data; HTML always re-sent (its "as of" stamp moves)
            out = transform(ct, body)
            items.append({"k": k, "ct": ct, "b64": base64.b64encode(out).decode(), "_h": h})
            size += len(out)
            if size > BATCH_BYTES:
                self.push(items); items, size = [], 0
        if items:
            self.push(items)
        return len(paths)

    def push(self, items):
        body = json.dumps({"items": [{k: v for k, v in it.items() if k != "_h"} for it in items]}).encode()
        req = urllib.request.Request(self.env["SHANSEEKER_RELAY_URL"].rstrip("/") + "/mbatch", data=body, method="POST",
                                     headers={"Content-Type": "application/json",
                                              "X-Push-Token": self.env["SHANSEEKER_PUSH_TOKEN"]})
        with urllib.request.urlopen(req, timeout=60) as r:
            if r.status == 200:
                for it in items:
                    self.sent[it["k"]] = it["_h"]


def main():
    m = Mirror(_env())
    once = "--once" in sys.argv
    first = True
    last_err = None
    while True:
        if (ROOT / "KILL_PUBLIC_MIRROR").exists():
            log.info("kill file present - exiting")
            return
        try:
            n = m.cycle(full=first)
            first = False
            last_err = None
            if once:
                print(f"mirror ok: {n} paths, {len(m.sent)} stored")
                return
        except Exception as e:
            msg = f"{type(e).__name__}: {str(e)[:160]}"
            if msg != last_err:
                log.warning("mirror cycle failed: %s", msg)
                last_err = msg
            if once:
                print("mirror failed:", msg)
                return
        now = datetime.now(ET)
        active = now.weekday() < 5 and 900 <= now.hour * 100 + now.minute <= 1630
        time.sleep(60 if active else 600)


if __name__ == "__main__":
    main()
