import io
import zipfile

import numpy as np
import pandas as pd
import pytest

from apex import hl_angles as a
from apex import hl_more as more
from apex.data import bvol


def venue(n=300, coins=60, seed=3):
    idx = pd.date_range("2024-01-01", periods=n)
    rng = np.random.default_rng(seed)
    cols = ["BTC"] + [f"C{i}" for i in range(coins - 1)]
    mkt = rng.normal(0, 0.02, (n, 1))
    betas = rng.uniform(0.5, 1.5, coins)
    P = pd.DataFrame(100 * np.exp(np.cumsum(mkt * betas + rng.normal(0, 0.02, (n, coins)), axis=0)), index=idx, columns=cols)
    V = pd.DataFrame(np.tile(np.arange(coins, 0, -1) * 1e7, (n, 1)), index=idx, columns=cols)
    F = pd.DataFrame(0.0, index=idx, columns=cols)
    return {"P": P, "V": V, "F": F}


def noise(D, seed=1):
    return pd.DataFrame(np.random.default_rng(seed).normal(size=D["P"].shape), index=D["P"].index, columns=D["P"].columns)


def test_hl_weights_are_the_mean_of_seven_books_at_full_risk():
    D = venue()
    w = a.hl_weights(noise(D), D)
    assert (w.diff().abs().sum(axis=1).iloc[60:-1] > 0).all()
    dv = np.log(D["P"]).diff().rolling(30, min_periods=10).std()
    assert (w.abs() * dv).sum(axis=1).iloc[200] <= 0.0105


def test_hl_weights_do_not_see_later_signals_and_late_is_a_day_later():
    D = venue()
    s = noise(D)
    w = a.hl_weights(s, D)
    s2 = s.copy()
    s2.iloc[200:] *= -1
    pd.testing.assert_frame_equal(a.hl_weights(s2, D).iloc[:200], w.iloc[:200])
    pd.testing.assert_series_equal(a.hl_weights(s, D, 1).iloc[100:200, 4], w.shift(1).iloc[100:200, 4], check_names=False)


def test_hl_weights_close_a_delisting():
    D = venue()
    c = D["P"].columns[5]
    D["P"].loc[D["P"].index[250]:, c] = np.nan
    w = a.hl_weights(noise(D), D)
    assert (w[c].iloc[249:] == 0).all()


def test_neutral_book_has_no_beta_where_plain_has_some():
    D = venue()
    from apex.hl_edge import universe
    elig = universe(D["V"], 50)[0]
    beta = a.q.market_beta(D["P"], elig).shift(1).clip(lower=0.1)
    s = pd.DataFrame(np.tile(beta.iloc[250].fillna(0).to_numpy(), (len(D["P"]), 1)), index=D["P"].index, columns=D["P"].columns)     # a signal that lines up with beta
    t = D["P"].index[250]
    day = pd.date_range(t, periods=7)[0]
    wn, wp = a.hl_weights(s, D, neutral=True), a.hl_weights(s, D)
    assert abs((wp.loc[day] * beta.loc[day]).sum()) > 5 * abs((wn.loc[day] * beta.loc[day]).sum())


def test_hl_net_pays_venue_cost_and_funding_on_what_is_held():
    D = venue(40, 4)
    D["P"].iloc[:] = 100.0
    D["F"].iloc[:] = 0.001
    w = pd.DataFrame(0.0, index=D["P"].index, columns=D["P"].columns)
    w.iloc[10:20, 1] = 1.0
    w.iloc[25:30, 1] = 1.0
    r, n = a.hl_net(w, D)
    assert n == 4
    bp = a.PERP_TAKER_BP + a.SLIP_LARGE_BP
    assert r.loc[D["P"].index[25]] == pytest.approx(-bp * 1e-4)
    assert r.loc[D["P"].index[15]] == pytest.approx(-0.001)
    w2 = -w
    assert a.hl_net(w2, D)[0].loc[D["P"].index[15]] == pytest.approx(0.001)


def test_not_wild_refuses_a_recent_jump_and_forgets_it():
    idx = pd.date_range("2024-01-01", periods=300)
    P = pd.DataFrame({"A": 100.0}, index=idx)
    P.iloc[100:] = 140.0
    ok = a.not_wild(P)["A"]
    assert ok.iloc[99] and not ok.iloc[100] and not ok.iloc[189]
    assert ok.iloc[190]
    assert not ok.iloc[10]                        # too little record to be cleared


def test_first_spot_days_finds_a_debut_only(tmp_path):
    idx = pd.date_range("2022-01-01", periods=30)
    pd.DataFrame({"close": 1.0, "qvol": 1e7}, index=pd.date_range("2021-06-02", periods=500)).to_parquet(tmp_path / "OLD.parquet")
    pd.DataFrame({"close": 1.0, "qvol": 1e7}, index=idx[10:]).to_parquet(tmp_path / "NEW.parquet")
    pd.DataFrame({"close": 1.0, "qvol": 1e3}, index=idx[12:]).to_parquet(tmp_path / "THIN.parquet")
    f = a.first_spot_days(idx, ["OLD", "NEW", "THIN", "NONE"], tmp_path)
    assert f["NEW"].sum() == 1 and f.loc[idx[10], "NEW"]
    assert f[["OLD", "THIN", "NONE"]].sum().sum() == 0


def test_debut_side_needs_a_perp_from_the_day_before_and_shorts():
    idx = pd.date_range("2022-01-01", periods=5)
    P = pd.DataFrame({"A": [1.0] * 5, "B": [np.nan, np.nan, 1.0, 1.0, 1.0], more.BTC: [1.0] * 5}, index=idx)
    f = pd.DataFrame(False, index=idx, columns=P.columns)
    f.loc[idx[2], ["A", "B"]] = True
    f.loc[idx[3], more.BTC] = True
    s = a.debut_sides(f, P)
    assert s.loc[idx[2], "A"] == -1 and s.loc[idx[2], "B"] == 0 and s[more.BTC].sum() == 0


def test_spike_weights_hold_is_a_parameter_and_default_unchanged():
    idx = pd.date_range("2022-01-01", periods=120)
    rng = np.random.default_rng(1)
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, .02, (120, 3)), axis=0)), index=idx, columns=[more.BTC, more.ETH, "A"])
    s = pd.DataFrame(0.0, index=idx, columns=P.columns)
    s.loc[idx[90], "A"] = -1.0
    assert (more.spike_weights(s, P)["A"] != 0).sum() == more.SPIKE_HOLD
    assert (more.spike_weights(s, P, hold=14)["A"] != 0).sum() == 14


def test_vrp_on_compares_with_the_median_up_to_the_day_before():
    idx = pd.date_range("2023-01-01", periods=400)
    rng = np.random.default_rng(4)
    price = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, .03, 400))), index=idx)
    iv = pd.Series(60 + rng.normal(0, 5, 400), index=idx)
    on = a.vrp_on(iv, price)
    assert 0.2 < on.iloc[150:].mean() < 0.8
    assert not on.iloc[:100].any()                # before enough record
    iv2 = iv.copy()
    for k in (200, 300, 350):
        iv2 = iv.copy()
        iv2.iloc[k + 1:] += 500                   # later readings change nothing earlier
        assert a.vrp_on(iv2, price).iloc[k] == on.iloc[k]
    iv3 = iv.copy()
    iv3.iloc[300] = 500
    assert a.vrp_on(iv3, price).iloc[300]


def test_vrp_median_excludes_today():
    idx = pd.date_range("2023-01-01", periods=151)
    price = pd.Series(100.0, index=idx)
    iv = pd.Series(np.where(np.arange(151) % 2 == 0, 10.0, 12.0), index=idx)
    iv.iloc[150] = 11.5                           # the median before today is 11. With today in the window it would be 11.5, and 11.5 is not above it
    assert a.vrp_on(iv, price).iloc[150]


def test_vrp_weights_share_capital_and_late():
    idx = pd.date_range("2024-01-01", periods=4)
    P = pd.DataFrame(1.0, index=idx, columns=[more.BTC, more.ETH, "C"])
    on = {more.BTC: pd.Series([False, True, True, False], index=idx), more.ETH: pd.Series([False, False, True, True], index=idx)}
    w = a.vrp_weights(on, P)
    assert w[more.BTC].tolist() == [0, .5, .5, 0] and w["C"].sum() == 0
    assert a.vrp_weights(on, P, 1)[more.ETH].tolist() == [0, 0, 0, .5]


def proxy_frames(n=150):
    idx = pd.date_range("2026-01-01", periods=n)
    rng = np.random.default_rng(2)
    btc = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, .02, n))), index=idx)
    stock = pd.DataFrame({"xyz:COIN": btc.to_numpy() * np.exp(np.cumsum(rng.normal(0, .01, n)))}, index=idx)
    return stock, btc


def test_proxy_scores_use_no_future_and_mark_a_gap():
    stock, btc = proxy_frames()
    z, beta = a.proxy_scores(stock, btc)
    s2 = stock.copy()
    s2.iloc[120:] *= 1.5
    pd.testing.assert_frame_equal(a.proxy_scores(s2, btc)[0].iloc[:120], z.iloc[:120])
    assert a.proxy_scores(s2, btc)[0].iloc[120, 0] > 3


def test_proxy_spread_ends_before_the_days_move():
    stock, btc = proxy_frames()
    z = a.proxy_scores(stock, btc)[0]
    s2 = stock.copy()
    s2.iloc[120:] *= 1.5
    z2 = a.proxy_scores(s2, btc)[0]
    r, b = np.log(stock).diff(), np.log(btc).diff()
    assert z2.iloc[120, 0] > 2 * abs(z.iloc[120, 0])


def test_proxy_sides_fade_and_hold_five_days():
    idx = pd.date_range("2026-01-01", periods=10)
    z = pd.DataFrame({"A": [0, 0, 2.0, 0, 0, 0, 0, 0, 0, 0]}, index=idx, dtype=float)
    assert a.proxy_sides(z)["A"].tolist() == [0, 0, -1, -1, -1, -1, -1, 0, 0, 0]
    z.iloc[4, 0] = -2.0
    assert a.proxy_sides(z)["A"].tolist() == [0, 0, -1, -1, 1, 1, 1, 1, 1, 0]


def test_proxy_book_hedges_with_btc_by_beta():
    idx = pd.date_range("2026-01-01", periods=5)
    stock = pd.DataFrame({"A": [100.0, 100.0, 100.0, 110.0, 110.0]}, index=idx)
    btc = pd.Series([100.0, 100.0, 100.0, 105.0, 105.0], index=idx)
    sides = pd.DataFrame({"A": [0, 0, -1.0, -1.0, -1.0]}, index=idx)
    beta = pd.DataFrame({"A": 2.0}, index=idx)
    f = pd.DataFrame({"A": 0.0}, index=idx)
    r, n = a.proxy_book(sides, beta, stock, btc, f, pd.Series(0.0, index=idx))
    w = a.PROXY_PAIR
    assert r.iloc[3] == pytest.approx(-w * 0.10 + 2 * w * 0.05)
    assert r.iloc[2] == pytest.approx(-(w * a.STOCK_SIDE_BP + 2 * w * a.BTC_SIDE_BP) * 1e-4)
    assert n == 1


def test_stock_columns_leave_out_indices_commodities_and_funds():
    assert a.stock_columns(["xyz:NVDA", "xyz:GOLD", "xyz:SP500", "io:AAPL", "xyz:SOXL", "xyz:COIN"]) == ["xyz:NVDA", "xyz:COIN"]


def test_rev_weights_buy_the_loser_on_seven_weekdays():
    idx = pd.date_range("2026-01-01", periods=120)
    rng = np.random.default_rng(5)
    cols = [f"xyz:S{i}" for i in range(40)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, .02, (120, 40)), axis=0)), index=idx, columns=cols)
    Q = pd.DataFrame(np.tile(np.arange(40, 0, -1) * 1e6, (120, 1)), index=idx, columns=cols)
    w = a.rev_weights(P, Q)
    assert (w.iloc[:, 30:].abs().sum().sum()) == 0   # outside the 30 largest
    assert (w.diff().abs().sum(axis=1).iloc[60:-1] > 0).all()
    move = np.log(P) - np.log(P.shift(5))
    assert np.corrcoef(move.iloc[100, :30], (w.iloc[100, :30]).fillna(0))[0, 1] < 0
    P2 = P.copy()
    P2.iloc[100:] *= 2
    pd.testing.assert_frame_equal(a.rev_weights(P2, Q).iloc[:99], w.iloc[:99])


def test_rev_book_charges_stock_cost():
    idx = pd.date_range("2026-01-01", periods=4)
    P = pd.DataFrame({"A": 100.0}, index=idx)
    w = pd.DataFrame({"A": [0.0, 1.0, 1.0, 0.0]}, index=idx)
    raw_cost = a.STOCK_SIDE_BP * 1e-4
    r = a.rev_book(w, P, pd.DataFrame({"A": 0.0}, index=idx))[0]
    assert r.iloc[1] == pytest.approx(-raw_cost)


def test_bvol_day_close_takes_the_days_last_reading():
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("x.csv", "calc_time,symbol,base_asset,quote_asset,index_value\n200,B,B,U,55.0\n100,B,B,U,40.0\n")
    assert bvol.day_close("B", pd.Timestamp("2024-01-01"), lambda u: b.getvalue()) == 55.0


def test_first_spot_days_refuses_a_market_already_there_when_the_file_starts(tmp_path):
    idx = pd.date_range("2021-06-01", periods=30)
    pd.DataFrame({"close": 1.0, "qvol": 1e7}, index=pd.date_range("2021-06-01", periods=30)).to_parquet(tmp_path / "OLD.parquet")
    pd.DataFrame({"close": 1.0, "qvol": 1e7}, index=pd.date_range("2021-06-02", periods=29)).to_parquet(tmp_path / "EDGE.parquet")
    pd.DataFrame({"close": 1.0, "qvol": 1e7}, index=pd.date_range("2021-06-03", periods=28)).to_parquet(tmp_path / "NEW.parquet")
    f = a.first_spot_days(idx, ["OLD", "EDGE", "NEW"], tmp_path)
    assert f["OLD"].sum() == 0 and f["EDGE"].sum() == 0 and f["NEW"].sum() == 1


def test_vrp_value_is_implied_less_realised_in_percent():
    idx = pd.date_range("2024-01-01", periods=60)
    rng = np.random.default_rng(8)
    price = pd.Series(100 * np.exp(np.cumsum(rng.normal(0, .02, 60))), index=idx)
    iv = pd.Series(70.0, index=idx)
    v = a.vrp_value(iv, price)
    rv = np.log(price).diff().iloc[30:60 + 1].iloc[-30:].std() * np.sqrt(365) * 100
    assert v.iloc[-1] == pytest.approx(70.0 - rv)
    assert 10 < rv < 80                           # percent, not a fraction
    assert v.iloc[:29].isna().all()


def test_proxy_beta_on_a_day_ignores_that_days_move():
    stock, btc = proxy_frames()
    beta = a.proxy_scores(stock, btc)[1]
    s2 = stock.copy()
    s2.iloc[120:] *= 1.5
    assert a.proxy_scores(s2, btc)[1].iloc[120, 0] == pytest.approx(beta.iloc[120, 0])


def test_rev_list_ignores_later_volume():
    idx = pd.date_range("2026-01-01", periods=120)
    rng = np.random.default_rng(5)
    cols = [f"xyz:S{i}" for i in range(40)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, .02, (120, 40)), axis=0)), index=idx, columns=cols)
    Q = pd.DataFrame(np.tile(np.arange(40, 0, -1) * 1e6, (120, 1)), index=idx, columns=cols)
    Q2 = Q.copy()
    Q2.iloc[100:] = Q2.iloc[100:, ::-1].to_numpy()
    pd.testing.assert_frame_equal(a.rev_weights(P, Q2).iloc[:100], a.rev_weights(P, Q).iloc[:100])


def test_rev_list_ignores_later_volume_for_a_coin_on_the_edge_of_the_list():
    idx = pd.date_range("2026-01-01", periods=120)
    rng = np.random.default_rng(5)
    cols = [f"xyz:S{i}" for i in range(40)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, .02, (120, 40)), axis=0)), index=idx, columns=cols)
    base = np.tile(np.arange(40, 0, -1) * 1e6, (120, 1))
    Q = pd.DataFrame(base, index=idx, columns=cols)
    edge = cols[30]                              # just outside the 30 largest, and rising through the level of the last one in it
    Q[edge] = Q[cols[29]].to_numpy() * (1 + (np.arange(120) - 87) * 1e-3)
    low, high = Q.copy(), Q.copy()
    low.iloc[100:, 30] = 1.0
    high.iloc[100:, 30] = 1e12
    pd.testing.assert_frame_equal(a.rev_weights(P, low).iloc[:100], a.rev_weights(P, high).iloc[:100])


def fade_frames():
    idx = pd.date_range("2026-03-01", "2026-03-23", freq="4h")
    C = pd.DataFrame({"A": 100.0, "B": 100.0}, index=idx)
    days = pd.date_range("2026-02-20", "2026-03-23")
    return C, pd.DataFrame(True, index=days, columns=C.columns), pd.DataFrame(0.02, index=days, columns=C.columns)


def test_cross_fade_goes_against_the_weekend_move_and_times_like_weekend_fade():
    C, liq, vol = fade_frames()
    s = pd.Timestamp("2026-03-15")
    C.loc[s - pd.Timedelta(hours=24):, "A"] = 103.0   # the bar stamped Sat 00:00 closes at Sat 04:00, after the reference, and the move carries on
    C.loc[s + pd.Timedelta(hours=24):, "A"] = 100.0   # the bar stamped Mon 00:00 closes at Mon 04:00, the exit
    r = a.cross_fade(C, C, liq, vol, 0.0)
    assert r.loc[s + pd.Timedelta(days=1)] == pytest.approx(1 - 100 / 103)
    assert a.cross_fade(C, C, liq, vol, 10.0).iloc[-1] == pytest.approx(r.iloc[-1] - 10e-4)
    assert a.cross_fade(C, C, liq, vol, 10.0, cost_mult=2.0).iloc[-1] == pytest.approx(r.iloc[-1] - 20e-4)


def test_cross_fade_needs_the_size_liquidity_and_later_is_later():
    C, liq, vol = fade_frames()
    s = pd.Timestamp("2026-03-15")
    C.loc[s - pd.Timedelta(hours=24):, "A"] = 100.5
    assert len(a.cross_fade(C, C, liq, vol, 0.0)) == 0   # under 1 %
    C.loc[s - pd.Timedelta(hours=24):, "A"] = 103.0
    C.loc[s + pd.Timedelta(hours=24):, "A"] = 100.0
    thin = liq.copy()
    thin["A"] = False
    assert len(a.cross_fade(C, C, thin, vol, 0.0)) == 0
    C2 = C.copy()
    C2.loc[s + pd.Timedelta(hours=20), "A"] = 100.0     # already back by the late entry, so nothing is left
    assert a.cross_fade(C2, C2, liq, vol, 0.0, late=True).iloc[-1] == pytest.approx(0)
    assert a.cross_fade(C2, C2, liq, vol, 0.0).iloc[-1] > 0.02


def test_cross_fade_reads_one_frame_and_earns_on_the_other():
    C, liq, vol = fade_frames()
    s = pd.Timestamp("2026-03-15")
    sig = C.copy()
    sig.loc[s - pd.Timedelta(hours=24):, "A"] = 103.0
    pay = C.copy()
    pay.loc[s + pd.Timedelta(hours=24):, "A"] = 90.0
    assert a.cross_fade(sig, pay, liq, vol, 0.0).iloc[-1] == pytest.approx(0.10)   # short A on the other venue


def test_cross_fade_inverse_volatility_weights():
    C, liq, vol = fade_frames()
    s = pd.Timestamp("2026-03-15")
    C.loc[s - pd.Timedelta(hours=24):, ["A", "B"]] = 103.0
    C.loc[s + pd.Timedelta(hours=24):, "A"] = 100.0
    vol["B"] = 0.06
    r = a.cross_fade(C, C, liq, vol, 0.0).iloc[-1]
    assert r == pytest.approx(0.75 * (1 - 100 / 103))


def test_bn_fade_bar():
    assert a.passes_bn_fade(0.001, 1.5, 0.001, 0.001, 0.0, 20)
    assert not a.passes_bn_fade(0.0, 1.5, 0.001, 0.001, 0.0, 20)
    assert not a.passes_bn_fade(0.001, 1.49, 0.001, 0.001, 0.0, 20)
    assert not a.passes_bn_fade(0.001, 1.5, 0.0, 0.001, 0.0, 20)
    assert not a.passes_bn_fade(0.001, 1.5, 0.001, 0.0, 0.0, 20)
    assert not a.passes_bn_fade(0.001, 1.5, 0.001, 0.001, 0.001, 20)
    assert not a.passes_bn_fade(0.001, 1.5, 0.001, 0.001, 0.0, 19)
