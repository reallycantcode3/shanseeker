"""EOD scorecard — the one-paragraph evening read for the data-collection phase.

Auto-generated after each close (wired into the collector's off-hours loop).
Purpose: keep the operator engaged with the data WITHOUT touching the
machine. Reports the day + the running tallies of the PRE-REGISTERED
questions, each with its decision bar, so "should we change X?" is always
answered by "has the bar been hit?" instead of by mood.

Pre-registered questions (set 2026-06-11, measured from that date):
  Q1  disp_retrace_15m bearish in NEGATIVE gamma → trap offset when the
      session cell reaches n>=30 across >=5 distinct days.
  Q2  95+ real ledger vs 90-94 shadows → drop AUTO_PAPER to 90 if the
      90-94 shadow population clearly outperforms over >=2 weeks.
  Q3  AI gate advisory → flip back to blocking if ai_skip-tagged positions
      keep underperforming untagged.
  Q4  big_print → promote/demote at n>=20 tracked outcomes.

No AI calls — pure SQL. Output goes to the collector log, the ai_notes
table (kind='eod_scorecard', cost 0), and best-effort Discord firehose.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timedelta

log = logging.getLogger("eod_scorecard")

MEASURE_FROM = "2026-06-11"   # pre-registration date — tallies start here


def _et_now():
    import zoneinfo
    return datetime.now(zoneinfo.ZoneInfo("America/New_York"))


def build_scorecard() -> str:
    from .snapshots import connect
    now_et = _et_now()
    day0 = now_et.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    epoch = datetime.strptime(MEASURE_FROM, "%Y-%m-%d").replace(
        tzinfo=now_et.tzinfo).timestamp()
    L: list[str] = [f"📋 EOD SCORECARD — {now_et.strftime('%a %Y-%m-%d')}"]

    with connect() as c:
        # ── today's fires + session outcomes ──
        fires = [dict(r) for r in c.execute(
            "SELECT * FROM alerts_log WHERE fired_at >= ?", (day0,)).fetchall()]
        if fires:
            bands = {"95+": 0, "90-94": 0, "85-89": 0}
            for f in fires:
                cv = f["confidence"] or 0
                bands["95+" if cv >= 95 else "90-94" if cv >= 90 else "85-89"] += 1
            L.append(f"Fires: {len(fires)} ({bands['95+']}×95+ / "
                     f"{bands['90-94']}×90-94 / {bands['85-89']}×85-89)")
            for d in ("bullish", "bearish"):
                g = [f for f in fires if f["direction"] == d
                     and f.get("fin_session_pct") is not None]
                if g:
                    avg = sum(f["fin_session_pct"] or 0 for f in g) / len(g)
                    w = sum(1 for f in g if (f["fin_session_pct"] or 0) > 0.05)
                    L.append(f"  {d}: n={len(g)} win={w/len(g)*100:.0f}% "
                             f"avg session final={avg:+.2f}%")
        else:
            L.append("Fires: none today")

        # ── real ledger ──
        a = dict(c.execute("SELECT * FROM paper_account WHERE id=1").fetchone())
        closed_today = [dict(r) for r in c.execute(
            """SELECT * FROM paper_positions WHERE COALESCE(is_shadow,0)=0
               AND closed_at >= ?""", (day0,)).fetchall()]
        opened_today = c.execute(
            """SELECT COUNT(*) FROM paper_positions WHERE COALESCE(is_shadow,0)=0
               AND opened_at >= ?""", (day0,)).fetchone()[0]
        day_pnl = sum(p["realized_pnl"] or 0 for p in closed_today)
        L.append(f"Real ledger: {opened_today} opened, {len(closed_today)} closed, "
                 f"day P&L ${day_pnl:+.2f} | balance ${a['balance']:.2f} "
                 f"({a['wins']}W/{a['losses']}L since reset)")

        # ── shadows today ──
        sh = [dict(r) for r in c.execute(
            """SELECT * FROM paper_positions WHERE COALESCE(is_shadow,0)=1
               AND closed_at >= ?""", (day0,)).fetchall()]
        if sh:
            tot = sum(p["realized_pnl"] or 0 for p in sh)
            w = sum(1 for p in sh if (p["realized_pnl"] or 0) > 0)
            L.append(f"Shadows closed: {len(sh)} ({w}W) total ${tot:+.2f} "
                     f"(ungated-world P&L, 1-lot fills)")

        # ── pre-registered question tallies (cumulative since epoch) ──
        L.append(f"— Pre-registered questions (since {MEASURE_FROM}) —")

        # Q1: disp_15m bearish × neg gamma session cell
        q1 = [dict(r) for r in c.execute(
            """SELECT fired_at, fin_session_pct FROM alerts_log
               WHERE setup_type='disp_retrace_15m' AND direction='bearish'
               AND gex_sign_at_fire='neg' AND fired_at >= ?
               AND fin_session_pct IS NOT NULL""", (epoch,)).fetchall()]
        if q1:
            import zoneinfo
            et = zoneinfo.ZoneInfo("America/New_York")
            days = len({datetime.fromtimestamp(r["fired_at"], et).date() for r in q1})
            avg = sum(r["fin_session_pct"] or 0 for r in q1) / len(q1)
            hit = "✅ BAR HIT — add trap offset" if (len(q1) >= 30 and days >= 5) \
                  else f"bar: n≥30 & ≥5 days (at {len(q1)}/{days})"
            L.append(f"Q1 disp15m-bear×neg-gamma: n={len(q1)} days={days} "
                     f"avg={avg:+.2f}% | {hit}")
        else:
            L.append("Q1 disp15m-bear×neg-gamma: no qualifying fires yet")

        # Q2: 95+ real vs 90-94 shadow (cumulative)
        real95 = c.execute(
            """SELECT COALESCE(SUM(pp.realized_pnl),0), COUNT(*)
               FROM paper_positions pp JOIN alerts_log al
                 ON CAST(pp.trigger_ref AS INTEGER)=al.id
               WHERE COALESCE(pp.is_shadow,0)=0 AND pp.closed_at IS NOT NULL
               AND pp.opened_at >= ? AND al.confidence >= 95""", (epoch,)).fetchone()
        sh9094 = c.execute(
            """SELECT COALESCE(SUM(pp.realized_pnl),0), COUNT(*)
               FROM paper_positions pp JOIN alerts_log al
                 ON CAST(pp.trigger_ref AS INTEGER)=al.id
               WHERE COALESCE(pp.is_shadow,0)=1 AND pp.closed_at IS NOT NULL
               AND pp.opened_at >= ? AND al.confidence BETWEEN 90 AND 94""",
            (epoch,)).fetchone()
        L.append(f"Q2 95+ real: ${real95[0]:+.2f} (n={real95[1]}) vs "
                 f"90-94 shadow: ${sh9094[0]:+.2f} (n={sh9094[1]}) | "
                 f"bar: 2wk of data, clear gap → move AUTO bar")

        # Q3: ai_skip-tagged vs untagged (all closed positions since epoch)
        rows = c.execute(
            """SELECT gate_tags, realized_pnl FROM paper_positions
               WHERE closed_at IS NOT NULL AND opened_at >= ?
               AND gate_tags IS NOT NULL""", (epoch,)).fetchall()
        skip_p, skip_n, other_p, other_n = 0.0, 0, 0.0, 0
        for r in rows:
            pnl = r["realized_pnl"] or 0
            if "ai_skip" in (r["gate_tags"] or ""):
                skip_p += pnl; skip_n += 1
            else:
                other_p += pnl; other_n += 1
        if skip_n or other_n:
            sa = skip_p / skip_n if skip_n else 0
            oa = other_p / other_n if other_n else 0
            L.append(f"Q3 AI-skip-tagged: avg ${sa:+.2f}/trade (n={skip_n}) vs "
                     f"untagged ${oa:+.2f} (n={other_n}) | bar: persistent gap "
                     f"→ flip gate back to blocking")

        # Q4: big_print sample
        q4 = c.execute(
            """SELECT COUNT(*), SUM(CASE WHEN fin_session_pct > 0.05 THEN 1 ELSE 0 END)
               FROM alerts_log WHERE setup_type='big_print'
               AND fin_session_pct IS NOT NULL""").fetchone()
        L.append(f"Q4 big_print: {q4[0] or 0} tracked outcomes "
                 f"({q4[1] or 0} session-wins) | bar: n≥20 → promote/demote")

        # ── big prints today ──
        bp = [dict(r) for r in c.execute(
            """SELECT * FROM alerts_log WHERE setup_type='big_print'
               AND fired_at >= ?""", (day0,)).fetchall()]
        for b in bp:
            L.append(f"🚨 {b['thesis'][:120]}")

    return "\n".join(L)


def post_scorecard() -> str:
    """Build + persist + (best-effort) Discord. Returns the text."""
    text = build_scorecard()
    for line in text.split("\n"):
        log.info("  %s", line)
    try:
        from .snapshots import connect
        with connect() as c:
            c.execute(
                """INSERT INTO ai_notes (kind, created_at, model, text,
                       input_tokens, output_tokens, cache_read_tokens, cost_usd, meta_json)
                   VALUES ('eod_scorecard', ?, 'none', ?, 0, 0, 0, 0, '{}')""",
                (time.time(), text),
            )
    except Exception as e:
        log.debug("scorecard persist failed: %s", e)
    try:
        from .notifier import WEBHOOK_FIREHOSE, _post
        if WEBHOOK_FIREHOSE:
            _post(WEBHOOK_FIREHOSE, {"embeds": [{
                "title": "📋 EOD Scorecard",
                "description": text[:3900],
                "color": 0x3a4a6a,
            }]})
    except Exception as e:
        log.debug("scorecard discord failed: %s", e)
    return text
