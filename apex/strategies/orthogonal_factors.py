"""Strategy 6: Orthogonal Residual-Momentum + Idiosyncratic Low-Vol Sleeve (`orthogonal_factors`).

Enhancement rescuing near-miss retired clusters C99 (`hl_low_vol`), C101 (`hl_resid_mom`),
C142 (`hl_trend100`, 0.48 vs 0.50 holdout!), and C78 (`xs_ml_net`):

Why the old standalone versions fell short:
  1. Un-orthogonalized returns loaded onto BTC/ETH beta and crashed during altcoin rotations.
  2. Crossed the unfixed `2026-04-03` volume seam in `hl_search3.extended_panel` (now fixed).
  3. Paid full daily turnover without a no-trade band or weekday tranche glide.

Mathematical Specification (Pure, Strictly Causal, Zero Sklearn Randomness):
  At daily UTC close `t`, using ONLY returns through bar `t`:
    1. Two-factor causal OLS regression (exact closed-form 2x2 normal equations over trailing `beta_window = 60` days)
       for each coin `i` on `F_t = [r_BTC,t, r_ETH,t]`:
         hat_beta_{i,t} = (X^T X + ridge * I)^{-1} (X^T y)     [ridge = 1e-6 for numerical stability]
       Daily orthogonal residual:
         eps_{i,t} = r_{i,t} - hat_beta_{i,t-1}^T F_t           (uses lagged beta -> strictly out-of-sample residual!)
    2. Signal A — Residual Momentum Information Ratio (`mom_window = 28` days):
         RMOM_{i,t} = sum(eps_{i, t-27..t}) / (std(eps_{i, t-27..t}) * sqrt(28) + 1e-6)
    3. Signal B — Idiosyncratic Low-Volatility (`vol_window = 30` days):
         ILV_{i,t}  = -log(std(eps_{i, t-29..t}) + 1e-6)
    4. Cross-sectional z-score composite (strictly within each bar `t`'s eligible top-50 liquid universe):
         Z_{i,t} = w_mom * z(RMOM_{i,t}) + (1 - w_mom) * z(ILV_{i,t})
    5. Dollar-neutral top/bottom third selection, inverse-vol weighted, clipped at 5% pilot per-coin cap,
       net-capped (`|net| <= 0.25`, `|net_alts| <= 0.25`), 7-tranche weekday glide, plus causal
       `apply_no_trade_band(0.0025)` (C190) and optional `absorption_ratio_gate` (C209).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Dict, Tuple

import numpy as np
import pandas as pd

from apex.risk_guardrails import enforce_carry_net_caps
from apex.strategies.funding_persistence import (
    DELIST_PENALTY_BP,
    PERP_TAKER_BP,
    SLIP_LARGE_BP,
    SLIP_SMALL_BP,
    eligible_universe,
)
from apex.strategies.regime_overlays import absorption_ratio_gate, apply_no_trade_band


@dataclass(frozen=True)
class OrthogonalConfig:
    beta_window: int = 60
    beta_min_periods: int = 20
    mom_window: int = 28
    vol_window: int = 30
    w_mom: float = 0.50
    top_n: int = 50
    vol_floor_usd: float = 5e5
    gross_target: float = 1.0
    max_coin: float = 0.05
    max_net_dollar: float = 0.25
    max_net_alts: float = 0.25
    tranches: int = 7
    no_trade_band: float = 0.0025
    use_absorption_gate: bool = True
    cost_mult: float = 1.0
    signal_lag: int = 0


def causal_two_factor_residuals(
    log_ret: pd.DataFrame,
    *,
    f1: str = "BTC",
    f2: str = "ETH",
    window: int = 60,
    min_periods: int = 20,
    ridge: float = 1e-6,
) -> pd.DataFrame:
    """Exact closed-form causal 2-factor rolling OLS residuals against BTC & ETH.

    At bar t, estimates beta_{i, t-1} strictly from [t-window, t-1], then computes
    residual eps_{i,t} = r_{i,t} - beta_{i, t-1} @ [r_f1,t, r_f2,t]. Zero lookahead.
    """
    n, m = log_ret.shape
    cols = list(log_ret.columns)
    vals = log_ret.to_numpy(dtype=float)
    res = np.full((n, m), np.nan, dtype=float)

    has_f1 = f1 in cols
    has_f2 = f2 in cols
    if not has_f1 and not has_f2:
        return log_ret.copy()

    f_idx = [cols.index(c) for c in (f1, f2) if c in cols]
    k = len(f_idx)
    F_mat = vals[:, f_idx]
    eye = ridge * np.eye(k)

    for t in range(min_periods, n):
        f_now = F_mat[t]
        if not np.all(np.isfinite(f_now)):
            continue
        lo = max(0, t - window)
        X = F_mat[lo:t]  # strictly < t!
        x_ok = np.all(np.isfinite(X), axis=1)
        if int(x_ok.sum()) < min_periods:
            continue
        for j in range(m):
            r_now = vals[t, j]
            if not math.isfinite(r_now):
                continue
            if j in f_idx:
                res[t, j] = 0.0  # factor coins have 0 orthogonal residual against themselves
                continue
            y = vals[lo:t, j]
            ok = x_ok & np.isfinite(y)
            if int(ok.sum()) < min_periods:
                continue
            Xo, yo = X[ok], y[ok]
            beta = np.linalg.solve(Xo.T @ Xo + eye, Xo.T @ yo)
            beta = np.clip(beta, -3.0, 3.0)
            res[t, j] = r_now - float(beta @ f_now)
    return pd.DataFrame(res, index=log_ret.index, columns=log_ret.columns)


def _cs_zscore(row: pd.Series) -> pd.Series:
    valid = row.dropna()
    if len(valid) < 3:
        return pd.Series(np.nan, index=row.index)
    sd = float(valid.std(ddof=1))
    if not math.isfinite(sd) or sd <= 1e-12:
        return pd.Series(0.0, index=row.index).where(row.notna())
    return ((row - float(valid.mean())) / sd).clip(-3.0, 3.0)


def build_orthogonal_weights(
    P: pd.DataFrame,
    V: pd.DataFrame,
    cfg: OrthogonalConfig = OrthogonalConfig(),
) -> pd.DataFrame:
    """Pure causal signal-to-weight function shared identically between research and live."""
    if P.empty:
        return pd.DataFrame(index=P.index, columns=P.columns, dtype=float)
    elig, _ = eligible_universe(V.reindex_like(P), top_n=cfg.top_n, floor_usd=cfg.vol_floor_usd)
    log_ret = np.log(P.where(P > 0)).diff()
    dvol = log_ret.rolling(cfg.vol_window, min_periods=10).std()
    resid = causal_two_factor_residuals(
        log_ret, window=cfg.beta_window, min_periods=cfg.beta_min_periods
    )

    rmom_sum = resid.rolling(cfg.mom_window, min_periods=14).sum()
    rmom_sd = resid.rolling(cfg.mom_window, min_periods=14).std() * math.sqrt(cfg.mom_window) + 1e-6
    rmom = rmom_sum / rmom_sd

    rvol = resid.rolling(cfg.vol_window, min_periods=14).std()
    ilv = -np.log(rvol.where(rvol > 0) + 1e-6)

    if cfg.signal_lag > 0:
        rmom = rmom.shift(cfg.signal_lag)
        ilv = ilv.shift(cfg.signal_lag)

    raw_rows = []
    for dt_idx in P.index:
        ok_mask = elig.loc[dt_idx] & P.loc[dt_idx].notna() & (P.loc[dt_idx] > 0) & (dvol.loc[dt_idx] > 0)
        # Exclude factor coins BTC/ETH from orthogonal selection (their residual is 0 by construction)
        for fc in ("BTC", "ETH"):
            if fc in ok_mask.index:
                ok_mask.loc[fc] = False
        z_m = _cs_zscore(rmom.loc[dt_idx].where(ok_mask))
        z_v = _cs_zscore(ilv.loc[dt_idx].where(ok_mask))
        comp = (cfg.w_mom * z_m + (1.0 - cfg.w_mom) * z_v).dropna()

        w_day: Dict[str, float] = {}
        k = len(comp) // 3
        if k >= 1:
            ordered = comp.sort_values(kind="mergesort")
            shorts = ordered.iloc[:k].index.tolist()
            longs = ordered.iloc[-k:].index.tolist()
            v_row = dvol.loc[dt_idx]
            inv_l = {c: 1.0 / float(v_row[c]) for c in longs if float(v_row[c]) > 0}
            inv_s = {c: 1.0 / float(v_row[c]) for c in shorts if float(v_row[c]) > 0}
            sum_l, sum_s = sum(inv_l.values()), sum(inv_s.values())
            half_gross = 0.5 * cfg.gross_target
            if sum_l > 0 and sum_s > 0:
                for c, iv in inv_l.items():
                    w_day[c] = min(cfg.max_coin, half_gross * iv / sum_l)
                for c, iv in inv_s.items():
                    w_day[c] = -min(cfg.max_coin, half_gross * iv / sum_s)
                w_day, _ = enforce_carry_net_caps(
                    w_day, max_net_dollar=cfg.max_net_dollar, max_net_alts=cfg.max_net_alts
                )
        raw_rows.append(w_day)

    w = pd.DataFrame(raw_rows, index=P.index, columns=P.columns).fillna(0.0)
    if cfg.tranches > 1:
        parts = []
        for day in range(cfg.tranches):
            mask = pd.Series(w.index.dayofweek == (day % 7), index=w.index)
            parts.append(w.where(mask, np.nan).ffill().fillna(0.0))
        w = sum(parts) / float(cfg.tranches)
    if cfg.use_absorption_gate:
        w = absorption_ratio_gate(w, P)
    if cfg.no_trade_band > 0:
        w = apply_no_trade_band(w, band=cfg.no_trade_band, max_coin=cfg.max_coin)
    alive = P.notna() & (P > 0)
    return w.where(alive, 0.0)


def backtest_orthogonal(
    P: pd.DataFrame,
    V: pd.DataFrame,
    F: pd.DataFrame,
    cfg: OrthogonalConfig = OrthogonalConfig(),
) -> pd.DataFrame:
    """Strictly causal daily backtest with taker fees, volume-tiered slippage, funding, and delist penalty."""
    w = build_orthogonal_weights(P, V, cfg)
    _, large = eligible_universe(V.reindex_like(P), top_n=cfg.top_n, floor_usd=cfg.vol_floor_usd)
    held = w.shift(1).fillna(0.0)
    turnover = w.diff().abs().fillna(w.abs())
    ret = P.pct_change(fill_method=None).fillna(0.0)
    price_pnl = (held * ret).sum(axis=1)
    funding_pnl = (-held * F.reindex_like(P).fillna(0.0)).sum(axis=1)
    side_bp = pd.DataFrame(
        np.where(large.to_numpy(), SLIP_LARGE_BP, SLIP_SMALL_BP) + PERP_TAKER_BP,
        index=P.index, columns=P.columns,
    ) * float(cfg.cost_mult)
    trade_cost = (turnover * side_bp * 1e-4).sum(axis=1)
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
