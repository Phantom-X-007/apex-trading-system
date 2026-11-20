"""apex/factor_loop.py: the formula language is a whitelist and nothing is eval'd, the loop sees development data only, rounds are capped,
every scored factor is a trial, and the holdout opens once for one factor. The model is a fake; there is no network and no data folder."""
import ast
import json
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from apex import factor_loop as L
from apex import factor_zoo as Z
from apex.vendor.vibe_zoo import base as B


def _market(n_coins=30, days=1750, seed=5):
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2022-01-01", periods=days, freq="D")
    cols = [f"C{i:02d}USDT" for i in range(n_coins - 1)] + ["BTCUSDT"]
    mu = np.zeros((days, n_coins))
    for t in range(1, days):                                  # a slow drift per coin: momentum is real here
        mu[t] = 0.98 * mu[t - 1] + rng.normal(0, 0.0008, n_coins)
    ret = mu + rng.normal(0, 0.03, (days, n_coins))
    close = pd.DataFrame(100 * np.exp(np.cumsum(ret, axis=0)), index=idx, columns=cols)
    panel = {"close": close, "open": close.shift(1).bfill(), "high": close * 1.01, "low": close * 0.99,
             "volume": pd.DataFrame(rng.uniform(1e3, 1e5, (days, n_coins)), index=idx, columns=cols)}
    Q = pd.DataFrame(rng.uniform(1e7, 5e8, (days, n_coins)), index=idx, columns=cols)
    F = pd.DataFrame(0.0001, index=idx, columns=cols)
    return panel, Q, F


class Fake:
    """Replies from a script; records every prompt it was sent."""
    def __init__(self, replies):
        self.replies, self.sent = list(replies), []

    def complete(self, system, user, search=False):
        self.sent.append((system, user))
        r = self.replies.pop(0) if self.replies else "[]"
        if isinstance(r, Exception):
            raise r
        return SimpleNamespace(text=r, usage={}, model="fake", provider="fake")


def _reply(*exprs):
    return json.dumps([{"name": f"f{i}", "expr": e} for i, e in enumerate(exprs)])


# ------------------------------------------------------------------------------------------------ the language
@pytest.mark.parametrize("bad", [
    "__import__('os').system('x')", "close.__class__", "close.shift(1)", "(lambda: 1)()", "close ** 2", "close % 2", "close if open else low",
    "[close]", "'close'", "close and open", "close < open", "vwap", "ts_mean(close, 0)", "ts_mean(close, 61)", "ts_mean(close, 2.5)", "ts_mean(close, True)",
    "ts_mean(close, open)", "delta(close, 0)", "delta(close, -1)", "rank()", "rank(close, 2)", "rank(2)", "3 + 4", "ts_mean(x=close, n=5)", "open()",
    "eval('1')", "close[0]", "*close", "ts_mean(close, 5)()", "rank(close) @ rank(open)", "close; open", "", "   ", "x" * 300, "-" * 70 + "close",
    "ts_mean(" * 12 + "close" + ", 3)" * 12, "ts_mean(close, 5) / 0", "1e9 * close",
])
def test_compile_refuses_everything_outside_the_whitelist(bad):
    with pytest.raises(L.ExprError):
        L.compile_expr(bad)


@pytest.mark.parametrize("good", [
    "rank(delta(close, 5))", "-ts_rank(close, 10)", "zscore(ts_mean(volume, 20)) - rank(ts_std(close, 20))",
    "corr(close, volume, 10) * sign(delta(close, 1))", "log(volume) / ts_mean(log(volume), 20)", "abs(delta(log(close), 1)) + 0.5", "rank(funding) * -1",
])
def test_compile_accepts_the_language(good):
    assert isinstance(L.compile_expr(good), ast.Expression)


def test_oi_is_only_a_column_when_the_panel_has_it():
    with pytest.raises(L.ExprError):
        L.compile_expr("rank(oi)", L.usable_columns({"close": 1, "open": 1}))
    assert L.compile_expr("rank(oi)", L.usable_columns({"close": 1, "oi": 1}))


def test_the_operator_set_is_the_vendored_one():
    import re
    from pathlib import Path
    text = "\n".join(p.read_text(encoding="utf-8") for p in Z.ZOO.glob("*/*.py"))   # alpha101 uses all but zscore; zscore is the base operator the other libraries call
    for name, (_, fn) in L.OPERATORS.items():
        base_name = "ts_corr" if name == "corr" else name
        if name in ("log", "abs", "sign"):
            assert re.search(rf"np\.{name}\(|\.{name}\(", text), name        # numpy's, as the alpha101 files use them
        else:
            assert getattr(B, base_name) is fn
            if name != "zscore":                                                  # base's own, which the alpha101 files do not call
                assert re.search(rf"\b{base_name}\(", text), name


def test_the_module_never_evals_or_execs():
    tree = ast.parse(open(L.__file__, encoding="utf-8").read())
    called = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert not called & {"eval", "exec", "compile", "getattr", "__import__", "open_"}


def test_evaluate_matches_the_vendored_operators_and_has_no_infinities():
    panel, _, _ = _market(10, 300)
    c, v = panel["close"], panel["volume"]
    got = L.evaluate(L.compile_expr("rank(delta(close, 5)) - ts_mean(log(volume), 7)"), panel)
    want = B.rank(B.delta(c, 5)) - B.ts_mean(np.log(v.where(v > 0)), 7)
    pd.testing.assert_frame_equal(got, want)
    zero = {**panel, "volume": v * 0.0}
    out = L.evaluate(L.compile_expr("close / volume"), zero)
    assert not np.isinf(out.to_numpy()).any() and out.isna().all().all()


def test_a_future_lag_cannot_be_written():
    for bad in ("delta(close, -3)", "ts_mean(close, -5)", "close - delta(close, 0)"):
        with pytest.raises(L.ExprError):
            L.compile_expr(bad)


def test_canonical_form_ignores_spacing_and_parentheses():
    a = L.canonical(L.compile_expr("rank( delta(close,5) )"))
    b = L.canonical(L.compile_expr("(rank(delta(close, 5)))"))
    assert a == b


# ------------------------------------------------------------------------------------------------ the loop
def test_only_development_data_is_seen_and_the_holdout_does_not_move_a_score():
    panel, Q, F = _market(25, 1750)
    cut, Qc, Fc = L.truncate(panel, Q, F)
    assert cut["close"].index.max() <= pd.Timestamp(L.DEV_END) and Qc.index.max() <= pd.Timestamp(L.DEV_END) and Fc.index.max() <= pd.Timestamp(L.DEV_END)
    # the same loop over a panel with garbage after the development end gives the same record
    junk = {k: v.copy() for k, v in panel.items()}
    for v in junk.values():
        after = v.index > pd.Timestamp(L.DEV_END)
        v.loc[after, :] = v.loc[after, :] * 7 + 1
    r1 = L.run_loop(Fake([_reply("rank(ts_mean(delta(log(close), 1), 20))")]), panel, Q, F, rounds=1, n=2, placebo_n=2)
    r2 = L.run_loop(Fake([_reply("rank(ts_mean(delta(log(close), 1), 20))")]), junk, Q, F, rounds=1, n=2, placebo_n=2)
    assert r1["rows"][0]["sharpe"] == pytest.approx(r2["rows"][0]["sharpe"], abs=1e-9)


def test_rounds_are_capped_feedback_goes_back_and_every_scored_factor_is_a_trial():
    panel, Q, F = _market(25, 1500)
    fake = Fake([_reply("rank(ts_mean(delta(log(close), 1), 20))", "rank(ts_std(close, 20))", "__import__('os')"),
                 _reply("rank(ts_mean(delta(log(close), 1), 30))", "rank( ts_std(close,20) )", "rank(ts_mean(delta(log(close), 1), 20))", "rank(abs(delta(close, 3)))"),
                 _reply("rank(ts_mean(delta(log(close), 1), 15))"), _reply("rank(ts_rank(close, 9))"), _reply("rank(ts_rank(close, 10))")])
    out = L.run_loop(fake, panel, Q, F, rounds=10, n=50, placebo_n=2)
    assert out["rounds_run"] == L.MAX_ROUNDS == len(fake.sent) == 4
    assert out["factors_scored"] == 6                          # 2 + 2 new + 1 + 1; the import, the repeat and the respaced repeat never ran
    assert out["trials_counted"] == L.FIRM_TRIALS + 6
    assert [c["trials_at_close"] for c in out["clusters"]] == [L.FIRM_TRIALS + k for k in (2, 4, 5, 6)]
    assert sum("already tried" in r["why"] for r in out["refused"]) == 2 and any("unknown operator" in r["why"] for r in out["refused"])
    first, second = fake.sent[0][1], fake.sent[1][1]
    assert "development Sharpe" not in first and "rank(ts_mean(delta(log(close), 1), 20))" in second and "development Sharpe" in second
    assert "holdout" not in second.lower() and "key" not in (fake.sent[0][0] + second).lower()
    assert out["holdout"] == "locked"


def test_the_planted_drift_is_found_by_a_momentum_formula_and_the_verdict_uses_the_final_count():
    panel, Q, F = _market(30, 1500)
    out = L.run_loop(Fake([_reply("rank(ts_mean(delta(log(close), 1), 20))")]), panel, Q, F, rounds=1, n=3, placebo_n=3)
    row = out["rows"][0]
    assert row["sharpe"] > 0.5 and 0 <= row["dsr"] <= 1


def test_bonferroni_tightens_with_every_factor_tried():
    rng = np.random.default_rng(0)
    r = pd.Series(rng.normal(0.0012, 0.01, 800), index=pd.date_range("2022-03-01", periods=800))
    row = {"r": r, "trades": 400, "late": 1.0, "double": 1.0}
    few, many = L.verdict(row, -0.1, L.FIRM_TRIALS + 2), L.verdict(row, -0.1, L.FIRM_TRIALS + 5000)
    assert few["p"] == many["p"] and few["bonferroni"] and not many["bonferroni"] and not many["passes"]
    assert few["dsr"] >= many["dsr"]


def test_a_failed_or_garbled_reply_is_recorded_and_costs_nothing():
    panel, Q, F = _market(25, 1500)
    out = L.run_loop(Fake([RuntimeError("HTTP 500"), "no array here", _reply("rank(delta(close, 4))")]), panel, Q, F, rounds=3, n=3, placebo_n=2)
    assert len(out["errors"]) == 2 and out["factors_scored"] == 1 and out["rounds_run"] == 3


def test_a_formula_that_cannot_be_scored_still_counts_as_a_trial():
    panel, Q, F = _market(25, 1500)
    out = L.run_loop(Fake([_reply("close - close")]), panel, Q, F, rounds=1, n=2, placebo_n=2)   # a constant factor: it ran, so it was tried
    assert out["factors_scored"] == 1 and out["trials_counted"] == L.FIRM_TRIALS + 1


# ------------------------------------------------------------------------------------------------ the holdout
def test_the_holdout_stays_locked_without_a_passer_and_opens_once_for_the_top_one(tmp_path):
    panel, Q, F = _market(30, 1750)
    opened = tmp_path / "opened.txt"
    with pytest.raises(SystemExit):
        L.open_holdout({"passed": [], "rows": [], "run_id": "x"}, lambda: (panel, Q, F), opened)
    assert not opened.exists()
    res = {"run_id": "r1", "passed": ["a", "b"], "rows": [
        {"expr": "rank(ts_std(close, 20))", "passes": True, "dsr": 0.97}, {"expr": "rank(ts_mean(delta(log(close), 1), 20))", "passes": True, "dsr": 0.99},
        {"expr": "rank(delta(close, 2))", "passes": False, "dsr": 0.999}]}
    calls = []
    got = L.open_holdout(res, lambda: (calls.append(1) or (panel, Q, F)), opened)
    assert got["expr"] == "rank(ts_mean(delta(log(close), 1), 20))" and set(got) >= {"sharpe", "late", "double", "survives"} and len(calls) == 1
    assert "r1" in opened.read_text()
    with pytest.raises(SystemExit):
        L.open_holdout(res, lambda: (panel, Q, F), opened)
    assert len(calls) == 1


def test_main_without_a_key_stops_and_prints_no_key(monkeypatch, capsys):
    from apex import idea_mill
    monkeypatch.setattr(idea_mill, "_key", lambda: "")
    assert L.main([]) == 2
    assert "not set" in capsys.readouterr().err
    assert L.main(["--print-brief"]) == 0
