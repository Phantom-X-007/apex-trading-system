"""Cluster 242 (apex/oi_div.py): no lookahead, the book's arithmetic, and the P&L engine against bayes_v2.continuous_daily. No network."""
import urllib.request

import numpy as np
import pandas as pd
import pytest

from apex import bayes_v2, oi_div as od


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network used in a test")
    monkeypatch.setattr(urllib.request, "urlopen", boom)


def _metrics(seed, start="2023-01-01", days=150):
    rng = np.random.default_rng(seed)
    t = pd.date_range(start, periods=days * 288, freq="5min")
    oi = 1e6 * np.exp(np.cumsum(rng.normal(0, 0.002, len(t))))
    px = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, len(t))))
    return pd.DataFrame({"oi": oi, "oi_usd": oi * px}, index=t)


def _bars(seed, start="2023-01-01", days=150):
    rng = np.random.default_rng(seed)
    t = pd.date_range(start, periods=days * 24, freq="1h")
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, len(t))))
    return pd.DataFrame({"open": np.r_[100, c[:-1]], "high": c * 1.01, "low": c * 0.99, "close": c, "volume": 1.0}, index=t)


def test_snapshot_uses_rows_at_least_5_min_old():
    m = _metrics(1, days=3)
    T = pd.DatetimeIndex([pd.Timestamp("2023-01-02 04:00")])
    s = od.snapshot(m, T)
    row = m.loc[pd.Timestamp("2023-01-02 03:55")]
    assert s["oi"].iloc[0] == pytest.approx(row["oi"])
    assert s["px"].iloc[0] == pytest.approx(row["oi_usd"] / row["oi"])
    # a gap longer than the stale limit gives no signal
    gap = m[(m.index < pd.Timestamp("2023-01-02 03:00")) | (m.index > pd.Timestamp("2023-01-02 05:00"))]
    assert np.isnan(od.snapshot(gap, T)["oi"].iloc[0])


def test_scores_do_not_change_when_the_future_changes():
    m = _metrics(2)
    times = od.decision_times(m.index[0], m.index[-1])
    zo, zp = od.zscores(m, times)
    cut = pd.Timestamp("2023-04-20 08:00")
    m2 = m.copy()
    m2.loc[m2.index > cut - od.LAG, ["oi", "oi_usd"]] *= 3.0
    zo2, zp2 = od.zscores(m2, times)
    past = times <= cut
    assert zo[past].notna().sum() > 50
    pd.testing.assert_series_equal(zo[past], zo2[past])
    pd.testing.assert_series_equal(zp[past], zp2[past])
    assert not np.allclose(zo[~past].dropna(), zo2[~past].dropna())


def test_z_needs_full_90_days():
    m = _metrics(3)
    times = od.decision_times(m.index[0], m.index[-1])
    zo, _ = od.zscores(m, times)
    first = zo.first_valid_index()
    assert first - times[0] >= pd.Timedelta(days=90)


def test_tranches_quintiles_and_minimum():
    S = np.array([[1, 2, 3, 4, 5, 6, 7, 8, 9, 10], [1, 2, 3, 4, np.nan, np.nan, np.nan, np.nan, np.nan, np.nan]], float)
    W = od.tranches(S)
    assert W[0, 8:].tolist() == [0.25, 0.25] and W[0, :2].tolist() == [-0.25, -0.25]
    assert W[0].sum() == pytest.approx(0) and np.abs(W[0]).sum() == pytest.approx(1)
    assert not W[1].any()                                      # under 5 coins: flat


def test_book_holds_each_tranche_one_day():
    T = np.zeros((10, 1))
    T[2, 0] = 1.0
    B = od.book(T)[:, 0]
    assert B[:2].tolist() == [0, 0]
    assert np.allclose(B[2:8], 1 / 6) and B[8] == 0


def test_engine_matches_continuous_daily_and_fills_next_open():
    bars = {"AAA": _bars(4), "BBB": _bars(5), "CCC": _bars(6), "DDD": _bars(7), "EEE": _bars(8)}
    mets = {c: _metrics(10 + i) for i, c in enumerate(bars)}
    rate = pd.Series(1e-4, index=pd.date_range("2023-01-01", "2023-05-30", freq="8h"))
    P = od.Period(bars, mets, {"AAA": rate})
    rng = np.random.default_rng(0)
    B = rng.normal(0, 0.1, (len(P.times), len(P.coins)))
    B[0] = 0.0                                                # continuous_daily cannot hold in its first bar
    held = P.held(B)
    # the decision at close T is first held in the bar that opens at T, never before
    i = 7
    assert np.allclose(held[P.rows[i]], B[i]) and np.allclose(held[P.rows[i] - 1], B[i - 1])
    got = P.daily(held)
    want = None
    for j, c in enumerate(P.coins):
        w = pd.Series(held[:, j], index=P.H).shift(-1).fillna(held[-1, j])   # continuous_daily shifts by one bar
        x = bayes_v2.continuous_daily(bars[c].reindex(P.H), w, rate if c == "AAA" else None)
        want = x if want is None else want.add(x, fill_value=0.0)
    pd.testing.assert_series_equal(got, want.reindex(got.index).fillna(0.0), check_names=False, atol=1e-12, rtol=0)


def test_control_turnover_calibrates():
    bars = {c: _bars(i) for i, c in enumerate("ABCDEFG")}
    mets = {c: _metrics(20 + i) for i, c in enumerate(bars)}
    P = od.Period(bars, mets, {})
    mask = np.isfinite(P.scores("div", "sum"))
    target = P.turnover(od.random_held(P, mask, 0.2, np.random.default_rng(1)))
    p = od.calibrate(P, mask, target)
    assert 0.12 < p < 0.33
