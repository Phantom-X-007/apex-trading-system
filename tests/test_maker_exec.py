"""The maker policies must not flatter themselves: back of the queue, size-limited fills, drift charged, deadline crossing."""
import pandas as pd
import pytest

from apex.maker_exec import Market, infer_tick, simulate, walk

T = 1_800_000_000_000
MIN = 60_000


def mk(quotes, prints=(), book=None, tick=0.1):
    q = pd.DataFrame([(T + a, b, bs, x, xs) for a, b, bs, x, xs in quotes], columns=["time", "bid", "bid_sz", "ask", "ask_sz"])
    p = pd.DataFrame([(T + a, px, sz, s, k) for k, (a, px, sz, s) in enumerate(prints)], columns=["time", "px", "sz", "side", "tid"])
    return Market(q, p, book, tick=tick)


FLAT = [(m * MIN, 99.9, 10.0, 100.1, 10.0) for m in range(0, 100)]


def test_taker_pays_half_spread_and_fee():
    r = simulate(mk(FLAT), T, 1, 1.0, "A")
    assert r["cost_bp"] == pytest.approx(10.0 + 4.5)
    assert r["crossed"] and r["passive_share"] == 0


def test_back_of_queue_needs_the_whole_queue_traded_first():
    m = mk(FLAT, [(MIN // 2, 99.9, 10.0, "A")])          # exactly the queue: we are still in line
    r = simulate(m, T, 1, 1.0, "B")
    assert r["crossed"] and r["passive_share"] == 0
    m = mk(FLAT, [(MIN // 2, 99.9, 10.5, "A")])
    r = simulate(m, T, 1, 1.0, "B")
    assert r["passive_share"] == pytest.approx(0.5) and r["crossed"]
    assert r["cost_bp"] == pytest.approx(0.5 * (-10 + 1.5) + 0.5 * (10 + 4.5))


def test_full_passive_fill_earns_half_spread_and_maker_fee():
    r = simulate(mk(FLAT, [(MIN // 2, 99.8, 5.0, "A")]), T, 1, 1.0, "B")   # printed through our bid
    assert r["full_passive"]
    assert r["cost_bp"] == pytest.approx(-10.0 + 1.5)


def test_through_volume_is_size_limited():
    r = simulate(mk(FLAT, [(MIN // 2, 99.8, 0.25, "A")]), T, 1, 1.0, "B")
    assert r["passive_share"] == pytest.approx(0.25)


def test_same_side_volume_does_not_fill():
    r = simulate(mk(FLAT, [(MIN // 2, 99.9, 500.0, "B")]), T, 1, 1.0, "B")
    assert r["passive_share"] == 0


def test_crossing_pays_the_drift_at_the_deadline():
    q = [(0, 99.9, 10.0, 100.1, 10.0)] + [(m * MIN, 100.9, 10.0, 101.1, 10.0) for m in range(1, 100)]
    r = simulate(mk(q), T, 1, 1.0, "B")
    assert r["crossed"]
    assert r["cost_bp"] == pytest.approx((101.1 - 100.0) / 100.0 * 1e4 + 4.5)
    assert r["wait_s"] == 300


def test_c_waits_fifteen_minutes():
    r = simulate(mk(FLAT, [(10 * MIN, 99.8, 5.0, "A")]), T, 1, 1.0, "C")
    assert r["full_passive"]
    assert simulate(mk(FLAT, [(10 * MIN, 99.8, 5.0, "A")]), T, 1, 1.0, "B")["crossed"]


def test_requote_that_moves_resets_to_the_back():
    q = [(0, 99.9, 10.0, 100.1, 10.0)] + [(m * MIN, 100.0, 50.0, 100.2, 10.0) for m in range(1, 100)]
    r = simulate(mk(q, [(int(1.5 * MIN), 100.0, 20.0, "A")]), T, 1, 1.0, "B")
    assert r["passive_share"] == 0                         # 20 traded, 50 ahead of us at the new price


def test_inside_quote_one_tick_better_only_when_spread_wide():
    r = simulate(mk(FLAT, [(MIN // 2, 99.9, 1.0, "A")]), T, 1, 1.0, "D")   # spread 2 ticks... 0.2 = 2 ticks: not wider, stays at touch
    assert r["passive_share"] == 0
    wide = [(m * MIN, 99.8, 10.0, 100.2, 10.0) for m in range(0, 100)]
    r = simulate(mk(wide, [(MIN // 2, 99.8, 1.0, "A")]), T, 1, 1.0, "D")    # a sale at the old bid would have hit our 99.9 first
    assert r["full_passive"]
    assert r["cost_bp"] == pytest.approx((99.9 - 100.0) / 100.0 * 1e4 + 1.5)


def test_sell_side_mirrors():
    r = simulate(mk(FLAT, [(MIN // 2, 100.2, 5.0, "B")]), T, -1, 1.0, "B")
    assert r["full_passive"] and r["cost_bp"] == pytest.approx(-10.0 + 1.5)


def test_walk_and_tick():
    assert walk([(100.0, 1.0), (101.0, 1.0)], 100.0, 2.0)[0] == pytest.approx(100.5)
    assert walk(None, 100.0, 5.0) == (100.0, False)
    q = pd.DataFrame({"bid": [1.2341, 1.2342], "ask": [1.2344, 1.2345]})
    assert infer_tick(q, None) == pytest.approx(0.0001)


def test_no_quote_no_result():
    assert simulate(mk([(0, 99.9, 10.0, 100.1, 10.0)]), T + 10 * MIN, 1, 1.0, "A") is None
