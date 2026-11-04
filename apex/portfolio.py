"""Portfolio layer: combine sleeves (symbol × alpha) into one risk-parity book and gate the
combined out-of-sample stream.

Each sleeve is walk-forwarded on its own config (fixed parameters by default, i.e. nothing fitted,
which is the honest setting for literature-standard rules). Its OOS daily returns are combined with
causal inverse-volatility weights (trailing `vol_lookback` days, previous-day information only), then
optionally scaled to a target annual volatility with a leverage cap — again causally.

Gates on the combined stream: pooled OOS profit factor and trade count, PSR, DSR deflated by the
total number of sleeve variants that were tried (`n_trials`, supplied honestly by the caller), and a
block-bootstrap 95th-percentile drawdown.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from . import config as C
from .backtest.metrics import daily_returns, deflated_sharpe, probabilistic_sharpe, sharpe, trade_stats
from .research import walk_forward

PORTFOLIO_GATES = {"profit_factor": 1.2, "psr": 0.95, "dsr": 0.90, "mc_mdd_p95": 0.25, "min_trades": 100}


@dataclass
class Sleeve:
    name: str
    returns: pd.Series
    trades: pd.DataFrame
    windows: List[Dict] = field(default_factory=list)
    net: Optional[pd.Series] = None      # daily net notional / sleeve equity (held into the day)
    gross: Optional[pd.Series] = None    # daily gross notional / sleeve equity


def financed(s: Sleeve, rf_daily: pd.Series, spread_ann: float) -> Sleeve:
    """Excess-return version of a sleeve: positions pay (net × risk-free) plus (gross × venue spread).
    Futures ≈ spread 0 (financing is in the price); CFDs ≈ 0.025 (broker benchmark ± ~2.5 %/yr).
    The book earns the risk-free rate once on its capital (combine(rf_daily=...))."""
    if s.net is None:
        raise ValueError(f"sleeve {s.name} has no exposure series")
    idx = s.returns.index
    rf = rf_daily.reindex(idx, method="ffill").fillna(0.0)
    net = s.net.reindex(idx).fillna(0.0)
    gross = s.gross.reindex(idx).fillna(0.0)
    r = s.returns - net * rf - gross * spread_ann / 252
    return Sleeve(s.name, r, s.trades, s.windows, s.net, s.gross)


def exposure_from_trades(trades: pd.DataFrame, index: pd.DatetimeIndex, equity: float):
    """Daily net/gross notional held into each day, from engine trades (entry notional / starting equity)."""
    net = pd.Series(0.0, index=index)
    gross = pd.Series(0.0, index=index)
    for t in trades.itertuples():
        held = (index > t.entry_time) & (index <= t.exit_time)
        notional = t.lots * t.entry_price / equity
        net[held] += t.side * notional
        gross[held] += abs(notional)
    return net, gross


def run_sleeve(cfg_path: str, alpha: str, n_trials: int = 1, log=print) -> Sleeve:
    cfg = C.load(cfg_path)
    df = C.data(cfg)
    wf_cfg = cfg.get("walk_forward", {})
    a_cfg = cfg["alphas"][alpha]
    wf = walk_forward(C.ALPHAS[alpha], df, C.spec(cfg), wf_cfg.get("train_months", 6), wf_cfg.get("test_months", 2),
                      n_trials, a_cfg.get("params"), C.risk(cfg), cfg.get("equity", 10_000), a_cfg.get("optimize"),
                      log=lambda *_: None)
    r = daily_returns(wf.oos_equity) if len(wf.oos_equity) else pd.Series(dtype=float)
    name = f"{cfg['symbol']}:{alpha}"
    log(f"  sleeve {name}: {len(wf.oos_trades)} OOS trades, {len(r)} days")
    td = wf.oos_trades.copy()
    if len(td):
        td["sleeve"] = name
    return Sleeve(name, r, td, wf.windows)


def risk_parity(returns: pd.DataFrame, vol_lookback: int = 90, min_obs: int = 30) -> pd.DataFrame:
    """Causal inverse-vol weights: weights for day t use returns up to t-1. Equal weight until enough history."""
    vol = returns.rolling(vol_lookback, min_periods=min_obs).std().shift(1)
    inv = 1.0 / vol.replace(0, np.nan)
    live = returns.notna()
    inv = inv.where(live)
    w = inv.div(inv.sum(axis=1), axis=0)
    eq = live.div(live.sum(axis=1).replace(0, np.nan), axis=0)
    no_vol = w.isna().all(axis=1)
    w.loc[no_vol] = eq.loc[no_vol]
    return w.fillna(0.0)


def vol_target(r: pd.Series, target_ann: float, periods: int = 365, lookback: int = 90, max_lev: float = 25.0) -> pd.Series:
    """Scale returns to a target annual vol using trailing realised vol (causal). `max_lev` caps the RISK
    scale relative to the as-traded book (sleeves risk 0.5 % of their own equity), not broker notional."""
    rv = r.rolling(lookback, min_periods=30).std().shift(1) * math.sqrt(periods)
    lev = (target_ann / rv).clip(upper=max_lev).fillna(1.0)
    return r * lev


def block_bootstrap_mdd(r: pd.Series, n_paths: int = 3000, block: int = 20, seed: int = 7) -> Dict[str, float]:
    x = r.dropna().to_numpy()
    if len(x) < block * 2:
        return {}
    rng = np.random.default_rng(seed)
    n = len(x)
    nb = int(math.ceil(n / block))
    starts = rng.integers(0, n - block, size=(n_paths, nb))
    paths = np.concatenate([x[s:s + block] for s in starts.ravel()]).reshape(n_paths, nb * block)[:, :n]
    eq = np.cumprod(1 + paths, axis=1)
    mdd = (1 - eq / np.maximum.accumulate(eq, axis=1)).max(axis=1)
    return {"mdd_p50": float(np.percentile(mdd, 50)), "mdd_p95": float(np.percentile(mdd, 95)),
            "p_loss": float((eq[:, -1] < 1).mean()), "final_p05": float(np.percentile(eq[:, -1], 5))}


def combine(sleeves: List[Sleeve], n_trials: int, target_vol: Optional[float] = None, periods: int = 365,
            var_sr: Optional[float] = None, rf_daily: Optional[pd.Series] = None) -> Dict:
    """`var_sr` is the cross-TRIAL variance of per-period Sharpe (variance across the strategy variants that
    were tried). When it is not supplied, the cross-SLEEVE variance is used instead, which is very
    conservative for a breadth book (markets are not trials) and is labelled as such in `dsr_method`.
    With `rf_daily`, sleeves are taken as excess returns (see `financed`) and the book earns cash once."""
    R = pd.concat({s.name: s.returns for s in sleeves}, axis=1).sort_index()
    w = risk_parity(R)
    rp = (w * R.fillna(0.0)).sum(axis=1)
    rp = rp[R.notna().any(axis=1)]
    if target_vol:
        rp = vol_target(rp, target_vol, periods)
    if rf_daily is not None:
        rp = rp + rf_daily.reindex(rp.index, method="ffill").fillna(0.0)
    tl = [s.trades for s in sleeves if len(s.trades)]
    st = trade_stats(pd.concat(tl, ignore_index=True)) if tl else {"trades": 0}
    sr_each = [sharpe(s.returns, 1) for s in sleeves if len(s.returns) > 10 and s.returns.std() > 0]
    eq = (1 + rp).cumprod()
    years = max((rp.index[-1] - rp.index[0]).days / 365.25, 1e-9) if len(rp) else 1.0
    rep = {
        "sleeves": [s.name for s in sleeves],
        "days": int(len(rp)),
        "corr": R.corr().round(2).to_dict(),
        "pooled_trades": st.get("trades", 0),
        "pooled_profit_factor": st.get("profit_factor", 0.0),
        "pooled_expectancy_r": st.get("expectancy_r", 0.0),
        "cagr": float(eq.iloc[-1] ** (1 / years) - 1) if len(eq) else 0.0,
        "ann_vol": float(rp.std() * math.sqrt(periods)),
        "sharpe": sharpe(rp, periods),
        "max_dd": float((1 - eq / eq.cummax()).max()) if len(eq) else 0.0,
        "psr": probabilistic_sharpe(rp),
        "dsr": deflated_sharpe(rp, max(n_trials, 1), var_sr if var_sr is not None
                               else (float(np.var(sr_each)) if len(sr_each) > 1 else 0.0)),
        "dsr_method": "cross_variant" if var_sr is not None else "cross_sleeve_conservative",
        "n_trials": n_trials,
        "target_vol": target_vol,
    }
    rep.update({f"mc_{k}": v for k, v in block_bootstrap_mdd(rp).items()})
    checks = {"profit_factor": rep["pooled_profit_factor"] > PORTFOLIO_GATES["profit_factor"],
              "psr": rep["psr"] > PORTFOLIO_GATES["psr"],
              "dsr": rep["dsr"] > PORTFOLIO_GATES["dsr"],
              "mc_mdd_p95": rep.get("mc_mdd_p95", 1.0) < PORTFOLIO_GATES["mc_mdd_p95"],
              "min_trades": rep["pooled_trades"] >= PORTFOLIO_GATES["min_trades"]}
    rep["gates"] = checks
    rep["go_live"] = bool(all(checks.values()))
    rep["_returns"] = rp
    return rep


def breadth_sleeves(alpha: str, params: Dict, etf_dir: str = "data/etf", crypto_dir: str = "data",
                    risk_pct: float = 0.005, equity: float = 1_000_000.0, start: Optional[str] = None,
                    log=print) -> List[Sleeve]:
    """Run one alpha with FIXED params across the pre-registered universe (see apex.universe)."""
    from pathlib import Path

    from .data.loaders import load_csv, resample
    from .features.context import build_context
    from .research import backtest_alpha
    from .risk.governor import RiskConfig
    from .universe import CRYPTO, ETF_UNIVERSE, market_spec

    # unit-contract markets: lot caps are meaningless here (max_lots=50 was capping ETF positions at 50 shares)
    rk = RiskConfig(risk_pct=risk_pct, max_lots=1e12, max_risk_pct=3 * risk_pct)
    out = []
    markets = {**{t: (Path(etf_dir) / f"{t}_D1.csv", c) for t, c in ETF_UNIVERSE.items()},
               **{t: (Path(crypto_dir) / f"{t}_H1.csv", c) for t, c in CRYPTO.items()}}
    for sym, (path, cls) in markets.items():
        if not path.exists():
            log(f"  skip {sym}: no data")
            continue
        df = load_csv(str(path))
        if cls == "crypto":
            df = resample(df, "1D")
        if start:
            df = df[df.index >= start]
        ctx = build_context(df)
        a = C.ALPHAS[alpha](params)
        res = backtest_alpha(a, df, ctx, market_spec(sym, cls, float(df["close"].median())), rk, equity)
        td = res.trades_df()
        if len(td):
            td["sleeve"] = sym
            td["asset_class"] = cls
        r = daily_returns(res.equity)
        st = trade_stats(td) if len(td) else {}
        log(f"  {sym:8s} {cls:7s} trades={st.get('trades', 0):4d} pf={st.get('profit_factor', 0):5.2f} "
            f"exp_r={st.get('expectancy_r', 0):+.3f} sharpe={sharpe(r, 252):+.2f}")
        net, gross = exposure_from_trades(td, r.index, equity) if len(td) else (r * 0, r * 0)
        out.append(Sleeve(sym, r, td, net=net, gross=gross))
    return out
