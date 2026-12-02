"""15:48 ET MOC read to Telegram (Shan 2026-12-02: "send me a telegram message 3:48 every day with your final MOC
estimation and a contract suggestion"). Mechanical: same inputs -> same message, so every message can be graded.

Reads what the collector already recorded in moc_ticks (SPX, 0DTE gamma, ATM XSP quotes). Adds, read-only:
 - prior session SPX + SPXW net GEX sign: Bullflow eodGex, 2 calls (not the collector's netgex endpoint)
 - one strike further out on the lean side: Robinhood quote (rh_quotes, paced)
 - fallback when the ticks are stale (collector down): Bullflow last price, InsightSentry prior close, RH ATM quotes
Sends to the same Telegram chat as the lanes (token read from the Skylit Tracker secrets file, never printed).
Mute: "moc": false in George Shadow/rh_exec/telegram_policy.json. Log: moc_telegram table + data/logs/moc_telegram.log.
Usage: python moc_telegram.py [--dry | --regime]   (--dry prints, sends nothing; --regime only writes
data/moc_regime.json for the /moc page, run at 15:25 ET)
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
from datetime import date, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import moc  # noqa: E402

PROJ = HERE.parent
SECRETS = PROJ / "Skylit Tracker" / "extension" / "secrets.js"
POLICY = PROJ / "George Shadow" / "rh_exec" / "telegram_policy.json"
LOG = HERE / "data" / "logs" / "moc_telegram.log"
DRY = "--dry" in sys.argv


def log(msg: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write("%s %s\n" % (datetime.now(moc.ET).strftime("%Y-%m-%d %H:%M:%S"), msg))


def bullflow():
    """The shared Bullflow adapter (Bullflow Switch/bullflow.py reads its .env from its own folder)."""
    bdir = PROJ / "Bullflow Switch"
    if str(bdir) not in sys.path:
        sys.path.insert(0, str(bdir))
    cwd = os.getcwd()
    os.chdir(bdir)
    try:
        import bullflow as bf
        bf._key()
    finally:
        os.chdir(cwd)
    return bf


def prior_gamma(day: str) -> str | None:
    """Sign of the latest end-of-day SPX + SPXW net GEX dated before today (as H8 / A2)."""
    try:
        bf = bullflow()
        tot, got = 0.0, 0
        for tk in ("SPX", "SPXW"):
            x = bf.get("data/eodGex", ticker=tk, timeout=60)
            x = x.get("data", x)
            if str(x.get("date", ""))[:10] >= day:
                continue
            tot += sum(float(r.get("net_gex") or 0) for r in x.get("strikes") or [])
            got += 1
        return ("negative" if tot < 0 else "positive") if got == 2 else None
    except Exception as e:
        log("prior gamma failed: %s" % type(e).__name__)
        return None


def write_regime(day: str, reg: str | None) -> None:
    if reg:
        moc.REGIME_FILE.write_text(json.dumps({"day": day, "regime": reg, "written": time.time()}), encoding="utf-8")


def quote(sym: str) -> dict | None:
    try:
        from lib import rh_quotes
        return rh_quotes.option_quote(sym)
    except Exception:
        return None


def xsp(day: str, right: str, k: int) -> dict | None:
    d = date.fromisoformat(day)
    sym = "XSP%s%s%08d" % (d.strftime("%y%m%d"), right, k * 1000)
    q = quote(sym)
    if not q or not q.get("ask"):
        return None
    return {"symbol": sym, "root": "XSP", "right": right, "strike": float(k), "strike_spx": k * 10.0,
            "bid": q.get("bid"), "ask": q.get("ask"), "mult": 10.0}


def send(text: str) -> bool:
    try:
        pol = json.loads(POLICY.read_text(encoding="utf-8"))
        if pol.get("moc", True) is False:
            log("muted by policy")
            return True
    except Exception:
        pass
    try:
        src = SECRETS.read_text(encoding="utf-8")
        tok = re.search(r'telegramToken:\s*"([^"]+)"', src).group(1)
        chat = re.search(r'telegramChatId:\s*"([^"]+)"', src).group(1)
        req = urllib.request.Request("https://api.telegram.org/bot%s/sendMessage" % tok,
                                     data=json.dumps({"chat_id": chat, "text": text, "disable_web_page_preview": True}).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15).read()
        return True
    except Exception as e:
        log("telegram failed: %s" % type(e).__name__)      # never the URL: it holds the token
        return False


def save(rec: dict, text: str, sent: bool) -> None:
    c = sqlite3.connect(HERE / "data" / "snapshots.db", timeout=30)
    try:
        c.execute("CREATE TABLE IF NOT EXISTS moc_telegram (day TEXT PRIMARY KEY, sent_at REAL, lean INTEGER, spx REAL, "
                  "move_bps REAL, gamma_prior TEXT, typical_pts REAL, straddle_pts REAL, best TEXT, sent INTEGER, text TEXT)")
        c.execute("INSERT OR REPLACE INTO moc_telegram VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                  (rec["day"], time.time(), rec["lean"], rec["spx"], rec["move_bps"], rec["gamma_prior"], rec["typical_pts"],
                   rec["straddle_pts"], json.dumps(rec["best"]), int(sent), text))
        c.commit()
    finally:
        c.close()


def main() -> int:
    now = datetime.now(moc.ET)
    day = now.strftime("%Y-%m-%d")
    kind = moc.session_type(now.date())
    if "--regime" in sys.argv:
        reg = prior_gamma(day) if kind != "closed" else None
        write_regime(day, reg)
        log("%s: regime %s" % (day, reg))
        return 0
    if kind != "full" and not DRY:
        log("%s: %s session, nothing sent" % (day, kind))
        return 0
    if not DRY and not ((15, 40) <= (now.hour, now.minute) <= (15, 58)):
        # the task catches up after a reboot; a read sent after 15:58 is useless (0DTE closes at 16:00)
        log("%s: started at %s, outside 15:40-15:58, nothing sent" % (day, now.strftime("%H:%M")))
        return 0
    st = moc.state(now)
    spx, move, opts, stale = st.get("spx"), st.get("day_move_bps"), list(st.get("options") or []), False
    if not spx or (st.get("age_sec") or 1e9) > 120:
        stale = True
        try:
            bf = bullflow()
            spx = float(bf.last_price("SPX")[0])
        except Exception as e:
            log("fallback spot failed: %s" % type(e).__name__)
        pc = moc._prior_close(day)
        move = round((spx - pc) / pc * 1e4, 1) if spx and pc else None
        opts = []
    if not spx:
        text = "MOC read %s %s ET: no SPX price from any vendor. Nothing to compute." % (day, now.strftime("%H:%M"))
        ok = DRY or send(text)
        print(text)
        log("no price; sent=%s" % ok)
        return 1
    k = round(spx / 10.0)
    have = {(o.get("right"), int(o.get("strike") or 0)) for o in opts}
    for right in ("P", "C"):
        if (right, k) not in have:
            q = xsp(day, right, k)
            if q:
                opts.append(q)
    lean = moc.fade_lean(move)
    if lean:
        right = "P" if lean < 0 else "C"
        k2 = k - 1 if lean < 0 else k + 1               # one strike further out, cheaper
        q = xsp(day, right, k2)
        if q:
            opts.append(q)
    fwd = moc.forward_fade_count(moc.history(400))
    reg = moc.regime_for(day) or prior_gamma(day)
    write_regime(day, reg)
    text, rec = moc.telegram_text(day, now.strftime("%H:%M"), spx, move, reg,
                                  None if stale else st.get("gex"), opts, fwd, stale)
    print(text)
    if DRY:
        return 0
    ok = send(text)
    save(rec, text, ok)
    log("sent=%s lean=%s spx=%s" % (ok, rec["lean"], spx))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
