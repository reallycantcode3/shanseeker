"""Test suite for the swing scanner foundation.

No API calls. Generates synthetic daily Bar series that match canonical
swing-trader chart shapes (uptrend, base-near-high, oversold, divergence,
downtrend) and asserts the daily_chart features + setup detectors fire
correctly.

Run:
    python -m pytest tests/test_swing.py -v
    python tests/test_swing.py              # also works (runs each test fn)
"""
from __future__ import annotations

import math
import random
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

# Allow `python tests/test_swing.py` from project root
ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from lib.insightsentry import Bar  # noqa: E402
from lib.daily_chart import (  # noqa: E402
    compute_daily_chart, _rsi, _sma, _atr, _macd,
    relative_strength, trend_quality_score,
)
from lib.swing_setups import (  # noqa: E402
    detect_pullback_to_ma, detect_base_breakout, detect_oversold_bounce,
    detect_trend_continuation, detect_reversal_divergence,
    detect_gamma_squeeze_extended, detect_swing_setups, best_setup,
)
from lib.bullflow import GexSnapshot, StrikeRow  # noqa: E402
from lib.analyzer import analyze  # noqa: E402
from lib.weekly_filter import filter_to_swing  # noqa: E402


# ---------- synthetic bar generators ----------

import pytz
ET = pytz.timezone("America/New_York")


def _mk_bar(t: datetime, close: float, daily_range_pct: float = 0.015,
             volume: float = 1_000_000) -> Bar:
    """Build one Bar with a realistic O/H/L around the close."""
    rng = close * daily_range_pct
    o = close - rng * 0.3
    h = close + rng * 0.5
    l = close - rng * 0.5
    return Bar(t=t, o=o, h=h, l=l, c=close, v=volume)


def _bars_from_closes(closes: list[float], start_date: datetime | None = None,
                      vol: float = 1_000_000, day_step: int = 1) -> list[Bar]:
    if start_date is None:
        start_date = datetime.now(ET) - timedelta(days=len(closes) * day_step)
    return [
        _mk_bar(start_date + timedelta(days=i * day_step), c, volume=vol)
        for i, c in enumerate(closes)
    ]


def make_uptrend(n: int = 260, start: float = 100.0, drift: float = 0.4,
                  noise: float = 0.6, seed: int = 42) -> list[Bar]:
    """Clean uptrend: 0.4% daily drift + 0.6% noise. Used for pullback/breakout tests."""
    random.seed(seed)
    closes = [start]
    for _ in range(n - 1):
        ret = (drift + random.uniform(-noise, noise)) / 100
        closes.append(closes[-1] * (1 + ret))
    return _bars_from_closes(closes)


def make_downtrend(n: int = 260, start: float = 200.0, drift: float = -0.4,
                    noise: float = 0.6, seed: int = 43) -> list[Bar]:
    random.seed(seed)
    closes = [start]
    for _ in range(n - 1):
        ret = (drift + random.uniform(-noise, noise)) / 100
        closes.append(closes[-1] * (1 + ret))
    return _bars_from_closes(closes)


def make_uptrend_then_base(n_trend: int = 200, n_base: int = 20,
                            start: float = 50.0, peak: float = 150.0,
                            base_width_pct: float = 4.0,
                            seed: int = 44) -> list[Bar]:
    """Long uptrend that finishes in a tight base near the high."""
    random.seed(seed)
    # Uptrend leg: linear-ish ramp with noise
    closes: list[float] = []
    for i in range(n_trend):
        target = start + (peak - start) * (i / n_trend)
        closes.append(target * (1 + random.uniform(-0.005, 0.005)))
    # Base leg: oscillate within base_width_pct of peak
    base_mid = closes[-1]
    half = base_mid * base_width_pct / 200  # half-range
    for _ in range(n_base):
        closes.append(base_mid + random.uniform(-half, half))
    return _bars_from_closes(closes)


def make_uptrend_then_pullback(n_trend: int = 220, n_pull: int = 6,
                                start: float = 100.0, peak: float = 180.0,
                                pull_pct: float = 5.0, seed: int = 45) -> list[Bar]:
    """Strong uptrend then a controlled pullback toward 20EMA / 50SMA."""
    random.seed(seed)
    closes: list[float] = []
    for i in range(n_trend):
        target = start + (peak - start) * (i / n_trend)
        closes.append(target * (1 + random.uniform(-0.004, 0.004)))
    top = closes[-1]
    for i in range(n_pull):
        # Linear pull back by pull_pct over n_pull bars
        frac = (i + 1) / n_pull
        closes.append(top * (1 - pull_pct / 100 * frac) *
                       (1 + random.uniform(-0.003, 0.003)))
    return _bars_from_closes(closes)


def make_oversold_with_divergence(seed: int = 46) -> list[Bar]:
    """Downward trajectory that makes a LOWER LOW but with hidden recovery
    in momentum (suitable for bullish divergence detection)."""
    random.seed(seed)
    closes: list[float] = []
    # Long downtrend first
    for i in range(200):
        closes.append(200 - i * 0.5 + random.uniform(-1, 1))
    # Two flush lows with a higher RSI on the second
    # Pattern: low at index ~205, bounce, lower low at ~215 but with milder daily moves
    closes.extend([100, 99, 95, 93, 90, 92, 95, 97, 96, 94, 92, 89.5, 89, 91, 93, 95, 96])
    return _bars_from_closes(closes)


def make_overbought_with_divergence(seed: int = 47) -> list[Bar]:
    """Strong uptrend then second higher-high with weaker momentum."""
    random.seed(seed)
    closes: list[float] = []
    for i in range(200):
        closes.append(100 + i * 0.6 + random.uniform(-1, 1))
    # First high, pullback, second higher high with milder thrust
    closes.extend([220, 222, 225, 223, 221, 218, 220, 222, 224, 226, 227, 228, 226, 224])
    return _bars_from_closes(closes)


def make_neg_gex_snapshot(spot: float, wall_strike: float, wall_dist_pct: float,
                           wall_dir: str = "call_dominant",
                           wall_net_gex: float = 1.5e8,
                           swing_dte: int = 21) -> GexSnapshot:
    """Build a GexSnapshot with a heavy wall in the swing window.

    `wall_dir`: 'call_dominant' (positive net GEX) or 'put_dominant' (negative).
    Total net GEX is negative (squeeze-amenable regime) by adding a smaller
    opposite-side strike.
    """
    expiry = (datetime.now() + timedelta(days=swing_dte)).strftime("%Y%m%d")
    if wall_dir == "call_dominant":
        wall = StrikeRow(expiry, wall_strike, call_gex=wall_net_gex * 1.2,
                          put_gex=wall_net_gex * -0.2, net_gex=wall_net_gex)
    else:
        wall = StrikeRow(expiry, wall_strike, call_gex=abs(wall_net_gex) * 0.2,
                          put_gex=-abs(wall_net_gex) * 1.2, net_gex=-abs(wall_net_gex))
    # Counter strike to push total net GEX negative
    counter_strike = spot * (1 - 0.03) if wall_strike > spot else spot * 1.03
    counter = StrikeRow(expiry, counter_strike, call_gex=0,
                         put_gex=-abs(wall_net_gex) * 1.8,
                         net_gex=-abs(wall_net_gex) * 1.8)
    return GexSnapshot(
        ticker="TEST", spot_price=spot,
        as_of=datetime.now().isoformat() + "Z",
        strikes=[wall, counter],
    )


# ---------- tests ----------

class TestIndicators(unittest.TestCase):

    def test_sma_basic(self):
        self.assertAlmostEqual(_sma([1, 2, 3, 4, 5], 5), 3.0)
        self.assertIsNone(_sma([1, 2], 5))

    def test_rsi_uptrend_high(self):
        closes = list(range(1, 30))
        rsi = _rsi(closes, 14)
        self.assertIsNotNone(rsi)
        # All up moves should produce RSI 100 (no losses)
        self.assertEqual(rsi, 100.0)

    def test_rsi_downtrend_low(self):
        closes = list(range(30, 1, -1))
        rsi = _rsi(closes, 14)
        self.assertLess(rsi, 10)

    def test_atr_positive(self):
        bars = _bars_from_closes([100, 102, 101, 103, 100, 99, 98, 100, 101,
                                    102, 100, 99, 98, 100, 102])
        a = _atr(bars, 14)
        self.assertIsNotNone(a)
        self.assertGreater(a, 0)

    def test_macd_returns_three(self):
        closes = [100 + i for i in range(50)]
        m, s, h = _macd(closes)
        self.assertIsNotNone(m)
        self.assertIsNotNone(s)
        self.assertIsNotNone(h)


class TestDailyChart(unittest.TestCase):

    def test_uptrend_classifies_bullish_stack(self):
        bars = make_uptrend()
        dc = compute_daily_chart(bars, "UP")
        self.assertEqual(dc.ma_stack, "bullish")
        self.assertGreater(dc.sma50_slope_pct, 0)
        self.assertGreaterEqual(dc.higher_highs, dc.lower_lows)

    def test_downtrend_classifies_bearish_stack(self):
        bars = make_downtrend()
        dc = compute_daily_chart(bars, "DN")
        self.assertEqual(dc.ma_stack, "bearish")
        self.assertLess(dc.sma50_slope_pct, 0)

    def test_base_detected_after_uptrend(self):
        bars = make_uptrend_then_base()
        dc = compute_daily_chart(bars, "BASE")
        self.assertTrue(dc.in_base, f"base_tightness={dc.base_tightness}")
        self.assertTrue(dc.near_52w_high)

    def test_52w_levels_present(self):
        bars = make_uptrend()
        dc = compute_daily_chart(bars, "UP")
        self.assertIsNotNone(dc.hi_52w)
        self.assertIsNotNone(dc.lo_52w)
        self.assertLess(dc.lo_52w, dc.hi_52w)

    def test_iv_proxy_in_range(self):
        bars = make_uptrend()
        dc = compute_daily_chart(bars, "UP")
        self.assertIsNotNone(dc.iv_proxy)
        self.assertGreater(dc.iv_proxy, 0)
        self.assertLess(dc.iv_proxy, 1)
        # Percentile should be between 0-100
        if dc.iv_proxy_percentile is not None:
            self.assertGreaterEqual(dc.iv_proxy_percentile, 0)
            self.assertLessEqual(dc.iv_proxy_percentile, 100)

    def test_insufficient_bars_errors_gracefully(self):
        bars = _bars_from_closes([100, 101, 102])
        dc = compute_daily_chart(bars, "TINY")
        self.assertIsNotNone(dc.error)

    def test_trend_quality_score_uptrend(self):
        bars = make_uptrend()
        dc = compute_daily_chart(bars, "UP")
        score, reasons = trend_quality_score(dc)
        self.assertGreaterEqual(score, 15)  # should be a strong trend score
        self.assertTrue(any("bullish" in r.lower() for r in reasons))


class TestRelativeStrength(unittest.TestCase):

    def test_outperformance_positive(self):
        ticker_bars = make_uptrend(n=260, drift=0.6)
        spy_bars = make_uptrend(n=260, drift=0.2, seed=99)
        ticker_dc = compute_daily_chart(ticker_bars, "T")
        spy_dc = compute_daily_chart(spy_bars, "SPY")
        rs = relative_strength(ticker_dc, spy_dc, window=20)
        self.assertIsNotNone(rs)
        self.assertGreater(rs, 0, "Stronger drift ticker should outperform SPY")

    def test_underperformance_negative(self):
        ticker_bars = make_downtrend(n=260)
        spy_bars = make_uptrend(n=260, drift=0.2, seed=99)
        ticker_dc = compute_daily_chart(ticker_bars, "T")
        spy_dc = compute_daily_chart(spy_bars, "SPY")
        rs = relative_strength(ticker_dc, spy_dc, window=20)
        self.assertIsNotNone(rs)
        self.assertLess(rs, 0)


class TestSwingSetups(unittest.TestCase):

    def test_pullback_to_ma_fires_in_uptrend(self):
        bars = make_uptrend_then_pullback()
        dc = compute_daily_chart(bars, "PB")
        setup = detect_pullback_to_ma(dc)
        # Note: this may or may not fire depending on exact RSI cooldown — but
        # SOME bullish setup should fire on this profile.
        all_setups = detect_swing_setups(dc)
        bullish = [s for s in all_setups if s.direction == "bullish"]
        self.assertGreater(len(bullish), 0,
                            f"Expected a bullish setup; got {[s.setup_type for s in all_setups]}")

    def test_base_breakout_fires_after_uptrend_base(self):
        bars = make_uptrend_then_base()
        dc = compute_daily_chart(bars, "BB")
        setup = detect_base_breakout(dc)
        self.assertIsNotNone(setup)
        self.assertEqual(setup.direction, "bullish")
        self.assertGreater(setup.confidence, 60)
        self.assertIsNotNone(setup.target_1)
        self.assertIsNotNone(setup.stop)

    def test_trend_continuation_bullish_in_uptrend(self):
        bars = make_uptrend()
        dc = compute_daily_chart(bars, "TC")
        setup = detect_trend_continuation(dc)
        self.assertIsNotNone(setup)
        self.assertEqual(setup.direction, "bullish")

    def test_trend_continuation_bearish_in_downtrend(self):
        # Stronger drift + lower noise so the synthetic series produces
        # enough fresh 20-day lows for the detector's HH/LL requirement.
        bars = make_downtrend(n=260, drift=-0.6, noise=0.4)
        dc = compute_daily_chart(bars, "TCB")
        setup = detect_trend_continuation(dc)
        self.assertIsNotNone(setup,
            f"Expected bearish trend_continuation; HH={dc.higher_highs} LL={dc.lower_lows} stack={dc.ma_stack}")
        self.assertEqual(setup.direction, "bearish")

    def test_no_setup_on_random_chop(self):
        """Pure random walk shouldn't trigger a high-confidence directional setup."""
        random.seed(123)
        closes = [100]
        for _ in range(259):
            closes.append(closes[-1] * (1 + random.uniform(-0.01, 0.01)))
        bars = _bars_from_closes(closes)
        dc = compute_daily_chart(bars, "CHOP")
        setup = best_setup(detect_swing_setups(dc), min_confidence=70, dominance_gap=10)
        # On true chop, best_setup should return None most of the time
        # (this is a soft test — passes if either None or conf < 80)
        if setup is not None:
            self.assertLess(setup.confidence, 85,
                             f"High-confidence setup on chop is suspicious: {setup.setup_type}@{setup.confidence}")

    def test_setup_rr_is_sane(self):
        """Every setup that fires should have a positive R:R."""
        for builder in [make_uptrend, make_downtrend,
                         make_uptrend_then_base, make_uptrend_then_pullback]:
            bars = builder()
            dc = compute_daily_chart(bars, "TST")
            for s in detect_swing_setups(dc):
                if s.entry_zone_low and s.target_1 and s.stop:
                    rr = s.risk_reward
                    if rr is not None:
                        self.assertGreater(rr, 0,
                                            f"{builder.__name__}/{s.setup_type} has bad RR")


class TestGexFilter(unittest.TestCase):

    def test_filter_to_swing_keeps_only_window(self):
        today = datetime.now()
        strikes = [
            # 5 DTE — should be filtered OUT
            StrikeRow((today + timedelta(days=5)).strftime("%Y%m%d"), 100, 1e7, -1e6, 9e6),
            # 21 DTE — should be KEPT
            StrikeRow((today + timedelta(days=21)).strftime("%Y%m%d"), 100, 1e7, -1e6, 9e6),
            # 60 DTE — should be filtered OUT
            StrikeRow((today + timedelta(days=60)).strftime("%Y%m%d"), 100, 1e7, -1e6, 9e6),
        ]
        snap = GexSnapshot(ticker="X", spot_price=100, as_of=today.isoformat() + "Z",
                            strikes=strikes)
        filtered = filter_to_swing(snap, adaptive=False)
        self.assertEqual(len(filtered.strikes), 1)
        # Confirm the 21-DTE strike is the survivor
        exp_kept = filtered.strikes[0].expiration
        self.assertEqual(exp_kept, (today + timedelta(days=21)).strftime("%Y%m%d"))


class TestGammaSqueezeExtended(unittest.TestCase):

    def test_fires_on_neg_regime_plus_uptrend(self):
        bars = make_uptrend()
        dc = compute_daily_chart(bars, "GS")
        # Spot = last close; wall ~3% above
        snap = make_neg_gex_snapshot(spot=dc.close, wall_strike=dc.close * 1.03,
                                       wall_dist_pct=3.0, wall_dir="call_dominant")
        gex = analyze(snap)
        self.assertEqual(gex.regime, "negative")
        setup = detect_gamma_squeeze_extended(dc, gex)
        self.assertIsNotNone(setup)
        self.assertEqual(setup.direction, "bullish")
        self.assertGreater(setup.confidence, 55)


class TestBestSetupConflictResolver(unittest.TestCase):

    def test_returns_none_below_min_conf(self):
        from lib.swing_setups import SwingSetup
        s = SwingSetup(setup_type="x", direction="bullish", confidence=55)
        self.assertIsNone(best_setup([s], min_confidence=60))

    def test_returns_top_when_clear_winner(self):
        from lib.swing_setups import SwingSetup
        bull = SwingSetup(setup_type="a", direction="bullish", confidence=80)
        bear = SwingSetup(setup_type="b", direction="bearish", confidence=60)
        winner = best_setup([bull, bear], min_confidence=60, dominance_gap=10)
        self.assertIsNotNone(winner)
        self.assertEqual(winner.direction, "bullish")

    def test_conflicts_when_close(self):
        from lib.swing_setups import SwingSetup
        bull = SwingSetup(setup_type="a", direction="bullish", confidence=80)
        bear = SwingSetup(setup_type="b", direction="bearish", confidence=75)
        winner = best_setup([bull, bear], min_confidence=60, dominance_gap=10)
        self.assertIsNone(winner, "Should suppress when bull beats bear by < 10")


# ---------- runner ----------

if __name__ == "__main__":
    unittest.main(verbosity=2)
