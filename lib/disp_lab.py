"""DISP_LAB_1208: log-only measurement lab for disp_retrace_1h signals (Shan, 2026-12-07/08); disp_retrace_15m
added 2026-12-08 night with 2 legs (itm_0d_85, itm_4d_70) + lead_c; column setup_type splits them.

Built from the DISP_RETRACE_1207 expert team (Strategy Review/DISP_RETRACE_1207/<seat>/REPORT.md) and replaces
ALT_DTE_1207 (its 5-7 DTE / 0.60 delta contract is leg `alt_6d_60` here). Plan + pass rules:
ShanSeeker/review_1202/DISP_LAB_1208.md.

LOG ONLY. Nothing here opens a paper position, changes a signal, or touches PREREG_LEADS_1202.
Robinhood: read-only GETs through lib/rh_quotes (paced, shared token). Runs in its own daemon thread so the
collector cycle never waits on it.

Per fire (table disp_lab_fire): the 1h displacement geometry (zone, 50 %, event stop / 2R target, far end),
fire_nth + prev_fire_state (seat C), SPY/trend context, lead-C quote source (seat D), and the stock path to 16:00:
r_max / r_min, post-T1 extremes, r at 60 / 120 min and 15:55 (seat B).
Per contract (table disp_lab_leg, up to 6 legs): RH bid/ask/delta/iv/theta/oi/volume at fire, then bid+ask at
every MOMENT: fill checks at +30/60/120 s (seat D), first stock touch of plan T1, +1R, +2R, event T1,
displacement far end, plan stop, event stop (stock checked on a 20-s Robinhood quote, seat B #5), when the
snapshot grader resolves the plan, at +60 / +120 min, 15:50 and 15:55 (seats A, B). Peak bid every 2 min.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from .snapshots import connect

log = logging.getLogger("disp_lab")
ET = ZoneInfo("America/New_York")
SETUP = "disp_retrace_1h"
# 2026-12-08 night (Shan "Do 1 now"): disp_retrace_15m fires logged too, with fewer legs to keep the Robinhood
# load small (15m fires ~4x as often as 1h). lead_c is added for every fire when the shadow contract is stamped.
TIMEFRAMES = ("1h", "15m")
LEGS_BY_TF = {"1h": None, "15m": ("itm_0d_85", "itm_4d_70")}   # None = all LEGS

# leg -> (expiry kind, delta target, lo, hi). Seat A: high delta short hold; seat D #4: 0.35 short leg for a
# one-time vertical check; ALT_DTE_1207: 5-7 DTE 0.60.
LEGS = {
    "itm_0d_85": ("near", 0.85, 0.78, 0.92),
    "atm_0d_50": ("near", 0.50, 0.44, 0.56),
    "itm_4d_70": ("d3_5", 0.70, 0.63, 0.77),
    "alt_6d_60": ("d6", 0.60, 0.50, 0.75),
    "short_6d_35": ("d6", 0.35, 0.28, 0.42),
}
EXPIRY_ORDER = {"near": (0, 1, 2, 3, 4), "d3_5": (4, 3, 5), "d6": (6, 5, 7, 4, 8, 9, 10)}
FILL_CHECKS = (("f30s", 30), ("f60s", 60), ("f120s", 120))
TIMED = (("m60", 3600), ("m120", 7200))
CLOCK = (("c1550", (15, 50)), ("c1555", (15, 55)))
STOCK_POLL_S = 20
MARK_S = 120
CLOSE_HHMM = (16, 0)

DDL = [
    """CREATE TABLE IF NOT EXISTS disp_lab_fire (
        alert_id INTEGER PRIMARY KEY, ticker TEXT, direction TEXT, fired_at REAL, entry_spot REAL,
        plan_stop REAL, plan_t1 REAL, plan_rr REAL, risk REAL,
        zone_top REAL, zone_bottom REAL, fifty REAL, ev_stop REAL, ev_t1 REAL, disp_ext REAL,
        body_mult REAL, vol_ratio REAL, fire_nth INTEGER, prev_fire_state TEXT,
        spy_aligned INTEGER, spy_vwap_side TEXT, with_trend INTEGER, trend TEXT,
        lead_quote_source TEXT, visibility TEXT,
        touches_json TEXT, r_max REAL, r_min REAL, t_r_max REAL, post_t1_r_max REAL, post_t1_r_min REAL,
        r_at_60m REAL, r_at_120m REAL, r_at_1555 REAL, last_spot REAL, last_at REAL,
        status TEXT, closed_at REAL, note TEXT)""",
    """CREATE TABLE IF NOT EXISTS disp_lab_leg (
        id INTEGER PRIMARY KEY AUTOINCREMENT, alert_id INTEGER, leg TEXT, symbol TEXT, expiry TEXT, dte INTEGER,
        strike REAL, delta REAL, iv REAL, theta REAL, oi INTEGER, volume INTEGER,
        bid_fire REAL, ask_fire REAL, spread_pct REAL, quoted_at REAL,
        marks_json TEXT, peak_bid REAL, peak_at REAL, last_bid REAL, last_at REAL, note TEXT,
        UNIQUE(alert_id, leg))""",
]
MIGRATE = [("disp_lab_fire", "setup_type", "TEXT")]

_q: "queue.Queue[tuple]" = queue.Queue()
_thread = None
_lock = threading.Lock()
_ready = False


def _ensure():
    global _ready
    if not _ready:
        with connect() as c:
            for d in DDL:
                c.execute(d)
            for tbl, col, typ in MIGRATE:
                have = {r[1] for r in c.execute(f"PRAGMA table_info({tbl})")}
                if col not in have:
                    c.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {typ}")
            c.execute("UPDATE disp_lab_fire SET setup_type=? WHERE setup_type IS NULL", (SETUP,))   # rows before 15m
        _ready = True


def _now_et():
    return datetime.now(ET)


def _sign(direction):
    return 1.0 if (direction or "").lower().startswith("bull") else -1.0


# ───────────────────────── collector hook (fire path) ─────────────────────────

def register(alert_id: int, ticker: str, ev) -> None:
    """Called from the displacement fire path right after the alert is logged. Never raises, never blocks."""
    try:
        tf = getattr(ev, "timeframe", "")
        if tf not in TIMEFRAMES:
            return
        _q.put(("fire", int(alert_id), ticker.upper(), {
            "zone_top": ev.zone_top, "zone_bottom": ev.zone_bottom, "fifty": ev.fifty_pct,
            "ev_stop": ev.stop, "ev_t1": ev.target_1, "body_mult": ev.body_mult, "vol_ratio": ev.disp_vol_ratio,
            "direction": ev.direction, "tf": tf}))
        _start()
    except Exception as e:
        log.debug("disp_lab register failed: %s", e)


def _start():
    global _thread
    with _lock:
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_loop, name="disp_lab", daemon=True)
            _thread.start()


def start_if_open_rows() -> None:
    """Collector start: resume today's open fires (timed moments already done are kept)."""
    try:
        _ensure()
        with connect() as c:
            n = c.execute("SELECT count(*) FROM disp_lab_fire WHERE status='open'").fetchone()[0]
        if n:
            _start()
    except Exception as e:
        log.debug("disp_lab resume failed: %s", e)


# ───────────────────────── fire registration ─────────────────────────

_exp_cache: dict = {}


def _pick_expiry(ticker, is_call, kind):
    from .rh_quotes import has_expiry
    key = (ticker, is_call, kind, date.today())
    if key not in _exp_cache:
        found = None
        for d in EXPIRY_ORDER[kind]:
            exp = date.today() + timedelta(days=d)
            if exp.weekday() >= 5:
                continue
            if has_expiry(ticker, exp, is_call):
                found = exp
                break
        _exp_cache[key] = found
    return _exp_cache[key]


def _fire(alert_id, ticker, geo):
    from .rh_quotes import chain
    _ensure()
    with connect() as c:
        a = c.execute("SELECT * FROM alerts_log WHERE id=?", (alert_id,)).fetchone()
        if not a:
            return
        a = dict(a)
        setup = a.get("setup_type") or f"disp_retrace_{geo.get('tf', '1h')}"
        et_day = datetime.fromtimestamp(a["fired_at"], ET).date()
        day0 = datetime(et_day.year, et_day.month, et_day.day, tzinfo=ET).timestamp()
        prev = c.execute(
            """SELECT plan_result FROM alerts_log WHERE ticker=? AND setup_type=? AND direction=?
                  AND fired_at>=? AND fired_at<? ORDER BY fired_at""",
            (ticker, setup, a["direction"], day0, a["fired_at"])).fetchall()
    direction = a["direction"]
    s = _sign(direction)
    entry = a["entry_spot"]
    plan_stop = a.get("plan_stop")
    risk = abs(entry - plan_stop) if (entry and plan_stop) else None
    disp_ext = geo["zone_top"] if s > 0 else geo["zone_bottom"]
    row = {
        "alert_id": alert_id, "setup_type": setup, "ticker": ticker, "direction": direction,
        "fired_at": a["fired_at"],
        "entry_spot": entry, "plan_stop": plan_stop, "plan_t1": a.get("plan_t1"), "plan_rr": a.get("plan_rr"),
        "risk": risk, "zone_top": geo["zone_top"], "zone_bottom": geo["zone_bottom"], "fifty": geo["fifty"],
        "ev_stop": geo["ev_stop"], "ev_t1": geo["ev_t1"], "disp_ext": disp_ext,
        "body_mult": geo["body_mult"], "vol_ratio": geo["vol_ratio"],
        "fire_nth": len(prev) + 1,
        "prev_fire_state": (prev[-1]["plan_result"] or "open") if prev else "none",
        "visibility": a.get("visibility"), "touches_json": "{}", "r_max": 0.0, "r_min": 0.0,
        "status": "open",
    }
    with connect() as c:
        cols = ",".join(row)
        c.execute(f"INSERT OR IGNORE INTO disp_lab_fire ({cols}) VALUES ({','.join('?' * len(row))})",
                  tuple(row.values()))
    is_call = s > 0
    now = time.time()
    chains = {}
    only = LEGS_BY_TF.get(geo.get("tf", "1h"))
    for leg, (kind, tgt, lo, hi) in LEGS.items():
        if only is not None and leg not in only:
            continue
        try:
            exp = _pick_expiry(ticker, is_call, kind)
            if not exp:
                _put_leg(alert_id, leg, None, None, now, note=f"no {kind} expiry")
                continue
            if exp not in chains:
                chains[exp] = chain(ticker, exp, is_call, entry, 15.0)
            best = None
            for q in chains[exp]:
                d = abs(q.get("delta") or 0)
                if lo <= d <= hi and q.get("ask"):
                    if best is None or abs(d - tgt) < abs(abs(best["delta"]) - tgt):
                        best = q
            _put_leg(alert_id, leg, best, exp, now, note=None if best else "no strike in delta band")
        except Exception as e:
            _put_leg(alert_id, leg, None, None, now, note=f"error {type(e).__name__}")
    log.info("    disp_lab #%s %s %s: fire_nth %s, %d legs priced", alert_id, ticker, direction,
             row["fire_nth"], sum(1 for _ in _legs(alert_id) if _["symbol"]))


def _put_leg(alert_id, leg, q, exp, now, note=None):
    rec = {"alert_id": alert_id, "leg": leg, "quoted_at": now, "marks_json": "{}", "note": note}
    if q:
        mid = q.get("mid") or 0
        rec.update(symbol=q["symbol"], expiry=exp.isoformat(), dte=(exp - date.today()).days,
                   strike=q["strike"], delta=q.get("delta"), iv=q.get("iv"), theta=q.get("theta"),
                   oi=q.get("oi"), volume=q.get("volume"), bid_fire=q.get("bid"), ask_fire=q.get("ask"),
                   spread_pct=round((q["ask"] - (q.get("bid") or 0)) / mid * 100, 1) if mid else None,
                   peak_bid=q.get("bid"), peak_at=now, last_bid=q.get("bid"), last_at=now)
    with connect() as c:
        cols = ",".join(rec)
        c.execute(f"INSERT OR IGNORE INTO disp_lab_leg ({cols}) VALUES ({','.join('?' * len(rec))})",
                  tuple(rec.values()))


def _legs(alert_id):
    with connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM disp_lab_leg WHERE alert_id=?", (alert_id,))]


def _fill_late_fields(f):
    """context_json and the lead-C contract are stamped a few seconds after the fire; fill them when present."""
    with connect() as c:
        a = c.execute("SELECT context_json, contract_json, option_symbol_at_fire FROM alerts_log WHERE id=?",
                      (f["alert_id"],)).fetchone()
    if not a:
        return
    upd = {}
    if f.get("spy_aligned") is None and a["context_json"]:
        try:
            cx = json.loads(a["context_json"])
            tr = (cx.get("trend") or "").lower()
            s = _sign(f["direction"])
            wt = None
            if tr:   # +1 with the ticker's trend, -1 against, 0 sideways (seat C #4)
                wt = 1 if (("up" in tr or "bull" in tr) and s > 0) or (("down" in tr or "bear" in tr) and s < 0)                     else (-1 if ("up" in tr or "bull" in tr or "down" in tr or "bear" in tr) else 0)
            upd.update(spy_aligned=None if cx.get("spy_aligned") is None else int(bool(cx.get("spy_aligned"))),
                       spy_vwap_side=cx.get("spy_vwap_side"), trend=cx.get("trend"), with_trend=wt)
        except Exception:
            pass
    if f.get("lead_quote_source") is None and a["contract_json"]:
        try:
            cj = json.loads(a["contract_json"])
            upd["lead_quote_source"] = cj.get("source")
            if a["option_symbol_at_fire"]:
                mid = ((cj.get("bid") or 0) + (cj.get("ask") or 0)) / 2
                _put_leg(f["alert_id"], "lead_c", {
                    "symbol": a["option_symbol_at_fire"], "strike": cj.get("strike"), "delta": cj.get("delta"),
                    "bid": cj.get("bid"), "ask": cj.get("ask"), "mid": mid or None},
                    date.fromisoformat(cj["expiry"]) if cj.get("expiry") else date.today(), f["fired_at"])
        except Exception:
            pass
    if upd:
        with connect() as c:
            c.execute(f"UPDATE disp_lab_fire SET {','.join(k + '=?' for k in upd)} WHERE alert_id=?",
                      (*upd.values(), f["alert_id"]))


# ───────────────────────── moments ─────────────────────────

def _mark(alert_ids_moments: dict, spots: dict):
    """alert_ids_moments: {alert_id: [moment, ...]} -> bid/ask of every leg stamped under each moment."""
    from .rh_quotes import option_quotes
    legs = []
    for aid in alert_ids_moments:
        legs += [l for l in _legs(aid) if l["symbol"]]
    if not legs:
        return
    quotes = option_quotes(sorted({l["symbol"] for l in legs}))
    now = time.time()
    with connect() as c:
        for l in legs:
            q = quotes.get(l["symbol"])
            if not q:
                continue
            marks = json.loads(l["marks_json"] or "{}")
            for m in alert_ids_moments[l["alert_id"]]:
                if m not in marks:
                    marks[m] = {"t": round(now, 1), "bid": q.get("bid"), "ask": q.get("ask"),
                                "spot": spots.get(l["alert_id"])}
            bid = q.get("bid")
            peak = max(bid or 0, l["peak_bid"] or 0)
            c.execute("UPDATE disp_lab_leg SET marks_json=?, last_bid=?, last_at=?, peak_bid=?, "
                      "peak_at=CASE WHEN ? > COALESCE(peak_bid,0) THEN ? ELSE peak_at END WHERE id=?",
                      (json.dumps(marks), bid, now, peak, bid or 0, now, l["id"]))


def _levels(f):
    s = _sign(f["direction"])
    e, R = f["entry_spot"], f["risk"]
    up = []   # favourable touch levels
    if f["plan_t1"]:
        up.append(("plan_t1", f["plan_t1"]))
    if R:
        up += [("r1", e + s * R), ("r2", e + s * 2 * R)]
    if f["ev_t1"]:
        up.append(("ev_t1", f["ev_t1"]))
    if f["disp_ext"]:
        up.append(("disp_ext", f["disp_ext"]))
    down = []
    if f["plan_stop"]:
        down.append(("plan_stop", f["plan_stop"]))
    if f["ev_stop"]:
        down.append(("ev_stop", f["ev_stop"]))
    return s, up, down


def _poll(open_fires):
    """Stock quote for every open fire (one Robinhood call), first touches, path stats, timed moments."""
    from .rh_quotes import stock_quotes
    px = stock_quotes([f["ticker"] for f in open_fires])
    now = time.time()
    et = _now_et()
    due: dict[int, list] = {}
    spots = {}
    with connect() as c:
        res = {r["id"]: r["plan_result"] for r in c.execute(
            f"SELECT id, plan_result FROM alerts_log WHERE id IN ({','.join('?' * len(open_fires))})",
            [f["alert_id"] for f in open_fires])}
    for f in open_fires:
        aid = f["alert_id"]
        touches = json.loads(f["touches_json"] or "{}")
        new = []
        spot = px.get(f["ticker"])
        spots[aid] = spot
        upd = {}
        age = now - f["fired_at"]
        if spot and f["risk"]:
            s, up, down = _levels(f)
            r = s * (spot - f["entry_spot"]) / f["risk"]
            upd.update(last_spot=spot, last_at=now)
            if r > (f["r_max"] or 0):
                upd.update(r_max=r, t_r_max=now)
            if r < (f["r_min"] or 0):
                upd["r_min"] = r
            for name, lvl in up:
                if name not in touches and s * (spot - lvl) >= 0:
                    touches[name] = {"t": round(now, 1), "spot": spot}
                    new.append(name)
            for name, lvl in down:
                if name not in touches and s * (spot - lvl) <= 0:
                    touches[name] = {"t": round(now, 1), "spot": spot}
                    new.append(name)
            if "plan_t1" in touches:
                upd["post_t1_r_max"] = max(r, f["post_t1_r_max"] if f["post_t1_r_max"] is not None else r)
                upd["post_t1_r_min"] = min(r, f["post_t1_r_min"] if f["post_t1_r_min"] is not None else r)
        pr = res.get(aid)
        if pr in ("t1", "stop", "close") and f"grader_{pr}" not in touches:
            touches[f"grader_{pr}"] = {"t": round(now, 1), "spot": spot}
            new.append(f"grader_{pr}")
        for name, sec in FILL_CHECKS + TIMED:
            if name not in touches and age >= sec:
                touches[name] = {"t": round(now, 1), "spot": spot}
                new.append(name)
                if spot and f["risk"] and name in ("m60", "m120"):
                    upd["r_at_60m" if name == "m60" else "r_at_120m"] = _sign(f["direction"]) * (
                        spot - f["entry_spot"]) / f["risk"]
        for name, (hh, mm) in CLOCK:
            if name not in touches and (et.hour, et.minute) >= (hh, mm):
                touches[name] = {"t": round(now, 1), "spot": spot}
                new.append(name)
                if name == "c1555" and spot and f["risk"]:
                    upd["r_at_1555"] = _sign(f["direction"]) * (spot - f["entry_spot"]) / f["risk"]
        if (et.hour, et.minute) >= CLOSE_HHMM or datetime.fromtimestamp(f["fired_at"], ET).date() < et.date():
            upd.update(status="closed", closed_at=now)
        upd["touches_json"] = json.dumps(touches)
        with connect() as c:
            c.execute(f"UPDATE disp_lab_fire SET {','.join(k + '=?' for k in upd)} WHERE alert_id=?",
                      (*upd.values(), aid))
        if new:
            due[aid] = new
    return due, spots


def _open_fires():
    with connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM disp_lab_fire WHERE status='open'")]


def _loop():
    _ensure()
    last_poll = last_mark = 0.0
    while True:
        try:
            try:
                item = _q.get(timeout=2)
                if item[0] == "fire":
                    _fire(item[1], item[2], item[3])
            except queue.Empty:
                pass
            now = time.time()
            if now - last_poll >= STOCK_POLL_S:
                last_poll = now
                fires = _open_fires()
                if not fires and _q.empty():
                    continue
                for f in fires:
                    if f.get("spy_aligned") is None or f.get("lead_quote_source") is None:
                        _fill_late_fields(f)
                if fires:
                    due, spots = _poll(fires)
                    if now - last_mark >= MARK_S:
                        last_mark = now
                        for f in fires:
                            due.setdefault(f["alert_id"], [])
                    if due:
                        _mark(due, spots)
        except Exception as e:
            log.warning("disp_lab loop error: %s", e)
            time.sleep(5)


# ───────────────────────── read-out ─────────────────────────

def summary(day: str | None = None) -> dict:
    """Quick count for a day (ET 'YYYY-MM-DD', default today): fires, legs priced, moments seen."""
    _ensure()
    d = date.fromisoformat(day) if day else _now_et().date()
    t0 = datetime(d.year, d.month, d.day, tzinfo=ET).timestamp()
    with connect() as c:
        fires = [dict(r) for r in c.execute("SELECT * FROM disp_lab_fire WHERE fired_at>=? AND fired_at<?",
                                            (t0, t0 + 86400))]
        legs = [dict(r) for r in c.execute(
            "SELECT l.* FROM disp_lab_leg l JOIN disp_lab_fire f ON f.alert_id=l.alert_id "
            "WHERE f.fired_at>=? AND f.fired_at<?", (t0, t0 + 86400))]
    by_setup = {}
    for f in fires:
        k = f.get("setup_type") or SETUP
        by_setup[k] = by_setup.get(k, 0) + 1
    return {"fires": len(fires), "by_setup": by_setup, "open": sum(f["status"] == "open" for f in fires),
            "legs_priced": sum(1 for l in legs if l["symbol"]), "legs_missing": sum(1 for l in legs if not l["symbol"]),
            "moments": sum(len(json.loads(f["touches_json"] or "{}")) for f in fires)}
