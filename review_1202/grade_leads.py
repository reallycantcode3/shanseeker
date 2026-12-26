"""Daily grader for PREREG_LEADS_1202.md (read-only DB + paced read-only Robinhood GETs).

  python review_1202/grade_leads.py            grade today (ET) and rebuild LEADS_STATUS.md
  python review_1202/grade_leads.py 2026-12-02 grade one date (discovery day allowed, never counted)
  python review_1202/grade_leads.py --status   rebuild LEADS_STATUS.md from days/*.json only
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
import datetime as dt
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
ET = ZoneInfo("America/New_York")
DB = ROOT / "data" / "snapshots.db"
DAYS = HERE / "days"
WINDOW = ["2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09",
          "2026-12-10", "2026-12-11", "2026-12-14", "2026-12-15", "2026-12-16"]
EXTRA = ["2026-12-17", "2026-12-18", "2026-12-21", "2026-12-22", "2026-12-23"]  # only if sessions are skipped
NEED = 10


def _et(ts):
    return dt.datetime.fromtimestamp(ts, ET)


def _occ(s):
    return s if (s or "").startswith("O:") else "O:" + (s or "")


def _bars_and_quote(sym, cache):
    if sym in cache:
        return cache[sym]
    from lib import rh_quotes as rq
    out = {"q": None, "bars": []}
    try:
        out["q"] = rq.option_quote(sym)
        url = rq._inst_cache.get(sym)
        if url:
            iid = url.rstrip("/").split("/")[-1]
            d = rq._get(f"marketdata/options/historicals/{iid}/", {"interval": "5minute", "span": "day"})
            for b in d.get("data_points") or []:
                ts = dt.datetime.fromisoformat(b["begins_at"].replace("Z", "+00:00")).timestamp()
                out["bars"].append((ts, float(b["close_price"])))
    except Exception as e:
        out["err"] = str(e)
    cache[sym] = out
    return out


def _bid_at(sym, ts, cache):
    d = _bars_and_quote(sym, cache)
    mark = None
    for bts, px in d["bars"]:
        if bts <= ts:
            mark = px
    if mark is None:
        return None, "no bar"
    q = d.get("q") or {}
    if q.get("ask") and q.get("bid") is not None:
        hs = min((q["ask"] - q["bid"]) / 2, 0.15 * mark)
    else:
        hs = 0.05 * mark
    return max(0.0, mark - hs), "bar"


def grade(date_str: str) -> dict:
    day = dt.datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=ET)
    t0 = day.replace(hour=9, minute=30).timestamp()
    t1 = day.replace(hour=16, minute=0).timestamp()
    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    sigs = [dict(r) for r in c.execute(
        """SELECT id, fired_at, ticker, setup_type, direction, plan_rr, plan_result, plan_result_at,
                  plan_r_close, option_symbol_at_fire, option_premium_at_result
           FROM alerts_log WHERE fired_at >= ? AND fired_at < ? AND plan_rr IS NOT NULL
             AND COALESCE(setup_type,'') != 'big_print' ORDER BY fired_at""", (t0, t1))]
    pos = {r["alert_id"]: dict(r) for r in c.execute(
        """SELECT * FROM paper_positions WHERE trigger_source='setup_shadow' AND opened_at >= ? AND opened_at < ?""",
        (t0 - 60, t1 + 60))}
    fired = sorted(s["fired_at"] for s in sigs)
    gap = max([b - a for a, b in zip([day.replace(hour=9, minute=45).timestamp()] + fired,
                                      fired + [day.replace(hour=15, minute=30).timestamp()])] or [0])
    cache: dict = {}
    rows = []
    for s in sigs:
        hm = _et(s["fired_at"]).strftime("%H:%M")
        if s["plan_result"] == "t1":
            r_exit = s["plan_rr"]
        elif s["plan_result"] == "stop":
            r_exit = -1.0
        else:
            r_exit = s["plan_r_close"] or 0.0
        row = dict(id=s["id"], hm=hm, ticker=s["ticker"], setup=s["setup_type"], dir=s["direction"],
                   rr=s["plan_rr"], result=s["plan_result"], r=round(r_exit, 3),
                   early=hm < "10:15", traded=False)
        p = pos.get(s["id"])
        if p:
            closed = (p["status"] or "").startswith("closed")
            cur = (p["realized_pnl"] or 0) + (0 if closed else (p["unrealized_pnl"] or 0))
            hyb, src = cur, "current"
            if (s["plan_result"] == "t1" and s["plan_result_at"]
                    and (not closed or (p["closed_at"] or 0) > s["plan_result_at"])):
                sym = _occ(p["symbol"])
                bid = None
                if s["option_premium_at_result"] and _occ(s["option_symbol_at_fire"]) == sym:
                    bid, src = s["option_premium_at_result"], "at_result"
                else:
                    bid, src = _bid_at(sym, s["plan_result_at"], cache)
                if bid is not None:
                    hyb = (bid - p["entry_premium"]) * 100 * (p["contracts"] or 1)
                else:
                    src = "unpriced"
            row.update(traded=True, dte=p["dte_at_open"], cost=p["cost_basis"] or 0,
                       cur=round(cur, 2), hyb=round(hyb, 2), hyb_src=src)
        rows.append(row)
    out = {"date": date_str, "graded_at": time.time(), "signals": len(rows),
           "traded": sum(r["traded"] for r in rows), "max_gap_min": round(gap / 60), "rows": rows}
    out["skipped"] = len(rows) == 0 or gap > 3600
    DAYS.mkdir(exist_ok=True)
    (DAYS / f"{date_str}.json").write_text(json.dumps(out, indent=1))
    return out


def _sum(rows, k):
    return sum(r.get(k) or 0 for r in rows)


def _ret(rows, k="cur"):
    cost = _sum(rows, "cost")
    return (_sum(rows, k) / cost * 100) if cost else 0.0


def status() -> str:
    days = []
    for d in WINDOW + EXTRA:
        f = DAYS / f"{d}.json"
        if f.exists():
            days.append(json.loads(f.read_text()))
    counted = [d for d in days if not d["skipped"]][:NEED]
    L = [f"# ShanSeeker leads - status ({_et(time.time()):%Y-%m-%d %H:%M} ET)",
         f"Prereg: PREREG_LEADS_1202.md. Sessions counted: {len(counted)}/{NEED}. "
         + ("VERDICT BELOW." if len(counted) >= NEED else "Numbers only - no verdict until 10 sessions."), "",
         "| Date | Signals | Traded | EARLY opt % | LATE opt % | EARLY R/sig | LATE R/sig | Current $ | Hybrid $ | 1h-retrace R | Skipped |",
         "|---|---|---|---|---|---|---|---|---|---|---|"]
    for d in days:
        rs = d["rows"]; tr = [r for r in rs if r["traded"]]
        e = [r for r in tr if r["early"]]; l = [r for r in tr if not r["early"]]
        es = [r for r in rs if r["early"]]; ls = [r for r in rs if not r["early"]]
        dr = [r for r in rs if r["setup"] == "disp_retrace_1h"]
        L.append(f"| {d['date']} | {d['signals']} | {d['traded']} | {_ret(e):+.1f}% | {_ret(l):+.1f}% | "
                 f"{_sum(es,'r')/max(1,len(es)):+.2f} | {_sum(ls,'r')/max(1,len(ls)):+.2f} | "
                 f"{_sum(tr,'cur'):+.0f} | {_sum(tr,'hyb'):+.0f} | {_sum(dr,'r'):+.1f} ({len(dr)}) | "
                 f"{'yes' if d['skipped'] else ''} |")
    if len(counted) >= NEED:
        L += ["", "## Verdict (one look)"] + verdict(counted)
    text = "\n".join(L) + "\n"
    (HERE / "LEADS_STATUS.md").write_text(text, encoding="utf-8")
    return text


def verdict(days) -> list[str]:
    allr = [r for d in days for r in d["rows"]]
    tr = [r for r in allr if r["traded"]]
    V = []
    # A
    e = [r for r in tr if r["early"]]; l = [r for r in tr if not r["early"]]
    es = [r for r in allr if r["early"]]; ls = [r for r in allr if not r["early"]]
    a1 = _sum(e, "cur") < 0
    a2 = _ret(e) <= _ret(l) - 3
    a3 = _sum(es, "r") / max(1, len(es)) < _sum(ls, "r") / max(1, len(ls))
    a4n = sum(1 for d in days if _ret([r for r in d["rows"] if r["traded"] and r["early"]])
              < _ret([r for r in d["rows"] if r["traded"] and not r["early"]]))
    a4 = a4n >= 6
    V.append(f"- **A (no entries before 10:15): {'PASS' if a1 and a2 and a3 and a4 else 'FAIL'}** - "
             f"A1 EARLY ${_sum(e,'cur'):+.0f} {'ok' if a1 else 'x'}; A2 {_ret(e):+.1f}% vs {_ret(l):+.1f}% {'ok' if a2 else 'x'}; "
             f"A3 R/sig {_sum(es,'r')/max(1,len(es)):+.2f} vs {_sum(ls,'r')/max(1,len(ls)):+.2f} {'ok' if a3 else 'x'}; "
             f"A4 {a4n}/10 sessions {'ok' if a4 else 'x'}")
    # B
    diff = _sum(tr, "hyb") - _sum(tr, "cur"); cost = _sum(tr, "cost")
    per = [_sum([r for r in d["rows"] if r["traded"]], "hyb") - _sum([r for r in d["rows"] if r["traded"]], "cur") for d in days]
    b1 = cost > 0 and diff >= 0.02 * cost
    b2 = sum(x > 0 for x in per) >= 6
    b3 = (diff - max(per)) > 0
    V.append(f"- **B (hybrid exit): {'PASS' if b1 and b2 and b3 else 'FAIL'}** - "
             f"B1 +${diff:.0f} on ${cost:.0f} ({diff/cost*100 if cost else 0:+.1f}%, need +2%) {'ok' if b1 else 'x'}; "
             f"B2 {sum(x > 0 for x in per)}/10 sessions {'ok' if b2 else 'x'}; B3 without best day ${diff-max(per):+.0f} {'ok' if b3 else 'x'}")
    # C
    dr = [r for r in allr if r["setup"] == "disp_retrace_1h"]
    oth = [r for r in allr if r["setup"] != "disp_retrace_1h"]
    res = [r for r in dr if r["result"] in ("t1", "stop")]
    c1 = len(res) >= 30
    rps = _sum(dr, "r") / max(1, len(dr)); orps = _sum(oth, "r") / max(1, len(oth))
    c2 = rps > 0 and rps > orps
    c3 = _sum(sorted(dr, key=lambda r: r["r"])[:-3], "r") > 0
    drt = [r for r in dr if r["traded"]]
    c4 = _sum(drt, "cur") > 0
    tag = "INCONCLUSIVE (n<30, extend once)" if not c1 else ("PASS" if c2 and c3 and c4 else "FAIL")
    V.append(f"- **C (disp_retrace_1h): {tag}** - C1 resolved {len(res)} {'ok' if c1 else 'x'}; "
             f"C2 R/sig {rps:+.2f} vs others {orps:+.2f} {'ok' if c2 else 'x'}; "
             f"C3 without best 3 {_sum(sorted(dr, key=lambda r: r['r'])[:-3], 'r'):+.1f}R {'ok' if c3 else 'x'}; "
             f"C4 options ${_sum(drt,'cur'):+.0f} (hybrid ${_sum(drt,'hyb'):+.0f}) {'ok' if c4 else 'x'}")
    V.append("- A pass is a proposal to Shan, never an automatic change.")
    return V


if __name__ == "__main__":
    a = sys.argv[1:]
    if a and a[0] == "--status":
        print(status())
    else:
        d = a[0] if a else dt.datetime.now(ET).strftime("%Y-%m-%d")
        g = grade(d)
        print(f"{d}: {g['signals']} signals, {g['traded']} traded, max gap {g['max_gap_min']} min, skipped={g['skipped']}")
        print(status())
