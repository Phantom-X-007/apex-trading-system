"""Trading desk arithmetic: average-cost closed positions, flips, win rates, and the live account read from exchange fills."""
from __future__ import annotations

import pytest

from apex.app import trading as T


def test_a_round_trip_closes_with_its_realised_pnl():
    L = T.Ledger("b")
    L.fill("t1", "BTC", 1, 1.0, 100.0)
    L.fill("t2", "BTC", 1, 1.0, 110.0)                   # avg 105
    L.fill("t3", "BTC", -1, 0.5, 120.0)                  # +7.5 realised, still open
    assert not L.closed and L.pos["BTC"]["avg"] == pytest.approx(105.0)
    L.fill("t4", "BTC", -1, 1.5, 90.0)                   # -22.5 on the rest
    c = L.closed[0]
    assert c["pnl"] == pytest.approx(7.5 - 22.5) and c["side"] == "long" and c["opened"] == "t1" and c["closed"] == "t4"
    assert "BTC" not in L.pos


def test_a_flip_closes_one_side_and_opens_the_other():
    L = T.Ledger("b")
    L.fill("t1", "ETH", -1, 2.0, 50.0)
    L.fill("t2", "ETH", 1, 3.0, 40.0)                    # closes the short at +20, opens a 1.0 long at 40
    assert L.closed[0]["pnl"] == pytest.approx(20.0) and L.closed[0]["side"] == "short"
    p = L.open_positions({"ETH": 45.0})[0]
    assert p["side"] == "long" and p["qty"] == pytest.approx(1.0) and p["upnl"] == pytest.approx(5.0)


def test_win_rate_and_profit_factor():
    s = T.stats([{"pnl": 10}, {"pnl": -5}, {"pnl": 5}, {"pnl": -5}])
    assert s["win_rate"] == 0.5 and s["realized"] == 5 and s["profit_factor"] == pytest.approx(1.5)
    assert T.stats([])["win_rate"] is None


def test_the_live_account_uses_the_exchanges_closed_pnl_net_of_fees(monkeypatch):
    fills = [
        {"time": 1_763_280_000_000, "coin": "SOL", "dir": "Open Long", "side": "B", "px": "100", "sz": "2", "closedPnl": "0", "fee": "0.1"},
        {"time": 1_763_283_600_000, "coin": "SOL", "dir": "Close Long", "side": "A", "px": "105", "sz": "1", "closedPnl": "5", "fee": "0.05"},
        {"time": 1_763_283_700_000, "coin": "SOL", "dir": "Close Long", "side": "A", "px": "107", "sz": "1", "closedPnl": "7", "fee": "0.05"},
        {"time": 1_763_290_000_000, "coin": "XRP", "dir": "Close Short", "side": "B", "px": "2", "sz": "10", "closedPnl": "-3", "fee": "0.02"},
    ]
    monkeypatch.setattr(T.D, "live_testnet_account", lambda: {"account_value": 1000.0, "upnl": 1.5, "positions": []})
    out = T.live_account(address="0x" + "a" * 40, info=lambda body: fills)
    assert out["ok"] and out["stats"]["closed"] == 2                      # two SOL closes in one hour are one closed position
    sol = [c for c in out["closed"] if c["coin"] == "SOL"][0]
    assert sol["pnl"] == pytest.approx(12 - 0.1) and sol["qty"] == pytest.approx(2)
    assert out["stats"]["wins"] == 1 and out["stats"]["fees"] == pytest.approx(0.22)
    assert out["feed"][0]["coin"] == "XRP"                                 # newest first
