"""Tests for CALIBRATION_MODE (legacy vs honest) in confidence_calibration.

honest mode disables the anti-correlated offset stack (calibrated == raw,
clamped) while keeping the wall_rejection-vs-trend safety cap. legacy mode is
unchanged.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import lib.confidence_calibration as cc  # noqa: E402


class TestLegacyMode(unittest.TestCase):
    def setUp(self):
        self._prev = cc.CALIBRATION_MODE
        cc.CALIBRATION_MODE = "legacy"

    def tearDown(self):
        cc.CALIBRATION_MODE = self._prev

    def test_offsets_applied(self):
        ts = 1.7e9  # fixed timestamp -> deterministic hour
        expected = (80
                    + cc.SETUP_OFFSET[("pin_magnet", "bearish")]
                    + cc.TICKER_OFFSET["NVDA"]
                    + cc.HOUR_OFFSET.get(cc._hour_et(ts), 0))
        cal, bd = cc.calibrate(80, "pin_magnet", "bearish", "NVDA", ts=ts)
        self.assertEqual(cal, max(0, min(100, expected)))
        self.assertEqual(bd["mode"], "legacy")
        self.assertNotEqual(bd["ticker_offset"], 0)  # NVDA boost present

    def test_tsla_penalty_present(self):
        cal, bd = cc.calibrate(90, "pin_magnet", "bullish", "TSLA", ts=1.7e9)
        self.assertEqual(bd["ticker_offset"], -20)


class TestHonestMode(unittest.TestCase):
    def setUp(self):
        self._prev = cc.CALIBRATION_MODE
        cc.CALIBRATION_MODE = "honest"

    def tearDown(self):
        cc.CALIBRATION_MODE = self._prev

    def test_offsets_disabled_equals_raw(self):
        # NVDA + pin_magnet bearish would get +15 in legacy; honest -> raw.
        cal, bd = cc.calibrate(80, "pin_magnet", "bearish", "NVDA", ts=1.7e9)
        self.assertEqual(cal, 80)
        self.assertEqual(bd["mode"], "honest")
        self.assertEqual(bd["ticker_offset"], 0)
        self.assertEqual(bd["setup_offset"], 0)
        self.assertEqual(bd["hour_offset"], 0)

    def test_tsla_penalty_disabled(self):
        # The -20 TSLA penalty must NOT apply in honest mode.
        cal, bd = cc.calibrate(90, "pin_magnet", "bullish", "TSLA", ts=1.7e9)
        self.assertEqual(cal, 90)
        self.assertEqual(bd["ticker_offset"], 0)

    def test_clamped(self):
        cal, _ = cc.calibrate(140, "pin_magnet", "bearish", "NVDA", ts=1.7e9)
        self.assertEqual(cal, 100)

    def test_wall_rejection_cap_still_applies(self):
        # Safety cap is a risk control, not an offset — must survive honest mode.
        cal, bd = cc.calibrate(99, "wall_rejection", "bullish", "NVDA",
                               ts=1.7e9, trend_direction="bearish")
        self.assertEqual(cal, cc.WALL_VS_TREND_CAP)   # A8: 80, below the fire bar
        self.assertTrue(bd["wall_cap_applied"])


class TestNoteHonest(unittest.TestCase):
    def test_note_shows_no_adjustments(self):
        prev = cc.CALIBRATION_MODE
        cc.CALIBRATION_MODE = "honest"
        try:
            _, bd = cc.calibrate(88, "pin_magnet", "bearish", "NVDA", ts=1.7e9)
            self.assertIn("no calibration adjustments", cc.calibration_note(bd))
        finally:
            cc.CALIBRATION_MODE = prev


if __name__ == "__main__":
    unittest.main()
