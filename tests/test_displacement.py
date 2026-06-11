"""Tests for the ICT displacement detector (lib/displacement.py).

Fabricated daily bar series exercise: FVG geometry, displacement vs sweep
discrimination, base/coiling/break state, invalidation, weekly resampling, and
the swing_setups integration that maps events → SwingSetups.
"""
import unittest
from datetime import datetime, timedelta

from lib.insightsentry import Bar
from lib.displacement import (
    detect, detect_displacement_events, resample_weekly,
    DAILY_CFG, _atr_series,
)
from lib.swing_setups import detect_displacement_setups
from lib.daily_chart import DailyChart


def mk(i, o, h, l, c, v=1000):
    return Bar(t=datetime(2024, 1, 1) + timedelta(days=i), o=o, h=h, l=l, c=c, v=v)


def _pre_bars(n=20):
    """Quiet oscillation ~100, swing high 100.6 / low 99.4, TR ~1.2."""
    return [mk(i, 100.0, 100.6, 99.4, 100.0) for i in range(n)]


def _bull_base(coiling=True):
    """20 pre bars, a bullish displacement at idx20 leaving an FVG, then a
    10-bar base. coiling=True → no breakout; False → last bar breaks out."""
    bars = _pre_bars(20)
    # idx20: bullish displacement, body ~4.8, closes well above swing high 100.6
    bars.append(mk(20, 100.2, 105.2, 100.0, 105.0))
    # idx21: reaction bar; its low 101.7 sets the FVG top (> prev high 100.6)
    bars.append(mk(21, 102.0, 102.5, 101.7, 102.3))
    # idx22..29: tight base ~103
    for i in range(22, 30):
        if i == 25:
            # FVG-tag wick: dips into the gap then closes back at the base
            bars.append(mk(i, 103.0, 103.2, 101.4, 103.0))
        else:
            bars.append(mk(i, 103.0, 103.3, 102.7, 103.0))
    # idx30: last bar
    if coiling:
        bars.append(mk(30, 103.0, 103.4, 102.8, 103.1))   # no breakout
    else:
        bars.append(mk(30, 103.2, 105.2, 103.1, 105.0))   # breaks prior base high
    return bars


def _bear_base(coiling=True):
    bars = _pre_bars(20)
    bars.append(mk(20, 100.0, 100.2, 94.8, 95.0))          # bearish displacement
    bars.append(mk(21, 98.0, 98.3, 97.5, 97.7))            # h 98.3 sets FVG bottom (< prev low 99.4)
    for i in range(22, 30):
        if i == 25:
            bars.append(mk(i, 97.0, 98.6, 96.8, 97.0))     # wick up into the gap (tag)
        else:
            bars.append(mk(i, 97.0, 97.3, 96.7, 97.0))
    if coiling:
        bars.append(mk(30, 97.0, 97.3, 96.6, 97.0))
    else:
        bars.append(mk(30, 96.8, 96.9, 94.8, 95.0))        # breaks prior base low
    return bars


class TestFVGAndDisplacement(unittest.TestCase):
    def test_bullish_coiling(self):
        ev = detect(_bull_base(coiling=True), DAILY_CFG)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.direction, "bullish")
        self.assertEqual(ev.state, "coiling")
        # FVG geometry: (prev high 100.6, reaction low 101.7)
        self.assertAlmostEqual(ev.fvg_bottom, 100.6, places=1)
        self.assertAlmostEqual(ev.fvg_top, 101.7, places=1)
        self.assertGreaterEqual(ev.fvg_tags, 1)
        self.assertEqual(ev.base_bars, 10)

    def test_bullish_break(self):
        ev = detect(_bull_base(coiling=False), DAILY_CFG)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.direction, "bullish")
        self.assertEqual(ev.state, "break")
        # Stop below the FVG, targets above entry
        self.assertLess(ev.stop, ev.fvg_bottom)
        self.assertGreater(ev.target_1, ev.entry)
        self.assertGreater(ev.target_2, ev.target_1)

    def test_bearish_coiling(self):
        ev = detect(_bear_base(coiling=True), DAILY_CFG)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.direction, "bearish")
        self.assertEqual(ev.state, "coiling")
        self.assertGreater(ev.stop, ev.fvg_top)
        self.assertLess(ev.target_1, ev.entry)

    def test_bearish_break(self):
        ev = detect(_bear_base(coiling=False), DAILY_CFG)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.direction, "bearish")
        self.assertEqual(ev.state, "break")

    def test_sweep_only_is_not_displacement(self):
        """Big wicks, small bodies, no FVG — a sweep, not displacement."""
        bars = _pre_bars(20)
        for i in range(20, 31):
            # large range but tiny body, alternating wick direction
            bars.append(mk(i, 100.0, 102.5, 97.5, 100.1))
        self.assertIsNone(detect(bars, DAILY_CFG))

    def test_no_fvg_no_event(self):
        """Strong displacement candle but the next bar fills the gap → no FVG."""
        bars = _pre_bars(20)
        bars.append(mk(20, 100.2, 105.2, 100.0, 105.0))    # displacement
        # idx21 low 100.0 ≤ prev high 100.6 → gap is filled, no bullish FVG
        bars.append(mk(21, 103.0, 104.0, 100.0, 103.0))
        for i in range(22, 31):
            bars.append(mk(i, 103.0, 103.3, 102.7, 103.0))
        ev = detect(bars, DAILY_CFG)
        # No FVG at idx20; nothing else qualifies either
        self.assertIsNone(ev)

    def test_invalidation_kills_setup(self):
        """A base bar closing decisively back through the FVG invalidates it."""
        bars = _bull_base(coiling=True)
        # Slam idx27 close well below the FVG bottom (100.6) − buffer
        bars[27] = mk(27, 103.0, 103.2, 98.0, 98.2)
        self.assertIsNone(detect(bars, DAILY_CFG))


class TestVolumeAndDemand(unittest.TestCase):
    def _bull_break_vol(self, disp_v=1500, base_v=600, break_v=2000, pre_v=1000):
        """Bullish break with controllable volume profile."""
        bars = [mk(i, 100.0, 100.6, 99.4, 100.0, v=pre_v) for i in range(20)]
        bars.append(mk(20, 100.2, 105.2, 100.0, 105.0, v=disp_v))   # displacement
        bars.append(mk(21, 102.0, 102.5, 101.7, 102.3, v=base_v))
        for i in range(22, 30):
            if i == 25:
                bars.append(mk(i, 103.0, 103.2, 101.4, 103.0, v=base_v))
            else:
                bars.append(mk(i, 103.0, 103.3, 102.7, 103.0, v=base_v))
        bars.append(mk(30, 103.2, 105.2, 103.1, 105.0, v=break_v))   # breakout
        return bars

    def test_thin_displacement_rejected(self):
        """A big-bodied candle on BELOW-average volume isn't institutional."""
        bars = self._bull_break_vol(disp_v=300, pre_v=1000)   # 0.3× baseline
        self.assertIsNone(detect(bars, DAILY_CFG))

    def test_weak_volume_breakout_rejected(self):
        """A breakout on collapsing volume is a likely fakeout — rejected."""
        bars = self._bull_break_vol(base_v=1000, break_v=300)  # 0.3× base vol
        self.assertIsNone(detect(bars, DAILY_CFG))

    def test_volume_confirmed_scores_higher(self):
        """Volume-confirmed displacement + dry-up + expansion beats a flat profile."""
        strong = detect(self._bull_break_vol(disp_v=1800, base_v=500, break_v=2200), DAILY_CFG)
        flat = detect(self._bull_break_vol(disp_v=1000, base_v=1000, break_v=1000), DAILY_CFG)
        self.assertIsNotNone(strong)
        self.assertIsNotNone(flat)
        self.assertGreater(strong.score, flat.score)
        self.assertGreater(strong.disp_vol_ratio, 1.3)
        self.assertLess(strong.base_vol_ratio, 0.85)
        self.assertGreater(strong.break_vol_ratio, 1.5)

    def test_event_carries_volume_fields(self):
        ev = detect(self._bull_break_vol(), DAILY_CFG)
        self.assertIsNotNone(ev)
        self.assertGreater(ev.disp_vol_ratio, 0)
        self.assertGreaterEqual(ev.shelf_tests, 0)


class TestResampleWeekly(unittest.TestCase):
    def test_groups_days_into_weeks(self):
        # 21 consecutive calendar days → 3-4 ISO weeks
        daily = [mk(i, 100 + i, 101 + i, 99 + i, 100.5 + i) for i in range(21)]
        weekly = resample_weekly(daily)
        self.assertGreaterEqual(len(weekly), 3)
        self.assertLessEqual(len(weekly), 4)
        # First weekly bar opens at the first day's open
        self.assertEqual(weekly[0].o, daily[0].o)
        # Weekly high ≥ any constituent daily high
        self.assertGreaterEqual(weekly[0].h, daily[0].h)

    def test_empty(self):
        self.assertEqual(resample_weekly([]), [])


class TestAtrSeries(unittest.TestCase):
    def test_atr_none_until_enough(self):
        bars = _pre_bars(20)
        atr = _atr_series(bars, 14)
        self.assertIsNone(atr[13])
        self.assertIsNotNone(atr[14])
        self.assertGreater(atr[19], 0)


class TestSwingSetupsIntegration(unittest.TestCase):
    def test_break_maps_to_swing_setup(self):
        dc = DailyChart(ticker="TEST", bars=_bull_base(coiling=False))
        setups = detect_displacement_setups(dc)
        self.assertTrue(setups)
        s = setups[0]
        self.assertEqual(s.setup_type, "disp_break_d")
        self.assertEqual(s.direction, "bullish")
        self.assertIsNotNone(s.entry_zone_low)
        self.assertIsNotNone(s.stop)
        self.assertIsNotNone(s.target_1)
        self.assertGreater(s.confidence, 50)

    def test_coiling_maps_to_swing_setup(self):
        dc = DailyChart(ticker="TEST", bars=_bull_base(coiling=True))
        setups = detect_displacement_setups(dc)
        self.assertTrue(setups)
        self.assertEqual(setups[0].setup_type, "disp_coil_d")

    def test_no_bars_no_setup(self):
        dc = DailyChart(ticker="TEST", bars=[])
        self.assertEqual(detect_displacement_setups(dc), [])


if __name__ == "__main__":
    unittest.main()
