import numpy as np
import pandas as pd
import pytest

from apex import hl_onchain as o
from apex.data import fees as f
from tests.test_hl_angles import venue


def frame(values, n=100, start="2024-01-01"):
    return pd.DataFrame(values, index=pd.date_range(start, periods=n))


def test_low_float_is_the_unlocked_share_and_needs_a_schedule():
    idx = pd.date_range("2024-01-01", periods=5)
    U = pd.DataFrame({"A": [10.0] * 5, "B": [0.0] * 5}, index=idx)
    s = o.low_float_signal(U, pd.Series({"A": 100.0, "B": 50.0}), idx, ["A", "B", "C"])
    assert s["A"].tolist() == [0.1] * 5
    assert s["B"].isna().all() and s["C"].isna().all()


def test_yield_is_a_month_of_flow_over_value_read_a_day_late():
    n = 60
    idx = pd.date_range("2024-01-01", periods=n)
    P = pd.DataFrame({"A": 2.0}, index=idx)
    U = pd.DataFrame({"A": 100.0}, index=idx)
    flow = pd.DataFrame({"A": 1.0}, index=idx)
    s = o.yield_signal(flow, U, P)
    assert s["A"].iloc[50] == pytest.approx(30.0 / 200.0)
    F2 = flow.copy()
    F2.iloc[50] = 1000.0                           # the day's own figure is not known that day
    assert o.yield_signal(F2, U, P)["A"].iloc[50] == pytest.approx(s["A"].iloc[50])
    assert o.yield_signal(F2, U, P)["A"].iloc[51] > s["A"].iloc[51]
    assert o.yield_signal(flow, U * 0, P)["A"].isna().all()


def test_yield_on_a_coin_with_no_record_has_no_signal():
    idx = pd.date_range("2024-01-01", periods=60)
    P = pd.DataFrame({"A": 2.0, "B": 2.0}, index=idx)
    U = pd.DataFrame({"A": 100.0, "B": 100.0}, index=idx)
    s = o.yield_signal(pd.DataFrame({"A": 1.0}, index=idx), U, P)
    assert s["B"].isna().all()


def test_growth_is_fees_growth_less_the_price_move():
    idx = pd.date_range("2024-01-01", periods=120)
    P = pd.DataFrame({"A": 100.0}, index=idx)
    flow = pd.DataFrame({"A": np.r_[np.full(60, 1.0), np.full(60, 2.0)]}, index=idx)
    g = o.growth_signal(flow, P)
    assert g["A"].iloc[88] == pytest.approx(np.log(2.0), abs=1e-9)
    Up = P * np.exp(np.arange(120) * 0.01).reshape(-1, 1)
    assert o.growth_signal(flow, Up)["A"].iloc[88] == pytest.approx(np.log(2.0) - 0.28, abs=1e-6)
    F2 = flow.copy()
    F2.iloc[100] = 1000.0
    assert o.growth_signal(F2, P)["A"].iloc[100] == pytest.approx(g["A"].iloc[100])
    assert o.growth_signal(flow * 0, P)["A"].isna().all()


def test_chain_signal_is_two_weeks_of_growth_a_day_late():
    idx = pd.date_range("2024-01-01", periods=40)
    P = pd.DataFrame({"A": 1.0, "B": 1.0}, index=idx)
    st = pd.DataFrame({"A": 100.0 * np.exp(np.arange(40) * 0.01)}, index=idx)
    s = o.chain_signal(st, P)
    assert s["A"].iloc[30] == pytest.approx(0.14)
    assert s["B"].isna().all()
    S2 = st.copy()
    S2.iloc[30:] *= 10
    assert o.chain_signal(S2, P)["A"].iloc[30] == pytest.approx(s["A"].iloc[30])


def test_composite_is_the_mean_rank_and_neutral_where_a_signal_has_no_view():
    D = venue(100, 60)
    from apex.hl_edge import universe
    e = universe(D["V"], 50)[0]
    rng = np.random.default_rng(1)
    a = pd.DataFrame(rng.normal(size=D["P"].shape), index=D["P"].index, columns=D["P"].columns)
    b = pd.DataFrame(rng.normal(size=D["P"].shape), index=D["P"].index, columns=D["P"].columns)
    b.iloc[:, 3] = np.nan
    c = o.composite(a, b, D["V"], top=50)
    t = D["P"].index[80]
    assert c.loc[t].iloc[5] == pytest.approx((o.rank_signal(a, e).loc[t].iloc[5] + o.rank_signal(b, e).loc[t].iloc[5]) / 2)
    assert c.loc[t].iloc[3] == pytest.approx(o.rank_signal(a, e).loc[t].iloc[3] / 2)
    assert c.loc[t].iloc[55:].isna().all()


def test_mix_share_limits_and_sees_only_earlier_days():
    idx = pd.date_range("2024-01-01", periods=151)
    s = pd.Series(np.where(np.arange(151) % 2 == 0, 1.0, 2.0), index=idx)
    s.iloc[150] = 2.0                              # 150 earlier readings, half each, median 1.5. With today it would be 2
    assert o.mix_share(s).iloc[150] == pytest.approx(2.0 / 1.5)
    assert o.mix_share(s).iloc[:60].eq(1.0).all()
    s.iloc[150] = 100.0
    assert o.mix_share(s).iloc[150] == o.MIX_HIGH
    s.iloc[150] = 0.0001
    assert o.mix_share(s).iloc[150] == o.MIX_LOW


def test_chart_series_reads_days_and_skips_junk():
    s = f.chart_series([[1704067200, 5], [1704153600, "x"], [1704240000, 7.5]])
    assert s.tolist() == [5.0, 7.5] and s.index[0] == pd.Timestamp("2024-01-01")
    assert f.chart_series(None).empty


def test_protocol_slugs_need_real_size():
    o_ = {"protocols": [{"slug": "a", "totalAllTime": 2e6}, {"slug": "b", "totalAllTime": 10.0}, {"slug": "c"}, {"totalAllTime": 9e9}]}
    assert f.protocol_slugs(o_) == ["a"]


def test_sum_by_symbol_adds_versions_day_by_day():
    i = pd.date_range("2024-01-01", periods=3)
    a, b = pd.Series([1.0, 1.0, 1.0], index=i), pd.Series([2.0, 2.0], index=i[1:])
    assert f.sum_by_symbol([("X", a), ("X", b), ("Y", b)])["X"].tolist() == [1.0, 3.0, 3.0]


def test_stable_series_reads_the_usd_total():
    s = f.stable_series([{"date": "1704067200", "totalCirculatingUSD": {"peggedUSD": 9.0}}, {"date": "1704153600", "totalCirculatingUSD": {"peggedEUR": 1.0}}])
    assert s.tolist() == [9.0]


def test_has_book_needs_a_trade_inside_the_dates():
    i = pd.date_range("2024-01-01", periods=4)
    assert not o.has_book(pd.Series(dtype=float, index=pd.DatetimeIndex([])), "2024-01-01", "2024-02-01")
    assert not o.has_book(pd.Series(0.0, index=i), "2024-01-01", "2024-02-01")
    assert o.has_book(pd.Series([0, 0, 0.1, 0], index=i), "2024-01-01", "2024-02-01")
    assert not o.has_book(pd.Series([0, 0, 0.1, 0], index=i), "2024-01-01", "2024-01-02")
