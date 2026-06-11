"""Tests for Vanna confluence — posture computation + agreement rules.

No live API. Builds synthetic VexSnapshots. Isolated temp DB.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

# Isolate DB before importing anything that reads it
import tempfile
import lib.config as config
import lib.snapshots as snapshots
_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
config.DB_PATH = Path(_tmp.name)
snapshots.DB_PATH = Path(_tmp.name)
with snapshots.connect() as _c:
    _resolved = _c.execute("PRAGMA database_list").fetchone()[2]
assert str(_tmp.name) in str(_resolved), "Vanna test DB isolation failed"

from lib.bullflow import VexSnapshot, VexStrikeRow  # noqa: E402
from lib.vanna_confluence import (  # noqa: E402
    compute_posture, vanna_agreement, _filter_vex_0_7,
)


def _vex(dte_days, strike, net_vex, spot=100.0):
    exp = (datetime.now() + timedelta(days=dte_days)).strftime("%Y%m%d")
    call = max(net_vex, 0)
    put = min(net_vex, 0)
    return VexStrikeRow(expiration=exp, strike=strike,
                        call_vex=call, put_vex=put, net_vex=net_vex)


def _snap(strikes, spot=100.0):
    return VexSnapshot(ticker="TEST", spot_price=spot,
                       as_of=datetime.now().isoformat() + "Z", strikes=strikes)


class TestVexFilter(unittest.TestCase):
    def test_keeps_only_0_7_dte(self):
        snap = _snap([
            _vex(0, 100, 1e6),    # keep
            _vex(5, 105, 2e6),    # keep
            _vex(7, 110, 3e6),    # keep (boundary)
            _vex(14, 115, 4e6),   # drop
            _vex(30, 120, 5e6),   # drop
        ])
        filtered = _filter_vex_0_7(snap)
        self.assertEqual(len(filtered.strikes), 3)


class TestPosture(unittest.TestCase):
    def test_long_vanna_when_net_positive(self):
        snap = _snap([_vex(2, 100, 5e6), _vex(3, 105, 3e6)])
        p = compute_posture(snap)
        self.assertEqual(p["posture"], "long_vanna")
        self.assertEqual(p["vol_response"], "dampens_vol_moves")

    def test_short_vanna_when_net_negative(self):
        snap = _snap([_vex(2, 100, -5e6), _vex(3, 105, -3e6)])
        p = compute_posture(snap)
        self.assertEqual(p["posture"], "short_vanna")
        self.assertEqual(p["vol_response"], "chases_vol_moves")

    def test_none_when_no_weekly_strikes(self):
        snap = _snap([_vex(30, 100, 5e6)])  # all beyond 7 DTE
        self.assertIsNone(compute_posture(snap))

    def test_top_nodes_present(self):
        snap = _snap([_vex(2, 100, 5e6), _vex(2, 105, 9e6), _vex(3, 110, 2e6)])
        p = compute_posture(snap)
        self.assertTrue(len(p["top_nodes"]) >= 1)
        # Biggest |net_vex| node first
        self.assertEqual(p["top_nodes"][0]["strike"], 105)


class TestAgreement(unittest.TestCase):
    def test_stabilizing_setup_confirmed_by_long_vanna(self):
        self.assertEqual(vanna_agreement("pin_magnet", "long_vanna"), "confirms")
        self.assertEqual(vanna_agreement("wall_rejection", "long_vanna"), "confirms")
        self.assertEqual(vanna_agreement("pin_magnet", "short_vanna"), "opposes")

    def test_momentum_setup_confirmed_by_short_vanna(self):
        self.assertEqual(vanna_agreement("gamma_squeeze", "short_vanna"), "confirms")
        self.assertEqual(vanna_agreement("gamma_squeeze", "long_vanna"), "opposes")
        self.assertEqual(vanna_agreement("neg_gex_reversal", "short_vanna"), "confirms")

    def test_unknown_setup_is_neutral(self):
        self.assertEqual(vanna_agreement("level_rejection", "long_vanna"), "neutral")

    def test_no_posture_is_neutral(self):
        self.assertEqual(vanna_agreement("pin_magnet", None), "neutral")


if __name__ == "__main__":
    unittest.main(verbosity=2)
