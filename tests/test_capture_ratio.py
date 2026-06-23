"""Tests for management-quality capture ratio (Phase 2).

Covers the pure ideal/capture math (incl. the tiny-ideal NULL guard) and that a
full close stamps the capture columns on the position.
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from lib.management_quality import (  # noqa: E402
    compute_ideal_outcome, capture_ratios, CAPTURE_MIN_IDEAL_USD,
)


class TestIdealMath(unittest.TestCase):
    def test_clean_t1_runner(self):
        ideal = compute_ideal_outcome(entry=1.0, realistic_t1=1.2,
                                      realistic_t2=1.8, contracts=2, peak=2.0)
        self.assertAlmostEqual(ideal["ideal_base_hit_pnl"], 20.0)   # (1.2-1.0)*1*100
        self.assertAlmostEqual(ideal["ideal_runner_pnl"], 100.0)    # (2.0-1.0)*1*100
        self.assertAlmostEqual(ideal["ideal_outcome_pnl"], 120.0)
        caps = capture_ratios(90.0, ideal)                          # realized 90
        self.assertAlmostEqual(caps["total_capture_ratio"], 0.75)

    def test_breakeven_after_t1(self):
        ideal = compute_ideal_outcome(entry=1.0, realistic_t1=1.2,
                                      realistic_t2=1.8, contracts=2, peak=1.3)
        self.assertAlmostEqual(ideal["ideal_outcome_pnl"], 50.0)    # 20 + (1.3-1.0)*1*100
        caps = capture_ratios(20.0, ideal)                          # banked T1 only
        self.assertAlmostEqual(caps["total_capture_ratio"], 0.4)

    def test_pre_t1_tiny_ideal_is_none(self):
        # peak never reached T1 and barely moved → ideal < $10 → excluded
        ideal = compute_ideal_outcome(entry=1.0, realistic_t1=1.2,
                                      realistic_t2=1.8, contracts=2, peak=1.04)
        self.assertLess(ideal["ideal_outcome_pnl"], CAPTURE_MIN_IDEAL_USD)
        caps = capture_ratios(-90.0, ideal)
        self.assertIsNone(caps["total_capture_ratio"])
        self.assertIsNone(caps["base_hit_captured_pct"])

    def test_peak_floored_at_entry(self):
        ideal = compute_ideal_outcome(entry=1.0, realistic_t1=1.2,
                                      realistic_t2=1.8, contracts=2, peak=0.5)
        self.assertEqual(ideal["ideal_outcome_pnl"], 0.0)           # peak floored to entry


class TestCloseStampsCapture(unittest.TestCase):
    def setUp(self):
        import lib.config as config
        import lib.snapshots as snapshots
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        self.path = Path(self._tmp.name)
        self._prev = (config.DB_PATH, snapshots.DB_PATH)
        config.DB_PATH = snapshots.DB_PATH = self.path
        snapshots._INIT_DONE.discard(self.path)
        snapshots.init_db(self.path)
        self.config, self.snapshots = config, snapshots

    def tearDown(self):
        self.config.DB_PATH, self.snapshots.DB_PATH = self._prev
        self.snapshots._INIT_DONE.discard(self.path)
        try:
            self.path.unlink()
        except OSError:
            pass

    def test_full_close_stamps_capture_columns(self):
        import lib.paper_trader as pt
        now = time.time()
        with self.snapshots.connect() as c:
            cur = c.execute(
                """INSERT INTO paper_positions
                   (opened_at, trigger_source, underlying, is_call, strike, direction,
                    entry_premium, contracts, cost_basis, target_1_premium,
                    target_2_premium, stop_premium, realistic_t1, realistic_t2,
                    status, peak_premium, is_shadow)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)""",
                (now, "setup_shadow", "SPY", 1, 500.0, "bullish",
                 1.0, 2.0, 200.0, 1.5, 2.0, 0.55, 1.2, 1.8, "open", 2.0))
            c.commit()
            pid = cur.lastrowid
            row = c.execute("SELECT * FROM paper_positions WHERE id=?", (pid,)).fetchone()
            pt._close_position_full(c, row, 1.7, "closed_t2", now,
                                    action_type="T2_close", peak=2.0)
            out = c.execute(
                "SELECT ideal_outcome_pnl, total_capture_ratio, exit_reason, final_premium "
                "FROM paper_positions WHERE id=?", (pid,)).fetchone()
        self.assertAlmostEqual(out["ideal_outcome_pnl"], 120.0)
        self.assertIsNotNone(out["total_capture_ratio"])
        self.assertEqual(out["exit_reason"], "T2_close")
        self.assertAlmostEqual(out["final_premium"], 1.7)


if __name__ == "__main__":
    unittest.main()
