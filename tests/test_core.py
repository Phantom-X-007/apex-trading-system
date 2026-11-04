import numpy as np
import pandas as pd
import pytest

from apex.alpha.base import LifecycleConfig
from apex.alpha.fast_hull import FastHull
from apex.alpha.frama_regime import FramaRegime
from apex.alpha.smc import Confluence, SmcPullback
from apex.backtest.engine import run_backtest
from apex.core.types import SymbolSpec
from apex.ensemble.arbiter import Arbiter, single
from apex.features import indicators as ind
from apex.features.context import build_context
from apex.features.structure import market_structure
from apex.risk.governor import RiskConfig, RiskGovernor
from apex.trade.lifecycle import ManagedTrade
from apex.validation.overfit import pbo_cscv, purged_kfold, plateau_select, monte_carlo_trades
from apex.backtest.metrics import expected_max_sharpe, probabilistic_sharpe


def synth(n=6000, seed=1, drift=0.0):
    rng = np.random.default_rng(seed)
    r = rng.normal(drift, 0.0015, n)
    # inject trending segments so the alphas fire
    r += np.repeat(rng.choice([-1, 1], n // 300 + 1) * 0.0004, 300)[:n]
    close = 2000 * np.exp(np.cumsum(r))
    open_ = np.r_[close[0], close[:-1]]
    hi = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.0007, n)))
    lo = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.0007, n)))
    idx = pd.date_range("2025-01-06", periods=n, freq="5min")
    return pd.DataFrame({"open": open_, "high": hi, "low": lo, "close": close, "volume": 1.0}, index=idx)


SPEC = SymbolSpec("TEST", contract_size=1, vol_min=0.01, vol_step=0.01, vol_max=5, spread=0.2, slippage=0.05)


# ------------------------------------------------------------------ causality
@pytest.mark.parametrize("fn", [
    lambda d: ind.hull_trend(d["close"]), lambda d: ind.donchian_trend(d), lambda d: ind.rsi(d["close"]),
    lambda d: ind.atr(d), lambda d: ind.adx(d)[0], lambda d: ind.frama(d)[0], lambda d: ind.fisher(d),
    lambda d: ind.supertrend(d)[1], lambda d: market_structure(d)["ms_trend"], lambda d: market_structure(d)["ob_bull_bot"],
])
def test_indicators_are_causal(fn):
    df = synth(3000)
    full = fn(df)
    cut = 2000
    part = fn(df.iloc[:cut])
    a, b = full.iloc[:cut].to_numpy(float), part.to_numpy(float)
    assert np.allclose(np.nan_to_num(a, nan=-9e9), np.nan_to_num(b, nan=-9e9), atol=1e-8)


@pytest.mark.parametrize("A", [FastHull, FramaRegime, SmcPullback, Confluence])
def test_signals_are_causal(A):
    df = synth(5000)
    full = A().signals(df, build_context(df))
    cut = 4000
    part = A().signals(df.iloc[:cut], build_context(df.iloc[:cut]))
    assert (full["side"].iloc[:cut - 1].to_numpy() == part["side"].iloc[:cut - 1].to_numpy()).all()


def test_hma_matches_definition():
    s = pd.Series(np.arange(1, 200, dtype=float))
    h = ind.hma(s, 16)
    # WMA(n) lags a line by (n-1)/3: 2·WMA(8) - WMA(16) leads by 1/3, WMA(4) lags 1 → net lag 2/3
    assert abs((s.iloc[-1] - h.iloc[-1]) - 2 / 3) < 1e-9


# ------------------------------------------------------------------ lifecycle
def make_trade(side=1, **kw):
    cfg = kw.pop("cfg", LifecycleConfig.weighted_ladder(3, 0.5))
    return ManagedTrade(side, 100.0, 0.6, 1.0, 1.0, 0.5, cfg, spread=0.0, vol_step=0.01, **kw)


def test_stop_first_when_bar_spans_stop_and_tp():
    t = make_trade()
    fills = t.on_bar(100, 102, 98.5, 101)
    assert len(fills) == 1 and fills[0].reason == "stop" and fills[0].price == 99.0


def test_ladder_weights_and_trailing():
    t = make_trade()
    fills = t.on_bar(100, 101.2, 99.6, 101)    # TP1 at 101: closes 3/6 of 0.6 lots
    assert fills[0].reason == "tp1" and abs(fills[0].lots - 0.3) < 1e-9
    assert t.trailing and abs(t.stop - (101.2 - 0.5)) < 1e-9
    fills = t.on_bar(101, 101.1, 100.6, 100.8)  # trail at 100.7 hit
    assert fills[0].reason == "trail_stop" and abs(fills[0].lots - 0.3) < 1e-9


def test_short_uses_ask_for_exits():
    cfg = LifecycleConfig(tp_mults=[1.0], tp_fracs=[1.0])
    t = ManagedTrade(-1, 100.0, 1.0, 1.0, 1.0, 0.5, cfg, spread=0.3)
    # bid high 100.8 + spread 0.3 = ask 101.1 >= stop 101 -> stopped although bid never reached it
    assert t.on_bar(100, 100.8, 99.5, 100)[0].reason == "stop"


def test_gap_through_stop_fills_at_open():
    t = make_trade()
    f = t.on_bar(97.0, 97.5, 96.5, 97.2)
    assert f[0].price == 97.0 and f[0].reason == "stop_gap"


def test_breakeven_and_profit_lock():
    cfg = LifecycleConfig(tp_mults=[1.0, 3.0], tp_fracs=[0.5, 0.5], trail_after_tp=-1, breakeven_after_tp=1,
                          profit_lock_giveback=0.3, profit_lock_min_r=1.5)
    t = ManagedTrade(1, 100.0, 1.0, 1.0, 1.0, 0.5, cfg)
    t.on_bar(100, 102.0, 99.5, 101.9)
    assert t.stop == 100.0
    f = t.on_bar(101.9, 101.95, 101.0, 101.2)    # peak 2R, now 1.2R < 2·0.7
    assert f[-1].reason == "profit_lock"


# ------------------------------------------------------------------ sizing / risk
def test_volume_floors_and_splits():
    s = SymbolSpec("X", vol_min=0.01, vol_step=0.01, vol_max=1.0)
    assert s.floor_volume(0.019) == 0.01 and s.floor_volume(0.005) == 0.0
    assert s.split_volume(2.5) == [1.0, 1.0, 0.5]


def test_sizing_never_exceeds_risk():
    g = RiskGovernor(RiskConfig(risk_pct=0.01), peak_equity=10_000)
    d = g.size(SymbolSpec("X", contract_size=100, vol_step=0.01, vol_min=0.01), 10_000, stop_dist=3.33)
    assert d.lots * 3.33 * 100 <= 100.0 + 1e-9


def test_kelly_zero_edge_rejects():
    g = RiskGovernor(RiskConfig(), peak_equity=10_000)
    d = g.size(SPEC, 10_000, 1.0, prob=0.3, payoff=1.0)
    assert d.rejected and d.reason == "zero_edge"


def test_drawdown_kill():
    g = RiskGovernor(RiskConfig(dd_kill=0.2), peak_equity=10_000)
    g.on_bar(pd.Timestamp("2025-01-01"), 7_900)
    assert g.can_open(7_900) == "dd_kill"


# ------------------------------------------------------------------ engine
def test_engine_executes_next_open_and_accounts_costs():
    df = synth(4000)
    ctx = build_context(df)
    a = Confluence()
    sig = single(a, df, ctx)
    res = run_backtest(df, sig, {a.name: a.lifecycle}, SPEC, RiskConfig(), 10_000, ctx=ctx)
    assert len(res.trades) > 0
    first = res.trades[0]
    sig_t = sig.index[sig["side"] != 0][0]
    assert first.entry_time > sig_t
    assert abs(sum(t.pnl for t in res.trades) - (res.equity.iloc[-1] - 10_000)) < 1e-6


def test_arbiter_runs_and_respects_conflicts():
    df = synth(5000)
    ctx = build_context(df)
    arb = Arbiter([FastHull(), FramaRegime(), SmcPullback(), Confluence()])
    sig = arb.run(df, ctx)
    assert set(sig.loc[sig["side"] != 0, "strategy"]) <= {"fast_hull", "frama_regime", "smc_pullback", "confluence"}
    res = run_backtest(df, sig, arb.lifecycles(), SPEC, RiskConfig(), 10_000, ctx=ctx)
    assert np.isfinite(res.equity).all()


# ------------------------------------------------------------------ validation
def test_pbo_detects_noise_and_skill():
    rng = np.random.default_rng(0)
    noise = rng.normal(0, 0.01, (400, 30))
    assert pbo_cscv(noise, 8)["pbo"] > 0.3
    skill = noise.copy()
    skill[:, 0] += 0.004
    assert pbo_cscv(skill, 8)["pbo"] < 0.1


def test_purged_kfold_has_no_overlap():
    t0 = pd.Series(pd.date_range("2025-01-01", periods=200, freq="h"))
    t1 = t0 + pd.Timedelta(hours=5)
    for tr, te in purged_kfold(t0, t1, n_splits=5, n_test=1):
        lo, hi = t0.iloc[te].min(), t1.iloc[te].max()
        assert not ((t0.iloc[tr] <= hi) & (t1.iloc[tr] >= lo)).any()


def test_dsr_threshold_grows_with_trials():
    assert expected_max_sharpe(100, 0.01) > expected_max_sharpe(10, 0.01) > 0
    r = pd.Series(np.random.default_rng(1).normal(0.001, 0.01, 500))
    assert 0 <= probabilistic_sharpe(r) <= 1


def test_plateau_prefers_broad_region():
    rng = np.random.default_rng(3)
    x = pd.DataFrame({"a": rng.uniform(0, 1, 300)})
    s = pd.Series(np.exp(-((x["a"] - 0.3) ** 2) / 0.02), index=x.index)
    spike = int(x["a"].sub(0.9).abs().idxmin())
    s[spike] = 5.0  # isolated lucky spike
    best = plateau_select(x, s, k=15)
    assert abs(x.loc[best, "a"] - 0.3) < 0.1


def test_monte_carlo_outputs():
    mc = monte_carlo_trades([1.5, -1, -1, 2, -1, 0.5] * 20, 0.01, n_paths=500)
    assert 0 < mc["mdd_p50"] <= mc["mdd_p95"] <= mc["mdd_p99"] < 1


def test_sub_step_rung_advances_without_zero_lot_order():
    cfg = LifecycleConfig.weighted_ladder(6, 0.5)
    t = ManagedTrade(1, 100.0, 0.01, 1.0, 1.0, 0.5, cfg, vol_step=0.01)
    fills = t.on_bar(100, 101.2, 99.8, 101.1)
    assert all(f.lots > 0 for f in fills) and t.tp_idx >= 1 and t.trailing
    fills = t.on_tick(101.0)
    assert all(f.lots > 0 for f in fills)
