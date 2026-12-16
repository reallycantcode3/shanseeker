"""Sector ETF rotation (2026-12-15): stock->ETF map, tide votes, pick annotation."""
from lib.etf_rotation import etf_for, tide_from, annotate


def test_etf_map():
    assert etf_for("JPM") == "XLF"
    assert etf_for("NVDA") == "SMH"
    assert etf_for("META") == "XLC"
    assert etf_for("KO") == "XLP"
    assert etf_for("FCX") == "XLB"
    assert etf_for("DAL") == "XLI"
    assert etf_for("XOM") == "XLE"
    assert etf_for("XLF") is None          # an ETF has no parent tide
    assert etf_for("COIN") is None         # crypto/spec: no sector ETF


def test_tide_votes():
    assert tide_from(0.5, 3.0, "bullish")[0] == "bullish"
    assert tide_from(-0.5, -3.0, "mixed")[0] == "bearish"
    assert tide_from(0.5, -3.0, "bullish")[0] == "mixed"       # one vote against
    assert tide_from(0.1, 0.5, "mixed")[0] == "mixed"          # no votes
    # thin flow (< $2M gross) loses its vote
    assert tide_from(1.0, 3.0, "mixed", gross_5d=3e5)[1] == ["rs+"]


def test_annotate_with_against():
    board = {"date": "2026-12-15", "rows": [
        {"etf": "XLF", "tide": "bearish", "flow_lean": -0.6},
        {"etf": "SMH", "tide": "mixed", "flow_lean": 0.0}]}
    picks = [{"ticker": "JPM", "direction": "bullish"}, {"ticker": "GS", "direction": "bearish"},
             {"ticker": "NVDA", "direction": "bullish"}, {"ticker": "COIN", "direction": "bullish"}]
    annotate(picks, board)
    assert [p["etf_align"] for p in picks] == ["against", "with", "mixed", None]
    assert picks[0]["sector_etf"] == "XLF" and picks[0]["etf_tide"] == "bearish"
