"""Clusters 228-230: Throne in the lab, the Bayesian rebuild and the regime gate must never see the future."""
import pytest
import numpy as np
import pandas as pd

from apex import bayes_v2 as bv
from apex import regime_gate as rg


def _bars(n=400, freq="4h", seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2024-01-01", periods=n, freq=freq)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * 1.002, "low": np.minimum(o, c) * 0.998, "close": c,
                         "volume": rng.uniform(1, 2, n)}, index=idx)


def test_band_holds_until_the_posterior_crosses_back():
    p = pd.Series([0.5, 0.65, 0.55, 0.52, 0.49, 0.45, 0.35, 0.45, 0.51, 0.7])
    assert bv.band_position(p).tolist() == [0, 1, 1, 1, 0, 0, -1, -1, 0, 1]


def test_sticky_ignores_small_drift_and_follows_flips():
    w = pd.Series([1.0, 1.1, 1.2, 1.3, -0.8, -0.9, 0.0])
    assert bv.sticky(w).tolist() == [1.0, 1.0, 1.0, 1.3, -0.8, -0.8, 0.0]


def test_continuous_weight_earns_from_the_next_open():
    d = _bars(6, "1D")
    d["open"] = [100, 100, 110, 110, 110, 110]
    w = pd.Series([1.0, 0, 0, 0, 0, 0], index=d.index)        # decided at day 0's close
    r = bv.continuous_daily(d, w)
    assert r.iloc[0] == 0.0                                   # nothing held on day 0
    assert abs(r.iloc[1] - (0.10 - bv.SIDE_COST)) < 1e-12     # held from open 1 to open 2
    assert abs(r.iloc[2] + bv.SIDE_COST) < 1e-12              # closed: pays the exit side


def test_slow_posterior_uses_only_closed_slow_bars():
    d = _bars(24 * 30, "1h")
    fast = bv.resample(d, "4h")
    full = bv.slow_posterior(d, "4h", "1D", 30, fast.index)
    cut = d[d.index < "2024-01-20"]                           # the future removed
    part = bv.slow_posterior(cut, "4h", "1D", 30, fast.index[fast.index < "2024-01-20"])
    pd.testing.assert_series_equal(full.loc[part.index], part, check_names=False)


def test_own_form_gate_uses_only_past_days():
    r = pd.Series(np.r_[np.full(90, 0.01), np.full(10, -0.5)], index=pd.date_range("2024-01-01", periods=100))
    g = rg.own_form_gate(r)
    assert g.iloc[89] == 0.0 and g.iloc[90] == 1.0             # day 90 sees days 0..89, all positive
    assert g.iloc[91] == 1.0                                   # still sees only one bad day of 90


def test_market_state_is_known_before_the_day():
    c = pd.Series(np.exp(np.linspace(0, 1, 700)), index=pd.date_range("2020-01-01", periods=700))
    s1 = rg.market_state(c)
    c2 = c.copy()
    c2.iloc[-1] = c2.iloc[-1] * 0.1                            # a crash on the last day changes nothing known that day
    s2 = rg.market_state(c2)
    assert s1.iloc[-1] == s2.iloc[-1]


def test_state_map_needs_enough_days():
    idx = pd.date_range("2024-01-01", periods=100)
    st = pd.Series(["up_lo"] * 70 + ["dn_lo"] * 30, index=idx)
    r = pd.Series(0.01, index=idx)
    m = rg.state_map(r, st)
    assert m["up_lo"] is True and m["dn_lo"] is False and m["up_hi"] is False


def test_funding_charges_longs_and_pays_shorts():
    d = _bars(3, "1D")
    d["open"] = 100.0
    idx = pd.DatetimeIndex(["2024-01-02 08:00", "2024-01-03 08:00"])
    rate = pd.Series([0.001, 0.001], index=idx)
    long_ = bv.continuous_daily(d, pd.Series([1.0, 1.0, 1.0], index=d.index), rate)
    short = bv.continuous_daily(d, pd.Series([-1.0, -1.0, -1.0], index=d.index), rate)
    assert abs(long_.loc["2024-01-02"] - (-bv.SIDE_COST - 0.001)) < 1e-12
    assert abs(short.loc["2024-01-02"] - (-bv.SIDE_COST + 0.001)) < 1e-12


def test_bayes_band_sleeve_uses_fixed_slots_and_skips_stale(tmp_path):
    from apex.fund import estate_shadow as e
    h = _bars(24 * 120, "1h", seed=3)
    h.to_parquet(tmp_path / "BTC_1h.parquet")
    h.iloc[:-48].to_parquet(tmp_path / "ETH_1h.parquet")      # two days stale
    now = h.index[-1] + pd.Timedelta(hours=1)
    w, notes = e.bayes_band_extras(now, tmp_path)
    assert set(w) <= {"BTC"} and "ETH" not in w
    assert abs(w.get("BTC", 0.0)) <= 2.0 / len(e.LAB_COINS) + 1e-12   # at most 2x vol weight in one coin's slot
    assert notes and "coins without fresh bars" in notes[0]


def test_bayes_band_record_counts_only_from_its_start():
    from apex.fund import estate_shadow as e
    h = _bars(24 * 120, "1h", seed=4)
    now = h.index[-1] + pd.Timedelta(hours=1)
    assert e.score_bayes_band({"BTC": h}, now, start=now + pd.Timedelta(days=1))["verdict"] == "COLLECTING"
    r = e.score_bayes_band({"BTC": h}, now, start=now - pd.Timedelta(days=20))
    assert "sharpe" in r and r["verdict"] == "COLLECTING"


def test_chassis_records_score_from_their_start():
    from apex.fund import estate_shadow as e
    h = _bars(24 * 120, "1h", seed=5)
    now = h.index[-1] + pd.Timedelta(hours=1)
    r = e.score_chassis({"BTC": h}, now, start=now - pd.Timedelta(days=20))
    assert set(r) == {"chassis_robot_breakout", "chassis_refined_gold"}
    assert all(v["verdict"] == "COLLECTING" and "sharpe" in v for v in r.values())


def test_live_decides_only_on_complete_4h_bars():
    from apex.fund import estate_shadow as e
    h = _bars(24 * 30 + 2, "1h", seed=6)                       # ends two hours into a 4-hour bin
    c = e.complete_4h(h)
    assert (c.index[-1] + pd.Timedelta(hours=1)) == (h.index[-1] + pd.Timedelta(hours=1)).floor("4h")
    _, full = e.bayes_band_book(h, 30)
    _, cut = e.bayes_band_book(h.iloc[:-2], 30)
    pd.testing.assert_series_equal(full, cut)                 # the unfinished bin changes nothing


def test_refresh_funding_appends_without_duplicates(tmp_path):
    from apex.fund import estate_shadow as e
    t0 = pd.Timestamp("2026-11-01")
    rows = [{"time": int((t0 + pd.Timedelta(hours=k)).timestamp() * 1000), "fundingRate": "0.0001"} for k in range(5)]
    e.refresh_funding("XLM", t0 + pd.Timedelta(hours=5), lambda body: rows, tmp_path)
    s = e.refresh_funding("XLM", t0 + pd.Timedelta(hours=6), lambda body: rows[-2:], tmp_path)
    assert len(s) == 5 and s.index.is_monotonic_increasing
    assert e._hl_funding("XLM", tmp_path / "none", tmp_path).sum() == pytest.approx(0.0005)
