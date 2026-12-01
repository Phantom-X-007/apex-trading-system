"""The testnet copy's gear: real legs at gear times the runner's size, seen back in the runner's units, and the margin stop on new exposure.
Stand-in exchange and temporary state only; nothing here reaches a network."""
import json
import math

import pytest
import requests

from apex.desk.execution import Order
from apex.live import oms_switches as sw
from apex.live import stack_testnet as tn
from tests.test_testnet_min_order import venue


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network access in an offline test")
    monkeypatch.setattr(requests.Session, "request", refuse)


@pytest.fixture(autouse=True, params=[False, True], ids=["m2_off", "m2_on"])
def margin_include_order(request, monkeypatch):
    """OMS M2 (MARGIN_INCLUDE_ORDER) ships ON since the owner's 2026-12-01 launch sign-off: every gear test runs both ways."""
    monkeypatch.setattr(sw, "MARGIN_INCLUDE_ORDER", request.param)
    return request.param


def geared(tmp_path, held, g, margin=0.10):
    v, ex = venue(tmp_path, held)
    v.gear = g
    v.real_margin_share = lambda: margin
    v._margin_reading = lambda: None if margin is None else (margin * 1000.0, 1000.0, {})    # the same share for OMS M2's reading
    return v, ex


@pytest.mark.parametrize("text,want", [("4", 4.0), ("2.5\n", 2.5), ("0.5", 1.0), ("9", 1.0), ("nan", 1.0), ("inf", 1.0), ("x", 1.0), ("", 1.0)])
def test_the_gear_file_is_read_between_1_and_the_cap_and_anything_else_is_1(tmp_path, text, want):
    p = tmp_path / "gear.txt"
    p.write_text(text, encoding="utf-8")
    assert tn.gear(p) == want


def test_no_gear_file_is_no_gear(tmp_path):
    assert tn.gear(tmp_path / "missing.txt") == 1.0


def test_an_opening_order_goes_at_gear_times_and_its_fill_comes_back_in_runner_units(tmp_path):
    v, ex = geared(tmp_path, {}, 4.0)
    f = v.submit(Order("AAA", 1, 5.0, False, 1.0, "0xa"))
    assert ex.sent[0]["amount"] == pytest.approx(20.0)                       # $5 of the runner's is $20 on the account
    assert f.ok and f.filled_qty == pytest.approx(5.0)
    line = json.loads((tmp_path / tn.FILLS).read_text(encoding="utf-8").splitlines()[0])
    assert line["qty"] == pytest.approx(20.0)                                # the fill log keeps the account's size


def test_the_minimum_is_judged_on_the_geared_size(tmp_path):
    v, _ = geared(tmp_path, {}, 4.0)
    new, why = v.venue_order(Order("AAA", 1, 3.0, False, 1.0, "0xa"), {})
    assert new is not None and new.qty == pytest.approx(3.0) and why == ""   # $12 on the account clears $10
    new, why = v.venue_order(Order("AAA", 1, 2.0, False, 1.0, "0xb"), {})
    assert new is None and "under the $10 minimum" in why                   # $8 does not


def test_a_whole_close_in_runner_units_closes_the_whole_real_position(tmp_path):
    v, ex = geared(tmp_path, {"AAA": 40.0}, 4.0)
    new, _ = v.venue_order(Order("AAA", -1, 10.0, True, 1.0, "0xa"), {"AAA": 10.0})
    assert new is not None and new.qty == pytest.approx(10.0)
    v.submit(new)
    assert ex.sent[0]["amount"] == pytest.approx(40.0) and ex.sent[0]["params"]["reduceOnly"] is True


def test_no_new_exposure_past_the_margin_line_or_when_margin_cannot_be_read(tmp_path):
    for margin in (0.81, None):
        v, ex = geared(tmp_path / str(margin), {}, 4.0, margin=margin)
        f = v.submit(Order("AAA", 1, 5.0, False, 1.0, "0xa"))
        assert not f.ok and f.error.startswith(tn.GEAR_SKIP) and not ex.sent


def test_a_reduction_goes_even_past_the_margin_line(tmp_path):
    v, ex = geared(tmp_path, {"AAA": 40.0}, 4.0, margin=0.95)
    f = v.submit(Order("AAA", -1, 5.0, True, 1.0, "0xa"))
    assert f.ok and ex.sent[0]["amount"] == pytest.approx(20.0)


@pytest.mark.parametrize("margin", [float("nan"), float("inf"), -0.1])
def test_invalid_margin_blocks_openings_but_preserves_reductions(tmp_path, margin):
    v, ex = geared(tmp_path, {"AAA": 40.0}, 4.0, margin=margin)
    assert not v.submit(Order("AAA", 1, 5.0, False, 1.0, "0xa")).ok
    assert not ex.sent
    assert v.submit(Order("AAA", -1, 5.0, True, 1.0, "0xb")).ok
    assert len(ex.sent) == 1


@pytest.mark.parametrize("filled,price", [(0, 1), (None, None), (float("nan"), 1), (2, None)])
def test_unconfirmed_fill_is_not_success_and_is_not_retried(tmp_path, filled, price):
    v, ex = geared(tmp_path, {}, 4.0)
    calls = []
    def response(*args):
        calls.append(args)
        return {"id": "1", "filled": filled, "average": price, "fee": {"cost": 0}}
    ex.create_order = response
    f = v.submit(Order("AAA", 1, 5, False, 1, "0xa"))
    assert not f.ok and "unconfirmed" in f.error
    assert len(calls) == 1
    assert "0xa" in json.loads((v.state / tn.OWNED).read_text())["cloids"]


def test_confirmed_partial_fill_keeps_actual_quantity(tmp_path):
    v, ex = geared(tmp_path, {}, 4.0)
    ex.create_order = lambda *a: {"id": "1", "filled": 8, "average": 1, "fee": {"cost": 0}}
    f = v.submit(Order("AAA", 1, 5, False, 1, "0xa"))
    assert f.ok and f.filled_qty == 2


def test_the_runner_sees_real_legs_divided_by_the_gear():
    class Shadow:
        def account(self):
            return 5.0, {"HYPE": -2.0}

    v = object.__new__(tn.StackTestnetVenue)
    v.shadow, v.gear = Shadow(), 4.0
    v.real_account = lambda: (1000.0, {"AAA": 40.0})
    eq, pos = v.account()
    assert eq == 1005.0 and pos == {"HYPE": -2.0, "AAA": 10.0}             # real equity, real legs in runner units, shadow unchanged


def test_no_gear_leaves_orders_untouched(tmp_path):
    v, ex = venue(tmp_path, {})
    assert v.gear == 1.0 and not math.isnan(v.min_order_usd)
    v.submit(Order("AAA", 1, 12.0, False, 1.0, "0xa"))
    assert ex.sent[0]["amount"] == pytest.approx(12.0)


def balancer(g, real):
    v = object.__new__(tn.StackTestnetVenue)
    v.gear = g
    v.real_coin = lambda c: c in real
    v.no_book = lambda now=None: set()
    return v


def test_a_geared_copy_cuts_its_larger_real_side_to_the_smaller():
    t = {"as_of": "x", "binance_sleeve_perps": {"A": 0.10, "B": -0.20, "C": -0.10, "S": 0.30, "HYPE": -1.0}, "hype_sleeve": {"spot_HYPE": 1.0}}
    out = balancer(4.0, {"A", "B", "C", "HYPE"}).balance_real(t)["binance_sleeve_perps"]
    assert out["A"] == pytest.approx(0.10)
    assert out["B"] == pytest.approx(-0.20 / 3) and out["C"] == pytest.approx(-0.10 / 3)      # shorts 0.30 cut to the longs' 0.10
    assert out["S"] == 0.30 and out["HYPE"] == -1.0                                          # shadow leg and hedge untouched
    assert t["binance_sleeve_perps"]["B"] == -0.20                                           # the input is not changed


def test_balance_leaves_ungeared_or_one_sided_books_alone():
    t = {"as_of": "x", "binance_sleeve_perps": {"A": 0.10, "B": -0.30}, "hype_sleeve": {"spot_HYPE": 0.0}}
    assert balancer(1.0, {"A", "B"}).balance_real(t) == t               # ungeared: no side balancing
    one = {"as_of": "x", "binance_sleeve_perps": {"A": 0.10, "B": 0.30}, "hype_sleeve": {"spot_HYPE": 0.0}}
    assert balancer(4.0, {"A", "B"}).balance_real(one) == one


def test_a_geared_copy_holds_no_real_leg_in_an_isolated_only_market():
    t = {"as_of": "x", "binance_sleeve_perps": {"A": 0.10, "B": -0.10, "ISO": -0.20, "S": -0.20}, "hype_sleeve": {"spot_HYPE": 0.0}}
    modes = {"ISO": {"mode": "strictIsolated"}, "S": {"mode": "strictIsolated"}, "A": {"mode": "cross"}, "B": {"mode": "cross"}}
    out = balancer(4.0, {"A", "B", "ISO"}).balance_real(t, modes)["binance_sleeve_perps"]
    assert out["ISO"] == 0.0 and out["S"] == -0.20                       # a real isolated leg closes; a shadow one is untouched
    assert out["A"] == pytest.approx(0.10) and out["B"] == pytest.approx(-0.10)


def test_the_testnets_own_isolated_only_markets_count_even_where_mainnet_is_cross():
    t = {"as_of": "x", "binance_sleeve_perps": {"A": 0.10, "B": -0.10, "ZRO": -0.10}, "hype_sleeve": {"spot_HYPE": 0.0}}
    v = balancer(5.0, {"A", "B", "ZRO"})
    v.iso_only = {"ZRO"}
    out = v.balance_real(t, {"ZRO": {"mode": "cross"}})["binance_sleeve_perps"]
    assert out["ZRO"] == 0.0 and out["A"] == pytest.approx(0.10) and out["B"] == pytest.approx(-0.10)


def test_testnet_isolated_reads_only_strict_markets():
    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"universe": [{"name": "A", "marginMode": "strictIsolated", "onlyIsolated": True}, {"name": "B"},
                                 {"name": "C", "marginMode": "noCross"}]}

    assert tn.testnet_isolated(lambda *a, **k: R()) == {"A", "C"}


def test_a_held_real_leg_whose_orders_cannot_fill_is_closed():
    t = {"as_of": "x", "binance_sleeve_perps": {"A": 0.10, "B": -0.10, "SPX": -0.05}, "hype_sleeve": {"spot_HYPE": 0.0}}
    v = balancer(5.0, {"A", "B", "SPX"})
    v.no_book = lambda now=None: {"SPX"}
    assert v.balance_real(t)["binance_sleeve_perps"]["SPX"] == 0.0


def test_dust_in_a_market_with_no_book_is_skipped_not_failed(tmp_path):
    v, ex = venue(tmp_path, {"SPX": -1.0})
    v.no_book = lambda now=None: {"SPX"}
    new, why = v.venue_order(Order("SPX", 1, 1.0, True, 0.35, "0xa"), {"SPX": -1.0})
    assert new is None and why.startswith(tn.VENUE_SKIP) and not ex.sent
    v.no_book = lambda now=None: set()
    new, _ = v.venue_order(Order("SPX", 1, 1.0, True, 0.35, "0xb"), {"SPX": -1.0})
    assert new is not None                                                 # with a book, the whole close still goes


def test_an_ungeared_copy_still_moves_isolated_only_markets_to_the_shadow():
    """2026-11-17 at gear 1: ZRO, ASTER and ZK shorts opened at the venue's top isolated leverage, 5-14 % from liquidation."""
    t = {"as_of": "x", "binance_sleeve_perps": {"A": 0.10, "B": -0.30, "ZRO": -0.10}, "hype_sleeve": {"spot_HYPE": 0.0}}
    v = balancer(1.0, {"A", "B", "ZRO"})
    v.iso_only = {"ZRO"}
    out = v.balance_real(t, {})["binance_sleeve_perps"]
    assert out == {"A": 0.10, "B": -0.30, "ZRO": 0.0}                    # isolated leg out, the rest untouched (no balancing at gear 1)


def test_an_isolated_only_market_the_account_does_not_hold_is_carried_by_the_shadow_not_dropped():
    """ASTER, ZK, ZRO, W and CASHCAT, 2026-11-17: their weights were set to zero on the account and nothing held them, 9 % of the book."""
    t = {"as_of": "x", "binance_sleeve_perps": {"A": 0.10, "B": -0.10, "ZRO": -0.10, "HELD": -0.05}, "hype_sleeve": {"spot_HYPE": 0.0}}
    v = object.__new__(tn.StackTestnetVenue)
    v.gear, v.listed, v.iso_only, v._held, v._m = 5.0, {"A", "B", "ZRO", "HELD"}, {"ZRO", "HELD"}, {"HELD": -3.0}, {}

    class Shadow:
        s = {"qty": {}}
    v.shadow = Shadow()
    v.no_book = lambda now=None: set()
    out = v.balance_real(t, {})["binance_sleeve_perps"]
    assert out["ZRO"] == -0.10 and not v.real_coin("ZRO") and v._m is None     # its weight stands and the shadow takes its orders
    assert out["HELD"] == 0.0 and v.real_coin("HELD")                          # one the account holds is closed first, then follows next pass
    assert out["A"] == pytest.approx(0.10) and out["B"] == pytest.approx(-0.10)

