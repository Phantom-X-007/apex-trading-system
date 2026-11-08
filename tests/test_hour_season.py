"""Cluster 241: no lookahead in hour_season."""
import numpy as np
import pandas as pd

from apex import hour_season as hs


def _bars(n=24 * 60, seed=0, start="2024-01-01"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=n, freq="h")
    o = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    return pd.DataFrame({"open": o, "high": o, "low": o, "close": o, "volume": 1.0}, index=idx)


def test_bar_return_is_next_open_over_open_and_gap_is_nan():
    d = _bars(10)
    r = hs.bar_returns(d)
    assert np.isclose(r.iloc[3], d["open"].iloc[4] / d["open"].iloc[3] - 1)
    assert np.isnan(r.iloc[-1])
    g = d.drop(d.index[5])
    assert np.isnan(hs.bar_returns(g).loc[d.index[4]])


def test_pnl_before_t_unchanged_by_future_prices():
    d = _bars()
    sched = hs.schedule([3, 14], [9])
    a = hs.Prepared({"X": d}, "X", {}).run(sched)[0]
    d2 = d.copy()
    cut = d.index[24 * 30]
    d2.loc[d2.index > cut, "open"] *= 1.5
    b = hs.Prepared({"X": d2}, "X", {}).run(sched)[0]
    # the bar opening at `cut` uses the next open, so days strictly before cut's day are untouched
    pd.testing.assert_series_equal(a[a.index < cut.floor("D")], b[b.index < cut.floor("D")])


def test_learning_uses_only_given_data_and_known_drift():
    d = _bars(24 * 400, seed=1)
    o = d["open"].to_numpy().copy()
    # inject +30 bp at hour 13 bars (open 13 -> open 14)
    for i in range(1, len(o)):
        o[i] = o[i - 1] * (o[i] / o[i - 1] if d.index[i - 1].hour != 13 else 1.003)
    d["open"] = o
    L = hs.learn({"BTC": d}, "BTC")
    assert 13 in L["longs"] and len(L["longs"]) <= 3 and len(L["shorts"]) <= 3


def test_pick_respects_t_and_cap():
    st = pd.DataFrame({"mean": np.arange(24) - 12.0, "t": np.r_[np.full(12, -3.0), np.full(12, 3.0)]}, index=range(24))
    longs, shorts = hs.pick(st)
    assert longs == [21, 22, 23] and shorts == [0, 1, 2]
    st["t"] = 1.0
    assert hs.pick(st) == ([], [])


def test_funding_charged_on_bar_ending_at_settlement_and_cost_on_turnover():
    d = _bars(48)
    d["open"] = 100.0                                    # flat price: P&L is cost and funding only
    rate = pd.Series([0.001], index=[pd.Timestamp("2024-01-01 16:00")])
    sched = hs.schedule([15], [])                        # bar 15:00-16:00 ends at the 16:00 settlement
    daily, info = hs.Prepared({"X": d}, "X", {"X": rate}).run(sched)
    day1 = daily.iloc[0]
    assert np.isclose(day1, -0.001 - 2 * hs.SIDE_BP * 1e-4)
    assert info["funding_covered"] == 0.5             # day 2's settlement has no rate
    # held over bar 16 instead: does not end at a settlement, no funding
    daily2, _ = hs.Prepared({"X": d}, "X", {"X": rate}).run(hs.schedule([16], []))
    assert np.isclose(daily2.iloc[0], -2 * hs.SIDE_BP * 1e-4)


def test_consecutive_hours_not_retraded():
    d = _bars(24)
    d["open"] = 100.0
    daily, _ = hs.Prepared({"X": d}, "X", {}).run(hs.schedule([4, 5, 6], []))
    assert np.isclose(daily.iloc[0], -2 * hs.SIDE_BP * 1e-4)


def test_scoring_start_drops_warmup():
    d = _bars(24 * 10)
    p = hs.Prepared({"X": d}, "X", {}, start="2024-01-05")
    assert p.idx[0] == pd.Timestamp("2024-01-05")
