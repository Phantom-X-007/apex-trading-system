import numpy as np
import pandas as pd

from apex import clone_guard as cg


def series(seed, n=40, base=None, noise=0.0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-10-01", periods=n, freq="D")
    x = rng.normal(0, 0.01, n) if base is None else base.values + rng.normal(0, noise, n)
    return pd.Series(x, index=idx)


def test_four_copies_of_one_bet_are_one_group_and_an_unrelated_book_is_not():
    trend = series(1)
    r = {"trend": trend, "band": series(2, base=trend, noise=0.0005), "gold": series(3, base=trend, noise=0.0005),
         "breakout": series(4, base=trend, noise=0.0005), "carry": series(5)}
    g, short = cg.groups(r)
    assert g == [["band", "breakout", "gold", "trend"]] and short == []


def test_the_guard_only_lowers_a_group_to_its_largest_member_and_keeps_signs():
    trend = series(1)
    r = {"trend": trend, "band": series(2, base=trend, noise=0.0005), "carry": series(5)}
    w, notes = cg.guard({"trend": 1.0, "band": -0.12, "carry": 2.0}, r)
    assert w["carry"] == 2.0
    assert abs(abs(w["trend"]) + abs(w["band"]) - 1.0) < 1e-12 and w["band"] < 0
    assert notes and notes[0]["group"] == ["band", "trend"]
    assert all(abs(w[k]) <= abs(v) for k, v in {"trend": 1.0, "band": -0.12, "carry": 2.0}.items())


def test_a_book_with_too_little_history_is_named_and_left_alone():
    r = {"a": series(1), "b": series(2, n=5)}
    g, short = cg.groups(r)
    assert g == [] and short == ["b"]
    w, notes = cg.guard({"a": 1.0, "b": 1.0}, r)
    assert w == {"a": 1.0, "b": 1.0} and notes == []
