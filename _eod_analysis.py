"""End-of-day analysis for today's alerts.

Pulls every fired alert, candidate, flow alert, and Mimir auto-paper-trade from
today's ET trading session and reports the headline metrics + structural insights.
"""
from lib.snapshots import connect
from datetime import datetime, timezone, timedelta
from collections import Counter, defaultdict

ET = timezone(timedelta(hours=-4))
now = datetime.now(ET)
midnight = datetime(now.year, now.month, now.day, tzinfo=ET).timestamp()
print(f"=== {now.strftime('%Y-%m-%d %H:%M ET')} -- Today's Mimir activity ===")

with connect() as c:
    fired = [dict(r) for r in c.execute(
        "SELECT * FROM alerts_log WHERE fired_at >= ? ORDER BY fired_at", (midnight,)
    ).fetchall()]
    cands = [dict(r) for r in c.execute(
        "SELECT * FROM setup_candidates WHERE last_seen >= ?", (midnight,)
    ).fetchall()]
    flow = [dict(r) for r in c.execute(
        "SELECT * FROM flow_alerts WHERE captured_at >= ?", (midnight,)
    ).fetchall()]
    journal = [dict(r) for r in c.execute(
        "SELECT * FROM alert_journal WHERE captured_at >= ?", (midnight,)
    ).fetchall()]
    paper_today = [dict(r) for r in c.execute(
        "SELECT * FROM paper_positions WHERE opened_at >= ?", (midnight,)
    ).fetchall()]
    auto_paper = [p for p in paper_today if p.get("trigger_source") == "setup_high_conf"]

print()
print(f"fired alerts:    {len(fired)}")
print(f"candidates seen: {len(cands)}")
print(f"flow alerts:     {len(flow)}")
print(f"journal entries: {len(journal)}")
print(f"paper trades:    {len(paper_today)} total ({len(auto_paper)} from Mimir auto-track)")

# === 1. FIRED ALERT OUTCOMES ===
print()
print("=" * 70)
print("[1] FIRED ALERTS -- breakdown by status + system_state")
print("=" * 70)
if not fired:
    print("(none -- collector logged zero fires today)")
else:
    by_status = Counter(a["status"] for a in fired)
    by_sys = Counter(a.get("system_state") or "(none)" for a in fired)
    by_setup = Counter((a["setup_type"], a["direction"]) for a in fired)
    print(f"  legacy status   : {dict(by_status)}")
    print(f"  system_state    : {dict(by_sys)}")
    print()
    print("  By (setup, direction):")
    for (s, d), n in by_setup.most_common():
        print(f"    {s:18} {d:8} {n}")
    print()
    print("  Confidence distribution:")
    confs = [a["confidence"] for a in fired]
    buckets = {"<70": 0, "70-79": 0, "80-89": 0, "90-99": 0, "100": 0}
    for cf in confs:
        k = "100" if cf >= 100 else ("90-99" if cf >= 90 else ("80-89" if cf >= 80 else ("70-79" if cf >= 70 else "<70")))
        buckets[k] += 1
    for k, v in buckets.items():
        if v:
            print(f"    {k:6} {v}")
    print()
    print("  Resolved (hit_target / stopped / invalidated):")
    resolved = [a for a in fired if a.get("system_state") in ("hit_target", "invalidated", "stopped_out", "expired")]
    if resolved:
        for a in resolved:
            ft = datetime.fromtimestamp(a["fired_at"], ET).strftime("%H:%M")
            mfe = a.get("max_return_pct") or 0
            mae = a.get("min_return_pct") or 0
            sys_s = a.get("system_state") or "?"
            print(f"    #{a['id']:>4} {ft} {a['ticker']:>5} {a['setup_type']:14} {a['direction']:8} "
                  f"conf={a['confidence']:>3}  MFE={mfe:+.2f}% MAE={mae:+.2f}%  -> {sys_s}")
    else:
        print("    (no resolved alerts yet)")
    print()
    print("  Lifecycle pending vs terminal:")
    pending = [a for a in fired if (a.get("system_state") or "active") not in (
        "hit_target", "invalidated", "stopped_out", "expired")]
    terminal = [a for a in fired if (a.get("system_state") or "") in (
        "hit_target", "invalidated", "stopped_out", "expired")]
    print(f"    pending: {len(pending)}  terminal: {len(terminal)}")
    if terminal:
        hits = sum(1 for a in terminal if a["system_state"] == "hit_target")
        losses = sum(1 for a in terminal if a["system_state"] in ("invalidated", "stopped_out"))
        print(f"    hit_target: {hits}, invalid+stopped: {losses}")
        if (hits + losses) > 0:
            print(f"    win_rate (terminal only): {hits/(hits+losses)*100:.0f}%  ({hits}/{hits+losses})")

# === 2. CANDIDATE FUNNEL ===
print()
print("=" * 70)
print("[2] CANDIDATE FUNNEL -- watched, gate state, fired-vs-dropped")
print("=" * 70)
if not cands:
    print("(none)")
else:
    by_status = Counter(c["status"] for c in cands)
    by_confirm = Counter(c.get("confirm_state") or "(null)" for c in cands)
    by_setup = Counter(c["setup_type"] for c in cands)
    print(f"  status:        {dict(by_status)}")
    print(f"  confirm_state: {dict(by_confirm)}")
    print(f"  by setup type:")
    for s, n in by_setup.most_common():
        print(f"    {s:18} {n}")
    confirmed_unfired = [c for c in cands if c.get("confirm_state") == "confirmed" and c["status"] != "fired"]
    if confirmed_unfired:
        print(f"\n  Confirmed but not fired ({len(confirmed_unfired)}):")
        for c in confirmed_unfired[:5]:
            print(f"    {c['ticker']:6} {c['setup_type']:14} {c['direction']:8} max_conf={c.get('max_conf_seen')}")
    rejected = [c for c in cands if c.get("confirm_state") == "rejected"]
    print(f"\n  Confirm-gate REJECTED: {len(rejected)} candidates")
    if rejected:
        rej_by_type = Counter((c["setup_type"], c["direction"]) for c in rejected)
        for (s, d), n in rej_by_type.most_common(5):
            print(f"    {s:18} {d:8} {n} rejections")

# === 3. MIMIR AUTO-PAPER-TRACK (new this session) ===
print()
print("=" * 70)
print("[3] MIMIR AUTO-PAPER-TRACK -- the 1-contract conf>=90 shadow trades")
print("=" * 70)
if not auto_paper:
    print("(no auto-paper-trades opened today)")
else:
    n_open = sum(1 for p in auto_paper if p["status"] in ("open", "partial_t1"))
    n_closed = sum(1 for p in auto_paper if p["status"] not in ("open", "partial_t1"))
    total_cost = sum(p.get("cost_basis", 0) for p in auto_paper)
    unrl = sum(p.get("unrealized_pnl") or 0 for p in auto_paper if p["status"] in ("open", "partial_t1"))
    realized = sum(p.get("realized_pnl") or 0 for p in auto_paper)
    print(f"  opened:    {len(auto_paper)}")
    print(f"  still open: {n_open}")
    print(f"  closed:    {n_closed}")
    print(f"  total deployed: ${total_cost:,.2f}")
    print(f"  unrealized P&L: ${unrl:+,.2f}")
    print(f"  realized P&L:   ${realized:+,.2f}")
    print(f"  TOTAL P&L:      ${unrl + realized:+,.2f}")
    print()
    print("  Per trade:")
    for p in auto_paper:
        ot = datetime.fromtimestamp(p["opened_at"], ET).strftime("%H:%M")
        sym_short = f"${p['strike']:.0f}{'C' if p['is_call'] else 'P'}"
        rp = p.get("realized_pnl") or 0
        up = p.get("unrealized_pnl") or 0
        print(f"    #{p['id']:>3} {ot} ref=#{p['trigger_ref']:>5}  {p['underlying']:>5} {sym_short:>6} "
              f"entry=${p['entry_premium']:.2f}  status={p['status']:14} "
              f"realized=${rp:+.2f} unrealized=${up:+.2f}")

# === 4. FLOW STREAM ===
print()
print("=" * 70)
print("[4] FLOW STREAM -- institutional alerts (mega/grenade kept, mega NOT discord-pushed)")
print("=" * 70)
print(f"  total alerts: {len(flow)}")
if flow:
    bulls = sum(1 for f in flow if f["is_call"])
    bears = len(flow) - bulls
    tot_prem = sum(f.get("alert_premium") or 0 for f in flow)
    print(f"  bullish: {bulls}  bearish: {bears}  net: {bulls-bears:+d}")
    print(f"  total premium spent: ${tot_prem:,.0f}")
    by_t = defaultdict(lambda: {"n": 0, "prem": 0.0, "bull": 0, "bear": 0})
    for f in flow:
        t = f["underlying"]
        by_t[t]["n"] += 1
        by_t[t]["prem"] += f.get("alert_premium") or 0
        if f["is_call"]:
            by_t[t]["bull"] += 1
        else:
            by_t[t]["bear"] += 1
    print("\n  Top by premium:")
    for t, d in sorted(by_t.items(), key=lambda x: -x[1]["prem"])[:10]:
        print(f"    {t:6} {d['n']:>3} alerts  bull/bear {d['bull']}/{d['bear']}  ${d['prem']:>11,.0f}")

# === 5. JOURNAL ===
print()
print("=" * 70)
print("[5] FLOW JOURNAL -- grenade/mega tracked forward")
print("=" * 70)
if not journal:
    print("(none)")
else:
    by_tier = Counter(j["tier"] for j in journal)
    print(f"  by tier: {dict(by_tier)}")
    finalized = [j for j in journal if j["status"] == "finalized"]
    if finalized:
        peaks = [j["peak_return_pct"] or 0 for j in finalized]
        t1_hits = sum(1 for j in finalized if j.get("t1_hit"))
        print(f"  finalized: {len(finalized)}, avg peak={sum(peaks)/len(peaks):+.1f}%, best={max(peaks):+.1f}%")
        print(f"  T1 hits (+25%): {t1_hits}/{len(finalized)}")
    ga = Counter(j.get("gex_agreement") or "?" for j in journal)
    print(f"  GEX agreement: {dict(ga)}")

# === 6. TIME-OF-DAY ===
print()
print("=" * 70)
print("[6] TIME-OF-DAY")
print("=" * 70)
by_hour = Counter()
for a in fired:
    by_hour[datetime.fromtimestamp(a["fired_at"], ET).hour] += 1
for h in sorted(by_hour):
    print(f"  {h:02}:00 ET  fired={by_hour[h]}")

# === 7. TOP-LINE TAKEAWAYS ===
print()
print("=" * 70)
print("[7] TAKEAWAYS")
print("=" * 70)
takeaways = []
if not fired:
    takeaways.append("- Zero alerts fired today (confirm-gate held everything OR after-hours)")
else:
    takeaways.append(f"- {len(fired)} alerts fired across {len(set(a['ticker'] for a in fired))} tickers")
if cands:
    rej = sum(1 for c in cands if c.get("confirm_state") == "rejected")
    if rej > 0:
        takeaways.append(f"- Gate REJECTED {rej} candidates that would have crossed fire threshold")
if auto_paper:
    if (sum(p.get("unrealized_pnl") or 0 for p in auto_paper) + sum(p.get("realized_pnl") or 0 for p in auto_paper)) > 0:
        takeaways.append(f"- Auto-paper-track is NET POSITIVE today")
    else:
        takeaways.append(f"- Auto-paper-track is NET NEGATIVE/FLAT today")
if flow:
    # GEX-opposing share
    opp = sum(1 for j in journal if j.get("gex_agreement") == "opposes")
    if opp and journal:
        takeaways.append(f"- {opp}/{len(journal)} journal entries had flow OPPOSING GEX (structural fade signal)")
for t in takeaways:
    print(t)
