"""MOC strategy board (2026-12-02). Read-only, web side only: reads the moc_ticks / moc_imbalance rows the collector
already stores (lib/moc.py) and makes NO vendor call.

Shan 2026-12-02: "Add it - I wanna try these different strats as we perfect our guess and gain confluence."
Each strategy makes ONE call at a fixed time from data known at that time, is graded against the official SPX close,
and builds its own forward record from BOARD_FROM. "Confluence" is itself a strategy with its own record, so whether
agreement helps is measured, not assumed. Labels come only from tests:
  Strategy Review/MOC_1201 (PREREG, Amendment 2, RESULTS) and Strategy Review/MOC_0DTE_1202 (options-implied close).
Arithmetic and evidence only: no orders, no alerts, no recommendation.
"""
from __future__ import annotations

import time
from datetime import date, datetime

from . import moc as M

BOARD_FROM = "2026-12-02"          # forward count starts here; earlier sessions are shown, never counted
FINAL_FROM = (15, 59, 0)           # "final minute" read: last poll at or after 15:59:00
XSP_TO_SPX = 10.0
REALIZED_PER_STRADDLE = 0.82       # MOC_0DTE_1202 O5: median |close - K| / 15:50 straddle, 2026 (n 208)

# id, name, when (ET), base mark, label, evidence. Order = display order. "tradable" = called while 0DTE can still be bought.
STRATS = [
    {"id": "fade", "name": "Fade the day (move >= 0.25%)", "when": "15:50", "tradable": True,
     "label": "EXPLORATORY",
     "evidence": "ES 2026 Jan-Oct 64% (+3.2 bps), Nov held out 67%; 2019-2022 46%. Amendment 2 forward rule: 90 sessions from 12-02."},
    {"id": "jump", "name": "Follow the 15:50-15:52 jump (>= 2 bps)", "when": "15:52", "tradable": True,
     "label": "LEAD, dead since 2023",
     "evidence": "ES 2019-2022 +2.85 bps (t 2.59); 2023-2026 +0.23; 2026 48%."},
    {"id": "imb", "name": "Side of the published S&P imbalance", "when": "15:52", "tradable": True,
     "label": "UNTESTED",
     "evidence": "No imbalance history (needs Databento). 12-01: +$614M buy, close fell 12 points."},
    {"id": "opt50", "name": "Options-implied close vs index at 15:50", "when": "15:50", "tradable": True,
     "label": "NO EVIDENCE",
     "evidence": "MOC_0DTE_1202 O1: 48% right, -0.18 pts (n 208); adds nothing beyond ES."},
    {"id": "pin", "name": "Toward the biggest 0DTE gamma strike (>= 2 pts away)", "when": "15:50", "tradable": True,
     "label": "NO EVIDENCE",
     "evidence": "Amendment 2 A2-P (D-1 gamma map, 2022-05..2026-11): n 1,023, +0.77 bps, t 1.45, 53%; 2026 +1.53, Nov -1.05. Live call uses the 0DTE map stored at the 15:50 poll."},
    {"id": "conf", "name": "Confluence: 2+ tradable calls agree, none disagree", "when": "15:52", "tradable": True,
     "label": "UNTESTED",
     "evidence": "Measured here from 12-02. Includes the rows above except the final-minute read."},
    {"id": "final", "name": "Options-implied close vs index in the final minute", "when": "15:59", "tradable": False,
     "label": "INFORMATION ONLY",
     "evidence": "MOC_0DTE_1202 A1: called the auction step 79% (+0.8 pts, t 8.0), but only in the last minute; "
                 "the options already carry it and Robinhood closes 0DTE at 16:00."},
]
LABELS = {s["id"]: s for s in STRATS}


# ------------------------------------------------------------------ reads from stored polls
def _sec(et: str) -> int:
    h, m, s = (int(x) for x in et.split(":"))
    return h * 3600 + m * 60 + s


def tick_near(ticks: list[dict], hh: int, mm: int, within: int = 25) -> dict | None:
    """The window/close poll nearest hh:mm:00 (within `within` seconds) that has an SPX price."""
    best, gap = None, within + 1
    for t in ticks:
        if not t.get("spx"):
            continue
        g = abs(_sec(t["et"]) - (hh * 3600 + mm * 60))
        if g < gap:
            best, gap = t, g
    return best


def final_tick(ticks: list[dict], shift_h: int = 0) -> dict | None:
    """Last window poll at or after 15:59:00 with an SPX price and options (12:59 on a 13:00 close: shift_h 3)."""
    lo = (FINAL_FROM[0] - shift_h) * 3600 + FINAL_FROM[1] * 60 + FINAL_FROM[2]
    c = [t for t in ticks if t.get("phase") == "window" and t.get("spx") and _sec(t["et"]) >= lo and t.get("options")]
    return c[-1] if c else None


def opt_read(tick: dict | None) -> dict | None:
    """Options-implied close from one stored poll: XSP put and call at the same strike, mid prices.
    implied = 10 x (call mid - put mid + strike); straddle = 10 x (call mid + put mid), SPX points."""
    if not tick:
        return None
    opts = tick.get("options") or []
    p = next((o for o in opts if o.get("right") == "P" and o.get("bid") is not None and o.get("ask")), None)
    c = next((o for o in opts if o.get("right") == "C" and o.get("bid") is not None and o.get("ask")), None)
    if not (p and c) or p.get("strike") != c.get("strike"):
        return None
    mult = float(p.get("mult") or XSP_TO_SPX)
    pm, cm = (p["bid"] + p["ask"]) / 2.0, (c["bid"] + c["ask"]) / 2.0
    implied = round((cm - pm + float(p["strike"])) * mult, 2)
    spx = tick.get("spx")
    out = {"et": tick["et"], "implied": implied, "spx": spx, "gap": round(implied - spx, 2) if spx else None,
           "straddle_pts": round((cm + pm) * mult, 2), "strike_spx": float(p["strike"]) * mult,
           "half_spread_pts": round(((p["ask"] - p["bid"]) + (c["ask"] - c["bid"])) / 2.0 * mult, 2),
           "source": "Robinhood XSP mid"}
    st = out["straddle_pts"]
    out["expected_move_pts"] = round(REALIZED_PER_STRADDLE * st, 1) if st else None
    return out


# ------------------------------------------------------------------ calls and grading
def _sign(x: float | None, floor: float = 0.0) -> int:
    if x is None or abs(x) <= floor:
        return 0
    return 1 if x > 0 else -1


def day_calls(day: str, ticks: list[dict] | None = None, imb: dict | None = None, now_sec: int | None = None) -> dict:
    """Every strategy's call for one session, graded when the official close exists.
    Returns {"marks", "close", "calls": {id: {call, base, base_et, status, right, pts}}, "opt1550", "optfinal"}."""
    ticks = M.ticks_for(day) if ticks is None else ticks
    imb = M.imbalance_for(day) if imb is None else imb
    mk = M.marks(ticks, day)
    close = mk.get("close")
    pc = next((t["prior_close"] for t in ticks if t.get("prior_close")), None)
    sh = M.half_shift(date.fromisoformat(day))             # 3 on a 13:00 close: 15:50 reads as 12:50
    t50, t52 = tick_near(ticks, 15 - sh, 50), tick_near(ticks, 15 - sh, 52)
    o50, ofin = opt_read(t50), opt_read(final_tick(ticks, sh))
    p50, p52 = mk.get("p1550"), mk.get("p1552")
    calls: dict = {}

    def put(sid, call, base, base_et, why=""):
        if base is None:
            calls[sid] = {"call": 0, "status": "no data", "why": why}
            return
        r = {"call": call, "base": round(base, 2), "base_et": base_et, "why": why,
             "status": "called" if call else "no call"}
        if call and close:
            r["pts"] = round(call * (close - base), 2)
            r["right"] = r["pts"] > 0
        calls[sid] = r

    move50 = round((p50 - pc) / pc * 1e4, 1) if (p50 and pc) else None
    fade = M.fade_lean(move50) if hasattr(M, "fade_lean") else (_sign(-move50, 25.0) if move50 is not None else 0)
    put("fade", fade, p50, "15:50", "day move %+.0f bps at 15:50" % move50 if move50 is not None else "no 15:50 price")
    jb = mk.get("jump_bps")
    put("jump", _sign(jb, 2.0) if jb is not None else 0, p52, "15:52",
        "jump %+.1f pts" % mk["jump_pts"] if mk.get("jump_pts") is not None else "no jump yet")
    iv = (imb or {}).get("sp500_musd")
    put("imb", _sign(iv), p52 if iv is not None else None, "15:52",
        ("imbalance %+.0fM" % iv) if iv is not None else "no imbalance captured")
    if o50:
        put("opt50", _sign(o50["gap"]), o50["spx"], o50["et"], "implied %.2f vs index %.2f" % (o50["implied"], o50["spx"]))
    else:
        put("opt50", 0, None, None, "no options at the 15:50 poll")
    pin = M.pin_of((t50 or {}).get("gex"), p50) if hasattr(M, "pin_of") else None
    if pin and p50:
        put("pin", _sign(pin["dist_pts"], 2.0), p50, "15:50", "biggest 0DTE gamma strike %s (%+.1f pts)" % (pin["strike"], pin["dist_pts"]))
    else:
        put("pin", 0, None, None, "no 0DTE strike map at the 15:50 poll")
    tradable = [calls[s]["call"] for s in ("fade", "jump", "imb", "opt50", "pin") if calls.get(s)]
    ups, downs = sum(1 for c in tradable if c > 0), sum(1 for c in tradable if c < 0)
    conf = 1 if (ups >= 2 and downs == 0) else (-1 if (downs >= 2 and ups == 0) else 0)
    put("conf", conf, p52, "15:52", "%d up, %d down" % (ups, downs))
    if ofin:
        put("final", _sign(ofin["gap"]), ofin["spx"], ofin["et"], "implied %.2f vs index %.2f" % (ofin["implied"], ofin["spx"]))
    else:
        put("final", 0, None, None, "no options in the final minute")
    # Calls are not shown before their time: a 15:52 call at 15:45 would be a guess, not the rule.
    if now_sec is not None:
        for s in STRATS:
            hh, mm = (int(x) for x in s["when"].split(":"))
            hh -= sh                                        # 13:00 close: the 15:50 call is made at 12:50
            if now_sec < hh * 3600 + mm * 60:
                calls[s["id"]] = {"call": 0, "status": "waits for %02d:%02d" % (hh, mm), "why": ""}
    return {"marks": mk, "close": close, "prior_close": pc, "move_bps_1550": move50, "calls": calls,
            "opt1550": o50, "optfinal": ofin, "tally": {"up": ups, "down": downs}}


def record(days: list[str]) -> list[dict]:
    """Forward record per strategy over graded sessions from BOARD_FROM."""
    per = {s["id"]: {"n": 0, "right": 0, "pts": 0.0, "called_days": 0} for s in STRATS}
    graded = 0
    for d in days:
        if d < BOARD_FROM:
            continue
        dc = day_calls(d)
        if not dc["close"]:
            continue
        graded += 1
        for sid, r in dc["calls"].items():
            if r.get("right") is None:
                continue
            p = per[sid]
            p["n"] += 1
            p["right"] += 1 if r["right"] else 0
            p["pts"] += r["pts"]
    out = []
    for s in STRATS:
        p = per[s["id"]]
        out.append({**{k: s[k] for k in ("id", "name", "when", "label", "tradable")}, "n": p["n"], "right": p["right"],
                    "hit_pct": round(100.0 * p["right"] / p["n"], 0) if p["n"] else None,
                    "mean_pts": round(p["pts"] / p["n"], 2) if p["n"] else None, "sessions_graded": graded})
    return out


def recorded_days(limit: int = 400) -> list[str]:
    with M._conn() as c:
        M._ensure(c)
        return [r[0] for r in c.execute("SELECT DISTINCT day FROM moc_ticks ORDER BY day DESC LIMIT ?", (limit,))]


# ------------------------------------------------------------------ the page payload
def board(now: datetime | None = None, day: str | None = None) -> dict:
    n = M._now(now)
    day = day or n.strftime("%Y-%m-%d")
    tk = M.ticks_for(day)
    last = tk[-1] if tk else None
    now_sec = n.hour * 3600 + n.minute * 60 + n.second if day == n.strftime("%Y-%m-%d") else None
    today = day_calls(day, tk, now_sec=now_sec)
    live = opt_read(last) if (last and last.get("options")) else None
    days = recorded_days()
    log = []
    for d in days[:20]:
        dc = day_calls(d)
        log.append({"day": d, "counted": d >= BOARD_FROM, "close": dc["close"], "move_bps_1550": dc["move_bps_1550"],
                    "calls": {k: {kk: v.get(kk) for kk in ("call", "pts", "right", "status")} for k, v in dc["calls"].items()},
                    "straddle_1550": (dc["opt1550"] or {}).get("straddle_pts"),
                    "realized_1550": round(abs(dc["close"] - dc["marks"]["p1550"]), 2) if (dc["close"] and dc["marks"].get("p1550")) else None})
    return {"day": day, "now_et": n.strftime("%H:%M:%S"), "phase": M.phase(n), "board_from": BOARD_FROM,
            "last_tick_et": last["et"] if last else None, "age_sec": round(time.time() - last["captured_at"]) if last else None,
            "spx": last["spx"] if last else None, "live": live, "today": today, "strategies": STRATS,
            "record": record(days), "log": log}
