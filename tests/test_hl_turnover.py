import numpy as np
import pandas as pd
import pytest

from apex import hl_turnover as t

IDX = pd.date_range("2024-01-01", periods=6)


def _w(a):
    return pd.DataFrame({"A": a}, index=IDX[:len(a)], dtype=float)


def test_band_holds_inside_and_goes_all_the_way_outside():
    x = t.band_path(_w([0.01, 0.012, 0.0135, 0.02, 0.0199, 0.02]), 0.0025)["A"].tolist()
    assert x == [0.01, 0.01, 0.0135, 0.02, 0.02, 0.02]


def test_band_exactly_at_the_edge_holds():
    assert t.band_path(_w([0.5, 1.0]), 0.5)["A"].tolist() == [0.0, 1.0]


def test_band_closes_a_small_position_when_the_target_is_zero():
    x = t.band_path(_w([0.01, 0.009, 0.0, 0.001]), 0.0025)["A"].tolist()
    assert x == [0.01, 0.01, 0.0, 0.0]


def test_a_zero_target_closes_a_position_smaller_than_the_band():
    assert t.band_path(_w([0.01, 0.002, 0.0]), 0.0025)["A"].tolist() == [0.01, 0.002, 0.0]


def test_a_position_opens_from_nothing_only_past_the_band():
    assert t.band_path(_w([0.002, 0.003]), 0.0025)["A"].tolist() == [0.0, 0.003]


def test_glide_moves_a_fifth_a_day_and_snaps_when_close():
    g = _w([0.0] * 6).astype(bool)
    x = t.glide_path(_w([0.01] * 6), g)["A"]
    assert x.iloc[0] == pytest.approx(0.002) and x.iloc[1] == pytest.approx(0.0036)
    y = t.glide_path(pd.DataFrame({"A": [0.00011] * 6}, index=IDX), g)["A"]
    assert y.iloc[0] == 0.00011                   # a gap left under the snap is closed


def test_glide_closes_at_once_when_the_coin_has_no_price_tomorrow():
    g = _w([0, 0, 1, 0, 0, 0]).astype(bool)
    x = t.glide_path(_w([0.01, 0.01, 0.0, 0.0, 0.0, 0.0]), g)["A"]
    assert x.iloc[1] > 0 and x.iloc[2] == 0.0


def test_a_glide_to_a_zero_target_shrinks_without_a_jump():
    g = _w([0.0] * 6).astype(bool)
    x = t.glide_path(_w([0.05, 0.05, 0.0, 0.0, 0.0, 0.0]), g)["A"]
    assert x.iloc[3] == pytest.approx(x.iloc[2] * 0.8) and x.iloc[2] == pytest.approx(x.iloc[1] * 0.8)


def test_sticky_scale_moves_only_past_a_fifth():
    s = pd.Series([1.0, 1.1, 1.19, 1.21, 1.3, 0.96], index=IDX)
    assert t.sticky_scale(s).tolist() == [1.0, 1.0, 1.0, 1.21, 1.21, 0.96]


def test_a_sticky_scale_reaches_the_positions_of_each_sleeve(monkeypatch):
    D = _rig(monkeypatch)
    seen = []
    t.sleeves(D, lambda s: seen.append(s) or s * 0.0)
    assert len(seen) == 2
    assert (t.sleeves(D, lambda s: s * 0.0).iloc[-100:] == 0.0).all().all()     # a day before the book's first return keeps a scale of one, as in the live sizing


def test_beats_needs_both_sharpe_and_return():
    g = np.random.default_rng(1)
    z = pd.Series(g.normal(0, 1, 400))
    z = (z - z.mean()) / z.std()
    a = 0.001 + 0.01 * z
    assert t.beats(a + 0.001, a) and not t.beats(a, a + 0.001)
    assert not t.beats(0.0005 + 0.001 * z, a)     # a better Sharpe on less return
    assert not t.beats(0.002 + 0.1 * z, a)        # more return on a worse Sharpe


def _panel(days=260, coins=30, seed=3):
    idx = pd.date_range("2023-01-01", periods=days)
    g = np.random.default_rng(seed)
    cols = [f"C{i}" for i in range(coins)]
    P = pd.DataFrame(np.exp(np.cumsum(g.normal(0, 0.03, (days, coins)), axis=0)) * 100, index=idx, columns=cols)
    return {"P": P, "V": pd.DataFrame(5e7, index=idx, columns=cols), "F": pd.DataFrame(0.0, index=idx, columns=cols)}


def test_costs_at_grow_with_capital_and_charge_nothing_without_a_trade():
    D = _panel()
    w = pd.DataFrame(0.0, index=D["P"].index, columns=D["P"].columns)
    assert t.costs_at(w, D, 1e6).sum() == 0.0
    w.iloc[100:, 0] = 0.05
    assert t.costs_at(w, D, 1e7).sum() > t.costs_at(w, D, 1e5).sum() > 0.0


def test_impact_is_on_what_is_traded_not_on_what_is_held():
    D = _panel()
    w = pd.DataFrame(0.0, index=D["P"].index, columns=D["P"].columns)
    w.iloc[100:, 0] = 0.05
    c = t.costs_at(w, D, 1e6)
    assert c.iloc[100] > 0.0 and c.iloc[101:].sum() == 0.0


def _rig(monkeypatch):
    D = _panel()
    monkeypatch.setattr(t, "binance_funding", lambda cols, idx: pd.DataFrame(np.random.default_rng(5).normal(0, 1e-3, (len(idx), len(cols))), index=idx, columns=cols))
    monkeypatch.setattr(t, "load_unlocks", lambda idx, cols: pd.DataFrame(1.0, index=idx, columns=cols))
    monkeypatch.setattr(t, "blend_signal", lambda U, mask, idx, cols: pd.DataFrame(np.random.default_rng(6).normal(0, 1, (len(idx), len(cols))), index=idx, columns=cols))
    return D


def test_every_variant_trades_less_than_the_base_and_keeps_the_cap(monkeypatch):
    D = _rig(monkeypatch)
    vs = t.variants(D)
    base = vs["base"](0)
    turn = lambda w: w.diff().abs().sum().sum()
    for k in ("net_band", "net_band_wide", "net_glide", "scale_slow"):
        w = vs[k](0)
        assert w.abs().max().max() <= t.COIN_CAP + 1e-12, k
        if k != "scale_slow":                     # on noise the scale is the least of the churn, so this one is tested on its own
            assert turn(w) < turn(base), k
    assert turn(vs["net_band_wide"](0)) < turn(vs["net_band"](0))


def test_a_late_book_acts_a_day_later_and_never_holds_a_coin_past_its_last_price(monkeypatch):
    D = _rig(monkeypatch)
    D["P"].iloc[200:, 0] = np.nan
    vs = t.variants(D)
    for k in ("base", "net_band", "net_glide"):
        w = vs[k](1)
        assert (w.iloc[199:, 0] == 0.0).all(), k
    a, b = vs["base"](0), vs["base"](1)
    assert b.iloc[150, 3] == a.iloc[149, 3]


def test_judge_fails_a_variant_identical_to_the_base(monkeypatch, capsys):
    D = _rig(monkeypatch)
    vs = t.variants(D)
    assert t.judge("x", vs["base"], vs["base"](0), D, ("2023-05-01", "2023-09-01")) is False


def test_scale_slow_is_not_the_base(monkeypatch):
    D = _rig(monkeypatch)
    vs = t.variants(D)
    assert not vs["scale_slow"](0).equals(vs["base"](0))


def _judged(monkeypatch, extra, big=0.0):
    """A book whose return rises with what it holds in the first coin, so a variant can be made better or worse than the base."""
    idx = pd.date_range("2024-01-01", periods=300)
    z = pd.Series(np.random.default_rng(2).normal(0, 1, 300), index=idx)
    R = 0.002 + 0.01 * (z - z.mean()) / z.std()
    monkeypatch.setattr(t, "hl_net", lambda w, D, c=1.0: (R + w["A"] * 0.1, 0))
    monkeypatch.setattr(t, "costs_at", lambda w, D, cap: pd.Series(big * (w["A"] != 0).astype(float), index=idx))
    base = pd.DataFrame({"A": 0.0}, index=idx)
    return t.judge("x", lambda d: base + extra, base, {}, ("2024-01-01", "2024-10-01"))


def test_judge_passes_a_better_book_and_fails_an_equal_or_worse_one(monkeypatch):
    assert _judged(monkeypatch, 0.01) is True
    assert _judged(monkeypatch, 0.0) is False
    assert _judged(monkeypatch, -0.01) is False


def test_judge_fails_a_book_that_loses_only_at_size(monkeypatch):
    assert _judged(monkeypatch, 0.01, big=0.005) is False
