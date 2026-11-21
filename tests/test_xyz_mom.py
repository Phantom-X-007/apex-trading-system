"""xyz_mom on made-up prices: 111's book with its sign reversed, a build check on seen dates, and a holdout that opens only after it."""
import json

import numpy as np
import pandas as pd
import pytest

from apex import xyz_mom as xm
from apex.hl_angles import rev_book, rev_weights

IDX = pd.date_range("2025-10-13", "2026-11-15", freq="D")


def stocks(seed=6, n=40):
    rng = np.random.default_rng(seed)
    cols = [f"xyz:S{i:02d}" for i in range(n)]
    P = pd.DataFrame(50 * np.exp(np.cumsum(rng.normal(0, 0.02, (len(IDX), n)), axis=0)), index=IDX, columns=cols)
    P.iloc[:60, :5] = np.nan                                             # late listings
    Q = pd.DataFrame(rng.uniform(1e6, 1e8, P.shape), index=IDX, columns=cols).where(P.notna())
    F = pd.DataFrame(rng.normal(0, 1e-4, P.shape), index=IDX, columns=cols)
    return P, Q, F


@pytest.fixture(scope="module")
def world():
    P, Q, F = stocks()
    return P, Q, F, xm.books(P, Q, F)


def test_the_rule_is_111s_book_with_the_sign_reversed(world):
    P, Q, F, Bk = world
    assert np.allclose(Bk["w"].to_numpy(), -rev_weights(P, Q).to_numpy())
    assert (Bk["w"].to_numpy() != 0).any()
    up = (np.log(P) - np.log(P.shift(5))).iloc[100]
    held = Bk["w"].iloc[100]
    assert up[held > 0].mean() > up[held < 0].mean()                     # long what rose


def test_the_build_check_passes_on_the_mirror_and_fails_on_another_book(world):
    P, Q, F, Bk = world
    assert xm.mirror_check(Bk, xm.XYZ_DEV)["pass"]
    bad = dict(Bk, reversal_gross=Bk["gross"])
    assert not xm.mirror_check(bad, xm.XYZ_DEV)["pass"]


def test_no_decision_reads_a_price_after_its_day():
    P, Q, F = stocks()
    t = pd.Timestamp("2026-06-15")
    b1 = xm.books(P, Q, F)
    P2, Q2, F2 = P.copy(), Q.copy(), F.copy()
    later = P2.index > t
    P2.loc[later] *= np.exp(np.random.default_rng(1).normal(0, 0.2, P2.loc[later].shape))
    Q2.loc[later] *= 5
    F2.loc[later] *= -3
    b2 = xm.books(P2, Q2, F2)
    assert b1["w"].loc[:t].equals(b2["w"].loc[:t])
    for k in ("rule", "late", "double", "gross"):
        pd.testing.assert_series_equal(b1[k].loc[:t], b2[k].loc[:t])


def test_the_control_is_a_random_signal_through_the_same_book(world, monkeypatch):
    P, Q, F, Bk = world
    seen = []
    real = xm.rev_book

    def spy(w, P_, F_, cost_mult=1.0):
        seen.append((w.shape, cost_mult))
        return real(w, P_, F_, cost_mult)

    monkeypatch.setattr(xm, "rev_book", spy)
    n = xm.noise(P, np.random.default_rng(0))
    assert n.isna().equals(P.isna())
    res = xm.evaluate_holdout(Bk, P, Q, F, draws=5)
    assert len(seen) == 5 and all(s == (P.shape, 1.0) for s in seen)
    assert {"control_mean", "control_sd"} <= set(res)


def test_costs_are_charged(world):
    P, Q, F, Bk = world
    assert Bk["trades"] > 0
    raw = lambda c: rev_book(Bk["w"], P, F, c)[0].sum()
    assert raw(1.0) < raw(0.0) and raw(2.0) < raw(1.0)


def test_the_bar_is_as_registered():
    ok = dict(sr=1.0, late=0.1, double=0.1, ctrl_mean=0.0, ctrl_sd=0.4)
    assert xm.passes(**ok)
    for k, v in (("sr", 0.75), ("late", 0.0), ("double", -0.1), ("ctrl_sd", 0.5)):
        assert not xm.passes(**{**ok, k: v}), k


def test_the_holdout_is_refused_unless_the_build_check_passed(tmp_path, monkeypatch):
    data = stocks(n=30)
    opened = tmp_path / "opened.txt"
    monkeypatch.setattr(xm, "DRAWS", 3)
    real = xm.mirror_check
    monkeypatch.setattr(xm, "mirror_check", lambda Bk, p: {**real(Bk, p), "pass": False})
    with pytest.raises(SystemExit):
        xm.run(True, load=lambda: data, reports=tmp_path, opened=opened)
    assert not opened.exists()
    rep = json.loads(next(tmp_path.glob("xyz_mom_*.json")).read_text())
    assert rep["holdout"].startswith("refused")
    monkeypatch.setattr(xm, "mirror_check", real)
    rep = xm.run(True, load=lambda: data, reports=tmp_path / "b", opened=opened)
    assert rep["development"]["pass"] and rep["holdout"]["period"] == list(xm.XYZ_HOLD)
    assert opened.read_text().split() == ["xyz_mom"]
    with pytest.raises(SystemExit, match="opened before"):                # a second opening is refused, not re-read (audit S06)
        xm.run(True, load=lambda: data, reports=tmp_path / "c", opened=opened)
    assert opened.read_text().split() == ["xyz_mom"]


@pytest.mark.parametrize("argv,opened", [(["run"], False), (["run", "--open-holdout"], True), (["run", "--open-holdout", "xyz_mom"], True)])
def test_the_command_line_and_the_research_queues_form_both_parse(monkeypatch, argv, opened):
    monkeypatch.setattr(xm, "run", lambda o: {"open": o})
    assert xm.main(argv) == {"open": opened}
