"""Cluster 245: the pairs rule knows each value at the bar's close. Truncating the data must not change any earlier z, position or weight."""
import numpy as np
import pandas as pd
import pytest

from apex import pairs_arb as pa


def _pair(n=3000, seed=5):
    rng = np.random.default_rng(seed)
    lb = np.cumsum(rng.normal(0, 0.01, n)) + 4.0
    spread = np.zeros(n)
    for i in range(1, n):
        spread[i] = 0.97 * spread[i - 1] + rng.normal(0, 0.01)
    la = 0.8 * lb + 1.0 + spread
    idx = pd.date_range("2024-01-01", periods=n, freq="4h")

    def frame(lc):
        c = np.exp(lc)
        o = np.r_[c[0], c[:-1]]
        return pd.DataFrame({"open": o, "high": np.maximum(o, c), "low": np.minimum(o, c), "close": c, "volume": 1.0}, index=idx)
    return frame(la), frame(lb)


def test_zscore_no_lookahead():
    a, b = _pair()
    full = pa.zscore(np.log(a["close"]), np.log(b["close"]), 30)
    for cut in (700, 1500, 2400):
        part = pa.zscore(np.log(a["close"].iloc[:cut]), np.log(b["close"].iloc[:cut]), 30)
        pd.testing.assert_series_equal(full.iloc[:cut], part, check_names=False)


def test_zscore_matches_ols():
    a, b = _pair()
    la, lb = np.log(a["close"]), np.log(b["close"])
    z = pa.zscore(la, lb, 30)
    n, i = 30 * pa.BARS_PER_DAY, 1234
    y, x = la.iloc[i - n + 1:i + 1].to_numpy(), lb.iloc[i - n + 1:i + 1].to_numpy()
    beta, alpha = np.polyfit(x, y, 1)
    res = y - alpha - beta * x
    assert abs(z.iloc[i] - res[-1] / res.std()) < 1e-6


def test_positions_and_weights_no_lookahead():
    a, b = _pair()
    _, _, wa, wb, pos = pa.legs(a, b, 2.0, 30)
    assert set(np.unique(pos)) <= {-1.0, 0.0, 1.0} and (pos != 0).sum() > 0
    assert np.allclose(wa, -wb)                                      # dollar-neutral
    for cut in (900, 2000):
        _, _, wa2, _, pos2 = pa.legs(a.iloc[:cut], b.iloc[:cut], 2.0, 30)
        assert np.array_equal(pos[:cut], pos2)
        pd.testing.assert_series_equal(wa.iloc[:cut], wa2)


def test_rules_of_exit():
    z = np.array([0, 1.0, 2.1, 1.0, 0.5, -0.1, 0, -2.5, -4.5, -3, -1, 1.5, 2.5, 2.4])
    pos = pa.states(z, 2.0)
    assert list(pos[:6]) == [0, 0, -1, -1, -1, 0]                 # short spread at the up-cross, out once z reaches 0
    assert pos[7] == 1 and pos[8] == 0                              # long at the down-cross, stopped beyond 4
    assert pos[9] == 0 and pos[10] == 0                             # no re-entry without a fresh cross
    assert pos[12] == -1
    long_hold = np.r_[0, 2.5, np.full(80, 1.0)]
    p = pa.states(long_hold, 2.0)
    assert p[1] == -1 and p[pa.MAX_HOLD] == -1 and p[pa.MAX_HOLD + 1] == 0


def test_pick_uses_only_given_data():
    pytest.importorskip("statsmodels", reason="the research extra (pip install .[research]); not in requirements.lock")
    a, b = _pair()
    rng = np.random.default_rng(1)
    c = pd.Series(np.exp(np.cumsum(rng.normal(0, 0.01, len(a))) + 3), index=a.index)
    picked = pa.pick_pairs({"A": a["close"], "B": b["close"], "C": c})
    assert picked and (picked[0]["a"], picked[0]["b"]) == ("A", "B")
    assert all(p["coint_p"] < pa.P_MAX for p in picked)


def test_fill_is_next_open():
    a, b = _pair(1200)
    days = pd.date_range(a.index[0].floor("D"), a.index[-1].floor("D"), freq="D")
    r, _ = pa.pair_daily(a, b, None, None, 2.0, 30, days)
    _, _, wa, wb, _ = pa.legs(a, b, 2.0, 30)
    first = wa.ne(0).idxmax()
    assert r.loc[: first.floor("D") - pd.Timedelta(days=1)].abs().sum() == 0   # nothing earned before the first decision's day
