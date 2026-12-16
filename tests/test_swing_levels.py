"""Swing card fixes 2026-12-15: level sanity filter, NaN-safe chart JSON, live spot."""
import json
import math

from lib.swing_setups import SwingSetup, levels_sane


def _s(direction, lo, hi, t1, t2, stop):
    s = SwingSetup(setup_type="x", direction=direction, confidence=70, ideal_dte=28, rationale=[])
    s.entry_zone_low, s.entry_zone_high, s.target_1, s.target_2, s.stop = lo, hi, t1, t2, stop
    return s


def test_good_levels_pass():
    assert levels_sane(_s("bullish", 100, 102, 110, 115, 95))
    assert levels_sane(_s("bearish", 98, 100, 90, 85, 105))


def test_twlo_negative_targets_rejected():
    # TWLO 12-15 weekly coil: T1 -36, T2 -136, stop 264 on a 164 entry
    assert not levels_sane(_s("bearish", 164.14, 164.80, -36.13, -136.43, 264.77))


def test_qqq_target_inside_entry_rejected():
    # QQQ 12-15 gamma squeeze: T1 625 inside the 617.86-630.86 entry zone -> R:R 0
    assert not levels_sane(_s("bearish", 617.86, 630.86, 625.0, 599.0, 652.53))


def test_stop_too_far_rejected():
    assert not levels_sane(_s("bullish", 100, 102, 160, 200, 70))   # 31% stop


def test_nan_rejected():
    assert not levels_sane(_s("bullish", 100, 102, float("nan"), 115, 95))


def test_finite_json_replaces_nan():
    from web.app import _finite_json
    out = _finite_json({"a": float("nan"), "b": [1.0, float("inf"), {"c": 2}], "d": "x"})
    assert out == {"a": None, "b": [1.0, None, {"c": 2}], "d": "x"}
    json.loads(json.dumps(out, allow_nan=False))


def test_spot_never_nan(monkeypatch):
    import lib.live_quote as lq
    import lib.swing_segments as seg

    class Q:
        price = float("nan")
    monkeypatch.setattr(lq, "get_live_quote", lambda t: Q())
    assert seg._yf_current_spot("QQQ") is None
    Q.price = 626.5
    assert seg._yf_current_spot("QQQ") == 626.5
