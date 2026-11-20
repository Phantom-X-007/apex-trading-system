import math

import numpy as np
import pandas as pd
import pytest

from apex import vol_premium as vp


def spot_series(days=900, seed=0, vol=0.03, start="2023-05-01"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, periods=days, freq="D")
    return pd.Series(30000 * np.exp(np.cumsum(rng.normal(0, vol, days))), index=idx)


def data(iv_level=60.0, vol=0.03, seed=0, days=900):
    d = {}
    for i, c in enumerate(vp.COINS):
        s = spot_series(days, seed + i, vol)
        d[c] = {"spot": s, "iv": pd.Series(iv_level, index=s.index)}
    return d


def test_black_scholes_matches_known_values_and_parity():
    # ATM, sigma 20 %, one year, zero rate: call = S (2 N(0.1) - 1) = 7.9656 on 100
    c = float(bs_atm := vp.bs_call(100.0, 100.0, 0.20, 1.0))
    assert c == pytest.approx(7.9656, abs=1e-3)
    assert float(vp.bs_put(100.0, 100.0, 0.20, 1.0)) == pytest.approx(c)          # r = 0: ATM put = ATM call
    S, K, sig, T = np.array([90.0, 100.0, 120.0]), 100.0, 0.5, 7 / 365
    assert np.allclose(vp.bs_call(S, K, sig, T) - vp.bs_put(S, K, sig, T), S - K)    # parity
    assert float(vp.bs_call(120.0, 100.0, 0.0, 0.1)) == 20.0 and float(vp.bs_put(120.0, 100.0, 0.0, 0.1)) == 0.0   # intrinsic at zero vol


def test_a_weekly_straddle_is_worth_about_point_8_vol_sqrt_t_of_spot():
    iv, T = 0.6, 7 / 365
    straddle = float(vp.bs_call(1.0, 1.0, iv, T) + vp.bs_put(1.0, 1.0, iv, T))
    assert straddle == pytest.approx(0.7979 * iv * math.sqrt(T), rel=0.01)


def test_fee_is_the_profile_rate_on_the_underlying_capped_by_a_share_of_the_price():
    assert float(vp.fee(100.0, 30000.0)) == pytest.approx(12.5)      # 5 bp of 30000 is 15; the cap is 12.5 % of a 100 option
    assert float(vp.fee(1000.0, 30000.0)) == pytest.approx(15.0)
    assert float(vp.fee(1000.0, 30000.0, 2.0)) == pytest.approx(30.0)


def test_a_flat_week_keeps_the_premium_less_the_hedge_and_costs():
    idx = pd.date_range("2025-01-01", periods=10, freq="D")
    spot = pd.Series(100.0, index=idx)
    iv = pd.Series(60.0, index=idx)
    r = vp.week_returns(spot, iv)
    T = 7 / 365
    sold, paid = 0.59, 0.62
    prem = 2 * float(vp.bs_call(100.0, 100.0, sold, T))
    put = float(vp.bs_put(100.0, 90.0, paid, T))
    fees = float(vp.fee(prem / 2, 100.0) * 2 + vp.fee(put, 100.0))
    assert r.iloc[0] == pytest.approx((prem - put - fees) / 100.0)
    assert r.iloc[0] > 0 and np.isnan(r.iloc[5])        # no settlement price for the last seven entry days


def test_settlement_pays_the_straddle_and_the_hedge_on_the_spot_close():
    idx = pd.date_range("2025-01-01", periods=8, freq="D")
    iv = pd.Series(60.0, index=idx)
    base = vp.week_returns(pd.Series(100.0, index=idx), iv).iloc[0]
    for last, loss in ((130.0, 0.30), (70.0, 0.10)):    # up: the call is unhedged; down 30 %: the put stops the loss at 10
        s = pd.Series(100.0, index=idx)
        s.iloc[7] = last
        r = vp.week_returns(s, iv).iloc[0]
        assert r == pytest.approx(base - loss)
    s = pd.Series(100.0, index=idx)
    s.iloc[7] = 95.0                                     # inside the strike of the put: the straddle pays 5, the put nothing
    assert vp.week_returns(s, iv).iloc[0] == pytest.approx(base - 0.05)


def test_costs_haircuts_skew_and_stale_vol_all_lower_the_record():
    s = spot_series(60, 1)
    iv = pd.Series(60.0, index=s.index)
    r0 = vp.week_returns(s, iv)
    assert (vp.week_returns(s, iv, cost_mult=2.0).dropna() < r0.dropna()).all()
    assert (vp.week_returns(s, iv, skew=vp.SKEW_STRESS).dropna() < r0.dropna()).all()
    rising = pd.Series(np.linspace(40, 80, len(s)), index=s.index)
    assert (vp.week_returns(s, rising, stale=True).dropna() < vp.week_returns(s, rising).dropna()).mean() > 0.99   # yesterday's lower vol sells less premium


def test_record_lands_each_tranche_on_its_settlement_day_at_a_seventh():
    idx = pd.date_range("2025-01-01", periods=20, freq="D")
    w = pd.Series(np.nan, index=idx)
    w.iloc[0] = 0.07
    w.iloc[1] = -0.14
    r, n = vp.record({"BTC": w, "ETH": w}, ("BTC", "ETH"))
    assert r.loc["2025-01-08"] == pytest.approx(0.07 / 7) and r.loc["2025-01-09"] == pytest.approx(-0.14 / 7)
    assert n == 12
    one, _ = vp.record({"BTC": w, "ETH": w * np.nan}, ("BTC", "ETH"))
    assert one.loc["2025-01-08"] == pytest.approx(0.07 / 7 / 2)      # a coin with no tranche is flat, not re-weighted


def test_no_look_ahead_a_late_price_does_not_change_earlier_tranches():
    s = spot_series(100, 2)
    iv = pd.Series(55.0, index=s.index)
    a = vp.week_returns(s, iv)
    s2 = s.copy()
    s2.iloc[80:] *= 2.0
    b = vp.week_returns(s2, iv)
    pd.testing.assert_series_equal(a.iloc[:73], b.iloc[:73])       # entries whose settlement is before day 80


def test_selling_at_a_rich_implied_vol_beats_the_control_and_selling_at_a_fair_one_does_not():
    rich = data(iv_level=90.0, vol=0.03)             # realised about 57 % a year against 90 implied
    r, n = vp.book(rich)
    c, _ = vp.book(rich, control=True)
    assert n > 1000 and r.mean() > c.mean()
    m = vp.measure(rich, ("2024-01-01", "2025-06-30"))
    assert m["t_vs_control"] > vp.T_BAR and m["control_sharpe"] < m["sharpe"]
    cheap = vp.measure(data(iv_level=40.0, vol=0.03), ("2024-01-01", "2025-06-30"))
    assert not cheap["passes"] and cheap["sharpe"] < 0


def test_the_bar_needs_every_stress_and_the_control():
    assert vp.passes_dev(1.5, 0.5, 0.3, 0.4, 2.5, 0.1)
    assert not vp.passes_dev(0.9, 0.5, 0.3, 0.4, 2.5, 0.1)          # under the Sharpe bar
    assert not vp.passes_dev(1.5, -0.1, 0.3, 0.4, 2.5, 0.1)         # dies at double cost
    assert not vp.passes_dev(1.5, 0.5, -0.1, 0.4, 2.5, 0.1)         # dies once the put is priced with skew
    assert not vp.passes_dev(1.5, 0.5, 0.3, -0.1, 2.5, 0.1)         # dies on stale vol
    assert not vp.passes_dev(1.5, 0.5, 0.3, 0.4, 1.5, 0.1)          # does not beat the control
    assert not vp.passes_dev(1.5, 0.5, 0.3, 0.4, 2.5, 0.3)          # tail drawdown
    assert vp.survives(0.6, 0.1, 0.1, 0.1) and not vp.survives(0.4, 0.1, 0.1, 0.1)


def test_proxy_is_said_in_the_docstring_and_on_every_run(tmp_path, monkeypatch, capsys):
    assert "PROXY" in vp.__doc__ and "never justifies trading" in vp.__doc__
    monkeypatch.setattr(vp, "OPENED", tmp_path / "opened.txt")
    assert vp.main(["run", "--open-holdout"], data=data(iv_level=40.0)) == 0
    out = capsys.readouterr().out
    assert out.count("PROXY ONLY") >= 1 and "stays locked" in out and not (tmp_path / "opened.txt").exists()


def test_a_passing_book_opens_the_holdout_once_and_still_says_proxy(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(vp, "OPENED", tmp_path / "opened.txt")
    monkeypatch.setattr(vp, "DEV", ("2024-01-01", "2025-06-30"))
    monkeypatch.setattr(vp, "HOLD", ("2025-07-01", "2025-10-30"))
    assert vp.main(["run", "--open-holdout"], data=data(iv_level=95.0)) == 0
    out = capsys.readouterr().out
    assert "SURVIVES the holdout as a proxy" in out and "never trading" in out
    assert (tmp_path / "opened.txt").read_text().split() == ["vol_premium"]


def test_the_queue_form_of_the_holdout_argument_is_accepted(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(vp, "OPENED", tmp_path / "opened.txt")
    assert vp.main(["run", "--open-holdout", "vol_premium"], data=data(iv_level=40.0)) == 0
    with pytest.raises(SystemExit):
        vp.main(["run", "--open-holdout", "typo"], data=data())


def test_load_reads_bvol_and_spot_files(tmp_path):
    idx = pd.date_range("2024-01-01", periods=5, freq="D")
    for c in vp.COINS:
        pd.DataFrame({"iv": [50.0, 51, 52, 53, 54]}, index=idx).to_parquet(tmp_path / f"{c}.parquet")
    spot = pd.DataFrame({"BTC": [1.0, 2, 3, 4, 5], "ETH": [1.0, 1, 1, 1, np.nan]}, index=idx)
    d = vp.load(tmp_path, spot=lambda: spot)
    assert d["BTC"]["iv"].iloc[-1] == 54.0 and len(d["ETH"]["spot"]) == 4
