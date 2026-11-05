"""A maker simulation flatters itself easily. These cover the ways it could."""
from pathlib import Path

import pandas as pd
import pytest

from apex.hl_maker import coin_result, simulate, verdict

T = 1_800_000_000_000
MIN = 60_000


def quotes(rows):
    return pd.DataFrame(rows, columns=["time", "bid", "bid_sz", "ask", "ask_sz"])


def prints(rows):
    return pd.DataFrame(rows, columns=["time", "px", "sz", "side"])


Q = quotes([(T, 99.9, 10.0, 100.1, 10.0), (T + 5 * MIN, 99.9, 10.0, 100.1, 10.0)])


def test_filled_when_the_price_trades_through_earns_the_half_spread_and_the_maker_fee():
    r = simulate(Q, prints([(T + MIN, 99.8, 1.0, "A")]), T, 1, 5 * MIN)
    assert r["filled"]
    assert r["maker_bp"] == pytest.approx(1.5 - 10.0)
    assert r["taker_bp"] == pytest.approx(4.5 + 10.0)


def test_volume_at_the_price_fills_only_past_the_whole_queue():
    assert not simulate(Q, prints([(T + MIN, 99.9, 10.0, "A")]), T, 1, 5 * MIN)["filled"]        # exactly the queue: still in line
    assert simulate(Q, prints([(T + MIN, 99.9, 6.0, "A"), (T + 2 * MIN, 99.9, 6.0, "A")]), T, 1, 5 * MIN)["filled"]


def test_same_side_volume_does_not_reach_a_resting_order():
    assert not simulate(Q, prints([(T + MIN, 99.9, 500.0, "B")]), T, 1, 5 * MIN)["filled"]


def test_trades_before_the_decision_or_after_the_horizon_do_not_count():
    assert not simulate(Q, prints([(T - 1, 99.0, 500.0, "A"), (T + 6 * MIN, 99.0, 500.0, "A")]), T, 1, 5 * MIN)["filled"]


def test_unfilled_order_chases_and_pays_for_the_run_away():
    q = quotes([(T, 99.9, 10.0, 100.1, 10.0), (T + 5 * MIN, 100.9, 10.0, 101.1, 10.0)])
    r = simulate(q, prints([(T + MIN, 100.5, 1.0, "B")]), T, 1, 5 * MIN)
    assert not r["filled"]
    assert r["maker_bp"] == pytest.approx(4.5 + 110.0)                                           # far worse than crossing at once
    assert r["taker_bp"] - r["maker_bp"] < 0


def test_sell_side_is_the_mirror():
    r = simulate(Q, prints([(T + MIN, 100.2, 1.0, "B")]), T, -1, 5 * MIN)
    assert r["filled"] and r["maker_bp"] == pytest.approx(1.5 - 10.0)
    assert not simulate(Q, prints([(T + MIN, 100.1, 500.0, "A")]), T, -1, 5 * MIN)["filled"]


def test_stale_or_crossed_quote_is_no_decision():
    old = quotes([(T - 60 * MIN, 99.9, 1.0, 100.1, 1.0)])
    assert simulate(old, prints([]), T, 1, MIN) is None
    assert simulate(quotes([(T, 100.1, 1.0, 99.9, 1.0)]), prints([]), T, 1, MIN) is None


def test_crossing_needs_a_fresh_quote_at_the_horizon():
    q = quotes([(T, 99.9, 10.0, 100.1, 10.0)])
    assert simulate(q, prints([]), T, 1, 5 * MIN) is None


def test_coin_result_counts_both_sides_and_charges_the_chase():
    q = quotes([(T + k * MIN, 99.9 + k, 1.0, 100.1 + k, 1.0) for k in range(21)])                # a market running up only
    r = coin_result(q, prints([]), 5)
    assert r["n"] > 0
    assert r["fill_rate"] == 0.0


def test_bar_needs_thirty_days_and_both_measures():
    assert "TOO LITTLE" in verdict(5.0, 5.0, 2.0)
    assert verdict(5.0, 5.0, 30.0) == "USE MAKER ORDERS"
    assert verdict(5.0, 0.5, 30.0) == "KEEP TAKER ORDERS"


def test_cannot_trade():
    src = Path("apex/hl_maker.py").read_text(encoding="utf-8")
    assert "ccxt" not in src and "/exchange" not in src and "desk" not in src
