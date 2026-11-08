"""Cluster 233 helpers: no network."""
import numpy as np
import pandas as pd

from apex import bayes_nonc as bn
from apex import bayes_v2 as bv


def _bars(n=24 * 200, seed=0, drift=0.0002):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n, freq="1h")
    c = 100 * np.exp(np.cumsum(drift + 0.004 * rng.standard_normal(n)))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.001, "low": np.minimum(o, c) * 0.999, "close": c,
                         "volume": rng.uniform(1, 2, n)}, index=idx)


def test_continuous_daily_matches_bayes_v2_at_its_cost():
    d, w = bv.positions(_bars(), "band_vt", 60, "4h")
    rate = pd.Series(1e-5, index=pd.date_range(d.index[0], d.index[-1], freq="1h"))
    a = bv.continuous_daily(d, w, rate)
    b = bn.continuous_daily(d, w, rate, bv.SIDE_COST)
    pd.testing.assert_series_equal(a, b)


def test_higher_cost_lowers_return():
    d, w = bv.positions(_bars(seed=1), "band_vt", 30, "4h")
    assert bn.continuous_daily(d, w, None, 10e-4).sum() < bn.continuous_daily(d, w, None, 1e-4).sum()


def test_roll_keeps_values_and_moves_at_least_min():
    w = pd.Series(np.r_[np.zeros(300), np.ones(100), -np.ones(200)])
    r = bn.roll(w, np.random.default_rng(3), 180)
    assert sorted(r.tolist()) == sorted(w.tolist())
    assert not r.equals(w)
    short = pd.Series(np.ones(100))
    assert bn.roll(short, np.random.default_rng(3), 180).equals(short)


def test_books_blend_three_lengths_and_flatten_delisted():
    bk = bn.books(_bars(seed=2), flatten_at_end=True)
    assert len(bk) == 3
    for d, w in bk:
        assert (d.index[1] - d.index[0]) == pd.Timedelta("4h")
        assert w.iloc[-2:].eq(0).all()
        assert w.abs().max() <= bv.MAX_W + 1e-9


def test_live_days_skip_warmup_and_group_is_live_mean():
    a, b = _bars(seed=4), _bars(seed=5)
    b = b[b.index >= "2025-03-01"]                      # listed later
    inst = {k: {"bars": x, "rate": None, "books": bn.books(x), "cost": bn.side_cost_bp(9.0)} for k, x in (("A", a), ("B", b))}
    days = bn.live_days(a, pd.Timestamp("2020-01-01"), pd.Timestamp("2030-01-01"))
    assert days[0] == pd.Timestamp("2025-01-31")
    g = bn.group_daily(inst, pd.Timestamp("2020-01-01"), pd.Timestamp("2030-01-01"))
    only_a = bn.instrument_daily(inst["A"]["books"], None, inst["A"]["cost"], days)
    early = g.index < pd.Timestamp("2025-03-31")         # B not yet live: the basket is A alone, not A at half weight
    np.testing.assert_allclose(g[early].to_numpy(), only_a[only_a.index < pd.Timestamp("2025-03-31")].to_numpy())


def test_gaps_counts_missing_bars():
    a = _bars(n=24 * 10)
    a = a.drop(a.index[48:56])                          # 8 hours missing = two 4h bars
    g = bn.gaps(a)
    assert g["missing_4h"] == 2 and g["longest_gap_h"] == 12.0


def test_side_cost():
    assert abs(bn.side_cost_bp(9.0) - 10e-4) < 1e-12
