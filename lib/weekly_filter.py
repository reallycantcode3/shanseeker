"""Weekly focus mode — filter a GEX snapshot to weekly expirations only.

Backtest evidence (n=39): the 1-5 DTE bucket averaged +92% peak return; >30 DTE
averaged just +7%. Every "monster" trade was short-dated. Therefore ShanSeeker
operates in WEEKLY FOCUS mode: all GEX analysis is computed from strikes whose
expiration is within `WEEKLY_MAX_DTE` calendar days of the snapshot timestamp.

This filter is applied at the snapshot level so every downstream module
(analyzer, setups, loaded_strikes, wall composition, dynamics) automatically
sees the weekly-only view without modification.

Long-dated / swing positioning gets its own future view; the main tool is
intentionally focused on what moves in the next 1-7 days.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from .bullflow import GexSnapshot, StrikeRow


WEEKLY_MAX_DTE = 3   # calendar days. 0-3 DTE focus: today through next 3 days only.


def _snapshot_date(snap: GexSnapshot) -> datetime:
    """Best-effort date the snapshot was taken (used as DTE anchor)."""
    try:
        return datetime.fromisoformat(snap.as_of.replace("Z", "+00:00"))
    except (ValueError, AttributeError, TypeError):
        return datetime.now(timezone.utc)


# Adaptive fallback DTE — used when WEEKLY_MAX_DTE returns no strikes.
# Catches weekly-only-options names (e.g. PLTR, HOOD) that don't have daily expiries.
ADAPTIVE_FALLBACK_DTE = 7


def _filter_strikes(snap: GexSnapshot, max_dte: int) -> list[StrikeRow]:
    today = _snapshot_date(snap).date()
    keep: list[StrikeRow] = []
    for r in snap.strikes:
        try:
            exp = datetime.strptime(str(r.expiration), "%Y%m%d").date()
        except (ValueError, TypeError):
            continue
        dte = (exp - today).days
        if 0 <= dte <= max_dte:
            keep.append(r)
    return keep


# Swing window — used by the after-hours swing scanner. 14-30 DTE captures the
# 2-4 week sweet spot for swing options without bleeding into far-dated noise.
SWING_MIN_DTE = 14
SWING_MAX_DTE = 30


def _filter_strikes_band(snap: GexSnapshot, min_dte: int, max_dte: int) -> list[StrikeRow]:
    """Filter strikes whose DTE falls within [min_dte, max_dte] inclusive."""
    today = _snapshot_date(snap).date()
    keep: list[StrikeRow] = []
    for r in snap.strikes:
        try:
            exp = datetime.strptime(str(r.expiration), "%Y%m%d").date()
        except (ValueError, TypeError):
            continue
        dte = (exp - today).days
        if min_dte <= dte <= max_dte:
            keep.append(r)
    return keep


def filter_to_swing(snap: Optional[GexSnapshot],
                     min_dte: int = SWING_MIN_DTE,
                     max_dte: int = SWING_MAX_DTE,
                     adaptive: bool = True) -> Optional[GexSnapshot]:
    """Filter a snapshot to swing-window expirations (default 14-30 DTE).

    Adaptive mode widens to [7, 45] DTE if the strict band returns no strikes —
    catches names with sparse monthly-only expiries (some smaller tickers).
    """
    if snap is None:
        return None
    keep = _filter_strikes_band(snap, min_dte, max_dte)
    if not keep and adaptive:
        keep = _filter_strikes_band(snap, 7, 45)
    return GexSnapshot(
        ticker=snap.ticker,
        spot_price=snap.spot_price,
        as_of=snap.as_of,
        strikes=keep,
    )


def filter_to_weekly(snap: Optional[GexSnapshot],
                     max_dte: int = WEEKLY_MAX_DTE,
                     adaptive: bool = True) -> Optional[GexSnapshot]:
    """Filter a snapshot to ≤max_dte expirations.

    Adaptive mode (default): if max_dte returns 0 strikes, automatically widens
    to ADAPTIVE_FALLBACK_DTE (7) to catch weekly-only-options names. This is
    transparent — the snapshot still appears "filtered" but the downstream
    analysis won't be empty just because today is Mon and the only expiry is Fri.
    """
    if snap is None:
        return None
    keep = _filter_strikes(snap, max_dte)
    if not keep and adaptive and ADAPTIVE_FALLBACK_DTE > max_dte:
        keep = _filter_strikes(snap, ADAPTIVE_FALLBACK_DTE)
    return GexSnapshot(
        ticker=snap.ticker,
        spot_price=snap.spot_price,
        as_of=snap.as_of,
        strikes=keep,
    )
