"""VEX engine + nightly scan tests (PREREG_VEX_1215). No network, isolated temp DB, fake fetcher."""
from __future__ import annotations

import gzip
import json
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime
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

from lib import vex_engine as ve  # noqa: E402
from lib import vex_scan as vs  # noqa: E402

ET = ve.ET
NOW = datetime(2026, 12, 15, 22, 28, tzinfo=ET)       # after 19:00 ET: UTC date is already 12-16


def chain(spot=100.0, as_of="2026-12-16T03:28:00Z"):
    """Hand-built board. 12-15 expired rows, a 10-DTE expiry (12-25) and a 3-DTE (12-18) and a LEAPS row."""
    rows = []
    for k in range(80, 121, 1):
        sgn = 1 if k > spot else -1
        rows.append({"expiration": "20261215", "strike": k, "call_vex": 999.0, "put_vex": 999.0})
        rows.append({"expiration": "20261218", "strike": k, "call_vex": sgn * 1.0, "put_vex": sgn * 1.0})
        big = 50.0 if k == 110 else 1.0
        rows.append({"expiration": "20261225", "strike": k, "call_vex": sgn * big, "put_vex": sgn * 0.5})
        rows.append({"expiration": "20280121", "strike": k, "call_vex": sgn * 100.0, "put_vex": 0.0})
    return {"ticker": "XYZ", "spot_price": spot, "as_of": as_of, "strikes": rows}


class Engine(unittest.TestCase):
    def test_session_date_et(self):
        self.assertEqual(ve.session_date("2026-12-16T03:28:00Z"), date(2026, 12, 15))
        self.assertEqual(ve.session_date("2026-12-16T06:00:00Z"), date(2026, 12, 15))   # 01:00 ET -> prior session
        self.assertEqual(ve.session_date("2026-12-16T15:00:00Z"), date(2026, 12, 16))   # 10:00 ET
        self.assertEqual(ve.session_date("2026-12-19T15:00:00Z"), date(2026, 12, 18))   # Saturday -> Friday

    def test_expired_dropped_and_windows(self):
        rows = ve.clean_rows(chain()["strikes"], date(2026, 12, 15))
        self.assertFalse(any(r[2] == 999.0 for r in rows))
        self.assertEqual({r[0] for r in rows}, {3, 10, 402})
        self.assertTrue(all(r[0] == 10 for r in ve.window(rows, 7, 45)))

    def test_buckets_rebuild_both_conventions(self):
        row = ve.summarize("XYZ", chain(), vol=0.30, adv_usd=1e6)
        c = row["c_above"] + row["c_below"]
        p = row["p_above"] + row["p_below"]
        self.assertAlmostEqual(c, row["call_d7_45"])
        self.assertAlmostEqual(p, row["put_d7_45"])
        self.assertEqual(row["convention"], "B")
        self.assertAlmostEqual(row["dealer_flow"], -(c + p))
        spy = ve.summarize("SPY", chain(), vol=0.30, adv_usd=1e6)
        self.assertAlmostEqual(spy["dealer_flow"], c - p)

    def test_node_eligibility(self):
        # spot 100, vol 30%, 10 DTE -> sigma ~5%: 110 is ~2 sigma (edge), so use vol 0.40 -> sigma ~6.6%, 110 ~1.5 sigma
        row = ve.summarize("XYZ", chain(), vol=0.40, adv_usd=1e3)
        self.assertEqual(row["status"], "ok")
        self.assertIsNotNone(row["node_strike"])
        self.assertTrue(109 <= row["node_strike"] <= 111, row["node_strike"])
        self.assertTrue(0.5 <= abs(row["node_sigma"]) <= 2.0)
        # tiny vol -> 110 is far beyond 2 sigma -> not eligible
        far = ve.summarize("XYZ", chain(), vol=0.05, adv_usd=1e3)
        self.assertIsNone(far["node_strike"])
        # no ADV -> NP unknown -> no eligible node, but status still ok
        noadv = ve.summarize("XYZ", chain(), vol=0.40, adv_usd=None)
        self.assertIsNone(noadv["node_strike"])
        self.assertIsNone(noadv["vp"])

    def test_empty_window(self):
        b = chain()
        b["strikes"] = [r for r in b["strikes"] if r["expiration"] != "20261225"]
        self.assertEqual(ve.summarize("XYZ", b, 0.3, 1e6)["status"], "empty")

    def test_pick_fields(self):
        row = {"status": "ok", "date_str": "2026-12-15", "node_strike": 110.0, "spot": 100.0,
               "k_prereg": 110.0, "k_em_dist": 1.5, "vp": 0.01, "node_sigma": 1.5, "node_np": 0.01,
               "dealer_flow": 5.0, "convention": "B"}
        bull = {"direction": "bullish", "entry_low": 99, "entry_high": 101, "target_1": 115}
        f = ve.pick_fields(bull, row)
        self.assertEqual(f["vex_node_between"], "node between entry and T1")
        self.assertEqual(f["vex_side"], "with")
        bear = {"direction": "bearish", "entry_low": 99, "entry_high": 101, "target_1": 90}
        f = ve.pick_fields(bear, row)
        self.assertIsNone(f["vex_node_between"])
        self.assertEqual(f["vex_side"], "against")
        self.assertIsNone(ve.pick_fields(bull, None)["vex_date"])
        self.assertEqual(ve.pick_fields(bull, dict(row, k_em_dist=0.1))["vex_side"], "neutral")


class Scan(unittest.TestCase):
    def setUp(self):
        snapshots.DB_PATH = _DB
        config.DB_PATH = _DB
        vs.ensure_schema()
        with snapshots.connect() as c:
            for t in ("vex_daily", "vex_runs", "vex_stats"):
                c.execute(f"DELETE FROM {t}")
        self.raw = Path(tempfile.mkdtemp())
        vs.RAW_DIR = self.raw
        self.calls = []

    def tearDown(self):
        shutil.rmtree(self.raw, ignore_errors=True)

    def fetch_ok(self, t):
        self.calls.append(t)
        return chain()

    def test_store_resume_and_archive(self):
        st = vs.scan(["AAA", "BBB"], "swing", fetch=self.fetch_ok, sleep=lambda s: None, now=NOW)
        self.assertEqual((st["ok"], st["date_str"]), (2, "2026-12-15"))
        f = self.raw / "2026-12-15" / "AAA.json.gz"
        self.assertTrue(f.exists())
        blob = json.loads(gzip.open(f, "rt").read())
        self.assertEqual(blob["spot"], 100.0)
        st2 = vs.scan(["AAA", "BBB", "CCC"], "swing", fetch=self.fetch_ok, sleep=lambda s: None, now=NOW)
        self.assertEqual(self.calls, ["AAA", "BBB", "CCC"])          # resume: only CCC re-fetched
        self.assertEqual(st2["skipped"], 2)

    def test_errors_retried_next_run(self):
        def bad(t):
            raise RuntimeError("HTTP 500")
        vs.scan(["AAA"], "swing", fetch=bad, sleep=lambda s: None, now=NOW)
        vs.scan(["AAA"], "swing", fetch=self.fetch_ok, sleep=lambda s: None, now=NOW)
        self.assertEqual(self.calls, ["AAA"])
        with snapshots.connect() as c:
            self.assertEqual(c.execute("SELECT status FROM vex_daily").fetchone()[0], "ok")

    def test_429_abort(self):
        def rl(t):
            self.calls.append(t)
            if t != "AAA":
                raise vs.RateLimited("")
            return chain()
        st = vs.scan(["AAA", "BBB", "CCC", "DDD", "EEE"], "swing", fetch=rl, sleep=lambda s: None, now=NOW)
        self.assertEqual(st["aborted"], "429")
        self.assertEqual(st["ok"], 1)
        with snapshots.connect() as c:
            self.assertIsNone(c.execute("SELECT finished_at FROM vex_runs").fetchone()[0])

    def test_stop_flag(self):
        st = vs.scan(["AAA", "BBB"], "swing", fetch=self.fetch_ok, sleep=lambda s: None, now=NOW,
                     should_stop=lambda: True)
        self.assertEqual((st["aborted"], self.calls), ("stop", []))

    def test_run_nightly_window_and_attempts(self):
        self.assertIsNone(vs.run_nightly(now=datetime(2026, 12, 15, 12, 0, tzinfo=ET)))    # market hours
        self.assertIsNone(vs.run_nightly(now=datetime(2026, 12, 19, 17, 0, tzinfo=ET)))    # Saturday
        with snapshots.connect() as c:
            for _ in range(3):
                c.execute("INSERT INTO vex_runs (date_str, tier, started_at) VALUES ('2026-12-15','swing',0)")
        self.assertIsNone(vs.run_nightly(now=datetime(2026, 12, 15, 17, 0, tzinfo=ET)))    # 3 attempts used

    def test_stats_annotate_board(self):
        bars = [SimpleNamespace(c=100 * (1.01 if i % 2 else 0.99), v=1_000) for i in range(30)]
        rv, adv = vs.stats_from_bars(bars)
        self.assertTrue(0.1 < rv < 0.5 and 90_000 < adv < 110_000)
        cache = SimpleNamespace(_bars={"AAA": bars})
        self.assertEqual(vs.save_stats_from_cache(cache, "2026-12-15"), 1)
        with snapshots.connect() as c:
            c.execute("UPDATE vex_stats SET rv20=0.40, adv_usd=1000")
        vs.scan(["AAA"], "swing", fetch=self.fetch_ok, sleep=lambda s: None, now=NOW)
        with snapshots.connect() as c:
            c.row_factory = __import__("sqlite3").Row
            r = dict(c.execute("SELECT * FROM vex_daily WHERE ticker='AAA'").fetchone())
        self.assertEqual(r["node_rank"], 1)
        picks = [{"ticker": "AAA", "direction": "bullish", "entry_low": 99, "entry_high": 101, "target_1": 115}]
        vs.annotate(picks, {"AAA": r})
        self.assertEqual(picks[0]["vex_node_between"], "node between entry and T1")

    def test_429_retries_same_ticker(self):
        n = {"k": 0}
        def flaky(t):
            self.calls.append(t)
            if t == "BBB" and n["k"] < 2:
                n["k"] += 1
                raise vs.RateLimited("9999")          # huge Retry-After must be capped
            return chain()
        sleeps = []
        st = vs.scan(["AAA", "BBB", "CCC"], "swing", fetch=flaky, sleep=sleeps.append, now=NOW)
        self.assertEqual((st["ok"], st["aborted"]), (3, None))
        self.assertEqual(self.calls, ["AAA", "BBB", "BBB", "BBB", "CCC"])
        self.assertLessEqual(max(sleeps), vs.MAX_429_SLEEP_S)

    def test_display_uses_board_before_pick(self):
        vs.scan(["AAA"], "swing", fetch=self.fetch_ok, sleep=lambda s: None, now=NOW)      # board 2026-12-15
        same_day = [{"ticker": "AAA", "first_called_date": "2026-12-15"}]
        vs.annotate_display(same_day, None)
        self.assertIsNone(same_day[0]["vex_date"])                 # 12-15 board is not before a 12-15 pick
        next_day = [{"ticker": "AAA", "first_called_date": "2026-12-16"}]
        vs.annotate_display(next_day, None)
        self.assertEqual(next_day[0]["vex_date"], "2026-12-15")
        stamped = [{"ticker": "AAA", "vex_date": "2026-12-01"}]
        vs.annotate_display(stamped, "2026-12-16")
        self.assertEqual(stamped[0]["vex_date"], "2026-12-01")    # saved stamp kept

    def test_prune(self):
        (self.raw / "2025-01-01").mkdir()
        (self.raw / "2026-12-01").mkdir()
        self.assertEqual(vs.prune_raw(date(2026, 12, 15)), 1)
        self.assertTrue((self.raw / "2026-12-01").exists())


if __name__ == "__main__":
    unittest.main()
