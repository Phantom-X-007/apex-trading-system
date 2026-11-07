import numpy as np
import pandas as pd
import pytest

from apex import hl_hold as h


def test_margin_need_uses_each_coins_own_limit_and_a_low_default():
    idx = pd.date_range("2026-01-01", periods=1)
    w = pd.DataFrame({"BTC": [1.0], "THIN": [-0.3], "GONE": [0.3]}, index=idx)
    assert h.margin_need(w, {"BTC": 40, "THIN": 3}).iloc[0] == pytest.approx(1 / 40 + 0.1 + 0.1)


def test_leverage_limits_reads_both_venues():
    def fetch(b):
        return {"universe": [{"name": "xyz:GOLD", "maxLeverage": 20}]} if b.get("dex") else {"universe": [{"name": "BTC", "maxLeverage": 40}]}
    assert h.leverage_limits(fetch) == {"BTC": 40, "xyz:GOLD": 20}


def test_use_of_room_rests_on_hype_when_held_and_cash_when_not():
    idx = pd.date_range("2026-01-01", periods=2)
    u = h.use_of_room(pd.Series(0.2, index=idx), pd.Series(0.1, index=idx), pd.Series([True, False], index=idx))
    assert u.iloc[0] == pytest.approx((0.2 + 0.1 + 1 / h.HYPE_PERP_LEV) / h.HYPE_LTV)
    assert u.iloc[1] == pytest.approx(0.3)


def test_vol_scale_is_the_trailing_scale_and_ignores_today():
    idx = pd.date_range("2026-01-01", periods=200)
    r = pd.Series(np.random.default_rng(1).normal(0, 0.01, 200), index=idx)
    s = h.vol_scale(r)
    from apex.portfolio import vol_target
    pd.testing.assert_series_equal(r * s, vol_target(r, h.TARGET_VOL, 365), check_names=False)
    r2 = r.copy()
    r2.iloc[150] = 0.5
    assert h.vol_scale(r2).iloc[150] == s.iloc[150]


def test_impact_cost_grows_with_the_root_of_size():
    idx = pd.date_range("2026-01-01", periods=1)
    ch, vol, adv = pd.DataFrame({"A": [0.1]}, index=idx), pd.DataFrame({"A": [0.04]}, index=idx), pd.DataFrame({"A": [1e7]}, index=idx)
    a = h.impact_cost(ch, 1e6, vol, adv).iloc[0]
    assert a == pytest.approx(0.1 * 0.04 * np.sqrt(0.1e6 / 1e7))
    assert h.impact_cost(ch, 4e6, vol, adv).iloc[0] == pytest.approx(2 * a)


def test_impact_cost_on_no_volume_is_the_most_and_no_trade_is_nothing():
    idx = pd.date_range("2026-01-01", periods=1)
    vol = pd.DataFrame({"A": [0.04], "B": [0.04]}, index=idx)
    ch = pd.DataFrame({"A": [0.1], "B": [0.0]}, index=idx)
    adv = pd.DataFrame({"A": [np.nan], "B": [np.nan]}, index=idx)
    assert h.impact_cost(ch, 1e6, vol, adv).iloc[0] == pytest.approx(0.1 * 0.04)


def test_over_participation_counts_only_what_is_over():
    idx = pd.date_range("2026-01-01", periods=1)
    ch, adv = pd.DataFrame({"A": [0.1], "B": [0.1]}, index=idx), pd.DataFrame({"A": [1e6], "B": [1e9]}, index=idx)
    assert h.over_participation(ch, 1e6, adv) == pytest.approx(0.5)
    assert h.over_participation(ch * 0, 1e6, adv) == 0


def test_shock_market_scales_by_beta():
    w = pd.Series({"A": 1.0, "B": -1.0})
    assert h.shock_market(w, pd.Series({"A": 1.0, "B": 1.0}), -0.3) == pytest.approx(0.0)
    assert h.shock_market(w, pd.Series({"A": 2.0, "B": 1.0}), -0.3) == pytest.approx((0.7 ** 2 - 1) + 0.3)


def test_shock_squeeze_hits_the_largest_shorts_only():
    w = pd.Series({"A": 0.5, "B": -0.2, "C": -0.1, "D": -0.05})
    assert h.shock_squeeze(w, 2, 1.0) == pytest.approx(-0.3)
    assert h.shock_squeeze(pd.Series({"A": 0.5, "B": 0.2}), 2, 1.0) == 0


def test_annual_and_drawdown():
    idx = pd.date_range("2026-01-01", periods=365)
    assert h.annual(pd.Series(0.0, index=idx)) == 0
    r = pd.Series(0.0, index=idx)
    r.iloc[10] = -0.1
    assert h.max_dd(r) == pytest.approx(0.1)
