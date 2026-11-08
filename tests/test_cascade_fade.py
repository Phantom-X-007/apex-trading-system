"""Fast synthetic checks for cluster 244 (apex/cascade_fade.py). No data files are read."""
import numpy as np
import pandas as pd

from apex import cascade_fade as cf


def _bars(n=1200, seed=1):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq="h")
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.005, n)))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.001, "low": np.minimum(o, c) * 0.999, "close": c,
                         "volume": rng.uniform(1, 2, n)}, index=idx)


def _funding(idx, value):
    t = pd.date_range(idx[0].floor("D"), idx[-1], freq="8h")
    return pd.Series(value, index=t)


def _crash(d, i, drop=0.08, vol=20.0):
    d = d.copy()
    d.iloc[i, d.columns.get_loc("close")] = d["open"].iloc[i] * (1 - drop)
    d.iloc[i, d.columns.get_loc("low")] = d["close"].iloc[i] * 0.995
    d.iloc[i, d.columns.get_loc("volume")] = vol
    d.iloc[i + 1:, d.columns.get_loc("open")] = d["open"].iloc[i + 1:] * (1 - drop)   # keep the path continuous after the crash
    for k in ("high", "low", "close"):
        d.iloc[i + 1:, d.columns.get_loc(k)] = d[k].iloc[i + 1:] * (1 - drop)
    return d


def test_event_needs_drop_volume_and_positive_funding():
    d = _crash(_bars(), 1000)
    pos = cf.features(d, _funding(d.index, 1e-4))
    neg = cf.features(d, _funding(d.index, -1e-4))
    assert cf.events(pos, 1, 4, 5)[1000]
    assert not cf.events(neg, 1, 4, 5)[1000]                     # longs not crowded: no fade event
    assert cf.events(pos, 1, 4, 5).sum() == 1
    quiet = d.copy(); quiet.iloc[1000, quiet.columns.get_loc("volume")] = 1.5
    assert not cf.events(cf.features(quiet, _funding(d.index, 1e-4)), 1, 4, 5)[1000]


def test_no_funding_means_no_event():
    d = _crash(_bars(), 1000)
    f = cf.features(d, pd.Series(dtype=float))
    assert not cf.events(f, 1, 3, 3).any()
    stale = pd.Series([1e-4], index=[d.index[0]])                # one print long before: too old to count
    assert not cf.events(cf.features(d, stale), 1, 3, 3).any()


def test_trailing_stats_use_past_only():
    d = _bars()
    f = cf.features(d, _funding(d.index, 1e-4))
    d2 = d.copy(); d2.iloc[900:, d2.columns.get_loc("volume")] *= 100; d2.iloc[900:, d2.columns.get_loc("close")] *= 1.3
    f2 = cf.features(d2, _funding(d.index, 1e-4))
    assert np.allclose(f["sd"].iloc[:901].dropna(), f2["sd"].iloc[:901].dropna())
    assert np.allclose(f["med"].iloc[:901].dropna(), f2["med"].iloc[:901].dropna())


def test_trade_hold_costs_and_stop():
    idx = pd.date_range("2024-01-01", periods=10, freq="h")
    flat = pd.DataFrame({"open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0, "volume": 1.0}, index=idx)
    fund = cf._fund_cum(pd.Series(dtype=float))
    j, g, n = cf.trade(flat, 1, 1, 1.0, 6, fund)
    assert j == 6 and g == 0 and abs(n + 19e-4) < 1e-12           # 4.5 + 4.5 + 10 bp
    hit = flat.copy(); hit.iloc[3, hit.columns.get_loc("low")] = 97.0
    j, g, n = cf.trade(hit, 1, 1, 1.0, 6, fund)                    # stop 2 x range = 2 below 100
    assert j == 3 and abs(g - (-0.02)) < 1e-12
    gap = flat.copy(); gap.iloc[3, gap.columns.get_loc("open")] = 96.0; gap.iloc[3, gap.columns.get_loc("low")] = 95.0
    j, g, _ = cf.trade(gap, 1, 1, 1.0, 6, fund)
    assert abs(g - (-0.04)) < 1e-12                                # gapped through: filled at the open


def test_funding_charged_by_side():
    idx = pd.date_range("2024-01-01", periods=30, freq="h")
    flat = pd.DataFrame({"open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0, "volume": 1.0}, index=idx)
    rate = pd.Series([1e-3, 1e-3, 1e-3, 1e-3], index=pd.to_datetime(["2024-01-01 00:00", "2024-01-01 08:00", "2024-01-01 16:00", "2024-01-02 00:00"]))
    fund = cf._fund_cum(rate)
    _, _, nl = cf.trade(flat, 1, 1, 1.0, 24, fund)                 # 01:00 to 01:00 next day: settlements 08, 16, 00 paid
    _, _, ns = cf.trade(flat, 1, -1, 1.0, 24, fund)
    assert abs(nl - (-19e-4 - 3e-3)) < 1e-12 and abs(ns - (-19e-4 + 3e-3)) < 1e-12


def test_one_position_at_a_time_and_control_matches_count():
    d = _bars(1500)
    d = _crash(d, 1000); d = _crash(d, 1003); d = _crash(d, 1300)
    rate = _funding(d.index, 1e-4)
    f = cf.features(d, rate)
    ev = cf.events(f, 1, 3, 3)
    t = cf.run_rule(d, ev, 1, 24, cf._fund_cum(rate))
    assert len(t) == 2                                             # 1003 falls inside the first trade
    prep = {"X": (d, f, cf._fund_cum(rate))}
    s = cf.control(prep, {"X": t}, 1, 24, None, d.index[0], d.index[-1], seed=1)
    assert np.isfinite(s)
