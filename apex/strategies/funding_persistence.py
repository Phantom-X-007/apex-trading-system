"""Strategy 1: Funding Information Ratio (FIR) Beta-Neutral Carry (`funding_persistence`).

Mathematical Specification
--------------------------
Clock & Causality:
  - Daily bars labelled by UTC bar open `t` (00:00 UTC); bar closes at `t + 1d`.
  - Decisions made at bar `t`'s close (00:00 UTC of `t + 1d`) using ONLY funding and closes
    through bar `t` (`F.loc[:t]`, `P.loc[:t]`, `V.loc[:t]`). Positions earn bar `t + 1`'s
    return and funding (`w.shift(1)`).
  - Live parity: same-day funding read from Hyperliquid `predictedFundings` (`BinPerp`),
    eliminating the 1-day Binance archive lag that broke `cap_study` (HL_EDGE 119).

Signal (Funding Persistence / FIR):
  For coin `i` at close `t`:
    mu_{i,t}   = mean(F_{i, t-W+1..t})                 [W = 7 days, min_periods = 5]
    sd_{i,t}   = std(F_{i, t-W+1..t}) + eps_f          [eps_f = 5e-5 / day]
    cons_{i,t} = |mean(sign(F_{i, t-W+1..t}))|         in [0, 1] (penalises 1-day squeeze spikes)
    FIR_{i,t}  = (mu_{i,t} / sd_{i,t}) * cons_{i,t}

Universe & Portfolio Construction:
  - Eligible coins at close `t`: top `top_n` (50) by trailing 30-day mean USD volume,
    with 30-day mean volume >= `vol_floor_usd` ($500,000), finite close, and >= 10 days of returns.
  - Cross-sectional selection:
      * Short top third of FIR (highest persistent positive funding -> collect funding + crowding fade).
      * Long bottom third of FIR (lowest/negative funding).
      * Wait: raw direction is `-sign` of FIR! (Positive funding => short collects funding.)
  - Sizing: inverse 30-day realized log-return volatility `1 / dvol_{i,t}`, scaled to
    `target_risk` (default 1.0x gross before leverage), clipped to `max_coin` (default 0.05
    matching mainnet pilot's 5% per-coin cap!).
  - Causal BTC-Beta Neutralization:
      * Estimate rolling 30-day beta `beta_{i,t} = Cov(r_i, r_BTC) / Var(r_BTC)` using ONLY returns <= `t`.
      * Residual portfolio beta `B_t = sum_i w_{i,t} * beta_{i,t}` is neutralized by adjusting
        the BTC leg `-B_t` (bounded by `max_btc_hedge`) and then enforcing net dollar & alt caps
        via `apex.risk_guardrails.enforce_carry_net_caps`.
  - 7-Tranche Weekday Glide:
      * Daily 1/7th tranche smoothing `w_glide = mean_{d=0..6} ffill(w on weekday d)` eliminates
        single-weekday timing luck (HL_EDGE 132 lesson) and cuts turnover.

Cost & Friction Model:
  - Perp taker fee: 4.5 bp per side (`PERP_TAKER_BP`).
  - Slippage: 2.0 bp on top-10 trailing volume coins, 6.0 bp on all others (`SLIP_LARGE_BP`, `SLIP_SMALL_BP`).
  - Funding: hourly-summed daily funding `F`; a long pays positive `F` (`-w_{t-1} * F_t`).
  - Delisting exit: causal exit on first missing price bar with `DELIST_PENALTY_BP = 100 bp`.
  - Stress hooks: `cost_mult=2.0` (double cost) and `signal_lag=1` (1-day-late degradation check).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

import numpy as np
import pandas as pd

from apex.risk_guardrails import enforce_carry_net_caps

PERP_TAKER_BP = 4.5
SLIP_LARGE_BP = 2.0
SLIP_SMALL_BP = 6.0
DELIST_PENALTY_BP = 100.0


@dataclass(frozen=True)
class FIRConfig:
    lookback_d: int = 7
    min_periods: int = 5
    vol_window_d: int = 30
    vol_min_periods: int = 10
    top_n: int = 50
    vol_floor_usd: float = 5e5
    eps_funding: float = 5e-5
    gross_target: float = 1.0
    max_coin: float = 0.05          # exact mainnet pilot per-coin cap parity
    max_net_dollar: float = 0.25
    max_net_alts: float = 0.25
    beta_neutral: bool = True
    btc_col: str = "BTC"
    max_btc_hedge: float = 0.25
    tranches: int = 7               # 7-weekday rolling tranche glide (eliminates Monday-only luck)
    cost_mult: float = 1.0          # 2.0 for double-cost stress
    signal_lag: int = 0             # 1 for 1-day-late robustness stress


def eligible_universe(V: pd.DataFrame, top_n: int = 50, floor_usd: float = 5e5) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Strictly causal trailing 30-day volume eligibility and top-10 liquidity tier mask."""
    v30 = V.rolling(30, min_periods=5).mean()
    ranks = v30.rank(axis=1, ascending=False, method="first")
    elig = (v30 >= floor_usd) & (ranks <= top_n)
    large = (v30 >= floor_usd) & (ranks <= 10)
    return elig.fillna(False), large.fillna(False)


def fir_scores(F: pd.DataFrame, cfg: FIRConfig = FIRConfig()) -> pd.DataFrame:
    """Compute strictly causal Funding Information Ratio (FIR) score per coin and day."""
    mu = F.rolling(cfg.lookback_d, min_periods=cfg.min_periods).mean()
    sd = F.rolling(cfg.lookback_d, min_periods=cfg.min_periods).std().fillna(0.0) + cfg.eps_funding
    signs = np.sign(F)
    cons = signs.rolling(cfg.lookback_d, min_periods=cfg.min_periods).mean().abs().fillna(0.0)
    return (mu / sd) * cons


def rolling_btc_beta(log_ret: pd.DataFrame, btc_col: str = "BTC", window: int = 30, min_periods: int = 10) -> pd.DataFrame:
    """Strictly causal rolling beta of every coin against BTC using only returns up to bar t."""
    if btc_col not in log_ret.columns:
        return pd.DataFrame(1.0, index=log_ret.index, columns=log_ret.columns)
    btc = log_ret[btc_col]
    var_btc = btc.rolling(window, min_periods=min_periods).var().replace(0.0, np.nan)
    betas = {}
    for col in log_ret.columns:
        if col == btc_col:
            betas[col] = pd.Series(1.0, index=log_ret.index)
        else:
            cov = log_ret[col].rolling(window, min_periods=min_periods).cov(btc)
            betas[col] = (cov / var_btc).clip(-3.0, 3.0).fillna(1.0)
    return pd.DataFrame(betas, index=log_ret.index)


def build_weights(P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, cfg: FIRConfig = FIRConfig()) -> pd.DataFrame:
    """Pure signal-to-weight function shared identically between research backtest and live targets."""
    if P.empty:
        return pd.DataFrame(index=P.index, columns=P.columns, dtype=float)
    elig, _ = eligible_universe(V.reindex_like(P), top_n=cfg.top_n, floor_usd=cfg.vol_floor_usd)
    log_ret = np.log(P.where(P > 0)).diff()
    dvol = log_ret.rolling(cfg.vol_window_d, min_periods=cfg.vol_min_periods).std()
    scores = fir_scores(F.reindex_like(P), cfg)
    if cfg.signal_lag > 0:
        scores = scores.shift(cfg.signal_lag)
    betas = rolling_btc_beta(log_ret, cfg.btc_col, cfg.vol_window_d, cfg.vol_min_periods) if cfg.beta_neutral else None

    raw_rows = []
    for dt_idx in P.index:
        s_row = scores.loc[dt_idx].where(elig.loc[dt_idx] & P.loc[dt_idx].notna() & (P.loc[dt_idx] > 0) & (dvol.loc[dt_idx] > 0))
        valid = s_row.dropna()
        w_day: Dict[str, float] = {}
        n = len(valid)
        k = n // 3
        if k >= 1:
            ordered = valid.sort_values(kind="mergesort")
            longs = ordered.iloc[:k].index.tolist()          # lowest / most negative FIR -> go long
            shorts = ordered.iloc[-k:].index.tolist()        # highest persistent positive FIR -> go short
            v_row = dvol.loc[dt_idx]
            inv_l = {c: 1.0 / float(v_row[c]) for c in longs if float(v_row[c]) > 0}
            inv_s = {c: 1.0 / float(v_row[c]) for c in shorts if float(v_row[c]) > 0}
            sum_l = sum(inv_l.values())
            sum_s = sum(inv_s.values())
            half_gross = 0.5 * cfg.gross_target
            if sum_l > 0 and sum_s > 0:
                for c, iv in inv_l.items():
                    w_day[c] = min(cfg.max_coin, half_gross * iv / sum_l)
                for c, iv in inv_s.items():
                    w_day[c] = -min(cfg.max_coin, half_gross * iv / sum_s)
                if cfg.beta_neutral and betas is not None and cfg.btc_col in P.columns and pd.notna(P.loc[dt_idx, cfg.btc_col]):
                    b_row = betas.loc[dt_idx]
                    port_beta = sum(w * float(b_row.get(c, 1.0)) for c, w in w_day.items())
                    hedge_adj = max(-cfg.max_btc_hedge, min(cfg.max_btc_hedge, -port_beta))
                    w_day[cfg.btc_col] = max(-cfg.max_btc_hedge, min(cfg.max_btc_hedge, w_day.get(cfg.btc_col, 0.0) + hedge_adj))
                w_day, _ = enforce_carry_net_caps(
                    w_day, max_net_dollar=cfg.max_net_dollar, max_net_alts=cfg.max_net_alts
                )
        raw_rows.append(w_day)

    w_raw = pd.DataFrame(raw_rows, index=P.index, columns=P.columns).fillna(0.0)
    if cfg.tranches > 1:
        # 7-weekday tranche glide (causal rolling mean of weekday-pinned schedules)
        parts = []
        for day in range(cfg.tranches):
            mask = pd.Series(w_raw.index.dayofweek == (day % 7), index=w_raw.index)
            parts.append(w_raw.where(mask, np.nan).ffill().fillna(0.0))
        w = sum(parts) / float(cfg.tranches)
    else:
        w = w_raw
    # Causal delisting guard: zero out any coin on a day where its price is missing (no hindsight rewrite of t-1)
    alive = P.notna() & (P > 0)
    return w.where(alive, 0.0)


def live_target_row(P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, cfg: FIRConfig = FIRConfig()) -> Dict[str, float]:
    """Live execution adapter: calls the exact same `build_weights` function and returns the latest closed bar's targets."""
    w = build_weights(P, V, F, cfg)
    if w.empty:
        return {}
    last = w.iloc[-1]
    return {str(c): round(float(v), 6) for c, v in last.items() if abs(float(v)) > 1e-9}


def backtest(P: pd.DataFrame, V: pd.DataFrame, F: pd.DataFrame, cfg: FIRConfig = FIRConfig()) -> pd.DataFrame:
    """Strictly causal daily backtest with realistic taker fees, volume-tiered slippage, funding, and delist penalty."""
    w = build_weights(P, V, F, cfg)
    _, large = eligible_universe(V.reindex_like(P), top_n=cfg.top_n, floor_usd=cfg.vol_floor_usd)
    held = w.shift(1).fillna(0.0)
    turnover = w.diff().abs().fillna(w.abs())

    # Price returns (bar t-1 close -> bar t close)
    ret = P.pct_change(fill_method=None).fillna(0.0)
    price_pnl = (held * ret).sum(axis=1)

    # Funding PnL: long pays positive rate -> -held * F
    f_clean = F.reindex_like(P).fillna(0.0)
    funding_pnl = (-held * f_clean).sum(axis=1)

    # Costs: taker + tiered slippage, scaled by cost_mult (2.0 for double-cost stress)
    side_bp = pd.DataFrame(
        np.where(large.to_numpy(), SLIP_LARGE_BP, SLIP_SMALL_BP) + PERP_TAKER_BP,
        index=P.index, columns=P.columns,
    ) * float(cfg.cost_mult)
    trade_cost = (turnover * side_bp * 1e-4).sum(axis=1)

    # Causal delist penalty: held at t-1, price disappeared at t
    delisted_now = (held.abs() > 0) & (P.isna() | (P <= 0))
    delist_cost = (held.abs().where(delisted_now, 0.0) * (DELIST_PENALTY_BP * cfg.cost_mult * 1e-4)).sum(axis=1)

    net = price_pnl + funding_pnl - trade_cost - delist_cost
    return pd.DataFrame({
        "price_pnl": price_pnl,
        "funding_pnl": funding_pnl,
        "cost": trade_cost + delist_cost,
        "net": net,
        "gross": held.abs().sum(axis=1),
        "net_exposure": held.sum(axis=1),
        "turnover": turnover.sum(axis=1),
    }, index=P.index)


def summarize(bt: pd.DataFrame) -> dict:
    r = bt["net"].dropna()
    if len(r) < 2:
        return {"days": len(r), "sharpe": 0.0, "ann_return": 0.0, "max_dd": 0.0, "avg_gross": 0.0, "ann_turnover": 0.0}
    sd = float(r.std(ddof=1))
    sharpe = float(r.mean()) / sd * math.sqrt(365.0) if sd > 0 else 0.0
    eq = (1.0 + r).cumprod()
    dd = float((1.0 - eq / eq.cummax()).max())
    return {
        "days": int(len(r)),
        "sharpe": round(sharpe, 4),
        "ann_return": round(float(r.mean()) * 365.0, 5),
        "max_dd": round(dd, 5),
        "avg_gross": round(float(bt["gross"].mean()), 4),
        "ann_turnover": round(float(bt["turnover"].mean()) * 365.0, 2),
        "total_funding": round(float(bt["funding_pnl"].sum()), 5),
        "total_cost": round(float(bt["cost"].sum()), 5),
    }
