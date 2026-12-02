"""Flow is a veto (2026-12-02): no flow passes, opposing flow fails, aligned flow passes."""
from types import SimpleNamespace as NS

from lib import signal_plan as sp


def _alert(is_call, premium=600_000, name="Sizable Sweep", sym="O:AAPL261204C00355000"):
    return {"is_call": is_call, "alert_premium": premium, "alert_name": name, "symbol": sym,
            "underlying": "AAPL", "captured_at": 1796220000.0}


def _ck(alerts, direction="bullish"):
    a = NS(regime="positive", spot_price=353.0, aggregates=[], strikes=[])
    return sp.checklist("level_rejection", direction, 353.0, a, None, alerts)


def test_no_flow_passes():
    c = _ck([])
    assert c["flow"] is True and c["flow_state"] == "none"


def test_aligned_flow_passes():
    c = _ck([_alert(True), _alert(True)])
    assert c["flow"] is True and c["flow_state"] == "aligned"


def test_opposing_flow_vetoes():
    c = _ck([_alert(False, sym="O:AAPL261204P00350000"), _alert(False, sym="O:AAPL261204P00350000")])
    assert c["flow"] is False and c["flow_state"] == "opposing"


def test_shown_without_adr_needs_votes_and_rr():
    ck = {"votes": 3, "adr": False}
    assert sp.visibility(ck, {"rr": 3.2}) == "shown"
    assert sp.visibility(ck, {"rr": 2.9}) == "quiet"
    assert sp.visibility({"votes": 2, "adr": True}, {"rr": 5}) == "quiet"
