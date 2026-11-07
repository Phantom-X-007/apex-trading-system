import json

import numpy as np
import pandas as pd
import pytest

from apex import hl_cross as x
from apex.data import cross as dc


def frames(n=300, coins=8, seed=5):
    idx = pd.date_range("2024-01-01", periods=n)
    rng = np.random.default_rng(seed)
    cols = [f"C{i}" for i in range(coins)]
    Q = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.01, (n, coins)), axis=0)), index=idx, columns=cols)
    S = Q * 1.0005
    return dict(S=S, Q=Q, H=Q * 1.01, L=Q * 0.99, U=pd.DataFrame(1e8, index=idx, columns=cols), V=pd.DataFrame(1e8, index=idx, columns=cols), F=pd.DataFrame(0.001, index=idx, columns=cols))


def test_same_token_rejects_a_different_coin_with_the_ticker():
    f = frames()
    S = f["S"].copy()
    S["C1"] = S["C1"] * 5
    keep = x.same_token(S, f["Q"])
    assert "C1" not in keep and "C0" in keep


def test_xc_positions_needs_funding_and_spot_liquidity_and_at_most_five():
    f = frames()
    F = f["F"].copy()
    F["C0"] = 0.0
    U = f["U"].copy()
    U["C1"] = 1e6
    pos = x.xc_positions(f["S"], f["Q"], f["H"], U, f["V"], F, calm=False)
    assert pos["C0"].sum() == 0 and pos["C1"].sum() == 0
    assert pos.sum(axis=1).max() == x.XC_TOP


def test_xc_calm_rule_refuses_a_coin_that_jumped():
    f = frames()
    H = f["H"].copy()
    H.iloc[150, 2] = f["Q"].iloc[149, 2] * 1.5
    pos = x.xc_positions(f["S"], f["Q"], H, f["U"], f["V"], f["F"], calm=True)
    assert pos["C2"].iloc[151:230].sum() == 0
    assert x.xc_positions(f["S"], f["Q"], H, f["U"], f["V"], f["F"], calm=False)["C2"].iloc[151:230].sum() > 0


def test_xc_book_earns_funding_on_capital_and_pays_both_venues():
    f = frames(60, 1)
    f["Q"].iloc[:] = 100.0
    f["S"].iloc[:] = 100.0
    f["H"], f["L"] = f["Q"], f["Q"]
    pos = pd.DataFrame(0.0, index=f["Q"].index, columns=f["Q"].columns)
    pos.iloc[10:40] = 1.0
    r, n, _ = x.xc_book(pos, f["S"], f["Q"], f["H"], f["L"], f["F"])
    w = 1 / x.XC_TOP / x.XC_CAPITAL
    leg = (x.HL_TAKER + 6 + x.BN_SPOT_TAKER + 5) * 1e-4
    assert n == 2
    assert r.iloc[20] == pytest.approx(w * 0.001)
    assert r.iloc[10] == pytest.approx(-w * leg)
    assert r.iloc[40] == pytest.approx(w * 0.001 - w * leg)
    assert r.iloc[9] == 0


def test_xc_book_counts_a_widening_basis_as_a_loss():
    f = frames(60, 1)
    f["Q"].iloc[:] = 100.0
    f["S"].iloc[:] = 100.0
    f["S"].iloc[25:] = 99.0
    f["H"], f["L"] = f["Q"], f["Q"]
    f["F"].iloc[:] = 0.0
    pos = pd.DataFrame(1.0, index=f["Q"].index, columns=f["Q"].columns)
    pos.iloc[:5] = 0.0
    r = x.xc_book(pos, f["S"], f["Q"], f["H"], f["L"], f["F"])[0]
    assert r.iloc[25] == pytest.approx(-0.01 / x.XC_TOP / x.XC_CAPITAL)


def test_xc_bars():
    assert x.passes_xc_dev(0.09, -0.005, 0.01, 0.01, 0.01)
    assert not x.passes_xc_dev(0.08, -0.005, 0.01, 0.01, 0.01)
    assert not x.passes_xc_dev(0.09, -0.02, 0.01, 0.01, 0.01)
    assert not x.passes_xc_dev(0.09, -0.005, 0.0, 0.01, 0.01)
    assert not x.passes_xc_dev(0.09, -0.005, 0.01, 0.0, 0.01)
    assert not x.passes_xc_dev(0.09, -0.005, 0.01, 0.01, 0.0)
    assert x.passes_xc_hold(0.07, 0.01, 0.01, 0.01)
    assert not x.passes_xc_hold(0.06, 0.01, 0.01, 0.01)


def test_spot_led_is_this_week_against_the_month_before():
    idx = pd.date_range("2024-01-01", periods=80)
    SV = pd.DataFrame({"A": 100.0}, index=idx)
    Q = pd.DataFrame({"A": 100.0}, index=idx)
    SV.iloc[70:] = 300.0
    s = x.spot_led_signal(SV, Q)["A"]
    assert s.iloc[60] == pytest.approx(0)
    assert s.iloc[77] > 0.2
    SV2 = SV.copy()
    SV2.iloc[78:] = 1.0
    assert x.spot_led_signal(SV2, Q)["A"].iloc[77] == s.iloc[77]


def test_tf_gap_removes_the_usual_relation_and_uses_no_current_bar():
    idx = pd.date_range("2026-01-01", periods=200, freq="4h")
    rng = np.random.default_rng(1)
    X = pd.DataFrame({"A": 100 * np.exp(np.cumsum(rng.normal(0, .002, 200)))}, index=idx)
    B = X * 10.0                                   # a different scale, as SPY has against an index
    d = x.tf_gap(B, X)["A"]
    assert d.dropna().abs().max() == pytest.approx(0, abs=1e-9)
    B2 = B.copy()
    B2.iloc[150] *= 1.01
    assert x.tf_gap(B2, X)["A"].iloc[150] == pytest.approx(np.log(1.01), abs=1e-9)


def gap_series(values):
    idx = pd.date_range("2026-01-01", periods=len(values), freq="4h")
    d = pd.DataFrame({"A": values}, index=idx, dtype=float)
    return d, pd.DataFrame(True, index=idx, columns=["A"])


def test_tf_sides_trade_against_the_gap_and_leave_when_it_closes():
    d, ok = gap_series([0, 0.006, 0.004, 0.0005, 0, -0.006, -0.003, 0])
    s = x.tf_sides(d, ok)["A"].tolist()
    assert s == [0, -1, -1, 0, 0, 1, 1, 0]


def test_tf_sides_time_limit_and_untradable():
    d, ok = gap_series([0.006] * 10 + [0.0])
    s = x.tf_sides(d, ok)["A"].tolist()
    assert s[:7] == [-1] * 6 + [-1]                # the seventh is a new entry after the limit closed the first
    assert s[-1] == 0
    run = 0
    d2, ok2 = gap_series([0.006, 0.006, 0.006])
    ok2.iloc[1] = False
    assert x.tf_sides(d2, ok2)["A"].tolist() == [-1, 0, -1]
    assert run == 0


def test_tf_book_fills_a_bar_later_so_a_one_bar_gap_is_not_earned():
    idx = pd.date_range("2026-01-05", periods=8, freq="4h")
    X = pd.DataFrame({"A": [100.0] * 8}, index=idx)
    B = pd.DataFrame({"A": [100.0, 101.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0]}, index=idx)
    d = {"B": B, "X": X, "FX": pd.DataFrame(0.0, index=idx, columns=["A"])}
    s = pd.DataFrame({"A": [0, -1.0, 0, 0, 0, 0, 0, 0]}, index=idx)
    r, n = x.tf_book(s, d)
    cost = x.TF_PAIR * x.TF_SIDE_BP * 1e-4 * 2
    assert n == 2
    assert r.sum() == pytest.approx(-cost)         # the bar it was entered, Binance had already come back


def test_tf_book_earns_convergence_and_funding_and_caps_gross():
    idx = pd.date_range("2026-01-05", periods=6, freq="4h")
    X = pd.DataFrame({"A": [100.0] * 6}, index=idx)
    B = pd.DataFrame({"A": [100.0, 101.0, 101.0, 100.0, 100.0, 100.0]}, index=idx)
    d = {"B": B, "X": X, "FX": pd.DataFrame(0.0, index=idx, columns=["A"])}
    s = pd.DataFrame({"A": [0, -1.0, -1.0, 0, 0, 0]}, index=idx)
    r = x.tf_book(s, d, delay=0)[0]
    assert r.sum() == pytest.approx(x.TF_PAIR * (1 - 100 / 101) - 2 * x.TF_PAIR * x.TF_SIDE_BP * 1e-4)
    many = pd.DataFrame(1.0, index=idx, columns=list("ABCDEFGHIJ"))
    many.iloc[0] = 0.0
    d2 = {"B": pd.DataFrame(100.0, index=idx, columns=many.columns), "X": pd.DataFrame(100.0, index=idx, columns=many.columns), "FX": pd.DataFrame(0.0, index=idx, columns=many.columns)}
    r2 = x.tf_book(many, d2, delay=0)[0]
    assert r2.sum() == pytest.approx(-(x.TF_PAIR * x.TF_MAX_PAIRS) * x.TF_SIDE_BP * 1e-4)


def test_tf_load_stamps_binance_like_xyz(tmp_path):
    idx = pd.date_range("2026-01-01", periods=48, freq="h")
    (tmp_path / "b").mkdir()
    (tmp_path / "x" / "h4").mkdir(parents=True)
    (tmp_path / "x" / "funding").mkdir()
    pd.DataFrame({"close": np.arange(48.0), "qvol": 1.0}, index=idx).to_parquet(tmp_path / "b" / "XAUUSDT.parquet")
    k = pd.DataFrame({"c": 1.0, "v": 1.0}, index=pd.date_range("2026-01-01", periods=12, freq="4h"))
    k.to_parquet(tmp_path / "x" / "h4" / "xyz_GOLD.parquet")
    d = x.tf_load(tmp_path / "b", tmp_path / "x")
    assert d["B"].loc["2026-01-01 00:00", "XAU"] == 3.0   # the 03:00 hour closes at 04:00, as the 00:00 block does
    assert d["VB"].loc["2026-01-01 00:00", "XAU"] == 4.0


def test_tff_rule_enters_on_the_gap_leaves_small_or_flipped_and_caps():
    idx = pd.date_range("2026-01-01", periods=5)
    g = pd.DataFrame({"A": [0.1, 0.4, 0.2, 0.05, 0.4], "B": [0.0, -0.5, -0.5, 0.5, 0.5]}, index=idx)
    ok = pd.DataFrame(True, index=idx, columns=g.columns)
    p = x.tff_positions(g, ok)
    assert p["A"].tolist() == [0, 1, 1, 0, 1]
    assert p["B"].tolist() == [0, -1, -1, 1, 1]


def test_tff_book_pays_the_right_way_round():
    idx = pd.date_range("2026-01-01", periods=3)
    z = pd.DataFrame({"A": [0.0, 0.0, 0.0]}, index=idx)
    pos = pd.DataFrame({"A": [1.0, 1.0, 0.0]}, index=idx)
    fx = pd.DataFrame({"A": [0.0, 0.01, 0.01]}, index=idx)
    r, _ = x.tff_book(pos, z, z, z, fx)
    assert r.iloc[1] == pytest.approx(x.TFF_PAIR * 0.01)  # short the side that pays more


def test_tvl_signal_is_late_and_net_of_price():
    idx = pd.date_range("2024-01-01", periods=60)
    T = pd.DataFrame({"AUSDT": np.exp(np.arange(60) * 0.01)}, index=idx)
    P = pd.DataFrame({"AUSDT": np.exp(np.arange(60) * 0.01)}, index=idx)
    s = x.tvl_signal(T, P)["AUSDT"]
    assert s.iloc[-1] == pytest.approx(0, abs=1e-9)
    T2 = T.copy()
    T2.iloc[-1] *= 100
    assert x.tvl_signal(T2, P)["AUSDT"].iloc[-1] == pytest.approx(s.iloc[-1])     # today's value is not known today


def test_stable_on_is_a_day_late():
    idx = pd.date_range("2024-01-01", periods=200)
    s = pd.Series(np.exp(np.arange(200) * 0.001), index=idx)
    s.iloc[150:] *= np.exp(np.arange(50) * 0.01)
    on = x.stable_on(s, idx)
    assert on.iloc[150] == False or on.iloc[149]   # noqa: E712
    assert on.iloc[155]
    s2 = s.copy()
    s2.iloc[170:] *= 0.1
    pd.testing.assert_series_equal(x.stable_on(s2, idx).iloc[:170], on.iloc[:170])


def test_stable_weights_half_each_and_late():
    idx = pd.date_range("2024-01-01", periods=5)
    P = pd.DataFrame(1.0, index=idx, columns=[x.BTC, x.ETH, "C"])
    on = pd.Series([False, True, True, False, False], index=idx)
    w = x.stable_weights(on, P)
    assert w[x.BTC].tolist() == [0, .5, .5, 0, 0] and w["C"].sum() == 0
    assert x.stable_weights(on, P, 1)[x.ETH].tolist() == [0, 0, .5, .5, 0]


def test_spot_candles_pages_and_keeps_the_right_columns():
    row = lambda t: [t, "1", "3", "0.5", "2", "9", t + 1, "77", 1, "0", "0", "0"]
    pages = [[row(i * 86_400_000) for i in range(1000)], [row(1000 * 86_400_000)]]
    seen = []

    def get(url):
        seen.append(url)
        return json.dumps(pages[len(seen) - 1]).encode()

    d = dc.spot_candles("AAAUSDT", get)
    assert len(d) == 1001 and len(seen) == 2
    assert d.iloc[0].to_dict() == {"high": 3.0, "close": 2.0, "qvol": 77.0}
    assert f"startTime={1000 * 86_400_000}" in seen[1]


def test_spot_symbols_keeps_every_status():
    info = {"symbols": [{"symbol": "AUSDT", "quoteAsset": "USDT", "status": "TRADING"}, {"symbol": "BUSDT", "quoteAsset": "USDT", "status": "BREAK"}, {"symbol": "ABTC", "quoteAsset": "BTC", "status": "TRADING"}]}
    assert dc.spot_symbols(lambda u: json.dumps(info).encode()) == ["AUSDT", "BUSDT"]


def test_tf_gap_median_ends_the_bar_before():
    idx = pd.date_range("2026-01-01", periods=100, freq="4h")
    X = pd.DataFrame({"A": 100.0}, index=idx)
    B = pd.DataFrame({"A": 100.0}, index=idx)
    d = x.tf_gap(B, X)["A"]
    assert d.first_valid_index() == idx[x.TF_MEDIAN_BARS // 2]    # needs that many bars before it, not including it


def test_stable_signal_ignores_todays_supply_exactly():
    idx = pd.date_range("2024-01-01", periods=200)
    rng = np.random.default_rng(2)
    s = pd.Series(np.exp(np.cumsum(rng.normal(0.001, 0.002, 200))), index=idx)
    on = x.stable_on(s, idx)
    for k in (120, 150, 170):
        s2 = s.copy()
        s2.iloc[k:] *= 0.1 if on.iloc[k] else 10.0    # a change that would flip today if today could see it
        assert x.stable_on(s2, idx).iloc[k] == on.iloc[k]
