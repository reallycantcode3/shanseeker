"""Bullflow API wrapper covering every documented endpoint.

Endpoints:
- GET /v1/data/netgex          — net GEX by strike/expiration (1 req / 5 sec)
- GET /v1/data/peakReturn      — peak return for a contract (60 req / min)
- GET /v1/streaming/alerts     — live SSE alert stream
- GET /v1/streaming/backtesting — historical SSE replay
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Iterator

import requests

from .config import BULLFLOW_API_KEY, BULLFLOW_BASE


@dataclass
class StrikeRow:
    expiration: str   # YYYYMMDD
    strike: float
    call_gex: float
    put_gex: float
    net_gex: float


@dataclass
class GexSnapshot:
    ticker: str
    spot_price: float
    as_of: str       # ISO timestamp from API
    strikes: list[StrikeRow]

    @property
    def total_net_gex(self) -> float:
        return sum(s.net_gex for s in self.strikes)

    @property
    def total_call_gex(self) -> float:
        return sum(s.call_gex for s in self.strikes)

    @property
    def total_put_gex(self) -> float:
        return sum(s.put_gex for s in self.strikes)


@dataclass
class VexStrikeRow:
    """One strike+expiration row of vanna exposure data."""
    expiration: str
    strike: float
    call_vex: float
    put_vex: float
    net_vex: float


@dataclass
class VexSnapshot:
    """Vanna exposure snapshot — mirrors GexSnapshot structure."""
    ticker: str
    spot_price: float
    as_of: str
    strikes: list[VexStrikeRow]

    @property
    def total_net_vex(self) -> float:
        return sum(s.net_vex for s in self.strikes)

    @property
    def total_call_vex(self) -> float:
        return sum(s.call_vex for s in self.strikes)

    @property
    def total_put_vex(self) -> float:
        return sum(s.put_vex for s in self.strikes)


@dataclass
class FlowAlert:
    """A single alert from /v1/streaming/alerts."""
    id: str
    alert_type: str         # 'algo' or 'custom'
    symbol: str             # e.g. 'O:AMD251205P00205000'
    alert_name: str
    alert_premium: float
    average_fill_price: float
    timestamp: float
    received_at: float
    latency: float
    delivery_latency: float

    @property
    def underlying(self) -> str:
        # parse 'O:NVDA260117C00120000' -> 'NVDA'
        s = self.symbol.replace("O:", "")
        for i, ch in enumerate(s):
            if ch.isdigit():
                return s[:i]
        return s

    @property
    def is_call(self) -> bool:
        # OCC: O:TICKER YYMMDD C/P STRIKE -> we just look for 'C' or 'P' after digits
        s = self.symbol.replace("O:", "")
        digits_seen = False
        for ch in s:
            if ch.isdigit():
                digits_seen = True
            elif digits_seen and ch in ("C", "P"):
                return ch == "C"
        return False

    @property
    def strike(self) -> float | None:
        s = self.symbol.replace("O:", "")
        # OCC: TICKER YYMMDD C/P 8-digit strike (with last 3 = thousandths)
        for i, ch in enumerate(s):
            if ch in ("C", "P") and i > 5:
                try:
                    return int(s[i+1:]) / 1000.0
                except ValueError:
                    return None
        return None


class Bullflow:
    """Bullflow REST + SSE client."""

    def __init__(self, api_key: str = BULLFLOW_API_KEY, base: str = BULLFLOW_BASE):
        if not api_key:
            raise ValueError("BULLFLOW_API_KEY missing — check .env")
        self.key = api_key
        self.base = base.rstrip("/")
        self.s = requests.Session()

    # ---------- REST: Net GEX ----------
    def netgex(self, ticker: str) -> GexSnapshot:
        """Get net GEX snapshot. Rate limited to 1 req / 5 sec per API key.

        Display ticker (e.g. 'SPXW') is preserved on the returned snapshot even
        when we alias to a different Bullflow query symbol (e.g. 'SPX').
        """
        from .config import bullflow_ticker
        display_ticker = ticker.upper()
        query_ticker = bullflow_ticker(display_ticker)
        r = self.s.get(
            f"{self.base}/v1/data/netgex",
            params={"key": self.key, "ticker": query_ticker},
            timeout=30,
        )
        r.raise_for_status()
        d = r.json()
        strikes = [
            StrikeRow(
                expiration=str(row["expiration"]),
                strike=float(row["strike"]),
                call_gex=float(row.get("call_gex") or 0),
                put_gex=float(row.get("put_gex") or 0),
                net_gex=float(row.get("net_gex") or 0),
            )
            for row in d.get("strikes", [])
        ]
        return GexSnapshot(
            ticker=display_ticker,  # keep "SPXW" not whatever Bullflow returns
            spot_price=float(d.get("spot_price") or 0),
            as_of=d.get("as_of", ""),
            strikes=strikes,
        )

    # ---------- REST: Net Vanna Exposure (added 2026-05-15) ----------
    def netvex(self, ticker: str) -> VexSnapshot:
        """Get net Vanna exposure snapshot. Same rate limit as netgex (1 req / 5s).

        Vanna = ∂Δ/∂σ (how dealer delta changes when IV moves). Positive vanna
        means dealers hedge AGAINST vol moves (buy on vol crush, sell on vol
        spike). Negative vanna means dealers chase vol moves.

        SCHEMA STATUS: Educated guess mirroring /netgex. On first call, inspect
        the raw response — if field names differ (e.g. "vex" vs "vanna", or
        the strike rows are nested differently) tweak the parsing below.
        """
        from .config import bullflow_ticker
        display_ticker = ticker.upper()
        query_ticker = bullflow_ticker(display_ticker)
        r = self.s.get(
            f"{self.base}/v1/data/netvex",
            params={"key": self.key, "ticker": query_ticker},
            timeout=30,
        )
        r.raise_for_status()
        d = r.json()
        # Tolerate either {call_vex, put_vex, net_vex} or {call_vanna, put_vanna, net_vanna}
        strikes = []
        for row in d.get("strikes", []):
            call_v = float(row.get("call_vex") or row.get("call_vanna") or 0)
            put_v = float(row.get("put_vex") or row.get("put_vanna") or 0)
            net_v = float(row.get("net_vex") or row.get("net_vanna") or (call_v + put_v))
            strikes.append(VexStrikeRow(
                expiration=str(row["expiration"]),
                strike=float(row["strike"]),
                call_vex=call_v,
                put_vex=put_v,
                net_vex=net_v,
            ))
        return VexSnapshot(
            ticker=display_ticker,
            spot_price=float(d.get("spot_price") or 0),
            as_of=d.get("as_of", ""),
            strikes=strikes,
        )

    # ---------- REST: Peak Return ----------
    def peak_return(self, sym: str, old_price: float, trade_timestamp: float) -> dict:
        """Get peak return for a contract. 60 req/min.

        sym: option symbol e.g. 'O:SPY260408C00520000'
        old_price: entry price
        trade_timestamp: unix seconds
        """
        r = self.s.get(
            f"{self.base}/v1/data/peakReturn",
            params={
                "key": self.key,
                "sym": sym,
                "old_price": old_price,
                "trade_timestamp": trade_timestamp,
            },
            timeout=30,
        )
        r.raise_for_status()
        return r.json()

    # ---------- SSE: Live Alerts ----------
    def stream_alerts(self) -> Iterator[FlowAlert]:
        """Yield live alerts as they arrive. Reconnects are caller's responsibility."""
        with self.s.get(
            f"{self.base}/v1/streaming/alerts",
            params={"key": self.key},
            stream=True,
            timeout=(30, None),
        ) as stream:
            stream.raise_for_status()
            for line in stream.iter_lines(decode_unicode=True):
                if not line or not line.startswith("data: "):
                    continue
                try:
                    msg = json.loads(line[6:])
                except json.JSONDecodeError:
                    continue
                if msg.get("event") != "alert":
                    continue
                data = msg.get("data") or {}
                yield FlowAlert(
                    id=msg.get("id", ""),
                    alert_type=data.get("alertType", ""),
                    symbol=data.get("symbol", ""),
                    alert_name=data.get("alertName", ""),
                    alert_premium=float(data.get("alertPremium") or 0),
                    average_fill_price=float(data.get("averageFillPrice") or 0),
                    timestamp=float(data.get("timestamp") or 0),
                    received_at=float(data.get("receivedAt") or 0),
                    latency=float(data.get("latency") or 0),
                    delivery_latency=float(data.get("deliveryLatency") or 0),
                )

    # ---------- SSE: Backtesting ----------
    def stream_backtest(self, date: str, speed: float = 60) -> Iterator[dict]:
        """Replay one historical day. date: 'YYYY-MM-DD'. Yields parsed event dicts.

        date must be on or after 2025-06-01.
        speed: replay multiplier (1 = real time, 60 = 60x).
        """
        with self.s.get(
            f"{self.base}/v1/streaming/backtesting",
            params={"key": self.key, "date": date, "speed": speed},
            stream=True,
            timeout=(30, None),
        ) as stream:
            stream.raise_for_status()
            for line in stream.iter_lines(decode_unicode=True):
                if not line or not line.startswith("data: "):
                    continue
                try:
                    msg = json.loads(line[6:])
                except json.JSONDecodeError:
                    continue
                yield msg
                if msg.get("event") == "complete":
                    return


def get_client() -> Bullflow:
    return Bullflow()
