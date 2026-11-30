"""Cross-Sectional Statistical Arbitrage: Rolling PCA Eigenportfolio Residual
Mean-Reversion & Cointegration Engine (`stat_arb_pca`).

Mathematical Specification (`docs/pending/STRAT_STAT_ARB_PCA.md`; `docs/GROUND_TRUTH.md` §0, §1, §4, §5, §6)
-------------------------------------------------------------------------------------------------------------
1. Strictly Causal Rolling PCA Eigenportfolios (`fit_causal_pca_residuals`):
   - Over a strictly past window `R` of shape `(W, N)` (lagged by 1 bar relative to decision bar `t`),
     identify valid assets with finite returns across all `W` bars and sample std `sigma_j > 1e-12`.
   - Standardize valid assets: `Z = (R_sub - mu) / sigma`.
   - Thin SVD `Z = U * diag(s) * V^T` with canonical sign disambiguation (largest-magnitude entry of
     each right singular vector is strictly positive, ensuring bit-for-bit determinism across LAPACK).
   - Top `K_eff = min(K, M - 1, W - 1)` eigenportfolios:
       eigenportfolio weights:  Q_K = diag(1 / sigma) @ V_K
       factor realizations:     F   = Z @ V_K = U_K * s_K
       raw factor loadings:     B   = diag(sigma) @ V_K
       explained variance:      EVR = s_K^2 / sum(s^2)
       in-window residuals:     eps = (Z - F @ V_K^T) * sigma
   - Out-of-sample projection at bar `t` uses ONLY the lagged `(mu, sigma, V_K)` from `[t-W, ..., t-1]`:
       z_t   = (r_t - mu) / sigma   (0 for suddenly missing assets)
       f_t   = V_K^T @ z_t
       eps_t = sigma * (z_t - V_K @ f_t)

2. Closed-Form OLS AR(1) Ornstein-Uhlenbeck Estimator (`estimate_ou_params`):
   - On cumulative residual series `X_0, ..., X_{T-1}` over bar spacing `dt_hours`:
       X_n = a + b * X_{n-1} + zeta_n
   - When `1e-9 < b < 1 - 1e-9`:
       kappa       = -ln(b) / dt_hours                     [1 / hour]
       half_life_h = ln(2) / kappa                         [hours]
       mu          = a / (1 - b)                           [equilibrium level]
       sigma_eq    = sigma_zeta / sqrt(1 - b^2)            [equilibrium std]
       s_score     = (X_last - mu) / sigma_eq
   - `is_mean_reverting` strictly requires `0 < b < 1`, finite `sigma_eq > 1e-12`, and
     `min_half_life_h <= half_life_h <= max_half_life_h` (plus optional DF t-stat gate).

3. Engle-Granger Cointegration Screen & CUSUM Filter (`engle_granger_screen`):
   - Log-price OLS hedge ratio `ln P_a = alpha + beta * ln P_b + u_t`.
   - Pure-numpy Dickey-Fuller regression `du_t = c + gamma * u_{t-1} + e_t`, `t_DF = gamma / SE(gamma)`.
   - Xiao-Phillips OLS-residual HAC-CUSUM Brownian bridge statistic with Bartlett long-run std `omega`:
       W_m = (1 / (omega * sqrt(T))) * sum_{k=1..m} u_k,   CUSUM = max_m |W_m| <= 1.36.

4. Portfolio Construction & Neutrality-Preserving Turnover Throttling (`generate_stat_arb_weights`):
   - Hysteresis entry/exit: short if `s >= +entry_s`, long if `s <= -entry_s`, exit inside `exit_s`
     or when mean reversion breaks.
   - Dykstra projection enforces simultaneous dollar neutrality (`|sum(w)| < 1e-9`), lagged PCA
     factor neutrality (`B_K^T w ~ 0`), per-coin cap (`|w_j| <= max_coin_weight`), and gross cap
     (`sum(|w|) <= gross_cap`).
   - Exact KKT bisection absorbs frozen-coin (`|dw| < min_trade_delta`) net imbalance strictly inside
     the trading set without breaking dollar neutrality or caps.

5. Causal Bar-by-Bar Execution & Realism (`simulate_stat_arb`):
   - Weights `w(t)` decided at bar `t` execute at bar `t+1` (`held(t+1) = w(t)`), paying Hyperliquid
     base-tier fee (`4.5 bp` taker / `1.5 bp` maker) + bid/ask half-spread (`2.0 bp`) on turnover,
     accruing hourly funding (`-held * funding`, long pays positive), and charging delisting penalties.
   - Reports equity curve, turnover, net/gross Sharpe, Sortino, Max DD, Calmar, PSR, firm-wide DSR
     (Bailey & Lopez de Prado 2014), and purged chronological walk-forward fold diagnostics.

Pure Python stdlib + numpy/pandas ONLY. Zero I/O, zero network, zero order routing.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True
import pandas as pd
from apex.trials import REGISTRY_TRIALS

# Hyperliquid base-tier perp fee schedule and APEX risk/research defaults
# (docs/GROUND_TRUTH.md §1.1, §4, §5).
HL_PERP_TAKER_BP: float = 4.5
HL_PERP_MAKER_BP: float = 1.5
DEFAULT_HALF_SPREAD_BP: float = 2.0
DEFAULT_DELIST_PENALTY_BP: float = 100.0
FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS
FIRM_SR_SD_ANN: float = 0.91
HOURS_PER_YEAR: float = 8_760.0
EULER_GAMMA: float = 0.5772156649015329
_EPS: float = 1e-12


# ---------------------------------------------------------------------------
# Pure-stdlib statistical primitives (no scipy dependency)
# ---------------------------------------------------------------------------


def _norm_cdf(x: float) -> float:
    """Standard normal CDF via math.erf."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Standard normal inverse CDF (Acklam minimax rational approximation + Halley polish)."""
    p = min(max(float(p), 1e-15), 1.0 - 1e-15)
    a = (
        -3.969683028665376e01,
        2.209460984245205e02,
        -2.759285104469687e02,
        1.383577518672690e02,
        -3.066479806614716e01,
        2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01,
        1.615858368580409e02,
        -1.556989798598866e02,
        6.680131188771972e01,
        -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03,
        -3.223964580411365e-01,
        -2.400758277161838e00,
        -2.549732539343734e00,
        4.374664141464968e00,
        2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03,
        3.224671290700398e-01,
        2.445134137142996e00,
        3.754408661907416e00,
    )
    p_low = 0.02425
    p_high = 1.0 - p_low

    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        x = (
            (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5])
            / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        )
    elif p <= p_high:
        q = p - 0.5
        r = q * q
        x = (
            (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q
            / (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
        )
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        x = -(
            (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5])
            / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        )

    # One Halley polish iteration to full IEEE-754 float64 precision.
    err = _norm_cdf(x) - p
    u = err * math.sqrt(2.0 * math.pi) * math.exp(0.5 * x * x)
    denom = 1.0 + 0.5 * x * u
    if abs(denom) > 1e-12:
        x -= u / denom
    return float(x)


def _sample_moments(r: np.ndarray) -> Tuple[float, float, float, float]:
    """Return (mean, sample_std_ddof1, skewness, kurtosis_fisher_false) for finite 1D array."""
    n = int(len(r))
    if n < 2:
        return 0.0, 0.0, 0.0, 3.0
    mu = float(np.mean(r))
    diff = r - mu
    m2 = float(np.mean(diff * diff))
    sd = float(np.std(r, ddof=1))
    if not math.isfinite(m2) or m2 <= 1e-24 or not math.isfinite(sd) or sd <= 1e-15:
        return mu, 0.0, 0.0, 3.0
    m3 = float(np.mean(diff * diff * diff))
    m4 = float(np.mean(diff * diff * diff * diff))
    skew = m3 / (m2 ** 1.5)
    kurt = m4 / (m2 * m2)
    return mu, sd, float(skew), float(kurt)


def _probabilistic_sharpe(r: np.ndarray, sr_benchmark: float = 0.0) -> float:
    """P(true per-period SR > sr_benchmark) accounting for skewness and kurtosis."""
    vals = r[np.isfinite(r)]
    n = int(len(vals))
    if n < 10:
        return 0.0
    mu, sd, g3, g4 = _sample_moments(vals)
    if sd <= 1e-15:
        return 0.0
    sr = mu / sd
    denom_sq = max(1.0 - g3 * sr + 0.25 * (g4 - 1.0) * sr * sr, 1e-12)
    z = (sr - sr_benchmark) * math.sqrt(n - 1.0) / math.sqrt(denom_sq)
    return float(_norm_cdf(z))


def _expected_max_sharpe(n_trials: int, var_sr_per_period: float) -> float:
    """Expected maximum per-period Sharpe across n_trials independent strategies."""
    if n_trials <= 1 or var_sr_per_period <= 0.0:
        return 0.0
    z1 = _norm_ppf(1.0 - 1.0 / float(n_trials))
    z2 = _norm_ppf(1.0 - 1.0 / (float(n_trials) * math.e))
    return float(math.sqrt(var_sr_per_period) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2))


def _json_safe(obj: Any) -> Any:
    """Recursively sanitize into strict RFC-8259 JSON-safe Python primitives (no NaN/Inf)."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        v = float(obj)
        return v if math.isfinite(v) else None
    if isinstance(obj, np.ndarray):
        return [_json_safe(x) for x in obj.tolist()]
    if isinstance(obj, Mapping):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(x) for x in obj]
    return str(obj)


# ---------------------------------------------------------------------------
# Configuration & Typed Result Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StatArbPCAConfig:
    """Configuration for causal PCA eigenportfolio residual stat-arb & backtest."""

    lookback: int = 168
    n_factors: int = 3
    dt_hours: float = 1.0
    entry_s: float = 1.5
    exit_s: float = 0.35
    stop_s: Optional[float] = None
    min_half_life_h: float = 2.0
    max_half_life_h: float = 72.0
    gross_cap: float = 2.0
    max_coin_weight: float = 0.05
    min_trade_delta: float = 0.005
    min_assets: int = 4
    min_ou_obs: int = 24
    use_cointegration_screen: bool = False
    eg_min_obs: int = 60
    eg_adf_t_threshold: float = -2.86
    eg_cusum_threshold: float = 1.36
    eg_rebalance_every: int = 24
    taker_fee_bp: float = HL_PERP_TAKER_BP
    maker_fee_bp: float = HL_PERP_MAKER_BP
    maker_ratio: float = 0.0
    half_spread_bp: float = DEFAULT_HALF_SPREAD_BP
    delist_penalty_bp: float = DEFAULT_DELIST_PENALTY_BP
    cost_mult: float = 1.0
    signal_lag: int = 0
    initial_equity: float = 1.0
    n_trials: int = FIRM_REGISTRY_TRIALS
    firm_sr_sd_ann: float = FIRM_SR_SD_ANN
    wf_folds: int = 4
    wf_embargo_bars: int = 24


@dataclass(frozen=True)
class PCAResult:
    """Strictly causal rolling PCA decomposition on a trailing return window."""

    factor_loadings: Union[pd.DataFrame, np.ndarray]
    residuals: Union[pd.DataFrame, np.ndarray]
    explained_variance_ratio: np.ndarray
    eigenportfolios: Union[pd.DataFrame, np.ndarray]
    factor_returns: Union[pd.DataFrame, np.ndarray]
    means: np.ndarray
    stds: np.ndarray
    valid_mask: np.ndarray
    v_right: np.ndarray
    columns: Tuple[str, ...]
    n_factors: int

    def project_oos(
        self, return_row: Union[pd.Series, np.ndarray, Sequence[float]]
    ) -> Union[pd.Series, np.ndarray]:
        """Project a single out-of-sample return vector onto lagged eigenportfolios."""
        is_series = isinstance(return_row, pd.Series)
        if is_series:
            arr = return_row.reindex(list(self.columns)).to_numpy(dtype=float)
        else:
            arr = np.asarray(return_row, dtype=float)
        eps = _project_oos_array(
            return_row=arr,
            valid_mask=self.valid_mask,
            means=self.means,
            stds=self.stds,
            v_right=self.v_right,
        )
        if is_series:
            return pd.Series(eps, index=list(self.columns), name=return_row.name, dtype=float)
        return eps


@dataclass(frozen=True)
class OUParams:
    """Closed-form OLS AR(1) Ornstein-Uhlenbeck parameter estimate."""

    kappa: float
    half_life_h: float
    mu: float
    sigma_eq: float
    s_score: float
    is_mean_reverting: bool
    a: float
    b: float
    sigma_resid: float
    sigma_ou: float
    adf_t: float
    n_obs: int

    def to_dict(self) -> Dict[str, Any]:
        return _json_safe(
            {
                "kappa": self.kappa,
                "half_life_h": self.half_life_h,
                "mu": self.mu,
                "sigma_eq": self.sigma_eq,
                "s_score": self.s_score,
                "is_mean_reverting": self.is_mean_reverting,
                "a": self.a,
                "b": self.b,
                "sigma_resid": self.sigma_resid,
                "sigma_ou": self.sigma_ou,
                "adf_t": self.adf_t,
                "n_obs": self.n_obs,
            }
        )


@dataclass(frozen=True)
class StatArbBacktestResult:
    """Deterministic causal backtest output with performance and overfitting diagnostics."""

    equity_curve: pd.Series
    gross_equity_curve: pd.Series
    turnover: pd.Series
    returns: pd.DataFrame
    weights: pd.DataFrame
    held_weights: pd.DataFrame
    net_sharpe: float
    gross_sharpe: float
    sortino: float
    max_drawdown: float
    calmar: float
    psr: float
    dsr: float
    walk_forward: Dict[str, Any]
    summary: Dict[str, Any]


# ---------------------------------------------------------------------------
# 1. Strictly Causal Rolling PCA Eigenportfolio Extraction
# ---------------------------------------------------------------------------


def _fit_pca_core(
    vals: np.ndarray, n_factors: int
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, int]:
    """Internal numpy SVD PCA core on 2D array `(W, N)` of strictly past returns.

    Returns:
      (loadings, residuals, evr, eigenportfolios, factor_returns,
       means, stds, valid_mask, v_right, k_eff)
    """
    w_len, n_assets = vals.shape
    means = np.zeros(n_assets, dtype=float)
    stds = np.zeros(n_assets, dtype=float)
    valid_mask = np.zeros(n_assets, dtype=bool)

    if w_len < 3 or n_assets == 0:
        empty_k = np.zeros((n_assets, 0), dtype=float)
        empty_f = np.zeros((w_len, 0), dtype=float)
        res = np.full((w_len, n_assets), np.nan, dtype=float)
        return (
            empty_k,
            res,
            np.zeros(0, dtype=float),
            empty_k.copy(),
            empty_f,
            means,
            stds,
            valid_mask,
            np.zeros((0, 0), dtype=float),
            0,
        )

    all_finite = np.all(np.isfinite(vals), axis=0)
    for j in range(n_assets):
        if all_finite[j]:
            col = vals[:, j]
            mu_j = float(np.mean(col))
            sd_j = float(np.std(col, ddof=1))
            means[j] = mu_j
            stds[j] = sd_j
            if math.isfinite(sd_j) and sd_j > _EPS:
                valid_mask[j] = True

    valid_idx = np.flatnonzero(valid_mask)
    m = int(len(valid_idx))
    req_k = max(0, int(n_factors))

    if m < 2:
        res = np.full((w_len, n_assets), np.nan, dtype=float)
        for j in range(n_assets):
            if all_finite[j]:
                res[:, j] = vals[:, j] - means[j]
        empty_k = np.zeros((n_assets, 0), dtype=float)
        empty_f = np.zeros((w_len, 0), dtype=float)
        return (
            empty_k,
            res,
            np.zeros(0, dtype=float),
            empty_k.copy(),
            empty_f,
            means,
            stds,
            valid_mask,
            np.zeros((m, 0), dtype=float),
            0,
        )

    k_eff = min(req_k, m - 1, w_len - 1)
    r_sub = vals[:, valid_idx]
    mu_sub = means[valid_idx]
    sd_sub = stds[valid_idx]
    z_sub = (r_sub - mu_sub[None, :]) / sd_sub[None, :]

    u_mat, s_vals, vt_mat = np.linalg.svd(z_sub, full_matrices=False)
    tot_var = float(np.sum(s_vals * s_vals))

    if k_eff > 0:
        # Canonicalize singular-vector signs deterministically across BLAS/LAPACK builds.
        for k in range(k_eff):
            row = vt_mat[k]
            pivot = int(np.argmax(np.abs(row)))
            if row[pivot] < 0.0:
                vt_mat[k] = -row
                u_mat[:, k] = -u_mat[:, k]

        v_k = vt_mat[:k_eff].T.copy()  # (m, k_eff)
        s_k = s_vals[:k_eff]
        f_mat = u_mat[:, :k_eff] * s_k[None, :]  # (w_len, k_eff) == z_sub @ v_k
        evr = (s_k * s_k) / tot_var if tot_var > 0.0 else np.zeros(k_eff, dtype=float)
        z_resid = z_sub - f_mat @ v_k.T
        eps_sub = z_resid * sd_sub[None, :]
        loadings_sub = sd_sub[:, None] * v_k
        eigen_sub = v_k / sd_sub[:, None]
    else:
        v_k = np.zeros((m, 0), dtype=float)
        f_mat = np.zeros((w_len, 0), dtype=float)
        evr = np.zeros(0, dtype=float)
        eps_sub = r_sub - mu_sub[None, :]
        loadings_sub = np.zeros((m, 0), dtype=float)
        eigen_sub = np.zeros((m, 0), dtype=float)

    loadings = np.zeros((n_assets, k_eff), dtype=float)
    eigenportfolios = np.zeros((n_assets, k_eff), dtype=float)
    residuals = np.full((w_len, n_assets), np.nan, dtype=float)

    # Constant finite columns receive 0.0 residual and 0.0 loading (never NaN).
    for j in range(n_assets):
        if all_finite[j] and not valid_mask[j]:
            residuals[:, j] = 0.0

    loadings[valid_idx, :] = loadings_sub
    eigenportfolios[valid_idx, :] = eigen_sub
    residuals[:, valid_idx] = eps_sub

    return (
        loadings,
        residuals,
        evr,
        eigenportfolios,
        f_mat,
        means,
        stds,
        valid_mask,
        v_k,
        k_eff,
    )


def _project_oos_array(
    return_row: np.ndarray,
    valid_mask: np.ndarray,
    means: np.ndarray,
    stds: np.ndarray,
    v_right: np.ndarray,
) -> np.ndarray:
    """Project a single out-of-sample return vector onto lagged PCA eigenportfolios."""
    n_assets = len(valid_mask)
    eps = np.full(n_assets, np.nan, dtype=float)
    if len(return_row) != n_assets:
        raise ValueError(f"return_row length {len(return_row)} != expected {n_assets}")

    valid_idx = np.flatnonzero(valid_mask)
    if len(valid_idx) == 0:
        return eps

    r_sub = return_row[valid_idx]
    finite_sub = np.isfinite(r_sub)
    if not np.any(finite_sub):
        return eps

    mu_sub = means[valid_idx]
    sd_sub = stds[valid_idx]
    z_sub = np.where(finite_sub, (r_sub - mu_sub) / sd_sub, 0.0)

    if v_right.shape[1] > 0:
        f_t = v_right.T @ z_sub
        z_hat = v_right @ f_t
        eps_sub = (z_sub - z_hat) * sd_sub
    else:
        eps_sub = z_sub * sd_sub

    eps_sub = np.where(finite_sub, eps_sub, np.nan)
    eps[valid_idx] = eps_sub
    return eps


def fit_causal_pca_residuals(
    returns_window: Union[pd.DataFrame, np.ndarray],
    n_factors: int = 3,
) -> PCAResult:
    """Extract top-K eigenportfolios via deterministic SVD on a strictly past window.

    Parameters
    ----------
    returns_window : pd.DataFrame or 2D np.ndarray
        Strictly past return matrix of shape `(W, N)` (zero future data).
    n_factors : int, default 3
        Maximum number of principal eigenportfolios `K` to extract.

    Returns
    -------
    PCAResult
        Contains `factor_loadings` (N x K_eff), `residuals` (W x N),
        `explained_variance_ratio` (K_eff,), `eigenportfolios` (N x K_eff),
        `factor_returns` (W x K_eff), window standardization parameters, and
        `.project_oos(return_row)` for strictly out-of-sample residual extraction.
    """
    is_df = isinstance(returns_window, pd.DataFrame)
    if is_df:
        cols = tuple(str(c) for c in returns_window.columns)
        idx = returns_window.index
        vals = returns_window.to_numpy(dtype=float, copy=True)
    else:
        vals = np.asarray(returns_window, dtype=float)
        if vals.ndim != 2:
            raise ValueError(f"returns_window must be 2D, got shape {vals.shape}")
        cols = tuple(f"asset_{j}" for j in range(vals.shape[1]))
        idx = None

    (
        loadings,
        residuals,
        evr,
        eigenportfolios,
        factor_returns,
        means,
        stds,
        valid_mask,
        v_k,
        k_eff,
    ) = _fit_pca_core(vals, n_factors=n_factors)

    factor_names = [f"PC{k + 1}" for k in range(k_eff)]
    if is_df:
        loadings_out: Union[pd.DataFrame, np.ndarray] = pd.DataFrame(
            loadings, index=returns_window.columns, columns=factor_names, dtype=float
        )
        residuals_out: Union[pd.DataFrame, np.ndarray] = pd.DataFrame(
            residuals, index=idx, columns=returns_window.columns, dtype=float
        )
        eigen_out: Union[pd.DataFrame, np.ndarray] = pd.DataFrame(
            eigenportfolios, index=returns_window.columns, columns=factor_names, dtype=float
        )
        f_out: Union[pd.DataFrame, np.ndarray] = pd.DataFrame(
            factor_returns, index=idx, columns=factor_names, dtype=float
        )
    else:
        loadings_out = loadings
        residuals_out = residuals
        eigen_out = eigenportfolios
        f_out = factor_returns

    return PCAResult(
        factor_loadings=loadings_out,
        residuals=residuals_out,
        explained_variance_ratio=evr,
        eigenportfolios=eigen_out,
        factor_returns=f_out,
        means=means,
        stds=stds,
        valid_mask=valid_mask,
        v_right=v_k,
        columns=cols,
        n_factors=k_eff,
    )


# ---------------------------------------------------------------------------
# 2. Closed-Form OLS AR(1) Ornstein-Uhlenbeck Estimator
# ---------------------------------------------------------------------------


def estimate_ou_params(
    residual_series: Union[pd.Series, np.ndarray, Sequence[float]],
    dt_hours: float = 1.0,
    *,
    min_half_life_h: float = 2.0,
    max_half_life_h: float = 72.0,
    min_obs: int = 20,
    adf_t_threshold: Optional[float] = None,
) -> OUParams:
    """Closed-form OLS AR(1) Ornstein-Uhlenbeck estimator on a cumulative residual series.

    Fits `X_n = a + b * X_{n-1} + zeta_n` over all contiguous finite pairs and maps
    to continuous-time OU parameters (`kappa`, `half_life_h`, `mu`, `sigma_eq`, `s_score`).
    Strictly checks `0 < b < 1` and `min_half_life_h <= half_life_h <= max_half_life_h`.
    """
    arr = np.asarray(residual_series, dtype=float).ravel()
    dt = float(dt_hours)
    if dt <= 0.0 or not math.isfinite(dt) or len(arr) < max(3, int(min_obs) + 1):
        return OUParams(
            kappa=0.0,
            half_life_h=math.inf,
            mu=0.0,
            sigma_eq=0.0,
            s_score=0.0,
            is_mean_reverting=False,
            a=math.nan,
            b=math.nan,
            sigma_resid=0.0,
            sigma_ou=0.0,
            adf_t=0.0,
            n_obs=0,
        )

    x_raw = arr[:-1]
    y_raw = arr[1:]
    ok = np.isfinite(x_raw) & np.isfinite(y_raw)
    m = int(np.sum(ok))
    if m < max(3, int(min_obs)) or not math.isfinite(float(arr[-1])):
        return OUParams(
            kappa=0.0,
            half_life_h=math.inf,
            mu=0.0,
            sigma_eq=0.0,
            s_score=0.0,
            is_mean_reverting=False,
            a=math.nan,
            b=math.nan,
            sigma_resid=0.0,
            sigma_ou=0.0,
            adf_t=0.0,
            n_obs=m,
        )

    x = x_raw[ok]
    y = y_raw[ok]
    x_bar = float(np.mean(x))
    y_bar = float(np.mean(y))
    dx = x - x_bar
    dy = y - y_bar
    s_xx = float(np.dot(dx, dx))
    if not math.isfinite(s_xx) or s_xx <= 1e-18:
        return OUParams(
            kappa=0.0,
            half_life_h=math.inf,
            mu=y_bar,
            sigma_eq=0.0,
            s_score=0.0,
            is_mean_reverting=False,
            a=y_bar,
            b=0.0,
            sigma_resid=0.0,
            sigma_ou=0.0,
            adf_t=0.0,
            n_obs=m,
        )

    s_xy = float(np.dot(dx, dy))
    b = s_xy / s_xx
    a = y_bar - b * x_bar
    resid = y - (a + b * x)
    sse = float(np.dot(resid, resid))
    dof = max(m - 2, 1)
    var_zeta = sse / float(dof)
    sigma_resid = math.sqrt(max(var_zeta, 0.0))

    se_b = math.sqrt(max(var_zeta / s_xx, 0.0))
    adf_t = (b - 1.0) / se_b if se_b > 1e-18 else 0.0

    # Strict OU stationarity condition: 0 < b < 1 with numerical conditioning margin.
    if not (math.isfinite(b) and 1e-9 < b < 1.0 - 1e-9):
        return OUParams(
            kappa=0.0,
            half_life_h=math.inf,
            mu=y_bar,
            sigma_eq=0.0,
            s_score=0.0,
            is_mean_reverting=False,
            a=float(a),
            b=float(b),
            sigma_resid=float(sigma_resid),
            sigma_ou=0.0,
            adf_t=float(adf_t),
            n_obs=m,
        )

    kappa = -math.log(b) / dt
    half_life_h = math.log(2.0) / kappa
    mu = a / (1.0 - b)
    one_minus_b2 = 1.0 - b * b
    sigma_eq = math.sqrt(max(var_zeta / one_minus_b2, 0.0))
    sigma_ou = sigma_resid * math.sqrt(2.0 * kappa / one_minus_b2)

    x_last = float(arr[-1])
    if sigma_eq > _EPS and math.isfinite(sigma_eq) and math.isfinite(mu):
        s_score = (x_last - mu) / sigma_eq
    else:
        s_score = 0.0

    in_hl_bounds = (float(min_half_life_h) <= half_life_h <= float(max_half_life_h))
    adf_ok = True if adf_t_threshold is None else (adf_t <= float(adf_t_threshold))
    is_mr = bool(
        in_hl_bounds
        and adf_ok
        and sigma_eq > _EPS
        and math.isfinite(kappa)
        and math.isfinite(half_life_h)
        and math.isfinite(mu)
        and math.isfinite(s_score)
    )

    return OUParams(
        kappa=float(kappa),
        half_life_h=float(half_life_h),
        mu=float(mu),
        sigma_eq=float(sigma_eq),
        s_score=float(s_score),
        is_mean_reverting=is_mr,
        a=float(a),
        b=float(b),
        sigma_resid=float(sigma_resid),
        sigma_ou=float(sigma_ou),
        adf_t=float(adf_t),
        n_obs=m,
    )


# ---------------------------------------------------------------------------
# 3. Engle-Granger Cointegration Screen & Xiao-Phillips HAC-CUSUM Filter
# ---------------------------------------------------------------------------


_EG_COLUMNS = [
    "asset_a",
    "asset_b",
    "n_obs",
    "hedge_ratio",
    "intercept",
    "adf_t",
    "half_life_h",
    "cusum_stat",
    "cusum_stable",
    "is_cointegrated",
]


def _df_test_and_cusum(
    u: np.ndarray, *, adf_lags: int = 0, dt_hours: float = 1.0
) -> Tuple[float, float, float]:
    """Pure-numpy Dickey-Fuller / ADF t-stat, implied half-life, and OLS-CUSUM stat."""
    n = len(u)
    lags = max(0, int(adf_lags))
    if n < lags + 5:
        return 0.0, math.inf, math.inf

    du = np.diff(u)  # length n - 1, aligned to t = 1 .. n - 1
    u_lag = u[:-1]

    if lags == 0:
        x = u_lag
        y = du
        m = len(x)
        x_bar = float(np.mean(x))
        y_bar = float(np.mean(y))
        dx = x - x_bar
        dy = y - y_bar
        s_xx = float(np.dot(dx, dx))
        if s_xx <= 1e-20:
            return 0.0, math.inf, math.inf
        gamma = float(np.dot(dx, dy)) / s_xx
        c_hat = y_bar - gamma * x_bar
        e = y - (c_hat + gamma * x)
        dof = max(m - 2, 1)
        var_e = float(np.dot(e, e)) / float(dof)
        se_gamma = math.sqrt(max(var_e / s_xx, 0.0))
        adf_t = gamma / se_gamma if se_gamma > 1e-18 else 0.0
    else:
        y = du[lags:]
        m = len(y)
        cols = [np.ones(m, dtype=float), u_lag[lags:]]
        for lag in range(1, lags + 1):
            cols.append(du[lags - lag : len(du) - lag])
        x_mat = np.column_stack(cols)
        p_dim = x_mat.shape[1]
        if m <= p_dim + 1:
            return 0.0, math.inf, math.inf
        coef, _, _, _ = np.linalg.lstsq(x_mat, y, rcond=None)
        gamma = float(coef[1])
        e = y - x_mat @ coef
        var_e = float(np.dot(e, e)) / float(m - p_dim)
        xtx = x_mat.T @ x_mat
        try:
            cov_b = np.linalg.pinv(xtx) * var_e
            se_gamma = math.sqrt(max(float(cov_b[1, 1]), 0.0))
        except np.linalg.LinAlgError:
            return 0.0, math.inf, math.inf
        adf_t = gamma / se_gamma if se_gamma > 1e-18 else 0.0

    b_ar = 1.0 + gamma
    if 1e-9 < b_ar < 1.0 - 1e-9 and dt_hours > 0.0:
        half_life_h = -math.log(2.0) * float(dt_hours) / math.log(b_ar)
    else:
        half_life_h = math.inf

    # Xiao-Phillips (2002) OLS-residual HAC-CUSUM Brownian bridge max statistic.
    # Uses Bartlett-kernel Newey-West long-run variance so structural level/slope shifts
    # in cointegrating residuals u are detected cleanly without step-outlier masking.
    u_c = u - float(np.mean(u))
    t_len = len(u_c)
    bw = max(2, min(t_len // 4, int(math.floor(1.5 * (float(t_len) ** (1.0 / 3.0))))))
    omega2 = float(np.dot(u_c, u_c)) / float(t_len)
    for lag in range(1, bw + 1):
        weight = 1.0 - float(lag) / float(bw + 1)
        gamma_l = float(np.dot(u_c[lag:], u_c[:-lag])) / float(t_len)
        omega2 += 2.0 * weight * gamma_l
    if not math.isfinite(omega2) or omega2 <= 1e-24:
        cusum_stat = 0.0
    else:
        bridge = np.cumsum(u_c) / (math.sqrt(omega2) * math.sqrt(float(t_len)))
        cusum_stat = float(np.max(np.abs(bridge)))

    return float(adf_t), float(half_life_h), float(cusum_stat)


def engle_granger_screen(
    prices_df: pd.DataFrame,
    min_obs: int = 60,
    adf_t_threshold: float = -2.86,
    *,
    cusum_threshold: float = 1.36,
    dt_hours: float = 1.0,
    use_log_prices: bool = True,
    adf_lags: int = 0,
) -> pd.DataFrame:
    """Pure-numpy Engle-Granger cointegration screen with CUSUM structural stability filter.

    Evaluates all unordered pairs `(asset_a, asset_b)` strictly on the supplied `prices_df`
    history via 2-step OLS (log-price hedge ratio + Dickey-Fuller t-statistic on residuals)
    plus the Xiao-Phillips OLS-residual HAC-CUSUM Brownian-bridge structural-break test.
    """
    if not isinstance(prices_df, pd.DataFrame) or prices_df.shape[1] < 2 or len(prices_df) < 2:
        return pd.DataFrame(columns=_EG_COLUMNS)

    cols = list(prices_df.columns)
    vals = prices_df.to_numpy(dtype=float)
    n_assets = len(cols)
    min_req = max(10, int(min_obs))
    rows: List[Dict[str, Any]] = []

    for i in range(n_assets):
        pi = vals[:, i]
        for j in range(i + 1, n_assets):
            pj = vals[:, j]
            if use_log_prices:
                ok = np.isfinite(pi) & np.isfinite(pj) & (pi > 0.0) & (pj > 0.0)
            else:
                ok = np.isfinite(pi) & np.isfinite(pj)
            n_obs = int(np.sum(ok))
            if n_obs < min_req:
                rows.append(
                    {
                        "asset_a": str(cols[i]),
                        "asset_b": str(cols[j]),
                        "n_obs": n_obs,
                        "hedge_ratio": math.nan,
                        "intercept": math.nan,
                        "adf_t": 0.0,
                        "half_life_h": math.inf,
                        "cusum_stat": math.inf,
                        "cusum_stable": False,
                        "is_cointegrated": False,
                    }
                )
                continue

            y = np.log(pi[ok]) if use_log_prices else pi[ok]
            x = np.log(pj[ok]) if use_log_prices else pj[ok]
            x_bar = float(np.mean(x))
            y_bar = float(np.mean(y))
            dx = x - x_bar
            dy = y - y_bar
            s_xx = float(np.dot(dx, dx))
            s_yy = float(np.dot(dy, dy))
            if s_xx <= 1e-18 or s_yy <= 1e-18:
                rows.append(
                    {
                        "asset_a": str(cols[i]),
                        "asset_b": str(cols[j]),
                        "n_obs": n_obs,
                        "hedge_ratio": 0.0,
                        "intercept": y_bar,
                        "adf_t": 0.0,
                        "half_life_h": math.inf,
                        "cusum_stat": math.inf,
                        "cusum_stable": False,
                        "is_cointegrated": False,
                    }
                )
                continue

            beta = float(np.dot(dx, dy)) / s_xx
            alpha = y_bar - beta * x_bar
            u = y - (alpha + beta * x)
            adf_t, half_life_h, cusum_stat = _df_test_and_cusum(
                u, adf_lags=adf_lags, dt_hours=dt_hours
            )
            cusum_stable = bool(math.isfinite(cusum_stat) and cusum_stat <= float(cusum_threshold))
            is_coint = bool(
                math.isfinite(adf_t)
                and adf_t <= float(adf_t_threshold)
                and cusum_stable
                and math.isfinite(beta)
                and abs(beta) > 1e-6
            )
            rows.append(
                {
                    "asset_a": str(cols[i]),
                    "asset_b": str(cols[j]),
                    "n_obs": n_obs,
                    "hedge_ratio": float(beta),
                    "intercept": float(alpha),
                    "adf_t": float(adf_t),
                    "half_life_h": float(half_life_h),
                    "cusum_stat": float(cusum_stat),
                    "cusum_stable": cusum_stable,
                    "is_cointegrated": is_coint,
                }
            )

    df = pd.DataFrame(rows, columns=_EG_COLUMNS)
    if not df.empty:
        df = df.sort_values(
            by=["adf_t", "asset_a", "asset_b"], ascending=[True, True, True], kind="mergesort"
        ).reset_index(drop=True)
    return df


# ---------------------------------------------------------------------------
# 4. Convex Neutrality + Cap Projections & Causal Weight Generation
# ---------------------------------------------------------------------------


def _build_neutrality_basis(m: int, loadings_sub: np.ndarray) -> np.ndarray:
    """Build orthonormal columns Q spanning [1_m, loadings_sub[:, :k']] with q_0 = 1_m / sqrt(m)."""
    q0 = np.full((m, 1), 1.0 / math.sqrt(float(m)), dtype=float)
    max_extra = max(0, m - 2)
    if max_extra == 0 or loadings_sub.size == 0 or loadings_sub.shape[1] == 0:
        return q0

    b_use = loadings_sub[:, : min(loadings_sub.shape[1], max_extra)].copy()
    # Orthogonalize factor columns against q0 (dollar neutrality takes strict priority).
    b_orth = b_use - q0 @ (q0.T @ b_use)
    u_b, s_b, _ = np.linalg.svd(b_orth, full_matrices=False)
    if len(s_b) == 0 or s_b[0] <= 1e-10:
        return q0
    keep = s_b > max(1e-10, 1e-8 * s_b[0])
    n_keep = min(int(np.sum(keep)), max_extra)
    if n_keep == 0:
        return q0
    return np.hstack([q0, u_b[:, :n_keep]])


def _project_neutral_capped(
    raw_w: np.ndarray,
    q_basis: np.ndarray,
    *,
    gross_cap: float,
    max_coin_weight: float,
    active_count: int,
) -> np.ndarray:
    """Project raw alpha weights onto {Q^T w = 0, |w_j| <= max_coin_weight, sum(|w|) <= gross_cap}.

    Uses Dykstra's alternating projection followed by a final exact nullspace projection
    and scalar clamp (which preserves Q^T w == 0 identically to machine precision).
    """
    m = len(raw_w)
    if m < 2 or gross_cap <= 0.0 or max_coin_weight <= 0.0 or active_count <= 0:
        return np.zeros(m, dtype=float)

    w0 = raw_w - q_basis @ (q_basis.T @ raw_w)
    g0 = float(np.sum(np.abs(w0)))
    if not math.isfinite(g0) or g0 <= _EPS:
        return np.zeros(m, dtype=float)

    target_gross = min(float(gross_cap), 2.0 * float(active_count) * float(max_coin_weight))
    if target_gross <= _EPS:
        return np.zeros(m, dtype=float)

    x = w0 * (target_gross / g0)
    c_max = float(max_coin_weight)
    p = np.zeros(m, dtype=float)
    q = np.zeros(m, dtype=float)

    for _ in range(60):
        y = np.clip(x + p, -c_max, c_max)
        p = x + p - y
        z = y + q
        x = z - q_basis @ (q_basis.T @ z)
        q = z - x
        if (
            float(np.max(np.abs(x))) <= c_max + 1e-12
            and float(np.max(np.abs(q_basis.T @ x))) <= 1e-12
        ):
            break

    # Final exact subspace projection + exact scalar feasibility guard (preserves Q^T x == 0).
    x = x - q_basis @ (q_basis.T @ x)
    max_abs = float(np.max(np.abs(x)))
    if max_abs > c_max and max_abs > 0.0:
        x = x * (c_max / max_abs)
    gross = float(np.sum(np.abs(x)))
    if gross > gross_cap and gross > 0.0:
        x = x * (float(gross_cap) / gross)
    if not np.all(np.isfinite(x)):
        return np.zeros(m, dtype=float)
    return x


def _project_sum_and_box(
    v: np.ndarray, target_sum: float, box_bound: float
) -> Optional[np.ndarray]:
    """Exact L2 projection onto {u : sum(u) == target_sum, |u_i| <= box_bound} via KKT bisection."""
    k = len(v)
    c = float(box_bound)
    if k == 0:
        return np.zeros(0, dtype=float) if abs(target_sum) <= 1e-12 else None
    max_feasible = float(k) * c
    if abs(target_sum) > max_feasible + 1e-12:
        return None
    if k == 1:
        val = float(np.clip(target_sum, -c, c))
        return np.array([val], dtype=float) if abs(val - target_sum) <= 1e-11 else None

    lo = float(np.min(v)) - c - 1.0
    hi = float(np.max(v)) + c + 1.0
    # g(lam) = sum(clip(v - lam, -c, c)) is monotonically non-increasing in lam.
    for _ in range(70):
        mid = 0.5 * (lo + hi)
        s = float(np.sum(np.clip(v - mid, -c, c)))
        if s > target_sum:
            lo = mid
        else:
            hi = mid
    u = np.clip(v - 0.5 * (lo + hi), -c, c)
    if abs(float(np.sum(u)) - target_sum) > 1e-10:
        return None
    return u


def _apply_neutral_turnover_throttle(
    w_target: np.ndarray,
    cur_w: np.ndarray,
    elig_mask: np.ndarray,
    *,
    min_trade_delta: float,
    max_coin_weight: float,
    gross_cap: float,
) -> np.ndarray:
    """Apply per-coin turnover throttling while strictly preserving dollar neutrality and caps."""
    band = max(0.0, float(min_trade_delta))
    if band <= 0.0:
        return w_target.copy()

    # Check whether cur_w itself is feasible on the currently eligible universe.
    dead_held = np.any((~elig_mask) & (np.abs(cur_w) > 1e-12))
    cur_feasible = (
        (not dead_held)
        and abs(float(np.sum(cur_w))) <= 1e-9
        and float(np.max(np.abs(cur_w))) <= max_coin_weight + 1e-12
        and float(np.sum(np.abs(cur_w))) <= gross_cap + 1e-12
    )

    # Full exit to flat always executes cleanly when the target portfolio is completely flat.
    if float(np.max(np.abs(w_target))) <= 1e-15:
        return np.zeros_like(w_target)

    delta = np.abs(w_target - cur_w)
    if cur_feasible and float(np.max(delta)) < band:
        return cur_w.copy()

    # Partition eligible assets into free-to-trade F and frozen H.
    elig_idx = np.flatnonzero(elig_mask)
    if len(elig_idx) == 0:
        return np.zeros_like(w_target)

    free_mask = elig_mask & (delta >= band)
    frozen_mask = elig_mask & (~free_mask)
    free_idx = np.flatnonzero(free_mask)

    if len(free_idx) == 0:
        return cur_w.copy() if cur_feasible else w_target.copy()

    w_cand = np.zeros_like(w_target)
    w_cand[frozen_mask] = cur_w[frozen_mask]
    frozen_sum = float(np.sum(w_cand[frozen_mask]))
    frozen_gross = float(np.sum(np.abs(w_cand[frozen_mask])))

    # Absorb -frozen_sum strictly inside F so frozen coins keep literally zero turnover.
    u_free = _project_sum_and_box(
        w_target[free_idx], target_sum=-frozen_sum, box_bound=max_coin_weight
    )
    if u_free is not None:
        cand_gross = frozen_gross + float(np.sum(np.abs(u_free)))
        if cand_gross <= gross_cap + 1e-12:
            w_cand[free_idx] = u_free
            to_cand = float(np.sum(np.abs(w_cand - cur_w)))
            to_full = float(np.sum(np.abs(w_target - cur_w)))
            if to_cand <= to_full + 1e-12 and abs(float(np.sum(w_cand))) <= 1e-9:
                return w_cand

    return w_target.copy()


def _coerce_prev_weights(
    prev_weights: Optional[Union[pd.Series, Mapping[str, float], np.ndarray, Sequence[float]]],
    columns: pd.Index,
) -> np.ndarray:
    """Align optional initial prior weights to `columns` with zero NaNs."""
    n = len(columns)
    if prev_weights is None:
        return np.zeros(n, dtype=float)
    if isinstance(prev_weights, pd.Series):
        arr = prev_weights.reindex(columns).to_numpy(dtype=float)
    elif isinstance(prev_weights, Mapping):
        arr = np.array([float(prev_weights.get(c, 0.0)) for c in columns], dtype=float)
    else:
        arr = np.asarray(prev_weights, dtype=float).ravel()
        if len(arr) != n:
            raise ValueError(f"prev_weights length {len(arr)} != number of assets {n}")
    return np.where(np.isfinite(arr), arr, 0.0)


def generate_stat_arb_weights(
    returns_df: pd.DataFrame,
    lookback: int = 168,
    n_factors: int = 3,
    entry_s: float = 1.5,
    exit_s: float = 0.35,
    max_half_life_h: float = 72.0,
    gross_cap: float = 2.0,
    max_coin_weight: float = 0.05,
    prev_weights: Optional[Union[pd.Series, Mapping[str, float], np.ndarray, Sequence[float]]] = None,
    min_trade_delta: float = 0.005,
    *,
    dt_hours: float = 1.0,
    min_half_life_h: float = 2.0,
    min_assets: int = 4,
    min_ou_obs: int = 24,
    stop_s: Optional[float] = None,
    coint_eligible_mask: Optional[pd.DataFrame] = None,
    signal_lag: int = 0,
) -> pd.DataFrame:
    """Pure strictly causal signal-to-weight function producing target weights at each bar `t`.

    Uses ONLY returns at indices `<= t`:
      1. Fits SVD PCA eigenportfolios on the strictly 1-bar lagged window `[t-lag-lookback : t-lag]`.
      2. Projects bar `t-lag` out-of-sample to compute its idiosyncratic residual `eps_{t-lag}`.
      3. Fits closed-form OU AR(1) on cumulative residuals `[t-lag-lookback .. t-lag]` per coin.
      4. Applies hysteresis entry/exit (`entry_s`, `exit_s`) and bounded half-life gating.
      5. Projects onto exact dollar-neutral, factor-neutral, box-capped, gross-capped weights.
      6. Applies neutrality-preserving turnover throttling (`min_trade_delta`).

    Zero NaNs are ever emitted.
    """
    if not isinstance(returns_df, pd.DataFrame):
        raise TypeError("returns_df must be a pandas DataFrame")
    if returns_df.empty:
        return pd.DataFrame(index=returns_df.index, columns=returns_df.columns, dtype=float)

    lb = int(lookback)
    lag = max(0, int(signal_lag))
    if lb < 3:
        raise ValueError("lookback must be >= 3")
    if entry_s <= 0.0 or exit_s < 0.0 or exit_s > entry_s:
        raise ValueError("Require 0 <= exit_s <= entry_s and entry_s > 0")
    if gross_cap < 0.0 or max_coin_weight < 0.0:
        raise ValueError("gross_cap and max_coin_weight must be non-negative")

    n_bars, n_assets = returns_df.shape
    vals = returns_df.to_numpy(dtype=float, copy=True)
    out = np.zeros((n_bars, n_assets), dtype=float)

    coint_arr: Optional[np.ndarray] = None
    if coint_eligible_mask is not None:
        aligned = coint_eligible_mask.reindex(
            index=returns_df.index, columns=returns_df.columns
        ).fillna(False)
        coint_arr = aligned.to_numpy(dtype=bool)

    cur_w = _coerce_prev_weights(prev_weights, returns_df.columns)
    side = np.where(np.abs(cur_w) > 1e-12, np.sign(cur_w).astype(int), 0)
    min_req_assets = max(2, int(min_assets))
    eff_min_ou = min(int(min_ou_obs), lb - 1)

    for t in range(n_bars):
        t_sig = t - lag
        if t_sig < lb:
            # Warmup period: stay flat without erasing caller-supplied prev_weights before first active bar.
            out[t, :] = 0.0
            continue

        # Strictly 1-bar lagged PCA window [t_sig - lb, ..., t_sig - 1] (strictly < t_sig <= t).
        win = vals[t_sig - lb : t_sig, :]
        (
            loadings,
            eps_past,
            _evr,
            _eigen,
            _factors,
            means,
            stds,
            valid_mask,
            v_k,
            _k_eff,
        ) = _fit_pca_core(win, n_factors=n_factors)

        r_sig = vals[t_sig, :]
        r_now = vals[t, :]
        elig_mask = valid_mask & np.isfinite(r_sig) & np.isfinite(r_now)
        if coint_arr is not None:
            elig_mask = elig_mask & coint_arr[t_sig, :]

        elig_idx = np.flatnonzero(elig_mask)
        if len(elig_idx) < min_req_assets:
            side[:] = 0
            cur_w[:] = 0.0
            out[t, :] = 0.0
            continue

        # Strictly out-of-sample residual at decision bar t_sig.
        eps_t = _project_oos_array(r_sig, valid_mask, means, stds, v_k)

        raw_full = np.zeros(n_assets, dtype=float)
        active_count = 0

        # Non-eligible coins exit immediately (zero weight, flat hysteresis state).
        side[~elig_mask] = 0

        for j in elig_idx:
            eps_series = np.empty(lb + 1, dtype=float)
            eps_series[:lb] = eps_past[:, j]
            eps_series[lb] = eps_t[j]
            if not np.all(np.isfinite(eps_series)):
                side[j] = 0
                continue
            cum_x = np.cumsum(eps_series)
            ou = estimate_ou_params(
                cum_x,
                dt_hours=dt_hours,
                min_half_life_h=min_half_life_h,
                max_half_life_h=max_half_life_h,
                min_obs=eff_min_ou,
            )

            s_val = ou.s_score
            if not ou.is_mean_reverting or not math.isfinite(s_val):
                side[j] = 0
            elif stop_s is not None and abs(s_val) >= float(stop_s):
                side[j] = 0
            else:
                prev_side = int(side[j])
                if prev_side == 0:
                    if s_val >= entry_s:
                        side[j] = -1
                    elif s_val <= -entry_s:
                        side[j] = 1
                elif prev_side == 1:
                    if s_val >= entry_s:
                        side[j] = -1
                    elif s_val >= -exit_s:
                        side[j] = 0
                else:  # prev_side == -1
                    if s_val <= -entry_s:
                        side[j] = 1
                    elif s_val <= exit_s:
                        side[j] = 0

            if side[j] != 0:
                conviction = min(abs(s_val), 4.0)
                inv_vol = 1.0 / max(float(stds[j]), 1e-4)
                raw_full[j] = float(side[j]) * conviction * inv_vol
                active_count += 1

        w_target = np.zeros(n_assets, dtype=float)
        if active_count > 0:
            q_basis = _build_neutrality_basis(len(elig_idx), loadings[elig_idx, :])
            w_sub = _project_neutral_capped(
                raw_full[elig_idx],
                q_basis,
                gross_cap=gross_cap,
                max_coin_weight=max_coin_weight,
                active_count=active_count,
            )
            w_target[elig_idx] = w_sub

        w_final = _apply_neutral_turnover_throttle(
            w_target=w_target,
            cur_w=cur_w,
            elig_mask=elig_mask,
            min_trade_delta=min_trade_delta,
            max_coin_weight=max_coin_weight,
            gross_cap=gross_cap,
        )
        # Final defensive zero-NaN guard.
        w_final = np.where(np.isfinite(w_final), w_final, 0.0)
        out[t, :] = w_final
        cur_w = w_final

    return pd.DataFrame(out, index=returns_df.index, columns=returns_df.columns, dtype=float)


# ---------------------------------------------------------------------------
# 5. Deterministic Causal Bar-by-Bar Backtester & Diagnostics
# ---------------------------------------------------------------------------


def _build_causal_cointegration_mask(
    prices_df: pd.DataFrame, cfg: StatArbPCAConfig
) -> pd.DataFrame:
    """Strictly causal rolling Engle-Granger + CUSUM coin eligibility mask (data <= t only)."""
    n_bars, n_assets = prices_df.shape
    mask = np.zeros((n_bars, n_assets), dtype=bool)
    cols = list(prices_df.columns)
    col_to_idx = {str(c): idx for idx, c in enumerate(cols)}
    step = max(1, int(cfg.eg_rebalance_every))
    last_active = np.zeros(n_assets, dtype=bool)
    lb = max(int(cfg.lookback), int(cfg.eg_min_obs))

    for t in range(n_bars):
        if t < lb:
            continue
        if (t - lb) % step == 0:
            win = prices_df.iloc[max(0, t - lb) : t + 1]
            eg = engle_granger_screen(
                win,
                min_obs=cfg.eg_min_obs,
                adf_t_threshold=cfg.eg_adf_t_threshold,
                cusum_threshold=cfg.eg_cusum_threshold,
                dt_hours=cfg.dt_hours,
            )
            active = np.zeros(n_assets, dtype=bool)
            if not eg.empty:
                passed = eg[eg["is_cointegrated"]]
                for _, row in passed.iterrows():
                    ia = col_to_idx.get(str(row["asset_a"]))
                    ib = col_to_idx.get(str(row["asset_b"]))
                    if ia is not None:
                        active[ia] = True
                    if ib is not None:
                        active[ib] = True
            last_active = active
        mask[t, :] = last_active
    return pd.DataFrame(mask, index=prices_df.index, columns=prices_df.columns, dtype=bool)


def _compute_max_drawdown(equity: np.ndarray) -> float:
    if len(equity) == 0:
        return 0.0
    peaks = np.maximum.accumulate(equity)
    valid = peaks > 0.0
    if not np.any(valid):
        return 0.0
    dd = np.where(valid, 1.0 - equity / np.where(valid, peaks, 1.0), 0.0)
    return float(np.max(dd))


def _compute_sharpe(r: np.ndarray, periods_per_year: float) -> float:
    vals = r[np.isfinite(r)]
    if len(vals) < 2:
        return 0.0
    sd = float(np.std(vals, ddof=1))
    if not math.isfinite(sd) or sd <= 1e-15:
        return 0.0
    return float(float(np.mean(vals)) / sd * math.sqrt(periods_per_year))


def _compute_sortino(r: np.ndarray, periods_per_year: float) -> float:
    vals = r[np.isfinite(r)]
    n = len(vals)
    if n < 2:
        return 0.0
    downside = np.minimum(vals, 0.0)
    dd = math.sqrt(float(np.mean(downside * downside)))
    if not math.isfinite(dd) or dd <= 1e-15:
        return 0.0
    return float(float(np.mean(vals)) / dd * math.sqrt(periods_per_year))


def _purged_walk_forward_diagnostics(
    net_ret: np.ndarray,
    *,
    n_folds: int,
    embargo_bars: int,
    periods_per_year: float,
) -> Dict[str, Any]:
    """Chronological purged walk-forward fold evaluation with embargo gaps."""
    n = len(net_ret)
    k = max(1, int(n_folds))
    emb = max(0, int(embargo_bars))
    fold_sharpes: List[float] = []
    fold_returns: List[float] = []
    fold_mdds: List[float] = []

    if n < 4:
        return {
            "n_folds": 0,
            "embargo_bars": emb,
            "fold_sharpes": [],
            "fold_returns": [],
            "fold_max_drawdowns": [],
            "mean_fold_sharpe": 0.0,
            "min_fold_sharpe": 0.0,
            "positive_fold_ratio": 0.0,
        }

    # Partition post-warmup active bars into K folds with embargo gaps between folds.
    total_emb = emb * max(k - 1, 0)
    usable = n - total_emb
    if usable < 2 * k:
        emb = 0
        usable = n
    fold_len = usable // k
    if fold_len < 2:
        k = 1
        fold_len = n
        emb = 0

    for f in range(k):
        start = f * (fold_len + emb)
        end = start + fold_len if f < k - 1 else n
        seg = net_ret[start:end]
        if len(seg) < 2:
            continue
        eq = np.cumprod(np.maximum(0.0, 1.0 + seg))
        f_ret = float(eq[-1] - 1.0)
        f_sr = _compute_sharpe(seg, periods_per_year)
        f_dd = _compute_max_drawdown(np.concatenate([[1.0], eq]))
        fold_sharpes.append(f_sr)
        fold_returns.append(f_ret)
        fold_mdds.append(f_dd)

    n_eval = len(fold_sharpes)
    mean_sr = float(np.mean(fold_sharpes)) if n_eval else 0.0
    min_sr = float(np.min(fold_sharpes)) if n_eval else 0.0
    pos_ratio = float(sum(1 for s in fold_sharpes if s > 0.0) / n_eval) if n_eval else 0.0

    return {
        "n_folds": n_eval,
        "embargo_bars": emb,
        "fold_sharpes": fold_sharpes,
        "fold_returns": fold_returns,
        "fold_max_drawdowns": fold_mdds,
        "mean_fold_sharpe": mean_sr,
        "min_fold_sharpe": min_sr,
        "positive_fold_ratio": pos_ratio,
    }


def simulate_stat_arb(
    prices_df: pd.DataFrame,
    funding_df: Optional[pd.DataFrame] = None,
    config: Optional[Union[StatArbPCAConfig, Mapping[str, Any]]] = None,
) -> StatArbBacktestResult:
    """Deterministic strictly causal bar-by-bar backtester for PCA stat-arb.

    Executes target weights `w(t)` (computed from data <= t) at bar `t+1`, charging
    Hyperliquid maker/taker fees + bid/ask half-spread on rebalance turnover, accruing
    hourly funding (`-held * funding`, long pays positive), and applying delisting
    forced-close penalties on missing/non-positive prices.
    """
    if not isinstance(prices_df, pd.DataFrame):
        raise TypeError("prices_df must be a pandas DataFrame")

    if config is None:
        cfg = StatArbPCAConfig()
    elif isinstance(config, StatArbPCAConfig):
        cfg = config
    elif isinstance(config, Mapping):
        cfg = StatArbPCAConfig(**dict(config))
    else:
        raise TypeError("config must be None, StatArbPCAConfig, or a mapping")

    if not (0.0 <= cfg.maker_ratio <= 1.0):
        raise ValueError("maker_ratio must be in [0.0, 1.0]")
    if cfg.dt_hours <= 0.0:
        raise ValueError("dt_hours must be > 0")
    if cfg.initial_equity <= 0.0:
        raise ValueError("initial_equity must be > 0")

    idx = prices_df.index
    cols = prices_df.columns
    n_bars, n_assets = prices_df.shape
    periods_per_year = HOURS_PER_YEAR / float(cfg.dt_hours)

    if n_bars == 0 or n_assets == 0:
        empty_s = pd.Series(dtype=float, index=idx)
        empty_df = pd.DataFrame(index=idx, columns=cols, dtype=float)
        wf_empty = _purged_walk_forward_diagnostics(
            np.zeros(0, dtype=float),
            n_folds=cfg.wf_folds,
            embargo_bars=cfg.wf_embargo_bars,
            periods_per_year=periods_per_year,
        )
        summary = _json_safe(
            {
                "bars": 0,
                "active_bars": 0,
                "periods_per_year": periods_per_year,
                "initial_equity": cfg.initial_equity,
                "final_equity_net": cfg.initial_equity,
                "final_equity_gross": cfg.initial_equity,
                "total_return_net": 0.0,
                "total_return_gross": 0.0,
                "cagr_net": 0.0,
                "cagr_gross": 0.0,
                "net_sharpe": 0.0,
                "gross_sharpe": 0.0,
                "sortino": 0.0,
                "max_drawdown": 0.0,
                "calmar": 0.0,
                "profit_factor": 0.0,
                "total_turnover": 0.0,
                "mean_bar_turnover": 0.0,
                "annualized_turnover": 0.0,
                "total_cost": 0.0,
                "total_funding_pnl": 0.0,
                "mean_gross_exposure": 0.0,
                "max_abs_net_exposure": 0.0,
                "max_abs_coin_weight": 0.0,
                "effective_one_way_cost_bp": 0.0,
                "psr": 0.0,
                "dsr": 0.0,
                "expected_max_sr_ann": 0.0,
                "n_trials": cfg.n_trials,
                "walk_forward": wf_empty,
            }
        )
        return StatArbBacktestResult(
            equity_curve=empty_s,
            gross_equity_curve=empty_s,
            turnover=empty_s,
            returns=pd.DataFrame(index=idx),
            weights=empty_df,
            held_weights=empty_df,
            net_sharpe=0.0,
            gross_sharpe=0.0,
            sortino=0.0,
            max_drawdown=0.0,
            calmar=0.0,
            psr=0.0,
            dsr=0.0,
            walk_forward=wf_empty,
            summary=summary,
        )

    clean_prices = prices_df.astype(float).where(prices_df.astype(float) > 0.0)
    returns_df = clean_prices.pct_change(fill_method=None)

    coint_mask = (
        _build_causal_cointegration_mask(clean_prices, cfg)
        if cfg.use_cointegration_screen
        else None
    )

    weights_df = generate_stat_arb_weights(
        returns_df=returns_df,
        lookback=cfg.lookback,
        n_factors=cfg.n_factors,
        entry_s=cfg.entry_s,
        exit_s=cfg.exit_s,
        max_half_life_h=cfg.max_half_life_h,
        gross_cap=cfg.gross_cap,
        max_coin_weight=cfg.max_coin_weight,
        prev_weights=None,
        min_trade_delta=cfg.min_trade_delta,
        dt_hours=cfg.dt_hours,
        min_half_life_h=cfg.min_half_life_h,
        min_assets=cfg.min_assets,
        min_ou_obs=cfg.min_ou_obs,
        stop_s=cfg.stop_s,
        coint_eligible_mask=coint_mask,
        signal_lag=cfg.signal_lag,
    )

    # Bar-by-bar causal execution: decision weights(t) execute for bar t+1.
    w_arr = weights_df.to_numpy(dtype=float)
    p_arr = clean_prices.to_numpy(dtype=float)
    r_arr = returns_df.to_numpy(dtype=float)
    if funding_df is not None:
        f_arr = (
            funding_df.reindex(index=idx, columns=cols)
            .to_numpy(dtype=float)
        )
        f_arr = np.where(np.isfinite(f_arr), f_arr, 0.0)
    else:
        f_arr = np.zeros((n_bars, n_assets), dtype=float)

    blended_fee_bp = (1.0 - cfg.maker_ratio) * cfg.taker_fee_bp + cfg.maker_ratio * cfg.maker_fee_bp
    eff_one_way_bp = (blended_fee_bp + cfg.half_spread_bp) * cfg.cost_mult
    cost_rate = eff_one_way_bp * 1e-4
    delist_rate = cfg.delist_penalty_bp * cfg.cost_mult * 1e-4

    held_arr = np.zeros((n_bars, n_assets), dtype=float)
    price_pnl = np.zeros(n_bars, dtype=float)
    funding_pnl = np.zeros(n_bars, dtype=float)
    gross_ret = np.zeros(n_bars, dtype=float)
    cost_arr = np.zeros(n_bars, dtype=float)
    net_ret = np.zeros(n_bars, dtype=float)
    turnover_arr = np.zeros(n_bars, dtype=float)
    gross_exp = np.zeros(n_bars, dtype=float)
    net_exp = np.zeros(n_bars, dtype=float)
    equity_arr = np.full(n_bars, float(cfg.initial_equity), dtype=float)
    gross_eq_arr = np.full(n_bars, float(cfg.initial_equity), dtype=float)

    prev_held = np.zeros(n_assets, dtype=float)
    for t in range(1, n_bars):
        desired = w_arr[t - 1, :]
        alive_t = np.isfinite(p_arr[t, :]) & (p_arr[t, :] > 0.0)
        ret_t = r_arr[t, :]
        valid_ret = alive_t & np.isfinite(ret_t)

        # Executed position entering bar t is weights(t-1); rebalance trade pays cost at bar t.
        delta_w = desired - prev_held
        to_t = float(np.sum(np.abs(delta_w)))
        trade_cost_t = to_t * cost_rate

        # If a held coin delists (price disappears on bar t), charge forced-close penalty and flatten.
        delisted = (np.abs(desired) > 1e-12) & (~alive_t)
        delist_cost_t = float(np.sum(np.abs(desired[delisted]))) * delist_rate if np.any(delisted) else 0.0

        active_held = np.where(valid_ret, desired, 0.0)
        p_pnl_t = float(np.sum(active_held * np.where(valid_ret, ret_t, 0.0)))
        # Funding sign convention (GROUND_TRUTH.md §1.1): long pays positive rate, short receives.
        f_pnl_t = float(np.sum(-active_held * f_arr[t, :]))

        g_ret_t = p_pnl_t + f_pnl_t
        c_t = trade_cost_t + delist_cost_t
        n_ret_t = g_ret_t - c_t

        held_arr[t, :] = active_held
        price_pnl[t] = p_pnl_t
        funding_pnl[t] = f_pnl_t
        gross_ret[t] = g_ret_t
        cost_arr[t] = c_t
        net_ret[t] = n_ret_t
        turnover_arr[t] = to_t
        gross_exp[t] = float(np.sum(np.abs(active_held)))
        net_exp[t] = float(np.sum(active_held))

        equity_arr[t] = max(0.0, equity_arr[t - 1] * (1.0 + n_ret_t))
        gross_eq_arr[t] = max(0.0, gross_eq_arr[t - 1] * (1.0 + g_ret_t))
        prev_held = active_held

    # Evaluate statistical metrics on post-warmup bars (avoiding warmup-zero distortion).
    first_active = min(n_bars, cfg.lookback + cfg.signal_lag + 1)
    active_net = net_ret[first_active:] if first_active < n_bars else net_ret[1:]
    active_gross = gross_ret[first_active:] if first_active < n_bars else gross_ret[1:]
    active_to = turnover_arr[first_active:] if first_active < n_bars else turnover_arr[1:]
    active_gexp = gross_exp[first_active:] if first_active < n_bars else gross_exp[1:]
    active_bars = int(len(active_net))

    net_sr = _compute_sharpe(active_net, periods_per_year)
    gross_sr = _compute_sharpe(active_gross, periods_per_year)
    sortino_val = _compute_sortino(active_net, periods_per_year)
    mdd = _compute_max_drawdown(equity_arr)

    total_ret_net = float(equity_arr[-1] / float(cfg.initial_equity) - 1.0)
    total_ret_gross = float(gross_eq_arr[-1] / float(cfg.initial_equity) - 1.0)
    years = max(float(max(active_bars, 1)) / periods_per_year, 1e-9)
    cagr_net = (
        float((equity_arr[-1] / float(cfg.initial_equity)) ** (1.0 / years) - 1.0)
        if equity_arr[-1] > 0.0
        else -1.0
    )
    cagr_gross = (
        float((gross_eq_arr[-1] / float(cfg.initial_equity)) ** (1.0 / years) - 1.0)
        if gross_eq_arr[-1] > 0.0
        else -1.0
    )
    calmar_val = float(cagr_net / mdd) if mdd > _EPS else 0.0

    pos_sum = float(np.sum(active_net[active_net > 0.0]))
    neg_sum = float(np.abs(np.sum(active_net[active_net < 0.0])))
    profit_factor = (
        float(pos_sum / neg_sum) if neg_sum > _EPS else (0.0 if pos_sum <= _EPS else 999.0)
    )

    psr_val = _probabilistic_sharpe(active_net, sr_benchmark=0.0)
    var_sr_per_period = (float(cfg.firm_sr_sd_ann) ** 2) / periods_per_year
    sr_star = _expected_max_sharpe(int(cfg.n_trials), var_sr_per_period)
    dsr_val = _probabilistic_sharpe(active_net, sr_benchmark=sr_star)
    expected_max_sr_ann = float(sr_star * math.sqrt(periods_per_year))

    wf_diag = _purged_walk_forward_diagnostics(
        active_net,
        n_folds=cfg.wf_folds,
        embargo_bars=cfg.wf_embargo_bars,
        periods_per_year=periods_per_year,
    )

    mean_bar_to = float(np.mean(active_to)) if active_bars > 0 else 0.0
    summary = _json_safe(
        {
            "bars": int(n_bars),
            "active_bars": active_bars,
            "periods_per_year": periods_per_year,
            "initial_equity": float(cfg.initial_equity),
            "final_equity_net": float(equity_arr[-1]),
            "final_equity_gross": float(gross_eq_arr[-1]),
            "total_return_net": total_ret_net,
            "total_return_gross": total_ret_gross,
            "cagr_net": cagr_net,
            "cagr_gross": cagr_gross,
            "net_sharpe": net_sr,
            "gross_sharpe": gross_sr,
            "sortino": sortino_val,
            "max_drawdown": mdd,
            "calmar": calmar_val,
            "profit_factor": profit_factor,
            "total_turnover": float(np.sum(turnover_arr)),
            "mean_bar_turnover": mean_bar_to,
            "annualized_turnover": float(mean_bar_to * periods_per_year),
            "total_cost": float(np.sum(cost_arr)),
            "total_funding_pnl": float(np.sum(funding_pnl)),
            "mean_gross_exposure": float(np.mean(active_gexp)) if active_bars > 0 else 0.0,
            "max_abs_net_exposure": float(np.max(np.abs(net_exp))) if n_bars > 0 else 0.0,
            "max_abs_coin_weight": float(np.max(np.abs(w_arr))) if w_arr.size > 0 else 0.0,
            "effective_one_way_cost_bp": eff_one_way_bp,
            "psr": psr_val,
            "dsr": dsr_val,
            "expected_max_sr_ann": expected_max_sr_ann,
            "n_trials": int(cfg.n_trials),
            "walk_forward": wf_diag,
        }
    )

    equity_s = pd.Series(equity_arr, index=idx, name="equity", dtype=float)
    gross_eq_s = pd.Series(gross_eq_arr, index=idx, name="gross_equity", dtype=float)
    turnover_s = pd.Series(turnover_arr, index=idx, name="turnover", dtype=float)
    held_df = pd.DataFrame(held_arr, index=idx, columns=cols, dtype=float)
    returns_frame = pd.DataFrame(
        {
            "price_pnl": price_pnl,
            "funding_pnl": funding_pnl,
            "gross_ret": gross_ret,
            "cost": cost_arr,
            "net_ret": net_ret,
            "turnover": turnover_arr,
            "gross_exposure": gross_exp,
            "net_exposure": net_exp,
            "equity": equity_arr,
            "gross_equity": gross_eq_arr,
        },
        index=idx,
        dtype=float,
    )

    return StatArbBacktestResult(
        equity_curve=equity_s,
        gross_equity_curve=gross_eq_s,
        turnover=turnover_s,
        returns=returns_frame,
        weights=weights_df,
        held_weights=held_df,
        net_sharpe=net_sr,
        gross_sharpe=gross_sr,
        sortino=sortino_val,
        max_drawdown=mdd,
        calmar=calmar_val,
        psr=psr_val,
        dsr=dsr_val,
        walk_forward=_json_safe(wf_diag),
        summary=summary,
    )


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   BOCPD Cointegration-Break Detection + Conformal Band Sizing +
#   Center Book Internal-Crossing Compatibility + O4 Veto
# ---------------------------------------------------------------------------

_W33_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_W33_D0 = Decimal("0")
_W33_D1 = Decimal("1")
_W33_Q4 = Decimal("0.0001")
_W33_Q6 = Decimal("0.000001")
_W33_Q8 = Decimal("0.00000001")

_W33_BOCPD_WATCH_PROB = Decimal("0.20")
_W33_BOCPD_BREAK_PROB = Decimal("0.45")
_W33_MIN_CONFORMAL_MULT = Decimal("0.15")
_W33_O4_VETO_SCORE = Decimal("0.70")
_W33_ERANK_FRAGILITY = Decimal("1.5")
_W33_ERANK_CROWDING = Decimal("2.5")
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


def _w33_dec(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, np.integer)):
        dec = Decimal(int(value))
    elif isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError(f"{name} cannot be empty")
        try:
            dec = Decimal(s)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid Decimal: {value!r}") from exc
    elif isinstance(value, (float, np.floating)):
        fv = float(value)
        if not math.isfinite(fv):
            raise ValueError(f"{name} must be finite, got {value!r}")
        dec = Decimal(repr(fv))
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite, got {value!r}")
    if not allow_negative and dec < _W33_D0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    if not allow_zero and dec == _W33_D0:
        raise ValueError(f"{name} must be non-zero, got {value!r}")
    return _W33_D0 if dec == _W33_D0 else dec


def _w33_dec_str(val: Decimal, q: Decimal = _W33_Q6) -> str:
    with localcontext(_W33_CTX):
        qv = val.quantize(q, rounding=ROUND_HALF_EVEN)
    if qv == _W33_D0:
        return "0"
    s = format(qv, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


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
    pair_id: str = "ETH-BTC",
    side: int = 1,
    z_score: Any = Decimal("2.2"),
    base_entry_band: Any = Decimal("2.0"),
    base_notional_usd: Any = Decimal("10000"),
    desired_qty: Any = Decimal("10"),
    internal_cross_offset_qty: Any = Decimal("0"),
    bocpd_changepoint_prob: Any = Decimal("0.05"),
    coint_p_value: Any = Decimal("0.01"),
    max_coint_p_value: Any = Decimal("0.05"),
    break_threshold: Any = _W33_BOCPD_BREAK_PROB,
    conformal_interval_width: Any = Decimal("1.0"),
    baseline_interval_width: Any = Decimal("1.0"),
    conformal_miscoverage_alpha: Any = Decimal("0.10"),
    conformal_target_alpha: Any = Decimal("0.10"),
    alpha_half_life_s: Any = Decimal("21600"),
    center_book_effective_rank: Optional[Any] = Decimal("4.0"),
    o4_manipulation_veto: bool = False,
    o4_manipulation_score: Any = Decimal("0"),
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `stat_arb_pca`.

    Enforces:
      - Online BOCPD cointegration-break detection + Engle-Granger p-value gate
      - Adaptive Conformal uncertainty band & size multiplier in [0.15, 1.00]
      - Center Book internal-crossing exact conservation split (`internal + external == desired`)
        plus urgency routing and effective-rank crowding shield
      - O4 manipulation radar veto & unconditional risk-reduction immunity
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: stat_arb_pca refuses live=True")
    if not isinstance(reduce_only, bool) or not isinstance(o4_manipulation_veto, bool):
        raise ValueError("reduce_only and o4_manipulation_veto must be bool")
    if isinstance(side, bool) or side not in (1, -1):
        raise ValueError(f"side must be +1 or -1, got {side!r}")
    pid = str(pair_id or "").strip().upper()
    if not pid:
        raise ValueError("pair_id must be a non-empty string")

    z_d = _w33_dec(z_score, "z_score", allow_negative=True)
    entry_band = _w33_dec(base_entry_band, "base_entry_band", allow_negative=False, allow_zero=False)
    notional = _w33_dec(base_notional_usd, "base_notional_usd", allow_negative=False)
    req_qty = _w33_dec(desired_qty, "desired_qty", allow_negative=False)
    cross_off = _w33_dec(internal_cross_offset_qty, "internal_cross_offset_qty", allow_negative=False)
    cp_prob = _w33_dec(bocpd_changepoint_prob, "bocpd_changepoint_prob", allow_negative=False)
    if cp_prob > _W33_D1:
        raise ValueError(f"bocpd_changepoint_prob must be in [0, 1], got {cp_prob!r}")
    coint_p = _w33_dec(coint_p_value, "coint_p_value", allow_negative=False)
    if coint_p > _W33_D1:
        raise ValueError(f"coint_p_value must be in [0, 1], got {coint_p!r}")
    max_p = _w33_dec(max_coint_p_value, "max_coint_p_value", allow_negative=False, allow_zero=False)
    brk_th = _w33_dec(break_threshold, "break_threshold", allow_negative=False, allow_zero=False)
    conf_w = _w33_dec(conformal_interval_width, "conformal_interval_width", allow_negative=False, allow_zero=False)
    base_w = _w33_dec(baseline_interval_width, "baseline_interval_width", allow_negative=False, allow_zero=False)
    alpha_t = _w33_dec(conformal_miscoverage_alpha, "conformal_miscoverage_alpha", allow_negative=False, allow_zero=False)
    alpha_tgt = _w33_dec(conformal_target_alpha, "conformal_target_alpha", allow_negative=False, allow_zero=False)
    if alpha_t >= _W33_D1 or alpha_tgt >= _W33_D1:
        raise ValueError("conformal alpha values must lie in (0, 1)")
    hl_s = _w33_dec(alpha_half_life_s, "alpha_half_life_s", allow_negative=False, allow_zero=False)
    erank = None if center_book_effective_rank is None else _w33_dec(center_book_effective_rank, "center_book_effective_rank", allow_negative=False, allow_zero=False)
    o4_score = _w33_dec(o4_manipulation_score, "o4_manipulation_score", allow_negative=False)
    if o4_score > _W33_D1:
        raise ValueError(f"o4_manipulation_score must be in [0, 1], got {o4_score!r}")

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)

    with localcontext(_W33_CTX):
        if cp_prob >= brk_th:
            bocpd_state = "CHANGEPOINT_BREAK"
            bocpd_mult = _W33_D0
        elif cp_prob >= _W33_BOCPD_WATCH_PROB:
            bocpd_state = "TRANSITION_WATCH"
            bocpd_mult = Decimal("0.50")
        else:
            bocpd_state = "STABLE"
            bocpd_mult = _W33_D1

        uncert_ratio = conf_w / base_w
        alpha_ratio = min(_W33_D1, alpha_t / alpha_tgt)
        raw_conf_mult = (_W33_D1 / max(_W33_D1, uncert_ratio)) * alpha_ratio
        conformal_mult = max(_W33_MIN_CONFORMAL_MULT, min(_W33_D1, raw_conf_mult))
        conformal_entry_band = entry_band * max(_W33_D1, uncert_ratio)

        if erank is None:
            netting_alert = "UNKNOWN_FAIL_SAFE"
            crowding_mult = Decimal("0.70")
        elif erank <= _W33_ERANK_FRAGILITY:
            netting_alert = "NETTING_FRAGILITY_ALERT"
            crowding_mult = Decimal("0.35")
        elif erank <= _W33_ERANK_CROWDING:
            netting_alert = "ELEVATED_CROWDING"
            crowding_mult = Decimal("0.70")
        else:
            netting_alert = "GREEN"
            crowding_mult = _W33_D1

        combined_mult = min(bocpd_mult, conformal_mult) * crowding_mult
        if bocpd_mult > _W33_D0:
            combined_mult = max(_W33_MIN_CONFORMAL_MULT, min(_W33_D1, combined_mult))

    o4_triggered = bool(o4_manipulation_veto or o4_score >= _W33_O4_VETO_SCORE)
    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)
    if o4_triggered:
        raw_vetoes.append("O4_MANIPULATION_SELF_DEFENCE")
    if bocpd_state == "CHANGEPOINT_BREAK":
        raw_vetoes.append("BOCPD_COINTEGRATION_BREAK_DETECTED")
    if coint_p > max_p:
        raw_vetoes.append("ENGLE_GRANGER_COINTEGRATION_LOST")
    if abs(z_d) < conformal_entry_band:
        raw_vetoes.append("Z_SCORE_INSIDE_CONFORMAL_BAND")

    if risk_red:
        allowed = True
        eff_mult = _W33_D1
        urgency_route = "IMMEDIATE_IOC"
        priority_rank = 0
        veto_reasons: List[str] = []
        bypassed_vetoes = list(raw_vetoes)
        action = f"ALLOW_{intent}"
    else:
        allowed = len(raw_vetoes) == 0
        eff_mult = combined_mult if allowed else _W33_D0
        urgency_route = "DEFER_TO_CROSS_WINDOW" if hl_s >= Decimal("3600") else "PASSIVE_ALO_POST_ONLY"
        priority_rank = 2
        veto_reasons = list(raw_vetoes)
        bypassed_vetoes = []
        action = "ALLOW_STAT_ARB_CENTER_BOOK" if allowed else "BLOCKED_ENTRY"

    with localcontext(_W33_CTX):
        scaled_qty = (req_qty * eff_mult).quantize(_W33_Q8, rounding=ROUND_HALF_EVEN)
        internal_qty = min(scaled_qty, cross_off).quantize(_W33_Q8, rounding=ROUND_HALF_EVEN)
        external_qty = (scaled_qty - internal_qty).quantize(_W33_Q8, rounding=ROUND_HALF_EVEN)
        conservation_ok = (internal_qty + external_qty) == scaled_qty
        eff_notional = notional * eff_mult

    return {
        "strategy": "stat_arb_pca",
        "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "pair_id": pid,
        "side": int(side),
        "order_intent": intent,
        "reduce_only": risk_red,
        "risk_reduction_bypass": risk_red,
        "allowed": allowed,
        "action": action,
        "bocpd_state": bocpd_state,
        "bocpd_changepoint_prob": _w33_dec_str(cp_prob, _W33_Q4),
        "coint_p_value": _w33_dec_str(coint_p, _W33_Q6),
        "conformal_uncertainty_ratio": _w33_dec_str(uncert_ratio, _W33_Q4),
        "conformal_size_mult": _w33_dec_str(conformal_mult, _W33_Q4),
        "conformal_entry_band": _w33_dec_str(conformal_entry_band, _W33_Q4),
        "z_score": _w33_dec_str(z_d, _W33_Q4),
        "center_book_pod_contract": {
            "pod_id": "stat_arb_pca",
            "pair_id": pid,
            "internal_crossing_eligible": True,
            "priority_rank": priority_rank,
            "urgency_route": urgency_route,
            "netting_alert_level": netting_alert,
            "desired_qty": _w33_dec_str(scaled_qty, _W33_Q8),
            "internal_qty": _w33_dec_str(internal_qty, _W33_Q8),
            "external_qty": _w33_dec_str(external_qty, _W33_Q8),
            "exact_conservation_ok": conservation_ok,
        },
        "o4_veto_active": o4_triggered,
        "effective_size_mult": _w33_dec_str(eff_mult, _W33_Q4),
        "base_notional_usd": _w33_dec_str(notional, _W33_Q4),
        "effective_notional_usd": _w33_dec_str(eff_notional, _W33_Q4),
        "telemetry_fresh": is_fresh,
        "telemetry_age_ms": age_ms,
        "clock_status": clock_status,
        "veto_reasons": veto_reasons,
        "bypassed_vetoes": bypassed_vetoes,
    }
