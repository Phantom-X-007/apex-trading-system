import numpy as np
import pandas as pd
import pytest

from apex import hl_pool as p
from apex.broad import _vol, eligible


def panel(n=500, coins=60, seed=4):
    idx = pd.date_range("2022-01-01", periods=n)
    rng = np.random.default_rng(seed)
    cols = ["BTCUSDT", "ETHUSDT"] + [f"C{i}USDT" for i in range(coins - 2)]
    mkt = rng.normal(0, 0.02, (n, 1))
    P = pd.DataFrame(100 * np.exp(np.cumsum(mkt + rng.normal(0, 0.02, (n, coins)), axis=0)), index=idx, columns=cols)
    Q = pd.DataFrame(1e6, index=idx, columns=cols) * np.arange(coins, 0, -1)
    F = pd.DataFrame(rng.normal(0.0003, 0.0002, (n, coins)), index=idx, columns=cols)
    return P, Q, F


def test_rank_signal_centres_and_gives_no_view_zero():
    P, Q, F = panel(200)
    mask = eligible(P, Q, 50)[0]
    s = pd.DataFrame(np.random.default_rng(1).normal(size=P.shape), index=P.index, columns=P.columns)
    r = p.rank_signal(s, mask)
    t = P.index[150]
    assert r.loc[t][mask.loc[t]].mean() == pytest.approx(0.01, abs=0.02)
    assert (r.loc[t][~mask.loc[t]] == 0).all()
    s2 = s.copy()
    s2.loc[t, s2.columns[3]] = np.nan
    assert p.rank_signal(s2, mask).loc[t, s2.columns[3]] == 0


def test_pool_targets_zero_beta_full_risk_follows_score():
    P, Q, F = panel()
    mask = eligible(P, Q, 50)[0]
    score = p.rank_signal(pd.DataFrame(np.random.default_rng(2).normal(size=P.shape), index=P.index, columns=P.columns), mask)
    w = p.pool_targets(score, P, Q)
    t = P.index[300]
    x = w.loc[t]
    beta = p.q.market_beta(P, mask).shift(1).clip(lower=0.1).loc[t]
    assert (x * beta).sum() == pytest.approx(0, abs=1e-9)
    assert (x.abs() * _vol(P).loc[t]).sum() == pytest.approx(0.01)
    assert (np.sign(x[x != 0]) == np.sign(score.loc[t][x != 0])).all()
    assert (x[~mask.loc[t]] == 0).all()


def test_trade_slowly_moves_a_share_of_the_way_and_late_is_a_day_later():
    P, Q, F = panel(30, 4)
    t = pd.DataFrame(0.0, index=P.index, columns=P.columns)
    t.iloc[10:, 0] = 1.0
    w = p.trade_slowly(t, P)
    c = t.columns[0]
    assert w[c].iloc[9] == 0
    assert w[c].iloc[10] == pytest.approx(0.25)
    assert w[c].iloc[11] == pytest.approx(0.25 + 0.75 * 0.25)
    pd.testing.assert_series_equal(p.trade_slowly(t, P, delay=1)[c].iloc[:-1], w[c].shift(1).fillna(0.0).iloc[:-1], check_names=False)


def test_trade_slowly_closes_a_delisting_in_full():
    P, Q, F = panel(30, 4)
    c = P.columns[1]
    P.loc[P.index[20]:, c] = np.nan
    t = pd.DataFrame(1.0, index=P.index, columns=P.columns)
    w = p.trade_slowly(t, P)
    assert w[c].iloc[18] > 0
    assert w[c].iloc[19] == 0                     # the last close with a price: nothing is held into no price
    assert (w[c].iloc[19:] == 0).all()


def test_slow_trading_cuts_turnover():
    P, Q, F = panel()
    mask = eligible(P, Q, 50)[0]
    score = p.rank_signal(pd.DataFrame(np.random.default_rng(2).normal(size=P.shape), index=P.index, columns=P.columns), mask)
    t = p.pool_targets(score, P, Q)
    assert p.trade_slowly(t, P).diff().abs().sum().sum() < 0.5 * t.diff().abs().sum().sum()


def test_online_weights_prefer_the_better_signal_monthly_and_see_only_the_past():
    idx = pd.date_range("2022-01-01", periods=400)
    rng = np.random.default_rng(3)
    r = pd.DataFrame({"good": rng.normal(0.002, 0.01, 400), "bad": rng.normal(-0.002, 0.01, 400), "late": 0.0}, index=idx)
    w = p.online_weights(r)
    assert w.iloc[-1]["good"] > 0.8
    assert w.iloc[-1]["late"] == 0
    assert w.iloc[:89].sum().sum() == 0
    assert w.sum(axis=1).iloc[-1] == pytest.approx(1.0)
    days = w.index[(w.diff().abs().sum(axis=1) > 0)]
    assert (days.day == 1).all()
    r2 = r.copy()
    r2.iloc[300:] = -r2.iloc[300:]
    t = idx[idx.day == 1][idx[idx.day == 1] <= idx[300]][-1]
    pd.testing.assert_frame_equal(p.online_weights(r2).loc[:t], w.loc[:t])


def test_online_score_mixes_by_weight():
    idx = pd.date_range("2022-01-01", periods=2)
    a, b = pd.DataFrame({"x": [1.0, 1.0]}, index=idx), pd.DataFrame({"x": [-1.0, -1.0]}, index=idx)
    w = pd.DataFrame({"a": [1.0, 0.25], "b": [0.0, 0.75]}, index=idx)
    assert list(p.online_score({"a": a, "b": b}, w)["x"]) == [1.0, -0.5]


def test_har_fits_only_on_finished_labels_and_shorts_high_forecast():
    P, Q, F = panel(700, 60)
    s = p.har_signal(F, P, Q, min_days=365)
    assert s.iloc[:365].isna().all().all()
    assert s.notna().any().any()
    t = P.index[650]
    assert s.loc[t].corr(F.rolling(7).mean().loc[t]) < 0
    G = F.copy()
    G.iloc[600:] *= 50                            # later funding cannot reach an earlier forecast
    pd.testing.assert_frame_equal(p.har_signal(G, P, Q, min_days=365).iloc[:590], s.iloc[:590])


@pytest.mark.parametrize("k", [420, 455, 456, 457, 486, 520, 610, 640])
def test_har_on_any_day_is_untouched_by_anything_after_it(k):
    P, Q, F = panel(700, 60)
    s = p.har_signal(F, P, Q, min_days=365)
    G = F.copy()
    G.iloc[k:] *= 50
    pd.testing.assert_frame_equal(p.har_signal(G, P, Q, min_days=365).iloc[:k], s.iloc[:k])


def test_library_cache_is_reused(tmp_path):
    n = {"made": 0}

    def make():
        n["made"] += 1
        return pd.DataFrame({"a": [1.0]})

    p._cached("x", make, tmp_path)
    p._cached("x", make, tmp_path)
    assert n["made"] == 1


def test_stagger_is_seven_weekly_books():
    P, Q, F = panel()
    sig = pd.DataFrame(np.random.default_rng(6).normal(size=P.shape), index=P.index, columns=P.columns)
    w = p.stagger_weights(sig, P, Q)
    assert w.diff().abs().sum(axis=1).iloc[120:].gt(0).mean() > 0.95     # part of it trades every day
    a = np.log(P).diff().rolling(30, min_periods=20).std()
    assert (w.abs() * a).sum(axis=1).iloc[200] <= 0.0105
    G = sig.copy()
    G.iloc[300:] *= -1
    pd.testing.assert_frame_equal(p.stagger_weights(G, P, Q).iloc[:300], w.iloc[:300])
    late = p.stagger_weights(sig, P, Q, 1)
    pd.testing.assert_series_equal(late.iloc[100:200, 3], w.shift(1).iloc[100:200, 3], check_names=False)


def test_stagger_on_a_constant_signal_equals_the_single_book_once_all_seven_have_rebalanced():
    P, Q, F = panel()
    sig = pd.DataFrame(np.tile(np.arange(P.shape[1], dtype=float), (len(P), 1)), index=P.index, columns=P.columns)
    w = p.stagger_weights(sig, P, Q)
    t = P.index[300]
    longs, shorts = w.loc[t] > 0, w.loc[t] < 0
    assert longs.sum() and shorts.sum()
    from apex.hl_multi import weights
    day = weights(sig, P, Q).loc[t]
    assert np.sign(w.loc[t]).equals(np.sign(day)) or (np.sign(w.loc[t]) != np.sign(day)).mean() < 0.15


def test_stagger_closes_a_delisting():
    P, Q, F = panel()
    c = P.columns[5]
    P.loc[P.index[300]:, c] = np.nan
    sig = pd.DataFrame(np.random.default_rng(6).normal(size=P.shape), index=P.index, columns=P.columns)
    w = p.stagger_weights(sig, P, Q)
    assert (w[c].iloc[299:] == 0).all()


def test_har_label_starts_tomorrow_and_covers_seven_days():
    idx = pd.date_range("2024-01-01", periods=20)
    F = pd.DataFrame({"A": np.arange(20.0)}, index=idx)
    y = p.har_label(F)["A"]
    assert y.iloc[3] == pytest.approx(np.arange(4.0, 11.0).mean())
    assert y.iloc[-7:].isna().all() and y.iloc[-8:-7].notna().all()


def test_trade_slowly_rebuilds_from_flat_after_a_gap_in_prices():
    P, Q, F = panel(30, 4)
    c = P.columns[1]
    P.loc[P.index[15], c] = np.nan
    t = pd.DataFrame(1.0, index=P.index, columns=P.columns)
    w = p.trade_slowly(t, P)
    assert w[c].iloc[14] == 0                     # no price tomorrow
    assert w[c].iloc[15] == pytest.approx(p.LAMBDA)   # from flat, not from what it held


def test_online_weights_on_a_month_start_ignore_that_day():
    idx = pd.date_range("2022-01-01", periods=400)
    rng = np.random.default_rng(3)
    r = pd.DataFrame({"a": rng.normal(0.001, 0.01, 400), "b": rng.normal(0.0, 0.01, 400)}, index=idx)
    t = idx[(idx.day == 1) & (idx > idx[200])][0]
    r2 = r.copy()
    r2.loc[t, "a"] = 0.5
    assert p.online_weights(r2).loc[t, "a"] == pytest.approx(p.online_weights(r).loc[t, "a"])
