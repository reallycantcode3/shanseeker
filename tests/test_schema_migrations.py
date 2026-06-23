"""Tests for the rich-record schema migration (Phase 0).

Verifies the additive migration: paper_positions gains the entry-context +
capture-ratio columns, the paper_management_actions table + its index exist,
and running init_db twice is idempotent (no error, no dupes).
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import lib.config as config  # noqa: E402
import lib.snapshots as snapshots  # noqa: E402

RICH_COLS = {
    "alert_id", "iv_regime_at_fire", "gex_sign_at_fire", "vanna_posture_at_fire",
    "vanna_net_vex_at_fire", "raw_confidence", "calibrated_confidence",
    "calibration_note", "calibration_mode_at_fire", "ideal_base_hit_pnl",
    "ideal_runner_pnl", "ideal_outcome_pnl", "base_hit_captured_pct",
    "total_capture_ratio", "exit_reason", "final_premium", "last_quote_at",
}
MGMT_COLS = {
    "id", "position_id", "action_at", "action_type", "trigger_reason",
    "live_premium", "effective_stop", "peak_premium_at_action", "fill_price",
    "contracts_affected", "status_before", "status_after",
    "realized_pnl_increment", "notes",
}


class TestSchemaMigration(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        self.path = Path(self._tmp.name)
        self._prev_cfg, self._prev_snap = config.DB_PATH, snapshots.DB_PATH
        config.DB_PATH = self.path
        snapshots.DB_PATH = self.path
        snapshots._INIT_DONE.discard(self.path)

    def tearDown(self):
        config.DB_PATH, snapshots.DB_PATH = self._prev_cfg, self._prev_snap
        snapshots._INIT_DONE.discard(self.path)
        try:
            self.path.unlink()
        except OSError:
            pass

    def _cols(self, conn, table):
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def test_paper_positions_has_rich_cols(self):
        snapshots.init_db(self.path)
        import sqlite3
        with sqlite3.connect(self.path) as c:
            cols = self._cols(c, "paper_positions")
        missing = RICH_COLS - cols
        self.assertFalse(missing, f"missing rich columns: {missing}")

    def test_management_actions_table_and_index(self):
        snapshots.init_db(self.path)
        import sqlite3
        with sqlite3.connect(self.path) as c:
            cols = self._cols(c, "paper_management_actions")
            self.assertEqual(MGMT_COLS, cols)
            idx = {r[0] for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
            self.assertIn("idx_mgmt_position_action", idx)

    def test_alerts_log_has_ai_vet_cols(self):
        snapshots.init_db(self.path)
        import sqlite3
        with sqlite3.connect(self.path) as c:
            cols = self._cols(c, "alerts_log")
        for col in ("ai_verdict", "ai_confidence", "ai_reason", "ai_checked_at"):
            self.assertIn(col, cols)

    def test_idempotent(self):
        snapshots.init_db(self.path)
        snapshots.init_db(self.path)  # must not raise
        import sqlite3
        with sqlite3.connect(self.path) as c:
            # no duplicate columns, table still single
            cols = list(c.execute("PRAGMA table_info(paper_positions)").fetchall())
            names = [r[1] for r in cols]
            self.assertEqual(len(names), len(set(names)), "duplicate columns after re-init")


if __name__ == "__main__":
    unittest.main()
