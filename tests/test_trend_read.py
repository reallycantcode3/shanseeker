"""Trend-day read (PREREG_TREND_1217): pure read/grade logic + block parsing + coverage. No network."""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import lib.config as config
import lib.snapshots as snapshots

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
_DB = Path(_tmp.name)
config.DB_PATH = _DB
snapshots.DB_PATH = _DB

from lib import trend_read as tr  # noqa: E402

ET = tr.ET
DAY = date(2026, 12, 17)


def bars(path, start=(9, 30)):
    t0 = datetime(DAY.year, DAY.month, DAY.day, *start, tzinfo=ET)
    return [SimpleNamespace(t=t0 + timedelta(minutes=i), o=p, h=p + 0.5, l=p - 0.5, c=p) for i, p in enumerate(path)]


def blk(side, notional, read="unread"):
    return {"side": side, "notional": notional, "strike": 7100 if side == "C" else 7000, "side_read": read,
            "ask_lots": 10, "bid_lots": 5, "mid_lots": 1, "premium": 5.0, "recorded_at": "2026-12-17T14:40:00Z"}


class Read(unittest.TestCase):
    def test_level_and_flow_agree_up(self):
        b = bars([100] * 15 + [101, 102, 103])            # OR 99.5-100.5, then above
        r = tr.compute_read("SPX", b, [blk("C", 3e6), blk("P", 1e6)], 99.0, 1e6)
        self.assertEqual((r["level_side"], r["flow_side"], r["call"]), ("UP", "UP", "UP"))
        self.assertEqual(r["heaviest_strike"], 7100)
        self.assertEqual(r["calls"]["ask_lots"], 10)

    def test_disagree_and_thin_flow(self):
        b = bars([100] * 15 + [98])
        self.assertEqual(tr.compute_read("SPX", b, [blk("C", 3e6)], None, 1e6)["call"], "NONE")   # DOWN vs UP
        r = tr.compute_read("SPX", b, [blk("P", 2e5)], None, 1e6)
        self.assertEqual((r["level_side"], r["flow_side"], r["call"]), ("DOWN", "NONE", "NONE"))  # under $1M
        r = tr.compute_read("SPX", b, [blk("P", 1.2e6), blk("C", 1e6)], None, 1e6)
        self.assertEqual(r["flow_side"], "NONE")                                                  # under 1.5x

    def test_inside_or_and_short_session(self):
        self.assertEqual(tr.compute_read("SPX", bars([100] * 20), [], None, 1e6)["level_side"], "NONE")
        self.assertIsNone(tr.compute_read("SPX", bars([100] * 5), [], None, 1e6)["or_hi"])

    def test_grade(self):
        up = bars([100 + i * 0.1 for i in range(390)])        # steady climb, closes at the high
        g = tr.grade(up, adr=10.0, call="UP", checkpoint_price=103.0)
        self.assertEqual((g["trend_day"], g["hit"], g["follow"]), ("UP", 1, 1))
        g = tr.grade(up, adr=100.0, call="UP", checkpoint_price=103.0)   # range too small vs ADR
        self.assertEqual((g["trend_day"], g["hit"]), ("NONE", 0))
        self.assertIsNone(tr.grade(up, adr=10.0, call="NONE", checkpoint_price=103.0)["hit"])

    def test_session_bars_and_prev_close(self):
        prior = [SimpleNamespace(t=datetime(2026, 12, 16, 15, 59, tzinfo=ET), o=1, h=1, l=1, c=95.0)]
        allb = prior + bars([100] * 3) + bars([1, 2], start=(16, 0))
        self.assertEqual(len(tr.session_bars(allb, DAY)), 3)
        self.assertEqual(tr.prev_close(allb, DAY), 95.0)

    def test_block_row_filters_0dte(self):
        e = {"expiration": "2026-12-17", "side": "C", "strike": 7100, "recordedAt": "x", "size": 1, "notional": 2,
             "nbboSide": {"cluster": {"askLots": 3, "bidLots": 4, "midLots": 0}}}
        self.assertEqual(tr.block_row(e, "2026-12-17")[11:13], (3, 4))
        self.assertIsNone(tr.block_row(dict(e, expiration="2026-12-18"), "2026-12-17"))


class Coverage(unittest.TestCase):
    def setUp(self):
        snapshots.DB_PATH = _DB
        config.DB_PATH = _DB
        tr.ensure_schema()
        with snapshots.connect() as c:
            c.execute("DELETE FROM trend_polls")

    def _polls(self, minutes):
        with snapshots.connect() as c:
            for m in minutes:
                t = datetime(2026, 12, 17, 9, 30, tzinfo=ET) + timedelta(minutes=m)
                c.execute("INSERT INTO trend_polls VALUES ('SPX',?,1,0,1,NULL)", (t.timestamp(),))

    def test_coverage(self):
        cut = datetime(2026, 12, 17, 10, 0, tzinfo=ET)
        self._polls(range(-5, 31, 3))
        self.assertTrue(tr.poll_coverage("2026-12-17", cut))

    def test_gap_fails(self):
        cut = datetime(2026, 12, 17, 10, 0, tzinfo=ET)
        self._polls([-5, -2, 1, 4, 20, 23, 26, 29])           # 16-min gap
        self.assertFalse(tr.poll_coverage("2026-12-17", cut))

    def test_poll_blocks_stores_and_dedupes(self):
        today = datetime.now(ET).date().isoformat()
        ev = {"expiration": today, "side": "P", "strike": 7000, "recordedAt": "2026-12-17T15:00:00Z", "size": 500,
              "notional": 1e6, "sideRead": "bought"}
        fake = lambda tool, args: {"events": [ev, ev], "hasMore": False}
        self.assertEqual(tr.poll_blocks(call=fake), 2)
        tr.poll_blocks(call=fake)
        with snapshots.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM trend_blocks").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
