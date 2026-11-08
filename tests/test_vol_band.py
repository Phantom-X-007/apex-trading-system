import numpy as np
import pandas as pd

from apex import vol_band as vb


def _r(n=600, seed=1):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2020-01-01", periods=n, freq="D")
    vol = np.where(np.arange(n) % 200 < 50, 0.03, 0.01)
    return pd.Series(rng.normal(0.0005, 1, n) * vol, index=idx)


def test_no_lookahead_future_changes_do_not_move_past_scales():
    r = _r()
    s = vb.scale_series(r)
    for t in (100, 300, 500):
        r2 = r.copy()
        r2.iloc[t:] = r2.iloc[t:] * 10 + 0.05          # rewrite day t onward
        s2 = vb.scale_series(r2)
        assert np.allclose(s.iloc[: t + 1], s2.iloc[: t + 1])   # the scale for day t uses data through t-1 only


def test_scale_matches_hand_formula_and_bounds():
    r = _r()
    s = vb.scale_series(r)
    t = 400
    v = r.rolling(20).var()
    m = v.iloc[t - 365:t].median()                      # 365 days ending t-1
    assert np.isclose(s.iloc[t], np.clip(m / v.iloc[t - 1], 0.5, 1.5))
    assert s.min() >= 0.5 and s.max() <= 1.5
    assert (s.iloc[:79] == 1.0).all() and s.iloc[79:].ne(1.0).any()   # warm-up: 20-day var, 60 of them, then shift


def test_constant_scale_one_is_identity_and_cost_on_changes():
    r = _r(50)
    g = pd.Series(1.0, index=r.index)
    assert np.allclose(vb.apply_scale(r, g, pd.Series(1.0, index=r.index)), r)
    s = pd.Series(1.0, index=r.index)
    s.iloc[10:] = 1.5
    R = vb.apply_scale(r, g, s)
    assert np.isclose(R.iloc[10], 1.5 * r.iloc[10] - 0.5 * vb.SIDE_COST)
    assert np.isclose(R.iloc[11], 1.5 * r.iloc[11])


def test_bootstrap_p_detects_clear_improvement():
    r = _r()
    assert vb.block_bootstrap_p(r + 0.002, r, draws=200)["p"] < 0.05
    assert vb.block_bootstrap_p(r - 0.002, r, draws=200)["p"] > 0.95
