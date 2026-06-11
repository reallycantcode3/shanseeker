"""Tests for the intraday return-to-50% displacement detector."""
import unittest
from datetime import datetime, timedelta

from lib.insightsentry import Bar
from lib.displacement import (
    _detect_intraday_disp, detect_intraday_displacement,
    resample_to_15m, CFG_15M, CFG_1H, IntradayDispConfig,
)


def mk(i, o, h, l, c, v=1000, base_time=None):
    bt = base_time or datetime(2024, 1, 1, 9, 30)
    return Bar(t=bt + timedelta(minutes=15 * i), o=o, h=h, l=l, c=c, v=v)


def _quiet_pre(n=50, base=100.0, body=0.2, wick=0.4, v=1000):
    """Quiet 15m bars oscillating around `base`."""
    out = []
    for i in range(n):
        o = base
        c = base + (body if i % 2 == 0 else -body)
        h = max(o, c) + wick
        l = min(o, c) - wick
        out.append(mk(i, o, h, l, c, v=v))
    return out


def _bull_displacement_then_drift(n_post=2, current_spot=None, vol=1800):
    """30 quiet bars, then a bullish 4.0x displacement at idx30, then n_post bars
    drifting; the last bar's close == current_spot if given."""
    bars = _quiet_pre(50)  # body ~0.2, avg body ~0.2
    # bullish displacement: body 0.8 vs avg ~0.2 = 4x; closes through swing high
    bars.append(mk(50, 100.0, 101.0, 99.9, 100.8, v=vol))
    for i in range(1, n_post + 1):
        last_c = bars[-1].c
        drift = current_spot if (i == n_post and current_spot is not None) else last_c
        bars.append(mk(50 + i, last_c, last_c + 0.3, last_c - 0.3, drift))
    return bars


class TestIntradayDetector(unittest.TestCase):
    def test_state_detected_when_spot_far_from_50pct(self):
        # Displacement zone 99.9-101.0, 50% = 100.45.
        # Drift to 101.0 (well above 50%).
        bars = _bull_displacement_then_drift(n_post=2, current_spot=101.0)
        ev = _detect_intraday_disp(bars, CFG_15M)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.direction, "bullish")
        self.assertEqual(ev.state, "detected")
        self.assertAlmostEqual(ev.fifty_pct, 100.45, places=2)
        self.assertGreaterEqual(ev.body_mult, 2.5)
        self.assertGreater(ev.disp_vol_ratio, 1.3)

    def test_state_approaching_when_spot_near_50pct(self):
        # 50% = 100.45. Bring spot to ~100.65 (~0.20% above 50%).
        bars = _bull_displacement_then_drift(n_post=2, current_spot=100.65)
        ev = _detect_intraday_disp(bars, CFG_15M)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.state, "approaching")

    def test_state_triggered_when_spot_tags_50pct(self):
        # Spot pulls back to 100.40 (at/below 50% = 100.45).
        bars = _bull_displacement_then_drift(n_post=2, current_spot=100.40)
        ev = _detect_intraday_disp(bars, CFG_15M)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.state, "triggered")
        # Entry at 50%, stop below zone, T1 above entry
        self.assertAlmostEqual(ev.entry, ev.fifty_pct, places=2)
        self.assertLess(ev.stop, ev.zone_bottom)
        self.assertGreater(ev.target_1, ev.entry)

    def test_invalidated_when_spot_far_below_zone(self):
        # Bullish displacement but spot has crashed under the zone.
        bars = _bull_displacement_then_drift(n_post=2, current_spot=98.0)
        ev = _detect_intraday_disp(bars, CFG_15M)
        self.assertIsNone(ev)

    def test_volume_gate_rejects_thin_displacement(self):
        bars = _quiet_pre(50, v=2000)
        bars.append(mk(50, 100.0, 101.0, 99.9, 100.8, v=1000))   # vol 0.5x
        for i in range(1, 3):
            bars.append(mk(50 + i, 100.7, 101.0, 100.5, 100.65))
        ev = _detect_intraday_disp(bars, CFG_15M)
        self.assertIsNone(ev)

    def test_body_multiple_gate_rejects_small_candle(self):
        bars = _quiet_pre(50)
        bars.append(mk(50, 100.0, 100.5, 99.9, 100.4, v=1800))
        for i in range(1, 3):
            bars.append(mk(50 + i, 100.3, 100.4, 100.2, 100.3))
        ev = _detect_intraday_disp(bars, CFG_15M)
        self.assertIsNone(ev)

    def test_bias_filter_blocks_wrong_direction(self):
        bars = _bull_displacement_then_drift(n_post=2, current_spot=100.65)
        # Pass bearish bias — should reject bullish setup
        ev = _detect_intraday_disp(bars, CFG_15M, bias_direction="bearish")
        self.assertIsNone(ev)
        # Bullish bias — should still find it
        ev = _detect_intraday_disp(bars, CFG_15M, bias_direction="bullish")
        self.assertIsNotNone(ev)


class TestBearishMirror(unittest.TestCase):
    def _bear_displacement(self, current_spot):
        bars = _quiet_pre(50)
        # bearish 4x body breaking the swing low (99.6)
        bars.append(mk(50, 100.0, 100.1, 99.0, 99.2, v=1800))
        for i in range(1, 3):
            last_c = bars[-1].c
            drift = current_spot if i == 2 else last_c
            bars.append(mk(50 + i, last_c, last_c + 0.3, last_c - 0.3, drift))
        return bars

    def test_bearish_detected_state(self):
        # Zone 99.0-100.1, 50% = 99.55. Spot drifts to 99.0 (well below).
        bars = self._bear_displacement(current_spot=99.0)
        ev = _detect_intraday_disp(bars, CFG_15M)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.direction, "bearish")
        self.assertEqual(ev.state, "detected")

    def test_bearish_triggered_when_rallies_to_50(self):
        # Spot rallies to 99.6 (>= 50% level 99.55)
        bars = self._bear_displacement(current_spot=99.6)
        ev = _detect_intraday_disp(bars, CFG_15M)
        self.assertIsNotNone(ev)
        self.assertEqual(ev.state, "triggered")
        self.assertLess(ev.target_1, ev.entry)   # bearish target is below entry
        self.assertGreater(ev.stop, ev.zone_top)


class TestResample15m(unittest.TestCase):
    def test_groups_three_5m_into_one_15m(self):
        # 9 5m bars -> 3 15m bars
        m5 = []
        for i in range(9):
            t = datetime(2024, 1, 1, 9, 30) + timedelta(minutes=5 * i)
            m5.append(Bar(t=t, o=100 + i, h=101 + i, l=99 + i, c=100.5 + i, v=100))
        m15 = resample_to_15m(m5)
        self.assertEqual(len(m15), 3)
        # First 15m bar combines bars 0-2: open=o[0], close=c[2], v=sum
        self.assertEqual(m15[0].o, m5[0].o)
        self.assertEqual(m15[0].c, m5[2].c)
        self.assertEqual(m15[0].v, sum(b.v for b in m5[:3]))


class TestAggregator(unittest.TestCase):
    def test_returns_15m_event_with_1h_bias_alignment(self):
        # 15m: bull displacement, spot approaching 50%
        m15 = _bull_displacement_then_drift(n_post=2, current_spot=100.65)
        # 1H bias bars (CFG_1H needs ~40 bars before displacement)
        h1 = _quiet_pre(40, base=100.0, body=0.3)
        h1.append(mk(40, 100.0, 101.5, 99.9, 101.3, v=2000))
        h1.append(mk(41, 101.3, 101.5, 101.0, 101.2))
        h1.append(mk(42, 101.2, 101.3, 101.0, 101.1))
        events = detect_intraday_displacement(m15, h1)
        # Should return at least the 15m event
        self.assertTrue(any(e.timeframe == "15m" for e in events))
        ev_15 = next(e for e in events if e.timeframe == "15m")
        self.assertEqual(ev_15.direction, "bullish")

    def test_empty_inputs(self):
        self.assertEqual(detect_intraday_displacement([]), [])


if __name__ == "__main__":
    unittest.main()
