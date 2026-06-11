"""Tests for the Signal Edge system — tracker math + report aggregation.

Uses an isolated temp DB so we don't touch production data.

Run:
    python -m pytest tests/test_edge.py -v
    python tests/test_edge.py
"""
from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

# Point the DB at a temp file BEFORE importing modules that read DB_PATH.
# CRITICAL: connect()/init_db() resolve snapshots.DB_PATH at CALL time (not as a
# default arg), so this monkeypatch fully isolates tests from the real DB.
# (A prior version of connect() bound DB_PATH as a default arg, which caused a
# test to delete the real alerts_log. Never let that regress — see the
# assertion below that hard-fails if isolation isn't working.)
import tempfile
import lib.config as config
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
config.DB_PATH = Path(_tmp.name)

import lib.snapshots as snapshots
snapshots.DB_PATH = Path(_tmp.name)

# Safety assertion: prove connect() actually uses the temp DB before any test
# runs a DELETE. If this fails, STOP — we're pointed at the real database.
with snapshots.connect() as _c:
    _resolved = _c.execute("PRAGMA database_list").fetchone()[2]
assert str(_tmp.name) in str(_resolved), (
    f"TEST DB ISOLATION FAILED: connect() resolved to {_resolved}, "
    f"not the temp DB {_tmp.name}. Aborting to protect the real database."
)

from lib.signal_tracker import (  # noqa: E402
    record_signal, update_tracking, _directional_pct,
)
from lib.edge_report import (  # noqa: E402
    wilson_lower_bound, confidence_label, tracked_signal_edge,
    daytrade_setup_edge, build_edge_report,
)
from lib.snapshots import connect, init_db  # noqa: E402


class TestDirectionalPct(unittest.TestCase):
    def test_bullish_favorable(self):
        # price up 5% on a bullish signal = +5
        self.assertAlmostEqual(_directional_pct("bullish", 100, 105), 5.0)
    def test_bullish_adverse(self):
        self.assertAlmostEqual(_directional_pct("bullish", 100, 95), -5.0)
    def test_bearish_favorable(self):
        # price down 5% on a bearish signal = +5 (favorable)
        self.assertAlmostEqual(_directional_pct("bearish", 100, 95), 5.0)
    def test_bearish_adverse(self):
        self.assertAlmostEqual(_directional_pct("bearish", 100, 105), -5.0)
    def test_neutral_absolute(self):
        self.assertAlmostEqual(_directional_pct("neutral", 100, 95), 5.0)
        self.assertAlmostEqual(_directional_pct("neutral", 100, 105), 5.0)


class TestWilson(unittest.TestCase):
    def test_small_sample_humble(self):
        # 4/5 = 80% point estimate, but lower bound should be much lower
        lb = wilson_lower_bound(4, 5)
        self.assertLess(lb, 0.6)
        self.assertGreater(lb, 0.2)
    def test_large_sample_tight(self):
        # 80/100 — lower bound should be close to 0.8
        lb = wilson_lower_bound(80, 100)
        self.assertGreater(lb, 0.7)
    def test_zero_n(self):
        self.assertEqual(wilson_lower_bound(0, 0), 0.0)
    def test_perfect_small(self):
        # 3/3 should still not be 100% lower bound
        self.assertLess(wilson_lower_bound(3, 3), 1.0)

    def test_confidence_labels(self):
        self.assertEqual(confidence_label(0), "no data")
        self.assertEqual(confidence_label(5), "anecdotal")
        self.assertEqual(confidence_label(20), "emerging")
        self.assertEqual(confidence_label(50), "solid")
        self.assertEqual(confidence_label(150), "strong")


class TestSignalTracker(unittest.TestCase):
    def setUp(self):
        # Clear tables before each test
        init_db()
        with connect() as c:
            c.execute("DELETE FROM signal_outcomes")

    def test_record_and_dedup(self):
        rid = record_signal("swing_setup", "AAPL", "bullish", 200.0,
                             subtype="pullback_to_ma", target_1_spot=210, stop_spot=195)
        self.assertIsNotNone(rid)
        # Duplicate within window → None
        dup = record_signal("swing_setup", "AAPL", "bullish", 200.0,
                             subtype="pullback_to_ma")
        self.assertIsNone(dup)

    def test_record_rejects_bad_entry(self):
        self.assertIsNone(record_signal("swing_setup", "AAPL", "bullish", 0))

    def test_update_tracks_mfe_and_t1(self):
        record_signal("swing_setup", "NVDA", "bullish", 100.0,
                      subtype="base_breakout", target_1_spot=110, target_2_spot=120,
                      stop_spot=95, horizon_hours=100)
        # Inject a quote that's up 12% → should hit T1 (110) but not T2 (120)
        stats = update_tracking(quote_fn=lambda t: 112.0)
        self.assertEqual(stats["updated"], 1)
        with connect() as c:
            row = c.execute("SELECT * FROM signal_outcomes WHERE ticker='NVDA'").fetchone()
        self.assertEqual(row["t1_hit"], 1)
        self.assertEqual(row["t2_hit"], 0)
        self.assertAlmostEqual(row["mfe_pct"], 12.0, places=1)

    def test_mae_tracked_on_adverse_move(self):
        record_signal("swing_setup", "TSLA", "bullish", 100.0,
                      subtype="oversold_bounce", stop_spot=90, horizon_hours=100)
        update_tracking(quote_fn=lambda t: 94.0)  # down 6%
        with connect() as c:
            row = c.execute("SELECT * FROM signal_outcomes WHERE ticker='TSLA'").fetchone()
        self.assertAlmostEqual(row["mae_pct"], -6.0, places=1)
        self.assertEqual(row["stop_hit"], 0)  # 94 > stop 90
        # Now drop below stop
        time.sleep(0.01)
        with connect() as c:
            c.execute("UPDATE signal_outcomes SET last_checked_at=0 WHERE ticker='TSLA'")
        update_tracking(quote_fn=lambda t: 88.0)
        with connect() as c:
            row = c.execute("SELECT * FROM signal_outcomes WHERE ticker='TSLA'").fetchone()
        self.assertEqual(row["stop_hit"], 1)

    def test_bearish_target_logic(self):
        # Bearish signal: target_1 BELOW entry, stop ABOVE
        record_signal("swing_setup", "META", "bearish", 100.0,
                      subtype="reversal_divergence", target_1_spot=92,
                      stop_spot=104, horizon_hours=100)
        update_tracking(quote_fn=lambda t: 91.0)  # down 9% = favorable for bearish
        with connect() as c:
            row = c.execute("SELECT * FROM signal_outcomes WHERE ticker='META'").fetchone()
        self.assertEqual(row["t1_hit"], 1)         # reached 92 going down
        self.assertAlmostEqual(row["mfe_pct"], 9.0, places=1)

    def test_finalization_past_horizon(self):
        rid = record_signal("premarket_pick", "SPY", "neutral", 500.0,
                            subtype="hot_add", horizon_hours=1)
        # Backdate created_at so it's past horizon
        with connect() as c:
            c.execute("UPDATE signal_outcomes SET created_at = ? WHERE id = ?",
                      (time.time() - 7200, rid))
        stats = update_tracking(quote_fn=lambda t: 505.0)
        self.assertGreaterEqual(stats["finalized"], 1)
        with connect() as c:
            row = c.execute("SELECT status FROM signal_outcomes WHERE id=?", (rid,)).fetchone()
        self.assertEqual(row["status"], "finalized")


class TestEdgeReport(unittest.TestCase):
    def setUp(self):
        init_db()
        with connect() as c:
            c.execute("DELETE FROM signal_outcomes")
            c.execute("DELETE FROM alerts_log")

    def test_tracked_signal_edge_aggregation(self):
        # Two winning, one losing swing setup of same subtype
        for entry, t1, q in [(100, 110, 112), (100, 110, 111), (100, 110, 101)]:
            pass
        record_signal("swing_setup", "AAA", "bullish", 100.0, subtype="base_breakout",
                      target_1_spot=110, horizon_hours=100)
        record_signal("swing_setup", "BBB", "bullish", 100.0, subtype="base_breakout",
                      target_1_spot=110, horizon_hours=100)
        record_signal("swing_setup", "CCC", "bullish", 100.0, subtype="base_breakout",
                      target_1_spot=110, horizon_hours=100)
        # AAA & BBB hit T1, CCC doesn't
        prices = {"AAA": 112, "BBB": 111, "CCC": 101}
        update_tracking(quote_fn=lambda t: prices[t])
        edge = tracked_signal_edge("swing_setup")
        self.assertEqual(len(edge), 1)
        row = edge[0]
        self.assertEqual(row["subtype"], "base_breakout")
        self.assertEqual(row["n"], 3)
        self.assertEqual(row["wins"], 2)
        self.assertAlmostEqual(row["win_rate"], 2/3, places=2)

    def test_daytrade_edge_from_alerts_log(self):
        now = time.time()
        with connect() as c:
            # Two hit_target, one expired
            for i, (status, mfe, mae) in enumerate([
                ("hit_target", 1.5, -0.3),
                ("hit_target", 2.0, -0.5),
                ("expired", 0.2, -1.1),
            ]):
                c.execute(
                    """INSERT INTO alerts_log
                       (fired_at, ticker, setup_type, direction, horizon, confidence,
                        entry_spot, status, max_return_pct, min_return_pct)
                       VALUES (?, 'NVDA', 'pin_magnet', 'bullish', '0dte', 80, 100, ?, ?, ?)""",
                    (now, status, mfe, mae),
                )
        edge = daytrade_setup_edge()
        pin = next((e for e in edge if e["subtype"] == "pin_magnet"), None)
        self.assertIsNotNone(pin)
        self.assertEqual(pin["n"], 3)        # 3 resolved
        self.assertEqual(pin["wins"], 2)     # 2 hit_target
        self.assertAlmostEqual(pin["win_rate"], 2/3, places=2)
        self.assertAlmostEqual(pin["avg_mfe"], (1.5+2.0+0.2)/3, places=2)

    def test_build_edge_report_runs(self):
        report = build_edge_report()
        self.assertIn("daytrade_setups", report)
        self.assertIn("flow_alerts", report)
        self.assertIn("swing_setups", report)
        self.assertIn("premarket_picks", report)
        self.assertIn("total_tracked", report)


if __name__ == "__main__":
    unittest.main(verbosity=2)
