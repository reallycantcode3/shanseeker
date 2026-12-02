"""Tests for the MOC strategy board (lib/moc_board.py). No live API, isolated temp DB, synthetic polls."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

import lib.config as config
import lib.snapshots as snapshots

_tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
_tmp.close()
_DB = Path(_tmp.name)
config.DB_PATH = _DB
snapshots.DB_PATH = _DB

from lib import moc  # noqa: E402
from lib import moc_board as B  # noqa: E402

ET = moc.ET


def at(day, h, m, s=0):
    y, mo, d = (int(x) for x in day.split("-"))
    return datetime(y, mo, d, h, m, s, tzinfo=ET)


def xsp(strike, pb, pa, cb, ca):
    return [{"symbol": "P", "root": "XSP", "right": "P", "strike": float(strike), "strike_spx": strike * 10.0, "bid": pb, "ask": pa, "mult": 10.0},
            {"symbol": "C", "root": "XSP", "right": "C", "strike": float(strike), "strike_spx": strike * 10.0, "bid": cb, "ask": ca, "mult": 10.0}]


GEX = {"net": 1e10, "sign": "positive", "n": 3, "top": [{"strike": 7400.0, "net": 3e9}, {"strike": 7420.0, "net": 1e9}],
       "biggest_below": 7400.0, "biggest_above": 7420.0}


def seed_day(day, p1550=7416.64, p1552=7407.53, close=7404.20, prior=7344.73, opt1550=None, optfinal=None, final_spx=7405.0):
    moc.save_tick(day, "15:30:01", "window", 7407.38, prior, {"src": {}})
    moc.save_tick(day, "15:50:02", "window", p1550, prior, {"src": {}, "gex": GEX, "options": opt1550 or []})
    moc.save_tick(day, "15:52:00", "window", p1552, prior, {"src": {}})
    moc.save_tick(day, "15:59:40", "window", final_spx, prior, {"src": {}, "options": optfinal or []})
    if close is not None:
        moc.save_tick(day, "16:06:00", "close", close, prior, {"src": {}})


class Base(unittest.TestCase):
    def setUp(self):
        snapshots.DB_PATH = _DB
        config.DB_PATH = _DB
        with snapshots.connect() as c:
            moc._ensure(c)
            c.execute("DELETE FROM moc_ticks")
            c.execute("DELETE FROM moc_imbalance")


class TestReads(Base):
    def test_opt_read_math(self):
        # XSP 741: put 0.26/0.27, call 0.53/0.56 -> mids 0.265 / 0.545
        r = B.opt_read({"et": "15:48:00", "spx": 7412.67, "options": xsp(741, 0.26, 0.27, 0.53, 0.56)})
        self.assertAlmostEqual(r["implied"], 10 * (0.545 - 0.265 + 741), places=2)      # 7412.80
        self.assertAlmostEqual(r["gap"], 0.13, places=2)
        self.assertAlmostEqual(r["straddle_pts"], 8.1, places=2)
        self.assertAlmostEqual(r["expected_move_pts"], 6.6, places=1)
        self.assertAlmostEqual(r["half_spread_pts"], 0.2, places=2)

    def test_opt_read_needs_a_pair(self):
        self.assertIsNone(B.opt_read(None))
        self.assertIsNone(B.opt_read({"et": "15:50:00", "spx": 7400.0, "options": xsp(740, 1, 1.1, 1, 1.1)[:1]}))
        mixed = xsp(740, 1, 1.1, 1, 1.1)
        mixed[1]["strike"] = 741.0
        self.assertIsNone(B.opt_read({"et": "15:50:00", "spx": 7400.0, "options": mixed}))

    def test_final_tick_only_after_1559(self):
        tk = [{"et": "15:58:50", "phase": "window", "spx": 1.0, "options": [1]},
              {"et": "15:59:20", "phase": "window", "spx": 2.0, "options": [1]},
              {"et": "16:06:00", "phase": "close", "spx": 3.0, "options": [1]}]
        self.assertEqual(B.final_tick(tk)["spx"], 2.0)
        self.assertIsNone(B.final_tick(tk[:1]))


class TestCalls(Base):
    def test_1201_like_day(self):
        day = "2026-12-03"
        moc.save_imbalance(day, {"sp500_musd": 614.0}, source="manual")
        # options at 15:50: implied 7417.4 (above index 7416.64); final minute implied 7404.4 (below index 7405.0)
        seed_day(day, opt1550=xsp(742, 1.00, 1.02, 0.73, 0.75), optfinal=xsp(740, 0.10, 0.12, 0.54, 0.56))
        dc = B.day_calls(day)
        c = dc["calls"]
        self.assertEqual(c["fade"]["call"], -1)                    # +98 bps day -> fade lower
        self.assertTrue(c["fade"]["right"])
        self.assertAlmostEqual(c["fade"]["pts"], 12.44, places=2)
        self.assertEqual(c["jump"]["call"], -1)                    # -9.1 pts jump
        self.assertTrue(c["jump"]["right"])
        self.assertEqual(c["imb"]["call"], 1)                      # buy imbalance
        self.assertFalse(c["imb"]["right"])
        self.assertEqual(c["opt50"]["call"], 1)
        self.assertFalse(c["opt50"]["right"])
        self.assertEqual(c["pin"]["call"], -1)                     # biggest strike 7400, 16.6 pts below
        self.assertEqual(c["conf"]["call"], 0)                     # 3 down, 2 up -> no confluence
        self.assertEqual(dc["tally"], {"up": 2, "down": 3})
        self.assertEqual(c["final"]["call"], -1)
        self.assertTrue(c["final"]["right"])

    def test_confluence_when_all_agree(self):
        day = "2026-12-04"
        seed_day(day, opt1550=xsp(742, 1.20, 1.22, 0.53, 0.55))   # implied below index -> down
        c = B.day_calls(day)["calls"]
        self.assertEqual(c["imb"]["status"], "no data")
        self.assertEqual(c["conf"]["call"], -1)                    # fade, jump, opt50, pin all down; none up
        self.assertTrue(c["conf"]["right"])

    def test_small_day_no_fade_and_small_jump_no_call(self):
        day = "2026-12-07"
        seed_day(day, p1550=7350.0, p1552=7350.5, prior=7344.73, close=7352.0)   # +7 bps day, +0.7 bps jump
        c = B.day_calls(day)["calls"]
        self.assertEqual(c["fade"]["call"], 0)
        self.assertEqual(c["jump"]["call"], 0)
        self.assertNotIn("right", c["fade"])

    def test_calls_hidden_before_their_time(self):
        day = "2026-12-08"
        seed_day(day, close=None)
        c = B.day_calls(day, now_sec=15 * 3600 + 51 * 60)["calls"]
        self.assertNotEqual(c["fade"]["status"][:5], "waits")      # 15:50 call is out
        self.assertEqual(c["jump"]["status"], "waits for 15:52")
        self.assertEqual(c["final"]["status"], "waits for 15:59")
        self.assertIsNone(c["fade"].get("right"))                  # no close yet


    def test_half_day_calls_not_hidden_after_1250(self):
        day = "2026-12-24"                                         # 13:00 close
        moc.save_tick(day, "12:30:01", "window", 7407.0, 7344.73, {"src": {}})
        moc.save_tick(day, "12:50:02", "window", 7416.64, 7344.73, {"src": {}, "gex": GEX})
        moc.save_tick(day, "12:52:00", "window", 7407.53, 7344.73, {"src": {}})
        c = B.day_calls(day, now_sec=12 * 3600 + 51 * 60)["calls"]
        self.assertEqual(c["fade"]["call"], -1)                    # made at 12:50, shown at 12:51
        self.assertEqual(c["jump"]["status"], "waits for 12:52")
        self.assertEqual(c["final"]["status"], "waits for 12:59")

class TestRecordAndBoard(Base):
    def test_record_counts_only_from_board_start(self):
        seed_day("2026-12-01")                                      # before the board: shown, never counted
        seed_day("2026-12-03")
        seed_day("2026-12-04", close=None)                         # not graded yet
        rec = {r["id"]: r for r in B.record(B.recorded_days())}
        self.assertEqual(rec["fade"]["sessions_graded"], 1)
        self.assertEqual((rec["fade"]["n"], rec["fade"]["right"]), (1, 1))
        self.assertEqual(rec["imb"]["n"], 0)

    def test_board_payload(self):
        seed_day("2026-12-01")
        seed_day("2026-12-03", optfinal=xsp(740, 0.10, 0.12, 0.54, 0.56))
        b = B.board(at("2026-12-03", 16, 10))
        json.dumps(b)
        self.assertEqual(b["log"][0]["day"], "2026-12-03")
        self.assertTrue(b["log"][0]["counted"])
        self.assertFalse(b["log"][1]["counted"])
        self.assertIsNone(b["live"])                               # last poll (close) carries no options
        self.assertEqual(len(b["record"]), len(B.STRATS))
        self.assertTrue(all(s["label"] for s in b["strategies"]))

    def test_board_with_no_data(self):
        b = B.board(at("2026-12-09", 10, 0))
        self.assertIsNone(b["spx"])
        self.assertEqual(b["log"], [])


if __name__ == "__main__":
    unittest.main()
