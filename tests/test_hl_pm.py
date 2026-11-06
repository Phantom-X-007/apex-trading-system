"""Cluster 61's arithmetic. Above all, the old capital charge through this code must reproduce the existing record, and borrowing must cost what it says."""
import numpy as np
import pandas as pd
import pytest

from apex import hl_pm as pm
from apex.hl_edge import carry_book
from apex.hl_search2 import ROT_CAPITAL, fixed_with_margin


def pair(days=120, rate=2e-5, seed=1, spike=None, sigma=0.02):
    """A hedged pair with funding well above the carry rule's entry level."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=days, freq="D")
    px = 20 * np.exp(np.cumsum(rng.normal(0, sigma, days)))
    d = pd.DataFrame({"spot": px * (1 + rng.normal(0, 2e-4, days)), "perp": px, "h": px * 1.01, "l": px * 0.99, "usd": 1e7}, index=idx)
    if spike is not None:
        d.iloc[spike, d.columns.get_loc("h")] = d["perp"].iloc[spike - 1] * 5
    hours = pd.date_range(idx[0], periods=days * 24, freq="h")
    d.attrs["funding"] = pd.Series(rate, index=hours)
    return d


def test_the_old_charge_reproduces_the_record_exactly():
    d = pair()
    old, _, _ = fixed_with_margin({"HYPE": d}, ["HYPE"])
    pd.testing.assert_series_equal(pm.legacy(d).reindex(old.index), old, check_names=False, check_freq=False, atol=1e-12)


def test_no_borrow_means_scaling_the_record_by_the_capital_saved():
    d = pair(sigma=0.0)                                        # a flat price: no resize or liquidation, so only the capital charge differs
    base = carry_book({"HYPE": d})[0]
    r, _, charges = pm.pm_hype(d, 1.0, borrow=0.0)
    assert charges == {"resizes": 0, "liquidations": 0}
    pd.testing.assert_series_equal(r, (base * ROT_CAPITAL).reindex(r.index), check_names=False, check_freq=False, atol=1e-12)


def test_borrowing_costs_the_rate_on_the_borrowed_part_while_in_the_trade():
    d = pair()
    a, b = pm.pm_hype(d, 2.0, borrow=0.0, rise=10.0)[0], pm.pm_hype(d, 2.0, borrow=0.10, rise=10.0)[0]
    in_trade = (a - b)[(a - b) != 0]
    assert in_trade.iloc[-1] == pytest.approx(1.0 * 0.10 / 365)


def test_no_interest_at_or_below_one_unit():
    d = pair()
    pd.testing.assert_series_equal(pm.pm_hype(d, 1.0, borrow=0.5)[0], pm.pm_hype(d, 1.0, borrow=0.0)[0])


def test_no_interest_out_of_the_trade():
    d = pair(sigma=0.0)
    f = d.attrs["funding"]
    d.attrs["funding"] = f.where((f.index < d.index[50]) | (f.index >= d.index[80]), -1e-5)     # the rule leaves for a spell mid-record
    held = pm.carry_positions(d.attrs["funding"], d.index).shift(1).fillna(0.0)
    assert (held == 0).iloc[60:].any() and (held > 0).any()
    a, b = pm.pm_hype(d, 2.0, borrow=0.5)[0], pm.pm_hype(d, 2.0, borrow=0.0)[0]
    extra = (b - a).reindex(held.index).fillna(0.0)
    assert extra[held == 0].abs().max() == 0
    assert extra[held > 0].iloc[-1] == pytest.approx(0.5 / 365)


def test_more_units_earn_more_funding_and_pay_more_cost():
    d = pair()
    r1, r2 = pm.pm_hype(d, 1.0, borrow=0.0, rise=10.0)[0], pm.pm_hype(d, 2.0, borrow=0.0, rise=10.0)[0]
    assert r2.iloc[-1] > r1.iloc[-1] * 1.5


def test_stress_funding_cut_lowers_the_return():
    d = pair()
    assert pm.pm_hype(d, 1.5, fund_mult=0.5)[0].sum() < pm.pm_hype(d, 1.5)[0].sum()


def test_cost_mult_is_applied():
    d = pair()
    assert pm.pm_hype(d, 1.0, cost_mult=3.0)[0].sum() < pm.pm_hype(d, 1.0)[0].sum()


def test_liquidation_levels_match_the_registered_ones():
    assert pm.liq_rise(1.0) == pytest.approx(2.76, abs=0.01)
    assert pm.liq_rise(1.5) == pytest.approx(1.50, abs=0.01)
    assert pm.liq_rise(2.0) == pytest.approx(0.88, abs=0.01)


def test_more_borrowing_liquidates_sooner():
    assert pm.liq_rise(1.0) > pm.liq_rise(1.5) > pm.liq_rise(2.0) > 0


def test_a_rise_past_the_level_is_charged_and_counted():
    d = pair(spike=100)
    r, _, c = pm.pm_hype(d, 2.0)
    clean = pm.pm_hype(pair(), 2.0)[0]
    assert c["liquidations"] == 1 and r.sum() < clean.sum() - 0.05


def test_a_smaller_position_survives_a_rise_that_liquidates_a_larger_one():
    d = pair()
    d.iloc[100, d.columns.get_loc("h")] = d["perp"].iloc[99] * 2.5     # +150 %: past L 2's level, short of L 1's
    assert pm.pm_hype(d, 2.0)[2]["liquidations"] == 1 and pm.pm_hype(d, 1.0)[2]["liquidations"] == 0


def test_resizes_are_charged_on_the_larger_size():
    plain = pair(sigma=0.0)
    d = pair(sigma=0.0)
    d.iloc[100, d.columns.get_loc("h")] = d["perp"].iloc[99] * 1.3     # the day's high passes the 25 % step, and the close does not
    assert all(pm.pm_hype(d, u, borrow=0.0)[2]["resizes"] >= 1 for u in (1.0, 2.0))
    delta = {u: pm.pm_hype(plain, u, borrow=0.0)[0].sum() - pm.pm_hype(d, u, borrow=0.0)[0].sum() for u in (1.0, 2.0)}
    assert delta[1.0] > 0 and delta[2.0] == pytest.approx(2 * delta[1.0])


def test_the_position_is_taken_after_the_signal():
    d = pair(sigma=0.0)
    r = pm.pm_hype(d, 1.0)[0]
    pos = pm.carry_positions(d.attrs["funding"], d.index)
    signal_day = pos.ne(0).idxmax()
    assert r.index[0] == signal_day and r.loc[signal_day] < 0  # that day pays the entry's cost and earns no funding: it is not held yet
