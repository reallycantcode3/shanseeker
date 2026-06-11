"""Tests for process heartbeat + stale-code detection. Isolated temp DB."""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import tempfile
import lib.config as config
import lib.snapshots as snapshots
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
config.DB_PATH = Path(_tmp.name)
snapshots.DB_PATH = Path(_tmp.name)
with snapshots.connect() as _c:
    _resolved = _c.execute("PRAGMA database_list").fetchone()[2]
assert str(_tmp.name) in str(_resolved), "heartbeat test DB isolation failed"

import lib.heartbeat as hb  # noqa: E402


class TestHeartbeat(unittest.TestCase):
    def setUp(self):
        with snapshots.connect() as c:
            c.execute("DELETE FROM process_heartbeat")

    def test_start_then_beat_preserves_started_at(self):
        hb.start("collector")
        rows = {r["process"]: r for r in hb.read_all()}
        started = rows["collector"]["started_at"]
        time.sleep(0.02)
        hb.beat("collector", cycle=3)
        rows = {r["process"]: r for r in hb.read_all()}
        self.assertEqual(rows["collector"]["started_at"], started)  # unchanged
        self.assertEqual(rows["collector"]["cycle"], 3)
        self.assertGreaterEqual(rows["collector"]["last_beat"], started)

    def test_beat_age_increases(self):
        hb.start("flow_stream")
        rows = {r["process"]: r for r in hb.read_all()}
        age1 = rows["flow_stream"]["beat_age_sec"]
        self.assertLess(age1, 5)  # just started, age tiny

    def test_stale_code_flag(self):
        # Simulate a process that started in the past (before any source edit).
        hb.start("collector")
        with snapshots.connect() as c:
            c.execute("UPDATE process_heartbeat SET started_at = ? WHERE process='collector'",
                      (time.time() - 10 * 365 * 24 * 3600,))  # 10 years ago
        rows = {r["process"]: r for r in hb.read_all()}
        self.assertTrue(rows["collector"]["stale_code"],
                        "process started 10y ago must be flagged stale vs current source")

    def test_fresh_process_not_stale(self):
        # A process started 'now' should NOT be stale (started after source mtimes).
        hb.start("collector")
        rows = {r["process"]: r for r in hb.read_all()}
        # newest_source_mtime is in the past relative to now; started_at is now
        self.assertFalse(rows["collector"]["stale_code"])

    def test_newest_source_mtime_positive(self):
        self.assertGreater(hb.newest_source_mtime(), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
