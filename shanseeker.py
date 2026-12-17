"""Continuous GEX snapshot collector.

Polls Bullflow netgex for every watchlist ticker on rotation.
With 20 tickers @ 5.5 sec each, full cycle ≈ 110 sec → each ticker refreshes every ~2 min.

Run alongside `flow_stream.py` to also capture the live alert stream.
"""
from __future__ import annotations

import logging
import signal
import sys
import time
from datetime import datetime

import zoneinfo

from lib.bullflow import Bullflow
from lib import moc as _moc   # SPX MOC calculator: SPX-first polling 15:30-16:00 ET (2026-12-01)
from lib.config import ALL_TICKERS, NETGEX_INTERVAL_SEC, current_watchlist
from lib.snapshots import (
    save_snapshot, init_db, log_pushed_alert, log_pushed_alert_with_calibration, update_pending_alerts,
    upsert_candidate, mark_candidate_fired, sweep_stale_candidates, WATCH_THRESHOLD,
    candidate_confirm_state, REQUIRE_CONFIRMATION,
    CONFIRM_FAVORABLE_PCT, CONFIRM_STOP_PCT,
    snapshot_at_or_before, snapshot_at_open_today, snapshot_at_prev_close,
    snapshot_n_days_ago, alerts_for_ticker,
)
from lib.analyzer import analyze, build_multi_window
from lib.setups import detect_setups
from lib.journal import update_pending_journal_entries
from lib.conflict_resolver import resolve_setups
from lib.paper_trader import (
    decide_setup_trade, upgrade_to_ultra_if_confluence, open_position,
    update_open_positions,
)
from lib.trade_picker import pick_contract

# Setups with confidence >= this threshold get logged as alerts.
# Raised 70 → 85 (2026-06-08): 25-day audit showed the 80-84 conf bucket
# has 0.60 MFE/MAE ratio across 221 fires — net-negative expectancy noise.
# The 70-79 bucket measures fine (1.35) but is mostly setup_type='failed_break'
# which only fires at lower conf anyway; loss is small.
FIRE_CONFIDENCE_THRESHOLD = 70   # 2026-12-01: every PA-triggered setup is LOGGED (quiet data); only high-confidence is SHOWN

# Auto-paper threshold — every CONFIRMED fire at/above this auto-papers 1 contract.
# 95 → 85 (2026-06-23, per Shan: "take more trades"). Now == FIRE_CONFIDENCE_THRESHOLD,
# so Mimir paper-trades every confirmed signal it emits. Data-backed, not just volume:
# on the playable +20% win metric (lib/win_criteria) the 85-89 band was the BEST
# (46% vs 90-94=34%, 95-99=31%, 100=33%; n=241 graded), and corr(confidence,outcome)
# is ~0 — so lowering the bar adds trades WITHOUT lowering quality. Hard risk rails
# still throttle the count (confirm-gate, same-direction-open, cooldown, $300/10%-book
# cap). The AI trader-vet runs ADVISORY on all of these (AI_GATE_BLOCKING=False);
# flipping it to blocking (Phase 5) is the future selectivity layer. Dial to 90 for
# a moderate increase instead of taking every signal.
AUTO_PAPER_CONFIDENCE = 85
MIN_CONTRACT_MID = 0.30        # B8: no contract under $0.30 mid
MAX_SPREAD_FRACTION = 0.15     # B8: spread must be <= 15% of mid

# AI gate TAKE confidence floor (2026-06-10). confluence_gate's contract was
# always "trade iff verdict=TAKE AND confidence >= floor" but the floor was
# never enforced — a TAKE at confidence 10 traded. 60 matches the prompt's own
# language ("a noisy 5-signal stack might be 60").
AI_GATE_MIN_TAKE_CONF = 60

# DATA COLLECTION MODE (2026-06-10 PM):
# AI_GATE_BLOCKING=False → the AI verdict is computed, logged, stamped onto
# the position's gate_tags, and counted in shadow counterfactuals — but it no
# longer blocks the paper trade. Today the gate skipped ~100% of setup fires;
# advisory mode buys throughput while the verdicts keep accumulating, so in
# ~2 weeks "AI-skip trades did X vs AI-take trades did Y" is a measured
# answer. Flip back to True before any real-money phase.
AI_GATE_BLOCKING = False
# AI consulted for EVERY emitted signal at/above this conf (2026-06-23, per Shan:
# the feed should "think like a trader" — every signal carries the vet's take/pass
# + reasoning for the user to read). Lowered 90 → 85 (== FIRE_CONFIDENCE_THRESHOLD)
# so the whole emitted feed is vetted. ADVISORY only: AI_GATE_BLOCKING stays False,
# so this changes API call volume (~$3 → ~$5-8/mo, under the soft cap), NOT which
# trades are taken. The gate fails OPEN if the cap is hit (monitor monthly_spend).
AI_GATE_EVAL_MIN_CONF = 85
# 2026-12-01 (Shan): AI confluence layer REMOVED. No Claude call per fire, no
# ai_skip tags, no AI Discord pushes. Set True only to bring it back.
AI_CONFLUENCE_ENABLED = False

# Hard suppression list — (setup_type, direction) pairs that don't fire AT ALL.
# Different from edge_gate SUPPRESSED (which still records to the alerts_log
# for ongoing measurement). These setups have been proven net-negative across
# n≥100 samples and don't deserve UI airtime.
SUPPRESS_FIRE_PAIRS: set[tuple[str, str]] = {
    # 263 fires, 0.53 MFE/MAE, 50% hit but loses on payoff. The dominant noise
    # source in /today. Re-evaluate after 50 fires under the new gates.
    ("flip_proximity", "bearish"),
}

# Proven day-robust LOSERS (2026-06-24 full analysis, playable +20% win metric):
# keep FIRING them (broad feed for Shan + continued measurement) but do NOT let
# Mimir auto-paper them — now that AUTO_PAPER=85 they'd otherwise be live paper
# losses. Distinct from SUPPRESS_FIRE_PAIRS (which blocks the fire entirely).
AUTO_PAPER_EXCLUDE_PAIRS: set[tuple[str, str]] = {
    ("failed_break", "bullish"),     # 12.4% graded over 11 distinct days
    # 2026-12-08 (Shan "Do it now"): shadow 12-01..12-07 n239 -$5,257 (-10.8%),
    # real 5 trades -$72. Shadow keeps opening it (tag proven_loser).
    ("failed_break", "bearish"),
    ("pin_magnet", "bearish"),       # 0 wins / 11, across 5 days
    ("level_rejection", "bullish"),  # 0 wins / 13
    ("level_rejection", "bearish"),
}

ET = zoneinfo.ZoneInfo("America/New_York")
log = logging.getLogger("mimir")

# Displacement bars cache — ticker → (m15, hr1, fetched_at). See the cache
# comment at the displacement fetch site.
_DISP_BARS_CACHE: dict[str, tuple] = {}
DISP_BARS_TTL_SEC = 300


def _build_entry_context(s, sid) -> dict:
    """Rich entry-context stamp for a paper position (2026-06-23).

    Confidence + calibration come from the setup/module; the dealer-regime
    fields come from the just-written alerts_log row (authoritative — they were
    computed at fire), so a paper position is always consistent with its alert.
    Pure enrichment: a failure here just leaves fields NULL, never blocks the
    trade.
    """
    from lib.confidence_calibration import CALIBRATION_MODE
    ctx = {
        "alert_id": int(sid) if str(sid).isdigit() else None,
        "raw_confidence": getattr(s, "raw_confidence", None),
        "calibrated_confidence": getattr(s, "confidence", None),
        "calibration_note": getattr(s, "calibration_note", None),
        "calibration_mode_at_fire": CALIBRATION_MODE,
    }
    try:
        from lib.snapshots import connect
        with connect() as c:
            r = c.execute(
                "SELECT iv_regime_at_fire, gex_sign_at_fire, vanna_posture_at_fire, "
                "vanna_net_vex_at_fire FROM alerts_log WHERE id=?",
                (int(sid),),
            ).fetchone()
        if r:
            ctx["iv_regime_at_fire"] = r["iv_regime_at_fire"]
            ctx["gex_sign_at_fire"] = r["gex_sign_at_fire"]
            ctx["vanna_posture_at_fire"] = r["vanna_posture_at_fire"]
            ctx["vanna_net_vex_at_fire"] = r["vanna_net_vex_at_fire"]
    except Exception as e:
        log.debug("entry-context regime read failed for sid=%s: %s", sid, e)
    return ctx


def _attempt_auto_paper(setup_like, analysis, sid, ticker, client,
                         chart_read=None, dynamics=None, recent_flow=None):
    """Attempt the high-conf auto-paper trade for any setup that just fired.

    `chart_read` / `dynamics` / `recent_flow` feed the AI confluence gate.
    The gate's prompt promises Claude chart context, dealer-flow dynamics,
    and recent ticker activity — before 2026-06-10 none of them were in the
    context, so the model was asked to count "3 independent confluences"
    while holding ~2 evidence families. All three are already computed in
    process_ticker; pass them through.

    Direction-agnostic — works for BOTH bullish (call) and bearish (put)
    setups. Previously this logic was inlined in the main `for s in actionable`
    loop, which meant ONLY setups detected through detect_setups() got the
    auto-paper hook. The intraday displacement triggered path (mostly bearish
    fires today) silently skipped auto-paper entirely. Extracting to a helper
    so every fire path can call it.

    setup_like only needs: ticker, setup_type, direction, confidence,
    horizon, target_strike, spot_price, thesis. A regular Setup or a
    SimpleNamespace both work.

    Returns the position id if the trade opened, None otherwise. NEVER
    raises — every failure is logged + (where possible) recorded as a
    paper_decisions row.
    """
    from types import SimpleNamespace
    try:
        s = setup_like
        # SHADOW MODE (2026-06-10): every directional fire >= the FIRE
        # threshold gets this far — a shadow position opens for ALL of them,
        # tagged with whichever gates would have blocked the real trade.
        # The real auto-paper track still requires conf >= AUTO_PAPER + every
        # gate clean, exactly as before. Shadows are how the gates get
        # measured instead of trusted.
        if not (s.confidence >= FIRE_CONFIDENCE_THRESHOLD
                and getattr(s, "horizon", None) in ("0dte", "weekly")):
            return None
        from lib.trade_picker import pick_contract
        from lib.option_symbol import (occ_symbol, next_friday_at_or_after,
                                        nearest_listed_expiry,
                                        current_option_premium_with_source)
        from lib.paper_trader import open_high_conf_paper_position, log_decision
        from datetime import date, timedelta

        idea = pick_contract(s, analysis)
        is_call = "CALL" in (idea.action or "").upper()
        # Snap to an expiry that ACTUALLY EXISTS for this ticker. "0dte" on a
        # single name (Friday weeklies only) means the nearest listed expiry,
        # not literally today — building today's date produced nonexistent
        # contracts (O:META260611C...) that could never get a live quote.
        if s.horizon == "0dte":
            expiry = nearest_listed_expiry(s.ticker, date.today())
        else:
            expiry = nearest_listed_expiry(
                s.ticker, next_friday_at_or_after(date.today() + timedelta(days=1)))
        # B8 (2026-12-01): pick the listed strike by DELTA (target 0.40, band
        # 0.30-0.55) from live Robinhood quotes; buy at the ask. Yahoo is the
        # fallback when RH is unavailable.
        rh_q = None
        try:
            from lib.rh_quotes import pick_by_delta
            rh_q = pick_by_delta(s.ticker, expiry, is_call, s.spot_price)
        except Exception as _e:
            log.debug("    RH pick failed: %s", _e)
        # 2026-12-08 (Shan, DISP_RETRACE_1207 seat D #1): no Robinhood two-sided quote = no trade.
        # The Yahoo fallback had no bid, so the spread gate never ran; 14/49 disp_retrace_1h trades
        # priced that way lost -$222. Logged as a skipped decision.
        if not rh_q or not rh_q.get("ask") or rh_q.get("bid") is None:
            log.info("    paper: %s no Robinhood two-sided quote - skipping (no Yahoo fallback)", s.ticker)
            log_decision(source="setup_high_conf", underlying=s.ticker,
                          direction=s.direction,
                          reason="no_rh_quote: no Robinhood two-sided quote (Yahoo fallback off 2026-12-08)",
                          taken=False, setup_type=s.setup_type,
                          confidence=s.confidence, trigger_ref=str(sid))
            return None
        strike = rh_q["strike"] if rh_q else idea.suggested_strike
        sym = occ_symbol(s.ticker, expiry, is_call, strike)
        if rh_q:
            premium, premium_src = rh_q["ask"], "rh"
        else:
            premium, premium_src = current_option_premium_with_source(
                client, sym, spot_for_fallback=s.spot_price, iv_for_fallback=0.30,
            )
        contract = {"symbol": sym, "strike": strike, "expiry": expiry.isoformat(),
                    "right": "C" if is_call else "P", "source": premium_src,
                    "bid": rh_q.get("bid") if rh_q else None,
                    "ask": rh_q.get("ask") if rh_q else premium,
                    "delta": rh_q.get("delta") if rh_q else None}
        _mid = (rh_q.get("mid") if rh_q else premium) or 0
        _spread = ((rh_q["ask"] - rh_q["bid"]) / _mid) if (rh_q and _mid) else None
        contract["spread_pct"] = round(_spread * 100, 1) if _spread is not None else None
        contract["tradable"] = bool(_mid >= MIN_CONTRACT_MID
                                    and (_spread is None or _spread <= MAX_SPREAD_FRACTION))
        try:
            from lib.snapshots import stamp_alert_contract
            if sid is not None:
                stamp_alert_contract(int(sid), contract)
        except Exception as _e:
            log.debug("    contract stamp failed: %s", _e)
        if not contract["tradable"]:
            log.info("    paper: %s %s not tradable (mid $%.2f, spread %s) - skipping",
                     s.ticker, sym, _mid, contract["spread_pct"])
            log_decision(source="setup_high_conf", underlying=s.ticker,
                          direction=s.direction,
                          reason=f"contract not tradable: mid ${_mid:.2f}, spread {contract['spread_pct']}% (B8)",
                          taken=False, setup_type=s.setup_type,
                          confidence=s.confidence, trigger_ref=str(sid))
            return None
        # PREMIUM STAMP for grading (2026-06-24) — stamp ANY resolved premium
        # (yf/yf_alt/bs) onto the alert HERE, before the yf-only TRADE gate below.
        # Every fire path (main, displacement, fire-on-confirm) reaches this, so
        # it's the single place that fixes coverage: displacement fires
        # (disp_retrace_15m/1h, ~580 fires) were 0% graded because no path
        # stamped them. Best-effort; never blocks the trade decision.
        if sid is not None and premium and premium > 0:
            try:
                from lib.snapshots import stamp_option_premium_at_fire
                stamp_option_premium_at_fire(
                    int(sid), option_symbol=sym, premium=premium, source=premium_src,
                    strike=idea.suggested_strike, is_call=is_call,
                    dte=(expiry - date.today()).days)
            except Exception as _e:
                log.debug("    premium stamp failed for #%s: %s", sid, _e)
        # ENTRY REQUIRES A REAL QUOTE (2026-06-10). 'yf_alt' prices a
        # DIFFERENT expiry (its extra time value means we'd "buy" the wrong
        # contract's premium and grade P&L against it) and 'bs' is synthetic.
        # current_option_premium_with_source's own docstring said "don't
        # auto-paper-trade on a BS estimate" — now enforced. Both are still
        # fine for the analysis-stamp path, which records rather than trades.
        if not premium or premium <= 0 or premium_src not in ("yf", "rh"):
            log.info("    high-conf paper: %s no tradeable quote for %s "
                     "(src=%r) — skipping", s.ticker, sym, premium_src)
            log_decision(source="setup_high_conf", underlying=s.ticker,
                          direction=s.direction,
                          reason=f"no live same-expiry quote for {sym} "
                                 f"(src={premium_src or 'none'})",
                          taken=False, setup_type=s.setup_type,
                          confidence=s.confidence, trigger_ref=str(sid))
            return None

        # A4 (2026-12-01): no new same-day-expiry entries after 15:00 ET.
        try:
            from lib.paper_trader import (_et_hhmm, ZERO_DTE_LAST_ENTRY_HHMM)
            if expiry <= date.today() and _et_hhmm() >= ZERO_DTE_LAST_ENTRY_HHMM:
                log.info("    paper: %s %s expires today, after 15:00 — skipping",
                         s.ticker, sym)
                log_decision(source="setup_high_conf", underlying=s.ticker,
                              direction=s.direction,
                              reason="0DTE entry after 15:00 ET (A4)",
                              taken=False, setup_type=s.setup_type,
                              confidence=s.confidence, trigger_ref=str(sid))
                return None
        except Exception as _e:
            log.debug("    0DTE cutoff check failed: %s", _e)

        # B2 (2026-12-01): one option plan for every signal: half off at +25%,
        # then breakeven on the rest and a trail (runner from 2x), with a -50%
        # disaster stop. The thesis stop on the underlying (plan_stop) is
        # enforced by the paper manager.
        t1_premium = round(premium * 1.25, 2)
        t2_premium = round(premium * 2.0, 2)
        stop_premium = round(max(0.01, premium * 0.50), 2)

        # ── Gate evaluation (tag, don't short-circuit) ──
        # Two tag lists since data-collection mode (2026-06-10 PM):
        #   shadow_tags   — what WOULD block under full pro discipline; goes
        #                   on the shadow AND (as advisory record) on the
        #                   real position, for later attribution.
        #   blocking_tags — what actually blocks given current config
        #                   (AI gate advisory ⇒ ai_skip is shadow-only).
        shadow_tags: list[str] = []
        blocking_tags: list[str] = []
        if s.confidence < AUTO_PAPER_CONFIDENCE:
            shadow_tags.append("conf_below_auto")
            blocking_tags.append("conf_below_auto")
        # B2: below 3:1 the signal is tracked - shadow only, no real entry.
        if (getattr(s, "plan", None) or {}).get("gate") != "fire":
            shadow_tags.append("rr_below_3")
            blocking_tags.append("rr_below_3")
        # 2026-12-01: only SHOWN (high-confidence) signals take a real paper
        # position; quiet ones are measured with a shadow.
        if getattr(s, "visibility", "shown") != "shown":
            shadow_tags.append("quiet")
            blocking_tags.append("quiet")
        # Proven day-robust loser → block the REAL entry, still open a shadow so
        # we keep measuring it (2026-06-24). Tag goes on both so the shadow
        # counterfactual stays attributable.
        if (s.setup_type, s.direction) in AUTO_PAPER_EXCLUDE_PAIRS:
            shadow_tags.append("proven_loser")
            blocking_tags.append("proven_loser")

        # AI confluence gate — consulted at/above AI_GATE_EVAL_MIN_CONF only
        # (cost control: keeps AI call volume flat after AUTO_PAPER dropped
        # to 85).
        ai_verdict = None
        if AI_CONFLUENCE_ENABLED and s.confidence >= AI_GATE_EVAL_MIN_CONF:
            ai_verdict = _ai_confluence_check(s, analysis, sid, sym, premium, idea,
                                               ticker, chart_read=chart_read,
                                               dynamics=dynamics,
                                               recent_flow=recent_flow)
            # Enforce the documented confidence floor: a TAKE below it is
            # treated as a SKIP.
            if (ai_verdict and ai_verdict.get("verdict") == "TAKE"
                    and (ai_verdict.get("confidence") or 0) < AI_GATE_MIN_TAKE_CONF):
                ai_verdict = dict(ai_verdict)
                ai_verdict["verdict"] = "SKIP"
                ai_verdict["reason"] = (f"TAKE below confidence floor "
                                        f"({ai_verdict.get('confidence')} < "
                                        f"{AI_GATE_MIN_TAKE_CONF}): "
                                        + (ai_verdict.get("reason") or ""))[:200]
            if ai_verdict and ai_verdict.get("verdict") != "TAKE":
                shadow_tags.append("ai_skip")
                if AI_GATE_BLOCKING:
                    blocking_tags.append("ai_skip")
                else:
                    log.info("    paper: %s AI %s (conf=%s) — ADVISORY, trade "
                             "proceeds; verdict recorded for attribution",
                             s.ticker, ai_verdict.get("verdict"),
                             ai_verdict.get("confidence"))

        # Persist the trader-vet verdict on the alert so the FEED carries the
        # reasoning the user reads (2026-06-23). Best-effort enrichment — never
        # blocks the trade path. Records every consulted signal (>=85), whether
        # the verdict was TAKE or SKIP.
        if ai_verdict is not None:
            try:
                from lib.snapshots import connect as _connv
                with _connv() as _cv:
                    _cv.execute(
                        "UPDATE alerts_log SET ai_verdict=?, ai_confidence=?, "
                        "ai_reason=?, ai_checked_at=? WHERE id=?",
                        (ai_verdict.get("verdict"),
                         int(ai_verdict.get("confidence") or 0),
                         (ai_verdict.get("reason") or "")[:500],
                         time.time(), int(sid)))
            except Exception as _e:
                log.debug("ai-verdict persist failed for sid=%s: %s", sid, _e)

        # Pro gates (cooldown / same-day / same-direction / balance / cap) —
        # evaluated WITHOUT mutating; open_high_conf_paper_position still
        # re-enforces them on the real path. These always block: they're the
        # hard risk rails, not opinions.
        from lib.paper_trader import entry_gate_tags, open_shadow_position
        pro_tags = entry_gate_tags(
            underlying=s.ticker, direction=s.direction,
            setup_type=s.setup_type, confidence=int(s.confidence),
            entry_premium=premium,
        )
        shadow_tags += pro_tags
        blocking_tags += pro_tags

        # Rich entry-context stamp (2026-06-23) — shared by the shadow + real
        # position so both carry regime/conviction/calibration-mode at fire.
        entry_context = _build_entry_context(s, sid)

        # ── SHADOW: always opens (the measurement counterfactual) ──
        open_shadow_position(
            underlying=s.ticker, symbol=sym, is_call=is_call,
            strike=idea.suggested_strike,
            dte=(expiry - date.today()).days,
            direction=s.direction, entry_premium=premium,
            target_1_premium=t1_premium, target_2_premium=t2_premium,
            stop_premium=stop_premium, trigger_ref=str(sid),
            gate_tags=shadow_tags, entry_context=entry_context,
        )

        # ── REAL path: only when every (currently-enforced) gate is clean ──
        if blocking_tags:
            reason_bits = list(blocking_tags)
            if "ai_skip" in blocking_tags and ai_verdict:
                reason_bits.append(
                    f"AI {ai_verdict.get('verdict')} "
                    f"(conf={ai_verdict.get('confidence', 0)}): "
                    f"{ai_verdict.get('reason', '')}")
            reason_text = "; ".join(reason_bits)[:220]
            log.info("    paper: %s blocked [%s] — shadow opened",
                     s.ticker, ", ".join(blocking_tags))
            log_decision(source="setup_high_conf", underlying=s.ticker,
                          direction=s.direction,
                          reason=f"blocked: {reason_text} (shadow tracking)",
                          taken=False, setup_type=s.setup_type,
                          confidence=s.confidence, trigger_ref=str(sid))
            if "ai_skip" in blocking_tags and ai_verdict:
                try:
                    from lib.notifier import notify_paper_event
                    notify_paper_event(
                        event="ai_skip",
                        ticker=s.ticker, direction=s.direction,
                        setup_type=s.setup_type,
                        alert_id=int(sid) if sid else None,
                        confidence=s.confidence,
                        ai_confidence=ai_verdict.get("confidence", 0),
                        ai_reason=ai_verdict.get("reason", ""),
                        symbol=sym, entry_premium=premium,
                    )
                except Exception as _e:
                    log.debug("ai-skip discord push failed: %s", _e)
            return None

        if ai_verdict and ai_verdict.get("verdict") == "TAKE":
            try:
                from lib.notifier import notify_paper_event
                notify_paper_event(
                    event="ai_take",
                    ticker=s.ticker, direction=s.direction,
                    setup_type=s.setup_type,
                    alert_id=int(sid) if sid else None,
                    confidence=s.confidence,
                    ai_confidence=ai_verdict.get("confidence", 0),
                    ai_reason=ai_verdict.get("reason", ""),
                    symbol=sym, entry_premium=premium,
                )
            except Exception as _e:
                log.debug("ai-take discord push failed: %s", _e)

        pos_id = open_high_conf_paper_position(
            underlying=s.ticker, symbol=sym, is_call=is_call,
            strike=idea.suggested_strike,
            dte=(expiry - date.today()).days,
            direction=s.direction, entry_premium=premium,
            target_1_premium=t1_premium, target_2_premium=t2_premium,
            stop_premium=stop_premium, trigger_ref=str(sid),
            entry_context=entry_context,
        )
        # Stamp the advisory tags onto the REAL position too — e.g. a trade
        # taken while the AI said skip carries ["ai_skip"], so "AI-skip
        # trades vs AI-take trades" is a GROUP BY later, not archaeology.
        if pos_id and shadow_tags:
            try:
                import json as _json
                from lib.snapshots import connect as _conn2
                with _conn2() as _c2:
                    _c2.execute(
                        "UPDATE paper_positions SET gate_tags=? WHERE id=?",
                        (_json.dumps(shadow_tags), pos_id))
            except Exception as _e:
                log.debug("    gate_tags stamp on real position failed: %s", _e)
        return pos_id
    except Exception as e:
        log.warning("    high-conf paper-trade failed for %s (%s): %s",
                     ticker, getattr(setup_like, "setup_type", "?"), e)
        return None


def _ai_confluence_check(s, analysis, sid, sym, premium, idea, ticker,
                          chart_read=None, dynamics=None, recent_flow=None):
    """Pre-trade AI confluence gate. Returns the verdict dict or None on
    fail-open (errors, missing key, parse failure). Caller treats None as
    'no AI opinion' and falls back to the prior gate stack — we never let a
    Claude outage silently disable paper trading.

    HARDENED 2026-06-09: the entire body is wrapped in a top-level try so
    no exception can escape to the caller — verified by the pre-market
    audit. The earlier version could crash when analysis fields were None
    (no spot, no walls, etc.), losing the entire paper trade attempt to
    the outer except. Fail-open contract is now actually enforced.

    Cost per call: ~$0.03. Volume cap implicit (only conf≥AUTO_PAPER fires).
    Soft monthly cap in lib/config.AI_MONTHLY_SOFT_CAP_USD; if you blow it
    the budget badge in the topbar turns red but calls still go through.
    """
    try:
        return _ai_confluence_check_inner(s, analysis, sid, sym, premium, idea,
                                           ticker, chart_read, dynamics,
                                           recent_flow)
    except Exception as e:
        log.warning("    AI gate inner exception (fail-open): %s", e)
        return None


def _ai_confluence_check_inner(s, analysis, sid, sym, premium, idea, ticker,
                                chart_read=None, dynamics=None,
                                recent_flow=None):
    try:
        from lib.ai_synth import ai_available, confluence_gate, budget_status
    except Exception:
        return None
    if not ai_available():
        return None
    # Soft-cap guard — when monthly budget tripped, skip the gate (fail-open).
    try:
        b = budget_status()
        if b.get("over"):
            log.info("    AI gate: monthly cap tripped (${:.2f}), failing open"
                      .format(b.get("month_spend", 0)))
            return None
    except Exception:
        pass

    # Build the compact context the gate prompt expects. Stay terse — the call
    # is on the hot path.
    # Regime classification — IV direction × dealer-delta sign + narrative.
    # Backtested across 935 alerts; cells map to empirical edge differentials.
    regime = {}
    try:
        from lib.dealer_regime import classify as _classify_regime
        regime = _classify_regime(
            ticker=s.ticker,
            total_net_gex=getattr(analysis, "total_net_gex", None),
        )
    except Exception:
        pass
    ctx = {
        "ticker": s.ticker, "setup": s.setup_type, "direction": s.direction,
        "confidence": float(s.confidence), "horizon": s.horizon,
        "spot": float(analysis.spot_price) if analysis else None,
        "regime": regime,
        "gex": {
            "regime": getattr(analysis, "regime", None),
            "regime_strength": getattr(analysis, "regime_strength", None),
            "total_net_gex": (getattr(analysis, "total_net_gex", 0) or 0) / 1e9,
            "gamma_flip": getattr(analysis, "gamma_flip", None),
            "flip_distance_pct": getattr(analysis, "flip_distance_pct", None),
            "nearest_wall": (
                {"strike": analysis.nearest_wall.strike,
                  "net_gex_M": round(analysis.nearest_wall.net_gex / 1e6, 1),
                  "distance_pct": getattr(analysis, "nearest_wall_distance_pct", None)}
                if getattr(analysis, "nearest_wall", None) else None
            ),
            "max_pos_wall": (
                {"strike": analysis.max_pos_wall.strike,
                  "net_gex_M": round(analysis.max_pos_wall.net_gex / 1e6, 1),
                  "distance_pct": getattr(analysis.max_pos_wall, "distance_pct", None)}
                if getattr(analysis, "max_pos_wall", None) else None
            ),
            "max_neg_wall": (
                {"strike": analysis.max_neg_wall.strike,
                  "net_gex_M": round(analysis.max_neg_wall.net_gex / 1e6, 1),
                  "distance_pct": getattr(analysis.max_neg_wall, "distance_pct", None)}
                if getattr(analysis, "max_neg_wall", None) else None
            ),
        },
        "trade": {
            "option_symbol": sym, "entry_premium": premium,
            "strike": idea.suggested_strike, "target_1": idea.target_1,
            "stop_underlying": idea.stop_underlying,
        },
        # Chart context — the gate prompt has promised this since day one;
        # it was never actually included until 2026-06-10.
        "chart": ({
            "trend": getattr(chart_read, "trend", None),
            "trend_strength": getattr(chart_read, "trend_strength", None),
            "ema_stack": getattr(chart_read, "ema_stack", None),
            "rsi_state": getattr(chart_read, "rsi_state", None),
            "volume_state": getattr(chart_read, "volume_state", None),
            "vwap_position": getattr(chart_read, "vwap_position", None),
            "vwap_distance_pct": getattr(chart_read, "vwap_distance_pct", None),
            "last_candle": getattr(chart_read, "last_candle_state", None),
        } if chart_read is not None else None),
        # Positioning dynamics over the recent window (intraday compare).
        "dynamics": ({
            "elapsed_minutes": round(getattr(dynamics, "elapsed_minutes", 0) or 0, 1),
            "spot_change_pct": round(getattr(dynamics, "spot_change_pct", 0) or 0, 2),
            "total_net_gex_then_B": round((getattr(dynamics, "total_net_then", 0) or 0) / 1e9, 2),
            "total_net_gex_now_B": round((getattr(dynamics, "total_net_now", 0) or 0) / 1e9, 2),
            "growing_strikes": [
                {"strike": d.strike, "delta_M": round(d.delta / 1e6, 1)}
                for d in (getattr(dynamics, "growing_strikes", None) or [])[:3]],
            "shrinking_strikes": [
                {"strike": d.strike, "delta_M": round(d.delta / 1e6, 1)}
                for d in (getattr(dynamics, "shrinking_strikes", None) or [])[:3]],
        } if dynamics is not None else None),
        # Recent flow alerts on this ticker (mega/grenade stream, last 6h).
        "recent_flow": [
            {"type": a.get("alert_name"), "is_call": bool(a.get("is_call")),
             "strike": a.get("strike"),
             "premium_M": round((a.get("alert_premium") or 0) / 1e6, 2),
             "age_min": round((time.time() - (a.get("captured_at") or 0)) / 60)}
            for a in (recent_flow or [])[:5]
        ] or None,
        # Recent FIRES on this ticker with tracked outcomes (alerts_log).
        "recent_fires": _recent_fires_for_gate(s.ticker),
        "alert_id": sid, "thesis": getattr(s, "thesis", "") or "",
    }
    try:
        verdict = confluence_gate(ctx)
    except Exception as e:
        log.warning("    AI gate call failed (fail-open): %s", e)
        return None
    if verdict:
        log.info("    AI gate: %s conf=%s | confluences=%s | concerns=%s",
                 verdict.get("verdict"), verdict.get("confidence"),
                 verdict.get("confluences"), verdict.get("concerns"))
    return verdict


def _recent_fires_for_gate(ticker: str, hours: float = 6.0, limit: int = 5):
    """Compact summary of this ticker's recent fires + tracked outcomes for
    the AI gate context. Returns None when there's nothing (keeps the JSON
    payload small)."""
    try:
        from lib.snapshots import connect as _conn
        cutoff = time.time() - hours * 3600
        with _conn() as c:
            rows = c.execute(
                """SELECT fired_at, setup_type, direction, confidence, status,
                          current_return_pct, max_return_pct, min_return_pct
                     FROM alerts_log
                    WHERE ticker = ? AND fired_at >= ?
                    ORDER BY fired_at DESC LIMIT ?""",
                (ticker.upper(), cutoff, limit),
            ).fetchall()
        out = [{"setup": r["setup_type"], "direction": r["direction"],
                "conf": r["confidence"], "status": r["status"],
                "age_min": round((time.time() - r["fired_at"]) / 60),
                "ret_pct": r["current_return_pct"],
                "mfe_pct": r["max_return_pct"], "mae_pct": r["min_return_pct"]}
               for r in rows]
        return out or None
    except Exception:
        return None


def is_market_hours(now: datetime | None = None) -> bool:
    """Roughly check if we're in NYSE trading hours (no holiday handling)."""
    n = now or datetime.now(ET)
    if n.weekday() >= 5:
        return False
    open_t = n.replace(hour=9, minute=30, second=0, microsecond=0)
    close_t = n.replace(hour=16, minute=0, second=0, microsecond=0)
    return open_t <= n <= close_t


def _history_provider(ticker: str):
    now = time.time()
    from lib.weekly_filter import filter_to_weekly as _ftw_h  # A2
    def provider(key: str):
        if key == "15m":
            return _ftw_h(snapshot_at_or_before(ticker, now - 15 * 60))
        if key == "1h":
            return _ftw_h(snapshot_at_or_before(ticker, now - 60 * 60))
        if key == "open":
            return _ftw_h(snapshot_at_open_today(ticker))
        if key == "prev_close":
            return _ftw_h(snapshot_at_prev_close(ticker))
        if key == "3d":
            return _ftw_h(snapshot_n_days_ago(ticker, 3))
        if key == "1w":
            return _ftw_h(snapshot_n_days_ago(ticker, 5))
        return None
    return provider


# A5 (2026-12-01): education time rules, applied to EVERY fire path.
NO_FIRE_WINDOWS_ET = ((930, 1015),)   # opening drive (lunch block dropped 12-01 per Shan: data weakened it)
ZERO_DTE_LAST_FIRE_HHMM = 1500                      # no 0DTE signals after 15:00


def _fire_time_block(horizon: str | None) -> str | None:
    """Return a reason string if a fire is not allowed right now, else None."""
    from lib.paper_trader import _et_hhmm
    hhmm = _et_hhmm()
    for a, b in NO_FIRE_WINDOWS_ET:
        if a <= hhmm < b:
            return f"time gate {a:04d}-{b:04d} ET"
    if (horizon or "").lower() == "0dte" and hhmm >= ZERO_DTE_LAST_FIRE_HHMM:
        return "0DTE after 15:00 ET"
    return None


OPTION_REFRESH_S = 45        # re-price each tracked option at most this often
OPTION_REFRESH_MAX = 15      # per ticker per cycle (one batched Robinhood call)


def _refresh_option_premiums(ticker: str, spot: float, client=None) -> None:
    """2026-12-02: re-price the option of every signal still being tracked on this
    ticker. Tracked = status pending OR plan still open, fired in the last 20 h.
    Robinhood live BID first (what the contract could be sold for; the fire price is
    the RH ask, so peak % is a true round trip); yfinance only for what RH misses
    (max 2 per cycle). Before 12-02: yfinance only (~15 min delayed), pending only,
    5 per cycle, and run AFTER resolution - quick T1s were never re-priced."""
    try:
        from lib.snapshots import connect as _conn, update_option_premium_tracking
        with _conn() as cc:
            rows = cc.execute(
                """SELECT id, option_symbol_at_fire FROM alerts_log
                   WHERE ticker = ? AND option_symbol_at_fire IS NOT NULL
                     AND fired_at >= ? AND (status = 'pending' OR plan_result = 'open')
                     AND (option_premium_last_checked IS NULL OR option_premium_last_checked < ?)
                   ORDER BY option_premium_last_checked ASC NULLS FIRST LIMIT ?""",
                (ticker.upper(), time.time() - 20 * 3600, time.time() - OPTION_REFRESH_S,
                 OPTION_REFRESH_MAX)).fetchall()
        if not rows:
            return
        syms = sorted({r["option_symbol_at_fire"] for r in rows})
        quotes = {}
        try:
            from lib.rh_quotes import option_quotes
            quotes = option_quotes(syms)
        except Exception as e:
            log.debug("    RH option quotes failed for %s: %s", ticker, e)
        yf_left = 2
        for r in rows:
            q = quotes.get(r["option_symbol_at_fire"])
            px = (q.get("bid") or q.get("mid")) if q else None
            if not px and yf_left > 0:
                yf_left -= 1
                from lib.option_symbol import current_option_premium_with_source
                px, _src = current_option_premium_with_source(
                    client, r["option_symbol_at_fire"], spot_for_fallback=spot, iv_for_fallback=0.30)
            if px and px > 0:
                update_option_premium_tracking(r["id"], px)
    except Exception as e:
        log.debug("    option premium tracking failed for %s: %s", ticker, e)


def _stamp_context(sid, ticker, direction, spot, chart_read, analysis) -> None:
    """2026-12-02: record the fire-time context (lib/signal_context.py) for grading."""
    try:
        from lib.signal_context import build_context
        from lib.snapshots import stamp_alert_context
        stamp_alert_context(int(sid), build_context(ticker, direction, spot, chart_read, analysis))
    except Exception as e:
        log.debug("    context stamp failed for #%s: %s", sid, e)


def process_ticker(snap, fire_threshold: int = FIRE_CONFIDENCE_THRESHOLD,
                    client=None) -> tuple[int, int]:
    """After saving a snapshot, run analyzer + log new high-conf setups + update P&L.

    `client` is the Bullflow handle used for option premium fetches (yfinance
    fallback path also runs through it). It was previously a free name —
    referenced inside the function but never passed in — causing every
    high-conf paper-trade attempt to die with NameError silently. Fixed
    2026-06-09 by making it an explicit (optional) parameter. When None, we
    lazily build one so any other caller paths still work.

    Returns (new_alerts_logged, pending_alerts_updated).
    """
    # Lazy client build for legacy callers that didn't pass one in.
    if client is None:
        from lib.bullflow import Bullflow
        client = Bullflow()
    ticker = snap.ticker
    # A2 (2026-12-01): alerts are built on the SAME weekly-filtered map the web
    # UI shows (it used to analyze the raw all-expiry chain here).
    try:
        from lib.weekly_filter import filter_to_weekly as _ftw_a2
        snap = _ftw_a2(snap) or snap
    except Exception as _e:
        log.debug("    weekly filter failed for %s: %s", ticker, _e)
    # Read chart context (cached 5m+daily bars + EMAs + trend). Enables the
    # wall_rejection-trend-cap calibration AND the intraday displacement layer
    # below. analyze_chart() has its own TTL cache so repeated calls per cycle
    # are cheap.
    chart_read = None
    try:
        from lib.chart_analyzer import analyze_chart
        chart_read = analyze_chart(ticker)
    except Exception as e:
        log.debug("    chart_read fetch failed for %s: %s", ticker, e)
    try:
        analysis = analyze(snap)
        multi = build_multi_window(snap, _history_provider(ticker))
        dynamics = multi.intraday
        alerts = alerts_for_ticker(ticker, since_unix=time.time() - 6 * 3600)
        # BUG FIX (2026-06-09): the web sidebar passes wall_compositions and
        # per_exp_deltas into detect_setups; the collector wasn't. Result was
        # pin_magnet (and other wall-composition-aware setups) scoring ~12pts
        # lower in the collector than the sidebar shows, so confidence sat
        # below FIRE_CONFIDENCE_THRESHOLD even when the UI clearly displayed
        # conf=95+. Now both paths match.
        wall_comps: dict = {}
        try:
            from lib.analyzer import compose_wall
            for w in (analysis.walls_above + analysis.walls_below)[:6]:
                if w is not None:
                    wall_comps[w.strike] = compose_wall(snap, w.strike)
        except Exception as _e:
            log.debug("    wall_compositions skipped for %s: %s", ticker, _e)
        per_exp_deltas_list: list = []
        try:
            from lib.analyzer import compare_per_expiration
            from lib.weekly_filter import filter_to_weekly as _ftw
            then_raw = snapshot_at_or_before(ticker, time.time() - 15 * 60)
            then = _ftw(then_raw) if then_raw else None
            if then is not None:
                per_exp_deltas_list = compare_per_expiration(then, snap)
        except Exception as _e:
            log.debug("    per_exp_deltas skipped for %s: %s", ticker, _e)
        setups = detect_setups(analysis, dynamics, alerts, multi=multi,
                                wall_compositions=wall_comps,
                                per_exp_deltas=per_exp_deltas_list,
                                chart_read=chart_read)
        try:   # 2026-12-01: sanitized levels for the login-only public site
            from lib.public_export import record_levels
            record_levels(ticker, analysis, chart_read)
        except Exception:
            pass
    except Exception as e:
        log.warning("    setup detection failed for %s: %s", ticker, e)
        return 0, 0

    # Resolve conflicts BEFORE firing any alerts/paper trades — kill mixed-signal noise
    resolved = resolve_setups(setups, ticker=ticker)
    actionable = resolved.actionable
    is_conflicted = resolved.conflicted

    # CANDIDATE TRACKING — log EVERY setup at or above the watch threshold,
    # whether or not it fires. This is the "Mimir is observing" feed: we see
    # near-misses, watch confidence climb toward the fire threshold, and post-hoc
    # backtest whether longer watch durations predict better outcomes. The same
    # key (ticker, setup_type, direction, target) gets upserted across cycles;
    # crossing the fire threshold links the candidate to the alerts_log id.
    candidate_ids: dict[tuple, int] = {}
    for s in actionable:
        if s.confidence < WATCH_THRESHOLD:
            continue
        try:
            cid = upsert_candidate(
                ticker=s.ticker, setup_type=s.setup_type, direction=s.direction,
                target_strike=s.target_strike, horizon=s.horizon,
                current_conf=s.confidence, raw_conf=s.raw_confidence,
                calibration_note=s.calibration_note,
                vanna_agreement=None,  # tagged after firing
                spot=s.spot_price,
            )
            candidate_ids[(s.setup_type, s.direction, s.target_strike)] = cid
            # A6 (2026-12-01): no WATCHING Discord ping. One idea = one message (the fire).
        except Exception as e:
            log.debug("    candidate upsert failed for %s: %s", ticker, e)

    new_logged = 0
    held = 0
    # RTH GATE: never fire alerts outside 9:30-16:00 ET. After-hours fires from
    # today's analysis (AAPL 16:53, AVGO 19:43) were untradeable on 0-1DTE and
    # always low-quality. Watching/tracking still happens — only the FIRE blocked.
    in_rth = is_market_hours()
    if not in_rth:
        log.info("    [RTH gate] %s — outside 9:30-16:00 ET, fires suppressed", ticker)

    # MACRO EVENT GATE: suppress fires within ±30 min of FOMC / CPI / NFP / etc.
    # Vol regimes flip in seconds around these prints — even great setups become
    # noise. Watching still happens; only the fire path is blocked.
    macro_blocked = False
    macro_event = None
    try:
        from lib.macro_calendar import is_event_window, current_or_imminent_event
        if is_event_window():
            macro_blocked = True
            macro_event = current_or_imminent_event()
            log.info("    [macro gate] %s — within event window of %s (%+.0f min). Fires suppressed.",
                     ticker, macro_event.get("name", "?") if macro_event else "?",
                     macro_event.get("minutes_from_event", 0) if macro_event else 0)
    except Exception as e:
        log.debug("    macro gate check failed: %s", e)

    for s in actionable:
        if s.confidence < fire_threshold:
            continue
        # Hard suppression — net-negative setup × direction pairs don't even
        # get to /today. We still record the candidate (above, via watch path)
        # so we can revisit if the underlying edge changes.
        if (s.setup_type, s.direction) in SUPPRESS_FIRE_PAIRS:
            log.info("    [suppress] %s %s %s — pair on SUPPRESS_FIRE_PAIRS (proven negative-expectancy)",
                     ticker, s.setup_type, s.direction)
            continue
        if not in_rth:
            held += 1
            continue
        if macro_blocked:
            held += 1
            continue
        # PRE-TRADE CONFIRMATION GATE — the watch phase is no longer observe-only.
        # A setup that crosses the fire threshold does NOT fire until price action
        # has confirmed the thesis: spot must have moved >=CONFIRM_FAVORABLE_PCT in
        # the trade direction BEFORE moving >=CONFIRM_STOP_PCT against it (i.e.
        # historical first_touch=='favorable'). On first sighting entry==spot so a
        # setup can never fire "suddenly" — it must be watched at least one more
        # cycle and prove favorable. 'rejected' (adverse-first) setups never fire;
        # 'na' setups (no directional thesis) bypass the gate.
        cid = candidate_ids.get((s.setup_type, s.direction, s.target_strike))
        # B5 (2026-12-01): checklist setups confirm STRUCTURALLY on their own
        # closed trigger bar, so the +0.15% excursion gate (which chased the
        # entry away from the extreme) no longer applies to them.
        from lib.signal_plan import PA_TYPES as _PA_TYPES
        if REQUIRE_CONFIRMATION and cid is not None and s.setup_type not in _PA_TYPES:
            cs = candidate_confirm_state(cid)
            state = cs.get("confirm_state")
            if state not in ("confirmed", "na"):
                held += 1
                log.info("    HOLD %s [%s %s %s] conf=%d — awaiting confirmation "
                         "(state=%s fav=%+.2f%%/%.2f adv=%+.2f%%/%.2f cyc=%s)",
                         s.ticker, s.setup_type, s.direction, s.horizon, s.confidence,
                         state, cs.get("confirm_fav_pct") or 0.0, CONFIRM_FAVORABLE_PCT,
                         cs.get("confirm_adv_pct") or 0.0, CONFIRM_STOP_PCT,
                         cs.get("cycles_seen"))
                continue

        # B2 (2026-12-01): one plan per signal. Entry = the live spot, stop one
        # node beyond the deflection, T1 = next level ahead, R:R gate 3:1.
        # Below 3:1 the signal is still logged and measured ('track') but is
        # not pushed to Discord and opens only a shadow paper position.
        try:
            from lib.signal_plan import build_plan, plan_line
            s.plan = build_plan(s.direction, s.spot_price, analysis, chart_read)
        except Exception as _e:
            log.warning("    plan build failed for %s: %s", ticker, _e)
            s.plan = {}
        if s.plan.get("t1") is not None:
            s.target_strike = s.plan["t1"]
        # 2026-12-01: tag SCALP/BIG x LONG/SHORT (sets the horizon: BIG moves get
        # a weekly contract) and decide visibility. Only high-confidence
        # signals (3/3 checklist + >= 3:1) are SHOWN; everything else is logged
        # QUIETLY for data. Time-gated windows also collect quietly.
        from lib.signal_plan import signal_tag as _stag, visibility as _vis
        s.signal_tag, s.horizon = _stag(s.direction, s.plan, chart_read)
        s.visibility = _vis(getattr(s, "checklist", {}), s.plan)
        _tb = _fire_time_block(s.horizon)
        if _tb:
            s.visibility = "quiet"
            s.reasons = [f"Quiet: {_tb}"] + list(s.reasons or [])
        _tracked = s.visibility != "shown"
        try:
            s.reasons = [plan_line(s.plan)] + list(s.reasons or [])
        except Exception:
            pass
        s.thesis = f"[{s.signal_tag}] " + (s.thesis or "")

        sid = log_pushed_alert_with_calibration(
            ticker=s.ticker,
            setup_type=s.setup_type,
            direction=s.direction,
            horizon=s.horizon,
            confidence=s.confidence,            # already calibrated by detect_setups()
            target_strike=s.target_strike,
            entry_spot=s.spot_price,
            thesis=s.thesis,
            reasons=s.reasons,
            flow_count=s.flow_count,
            dedup_hours=4.0,
            raw_confidence=s.raw_confidence,
            calibration_note=s.calibration_note,
            visibility=s.visibility, signal_tag=s.signal_tag,
        )
        if sid is not None:
            new_logged += 1
            try:
                from lib.snapshots import stamp_alert_plan
                stamp_alert_plan(int(sid), s.plan, getattr(s, "checklist", None),
                                 visibility=s.visibility, signal_tag=s.signal_tag)
            except Exception as _e:
                log.warning("    plan stamp failed for #%s: %s", sid, _e)
            _stamp_context(sid, ticker, s.direction, s.spot_price, chart_read, analysis)
            # Link the candidate row that's been "watching" this setup to its
            # final fired alert. Lets us reconstruct: how long was this watched,
            # how did conf evolve, did the alert fire suddenly or after climbing.
            cid = candidate_ids.get((s.setup_type, s.direction, s.target_strike))
            if cid is not None:
                try:
                    mark_candidate_fired(cid, alert_id=sid)
                except Exception as e:
                    log.debug("    mark_candidate_fired failed: %s", e)
            log.info("    ALERT FIRED %s [%s %s %s] conf=%d (raw=%d) target=%s entry=$%.2f (id=%d) %s",
                     s.ticker, s.setup_type, s.direction, s.horizon, s.confidence,
                     s.raw_confidence,
                     f"${s.target_strike:.2f}" if s.target_strike else "—",
                     s.spot_price, sid, s.calibration_note)

            # Stamp the full regime context (IV × GEX-sign × vanna) onto the
            # alert row. Every fire forever after carries its own forensic
            # context — no need for a separate vanna_history table. Once we
            # have ~50 fires per 3-D cell the regime backtest can graduate
            # from 2-D to 3-D using these columns directly.
            try:
                from lib.dealer_regime import classify as _classify_r
                from lib.dealer_regime import stamp_alert_regime
                _r = _classify_r(ticker=s.ticker,
                                  total_net_gex=getattr(analysis, "total_net_gex", None))
                stamp_alert_regime(int(sid), _r)
            except Exception as _e:
                log.debug("    regime stamp failed for #%d: %s", sid, _e)

            # OPTION PREMIUM SNAPSHOT (added 2026-06-04): on every fire — not
            # just conf>=90 — pull the recommended contract's live premium and
            # stamp it onto the alerts_log row. This is the "option P&L track"
            # that lets /edge grade signals in option dollars later. Source tag
            # (yf / yf_alt / bs) carries the accuracy signal.
            try:
                from lib.trade_picker import pick_contract
                from lib.option_symbol import (occ_symbol, next_friday_at_or_after,
                                                nearest_listed_expiry,
                                                current_option_premium_with_source)
                from lib.snapshots import stamp_option_premium_at_fire
                from datetime import date, timedelta
                idea = pick_contract(s, analysis)
                if not idea or not idea.suggested_strike:
                    raise ValueError(
                        f"pick_contract returned no tradeable strike "
                        f"(idea={'None' if not idea else idea.suggested_strike})")
                _is_call = "CALL" in (idea.action or "").upper()
                # Same expiry-snapping as the auto-paper path: contracts must
                # actually exist for this ticker (single names = Fri weeklies).
                if s.horizon == "0dte":
                    _expiry = nearest_listed_expiry(s.ticker, date.today())
                elif s.horizon == "weekly":
                    _expiry = nearest_listed_expiry(
                        s.ticker, next_friday_at_or_after(date.today() + timedelta(days=1)))
                else:
                    # TradeIdea has no `ideal_dte` (that's on the swing picker's
                    # idea type) — it carries `horizon` only. A non-0dte/weekly
                    # setup is a swing; default to ~21 DTE. (Bug 2026-06-15:
                    # AttributeError here silently skipped the premium stamp
                    # for every swing-horizon fire.)
                    _expiry = nearest_listed_expiry(
                        s.ticker,
                        next_friday_at_or_after(date.today() + timedelta(days=21)))
                _sym = occ_symbol(s.ticker, _expiry, _is_call, idea.suggested_strike)
                _premium, _src = current_option_premium_with_source(
                    client, _sym,
                    spot_for_fallback=s.spot_price,
                    iv_for_fallback=0.30,   # generic default; will be refined later
                )
                if _premium and _premium > 0:
                    stamp_option_premium_at_fire(
                        sid, option_symbol=_sym, premium=_premium, source=_src,
                        strike=idea.suggested_strike, is_call=_is_call,
                        dte=(_expiry - date.today()).days,
                    )
                    log.info("    option premium stamped: %s @ $%.2f (src=%s)",
                             _sym, _premium, _src)
                else:
                    log.info("    option premium UNAVAILABLE for %s — none of yf/yf_alt/bs returned",
                             _sym)
            except Exception as e:
                log.warning("    option premium stamp failed for #%d (%s %s): %s",
                            sid, s.ticker, s.setup_type, e)

            # Push to Discord (firehose always; proven channel only on PROVEN edge).
            # B2: only plans at >= 3:1 are pushed; 'track' signals stay on the feed.
            try:
                from lib.notifier import notify_setup_fire
                if _tracked:
                    raise RuntimeError("quiet signal - collected, not pushed")
                notify_setup_fire(
                    ticker=s.ticker, setup_type=s.setup_type,
                    direction=s.direction, confidence=s.confidence,
                    target_strike=s.target_strike, entry_spot=s.spot_price,
                    thesis=s.thesis, reasons=s.reasons, horizon=s.horizon,
                    alert_id=sid,
                )
            except Exception as e:
                log.debug("    notifier failed for %s: %s", ticker, e)

            # AUTO PAPER TRADE @ conf>=90 — delegated to the shared helper so
            # the intraday-displacement fire path can use the exact same logic.
            # The helper is direction-agnostic (works for both calls and puts).
            _attempt_auto_paper(s, analysis, sid, ticker, client,
                                 chart_read=chart_read, dynamics=dynamics,
                                 recent_flow=alerts)

            # Tag with Vanna confluence from cache (hot-path safe — no API call).
            # Measured on /edge: do Vanna-confirmed setups outperform?
            try:
                from lib.vanna_confluence import get_vanna_posture, vanna_agreement
                from lib.snapshots import set_alert_vanna
                vp = get_vanna_posture(ticker)
                posture = vp["posture"] if vp else None
                agreement = vanna_agreement(s.setup_type, posture)
                set_alert_vanna(sid, agreement, posture)
            except Exception as e:
                log.debug("    vanna tag failed for %s: %s", ticker, e)

            # NOTE: paper trades for SETUPS need a real option entry premium, which we don't have
            # from the snapshot alone. The current paper trader only opens positions when triggered
            # by a flow alert (which has a real average_fill_price). Setup-driven paper trades
            # would require a live option price feed we don't have access to yet. The confluence
            # boost still happens via upgrade_to_ultra_if_confluence on the alert side.

    # ---- INTRADAY DISPLACEMENT (15m + 1H bias, 0-1 DTE focus) ----
    # Return-to-50% model: detect displacement candle, watch as price retraces
    # to the equilibrium, fire when it tags 50% in the displacement direction.
    # Three states surface: detected (watch), approaching (notify), triggered (fire).
    if in_rth and chart_read is not None:
        try:
            from lib.displacement import (resample_to_15m, detect_intraday_displacement)
            from lib.insightsentry import InsightSentryClient
            m5_bars = getattr(chart_read, "m5_bars", None)
            # chart_read doesn't expose m5_bars directly — refetch lightly
            # if we need to. Cheaper: pull 1H directly here.
            # BARS CACHE (council find 2026-06-11): this block was fetching
            # two InsightSentry series per ticker per cycle, uncached —
            # ~14,400 calls/day, the single largest quota burner in the
            # system, refetching 5m data the chart analyzer had already
            # pulled seconds earlier. 5-min TTL matches displacement's own
            # resolution (a 15m structure doesn't change inside 5 minutes).
            from lib.config import is_symbol as _is_symbol
            sym = _is_symbol(ticker)
            _now = time.time()
            cached = _DISP_BARS_CACHE.get(ticker)
            if cached and (_now - cached[2]) < DISP_BARS_TTL_SEC:
                m15, hr1 = cached[0], cached[1]
            else:
                cli = InsightSentryClient()
                try:
                    m5_raw = cli.series(sym, bar_type="minute", bar_interval=5, extended=True)
                    m15 = resample_to_15m(m5_raw[-200:])    # ~200 5m = ~16 trading hrs
                    hr1 = cli.series(sym, bar_type="hour", bar_interval=1)[-80:]
                    _DISP_BARS_CACHE[ticker] = (m15, hr1, _now)
                except Exception:
                    m15, hr1 = [], []
            # CALIBRATION (added 2026-06-10): displacement fires previously
            # logged ev.score RAW — bypassing ticker/hour/gex-agreement/regime
            # offsets entirely. The _REGIME_OFFSETS trap cells for disp_retrace
            # (e.g. bullish IV_UP/pos = -20, 21% hit) existed in the table but
            # never applied to the one path that fires these setups. Now the
            # same calibrate() stack as detect_setups() runs here, and the
            # calibrated confidence must clear fire_threshold to fire.
            from lib.confidence_calibration import calibrate as _disp_calibrate
            from lib.confidence_calibration import calibration_note as _disp_cal_note
            _disp_dealer_bias = getattr(analysis, "dealer_bias", None)
            _disp_trend = None
            _t = getattr(chart_read, "trend", None)
            if _t in ("bullish", "bearish"):
                _disp_trend = _t
            try:
                from lib.dealer_regime import current_iv_regime as _cir, \
                    delta_sign_from_gex as _dsg
                _disp_iv = _cir()
                _disp_gex_sign = _dsg(getattr(analysis, "total_net_gex", None))
            except Exception:
                _disp_iv, _disp_gex_sign = None, None
            for ev in detect_intraday_displacement(m15, hr1):
                tf_tag = "15m" if ev.timeframe == "15m" else "1h"
                setup_type = f"disp_retrace_{tf_tag}"
                disp_raw = int(ev.score)
                disp_conf, _disp_breakdown = _disp_calibrate(
                    raw_confidence=disp_raw,
                    setup_type=setup_type,
                    direction=ev.direction,
                    ticker=ticker,
                    vanna_agreement=None,
                    dealer_bias=_disp_dealer_bias,
                    trend_direction=_disp_trend,
                    iv_regime=_disp_iv,
                    gex_sign=_disp_gex_sign,
                )
                disp_note = _disp_cal_note(_disp_breakdown)
                # B4/B6 (2026-12-01): displacement is scored by the same checklist
                # (go-with setup: regime vote in -gamma) and fires at the live spot.
                try:
                    from lib.signal_plan import checklist as _ckl, checklist_line as _ckl_line
                    _disp_ck = _ckl(setup_type, ev.direction, ev.spot, analysis, chart_read, alerts)
                    disp_raw, disp_conf = int(ev.score), _disp_ck["confidence"]
                    disp_note = _ckl_line(_disp_ck)
                except Exception as _e:
                    log.debug("    disp checklist failed: %s", _e)
                    _disp_ck = {}
                if ev.state == "triggered":
                    if disp_conf < fire_threshold:
                        # Below the fire bar after calibration — record as a
                        # watching candidate (same treatment as main-path
                        # near-misses) instead of firing.
                        log.info("    disp %s %s %s calibrated %d < %d — "
                                 "held (%s)", ticker, setup_type, ev.direction,
                                 disp_conf, fire_threshold, disp_note)
                        try:
                            upsert_candidate(
                                ticker=ticker, setup_type=setup_type,
                                direction=ev.direction,
                                target_strike=ev.target_1, horizon="0dte",
                                current_conf=disp_conf, raw_conf=disp_raw,
                                calibration_note=disp_note,
                                vanna_agreement=None, spot=ev.spot,
                            )
                        except Exception:
                            pass
                        continue
                    # A5: displacement fires obey the same time + macro gates.
                    if macro_blocked:
                        log.info("    disp %s %s %s — macro window, not fired", ticker,
                                 setup_type, ev.direction)
                        continue
                    thesis = (f"Return to 50% of {ev.timeframe} displacement "
                              f"(${ev.zone_bottom:.2f}-${ev.zone_top:.2f}, "
                              f"body {ev.body_mult:.1f}x avg)")
                    # B2/B6: plan from the LIVE spot (not the 50% level).
                    from lib.signal_plan import build_plan as _bp, plan_line as _pl
                    _disp_plan = _bp(ev.direction, ev.spot, analysis, chart_read)
                    from lib.signal_plan import signal_tag as _stag2, visibility as _vis2
                    _disp_tag, _disp_hz = _stag2(ev.direction, _disp_plan, chart_read)
                    _disp_vis = _vis2(_disp_ck, _disp_plan)
                    _tb = _fire_time_block(_disp_hz)
                    _disp_reasons = [_pl(_disp_plan), disp_note] + list(ev.rationale or [])
                    if _tb:
                        _disp_vis = "quiet"
                        _disp_reasons.insert(1, f"Quiet: {_tb}")
                    _disp_tracked = _disp_vis != "shown"
                    thesis = f"[{_disp_tag}] " + thesis
                    _disp_t1 = _disp_plan.get("t1") or ev.target_1
                    sid = log_pushed_alert_with_calibration(
                        ticker=ticker, setup_type=setup_type,
                        direction=ev.direction, horizon=_disp_hz,
                        confidence=disp_conf,
                        target_strike=_disp_t1,
                        entry_spot=ev.spot,
                        thesis=thesis,
                        reasons=_disp_reasons, flow_count=0, dedup_hours=2.0,
                        raw_confidence=disp_raw, calibration_note=disp_note,
                        visibility=_disp_vis, signal_tag=_disp_tag,
                    )
                    if sid is not None:
                        try:
                            from lib.snapshots import stamp_alert_plan
                            stamp_alert_plan(int(sid), _disp_plan, _disp_ck,
                                             visibility=_disp_vis, signal_tag=_disp_tag)
                        except Exception as _e:
                            log.debug("    disp plan stamp failed: %s", _e)
                        _stamp_context(sid, ticker, ev.direction, ev.spot, chart_read, analysis)
                        # 2026-12-08 DISP_LAB_1208: log-only contract/exit lab for 1h + 15m fires
                        # (own thread, never blocks; review_1202/DISP_LAB_1208.md).
                        try:
                            from lib.disp_lab import register as _dl_register
                            _dl_register(int(sid), ticker, ev)
                        except Exception as _e:
                            log.debug("    disp_lab register failed: %s", _e)
                        new_logged += 1
                        log.info("    INTRADAY DISP TRIGGERED %s [%s %s] conf=%d (raw=%d) "
                                 "entry=$%.2f stop=$%.2f T1=$%.2f -> alert id=%d %s",
                                 ticker, setup_type, ev.direction, disp_conf, disp_raw,
                                 ev.entry, ev.stop, ev.target_1, sid, disp_note)
                        # Stamp regime + vanna context — the main fire path does
                        # this; displacement fires were missing it, leaving the
                        # best-performing setups out of the future 3-D backtest.
                        try:
                            from lib.dealer_regime import classify as _classify_r2
                            from lib.dealer_regime import stamp_alert_regime as _stamp_r2
                            _stamp_r2(int(sid), _classify_r2(
                                ticker=ticker,
                                total_net_gex=getattr(analysis, "total_net_gex", None)))
                        except Exception as _e:
                            log.debug("    disp regime stamp failed for #%d: %s", sid, _e)
                        try:
                            from lib.vanna_confluence import get_vanna_posture as _gvp, \
                                vanna_agreement as _va
                            from lib.snapshots import set_alert_vanna as _sav
                            _vp = _gvp(ticker)
                            _sav(sid, _va(setup_type, _vp["posture"] if _vp else None),
                                 _vp["posture"] if _vp else None)
                        except Exception as _e:
                            log.debug("    disp vanna tag failed for #%d: %s", sid, _e)
                        # Discord notification (firehose; proven if edge-promoted later)
                        try:
                            from lib.notifier import notify_setup_fire
                            if not _disp_tracked:
                                notify_setup_fire(
                                    ticker=ticker, setup_type=setup_type,
                                    direction=ev.direction, confidence=disp_conf,
                                    target_strike=_disp_t1, entry_spot=ev.spot,
                                    thesis=thesis, reasons=_disp_reasons, horizon=_disp_hz,
                                    alert_id=sid,
                                )
                        except Exception:
                            pass
                        # AUTO PAPER TRADE — same path as main detector loop.
                        # Before today (2026-06-09) the displacement fire path
                        # didn't call auto-paper at all, which is why every
                        # paper attempt today was bullish — bearish setups
                        # come predominantly through this disp_retrace path.
                        # Adapt the event to the Setup-shaped object the helper
                        # expects, then call.
                        try:
                            from types import SimpleNamespace
                            setup_like = SimpleNamespace(
                                ticker=ticker,
                                setup_type=setup_type,
                                direction=ev.direction,
                                horizon=_disp_hz,
                                visibility=_disp_vis,
                                confidence=disp_conf,   # checklist score (B4) — auto-paper
                                                        # gates on the same number
                                                        # that gated the fire
                                target_strike=_disp_t1,
                                spot_price=ev.spot,
                                plan=_disp_plan,
                                thesis=thesis,
                                reasons=list(ev.rationale or [])[:6],
                                # The contract picker reads these too — provide
                                # safe defaults so it doesn't NPE.
                                raw_confidence=disp_raw,
                                calibration_note=disp_note,
                            )
                            _attempt_auto_paper(setup_like, analysis, sid, ticker,
                                                 client, chart_read=chart_read,
                                                 dynamics=dynamics,
                                                 recent_flow=alerts)
                        except Exception as _e:
                            log.warning("    auto-paper from displacement failed for %s: %s",
                                         ticker, _e)
                elif ev.state == "approaching":
                    # Distinctive log line — UI / observers can grep for this prefix.
                    log.info("    >>> APPROACHING DISPLACEMENT %s %s %s "
                             "spot=$%.2f -> 50%%=$%.2f (zone $%.2f-$%.2f, body %.1fx, vol %.1fx)",
                             ticker, setup_type, ev.direction, ev.spot,
                             ev.fifty_pct, ev.zone_bottom, ev.zone_top,
                             ev.body_mult, ev.disp_vol_ratio)
                    # A6: no 'approaching' Discord heads-up.
                    # Persist as a watching-candidate so the UI watch feed picks it up.
                    try:
                        upsert_candidate(
                            ticker=ticker, setup_type=setup_type,
                            direction=ev.direction,
                            target_strike=ev.target_1, horizon="0dte",
                            current_conf=disp_conf, raw_conf=disp_raw,
                            calibration_note=f"approaching 50% (${ev.fifty_pct:.2f}) | {disp_note}",
                            vanna_agreement=None, spot=ev.spot,
                        )
                    except Exception:
                        pass
                else:  # detected
                    try:
                        upsert_candidate(
                            ticker=ticker, setup_type=setup_type,
                            direction=ev.direction,
                            target_strike=ev.target_1, horizon="0dte",
                            current_conf=disp_conf, raw_conf=disp_raw,
                            calibration_note=f"detected, 50% @ ${ev.fifty_pct:.2f} | {disp_note}",
                            vanna_agreement=None, spot=ev.spot,
                        )
                    except Exception:
                        pass
        except Exception as e:
            log.debug("    intraday displacement failed for %s: %s", ticker, e)

    # A1 (2026-12-01): the FIRE-ON-CONFIRM FALLBACK was removed. It fired
    # candidates the detectors no longer saw, at their stored (possibly
    # months-old) spot. A setup fires only from this cycle's live detection.

    # 2026-12-02: price the options FIRST, so the cycle that resolves a plan has a
    # same-moment option price (before, resolution stopped tracking unsampled).
    _refresh_option_premiums(ticker, snap.spot_price, client)

    # Update P&L for all pending alerts on this ticker with latest spot
    try:
        updated = update_pending_alerts(ticker, snap.spot_price)
        try:   # 2026-12-01: plan outcome tracking (T1 vs stop first, R multiples)
            from lib.snapshots import update_plan_outcomes, stamp_option_at_result
            update_plan_outcomes(ticker, snap.spot_price)
            stamp_option_at_result(ticker)
        except Exception as _e:
            log.debug("    plan outcome update failed for %s: %s", ticker, _e)
    except Exception as e:
        log.warning("    P&L update failed for %s: %s", ticker, e)
        updated = 0

    # (option-premium refresh moved above the P&L update on 2026-12-02: _refresh_option_premiums)

    # Lifecycle recompute: detect state transitions (active -> invalidated, etc.)
    # and push Discord notifications for the important ones.
    try:
        from lib.alert_lifecycle import update_lifecycle_for_ticker
        from lib.notifier import notify_lifecycle_transition
        transitions = update_lifecycle_for_ticker(
            ticker, snap.spot_price, analysis=analysis
        )
        for t in transitions:
            log.info("    LIFECYCLE %s alert#%s %s -> %s  (%s)",
                     ticker, t["alert"].get("id"), t["prev_state"] or "—",
                     t["new_state"], t.get("reason") or "")
            # A6: only terminal outcomes reach Discord, once (state changes
            # are stored, so a terminal state cannot transition again).
            if t["new_state"] not in ("hit_target", "invalidated", "stopped_out"):
                continue
            if (t["alert"].get("visibility") or "shown") != "shown":
                continue   # quiet signals never ping
            try:
                notify_lifecycle_transition(
                    alert=t["alert"], prev_state=t["prev_state"],
                    new_state=t["new_state"], reason=t.get("reason"),
                )
            except Exception:
                pass
    except Exception as e:
        log.debug("    lifecycle update failed for %s: %s", ticker, e)

    return new_logged, updated


def run_one_cycle(client: Bullflow, tickers: list[str]) -> int:
    """Run one full polling cycle. Returns number of successful snapshots."""
    success = 0
    total_logged = 0
    total_updated = 0
    for ticker in tickers:
        _moc.maybe_poll(client)   # SPX goes first, every 15 s, 15:30-16:00 ET only; never raises
        t0 = time.time()
        try:
            snap = client.netgex(ticker)
            sid = save_snapshot(snap)
            success += 1
            logged, updated = process_ticker(snap, client=client)
            total_logged += logged
            total_updated += updated
            log.info("  %s spot=$%.2f totalGEX=%+.2fB strikes=%d (id=%d) | new=%d upd=%d",
                     ticker, snap.spot_price, snap.total_net_gex / 1e9,
                     len(snap.strikes), sid, logged, updated)
        except Exception as e:
            log.warning("  %s failed: %s", ticker, e)
        elapsed = time.time() - t0
        # In the MOC window the universe slows (3 s -> 4 s) so the SPX polls fit the Bullflow limit.
        sleep_for = max(0.0, _moc.universe_interval(NETGEX_INTERVAL_SEC) - elapsed)
        time.sleep(sleep_for)
    if total_logged or total_updated:
        log.info("  cycle summary: %d new alerts logged, %d pending updated",
                 total_logged, total_updated)
    try:
        from lib.snapshots import finalize_expired_plans
        _fin = finalize_expired_plans()
        if _fin:
            log.info("  plans finalized at horizon: %d", _fin)
    except Exception as e:
        log.debug("plan finalize failed: %s", e)
    # Refresh journal entries (live forward-tracking of MEGA/grenade alerts)
    try:
        update_pending_journal_entries(client)
    except Exception as e:
        log.warning("  journal update failed: %s", e)
    # NOTE (2026-06-10): open-position management moved OFF the collector
    # cycle to the dedicated _position_mgmt_loop thread (20s cadence). At the
    # old once-per-cycle cadence a 0DTE contract was stop-checked every ~2
    # minutes — it can round-trip 40% between checks. Do NOT call
    # update_open_positions here as well: two concurrent callers can race the
    # same position into a double close.
    # Forward-track premarket picks + swing setups (underlying MFE/MAE)
    try:
        from lib.signal_tracker import update_tracking
        update_tracking()
    except Exception as e:
        log.warning("  signal tracking update failed: %s", e)
    # Sweep stale watching-candidates -> dropped. A setup that disappears for
    # 30 min (~6 cycles) is no longer "being observed" and should fall off
    # the watching feed; the row stays in the DB so we can audit.
    try:
        dropped = sweep_stale_candidates()
        if dropped:
            log.info("  candidates: %d watching -> dropped (stale)", dropped)
    except Exception as e:
        log.warning("  candidate sweep failed: %s", e)
    # Refresh Vanna posture for EVERY ticker every cycle (added 2026-06-03 after
    # Bullflow raised the rate limit from 12/min to 25/min). At 2.5s/ticker × 15
    # = 37.5s for GEX; another ~15 calls for netvex fits in the remaining ~12s of
    # the same minute window. Previously we refreshed one stalest ticker per
    # cycle (full coverage took ~N cycles); now every setup gets FRESH Vanna data
    # at fire-time. Settles the Vanna confluence experiment with real-time inputs.
    # Cycle refresh budget: at 25 req/min for /netvex (separate from /netgex),
    # we can refresh ~10 tickers per cycle. Use a short TTL (5min) so every fired
    # setup gets near-real-time Vanna data. The cache + TTL check ensures we
    # don't burn the budget on already-fresh entries.
    # 5min → 30min (council find 2026-06-11): vanna posture is a 0-7 DTE
    # positioning read consumed as a fire-time tag — 5min TTL was burning
    # ~1,400 netvex calls/day (vs ~230 at 30min) from the same 25/min
    # Bullflow budget the netgex hot loop needs. vanna_confluence.py's own
    # documented design TTL is 1800s.
    VANNA_TTL_SEC = 30 * 60
    VANNA_REFRESH_PER_CYCLE_CAP = 10
    try:
        from lib.vanna_confluence import refresh_vanna, get_vanna_posture
        refreshed = 0
        for tk in tickers:
            if _moc.in_window():
                break   # 15:30-16:00 ET: SPX has priority, vanna waits for the next cycle
            # Skip if cache is fresh (no API call needed)
            cached = get_vanna_posture(tk, max_age_sec=VANNA_TTL_SEC)
            if cached:
                continue
            if refreshed >= VANNA_REFRESH_PER_CYCLE_CAP:
                break
            try:
                refresh_vanna(tk, client)
                refreshed += 1
                time.sleep(0.5)   # ~25 req/min ceiling
            except Exception as e:
                log.debug("    vanna refresh %s failed: %s", tk, e)
        if refreshed:
            log.info("  vanna: refreshed %d tickers (cap=%d)", refreshed, VANNA_REFRESH_PER_CYCLE_CAP)
    except Exception as e:
        log.warning("  vanna refresh loop failed: %s", e)
    return success


_running = True


def _shutdown(sig, frame):
    global _running
    log.info("Shutdown signal received, exiting after current cycle...")
    _running = False


# ─── Dedicated position-management loop (added 2026-06-10) ───
# Open paper positions are managed on their own cadence, decoupled from the
# ~110s collector cycle. 0DTE premiums can round-trip between collector
# cycles; stops checked every 2 minutes are decorative. This thread is the
# ONLY caller of update_open_positions while the collector runs — having two
# callers risks racing a position into a double close.
MGMT_INTERVAL_SEC = 20


def _position_mgmt_loop():
    mgmt_client = Bullflow()   # own client — never shared across threads
    log.info("Position-management loop started (%ds cadence)", MGMT_INTERVAL_SEC)
    while _running:
        try:
            if is_market_hours():
                update_open_positions(mgmt_client)
        except Exception as e:
            log.warning("position mgmt loop error: %s", e)
        time.sleep(MGMT_INTERVAL_SEC)


def _trend_read_loop():
    try:
        from lib.trend_read import run_loop
        run_loop(should_stop=lambda: not _running)
    except Exception as e:
        log.warning("trend read loop stopped: %s", e)


_AUTO_SCAN_DONE: dict[str, str] = {}


def _auto_scans() -> None:
    """Run the Opportunity Scanner (08:45-09:25 ET) and Swing Scanner (16:15-20:00
    ET) once per weekday when today's scan is not saved yet. Never raises."""
    from datetime import datetime as _dt
    now = _dt.now(ET)
    if now.weekday() >= 5:
        return
    today = now.strftime("%Y-%m-%d")
    hm = now.hour * 100 + now.minute
    jobs = []
    if 845 <= hm < 925:
        jobs.append(("opportunity", "daily_watchlist"))
    if 1615 <= hm < 2000:
        jobs.append(("swing", "swing_watchlist"))
    for name, table in jobs:
        if _AUTO_SCAN_DONE.get(name) == today:
            continue
        try:
            from lib.snapshots import connect as _c
            with _c() as c:
                have = c.execute(f"SELECT 1 FROM {table} WHERE date_str=?", (today,)).fetchone()
            _AUTO_SCAN_DONE[name] = today
            if have:
                log.info("Auto %s scan: today's scan already saved, skipping", name)
                continue
            t0 = time.time()
            if name == "opportunity":
                from lib.premarket_scanner import run_premarket_scan
                run_premarket_scan()
            else:
                from lib.swing_scanner import run_swing_scan
                run_swing_scan()
            log.info("Auto %s scan done in %.0fs", name, time.time() - t0)
        except Exception as e:
            log.warning("auto %s scan failed: %s", name, e)
    # 2026-12-16 (PREREG_VEX_1215): nightly VEX recording 16:25-21:30 ET, after the swing scan.
    # Display/record only. run_nightly() returns at once when done, outside the window, or after 3 attempts.
    if 1625 <= hm < 2130:
        try:
            from lib.vex_scan import run_nightly
            run_nightly(should_stop=lambda: not _running)
        except Exception as e:
            log.warning("vex nightly failed: %s", e)


def main(market_hours_only: bool = True):
    init_db()
    from lib.logging_setup import setup_logging
    from lib.heartbeat import start as hb_start, beat as hb_beat
    setup_logging("collector")
    hb_start("collector", meta={"market_hours_only": market_hours_only})
    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    client = Bullflow()
    # Position management runs on its own thread + cadence (see
    # _position_mgmt_loop). Daemon: dies with the process.
    import threading
    threading.Thread(target=_position_mgmt_loop, name="paper-mgmt",
                     daemon=True).start()
    # 2026-12-17 (PREREG_TREND_1217): level x block trend-day recorder. Watch only; own thread so a
    # George/InsightSentry stall never blocks the collector loop.
    threading.Thread(target=_trend_read_loop, name="trend-read", daemon=True).start()
    # A1: no candidate survives a restart.
    try:
        from lib.snapshots import drop_all_watching_candidates
        log.info("Startup: dropped %d watching candidates from before this start",
                 drop_all_watching_candidates())
    except Exception as e:
        log.warning("startup candidate sweep failed: %s", e)
    initial = current_watchlist()
    log.info("ShanSeeker started — %d tickers, %.1fs per call",
             len(initial), NETGEX_INTERVAL_SEC)
    log.info("Initial tickers: %s", ", ".join(initial))
    try:   # 2026-12-08 DISP_LAB_1208: resume today's open lab rows after a restart
        from lib.disp_lab import start_if_open_rows as _dl_resume
        _dl_resume()
    except Exception as _e:
        log.debug("disp_lab resume failed: %s", _e)
    # Surface today's macro events so we know what suppression windows to expect
    try:
        from lib.macro_calendar import events_today, next_event
        today_events = events_today()
        if today_events:
            for ev in today_events:
                log.info("Macro event TODAY: %s at %s ET — fires suppressed -30/+60 min",
                         ev.get("name"), ev.get("time"))
        else:
            log.info("No high-impact macro events scheduled today")
        ne = next_event()
        if ne:
            mins = ne.get("minutes_until", 0)
            log.info("Next macro event: %s on %s at %s ET (in %.0f min)",
                     ne.get("name"), ne.get("date"), ne.get("time"), mins)
    except Exception as e:
        log.debug("macro event lookup at startup failed: %s", e)

    cycle = 0
    last_watchlist: list[str] = []
    last_pulse_ts = 0.0          # 15-min Claude pulse cadence
    pulse_cap_warned = False
    PULSE_INTERVAL_SEC = 15 * 60
    last_off_hours_log = 0.0
    last_swing_grade_date = None   # nightly swing-outcome grading, once/day
    while _running:
        cycle += 1
        _moc.maybe_poll(client)   # records the SPX close once (16:05-16:20 ET) even when the cycle is idle
        # 8x5 polling per Shan 2026-06-04: when outside RTH, suspend the cycle
        # entirely. Saves Bullflow API budget for the 32.5 market hours/week we
        # actually care about. Lightweight check every 5 min until market opens.
        if market_hours_only and not is_market_hours():
            now_ts = time.time()
            if now_ts - last_off_hours_log > 30 * 60:   # log once per 30 min
                from datetime import datetime as _dt
                now_et = _dt.now(ET)
                log.info("Collector idle — outside RTH (%s ET). Next check in 5 min.",
                          now_et.strftime("%a %H:%M"))
                last_off_hours_log = now_ts
            # ---- 2026-12-01 (Shan): scans run themselves so nobody waits.
            # Opportunity Scanner 08:45-09:25 ET, Swing Scanner from 16:15 ET,
            # once per weekday each (skipped when today's scan already exists,
            # e.g. someone ran it by hand).
            _auto_scans()
            # ---- Nightly swing-outcome grading (once per weekday, post-close).
            # Keeps the swing edge gate's bucket stats current without a
            # manual `python -m lib.swing_outcomes nightly` run. Incremental:
            # only pending/no_fill/hit_t1 picks get re-graded.
            _now_et = datetime.now(ET)
            if (_now_et.weekday() < 5 and _now_et.hour >= 16
                    and last_swing_grade_date != _now_et.date()):
                last_swing_grade_date = _now_et.date()
                try:
                    from lib.swing_outcomes import backfill as _swing_backfill
                    st = _swing_backfill(only_missing=True, sleep_s=0.3)
                    log.info("Nightly swing grading: %d graded, outcomes=%s",
                             st["graded"], st["by_outcome"])
                except Exception as e:
                    log.warning("nightly swing grading failed: %s", e)
                # EOD scorecard — the one-paragraph evening read (pre-registered
                # question tallies + day summary). Log + ai_notes + Discord.
                try:
                    from lib.eod_scorecard import post_scorecard
                    post_scorecard()
                except Exception as e:
                    log.warning("EOD scorecard failed: %s", e)
            try:
                from lib.snapshots import finalize_expired_plans
                finalize_expired_plans()
            except Exception as e:
                log.debug("plan finalize (off-hours) failed: %s", e)
            time.sleep(5 * 60)
            continue
        # Re-read watchlist at the start of every cycle — picks up BASE_WATCHLIST
        # edits and premarket-scanner daily picks without needing a restart.
        active_tickers = current_watchlist()
        if active_tickers != last_watchlist:
            added = set(active_tickers) - set(last_watchlist)
            removed = set(last_watchlist) - set(active_tickers)
            if last_watchlist:  # don't log on the very first cycle
                if added:
                    log.info("Watchlist UPDATED: +%s", ", ".join(sorted(added)))
                if removed:
                    log.info("Watchlist UPDATED: -%s", ", ".join(sorted(removed)))
            last_watchlist = active_tickers
        t0 = time.time()
        log.info("---- Cycle %d started (%d tickers) ----", cycle, len(active_tickers))
        ok = run_one_cycle(client, active_tickers)
        dur = time.time() - t0
        log.info("---- Cycle %d done: %d/%d snapshots in %.0fs ----",
                 cycle, ok, len(active_tickers), dur)
        try:
            hb_beat("collector", cycle=cycle, status="ok",
                    meta={"tickers": len(active_tickers), "last_cycle_sec": round(dur)})
        except Exception:
            pass

        # ---- 15-min Claude pulse on the short-term board (market hours only) ----
        # Auto-runs every 15 min while the market is open. Respects the soft
        # budget cap as a HARD stop for this UNATTENDED spender (manual /today
        # clicks remain warn-but-allow). Never runs overnight/weekends.
        now = time.time()
        if is_market_hours() and (now - last_pulse_ts) >= PULSE_INTERVAL_SEC:
            try:
                from lib.ai_synth import ai_available, monthly_spend, generate_pulse
                from lib.config import AI_MONTHLY_SOFT_CAP_USD
                if not ai_available():
                    last_pulse_ts = now  # don't retry every cycle if no key
                elif AI_MONTHLY_SOFT_CAP_USD > 0 and monthly_spend() >= AI_MONTHLY_SOFT_CAP_USD:
                    if not pulse_cap_warned:
                        log.warning("  pulse: monthly AI spend $%.2f >= cap $%.2f — "
                                    "auto-pulse paused until next month or cap raise",
                                    monthly_spend(), AI_MONTHLY_SOFT_CAP_USD)
                        pulse_cap_warned = True
                    last_pulse_ts = now
                else:
                    from lib.market_digest import short_term_digest
                    digest = short_term_digest(active_tickers)
                    res = generate_pulse(digest)
                    last_pulse_ts = now
                    if res:
                        log.info("  pulse: generated (~$%.4f, $%.3f mo) — %s",
                                 res.get("cost_usd", 0), monthly_spend(),
                                 res["text"][:80].replace("\n", " "))
            except Exception as e:
                log.warning("  pulse failed: %s", e)
                last_pulse_ts = now


if __name__ == "__main__":
    # Default 8x5 per Shan 2026-06-04 — don't waste Bullflow budget off-hours.
    # Use `--always-on` to override (e.g., for backtest data collection).
    always_on = "--always-on" in sys.argv
    main(market_hours_only=not always_on)
