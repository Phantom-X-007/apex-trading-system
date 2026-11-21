"""statarb_band: no look-ahead, a like-for-like random-side control, costs charged, and the holdout locked behind development."""
import json

import numpy as np
import pandas as pd

from apex import hl_pool as hp
from apex import hl_quant as q
from apex import statarb_band as sb
from apex.broad import eligible
from apex.hl_multi import TOP
from apex.hl_turnover import band_path


def panel(n=320, coins=30, seed=4, revert=0.0):
    """Prices with a common factor; revert > 0 makes each coin's own part mean-revert, which is what the s-score reads."""
    idx = pd.date_range("2022-01-01", periods=n)
    rng = np.random.default_rng(seed)
    cols = ["BTCUSDT", "ETHUSDT"] + [f"C{i}USDT" for i in range(coins - 2)]
    mkt = np.cumsum(rng.normal(0, 0.02, (n, 1)), axis=0)
    own = np.zeros((n, coins))
    e = rng.normal(0, 0.02, (n, coins))
    for t in range(1, n):
        own[t] = (1 - revert) * own[t - 1] + e[t] if revert else own[t - 1] + e[t]
    P = pd.DataFrame(100 * np.exp(mkt + own), index=idx, columns=cols)
    Q = pd.DataFrame(1e6, index=idx, columns=cols) * np.arange(coins, 0, -1)
    F = pd.DataFrame(rng.normal(0.0002, 0.0002, (n, coins)), index=idx, columns=cols)
    return P, Q, F


def s_of(P, Q):
    return q.s_scores(P, eligible(P, Q, TOP)[0])


def test_no_lookahead_positions_through_t_unchanged_by_later_prices():
    P, Q, F = panel(revert=0.3)
    s = s_of(P, Q)
    _, _, w = sb.book(s, P, Q, F)
    assert w.abs().sum().sum() > 0
    for t in (180, 250):
        P2 = P.copy()
        P2.iloc[t + 1:] = P2.iloc[t + 1:] * np.exp(np.random.default_rng(t).normal(0, 0.1, P2.iloc[t + 1:].shape))
        s2 = s_of(P2, Q)
        _, _, w2 = sb.book(s2, P2, Q, F)
        assert np.allclose(w.iloc[: t + 1].to_numpy(), w2.iloc[: t + 1].to_numpy(), atol=1e-12)
        sc, sc2 = sb.next_scale(sb._net(hp.statarb_slow(s, P), P, Q, F)[0], P.index), sb.next_scale(sb._net(hp.statarb_slow(s2, P2), P2, Q, F)[0], P.index)
        assert np.allclose(sc.iloc[: t + 1], sc2.iloc[: t + 1])         # the size set at close t uses the record through t


def test_capital_weights_reproduce_87_returns_and_band_is_190s():
    P, Q, F = panel(revert=0.3)
    s = s_of(P, Q)
    glide = hp.statarb_slow(s, P)
    W = sb.capital_weights(glide, P, Q, F)
    # held in capital = glide x the scale vol_target puts on that day: the same price return 87 was scored on (only re-sizing cost differs)
    raw = (glide.shift(1).fillna(0.0) * P.pct_change(fill_method=None).fillna(0.0)).sum(axis=1)
    mine = (W.shift(1).fillna(0.0) * P.pct_change(fill_method=None).fillna(0.0)).sum(axis=1)
    from apex.portfolio import vol_target
    rec = sb._net(glide, P, Q, F)[0]
    lev = (vol_target(rec, sb.TARGET_VOL, 365) / rec.where(rec != 0)).reindex(P.index)
    ok = lev.notna() & (raw.abs() > 0)
    assert np.allclose(mine[ok], (raw * lev)[ok])
    _, _, w = sb.book(s, P, Q, F)
    pd.testing.assert_frame_equal(w, band_path(W, sb.BAND))
    step = w.diff().abs().to_numpy()[1:]
    to_zero = (w.to_numpy()[1:] == 0)
    assert ((step == 0) | (step > sb.BAND) | to_zero).all()               # every trade is past the band, or out to zero


def test_control_is_random_side_through_the_same_glide_scale_and_band():
    P, Q, F = panel(revert=0.3)
    s = s_of(P, Q)
    rule = q.statarb_sides(s)
    ctrl = q.statarb_sides(s, rng=np.random.default_rng(1))
    assert ((rule != 0) == (ctrl != 0)).all().all() and (rule != ctrl).any().any()   # same entries and exits, random side
    r, n, w = sb.book(s, P, Q, F, rng=np.random.default_rng(7))
    W = sb.capital_weights(hp.statarb_slow(s, P, rng=np.random.default_rng(7)), P, Q, F)
    pd.testing.assert_frame_equal(w, band_path(W, sb.BAND))
    assert np.allclose(r, sb._net(w, P, Q, F)[0])


def test_costs_and_funding_are_charged():
    P, Q, F = panel(revert=0.3)
    s = s_of(P, Q)
    r1, n, w = sb.book(s, P, Q, F)
    r0 = sb.book(s, P, Q, F, cost_mult=0.0)[0]
    r2 = sb.book(s, P, Q, F, cost_mult=2.0)[0]
    cost = r0 - r1                                       # hl_multi._net's record starts the day the first position is held
    traded = (w.diff().abs().fillna(0.0).sum(axis=1) > 0).reindex(cost.index)
    assert n > 0 and (cost[traded] > 0).all() and np.allclose(cost[~traded], 0.0)
    assert np.allclose((r1 - r2).reindex(cost.index).fillna(0.0), cost)         # linear in cost: every unit traded pays once a side
    rf = sb._net(w, P, Q, F * 0.0)[0]                    # the same positions with no funding
    paid = (w.shift(1).fillna(0.0) * F).sum(axis=1).reindex(rf.index)
    assert np.allclose((rf - r1), paid) and paid.abs().sum() > 0


def test_bars():
    m = {"sharpe": 0.9, "late": 0.2, "double_cost": 0.1, "control_mean": -0.5, "glide_no_band_sharpe": 0.8, "recorded_87_sharpe": 0.75}
    assert sb.passes_dev(m)
    assert not sb.passes_dev({**m, "sharpe": 0.76, "glide_no_band_sharpe": 0.8})        # must beat the glide on the same accounting
    assert not sb.passes_dev({**m, "sharpe": 0.74, "glide_no_band_sharpe": 0.5, "recorded_87_sharpe": 0.5})   # and 87's 0.75
    assert not sb.passes_dev({**m, "control_mean": 0.01})
    assert sb.passes_hold({**m, "sharpe": 0.9}) and not sb.passes_hold({**m, "sharpe": 0.5})


def test_holdout_refused_unless_development_passed(tmp_path, monkeypatch):
    P, Q, F = panel(n=1200, coins=24)                    # runs into the holdout's dates
    opened = tmp_path / "opened.txt"
    out = sb.run(open_holdout=True, loader=lambda: (P, Q, F), scores_fn=s_of, controls=3, opened=opened)
    assert not out["development"]["passes"]
    assert out["holdout"] == {"refused": "development did not pass, so the holdout stays locked"} and not opened.exists()
    seen = []
    real = sb.judge

    def fake(s, P_, Q_, F_, a, b, controls=sb.CONTROL_RUNS):
        seen.append((a, b))
        m = real(s, P_, Q_, F_, a, b, 0)
        return {**m, "sharpe": 2.0, "late": 1.0, "double_cost": 1.0, "control_mean": -1.0, "glide_no_band_sharpe": 0.0, "recorded_87_sharpe": 0.0}
    monkeypatch.setattr(sb, "judge", fake)
    out = sb.run(open_holdout=True, loader=lambda: (P, Q, F), scores_fn=s_of, opened=opened)
    assert out["development"]["passes"] and out["holdout"]["passes"]
    assert seen == [(sb.DEV_START, sb.DEV_END), (sb.HOLD_START, sb.HOLD_END)] and opened.read_text().split() == ["statarb_band"]
    seen.clear()
    out = sb.run(open_holdout=False, loader=lambda: (P, Q, F), scores_fn=s_of, opened=opened)
    assert seen == [(sb.DEV_START, sb.DEV_END)] and out["holdout"] is None


def test_cli_writes_a_timed_report(tmp_path, monkeypatch):
    P, Q, F = panel(n=240, coins=24)
    monkeypatch.setattr(sb, "load_universe", lambda: (P, Q, F))
    monkeypatch.setattr(sb, "scores", s_of)
    monkeypatch.setattr(sb, "REPORTS", tmp_path / "reports")
    monkeypatch.setattr(sb, "OPENED", tmp_path / "opened.txt")
    assert sb.main(["run", "--open-holdout", "statarb_band"]) == 0
    files = list((tmp_path / "reports").glob("statarb_band_*.json"))
    assert len(files) == 1 and "refused" in json.loads(files[0].read_text())["holdout"]
