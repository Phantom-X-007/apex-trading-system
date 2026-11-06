"""The rules of clusters 57 and 58. Above all, nothing may see tomorrow's price, and a locked holdout must stay locked."""
import numpy as np
import pandas as pd
import pytest

from apex import hl_multi as hm


def panel(days=260, coins=24, seed=3):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2022-01-03", periods=days, freq="D")
    cols = [f"C{i}USDT" for i in range(coins - 1)] + [hm.BTC]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.03, (days, coins)), axis=0)), index=idx, columns=cols)
    Q = pd.DataFrame(1e7, index=idx, columns=cols)
    F = pd.DataFrame(0.0, index=idx, columns=cols)
    return P, Q, F


def test_signal_directions():
    idx = pd.date_range("2022-01-01", periods=120)
    calm = 100 * np.exp(np.cumsum(np.tile([0.001, -0.001], 60)))
    wild = 100 * np.exp(np.cumsum(np.tile([0.2, -0.2], 60)))
    btc = 100 * np.exp(np.cumsum(np.random.default_rng(1).normal(0, 0.02, 120)))
    s = hm.anomaly_signals(pd.DataFrame({"CALM": calm, "WILD": wild, hm.BTC: btc}, index=idx))
    assert s["low_vol"]["CALM"].iloc[-1] > s["low_vol"]["WILD"].iloc[-1]
    assert s["lottery"]["CALM"].iloc[-1] > s["lottery"]["WILD"].iloc[-1]


def test_residual_momentum_removes_the_market():
    idx = pd.date_range("2022-01-01", periods=200)
    r = np.random.default_rng(2).normal(0.001, 0.03, 200)
    p = pd.DataFrame({hm.BTC: 100 * np.exp(np.cumsum(r)), "TWIN": 50 * np.exp(np.cumsum(r))}, index=idx)
    assert hm.anomaly_signals(p)["resid_mom"]["TWIN"].iloc[-1] == pytest.approx(0.0, abs=1e-9)


@pytest.mark.parametrize("name", ["low_vol", "lottery", "resid_mom"])
def test_signals_never_see_later_prices(name):
    P, _, _ = panel()
    cut = 200
    full = hm.anomaly_signals(P)[name].iloc[:cut + 1]
    changed = P.copy()
    changed.iloc[cut + 1:] *= 5.0
    pd.testing.assert_frame_equal(full, hm.anomaly_signals(changed)[name].iloc[:cut + 1])


def test_returns_before_a_price_shock_are_unchanged_by_it():
    P, Q, F = panel()
    s = hm.anomaly_signals(P)["low_vol"]
    cut = 200
    base = hm.book(s, P, Q, F)[0]
    changed = P.copy()
    changed.iloc[cut + 1:] *= 3.0
    sig = hm.anomaly_signals(changed)["low_vol"]
    pd.testing.assert_series_equal(base[base.index < P.index[cut]], hm.book(sig, changed, Q, F)[0][lambda r: r.index < P.index[cut]])


def test_a_position_earns_only_from_the_day_after_it_is_taken():
    P, Q, F = panel()
    s = hm.anomaly_signals(P)["low_vol"]
    w = hm.weights(s, P, Q)
    days = [d for d in w.index[150:-2] if d.dayofweek == 0]
    day, coin = next((d, c) for d in days for c in w.columns if w.loc[d, c] != 0 and w.iloc[w.index.get_loc(d) - 1][c] == 0)
    after = w.index[w.index.get_loc(day) + 1]
    base = hm.book(s, P, Q, F)[0]
    moved = P.copy()
    moved.loc[after:, coin] *= 1.1                             # a 10 % jump the day after the position is taken: it earns this
    gain = hm.book(s, moved, Q, F)[0].loc[after] - base.loc[after]
    assert gain == pytest.approx(w.loc[day, coin] * (P.loc[after, coin] / P.loc[day, coin]) * 0.1, rel=1e-6)
    moved = P.copy()
    moved.loc[day:, coin] *= 1.1                               # a jump on the day it is taken: it was not held yet, so it earns nothing
    earned_if_held = abs(w.loc[day, coin]) * 0.1
    assert hm.book(s, moved, Q, F)[0].loc[day] == pytest.approx(base.loc[day], abs=earned_if_held / 50)     # the jump changes sizing and so that day's cost by a little, and earns nothing


def test_positions_change_only_on_mondays():
    P, Q, _ = panel()
    w = hm.weights(hm.anomaly_signals(P)["low_vol"], P, Q)
    changed = w.diff().abs().sum(axis=1) > 0
    assert changed.any() and set(w.index[changed].dayofweek) == {0}


def test_a_delay_moves_every_position_one_day_later():
    P, Q, _ = panel()
    s = hm.anomaly_signals(P)["low_vol"]
    pd.testing.assert_frame_equal(hm.weights(s, P, Q, delay=1).iloc[1:-1], hm.weights(s, P, Q).shift(1).iloc[1:-1])     # the last day has no next price, so every book is flat there


def test_universe_reads_volume_only_through_the_prior_day():
    P, Q, _ = panel()
    s = hm.anomaly_signals(P)["low_vol"]
    i = 200
    Q2 = Q.copy()
    Q2.iloc[i:, 0] = 1e12                                      # one coin's volume explodes from this day on
    w, w2 = hm.weights(s, P, Q, top=10), hm.weights(s, P, Q2, top=10)
    pd.testing.assert_frame_equal(w.iloc[:i], w2.iloc[:i])


def test_book_is_balanced_in_count():
    P, _, _ = panel()
    s = hm.anomaly_signals(P)["low_vol"]
    w = hm.balanced(s.iloc[[-1]])
    assert (w > 0).sum(axis=1).iloc[0] == (w < 0).sum(axis=1).iloc[0] > 0


def test_a_delisted_coin_stops_earning_and_does_not_error():
    P, Q, F = panel()
    gone = P.columns[0]
    P.loc[P.index[180]:, gone] = np.nan
    r, _ = hm.book(hm.anomaly_signals(P)["low_vol"], P, Q, F)
    assert np.isfinite(r).all()


def test_funding_is_charged_to_longs_and_paid_to_shorts():
    P, Q, F = panel()
    s = hm.anomaly_signals(P)["low_vol"]
    base = hm.book(s, P, Q, F)[0]
    up = hm.book(s, P, Q, F + 0.001)[0]
    assert (base - up).abs().max() < base.std()               # balanced by count, so a flat rate mostly nets out
    long_only_paying = F.copy()
    late = s.iloc[-40:].mean()
    long_only_paying[late.idxmax()] = 0.01
    assert hm.book(s, P, Q, long_only_paying)[0].sum() < base.sum()


def test_double_cost_earns_less_and_a_delay_changes_the_result():
    P, Q, F = panel()
    s = hm.anomaly_signals(P)["low_vol"]
    base = hm.book(s, P, Q, F)[0]
    assert hm.book(s, P, Q, F, cost_mult=2.0)[0].sum() < base.sum()
    assert not hm.book(s, P, Q, F, delay=1)[0].equals(base)


def test_the_development_bar():
    assert hm.passes_dev(0.8, 0.1, 0.1, 0.0)
    for args in ((0.75, 0.1, 0.1, 0.0), (0.8, -0.1, 0.1, 0.0), (0.8, 0.1, -0.1, 0.0), (0.8, 0.1, 0.1, 0.01)):
        assert not hm.passes_dev(*args)


def test_the_holdout_bar():
    assert hm.survives(0.51, 0.1, 0.1)
    for args in ((0.5, 0.1, 0.1), (0.6, -0.1, 0.1), (0.6, 0.1, -0.1)):
        assert not hm.survives(*args)


def test_a_signal_that_failed_development_cannot_open_its_holdout(monkeypatch, tmp_path):
    P, Q, F = panel(days=400)
    monkeypatch.setattr(hm, "load_universe", lambda: (P, Q, F))
    monkeypatch.setattr(hm, "placebo", lambda *a, **k: (0.0, 0.0, 0.0))
    monkeypatch.setattr(hm, "OPENED", tmp_path / "opened.txt")
    monkeypatch.setattr(hm, "passes_dev", lambda *a: False)
    monkeypatch.setattr(hm, "DEV_START", str(P.index[100].date()))
    monkeypatch.setattr(hm, "DEV_END", str(P.index[250].date()))
    with pytest.raises(SystemExit, match="stays locked"):
        hm.run_anomalies("low_vol")
    assert not (tmp_path / "opened.txt").exists()


def test_development_results_never_touch_the_holdout_dates(monkeypatch):
    P, Q, F = panel(days=1100)
    P.index = Q.index = F.index = pd.date_range("2022-01-03", periods=1100)
    s = hm.anomaly_signals(P)["low_vol"]
    r, _ = hm._sized(s, P, Q, F, hm.DEV_START, hm.DEV_END)
    assert r.index.max() <= pd.Timestamp(hm.DEV_END)


# ---- cluster 59: majors_trend ----

def trending(days=300, coins=8):
    """Half the coins rise steadily and half fall, all with equal noise and volume."""
    rng = np.random.default_rng(9)
    idx = pd.date_range("2022-01-03", periods=days, freq="D")
    cols = [f"C{i}USDT" for i in range(coins)]
    drift = np.array([0.01 if i % 2 == 0 else -0.01 for i in range(coins)])
    P = pd.DataFrame(100 * np.exp(np.cumsum(drift + rng.normal(0, 0.01, (days, coins)), axis=0)), index=idx, columns=cols)
    Q = pd.DataFrame(np.tile(1e7 * (1 + np.arange(coins)), (days, 1)), index=idx, columns=cols)   # distinct, as real volumes are
    F = pd.DataFrame(0.0, index=idx, columns=cols)
    return P, Q, F


def test_majors_are_long_or_flat_and_never_short():
    P, Q, _ = trending()
    w = hm.majors_weights(P, Q)
    assert (w >= 0).all().all() and w.iloc[200:-1].abs().sum(axis=1).max() > 0


def test_majors_hold_only_what_is_rising():
    P, Q, _ = trending()
    w = hm.majors_weights(P, Q).iloc[250]
    held = set(w[w > 0].index)
    assert held and all(int(c[1:].replace("USDT", "")) % 2 == 0 for c in held)


def test_majors_go_flat_when_nothing_rises():
    P, Q, _ = trending()
    falling = 100 * np.exp(np.cumsum(np.full(P.shape, -0.01) + np.random.default_rng(3).normal(0, 0.005, P.shape), axis=0))
    assert hm.majors_weights(pd.DataFrame(falling, index=P.index, columns=P.columns), Q).iloc[200:-1].abs().sum().sum() == 0


def test_control_holds_the_same_coins_always():
    P, Q, _ = trending()
    a, w = hm.majors_weights(P, Q, always=True).iloc[250], hm.majors_weights(P, Q).iloc[250]
    assert (a > 0).sum() == hm.MAJORS_N and set(w[w > 0].index) <= set(a[a > 0].index)
    both = w[w > 0].index
    assert (w[both] / a[both]).round(9).nunique() == 1         # same relative sizes, as only the no-leverage cap can differ


def test_majors_use_no_more_than_the_top_five():
    P, Q, _ = trending(coins=12)
    assert (hm.majors_weights(P, Q, always=True) > 0).sum(axis=1).max() == hm.MAJORS_N


def test_majors_size_by_each_coins_volatility():
    P, Q, _ = trending()
    w = hm.majors_weights(P, Q, always=True).iloc[250]
    vol = np.log(P).diff().rolling(30, min_periods=20).std().iloc[250]
    c = w[w > 0].index[0]
    assert w[c] == pytest.approx(min(hm.MAJORS_COIN_VOL / (vol[c] * np.sqrt(365)) / hm.MAJORS_N, w[c]), rel=1e-9)


def test_majors_are_never_levered():
    P, Q, _ = trending()
    calm = 100 * np.exp(np.cumsum(np.full(P.shape, 0.002) + np.random.default_rng(4).normal(0, 0.001, P.shape), axis=0))
    w = hm.majors_weights(pd.DataFrame(calm, index=P.index, columns=P.columns), Q, always=True)
    assert w.sum(axis=1).max() == pytest.approx(hm.MAJORS_MAX_GROSS)
    day = w.iloc[200]
    uncapped = hm.MAJORS_COIN_VOL / (np.log(pd.DataFrame(calm, index=P.index, columns=P.columns)).diff().rolling(30, min_periods=20).std().iloc[200] * np.sqrt(365)) / hm.MAJORS_N
    held = day[day > 0].index
    assert (day[held] / uncapped[held]).round(9).nunique() == 1                # the cap scales all together, keeping the risk balance


def test_majors_never_see_later_prices():
    P, Q, _ = trending()
    cut = 200
    changed = P.copy()
    changed.iloc[cut + 1:] *= 0.2
    pd.testing.assert_frame_equal(hm.majors_weights(P, Q).iloc[:cut], hm.majors_weights(changed, Q).iloc[:cut])


def test_majors_delay_and_funding_and_cost():
    P, Q, F = trending()
    pd.testing.assert_frame_equal(hm.majors_weights(P, Q, delay=1).iloc[1:-1], hm.majors_weights(P, Q).shift(1).iloc[1:-1])
    base = hm.majors(P, Q, F)[0].sum()
    assert hm.majors(P, Q, F + 0.001)[0].sum() < base          # a long pays funding
    assert hm.majors(P, Q, F, cost_mult=2.0)[0].sum() < base


def test_the_majors_development_bar_needs_to_beat_holding():
    assert hm.passes_majors_dev(0.8, 0.1, 0.1, 0.7)
    for args in ((0.8, 0.1, 0.1, 0.8), (0.75, 0.1, 0.1, 0.1), (0.8, -0.1, 0.1, 0.1), (0.8, 0.1, -0.1, 0.1)):
        assert not hm.passes_majors_dev(*args)


def test_a_failed_majors_run_cannot_open_its_holdout(monkeypatch, tmp_path):
    P, Q, F = trending(days=400)
    monkeypatch.setattr(hm, "load_universe", lambda: (P, Q, F))
    monkeypatch.setattr(hm, "OPENED", tmp_path / "opened.txt")
    monkeypatch.setattr(hm, "passes_majors_dev", lambda *a: False)
    monkeypatch.setattr(hm, "DEV_START", str(P.index[130].date()))
    monkeypatch.setattr(hm, "DEV_END", str(P.index[300].date()))
    with pytest.raises(SystemExit, match="stays locked"):
        hm.run_majors(open_holdout=True)
    assert not (tmp_path / "opened.txt").exists()


def test_half_stays_in_the_carry_that_cannot_lever():
    idx = pd.date_range("2022-01-01", periods=200)
    rng = np.random.default_rng(5)
    a, c = pd.Series(rng.normal(0, 0.01, 200), index=idx), pd.Series(rng.normal(0, 0.002, 200), index=idx)
    r10, r30 = hm.throttled(a, c, 0.10, False), hm.throttled(a, c, 0.30, False)
    assert (r30 - 0.5 * c).iloc[100:].std() == pytest.approx(3 * (r10 - 0.5 * c).iloc[100:].std(), rel=0.01)


def test_throttle_stops_the_active_book_at_the_limit_and_uses_only_the_past():
    idx = pd.date_range("2022-01-01", periods=120)
    a = pd.Series(0.0, index=idx)
    a.iloc[60] = -0.5                                          # scale is fixed at the fallback until vol exists, so this is a large loss
    a.iloc[61:] = 0.02
    c = pd.Series(0.0, index=idx)
    rt, ru = hm.throttled(a, c, 0.30, True), hm.throttled(a, c, 0.30, False)
    assert rt.iloc[:61].equals(ru.iloc[:61])                   # the loss itself cannot be avoided: the rule reads only the prior day
    assert abs(rt.iloc[61]) < abs(ru.iloc[61])


def test_active_book_weights_are_causal_and_cover_a_late_starter():
    idx = pd.date_range("2022-01-01", periods=200)
    rng = np.random.default_rng(6)
    a = pd.Series(rng.normal(0, 0.01, 200), index=idx)
    b = pd.Series(rng.normal(0, 0.01, 100), index=idx[100:])
    out = hm.active_book({"a": a, "b": b})
    assert len(out) == 200 and np.isfinite(out).all()
    assert out.iloc[:100].equals(a.iloc[:100])
    changed = hm.active_book({"a": a.where(a.index < idx[150], a * 10), "b": b})
    pd.testing.assert_series_equal(out.iloc[:150], changed.iloc[:150])
