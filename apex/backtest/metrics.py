"""Performance statistics, including the overfitting-aware ones.

PSR / DSR : Bailey & López de Prado (2012, 2014). DSR deflates the Sharpe threshold by the
            expected maximum Sharpe across N trials, so a strategy picked from many is judged
            against luck, not zero.
"""
from __future__ import annotations

import math
from typing import Dict, Optional

import numpy as np
import pandas as pd
from scipy import stats

EULER_GAMMA = 0.5772156649015329


def daily_returns(equity: pd.Series) -> pd.Series:
    d = equity.resample("1D").last().dropna()
    return d.pct_change().dropna()


def max_drawdown(equity: pd.Series) -> float:
    peak = equity.cummax()
    return float((1 - equity / peak).max()) if len(equity) else 0.0


def sharpe(r: pd.Series, periods: int = 252) -> float:
    s = r.std(ddof=1)
    return float(r.mean() / s * math.sqrt(periods)) if s and s > 0 else 0.0


def sortino(r: pd.Series, periods: int = 252) -> float:
    dn = r[r < 0]
    dd = math.sqrt((dn ** 2).sum() / max(len(r), 1))
    return float(r.mean() / dd * math.sqrt(periods)) if dd > 0 else 0.0


def ulcer_index(equity: pd.Series) -> float:
    dd = (1 - equity / equity.cummax()) * 100
    return float(math.sqrt((dd ** 2).mean())) if len(dd) else 0.0


def probabilistic_sharpe(r: pd.Series, sr_benchmark: float = 0.0) -> float:
    """P(true per-period SR > benchmark) given skew/kurtosis of the sample (non-annualised SR)."""
    n = len(r)
    if n < 10 or r.std() == 0:
        return 0.0
    sr = r.mean() / r.std(ddof=1)
    g3 = stats.skew(r)
    g4 = stats.kurtosis(r, fisher=False)
    denom = math.sqrt(max(1 - g3 * sr + (g4 - 1) / 4 * sr ** 2, 1e-12))
    return float(stats.norm.cdf((sr - sr_benchmark) * math.sqrt(n - 1) / denom))


def expected_max_sharpe(n_trials: int, var_sr: float) -> float:
    """E[max SR] across n independent trials with cross-trial SR variance var_sr (per-period units)."""
    if n_trials <= 1:
        return 0.0
    z1 = stats.norm.ppf(1 - 1.0 / n_trials)
    z2 = stats.norm.ppf(1 - 1.0 / (n_trials * math.e))
    return math.sqrt(max(var_sr, 0.0)) * ((1 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)


def deflated_sharpe(r: pd.Series, n_trials: int, var_sr_trials: float) -> float:
    return probabilistic_sharpe(r, expected_max_sharpe(n_trials, var_sr_trials))


def trade_stats(trades: pd.DataFrame) -> Dict[str, float]:
    if trades is None or len(trades) == 0:
        return {"trades": 0}
    p = trades["pnl"]
    w, l = p[p > 0], p[p <= 0]
    streak = mx = 0
    for v in p:
        streak = streak + 1 if v <= 0 else 0
        mx = max(mx, streak)
    return {
        "trades": int(len(p)),
        "win_rate": float(len(w) / len(p)),
        "profit_factor": float(w.sum() / abs(l.sum())) if l.sum() != 0 else float("inf"),
        "expectancy_r": float(trades["r_multiple"].mean()),
        "avg_win_r": float(trades.loc[p > 0, "r_multiple"].mean()) if len(w) else 0.0,
        "avg_loss_r": float(trades.loc[p <= 0, "r_multiple"].mean()) if len(l) else 0.0,
        "max_consec_losses": int(mx),
        "avg_bars_held": float(trades["bars_held"].mean()),
        "avg_mfe_r": float(trades["mfe_r"].mean()),
        "avg_mae_r": float(trades["mae_r"].mean()),
    }


def summarize(result, periods: int = 252, n_trials: int = 1, var_sr_trials: float = 0.0) -> Dict[str, float]:
    eq = result.equity
    r = daily_returns(eq)
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1e-9)
    final = float(eq.iloc[-1])
    mdd = max_drawdown(eq)
    cagr = (final / result.initial_equity) ** (1 / years) - 1 if final > 0 else -1.0
    td = result.trades_df()
    out = {
        "start": str(eq.index[0]), "end": str(eq.index[-1]), "final_equity": final,
        "net_profit": final - result.initial_equity, "return_pct": final / result.initial_equity - 1,
        "cagr": cagr, "max_dd": mdd, "calmar": cagr / mdd if mdd > 0 else 0.0,
        "sharpe": sharpe(r, periods), "sortino": sortino(r, periods), "ulcer": ulcer_index(eq),
        "psr": probabilistic_sharpe(r),
        "recovery_factor": (final - result.initial_equity) / (mdd * eq.cummax().max()) if mdd > 0 else 0.0,
    }
    if n_trials > 1:
        out["dsr"] = deflated_sharpe(r, n_trials, var_sr_trials)
    out.update(trade_stats(td))
    if len(td):
        out["exposure"] = float(td["bars_held"].sum() / len(eq))
    out["rejections"] = dict(result.rejections)
    return out
