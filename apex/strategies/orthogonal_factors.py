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


# ---------------------------------------------------------------------------
# Wave 30-C opt-in mesh hooks (100% backwards-compatible, strictly causal)
# ---------------------------------------------------------------------------

_VALID_MESH_ACTION_MODES = frozenset({"NORMAL", "REDUCE_ONLY", "HALT", "FLATTEN"})


def estimate_ledoit_wolf_covariance(
    returns_matrix: np.ndarray,
    *,
    min_obs: int = 8,
    ridge_floor: float = 1e-12,
) -> Dict[str, object]:
    """Deterministic causal Ledoit-Wolf shrinkage covariance toward scaled identity.

    Computes Sigma_LW = (1 - delta) * S + delta * mu * I where S is the centered
    sample covariance (1/T sum x_t x_t^T), mu = trace(S) / p, and delta in [0, 1]
    is the analytical Ledoit-Wolf (2004) optimal shrinkage intensity. Zero RNG,
    zero future peek, fail-closed on non-finite inputs.
    """
    arr = np.asarray(returns_matrix, dtype=np.float64)
    if arr.ndim != 2:
        raise ValueError(f"returns_matrix must be 2D, got {arr.ndim}D")
    t_obs, n_assets = arr.shape
    if t_obs < int(min_obs) or n_assets < 2:
        raise ValueError(f"Ledoit-Wolf requires T >= {min_obs} and N >= 2, got ({t_obs}, {n_assets})")
    if not np.all(np.isfinite(arr)):
        raise ValueError("returns_matrix contains non-finite values")
    if not (math.isfinite(ridge_floor) and ridge_floor > 0.0):
        raise ValueError("ridge_floor must be finite and > 0")

    centered = arr - np.mean(arr, axis=0, keepdims=True)
    sample_cov = (centered.T @ centered) / float(t_obs)
    sample_cov = 0.5 * (sample_cov + sample_cov.T)

    mu = float(np.trace(sample_cov)) / float(n_assets)
    if not math.isfinite(mu) or mu <= ridge_floor:
        shrunk = np.eye(n_assets, dtype=np.float64) * ridge_floor
        return {
            "sample_cov": sample_cov,
            "shrunk_cov": shrunk,
            "shrinkage_intensity": 1.0,
            "target_mu": float(max(mu, 0.0)),
            "condition_number_before": 1.0,
            "condition_number_after": 1.0,
            "effective_rank": float(n_assets),
        }

    target = mu * np.eye(n_assets, dtype=np.float64)
    diff = sample_cov - target
    delta_sq = float(np.sum(diff * diff)) / float(n_assets)

    # Analytical Ledoit-Wolf (2004) beta_hat^2 = min(delta^2, mean_t ||x_t x_t^T - S||_F^2 / (T * N))
    row_norm2 = np.sum(centered * centered, axis=1)
    # ||x_t x_t^T - S||_F^2 = ||x_t||^4 - 2 x_t^T S x_t + ||S||_F^2
    s_frob2 = float(np.sum(sample_cov * sample_cov))
    quad = np.einsum("ti,ij,tj->t", centered, sample_cov, centered)
    per_bar_sq = row_norm2 * row_norm2 - 2.0 * quad + s_frob2
    beta_sq_raw = float(np.mean(np.maximum(per_bar_sq, 0.0))) / float(t_obs * n_assets)

    if delta_sq <= 1e-30:
        shrinkage = 1.0
    else:
        shrinkage = float(min(1.0, max(0.0, beta_sq_raw / delta_sq)))

    shrunk = (1.0 - shrinkage) * sample_cov + shrinkage * target
    shrunk = 0.5 * (shrunk + shrunk.T)

    eig_before = np.sort(np.maximum(np.linalg.eigvalsh(sample_cov), 0.0))[::-1]
    eig_after = np.sort(np.maximum(np.linalg.eigvalsh(shrunk), 0.0))[::-1]
    cond_before = float(eig_before[0] / max(float(eig_before[-1]), ridge_floor))
    cond_after = float(eig_after[0] / max(float(eig_after[-1]), ridge_floor))

    total_eig = float(np.sum(eig_after))
    if total_eig > ridge_floor:
        p_eig = eig_after / total_eig
        p_pos = p_eig[p_eig > 1e-18]
        eff_rank = float(math.exp(-float(np.sum(p_pos * np.log(p_pos)))))
    else:
        eff_rank = 0.0

    return {
        "sample_cov": sample_cov,
        "shrunk_cov": shrunk,
        "shrinkage_intensity": shrinkage,
        "target_mu": mu,
        "condition_number_before": min(cond_before, 1e12),
        "condition_number_after": min(cond_after, 1e12),
        "effective_rank": eff_rank,
    }


def extract_orthogonal_factor_signals(
    returns_df: pd.DataFrame,
    *,
    f1: str = "BTC",
    f2: str = "ETH",
    beta_window: int = 60,
    beta_min_periods: int = 20,
    mom_window: int = 28,
    vol_window: int = 30,
    w_mom: float = 0.50,
    ridge: float = 1e-6,
    ledoit_wolf_shrinkage: bool = True,
) -> Dict[str, object]:
    """Opt-in Wave 30-C hook: strictly causal 2-factor residuals + Ledoit-Wolf shrinkage diagnostics.

    Evaluates ONLY closed-bar history present in `returns_df` up to its final row (zero lookahead).
    Returns latest-bar cross-sectional residual momentum (`rmom_scores`), idiosyncratic low-vol
    (`ilv_scores`), composite orthogonal score (`composite_scores`), and Ledoit-Wolf shrinkage stats.
    """
    if not isinstance(returns_df, pd.DataFrame):
        raise TypeError("returns_df must be a pandas DataFrame")
    if len(returns_df) > 1 and not returns_df.index.is_monotonic_increasing:
        raise ValueError("returns_df index must be monotonic increasing for strict causality")
    if returns_df.shape[0] < 8 or returns_df.shape[1] < 2:
        raise ValueError("returns_df requires at least 8 bars and 2 assets")

    vals = returns_df.to_numpy(dtype=np.float64)
    if not np.all(np.isfinite(vals)):
        raise ValueError("returns_df contains non-finite return values")

    eff_beta_min = min(int(beta_min_periods), max(4, len(returns_df) - 1))
    eff_beta_win = min(int(beta_window), len(returns_df))
    eff_mom_win = min(int(mom_window), max(4, len(returns_df) - eff_beta_min))
    eff_vol_win = min(int(vol_window), max(4, len(returns_df) - eff_beta_min))
    min_stat_p = min(4, eff_mom_win, eff_vol_win)

    resid = causal_two_factor_residuals(
        returns_df,
        f1=f1,
        f2=f2,
        window=eff_beta_win,
        min_periods=eff_beta_min,
        ridge=ridge,
    )
    rmom_sum = resid.rolling(eff_mom_win, min_periods=min_stat_p).sum()
    rmom_sd = resid.rolling(eff_mom_win, min_periods=min_stat_p).std() * math.sqrt(eff_mom_win) + 1e-6
    rmom_df = rmom_sum / rmom_sd

    rvol_df = resid.rolling(eff_vol_win, min_periods=min_stat_p).std()
    ilv_df = -np.log(rvol_df.where(rvol_df > 0.0) + 1e-6)

    last_idx = returns_df.index[-1]
    z_m = _cs_zscore(rmom_df.loc[last_idx])
    z_v = _cs_zscore(ilv_df.loc[last_idx])
    comp = w_mom * z_m.fillna(0.0) + (1.0 - w_mom) * z_v.fillna(0.0)

    assets = [str(c) for c in returns_df.columns]
    rmom_scores = {a: (0.0 if not math.isfinite(float(z_m[a])) else float(z_m[a])) for a in assets}
    ilv_scores = {a: (0.0 if not math.isfinite(float(z_v[a])) else float(z_v[a])) for a in assets}
    composite_scores = {a: (0.0 if not math.isfinite(float(comp[a])) else float(comp[a])) for a in assets}

    lw_window = vals[-eff_beta_win:]
    if ledoit_wolf_shrinkage:
        lw = estimate_ledoit_wolf_covariance(lw_window, min_obs=min(8, len(lw_window)))
    else:
        centered = lw_window - np.mean(lw_window, axis=0, keepdims=True)
        scov = (centered.T @ centered) / float(len(lw_window))
        eig = np.sort(np.maximum(np.linalg.eigvalsh(scov), 0.0))[::-1]
        cond = float(eig[0] / max(float(eig[-1]), 1e-12))
        tot = float(np.sum(eig))
        p_e = eig / tot if tot > 1e-12 else np.zeros_like(eig)
        p_pos = p_e[p_e > 1e-18]
        lw = {
            "shrinkage_intensity": 0.0,
            "condition_number_before": min(cond, 1e12),
            "condition_number_after": min(cond, 1e12),
            "effective_rank": float(math.exp(-float(np.sum(p_pos * np.log(p_pos))))) if len(p_pos) else 0.0,
        }

    return {
        "assets": assets,
        "causal_bars_used": int(len(returns_df)),
        "factor_cols_present": [c for c in (f1, f2) if c in returns_df.columns],
        "rmom_scores": rmom_scores,
        "ilv_scores": ilv_scores,
        "composite_scores": composite_scores,
        "ledoit_wolf_enabled": bool(ledoit_wolf_shrinkage),
        "shrinkage_intensity": float(lw["shrinkage_intensity"]),
        "condition_number_before": float(lw["condition_number_before"]),
        "condition_number_after": float(lw["condition_number_after"]),
        "effective_rank": float(lw["effective_rank"]),
    }


def condition_orthogonal_weights_with_mesh(
    weights_df: pd.DataFrame,
    *,
    regime_scale: float = 1.0,
    meta_size_series: pd.Series | None = None,
    current_weights: pd.DataFrame | None = None,
    action_mode: str = "NORMAL",
    max_coin: float = 0.05,
) -> pd.DataFrame:
    """Opt-in Wave 30-C weight conditioner preserving caps and reduce-only/HALT/FLATTEN immunity."""
    if action_mode not in _VALID_MESH_ACTION_MODES:
        raise ValueError(f"Unsupported action_mode: {action_mode!r}")
    if isinstance(regime_scale, bool) or not math.isfinite(float(regime_scale)) or float(regime_scale) < 0.0:
        raise ValueError("regime_scale must be finite and >= 0")
    if isinstance(max_coin, bool) or not math.isfinite(float(max_coin)) or float(max_coin) <= 0.0:
        raise ValueError("max_coin must be finite and > 0")
    if len(weights_df) > 1 and not weights_df.index.is_monotonic_increasing:
        raise ValueError("weights_df index must be monotonic increasing")
    if weights_df.empty:
        return weights_df.copy()

    if action_mode == "FLATTEN":
        return pd.DataFrame(0.0, index=weights_df.index, columns=weights_df.columns, dtype=float)

    n = len(weights_df)
    if meta_size_series is not None:
        ms = meta_size_series.reindex(weights_df.index).ffill().fillna(0.0).to_numpy(dtype=float)
        if not np.all(np.isfinite(ms)):
            raise ValueError("meta_size_series contains non-finite values")
        ms = np.clip(ms, 0.0, 1.0)
    else:
        ms = np.ones(n, dtype=float)

    eff_scale = np.clip(float(regime_scale) * ms, 0.0, 1.0)
    w_arr = weights_df.fillna(0.0).to_numpy(dtype=float) * eff_scale[:, None]
    w_arr = np.clip(w_arr, -float(max_coin), float(max_coin))

    if action_mode in ("REDUCE_ONLY", "HALT"):
        if current_weights is None:
            w_arr = np.zeros_like(w_arr)
        else:
            cur = current_weights.reindex(index=weights_df.index, columns=weights_df.columns).fillna(0.0).to_numpy(dtype=float)
            same_sign_reducing = (np.sign(w_arr) == np.sign(cur)) & (np.abs(w_arr) <= np.abs(cur))
            if action_mode == "HALT":
                # Risk reductions toward 0 are always permitted; block any new risk.
                w_arr = np.where((w_arr == 0.0) | same_sign_reducing, w_arr, 0.0)
            else:
                w_arr = np.where((w_arr == 0.0) | same_sign_reducing, w_arr, cur)

    return pd.DataFrame(w_arr, index=weights_df.index, columns=weights_df.columns, dtype=float)
