"""Cluster 237: each ported bot rule is known at the bar's close. Computing on a truncated frame must give identical earlier values."""
import numpy as np
import pandas as pd
import pytest

from apex import bot_rules as br


def _frame(n=700, seed=7):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = np.r_[c[0], c[:-1]] * (1 + rng.normal(0, 0.002, n))
    h = np.maximum(o, c) * (1 + np.abs(rng.normal(0, 0.004, n)))
    l = np.minimum(o, c) * (1 - np.abs(rng.normal(0, 0.004, n)))
    v = rng.lognormal(3, 0.6, n)
    idx = pd.date_range("2024-01-01", periods=n, freq="1h")
    return pd.DataFrame({"open": o, "high": h, "low": l, "close": c, "volume": v}, index=idx)


@pytest.mark.parametrize("name", list(br.RULES))
def test_no_lookahead(name):
    d = _frame()
    full = br.RULES[name](d)
    assert set(np.unique(full)) <= {-1, 0, 1}
    for cut in (260, 431, 600):
        part = br.RULES[name](d.iloc[:cut])
        pd.testing.assert_series_equal(full.iloc[:cut], part, check_names=False)


def test_rules_trade():
    s = br.all_sides(_frame(1500, seed=3))
    for name, arr in s.items():
        assert (arr != 0).sum() > 0, name
    assert (s["robot_breakout_vote"] >= 0).all()          # long only, as the source


def test_structure_no_lookahead():
    d = _frame()
    full, part = br.structure(d), br.structure(d.iloc[:400])
    pd.testing.assert_frame_equal(full.iloc[:400], part)


def test_held_position():
    s = pd.Series([0, 1, 0, 0, -1, 0, 1])
    assert br.held_position(s).tolist() == [0, 1, 1, 1, -1, -1, 1]
