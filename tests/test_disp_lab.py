"""DISP_LAB_1208: 1h + 15m fires (2026-12-08 night). No network: chain/has_expiry are stubbed."""
import time
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from lib import disp_lab, rh_quotes, snapshots


@pytest.fixture
def db(tmp_path, monkeypatch):
    p = Path(tmp_path) / "t.db"
    monkeypatch.setattr(snapshots, "DB_PATH", p)
    now = time.time()
    rows = [(1, "disp_retrace_15m", "AAPL", "bullish", now - 600, 100, 99, 101, 1, "shown", "t1"),
            (2, "disp_retrace_1h", "AAPL", "bullish", now - 300, 100, 99, 101, 1, "shown", None),
            (3, "disp_retrace_15m", "AAPL", "bullish", now - 60, 100, 99, 101, 1, "quiet", None)]
    with snapshots.connect() as c:        # full app schema, then any columns the lab reads that it lacks
        have = {r[1] for r in c.execute("PRAGMA table_info(alerts_log)")}
        for col in ("entry_spot", "plan_stop", "plan_t1", "plan_rr", "visibility", "plan_result",
                    "context_json", "contract_json", "option_symbol_at_fire"):
            if col not in have:
                c.execute(f"ALTER TABLE alerts_log ADD COLUMN {col}")
        req = [r[1] for r in c.execute("PRAGMA table_info(alerts_log)") if r[3] and r[4] is None and not r[5]]
        cols = ["id", "setup_type", "ticker", "direction", "fired_at", "entry_spot", "plan_stop", "plan_t1",
                "plan_rr", "visibility", "plan_result"]
        extra = [x for x in req if x not in cols]
        for r in rows:
            c.execute(f"INSERT INTO alerts_log ({','.join(cols + extra)}) VALUES ({','.join('?' * (len(cols) + len(extra)))})",
                      (*r, *([0] * len(extra))))
    monkeypatch.setattr(disp_lab, "_ready", False)
    monkeypatch.setattr(disp_lab, "_exp_cache", {})
    monkeypatch.setattr(rh_quotes, "has_expiry", lambda t, e, c: True)
    chain_q = [{"symbol": f"O:AAPL{d}", "strike": 90 + d, "delta": dl, "bid": 1.0, "ask": 1.1, "mid": 1.05}
               for d, dl in enumerate((0.85, 0.70, 0.60, 0.50, 0.35))]
    monkeypatch.setattr(rh_quotes, "chain", lambda *a, **k: chain_q)
    return p


def _geo(tf):
    return {"zone_top": 101, "zone_bottom": 99, "fifty": 100, "ev_stop": 98.5, "ev_t1": 102, "body_mult": 3,
            "vol_ratio": 2, "direction": "bullish", "tf": tf}


def test_register_accepts_15m_and_1h_only(monkeypatch):
    got = []
    monkeypatch.setattr(disp_lab, "_start", lambda: None)
    monkeypatch.setattr(disp_lab._q, "put", lambda item: got.append(item))
    ev = SimpleNamespace(zone_top=1, zone_bottom=0, fifty_pct=0.5, stop=0, target_1=2, body_mult=3,
                         disp_vol_ratio=2, direction="bullish")
    for tf in ("15m", "1h", "daily"):
        disp_lab.register(7, "aapl", SimpleNamespace(timeframe=tf, **vars(ev)))
    assert [g[3]["tf"] for g in got] == ["15m", "1h"]


def test_15m_fire_logs_two_legs_and_counts_its_own_setup(db):
    disp_lab._fire(3, "AAPL", _geo("15m"))
    with snapshots.connect() as c:
        f = dict(c.execute("SELECT * FROM disp_lab_fire WHERE alert_id=3").fetchone())
        legs = sorted(r["leg"] for r in c.execute("SELECT leg FROM disp_lab_leg WHERE alert_id=3"))
    assert f["setup_type"] == "disp_retrace_15m"
    assert f["fire_nth"] == 2 and f["prev_fire_state"] == "t1"     # the 1h fire in between is not counted
    assert legs == ["itm_0d_85", "itm_4d_70"]


def test_1h_fire_keeps_all_legs(db):
    disp_lab._fire(2, "AAPL", _geo("1h"))
    with snapshots.connect() as c:
        n = c.execute("SELECT count(*) FROM disp_lab_leg WHERE alert_id=2").fetchone()[0]
        f = dict(c.execute("SELECT setup_type, fire_nth FROM disp_lab_fire WHERE alert_id=2").fetchone())
    assert n == len(disp_lab.LEGS) and f == {"setup_type": "disp_retrace_1h", "fire_nth": 1}
    s = disp_lab.summary(date.today().isoformat())
    assert s["by_setup"] == {"disp_retrace_1h": 1}
