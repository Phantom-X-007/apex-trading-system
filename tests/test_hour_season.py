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


# Autopsy 2026-11-20: a coin on 4-hour or 1-hour funding pays its settlements at every hour its record shows, not only at 00/08/16.
def test_four_hour_coin_pays_the_04_settlement():
    d = _bars(48)
    d["open"] = 100.0
    rate = pd.Series(0.001, index=pd.date_range("2024-01-01 04:00", periods=12, freq="4h"))     # a 4h coin: 04, 08, 12, 16, 20, 00 ...
    daily, info = hs.Prepared({"X": d}, "X", {"X": rate}).run(hs.schedule([3], []))           # bar 03:00-04:00 ends at the 04:00 settlement
    assert np.isclose(daily.iloc[0], -0.001 - 2 * hs.SIDE_BP * 1e-4)                            # before the fix: cost only, no funding
    assert info["funding_covered"] == 1.0


def test_one_hour_coin_pays_every_held_hour_and_short_receives():
    d = _bars(24)
    d["open"] = 100.0
    rate = pd.Series(0.0002, index=pd.date_range("2024-01-01 01:00", periods=24, freq="h"))
    daily, _ = hs.Prepared({"X": d}, "X", {"X": rate}).run(hs.schedule([], [9, 10, 11]))      # short three bars: receives three settlements
    assert np.isclose(daily.iloc[0], 3 * 0.0002 - 2 * hs.SIDE_BP * 1e-4)


def test_eight_hour_coin_unchanged_by_the_fix():
    idx = pd.date_range("2024-01-01", periods=24, freq="h")
    rate = pd.Series(0.001, index=[pd.Timestamp("2024-01-01 08:00"), pd.Timestamp("2024-01-01 16:00")])
    f = hs.bar_funding("X", idx, rate)
    assert f[f.fillna(0) != 0].index.hour.tolist() == [7, 15]
    assert np.isnan(f.iloc[23])                                                                  # the 00:00 settlement with no rate is unknown


def test_dev_only_rerun_never_reads_2026(monkeypatch):
    seen = []

    def load_scored(path):
        seen.append(str(path))
        return {"BTC": _bars(24 * 60, seed=5, start="2021-01-01"), "ETH": _bars(24 * 60, seed=6, start="2021-01-01")}, None

    build = _bars(24 * 400, seed=1)
    o = build["open"].to_numpy().copy()
    for i in range(1, len(o)):
        o[i] = o[i - 1] * (o[i] / o[i - 1] if build.index[i - 1].hour != 13 else 1.003)
    build["open"] = o
    monkeypatch.setattr(hs.sl, "load", lambda path: {"BTC": build, "ETH": build.copy()})
    monkeypatch.setattr(hs.sl, "load_scored", load_scored)
    monkeypatch.setattr(hs, "rates_for", lambda coins: {})
    out = hs.run(draws=5, dev_only=True)
    assert seen == [str(hs.TEST)]
    assert "y2026" not in out["books"]["BTC"] and "test" in out["books"]["BTC"]
