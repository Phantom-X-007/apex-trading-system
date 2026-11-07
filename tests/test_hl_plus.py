import numpy as np
import pandas as pd
import pytest

from apex import hl_plus as p
from tests.test_hl_angles import noise, venue


def test_filled_funding_prefers_binance_and_fills_the_rest():
    idx = pd.date_range("2024-01-01", periods=2)
    fb = pd.DataFrame({"A": [1.0, np.nan], "B": [np.nan, np.nan]}, index=idx)
    fh = pd.DataFrame({"A": [9.0, 9.0], "B": [5.0, 6.0]}, index=idx)
    f = p.filled_funding(fb, fh)
    assert f["A"].tolist() == [1.0, 9.0] and f["B"].tolist() == [5.0, 6.0]


def test_daily_target_rebuilds_each_day_at_full_risk_and_sees_no_later_signal():
    D = venue(300, 120)
    s = noise(D)
    t = p.daily_target(s, D)
    dv = np.log(D["P"]).diff().rolling(30, min_periods=10).std()
    assert (t.abs() * dv).sum(axis=1).iloc[200] == pytest.approx(0.01)
    assert not t.iloc[200].equals(t.iloc[201])
    assert (t.iloc[200] != 0).sum() >= 60
    s2 = s.copy()
    s2.iloc[250:] *= -1
    pd.testing.assert_frame_equal(p.daily_target(s2, D).iloc[:250], t.iloc[:250])


def test_spike_sides_hl_use_the_list_at_the_time_and_never_btc():
    D = venue(300, 120)
    fb = pd.DataFrame(0.0, index=D["P"].index, columns=D["P"].columns)
    t = D["P"].index[200]
    fb.loc[t, "C1"] = 0.003
    fb.loc[t, "C2"] = -0.003
    fb.loc[t, "BTC"] = 0.01
    fb.loc[t, "C118"] = 0.003                      # outside the 100 largest
    s, e = p.spike_sides_hl(fb, D["V"])
    assert s.loc[t, "C1"] == -1 and s.loc[t, "C2"] == 1 and s.loc[t, "BTC"] == 0 and s.loc[t, "C118"] == 0
    assert not e.loc[t, "BTC"]
    fb2 = fb.copy()
    fb2.loc[t, "C1"] = p.SPIKE - 1e-6
    assert p.spike_sides_hl(fb2, D["V"])[0].loc[t, "C1"] == 0


def test_wide_signals_use_no_later_data_and_point_the_stated_way():
    D = venue(200, 40)
    P, V = D["P"], D["V"]
    OI = pd.DataFrame(100.0, index=P.index, columns=P.columns)
    a = p.wide_signals(P, V, OI)
    assert set(a) == {"hl_mom28", "hl_amihud", "hl_turnover", "hl_quiet", "hl_oi_fade"}
    P2, V2, O2 = P.copy(), V.copy(), OI.copy()
    P2.iloc[150:] *= 3
    V2.iloc[150:] *= 3
    O2.iloc[150:] *= 3
    b = p.wide_signals(P2, V2, O2)
    for k in a:
        pd.testing.assert_frame_equal(a[k].iloc[:150], b[k].iloc[:150])
    O3 = OI.copy()
    O3.iloc[100:, 1] = 200.0
    assert p.wide_signals(P, V, O3)["hl_oi_fade"].iloc[100, 1] < 0     # new contracts are faded
    up = P.copy()
    up.iloc[:, 2] = 100 * np.exp(np.arange(200) * 0.01)
    assert p.wide_signals(up, V, OI)["hl_mom28"].iloc[100, 2] > 0
    # the last day's move is skipped
    jump = up.copy()
    jump.iloc[100:, 2] *= 2
    assert p.wide_signals(jump, V, OI)["hl_mom28"].iloc[100, 2] == pytest.approx(p.wide_signals(up, V, OI)["hl_mom28"].iloc[100, 2])
    hot = V.copy()
    hot.iloc[95:, 3] *= 5
    assert p.wide_signals(P, hot, OI)["hl_turnover"].iloc[100, 3] < a["hl_turnover"].iloc[100, 3]


def test_amihud_is_higher_for_the_thinner_coin():
    D = venue(200, 40)
    V = D["V"].copy()
    V.iloc[:, 5] = V.iloc[:, 4] / 100
    x = p.wide_signals(D["P"], V, pd.DataFrame(1.0, index=V.index, columns=V.columns))["hl_amihud"].iloc[150]
    assert x.iloc[5] > x.iloc[4]


def test_pm_btc_bar():
    assert p.passes_pm_btc(0.09, 0.07, 0.01, 0.01)
    assert not p.passes_pm_btc(0.08, 0.07, 0.01, 0.01)
    assert not p.passes_pm_btc(0.09, 0.06, 0.01, 0.01)
    assert not p.passes_pm_btc(0.09, 0.07, 0.0, 0.01)
    assert not p.passes_pm_btc(0.09, 0.07, 0.01, 0.0)


def test_stack_sum_adds_each_book_at_its_share_and_nothing_where_it_has_no_record():
    idx = pd.date_range("2026-01-01", periods=3)
    core = pd.Series(0.001, index=idx)
    fade = pd.Series(0.0, index=idx)
    a = pd.Series([0.01, 0.01], index=idx[:2])
    b = pd.Series(0.02, index=idx)
    r = p.stack_sum(core, fade, 0.5, a, b)
    base = 2 * 0.001 - 0.25 * 0.05 / 365
    assert r.iloc[0] == pytest.approx(base + 0.5 * 0.03)
    assert r.iloc[2] == pytest.approx(base + 0.5 * 0.02)
    assert p.stack_sum(core, fade, 0.0, a, b).iloc[0] == pytest.approx(base)


def test_capped_applies_the_scale_then_the_cap_and_keeps_signs():
    idx = pd.date_range("2026-01-01", periods=2)
    w = pd.DataFrame({"A": [0.01, 0.01], "B": [-0.03, -0.03]}, index=idx)
    c = p.capped(w, pd.Series([2.0, 3.0], index=idx), 0.05)
    assert c["A"].tolist() == [0.02, 0.03]
    assert c["B"].tolist() == [-0.05, -0.05]


def test_cap_bar():
    good = (1.5, 1.6, 1.8, 1.97, 0.1, 0.1, -0.15, -0.5)
    assert p.passes_cap(*good)
    assert not p.passes_cap(1.3, 1.6, 1.8, 1.97, 0.1, 0.1, -0.15, -0.5)
    assert not p.passes_cap(1.5, 1.6, 1.7, 1.97, 0.1, 0.1, -0.15, -0.5)
    assert not p.passes_cap(1.5, 1.6, 1.8, 1.97, 0.0, 0.1, -0.15, -0.5)
    assert not p.passes_cap(1.5, 1.6, 1.8, 1.97, 0.1, 0.0, -0.15, -0.5)
    assert not p.passes_cap(1.5, 1.6, 1.8, 1.97, 0.1, 0.1, -0.3, -0.5)


def test_trend_target_follows_each_coins_trend_at_full_risk_with_no_later_data():
    D = venue(300, 120)
    P, V = D["P"], D["V"]
    w = p.trend_target(P, V)
    z = p.trend_z(P)
    t = P.index[250]
    x = w.loc[t]
    assert ((x[x != 0] > 0) == (z.loc[t][x != 0] > 0)).all()
    assert (x.iloc[100:] == 0).all()               # outside the 100 largest
    dv = np.log(P).diff().rolling(30, min_periods=10).std()
    assert (x.abs() * dv.loc[t]).sum() == pytest.approx(0.01)
    P2 = P.copy()
    P2.iloc[260:] *= 2
    pd.testing.assert_frame_equal(p.trend_target(P2, V).iloc[:259], w.iloc[:259])
    pd.testing.assert_series_equal(p.trend_target(P, V, delay=1).iloc[100:200, 3], w.shift(1).iloc[100:200, 3], check_names=False)


def test_agree_keeps_only_legs_the_trend_supports():
    D = venue(300, 120)
    s = noise(D)
    w = p.agree_weights(s, D)
    z = p.trend_z(D["P"])
    t = [d for d in D["P"].index[150:] if d.dayofweek == 0][0]
    from apex.hl_edge import balanced, universe
    side = balanced(s.where(universe(D["V"], 100)[0]))
    keep = ((side > 0) & (z > 0)) | ((side < 0) & (z < 0))
    full = p.agree_weights(s, D)
    assert keep.loc[t].sum() < (side.loc[t] != 0).sum()
    # on a book held for a week by seven parts, a leg no part ever supported stays flat
    never = side.index[0:0]
    s2 = s.copy()
    s2.iloc[250:] *= -1
    pd.testing.assert_frame_equal(p.agree_weights(s2, D).iloc[:250], w.iloc[:250])
    pd.testing.assert_series_equal(p.agree_weights(s, D, 1).iloc[100:200, 3], w.shift(1).iloc[100:200, 3], check_names=False)


def test_agree_drops_a_short_on_a_rising_coin():
    D = venue(300, 120)
    P = D["P"].copy()
    P["C7"] = 100 * np.exp(np.arange(300) * 0.02)  # always rising
    D2 = {**D, "P": P}
    s = pd.DataFrame(0.0, index=P.index, columns=P.columns) + pd.Series(np.arange(P.shape[1], 0, -1.0), index=P.columns)
    s["C7"] = -1e6                                 # always the worst, so always a short by carry
    w = p.agree_weights(s, D2)
    assert (w["C7"].iloc[150:] == 0).all()


def test_seasoned_waits_for_days_with_a_price():
    idx = pd.date_range("2026-01-01", periods=100)
    P = pd.DataFrame({"A": 1.0, "B": np.nan}, index=idx)
    P.iloc[50:, 1] = 1.0
    s = pd.DataFrame(1.0, index=idx, columns=P.columns)
    x = p.seasoned(s, P)
    assert x["A"].iloc[p.SEASON_DAYS - 2 : p.SEASON_DAYS].isna().tolist() == [True, False]
    assert x["B"].isna().all()


def test_capped_book_holds_no_coin_past_the_cap():
    D = venue(300, 60)
    D["P"].iloc[:] = 100.0 * np.exp(np.cumsum(np.random.default_rng(3).normal(0, 0.0005, D["P"].shape), axis=0))
    w = pd.DataFrame(0.0, index=D["P"].index, columns=D["P"].columns)
    w.iloc[:, 1] = 0.01
    seen = []
    orig = p.hl_net

    def spy(x, d, c=1.0):
        seen.append(x)
        return orig(x, d, c)

    p.hl_net = spy
    try:
        p.capped_book(w, D)
    finally:
        p.hl_net = orig
    assert seen[-1].abs().max().max() <= p.COIN_CAP + 1e-12
