"""Alert Lab core — declarative alert configs + backtest scoring.

A `AlertConfig` is a filter over the universe of Bullflow alerts on a given day:
which alert names, what premium range, DTE band, tickers, direction. The lab
runs each config across N historical dates and aggregates win rate, average
peak return, and price-action confluence into a `ConfigResult` for comparison.

The configs are intentionally Python (not YAML) so each one is a tiny module
with `hypothesis: str` documenting the bet being tested — peer-reviewable in git.
"""
from __future__ import annotations

import importlib
import importlib.util
import logging
import re
import statistics
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Optional

from .backtest import BacktestResult, AlertOutcome, backtest_day
from .config import ROOT, ALL_TICKERS

log = logging.getLogger("alert_lab")

CONFIGS_DIR = ROOT / "alerts" / "configs"
RESULTS_DIR = ROOT / "data" / "alert_lab"
RESULTS_DIR.mkdir(parents=True, exist_ok=True)


# ---------- Alert symbol parsing ----------

_OPT_SYMBOL_RE = re.compile(r"^O?:?([A-Z]+)(\d{6})([CP])(\d{8})$")


def parse_option_symbol(sym: str) -> Optional[dict]:
    """Parse 'O:NVDA260117C00120000' -> dict with underlying, expiration, type, strike.

    Returns None if symbol doesn't match the OCC-style format.
    """
    m = _OPT_SYMBOL_RE.match(sym.replace(":", ""))
    if not m:
        return None
    underlying, yymmdd, cp, strike_raw = m.groups()
    try:
        exp_date = datetime.strptime(yymmdd, "%y%m%d").date()
    except ValueError:
        return None
    return {
        "underlying": underlying,
        "expiration": exp_date,         # date object
        "is_call": cp == "C",
        "strike": int(strike_raw) / 1000.0,
    }


def alert_dte(outcome: AlertOutcome, alert_date: str) -> Optional[int]:
    """Compute DTE for an alert. alert_date is 'YYYY-MM-DD'."""
    parsed = parse_option_symbol(outcome.symbol)
    if not parsed:
        return None
    try:
        d = datetime.strptime(alert_date, "%Y-%m-%d").date()
    except ValueError:
        return None
    return (parsed["expiration"] - d).days


# ---------- AlertConfig ----------

@dataclass
class AlertConfig:
    """Filter criteria expressing a candidate Bullflow alert configuration.

    All filters are AND-ed. A None filter is a no-op. A list filter is a whitelist.
    """
    name: str                                    # unique identifier (use snake_case)
    hypothesis: str                              # one-line bet being tested
    alert_names: Optional[list[str]] = None      # whitelist of alert names
    min_premium: float = 0
    max_premium: Optional[float] = None
    min_dte: int = 0
    max_dte: Optional[int] = None
    tickers: Optional[list[str]] = None          # None = ALL_TICKERS
    direction: Optional[str] = None              # 'bullish' | 'bearish' | None

    def matches(self, outcome: AlertOutcome, alert_date: str) -> bool:
        if self.alert_names and outcome.alert_name not in self.alert_names:
            return False
        if outcome.alert_premium < self.min_premium:
            return False
        if self.max_premium and outcome.alert_premium > self.max_premium:
            return False
        if self.tickers and outcome.underlying not in {t.upper() for t in self.tickers}:
            return False
        if self.direction == "bullish" and not outcome.is_call:
            return False
        if self.direction == "bearish" and outcome.is_call:
            return False
        dte = alert_dte(outcome, alert_date)
        if dte is None:
            return False
        if dte < self.min_dte:
            return False
        if self.max_dte is not None and dte > self.max_dte:
            return False
        return True


# ---------- ConfigResult ----------

@dataclass
class ConfigResult:
    """Backtest outcome metrics for one AlertConfig across N dates."""
    config_name: str
    hypothesis: str
    dates: list[str]
    matched_count: int = 0
    scored_count: int = 0
    wins: int = 0
    win_rate: float = 0.0
    avg_return: float = 0.0
    median_return: float = 0.0
    best_return: float = 0.0
    worst_return: float = 0.0
    total_premium: float = 0.0
    # PA confluence — filled in by pa_confluence.score_confluence()
    pa_confluence_count: int = 0
    pa_confluence_rate: float = 0.0
    # Top-N alerts for inspection
    sample_alerts: list[dict] = field(default_factory=list)
    # Composite score for ranking — higher is better
    composite_score: float = 0.0

    @classmethod
    def from_outcomes(cls, config: AlertConfig, dated_outcomes: list[tuple[str, AlertOutcome]]) -> "ConfigResult":
        """Build result from a list of (date, outcome) pairs that already passed config.matches()."""
        scored = [o for _, o in dated_outcomes if o.peak_return_pct is not None]
        wins = [o for o in scored if o.peak_return_pct > 0]
        returns = [o.peak_return_pct for o in scored]
        # Sample = top 5 by peak return for the UI
        top5 = sorted(scored, key=lambda o: -(o.peak_return_pct or 0))[:5]
        sample_alerts = [{
            "symbol": o.symbol,
            "underlying": o.underlying,
            "alert_name": o.alert_name,
            "is_call": o.is_call,
            "strike": o.strike,
            "premium": o.alert_premium,
            "peak_return": o.peak_return_pct,
        } for o in top5]

        r = cls(
            config_name=config.name,
            hypothesis=config.hypothesis,
            dates=sorted(set(d for d, _ in dated_outcomes)),
            matched_count=len(dated_outcomes),
            scored_count=len(scored),
            wins=len(wins),
            win_rate=(len(wins) / len(scored)) if scored else 0.0,
            avg_return=(sum(returns) / len(returns)) if returns else 0.0,
            median_return=statistics.median(returns) if returns else 0.0,
            best_return=max(returns) if returns else 0.0,
            worst_return=min(returns) if returns else 0.0,
            total_premium=sum(o.alert_premium for _, o in dated_outcomes),
            sample_alerts=sample_alerts,
        )
        # Composite: rewards configs that hit often AND have decent avg return AND fire enough volume.
        # Penalizes tiny samples (sqrt). avg_return is a % so we divide by 100 to bring it on par with win_rate.
        n = max(r.scored_count, 1)
        r.composite_score = (
            r.win_rate * (r.avg_return / 100.0) * (n ** 0.5)
        ) * 100.0
        return r

    def to_dict(self) -> dict:
        return asdict(self)


# ---------- Config loading ----------

def load_configs(configs_dir: Path = CONFIGS_DIR) -> list[AlertConfig]:
    """Auto-discover every AlertConfig defined in alerts/configs/*.py.

    Each config module must export a top-level `CONFIG: AlertConfig` (or a list of
    AlertConfig as `CONFIGS`).
    """
    out: list[AlertConfig] = []
    if not configs_dir.exists():
        return out
    for py in sorted(configs_dir.glob("*.py")):
        if py.name.startswith("_"):
            continue
        spec = importlib.util.spec_from_file_location(f"alerts.configs.{py.stem}", py)
        if spec is None or spec.loader is None:
            continue
        mod = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(mod)  # type: ignore
        except Exception as e:
            log.warning("Failed to load config %s: %s", py.name, e)
            continue
        cfg = getattr(mod, "CONFIG", None)
        cfgs = getattr(mod, "CONFIGS", None)
        if isinstance(cfg, AlertConfig):
            out.append(cfg)
        if isinstance(cfgs, list):
            out.extend([c for c in cfgs if isinstance(c, AlertConfig)])
    return out


# ---------- Backtest runner ----------

def run_lab(
    configs: list[AlertConfig],
    dates: list[str],
    tickers: Optional[list[str]] = None,
    score_confluence: bool = True,
) -> list[ConfigResult]:
    """Run all configs across all dates and return ranked ConfigResults.

    Reuses a single BacktestResult per date (one stream_backtest call per date),
    then re-filters that result for each config. This minimizes API calls — we
    pay for the historical alert stream once and the peakReturn calls once.

    If `score_confluence=True`, each config also gets a price-action confluence
    score by cross-referencing matched alerts against our GEX snapshot history.
    """
    ticker_set = [t.upper() for t in (tickers or ALL_TICKERS)]
    bt_by_date: dict[str, BacktestResult] = {}
    for d in dates:
        log.info("Fetching backtest for %s...", d)
        bt_by_date[d] = backtest_day(d, tickers=ticker_set)

    results: list[ConfigResult] = []
    matched_by_config: dict[str, list[tuple[str, AlertOutcome]]] = {}
    for cfg in configs:
        matched: list[tuple[str, AlertOutcome]] = []
        for d, bt in bt_by_date.items():
            for o in bt.outcomes:
                if cfg.matches(o, d):
                    matched.append((d, o))
        matched_by_config[cfg.name] = matched
        results.append(ConfigResult.from_outcomes(cfg, matched))

    if score_confluence:
        from .pa_confluence import score_confluence as _score
        _score(results, matched_by_config)

    results.sort(key=lambda r: -r.composite_score)
    return results


def save_results(results: list[ConfigResult], filename: Optional[str] = None) -> Path:
    """Persist a lab run to data/alert_lab/ for the /lab UI to read."""
    import json
    if filename is None:
        filename = f"lab_{datetime.now().strftime('%Y-%m-%d_%H%M')}.json"
    path = RESULTS_DIR / filename
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "results": [r.to_dict() for r in results],
    }
    path.write_text(json.dumps(payload, default=str, indent=2))
    return path


def latest_results() -> Optional[dict]:
    """Read the most recent lab run for the /lab UI."""
    import json
    files = sorted(RESULTS_DIR.glob("lab_*.json"))
    if not files:
        return None
    return json.loads(files[-1].read_text())
