"""Game plan cards (2026-12-02): 15m patterns, 1H picture, ladders."""
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

from lib import game_plan as gp

T0 = datetime(2026, 12, 2, 4, 0)


def bars_from(path, wick=0.1):
    """Closes -> 15m bars: open at the previous close, small wicks."""
    out, prev = [], path[0]
    for i, c in enumerate(path):
        o = prev
        out.append(gp.B(T0 + timedelta(minutes=15 * i), o, max(o, c) + wick, min(o, c) - wick, c))
        prev = c
    return out


def test_double_bottom_forming_then_confirmed():
    down = [110 - i for i in range(10)]                 # 110 -> 101
    path = down + [100, 102, 104, 106, 104, 102, 100.1, 101.5, 103, 104.5]
    p = gp.find_pattern(bars_from(path))
    assert p and p["name"] == "Double bottom" and p["bias"] == "bull"
    assert p["status"] == "Forming" and 105.5 < p["trigger"] < 106.5
    p2 = gp.find_pattern(bars_from(path + [106, 107.5]))
    assert p2["name"] == "Double bottom" and p2["status"] == "Confirmed"
    assert p2["target"] > p2["trigger"] > p2["invalid"]


def test_head_and_shoulders_is_mirrored():
    up = [90 + i for i in range(10)]                    # 90 -> 99
    path = up + [100, 98, 96, 98, 103, 99, 96.2, 98, 100.2, 98, 96.5, 95]
    p = gp.find_pattern(bars_from(path))
    assert p and p["bias"] == "bear"
    assert p["name"] in ("Head and shoulders", "Double top")
    assert p["trigger"] < 97 and p["target"] < p["trigger"]


def test_bull_flag():
    path = [100, 100.2, 100.1, 100.3, 100.2, 100.4, 100.3, 100.5, 101.5, 102.8, 104, 105.2,
            104.8, 104.6, 104.5, 104.4]
    p = gp.find_pattern(bars_from(path, wick=0.05))
    assert p and p["name"] == "Bull flag" and p["status"] == "Forming"
    assert p["trigger"] <= 105.3 and p["target"] > p["trigger"]


def test_no_pattern_on_a_flat_tape():
    assert gp.find_pattern(bars_from([100 + (i % 2) * 0.02 for i in range(30)], wick=0.01)) is None


def test_bigger_picture_sweep_and_weekly_break():
    chart = NS(pdh=110.0, pdl=100.0, pmh=None, pml=None)
    h1 = [gp.B(T0, 101, 101.5, 99.2, 100.8)]            # wick under PDL, close back above
    pic = gp.bigger_picture(101.0, chart, h1, pwh=115.0, pwl=95.0)
    assert pic["text"] == "swept yesterday's low on the 1H" and pic["level"] == 100.0
    pic2 = gp.bigger_picture(116.0, chart, h1, pwh=115.0, pwl=95.0)
    assert pic2["text"] == "broke last week's high on the 1H" and pic2["side"] == "above"


def test_ladders_merge_and_order():
    above, below = gp.ladders(738.94, [(739.78, "trigger"), (739.80, "PMH"), (741.23, "PDH"),
                                      (735.58, "PML"), (700.0, "far")])
    assert above[0]["price"] == 739.78 and "PMH" in above[0]["label"]   # merged within 4 bps
    assert [x["price"] for x in above] == sorted(x["price"] for x in above)
    assert below[0]["price"] < 738.94 and len(below) == 3


def test_resample_15m():
    m5 = [NS(t=T0 + timedelta(minutes=5 * i), o=1, h=1 + i, l=1 - i * 0.1, c=1 + i * 0.5) for i in range(6)]
    b = gp.resample(m5, 15)
    assert len(b) == 2 and b[0].h == 3 and b[0].c == 2.0 and b[1].t == T0 + timedelta(minutes=15)
