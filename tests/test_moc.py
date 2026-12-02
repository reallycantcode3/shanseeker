"""Tests for the SPX MOC calculator (lib/moc.py). No live API, isolated temp DB, fake Bullflow client."""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, datetime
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
from lib.bullflow import GexSnapshot, StrikeRow  # noqa: E402

ET = moc.ET


def at(h, m, s=0, day=(2026, 12, 1)):
    return datetime(*day, h, m, s, tzinfo=ET)


class FakeClient:
    def __init__(self, spot=7412.67, fail=False):
        self.spot, self.fail, self.calls = spot, fail, []

    def netgex(self, ticker):
        self.calls.append(ticker)
        if self.fail:
            raise RuntimeError("429 Too Many Requests")
        rows = [StrikeRow("20261201", 7400.0, 3.1e9, -0.2e9, 2.9e9), StrikeRow("20261201", 7420.0, 2.5e9, 0.0, 2.5e9),
                StrikeRow("20261201", 7410.0, 0.2e9, -1.0e9, -0.8e9), StrikeRow("20261204", 7400.0, 9e9, 0, 9e9),
                StrikeRow("20261201", 7000.0, 0, -5e9, -5e9)]
        return GexSnapshot(ticker=ticker, spot_price=self.spot, as_of="2026-12-01T20:48:00Z", strikes=rows)


class Base(unittest.TestCase):
    def setUp(self):
        snapshots.DB_PATH = _DB
        config.DB_PATH = _DB
        with snapshots.connect() as c:
            moc._ensure(c)
            c.execute("DELETE FROM moc_ticks")
            c.execute("DELETE FROM moc_imbalance")
        moc._last_poll = moc._last_imb_try = 0.0
        moc._close_done_day = None
        moc._prior_close_cache.clear()
        # no vendor calls from tests
        self._pc, self._oq, self._fi = moc._prior_close, moc._option_quotes, moc._fetch_imbalance
        moc._prior_close = lambda day: 7344.50
        moc._option_quotes = lambda spot, day: [
            {"symbol": "XSP261201P00741000", "root": "XSP", "right": "P", "strike": 741.0, "strike_spx": 7410.0, "bid": 0.26, "ask": 0.27, "delta": -0.39, "mult": 10.0},
            {"symbol": "XSP261201C00741000", "root": "XSP", "right": "C", "strike": 741.0, "strike_spx": 7410.0, "bid": 0.53, "ask": 0.56, "delta": 0.61, "mult": 10.0}]
        moc._fetch_imbalance = lambda day: None

    def tearDown(self):
        moc._prior_close, moc._option_quotes, moc._fetch_imbalance = self._pc, self._oq, self._fi


class TestClock(Base):
    def test_phase(self):
        self.assertEqual(moc.phase(at(15, 29, 59)), "off")
        self.assertEqual(moc.phase(at(15, 30, 0)), "window")
        self.assertEqual(moc.phase(at(15, 59, 59)), "window")
        self.assertEqual(moc.phase(at(16, 0, 10)), "off")
        self.assertEqual(moc.phase(at(16, 4, 59)), "off")
        self.assertEqual(moc.phase(at(16, 5, 0)), "close")
        self.assertEqual(moc.phase(at(16, 20, 0)), "off")
        self.assertEqual(moc.phase(at(15, 45, 0, day=(2026, 12, 5))), "off")      # Saturday

    def test_universe_slows_only_in_window(self):
        self.assertEqual(moc.universe_interval(3.0, at(11, 0)), 3.0)
        self.assertEqual(moc.universe_interval(3.0, at(15, 40)), moc.UNIVERSE_INTERVAL_IN_WINDOW)
        self.assertEqual(moc.universe_interval(6.0, at(15, 40)), 6.0)            # never faster than the default

    def test_bullflow_budget_fits(self):
        per_min = 60.0 / moc.UNIVERSE_INTERVAL_IN_WINDOW + 60.0 / moc.POLL_SEC
        self.assertLessEqual(per_min, 25.0)


class TestMath(Base):
    def test_letf_matches_research(self):
        funds = moc.load_table("moc_letf.json")["funds"]
        f = moc.letf_flow(1.0, funds)
        want = sum(x["aum_usd_m"] * 1e6 * (x["lev"] ** 2 - x["lev"]) * 0.01 for x in funds)
        self.assertAlmostEqual(f["total_usd"], want, delta=1.0)                  # assets x (L^2 - L) x move
        self.assertTrue(600.0 < f["total_usd"] / 1e6 < 1300.0)                    # research.md 11-30: about $0.87B per 1%;
                                                                                 # refresh_letf.py updates the sizes daily
        self.assertAlmostEqual(f["per_1pct_usd"], f["total_usd"], delta=1.0)
        down = moc.letf_flow(-2.0, funds)
        self.assertLess(down["total_usd"], 0)                                    # long AND inverse funds sell on a down day
        self.assertTrue(all(r["usd"] < 0 for r in down["funds"]))

    def test_calendar(self):
        self.assertTrue(moc.calendar_flags(date(2026, 12, 1))["first_day_of_month"])
        self.assertFalse(moc.calendar_flags(date(2026, 12, 1))["month_end"])
        self.assertTrue(moc.calendar_flags(date(2026, 11, 30))["month_end"])
        self.assertTrue(moc.calendar_flags(date(2026, 12, 31))["quarter_end"])
        self.assertTrue(moc.calendar_flags(date(2026, 12, 18))["quad_witching"])
        self.assertTrue(moc.calendar_flags(date(2026, 11, 20))["monthly_expiry"])
        self.assertFalse(moc.calendar_flags(date(2026, 11, 20))["quad_witching"])

    def test_gex_summary_today_and_band_only(self):
        g = moc.gex_summary(FakeClient().netgex("SPXW").strikes, 7412.67, "2026-12-01")
        self.assertEqual(g["n"], 3)                                              # 12-04 expiry and the far 7000 strike are out
        self.assertEqual(g["sign"], "positive")
        self.assertEqual(g["top"][0]["strike"], 7400.0)
        self.assertEqual(g["biggest_below"], 7400.0)
        self.assertEqual(g["biggest_above"], 7420.0)
        self.assertIsNone(moc.gex_summary([], 7412.0, "2026-12-01"))

    def test_contract_math_matches_the_1548_example(self):
        m = moc.contract_math(7412.67, 7410.0, "P", 0.26, 0.27, typical_pts=4.0, mult=10.0)
        self.assertAlmostEqual(m["breakeven_spx"], 7407.3, places=1)
        self.assertAlmostEqual(m["needs_pts"], 5.37, places=1)
        self.assertGreater(m["needs_vs_typical"], 1.0)
        c = moc.contract_math(7412.67, 7410.0, "C", 0.53, 0.56, typical_pts=4.0, mult=10.0)
        self.assertAlmostEqual(c["breakeven_spx"], 7415.6, places=1)
        self.assertAlmostEqual(c["needs_pts"], 2.93, places=1)

    def test_parse_imbalance_formats(self):
        a = moc.parse_imbalance("MOC IMBALANCE S&P 500: 2030.2 MLN NASDAQ 100: 1748.9 MLN DOW 30: 880.4 MLN MAG 7: 1580.6 MLN $MACRO| FJ")
        self.assertEqual(a["sp500_musd"], 2030.2)
        self.assertEqual(a["mag7_musd"], 1580.6)
        b = moc.parse_imbalance("MOC Imbalance S&P 500: -2229 mln Nasdaq 100: -719 mln Dow 30: -535 mln Mag 7: -426 mln")
        self.assertEqual(b["sp500_musd"], -2229.0)
        c = moc.parse_imbalance("MOC Imbalance\n\nS&P 500: +614 mln\nNasdaq 100: +34 mln\nDow 30: +409 mln\nMag 7: +211 mln")
        self.assertEqual((c["sp500_musd"], c["ndx_musd"], c["dow_musd"], c["mag7_musd"]), (614.0, 34.0, 409.0, 211.0))
        self.assertIsNone(moc.parse_imbalance("MOO IMBALANCE S&P 500: 76.1 MLN"))
        self.assertIsNone(moc.parse_imbalance("MOC Imbalance | FJ"))

    def test_find_imbalance_picks_the_right_day(self):
        page = ('x<div class="tgme_widget_message_wrap"><div>MOC IMBALANCE S&amp;P 500: 2030.2 MLN NASDAQ 100: 1.0 MLN</div>'
                '<time datetime="2026-11-30T20:51:01+00:00"></time></div>'
                '<div class="tgme_widget_message_wrap"><div>MOO IMBALANCE S&amp;P 500: 76.1 MLN</div><time datetime="2026-12-01T14:31:05+00:00"></time></div>'
                '<div class="tgme_widget_message_wrap"><div>MOC IMBALANCE S&amp;P 500: 614 MLN NASDAQ 100: 34 MLN</div><time datetime="2026-12-01T20:51:02+00:00"></time></div>')
        self.assertEqual(moc.find_imbalance(page, "2026-12-01")["sp500_musd"], 614.0)
        self.assertEqual(moc.find_imbalance(page, "2026-11-30")["sp500_musd"], 2030.2)
        self.assertIsNone(moc.find_imbalance(page, "2026-12-02"))

    def test_reads_show_no_direction_without_evidence(self):
        stats = {"rules": [
            {"id": "H1", "kind": "with_day", "name": "a", "status": "NO EVIDENCE", "from": "15:30"},
            {"id": "H4F", "kind": "against_day", "name": "b", "status": "EXPLORATORY", "from": "15:50"},
            {"id": "H5", "kind": "with_jump", "name": "c", "status": "PASS", "min_bps": 2.0}]}
        r = {x["id"]: x for x in moc.reads(93.0, None, stats, "15:41")}
        self.assertEqual(r["H1"]["direction"], 0)
        self.assertFalse(r["H4F"]["applies_now"])                                # not before 15:50
        self.assertFalse(r["H5"]["applies_now"])                                 # no jump yet
        r = {x["id"]: x for x in moc.reads(93.0, -12.2, stats, "15:52")}
        self.assertEqual((r["H4F"]["direction"], r["H4F"]["applies_now"]), (0, True))   # EXPLORATORY: no arrow
        self.assertEqual((r["H5"]["direction"], r["H5"]["applies_now"]), (-1, True))
        self.assertFalse({x["id"]: x for x in moc.reads(93.0, 1.0, stats, "15:52")}["H5"]["applies_now"])   # jump under 2 bps


class TestPollAndState(Base):
    def test_maybe_poll_only_in_window_and_throttled(self):
        c = FakeClient()
        self.assertFalse(moc.maybe_poll(c, at(11, 0)))
        self.assertEqual(c.calls, [])
        self.assertTrue(moc.maybe_poll(c, at(15, 30, 2)))
        self.assertFalse(moc.maybe_poll(c, at(15, 30, 5)))                       # inside POLL_SEC (wall clock)
        self.assertEqual(c.calls, ["SPXW"])
        self.assertEqual(len(moc.ticks_for("2026-12-01")), 1)

    def test_close_recorded_once(self):
        c = FakeClient(spot=7404.74)
        self.assertFalse(moc.maybe_poll(c, at(16, 1, 0)))
        self.assertTrue(moc.maybe_poll(c, at(16, 6, 0)))
        self.assertFalse(moc.maybe_poll(c, at(16, 11, 0)))
        t = moc.ticks_for("2026-12-01")
        self.assertEqual([x["phase"] for x in t], ["close"])
        self.assertEqual(moc.marks(t)["close"], 7404.74)

    def test_vendor_failure_never_raises_and_is_recorded(self):
        c = FakeClient(fail=True)
        self.assertTrue(moc.maybe_poll(c, at(15, 40, 0)))
        t = moc.ticks_for("2026-12-01")
        self.assertIsNone(t[0]["spx"])
        self.assertIn("failed", t[0]["src"]["bullflow"])

        class Boom:
            def netgex(self, t):
                raise KeyboardInterrupt
        moc._last_poll = 0.0
        try:
            moc.maybe_poll(Boom(), at(15, 41, 0))
        except KeyboardInterrupt:
            pass                                                                 # only real interrupts pass through
        bad = moc._prior_close
        moc._prior_close = lambda day: (_ for _ in ()).throw(ValueError("x"))
        moc._last_poll = 0.0
        self.assertFalse(moc.maybe_poll(FakeClient(), at(15, 42, 0)))            # swallowed, collector keeps going
        moc._prior_close = bad

    def test_imbalance_fetched_after_1550_and_saved(self):
        moc._fetch_imbalance = lambda day: {"sp500_musd": 614.0, "ndx_musd": 34.0, "posted_at": "2026-12-01T20:51:02+00:00", "raw": "x"}
        moc.maybe_poll(FakeClient(), at(15, 49, 0))
        self.assertIsNone(moc.imbalance_for("2026-12-01"))
        moc.maybe_poll(FakeClient(), at(15, 51, 0))
        self.assertEqual(moc.imbalance_for("2026-12-01")["sp500_musd"], 614.0)

    def test_state_for_today_example(self):
        day = "2026-12-01"
        base = {"src": {"bullflow": "ok"}, "gex": {"net": 1.6e10, "sign": "positive", "n": 3, "top": [{"strike": 7400.0, "net": 2.8e9}],
                                                   "biggest_below": 7400.0, "biggest_above": 7420.0}}
        for et, ph, px in (("15:30:01", "window", 7410.00), ("15:49:58", "window", 7416.78), ("15:52:01", "window", 7407.76)):
            moc.save_tick(day, et, ph, px, 7344.50, {**base, "options": moc._option_quotes(px, day)})
        moc.save_tick(day, "16:01:06", "close", 7404.74, 7344.50, base)
        moc.save_imbalance(day, {"sp500_musd": 614.0, "ndx_musd": 34.0, "dow_musd": 409.0, "mag7_musd": 211.0, "raw": "paste"}, source="manual")
        s = moc.state(at(16, 2, 0))
        self.assertEqual(s["marks"]["p1550"], 7416.78)
        self.assertAlmostEqual(s["marks"]["jump_pts"], -9.02, places=2)
        self.assertEqual(s["marks"]["close"], 7404.74)
        self.assertEqual(s["imbalance"]["sp500_musd"], 614.0)
        self.assertGreater(s["letf"]["total_usd"], 0)                            # up day -> forced buying
        self.assertAlmostEqual(s["day_move_bps"], (7404.74 - 7344.5) / 7344.5 * 1e4, places=0)
        h = s["history"][0]
        self.assertEqual(h["day"], day)
        self.assertTrue(h["faded_day"])                                          # up day, last 10 minutes down
        self.assertTrue(h["jump_continued"])
        self.assertAlmostEqual(h["last10_pts"], -12.04, places=2)
        import json
        json.dumps(s)                                                            # the web layer must be able to serialise it

    def test_state_with_no_ticks(self):
        s = moc.state(at(10, 0, 0, day=(2026, 12, 2)))
        self.assertIsNone(s["spx"])
        self.assertEqual(s["n_ticks"], 0)
        self.assertIsNone(s["letf"])
        self.assertTrue(all(not r["applies_now"] for r in s["reads"]))


class TestTelegramRead(unittest.TestCase):
    OPTS = [{"symbol": "XSP261201P00741000", "root": "XSP", "right": "P", "strike": 741.0, "strike_spx": 7410.0,
             "bid": 0.25, "ask": 0.27, "mult": 10.0},
            {"symbol": "XSP261201C00741000", "root": "XSP", "right": "C", "strike": 741.0, "strike_spx": 7410.0,
             "bid": 0.24, "ask": 0.26, "mult": 10.0}]

    def test_calendar(self):
        self.assertEqual(moc.session_type(date(2026, 12, 25)), "closed")
        self.assertEqual(moc.session_type(date(2026, 12, 24)), "half")
        self.assertEqual(moc.session_type(date(2026, 12, 5)), "closed")       # Saturday
        self.assertEqual(moc.session_type(date(2026, 12, 2)), "full")

    def test_fade_lean_needs_quarter_percent(self):
        self.assertEqual(moc.fade_lean(93.0), -1)
        self.assertEqual(moc.fade_lean(-30.0), 1)
        self.assertEqual(moc.fade_lean(20.0), 0)
        self.assertEqual(moc.fade_lean(None), 0)

    def test_straddle_in_spx_points(self):
        self.assertAlmostEqual(moc.straddle_pts(self.OPTS), 5.3)
        self.assertIsNone(moc.straddle_pts(self.OPTS[:1]))

    def test_text_lean_side_only_and_labels(self):
        t, rec = moc.telegram_text("2026-12-01", "15:48", 7412.7, 93.0, "positive", None, list(self.OPTS), {"n": 3, "hits": 2})
        self.assertEqual(rec["lean"], -1)
        self.assertIn("LOWER", t)
        self.assertIn("EXPLORATORY", t)
        self.assertIn("not a recommendation", t)
        self.assertNotIn("741C", t)                                            # calls hidden when the lean is lower
        self.assertEqual(rec["best"]["right"], "P")
        self.assertAlmostEqual(rec["typical_pts"], round(7.7 * 7412.7 / 1e4, 1))

    def test_text_no_lean_shows_both_sides(self):
        t, rec = moc.telegram_text("2026-12-01", "15:48", 7412.7, 10.0, None, None, list(self.OPTS))
        self.assertEqual(rec["lean"], 0)
        self.assertIn("741P", t)
        self.assertIn("741C", t)
        self.assertIsNone(rec["best"])

    def test_forward_count_starts_at_amendment(self):
        rows = [{"day": "2026-12-01", "day_move_bps_1550": 98.0, "faded_day": True},
                {"day": "2026-12-02", "day_move_bps_1550": 40.0, "faded_day": True},
                {"day": "2026-12-03", "day_move_bps_1550": -30.0, "faded_day": False},
                {"day": "2026-12-04", "day_move_bps_1550": 10.0, "faded_day": True}]
        self.assertEqual(moc.forward_fade_count(rows), {"n": 2, "hits": 1})


class TestPageExtras(unittest.TestCase):
    def test_pin_is_biggest_abs_strike(self):
        g = {"top": [{"strike": 7400.0, "net": 5.0}, {"strike": 7420.0, "net": -9.0}]}
        self.assertEqual(moc.pin_of(g, 7412.7), {"strike": 7420.0, "dist_pts": 7.3})
        self.assertIsNone(moc.pin_of(None, 7412.7))

    def test_extras_imbalance_surprise(self):
        e = moc.extras("2026-12-01", 7412.7, None, [], {"sp500_musd": 614.0}, 810e6)
        self.assertEqual(e["imbalance_ctx"], {"vs_typical": 0.38, "expected_letf_musd": 810, "surprise_musd": -196})
        self.assertEqual(e["session"], "full")
        self.assertEqual(e["fade_forward"]["from"], moc.FADE_FROM)


class TestHalfDay(unittest.TestCase):
    def test_phase_shifts_three_hours_on_a_13_00_close(self):
        et = moc.ET
        self.assertEqual(moc.phase(datetime(2026, 12, 24, 12, 35, tzinfo=et)), "window")
        self.assertEqual(moc.phase(datetime(2026, 12, 24, 15, 35, tzinfo=et)), "off")
        self.assertEqual(moc.phase(datetime(2026, 12, 24, 13, 10, tzinfo=et)), "close")
        self.assertEqual(moc.phase(datetime(2026, 12, 25, 15, 35, tzinfo=et)), "off")      # holiday
        self.assertEqual(moc.phase(datetime(2026, 12, 23, 15, 35, tzinfo=et)), "window")   # full day unchanged

    def test_marks_follow_the_half_day_clock(self):
        tk = [{"et": "12:30:00", "phase": "window", "spx": 100.0}, {"et": "12:50:00", "phase": "window", "spx": 101.0},
              {"et": "12:52:00", "phase": "window", "spx": 102.0}]
        m = moc.marks(tk, "2026-12-24")
        self.assertEqual((m["p1530"], m["p1550"], m["p1552"]), (100.0, 101.0, 102.0))
        self.assertIsNone(moc.marks(tk)["p1550"])                                         # no day: full-day clock


if __name__ == "__main__":
    unittest.main()
