"""Tests for the Edge Gate — the expectancy governor.

Verifies the core discipline: WIN RATE != EDGE. A high-win-rate /
negative-expectancy signal (flip_proximity-like) must be SUPPRESSED; a
positive-expectancy signal with a real sample (pin_magnet-like) must be PROVEN;
small samples and unmeasured signals must be WATCH (not condemned).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

# Isolate from the real DB even though these tests only exercise pure functions
# (_grade_row / _expectancy_score take dicts and touch no DB). Belt-and-suspenders.
import tempfile
import lib.config as config
import lib.snapshots as snapshots
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
config.DB_PATH = Path(_tmp.name)
snapshots.DB_PATH = Path(_tmp.name)

from lib.edge_gate import _grade_row, _expectancy_score  # noqa: E402


def _row(n, win_rate, win_lb, ratio, mfe, mae):
    return {
        "n": n, "win_rate": win_rate, "win_rate_lb": win_lb,
        "mfe_mae_ratio": ratio, "avg_mfe": mfe, "avg_mae": mae,
    }


class TestGradeRow(unittest.TestCase):

    def test_pin_magnet_bearish_is_proven(self):
        # Real pin_magnet bearish: n=59, win 85%, lb 73%, ratio 1.15
        g = _grade_row(_row(59, 0.85, 0.73, 1.15, 0.52, -0.45))
        self.assertEqual(g.grade, "PROVEN")
        self.assertTrue(g.actionable)

    def test_flip_proximity_high_win_low_ratio_is_suppressed(self):
        # The trap: 89% win but ratio 0.42 (wins pennies, loses nickels)
        g = _grade_row(_row(213, 0.89, 0.84, 0.42, 0.23, -0.55))
        self.assertEqual(g.grade, "SUPPRESSED")
        self.assertFalse(g.actionable)

    def test_pin_magnet_bullish_negative_expectancy_suppressed(self):
        g = _grade_row(_row(106, 0.59, 0.50, 0.53, 0.53, -0.98))
        self.assertEqual(g.grade, "SUPPRESSED")

    def test_small_sample_is_watch(self):
        # Great-looking but tiny sample → not yet trustable
        g = _grade_row(_row(4, 1.0, 0.51, 2.0, 1.0, -0.5))
        self.assertEqual(g.grade, "WATCH")
        self.assertFalse(g.actionable)

    def test_unmeasured_excursion_is_watch_not_suppressed(self):
        # wall_rejection-like: MFE=MAE=0 (tracking gap). Must NOT be condemned.
        g = _grade_row(_row(26, 1.0, 0.87, 0.0, 0.0, 0.0))
        self.assertEqual(g.grade, "WATCH")
        self.assertIn("unmeasured", g.reason.lower())

    def test_borderline_ratio_just_below_proven_is_watch(self):
        # n=30, good win, ratio 1.05 (below 1.1 PROVEN bar but above 1.0 suppress bar)
        g = _grade_row(_row(30, 0.6, 0.52, 1.05, 0.4, -0.38))
        self.assertEqual(g.grade, "WATCH")

    def test_proven_needs_sample_ratio_and_expectancy(self):
        # ratio fine, expectancy fine, but n too small → WATCH
        g = _grade_row(_row(20, 0.7, 0.55, 1.5, 0.6, -0.4))
        self.assertEqual(g.grade, "WATCH")
        # n fine, ratio fine, but expectancy too low (win_lb 0.30 × 1.5 = 0.45 < 0.55) → WATCH
        g2 = _grade_row(_row(50, 0.40, 0.30, 1.5, 0.6, -0.4))
        self.assertNotEqual(g2.grade, "PROVEN")

    def test_real_pin_magnet_bearish_moderate_win_high_ratio_is_proven(self):
        # The rebuilt-data case: 62% win, win_lb 48%, MFE:MAE 1.24, n=48.
        # Expectancy 0.48×1.24=0.60 ≥ 0.55 → PROVEN despite sub-50% win floor.
        g = _grade_row(_row(48, 0.62, 0.48, 1.24, 0.529, -0.428))
        self.assertEqual(g.grade, "PROVEN")

    def test_high_win_low_ratio_still_suppressed(self):
        # flip_proximity rebuilt: 68% win but MFE:MAE 0.90 → SUPPRESSED
        g = _grade_row(_row(34, 0.68, 0.51, 0.90, 0.585, -0.653))
        self.assertEqual(g.grade, "SUPPRESSED")


class TestExpectancyScore(unittest.TestCase):
    def test_higher_ratio_higher_score(self):
        low = _expectancy_score(0.6, 0.5)
        high = _expectancy_score(0.6, 2.0)
        self.assertGreater(high, low)

    def test_ratio_capped(self):
        # ratio capped at 3.0 so one outlier doesn't dominate
        self.assertEqual(_expectancy_score(1.0, 10.0), 3.0)

    def test_none_ratio_uses_default(self):
        s = _expectancy_score(0.8, None)
        self.assertAlmostEqual(s, 0.8 * 0.5)


class TestGatePrioritizesExpectancyOverWinRate(unittest.TestCase):
    """The whole point: a 60%-win positive-expectancy signal should outrank a
    89%-win negative-expectancy one."""
    def test_expectancy_ordering(self):
        good = _grade_row(_row(60, 0.60, 0.52, 1.5, 0.6, -0.4))   # PROVEN
        trap = _grade_row(_row(213, 0.89, 0.84, 0.42, 0.23, -0.55))  # SUPPRESSED
        self.assertEqual(good.grade, "PROVEN")
        self.assertEqual(trap.grade, "SUPPRESSED")
        # And even by raw expectancy score, the "good" one wins despite lower win rate
        self.assertGreater(good.expectancy, trap.expectancy)


if __name__ == "__main__":
    unittest.main(verbosity=2)
