import numpy as np
import pandas as pd
import pytest

from apex import band_sizing as bs

IDX = pd.date_range("2025-01-01", periods=200, freq="D")


def test_share_weight_gives_the_risk_share():
    k = bs.share_weight(0.10, 0.25, 0.20)
    assert k * 0.25 / (0.10 + k * 0.25) == pytest.approx(0.20)
    assert bs.share_weight(0.1, 0.3, 0.0) == 0.0
    with pytest.raises(ValueError):
        bs.share_weight(0.1, 0.3, 1.0)


def test_capped_scale_keeps_gross_under_cap():
    g = pd.Series([0.0, 0.2, 0.5, 1.0], index=IDX[:4])
    w = bs.capped_scale(g, 1.0, 0.25)
    assert ((w * g) <= 0.25 + 1e-12).all()
    assert list(w[:2]) == [1.0, 1.0] and w.iloc[3] == pytest.approx(0.25)
    assert (bs.capped_scale(g, 0.3, None) == 0.3).all()


def test_overlay_adds_on_base_dates_only():
    base = pd.Series(0.01, index=IDX[:5])
    add = pd.Series(0.02, index=IDX[2:8])
    r = bs.overlay(base, add, 0.5)
    assert list(r.index) == list(base.index)
    assert r.iloc[0] == pytest.approx(0.01) and r.iloc[3] == pytest.approx(0.02)


def test_worst_month_and_stats():
    r = pd.Series(0.001, index=IDX)
    r[(IDX.month == 3)] = -0.01
    assert bs.worst_month(r) == pytest.approx((0.99 ** 31) - 1)
    s = bs.stats(r)
    assert s["days"] == 200 and s["max_dd_pct"] > 0 and s["worst_month_pct"] < 0


def test_rolling_corr_range_on_identical_series():
    a = pd.Series(np.random.default_rng(1).normal(size=200), index=IDX)
    rc = bs.rolling_corr_range(a, a, 90)
    assert rc["min"] == pytest.approx(1.0) and rc["max"] == pytest.approx(1.0)
    assert bs.rolling_corr_range(a[:50], a[:50], 90) == {}


def test_dd_hit_prob_is_monotone():
    r = pd.Series(np.random.default_rng(2).normal(0.0, 0.02, 400), index=pd.date_range("2024-01-01", periods=400))
    p = bs.dd_hit_prob(r, 182, (0.1, 0.2, 0.3), n_paths=400)
    assert p["0.10"] >= p["0.20"] >= p["0.30"]
    assert bs.dd_hit_prob(pd.Series([0.01] * 39), 182, (0.1,)) == {}


def test_margin_check_matches_stack_exec_model():
    m = bs.margin_check(0.938, 0.0, fade_gross=0.0)
    assert m["margin_use"] == pytest.approx((0.938 / 5 + 0.1) / 0.65, abs=1e-3)
    assert m["fits"] and m["fit_margin_kept"] == {"fade": 1.0, "extra": 1.0, "carry": 1.0}
    big = bs.margin_check(0.938, 1.0, fade_gross=1.0)
    assert not big["fits"] and big["fit_margin_kept"]["fade"] < 1.0 and big["fit_margin_kept"]["extra"] == 1.0


def test_kill_check():
    r = pd.Series([0.0] * 10 + [-0.05] * 6, index=IDX[:16])
    k = bs.kill_check(r, 0.25)
    assert k["kill"] and "drawdown" in k["reasons"][0]
    ok = bs.kill_check(pd.Series(0.001, index=IDX), 0.25, weeks_verdict=True)
    assert not ok["kill"] and ok["review"] is None
    assert bs.kill_check(pd.Series(0.001, index=IDX), 0.25, weeks_verdict=False)["kill"]
    x = pd.Series(np.random.default_rng(3).normal(size=200), index=IDX)
    flag = bs.kill_check(x * 0.001, 0.9, carry_forward=x)
    assert not flag["kill"] and flag["review"]
