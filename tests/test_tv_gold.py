"""The owner's TradingView rules rebuilt (clusters 211 to 217): fills as Pine makes them, stops before targets, no look at later bars."""
import numpy as np
import pandas as pd
import pytest

from apex import tv_gold as g


def bars(px, start="2024-06-01"):
    px = np.asarray(px, dtype=float)
    return pd.DataFrame({"open": px, "high": px * 1.001, "low": px * 0.999, "close": px}, index=pd.date_range(start, periods=len(px), freq="5min"))


def walk(n=3000, seed=0):
    return bars(2300 * np.exp(np.cumsum(np.random.default_rng(seed).normal(0, 0.0015, n))))


def test_signals_never_read_a_later_bar():
    d = walk()
    cut = 2000
    for f in (lambda x: g.superatr_signals(x), lambda x: g.css_orders(x)["side"], lambda x: g.v2_orders(x)["side"], lambda x: g.scalp_slayer_orders(x)["side"]):
        full, part = f(d), f(d.iloc[:cut])
        assert (full.iloc[:cut] == part).all()


def test_bracket_enters_next_open_and_takes_the_stop_when_a_bar_touches_both():
    d = bars([100, 100, 100, 100])
    d.loc[d.index[2], ["high", "low"]] = [103, 97]                  # both the stop and the target inside one bar
    o = pd.DataFrame({"side": [1, 0, 0, 0], "stop": [98.0] * 4, "limit": [102.0] * 4}, index=d.index)
    t = g.simulate_bracket(d, o)
    assert len(t) == 1 and t["gross"].iloc[0] == pytest.approx(98 / 100 - 1) and not t["open"].iloc[0]


def test_a_position_still_open_at_the_end_is_flagged_not_counted_as_closed():
    d = bars([100, 100, 101, 102])
    o = pd.DataFrame({"side": [1, 0, 0, 0], "stop": [90.0] * 4, "limit": [120.0] * 4}, index=d.index)
    t = g.simulate_bracket(d, o)
    assert len(t) == 1 and bool(t["open"].iloc[0])
    s = g.simulate_superatr(walk(), prm=g.SUPERATR_STOP)
    assert s["open"].sum() <= 1 and set(s.columns) >= {"time", "side", "units", "gross", "open"}


def test_superatr_slices_fill_once_each_and_the_stop_closes_the_rest():
    d = bars([100] * 3 + [101, 102, 103, 104, 110, 120, 130, 90, 90])
    sig = pd.Series(0, index=d.index)
    sig.iloc[1] = 1
    t = g.simulate_superatr(d, sig, {**g.DEFAULTS, "atr_tp": (0.5,), "pct_tp": (), "stop_atr": None})
    assert len(t) == 1 and t["units"].iloc[0] == pytest.approx(2.0)         # one slice plus the rest, never more than the lot
    t2 = g.simulate_superatr(d, sig, {**g.DEFAULTS, "atr_tp": (), "pct_tp": (), "stop_atr": 2.0})
    assert not t2["open"].iloc[0] and t2["gross"].iloc[0] < 0.0              # the fall to 90 hits the stop


def test_cost_is_charged_on_every_unit_and_split_over_stacked_lots():
    tr = pd.DataFrame({"time": [pd.Timestamp("2024-06-02")], "side": [1], "units": [2.0], "gross": [0.002], "open": [False]})
    tr.attrs["pyramiding"] = 5
    x = g.daily(tr, 10.0, pd.Timestamp("2024-06-01"), pd.Timestamp("2024-06-03"))
    assert x.sum() == pytest.approx((0.002 - 2.0 * 5e-4) / 5)
