"""Cluster 240: the meta-allocator decides from past data only, and its pieces do what the registration says."""
import numpy as np
import pandas as pd
import pytest

from apex import meta_alloc as m


def _panel(n=400, seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2021-01-01", periods=n, freq="D")
    R = pd.DataFrame({"band": rng.normal(0.001, 0.02, n), "crypto_book": rng.normal(0.0005, 0.006, n),
                      "chassis_two": rng.normal(0.0005, 0.015, n)}, index=idx)
    R.loc[idx[:100], "crypto_book"] = np.nan                 # a sleeve that starts later
    G = pd.DataFrame(0.5, index=idx, columns=R.columns)
    return R, G


@pytest.mark.parametrize("rule", m.RULES)
def test_no_lookahead(rule):
    """Changing returns from day t on cannot change any weight decided before t, nor the book before t."""
    R, G = _panel()
    cut = R.index[250]
    b1, W1 = m.simulate(R, G, rule, start=str(R.index[0].date()), end=str(R.index[-1].date()))
    R2 = R.copy()
    R2.loc[cut:] = R2.loc[cut:] * 50 + 0.3                   # a wild future
    b2, W2 = m.simulate(R2, G, rule, start=str(R.index[0].date()), end=str(R.index[-1].date()))
    pd.testing.assert_frame_equal(W1.loc[W1.index <= cut], W2.loc[W2.index <= cut])
    pd.testing.assert_series_equal(b1.loc[b1.index < cut], b2.loc[b2.index < cut])


def test_weigher_sees_only_the_past():
    R, G = _panel()
    seen = []

    def spy(pr, pg, rule):
        seen.append((pr.index.max(), pg.index.max()))
        return m.weights_on(pr, pg, rule)
    _, W = m.simulate(R, G, "inv_vol", start=str(R.index[0].date()), end=str(R.index[-1].date()), weigher=spy)
    for week, (lr, lg) in zip(W.index, seen):
        assert pd.isna(lr) or lr < week
        assert pd.isna(lg) or lg < week


def test_rebalance_weekly_on_mondays():
    R, G = _panel()
    _, W = m.simulate(R, G, "inv_vol", start="2021-01-04", end=str(R.index[-1].date()))
    assert (W.index.dayofweek == 0).all()


def test_inv_vol_needs_full_window_and_matches_fixed_risk():
    R, G = _panel()
    past = R.iloc[:150]
    w = m.inv_vol(past)
    assert "crypto_book" not in w.index                       # only 50 days of record
    a = m.fixed_now(past)
    cov = m.full_window(past, m.IV_WINDOW)[w.index].cov()
    wm = m.match_vol(w, a, cov)
    assert m.ex_ante_vol(wm, cov) == pytest.approx(m.ex_ante_vol(a.reindex(cov.index).fillna(0), cov))


def test_erc_equalises_risk():
    rng = np.random.default_rng(1)
    X = pd.DataFrame(rng.normal(size=(500, 3)) @ np.array([[1, 0.3, 0], [0, 1, 0.5], [0, 0, 2]]), columns=list("abc"))
    S = X.cov()
    w = m.erc(S)
    rc = w * (S.to_numpy() @ w.to_numpy())
    assert rc.max() / rc.min() == pytest.approx(1.0, abs=1e-3)


def test_fit_margin_cuts_fade_first_and_never_hedge():
    w = pd.Series({"carry": 1.0, "hype": 1.0, "fade": 3.0, "band": 0.5})
    g = pd.Series({"carry": 2.0, "hype": 2.0, "fade": 1.0, "band": 1.0})
    out, k = m.fit_margin(w, g)
    assert m.margin_need(out, g) <= 0.90 + 1e-6
    assert out["hype"] == 1.0
    assert k["fade"] < 1.0 and k["carry"] == 1.0


def test_fixed_weights_are_todays():
    from apex.live.stack_exec import STACK_BAND_WEIGHT
    assert m.FIXED["band"] == STACK_BAND_WEIGHT


def test_bootstrap_p_ranks():
    rng = np.random.default_rng(3)
    y = pd.Series(rng.normal(0.0, 0.01, 800))
    assert m.block_p(y + 0.003, y) < 0.05
    assert m.block_p(y - 0.003, y) > 0.95
