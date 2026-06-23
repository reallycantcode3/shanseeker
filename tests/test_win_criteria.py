"""Tests for the canonical playable-win criterion (lib/win_criteria.py).

The contract:
  WIN  = trusted premium peaked >= +20% AND price did not go adverse first.
  LOSS = trusted premium fell short, OR adverse-first (would have been stopped).
  None = no trusted premium stamped (ungraded; never counted as a loss).
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from lib.win_criteria import (  # noqa: E402
    win_status, peak_premium_gain, adverse_first, is_graded, WIN_THRESHOLD,
)


def _row(af=1.0, pk=1.30, src="yf", ft_session="favorable",
         stop_session=0, ft=None, stop=None):
    return {
        "option_premium_at_fire": af,
        "option_premium_peak": pk,
        "option_premium_source": src,
        "first_touch_session": ft_session,
        "would_stop_out_session": stop_session,
        "first_touch": ft,
        "would_stop_out": stop,
    }


class TestPeakGain(unittest.TestCase):
    def test_gain_computed(self):
        self.assertAlmostEqual(peak_premium_gain(_row(af=1.0, pk=1.30)), 0.30)

    def test_bs_source_is_ungraded(self):
        self.assertIsNone(peak_premium_gain(_row(src="bs")))

    def test_missing_source_is_ungraded(self):
        self.assertIsNone(peak_premium_gain(_row(src=None)))

    def test_yf_alt_is_trusted(self):
        self.assertAlmostEqual(peak_premium_gain(_row(src="yf_alt", pk=1.5)), 0.50)

    def test_zero_entry_is_ungraded(self):
        self.assertIsNone(peak_premium_gain(_row(af=0.0)))

    def test_non_numeric_is_ungraded(self):
        self.assertIsNone(peak_premium_gain(_row(pk=None)))


class TestWinStatus(unittest.TestCase):
    def test_clean_win(self):
        # +30% peak, favorable first → win
        self.assertIs(win_status(_row(af=1.0, pk=1.30)), True)

    def test_just_below_threshold_is_loss(self):
        self.assertIs(win_status(_row(af=1.0, pk=1.19)), False)

    def test_exactly_threshold_is_win(self):
        self.assertIs(win_status(_row(af=1.0, pk=1.0 + WIN_THRESHOLD)), True)

    def test_adverse_first_is_loss_even_if_peak_big(self):
        # +50% peak but adverse-first → unplayable, counts as loss
        self.assertIs(win_status(_row(af=1.0, pk=1.50, ft_session="adverse")), False)

    def test_would_stop_out_session_is_loss(self):
        self.assertIs(win_status(_row(af=1.0, pk=1.50, ft_session="flat",
                                      stop_session=1)), False)

    def test_flat_first_touch_is_playable(self):
        # flat (chop, no adverse touch) + big peak → still a win
        self.assertIs(win_status(_row(af=1.0, pk=1.40, ft_session="flat")), True)

    def test_ungraded_when_no_premium(self):
        self.assertIsNone(win_status(_row(src="bs")))

    def test_session_fallback_to_full_window(self):
        # session fields absent → use full-window first_touch=adverse
        r = _row(af=1.0, pk=1.40, ft_session=None, stop_session=None,
                 ft="adverse", stop=None)
        self.assertIs(win_status(r), False)

    def test_session_takes_priority_over_full_window(self):
        # session favorable wins even though full-window says adverse
        r = _row(af=1.0, pk=1.40, ft_session="favorable", stop_session=0,
                 ft="adverse", stop=1)
        self.assertIs(win_status(r), True)


class TestIsGraded(unittest.TestCase):
    def test_graded_with_yf(self):
        self.assertTrue(is_graded(_row()))

    def test_not_graded_with_bs(self):
        self.assertFalse(is_graded(_row(src="bs")))


if __name__ == "__main__":
    unittest.main()
