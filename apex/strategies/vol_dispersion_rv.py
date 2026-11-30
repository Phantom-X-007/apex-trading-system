"""Volatility Surface, Funding-Implied Variance & Cross-Asset Dispersion Engine (`vol_dispersion_rv`).

Pre-registration & full mathematical specification: `docs/pending/STRAT_VOL_DISPERSION_RV.md`.
Follows `docs/GROUND_TRUTH.md` (§1.1, §1.2, §2, §4, §5, §6): pure causal signal and simulation
functions separated from I/O, zero network calls, zero key/wallet access, closed-bar UTC causality.

Mathematical Specification Summary
----------------------------------
1. Causal Range-Based Volatility Estimators (annualization A = 365.0 for 24/7 crypto):
   - Parkinson (1980):
       sigma_PK_t = sqrt(A * mean_{s in [t-W+1, t]}[ (1 / (4 ln 2)) * (ln(H_s / L_s))^2 ])
   - Garman-Klass (1980):
       sigma_GK_t = sqrt(A * max(0, mean_{s in [t-W+1, t]}[ 0.5 * (ln(H_s / L_s))^2
                                                          - (2 ln 2 - 1) * (ln(C_s / O_s))^2 ]))

2. Sleeve A — Cross-Asset Correlation & Dispersion Regime Engine:
   Over strictly causal trailing window [t-W+1, t] across valid assets (N_t assets):
   - Average pairwise correlation: rho_bar_t = (sum_{i != j} C_{t,ij}) / (N_t * (N_t - 1)).
   - PCA absorption ratio (top-k eigenvalues of correlation matrix C_t):
       AR_t = sum_{j=1}^k lambda_j(C_t) / N_t,  k = max(1, floor(top_frac * min(N_t, W - 1))).
   - Single-name vs. index volatility & variance dispersion spread:
       weighted_single_vol_t = sum_i w_i * sigma_{i,t}
       dispersion_spread_t   = weighted_single_vol_t - index_vol_t
       variance_spread_t     = sum_i w_i * sigma_{i,t}^2 - index_vol_t^2
   - Regimes:
       MACRO_CONTAGION          if rho_bar_t >= corr_high or AR_t >= ar_high
       IDIOSYNCRATIC_DISPERSION if rho_bar_t <= corr_low and AR_t <= ar_low and dispersion_spread_t > 0
       NORMAL                   otherwise
   - Allocation:
       Beta-neutral (beta_t^T w_t = 0) and dollar-neutral (1^T w_t = 0) weights bounded by
       |w_{i,t}| <= max_coin (0.05 mainnet cap) and ||w_t||_1 <= max_gross (2.0 mainnet cap).
       Harvests lagged funding carry + idiosyncratic mean-reversion in IDIOSYNCRATIC_DISPERSION;
       smoothly de-levers and rotates toward beta-neutral crash-convexity relative trend during
       MACRO_CONTAGION.
   - Sign & cost conventions (`GROUND_TRUTH.md` §1.1):
       Long pays positive funding (`funding_pnl = -held * funding`). Hyperliquid perp taker 4.5 bp
       + tiered slippage (2 bp top-10 liquid / 6 bp otherwise). Decisions at close t earn bar t+1.

3. Sleeve B — Funding-Implied VRP & Tail-Convexity Overlay:
   - Exact Black-Scholes pricing & Greeks (pure stdlib math, put-call parity exact to machine eps).
   - Delta-hedged short ATM straddle (30 DTE, rolled at 7 DTE) + long 1.5x 15-delta OTM crash put
     wing funded out of carry income; Whalley-Wilmott reflecting hedge band (`hedge_band = 0.10`).
   - Strictly causal stress stop-convexity: short straddle & delta hedge close immediately when
     short-window RV spikes (> 1.5x long RV) or trailing 14d drawdown <= -15%, retaining only long
     crash put convexity (monetized when |delta| >= 0.50).
   - Deribit options friction notes (`GROUND_TRUTH.md` §1.2, unverified in `venue_profiles.py`):
     fee = min(fee_bp * 1e-4 * S, 12.5% * premium) (3.5 bp taker / 1.5 bp maker notes) plus
     slippage and underlying delta-hedge rebalance costs.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True

# ------------------------------------------------------------------------------------------------ Constants
ANNUALIZATION_DAYS: float = 365.0

# Venue cost notes per docs/GROUND_TRUTH.md §1.1 & §1.2 (base tier; unverified in venue_profiles.py)
HL_PERP_TAKER_BP: float = 4.5
HL_PERP_MAKER_BP: float = 1.5
HL_SLIP_LARGE_BP: float = 2.0
HL_SLIP_SMALL_BP: float = 6.0

DERIBIT_OPT_TAKER_BP: float = 3.5
DERIBIT_OPT_MAKER_BP: float = 1.5
DERIBIT_OPT_FEE_PREM_CAP: float = 0.125

REGIME_DISPERSION: str = "IDIOSYNCRATIC_DISPERSION"
REGIME_NORMAL: str = "NORMAL"
REGIME_CONTAGION: str = "MACRO_CONTAGION"

VRP_REGIME_CARRY: str = "CARRY_VRP"
VRP_REGIME_CRASH: str = "CRASH_CONVEXITY"
VRP_REGIME_FLAT: str = "FLAT"

_PARKINSON_DENOM: float = 4.0 * math.log(2.0)
_GK_COEFF: float = 2.0 * math.log(2.0) - 1.0
_INV_SQRT_2: float = 1.0 / math.sqrt(2.0)
_INV_SQRT_2PI: float = 1.0 / math.sqrt(2.0 * math.pi)

SeriesOrFrame = Union[pd.Series, pd.DataFrame]


# ------------------------------------------------------------------------------------------------ Range Vol Estimators
def parkinson_vol(
    high: SeriesOrFrame,
    low: SeriesOrFrame,
    window: int = 30,
    *,
    annualization: float = ANNUALIZATION_DAYS,
    min_periods: Optional[int] = None,
) -> SeriesOrFrame:
    """Strictly causal annualised Parkinson (1980) high-low volatility estimator.

    For each bar s with H_s >= L_s > 0:
        v_s = (1 / (4 * ln(2))) * (ln(H_s / L_s))^2
        sigma_t = sqrt(annualization * mean(v_{t-window+1..t}))

    Invalid bars (non-positive, non-finite, or high < low) are masked to NaN rather than
    producing spurious or imaginary variance. Supports both `pd.Series` and `pd.DataFrame`.
    """
    if int(window) < 1:
        raise ValueError(f"window must be >= 1, got {window!r}")
    if not (math.isfinite(annualization) and annualization > 0.0):
        raise ValueError(f"annualization must be finite positive, got {annualization!r}")
    mp = int(window) if min_periods is None else int(min_periods)
    if mp < 1 or mp > int(window):
        raise ValueError(f"min_periods must be in [1, window], got {mp!r}")

    h = high.astype(float)
    l = low.reindex_like(h).astype(float) if isinstance(high, (pd.Series, pd.DataFrame)) else low.astype(float)
    valid = np.isfinite(h) & np.isfinite(l) & (h > 0.0) & (l > 0.0) & (h >= l)
    ratio = (h / l).where(valid)
    var_bar = (np.log(ratio) ** 2) / _PARKINSON_DENOM
    mean_var = var_bar.rolling(int(window), min_periods=mp).mean()
    vol = np.sqrt((mean_var.clip(lower=0.0)) * float(annualization))
    if isinstance(vol, pd.Series) and vol.name is None:
        vol = vol.rename("parkinson_vol")
    return vol


def garman_klass_vol(
    open_: SeriesOrFrame,
    high: SeriesOrFrame,
    low: SeriesOrFrame,
    close: SeriesOrFrame,
    window: int = 30,
    *,
    annualization: float = ANNUALIZATION_DAYS,
    min_periods: Optional[int] = None,
) -> SeriesOrFrame:
    """Strictly causal annualised Garman-Klass (1980) OHLC volatility estimator.

    For each bar s with O_s, H_s, L_s, C_s > 0 and H_s >= L_s:
        u_s = ln(H_s / L_s),  c_s = ln(C_s / O_s)
        v_s = 0.5 * u_s^2 - (2 * ln(2) - 1) * c_s^2
        sigma_t = sqrt(annualization * max(0, mean(v_{t-window+1..t})))

    Uses strictly closed bars <= t. Supports both `pd.Series` and `pd.DataFrame`.
    """
    if int(window) < 1:
        raise ValueError(f"window must be >= 1, got {window!r}")
    if not (math.isfinite(annualization) and annualization > 0.0):
        raise ValueError(f"annualization must be finite positive, got {annualization!r}")
    mp = int(window) if min_periods is None else int(min_periods)
    if mp < 1 or mp > int(window):
        raise ValueError(f"min_periods must be in [1, window], got {mp!r}")

    c = close.astype(float)
    o = open_.reindex_like(c).astype(float)
    h = high.reindex_like(c).astype(float)
    l = low.reindex_like(c).astype(float)

    valid = (
        np.isfinite(o)
        & np.isfinite(h)
        & np.isfinite(l)
        & np.isfinite(c)
        & (o > 0.0)
        & (h > 0.0)
        & (l > 0.0)
        & (c > 0.0)
        & (h >= l)
    )
    u = np.log((h / l).where(valid))
    co = np.log((c / o).where(valid))
    var_bar = 0.5 * (u ** 2) - _GK_COEFF * (co ** 2)
    mean_var = var_bar.rolling(int(window), min_periods=mp).mean()
    vol = np.sqrt((mean_var.clip(lower=0.0)) * float(annualization))
    if isinstance(vol, pd.Series) and vol.name is None:
        vol = vol.rename("garman_klass_vol")
    return vol


# ------------------------------------------------------------------------------------------------ Sleeve A Helpers
def _resolve_index_cols(columns: pd.Index, index_col: Union[str, Sequence[str], None]) -> list[int]:
    """Resolve `index_col` (single name, pair like ('BTC', 'ETH'), or '*USDT' alias) to column indices."""
    col_list = list(columns)
    if index_col is None:
        return []
    targets = [index_col] if isinstance(index_col, str) else list(index_col)
    resolved: list[int] = []
    for t in targets:
        if t in col_list:
            idx = col_list.index(t)
            if idx not in resolved:
                resolved.append(idx)
        elif f"{t}USDT" in col_list:
            idx = col_list.index(f"{t}USDT")
            if idx not in resolved:
                resolved.append(idx)
    return resolved


def _extract_causal_window(arr: np.ndarray, end_row: int, window: int, min_finite_frac: float = 0.80) -> Tuple[np.ndarray, np.ndarray]:
    """Return `(valid_col_indices, cleaned_submatrix)` for strictly causal slice `[end_row - window + 1, end_row]`."""
    sub = arr[end_row - window + 1 : end_row + 1]
    finite_mask = np.isfinite(sub)
    good_frac = finite_mask.mean(axis=0) >= min_finite_frac
    cand_cols = np.flatnonzero(good_frac)
    if len(cand_cols) == 0:
        return np.empty(0, dtype=int), np.empty((window, 0), dtype=float)
    mat = sub[:, cand_cols]
    # Replace isolated interior NaNs strictly within the causal window with 0.0
    mat = np.where(np.isfinite(mat), mat, 0.0)
    stds = np.std(mat, axis=0, ddof=1)
    non_const = np.isfinite(stds) & (stds > 1e-12)
    return cand_cols[non_const], mat[:, non_const]


def _causal_index_window_series(
    sub_full: np.ndarray,
    index_col_ids: list[int],
    valid_cols: np.ndarray,
    valid_mat: np.ndarray,
) -> Optional[np.ndarray]:
    """Compute strictly causal window index return series from resolved `index_col` or equal-weight fallback."""
    if index_col_ids:
        usable: list[np.ndarray] = []
        for cid in index_col_ids:
            col_slice = sub_full[:, cid]
            if np.isfinite(col_slice).mean() >= 0.80:
                cleaned = np.where(np.isfinite(col_slice), col_slice, 0.0)
                if float(np.std(cleaned, ddof=1)) > 1e-12:
                    usable.append(cleaned)
        if usable:
            idx_vec = np.mean(np.column_stack(usable), axis=1)
            if float(np.std(idx_vec, ddof=1)) > 1e-12:
                return idx_vec
    if valid_mat.shape[1] > 0:
        idx_vec = np.mean(valid_mat, axis=1)
        if float(np.std(idx_vec, ddof=1)) > 1e-12:
            return idx_vec
    return None


def causal_dispersion_metrics(
    returns_df: pd.DataFrame,
    index_col: Union[str, Sequence[str], None] = "BTC",
    window: int = 30,
    *,
    top_k: Optional[int] = None,
    top_frac: float = 0.20,
    annualization: float = ANNUALIZATION_DAYS,
    min_assets: int = 3,
    corr_high: float = 0.65,
    corr_low: float = 0.35,
    ar_high: float = 0.75,
    ar_low: float = 0.60,
    spread_min: float = 0.0,
) -> pd.DataFrame:
    """Strictly causal cross-asset correlation, PCA absorption ratio, and dispersion spread engine.

    At each bar t, reads ONLY `returns_df.iloc[t - window + 1 : t + 1]` and returns a DataFrame with:
      - `avg_pairwise_corr`: mean off-diagonal correlation across valid assets in window.
      - `absorption_ratio`: PCA top-k variance share of standardized correlation matrix C_t.
      - `index_vol`: annualised realized volatility of `index_col` (equal-weight fallback if absent).
      - `weighted_single_vol`: equal-weighted mean annualised realized volatility across single names.
      - `dispersion_spread`: `weighted_single_vol - index_vol` (vol-space dispersion spread).
      - `variance_spread`: `sum_i w_i * rv_i^2 - index_vol^2` (variance-swap dispersion spread).
      - `regime`: one of `IDIOSYNCRATIC_DISPERSION`, `NORMAL`, `MACRO_CONTAGION`.
    """
    if int(window) < 3:
        raise ValueError(f"window must be >= 3, got {window!r}")
    if not (math.isfinite(annualization) and annualization > 0.0):
        raise ValueError(f"annualization must be finite positive, got {annualization!r}")
    if not (0.0 < top_frac <= 1.0):
        raise ValueError(f"top_frac must be in (0, 1], got {top_frac!r}")
    if corr_low >= corr_high or ar_low >= ar_high:
        raise ValueError("low regime thresholds must be strictly less than high thresholds")

    n_rows = len(returns_df)
    idx = returns_df.index
    if n_rows == 0:
        return pd.DataFrame(
            columns=[
                "avg_pairwise_corr",
                "absorption_ratio",
                "index_vol",
                "weighted_single_vol",
                "dispersion_spread",
                "variance_spread",
                "regime",
            ],
            index=idx,
        )

    arr = returns_df.to_numpy(dtype=float)
    arr = np.where(np.isfinite(arr), arr, np.nan)
    index_col_ids = _resolve_index_cols(returns_df.columns, index_col)
    index_col_set = set(index_col_ids)
    sqrt_ann = math.sqrt(float(annualization))
    win = int(window)

    avg_corr_out = np.full(n_rows, np.nan, dtype=float)
    ar_out = np.full(n_rows, np.nan, dtype=float)
    idx_vol_out = np.full(n_rows, np.nan, dtype=float)
    single_vol_out = np.full(n_rows, np.nan, dtype=float)
    disp_spread_out = np.full(n_rows, np.nan, dtype=float)
    var_spread_out = np.full(n_rows, np.nan, dtype=float)
    regime_out = [REGIME_NORMAL] * n_rows

    for i in range(win - 1, n_rows):
        valid_cols, mat = _extract_causal_window(arr, i, win)
        n_valid = len(valid_cols)
        if n_valid < max(2, int(min_assets)):
            continue

        # 1. Sample correlation matrix & average pairwise correlation
        corr = np.corrcoef(mat, rowvar=False)
        corr = np.clip(0.5 * (corr + corr.T), -1.0, 1.0)
        np.fill_diagonal(corr, 1.0)
        avg_rho = float((np.sum(corr) - n_valid) / (n_valid * (n_valid - 1)))

        # 2. PCA absorption ratio on correlation matrix (rank-safe when N > window - 1)
        eigvals = np.linalg.eigvalsh(corr)
        eigvals = np.sort(np.maximum(eigvals, 0.0))[::-1]
        eff_rank = min(n_valid, win - 1)
        k = int(top_k) if top_k is not None else max(1, int(math.floor(float(top_frac) * eff_rank)))
        k = max(1, min(k, n_valid))
        ar_val = float(np.sum(eigvals[:k]) / float(n_valid))

        # 3. Index vol vs weighted single-name vol & variance spreads
        sub_full = arr[i - win + 1 : i + 1]
        idx_vec = _causal_index_window_series(sub_full, index_col_ids, valid_cols, mat)
        if idx_vec is None:
            continue
        idx_vol = float(np.std(idx_vec, ddof=1) * sqrt_ann)

        vols_valid = np.std(mat, axis=0, ddof=1) * sqrt_ann
        non_idx_mask = np.array([int(c) not in index_col_set for c in valid_cols], dtype=bool)
        single_vols = vols_valid[non_idx_mask] if int(non_idx_mask.sum()) >= 2 else vols_valid
        w_single_vol = float(np.mean(single_vols))
        w_single_var = float(np.mean(single_vols ** 2))

        disp_spread = w_single_vol - idx_vol
        var_spread = w_single_var - (idx_vol ** 2)

        avg_corr_out[i] = avg_rho
        ar_out[i] = ar_val
        idx_vol_out[i] = idx_vol
        single_vol_out[i] = w_single_vol
        disp_spread_out[i] = disp_spread
        var_spread_out[i] = var_spread

        if avg_rho >= corr_high or ar_val >= ar_high:
            regime_out[i] = REGIME_CONTAGION
        elif avg_rho <= corr_low and ar_val <= ar_low and disp_spread > spread_min:
            regime_out[i] = REGIME_DISPERSION
        else:
            regime_out[i] = REGIME_NORMAL

    return pd.DataFrame(
        {
            "avg_pairwise_corr": avg_corr_out,
            "absorption_ratio": ar_out,
            "index_vol": idx_vol_out,
            "weighted_single_vol": single_vol_out,
            "dispersion_spread": disp_spread_out,
            "variance_spread": var_spread_out,
            "regime": regime_out,
        },
        index=idx,
    )


def causal_rolling_betas(
    returns_df: pd.DataFrame,
    index_col: Union[str, Sequence[str], None] = "BTC",
    window: int = 30,
    *,
    beta_clip: Tuple[float, float] = (-3.0, 5.0),
) -> pd.DataFrame:
    """Strictly causal rolling OLS betas of every asset against `index_col` over `[t-window+1, t]`."""
    if int(window) < 3:
        raise ValueError(f"window must be >= 3, got {window!r}")
    n_rows, n_cols = returns_df.shape
    out = np.full((n_rows, n_cols), np.nan, dtype=float)
    if n_rows == 0 or n_cols == 0:
        return pd.DataFrame(out, index=returns_df.index, columns=returns_df.columns)

    arr = returns_df.to_numpy(dtype=float)
    arr = np.where(np.isfinite(arr), arr, np.nan)
    index_col_ids = _resolve_index_cols(returns_df.columns, index_col)
    win = int(window)
    lo_b, hi_b = float(beta_clip[0]), float(beta_clip[1])

    for i in range(win - 1, n_rows):
        valid_cols, mat = _extract_causal_window(arr, i, win)
        if len(valid_cols) == 0:
            continue
        sub_full = arr[i - win + 1 : i + 1]
        idx_vec = _causal_index_window_series(sub_full, index_col_ids, valid_cols, mat)
        if idx_vec is None:
            continue
        idx_c = idx_vec - np.mean(idx_vec)
        var_idx = float(np.dot(idx_c, idx_c))
        if not math.isfinite(var_idx) or var_idx <= 1e-18:
            continue
        mat_c = mat - np.mean(mat, axis=0, keepdims=True)
        covs = (idx_c[:, None] * mat_c).sum(axis=0)
        betas = np.clip(covs / var_idx, lo_b, hi_b)
        out[i, valid_cols] = betas
        if len(index_col_ids) == 1 and index_col_ids[0] in valid_cols:
            out[i, index_col_ids[0]] = 1.0

    return pd.DataFrame(out, index=returns_df.index, columns=returns_df.columns)


def _zscore_1d(vals: np.ndarray) -> np.ndarray:
    """Deterministic cross-sectional z-score with zero-variance protection."""
    n = len(vals)
    if n < 2:
        return np.zeros(n, dtype=float)
    finite = np.isfinite(vals)
    if int(finite.sum()) < 2:
        return np.zeros(n, dtype=float)
    sub = vals[finite]
    mu = float(np.mean(sub))
    sd = float(np.std(sub, ddof=0))
    if not math.isfinite(sd) or sd <= 1e-12:
        return np.zeros(n, dtype=float)
    out = np.zeros(n, dtype=float)
    out[finite] = np.clip((sub - mu) / sd, -4.0, 4.0)
    return out


def _project_beta_dollar_neutral_box(
    alpha: np.ndarray,
    betas: np.ndarray,
    max_coin: float,
    target_gross: float,
    max_gross: float,
    max_iters: int = 80,
) -> np.ndarray:
    """Project `alpha` onto `{1^T w = 0, beta^T w = 0} intersect [-max_coin, max_coin]^N` with gross <= max_gross.

    Uses orthonormal Gram-Schmidt subspace projection combined with Dykstra's alternating projection,
    followed by exact subspace polish and uniform rescaling so every constraint holds to machine precision.
    """
    n = len(alpha)
    if n < 2 or max_coin <= 0.0 or max_gross <= 0.0 or target_gross <= 0.0:
        return np.zeros(n, dtype=float)

    e1 = np.full(n, 1.0 / math.sqrt(float(n)), dtype=float)
    b_centered = betas - float(np.mean(betas))
    b_norm = float(np.linalg.norm(b_centered))
    use_e2 = b_norm > 1e-8 * math.sqrt(float(n))
    e2 = (b_centered / b_norm) if use_e2 else None

    if use_e2 and n < 3:
        # 2 independent linear equality constraints in 2 unknowns -> only w = 0 is feasible
        return np.zeros(n, dtype=float)

    def proj_subspace(v: np.ndarray) -> np.ndarray:
        res = v - float(np.dot(e1, v)) * e1
        if e2 is not None:
            res = res - float(np.dot(e2, res)) * e2
        return res

    u = proj_subspace(alpha.astype(float))
    l1 = float(np.sum(np.abs(u)))
    if not math.isfinite(l1) or l1 <= 1e-12:
        return np.zeros(n, dtype=float)

    x = u * (min(target_gross, max_gross) / l1)
    p = np.zeros(n, dtype=float)
    q = np.zeros(n, dtype=float)
    cap = float(max_coin)

    for _ in range(max_iters):
        y = proj_subspace(x + p)
        p = (x + p) - y
        x_new = np.clip(y + q, -cap, cap)
        q = (y + q) - x_new
        if float(np.max(np.abs(x_new - x))) < 1e-11:
            x = x_new
            break
        x = x_new

    # Exact subspace polish + uniform rescaling (uniform scaling preserves 1^T w = 0 and beta^T w = 0!)
    w = proj_subspace(x)
    max_abs = float(np.max(np.abs(w)))
    if max_abs > cap and max_abs > 0.0:
        w = w * (cap / max_abs)
    gross = float(np.sum(np.abs(w)))
    if gross > max_gross and gross > 0.0:
        w = w * (max_gross / gross)
    return w


def _regime_exposure_and_trend_mix(
    avg_rho: float,
    ar_val: float,
    disp_spread: float,
    regime: str,
    *,
    corr_low: float,
    corr_high: float,
    ar_low: float,
    ar_high: float,
    normal_floor: float = 0.55,
    contagion_floor: float = 0.15,
) -> Tuple[float, float]:
    """Map causal dispersion metrics smoothly to `(gross_mult, trend_mix)` in `[contagion_floor, 1.0] x [0, 1]`."""
    if not (math.isfinite(avg_rho) and math.isfinite(ar_val) and math.isfinite(disp_spread)):
        return 0.0, 0.0

    s_corr = min(1.0, max(0.0, (avg_rho - corr_low) / max(1e-9, corr_high - corr_low)))
    s_ar = min(1.0, max(0.0, (ar_val - ar_low) / max(1e-9, ar_high - ar_low)))
    stress = max(s_corr, s_ar)

    if regime == REGIME_DISPERSION:
        return 1.0, 0.0
    if regime == REGIME_CONTAGION:
        c_corr = min(1.0, max(0.0, (avg_rho - corr_high) / max(1e-9, 1.0 - corr_high)))
        c_ar = min(1.0, max(0.0, (ar_val - ar_high) / max(1e-9, 1.0 - ar_high)))
        intensity = max(c_corr, c_ar)
        gross_mult = normal_floor - (normal_floor - contagion_floor) * intensity
        trend_mix = 0.30 + 0.70 * intensity
        return max(contagion_floor, min(normal_floor, gross_mult)), min(1.0, max(0.0, trend_mix))

    # NORMAL regime: smooth interpolation between dispersion and contagion
    gross_mult = 1.0 - (1.0 - normal_floor) * stress
    if disp_spread <= 0.0:
        gross_mult *= 0.85
    trend_mix = 0.30 * stress
    return max(contagion_floor, min(1.0, gross_mult)), min(1.0, max(0.0, trend_mix))


def dispersion_allocation_weights(
    returns_df: pd.DataFrame,
    funding_df: Optional[pd.DataFrame],
    max_coin: float = 0.05,
    max_gross: float = 2.0,
    *,
    index_col: Union[str, Sequence[str], None] = "BTC",
    window: int = 30,
    mr_window: int = 5,
    funding_window: int = 7,
    funding_lag: int = 1,
    trend_window: int = 20,
    carry_weight: float = 0.55,
    corr_low: float = 0.35,
    corr_high: float = 0.65,
    ar_low: float = 0.60,
    ar_high: float = 0.75,
    contagion_floor: float = 0.15,
    annualization: float = ANNUALIZATION_DAYS,
) -> pd.DataFrame:
    """Strictly causal beta-neutral, dollar-neutral cross-sectional allocator gated by dispersion regime.

    At each bar t close (using ONLY returns <= t and funding <= t - funding_lag):
      - Allocates full dispersion budget to lagged funding carry + idiosyncratic mean-reversion during
        `IDIOSYNCRATIC_DISPERSION`.
      - Smoothly interpolates gross exposure and trend share in `NORMAL`.
      - Automatically cuts gross exposure smoothly toward `contagion_floor` and shifts toward
        beta-neutral crash-convexity relative trend during `MACRO_CONTAGION`.
      - Enforces `sum_i w_i = 0`, `sum_i beta_i w_i = 0`, `|w_i| <= max_coin`, `sum_i |w_i| <= max_gross`.
    """
    if max_coin <= 0.0 or not math.isfinite(max_coin):
        raise ValueError(f"max_coin must be finite positive, got {max_coin!r}")
    if max_gross <= 0.0 or not math.isfinite(max_gross):
        raise ValueError(f"max_gross must be finite positive, got {max_gross!r}")
    if not (0.0 <= carry_weight <= 1.0):
        raise ValueError(f"carry_weight must be in [0, 1], got {carry_weight!r}")
    if int(funding_lag) < 0:
        raise ValueError(f"funding_lag must be >= 0, got {funding_lag!r}")

    n_rows, n_cols = returns_df.shape
    out = np.zeros((n_rows, n_cols), dtype=float)
    if n_rows == 0 or n_cols < 3:
        return pd.DataFrame(out, index=returns_df.index, columns=returns_df.columns)

    metrics = causal_dispersion_metrics(
        returns_df,
        index_col=index_col,
        window=window,
        annualization=annualization,
        corr_high=corr_high,
        corr_low=corr_low,
        ar_high=ar_high,
        ar_low=ar_low,
    )
    betas_df = causal_rolling_betas(returns_df, index_col=index_col, window=window)

    arr_r = returns_df.to_numpy(dtype=float)
    arr_r = np.where(np.isfinite(arr_r), arr_r, np.nan)
    betas_arr = betas_df.to_numpy(dtype=float)
    index_col_ids = _resolve_index_cols(returns_df.columns, index_col)

    if funding_df is not None:
        f_aligned = funding_df.reindex(index=returns_df.index, columns=returns_df.columns).astype(float)
        if int(funding_lag) > 0:
            f_aligned = f_aligned.shift(int(funding_lag))
        f_min_p = max(1, min(3, int(funding_window)))
        f_mean = f_aligned.rolling(int(funding_window), min_periods=f_min_p).mean().to_numpy(dtype=float)
    else:
        f_mean = np.full((n_rows, n_cols), np.nan, dtype=float)

    avg_rho_arr = metrics["avg_pairwise_corr"].to_numpy(dtype=float)
    ar_arr = metrics["absorption_ratio"].to_numpy(dtype=float)
    disp_arr = metrics["dispersion_spread"].to_numpy(dtype=float)
    reg_arr = metrics["regime"].to_numpy()

    win = int(window)
    mr_w = max(1, min(int(mr_window), win))
    tr_w = max(1, min(int(trend_window), win))
    sqrt_ann = math.sqrt(float(annualization))

    for i in range(win - 1, n_rows):
        gross_mult, trend_mix = _regime_exposure_and_trend_mix(
            float(avg_rho_arr[i]),
            float(ar_arr[i]),
            float(disp_arr[i]),
            str(reg_arr[i]),
            corr_low=corr_low,
            corr_high=corr_high,
            ar_low=ar_low,
            ar_high=ar_high,
            contagion_floor=contagion_floor,
        )
        if gross_mult <= 0.0:
            continue

        valid_cols, mat = _extract_causal_window(arr_r, i, win)
        if len(valid_cols) < 3:
            continue
        b_valid = betas_arr[i, valid_cols]
        b_ok = np.isfinite(b_valid)
        if int(b_ok.sum()) < 3:
            continue
        valid_cols = valid_cols[b_ok]
        mat = mat[:, b_ok]
        b_valid = b_valid[b_ok]

        sub_full = arr_r[i - win + 1 : i + 1]
        idx_vec = _causal_index_window_series(sub_full, index_col_ids, valid_cols, mat)
        if idx_vec is None:
            continue

        vols = np.maximum(np.std(mat, axis=0, ddof=1) * sqrt_ann, 0.05)

        # Idiosyncratic short-term return over last mr_w bars (strictly <= i)
        resid_mr = mat[-mr_w:] - idx_vec[-mr_w:, None] * b_valid[None, :]
        cum_resid = np.sum(resid_mr, axis=0)
        z_mr = -_zscore_1d(cum_resid)

        # Lagged funding carry: short positive funding, long negative funding
        f_row = f_mean[i, valid_cols]
        has_funding = int(np.isfinite(f_row).sum()) >= 3
        z_carry = -_zscore_1d(f_row) if has_funding else np.zeros(len(valid_cols), dtype=float)
        eff_cw = float(carry_weight) if has_funding else 0.0
        a_disp = (eff_cw * z_carry + (1.0 - eff_cw) * z_mr) / vols

        # Crash-convexity cross-sectional relative trend over last tr_w bars
        cum_tr = np.sum(mat[-tr_w:], axis=0) / vols
        a_trend = _zscore_1d(cum_tr) / vols

        raw_alpha = (1.0 - trend_mix) * a_disp + trend_mix * a_trend

        # Project full book onto {1^T w = 0, beta^T w = 0} intersect [-max_coin, max_coin]^N
        n_v = len(valid_cols)
        target_full_gross = min(float(max_gross), 0.75 * float(n_v) * float(max_coin))
        w_full = _project_beta_dollar_neutral_box(
            raw_alpha,
            b_valid,
            max_coin=float(max_coin),
            target_gross=target_full_gross,
            max_gross=float(max_gross),
        )
        # Uniform regime scaling preserves exact dollar-neutrality, exact beta-neutrality, and caps
        out[i, valid_cols] = gross_mult * w_full

    return pd.DataFrame(out, index=returns_df.index, columns=returns_df.columns)


def backtest_dispersion_sleeve(
    returns_df: pd.DataFrame,
    funding_df: Optional[pd.DataFrame],
    weights_df: pd.DataFrame,
    *,
    taker_bp: float = HL_PERP_TAKER_BP,
    large_slip_bp: float = HL_SLIP_LARGE_BP,
    small_slip_bp: float = HL_SLIP_SMALL_BP,
    large_mask: Optional[pd.DataFrame] = None,
    cost_mult: float = 1.0,
    signal_lag: int = 0,
) -> pd.DataFrame:
    """Strictly causal daily perp backtester with Hyperliquid fees, tiered slippage, and funding.

    Weights decided at bar t close are held over (t -> t+1) when `signal_lag = 0` (or shifted by
    `1 + signal_lag` for late-execution stress tests). Sign convention (`GROUND_TRUTH.md` §1.1):
    a long pays positive funding (`funding_pnl = -held * funding`).
    """
    if int(signal_lag) < 0:
        raise ValueError(f"signal_lag must be >= 0, got {signal_lag!r}")
    if cost_mult < 0.0 or not math.isfinite(cost_mult):
        raise ValueError(f"cost_mult must be finite non-negative, got {cost_mult!r}")

    w = weights_df.reindex_like(returns_df).fillna(0.0).astype(float)
    r = returns_df.fillna(0.0).astype(float)
    f = (
        funding_df.reindex_like(returns_df).fillna(0.0).astype(float)
        if funding_df is not None
        else pd.DataFrame(0.0, index=returns_df.index, columns=returns_df.columns)
    )

    held = w.shift(1 + int(signal_lag)).fillna(0.0)
    # Rebalance turnover charged when held position changes (strictly causal at each bar t)
    turnover_df = held.diff().abs().fillna(held.abs())

    if large_mask is not None:
        is_large = large_mask.reindex_like(returns_df).fillna(False).to_numpy(dtype=bool)
        slip_bp = np.where(is_large, float(large_slip_bp), float(small_slip_bp))
    else:
        slip_bp = np.full(r.shape, float(small_slip_bp), dtype=float)

    side_bp = (float(taker_bp) + slip_bp) * float(cost_mult)
    price_pnl = (held * r).sum(axis=1)
    funding_pnl = (-held * f).sum(axis=1)
    gross_pnl = price_pnl + funding_pnl
    cost = (turnover_df.to_numpy(dtype=float) * side_bp * 1e-4).sum(axis=1)
    cost_s = pd.Series(cost, index=returns_df.index, name="cost")
    net_pnl = gross_pnl - cost_s

    return pd.DataFrame(
        {
            "price_pnl": price_pnl,
            "funding_pnl": funding_pnl,
            "gross_pnl": gross_pnl,
            "cost": cost_s,
            "net_pnl": net_pnl,
            "gross_exposure": held.abs().sum(axis=1),
            "net_exposure": held.sum(axis=1),
            "turnover": turnover_df.sum(axis=1),
        },
        index=returns_df.index,
    )


# ------------------------------------------------------------------------------------------------ Sleeve B: Black-Scholes & VRP
def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x * _INV_SQRT_2))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) * _INV_SQRT_2PI


@dataclass(frozen=True)
class BSGreeks:
    """Exact Black-Scholes European option price and Greeks."""

    price: float
    delta: float
    gamma: float
    vega: float
    theta: float


def bs_price_greeks(
    spot: float,
    strike: float,
    time_to_expiry: float,
    sigma: float,
    option_type: Literal["call", "put"],
    r: float = 0.0,
) -> BSGreeks:
    """Exact European Black-Scholes price and Greeks with clean zero-expiry / zero-vol limits.

    Units:
      - `time_to_expiry`: years (e.g., 30 / 365.0).
      - `sigma`: annualised implied volatility (e.g., 0.65 for 65%).
      - `vega`: dPrice / dSigma (per 1.00 = 100 vol points).
      - `theta`: dPrice / dT per year (negative for long options at r = 0).
    """
    if option_type not in ("call", "put"):
        raise ValueError(f"option_type must be 'call' or 'put', got {option_type!r}")
    if not (math.isfinite(spot) and spot > 0.0 and math.isfinite(strike) and strike > 0.0):
        raise ValueError(f"spot and strike must be finite positive, got spot={spot!r}, strike={strike!r}")
    if not (math.isfinite(time_to_expiry) and math.isfinite(sigma) and math.isfinite(r)):
        raise ValueError("time_to_expiry, sigma, and r must be finite")

    if time_to_expiry <= 0.0 or sigma <= 0.0:
        if option_type == "call":
            intrinsic = max(0.0, spot - strike)
            delta = 1.0 if spot > strike else (0.5 if spot == strike else 0.0)
        else:
            intrinsic = max(0.0, strike - spot)
            delta = -1.0 if spot < strike else (-0.5 if spot == strike else 0.0)
        return BSGreeks(price=intrinsic, delta=delta, gamma=0.0, vega=0.0, theta=0.0)

    sqt = math.sqrt(time_to_expiry)
    vol_sqt = sigma * sqt
    d1 = (math.log(spot / strike) + (r + 0.5 * sigma * sigma) * time_to_expiry) / vol_sqt
    d2 = d1 - vol_sqt
    disc = math.exp(-r * time_to_expiry)
    pdf1 = _norm_pdf(d1)

    if option_type == "call":
        nd1 = _norm_cdf(d1)
        nd2 = _norm_cdf(d2)
        price = spot * nd1 - strike * disc * nd2
        delta = nd1
        theta = -(spot * pdf1 * sigma) / (2.0 * sqt) - r * strike * disc * nd2
    else:
        n_md1 = _norm_cdf(-d1)
        n_md2 = _norm_cdf(-d2)
        price = strike * disc * n_md2 - spot * n_md1
        delta = _norm_cdf(d1) - 1.0
        theta = -(spot * pdf1 * sigma) / (2.0 * sqt) + r * strike * disc * n_md2

    gamma = pdf1 / (spot * vol_sqt)
    vega = spot * pdf1 * sqt
    return BSGreeks(price=max(0.0, price), delta=delta, gamma=gamma, vega=vega, theta=theta)


def bs_strike_for_delta(
    spot: float,
    time_to_expiry: float,
    sigma: float,
    target_delta: float,
    option_type: Literal["call", "put"] = "put",
    r: float = 0.0,
) -> float:
    """Invert Black-Scholes delta monotonically to find strike K matching `target_delta`.

    For `option_type == 'put'`, `target_delta` may be signed (e.g., `-0.15`) or positive magnitude
    (`0.15`); for `'call'`, `target_delta` must be in `(0.01, 0.99)`.
    """
    if option_type == "put":
        tgt = -abs(float(target_delta))
        if not (-0.99 <= tgt <= -0.01):
            raise ValueError(f"put target_delta magnitude must be in [0.01, 0.99], got {target_delta!r}")
    elif option_type == "call":
        tgt = float(target_delta)
        if not (0.01 <= tgt <= 0.99):
            raise ValueError(f"call target_delta must be in [0.01, 0.99], got {target_delta!r}")
    else:
        raise ValueError(f"option_type must be 'call' or 'put', got {option_type!r}")

    span = max(1.0, 6.0 * sigma * math.sqrt(max(time_to_expiry, 1e-6)))
    lo = spot * math.exp(-span)
    hi = spot * math.exp(span)
    for _ in range(64):
        mid = 0.5 * (lo + hi)
        d = bs_price_greeks(spot, mid, time_to_expiry, sigma, option_type, r).delta
        # Both call delta and put delta are strictly decreasing in strike K!
        if d > tgt:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def option_execution_cost(
    spot: float,
    option_price: float,
    contracts: float,
    *,
    fee_bp: float = DERIBIT_OPT_TAKER_BP,
    slip_bp: float = 5.0,
) -> float:
    """Deribit-realistic one-way option execution cost in USD (per equity unit when `contracts` is equity-scaled).

    Fee: `min(fee_bp * 1e-4 * spot, 12.5% * option_price)` (Deribit 3.5 bp taker / 1.5 bp maker notes).
    Slippage/half-spread: `(slip_bp * 1e-4) * (0.5 * spot + 40.0 * option_price)` (zero when `slip_bp == 0`).
    """
    if contracts <= 0.0 or option_price <= 0.0 or spot <= 0.0:
        return 0.0
    if fee_bp < 0.0 or slip_bp < 0.0:
        raise ValueError(f"fee_bp and slip_bp must be non-negative, got fee_bp={fee_bp!r}, slip_bp={slip_bp!r}")
    fee_unit = min(float(fee_bp) * 1e-4 * float(spot), DERIBIT_OPT_FEE_PREM_CAP * float(option_price))
    slip_unit = (float(slip_bp) * 1e-4) * (0.5 * float(spot) + 40.0 * float(option_price))
    return abs(float(contracts)) * (fee_unit + slip_unit)


def funding_implied_vol_proxy(
    funding: pd.Series,
    rv: pd.Series,
    *,
    beta_funding: float = 0.50,
    base_vrp: float = 0.05,
    annualization: float = ANNUALIZATION_DAYS,
    lag: int = 1,
    window: int = 7,
    min_vol: float = 0.10,
    max_vol: float = 3.00,
) -> pd.Series:
    """Strictly causal funding-implied volatility proxy bridging perp funding leverage and realized vol.

    Uses only funding through `t - lag` and causal `rv` through `t`:
        iv_proxy_t = clip(rv_t + base_vrp + beta_funding * |mean_W(f_{t-lag})| * annualization, min_vol, max_vol)
    """
    if int(lag) < 0:
        raise ValueError(f"lag must be >= 0, got {lag!r}")
    if int(window) < 1:
        raise ValueError(f"window must be >= 1, got {window!r}")
    rv_s = rv.astype(float)
    f_s = funding.reindex(rv_s.index).astype(float)
    if int(lag) > 0:
        f_s = f_s.shift(int(lag))
    f_avg = f_s.rolling(int(window), min_periods=1).mean().abs().fillna(0.0)
    iv_proxy = (rv_s + float(base_vrp) + float(beta_funding) * f_avg * float(annualization)).clip(
        lower=float(min_vol), upper=float(max_vol)
    )
    return iv_proxy.where(rv_s.notna() & np.isfinite(rv_s)).rename("funding_iv_proxy")


def simulate_vrp_overlay(
    close: pd.Series,
    iv_series: pd.Series,
    fee_bp: float = DERIBIT_OPT_TAKER_BP,
    slip_bp: float = 5.0,
    hedge_band: float = 0.10,
    *,
    open_: Optional[pd.Series] = None,
    high: Optional[pd.Series] = None,
    low: Optional[pd.Series] = None,
    rv_series: Optional[pd.Series] = None,
    rv_window: int = 30,
    short_rv_window: int = 7,
    tenor_days: int = 30,
    roll_dte: int = 7,
    vrp_min: float = 0.02,
    stress_rv_ratio: float = 1.50,
    crash_dd_trigger: float = -0.15,
    wing_delta: float = 0.15,
    wing_ratio: float = 1.5,
    notional_frac: float = 0.25,
    perp_fee_bp: Optional[float] = None,
    annualization: float = ANNUALIZATION_DAYS,
    r: float = 0.0,
) -> pd.DataFrame:
    """Strictly causal delta-hedged Black-Scholes VRP simulator with crash-convexity wing protection.

    Structure (per $1 of portfolio equity, scaled by `notional_frac`):
      - `CARRY_VRP`: short 1x ATM straddle (30 DTE, rolled at `roll_dte`) + long `wing_ratio` x
        `wing_delta` OTM crash put, delta-hedged via underlying within a Whalley-Wilmott reflecting
        no-trade band `hedge_band`.
      - `CRASH_CONVEXITY`: triggered causally on short-window RV spike or trailing 14d drawdown <=
        `crash_dd_trigger`. Closes short straddle and unwinds delta hedge immediately; retains only
        the long OTM crash put (monetized once |delta| >= 0.50).
      - `FLAT`: VRP below `vrp_min` (or warmup / invalid bar); zero short gamma and zero hedge.

    Causal RV estimator priority: explicit `rv_series` -> Garman-Klass (`open_, high, low, close`) ->
    Parkinson (`high, low`) -> close-to-close log-return volatility.
    """
    if fee_bp < 0.0 or not math.isfinite(fee_bp):
        raise ValueError(f"fee_bp must be finite non-negative, got {fee_bp!r}")
    if slip_bp < 0.0 or not math.isfinite(slip_bp):
        raise ValueError(f"slip_bp must be finite non-negative, got {slip_bp!r}")
    if hedge_band < 0.0 or not math.isfinite(hedge_band):
        raise ValueError(f"hedge_band must be finite non-negative, got {hedge_band!r}")
    if wing_ratio < 0.0 or not math.isfinite(wing_ratio):
        raise ValueError(f"wing_ratio must be finite non-negative, got {wing_ratio!r}")
    if notional_frac <= 0.0 or not math.isfinite(notional_frac):
        raise ValueError(f"notional_frac must be finite positive, got {notional_frac!r}")
    if int(tenor_days) <= int(roll_dte) or int(roll_dte) < 1:
        raise ValueError("require tenor_days > roll_dte >= 1")

    s_ser = close.astype(float)
    iv_ser = iv_series.reindex(s_ser.index).astype(float)
    n = len(s_ser)
    idx = s_ser.index
    if n == 0:
        return pd.DataFrame(
            columns=[
                "rv",
                "iv",
                "vrp",
                "regime",
                "straddle_pnl",
                "wing_pnl",
                "hedge_pnl",
                "gross_pnl",
                "option_cost",
                "hedge_cost",
                "total_cost",
                "net_pnl",
                "net_delta",
                "net_gamma",
                "hedge_turnover",
                "equity",
            ],
            index=idx,
        )

    # Strictly causal long & short realized volatility estimators
    log_ret = np.log(s_ser.where(s_ser > 0.0)).diff()
    if rv_series is not None:
        rv_long = rv_series.reindex(idx).astype(float)
    elif open_ is not None and high is not None and low is not None:
        rv_long = garman_klass_vol(open_, high, low, s_ser, rv_window, annualization=annualization)
    elif high is not None and low is not None:
        rv_long = parkinson_vol(high, low, rv_window, annualization=annualization)
    else:
        rv_long = log_ret.rolling(int(rv_window), min_periods=max(5, int(rv_window) // 2)).std() * math.sqrt(float(annualization))

    rv_short = log_ret.rolling(int(short_rv_window), min_periods=max(3, int(short_rv_window) - 2)).std() * math.sqrt(
        float(annualization)
    )
    roll_max_14 = s_ser.where(s_ser > 0.0).rolling(14, min_periods=5).max()
    dd_14 = s_ser / roll_max_14 - 1.0

    s_arr = s_ser.to_numpy(dtype=float)
    iv_arr = iv_ser.to_numpy(dtype=float)
    rv_l_arr = rv_long.to_numpy(dtype=float)
    rv_s_arr = rv_short.to_numpy(dtype=float)
    dd_arr = dd_14.to_numpy(dtype=float)

    eff_perp_fee = float(fee_bp) if perp_fee_bp is None else float(perp_fee_bp)
    hedge_rate = (eff_perp_fee + float(slip_bp)) * 1e-4
    ann = float(annualization)
    n_frac = float(notional_frac)

    straddle_pnl_arr = np.zeros(n, dtype=float)
    wing_pnl_arr = np.zeros(n, dtype=float)
    hedge_pnl_arr = np.zeros(n, dtype=float)
    opt_cost_arr = np.zeros(n, dtype=float)
    hedge_cost_arr = np.zeros(n, dtype=float)
    net_delta_arr = np.zeros(n, dtype=float)
    net_gamma_arr = np.zeros(n, dtype=float)
    hedge_turn_arr = np.zeros(n, dtype=float)
    regime_out = [VRP_REGIME_FLAT] * n

    # Open legs: (strike, remaining_dte_days, contract_units_per_dollar_equity)
    straddle: Optional[Tuple[float, int, float]] = None
    wing: Optional[Tuple[float, int, float]] = None
    hedge_units: float = 0.0

    for i in range(n):
        s_now = float(s_arr[i])
        iv_now = float(iv_arr[i])
        rv_l = float(rv_l_arr[i])
        rv_s = float(rv_s_arr[i])
        dd_now = float(dd_arr[i])

        valid_now = math.isfinite(s_now) and s_now > 0.0 and math.isfinite(iv_now) and iv_now > 0.0

        # 1. Mark-to-market PnL over (i-1 -> i) from positions held at bar i-1 close
        if i > 0 and valid_now:
            s_prev = float(s_arr[i - 1])
            iv_prev = float(iv_arr[i - 1])
            if math.isfinite(s_prev) and s_prev > 0.0 and math.isfinite(iv_prev) and iv_prev > 0.0:
                if straddle is not None:
                    k_s, dte_s, u_s = straddle
                    p_old = (
                        bs_price_greeks(s_prev, k_s, dte_s / ann, iv_prev, "call", r).price
                        + bs_price_greeks(s_prev, k_s, dte_s / ann, iv_prev, "put", r).price
                    )
                    dte_s_new = max(0, dte_s - 1)
                    p_new = (
                        bs_price_greeks(s_now, k_s, dte_s_new / ann, iv_now, "call", r).price
                        + bs_price_greeks(s_now, k_s, dte_s_new / ann, iv_now, "put", r).price
                    )
                    straddle_pnl_arr[i] = -u_s * (p_new - p_old)
                    straddle = (k_s, dte_s_new, u_s)

                if wing is not None:
                    k_w, dte_w, u_w = wing
                    p_old = bs_price_greeks(s_prev, k_w, dte_w / ann, iv_prev, "put", r).price
                    dte_w_new = max(0, dte_w - 1)
                    p_new = bs_price_greeks(s_now, k_w, dte_w_new / ann, iv_now, "put", r).price
                    wing_pnl_arr[i] = u_w * (p_new - p_old)
                    wing = (k_w, dte_w_new, u_w)

                if hedge_units != 0.0:
                    hedge_pnl_arr[i] = hedge_units * (s_now - s_prev)

        if not valid_now:
            regime_out[i] = VRP_REGIME_FLAT
            continue

        # 2. Strictly causal regime classification at bar i close (governs i -> i+1)
        if not (math.isfinite(rv_l) and rv_l > 0.0):
            reg = VRP_REGIME_FLAT
        else:
            rv_spike = math.isfinite(rv_s) and (rv_s > float(stress_rv_ratio) * rv_l)
            dd_crash = math.isfinite(dd_now) and (dd_now <= float(crash_dd_trigger))
            if rv_spike or dd_crash:
                reg = VRP_REGIME_CRASH
            elif (iv_now - rv_l) >= float(vrp_min):
                reg = VRP_REGIME_CARRY
            else:
                reg = VRP_REGIME_FLAT
        regime_out[i] = reg

        opt_cost = 0.0
        h_cost = 0.0
        h_turn = 0.0

        # 3. Close / roll / open short ATM straddle
        if straddle is not None and (reg != VRP_REGIME_CARRY or straddle[1] <= int(roll_dte)):
            k_s, dte_s, u_s = straddle
            c_px = bs_price_greeks(s_now, k_s, dte_s / ann, iv_now, "call", r).price
            p_px = bs_price_greeks(s_now, k_s, dte_s / ann, iv_now, "put", r).price
            opt_cost += option_execution_cost(s_now, c_px, u_s, fee_bp=fee_bp, slip_bp=slip_bp)
            opt_cost += option_execution_cost(s_now, p_px, u_s, fee_bp=fee_bp, slip_bp=slip_bp)
            straddle = None

        if straddle is None and reg == VRP_REGIME_CARRY:
            k_new = s_now
            u_new = n_frac / s_now
            c_px = bs_price_greeks(s_now, k_new, int(tenor_days) / ann, iv_now, "call", r).price
            p_px = bs_price_greeks(s_now, k_new, int(tenor_days) / ann, iv_now, "put", r).price
            opt_cost += option_execution_cost(s_now, c_px, u_new, fee_bp=fee_bp, slip_bp=slip_bp)
            opt_cost += option_execution_cost(s_now, p_px, u_new, fee_bp=fee_bp, slip_bp=slip_bp)
            straddle = (k_new, int(tenor_days), u_new)

        # 4. Close / monetize / roll / open long crash-convexity put wing
        if wing is not None:
            k_w, dte_w, u_w = wing
            g_w = bs_price_greeks(s_now, k_w, dte_w / ann, iv_now, "put", r)
            monetize = abs(g_w.delta) >= 0.50
            if reg == VRP_REGIME_FLAT or dte_w <= int(roll_dte) or monetize:
                opt_cost += option_execution_cost(s_now, g_w.price, u_w, fee_bp=fee_bp, slip_bp=slip_bp)
                wing = None

        if wing is None and wing_ratio > 0.0 and reg in (VRP_REGIME_CARRY, VRP_REGIME_CRASH):
            k_w_new = bs_strike_for_delta(s_now, int(tenor_days) / ann, iv_now, -abs(float(wing_delta)), "put", r)
            u_w_new = float(wing_ratio) * n_frac / s_now
            p_w_open = bs_price_greeks(s_now, k_w_new, int(tenor_days) / ann, iv_now, "put", r).price
            opt_cost += option_execution_cost(s_now, p_w_open, u_w_new, fee_bp=fee_bp, slip_bp=slip_bp)
            wing = (k_w_new, int(tenor_days), u_w_new)

        # 5. Portfolio option Greeks & Whalley-Wilmott band delta hedge
        opt_delta = 0.0
        opt_gamma = 0.0
        if straddle is not None:
            k_s, dte_s, u_s = straddle
            gc = bs_price_greeks(s_now, k_s, dte_s / ann, iv_now, "call", r)
            gp = bs_price_greeks(s_now, k_s, dte_s / ann, iv_now, "put", r)
            opt_delta += -u_s * (gc.delta + gp.delta)
            opt_gamma += -u_s * (gc.gamma + gp.gamma)
        if wing is not None:
            k_w, dte_w, u_w = wing
            gw = bs_price_greeks(s_now, k_w, dte_w / ann, iv_now, "put", r)
            opt_delta += u_w * gw.delta
            opt_gamma += u_w * gw.gamma

        norm_scale = n_frac / s_now
        if straddle is None:
            # Unwind delta hedge completely when not short the ATM straddle (keeps CRASH_CONVEXITY unhedged)
            dh = -hedge_units
        else:
            err = (opt_delta + hedge_units) / norm_scale
            band = float(hedge_band)
            if err > band:
                dh = -(err - band) * norm_scale
            elif err < -band:
                dh = -(err + band) * norm_scale
            else:
                dh = 0.0

        if abs(dh) > 0.0:
            h_turn = abs(dh) * s_now
            h_cost = h_turn * hedge_rate
            hedge_units += dh

        opt_cost_arr[i] = opt_cost
        hedge_cost_arr[i] = h_cost
        hedge_turn_arr[i] = h_turn
        net_delta_arr[i] = (opt_delta + hedge_units) / norm_scale
        net_gamma_arr[i] = opt_gamma * (s_now * s_now) * 0.01

    gross_pnl = straddle_pnl_arr + wing_pnl_arr + hedge_pnl_arr
    total_cost = opt_cost_arr + hedge_cost_arr
    net_pnl = gross_pnl - total_cost
    equity = np.cumprod(np.maximum(0.0, 1.0 + net_pnl))

    return pd.DataFrame(
        {
            "rv": rv_l_arr,
            "iv": iv_arr,
            "vrp": iv_arr - rv_l_arr,
            "regime": regime_out,
            "straddle_pnl": straddle_pnl_arr,
            "wing_pnl": wing_pnl_arr,
            "hedge_pnl": hedge_pnl_arr,
            "gross_pnl": gross_pnl,
            "option_cost": opt_cost_arr,
            "hedge_cost": hedge_cost_arr,
            "total_cost": total_cost,
            "net_pnl": net_pnl,
            "net_delta": net_delta_arr,
            "net_gamma": net_gamma_arr,
            "hedge_turnover": hedge_turn_arr,
            "equity": equity,
        },
        index=idx,
    )


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   R2 Box-Stress Throttle + Deribit Friday 08:00 UTC Gamma-Pin Awareness +
#   European-Only Box Guard + O4 Manipulation Veto
# ---------------------------------------------------------------------------

_W33_RISK_REDUCTION_INTENTS = frozenset({
    "REDUCE_ONLY",
    "HALT",
    "FLATTEN",
    "EMERGENCY_CLOSE",
    "STOP_EXIT",
    "CLOSE",
    "DELEVER",
    "RISK_REDUCTION",
})


def _w33_rat_norm(num: int, den: int) -> Tuple[int, int]:
    if den == 0:
        raise ValueError("Zero denominator in exact rational arithmetic")
    if den < 0:
        num, den = -num, -den
    if num == 0:
        return 0, 1
    g = math.gcd(abs(num), den)
    return num // g, den // g


def _w33_parse_dec_str(raw: str, name: str) -> Tuple[int, int]:
    s = raw.strip()
    if not s:
        raise ValueError(f"{name} cannot be empty")
    if s.lower() in ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"):
        raise ValueError(f"{name} must be finite, got {raw!r}")
    sign = -1 if s[0] == "-" else 1
    if s[0] in "+-":
        s = s[1:]
    if not s:
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    exp = 0
    if "e" in s or "E" in s:
        idx = s.lower().find("e")
        mant, exp_s = s[:idx], s[idx + 1 :]
        try:
            exp = int(exp_s)
        except ValueError as exc:
            raise ValueError(f"{name} has invalid exponent: {raw!r}") from exc
    else:
        mant = s
    if mant.count(".") > 1:
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    int_p, frac_p = mant.split(".", 1) if "." in mant else (mant, "")
    digits = int_p + frac_p
    if not digits or not digits.isdigit():
        raise ValueError(f"{name} is not a valid decimal: {raw!r}")
    scale_exp = exp - len(frac_p)
    num = sign * int(digits)
    if scale_exp >= 0:
        return _w33_rat_norm(num * (10**scale_exp), 1)
    return _w33_rat_norm(num, 10 ** (-scale_exp))


def _w33_parse_rat(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
) -> Tuple[int, int]:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, (int, np.integer)):
        num, den = int(value), 1
    elif hasattr(value, "is_finite") and hasattr(value, "as_integer_ratio"):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = value.as_integer_ratio()
    elif isinstance(value, str):
        num, den = _w33_parse_dec_str(value, name)
    elif isinstance(value, (float, np.floating)):
        fv = float(value)
        if not math.isfinite(fv):
            raise ValueError(f"{name} must be finite, got {value!r}")
        num, den = _w33_parse_dec_str(repr(fv), name)
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}")
    num, den = _w33_rat_norm(num, den)
    if not allow_negative and num < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    if not allow_zero and num == 0:
        raise ValueError(f"{name} must be non-zero, got {value!r}")
    return num, den


def _w33_rat_mul(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return _w33_rat_norm(a[0] * b[0], a[1] * b[1])


def _w33_rat_cmp(a: Tuple[int, int], b: Tuple[int, int]) -> int:
    lhs = a[0] * b[1]
    rhs = b[0] * a[1]
    return -1 if lhs < rhs else (1 if lhs > rhs else 0)


def _w33_rat_min(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return a if _w33_rat_cmp(a, b) <= 0 else b


def _w33_rat_str(r: Tuple[int, int], places: int = 4) -> str:
    num, den = r
    neg = num < 0
    abs_n = abs(num)
    scale = 10**places
    q, rem = divmod(abs_n * scale, den)
    if 2 * rem > den or (2 * rem == den and (q % 2 == 1)):
        q += 1
    if q == 0:
        return "0"
    whole, frac = divmod(q, scale)
    prefix = "-" if neg else ""
    if places == 0 or frac == 0:
        return f"{prefix}{whole}"
    return f"{prefix}{whole}.{str(frac).rjust(places, '0').rstrip('0')}"


def _w33_check_clock(
    telemetry_ts_ms: Optional[int],
    now_ms: Optional[int],
    max_age_ms: int,
) -> Tuple[bool, Optional[int], str]:
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms < 0:
        raise ValueError(f"max_age_ms must be non-negative int, got {max_age_ms!r}")
    if telemetry_ts_ms is None and now_ms is None:
        return True, None, "CLOCK_NOT_SUPPLIED"
    if telemetry_ts_ms is None or now_ms is None:
        return False, None, "INCOMPLETE_TELEMETRY_CLOCK"
    if isinstance(telemetry_ts_ms, bool) or not isinstance(telemetry_ts_ms, int) or telemetry_ts_ms < 0:
        raise ValueError(f"telemetry_ts_ms must be non-negative int, got {telemetry_ts_ms!r}")
    if isinstance(now_ms, bool) or not isinstance(now_ms, int) or now_ms < 0:
        raise ValueError(f"now_ms must be non-negative int, got {now_ms!r}")
    age_ms = now_ms - telemetry_ts_ms
    if age_ms < 0:
        return False, age_ms, "FUTURE_TELEMETRY_FAIL_CLOSED"
    if age_ms > max_age_ms:
        return False, age_ms, "STALE_TELEMETRY_FAIL_CLOSED"
    return True, age_ms, "FRESH"


def apply_wave33_infra_overlay(
    *,
    exposure_mode: str = "SHORT_DISPERSION_VRP",
    base_notional_usd: Any = "10000",
    exercise_style: str = "EUROPEAN",
    offshore_equity_share: Any = "0.15",
    box_spread_over_tbill_bp: Optional[Any] = "30",
    hours_to_friday_0800_utc: Any = "24.0",
    distance_to_max_pain_pct: Any = "0.03",
    pin_window_hours: Any = "6.0",
    pin_proximity_pct: Any = "0.015",
    o4_manipulation_veto: bool = False,
    o4_manipulation_score: Any = "0",
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `vol_dispersion_rv`.

    Enforces:
      - European-only option & box guard (rejects American early-assignment risk)
      - Deribit <= 25% offshore equity cap
      - R2 box-stress throttle (>=60/100/130 bp) blocking short-VRP under stress/crisis
      - Deribit Friday 08:00 UTC expiry gamma-pin awareness & short-gamma block within <= 2h
      - O4 manipulation radar veto & unconditional risk-reduction immunity
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: vol_dispersion_rv refuses live=True")
    if not isinstance(reduce_only, bool) or not isinstance(o4_manipulation_veto, bool):
        raise ValueError("reduce_only and o4_manipulation_veto must be bool")

    exp_norm = str(exposure_mode or "SHORT_DISPERSION_VRP").strip().upper()
    if exp_norm not in ("SHORT_DISPERSION_VRP", "LONG_DISPERSION", "CRASH_CONVEXITY"):
        raise ValueError(f"Unsupported exposure_mode {exposure_mode!r}")
    style_norm = str(exercise_style or "").strip().upper()

    notional_r = _w33_parse_rat(base_notional_usd, "base_notional_usd", allow_negative=False)
    offshore_r = _w33_parse_rat(offshore_equity_share, "offshore_equity_share", allow_negative=False)
    if _w33_rat_cmp(offshore_r, (1, 1)) > 0:
        raise ValueError("offshore_equity_share must lie in [0, 1]")
    box_r = None if box_spread_over_tbill_bp is None else _w33_parse_rat(box_spread_over_tbill_bp, "box_spread_over_tbill_bp", allow_negative=True)
    hrs_fri_r = _w33_parse_rat(hours_to_friday_0800_utc, "hours_to_friday_0800_utc", allow_negative=False)
    dist_pin_r = _w33_parse_rat(distance_to_max_pain_pct, "distance_to_max_pain_pct", allow_negative=False)
    win_hrs_r = _w33_parse_rat(pin_window_hours, "pin_window_hours", allow_negative=False, allow_zero=False)
    prox_r = _w33_parse_rat(pin_proximity_pct, "pin_proximity_pct", allow_negative=False, allow_zero=False)
    o4_r = _w33_parse_rat(o4_manipulation_score, "o4_manipulation_score", allow_negative=False)
    if _w33_rat_cmp(o4_r, (1, 1)) > 0:
        raise ValueError("o4_manipulation_score must lie in [0, 1]")

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)

    if box_r is None:
        stress_regime = "MISSING_BOX_STRESS_FAIL_CLOSED"
        stress_mult_r = (1, 2)
        allow_short_vrp = False
    elif _w33_rat_cmp(box_r, (130, 1)) >= 0:
        stress_regime = "CRISIS"
        stress_mult_r = (1, 4)
        allow_short_vrp = False
    elif _w33_rat_cmp(box_r, (100, 1)) >= 0:
        stress_regime = "STRESS"
        stress_mult_r = (1, 2)
        allow_short_vrp = False
    elif _w33_rat_cmp(box_r, (60, 1)) >= 0:
        stress_regime = "ELEVATED"
        stress_mult_r = (3, 4)
        allow_short_vrp = True
    else:
        stress_regime = "NORMAL"
        stress_mult_r = (1, 1)
        allow_short_vrp = True

    in_pin_window = _w33_rat_cmp(hrs_fri_r, win_hrs_r) <= 0
    near_max_pain = _w33_rat_cmp(dist_pin_r, prox_r) <= 0
    gamma_pin_active = bool(in_pin_window and near_max_pain)
    gamma_pin_imminent = bool(gamma_pin_active and _w33_rat_cmp(hrs_fri_r, (2, 1)) <= 0)
    if gamma_pin_imminent:
        pin_mult_r = (0, 1) if exp_norm == "SHORT_DISPERSION_VRP" else (35, 100)
    elif gamma_pin_active:
        pin_mult_r = (35, 100)
    elif in_pin_window:
        pin_mult_r = (3, 4)
    else:
        pin_mult_r = (1, 1)

    o4_triggered = bool(o4_manipulation_veto or _w33_rat_cmp(o4_r, (70, 100)) >= 0)
    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)
    if o4_triggered:
        raw_vetoes.append("O4_MANIPULATION_SELF_DEFENCE")
    if style_norm != "EUROPEAN":
        raw_vetoes.append("AMERICAN_OPTION_ASSIGNMENT_RISK")
    if _w33_rat_cmp(offshore_r, (1, 4)) > 0:
        raw_vetoes.append("DERIBIT_OFFSHORE_EQUITY_CAP_EXCEEDED")
    if exp_norm == "SHORT_DISPERSION_VRP" and not allow_short_vrp:
        raw_vetoes.append(
            "R2_CRISIS_SHORT_VOL_BLOCKED"
            if stress_regime == "CRISIS"
            else (
                "R2_STRESS_SHORT_VOL_BLOCKED"
                if stress_regime == "STRESS"
                else "MISSING_R2_BOX_STRESS_SHORT_VOL_BLOCKED"
            )
        )
    if gamma_pin_imminent and exp_norm == "SHORT_DISPERSION_VRP":
        raw_vetoes.append("DERIBIT_FRIDAY_0800_GAMMA_PIN_BLOCK")

    combined_mult_r = _w33_rat_min(stress_mult_r, pin_mult_r)

    if risk_red:
        allowed = True
        eff_mult_r = (1, 1)
        veto_reasons: List[str] = []
        bypassed_vetoes = list(raw_vetoes)
        action = f"ALLOW_{intent}"
    else:
        allowed = len(raw_vetoes) == 0
        eff_mult_r = combined_mult_r if allowed else (0, 1)
        veto_reasons = list(raw_vetoes)
        bypassed_vetoes = []
        action = "ALLOW_EUROPEAN_VOL_DISPERSION" if allowed else "BLOCKED_ENTRY"

    eff_notional_r = _w33_rat_mul(notional_r, eff_mult_r)

    return {
        "strategy": "vol_dispersion_rv",
        "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "exposure_mode": exp_norm,
        "exercise_style": style_norm,
        "offshore_equity_share": _w33_rat_str(offshore_r, 4),
        "order_intent": intent,
        "reduce_only": risk_red,
        "risk_reduction_bypass": risk_red,
        "allowed": allowed,
        "action": action,
        "box_stress_regime": stress_regime,
        "box_spread_over_tbill_bp": None if box_r is None else _w33_rat_str(box_r, 4),
        "hours_to_friday_0800_utc": _w33_rat_str(hrs_fri_r, 4),
        "distance_to_max_pain_pct": _w33_rat_str(dist_pin_r, 6),
        "gamma_pin_window_active": in_pin_window,
        "gamma_pin_active": gamma_pin_active,
        "gamma_pin_imminent": gamma_pin_imminent,
        "o4_veto_active": o4_triggered,
        "effective_size_mult": _w33_rat_str(eff_mult_r, 4),
        "base_notional_usd": _w33_rat_str(notional_r, 4),
        "effective_notional_usd": _w33_rat_str(eff_notional_r, 4),
        "telemetry_fresh": is_fresh,
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "veto_reasons": veto_reasons,
        "bypassed_vetoes": bypassed_vetoes,
    }
