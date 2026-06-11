"""Tests for the confluence primitives (lib/confluence.py).

Fabricated daily bar series exercise each pure primitive in isolation:
anchored VWAP, EMA cloud posture, the pullback-trendline fit + break test,
volume dry-up/expansion, horizontal-level clustering, and the confluence_at
aggregator that counts converging supports.
"""
import unittest
from datetime import datetime, timedelta

from lib.insightsentry import Bar
from lib.confluence import (
    anchored_vwap, pick_anchor_swing_low, pick_anchor_swing_high,
    ema_cloud, detect_pullback_trendline, volume_contraction,
    horizontal_levels, confluence_at,
)
from lib.daily_chart import compute_daily_chart
from lib.swing_setups import detect_confluence_breakout, detect_swing_setups


def mk(i, o, h, l, c, v=1000):
    return Bar(t=datetime(2024, 1, 1) + timedelta(days=i), o=o, h=h, l=l, c=c, v=v)


def _uptrend_then_pullback():
    """Clean up-leg from ~100 to ~140 (with a mid-leg dip that leaves a genuine
    swing low), then an orderly descending-zigzag pullback whose lower-high
    pivots sit at 139 / 137 / 135, coiling into the mid-130s. Real pullbacks
    zigzag — a monotonic line has no pivots to fit a trendline through."""
    bars = []
    # Up-leg: 95 bars climbing 100→140 (slow enough that a 50-period slope and a
    # trailing 50SMA are well-defined), with a mid-leg dip so pick_anchor_swing_low
    # has a real pivot. 95 bars keeps sma50_slope_pct non-None for the detector gate.
    n_up = 95
    for i in range(n_up):
        base = 100 + i * (40.0 / n_up)
        if i in (47, 48):
            base -= 4
        bars.append(mk(i, base - 0.5, base + 1.0, base - 1.0, base + 0.5, v=1500))
    # Pullback: 15 bars, descending zigzag from ~140. Lower-high pivots spaced ≥5
    # bars apart so each is a clean width-2 local max → a fittable trendline.
    pull_highs = [137, 138, 139, 138, 136,
                  135.5, 136, 137, 136, 134.5,
                  134, 134.5, 135, 134, 134.3]
    for j, hi in enumerate(pull_highs):
        bars.append(mk(n_up + j, hi - 0.4, hi, hi - 1.5, hi - 0.8, v=700))
    return bars


class TestAnchoredVWAP(unittest.TestCase):
    def test_vwap_between_extremes(self):
        bars = _uptrend_then_pullback()
        v = anchored_vwap(bars, 0)
        self.assertIsNotNone(v)
        lo = min(b.l for b in bars)
        hi = max(b.h for b in bars)
        self.assertTrue(lo < v < hi)

    def test_zero_volume_returns_none(self):
        bars = [mk(i, 100, 101, 99, 100, v=0) for i in range(10)]
        self.assertIsNone(anchored_vwap(bars, 0))

    def test_bad_index(self):
        bars = _uptrend_then_pullback()
        self.assertIsNone(anchored_vwap(bars, -1))
        self.assertIsNone(anchored_vwap(bars, len(bars)))

    def test_anchor_selectors(self):
        bars = _uptrend_then_pullback()
        lo_idx = pick_anchor_swing_low(bars)
        hi_idx = pick_anchor_swing_high(bars)
        self.assertIsNotNone(lo_idx)
        self.assertIsNotNone(hi_idx)
        # The swing low should sit early (start of leg), the high near the top.
        self.assertLess(lo_idx, hi_idx)


class TestEmaCloud(unittest.TestCase):
    def test_bullish_cloud_posture(self):
        closes = [100 + i for i in range(40)]   # strict uptrend
        c = ema_cloud(closes, 8, 21)
        self.assertIsNotNone(c)
        self.assertTrue(c.bullish)              # fast > slow in an uptrend
        self.assertGreaterEqual(c.top, c.bottom)

    def test_price_in_cloud(self):
        closes = [100 + i for i in range(40)]
        c = ema_cloud(closes, 8, 21, price=closes[-1])
        # last price is far above the trailing EMAs in a linear uptrend
        self.assertTrue(c.holding_above)

    def test_insufficient_data(self):
        self.assertIsNone(ema_cloud([100, 101, 102], 8, 21))


class TestPullbackTrendline(unittest.TestCase):
    def test_bullish_descending_highs_detected(self):
        bars = _uptrend_then_pullback()
        fit = detect_pullback_trendline(bars, "bullish", lookback=14)
        self.assertIsNotNone(fit)
        self.assertLess(fit.slope, 0)              # lower highs → descending line
        self.assertTrue(fit.pullback_shape_ok)

    def test_bullish_break_fires_when_close_clears_line(self):
        bars = _uptrend_then_pullback()
        # Force a decisive breakout on the last bar well above recent highs
        bars[-1] = mk(len(bars) - 1, 135, 142, 134.5, 141.5, v=2500)
        fit = detect_pullback_trendline(bars, "bullish", lookback=14)
        self.assertIsNotNone(fit)
        self.assertTrue(fit.broke)

    def test_no_break_while_coiling(self):
        bars = _uptrend_then_pullback()
        fit = detect_pullback_trendline(bars, "bullish", lookback=14)
        self.assertIsNotNone(fit)
        self.assertFalse(fit.broke)

    def test_insufficient_pivots(self):
        bars = [mk(i, 100, 101, 99, 100) for i in range(30)]   # flat, no pivots
        fit = detect_pullback_trendline(bars, "bullish", lookback=14)
        # Either None (no pivots) or a flat line that didn't break.
        if fit is not None:
            self.assertFalse(fit.broke)


class TestVolumeContraction(unittest.TestCase):
    def test_dryup_and_expansion(self):
        bars = _uptrend_then_pullback()
        # Make the final bar a high-volume breakout
        bars[-1] = mk(len(bars) - 1, 135, 138, 134.5, 137.8, v=3000)
        vp = volume_contraction(bars, base_window=8, baseline_window=20)
        self.assertIsNotNone(vp)
        self.assertTrue(vp.dried_up)        # base vol 700 < baseline 1500
        self.assertTrue(vp.expanded)        # last bar 3000 >> base avg

    def test_no_dryup_when_volume_flat(self):
        bars = [mk(i, 100, 101, 99, 100, v=1000) for i in range(50)]
        vp = volume_contraction(bars, base_window=8, baseline_window=20)
        self.assertIsNotNone(vp)
        self.assertFalse(vp.dried_up)

    def test_insufficient_bars(self):
        bars = [mk(i, 100, 101, 99, 100) for i in range(10)]
        self.assertIsNone(volume_contraction(bars, base_window=8, baseline_window=20))


class TestHorizontalLevels(unittest.TestCase):
    def test_clusters_repeated_pivots(self):
        # Oscillate between ~110 support and ~120 resistance repeatedly.
        bars = []
        i = 0
        for _ in range(6):
            for c in (120, 115, 110, 115):
                bars.append(mk(i, c, c + 1.5, c - 1.5, c)); i += 1
        levels = horizontal_levels(bars, lookback=60, width=1)
        self.assertTrue(len(levels) >= 1)
        # A strong shelf should sit near 110 or 120.
        self.assertTrue(any(abs(l - 110) < 4 or abs(l - 120) < 4 for l in levels))


class TestConfluenceAt(unittest.TestCase):
    def test_counts_converging_supports(self):
        bars = _uptrend_then_pullback()
        dc = compute_daily_chart(bars, "TEST")
        # Evaluate confluence at the current pullback close.
        price = dc.close
        res = confluence_at(dc, price, "bullish")
        # At minimum the aggregator runs and returns a structured result.
        self.assertEqual(res.direction, "bullish")
        self.assertGreaterEqual(res.count, 0)
        # Every reported factor must actually be within tolerance of price.
        for name, level, _ in res.factors:
            self.assertLessEqual(abs(price - level), res.tol + 1e-9)

    def test_far_price_has_no_confluence(self):
        bars = _uptrend_then_pullback()
        dc = compute_daily_chart(bars, "TEST")
        res = confluence_at(dc, dc.close * 5, "bullish")   # absurdly far
        self.assertEqual(res.count, 0)


def _downtrend_then_bearflag():
    """Mirror of the bullish fixture: a 95-bar decline 140→100 with a mid-leg
    bounce, then an ascending-lows bear flag coiling into the low-100s."""
    bars = []
    n_dn = 95
    for i in range(n_dn):
        base = 140 - i * (40.0 / n_dn)
        if i in (47, 48):
            base += 4
        bars.append(mk(i, base + 0.5, base + 1.0, base - 1.0, base - 0.5, v=1500))
    # Ascending higher-low pivots (bear flag) drifting up from ~101 to ~106
    flag_lows = [103, 102, 101, 102, 104,
                 104.5, 104, 103, 104, 105.5,
                 106, 105.5, 105, 106, 105.7]
    for j, lo in enumerate(flag_lows):
        bars.append(mk(n_dn + j, lo + 0.4, lo + 1.5, lo, lo + 0.8, v=700))
    return bars


class TestConfluenceBreakout(unittest.TestCase):
    def test_coil_fires_on_pullback(self):
        dc = compute_daily_chart(_uptrend_then_pullback(), "TEST")
        s = detect_confluence_breakout(dc)
        self.assertIsNotNone(s)
        self.assertEqual(s.setup_type, "confl_coil")
        self.assertEqual(s.direction, "bullish")
        self.assertGreaterEqual(s.confidence, 60)
        # Entry zone should sit at the trendline trigger, above the stop.
        self.assertGreater(s.entry_zone_low, s.stop)
        self.assertGreater(s.target_1, s.entry_zone_high)

    def test_break_fires_when_trendline_breaks(self):
        bars = _uptrend_then_pullback()
        bars[-1] = mk(len(bars) - 1, 135, 142, 134.5, 141.0, v=2600)
        dc = compute_daily_chart(bars, "TEST")
        s = detect_confluence_breakout(dc)
        self.assertIsNotNone(s)
        self.assertEqual(s.setup_type, "confl_break")
        self.assertEqual(s.direction, "bullish")
        # A break should out-confidence the coil (volume expansion + break bonus).
        self.assertGreater(s.confidence, 71)

    def test_no_setup_without_trend(self):
        # Flat chop — no trend gate passes, no setup.
        bars = [mk(i, 100, 101, 99, 100, v=1000) for i in range(120)]
        dc = compute_daily_chart(bars, "TEST")
        self.assertIsNone(detect_confluence_breakout(dc))

    def test_requires_confluence(self):
        # A trending series whose pullback lands nowhere near stacked supports
        # should not fire (confluence count < 2). A steep, gappy advance with no
        # basing leaves price far from its MAs.
        bars = [mk(i, 100 + i * 3, 100 + i * 3 + 2, 100 + i * 3 - 1,
                   100 + i * 3 + 1, v=1000) for i in range(120)]
        s = detect_confluence_breakout(bars and compute_daily_chart(bars, "TEST"))
        # Either no setup, or if one fires it must report ≥2 supports.
        if s is not None:
            self.assertTrue(any("supports converge" in r for r in s.rationale))

    def test_integration_via_aggregator(self):
        dc = compute_daily_chart(_uptrend_then_pullback(), "TEST")
        types = [x.setup_type for x in detect_swing_setups(dc)]
        self.assertIn("confl_coil", types)

    def test_bearish_flag_smoke(self):
        # Should not crash and, if it fires, be bearish & well-formed.
        dc = compute_daily_chart(_downtrend_then_bearflag(), "TEST")
        s = detect_confluence_breakout(dc)
        if s is not None:
            self.assertEqual(s.direction, "bearish")
            self.assertLess(s.target_1, s.stop)   # bearish: T1 below, stop above


if __name__ == "__main__":
    unittest.main()
