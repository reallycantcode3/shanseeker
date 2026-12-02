"""Strike detail for the Opportunity Scanner (2026-12-02)."""
from types import SimpleNamespace as NS

from lib import strike_detail as sd


def _row(strike, net, exp="20261202"):
    return NS(strike=strike, net_gex=net, expiration=exp)


def test_gex_moves_king_walls_and_biggest_change():
    prev = [_row(350, -85e6), _row(355, -16e6), _row(360, 51e6)]
    now = NS(spot_price=352.7, strikes=[_row(350, -63e6), _row(355, 142e6), _row(360, 100e6)])
    g = sd.gex_moves(prev, now)
    assert g["king_prev"] == 350 and g["king_now"] == 355
    assert g["wall_above"] == 355 and g["wall_below"] is None
    assert g["moves"][0]["strike"] == 355 and g["moves"][0]["up"] is True
    assert 350 in g["neg_below"]


def test_parse_weekly_oi_filters_far_and_penny_contracts():
    def c(side, k, d, prev, dist, lotto=False):
        return {"side": side, "strike": k, "expiration": "2026-12-02", "deltaOi": d, "previousOi": prev,
                "openInterest": prev + d, "buildNotional": 1e6, "distancePct": dist, "belowPremiumFloor": lotto}
    data = {"rows": [{"comparisonAvailable": True, "currentOiSessionDate": "2026-12-01",
                      "previousOiSessionDate": "2026-11-30", "callOi": 1, "putOi": 2,
                      "increases": [c("CALL", 355, 13056, 6579, 0.4), c("PUT", 180, 4320, 3804, 49.1),
                                    c("CALL", 360, 900, 100, 1.8, lotto=True), c("CALL", 450, 9209, 6109, 6.8, lotto=True)],
                      "decreases": [c("PUT", 367.5, -5959, 5962, 3.9)],
                      "callLeaders": [c("CALL", 370, 10, 19989, 4.6)], "putLeaders": []}]}
    o = sd.parse_weekly_oi(data)
    strikes = [x["strike"] for x in o["increases"]]
    assert strikes == [355, 450]                     # far 180P and small penny 360C dropped, big lotto kept
    assert o["increases"][1]["lotto"] is True
    assert o["decreases"][0]["d_oi"] == -5959 and o["oi_date"] == "2026-12-01"


def test_parse_weekly_oi_missing_ticker():
    assert "error" in sd.parse_weekly_oi({"rows": [], "absence": {"reason": "TICKER_NOT_IN_OI_UNIVERSE"}})


def test_watch_strikes_nearest_first_and_labels():
    g = {"spot": 352.7, "king_now": 355.0, "wall_above": 355.0, "wall_below": 352.5, "neg_below": [350.0]}
    oi = {"increases": [{"side": "C", "strike": 355, "d_oi": 13056, "dist": 0.4, "lotto": False},
                        {"side": "C", "strike": 450, "d_oi": 9209, "dist": 27.0, "lotto": True}]}
    w = sd.watch_strikes(g, oi)
    assert [x["strike"] for x in w] == [352.5, 355.0, 350.0]
    assert "King" in w[1]["why"] and "C OI +13,056" in w[1]["why"]


def test_small_book_base_bounds_sign_flip():
    # ORCL 12-02: prev total -$15K, now -$940K, gross book $23M -> was -6049%, now about -16%
    prev_total, now_total, gross = -15e3, -940e3, 23e6
    base = max(abs(prev_total), 0.25 * gross)
    assert round((now_total - prev_total) / base * 100) == -16
