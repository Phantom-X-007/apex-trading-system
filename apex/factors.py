"""Weight-based multi-asset sleeves that sit beside the trend book.

PRE-REGISTERED 2026-10-31, before any of these was run on the data. One parameter set each, taken from
the published literature, so each sleeve counts as exactly one trial (the book DSR adds them to the 41
trend trials). Universe = apex.universe (28 ETFs + BTC/ETH), costs = COST_BPS Ã— turnover.

  xs_mom     Cross-sectional momentum (Asness-Moskowitz-Pedersen 2013): 12-1 month return, ranked across
             the universe, long the top / short the bottom (rank-weighted, inverse-vol), monthly rebalance.
  value      "Value everywhere" proxy (AMP 2013): minus the log return from 60 to 12 months ago,
             ranked like xs_mom, monthly rebalance. Needs 5 years of history per market.
  reversal   Short-term reversal: minus the 5-day vol-normalised return, ranked, weekly rebalance (Friday).
  risk_prem  Long-only inverse-vol risk-premia book (equity, rates, credit, metals, reits â€” the classes with
             a documented long-run premium; energy/agri ETFs carry futures roll drag, FX has no premium).
             Daily target, rebalanced monthly. This is beta, not alpha; it is here because it is the
             standard partner of trend (trend pays in the crises that hurt it).
  tom        Turn-of-the-month (Lakonishok-Smidt 1988, McConnell-Xu 2008): long equity-class markets from the
             close of the second-to-last trading day of the month to the close of the 3rd trading day.

Mechanics (all causal): weights are decided on day t's close and earn day t+1's close-to-close return.
Turnover |w_t - w_{t-1}| pays the market's cost in bps. Gross exposure is normalised to RISK_UNIT (1 %) of
summed daily inverse-vol risk; the book layer scales sleeves to each other with causal risk parity.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Dict, Optional

import numpy as np
import pandas as pd

from .portfolio import Sleeve
from .universe import COST_BPS, CRYPTO, ETF_UNIVERSE

RISK_UNIT = 0.01   # summed |w|·daily vol; diversified sleeve vol is lower
PREMIUM_CLASSES = {"equity", "rates", "credit", "metals", "reits"}


def load_panel(etf_dir: str = "data/etf", crypto_dir: str = "data", start: Optional[str] = None):
    """Daily close panel (business-day calendar of the ETFs; crypto sampled at the same dates) and classes."""
    from .data.loaders import load_csv, resample

    closes, classes = {}, {}
    for t, c in ETF_UNIVERSE.items():
        p = Path(etf_dir) / f"{t}_D1.csv"
        if p.exists():
            closes[t], classes[t] = load_csv(str(p))["close"], c
    for t, c in CRYPTO.items():
        p = Path(crypto_dir) / f"{t}_H1.csv"
        if p.exists():
            closes[t], classes[t] = resample(load_csv(str(p)), "1D")["close"], c
    P = pd.concat(closes, axis=1).sort_index()
    cal = P[[t for t in P if classes[t] != "crypto"]].dropna(how="all").index
    P = P.reindex(cal.union(P.index)).ffill(limit=3).reindex(cal)   # crypto sampled on ETF dates
    if start:
        P = P[P.index >= start]
    return P, pd.Series(classes)


def _rank_weights(sig: pd.DataFrame, vol: pd.DataFrame) -> pd.DataFrame:
    """Cross-sectional ranks centred on zero, divided by vol, scaled to unit gross inverse-vol risk."""
    rk = sig.rank(axis=1, pct=True)
    z = rk.sub(rk.mean(axis=1), axis=0)
    w = z / vol
    return w.div((w.abs() * vol).sum(axis=1).replace(0, np.nan), axis=0)


def _hold(w: pd.DataFrame, rebalance: pd.Series) -> pd.DataFrame:
    """Keep weights only on rebalance days and carry them forward."""
    return w.where(rebalance, np.nan).ffill()


def _month_end(idx: pd.DatetimeIndex) -> pd.Series:
    s = pd.Series(idx, index=idx)
    return s.groupby(idx.to_period("M")).transform("max").eq(s)


def xs_mom(P, cls, vol):
    sig = np.log(P.shift(21)) - np.log(P.shift(252))
    return _hold(_rank_weights(sig, vol), _month_end(P.index))


def value(P, cls, vol):
    sig = -(np.log(P.shift(252)) - np.log(P.shift(1260)))
    return _hold(_rank_weights(sig, vol), _month_end(P.index))


def reversal(P, cls, vol):
    r5 = np.log(P).diff(5)
    sig = -(r5 / (vol * np.sqrt(5)))
    fri = pd.Series(P.index.dayofweek == 4, index=P.index)
    return _hold(_rank_weights(sig, vol), fri)


def risk_prem(P, cls, vol):
    keep = [t for t in P if cls[t] in PREMIUM_CLASSES]
    w = (1.0 / vol[keep]).where(P[keep].notna())
    w = w.div(w.sum(axis=1), axis=0)
    w = w.div((w * vol[keep]).sum(axis=1).replace(0, np.nan), axis=0)
    return _hold(w.reindex(columns=P.columns), _month_end(P.index))


def tom(P, cls, vol):
    keep = [t for t in P if cls[t] == "equity"]
    idx = P.index
    per = idx.to_period("M")
    s = pd.Series(np.arange(len(idx)), index=idx)
    pos_from_end = s.groupby(per).transform("max") - s          # 0 = last trading day of month
    pos_from_start = s - s.groupby(per).transform("min")        # 0 = first trading day
    # held from close of day -2 through close of day +3: weight on day t earns t+1, so on days -2, -1, 0, 1, 2
    on = (pos_from_end <= 1) | (pos_from_start <= 1)
    w = (1.0 / vol[keep]).where(P[keep].notna())
    w = w.div((w * vol[keep]).sum(axis=1).replace(0, np.nan), axis=0)
    return w.where(on, 0.0).reindex(columns=P.columns)


# Trial accounting for the multi-sleeve book (MASTER_PLAN §2): 6 clusters = the trend family (41 correlated
# variants) + the 5 sleeves above; variance of their per-day Sharpe ratios.
BOOK_TRIALS = 6
BOOK_VAR_SR = 0.0008019543379781862
# annual financing spread over the risk-free rate paid on gross notional, by venue
VENUE_SPREAD = {"futures": 0.0, "ibkr_margin": 0.01, "cfd": 0.025}

SLEEVES: Dict[str, Callable] = {"xs_mom": xs_mom, "value": value, "reversal": reversal,
                                "risk_prem": risk_prem, "tom": tom}


def run_weights(name: str, W: pd.DataFrame, P: pd.DataFrame, cls: pd.Series) -> Sleeve:
    """Causal P&L: weights at t's close earn t+1's return; turnover pays per-market cost."""
    R = P.pct_change(fill_method=None)
    W = W.reindex_like(P).fillna(0.0) * RISK_UNIT
    W = W.where(P.notna(), 0.0)
    gross = (W.shift(1) * R.fillna(0.0)).sum(axis=1)
    cost = (W.diff().abs() * pd.Series({t: COST_BPS[cls[t]] * 1e-4 for t in P})).sum(axis=1)
    active = W.abs().sum(axis=1).shift(1).fillna(0) > 0
    r = (gross - cost)[active.idxmax():] if active.any() else gross.iloc[:0]
    # pseudo-trades for the pooled stats: one row per market per calendar month it was held
    pnl = (W.shift(1) * R.fillna(0.0)).groupby(P.index.to_period("M")).sum()
    pnl = pnl.stack()
    pnl = pnl[pnl != 0]
    unit = pnl.abs().mean() or 1.0
    trades = pd.DataFrame({"r_multiple": (pnl / unit).to_numpy(), "pnl": pnl.to_numpy(), "bars_held": 21,
                           "mfe_r": np.nan, "mae_r": np.nan, "sleeve": name})
    held = W.shift(1).loc[r.index]
    return Sleeve(name, r, trades, net=held.sum(axis=1), gross=held.abs().sum(axis=1))


def factor_sleeves(names=None, start: Optional[str] = None, vol_n: int = 60, log=print):
    P, cls = load_panel(start=start)
    vol = np.log(P).diff().rolling(vol_n, min_periods=vol_n // 2).std()
    out = []
    for n in names or SLEEVES:
        sl = run_weights(n, SLEEVES[n](P, cls, vol), P, cls)
        log(f"  {n:10s} days={len(sl.returns)} sharpe={sl.returns.mean() / sl.returns.std() * np.sqrt(252):+.2f}")
        out.append(sl)
    return out
