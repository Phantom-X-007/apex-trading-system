"""Research orchestration: optimisation, walk-forward, overfitting gates."""
from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Type

import numpy as np
import pandas as pd

from .alpha.base import Alpha
from .backtest.engine import BacktestResult, run_backtest
from .backtest.metrics import daily_returns, summarize, trade_stats, deflated_sharpe, sharpe, probabilistic_sharpe
from .core.types import SymbolSpec
from .ensemble.arbiter import single
from .features.context import build_context
from .risk.governor import RiskConfig
from .validation.overfit import monte_carlo_trades, pbo_cscv, plateau_select

GATES = {"wf_profit_factor": 1.2, "wf_efficiency": 0.4, "psr": 0.95, "dsr": 0.90, "pbo": 0.30, "mc_mdd_p95": 0.25, "min_trades": 100}


def sqn_score(res: BacktestResult, min_trades: int = 30) -> float:
    """System-quality score: mean(R)/std(R)·√min(n,100), penalised by drawdown. Robust to sizing."""
    if len(res.trades) < min_trades:
        return -np.inf
    r = np.array([t.r_multiple for t in res.trades])
    if not np.isfinite(r).all() or r.std() == 0:
        return -np.inf
    eq = res.equity
    if (eq.empty or not np.isfinite(eq.to_numpy()).all() or (eq <= 0).any()
            or not math.isfinite(res.initial_equity) or res.initial_equity <= 0):
        return -np.inf
    mdd = float((1 - eq / eq.cummax().clip(lower=res.initial_equity)).max())
    raw = float(r.mean() / r.std() * math.sqrt(min(len(r), 100)))
    penalty = 1 - min(mdd, 0.9)
    # Multiplication would reward drawdown when raw is negative (closer to zero).
    return raw * penalty if raw >= 0 else raw / penalty


def backtest_alpha(alpha: Alpha, df: pd.DataFrame, ctx: pd.DataFrame, spec: SymbolSpec, risk: RiskConfig | None = None,
                   equity: float = 10_000.0, meta_prob: Optional[pd.Series] = None) -> BacktestResult:
    sig = single(alpha, df, ctx)
    return run_backtest(df, sig, {alpha.name: alpha.lifecycle}, spec, risk, equity, meta_prob, ctx)


def sample_params(space: Dict[str, tuple], rng: np.random.Generator) -> Dict:
    out = {}
    for k, (lo, hi, kind) in space.items():
        out[k] = int(rng.integers(lo, hi + 1)) if kind == "int" else float(rng.uniform(lo, hi))
    return out


@dataclass
class OptResult:
    table: pd.DataFrame
    best_params: Dict
    returns: pd.DataFrame          # daily returns per trial (for PBO / DSR)
    n_trials: int


def optimize(alpha_cls: Type[Alpha], df: pd.DataFrame, ctx: pd.DataFrame, spec: SymbolSpec, n_trials: int = 60,
             base_params: Dict | None = None, risk: RiskConfig | None = None, seed: int = 11,
             space_keys: Optional[List[str]] = None, score: Callable = sqn_score, include_base: bool = True) -> OptResult:
    if isinstance(n_trials, bool) or not isinstance(n_trials, (int, np.integer)) or n_trials <= 0:
        raise ValueError("n_trials must be a positive integer")
    rng = np.random.default_rng(seed)
    proto = alpha_cls(base_params)
    space = proto.search_space()
    if space_keys:
        space = {k: v for k, v in space.items() if k in space_keys}
    rows, rets = [], {}
    for i in range(n_trials):
        p = {**(base_params or {}), **({} if (include_base and i == 0) else sample_params(space, rng))}
        a = alpha_cls(p)
        res = backtest_alpha(a, df, ctx, spec, risk)
        st = trade_stats(res.trades_df())
        rows.append({"trial": i, "score": score(res), **{k: p.get(k, proto.params.get(k)) for k in space},
                     "trades": st.get("trades", 0), "pf": st.get("profit_factor", 0), "exp_r": st.get("expectancy_r", 0)})
        rets[i] = daily_returns(res.equity)
    table = pd.DataFrame(rows).set_index("trial")
    finite = table[np.isfinite(table["score"])]
    if len(finite) >= 5:
        best = plateau_select(finite[list(space)], finite["score"], k=max(3, len(finite) // 10))
    elif len(finite):
        best = int(finite["score"].idxmax())
    else:
        raise ValueError(f"no valid candidate among {n_trials} trials; no strategy selected")
    best_params = {**(base_params or {}), **{k: table.loc[best, k] for k in space}}
    for k, (_, _, kind) in space.items():
        if kind == "int":
            best_params[k] = int(best_params[k])
    return OptResult(table, best_params, pd.DataFrame(rets).fillna(0.0), n_trials)


@dataclass
class WalkForwardResult:
    windows: List[Dict] = field(default_factory=list)
    oos_trades: pd.DataFrame = field(default_factory=pd.DataFrame)
    oos_equity: pd.Series = field(default_factory=pd.Series)
    trial_returns: List[pd.DataFrame] = field(default_factory=list)


def walk_forward(alpha_cls: Type[Alpha], df: pd.DataFrame, spec: SymbolSpec, train_months: int = 6, test_months: int = 2,
                 n_trials: int = 40, base_params: Dict | None = None, risk: RiskConfig | None = None,
                 equity: float = 10_000.0, space_keys: Optional[List[str]] = None, warmup_bars: int = 2500,
                 log: Callable = print) -> WalkForwardResult:
    """Rolling WFO. Each window optimises on train with plateau selection, then trades the next
    test window untouched. OOS equity compounds across windows."""
    ctx_full = build_context(df)
    out = WalkForwardResult()
    start = df.index[0] + pd.DateOffset(months=train_months)
    cur_eq = equity
    eq_parts, trade_parts = [], []
    while start < df.index[-1]:
        tr0 = start - pd.DateOffset(months=train_months)
        te1 = min(start + pd.DateOffset(months=test_months), df.index[-1])
        tr_mask = (df.index >= tr0) & (df.index < start)
        opt = optimize(alpha_cls, df[tr_mask], ctx_full[tr_mask], spec, n_trials, base_params, risk, space_keys=space_keys)
        a = alpha_cls(opt.best_params)
        # test slice with warm-up history so indicators are primed, trades only inside the test window
        lo = max(0, df.index.searchsorted(start) - warmup_bars)
        hi = df.index.searchsorted(te1)
        sl = df.iloc[lo:hi]
        sig = single(a, sl, ctx_full.iloc[lo:hi])
        sig.loc[sig.index < start, "side"] = 0
        res = run_backtest(sl, sig, {a.name: a.lifecycle}, spec, risk, cur_eq, None, ctx_full.iloc[lo:hi])
        eqs = res.equity[res.equity.index >= start]
        is_res = backtest_alpha(a, df[tr_mask], ctx_full[tr_mask], spec, risk, equity)
        is_st, oos_st = summarize(is_res), summarize(res)
        years_is = max((df.index[tr_mask][-1] - df.index[tr_mask][0]).days / 365.25, 1e-9)
        years_oos = max((te1 - start).days / 365.25, 1e-9)
        w = {"train": f"{tr0.date()}..{start.date()}", "test": f"{start.date()}..{te1.date()}",
             "is_ret_ann": is_st["return_pct"] / years_is, "oos_ret_ann": (eqs.iloc[-1] / cur_eq - 1) / years_oos if len(eqs) else 0,
             "oos_trades": oos_st.get("trades", 0), "oos_pf": oos_st.get("profit_factor", 0),
             "params": {k: (round(v, 3) if isinstance(v, float) else v) for k, v in opt.best_params.items()
                        if not space_keys or k in space_keys}}
        out.windows.append(w)
        out.trial_returns.append(opt.returns)
        log(f"  WF {w['test']}: trades={w['oos_trades']} pf={w['oos_pf']:.2f} oos_ann={w['oos_ret_ann']:.1%} is_ann={w['is_ret_ann']:.1%}")
        if len(eqs):
            eq_parts.append(eqs)
            cur_eq = float(eqs.iloc[-1])
        td = res.trades_df()
        if len(td):
            trade_parts.append(td)
        start = te1
        if te1 >= df.index[-1]:
            break
    out.oos_equity = pd.concat(eq_parts) if eq_parts else pd.Series(dtype=float)
    out.oos_trades = pd.concat(trade_parts, ignore_index=True) if trade_parts else pd.DataFrame()
    return out


def gate_report(wf: WalkForwardResult, risk_pct: float, periods: int = 252, n_candidates: int = 4) -> Dict:
    """Score a walk-forward run against the go-live gates."""
    rep: Dict = {}
    td = wf.oos_trades
    st = trade_stats(td) if len(td) else {"trades": 0}
    rep.update({f"oos_{k}": v for k, v in st.items()})
    is_ann = np.mean([w["is_ret_ann"] for w in wf.windows]) if wf.windows else 0
    oos_ann = np.mean([w["oos_ret_ann"] for w in wf.windows]) if wf.windows else 0
    rep["wf_efficiency"] = float(oos_ann / is_ann) if is_ann > 0 else float("nan")
    if len(wf.oos_equity) > 2:
        r = daily_returns(wf.oos_equity)
        # OOS returns were not selected from the IS trials, so deflate only by the number of strategy
        # candidates competing for this OOS slot; cross-trial SR variance is taken from the trials (conservative).
        all_sr = [sharpe(m[c], 1) for m in wf.trial_returns for c in m.columns if m[c].std() > 0]
        rep["oos_sharpe"] = sharpe(r, periods)
        rep["oos_max_dd"] = float((1 - wf.oos_equity / wf.oos_equity.cummax()).max())
        rep["psr"] = probabilistic_sharpe(r)
        rep["dsr"] = deflated_sharpe(r, n_candidates, float(np.var(all_sr)) if all_sr else 0.0)
        rep["n_candidates"] = n_candidates
    pbos = []
    for m in wf.trial_returns:
        if m.shape[1] >= 4 and m.shape[0] >= 32:
            pbos.append(pbo_cscv(m.to_numpy(), n_splits=8)["pbo"])
    rep["pbo"] = float(np.mean(pbos)) if pbos else float("nan")
    if len(td):
        mc = monte_carlo_trades(td["r_multiple"].to_numpy(), risk_pct)
        rep.update({f"mc_{k}": v for k, v in mc.items()})
    checks = {
        "wf_profit_factor": rep.get("oos_profit_factor", 0) > GATES["wf_profit_factor"],
        "wf_efficiency": rep.get("wf_efficiency", 0) > GATES["wf_efficiency"],
        "psr": rep.get("psr", 0) > GATES["psr"],
        "dsr": rep.get("dsr", 0) > GATES["dsr"],
        "pbo": rep.get("pbo", 1) < GATES["pbo"],
        "mc_mdd_p95": rep.get("mc_mdd_p95", 1) < GATES["mc_mdd_p95"],
        "min_trades": rep.get("oos_trades", 0) >= GATES["min_trades"],
    }
    rep["gates"] = checks
    rep["go_live"] = bool(all(checks.values()))
    return rep
