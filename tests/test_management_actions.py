"""Tests for the management-action audit log (Phase 1).

Verifies that the close funnel (_close_position_partial / _close_position_full)
writes correct paper_management_actions rows, that record_management_action is
best-effort (never raises), and that realized increments are captured.
Uses is_shadow=1 positions so no account/notify/autolink side effects fire.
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


def _seed_position(c, **over):
    now = time.time()
    cols = dict(
        opened_at=now, trigger_source="setup_shadow", trigger_ref="0",
        underlying="SPY", is_call=1, strike=500.0, direction="bullish",
        entry_premium=1.0, contracts=2.0, cost_basis=200.0,
        target_1_premium=1.5, target_2_premium=2.0, stop_premium=0.55,
        realistic_t1=1.2, realistic_t2=1.8, status="open",
        peak_premium=1.3, is_shadow=1,
    )
    cols.update(over)
    keys = ",".join(cols)
    qs = ",".join("?" for _ in cols)
    cur = c.execute(f"INSERT INTO paper_positions ({keys}) VALUES ({qs})",
                    tuple(cols.values()))
    c.commit()
    return cur.lastrowid


class TestManagementActions(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        self.path = Path(self._tmp.name)
        self._prev = (config.DB_PATH, snapshots.DB_PATH)
        config.DB_PATH = snapshots.DB_PATH = self.path
        snapshots._INIT_DONE.discard(self.path)
        snapshots.init_db(self.path)
        # import after DB_PATH patched so module-level connects (if any) are safe
        import lib.paper_trader as pt
        self.pt = pt

    def tearDown(self):
        config.DB_PATH, snapshots.DB_PATH = self._prev
        snapshots._INIT_DONE.discard(self.path)
        try:
            self.path.unlink()
        except OSError:
            pass

    def _actions(self, c, pos_id):
        return c.execute(
            "SELECT * FROM paper_management_actions WHERE position_id=? ORDER BY id",
            (pos_id,)).fetchall()

    def test_partial_then_full_close_logs_two_actions(self):
        with snapshots.connect() as c:
            pid = _seed_position(c)
            row = c.execute("SELECT * FROM paper_positions WHERE id=?", (pid,)).fetchone()
            # T1 partial: sell half at 1.2
            self.pt._close_position_partial(
                c, row, 1.2, "T1", time.time(),
                action_type="T1_partial", live_premium=1.25,
                effective_stop=1.0, peak=1.3)
            row2 = c.execute("SELECT * FROM paper_positions WHERE id=?", (pid,)).fetchone()
            # Trailing stop on the runner half at 1.0
            self.pt._close_position_full(
                c, row2, 1.0, "closed_sl", time.time(),
                action_type="stop_trail", trigger_reason="trailing stop hit",
                live_premium=1.0, effective_stop=1.0, peak=1.3)
            acts = self._actions(c, pid)

        self.assertEqual(len(acts), 2)
        a1, a2 = acts
        self.assertEqual(a1["action_type"], "T1_partial")
        self.assertEqual(a1["status_before"], "open")
        self.assertEqual(a1["status_after"], "partial_t1")
        self.assertAlmostEqual(a1["fill_price"], 1.2)
        self.assertAlmostEqual(a1["contracts_affected"], 1.0)   # half of 2
        self.assertAlmostEqual(a1["live_premium"], 1.25)

        self.assertEqual(a2["action_type"], "stop_trail")
        self.assertEqual(a2["status_before"], "partial_t1")
        self.assertEqual(a2["status_after"], "closed_sl")
        self.assertAlmostEqual(a2["contracts_affected"], 1.0)   # remaining half

    def test_realized_increment_recorded(self):
        with snapshots.connect() as c:
            pid = _seed_position(c)
            row = c.execute("SELECT * FROM paper_positions WHERE id=?", (pid,)).fetchone()
            self.pt._close_position_full(
                c, row, 1.5, "closed_t2", time.time(), action_type="T2_close")
            acts = self._actions(c, pid)
        self.assertEqual(len(acts), 1)
        # 2 contracts × (1.5 - 1.0) × 100 = $100
        self.assertAlmostEqual(acts[0]["realized_pnl_increment"], 100.0)

    def test_record_is_best_effort(self):
        # A bad position_id must not raise (audit log is non-critical).
        with snapshots.connect() as c:
            try:
                self.pt.record_management_action(
                    c, position_id=999999, action_type="noop")
            except Exception as e:  # pragma: no cover
                self.fail(f"record_management_action raised: {e}")


if __name__ == "__main__":
    unittest.main()
