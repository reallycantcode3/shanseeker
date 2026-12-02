"""After-close check of the day's MOC window (HANDOFF section 9 step 2 + PLAN_V2 items 5 and 9). Runs 16:25 ET.
Read-only except: George MOC cards for the day go into table moc_george; the report goes to
Strategy Review/MOC_1201/live/<day>.md.
 1. moc_ticks: count, first/last time, vendor status counts (expect about 120 window ticks + 1 close row)
 2. close row against the official SPX close (InsightSentry daily bar)
 3. spot lag: each window tick's SPX against the one-second Robinhood tail_lead SPX (lag that fits best)
 4. 429 lines in today's collector .err logs
 5. George `discord:moc-wick` cards (one get_alerts call)
Usage: python moc_check.py [YYYY-MM-DD]"""
from __future__ import annotations

import csv
import json
import sqlite3
import statistics as stats
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import moc  # noqa: E402

PROJ = HERE.parent
TAIL = PROJ / "George Shadow" / "rh_exec" / "tail_lead"
OUTDIR = PROJ / "Strategy Review" / "MOC_1201" / "live"
L: list[str] = []


def p(s: str = "") -> None:
    L.append(s)
    print(s)


def secs(hms: str) -> int:
    h, m, s = (int(float(x)) for x in hms.split(":"))
    return h * 3600 + m * 60 + s


def official_close(day: str) -> float | None:
    try:
        from lib.config import is_symbol
        from lib.insightsentry import InsightSentryClient
        bars = InsightSentryClient().series(is_symbol(moc.TICKER), bar_type="day", bar_interval=1, extended=False)
        for b in bars:
            if b.t.astimezone(moc.ET).strftime("%Y-%m-%d") == day:
                return float(b.c)
    except Exception as e:
        p("- official close lookup failed: %s" % type(e).__name__)
    return None


def tail_spx(day: str) -> dict[int, float]:
    f = TAIL / f"{day}.csv"
    out: dict[int, float] = {}
    if not f.exists():
        return out
    for r in csv.DictReader(open(f, encoding="utf-8")):
        try:
            out[secs(r["local_et"][11:19])] = float(r["SPX"])
        except Exception:
            continue
    return out


def george_cards(day: str) -> list[dict]:
    sys.path.insert(0, str(PROJ / "George Shadow"))
    import importlib
    cfg = json.loads((PROJ / "George Shadow" / "config.json").read_text())
    import requests
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_alerts", "arguments": {"type": "discord:moc-wick", "ticker": "^SPX", "windowMinutes": 120}}}
    r = requests.post(cfg["george"]["url"], json=body, timeout=40,
                      headers={"Authorization": "Bearer " + cfg["george"]["key"],
                               "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"})
    r.raise_for_status()
    text = r.content.decode("utf-8")
    payload = next((json.loads(x[5:].strip()) for x in text.splitlines() if x.startswith("data:")), None) or r.json()
    inner = json.loads(payload["result"]["content"][0]["text"])
    items = inner.get("events") or []
    out = []
    for a in items:
        pub = a.get("publishedAt") or a.get("published") or ""
        try:
            d = datetime.fromisoformat(pub.replace("Z", "+00:00")).astimezone(moc.ET)
        except Exception:
            continue
        if d.strftime("%Y-%m-%d") != day:
            continue
        dd = a.get("data") or {}
        out.append({"published_et": d.strftime("%H:%M:%S"), "lane": dd.get("lane"), "direction": dd.get("direction"),
                    "contract": dd.get("contract"), "title": dd.get("title"), "raw": json.dumps(a)[:4000]})
    return out


def main() -> int:
    day = sys.argv[1] if len(sys.argv) > 1 else datetime.now(moc.ET).strftime("%Y-%m-%d")
    from datetime import date
    if moc.session_type(date.fromisoformat(day)) == "closed":
        return 0
    p(f"# MOC live check {day} (written {datetime.now(moc.ET).strftime('%H:%M')} ET by moc_check.py)")
    p()
    tk = moc.ticks_for(day)
    win = [t for t in tk if t["phase"] == "window"]
    cl = [t for t in tk if t["phase"] == "close"]
    p("## 1. Ticks")
    p(f"- window ticks: {len(win)} (expect about 120), first {win[0]['et'] if win else '-'}, last {win[-1]['et'] if win else '-'}")
    p(f"- close rows: {len(cl)} at {', '.join(t['et'] for t in cl) or '-'}")
    src = Counter()
    for t in win:
        for k, v in (t.get("src") or {}).items():
            src[(k, "ok" if v == "ok" else str(v)[:40])] += 1
    for (k, v), n in sorted(src.items()):
        p(f"- {k}: {v} x{n}")
    p()
    p("## 2. Close")
    oc = official_close(day)
    rec = cl[-1]["spx"] if cl else None
    p(f"- recorded {rec}, official {oc}, difference {round(rec - oc, 2) if (rec and oc) else '-'}")
    p()
    p("## 3. Spot lag (Bullflow tick SPX vs one-second Robinhood SPX)")
    ts = tail_spx(day)
    best = None
    if ts and win:
        for lag in range(0, 61, 1):
            diffs = [abs(t["spx"] - ts[secs(t["et"]) - lag]) for t in win if t.get("spx") and (secs(t["et"]) - lag) in ts]
            if len(diffs) >= 10:
                m = stats.median(diffs)
                if best is None or m < best[1]:
                    best = (lag, m, len(diffs))
        same = [abs(t["spx"] - ts[secs(t["et"])]) for t in win if t.get("spx") and secs(t["et"]) in ts]
        p(f"- same second: median |diff| {round(stats.median(same), 2) if same else '-'} pts (n {len(same)})")
        if best:
            p(f"- best fit: tick SPX matches the one-second feed from {best[0]} s earlier (median |diff| {best[1]:.2f} pts, n {best[2]})")
            p(f"- verdict: {'LAGS: switch the marks to the Robinhood quote' if best[0] > 2 else 'fine (lag 2 s or less)'}")
    else:
        p("- no tail_lead file or no ticks")
    p()
    p("## 4. Bullflow 429s in today's collector logs")
    n429 = 0
    for f in (HERE / "data" / "logs").glob("collector_*.err"):
        try:
            for line in open(f, encoding="utf-8", errors="ignore"):
                if line.startswith(day) and "429" in line:
                    n429 += 1
        except Exception:
            pass
    p(f"- {n429} lines")
    p()
    p("## 5. George MOC cards")
    try:
        cards = george_cards(day)
        c = sqlite3.connect(HERE / "data" / "snapshots.db", timeout=30)
        c.execute("CREATE TABLE IF NOT EXISTS moc_george (day TEXT, published_et TEXT, lane TEXT, direction TEXT, "
                  "contract TEXT, title TEXT, raw TEXT, PRIMARY KEY (day, published_et, lane))")
        for k in cards:
            c.execute("INSERT OR IGNORE INTO moc_george VALUES (?,?,?,?,?,?,?)",
                      (day, k["published_et"], k["lane"], k["direction"], k["contract"], k["title"], k["raw"]))
        c.commit(); c.close()
        moc_lane = [k for k in cards if str(k["lane"]).startswith("MOC")]
        p(f"- {len(cards)} cards today, {len(moc_lane)} in MOC lanes")
        for k in moc_lane:
            p(f"  - {k['published_et']} {k['lane']} {k['direction']} {k['contract']}")
    except Exception as e:
        p(f"- George call failed: {type(e).__name__}")
    p()
    h = [r for r in moc.history(5) if r.get("day") == day]
    if h:
        r = h[0]
        p("## 6. Grade")
        p(f"- day move at 15:50 {r.get('day_move_bps_1550')} bps, last 10 {r.get('last10_pts')} pts, faded {r.get('faded_day')}, "
          f"jump {r.get('jump_pts')} pts, counts for A2 {bool(day >= moc.FADE_FROM and r.get("day_move_bps_1550") and abs(r["day_move_bps_1550"]) >= moc.FADE_MIN_BPS)}")
    # Problems go to Telegram (alarm), so a broken window is seen the same day, not in a file nobody opens.
    probs = []
    if len(win) < 100:
        probs.append(f"only {len(win)} SPX ticks 15:30-16:00 (expect about 120): collector down or slowed?")
    if not cl:
        probs.append("no close row recorded")
    elif rec and oc and abs(rec - oc) > 0.5:
        probs.append(f"recorded close {rec} vs official {oc}")
    bad = sum(n for (k, v), n in src.items() if v != "ok")
    if win and bad > 0.1 * len(win) * 3:
        probs.append(f"{bad} vendor failures across the window")
    try:
        c = sqlite3.connect(HERE / "data" / "snapshots.db", timeout=30)
        row = c.execute("SELECT sent FROM moc_telegram WHERE day=?", (day,)).fetchone()
        c.close()
    except Exception:
        row = None
    if not row or not row[0]:
        probs.append("the 15:48 Telegram read was not sent")
    if best and best[0] > 2:
        probs.append(f"Bullflow spot lags the one-second SPX by {best[0]} s")
    p()
    p("## Problems")
    lines = "\n".join("- " + x for x in probs)
    p(lines if probs else "- none")
    if probs and "--quiet" not in sys.argv:
        try:
            import moc_telegram
            moc_telegram.send("MOC check %s: %d problem(s)\n%s\nReport: Strategy Review/MOC_1201/live/%s.md"
                              % (day, len(probs), lines, day))
        except Exception as e:
            p(f"- alarm not sent: {type(e).__name__}")
    OUTDIR.mkdir(parents=True, exist_ok=True)
    (OUTDIR / f"{day}.md").write_text("\n".join(L) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
