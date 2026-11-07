import numpy as np
import pandas as pd
import pytest

from apex import hl_supply as s

IDX = pd.date_range("2024-01-01", periods=80)


def sched(values):
    return pd.DataFrame(values, index=pd.date_range("2024-01-01", periods=120))


def test_usd_signal_is_dollars_coming_over_volume_ended_the_day_before():
    U = sched({"A": 100.0})
    U.iloc[50:, 0] = 200.0
    P = pd.DataFrame({"A": 2.0}, index=IDX)
    Q = pd.DataFrame({"A": 400.0}, index=IDX)
    x = s.usd_signal(U, P, Q)
    assert x["A"].iloc[30] == pytest.approx(-(100.0 * 2.0) / 400.0)       # 30 days on from day 30 is past the step at 50
    assert x["A"].iloc[15] == 0
    Q2 = Q.copy()
    Q2.iloc[30:] = 1e9                             # today's volume is not known at today's close when this was set
    assert s.usd_signal(U, P, Q2)["A"].iloc[30] == pytest.approx(x["A"].iloc[30])
    assert s.usd_signal(U * 0, P, Q)["A"].isna().all()


def test_ex_insider_leaves_out_the_insiders_and_counts_a_coin_with_none_whole():
    U = sched({"A": 100.0, "B": 100.0})
    U.iloc[50:, 0] = 200.0
    U.iloc[50:, 1] = 200.0
    I = sched({"A": 50.0})
    I.iloc[50:, 0] = 150.0                         # all of A's step is insiders
    x = s.ex_insider_signal(U, I, IDX, ["A", "B"])
    assert x["A"].iloc[30] == pytest.approx(0.0)
    assert x["B"].iloc[30] == pytest.approx(-1.0)


def test_cliff_is_the_largest_day_coming_against_now_and_ignores_slow_vesting():
    U = sched({"A": 100.0 + np.arange(120) * 0.1, "B": 100.0})
    U.iloc[50:, 1] = 150.0
    x = s.cliff_signal(U, IDX, ["A", "B"])
    assert x["B"].iloc[30] == pytest.approx(-0.5)
    assert x["B"].iloc[15] == 0                    # the step is more than 30 days on
    assert x["B"].iloc[50] == 0                    # already past
    assert abs(x["A"].iloc[30]) < 0.002


def test_cliff_window_is_the_next_days_only():
    U = sched({"B": 100.0})
    U.iloc[31:, 0] = 150.0
    x = s.cliff_signal(U, IDX, ["B"])["B"]
    assert x.iloc[30] == pytest.approx(-0.5)       # tomorrow counts
    assert x.iloc[31] == 0                         # today's step is no longer to come
    assert x.iloc[1] == pytest.approx(-0.5)        # 30 days ahead counts
    assert x.iloc[0] == 0


def test_hack_sides_wait_a_day_need_size_and_the_list():
    idx = pd.date_range("2024-01-01", periods=10)
    cols = ["AUSDT", "BUSDT", "CUSDT"]
    e = pd.DataFrame(True, index=idx, columns=cols)
    e["CUSDT"] = False
    h = pd.DataFrame([{"date": idx[3], "symbol": "A", "usd": 2e6}, {"date": idx[3], "symbol": "B", "usd": 1e3}, {"date": idx[3], "symbol": "C", "usd": 2e6}, {"date": idx[3], "symbol": None, "usd": 2e6}, {"date": idx[3], "symbol": "Z", "usd": 2e6}])
    x = s.hack_sides(h, idx, cols, e)
    assert x.loc[idx[4], "AUSDT"] == -1 and x.loc[idx[3], "AUSDT"] == 0
    assert x["BUSDT"].sum() == 0 and x["CUSDT"].sum() == 0


def test_sector_signal_scores_a_coin_by_its_sectors_and_skips_the_last_day():
    idx = pd.date_range("2024-01-01", periods=60)
    cols = [f"C{i}USDT" for i in range(12)]
    P = pd.DataFrame(100.0, index=idx, columns=cols)
    for c in cols[:6]:
        P[c] = 100.0 * np.exp(np.arange(60) * 0.01)
    mask = pd.DataFrame(True, index=idx, columns=cols)
    secs = {"up": [f"C{i}" for i in range(6)], "flat": [f"C{i}" for i in range(6, 12)], "tiny": ["C0", "C6"]}
    x = s.sector_signal(P, mask, secs)
    assert x["C0USDT"].iloc[50] == pytest.approx(0.27) and x["C7USDT"].iloc[50] == pytest.approx(0.0)
    J = P.copy()
    J.iloc[50:, 0] *= 3
    assert s.sector_signal(J, mask, secs)["C1USDT"].iloc[50] == pytest.approx(x["C1USDT"].iloc[50])
    M = mask.copy()
    M["C1USDT"] = False
    assert np.isnan(s.sector_signal(P, M, secs)["C1USDT"].iloc[50])


def test_sector_needs_enough_coins_trading_and_averages_a_coin_in_two():
    idx = pd.date_range("2024-01-01", periods=60)
    cols = [f"C{i}USDT" for i in range(12)]
    P = pd.DataFrame(100.0, index=idx, columns=cols)
    for c in cols[:6]:
        P[c] = 100.0 * np.exp(np.arange(60) * 0.01)
    mask = pd.DataFrame(True, index=idx, columns=cols)
    secs = {"up": [f"C{i}" for i in range(6)], "flat": ["C0"] + [f"C{i}" for i in range(6, 12)]}
    x = s.sector_signal(P, mask, secs)
    flat_mean = 0.27 / 7
    assert x["C0USDT"].iloc[50] == pytest.approx((0.27 + flat_mean) / 2)
    few = mask.copy()
    few[cols[2:6]] = False                         # "up" has only two left that day
    assert np.isnan(s.sector_signal(P, few, {"up": secs["up"]})["C0USDT"].iloc[50])


def test_size_signal_longs_the_smallest():
    idx = pd.date_range("2024-01-01", periods=2)
    P = pd.DataFrame({"A": [1.0, 1.0], "B": [10.0, 10.0]}, index=idx)
    U = pd.DataFrame({"A": [100.0, 100.0], "B": [100.0, 0.0]}, index=idx)
    x = s.size_signal(U, P)
    assert x["A"].iloc[0] > x["B"].iloc[0]
    assert np.isnan(x["B"].iloc[1])


def test_blend_is_the_mean_of_the_horizons_ranks_and_needs_a_schedule():
    idx = pd.date_range("2024-01-01", periods=30)
    fut = pd.date_range("2024-01-01", periods=140)
    cols = [f"C{i}" for i in range(6)]
    U = pd.DataFrame({c: 100.0 * np.exp(np.arange(140) * 0.001 * (i + 1)) for i, c in enumerate(cols)}, index=fut)
    mask = pd.DataFrame(True, index=idx, columns=cols + ["Z"])
    x = s.blend_signal(U, mask, idx, cols + ["Z"])
    assert x.iloc[10]["C0"] > x.iloc[10]["C5"]     # the slowest unlock ranks highest
    assert np.isnan(x.iloc[10]["Z"])


def test_market_pressure_is_coming_dollars_over_value_among_the_list():
    idx = pd.date_range("2024-01-01", periods=10)
    U = pd.DataFrame({"A": 100.0, "B": 100.0}, index=pd.date_range("2024-01-01", periods=60))
    U.iloc[35:, 0] = 200.0
    P = pd.DataFrame({"A": 1.0, "B": 3.0}, index=idx)
    mask = pd.DataFrame(True, index=idx, columns=["A", "B"])
    x = s.market_pressure(U, P, mask)
    assert x.iloc[0] == 0
    assert x.iloc[5] == pytest.approx(100.0 / 400.0)
    m2 = mask.copy()
    m2["B"] = False
    assert s.market_pressure(U, P, m2).iloc[5] == pytest.approx(1.0)


def test_below_median_ends_the_day_before():
    i = pd.date_range("2024-01-01", periods=151)
    x = pd.Series(np.where(np.arange(151) % 2 == 0, 1.0, 2.0), index=i)
    x.iloc[150] = 1.25                             # median before today is 1.5. With today in it, it would be 1.25 or less, and it would not be under
    assert s.below_median(x).iloc[150]
    assert not s.below_median(x).iloc[:90].any()


def test_fear_on_holds_from_extreme_fear_to_the_middle():
    i = pd.date_range("2024-01-01", periods=7)
    v = pd.Series([40.0, 25.0, 30.0, 49.0, 50.0, 40.0, 10.0], index=i)
    assert s.fear_on(v, i).tolist() == [False, True, True, True, False, False, True]


def test_ribbon_goes_on_when_the_fast_crosses_over_holds_and_is_late():
    i = pd.date_range("2024-01-01", periods=300)
    h = pd.Series(100.0, index=i)
    h.iloc[120:160] = 50.0                         # miners shut off, then come back
    on = s.ribbon_on(h, i)
    first = on.idxmax()
    a, b = h.rolling(30).mean(), h.rolling(60).mean()
    cross = ((a > b) & (a.shift(1) <= b.shift(1)))
    t = cross[cross].index[0]
    assert first == t + pd.Timedelta(days=1)       # a day late
    assert on.loc[t + pd.Timedelta(days=1):t + pd.Timedelta(days=60)].all()
    assert not on.iloc[:120].any()
    h2 = h.copy()
    h2.iloc[t.value and i.get_loc(t) + 1:] *= 3
    pd.testing.assert_series_equal(s.ribbon_on(h2, i).loc[:t + pd.Timedelta(days=1)], on.loc[:t + pd.Timedelta(days=1)])


def test_timing_weights_half_each_and_late():
    i = pd.date_range("2024-01-01", periods=4)
    P = pd.DataFrame(1.0, index=i, columns=["BTCUSDT", "ETHUSDT", "C"])
    on = pd.Series([False, True, True, False], index=i)
    assert s.timing_weights(on, P)["BTCUSDT"].tolist() == [0, .5, .5, 0]
    assert s.timing_weights(on, P, 1)["ETHUSDT"].tolist() == [0, 0, .5, .5]
    assert s.timing_weights(on, P)["C"].sum() == 0
