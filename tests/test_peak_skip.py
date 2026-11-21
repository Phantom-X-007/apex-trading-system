"""peak_skip on made-up prices: exit_peak's own model as an entry filter, with no look-ahead, a like-for-like control, costs, and a locked holdout."""
import json

import numpy as np
import pandas as pd
import pytest

from apex import broad as B
from apex import exit_learn as EL
from apex import leg_exits as LE
from apex import peak_skip as ps


def panel(seed=5, n=12, start="2020-01-01", end="2025-03-31"):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(start, end)
    cols = [f"C{i}" for i in range(n)]
    drift = rng.normal(0, 0.002, n)
    P = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(drift, 0.03, (len(idx), n)), axis=0)), index=idx, columns=cols)
    return P, pd.DataFrame(1e8, index=idx, columns=cols), pd.DataFrame(rng.normal(0, 1e-4, (len(idx), n)), index=idx, columns=cols)


@pytest.fixture(scope="module")
def world():
    P, Q, F = panel()
    return P, Q, F, ps.sleeve_books(P, Q, F)


def test_an_entry_is_the_first_held_day_of_an_episode():
    idx = pd.date_range("2021-01-01", periods=60)
    P = pd.DataFrame({"A": 100 + np.arange(60) + 3 * np.sin(np.arange(60))}, index=idx)
    W = pd.DataFrame({"A": np.r_[np.zeros(40), np.ones(10), -np.ones(10)]}, index=idx)
    f = EL.episode_features(W, P, P * 0, pd.DataFrame({"A": 0.01}, index=idx), P * 0 + 1e6)
    assert list(np.flatnonzero(ps.entry_cells(f)[:, 0])) == [40, 50]


def test_the_skip_is_the_top_decile_of_the_models_own_training_window(monkeypatch):
    T, N, a = 120, 3, 80
    feats = {k: np.zeros((T, N)) for k in EL.FEATURES}
    feats["days"] = np.full((T, N), 5.0)
    early = np.arange(0, 40)                                             # entries in the training window, before a less the embargo
    feats["days"][early, 0] = 1.0
    feats["gain"][early, 0] = np.arange(40)                              # the fake model's probability is column 0: 90th percentile 35.1
    late = [85, 95, 105]
    feats["days"][late, [0, 1, 2]] = 1.0
    feats["gain"][late, [0, 1, 2]] = [35.0, 1.0, 20.0]
    feats["days"][[60], [1]] = 1.0                                       # inside the embargo: never part of the window
    feats["gain"][60, 1] = 1000.0
    train = np.zeros((T, N), bool)
    train[:40, 2] = True
    monkeypatch.setattr(EL, "walk_models", lambda f, i, d, k: iter([(a, T, lambda X: X[:, 0], train, None)]))
    idx = pd.date_range("2022-01-01", periods=T)
    skip, judged, info = ps.skip_mask(feats, idx, [])
    assert judged.sum() == 3 and skip.sum() == 0 and info[0]["threshold"] == pytest.approx(35.1) and info[0]["window_entries"] == 40
    feats["gain"][105, 2] = 36.0
    skip, _, _ = ps.skip_mask(feats, idx, [])
    assert skip[105, 2] and skip.sum() == 1


def test_nothing_held_is_closed_and_a_skipped_leg_waits_for_the_next_rebalance(world):
    P, Q, F, books = world
    total = 0
    for name, x in books.items():
        W, Wo, skip = x["W"].to_numpy(), x["Wo"].to_numpy(), x["skip"]
        total += int(skip.sum())
        assert ((Wo == W) | (Wo == 0)).all() and not ((Wo != 0) & (W == 0)).any()
        assert not (skip & ~x["judged"]).any()
        for j in range(W.shape[1]):                                       # every flat cell the sleeve holds follows a skip in its own stretch
            off = np.flatnonzero((W[:, j] != 0) & (Wo[:, j] == 0))
            for t in off:
                k = t
                while k >= 0 and W[k, j] != 0 and np.sign(W[k, j]) == np.sign(W[t, j]) and not skip[k, j]:
                    k -= 1
                assert k >= 0 and skip[k, j], (name, j, t)
        if x["weekly"]:                                                   # back in by the next Monday
            mon = P.index.dayofweek == 0
            for t, j in np.argwhere(skip):
                nxt = [u for u in range(t + 1, min(t + 8, len(P))) if mon[u]]
                if nxt and W[nxt[0], j] != 0 and np.sign(W[nxt[0], j]) == np.sign(W[t, j]):
                    assert Wo[nxt[0], j] == W[nxt[0], j]
    assert total > 0


def test_no_decision_reads_a_price_after_its_day():
    P, Q, F = panel()
    t = pd.Timestamp("2024-03-15")
    b1 = ps.sleeve_books(P, Q, F)
    P2 = P.copy()
    later = P2.index > t
    P2.loc[later] *= np.exp(np.random.default_rng(2).normal(0, 0.1, P2.loc[later].shape))
    F2 = F.copy()
    F2.loc[later] = -F2.loc[later] * 5
    b2 = ps.sleeve_books(P2, Q, F2)
    k = P.index.searchsorted(t, side="right")
    for name in b1:
        assert np.array_equal(b1[name]["skip"][:k], b2[name]["skip"][:k]), name
        assert b1[name]["Wo"].loc[:t].equals(b2[name]["Wo"].loc[:t]), name
        assert sum(m["skipped"] for m in b1[name]["models"]) > 0 or name == "ts_trend"


def test_the_control_skips_as_many_entries_among_those_the_model_judged_in_the_period(world):
    P, Q, F, books = world
    x = books["xs_carry"]
    lo, hi = P.index.searchsorted(pd.Timestamp(ps.DEV[0])), P.index.searchsorted(pd.Timestamp(ps.DEV[1]), side="right")
    n = int(x["skip"][lo:hi].sum())
    r = ps.random_skip(x["judged"], n, lo, hi, np.random.default_rng(0))
    assert r.sum() == n > 0 and not (r & ~x["judged"]).any() and not r[:lo].any() and not r[hi:].any()


def test_costs_are_charged_on_the_filtered_book(world):
    P, Q, F, books = world
    Wo = books["xs_mom"]["Wo"]
    free, one, two = LE._net(Wo, P, Q, F, 0.0), LE._net(Wo, P, Q, F), LE._net(Wo, P, Q, F, 2.0)
    assert one.sum() < free.sum() and np.allclose(free - one, one - two)


def test_the_bar_is_277s():
    ok = dict(diff_mean=1e-5, t=2.0, sr=1.0, ctrl_mean=0.5, ctrl_sd=0.25, double_diff_mean=1e-6)
    assert ps.passes(**ok)
    for k, v in (("diff_mean", 0.0), ("t", 1.99), ("sr", 0.99), ("double_diff_mean", 0.0)):
        assert not ps.passes(**{**ok, k: v}), k


def test_the_holdout_is_refused_unless_development_passed(tmp_path, monkeypatch):
    monkeypatch.setattr(ps, "DRAWS", 2)
    load = lambda: panel(n=10, start="2020-06-01", end="2025-02-28")
    opened = tmp_path / "opened.txt"
    monkeypatch.setattr(ps, "passes", lambda *a, **k: False)
    with pytest.raises(SystemExit):
        ps.run(True, load=load, reports=tmp_path, opened=opened)
    assert not opened.exists()
    rep = json.loads(next(tmp_path.glob("peak_skip_*.json")).read_text())
    assert rep["holdout"].startswith("refused")
    monkeypatch.setattr(ps, "passes", lambda *a, **k: True)
    rep = ps.run(True, load=load, reports=tmp_path / "b", opened=opened)
    assert rep["holdout"]["period"] == list(ps.HOLD) and opened.read_text().split() == ["peak_skip"]
    assert set(rep["holdout"]["sleeves"]) == {"xs_carry", "xs_mom", "ts_trend"}


@pytest.mark.parametrize("argv,opened", [(["run"], False), (["run", "--open-holdout"], True), (["run", "--open-holdout", "peak_skip"], True)])
def test_the_command_line_and_the_research_queues_form_both_parse(monkeypatch, argv, opened):
    monkeypatch.setattr(ps, "run", lambda o: {"open": o})
    assert ps.main(argv) == {"open": opened}
