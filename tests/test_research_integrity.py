"""Synthetic evaluation cases only: no research holdouts or venue access."""
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from apex import research
from apex.validation.overfit import monte_carlo_trades


def test_first_trade_loss_counts_from_starting_capital():
    r = monte_carlo_trades([-1], 0.1, n_paths=5, n_trades=1)
    assert r["mdd_p95"] == pytest.approx(0.1)
    assert r["final_p50"] == pytest.approx(0.9)


def test_loss_of_all_capital_is_absorbing_not_a_negative_equity_rebound():
    r = monte_carlo_trades([-20], 0.1, n_paths=5, n_trades=2)
    assert r["final_p50"] == 0
    assert r["mdd_p95"] == 1
    assert r["p_ruin_50dd"] == 1


@pytest.mark.parametrize("returns,risk,kwargs", [([float("nan")], .01, {}),
    ([1], float("nan"), {}), ([1], -.01, {}), ([1], .01, {"n_paths": 0}),
    ([1], .01, {"n_trades": 0}), ([[1, 2]], .01, {})])
def test_invalid_monte_carlo_inputs_fail_explicitly(returns, risk, kwargs):
    with pytest.raises(ValueError):
        monte_carlo_trades(returns, risk, **kwargs)


def test_bootstrap_matches_explicit_paths_including_initial_equity():
    returns = np.array([2., -1., .5, -3.])
    draws = np.random.default_rng(7).choice(returns, size=(80, 20), replace=True)
    paths = np.cumprod(1+.02*draws, axis=1)
    paths = np.column_stack([np.ones(80), paths])
    dd = (1-paths/np.maximum.accumulate(paths, axis=1)).max(axis=1)
    r = monte_carlo_trades(returns, .02, n_paths=80, n_trades=20)
    assert r["mdd_p95"] == pytest.approx(np.percentile(dd, 95))
    assert r["final_p50"] == pytest.approx(np.median(paths[:, -1]))


class DummyAlpha:
    params = {"p": 1}
    def __init__(self, params=None):
        self.params = {**self.params, **(params or {})}
    def search_space(self):
        return {"p": (1, 4, "int")}


def fixture_optimizer(monkeypatch):
    result = SimpleNamespace(equity=pd.Series([100., 100.]), trades_df=lambda: pd.DataFrame())
    monkeypatch.setattr(research, "backtest_alpha", lambda *a, **kw: result)
    monkeypatch.setattr(research, "trade_stats", lambda *a: {})
    monkeypatch.setattr(research, "daily_returns", lambda *a: pd.Series([0.]))


def test_optimizer_does_not_return_arbitrary_strategy_when_every_score_invalid(monkeypatch):
    fixture_optimizer(monkeypatch)
    with pytest.raises(ValueError, match="no valid"):
        research.optimize(DummyAlpha, None, None, None, n_trials=3, score=lambda r: -np.inf)


def test_optimizer_preserves_valid_candidate_selection(monkeypatch):
    fixture_optimizer(monkeypatch)
    scores = iter([-np.inf, 2., 1.])
    result = research.optimize(DummyAlpha, None, None, None, n_trials=3, score=lambda r: next(scores))
    assert result.best_params["p"] == result.table.loc[1, "p"]
    assert result.n_trials == 3


def test_drawdown_never_rewards_a_losing_signal():
    trades = [SimpleNamespace(r_multiple=r) for r in [-1., -.5, .1]*10]
    calm = SimpleNamespace(trades=trades, equity=pd.Series([100., 99.]), initial_equity=100.)
    deep = SimpleNamespace(trades=trades, equity=pd.Series([100., 50.]), initial_equity=100.)
    assert research.sqn_score(deep) < research.sqn_score(calm) < 0


def test_signal_score_includes_initial_capital_in_drawdown_penalty():
    trades = [SimpleNamespace(r_multiple=r) for r in [1., -.5, .1]*10]
    clean = SimpleNamespace(trades=trades, equity=pd.Series([100., 100.]), initial_equity=100.)
    initial_loss = SimpleNamespace(trades=trades, equity=pd.Series([50., 50.]), initial_equity=100.)
    assert research.sqn_score(initial_loss) == pytest.approx(research.sqn_score(clean)*.5)


@pytest.mark.parametrize("n", [0, -1, True, 1.5])
def test_invalid_trial_budget_is_rejected(n):
    with pytest.raises(ValueError, match="n_trials"):
        research.optimize(DummyAlpha, None, None, None, n_trials=n)


@pytest.mark.parametrize("equity,initial", [([], 100), ([100, float("nan")], 100),
    ([100, 0], 100), ([100, -1], 100), ([100, 101], 0)])
def test_invalid_equity_cannot_produce_selectable_signal_score(equity, initial):
    result = SimpleNamespace(trades=[SimpleNamespace(r_multiple=r) for r in [1., -.5, .1]*10],
                             equity=pd.Series(equity, dtype=float), initial_equity=initial)
    assert research.sqn_score(result) == -np.inf


def test_empty_bootstrap_and_zero_risk_remain_supported():
    assert monte_carlo_trades([], .01) == {}
    result = monte_carlo_trades([-1, 2], 0, n_paths=5)
    assert result["mdd_p95"] == 0 and result["final_p50"] == 1
