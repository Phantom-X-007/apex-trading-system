import numpy as np
import pandas as pd
import pytest

from apex import hl_more as m


def etfs(n=500, seed=1):
    idx = pd.bdate_range("2020-01-01", periods=n)
    rng = np.random.default_rng(seed)
    return pd.DataFrame({c: 100 * np.exp(np.cumsum(rng.normal(0.0003, 0.01, n))) for c in ("SPY", "QQQ")}, index=idx)


def panel(n=400, coins=60, seed=2):
    idx = pd.date_range("2022-01-01", periods=n)
    rng = np.random.default_rng(seed)
    cols = ["BTCUSDT", "ETHUSDT"] + [f"C{i}USDT" for i in range(coins - 2)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.03, (n, coins)), axis=0)), index=idx, columns=cols)
    Q = pd.DataFrame(1e6, index=idx, columns=cols) * np.arange(coins, 0, -1)
    F = pd.DataFrame(0.0, index=idx, columns=cols)
    return P, Q, F


def test_tom_earns_the_last_session_and_the_first_three():
    C = etfs(120)
    w = m.tom_weights(C)["SPY"]
    held = w.shift(1).fillna(0.0)                # what each session earns
    month = pd.Series(C.index.to_period("M"), index=C.index)
    for p, g in held.groupby(month):
        if p in (month.iloc[0], month.iloc[-1]):
            continue
        assert g.iloc[:3].eq(m.ETF_SLEEVE).all(), p
        assert g.iloc[3:-1].eq(0).all(), p
        assert g.iloc[-1] == m.ETF_SLEEVE, p


def test_tom_late_is_one_session_later_and_the_final_month_has_no_guessed_end():
    C = etfs(120)
    assert m.tom_weights(C, 1).iloc[1:].equals(m.tom_weights(C).shift(1).iloc[1:])
    cut = C[C.index < "2020-06-17"]              # a month the file ends part way through
    held = m.tom_weights(cut)["SPY"].shift(1).fillna(0.0)
    assert held.iloc[-1] == 0                    # the file's last session is not taken for the month's last


def test_dip_rules_enter_below_threshold_above_trend_and_leave_on_strength():
    n = 260
    c = pd.Series(np.linspace(100, 200, n), index=pd.bdate_range("2020-01-01", periods=n))
    c.iloc[250:253] = [190.0, 180.0, 170.0]      # still over the 200-day average, and RSI(2) collapses
    c.iloc[253:] = [171.0, 172.0, 173.0, 230.0, 231.0, 232.0, 233.0]
    C = pd.DataFrame({"SPY": c})
    w = m.dip_weights(C)["SPY"]
    assert w.iloc[:250].eq(0).all()
    assert w.iloc[250:253].max() == m.ETF_SLEEVE
    assert w.iloc[-1] == 0                       # the jump over the 5-day average took it out


def test_dip_leaves_after_the_time_limit_and_does_not_re_enter_on_the_same_close():
    n = 300
    v = np.linspace(100, 200, n)
    v[250:] = 170 - np.arange(50) * 0.05         # keeps falling, so the 5-day average is never crossed
    C = pd.DataFrame({"SPY": v}, index=pd.bdate_range("2020-01-01", periods=n))
    C.iloc[:, 0] = v
    w = m.dip_weights(C)["SPY"]
    on = (w > 0).to_numpy()
    runs, length = [], 0
    for x in on:
        if x:
            length += 1
        elif length:
            runs.append(length)
            length = 0
    assert runs and max(runs) <= m.DIP_MAX_HOLD


@pytest.mark.parametrize("fn", [m.tom_weights, m.dip_weights])
def test_index_sleeves_do_not_see_the_future(fn):
    C = etfs(500)
    D = C.copy()
    D.iloc[400:] *= 3.0
    a, b = fn(C), fn(D)
    # tom only knows the calendar. dip only knows prices so far
    pd.testing.assert_frame_equal(a.iloc[:399], b.iloc[:399])


def test_etf_book_charges_cost_on_both_sides_and_funding_while_held():
    idx = pd.bdate_range("2021-01-04", periods=5)
    C = pd.DataFrame({"SPY": [100.0] * 5}, index=idx)
    w = pd.DataFrame({"SPY": [0.0, 1.0, 1.0, 0.0, 0.0]}, index=idx)
    r, n = m.etf_book(w, C)
    side = m.ETF_SIDE_BP * 1e-4
    day = m.ETF_FUNDING / 365
    assert n == 2
    assert r.iloc[1] == pytest.approx(-side)
    assert r.iloc[2] == pytest.approx(-day)
    assert r.iloc[3] == pytest.approx(-day - side)
    assert r.iloc[4] == 0
    assert m.etf_book(w, C, 2.0)[0].iloc[3] == pytest.approx(2 * (-day - side))


def test_etf_book_earns_only_after_the_position_is_taken():
    idx = pd.bdate_range("2021-01-04", periods=3)
    C = pd.DataFrame({"SPY": [100.0, 110.0, 121.0]}, index=idx)
    w = pd.DataFrame({"SPY": [0.0, 1.0, 1.0]}, index=idx)
    r = m.etf_book(w, C)[0]
    assert r.iloc[1] < 0                         # the rise into the entry close is not earned
    assert r.iloc[2] > 0.09


def test_random_spells_keeps_lengths_and_size():
    C = etfs(500)
    w = m.tom_weights(C)
    x = m.random_spells(w, np.random.default_rng(3))
    assert set(np.unique(x["SPY"])) <= {0.0, m.ETF_SLEEVE}
    assert abs((x["SPY"] > 0).sum() - (w["SPY"] > 0).sum()) <= 8    # chance overlaps only
    assert not x["SPY"].equals(w["SPY"])


def test_spike_sides_short_high_long_low_never_btc_and_only_liquid():
    P, Q, F = panel()
    t = P.index[200]
    F.loc[t, "C1USDT"] = 0.003
    F.loc[t, "C2USDT"] = -0.003
    F.loc[t, "BTCUSDT"] = 0.01
    F.loc[t, "C57USDT"] = 0.003
    Q["C57USDT"] = 1.0                           # far outside the most liquid
    Q.iloc[:, 3:50] *= 1
    s, e = m.spike_sides(P, Q, F)
    assert s.loc[t, "C1USDT"] == -1 and s.loc[t, "C2USDT"] == 1
    assert s.loc[t, "BTCUSDT"] == 0
    F2 = F.copy()
    F2.loc[t, "C1USDT"] = m.SPIKE - 1e-6
    assert m.spike_sides(P, Q, F2)[0].loc[t, "C1USDT"] == 0


def test_spike_weights_hold_three_days_and_hedge_with_btc():
    P, Q, F = panel()
    t = 200
    F.iloc[t, P.columns.get_loc("C1USDT")] = 0.003
    s, _ = m.spike_sides(P, Q, F)
    w = m.spike_weights(s, P)
    on = w["C1USDT"].iloc[t - 1:t + 5]
    assert on.iloc[0] == 0 and (on.iloc[1:4] < 0).all() and (on.iloc[4:] == 0).all()
    assert (w["BTCUSDT"].iloc[t:t + 3] > 0).all()
    assert w["BTCUSDT"].iloc[t + 3] == 0
    risk = abs(w["C1USDT"].iloc[t]) * np.log(P["C1USDT"]).diff().rolling(30, min_periods=20).std().iloc[t]
    assert risk == pytest.approx(m.SPIKE_RISK)


def test_spike_book_is_capped_at_the_risk_unit():
    P, Q, F = panel()
    F.iloc[200, 2:52] = 0.003
    s, _ = m.spike_sides(P, Q, F)
    w = m.spike_weights(s, P).drop(columns="BTCUSDT")
    dvol = np.log(P).diff().rolling(30, min_periods=20).std().drop(columns="BTCUSDT")
    assert (w.abs() * dvol).sum(axis=1).max() == pytest.approx(m.RISK_UNIT)


def test_random_sides_keeps_counts_per_day():
    P, Q, F = panel()
    F.iloc[200, 3:6] = 0.003
    F.iloc[200, 6:8] = -0.003
    s, e = m.spike_sides(P, Q, F)
    x = m.random_sides(s, e, np.random.default_rng(1))
    assert (x.iloc[200] == -1).sum() == 3 and (x.iloc[200] == 1).sum() == 2
    assert x.iloc[199].abs().sum() == 0
    assert not x[e.iloc[200].index[~e.iloc[200]]].iloc[200].any()


def test_flush_needs_a_large_three_day_fall_and_uses_the_earlier_spread():
    P, Q, F = panel()
    P.iloc[300:] = P.iloc[300:] * 0.5            # the whole market halves in one day
    e = m.flush_events(P, Q)
    assert e.iloc[300:303].all()
    assert e.iloc[100:300].mean() < 0.05         # chance alone reaches it rarely on this panel
    w = m.flush_weights(e, P)
    assert w.loc[P.index[300], "BTCUSDT"] == 0.5 and w.loc[P.index[300], "ETHUSDT"] == 0.5
    assert w.iloc[:, 2:].abs().sum().sum() == 0
    Later = P.copy()
    Later.iloc[305:] *= 0.5
    pd.testing.assert_series_equal(m.flush_events(Later, Q).iloc[:305], e.iloc[:305])    # nothing later changes it


def test_flush_weights_late():
    P, Q, F = panel()
    e = pd.Series(False, index=P.index)
    e.iloc[100] = True
    a, b = m.flush_weights(e, P), m.flush_weights(e, P, 1)
    assert a["BTCUSDT"].iloc[100:105].eq(0.5).all() and a["BTCUSDT"].iloc[105] == 0
    assert b["BTCUSDT"].iloc[100] == 0 and b["BTCUSDT"].iloc[101:106].eq(0.5).all()


def test_weekend_position_only_on_sunday_close_against_the_move():
    P, Q, F = panel(300, 60)
    s = m.weekend_signal(P)
    w = m.weekend_weights(s, P, Q)
    live = w.abs().sum(axis=1) > 0
    assert live.any() and (w.index[live].dayofweek == 6).all()
    t = w.index[live][10]
    move = np.log(P.loc[t]) - np.log(P.shift(2).loc[t])
    x = w.loc[t]
    assert move[x > 0].mean() < move[x < 0].mean()
    assert (x > 0).sum() == (x < 0).sum()


def test_weekend_net_earns_monday_only():
    P, Q, F = panel(300, 60)
    w = m.weekend_weights(m.weekend_signal(P), P, Q)
    r, _ = m._net(w, P, Q, F)
    gross = (w.shift(1).fillna(0) * P.pct_change(fill_method=None).fillna(0)).sum(axis=1)
    assert (gross[gross != 0].index.dayofweek == 0).all()
    assert (r[r != 0].index.dayofweek.isin([6, 0])).all()   # entry cost on Sunday's row, exit cost on Monday's


def test_gap_signal_lags_and_names_columns():
    idx = pd.date_range("2022-01-01", periods=24 * 200, freq="h")
    rng = np.random.default_rng(1)
    M = {"ls_top_pos": pd.DataFrame({"AAA": np.exp(rng.normal(0, .1, len(idx)))}, index=idx), "ls_all": pd.DataFrame({"AAA": np.exp(rng.normal(0, .1, len(idx)))}, index=idx)}
    days = pd.date_range("2022-01-01", periods=200)
    z = m.gap_signal(M, days, ["AAAUSDT", "BBBUSDT"])
    assert z["AAAUSDT"].notna().sum() > 50 and z["BBBUSDT"].isna().all()
    M2 = {k: v.copy() for k, v in M.items()}
    M2["ls_top_pos"].iloc[24 * 150:] *= 5
    z2 = m.gap_signal(M2, days, ["AAAUSDT", "BBBUSDT"])
    pd.testing.assert_series_equal(z["AAAUSDT"].iloc[:150], z2["AAAUSDT"].iloc[:150])


def test_bars():
    assert m.passes_neutral(0.76, 0.1, 0.1, 0.0)
    assert not m.passes_neutral(0.75, 0.1, 0.1, -1.0)
    assert not m.passes_neutral(1.0, -0.1, 0.1, -1.0)
    assert not m.passes_neutral(1.0, 0.1, -0.1, -1.0)
    assert not m.passes_neutral(1.0, 0.1, 0.1, 0.01)
    assert m.passes_long(1.0, 0.1, 0.1, 0.5, 0.2)
    assert not m.passes_long(0.9, 0.1, 0.1, 0.5, 0.2)
    assert not m.passes_long(0.7, 0.1, 0.1, -1.0, 0.1)
    assert m.survives(0.51, 0.01, 0.01)
    assert not m.survives(0.5, 0.01, 0.01)
    assert not m.survives(0.6, 0.0, 0.01)
    assert not m.survives(0.6, 0.01, 0.0)


def test_flush_spread_ends_before_the_fall():
    P, Q, F = panel(300, 60)
    rng = np.random.default_rng(9)
    ret = rng.normal(0, 0.01, 300)
    P = pd.DataFrame(np.tile(100 * np.exp(np.cumsum(ret))[:, None], (1, P.shape[1])), index=P.index, columns=P.columns)
    r = P.iloc[:, 0].pct_change()
    t = 280
    sd = r.iloc[t - 60:t].std()
    fall = 1.01 * m_sigma(sd) / 3                 # just past the trigger on the spread from before the fall
    x = r.iloc[:t + 3].copy()
    x.iloc[t:t + 3] = -fall
    Px = P.copy()
    Px.iloc[:t + 3] = (100 * (1 + x.fillna(0)).cumprod()).to_numpy()[:, None].repeat(P.shape[1], axis=1)
    Px = Px.iloc[:t + 3]
    assert flush(Px, Q)


def m_sigma(sd):
    return m.FLUSH_SIGMA * sd * np.sqrt(m.FLUSH_DAYS)


def flush(Px, Q):
    return m.flush_events(Px, Q.iloc[:len(Px)]).iloc[-1]
