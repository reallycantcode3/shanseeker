"""Contract-selection guidance per setup horizon.

Maps a setup's `horizon` ('0dte' | 'weekly' | 'swing') to concrete contract
recommendations the user can act on: DTE range, delta band, hold time, size.

These are intentionally simple rules of thumb — not strike-specific. The user
decides the actual strike from the setup's target/walls/levels.
"""
from __future__ import annotations


CONTRACT_GUIDE: dict[str, dict] = {
    "0dte": {
        "key": "0dte",
        "label": "0DTE",
        "long_label": "0/1DTE — Intraday",
        "emoji": "⚡",
        "dte": "Today / tomorrow",
        "delta": "30–45Δ (near ATM)",
        "hold": "Minutes to hours · exit by close",
        "size": "Small — define risk in $ not %",
        "tone": "0dte",
        "fire_window": "Best 10:00–14:30 ET (avoid open chop / close-volatility)",
        "blurb": "Scalp. Use when pin / wall / flip dynamics resolve same day.",
        "stop_rule": "Hard stop at -50% premium. No averaging down.",
        "good_for": ("pin_magnet", "wall_rejection", "flip_proximity"),
    },
    "weekly": {
        "key": "weekly",
        "label": "WEEKLY",
        "long_label": "Weekly — 2–7 DTE",
        "emoji": "📅",
        "dte": "This Friday (2–7 DTE)",
        "delta": "25–35Δ slightly OTM",
        "hold": "Hold 1–3 sessions",
        "size": "Moderate — sized so a -40% drawdown is tolerable",
        "tone": "weekly",
        "fire_window": "Anytime; ideally enter Mon–Wed for theta cushion",
        "blurb": "Multi-day positioning. Gamma squeezes, building walls, breakouts.",
        "stop_rule": "Stop on thesis-break (spot through invalidation level) or -40%.",
        "good_for": ("gamma_squeeze", "pin_magnet"),
    },
    "swing": {
        "key": "swing",
        "label": "SWING",
        "long_label": "Swing — 2–4 weeks",
        "emoji": "🗓",
        "dte": "14–28 DTE",
        "delta": "20–30Δ OTM",
        "hold": "1–3 weeks",
        "size": "Largest position — institutional alignment",
        "tone": "swing",
        "fire_window": "Anytime; better to enter on pullbacks within the trend",
        "blurb": "Institutional positioning play. Multi-day GEX accumulation.",
        "stop_rule": "Stop on close beyond invalidation; trail at PT1.",
        "good_for": ("swing_accumulation",),
    },
}


def contract_guide(horizon: str | None) -> dict:
    """Return the contract recipe for a horizon, defaulting to weekly."""
    if not horizon:
        return CONTRACT_GUIDE["weekly"]
    return CONTRACT_GUIDE.get(horizon.lower(), CONTRACT_GUIDE["weekly"])


def all_guides(include_swing: bool = False) -> list[dict]:
    """Return the playbook cards. Swing is hidden by default in WEEKLY FOCUS mode."""
    base = [CONTRACT_GUIDE["0dte"], CONTRACT_GUIDE["weekly"]]
    if include_swing:
        base.append(CONTRACT_GUIDE["swing"])
    return base
