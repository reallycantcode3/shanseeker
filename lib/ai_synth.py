"""Claude synthesis layer — morning brief, EOD review, explain-this,
plus the pre-trade confluence gate.

SCOPE DISCIPLINE (amended 2026-06-10): the synthesis prompts (brief / EOD /
explain / pulse / review) EXPLAIN and SUMMARIZE — they never emit signals.
`confluence_gate` is the one deliberate exception: it is a VETO-ONLY filter
on auto-paper trades that already cleared the full rule-based gate stack
(calibration, fire threshold, confirm-gate, regime, cooldowns). It can block
a trade; it can never originate one. The original header here claimed Claude
never filters trades — that stopped being true when the gate shipped, and
pretending otherwise was worse than admitting the exception.

Model: claude-sonnet-4-6 (cost-appropriate for synthesis). thinking disabled +
effort low — these are summarization tasks, not deep reasoning, so we keep them
fast and cheap. Prompt caching on the stable methodology system prompt; the
volatile per-call market data goes in the user message (after the cache
boundary) so it never invalidates the cached prefix.

Cost (Sonnet 4.6 ≈ $3/M input, $15/M output): a brief ≈ 6K in / 1K out ≈ $0.033.
Morning brief + EOD review = ~$1.50/mo. Negligible.

All calls are synchronous but run inside Flask request handlers (off the
collector thread), so they never block data collection.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Optional

from .config import ANTHROPIC_API_KEY, ANTHROPIC_MODEL, AI_MONTHLY_SOFT_CAP_USD
from .snapshots import connect

log = logging.getLogger("ai_synth")

# Sonnet 4.6 pricing (per million tokens) — for the cost estimate stored per note.
_PRICE_IN = 3.0 / 1_000_000
_PRICE_OUT = 15.0 / 1_000_000
_PRICE_CACHE_READ = 0.30 / 1_000_000   # ~0.1x input

MAX_TOKENS = 1500


# ---- system prompts (STABLE → cached) -------------------------------------
# Keep these frozen. Volatile data goes in the user message, not here, so the
# cached prefix stays valid.

_SHARED_FRAME = """You are ShanSeeker's market-synthesis assistant for a 0-3 DTE options day-trader (plus a 1-4 week swing layer). You explain and summarize — you do NOT predict direction or tell the user what to trade. The tool's edge gate decides what's actionable; your job is to make the data legible.

Ground rules:
- Be concise and concrete. The trader is skimming this on a fast clock.
- GEX mechanics: positive net GEX = dealers long gamma = pin/mean-revert (walls are magnets); negative = dealers short gamma = volatility amplifies (walls are accelerators).
- When you reference a level, use the actual numbers provided. Never invent prices, strikes, or stats.
- Distinguish PROVEN-edge signals (measured positive expectancy) from WATCH/unproven ones. Never imply an unproven setup has edge.
- No hype, no "this will moon." If the data is thin or mixed, say so plainly.
- Never give financial advice or position-sizing beyond what the data states."""

_SYS_MORNING = _SHARED_FRAME + """

TASK: Write a tight MORNING BRIEF (≈150-220 words). Structure:
1. One-line market posture (index regimes).
2. Today's watchlist landscape — call out the 1-2 names with the cleanest GEX setup or strongest overnight flow, with their key levels.
3. Any PROVEN-edge setups currently firing (if none, say the tool is quiet — that's normal and honest).
4. One risk/caveat to watch.
Plain prose with short bullets. No preamble like "Here is your brief.\""""

_SYS_EOD = _SHARED_FRAME + """

TASK: Write a tight END-OF-DAY REVIEW (≈150-220 words). Structure:
1. What fired today (counts by tier/setup) and how it resolved.
2. Notable edge updates — which signals are trending toward or away from proven.
3. One honest lesson or pattern from today's data.
No preamble. If the day was quiet, say so."""

_SYS_EXPLAIN = _SHARED_FRAME + """

TASK: Explain ONE ticker's current setup in plain English (≈120-180 words) for a trader deciding whether it's worth watching. Cover: GEX regime + what it implies, the key levels (walls/flip/king) and their distances, any flow, the top setup and its edge grade (proven vs watch), and the one thing that would invalidate the thesis. End with a one-line "watch for X" — NOT a trade recommendation. No preamble."""

_SYS_PULSE = _SHARED_FRAME + """

TASK: Write a SHORT-TERM PULSE (≈70-110 words) — a quick read of the 0-3 DTE board RIGHT NOW, for a day-trader who wants Claude's eyes on the data every 15 minutes. Be terse and scannable:
- Lead with the 1-2 names that matter most this moment (proven-edge setup firing, price sitting on a wall/flip, or fresh heavy flow) with the key level.
- Note index posture in a few words if it's relevant.
- If nothing is actionable, say "Quiet — nothing on the short-term board worth acting on" (that's a valid, honest pulse).
Anchor on PROVEN edge; explicitly label anything unproven as WATCH. No preamble, no headers, no trade recommendations — just the read."""

_SYS_REST_OF_DAY = _SHARED_FRAME + """

TASK: Write a REST-OF-DAY ANALYSIS (≈260-340 words) for ONE ticker, mid-session.
Structure with bold short headers:
1. **Current state** — spot, HOD/LOD, gap from prev close, dealer regime (1-2 lines).
2. **Key levels** — supports, resistances, target zone, gamma flip, king strike, walls within 2%. Use the actual numbers.
3. **Road map** — what to expect between now and the close, in 1-2 time windows. Anchor each window on a level break or hold and what mechanic drives it (pin, squeeze, flip rejection, etc.).
4. **Bull/bear cases** — explicit % probabilities (must sum to 100) with the trigger and target for each.
5. **The deciding moment** — the one level or window in the next 30-60 min that decides which case plays out.
Be concrete. No hype. End with one honest caveat (sample size, regime fragility, macro event risk) if it applies. No preamble."""

_SYS_CONFLUENCE_GATE = _SHARED_FRAME + """

TASK: You are the LAST GATE before ShanSeeker opens an auto-paper trade. You will be given:
- The setup (type, direction, confidence, horizon, thesis)
- The dealer regime classification (IV direction x GEX sign x vanna posture + narrative)
- The GEX picture (regime, walls near spot, flip, distances %)
- Chart context (trend, EMA stack, RSI, VWAP position, volume state, last candle)
- Dynamics (recent positioning shift: net GEX then vs now, growing/shrinking strikes)
- Recent flow alerts and recent fires on this ticker with tracked outcomes
- The proposed trade (contract, entry premium, target, stop)

Some fields may be null (data unavailable) — treat a null as ABSENT EVIDENCE, never infer in its favor. The regime `narrative` is a practitioner heuristic that is NOT yet empirically validated — weight it as a hypothesis, below measured data like chart state, dynamics, and recent-fire outcomes.

Your job: decide if MULTIPLE INDEPENDENT signals confirm this setup. A single signal is not confluence. Walls without trend, trend without flow, regime without level proximity — those are NOT confluence. Do not count the setup's own thesis as a confluence — it is the claim under test.

OUTPUT FORMAT (strict JSON, nothing else, no markdown fences):
{"verdict": "TAKE" | "SKIP",
 "confidence": 0-100,
 "confluences": ["short label", ...],
 "concerns": ["short label", ...],
 "reason": "one sentence summarising the call (<=120 chars)"}

Rules:
- TAKE only when at least 3 independent confluences are present AND no high-severity concerns.
- SKIP when concerns dominate, the setup conflicts with the dominant mechanic (e.g., bullish setup below gamma flip in positive regime), or when in doubt. There is no WAIT — a setup that "needs one more confirmation" is a SKIP; it can re-fire later if it improves.
- Confidence reflects how STRONG the case is, not how many signals exist. A clean 3-signal stack can be 85; a noisy 5-signal stack might be 60. TAKE verdicts below the caller's floor (60) are treated as SKIP.
- Reason MUST be plain English, concrete, and reference at least one actual number from the data."""

_SYS_FULL_REVIEW = _SHARED_FRAME + """

TASK: Write a COMPREHENSIVE REVIEW (≈260-360 words) of the entire tool's current state. You're given a digest spanning index regimes, the full watchlist GEX, premarket picks, swing setups, recent flow, the EDGE REPORT (measured forward outcomes — the ground truth about what works), journal hit-rates, and Vanna confluence.

ANCHOR ON THE EDGE REPORT — it's the only measured truth here; everything else is context. Structure with short bold headers:
1. **Board state** — index regimes / overall posture, 1-2 lines.
2. **What has proven edge** — name the setups the edge report rates PROVEN (real positive expectancy), with their numbers (n, win, MFE:MAE). If nothing is proven, say so plainly — that's the honest answer, not a failure.
3. **Noise & traps** — call out high-win-rate-but-negative-expectancy setups (e.g. flip_proximity) and tempting WATCH/unproven signals that lack evidence. Be specific about why they're traps.
4. **Live opportunities** — which watchlist names + swing picks line up with proven edge or clean structure right now, with key levels.
5. **One honest caveat** — sample size, divergence from the lab thesis, or a data-quality gap worth knowing.
Be direct and concrete; use the actual numbers provided. This is a REVIEW, not a trade recommendation. No preamble."""


def _client():
    if not ANTHROPIC_API_KEY:
        return None
    try:
        import anthropic
        return anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    except Exception as e:
        log.warning("anthropic client init failed: %s", e)
        return None


def _call_claude(system_prompt: str, user_content: str,
                 max_tokens: int = MAX_TOKENS) -> Optional[dict]:
    """Single synthesis call. System prompt is cached; user_content is volatile.
    Returns {text, usage, model} or None on failure."""
    client = _client()
    if client is None:
        return None
    try:
        resp = client.messages.create(
            model=ANTHROPIC_MODEL,
            max_tokens=max_tokens,
            thinking={"type": "disabled"},
            output_config={"effort": "low"},
            system=[{
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral"},  # cache the stable frame
            }],
            messages=[{"role": "user", "content": user_content}],
        )
    except Exception as e:
        log.warning("claude synthesis call failed: %s", e)
        return None

    text = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text")
    u = resp.usage
    in_tok = getattr(u, "input_tokens", 0) or 0
    out_tok = getattr(u, "output_tokens", 0) or 0
    cache_read = getattr(u, "cache_read_input_tokens", 0) or 0
    cost = in_tok * _PRICE_IN + out_tok * _PRICE_OUT + cache_read * _PRICE_CACHE_READ
    return {
        "text": text.strip(),
        "model": resp.model,
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_read_tokens": cache_read,
        "cost_usd": round(cost, 5),
    }


# ---- persistence ----------------------------------------------------------

def save_note(kind: str, text: str, result: dict,
              ticker: Optional[str] = None, meta: Optional[dict] = None) -> int:
    with connect() as c:
        cur = c.execute(
            """INSERT INTO ai_notes
               (kind, ticker, created_at, model, text,
                input_tokens, output_tokens, cache_read_tokens, cost_usd, meta_json)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (kind, ticker, time.time(), result.get("model"), text,
             result.get("input_tokens"), result.get("output_tokens"),
             result.get("cache_read_tokens"), result.get("cost_usd"),
             json.dumps(meta or {}, default=str)),
        )
        return cur.lastrowid


def latest_note(kind: str, ticker: Optional[str] = None) -> Optional[dict]:
    with connect() as c:
        if ticker:
            row = c.execute(
                "SELECT * FROM ai_notes WHERE kind=? AND ticker=? ORDER BY created_at DESC LIMIT 1",
                (kind, ticker.upper()),
            ).fetchone()
        else:
            row = c.execute(
                "SELECT * FROM ai_notes WHERE kind=? AND ticker IS NULL ORDER BY created_at DESC LIMIT 1",
                (kind,),
            ).fetchone()
    return dict(row) if row else None


def ai_available() -> bool:
    return bool(ANTHROPIC_API_KEY)


# ---- budget tracking (soft monthly cap) -----------------------------------

def _month_start_ts() -> float:
    import datetime
    now = datetime.datetime.now()
    return datetime.datetime(now.year, now.month, 1).timestamp()


def monthly_spend() -> float:
    """Total AI cost (USD) charged to your key this calendar month."""
    with connect() as c:
        row = c.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) AS s FROM ai_notes WHERE created_at >= ?",
            (_month_start_ts(),),
        ).fetchone()
    return round(row["s"] or 0.0, 4)


def budget_status() -> dict:
    """Soft-cap status for the UI. Never blocks — warns past the cap."""
    spend = monthly_spend()
    cap = AI_MONTHLY_SOFT_CAP_USD
    with connect() as c:
        n = c.execute(
            "SELECT COUNT(*) AS n FROM ai_notes WHERE created_at >= ?",
            (_month_start_ts(),),
        ).fetchone()["n"]
    return {
        "month_spend": spend,
        "cap": cap,
        "over": spend >= cap if cap > 0 else False,
        "pct": round(spend / cap * 100, 1) if cap > 0 else 0.0,
        "calls": n,
    }


# ---- public synthesis entry points ----------------------------------------
# Each takes an already-gathered context dict (data-gathering lives in app.py
# where the analysis helpers are), calls Claude, persists, and returns a dict.

def generate_morning_brief(context: dict) -> Optional[dict]:
    user = "Synthesize this morning's landscape.\n\n" + json.dumps(context, default=str, indent=2)
    result = _call_claude(_SYS_MORNING, user)
    if result is None:
        return None
    save_note("morning_brief", result["text"], result, meta={"date": context.get("date")})
    return result


def generate_eod_review(context: dict) -> Optional[dict]:
    user = "Summarize today's session and edge updates.\n\n" + json.dumps(context, default=str, indent=2)
    result = _call_claude(_SYS_EOD, user)
    if result is None:
        return None
    save_note("eod_review", result["text"], result, meta={"date": context.get("date")})
    return result


def explain_ticker(ticker: str, context: dict) -> Optional[dict]:
    user = (f"Explain the current setup for {ticker.upper()}.\n\n"
            + json.dumps(context, default=str, indent=2))
    result = _call_claude(_SYS_EXPLAIN, user)
    if result is None:
        return None
    save_note("explain", result["text"], result, ticker=ticker.upper())
    return result


def generate_pulse(context: dict) -> Optional[dict]:
    """Short-term (0-3 DTE) pulse — concise read of the board right now.
    Called every 15 min by the collector during market hours."""
    user = "Read the short-term board right now.\n\n" + json.dumps(context, default=str, indent=2)
    result = _call_claude(_SYS_PULSE, user, max_tokens=400)
    if result is None:
        return None
    save_note("pulse", result["text"], result)
    return result


def rest_of_day_analysis(ticker: str, context: dict) -> Optional[dict]:
    """Generate a mid-session rest-of-day analysis for one ticker.

    Called on-demand from the /ticker/X page button, AND auto-triggered when
    a PROVEN-edge fire lands. Result is persisted so the alert can show it
    inline without re-querying Claude.
    """
    user = (f"Analyze the rest of today's session for {ticker.upper()}.\n\n"
            + json.dumps(context, default=str, indent=2))
    result = _call_claude(_SYS_REST_OF_DAY, user, max_tokens=900)
    if result is None:
        return None
    save_note("rest_of_day", result["text"], result, ticker=ticker.upper(),
               meta={"setup": context.get("setup")})
    return result


def confluence_gate(context: dict) -> Optional[dict]:
    """Pre-trade gate. Returns {verdict, confidence, confluences, concerns, reason}.

    The collector calls this BEFORE opening an auto-paper position. Trade is
    taken iff verdict='TAKE' AND confidence >= the caller's floor
    (shanseeker.AI_GATE_MIN_TAKE_CONF — enforced there since 2026-06-10;
    before that the floor existed only in this docstring).

    WAIT was removed 2026-06-10: the caller always flattened it to SKIP, so
    it was a three-way distinction paid for and thrown away. A legacy WAIT
    from a cached/old prompt is mapped to SKIP in parsing.

    Fail-open by default — if the AI call errors (network, quota, parse), the
    caller treats it as 'no opinion' and reverts to the prior gate stack. We
    do NOT want a Claude outage to silently disable paper trading.
    """
    user = ("Decide whether to take this auto-paper trade. Confluence required.\n\n"
            + json.dumps(context, default=str, indent=2))
    result = _call_claude(_SYS_CONFLUENCE_GATE, user, max_tokens=400)
    if result is None:
        return None
    # Parse the JSON verdict. Tolerate Claude wrapping it in markdown fences.
    raw = result["text"].strip()
    if raw.startswith("```"):
        # strip ```json ... ``` if present
        lines = raw.split("\n")
        raw = "\n".join(l for l in lines if not l.startswith("```"))
    try:
        parsed = json.loads(raw)
    except Exception as e:
        log.warning("confluence_gate JSON parse failed: %s — raw=%r", e, raw[:200])
        return None
    verdict = parsed.get("verdict")
    if verdict == "WAIT":   # legacy verdict — always meant SKIP in practice
        verdict = "SKIP"
        parsed["verdict"] = "SKIP"
        parsed["reason"] = ("(WAIT→SKIP) " + (parsed.get("reason") or ""))[:200]
    if verdict not in ("TAKE", "SKIP"):
        log.warning("confluence_gate unexpected verdict: %r", verdict)
        return None
    parsed["_meta"] = {
        "model": result.get("model"),
        "cost_usd": result.get("cost_usd"),
        "input_tokens": result.get("input_tokens"),
        "output_tokens": result.get("output_tokens"),
    }
    # Persist so the /paper decisions panel can show the AI rationale.
    save_note("confluence_gate", raw, result,
               ticker=context.get("ticker"),
               meta={"verdict": verdict,
                      "confidence": parsed.get("confidence"),
                      "setup": context.get("setup"),
                      "direction": context.get("direction")})
    return parsed


def generate_full_review(context: dict) -> Optional[dict]:
    """Comprehensive review across ALL extracted intelligence, anchored on the
    measured edge report. Token-efficient: the context is a compact digest."""
    user = ("Review the complete current state of the tool. Anchor on the edge "
            "report (measured truth).\n\n" + json.dumps(context, default=str, indent=2))
    result = _call_claude(_SYS_FULL_REVIEW, user, max_tokens=2000)
    if result is None:
        return None
    save_note("full_review", result["text"], result)
    return result
