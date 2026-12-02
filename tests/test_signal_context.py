"""Fire-time context (2026-12-02)."""
from types import SimpleNamespace as NS
from unittest import mock

from lib import signal_context as sc


def _chart(**kw):
    base = dict(vwap_position="above", vwap_distance_pct=0.4, trend="bullish", trend_strength="strong",
                rsi14=61.2, rsi_state="neutral", volume_ratio=1.3, volume_state="heavy", atr_pct=1.9,
                volatility_state="normal", adr=6.0, today_high=355.0, today_low=350.5,
                adr_upper=356.0, adr_lower=350.0, pdh=351.72, pdl=348.45,
                minutes_since_today_high=12, minutes_since_today_low=55, last_candle_state="bullish_engulfing")
    base.update(kw)
    return NS(**base)


def test_context_long_with_vwap_trend_and_adr():
    with mock.patch("lib.chart_analyzer.analyze_chart", return_value=_chart(vwap_position="below")), \
         mock.patch("lib.premarket_scanner.latest_scan_report", return_value={}), \
         mock.patch("lib.game_plan.plan_for", return_value=None):
        c = sc.build_context("AAPL", "bullish", 353.0, _chart(), None)
    assert c["with_vwap"] is True and c["with_trend"] is True
    assert c["spy_aligned"] is False and c["spy_vwap_side"] == "below"
    assert c["adr_used_pct"] == 75 and c["adr_pos"] == 0.5
    assert c["pd_zone"] == "above PDH" and "time_bucket" in c


def test_context_short_against_and_game_plan_agree():
    gp = {"pattern": {"name": "Double top", "bias": "bear", "status": "Forming"}, "picture": {"bias": "bear"}}
    with mock.patch("lib.chart_analyzer.analyze_chart", return_value=None), \
         mock.patch("lib.premarket_scanner.latest_scan_report", return_value={}), \
         mock.patch("lib.game_plan.plan_for", return_value=gp):
        c = sc.build_context("AAPL", "bearish", 353.0, _chart(), None)
    assert c["with_vwap"] is False and c["with_trend"] is False
    assert c["gp_agrees"] is True and c["gp_pattern"] == "Double top"
    assert "spy_aligned" not in c


def test_context_never_raises_on_missing_inputs():
    with mock.patch("lib.chart_analyzer.analyze_chart", side_effect=RuntimeError("boom")), \
         mock.patch("lib.premarket_scanner.latest_scan_report", side_effect=RuntimeError("boom")), \
         mock.patch("lib.game_plan.plan_for", side_effect=RuntimeError("boom")):
        c = sc.build_context("ZZZ", "bullish", 10.0, None, None)
    assert set(c) <= {"time_bucket", "minutes_since_open"}
