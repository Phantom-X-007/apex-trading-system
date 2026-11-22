"""HL_EDGE 150 (Cluster 319): Regime-Scaled Live-Observable Lagged Carry (`funding_dispersion_carry`).

Mathematical Specification
--------------------------
Problem:
  Live-observable carry (`cap_study` HL_EDGE 119: 1-day-lagged 7-day Binance funding `shift(1)`)
  bleeds taker + slippage turnover during compressed funding regimes when cross-sectional
  funding dispersion collapses near Binance's flat +0.01%/8h (+10.95%/yr) floor.

Mechanism (Strictly Causal, Live-Observable):
  At UTC close `t`, using ONLY `P[:t]`, `V[:t]`, and 1-day-lagged funding `F_obs = F.shift(1 + signal_lag)`:
    1. Eligible universe: top 50 liquid coins by trailing 30-day median USD volume (`>= $500k`),
       finite positive close, finite 30-day volatility, and finite 7-day mean `f7_obs`.
    2. Base dollar-neutral lagged carry (`w_base`): short top third / long bottom third by `f7_obs`,
       inverse-vol weighted (`0.5` gross per leg, `1.0x` gross), clipped at `max_coin = 0.05`,
       dollar-neutralized and net-capped, smoothed across a 7-tranche weekday glide.
    3. Cross-sectional funding dispersion yield (annualized at 0.5 gross per leg):
         Y_t = 182.5 * max(0, mean(top_third f7_obs) - mean(bottom_third f7_obs)).
       Smoothed causally via 14-day EMA (`adjust=False`):
         Y_tilde_t = EMA_14(Y_t).
       Mapped smoothly across `[y_floor_ann = 0.06, y_full_ann = 0.18]` (~2x to 6x friction hurdle)
       into `[0.0, 1.0]` with causal hysteresis deadband (`0.15`), so the portfolio steps cleanly
       to cash (`0.0`) when carry dispersion does not clear trading costs without chattering.
    4. Final weights: `apply_no_trade_band(w_base * scale, band=0.0025, max_coin=0.05)` masked to `P > 0`.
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
)
from apex.strategies.regime_overlays import apply_no_trade_band


@dataclass(frozen=True)
class DispersionCarryConfig:
    funding_window: int = 7
    funding_min_periods: int = 5
    live_funding_lag: int = 1        # live-observable 1-day Binance archive lag (cap_study 119)
    vol_window: int = 30
    vol_min_periods: int = 10
    top_n: int = 50
    vol_floor_usd: float = 5e5
    gross_target: float = 1.0
    max_coin: float = 0.05           # mainnet pilot 5% per-coin cap
    max_net_dollar: float = 0.25
    max_net_alts: float = 0.25
    tranches: int = 7
    no_trade_band: float = 0.0025    # PASSED C190 deadband
    spread_ema_span: int = 14
    spread_ema_min_periods: int = 5
    y_floor_ann: float = 0.06        # 6%/yr gross portfolio carry (~2x annual cost hurdle -> 0.0 cash)
    y_full_ann: float = 0.18         # 18%/yr gross portfolio carry (~6x annual cost hurdle -> 1.0 full)
    scale_deadband: float = 0.15     # scalar hysteresis band preventing whole-book micro-churn
    cost_mult: float = 1.0
    signal_lag: int = 0              # 1 for 1d-extra-late stress (total funding lag = 2)


def eligible_universe_median(
    V: pd.DataFrame,
    P: pd.DataFrame,
    *,
    top_n: int = 50,
    floor_usd: float = 5e5,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Strictly causal trailing 30-day median USD volume eligibility and top-10 liquidity tier mask."""
    v30 = V.reindex_like(P).rolling(30, min_periods=10).median()
    ranks = v30.rank(axis=1, ascending=False, method="first")
    alive = P.notna() & (P > 0)
    elig = (v30 >= floor_usd) & (ranks <= top_n) & alive
    large = (v30 >= floor_usd) & (ranks <= 10)
    return elig.fillna(False), large.fillna(False)


def funding_dispersion_scale(
    y_ann: pd.Series,
    cfg: DispersionCarryConfig = DispersionCarryConfig(),
) -> pd.Series:
    """Strictly causal smooth cost-hurdle exposure scaler in [0.0, 1.0] with hysteresis deadband."""
    if y_ann.empty:
        return pd.Series(dtype=float, index=y_ann.index, name="dispersion_scale")
    y_ema = y_ann.astype(float).ewm(
        span=cfg.spread_ema_span,
        min_periods=cfg.spread_ema_min_periods,
        adjust=False,
    ).mean()
    denom = max(1e-9, float(cfg.y_full_ann) - float(cfg.y_floor_ann))
    s_raw = ((y_ema - float(cfg.y_floor_ann)) / denom).clip(lower=0.0, upper=1.0).fillna(0.0)

    raw_arr = s_raw.to_numpy(dtype=float)
    out = np.zeros(len(raw_arr), dtype=float)
    prev = 0.0
    band = max(0.0, float(cfg.scale_deadband))
    for i in range(len(raw_arr)):
        sr = float(raw_arr[i])
        if not math.isfinite(sr) or sr <= 0.0:
            cur = 0.0
        elif sr >= 1.0:
            cur = 1.0
        elif abs(sr - prev) > band:
            cur = sr
        else:
            cur = prev
        out[i] = cur
        prev = cur
    return pd.Series(out, index=y_ann.index, name="dispersion_scale")


def build_base_lagged_carry(
    P: pd.DataFrame,
    V: pd.DataFrame,
    F: pd.DataFrame,
    cfg: DispersionCarryConfig = DispersionCarryConfig(),
) -> Tuple[pd.DataFrame, pd.Series, pd.DataFrame]:
    """Compute strictly causal 7-tranche lagged carry weights, annualized spread series, and top-10 mask."""
    if P.empty:
        empty_w = pd.DataFrame(index=P.index, columns=P.columns, dtype=float)
        empty_y = pd.Series(index=P.index, dtype=float, name="y_ann")
        empty_l = pd.DataFrame(False, index=P.index, columns=P.columns)
        return empty_w, empty_y, empty_l

    elig, large = eligible_universe_median(V, P, top_n=cfg.top_n, floor_usd=cfg.vol_floor_usd)
    total_lag = int(cfg.live_funding_lag) + int(cfg.signal_lag)
    f_obs = F.reindex_like(P).shift(total_lag) if total_lag > 0 else F.reindex_like(P)
    f7 = f_obs.rolling(cfg.funding_window, min_periods=cfg.funding_min_periods).mean()

    log_ret = np.log(P.where(P > 0)).diff()
    dvol = log_ret.rolling(cfg.vol_window, min_periods=cfg.vol_min_periods).std().clip(lower=0.005)

    e_arr = elig.to_numpy(dtype=bool)
    f_arr = f7.to_numpy(dtype=float)
    v_arr = dvol.to_numpy(dtype=float)
    cols = list(P.columns)
    n_rows, n_cols = f_arr.shape

    raw_arr = np.zeros((n_rows, n_cols), dtype=float)
    y_ann_arr = np.full(n_rows, np.nan, dtype=float)
    half_gross = 0.5 * float(cfg.gross_target)

    for i in range(n_rows):
        ok = e_arr[i] & np.isfinite(f_arr[i]) & np.isfinite(v_arr[i]) & (v_arr[i] > 0.0)
        idx = np.flatnonzero(ok)
        k = len(idx) // 3
        if k < 3:
            continue
        vals = f_arr[i, idx]
        # Stable sort so ties break deterministically by column index
        order = np.argsort(vals, kind="mergesort")
        long_pos = order[:k]
        short_pos = order[-k:]
        longs = idx[long_pos]
        shorts = idx[short_pos]

        spread_daily = float(np.mean(vals[short_pos]) - np.mean(vals[long_pos]))
        y_ann_arr[i] = max(0.0, 182.5 * spread_daily)

        inv_l = 1.0 / v_arr[i, longs]
        inv_s = 1.0 / v_arr[i, shorts]
        sum_l, sum_s = float(np.sum(inv_l)), float(np.sum(inv_s))
        if sum_l <= 0.0 or sum_s <= 0.0:
            continue

        w_row = np.zeros(n_cols, dtype=float)
        w_row[longs] = np.minimum(cfg.max_coin, half_gross * inv_l / sum_l)
        w_row[shorts] = -np.minimum(cfg.max_coin, half_gross * inv_s / sum_s)

        pos_s = float(w_row[w_row > 0].sum())
        neg_s = float(-w_row[w_row < 0].sum())
        sm = min(pos_s, neg_s)
        if sm <= 1e-9:
            continue
        w_row[w_row > 0] *= sm / pos_s
        w_row[w_row < 0] *= sm / neg_s

        # Enforce net dollar & alt caps via APEX risk guardrails
        nz = np.flatnonzero(np.abs(w_row) > 1e-12)
        w_dict: Dict[str, float] = {cols[j]: float(w_row[j]) for j in nz}
        w_dict, _ = enforce_carry_net_caps(
            w_dict, max_net_dollar=cfg.max_net_dollar, max_net_alts=cfg.max_net_alts
        )
        for j in nz:
            raw_arr[i, j] = w_dict.get(cols[j], 0.0)

    w_raw = pd.DataFrame(raw_arr, index=P.index, columns=P.columns)
    if cfg.tranches > 1:
        parts = []
        for day in range(cfg.tranches):
            mask = pd.Series(w_raw.index.dayofweek == (day % 7), index=w_raw.index)
            parts.append(w_raw.where(mask, np.nan).ffill().fillna(0.0))
        w_base = sum(parts) / float(cfg.tranches)
    else:
        w_base = w_raw

    alive = P.notna() & (P > 0)
    w_base = w_base.where(alive, 0.0)
    y_ann = pd.Series(y_ann_arr, index=P.index, name="y_ann")
    return w_base, y_ann, large


def build_weights(
    P: pd.DataFrame,
    V: pd.DataFrame,
    F: pd.DataFrame,
    cfg: DispersionCarryConfig = DispersionCarryConfig(),
    *,
    apply_scaler: bool = True,
) -> Tuple[pd.DataFrame, pd.Series, pd.DataFrame]:
    """Pure causal signal-to-weight function for regime-scaled (or unscaled baseline) lagged carry."""
    w_base, y_ann, large = build_base_lagged_carry(P, V, F, cfg)
    if apply_scaler:
        scale = funding_dispersion_scale(y_ann, cfg)
    else:
        scale = pd.Series(1.0, index=P.index, name="dispersion_scale")
    w_scaled = w_base.mul(scale, axis=0)
    if cfg.no_trade_band > 0:
        w_scaled = apply_no_trade_band(w_scaled, band=cfg.no_trade_band, max_coin=cfg.max_coin)
    alive = P.notna() & (P > 0)
    w_final = w_scaled.where(alive, 0.0)
    return w_final, scale, large


def backtest_weights(
    w: pd.DataFrame,
    P: pd.DataFrame,
    F: pd.DataFrame,
    large: pd.DataFrame,
    *,
    cost_mult: float = 1.0,
) -> pd.DataFrame:
    """Strictly causal daily backtest with realistic HL taker fees, tiered slippage, funding, and delist exit."""
    P_c = P.reindex_like(w)
    F_c = F.reindex_like(w).fillna(0.0)
    large_c = large.reindex_like(w).fillna(False)

    held = w.shift(1).fillna(0.0)
    turnover = w.diff().abs().fillna(w.abs())
    ret = P_c.pct_change(fill_method=None).fillna(0.0)

    price_pnl = (held * ret).sum(axis=1)
    funding_pnl = (-held * F_c).sum(axis=1)

    side_bp = pd.DataFrame(
        np.where(large_c.to_numpy(), SLIP_LARGE_BP, SLIP_SMALL_BP) + PERP_TAKER_BP,
        index=w.index,
        columns=w.columns,
    ) * float(cost_mult)
    trade_cost = (turnover * side_bp * 1e-4).sum(axis=1)

    delisted = (held.abs() > 0.0) & (P_c.isna() | (P_c <= 0.0))
    delist_cost = (held.abs().where(delisted, 0.0) * (DELIST_PENALTY_BP * float(cost_mult) * 1e-4)).sum(axis=1)

    net = price_pnl + funding_pnl - trade_cost - delist_cost
    return pd.DataFrame(
        {
            "price_pnl": price_pnl,
            "funding_pnl": funding_pnl,
            "cost": trade_cost + delist_cost,
            "net": net,
            "gross": held.abs().sum(axis=1),
            "net_exposure": held.sum(axis=1),
            "turnover": turnover.sum(axis=1),
        },
        index=w.index,
    )


def backtest(
    P: pd.DataFrame,
    V: pd.DataFrame,
    F: pd.DataFrame,
    cfg: DispersionCarryConfig = DispersionCarryConfig(),
    *,
    apply_scaler: bool = True,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.Series]:
    """Run full causal build + backtest returning `(weights, bt_frame, scale_series)`."""
    w, scale, large = build_weights(P, V, F, cfg, apply_scaler=apply_scaler)
    bt = backtest_weights(w, P, F, large, cost_mult=cfg.cost_mult)
    return w, bt, scale
