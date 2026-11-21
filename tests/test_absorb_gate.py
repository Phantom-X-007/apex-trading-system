"""absorb_gate on made-up prices: shorts gated on absorption and a falling market, with no look-ahead, a like-for-like control, costs, and a locked holdout."""
import json

import numpy as np
import pandas as pd
import pytest

from apex import absorb_gate as ag
from apex.broad import eligible

IDX = pd.date_range("2021-01-01", "2026-09-30", freq="D")


def universe(seed=4, n=60):
    """A market factor whose weight on each coin swings between regimes, so absorption rises and falls."""
    rng = np.random.default_rng(seed)
    T = len(IDX)
    regime = (np.sin(np.arange(T) / 70.0) > 0.3).astype(float)
    mkt = rng.normal(-0.002 * regime, 0.03, T)
    beta = 0.3 + 1.2 * regime
    r = beta[:, None] * mkt[:, None] + rng.normal(0, 0.03, (T, n))
    cols = [f"C{i:02d}USDT" for i in range(n)]
    P = pd.DataFrame(100 * np.exp(np.cumsum(r, axis=0)), index=IDX, columns=cols)
    Q = pd.DataFrame(rng.uniform(1e6, 1e8, P.shape), index=IDX, columns=cols)
    F = pd.DataFrame(rng.normal(0, 1e-4, P.shape), index=IDX, columns=cols)
    return P, Q, F


@pytest.fixture(scope="module")
def world():
    P, Q, F = universe()
    return P, Q, F, ag.books(P, Q, F)


def test_the_gate_needs_both_high_absorption_and_a_fall(world):
    P, Q, F, Bk = world
    g, share = Bk["gate"], Bk["share"]
    elig = eligible(P, Q, ag.TOP)[0]
    assert g.loc[ag.DEV[0]:ag.HOLD[1]].sum() > 30
    assert (g <= ag.high_absorption(share)).all() and (g <= ag.market_fell(P, elig)).all()


def test_on_a_gated_close_only_shorts_go_and_nothing_moves_to_the_longs(world):
    P, Q, F, Bk = world
    W, gate = Bk["W"], Bk["gate"]
    Wg = ag.gated(W, gate)
    on = gate.reindex(W.index).to_numpy()
    assert (Wg.to_numpy()[on] >= 0).all() and (W.to_numpy()[on] < 0).any()
    assert np.array_equal(Wg.to_numpy()[~on], W.to_numpy()[~on])
    assert np.array_equal(Wg.clip(lower=0).to_numpy(), W.clip(lower=0).to_numpy())


def test_no_decision_reads_a_price_after_its_day():
    P, Q, F = universe()
    t = pd.Timestamp("2023-08-10")
    b1 = ag.books(P, Q, F)
    P2, Q2 = P.copy(), Q.copy()
    later = P2.index > t
    P2.loc[later] *= np.exp(np.random.default_rng(3).normal(0, 0.15, P2.loc[later].shape))
    Q2.loc[later] *= 10.0
    b2 = ag.books(P2, Q2, F)
    assert b1["gate"].loc[:t].equals(b2["gate"].loc[:t])
    pd.testing.assert_series_equal(b1["share"].loc[:t], b2["share"].loc[:t])
    assert ag.gated(b1["W"], b1["gate"]).loc[:t].equals(ag.gated(b2["W"], b2["gate"]).loc[:t])
    for k in ("base", "rule", "late", "double"):
        pd.testing.assert_series_equal(b1[k].loc[:t], b2[k].loc[:t])


def test_the_late_book_is_the_same_gated_book_a_day_later(world):
    P, Q, F, Bk = world
    from apex.hl_multi import _net
    late = _net(ag.gated(Bk["W"], Bk["gate"]).shift(1).fillna(0.0), P, Q, F)[0]
    pd.testing.assert_series_equal(late, Bk["late"])


def test_the_control_gates_exactly_as_many_days_in_spells_of_the_same_lengths(world):
    P, Q, F, Bk = world
    a, b = ag.DEV
    gate = Bk["gate"]
    for seed in range(5):
        c = ag.spells_like(gate, a, b, np.random.default_rng(seed))
        assert int(c[a:b].sum()) == int(gate[a:b].sum()) and c[:pd.Timestamp(a) - pd.Timedelta(days=1)].equals(gate[:pd.Timestamp(a) - pd.Timedelta(days=1)])
        assert not c[a:b].equals(gate[a:b])
    on = gate[a:b].to_numpy()
    lengths = sorted(np.flatnonzero(on & ~np.r_[on[1:], False]) - np.flatnonzero(on & ~np.r_[False, on[:-1]]) + 1)
    assert max(lengths) >= 1 and sum(lengths) == on.sum()


def test_costs_are_charged_and_double_cost_is_twice(world):
    P, Q, F, Bk = world
    free, one, two = Bk["free"], Bk["rule"], Bk["double"]
    assert Bk["trades"] > 0 and one.sum() < free.sum() and np.allclose(free - one, one - two)


def test_the_bar_is_as_registered():
    ok = dict(sr=0.9, base_sr=0.5, dd=0.1, base_dd=0.2, dd_matched=0.15, late=0.1, double=0.1, ctrl_q=0.8)
    assert ag.passes(**ok)
    for k, v in (("sr", 0.5), ("dd", 0.2), ("dd_matched", 0.2), ("late", 0.0), ("double", 0.0), ("ctrl_q", 0.9)):
        assert not ag.passes(**{**ok, k: v}), k


def test_the_holdout_is_refused_unless_development_passed(tmp_path, monkeypatch):
    monkeypatch.setattr(ag, "DRAWS", 3)
    data = universe(n=40)
    opened = tmp_path / "opened.txt"
    monkeypatch.setattr(ag, "passes", lambda *a, **k: False)
    with pytest.raises(SystemExit):
        ag.run(True, load=lambda: data, reports=tmp_path, opened=opened)
    assert not opened.exists()
    rep = json.loads(next(tmp_path.glob("absorb_gate_*.json")).read_text())
    assert rep["holdout"].startswith("refused") and "development" in rep
    monkeypatch.setattr(ag, "passes", lambda *a, **k: True)
    rep = ag.run(True, load=lambda: data, reports=tmp_path / "b", opened=opened)
    assert rep["holdout"]["period"] == list(ag.HOLD) and opened.read_text().split() == ["absorb_gate"]


@pytest.mark.parametrize("argv,opened", [(["run"], False), (["run", "--open-holdout"], True), (["run", "--open-holdout", "absorb_gate"], True)])
def test_the_command_line_and_the_research_queues_form_both_parse(monkeypatch, argv, opened):
    monkeypatch.setattr(ag, "run", lambda o: {"open": o})
    assert ag.main(argv) == {"open": opened}
