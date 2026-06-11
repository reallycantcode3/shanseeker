"""Trade picker — convert a Setup into a concrete actionable TradeIdea.

Takes an abstract setup ("NVDA BULLISH neg_gex_reversal toward $245") and
produces a specific trade: "BUY NVDA $240 CALL 0DTE, target $245, stop $237."

Strike-selection rules per setup type:
  pin_magnet         → ATM or slight OTM toward the magnet (cheaper + delta on move)
  wall_rejection     → ATM in the rejection direction (mean-revert from the wall)
  level_rejection    → ATM (fastest delta capture on the reversal candle)
  failed_break       → ATM or slight ITM (move back to mean)
  neg_gex_reversal   → ATM, 0DTE preferred (dealer amplification = fast)
  flip_proximity     → ATM AT the flip strike (regime-change inflection)
  gamma_squeeze      → slight OTM in the squeeze direction (asymmetric payoff)

Strike snapping: rounds to typical strike increments per ticker so the
suggestion lands on an actually-tradeable strike, not an arbitrary number.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict, field
from typing import Optional

from .setups import Setup
from .analyzer import GexAnalysis
from .contract_guide import contract_guide


# Strike increment per ticker — keeps suggestions on real tradeable strikes
STRIKE_INCREMENTS = {
    # Indices: tight increments
    "QQQ": 1.0, "SPY": 1.0, "IWM": 1.0,
    "SPXW": 5.0, "SPX": 5.0,
    # Mega-cap tech: $2.50 below $400, $5 above
    "AAPL": 2.5, "AMZN": 2.5, "GOOGL": 2.5, "MSFT": 2.5, "META": 5.0,
    # High-volatility names: $5 increments
    "NVDA": 5.0, "TSLA": 5.0,
    # Mid-cap names: $1 increments
    "PLTR": 1.0, "HOOD": 1.0,
}
DEFAULT_INCREMENT = 1.0


def snap_to_strike(price: float, ticker: str) -> float:
    """Round a price to the nearest tradeable strike for that ticker."""
    inc = STRIKE_INCREMENTS.get(ticker.upper(), DEFAULT_INCREMENT)
    # For higher-priced names, double the increment above certain thresholds
    if ticker.upper() in ("NVDA", "TSLA") and price >= 400:
        inc = 10.0
    if ticker.upper() in ("AAPL", "AMZN", "GOOGL", "MSFT") and price >= 400:
        inc = 5.0
    return round(price / inc) * inc


@dataclass
class TradeIdea:
    """A concrete, actionable trade derived from a Setup."""
    setup_type: str
    confidence: int
    action: str                # 'BUY CALL' or 'BUY PUT'
    underlying: str
    underlying_price: float
    suggested_strike: float
    moneyness: str             # 'ATM', 'ITM ~X%', 'OTM ~X%'
    dte_label: str             # '0DTE (today)', '1DTE (tomorrow)', etc.
    horizon: str               # '0dte' | 'weekly' (from setup)
    delta_band: str            # e.g. '30-45Δ'
    target_1: Optional[float]
    target_1_distance_pct: Optional[float]
    target_2: Optional[float]
    stop_underlying: Optional[float]
    stop_distance_pct: Optional[float]
    risk_reward: Optional[float]   # target_1_distance / stop_distance
    hold_horizon: str          # 'Minutes to hours' etc
    sizing_note: str
    rationale: str             # 1-line why this contract
    fast_thesis: str           # short label for compact UI
    risk_note: str             # the one big risk to watch

    def to_dict(self) -> dict:
        return asdict(self)


def _find_stop_level(setup: Setup, analysis: GexAnalysis, direction: str) -> Optional[float]:
    """Find the level where the thesis is broken.

    Bullish setup → stop = nearest support BELOW spot (a put wall or PDL).
    Bearish setup → stop = nearest resistance ABOVE spot (a call wall or PDH).
    """
    spot = analysis.spot_price
    if spot <= 0:
        return None
    if direction == "bullish":
        # Look for nearest support below spot — prefer +GEX walls, then any wall
        candidates = []
        for w in analysis.walls_below:
            if w.net_gex > 0:
                candidates.append((abs(w.distance_pct), w.strike, "+GEX support"))
        for w in analysis.walls_below:
            candidates.append((abs(w.distance_pct), w.strike, "wall"))
        if analysis.gamma_flip and analysis.gamma_flip < spot:
            candidates.append((abs((analysis.gamma_flip - spot) / spot * 100), analysis.gamma_flip, "flip"))
        if not candidates:
            return None
        # Closest one wins
        return min(candidates, key=lambda x: x[0])[1]
    else:  # bearish
        candidates = []
        for w in analysis.walls_above:
            if w.net_gex > 0:
                candidates.append((abs(w.distance_pct), w.strike, "+GEX resistance"))
        for w in analysis.walls_above:
            candidates.append((abs(w.distance_pct), w.strike, "wall"))
        if analysis.gamma_flip and analysis.gamma_flip > spot:
            candidates.append((abs((analysis.gamma_flip - spot) / spot * 100), analysis.gamma_flip, "flip"))
        if not candidates:
            return None
        return min(candidates, key=lambda x: x[0])[1]


def _pick_strike(setup: Setup, analysis: GexAnalysis, direction: str) -> tuple[float, str, str]:
    """Pick a tradeable strike. Returns (strike, moneyness_label, rationale)."""
    # Fall back to the setup's spot if the GEX analysis didn't capture one —
    # otherwise pin_magnet's midpoint math (spot+target)/2 throws on a None spot
    # and silently kills option stamping + auto-paper upstream.
    spot = analysis.spot_price or setup.spot_price
    ticker = analysis.ticker

    # Strike-selection logic per setup type
    if setup.setup_type in ("level_rejection", "failed_break", "neg_gex_reversal"):
        # Reversal setups: ATM gives fastest delta capture on the bounce/reject
        strike = snap_to_strike(spot, ticker)
        return strike, "ATM", f"ATM gives fastest delta on the reversal"

    if setup.setup_type == "flip_proximity":
        # Regime change: buy AT the flip — that's where dealer behavior flips
        if analysis.gamma_flip:
            strike = snap_to_strike(analysis.gamma_flip, ticker)
            return strike, _moneyness_label(strike, spot, direction), \
                   f"AT the gamma flip — where dealer hedging flips sign"
        strike = snap_to_strike(spot, ticker)
        return strike, "ATM", "ATM fallback"

    if setup.setup_type == "wall_rejection":
        # Bouncing off a wall → buy ATM in the rejection direction
        strike = snap_to_strike(spot, ticker)
        return strike, "ATM", "ATM captures the bounce-from-wall move"

    if setup.setup_type == "pin_magnet":
        # Drifting toward magnet → buy a strike between spot and magnet (slight OTM)
        if setup.target_strike:
            midpoint = (spot + setup.target_strike) / 2
            strike = snap_to_strike(midpoint, ticker)
            return strike, _moneyness_label(strike, spot, direction), \
                   "Slight OTM toward the magnet — cheaper + better delta on move"
        strike = snap_to_strike(spot, ticker)
        return strike, "ATM", "ATM (no target strike)"

    if setup.setup_type == "gamma_squeeze":
        # Squeeze plays: slight OTM in squeeze direction = asymmetric payoff
        if direction == "bullish":
            strike = snap_to_strike(spot * 1.005, ticker)
        else:
            strike = snap_to_strike(spot * 0.995, ticker)
        return strike, _moneyness_label(strike, spot, direction), \
               "Slight OTM for asymmetric squeeze payoff"

    # Fallback
    strike = snap_to_strike(spot, ticker)
    return strike, "ATM", "ATM default"


def _moneyness_label(strike: float, spot: float, direction: str) -> str:
    if spot <= 0:
        return "ATM"
    pct = (strike - spot) / spot * 100
    if abs(pct) < 0.15:
        return "ATM"
    if direction == "bullish":
        return f"OTM {pct:+.1f}%" if pct > 0 else f"ITM {pct:+.1f}%"
    else:
        return f"OTM {-pct:+.1f}%" if pct < 0 else f"ITM {-pct:+.1f}%"


def _dte_label(horizon: str) -> str:
    if horizon == "0dte":
        return "0DTE (today's close)"
    if horizon == "weekly":
        return "1-3 DTE (this week)"
    return "0DTE (today's close)"  # default to 0DTE for our 0-3 focus


def _risk_note(setup_type: str, direction: str) -> str:
    """The one thing that could blow this up."""
    notes = {
        "neg_gex_reversal": "If price breaks the put-wall low instead of bouncing, dealer amplification works against you — exit immediately.",
        "level_rejection": "If the rejection candle is followed by a continuation candle in the OPPOSITE direction, the level didn't hold — stop out.",
        "failed_break": "If price retests and BREAKS the extreme again, the failure was a fakeout — original direction wins.",
        "flip_proximity": "If price doesn't follow through within 5-10 min of the flip cross, dealers haven't repositioned yet — thesis stale.",
        "wall_rejection": "If price punches through the wall instead of rejecting, the wall is broken and was a barrier not a magnet.",
        "pin_magnet": "If 0DTE GEX at the wall starts shrinking, the pin is loosening — exit before the magnet weakens.",
        "gamma_squeeze": "Negative-gamma squeezes can violently reverse if the underlying flow direction flips.",
    }
    return notes.get(setup_type, "Watch for setup invalidation via opposite-direction key level.")


def pick_contract(setup: Setup, analysis: GexAnalysis) -> TradeIdea:
    """Convert a Setup into a concrete TradeIdea."""
    spot = analysis.spot_price or setup.spot_price
    direction = setup.direction
    action = "BUY CALL" if direction == "bullish" else "BUY PUT"
    guide = contract_guide(setup.horizon)

    strike, moneyness, strike_rationale = _pick_strike(setup, analysis, direction)
    stop = _find_stop_level(setup, analysis, direction)

    # Distances
    t1 = setup.target_strike
    t1_dist = (t1 - spot) / spot * 100 if (t1 and spot) else None
    # Secondary target — next wall further out in the direction
    t2 = None
    if direction == "bullish" and analysis.walls_above:
        # find a wall further than t1
        for w in analysis.walls_above:
            if t1 is None or w.strike > t1:
                t2 = w.strike
                break
    elif direction == "bearish" and analysis.walls_below:
        for w in analysis.walls_below:
            if t1 is None or w.strike < t1:
                t2 = w.strike
                break

    stop_dist = (stop - spot) / spot * 100 if (stop and spot) else None
    rr = None
    if t1_dist is not None and stop_dist is not None and stop_dist != 0:
        rr = abs(t1_dist) / abs(stop_dist) if abs(stop_dist) > 0.01 else None

    fast = f"BUY {analysis.ticker} ${strike:.0f}{'C' if direction == 'bullish' else 'P'} {guide['label']}"

    return TradeIdea(
        setup_type=setup.setup_type,
        confidence=setup.confidence,
        action=action,
        underlying=analysis.ticker,
        underlying_price=spot,
        suggested_strike=strike,
        moneyness=moneyness,
        dte_label=_dte_label(setup.horizon),
        horizon=setup.horizon,
        delta_band=guide["delta"],
        target_1=t1,
        target_1_distance_pct=t1_dist,
        target_2=t2,
        stop_underlying=stop,
        stop_distance_pct=stop_dist,
        risk_reward=rr,
        hold_horizon=guide["hold"],
        sizing_note=guide["size"],
        rationale=strike_rationale,
        fast_thesis=fast,
        risk_note=_risk_note(setup.setup_type, direction),
    )


# ---------- Alert mirror plan ----------
# When a high-quality flow alert fires, the alert ITSELF tells us the exact
# contract to trade (underlying, strike, DTE, side). The "trade plan" for an
# alert is therefore framed in option-premium terms: entry/target/stop on the
# CONTRACT, not the underlying. This is the "mirror the smart money" play.

@dataclass
class AlertTradePlan:
    """A mirrorable trade plan derived from a flow alert."""
    action: str                    # 'BUY CALL' or 'BUY PUT'
    contract_label: str            # 'NVDA $240C 1DTE'
    underlying: str
    strike: float
    expiration: str                # YYYYMMDD
    dte: Optional[int]
    is_call: bool
    entry_premium: float           # alert's average fill price
    target_1_premium: float        # +25% from entry (was +50% — recalibrated 2026-05-20)
    target_2_premium: float        # +50% from entry (was +100%)
    stop_premium: float            # -40% from entry (was -50%; tighter stop)
    take_profit_plan: str          # explanation of the scale-out
    tier: str                      # 'mega' | 'grenade' | 'normal' | 'noise'
    sizing_note: str
    risk_note: str

    def to_dict(self) -> dict:
        return asdict(self)


def alert_to_trade_plan(alert: dict) -> Optional[AlertTradePlan]:
    """Convert a flow-alert dict (from /api/sidebar) into a mirrorable trade plan.

    Required keys on input: symbol, average_fill_price OR alert_premium info,
    is_call, strike, dte. Returns None if the alert is noise-tier or missing
    critical fields.
    """
    from .flow_quality import classify_alert
    cls = classify_alert(alert)
    tier = cls["tier"]
    # Don't recommend mirror for noise-tier alerts
    if tier == "noise":
        return None

    symbol = alert.get("symbol") or ""
    is_call = bool(alert.get("is_call"))
    strike = float(alert.get("strike") or 0)
    dte = cls.get("dte")
    underlying = alert.get("underlying") or alert.get("symbol_underlying") or ""
    if not underlying and symbol:
        # parse from OCC
        s = symbol.replace("O:", "")
        for i, ch in enumerate(s):
            if ch.isdigit():
                underlying = s[:i]
                break

    entry = float(alert.get("average_fill_price") or 0)
    # Some alerts don't include avg fill — try alternate
    if not entry:
        # Fall back to a rough estimate from premium / contract size
        # (alert_premium = avg_fill_price × contracts × 100)
        # We can't recover entry without contracts count, so skip
        return None

    # Scale-out plan — recalibrated 2026-05-20 from REAL journal data (n=15):
    #   Avg peak premium = +23% (MEGA) / +27% (grenade)
    #   Old targets (T1 +50%, T2 +100%) hit 0% T1 across MEGA — pure fiction.
    #   New targets reflect what these alerts actually do in the wild:
    #     T1 +25%  → reachable for ~40% of alerts (sell half here)
    #     T2 +50%  → stretch goal for the runners (~10-15% of alerts)
    #     SL -40% → tighter than -50%; alerts that go -40% rarely come back
    target_1 = round(entry * 1.25, 2)
    target_2 = round(entry * 1.50, 2)
    stop = round(entry * 0.60, 2)

    # DTE label
    if dte is None or dte < 0:
        dte_label = ""
    elif dte == 0:
        dte_label = "0DTE"
    elif dte == 1:
        dte_label = "1DTE"
    else:
        dte_label = f"{dte}DTE"

    side_letter = "C" if is_call else "P"
    contract_label = f"{underlying} ${strike:.0f}{side_letter} {dte_label}".strip()

    # Sizing + risk
    if tier == "mega":
        sizing = "MEGA tier — size 1% of account. Real journal avg +23%, NOT lab's +167%."
        risk = "Mirror with big premium = institutional positioning. Time decay dominant on 0DTE. Take profit fast — peaks usually within first 30 min."
    elif tier == "grenade":
        sizing = "GRENADE tier — size 0.5% of account."
        risk = "Grenade alerts often fade after the initial spike. Take T1 (+25%) aggressively."
    else:
        sizing = "Normal tier — small size, ~0.25% of account."
        risk = "Normal-tier alerts have variable follow-through. Conservative sizing."

    take_profit = f"Scale out: 50% at ${target_1:.2f} (+25%), 50% at ${target_2:.2f} (+50%). Hard stop at ${stop:.2f} (-40%)."

    return AlertTradePlan(
        action="BUY CALL" if is_call else "BUY PUT",
        contract_label=contract_label,
        underlying=underlying,
        strike=strike,
        expiration=symbol[-15:-9] if len(symbol) >= 15 else "",
        dte=dte,
        is_call=is_call,
        entry_premium=entry,
        target_1_premium=target_1,
        target_2_premium=target_2,
        stop_premium=stop,
        take_profit_plan=take_profit,
        tier=tier,
        sizing_note=sizing,
        risk_note=risk,
    )
