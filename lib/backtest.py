"""Flow backtesting using Bullflow's replay stream + peakReturn scoring.

Replays a historical trading day, captures every alert that fires, then asks
the peak_return API how each contract actually performed. Aggregates win rate,
average return, and best/worst alert types.

Usage:
    from lib.backtest import backtest_day
    result = backtest_day("2026-05-08", tickers=["NVDA", "TSLA"])
    print(result.summary())
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .bullflow import Bullflow
from .config import ALL_TICKERS

log = logging.getLogger("backtest")


@dataclass
class AlertOutcome:
    sequence: int
    timestamp: float
    symbol: str
    underlying: str
    is_call: bool
    strike: Optional[float]
    alert_type: str        # 'algo' or 'custom'
    alert_name: str
    alert_premium: float
    entry_price: float
    peak_price: Optional[float] = None
    peak_return_pct: Optional[float] = None
    error: Optional[str] = None


@dataclass
class BacktestResult:
    date: str
    tickers_filter: list[str]
    started_at: float
    elapsed_seconds: float = 0.0
    outcomes: list[AlertOutcome] = field(default_factory=list)
    total_alerts_in_stream: int = 0

    def by_alert_name(self) -> dict[str, dict]:
        """Aggregate stats by alert name."""
        buckets: dict[str, dict] = {}
        for o in self.outcomes:
            if o.peak_return_pct is None:
                continue
            b = buckets.setdefault(o.alert_name, {
                "count": 0, "wins": 0, "total_return": 0.0,
                "best": -float("inf"), "worst": float("inf"),
            })
            b["count"] += 1
            if o.peak_return_pct > 0:
                b["wins"] += 1
            b["total_return"] += o.peak_return_pct
            b["best"] = max(b["best"], o.peak_return_pct)
            b["worst"] = min(b["worst"], o.peak_return_pct)
        for name, b in buckets.items():
            b["win_rate"] = b["wins"] / b["count"] if b["count"] else 0
            b["avg_return"] = b["total_return"] / b["count"] if b["count"] else 0
        return buckets

    def by_ticker(self) -> dict[str, dict]:
        buckets: dict[str, dict] = {}
        for o in self.outcomes:
            if o.peak_return_pct is None:
                continue
            b = buckets.setdefault(o.underlying, {
                "count": 0, "wins": 0, "total_return": 0.0,
            })
            b["count"] += 1
            if o.peak_return_pct > 0:
                b["wins"] += 1
            b["total_return"] += o.peak_return_pct
        for k, b in buckets.items():
            b["win_rate"] = b["wins"] / b["count"] if b["count"] else 0
            b["avg_return"] = b["total_return"] / b["count"] if b["count"] else 0
        return buckets

    def summary(self) -> str:
        total = len([o for o in self.outcomes if o.peak_return_pct is not None])
        wins = len([o for o in self.outcomes if (o.peak_return_pct or 0) > 0])
        avg = (sum(o.peak_return_pct for o in self.outcomes if o.peak_return_pct is not None)
               / total) if total else 0
        lines = [
            f"Backtest {self.date}  ({self.elapsed_seconds:.0f}s)",
            f"  Total alerts in stream: {self.total_alerts_in_stream}",
            f"  Scored alerts: {total}  wins: {wins}  win_rate: {wins/total*100 if total else 0:.1f}%",
            f"  Avg peak return: {avg:+.2f}%",
            "",
            "By alert name:",
        ]
        for name, b in sorted(self.by_alert_name().items(),
                              key=lambda kv: -kv[1]["count"]):
            lines.append(f"  {name:<22} n={b['count']:>3}  "
                         f"win={b['win_rate']*100:>5.1f}%  "
                         f"avg={b['avg_return']:>+6.2f}%  "
                         f"best={b['best']:>+6.2f}%  worst={b['worst']:>+6.2f}%")
        lines.append("")
        lines.append("By ticker:")
        for tkr, b in sorted(self.by_ticker().items(),
                             key=lambda kv: -kv[1]["count"]):
            lines.append(f"  {tkr:<8} n={b['count']:>3}  "
                         f"win={b['win_rate']*100:>5.1f}%  "
                         f"avg={b['avg_return']:>+6.2f}%")
        return "\n".join(lines)


def _parse_underlying(symbol: str) -> str:
    s = symbol.replace("O:", "")
    for i, ch in enumerate(s):
        if ch.isdigit():
            return s[:i]
    return s


def _parse_is_call(symbol: str) -> bool:
    s = symbol.replace("O:", "")
    digits_seen = False
    for ch in s:
        if ch.isdigit():
            digits_seen = True
        elif digits_seen and ch in ("C", "P"):
            return ch == "C"
    return False


def _parse_strike(symbol: str) -> Optional[float]:
    s = symbol.replace("O:", "")
    for i, ch in enumerate(s):
        if ch in ("C", "P") and i > 5:
            try:
                return int(s[i+1:]) / 1000.0
            except ValueError:
                return None
    return None


def backtest_day(
    date: str,
    tickers: Optional[Iterable[str]] = None,
    speed: float = 500,
    max_alerts: Optional[int] = None,
    score_alerts: bool = True,
    client: Optional[Bullflow] = None,
) -> BacktestResult:
    """Replay a historical day and score every matching alert via peakReturn.

    Args:
        date: 'YYYY-MM-DD', must be >= 2025-06-01
        tickers: filter to these underlyings (default: full watchlist)
        speed: replay multiplier (higher = faster collection; we don't care about
               realtime since we only collect alerts then score afterward)
        max_alerts: cap total alerts scored (None = no cap)
        score_alerts: if False, skip peak_return calls (faster, no outcome data)

    Returns BacktestResult with per-alert outcomes and aggregate stats.
    """
    client = client or Bullflow()
    ticker_set = {t.upper() for t in (tickers or ALL_TICKERS)}

    result = BacktestResult(date=date, tickers_filter=sorted(ticker_set), started_at=time.time())
    t0 = time.time()
    captured: list[dict] = []

    log.info("Backtesting %s tickers=%s speed=%sx", date, sorted(ticker_set), speed)
    try:
        for msg in client.stream_backtest(date=date, speed=speed):
            ev = msg.get("event")
            if ev == "alert":
                result.total_alerts_in_stream += 1
                data = msg.get("data") or {}
                sym = data.get("symbol", "")
                underlying = _parse_underlying(sym)
                if underlying not in ticker_set:
                    continue
                captured.append({
                    "sequence": msg.get("sequence", 0),
                    "data": data,
                    "underlying": underlying,
                })
                if max_alerts and len(captured) >= max_alerts:
                    break
            elif ev == "status":
                log.info("status: %s", msg.get("message"))
            elif ev == "ready":
                log.info("ready: trades=%s customAlerts=%s algoAlerts=%s",
                         msg.get("totalTrades"), msg.get("customAlerts"), msg.get("algoAlerts"))
            elif ev == "complete":
                log.info("replay complete: %s alerts sent", msg.get("alertsSent"))
                break
            elif ev == "error":
                log.error("replay error: %s", msg)
                break
    except Exception as e:
        log.error("Replay stream error: %s", e)

    log.info("Captured %d matching alerts. Scoring via peakReturn...", len(captured))

    # Score each alert via peak_return (rate limit: 60/min = 1/sec)
    last_call = 0.0
    for item in captured:
        d = item["data"]
        sym = d.get("symbol", "")
        entry = float(d.get("tradePrice") or d.get("averageFillPrice") or 0)
        ts = float(d.get("timestamp") or 0)
        outcome = AlertOutcome(
            sequence=item["sequence"],
            timestamp=ts,
            symbol=sym,
            underlying=item["underlying"],
            is_call=_parse_is_call(sym),
            strike=_parse_strike(sym),
            alert_type=d.get("alertType", ""),
            alert_name=d.get("alertName", ""),
            alert_premium=float(d.get("alertPremium") or 0),
            entry_price=entry,
        )
        if score_alerts and entry > 0 and ts > 0:
            # rate limit: 60/min = 1/sec
            elapsed = time.time() - last_call
            if elapsed < 1.05:
                time.sleep(1.05 - elapsed)
            try:
                pk = client.peak_return(sym=sym, old_price=entry, trade_timestamp=ts)
                outcome.peak_price = float(pk.get("peakPriceSinceTimestamp") or 0) or None
                outcome.peak_return_pct = float(pk.get("peakPercentReturnSinceTimestamp") or 0)
                last_call = time.time()
            except Exception as e:
                outcome.error = str(e)
                last_call = time.time()
        result.outcomes.append(outcome)

    result.elapsed_seconds = time.time() - t0
    return result
