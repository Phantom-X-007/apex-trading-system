"""dispersion_rev on made-up prices: the trigger reads only the past, the rule is long the day's worst and short its best for one day, its
accounting is hl_multi._net's, costs and the late version are what they say, development reads nothing of the holdout, and the holdout
opens once, only after development passed, recorded first."""
import numpy as np
import pandas as pd
import pytest

from apex import dispersion_rev as dr
from apex.hl_multi import _net


def universe(start="2021-12-01", end="2026-09-30", n=40, seed=5):
    idx = pd.date_range(start, end, freq="D")
    rng = np.random.default_rng(seed)
    cols = [f"C{i:02d}USDT" for i in range(n)]
    r = rng.normal(0, 0.03, (len(idx), n)) * np.where(rng.random(len(idx)) < 0.08, 3.0, 1.0)[:, None]   # some days far more dispersed
    P = pd.DataFrame(10 * np.exp(np.cumsum(r, axis=0)), index=idx, columns=cols)
    Q = pd.DataFrame(np.linspace(1e9, 1e7, n)[None, :].repeat(len(idx), 0), index=idx, columns=cols)
    F = pd.DataFrame(1e-4, index=idx, columns=cols)
    return P, Q, F


def test_the_accounting_is_hl_multis_own():
    P, Q, F = universe(end="2023-06-30")
    prep = dr.prepare(P, Q)
    w = dr.weights(prep, P)
    ref, _ = _net(w, P, Q, F)
    mine = dr.net(w, P, F, prep["slip"])
    pd.testing.assert_series_equal(mine.reindex(ref.index), ref, check_names=False)
    before = mine[mine.index < ref.index[0]]
    assert (before.iloc[:-1] == 0).all() and before.iloc[-1] < 0              # the first entry's cost, which _net's start leaves out, is kept here


def test_the_trigger_compares_today_with_the_thirty_days_before_it():
    D = pd.Series([1.0] * 40 + [1.6, 1.4, 2.0], index=pd.date_range("2024-01-01", periods=43))
    t = dr.triggers(D)
    assert not t.iloc[:40].any() and t.iloc[40] and not t.iloc[41]
    assert t.iloc[42]                                                         # 2.0 against a mean that now includes 1.6
    assert not dr.triggers(pd.Series([1.0] * 19 + [9.0], index=pd.date_range("2024-01-01", periods=20))).any()     # too little history


def test_the_rule_buys_the_days_worst_and_sells_its_best_for_one_day():
    idx = pd.date_range("2024-01-01", periods=3)
    r = pd.DataFrame([[0.0] * 8, [-0.05, -0.04, -0.03, 0.0, 0.01, 0.03, 0.04, 0.05], [0.0] * 8], index=idx, columns=list("ABCDEFGH"))
    ok = r.notna()
    days = pd.Series([False, True, False], index=idx)
    s = dr.reversal_sides(r, ok, days)
    assert list(s.iloc[1]) == [1.0, 1.0, 1.0, 0.0, 0.0, -1.0, -1.0, -1.0]
    assert (s.iloc[[0, 2]] == 0).all().all()
    P = pd.DataFrame(1.0, index=idx, columns=r.columns)
    dvol = pd.DataFrame(0.02, index=idx, columns=r.columns)
    w = dr.size(s, dvol, P)
    assert (w.iloc[1].abs() * 0.02).sum() == pytest.approx(dr.RISK_UNIT) and w.iloc[1].sum() == pytest.approx(0.0)
    late = dr.size(s, dvol, P, delay=1)
    assert (late.iloc[1] == 0).all() and late.iloc[2].abs().sum() == 0             # a day late it lands where P has no next price: not entered
    assert dr.size(s, dvol, P.iloc[:2].reindex(idx)).iloc[1].abs().sum() == 0      # no position into a day without a price


def test_nothing_after_day_t_changes_the_signal_or_the_weights_through_t():
    P, Q, F = universe(end="2023-12-31")
    t = pd.Timestamp("2023-06-15")
    a = dr.prepare(P, Q)
    P2, Q2 = P.copy(), Q.copy()
    P2.loc[P2.index > t] *= np.exp(np.random.default_rng(1).normal(0, 0.2, P2.loc[P2.index > t].shape))
    Q2.loc[Q2.index > t] *= 7.0
    b = dr.prepare(P2, Q2)
    for k in ("D", "trig"):
        pd.testing.assert_series_equal(a[k][:t], b[k][:t])
    pd.testing.assert_frame_equal(dr.weights(a, P)[:t], dr.weights(b, P2)[:t])


def test_double_cost_doubles_the_cost_and_zero_cost_is_the_gross():
    P, Q, F = universe(end="2023-06-30")
    prep = dr.prepare(P, Q)
    w = dr.weights(prep, P)
    one, two, zero = (dr.net(w, P, F, prep["slip"], m) for m in (1.0, 2.0, 0.0))
    assert np.allclose(zero - one, one - two) and (zero - one).sum() > 0


def test_a_random_pick_control_uses_the_same_days_and_sizes():
    P, Q, F = universe(end="2023-06-30")
    prep = dr.prepare(P, Q)
    s = dr.random_sides(prep["ok"], prep["trig"], np.random.default_rng(0))
    on = s.abs().sum(axis=1) > 0
    assert on.any() and not (on & ~prep["trig"]).any()
    assert ((s == 1).sum(axis=1)[on] == dr.K).all() and ((s == -1).sum(axis=1)[on] == dr.K).all()


def test_development_reads_nothing_after_its_end(tmp_path):
    P, Q, F = universe()
    a = dr.run(load=lambda: (P, Q, F), reports=tmp_path, opened=tmp_path / "o.txt", random_draws=2, day_draws=3)
    P2 = P.copy()
    P2.loc[P2.index > pd.Timestamp(dr.DEV_END)] *= 3.0
    b = dr.run(load=lambda: (P2, Q, F), reports=tmp_path, opened=tmp_path / "o.txt", random_draws=2, day_draws=3)
    assert a["development"] == b["development"] and a["holdout_status"] == "locked"


def test_the_holdout_is_refused_after_a_failed_development_and_opens_once_after_a_pass(tmp_path, monkeypatch):
    P, Q, F = universe()
    opened = tmp_path / "opened.txt"
    monkeypatch.setattr(dr, "passes", lambda m, bar: {"conditions": {}, "pass": False, "dsr": 0.0, "dsr_trials": 1, "firm_dsr_gate_met": False})
    r = dr.run(open_holdout=True, load=lambda: (P, Q, F), reports=tmp_path, opened=opened, random_draws=2, day_draws=3)
    assert r["holdout_status"].startswith("refused") and not opened.exists() and "holdout" not in r
    seen = {}
    real = dr.measure
    def spy(*a, **k):
        if a[3] == dr.HOLD_START:
            seen["first"] = opened.exists()
        return real(*a, **k)
    monkeypatch.setattr(dr, "measure", spy)
    monkeypatch.setattr(dr, "passes", lambda m, bar: {"conditions": {}, "pass": True, "dsr": 0.0, "dsr_trials": 1, "firm_dsr_gate_met": False})
    r = dr.run(open_holdout=True, load=lambda: (P, Q, F), reports=tmp_path, opened=opened, random_draws=2, day_draws=3)
    assert r["holdout_status"] == "opened" and seen["first"] and (tmp_path / "dispersion_rev_holdout.json").exists()
    assert r["holdout"]["scale_to_10pct_vol"] == r["development"]["scale_to_10pct_vol"]          # the scale is development's
    again = dr.run(open_holdout=True, load=lambda: (P, Q, F), reports=tmp_path, opened=opened, random_draws=2, day_draws=3)
    assert "opened before" in again["holdout_status"] and "holdout" not in again
    assert opened.read_text().count("dispersion_rev") == 1


def test_the_bar_needs_every_condition():
    P, Q, F = universe(end="2024-12-31")
    m = dr.measure(P, Q, F, dr.DEV_START, dr.DEV_END, random_draws=3, day_draws=5)
    v = dr.passes(m, dr.DEV_SHARPE)
    assert set(v["conditions"]) == {"sharpe_above_0.75", "late_above_0", "double_cost_above_0", "random_picks_mean_at_or_below_0",
                                    "above_random_days_p95", "mc95_dd_under_0.25", "at_least_30_trigger_days", "at_least_100_trades"}
    assert v["pass"] == all(v["conditions"].values()) and m["trigger_days"] >= 30
