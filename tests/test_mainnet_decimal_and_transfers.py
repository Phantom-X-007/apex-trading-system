from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest

from apex.core_bridge import notional_ok
from apex.desk.execution import Order
from apex.live import mainnet as M
from apex.live import oms_switches as sw
from apex.risk_guardrails import adjust_risk_for_transfers
from tests.test_mainnet_spot_leg import ADDR, CID, V, arm


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(M, "sent_price", lambda ex, sym, mid, side: mid)


@pytest.mark.parametrize("cap", [str(M.MIN_EQUITY_USD), str(M.HARD_CAP_USD)])
def test_cap_endpoints_are_stored_as_json_floats(cap):
    assert M.set_config({"cap_usd": cap})["cap_usd"] == float(cap)
    assert type(M._load(M.CONFIG)["cap_usd"]) is float


@pytest.mark.parametrize("cap", ["99.9999999999999999", "250000.0000000000001", "NaN", "Inf", True, "1e400"])
def test_cap_rejects_invalid_values_before_rounding(cap):
    with pytest.raises(ValueError, match="cap must be between"):
        M.set_config({"cap_usd": cap})
    assert not M.CONFIG.exists()


def test_spot_budget_and_whole_sale_floor():
    arm()
    v = V(hype=0.3, usdc=0.3, used=0.1499, lev=2)
    spot = M.MainnetSpot(v)
    M._save(spot.path, {"outside": 0.1})
    assert spot.free_cash() == 0.0001
    assert spot.holding() == 0.2
    assert spot.trade(-1, 1, 40, CID) == (True, "")
    v.fail_reads = True
    assert v.ex.orders[0][2] == 0.2
    assert spot.holding() == 0.0


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf"), True])
def test_spot_rejects_invalid_balances_and_sale_price(bad):
    arm()
    with pytest.raises(RuntimeError):
        M.MainnetSpot(V(hype=bad)).holding()
    with pytest.raises(RuntimeError):
        M.MainnetSpot(V(used=bad)).free_cash()
    v = V(hype=1)
    spot = M.MainnetSpot(v)
    M._save(spot.path, {"outside": 0.0})
    assert not spot.trade(-1, 1, bad, CID)[0]
    assert not v.ex.orders


@pytest.mark.parametrize("qty, expected", [
    ("0.099999", False), ("0.0999999999999999999999", False), ("0.100000", True),
])
def test_spot_and_perp_rounded_notional_matches_bridge(monkeypatch, qty, expected):
    arm()
    v = V(mid=100)
    monkeypatch.setattr(v.ex, "amount_to_precision", lambda sym, q: qty)
    if qty != "0.0999999999999999999999":  # The native bridge supports up to eight decimal places.
        assert notional_ok("100", qty) is expected
    assert M.MainnetSpot(v).trade(1, 0.1, 100, CID)[0] is expected

    perp = M.MainnetVenue(v.ex, ADDR, 1000)
    monkeypatch.setattr(perp, "openable", lambda: {"HYPE"})
    monkeypatch.setattr(perp, "real_account", lambda: (1000.0, {}, 0.0))
    monkeypatch.setattr(perp, "leverage", lambda coin: 1.0)
    order = Order("HYPE", 1, 0.1, False, 100, "0x" + "2" * 32)
    monkeypatch.setattr(perp, "fresh", lambda o: (Order(o.coin, o.side, o.qty, o.reduce_only, 100.1, o.cloid), ""))
    assert perp.submit(order).ok is expected
    if not expected:
        assert perp.submit(Order("HYPE", -1, 0.1, True, 100, CID)).ok


def test_naked_short_at_decimal_room_boundary():
    v = M.MainnetVenue(V().ex, ADDR, 100)
    v.hedge = SimpleNamespace(holding=lambda: 0.1)
    v._acct = {"equity": 90}
    assert v._naked(Order("HYPE", -1, Decimal("0.15000015"), False, 100, CID)) == ""
    assert v._naked(Order("HYPE", -1, Decimal("0.15000015000000000001"), False, 100, CID)).startswith("naked short refused")


def test_margin_ceiling_uses_the_decimal_order_addition(monkeypatch):
    arm()
    monkeypatch.setattr(sw, "MARGIN_INCLUDE_ORDER", True)
    ex = V().ex
    v = M.MainnetVenue(ex, ADDR, 1000)
    monkeypatch.setattr(v, "openable", lambda: {"HYPE"})
    monkeypatch.setattr(v, "real_account", lambda: (1000.0, {}, 0.79))
    monkeypatch.setattr(v, "leverage", lambda coin: 1.0)
    order = Order("HYPE", 1, 0.1, False, 100, CID)
    monkeypatch.setattr(ex, "amount_to_precision", lambda sym, q: "0.10000000000000000001")
    assert v.submit(order).error.startswith(M.MARGIN_SKIP)
    monkeypatch.setattr(ex, "amount_to_precision", lambda sym, q: "0.1")
    assert v.submit(order).ok
    assert v.margin_use() == 0.8


@pytest.mark.parametrize("kind", ["internalTransfer", "subAccountTransfer", "spotTransfer"])
@pytest.mark.parametrize("incoming", [True, False])
def test_addressed_transfer_direction_and_replay(kind, incoming):
    peer = "0x" + "b" * 40
    user, dest = (peer, ADDR.upper()) if incoming else (ADDR.upper(), peer)
    delta = {"type": kind, "usdc": "25.25", "user": user, "destination": dest}
    events = [{"time": 2, "hash": "transfer", "delta": delta}]
    risk = {"peak": 100, "day_start": 100, "last": 100, "last_at": "1970-01-01T00:00:00Z"}
    args = {"last_transfer_ms": 0, "day_start_ms": 1, "account_address": ADDR}
    out, net, newest = adjust_risk_for_transfers(risk, events, **args)
    assert (net, newest) == (25.25 if incoming else -25.25, 2)
    assert out["peak"] == out["day_start"] == out["last"] == 100 + net
    assert adjust_risk_for_transfers(out, events, **args) == (out, 0.0, 0)


@pytest.mark.parametrize("to_perp", [True, False])
@pytest.mark.parametrize("mode", ["default", M.UNIFIED])
def test_mainnet_uses_transfer_direction_and_account_mode(monkeypatch, to_perp, mode):
    monkeypatch.setattr(sw, "TRANSFER_ADJUST", True)
    start = {"peak": 100, "day_start": 100}
    M._save(M.RISK, {**start, "real": start})
    M._save(M.TRANSFER_WATERMARK, {"last_ms": 1})
    events = [
        {"time": 2, "delta": {"type": "accountClassTransfer", "toPerp": to_perp, "usdc": "25"}},
        {"time": 3, "delta": {"type": "internalTransfer", "user": ADDR, "destination": "peer", "usdc": "5"}},
    ]
    venue = SimpleNamespace(address=ADDR, non_funding_ledger=lambda since: events)
    net = -5 + (0 if mode == M.UNIFIED else 25 if to_perp else -25)
    assert M._adjust_risk_for_transfers(venue, {}, pd.Timestamp("1970-01-01"), mode=mode) == net
    risk = M._load(M.RISK)
    assert risk["peak"] == risk["real"]["peak"] == 100 + net
    assert M._load(M.TRANSFER_WATERMARK)["last_ms"] == 3


def test_offsetting_transfers_still_rebase_the_current_day(monkeypatch):
    monkeypatch.setattr(sw, "TRANSFER_ADJUST", True)
    day_ms = 86_400_000
    M._save(M.RISK, {"peak": 100, "day_start": 100, "day": "1970-01-02"})
    M._save(M.TRANSFER_WATERMARK, {"last_ms": 1})
    events = [{"time": 2, "delta": {"type": "deposit", "usdc": "25"}},
              {"time": day_ms, "delta": {"type": "withdraw", "usdc": "25"}}]
    venue = SimpleNamespace(address=ADDR, non_funding_ledger=lambda since: events)
    assert M._adjust_risk_for_transfers(venue, {}, pd.Timestamp("1970-01-02")) == 0
    risk = M._load(M.RISK)
    assert (risk["peak"], risk["day_start"]) == (100, 75)
