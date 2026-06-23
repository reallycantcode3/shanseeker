"""Canonical win criterion — the playable +20% contract-price gain.

Replaces the old "win = status hit_target" (an underlying-target proxy that
ignored option P&L and overcounted untradeable spikes). A signal is a WIN when
its recommended option contract peaked at least +20% in PREMIUM within the
tradeable session window AND price did not go adverse / hit the stop first — so
the peak was actually reachable by a managed position.

`win_status(row)` returns:
  True   — playable win (peak premium gain >= threshold, not adverse-first)
  False  — resolved but not a win (peak fell short, or adverse-first / stopped)
  None   — UNGRADED: no trusted option premium stamped. Excluded from rates;
           NEVER silently scored as a loss (the project's #1 rule: no silent
           failures, and a missing measurement is not a loss).

Design notes
------------
- The premium must be a REAL quote (source 'yf' or 'yf_alt'). 'bs' is a
  Black-Scholes synthetic and is not trusted to assert a 20% move — it grades
  as None (ungraded), mirroring the live rule that refuses bs entries.
- "Playable" uses the session-capped first-touch / would-stop-out: if price hit
  the adverse stop before the favorable side, a managed trade would have been
  stopped out before the premium could peak, so it is NOT a win even if the
  premium later printed +20%. This is a SPOT-based proxy (the *_session columns
  use a 0.5% adverse-first rule), not the exact option stop — documented so the
  approximation is visible. Falls back to the full-window first-touch columns
  when the session-capped ones are absent.
- Pure function of one row (dict or sqlite3.Row) — no DB, no I/O — so the
  collector, edge_report, analyze_alerts, and the paper grader can all share it
  without import cycles.
"""
from __future__ import annotations

from typing import Any, Optional

WIN_THRESHOLD = 0.20                  # +20% option premium peak
TRUSTED_SOURCES = ("yf", "yf_alt")    # real quotes; 'bs' synthetic is excluded
_EPS = 1e-9                           # float-robust boundary (1.2/1.0-1 != 0.20)


def _get(row: Any, key: str, default=None):
    """Read a column from a dict or sqlite3.Row uniformly (None -> default)."""
    if isinstance(row, dict):
        v = row.get(key, default)
    else:
        try:
            v = row[key]
        except (KeyError, IndexError, TypeError):
            return default
    return default if v is None else v


def peak_premium_gain(row: Any) -> Optional[float]:
    """Fractional premium gain at the tracked peak (0.20 == +20%), or None when
    the row has no trusted premium to grade against."""
    if _get(row, "option_premium_source") not in TRUSTED_SOURCES:
        return None
    try:
        af = float(_get(row, "option_premium_at_fire"))
        pk = float(_get(row, "option_premium_peak"))
    except (TypeError, ValueError):
        return None
    if af <= 0 or pk < 0:
        return None
    return pk / af - 1.0


def adverse_first(row: Any) -> bool:
    """True when price hit the adverse side / stop before the favorable side.

    Prefers the session-capped fields (tradeable window); falls back to the
    full-window first-touch columns when those are absent.
    """
    ft = _get(row, "first_touch_session")
    stop = _get(row, "would_stop_out_session")
    if ft is None and stop is None:
        ft = _get(row, "first_touch")
        stop = _get(row, "would_stop_out")
    return ft == "adverse" or stop == 1


def win_status(row: Any, threshold: float = WIN_THRESHOLD) -> Optional[bool]:
    """Canonical playable-win verdict: True / False / None (ungraded).

    None means "no trusted premium stamped" — the row is excluded from win
    rates, never counted as a loss.
    """
    gain = peak_premium_gain(row)
    if gain is None:
        return None
    if adverse_first(row):
        return False
    return gain >= threshold - _EPS


def is_graded(row: Any) -> bool:
    """Whether this row can be win/loss graded under the premium criterion."""
    return peak_premium_gain(row) is not None
