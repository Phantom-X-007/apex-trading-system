"""Statistics and tables for gold_sar (registration: "Pass bar", report tables). Pure functions of trades and day lists.

Daily P&L is the net P&L of trades by their exit UTC day, on every day the source quoted (a day with ticks and no trade is a zero, a day without ticks is
not a day). Sharpe annualises by sqrt(252) for weekday-only books and sqrt(365) for 24/7 ones. Drawdown is in dollars on the cumulative daily P&L and as a
share of the cell's allocated capital ($10,000).
"""
from __future__ import annotations

import math
from typing import Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

from .engine import DAY_MS

CAPITAL = 10_000.0
SESSION_BUCKETS = [("asia", 22, 7), ("london", 7, 12), ("overlap", 12, 16), ("new_york", 16, 21), ("rollover", 21, 22)]


def trading_days(t_ms: np.ndarray, weekdays_only: bool = False) -> np.ndarray:
    """UTC day numbers (ms since epoch // 86400000) on which the source quoted."""
    d = np.unique(np.asarray(t_ms, np.int64) // DAY_MS)
    if weekdays_only:
        d = d[(d + 3) % 7 < 5]
    return d


def daily_pnl(trades: pd.DataFrame, days: np.ndarray, col: str = "pnl") -> pd.Series:
    s = pd.Series(0.0, index=pd.Index(days, name="day"))
    if len(trades):
        g = trades.groupby(trades["t1"].to_numpy(np.int64) // DAY_MS)[col].sum()
        g = g[g.index.isin(days)]
        s.loc[g.index] += g.to_numpy()
        # a trade closed on a day outside the list (e.g. a Saturday close in a weekday book) is folded into the next listed day
        rest = trades[~np.isin(trades["t1"].to_numpy(np.int64) // DAY_MS, days)]
        if len(rest):
            idx = np.searchsorted(days, rest["t1"].to_numpy(np.int64) // DAY_MS)
            idx = np.clip(idx, 0, len(days) - 1)
            np.add.at(s.values, idx, rest[col].to_numpy())
    return s


def sharpe(daily: pd.Series, ann: float) -> float:
    x = daily.to_numpy(float)
    if len(x) < 5 or x.std(ddof=1) == 0:
        return 0.0
    return float(x.mean() / x.std(ddof=1) * math.sqrt(ann))


def max_drawdown(daily: pd.Series) -> float:
    c = daily.cumsum().to_numpy(float)
    if not len(c):
        return 0.0
    peak = np.maximum.accumulate(np.concatenate([[0.0], c]))[1:]
    return float((peak - c).max())


def top_days(daily: pd.Series, k: int = 10) -> Dict[str, float]:
    tot = float(daily.sum())
    top = float(daily.sort_values(ascending=False).head(k).sum())
    return {"total": tot, "top10": top, "top10_share": (top / tot) if tot > 0 else float("nan"), "total_minus_top10": tot - top}


def trade_summary(tr: pd.DataFrame, session_hours: float) -> Dict[str, float]:
    """Win rate, average win and loss, payoff, flips an hour, costs against gross, stop slippage."""
    n = len(tr)
    if n == 0:
        return {"trades": 0}
    pnl = tr["pnl"].to_numpy(float)
    win = pnl[pnl > 0]
    loss = pnl[pnl <= 0]
    gross_mid = float(tr["pnl_mid"].sum())                 # mid to mid: before spread, slippage and fees
    spread_slip = float((tr["pnl_mid"] - tr["pnl_gross_px"]).sum())
    fees = float(tr["fees"].sum())
    is_stop_in = tr["kind0"].to_numpy() == 0
    slip_in = (tr["side"] * (tr["px0"] - tr["trig0"]))[is_stop_in & np.isfinite(tr["trig0"])]
    is_sl = tr["reason"].isin([1.0, 3.0]).to_numpy()
    slip_out = (tr["side"] * (tr["trig1"] - tr["px1"]))[is_sl & np.isfinite(tr["trig1"])]
    reversals = int(((tr["kind0"] == 0) & (tr["t0"].isin(tr["t1"]))).sum())
    return {
        "trades": n,
        "net": float(pnl.sum()),
        "gross_mid": gross_mid,
        "spread_slip_cost": spread_slip,
        "fees": fees,
        "cost_share_of_gross": (spread_slip + fees) / abs(gross_mid) if gross_mid else float("nan"),
        "win_rate": len(win) / n,
        "avg_win": float(win.mean()) if len(win) else 0.0,
        "avg_loss": float(loss.mean()) if len(loss) else 0.0,
        "payoff": float(win.mean() / -loss.mean()) if len(win) and len(loss) and loss.mean() < 0 else float("nan"),
        "flips_per_hour": reversals / session_hours if session_hours > 0 else float("nan"),
        "trades_per_hour": n / session_hours if session_hours > 0 else float("nan"),
        "median_hold_s": float(np.median(tr["hold_ms"]) / 1000.0),
        "stop_slip_entry_mean": float(slip_in.mean()) if len(slip_in) else 0.0,
        "stop_slip_exit_mean": float(slip_out.mean()) if len(slip_out) else 0.0,
        "stop_slip_exit_p95": float(np.percentile(slip_out, 95)) if len(slip_out) else 0.0,
        "spread_entry_median": float(np.median(tr["spr0"])),
        "guard_closes": int((tr["reason"] == 3.0).sum()),
    }


def session_of_hour(h: np.ndarray) -> np.ndarray:
    out = np.empty(len(h), dtype=object)
    for name, a, b in SESSION_BUCKETS:
        m = ((h >= a) & (h < b)) if a < b else ((h >= a) | (h < b))
        out[m] = name
    return out


def by_session(tr: pd.DataFrame) -> pd.DataFrame:
    if not len(tr):
        return pd.DataFrame()
    h = ((tr["t0"].to_numpy(np.int64) % DAY_MS) // 3_600_000)
    g = tr.assign(session=session_of_hour(h)).groupby("session")
    return _group_table(g)


def by_month(tr: pd.DataFrame) -> pd.DataFrame:
    if not len(tr):
        return pd.DataFrame()
    m = pd.to_datetime(tr["t1"], unit="ms").dt.strftime("%Y-%m")
    return _group_table(tr.assign(month=m.to_numpy()).groupby("month"))


def _group_table(g) -> pd.DataFrame:
    def f(x):
        w = x["pnl"] > 0
        lw = x.loc[w, "pnl"]
        ll = x.loc[~w, "pnl"]
        return pd.Series({"trades": len(x), "net": x["pnl"].sum(), "gross_mid": x["pnl_mid"].sum(),
                          "costs": (x["pnl_mid"] - x["pnl_gross_px"]).sum() + x["fees"].sum(), "win_rate": w.mean(),
                          "avg_win": lw.mean() if len(lw) else 0.0, "avg_loss": ll.mean() if len(ll) else 0.0,
                          "payoff": (lw.mean() / -ll.mean()) if len(lw) and len(ll) and ll.mean() < 0 else np.nan})
    return g.apply(f, include_groups=False)


def session_hours(t_ms: np.ndarray, sessions: str, start_min: int = 420, end_min: int = 1200) -> float:
    """Hours of quoting time the rule could trade: minutes with at least one tick, inside the session for london_ny."""
    m = np.unique(np.asarray(t_ms, np.int64) // 60000)
    if sessions == "london_ny":
        day = m // 1440
        mod = m % 1440
        m = m[((day + 3) % 7 < 5) & (mod >= start_min) & (mod < end_min)]
    return len(m) / 60.0


def dsr(daily: pd.Series, n_trials: int, var_sr: float) -> float:
    from apex.backtest.metrics import deflated_sharpe
    r = daily / CAPITAL
    if len(r) < 10 or r.std() == 0:
        return 0.0
    return float(deflated_sharpe(r, n_trials, var_sr))
