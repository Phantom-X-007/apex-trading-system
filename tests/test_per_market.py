"""apex/per_market.py (cluster 271): the pure functions, on synthetic prices. No data folders, no network."""
from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from apex import per_market as PM

PERIODS = 365


def prices(n=4 * 365, seed=1, cols=("A", "B", "C"), drift=0.0005, start="2020-01-01"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n, freq="D")
    steps = rng.normal(drift, 0.02, size=(n, len(cols)))
    return pd.DataFrame(100 * np.exp(np.cumsum(steps, axis=0)), index=idx, columns=list(cols))


def cost(P, bp=9.0):
    return pd.Series(bp, index=P.columns)


def test_market_returns_flat_prices_earn_and_pay_nothing():
    P = pd.DataFrame({"A": 100.0}, index=pd.date_range("2020-01-01", periods=300, freq="D"))
    r = PM.market_returns(P, PM.FIXED, cost(P), PERIODS)
    assert r["A"].abs().max() == 0.0                       # no vol, no signal, no position, no cost


def test_market_returns_is_causal():
    P = prices()
    cut = 800
    base = PM.market_returns(P, PM.FIXED, cost(P), PERIODS)
    P2 = P.copy()
    P2.iloc[cut + 1:] *= 3.0                               # change only what comes after `cut`
    changed = PM.market_returns(P2, PM.FIXED, cost(P), PERIODS)
    pd.testing.assert_frame_equal(base.iloc[:cut + 1], changed.iloc[:cut + 1])


def test_market_returns_long_on_a_clean_uptrend_and_short_on_a_downtrend():
    idx = pd.date_range("2020-01-01", periods=400, freq="D")
    wiggle = 1 + 0.002 * np.sin(np.arange(400))
    up = pd.DataFrame({"U": 100 * np.exp(0.003 * np.arange(400)) * wiggle, "D": 100 * np.exp(-0.003 * np.arange(400)) * wiggle}, index=idx)
    r = PM.market_returns(up, PM.FIXED, cost(up, 0.0), PERIODS)
    assert r["U"].iloc[200:].sum() > 0 and r["D"].iloc[200:].sum() > 0     # a short on a falling market also earns


def test_market_returns_cost_lowers_the_result_and_nan_follows_the_price():
    P = prices(n=500)
    P.iloc[:50, 0] = np.nan                                # market A has not started
    free = PM.market_returns(P, PM.FIXED, cost(P, 0.0), PERIODS)
    paid = PM.market_returns(P, PM.FIXED, cost(P, 50.0), PERIODS)
    assert free["A"].iloc[:50].isna().all() and paid["A"].iloc[:50].isna().all()
    assert paid["B"].sum() < free["B"].sum()


def test_market_returns_missing_cost_defaults_to_nine_bp():
    P = prices(n=400)
    a = PM.market_returns(P, PM.FIXED, pd.Series(dtype=float), PERIODS)
    b = PM.market_returns(P, PM.FIXED, cost(P, 9.0), PERIODS)
    pd.testing.assert_frame_equal(a, b)


def test_position_is_capped_at_five_times():
    idx = pd.date_range("2020-01-01", periods=400, freq="D")
    rng = np.random.default_rng(2)
    P = pd.DataFrame({"L": 100 * np.exp(np.cumsum(rng.normal(0.0001, 0.0005, 400)))}, index=idx)     # so quiet that 10 % vol would need about 10x
    r = PM.market_returns(P, PM.FIXED, cost(P, 0.0), PERIODS)
    move = P.pct_change(fill_method=None).abs().fillna(0.0)
    ratio = (r["L"].abs() / move["L"].where(move["L"] > 0)).dropna()
    assert ratio.max() == pytest.approx(5.0, rel=1e-6)            # reaches the cap and never goes past it


def test_ann_sharpe_matches_the_formula_per_column():
    x = pd.DataFrame({"a": [0.01, -0.005, 0.02, 0.0], "b": [0.0, 0.0, 0.0, 0.0]})
    s = PM.ann_sharpe(x, 252)
    assert s["a"] == pytest.approx(x["a"].mean() / x["a"].std() * math.sqrt(252))
    assert math.isnan(s["b"])                              # zero volatility is undefined here, not infinite


def test_paired_t_basic_and_degenerate():
    a = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])
    b = pd.Series([0.5, 1.4, 2.6, 3.2, 4.6])
    d = a - b
    assert PM.paired_t(a, b) == pytest.approx(d.mean() / (d.std(ddof=1) / math.sqrt(5)))
    assert math.isnan(PM.paired_t(a, a))                   # identical series: no spread, no t
    assert math.isnan(PM.paired_t(a.iloc[:2], b.iloc[:2]))  # two pairs are too few
    assert PM.paired_t(pd.Series([1, 2, 3, np.nan, 5.0]), pd.Series([0, 1, 1, 1, 2.0])) > 0      # a missing pair is dropped


def test_summarise_empty_and_pass_rule():
    assert PM.summarise(pd.DataFrame()) == {"error": "no market-years"}
    rng = np.random.default_rng(0)
    base = rng.normal(0, 1, 60)
    df = pd.DataFrame({"per_market": base + 1.0 + rng.normal(0, 0.2, 60), "pooled": base, "fixed": base, "pick": ["(20, 60, 120)"] * 40 + ["(10, 20, 40)"] * 20})
    s = PM.summarise(df)
    assert s["market_years"] == 60 and s["passes"] is True
    assert s["picks"] == {"(20, 60, 120)": 40, "(10, 20, 40)": 20}
    assert s["mean_sharpe"]["per_market"] > s["mean_sharpe"]["fixed"]


def test_summarise_needs_both_t_values_at_two():
    rng = np.random.default_rng(3)
    base = rng.normal(0, 1, 60)
    df = pd.DataFrame({"per_market": base + 1.0 + rng.normal(0, 0.2, 60), "pooled": base, "fixed": base + 1.0 + rng.normal(0, 0.2, 60), "pick": ["x"] * 60})
    s = PM.summarise(df)
    assert s["t_vs_pooled"] >= 2 and s["t_vs_fixed"] < 2 and s["passes"] is False       # beating one baseline is not enough


def test_summarise_nan_t_does_not_pass():
    df = pd.DataFrame({"per_market": [1.0, 1.0, 1.0], "pooled": [1.0, 1.0, 1.0], "fixed": [1.0, 1.0, 1.0], "pick": ["x"] * 3})
    assert PM.summarise(df)["passes"] is False


def test_walk_rows_start_in_the_third_year_and_have_the_policy_columns():
    P = prices()
    w = PM.walk(P, cost(P), PERIODS)
    assert list(w.columns) == ["market", "year", "per_market", "pooled", "fixed", "pick", "pooled_pick"]
    assert w["year"].min() == 2022 and set(w["market"]) <= set(P.columns)
    assert w["pick"].map(lambda s: s in {str(x) for x in PM.SETS}).all()


def test_walk_too_short_gives_no_rows():
    P = prices(n=2 * 365)                                  # two calendar years: nothing has two past years behind it
    assert PM.walk(P, cost(P), PERIODS).empty


def test_walk_picks_use_only_the_past():
    """Changing prices in the scored year must not change which setting was picked for it."""
    P = prices()
    base = PM.walk(P, cost(P), PERIODS)
    P2 = P.copy()
    P2.loc[P2.index.year == 2023] *= np.exp(np.cumsum(np.random.default_rng(9).normal(0, 0.05, (P2.index.year == 2023).sum())))[:, None]
    new = PM.walk(P2, cost(P2), PERIODS)
    a = base[base["year"] == 2022].set_index("market")[["pick", "pooled_pick"]]
    b = new[new["year"] == 2022].set_index("market")[["pick", "pooled_pick"]]
    pd.testing.assert_frame_equal(a, b)


def test_walk_eligibility_mask_removes_market_years():
    P = prices()
    elig = pd.DataFrame(True, index=P.index, columns=P.columns)
    elig["C"] = False
    w = PM.walk(P, cost(P), PERIODS, elig)
    assert "C" not in set(w["market"]) and {"A", "B"} <= set(w["market"])


def test_walk_skips_a_market_with_too_few_scored_days():
    P = prices()
    P.loc[P.index.year == 2022, "B"] = np.nan              # B has no prices in its first scored year
    w = PM.walk(P, cost(P), PERIODS)
    assert not ((w["market"] == "B") & (w["year"] == 2022)).any()


def test_constants_are_what_the_registration_says():
    assert PM.FIXED in PM.SETS and PM.FIXED == (20, 60, 120) and len(PM.SETS) == 3
