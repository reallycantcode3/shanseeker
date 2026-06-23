"""Tests for the two scorecards (Phase 3): signal-quality + management-quality.

Signal-quality counts wins/graded/ungraded correctly and never scores an
ungraded (bs-source) row as a loss. Management-quality excludes NULL-capture
rows from the average but counts them in n_closed, and excludes shadows.
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import lib.config as config  # noqa: E402
import lib.snapshots as snapshots  # noqa: E402


def _alert(c, **over):
    now = time.time()
    cols = dict(
        fired_at=now, ticker="SPY", setup_type="failed_break", direction="bullish",
        horizon="0dte", confidence=90, entry_spot=500.0, status="hit_target",
        option_premium_at_fire=1.0, option_premium_peak=1.3,
        option_premium_source="yf", first_touch_session="favorable",
    )
    cols.update(over)
    keys = ",".join(cols)
    qs = ",".join("?" for _ in cols)
    c.execute(f"INSERT INTO alerts_log ({keys}) VALUES ({qs})", tuple(cols.values()))


def _position(c, **over):
    now = time.time()
    cols = dict(
        opened_at=now, closed_at=now, trigger_source="setup_high_conf",
        underlying="SPY", is_call=1, strike=500.0, direction="bullish",
        entry_premium=1.0, contracts=2.0, cost_basis=200.0, target_1_premium=1.5,
        target_2_premium=2.0, stop_premium=0.55, realistic_t1=1.2, realistic_t2=1.8,
        status="closed_t2", realized_pnl=90.0, total_capture_ratio=0.75, is_shadow=0,
    )
    cols.update(over)
    keys = ",".join(cols)
    qs = ",".join("?" for _ in cols)
    c.execute(f"INSERT INTO paper_positions ({keys}) VALUES ({qs})", tuple(cols.values()))


class TestScorecards(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        self.path = Path(self._tmp.name)
        self._prev = (config.DB_PATH, snapshots.DB_PATH)
        config.DB_PATH = snapshots.DB_PATH = self.path
        snapshots._INIT_DONE.discard(self.path)
        snapshots.init_db(self.path)
        import lib.edge_report as er
        self.er = er

    def tearDown(self):
        config.DB_PATH, snapshots.DB_PATH = self._prev
        snapshots._INIT_DONE.discard(self.path)
        try:
            self.path.unlink()
        except OSError:
            pass

    def test_signal_quality(self):
        with snapshots.connect() as c:
            _alert(c, option_premium_peak=1.3)                     # +30% win
            _alert(c, option_premium_peak=1.1)                     # +10% loss
            _alert(c, option_premium_peak=1.5, first_touch_session="adverse")  # adverse-first loss
            _alert(c, option_premium_source="bs")                  # ungraded
            c.commit()
        rep = self.er.signal_quality_report()["overall"]
        self.assertEqual(rep["n_total"], 4)
        self.assertEqual(rep["n_graded"], 3)        # bs excluded
        self.assertEqual(rep["n_ungraded"], 1)
        self.assertAlmostEqual(rep["playable_win_pct"], 100 / 3, places=1)  # 1 of 3

    def test_management_quality_excludes_null_capture_and_shadows(self):
        with snapshots.connect() as c:
            _position(c, realized_pnl=90.0, total_capture_ratio=0.75)        # win, graded
            _position(c, realized_pnl=-50.0, total_capture_ratio=None,
                      status="closed_sl")                                    # loss, capture NULL
            _position(c, realized_pnl=20.0, total_capture_ratio=0.4)         # win, graded
            _position(c, realized_pnl=999.0, total_capture_ratio=0.9,
                      is_shadow=1)                                           # shadow EXCLUDED
            c.commit()
        rep = self.er.management_quality_report()["overall"]
        self.assertEqual(rep["n_closed"], 3)                # shadow excluded
        self.assertAlmostEqual(rep["win_rate"], 200 / 3, places=1)  # 2 of 3
        self.assertEqual(rep["n_capture_graded"], 2)        # NULL excluded
        self.assertAlmostEqual(rep["avg_capture_pct"], (0.75 + 0.4) / 2 * 100)


if __name__ == "__main__":
    unittest.main()
