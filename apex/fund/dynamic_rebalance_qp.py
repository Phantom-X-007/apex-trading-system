"""APEX Creative Idea #11 — Multi-Horizon Garleanu-Pedersen Dynamic Optimal Rebalancing & Aim-Portfolio Control Engine.

Why this module exists:
- Naive single-period Markowitz full-rebalancing treats fast-decaying noisy microstructure signals
  identically to persistent carry, unlock/momentum, and macro alphas, churning positions into
  Hyperliquid taker fees (4.5 bp) and quadratic L2 market impact.
- Implements the exact discrete-time Garleanu & Pedersen (2013, Journal of Finance) multi-horizon
  optimal control solution:
    1. Exact Discrete-Time Algebraic Riccati Equation (DARE) solver for SPD risk covariance
       `gamma * Sigma` and SPD temporary impact `Lambda`:
           a = gamma * Sigma + rho * a - rho * a @ (Lambda + a)^{-1} @ a
           A_ww = Lambda @ (Lambda + a)^{-1} @ a
           R = (Lambda + a)^{-1} @ a
    2. Exact closed-form Multi-Horizon Aim Portfolio weighting slower-decaying alphas more heavily
       than fast-decaying alphas:
           w_aim = sum_k (gamma * Sigma + rho * phi_k * A_ww)^{-1} @ mu_{t,k}
    3. Exact one-step L1 fee no-trade band (proportional taker/maker fee + explicit min_trade_bp
       deadband) combined with exact closed-form KKT Euclidean projection onto hard mainnet pilot
       constraints (`max_coin = 0.05`, `max_gross = 2.0`, optional dollar neutrality `|sum(w)| <= 1e-10`).
    4. Strictly causal multi-asset backtest comparing Naive Full-Rebalance Markowitz against
       Garleanu-Pedersen Dynamic Aim Control under identical Hyperliquid fees & quadratic impact.

Safety boundaries (docs/GROUND_TRUTH.md §0, §1.1, §4, §6):
- Strictly offline, deterministic, pure Python stdlib + numpy/scipy.linalg only.
- Zero network calls, zero file/disk I/O, zero signing, zero secret reads, zero order submission.
- All serialized telemetry is finite and passes `json.dumps(..., allow_nan=False)`.
- Full mathematical specification: `docs/pending/DYNAMIC_REBALANCE_GP_SPEC.md`.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
from scipy.linalg import cho_factor, cho_solve, solve_discrete_are

# ------------------------------------------------------------------------------------------------ constants
HYPERLIQUID_TAKER_BP: float = 4.5  # GROUND_TRUTH.md §1.1 base tier perp taker fee
HYPERLIQUID_MAKER_BP: float = 1.5  # GROUND_TRUTH.md §1.1 base tier perp maker fee
HYPERLIQUID_SLIP_LARGE_BP: float = 2.0  # GROUND_TRUTH.md §1.1 top-10 liquid slippage
HYPERLIQUID_SLIP_SMALL_BP: float = 6.0  # GROUND_TRUTH.md §1.1 non-top-10 slippage
MAINNET_PILOT_MAX_COIN: float = 0.05  # GROUND_TRUTH.md §4 (mainnet.py:112-114)
MAINNET_PILOT_MAX_GROSS: float = 2.0  # GROUND_TRUTH.md §4 (mainnet.py:112-114)

_LN2: float = math.log(2.0)
_CLEAN_EPS: float = 1e-15


# ------------------------------------------------------------------------------------------------ helpers
def _clean_float(value: float) -> float:
    """Validate finiteness and return a plain Python float free of -0.0."""
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"non-finite float encountered: {value!r}")
    if abs(v) < _CLEAN_EPS:
        return 0.0
    return v


def _clean_tuple_1d(arr: np.ndarray) -> Tuple[float, ...]:
    a = np.asarray(arr, dtype=np.float64).ravel()
    if not np.all(np.isfinite(a)):
        raise ValueError("array contains non-finite values")
    return tuple(0.0 if abs(float(x)) < _CLEAN_EPS else float(x) for x in a)


def _clean_nested_2d(arr: np.ndarray) -> Tuple[Tuple[float, ...], ...]:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim != 2:
        raise ValueError(f"expected 2D array, got shape {a.shape}")
    if not np.all(np.isfinite(a)):
        raise ValueError("2D array contains non-finite values")
    return tuple(
        tuple(0.0 if abs(float(x)) < _CLEAN_EPS else float(x) for x in row)
        for row in a
    )


def decay_speed_from_half_life(half_life_periods: float) -> float:
    """Convert positive half-life (in model periods) into AR(1) mean-reversion speed phi in (0, 1]."""
    h = float(half_life_periods)
    if not math.isfinite(h) or h <= 0.0:
        raise ValueError(f"half_life_periods must be finite and > 0, got {half_life_periods!r}")
    retention = math.exp(-_LN2 / h)
    phi = 1.0 - retention
    return min(1.0, max(1e-15, phi))


def half_life_from_decay_speed(decay_speed: float) -> float:
    """Convert AR(1) mean-reversion speed phi in (0, 1] into half-life (in model periods)."""
    phi = float(decay_speed)
    if not math.isfinite(phi) or phi <= 0.0 or phi > 1.0:
        raise ValueError(f"decay_speed must be finite and in (0, 1], got {decay_speed!r}")
    if phi >= 1.0 - 1e-15:
        return 1e-6
    return -_LN2 / math.log(1.0 - phi)


def _validate_spd_matrix(
    mat: Union[np.ndarray, Sequence[Sequence[float]], Sequence[float]],
    name: str,
    *,
    allow_1d_diag: bool = False,
) -> np.ndarray:
    """Validate and symmetrize an SPD matrix (optionally expanding a positive 1D diagonal vector)."""
    arr = np.asarray(mat, dtype=np.float64)
    if allow_1d_diag and arr.ndim == 1:
        if arr.size == 0:
            raise ValueError(f"{name} must be non-empty")
        if not np.all(np.isfinite(arr)):
            raise ValueError(f"{name} contains non-finite entries")
        if np.any(arr <= 0.0):
            raise ValueError(f"{name} diagonal entries must be strictly positive")
        return np.diag(arr)
    if arr.ndim != 2 or arr.shape[0] != arr.shape[1] or arr.shape[0] == 0:
        raise ValueError(f"{name} must be a non-empty square 2D matrix, got shape {arr.shape}")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} contains non-finite entries")
    scale = max(1.0, float(np.max(np.abs(arr))))
    asym = float(np.max(np.abs(arr - arr.T)))
    if asym > 1e-8 * scale:
        raise ValueError(f"{name} is not symmetric (max |M - M.T| = {asym:.3e})")
    sym = 0.5 * (arr + arr.T)
    try:
        cho_factor(sym, lower=True, check_finite=False)
    except np.linalg.LinAlgError as exc:
        raise ValueError(f"{name} must be symmetric positive definite (SPD)") from exc
    return sym


# ------------------------------------------------------------------------------------------------ dataclasses
@dataclass(frozen=True)
class AlphaPredictorSpec:
    """Specification of a single exponentially mean-reverting alpha predictor horizon.

    Supply either `half_life_periods` (positive half-life in model periods) or explicit
    `decay_speed` (phi in (0, 1]). If both are provided, `decay_speed` is validated against
    `half_life_periods` when `half_life_periods` is explicitly non-default; if `decay_speed`
    is None it is derived via `phi = 1 - 2^{-1 / half_life_periods}`.
    """

    name: str
    half_life_periods: float
    decay_speed: Optional[float] = None
    weight: float = 1.0
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("AlphaPredictorSpec.name must be a non-empty string")
        w = _clean_float(self.weight)
        if w < 0.0:
            raise ValueError(f"AlphaPredictorSpec.weight must be >= 0, got {self.weight!r}")
        if self.decay_speed is None:
            h = _clean_float(self.half_life_periods)
            if h <= 0.0:
                raise ValueError(f"half_life_periods must be > 0, got {self.half_life_periods!r}")
            phi = decay_speed_from_half_life(h)
            object.__setattr__(self, "half_life_periods", h)
            object.__setattr__(self, "decay_speed", _clean_float(phi))
        else:
            phi = _clean_float(self.decay_speed)
            if phi <= 0.0 or phi > 1.0:
                raise ValueError(f"decay_speed must be in (0, 1], got {self.decay_speed!r}")
            h = _clean_float(self.half_life_periods)
            if h <= 0.0:
                raise ValueError(f"half_life_periods must be > 0, got {self.half_life_periods!r}")
            object.__setattr__(self, "half_life_periods", h)
            object.__setattr__(self, "decay_speed", phi)
        object.__setattr__(self, "weight", w)

    @property
    def effective_decay_speed(self) -> float:
        assert self.decay_speed is not None
        return float(self.decay_speed)

    @property
    def persistence(self) -> float:
        return _clean_float(1.0 - self.effective_decay_speed)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "half_life_periods": _clean_float(self.half_life_periods),
            "decay_speed": _clean_float(self.effective_decay_speed),
            "persistence": _clean_float(self.persistence),
            "weight": _clean_float(self.weight),
            "description": self.description,
        }


def default_apex_horizon_specs(periods_per_year: float = 365.0) -> Tuple[AlphaPredictorSpec, ...]:
    """Return canonical APEX 4-horizon alpha predictor specs scaled to the bar frequency."""
    ppy = _clean_float(periods_per_year)
    if ppy <= 0.0:
        raise ValueError(f"periods_per_year must be > 0, got {periods_per_year!r}")
    periods_per_day = ppy / 365.0
    periods_per_hour = periods_per_day / 24.0
    return (
        AlphaPredictorSpec(
            name="microstructure_1h",
            half_life_periods=max(1e-4, 1.0 * periods_per_hour),
            weight=1.0,
            description="1h fast-decaying orderbook/microstructure imbalance alpha",
        ),
        AlphaPredictorSpec(
            name="carry_24h",
            half_life_periods=max(1e-4, 1.0 * periods_per_day),
            weight=1.0,
            description="24h medium-decaying funding carry alpha",
        ),
        AlphaPredictorSpec(
            name="unlock_momentum_7d",
            half_life_periods=max(1e-4, 7.0 * periods_per_day),
            weight=1.0,
            description="7d slow-decaying unlock & cross-sectional momentum alpha",
        ),
        AlphaPredictorSpec(
            name="macro_30d",
            half_life_periods=max(1e-4, 30.0 * periods_per_day),
            weight=1.0,
            description="30d very-slow-decaying macro/structural alpha",
        ),
    )


@dataclass(frozen=True)
class DynamicControlConfig:
    """Configuration for Garleanu-Pedersen dynamic optimal rebalancing and pilot risk limits."""

    risk_aversion: float = 10.0
    discount_rho: float = 0.999
    taker_fee_bp: float = HYPERLIQUID_TAKER_BP
    maker_fee_bp: float = HYPERLIQUID_MAKER_BP
    maker_fraction: float = 0.0
    half_spread_bp: float = HYPERLIQUID_SLIP_LARGE_BP
    l1_cost_multiplier: float = 1.0
    min_trade_bp: float = 0.0
    max_coin: float = MAINNET_PILOT_MAX_COIN
    max_gross: float = MAINNET_PILOT_MAX_GROSS
    dollar_neutral: bool = True
    neutrality_tol: float = 1e-10
    periods_per_year: float = 365.0
    admm_max_iter: int = 400
    admm_tol: float = 1e-10
    riccati_tol: float = 1e-11
    riccati_max_iter: int = 5000

    def __post_init__(self) -> None:
        if _clean_float(self.risk_aversion) <= 0.0:
            raise ValueError(f"risk_aversion must be > 0, got {self.risk_aversion!r}")
        rho = _clean_float(self.discount_rho)
        if rho <= 0.0 or rho >= 1.0:
            raise ValueError(f"discount_rho must be strictly in (0, 1), got {self.discount_rho!r}")
        if _clean_float(self.taker_fee_bp) < 0.0 or _clean_float(self.maker_fee_bp) < 0.0:
            raise ValueError("fee bps must be non-negative")
        mf = _clean_float(self.maker_fraction)
        if mf < 0.0 or mf > 1.0:
            raise ValueError(f"maker_fraction must be in [0, 1], got {self.maker_fraction!r}")
        if _clean_float(self.half_spread_bp) < 0.0:
            raise ValueError("half_spread_bp must be non-negative")
        if _clean_float(self.l1_cost_multiplier) < 0.0:
            raise ValueError("l1_cost_multiplier must be non-negative")
        if _clean_float(self.min_trade_bp) < 0.0:
            raise ValueError("min_trade_bp must be non-negative")
        if _clean_float(self.max_coin) < 0.0 or _clean_float(self.max_gross) < 0.0:
            raise ValueError("max_coin and max_gross must be non-negative")
        if _clean_float(self.neutrality_tol) <= 0.0:
            raise ValueError("neutrality_tol must be > 0")
        if _clean_float(self.periods_per_year) <= 0.0:
            raise ValueError("periods_per_year must be > 0")
        if int(self.admm_max_iter) < 1 or int(self.riccati_max_iter) < 1:
            raise ValueError("iteration limits must be >= 1")
        if _clean_float(self.admm_tol) <= 0.0 or _clean_float(self.riccati_tol) <= 0.0:
            raise ValueError("tolerances must be > 0")

    @property
    def effective_linear_cost_bp(self) -> float:
        fee = (1.0 - self.maker_fraction) * self.taker_fee_bp + self.maker_fraction * self.maker_fee_bp
        return _clean_float(fee + self.half_spread_bp)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "risk_aversion": _clean_float(self.risk_aversion),
            "discount_rho": _clean_float(self.discount_rho),
            "taker_fee_bp": _clean_float(self.taker_fee_bp),
            "maker_fee_bp": _clean_float(self.maker_fee_bp),
            "maker_fraction": _clean_float(self.maker_fraction),
            "half_spread_bp": _clean_float(self.half_spread_bp),
            "effective_linear_cost_bp": _clean_float(self.effective_linear_cost_bp),
            "l1_cost_multiplier": _clean_float(self.l1_cost_multiplier),
            "min_trade_bp": _clean_float(self.min_trade_bp),
            "max_coin": _clean_float(self.max_coin),
            "max_gross": _clean_float(self.max_gross),
            "dollar_neutral": bool(self.dollar_neutral),
            "neutrality_tol": _clean_float(self.neutrality_tol),
            "periods_per_year": _clean_float(self.periods_per_year),
            "admm_max_iter": int(self.admm_max_iter),
            "admm_tol": _clean_float(self.admm_tol),
            "riccati_tol": _clean_float(self.riccati_tol),
            "riccati_max_iter": int(self.riccati_max_iter),
        }


@dataclass(frozen=True)
class RiccatiSolution:
    """Exact solution of the Garleanu-Pedersen Discrete-Time Algebraic Riccati Equation."""

    a_matrix: np.ndarray
    value_curvature: np.ndarray
    trade_rate: np.ndarray
    retention_rate: np.ndarray
    residual_norm: float
    relative_residual: float
    min_eigenvalue_a: float
    min_eigenvalue_aww: float
    trade_rate_eigs_min: float
    trade_rate_eigs_max: float
    mean_trade_rate: float
    solver_method: str
    converged: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "a_matrix": [list(row) for row in _clean_nested_2d(self.a_matrix)],
            "value_curvature": [list(row) for row in _clean_nested_2d(self.value_curvature)],
            "trade_rate": [list(row) for row in _clean_nested_2d(self.trade_rate)],
            "retention_rate": [list(row) for row in _clean_nested_2d(self.retention_rate)],
            "residual_norm": _clean_float(self.residual_norm),
            "relative_residual": _clean_float(self.relative_residual),
            "min_eigenvalue_a": _clean_float(self.min_eigenvalue_a),
            "min_eigenvalue_aww": _clean_float(self.min_eigenvalue_aww),
            "trade_rate_eigs_min": _clean_float(self.trade_rate_eigs_min),
            "trade_rate_eigs_max": _clean_float(self.trade_rate_eigs_max),
            "mean_trade_rate": _clean_float(self.mean_trade_rate),
            "solver_method": self.solver_method,
            "converged": bool(self.converged),
        }


@dataclass(frozen=True)
class DynamicTradeDecision:
    """Single-step strictly causal Garleanu-Pedersen dynamic rebalance decision."""

    target_weights: Tuple[float, ...]
    prev_weights: Tuple[float, ...]
    trade_weights: Tuple[float, ...]
    aim_weights: Tuple[float, ...]
    markowitz_weights: Tuple[float, ...]
    gp_unconstrained_weights: Tuple[float, ...]
    turnover: float
    gross_exposure: float
    net_exposure: float
    max_abs_weight: float
    no_trade_band_active_count: int
    zero_trade_certificate: bool
    linear_fee_cost: float
    quadratic_impact_cost: float
    total_execution_cost: float
    horizon_aim_contributions: Dict[str, Tuple[float, ...]]
    solver_iterations: int
    solver_residual: float
    constraints_satisfied: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "target_weights": list(self.target_weights),
            "prev_weights": list(self.prev_weights),
            "trade_weights": list(self.trade_weights),
            "aim_weights": list(self.aim_weights),
            "markowitz_weights": list(self.markowitz_weights),
            "gp_unconstrained_weights": list(self.gp_unconstrained_weights),
            "turnover": _clean_float(self.turnover),
            "gross_exposure": _clean_float(self.gross_exposure),
            "net_exposure": _clean_float(self.net_exposure),
            "max_abs_weight": _clean_float(self.max_abs_weight),
            "no_trade_band_active_count": int(self.no_trade_band_active_count),
            "zero_trade_certificate": bool(self.zero_trade_certificate),
            "linear_fee_cost": _clean_float(self.linear_fee_cost),
            "quadratic_impact_cost": _clean_float(self.quadratic_impact_cost),
            "total_execution_cost": _clean_float(self.total_execution_cost),
            "horizon_aim_contributions": {
                k: list(v) for k, v in self.horizon_aim_contributions.items()
            },
            "solver_iterations": int(self.solver_iterations),
            "solver_residual": _clean_float(self.solver_residual),
            "constraints_satisfied": bool(self.constraints_satisfied),
        }


@dataclass(frozen=True)
class StrategyPerformanceMetrics:
    """Annualized causal performance, turnover, friction, and risk-limit telemetry."""

    gross_sharpe: float
    net_sharpe: float
    annualized_gross_return: float
    annualized_net_return: float
    annualized_volatility: float
    annualized_turnover: float
    cost_drag_bps_per_year: float
    linear_cost_bps_per_year: float
    impact_cost_bps_per_year: float
    max_drawdown: float
    avg_gross_exposure: float
    max_gross_exposure: float
    max_coin_exposure: float
    max_abs_net_exposure: float
    zero_trade_bars: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "gross_sharpe": _clean_float(self.gross_sharpe),
            "net_sharpe": _clean_float(self.net_sharpe),
            "annualized_gross_return": _clean_float(self.annualized_gross_return),
            "annualized_net_return": _clean_float(self.annualized_net_return),
            "annualized_volatility": _clean_float(self.annualized_volatility),
            "annualized_turnover": _clean_float(self.annualized_turnover),
            "cost_drag_bps_per_year": _clean_float(self.cost_drag_bps_per_year),
            "linear_cost_bps_per_year": _clean_float(self.linear_cost_bps_per_year),
            "impact_cost_bps_per_year": _clean_float(self.impact_cost_bps_per_year),
            "max_drawdown": _clean_float(self.max_drawdown),
            "avg_gross_exposure": _clean_float(self.avg_gross_exposure),
            "max_gross_exposure": _clean_float(self.max_gross_exposure),
            "max_coin_exposure": _clean_float(self.max_coin_exposure),
            "max_abs_net_exposure": _clean_float(self.max_abs_net_exposure),
            "zero_trade_bars": int(self.zero_trade_bars),
        }


@dataclass(frozen=True)
class DynamicBacktestComparison:
    """Head-to-head strictly causal backtest comparison: GP Dynamic Control vs Naive Markowitz."""

    n_periods: int
    n_assets: int
    n_horizons: int
    periods_per_year: float
    asset_names: Tuple[str, ...]
    horizon_specs: Tuple[AlphaPredictorSpec, ...]
    config: DynamicControlConfig
    riccati_residual: float
    mean_trade_rate: float
    gp_metrics: StrategyPerformanceMetrics
    naive_metrics: StrategyPerformanceMetrics
    net_sharpe_uplift: float
    turnover_reduction_ratio: float
    cost_savings_bps_per_year: float
    gp_net_returns: Tuple[float, ...]
    naive_net_returns: Tuple[float, ...]
    gp_gross_returns: Tuple[float, ...]
    naive_gross_returns: Tuple[float, ...]
    gp_turnovers: Tuple[float, ...]
    naive_turnovers: Tuple[float, ...]
    gp_weights_history: Tuple[Tuple[float, ...], ...]
    naive_weights_history: Tuple[Tuple[float, ...], ...]
    all_constraints_verified: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "n_periods": int(self.n_periods),
            "n_assets": int(self.n_assets),
            "n_horizons": int(self.n_horizons),
            "periods_per_year": _clean_float(self.periods_per_year),
            "asset_names": list(self.asset_names),
            "horizon_specs": [s.to_dict() for s in self.horizon_specs],
            "config": self.config.to_dict(),
            "riccati_residual": _clean_float(self.riccati_residual),
            "mean_trade_rate": _clean_float(self.mean_trade_rate),
            "gp_metrics": self.gp_metrics.to_dict(),
            "naive_metrics": self.naive_metrics.to_dict(),
            "net_sharpe_uplift": _clean_float(self.net_sharpe_uplift),
            "turnover_reduction_ratio": _clean_float(self.turnover_reduction_ratio),
            "cost_savings_bps_per_year": _clean_float(self.cost_savings_bps_per_year),
            "gp_net_returns": list(self.gp_net_returns),
            "naive_net_returns": list(self.naive_net_returns),
            "gp_gross_returns": list(self.gp_gross_returns),
            "naive_gross_returns": list(self.naive_gross_returns),
            "gp_turnovers": list(self.gp_turnovers),
            "naive_turnovers": list(self.naive_turnovers),
            "gp_weights_history": [list(row) for row in self.gp_weights_history],
            "naive_weights_history": [list(row) for row in self.naive_weights_history],
            "all_constraints_verified": bool(self.all_constraints_verified),
        }


# ------------------------------------------------------------------------------------------------ causal Ledoit-Wolf
def ledoit_wolf_cov(returns_window: np.ndarray) -> np.ndarray:
    """Analytical Ledoit-Wolf shrinkage toward scaled identity target (pure NumPy, deterministic)."""
    x = np.asarray(returns_window, dtype=np.float64)
    if x.ndim != 2:
        raise ValueError(f"returns_window must be 2D, got shape {x.shape}")
    t_len, n_assets = x.shape
    if n_assets == 0:
        raise ValueError("returns_window must have at least one asset column")
    if t_len < 5:
        return np.eye(n_assets, dtype=np.float64) * 1e-3
    if not np.all(np.isfinite(x)):
        raise ValueError("returns_window contains non-finite values")

    xc = x - np.mean(x, axis=0, keepdims=True)
    sample_cov = (xc.T @ xc) / float(t_len)
    mu = float(np.trace(sample_cov)) / float(n_assets)
    target = mu * np.eye(n_assets, dtype=np.float64)
    delta2 = float(np.sum((sample_cov - target) ** 2))
    if delta2 <= 1e-18:
        return target + 1e-7 * np.eye(n_assets, dtype=np.float64)

    xc2 = xc * xc
    phi_mat = (xc2.T @ xc2) / float(t_len) - sample_cov * sample_cov
    phi = float(np.sum(phi_mat)) / float(t_len)
    shrink = float(np.clip(phi / delta2, 0.0, 1.0))
    cov = shrink * target + (1.0 - shrink) * sample_cov
    return 0.5 * (cov + cov.T) + 1e-7 * np.eye(n_assets, dtype=np.float64)


# ------------------------------------------------------------------------------------------------ Riccati DARE solver
def _riccati_residual_norm(
    a_mat: np.ndarray,
    q_mat: np.ndarray,
    lam: np.ndarray,
    rho: float,
) -> Tuple[float, np.ndarray]:
    """Compute exact Frobenius residual `||a - (Q + rho*a - rho*a*(Lambda + a)^{-1}*a)||_F` and R."""
    h_mat = 0.5 * ((lam + a_mat) + (lam + a_mat).T)
    h_cho = cho_factor(h_mat, lower=True, check_finite=False)
    trade_rate = cho_solve(h_cho, a_mat, check_finite=False)
    rhs = q_mat + rho * (a_mat - a_mat @ trade_rate)
    res_norm = float(np.linalg.norm(a_mat - rhs, ord="fro"))
    return res_norm, trade_rate


def _solve_riccati_fixed_point(
    q_mat: np.ndarray,
    lam: np.ndarray,
    rho: float,
    *,
    a_init: Optional[np.ndarray] = None,
    tol: float = 1e-11,
    max_iter: int = 5000,
) -> np.ndarray:
    """Monotone Thompson-contraction fixed-point solver for `a = Q + rho * Lambda * (Lambda + a)^{-1} * a`."""
    a_cur = q_mat.copy() if a_init is None else 0.5 * (a_init + a_init.T)
    for _ in range(max_iter):
        h_mat = 0.5 * ((lam + a_cur) + (lam + a_cur).T)
        h_cho = cho_factor(h_mat, lower=True, check_finite=False)
        trade_rate = cho_solve(h_cho, a_cur, check_finite=False)
        a_next = q_mat + rho * (lam @ trade_rate)
        a_next = 0.5 * (a_next + a_next.T)
        diff = float(np.linalg.norm(a_next - a_cur, ord="fro"))
        a_cur = a_next
        if diff <= tol * max(1.0, float(np.linalg.norm(a_cur, ord="fro"))):
            break
    return a_cur


def solve_gp_riccati(
    cov_matrix: Union[np.ndarray, Sequence[Sequence[float]]],
    impact_matrix: Union[np.ndarray, Sequence[Sequence[float]], Sequence[float]],
    risk_aversion: float,
    discount_rho: float = 0.999,
    *,
    tol: float = 1e-11,
    max_iter: int = 5000,
) -> RiccatiSolution:
    """Solve the exact Garleanu-Pedersen Discrete-Time Algebraic Riccati Equation (DARE).

    Solves for the unique SPD matrix `a` satisfying:
        a = gamma * Sigma + rho * a - rho * a @ (Lambda + a)^{-1} @ a
          = gamma * Sigma + rho * Lambda @ (Lambda + a)^{-1} @ a

    Parameters
    ----------
    cov_matrix : (N, N) SPD asset return covariance matrix Sigma.
    impact_matrix : (N, N) SPD quadratic impact matrix Lambda (or length-N positive diagonal).
    risk_aversion : strictly positive scalar risk aversion gamma.
    discount_rho : discount factor rho strictly in (0, 1). Default 0.999.
    tol : target Riccati residual tolerance (default 1e-11).
    max_iter : max iterations for fixed-point fallback/polishing.

    Returns
    -------
    RiccatiSolution containing `a_matrix`, `value_curvature` A_ww, `trade_rate` R,
    `retention_rate` (I - R), exact Riccati Frobenius residual, and SPD eigenvalue diagnostics.
    """
    sigma = _validate_spd_matrix(cov_matrix, "cov_matrix", allow_1d_diag=False)
    lam = _validate_spd_matrix(impact_matrix, "impact_matrix", allow_1d_diag=True)
    if sigma.shape != lam.shape:
        raise ValueError(
            f"cov_matrix shape {sigma.shape} does not match impact_matrix shape {lam.shape}"
        )

    gamma = _clean_float(risk_aversion)
    if gamma <= 0.0:
        raise ValueError(f"risk_aversion must be > 0, got {risk_aversion!r}")
    rho = _clean_float(discount_rho)
    if rho <= 0.0 or rho >= 1.0:
        raise ValueError(f"discount_rho must be strictly in (0, 1), got {discount_rho!r}")
    if _clean_float(tol) <= 0.0:
        raise ValueError(f"tol must be > 0, got {tol!r}")

    n = sigma.shape[0]
    q_mat = 0.5 * (gamma * sigma + (gamma * sigma).T)
    eye_n = np.eye(n, dtype=np.float64)
    a_dyn = math.sqrt(rho) * eye_n

    solver_method = "scipy_dare"
    a_mat: Optional[np.ndarray] = None
    try:
        raw_a = solve_discrete_are(a_dyn, eye_n, q_mat, lam, balanced=True)
        raw_a = 0.5 * (raw_a + raw_a.T)
        if np.all(np.isfinite(raw_a)):
            cho_factor(raw_a, lower=True, check_finite=False)
            a_mat = raw_a
    except Exception:
        a_mat = None

    if a_mat is None:
        solver_method = "fixed_point"
        a_mat = _solve_riccati_fixed_point(q_mat, lam, rho, tol=tol, max_iter=max_iter)
    else:
        res_check, _ = _riccati_residual_norm(a_mat, q_mat, lam, rho)
        a_norm_check = max(1.0, float(np.linalg.norm(a_mat, ord="fro")))
        if res_check > tol * a_norm_check:
            a_polished = _solve_riccati_fixed_point(
                q_mat, lam, rho, a_init=a_mat, tol=tol, max_iter=max_iter
            )
            res_pol, _ = _riccati_residual_norm(a_polished, q_mat, lam, rho)
            if res_pol < res_check:
                a_mat = a_polished
                solver_method = "scipy_dare_polished"

    res_norm, trade_rate = _riccati_residual_norm(a_mat, q_mat, lam, rho)
    a_frob = max(1e-15, float(np.linalg.norm(a_mat, ord="fro")))
    rel_res = res_norm / a_frob

    retention_rate = eye_n - trade_rate
    aww = lam @ trade_rate
    aww = 0.5 * (aww + aww.T)

    # Verify strict SPD of a_matrix and A_ww
    eigs_a = np.linalg.eigvalsh(a_mat)
    eigs_aww = np.linalg.eigvalsh(aww)
    min_eig_a = float(eigs_a[0])
    min_eig_aww = float(eigs_aww[0])
    if min_eig_a <= 0.0 or min_eig_aww <= 0.0:
        raise ValueError(
            f"Riccati solution lost SPD guarantee (min_eig_a={min_eig_a:.3e}, min_eig_aww={min_eig_aww:.3e})"
        )

    # Exact real eigenvalues of R via SPD similarity transform a^{1/2} (Lambda + a)^{-1} a^{1/2}
    eigvals_a, eigvecs_a = np.linalg.eigh(a_mat)
    sqrt_a = (eigvecs_a * np.sqrt(eigvals_a)) @ eigvecs_a.T
    h_mat = 0.5 * ((lam + a_mat) + (lam + a_mat).T)
    h_cho = cho_factor(h_mat, lower=True, check_finite=False)
    sym_r = sqrt_a @ cho_solve(h_cho, sqrt_a, check_finite=False)
    sym_r = 0.5 * (sym_r + sym_r.T)
    r_eigs = np.linalg.eigvalsh(sym_r)
    r_min = float(r_eigs[0])
    r_max = float(r_eigs[-1])
    mean_r = float(np.mean(r_eigs))

    converged = bool(res_norm <= max(tol, tol * a_frob) and 0.0 < r_min and r_max < 1.0)

    return RiccatiSolution(
        a_matrix=a_mat,
        value_curvature=aww,
        trade_rate=trade_rate,
        retention_rate=retention_rate,
        residual_norm=_clean_float(res_norm),
        relative_residual=_clean_float(rel_res),
        min_eigenvalue_a=_clean_float(min_eig_a),
        min_eigenvalue_aww=_clean_float(min_eig_aww),
        trade_rate_eigs_min=_clean_float(r_min),
        trade_rate_eigs_max=_clean_float(r_max),
        mean_trade_rate=_clean_float(mean_r),
        solver_method=solver_method,
        converged=converged,
    )


# ------------------------------------------------------------------------------------------------ Aim Portfolio
def _resolve_horizon_alphas(
    factor_alphas: Union[np.ndarray, Sequence[Any]],
    predictor_specs: Sequence[AlphaPredictorSpec],
    n_assets: int,
    factor_loadings: Optional[Union[np.ndarray, Sequence[Sequence[float]]]] = None,
) -> np.ndarray:
    """Resolve factor inputs into an (N, K) matrix of weighted per-horizon expected returns."""
    k_horizons = len(predictor_specs)
    if k_horizons == 0:
        raise ValueError("predictor_specs must contain at least one AlphaPredictorSpec")

    alpha_arr = np.asarray(factor_alphas, dtype=np.float64)
    if not np.all(np.isfinite(alpha_arr)):
        raise ValueError("factor_alphas contains non-finite values")

    if factor_loadings is not None:
        load_arr = np.asarray(factor_loadings, dtype=np.float64)
        if not np.all(np.isfinite(load_arr)):
            raise ValueError("factor_loadings contains non-finite values")
        if load_arr.shape != (n_assets, k_horizons):
            raise ValueError(
                f"factor_loadings must have shape ({n_assets}, {k_horizons}), got {load_arr.shape}"
            )
        if alpha_arr.ndim != 1 or alpha_arr.shape[0] != k_horizons:
            raise ValueError(
                f"with factor_loadings provided, factor_alphas must have shape ({k_horizons},), got {alpha_arr.shape}"
            )
        mu_mat = load_arr * alpha_arr[np.newaxis, :]
    else:
        if alpha_arr.ndim == 1 and k_horizons == 1 and alpha_arr.shape[0] == n_assets:
            mu_mat = alpha_arr[:, np.newaxis]
        elif alpha_arr.ndim == 2 and alpha_arr.shape == (n_assets, k_horizons):
            mu_mat = alpha_arr.copy()
        else:
            raise ValueError(
                f"factor_alphas must have shape ({n_assets}, {k_horizons}) (or ({n_assets},) when K=1), "
                f"got {alpha_arr.shape}"
            )

    weights = np.array([spec.weight for spec in predictor_specs], dtype=np.float64)
    return mu_mat * weights[np.newaxis, :]


def compute_aim_portfolio(
    factor_alphas: Union[np.ndarray, Sequence[Any]],
    predictor_specs: Sequence[AlphaPredictorSpec],
    cov_matrix: Union[np.ndarray, Sequence[Sequence[float]]],
    riccati_solution: RiccatiSolution,
    risk_aversion: float,
    discount_rho: float = 0.999,
    *,
    factor_loadings: Optional[Union[np.ndarray, Sequence[Sequence[float]]]] = None,
    return_breakdown: bool = False,
) -> Union[np.ndarray, Tuple[np.ndarray, Dict[str, np.ndarray]]]:
    """Compute the exact closed-form multi-horizon Garleanu-Pedersen Aim Portfolio.

    For each horizon k with decay speed phi_k in (0, 1] and weighted expected-return vector mu_{t,k}:
        w_{t,k}^{aim} = (gamma * Sigma + rho * phi_k * A_ww)^{-1} @ mu_{t,k}
        w_t^{aim} = sum_k w_{t,k}^{aim}

    Slower-decaying predictors (smaller phi_k) incur a smaller continuation-cost penalty
    `rho * phi_k * A_ww` and therefore receive strictly larger Aim-Portfolio weight than
    equally strong fast-decaying noisy predictors.
    """
    sigma = _validate_spd_matrix(cov_matrix, "cov_matrix", allow_1d_diag=False)
    n = sigma.shape[0]
    gamma = _clean_float(risk_aversion)
    if gamma <= 0.0:
        raise ValueError(f"risk_aversion must be > 0, got {risk_aversion!r}")
    rho = _clean_float(discount_rho)
    if rho <= 0.0 or rho >= 1.0:
        raise ValueError(f"discount_rho must be strictly in (0, 1), got {discount_rho!r}")
    if riccati_solution.value_curvature.shape != (n, n):
        raise ValueError(
            f"riccati_solution shape {riccati_solution.value_curvature.shape} != cov_matrix shape {(n, n)}"
        )

    mu_mat = _resolve_horizon_alphas(
        factor_alphas, predictor_specs, n_assets=n, factor_loadings=factor_loadings
    )
    q_mat = gamma * sigma
    aww = riccati_solution.value_curvature

    aim_total = np.zeros(n, dtype=np.float64)
    breakdown: Dict[str, np.ndarray] = {}

    for k, spec in enumerate(predictor_specs):
        phi_k = spec.effective_decay_speed
        mk = q_mat + (rho * phi_k) * aww
        mk = 0.5 * (mk + mk.T)
        mk_cho = cho_factor(mk, lower=True, check_finite=False)
        w_k = cho_solve(mk_cho, mu_mat[:, k], check_finite=False)
        aim_total += w_k
        breakdown[spec.name] = w_k

    if return_breakdown:
        return aim_total, breakdown
    return aim_total


# ------------------------------------------------------------------------------------------------ exact constraint projection
def _solve_clip_sum_zero(x: np.ndarray, w_cap: float) -> Tuple[float, np.ndarray]:
    """Solve `sum(clip(x - mu, -w_cap, w_cap)) == 0` via safeguarded piecewise-linear Newton."""
    mu = float(np.mean(x))
    d = x - mu
    if float(np.max(np.abs(d))) <= w_cap:
        return mu, d

    lo = float(np.min(x)) - w_cap - 1.0
    hi = float(np.max(x)) + w_cap + 1.0
    for _ in range(80):
        diff = x - mu
        w = np.clip(diff, -w_cap, w_cap)
        val = float(np.sum(w))
        if abs(val) <= 1e-14:
            return mu, w
        if val > 0.0:
            lo = mu
        else:
            hi = mu
        active = int(np.count_nonzero((diff > -w_cap) & (diff < w_cap)))
        if active > 0:
            cand = mu + val / float(active)
            if lo < cand < hi:
                mu = cand
                continue
        mid = 0.5 * (lo + hi)
        if mid == lo or mid == hi:
            return mid, np.clip(x - mid, -w_cap, w_cap)
        mu = mid
    return mu, np.clip(x - mu, -w_cap, w_cap)


def _solve_capped_pos_sum(
    z: np.ndarray,
    w_cap: float,
    target: float,
    lo: float,
    hi: float,
    *,
    decreasing: bool,
) -> float:
    """Safeguarded piecewise-linear Newton for `sum(clip(z - u, 0, w_cap)) == target` (or `u - z`)."""
    a, b = float(lo), float(hi)
    u = 0.5 * (a + b)
    tol = 1e-14 * max(1.0, abs(target))
    for _ in range(80):
        diff = (z - u) if decreasing else (u - z)
        w = np.clip(diff, 0.0, w_cap)
        val = float(np.sum(w))
        err = val - target
        if abs(err) <= tol:
            return u
        if decreasing:
            if err > 0.0:
                a = u
            else:
                b = u
        else:
            if err < 0.0:
                a = u
            else:
                b = u
        active = int(np.count_nonzero((diff > 0.0) & (diff < w_cap)))
        if active > 0:
            cand = (u + err / float(active)) if decreasing else (u - err / float(active))
            if a < cand < b:
                u = cand
                continue
        mid = 0.5 * (a + b)
        if mid == a or mid == b:
            return mid
        u = mid
    return 0.5 * (a + b)


def project_pilot_constraints(
    weights: Union[np.ndarray, Sequence[float]],
    *,
    max_coin: float = MAINNET_PILOT_MAX_COIN,
    max_gross: float = MAINNET_PILOT_MAX_GROSS,
    dollar_neutral: bool = True,
    tol: float = 1e-12,
) -> np.ndarray:
    """Exact closed-form KKT Euclidean projection onto hard APEX pilot portfolio constraints.

    Feasible set:
        F = { w in R^N : |w_i| <= max_coin, ||w||_1 <= max_gross, (sum(w) == 0 if dollar_neutral) }.
    """
    x = np.asarray(weights, dtype=np.float64).ravel()
    n = x.size
    if not np.all(np.isfinite(x)):
        raise ValueError("weights contains non-finite values")
    w_cap = _clean_float(max_coin)
    g_cap = _clean_float(max_gross)
    if w_cap < 0.0 or g_cap < 0.0:
        raise ValueError("max_coin and max_gross must be non-negative")
    if n == 0 or w_cap == 0.0 or g_cap == 0.0:
        return np.zeros(n, dtype=np.float64)
    if dollar_neutral and n < 2:
        return np.zeros(n, dtype=np.float64)

    if not dollar_neutral:
        y = np.clip(x, -w_cap, w_cap)
        if float(np.sum(np.abs(y))) <= g_cap + tol:
            return y
        abs_x = np.abs(x)
        nu = _solve_capped_pos_sum(
            abs_x, w_cap, g_cap, 0.0, float(np.max(abs_x)), decreasing=True
        )
        out = np.sign(x) * np.clip(abs_x - nu, 0.0, w_cap)
        return np.clip(out, -w_cap, w_cap)

    # Dollar-neutral exact KKT projection
    x_min = float(np.min(x))
    x_max = float(np.max(x))
    if x_max - x_min <= 1e-15:
        return np.zeros(n, dtype=np.float64)

    # Phase 1: nu = 0, exact root of sum(clip(x - mu0, -w_cap, w_cap)) == 0
    mu0, w0 = _solve_clip_sum_zero(x, w_cap)
    gross0 = float(np.sum(np.abs(w0)))
    if gross0 <= g_cap + tol:
        return w0

    # Phase 2: nu > 0 active gross cap, exact decoupled (u_+, u_-) thresholds
    half_g = 0.5 * g_cap
    u_plus = _solve_capped_pos_sum(x, w_cap, half_g, mu0, x_max, decreasing=True)
    u_minus = _solve_capped_pos_sum(x, w_cap, half_g, x_min, mu0, decreasing=False)
    w_pos = np.clip(x - u_plus, 0.0, w_cap)
    w_neg = np.clip(u_minus - x, 0.0, w_cap)
    out = w_pos - w_neg
    return np.clip(out, -w_cap, w_cap)


def _check_feasibility(
    w: np.ndarray,
    *,
    max_coin: float,
    max_gross: float,
    dollar_neutral: bool,
    neutrality_tol: float,
) -> bool:
    if w.size == 0:
        return True
    if not np.all(np.isfinite(w)):
        return False
    if float(np.max(np.abs(w))) > max_coin + 1e-10:
        return False
    if float(np.sum(np.abs(w))) > max_gross + 1e-9:
        return False
    if dollar_neutral and abs(float(np.sum(w))) > neutrality_tol:
        return False
    return True


# ------------------------------------------------------------------------------------------------ L1 + GP Consensus ADMM
def _solve_constrained_l1_gp_step(
    w_gp: np.ndarray,
    w_prev: np.ndarray,
    h_mat: np.ndarray,
    c_tilde: np.ndarray,
    config: DynamicControlConfig,
) -> Tuple[np.ndarray, bool, int, float]:
    """Solve `min_{w in F} 0.5*(w - w_gp)^T H (w - w_gp) + sum_i c_tilde_i |w_i - w_prev_i|`."""
    n = w_gp.size
    prev_feasible = _check_feasibility(
        w_prev,
        max_coin=config.max_coin,
        max_gross=config.max_gross,
        dollar_neutral=config.dollar_neutral,
        neutrality_tol=min(config.neutrality_tol, 1e-11),
    )

    # Exact KKT zero-trade certificate when w_prev is already feasible
    if prev_feasible:
        grad_at_prev = h_mat @ (w_gp - w_prev)
        if float(np.max(np.abs(grad_at_prev) - c_tilde)) <= 1e-15:
            return w_prev.copy(), True, 0, 0.0

    # Exact fast-path when L1 penalty is zero and unconstrained GP target is already feasible
    has_l1 = bool(np.any(c_tilde > 0.0))
    if not has_l1 and _check_feasibility(
        w_gp,
        max_coin=config.max_coin,
        max_gross=config.max_gross,
        dollar_neutral=config.dollar_neutral,
        neutrality_tol=min(config.neutrality_tol, 1e-11),
    ):
        return w_gp.copy(), False, 0, 0.0

    # Optimal ADMM penalty parameter balancing quadratic Hessian spectrum
    h_eigs = np.linalg.eigvalsh(h_mat)
    sigma = math.sqrt(max(float(h_eigs[0]), 1e-12) * max(float(h_eigs[-1]), 1e-12))
    sigma = float(np.clip(sigma, 1e-6, 1e6))

    rhs_base = h_mat @ w_gp
    eye_n = np.eye(n, dtype=np.float64)

    if not has_l1:
        # 1-block ADMM for exact H-weighted projection onto F
        sys_cho = cho_factor(h_mat + sigma * eye_n, lower=True, check_finite=False)
        z1 = project_pilot_constraints(
            w_gp,
            max_coin=config.max_coin,
            max_gross=config.max_gross,
            dollar_neutral=config.dollar_neutral,
        )
        u1 = np.zeros(n, dtype=np.float64)
        residual = math.inf
        iters = 0
        for it in range(1, config.admm_max_iter + 1):
            iters = it
            w = cho_solve(sys_cho, rhs_base + sigma * (z1 - u1), check_finite=False)
            z1_next = project_pilot_constraints(
                w + u1,
                max_coin=config.max_coin,
                max_gross=config.max_gross,
                dollar_neutral=config.dollar_neutral,
            )
            u1 = u1 + w - z1_next
            r_p = float(np.max(np.abs(w - z1_next)))
            r_d = float(sigma * np.max(np.abs(z1_next - z1)))
            z1 = z1_next
            residual = max(r_p, r_d)
            if residual <= config.admm_tol:
                break
        return z1, False, iters, residual

    # 2-block Over-Relaxed Consensus ADMM (alpha=1.6) splitting F and L1 soft-thresholding around w_prev
    alpha_relax = 1.6
    one_minus_alpha = 1.0 - alpha_relax
    sys_cho = cho_factor(h_mat + (2.0 * sigma) * eye_n, lower=True, check_finite=False)
    thresh = c_tilde / sigma
    z1 = project_pilot_constraints(
        w_prev,
        max_coin=config.max_coin,
        max_gross=config.max_gross,
        dollar_neutral=config.dollar_neutral,
    )
    z2 = z1.copy()
    u1 = np.zeros(n, dtype=np.float64)
    u2 = np.zeros(n, dtype=np.float64)

    residual = math.inf
    iters = 0
    for it in range(1, config.admm_max_iter + 1):
        iters = it
        w = cho_solve(
            sys_cho,
            rhs_base + sigma * (z1 - u1 + z2 - u2),
            check_finite=False,
        )
        w_hat1 = alpha_relax * w + one_minus_alpha * z1
        w_hat2 = alpha_relax * w + one_minus_alpha * z2

        z1_next = project_pilot_constraints(
            w_hat1 + u1,
            max_coin=config.max_coin,
            max_gross=config.max_gross,
            dollar_neutral=config.dollar_neutral,
        )
        diff = (w_hat2 + u2) - w_prev
        z2_next = w_prev + np.sign(diff) * np.maximum(np.abs(diff) - thresh, 0.0)

        u1 = u1 + w_hat1 - z1_next
        u2 = u2 + w_hat2 - z2_next

        r_p = max(
            float(np.max(np.abs(w - z1_next))),
            float(np.max(np.abs(w - z2_next))),
        )
        r_d = sigma * max(
            float(np.max(np.abs(z1_next - z1))),
            float(np.max(np.abs(z2_next - z2))),
        )
        z1 = z1_next
        z2 = z2_next
        residual = max(r_p, r_d)
        if residual <= config.admm_tol:
            break

    return z1, False, iters, residual


# ------------------------------------------------------------------------------------------------ single-step control
def step_dynamic_rebalance(
    prev_weights: Union[np.ndarray, Sequence[float]],
    factor_alphas: Union[np.ndarray, Sequence[Any]],
    predictor_specs: Sequence[AlphaPredictorSpec],
    cov_matrix: Union[np.ndarray, Sequence[Sequence[float]]],
    impact_matrix: Union[np.ndarray, Sequence[Sequence[float]], Sequence[float]],
    config: DynamicControlConfig = DynamicControlConfig(),
    *,
    riccati: Optional[RiccatiSolution] = None,
    linear_cost_vec: Optional[Union[np.ndarray, Sequence[float]]] = None,
    factor_loadings: Optional[Union[np.ndarray, Sequence[Sequence[float]]]] = None,
) -> DynamicTradeDecision:
    """Execute one strictly causal Garleanu-Pedersen dynamic rebalance control step.

    Applies:
      1. Multi-horizon Aim Portfolio weighting persistence against trading costs,
      2. Optimal Riccati partial adjustment `Delta w^{GP} = R (w^{aim} - w_{t-1})`,
      3. Exact L1 fee no-trade band (proportional taker/maker fee + explicit `min_trade_bp`),
      4. Hard mainnet pilot box (`max_coin`), gross (`max_gross`), and dollar-neutral projection.
    """
    sigma = _validate_spd_matrix(cov_matrix, "cov_matrix", allow_1d_diag=False)
    lam = _validate_spd_matrix(impact_matrix, "impact_matrix", allow_1d_diag=True)
    n = sigma.shape[0]
    if lam.shape != (n, n):
        raise ValueError(f"impact_matrix shape {lam.shape} != cov_matrix shape {(n, n)}")

    w_prev = np.asarray(prev_weights, dtype=np.float64).ravel()
    if w_prev.shape != (n,):
        raise ValueError(f"prev_weights must have length {n}, got shape {w_prev.shape}")
    if not np.all(np.isfinite(w_prev)):
        raise ValueError("prev_weights contains non-finite values")

    sol = (
        riccati
        if riccati is not None
        else solve_gp_riccati(
            sigma,
            lam,
            config.risk_aversion,
            config.discount_rho,
            tol=config.riccati_tol,
            max_iter=config.riccati_max_iter,
        )
    )
    if sol.a_matrix.shape != (n, n):
        raise ValueError(f"riccati shape {sol.a_matrix.shape} != cov_matrix shape {(n, n)}")

    aim_result = compute_aim_portfolio(
        factor_alphas,
        predictor_specs,
        sigma,
        sol,
        config.risk_aversion,
        config.discount_rho,
        factor_loadings=factor_loadings,
        return_breakdown=True,
    )
    assert isinstance(aim_result, tuple)
    w_aim, breakdown = aim_result

    # Reference myopic single-period Markowitz portfolio
    mu_mat = _resolve_horizon_alphas(
        factor_alphas, predictor_specs, n_assets=n, factor_loadings=factor_loadings
    )
    mu_total = np.sum(mu_mat, axis=1)
    q_cho = cho_factor(config.risk_aversion * sigma, lower=True, check_finite=False)
    w_markowitz = cho_solve(q_cho, mu_total, check_finite=False)

    # Unconstrained GP partial rebalance
    w_gp = w_prev + sol.trade_rate @ (w_aim - w_prev)

    # One-way linear fee vector (dimensionless return units)
    if linear_cost_vec is not None:
        c_vec = np.asarray(linear_cost_vec, dtype=np.float64).ravel()
        if c_vec.shape != (n,):
            raise ValueError(f"linear_cost_vec must have length {n}, got shape {c_vec.shape}")
        if not np.all(np.isfinite(c_vec)) or np.any(c_vec < 0.0):
            raise ValueError("linear_cost_vec must be finite and non-negative")
    else:
        c_vec = np.full(n, config.effective_linear_cost_bp * 1e-4, dtype=np.float64)

    h_mat = 0.5 * ((lam + sol.a_matrix) + (lam + sol.a_matrix).T)
    min_trade_weight = config.min_trade_bp * 1e-4
    c_tilde = np.maximum(config.l1_cost_multiplier * c_vec, np.diag(h_mat) * min_trade_weight)

    w_target, zero_cert, solver_iters, solver_res = _solve_constrained_l1_gp_step(
        w_gp, w_prev, h_mat, c_tilde, config
    )

    dw = w_target - w_prev
    turnover = float(np.sum(np.abs(dw)))
    gross_exposure = float(np.sum(np.abs(w_target)))
    net_exposure = float(np.sum(w_target))
    max_abs_weight = float(np.max(np.abs(w_target))) if n > 0 else 0.0
    no_trade_count = int(np.sum(np.abs(dw) <= 1e-8))
    linear_fee = float(np.dot(c_vec, np.abs(dw)))
    quad_impact = float(0.5 * float(dw @ (lam @ dw)))
    total_cost = linear_fee + quad_impact
    ok_constraints = _check_feasibility(
        w_target,
        max_coin=config.max_coin,
        max_gross=config.max_gross,
        dollar_neutral=config.dollar_neutral,
        neutrality_tol=config.neutrality_tol,
    )

    return DynamicTradeDecision(
        target_weights=_clean_tuple_1d(w_target),
        prev_weights=_clean_tuple_1d(w_prev),
        trade_weights=_clean_tuple_1d(dw),
        aim_weights=_clean_tuple_1d(w_aim),
        markowitz_weights=_clean_tuple_1d(w_markowitz),
        gp_unconstrained_weights=_clean_tuple_1d(w_gp),
        turnover=_clean_float(turnover),
        gross_exposure=_clean_float(gross_exposure),
        net_exposure=_clean_float(net_exposure),
        max_abs_weight=_clean_float(max_abs_weight),
        no_trade_band_active_count=no_trade_count,
        zero_trade_certificate=bool(zero_cert),
        linear_fee_cost=_clean_float(linear_fee),
        quadratic_impact_cost=_clean_float(quad_impact),
        total_execution_cost=_clean_float(total_cost),
        horizon_aim_contributions={k: _clean_tuple_1d(v) for k, v in breakdown.items()},
        solver_iterations=int(solver_iters),
        solver_residual=_clean_float(solver_res),
        constraints_satisfied=bool(ok_constraints),
    )


# ------------------------------------------------------------------------------------------------ performance metrics
def _compute_sharpe(returns: np.ndarray, periods_per_year: float) -> float:
    r = np.asarray(returns, dtype=np.float64)
    if r.size < 2:
        return 0.0
    sd = float(np.std(r, ddof=1))
    if not math.isfinite(sd) or sd <= 1e-15:
        return 0.0
    return _clean_float((float(np.mean(r)) / sd) * math.sqrt(periods_per_year))


def _compute_max_drawdown(returns: np.ndarray) -> float:
    r = np.asarray(returns, dtype=np.float64)
    if r.size == 0:
        return 0.0
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    for ret in r:
        equity = max(1e-12, equity * (1.0 + float(ret)))
        if equity > peak:
            peak = equity
        dd = 1.0 - equity / peak
        if dd > max_dd:
            max_dd = dd
    return _clean_float(max_dd)


def _summarize_strategy(
    gross_returns: np.ndarray,
    net_returns: np.ndarray,
    turnovers: np.ndarray,
    linear_costs: np.ndarray,
    impact_costs: np.ndarray,
    weights_hist: np.ndarray,
    periods_per_year: float,
) -> StrategyPerformanceMetrics:
    total_costs = linear_costs + impact_costs
    gross_exp = np.sum(np.abs(weights_hist), axis=1)
    net_exp = np.abs(np.sum(weights_hist, axis=1))
    coin_exp = np.max(np.abs(weights_hist), axis=1)
    ann_vol = (
        float(np.std(net_returns, ddof=1)) * math.sqrt(periods_per_year)
        if net_returns.size >= 2
        else 0.0
    )
    return StrategyPerformanceMetrics(
        gross_sharpe=_compute_sharpe(gross_returns, periods_per_year),
        net_sharpe=_compute_sharpe(net_returns, periods_per_year),
        annualized_gross_return=_clean_float(float(np.mean(gross_returns)) * periods_per_year),
        annualized_net_return=_clean_float(float(np.mean(net_returns)) * periods_per_year),
        annualized_volatility=_clean_float(ann_vol),
        annualized_turnover=_clean_float(float(np.mean(turnovers)) * periods_per_year),
        cost_drag_bps_per_year=_clean_float(float(np.mean(total_costs)) * periods_per_year * 1e4),
        linear_cost_bps_per_year=_clean_float(float(np.mean(linear_costs)) * periods_per_year * 1e4),
        impact_cost_bps_per_year=_clean_float(float(np.mean(impact_costs)) * periods_per_year * 1e4),
        max_drawdown=_compute_max_drawdown(net_returns),
        avg_gross_exposure=_clean_float(float(np.mean(gross_exp))),
        max_gross_exposure=_clean_float(float(np.max(gross_exp))),
        max_coin_exposure=_clean_float(float(np.max(coin_exp))),
        max_abs_net_exposure=_clean_float(float(np.max(net_exp))),
        zero_trade_bars=int(np.sum(turnovers <= 1e-10)),
    )


# ------------------------------------------------------------------------------------------------ causal backtest
def simulate_gp_vs_naive_causal(
    asset_returns: Union[np.ndarray, Sequence[Sequence[float]]],
    factor_alphas_panel: Union[np.ndarray, Sequence[Any]],
    predictor_specs: Sequence[AlphaPredictorSpec],
    cov_matrix: Optional[Union[np.ndarray, Sequence[Sequence[float]]]] = None,
    impact_matrix: Optional[Union[np.ndarray, Sequence[Sequence[float]], Sequence[float]]] = None,
    config: DynamicControlConfig = DynamicControlConfig(),
    *,
    asset_names: Optional[Sequence[str]] = None,
    linear_cost_vec: Optional[Union[np.ndarray, Sequence[float]]] = None,
    factor_loadings: Optional[Union[np.ndarray, Sequence[Sequence[float]]]] = None,
    cov_window: int = 60,
    impact_diag_scale: float = 0.04,
    funding_rates: Optional[Union[np.ndarray, Sequence[Sequence[float]]]] = None,
) -> DynamicBacktestComparison:
    """Strictly causal head-to-head simulation: Garleanu-Pedersen Dynamic Control vs Naive Markowitz.

    Causal timing contract (GROUND_TRUTH.md §2 & §6):
      - `asset_returns[t]` is the realized return vector over bar `t` (close t-1 -> close t).
      - `factor_alphas_panel[t]` is the multi-horizon alpha signal observed at close of bar `t`.
      - `funding_rates[t]` (optional) is the funding settled during bar `t` (long pays positive).
      - At bar `t`:
          1. Positions held from bar `t-1` earn `asset_returns[t]` (and `-funding_rates[t]`)
             and drift causally to `w_prev_drift`.
          2. Covariance `Sigma_t` is either the supplied fixed a priori SPD `cov_matrix` or
             strictly causal trailing Ledoit-Wolf shrinkage over `asset_returns[:t+1]`.
          3. Both strategies decide `w_t` using ONLY information <= `t`, pay identical linear
             Hyperliquid fees `c^T |dw_t|` and quadratic impact `0.5 * dw_t^T Lambda dw_t`,
             and enforce identical hard pilot caps (`max_coin`, `max_gross`, `dollar_neutral`).
    """
    rets = np.asarray(asset_returns, dtype=np.float64)
    if rets.ndim != 2 or rets.shape[0] < 2 or rets.shape[1] < 1:
        raise ValueError(f"asset_returns must have shape (T>=2, N>=1), got {rets.shape}")
    if not np.all(np.isfinite(rets)):
        raise ValueError("asset_returns contains non-finite values")
    t_len, n_assets = rets.shape

    specs = tuple(predictor_specs)
    k_horizons = len(specs)
    if k_horizons == 0:
        raise ValueError("predictor_specs must be non-empty")

    alphas = np.asarray(factor_alphas_panel, dtype=np.float64)
    if not np.all(np.isfinite(alphas)):
        raise ValueError("factor_alphas_panel contains non-finite values")
    if factor_loadings is not None:
        load_arr = np.asarray(factor_loadings, dtype=np.float64)
        if load_arr.shape != (n_assets, k_horizons) or not np.all(np.isfinite(load_arr)):
            raise ValueError(
                f"factor_loadings must be finite with shape ({n_assets}, {k_horizons}), got {load_arr.shape}"
            )
        if alphas.shape != (t_len, k_horizons):
            raise ValueError(
                f"with factor_loadings, factor_alphas_panel must have shape ({t_len}, {k_horizons}), "
                f"got {alphas.shape}"
            )
    else:
        if alphas.ndim == 2 and k_horizons == 1 and alphas.shape == (t_len, n_assets):
            alphas = alphas[:, :, np.newaxis]
        elif alphas.shape != (t_len, n_assets, k_horizons):
            raise ValueError(
                f"factor_alphas_panel must have shape ({t_len}, {n_assets}, {k_horizons}), "
                f"got {alphas.shape}"
            )
        load_arr = None

    if funding_rates is not None:
        fund = np.asarray(funding_rates, dtype=np.float64)
        if fund.shape != (t_len, n_assets) or not np.all(np.isfinite(fund)):
            raise ValueError(
                f"funding_rates must be finite with shape ({t_len}, {n_assets}), got {fund.shape}"
            )
    else:
        fund = None

    if asset_names is None:
        names = tuple(f"ASSET_{i:02d}" for i in range(n_assets))
    else:
        names = tuple(str(nm) for nm in asset_names)
        if len(names) != n_assets:
            raise ValueError(f"asset_names length {len(names)} != n_assets {n_assets}")

    if cov_window < 5:
        raise ValueError(f"cov_window must be >= 5, got {cov_window!r}")

    if impact_matrix is None:
        scale = _clean_float(impact_diag_scale)
        if scale <= 0.0:
            raise ValueError(f"impact_diag_scale must be > 0, got {impact_diag_scale!r}")
        lam = np.eye(n_assets, dtype=np.float64) * scale
    else:
        lam = _validate_spd_matrix(impact_matrix, "impact_matrix", allow_1d_diag=True)
        if lam.shape != (n_assets, n_assets):
            raise ValueError(f"impact_matrix shape {lam.shape} != ({n_assets}, {n_assets})")

    if linear_cost_vec is not None:
        c_vec = np.asarray(linear_cost_vec, dtype=np.float64).ravel()
        if c_vec.shape != (n_assets,) or not np.all(np.isfinite(c_vec)) or np.any(c_vec < 0.0):
            raise ValueError("linear_cost_vec must be finite, non-negative, length n_assets")
    else:
        c_vec = np.full(n_assets, config.effective_linear_cost_bp * 1e-4, dtype=np.float64)

    fixed_sigma: Optional[np.ndarray] = None
    fixed_riccati: Optional[RiccatiSolution] = None
    if cov_matrix is not None:
        fixed_sigma = _validate_spd_matrix(cov_matrix, "cov_matrix", allow_1d_diag=False)
        if fixed_sigma.shape != (n_assets, n_assets):
            raise ValueError(f"cov_matrix shape {fixed_sigma.shape} != ({n_assets}, {n_assets})")
        fixed_riccati = solve_gp_riccati(
            fixed_sigma,
            lam,
            config.risk_aversion,
            config.discount_rho,
            tol=config.riccati_tol,
            max_iter=config.riccati_max_iter,
        )

    gp_w_hist = np.zeros((t_len, n_assets), dtype=np.float64)
    naive_w_hist = np.zeros((t_len, n_assets), dtype=np.float64)
    gp_gross = np.zeros(t_len, dtype=np.float64)
    naive_gross = np.zeros(t_len, dtype=np.float64)
    gp_net = np.zeros(t_len, dtype=np.float64)
    naive_net = np.zeros(t_len, dtype=np.float64)
    gp_turn = np.zeros(t_len, dtype=np.float64)
    naive_turn = np.zeros(t_len, dtype=np.float64)
    gp_lin_cost = np.zeros(t_len, dtype=np.float64)
    naive_lin_cost = np.zeros(t_len, dtype=np.float64)
    gp_imp_cost = np.zeros(t_len, dtype=np.float64)
    naive_imp_cost = np.zeros(t_len, dtype=np.float64)

    w_gp_held = np.zeros(n_assets, dtype=np.float64)
    w_naive_held = np.zeros(n_assets, dtype=np.float64)

    max_riccati_res = 0.0
    mean_trade_rate_sum = 0.0
    all_ok = True

    for t in range(t_len):
        r_t = rets[t]

        # 1. Realize PnL and causal return drift on positions held into bar t
        if t > 0:
            gp_price_r = float(np.dot(w_gp_held, r_t))
            naive_price_r = float(np.dot(w_naive_held, r_t))
            if fund is not None:
                f_t = fund[t]
                gp_fund_r = -float(np.dot(w_gp_held, f_t))
                naive_fund_r = -float(np.dot(w_naive_held, f_t))
            else:
                gp_fund_r = 0.0
                naive_fund_r = 0.0

            gp_gross[t] = gp_price_r + gp_fund_r
            naive_gross[t] = naive_price_r + naive_fund_r

            gp_denom = max(0.5, 1.0 + gp_gross[t])
            naive_denom = max(0.5, 1.0 + naive_gross[t])
            w_gp_drift = w_gp_held * (1.0 + r_t) / gp_denom
            w_naive_drift = w_naive_held * (1.0 + r_t) / naive_denom
        else:
            w_gp_drift = np.zeros(n_assets, dtype=np.float64)
            w_naive_drift = np.zeros(n_assets, dtype=np.float64)

        # 2. Strictly causal covariance and Riccati solution
        if fixed_sigma is not None and fixed_riccati is not None:
            sigma_t = fixed_sigma
            riccati_t = fixed_riccati
        else:
            w_start = max(0, t - cov_window + 1)
            sigma_t = ledoit_wolf_cov(rets[w_start : t + 1, :])
            riccati_t = solve_gp_riccati(
                sigma_t,
                lam,
                config.risk_aversion,
                config.discount_rho,
                tol=config.riccati_tol,
                max_iter=config.riccati_max_iter,
            )

        max_riccati_res = max(max_riccati_res, riccati_t.residual_norm)
        mean_trade_rate_sum += riccati_t.mean_trade_rate

        alpha_t = alphas[t]

        # 3a. GP Dynamic Aim Control step
        decision = step_dynamic_rebalance(
            w_gp_drift,
            alpha_t,
            specs,
            sigma_t,
            lam,
            config,
            riccati=riccati_t,
            linear_cost_vec=c_vec,
            factor_loadings=load_arr,
        )
        w_gp_new = np.asarray(decision.target_weights, dtype=np.float64)
        if not decision.constraints_satisfied:
            all_ok = False
        gp_w_hist[t] = w_gp_new
        gp_turn[t] = decision.turnover
        gp_lin_cost[t] = decision.linear_fee_cost
        gp_imp_cost[t] = decision.quadratic_impact_cost
        gp_net[t] = gp_gross[t] - decision.total_execution_cost
        w_gp_held = w_gp_new

        # 3b. Naive Full-Rebalance Markowitz step (exact same risk caps & friction accounting)
        w_mkw = np.asarray(decision.markowitz_weights, dtype=np.float64)
        w_naive_new = project_pilot_constraints(
            w_mkw,
            max_coin=config.max_coin,
            max_gross=config.max_gross,
            dollar_neutral=config.dollar_neutral,
        )
        if not _check_feasibility(
            w_naive_new,
            max_coin=config.max_coin,
            max_gross=config.max_gross,
            dollar_neutral=config.dollar_neutral,
            neutrality_tol=config.neutrality_tol,
        ):
            all_ok = False
        dw_naive = w_naive_new - w_naive_drift
        n_turn = float(np.sum(np.abs(dw_naive)))
        n_lin = float(np.dot(c_vec, np.abs(dw_naive)))
        n_imp = float(0.5 * float(dw_naive @ (lam @ dw_naive)))

        naive_w_hist[t] = w_naive_new
        naive_turn[t] = n_turn
        naive_lin_cost[t] = n_lin
        naive_imp_cost[t] = n_imp
        naive_net[t] = naive_gross[t] - (n_lin + n_imp)
        w_naive_held = w_naive_new

    gp_metrics = _summarize_strategy(
        gp_gross, gp_net, gp_turn, gp_lin_cost, gp_imp_cost, gp_w_hist, config.periods_per_year
    )
    naive_metrics = _summarize_strategy(
        naive_gross,
        naive_net,
        naive_turn,
        naive_lin_cost,
        naive_imp_cost,
        naive_w_hist,
        config.periods_per_year,
    )

    sharpe_uplift = gp_metrics.net_sharpe - naive_metrics.net_sharpe
    turn_red = (
        1.0 - (gp_metrics.annualized_turnover / naive_metrics.annualized_turnover)
        if naive_metrics.annualized_turnover > 1e-12
        else 0.0
    )
    cost_savings = naive_metrics.cost_drag_bps_per_year - gp_metrics.cost_drag_bps_per_year

    return DynamicBacktestComparison(
        n_periods=t_len,
        n_assets=n_assets,
        n_horizons=k_horizons,
        periods_per_year=_clean_float(config.periods_per_year),
        asset_names=names,
        horizon_specs=specs,
        config=config,
        riccati_residual=_clean_float(max_riccati_res),
        mean_trade_rate=_clean_float(mean_trade_rate_sum / float(t_len)),
        gp_metrics=gp_metrics,
        naive_metrics=naive_metrics,
        net_sharpe_uplift=_clean_float(sharpe_uplift),
        turnover_reduction_ratio=_clean_float(turn_red),
        cost_savings_bps_per_year=_clean_float(cost_savings),
        gp_net_returns=_clean_tuple_1d(gp_net),
        naive_net_returns=_clean_tuple_1d(naive_net),
        gp_gross_returns=_clean_tuple_1d(gp_gross),
        naive_gross_returns=_clean_tuple_1d(naive_gross),
        gp_turnovers=_clean_tuple_1d(gp_turn),
        naive_turnovers=_clean_tuple_1d(naive_turn),
        gp_weights_history=_clean_nested_2d(gp_w_hist),
        naive_weights_history=_clean_nested_2d(naive_w_hist),
        all_constraints_verified=bool(all_ok),
    )


# ------------------------------------------------------------------------------------------------ deterministic synthetic market
def generate_multi_horizon_market(
    n_periods: int = 500,
    n_assets: int = 20,
    predictor_specs: Optional[Sequence[AlphaPredictorSpec]] = None,
    *,
    seed: int = 42,
    periods_per_year: float = 365.0,
    annual_idio_vol: float = 0.50,
    annual_market_vol: float = 0.40,
    horizon_alpha_bps: Optional[Sequence[float]] = None,
    impact_diag_scale: float = 0.05,
) -> Dict[str, Any]:
    """Generate a deterministic, strictly causal synthetic multi-horizon perpetual market panel.

    DGP:
      - Factor alphas `s_{t,k}` follow cross-sectionally centered AR(1) processes with exact
        persistence `1 - phi_k` and stationary per-bar standard deviation `horizon_alpha_bps[k] * 1e-4`.
      - Asset returns are strictly causal: `r_{t+1} = sum_k s_{t,k} + u_{t+1}`, where
        `u_{t+1} ~ N(0, Sigma)` with realistic crypto single-factor + idiosyncratic covariance.
    """
    if n_periods < 10 or n_assets < 2:
        raise ValueError("n_periods must be >= 10 and n_assets >= 2")
    rng = np.random.default_rng(int(seed))
    specs = tuple(
        predictor_specs if predictor_specs is not None else default_apex_horizon_specs(periods_per_year)
    )
    k_horizons = len(specs)

    if horizon_alpha_bps is None:
        # Calibrate realistic per-bar alpha std across horizons (fast noise vs slow persistent edges)
        default_bps = [22.0, 14.0, 10.0, 7.0]
        if k_horizons <= len(default_bps):
            alpha_bps = tuple(default_bps[:k_horizons])
        else:
            alpha_bps = tuple(12.0 for _ in range(k_horizons))
    else:
        alpha_bps = tuple(float(v) for v in horizon_alpha_bps)
        if len(alpha_bps) != k_horizons:
            raise ValueError("horizon_alpha_bps length must match predictor_specs")

    dt_scale = 1.0 / math.sqrt(periods_per_year)
    betas = rng.uniform(0.65, 1.35, size=n_assets)
    idio_vols = rng.uniform(0.75, 1.30, size=n_assets) * (annual_idio_vol * dt_scale)
    mkt_vol = annual_market_vol * dt_scale
    sigma = np.outer(betas, betas) * (mkt_vol ** 2) + np.diag(idio_vols ** 2)
    sigma = 0.5 * (sigma + sigma.T)

    # Heterogeneous liquidity impact (liquid large-caps cheaper than alts)
    liq_tiers = np.linspace(0.6, 1.8, n_assets)
    impact = np.diag(impact_diag_scale * liq_tiers)

    alphas = np.zeros((n_periods, n_assets, k_horizons), dtype=np.float64)
    for k, spec in enumerate(specs):
        phi = spec.effective_decay_speed
        psi = 1.0 - phi
        stat_sd = alpha_bps[k] * 1e-4
        innov_sd = stat_sd * math.sqrt(max(1e-12, 1.0 - psi * psi))
        cur = rng.normal(0.0, stat_sd, size=n_assets)
        cur -= float(np.mean(cur))
        alphas[0, :, k] = cur
        for t in range(1, n_periods):
            eps = rng.normal(0.0, innov_sd, size=n_assets)
            cur = psi * cur + eps
            cur -= float(np.mean(cur))
            alphas[t, :, k] = cur

    chol_sigma = np.linalg.cholesky(sigma)
    noise = rng.standard_normal(size=(n_periods, n_assets)) @ chol_sigma.T
    returns = np.zeros((n_periods, n_assets), dtype=np.float64)
    returns[0] = noise[0]
    for t in range(1, n_periods):
        expected_prev = np.sum(alphas[t - 1], axis=1)
        returns[t] = expected_prev + noise[t]

    base_names = (
        "BTC", "ETH", "SOL", "HYPE", "ARB", "OP", "SUI", "AVAX", "DOGE", "LINK",
        "AAVE", "UNI", "TIA", "SEI", "INJ", "APT", "WIF", "PEPE", "PENDLE", "ENA",
    )
    if n_assets <= len(base_names):
        asset_names = base_names[:n_assets]
    else:
        asset_names = base_names + tuple(f"COIN_{i:02d}" for i in range(len(base_names), n_assets))

    return {
        "asset_names": asset_names,
        "predictor_specs": specs,
        "cov_matrix": sigma,
        "impact_matrix": impact,
        "factor_alphas_panel": alphas,
        "asset_returns": returns,
    }


# ======================================================================================================
# WAVE 33-H (Pure Lane A) - native Wave 28-32 interoperability overlay for `dynamic_rebalance_qp`.
#
# Everything above this banner is unchanged legacy code. The overlay below is opt-in, additive and strictly
# PAPER_SHADOW_ONLY: it reads caller snapshots and returns a sealed plain-dict decision record. It never
# imports `apex.live.*`, never sends or signs an order, never touches a ledger, never mutates its inputs.
#
# This module's AST audit whitelists ONLY {__future__, dataclasses, math, typing, numpy, scipy} and forbids
# `hashlib`, `json`, `decimal`. The overlay therefore does its money/weight arithmetic in EXACT scaled-integer
# fixed point (10^-12 resolution, round-half-even, zero float rounding), accepts and emits `Decimal`-style
# decimal strings, and seals its output with a small pure-Python SHA-256 over canonical RFC-8259 JSON that is
# byte-identical to `json.dumps(sort_keys=True, separators=(",", ":"))` + `hashlib.sha256` (asserted by the
# Wave 33-H test suite). Only the minimal-L2 factor-hedge solve uses numpy float64 (a research statistic);
# its tickets are quantised to cents.
#
# Shared Wave 33-H contract: bool / None / NaN / Inf / stale / malformed inputs raise `Wave33FundOverlayError`;
# policy vetoes are returned (never raised); `reduce_only` / HALT / FLATTEN are never shrunk, delayed or
# blocked; O4 global self-defence freeze (or a stale/malformed O4 alert, fail closed) blocks OPENINGS only.
# ======================================================================================================
from typing import Any as _W33Any
from typing import Mapping as _W33Mapping
from typing import Optional as _W33Optional
from typing import Sequence as _W33Sequence

import numpy as _w33_np

WAVE33_FUND_UPGRADED: bool = True
WAVE33_OVERLAY_MODULE: str = "dynamic_rebalance_qp"
WAVE33_OVERLAY_SCHEMA: str = "apex.wave33h.dynamic_rebalance_qp.v1"
WAVE33_OVERLAY_EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
WAVE33_UNCERTAINTY_CAP: str = "5"
WAVE33_FIXED_POINT_DIGITS: int = 12

_W33_S = 10 ** WAVE33_FIXED_POINT_DIGITS
_W33_MAX_ABS_FX = 10 ** 18 * _W33_S
_W33_MAX_EPOCH_MS = 253_402_300_799_999
_W33_DEFAULT_MAX_AGE_MS = 300_000
_W33_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_W33_IDENT_REST = _W33_ALNUM | frozenset("_.:/-")
_W33_HEX = frozenset("0123456789abcdef")
_W33_O4_MAX_ALERT_AGE_MS = 30_000
_W33_O4_MAX_FUTURE_SKEW_MS = 60_000


class Wave33FundOverlayError(ValueError):
    """Fail-closed rejection of unsafe overlay input (bool / None / NaN / Inf / stale / malformed)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _w33_fail(code: str, message: str):
    raise Wave33FundOverlayError(code, message)


def _w33_rdiv(n: int, d: int) -> int:
    """Integer division rounding half to even (d > 0)."""
    q, r = divmod(n, d)
    twice = 2 * r
    if twice > d or (twice == d and q % 2 == 1):
        q += 1
    return q


def _w33_parse_fx(value: _W33Any, name: str, *, lo: _W33Any = None, hi: _W33Any = None) -> int:
    """Strict finite decimal -> scaled int (10^-12). Rejects bool, None, NaN, Inf, garbage, absurd magnitudes."""
    if isinstance(value, bool) or value is None:
        _w33_fail("NUMERIC_BOOL_OR_NONE", f"{name} must be a finite number, got {type(value).__name__}")
    if isinstance(value, int):
        out = value * _W33_S
    else:
        if isinstance(value, float):
            if not math.isfinite(value):
                _w33_fail("NUMERIC_NON_FINITE", f"{name} must be finite, got {value!r}")
            text = repr(value)
        elif isinstance(value, str) or type(value).__name__ == "Decimal":
            text = str(value).strip()
        else:
            _w33_fail("NUMERIC_TYPE", f"{name} has unsupported numeric type {type(value).__name__}")
        if not text or len(text) > 80:
            _w33_fail("NUMERIC_MALFORMED", f"{name} must be a non-empty numeric string (<= 80 chars)")
        low = text.lower()
        if "nan" in low or "inf" in low:
            _w33_fail("NUMERIC_NON_FINITE", f"{name} must be finite, got {text!r}")
        sign = 1
        if low[0] in "+-":
            sign = -1 if low[0] == "-" else 1
            low = low[1:]
        mant, _, exp_txt = low.partition("e")
        whole, _, frac = mant.partition(".")
        if not (whole + frac) or not (whole + frac).isdigit() or (exp_txt and not exp_txt.lstrip("+-").isdigit()):
            _w33_fail("NUMERIC_MALFORMED", f"{name} is not a valid decimal: {text!r}")
        exp10 = int(exp_txt) if exp_txt else 0
        if abs(exp10) > 60:
            _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} exponent out of range")
        digits = int(whole + frac)
        shift = WAVE33_FIXED_POINT_DIGITS + exp10 - len(frac)
        out = digits * 10 ** shift if shift >= 0 else _w33_rdiv(digits, 10 ** (-shift))
        out *= sign
    if abs(out) > _W33_MAX_ABS_FX:
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} magnitude exceeds 1e18")
    if lo is not None and out < _w33_parse_fx(lo, "lo"):
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} must be >= {lo}")
    if hi is not None and out > _w33_parse_fx(hi, "hi"):
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} must be <= {hi}")
    return out


def _w33_mul(a: int, b: int) -> int:
    return _w33_rdiv(a * b, _W33_S)


def _w33_div(a: int, b: int) -> int:
    if b == 0:
        _w33_fail("DIVISION_BY_ZERO", "fixed-point division by zero")
    return _w33_rdiv(a * _W33_S, b) if b > 0 else _w33_rdiv(-a * _W33_S, -b)


def _w33_fx_s(n: int, places: int = 8) -> str:
    """Plain decimal string of a scaled int, rounded half-even to ``places`` (never '-0')."""
    q = _w33_rdiv(n, 10 ** (WAVE33_FIXED_POINT_DIGITS - places))
    sign = "-" if q < 0 else ""
    q = abs(q)
    if places == 0:
        return f"{sign}{q}" if q else "0"
    return sign + f"{q // 10 ** places}.{str(q % 10 ** places).zfill(places)}"


def _w33_fx_from_float(x: float) -> int:
    if not math.isfinite(x):
        _w33_fail("NUMERIC_NON_FINITE", "solver produced a non-finite value")
    return _w33_parse_fx(repr(float(x)), "solver_value")


def _w33_int(value: _W33Any, name: str, *, lo: int, hi: int) -> int:
    if type(value) is not int:
        _w33_fail("INTEGER_TYPE", f"{name} must be an int, got {type(value).__name__}")
    if value < lo or value > hi:
        _w33_fail("INTEGER_OUT_OF_RANGE", f"{name} must be within [{lo}, {hi}], got {value}")
    return value


def _w33_bool(value: _W33Any, name: str) -> bool:
    if type(value) is not bool:
        _w33_fail("BOOL_REQUIRED", f"{name} must be a real bool, got {type(value).__name__}")
    return value


def _w33_is_ident(value: _W33Any) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 96
        and value[0] in _W33_ALNUM
        and all(ch in _W33_IDENT_REST for ch in value)
    )


def _w33_ident(value: _W33Any, name: str) -> str:
    if not _w33_is_ident(value):
        _w33_fail("IDENTIFIER_MALFORMED", f"{name} must be 1-96 chars of [A-Za-z0-9_.:/-] starting alphanumeric, got {value!r}")
    return value


def _w33_mapping(value: _W33Any, name: str) -> _W33Mapping:
    if not isinstance(value, _W33Mapping):
        _w33_fail("MAPPING_REQUIRED", f"{name} must be a Mapping, got {type(value).__name__}")
    return value


def _w33_ts(value: _W33Any, name: str, *, now_ms: int, max_age_ms: int) -> int:
    ts = _w33_int(value, name, lo=0, hi=_W33_MAX_EPOCH_MS)
    if ts > now_ms:
        _w33_fail("FUTURE_TIMESTAMP", f"{name}={ts} is after now_ms={now_ms}")
    if now_ms - ts > max_age_ms:
        _w33_fail("STALE_TELEMETRY", f"{name} age {now_ms - ts}ms exceeds {max_age_ms}ms")
    return ts


def _w33_o4_gate(o4_alert: _W33Any, now_ms: int) -> dict:
    """Optional O4 alert. Absent = none; stale / malformed = fail-closed freeze of OPENINGS (reductions immune)."""
    if o4_alert is None:
        return {"status": "ABSENT", "freeze_openings": False, "vetoed_tokens": frozenset()}
    try:
        if not isinstance(o4_alert, _W33Mapping):
            raise ValueError("alert must be a mapping")
        stamp = o4_alert.get("now_ms")
        if type(stamp) is not int or stamp <= 0:
            raise ValueError("invalid alert timestamp")
        if not -_W33_O4_MAX_FUTURE_SKEW_MS <= now_ms - stamp <= _W33_O4_MAX_ALERT_AGE_MS:
            raise ValueError("stale or future alert")
        frozen = o4_alert.get("o4_global_freeze", False)
        if type(frozen) is not bool:
            raise ValueError("o4_global_freeze must be a bool")
        tokens = o4_alert.get("o4_vetoed_tokens", [])
        if not isinstance(tokens, (list, tuple)) or any(not isinstance(t, str) or not t or t != t.strip() for t in tokens):
            raise ValueError("invalid o4_vetoed_tokens")
        defence = o4_alert.get("self_defence")
        if defence is not None:
            if not isinstance(defence, _W33Mapping) or defence.get("verdict") not in ("APEX_SELF_DEFENCE_NO_HOLD", "CLEAR"):
                raise ValueError("invalid self_defence verdict")
            frozen = frozen or defence.get("verdict") == "APEX_SELF_DEFENCE_NO_HOLD"
        vetoed = frozenset(t.upper() for t in tokens)
    except (ValueError, TypeError, AttributeError):
        return {"status": "INVALID_FAIL_CLOSED", "freeze_openings": True, "vetoed_tokens": frozenset()}
    return {"status": "ACTIVE" if (frozen or vetoed) else "CLEAR", "freeze_openings": frozen, "vetoed_tokens": vetoed}


def _w33_veto(code: str, subject: str) -> dict:
    return {"code": code, "subject": subject}


# ---- canonical RFC-8259 JSON + pure-Python SHA-256 (no `json` / `hashlib`; parity-tested against both) ----
def _w33_jstr(text: str) -> str:
    out = ['"']
    for ch in text:
        o = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\f":
            out.append("\\f")
        elif o < 0x20 or o > 0x7E:
            if o > 0xFFFF:
                o -= 0x10000
                out.append("\\u%04x\\u%04x" % (0xD800 + (o >> 10), 0xDC00 + (o & 0x3FF)))
            else:
                out.append("\\u%04x" % o)
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _w33_canon(obj: _W33Any) -> str:
    if obj is None:
        return "null"
    if obj is True:
        return "true"
    if obj is False:
        return "false"
    if isinstance(obj, int):
        return str(obj)
    if isinstance(obj, str):
        return _w33_jstr(obj)
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_w33_canon(x) for x in obj) + "]"
    if isinstance(obj, dict):
        return "{" + ",".join(_w33_jstr(k) + ":" + _w33_canon(obj[k]) for k in sorted(obj)) + "}"
    raise TypeError(f"non-canonical overlay value of type {type(obj).__name__}")


_W33_K = (
    0x428A2F98, 0x71374491, 0xB5C0FBCF, 0xE9B5DBA5, 0x3956C25B, 0x59F111F1, 0x923F82A4, 0xAB1C5ED5,
    0xD807AA98, 0x12835B01, 0x243185BE, 0x550C7DC3, 0x72BE5D74, 0x80DEB1FE, 0x9BDC06A7, 0xC19BF174,
    0xE49B69C1, 0xEFBE4786, 0x0FC19DC6, 0x240CA1CC, 0x2DE92C6F, 0x4A7484AA, 0x5CB0A9DC, 0x76F988DA,
    0x983E5152, 0xA831C66D, 0xB00327C8, 0xBF597FC7, 0xC6E00BF3, 0xD5A79147, 0x06CA6351, 0x14292967,
    0x27B70A85, 0x2E1B2138, 0x4D2C6DFC, 0x53380D13, 0x650A7354, 0x766A0ABB, 0x81C2C92E, 0x92722C85,
    0xA2BFE8A1, 0xA81A664B, 0xC24B8B70, 0xC76C51A3, 0xD192E819, 0xD6990624, 0xF40E3585, 0x106AA070,
    0x19A4C116, 0x1E376C08, 0x2748774C, 0x34B0BCB5, 0x391C0CB3, 0x4ED8AA4A, 0x5B9CCA4F, 0x682E6FF3,
    0x748F82EE, 0x78A5636F, 0x84C87814, 0x8CC70208, 0x90BEFFFA, 0xA4506CEB, 0xBEF9A3F7, 0xC67178F2,
)


def _w33_sha256_hex(data: bytes) -> str:
    def rotr(x: int, n: int) -> int:
        return ((x >> n) | (x << (32 - n))) & 0xFFFFFFFF

    h = [0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A, 0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19]
    msg = bytearray(data)
    bit_len = len(msg) * 8
    msg.append(0x80)
    while len(msg) % 64 != 56:
        msg.append(0)
    msg += bit_len.to_bytes(8, "big")
    for off in range(0, len(msg), 64):
        w = [int.from_bytes(msg[off + 4 * i: off + 4 * i + 4], "big") for i in range(16)]
        for i in range(16, 64):
            s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >> 3)
            s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >> 10)
            w.append((w[i - 16] + s0 + w[i - 7] + s1) & 0xFFFFFFFF)
        a, b, c, d, e, f, g, hh = h
        for i in range(64):
            s1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)
            ch = (e & f) ^ (~e & 0xFFFFFFFF & g)
            t1 = (hh + s1 + ch + _W33_K[i] + w[i]) & 0xFFFFFFFF
            s0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)
            t2 = (s0 + ((a & b) ^ (a & c) ^ (b & c))) & 0xFFFFFFFF
            hh, g, f, e, d, c, b, a = g, f, e, (d + t1) & 0xFFFFFFFF, c, b, a, (t1 + t2) & 0xFFFFFFFF
        h = [(x + y) & 0xFFFFFFFF for x, y in zip(h, (a, b, c, d, e, f, g, hh))]
    return "".join(f"{x:08x}" for x in h)


def _w33_seal(payload: dict) -> dict:
    body = {k: v for k, v in payload.items() if k != "overlay_sha256"}
    body["overlay_sha256"] = _w33_sha256_hex(_w33_canon({k: v for k, v in body.items() if k != "overlay_sha256"}).encode("utf-8"))
    return body


def verify_wave33_overlay_seal(overlay: _W33Any) -> bool:
    """True iff ``overlay`` is a sealed Wave 33-H overlay record whose ``overlay_sha256`` matches its body."""
    if not isinstance(overlay, _W33Mapping):
        return False
    digest = overlay.get("overlay_sha256")
    if not (isinstance(digest, str) and len(digest) == 64 and all(ch in _W33_HEX for ch in digest)):
        return False
    try:
        return _w33_sha256_hex(_w33_canon({k: v for k, v in overlay.items() if k != "overlay_sha256"}).encode("utf-8")) == digest
    except (TypeError, ValueError):
        return False


def _w33_envelope(*, now_ms: int, vetoes: list, accepted: int, total: int, body: dict) -> dict:
    if total > 0 and accepted == 0:
        status = "VETOED"
    elif vetoes:
        status = "PARTIAL" if accepted > 0 else "VETOED"
    else:
        status = "OK"
    out = {
        "schema": WAVE33_OVERLAY_SCHEMA,
        "module": WAVE33_OVERLAY_MODULE,
        "wave33_fund_upgraded": True,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": False,
        "as_of_ms": now_ms,
        "status": status,
        "vetoes": sorted(vetoes, key=lambda v: (v["code"], v["subject"])),
    }
    out.update(body)
    return _w33_seal(out)


# ---------------------------------------------------------------------------------------------------
# Module 5: Dynamic Rebalance QP - Adaptive-Conformal uncertainty turnover penalty and the Center Book
# orthogonal factor neutralizer (Wave 31-A / 31-B).
# ---------------------------------------------------------------------------------------------------
def _w33_weight_map(raw: _W33Any, name: str) -> dict:
    out: dict = {}
    for key, val in _w33_mapping(raw, name).items():
        out[_w33_ident(key, f"{name} key").upper()] = _w33_parse_fx(val, f"{name}[{key}]", lo=-10, hi=10)
    return out


def _w33_split_trade(current: int, target: int) -> tuple:
    """Split a weight change into (risk-reducing part, risk-adding part); the parts sum to ``target - current``."""
    delta = target - current
    if delta == 0:
        return 0, 0
    if current == 0 or (delta > 0) == (current > 0):
        return 0, delta
    if abs(delta) <= abs(current):
        return delta, 0
    return -current, delta + current  # flatten first; the remainder is a fresh opening on the other side


def _w33_min_l2_hedge(net_usd: dict, loadings: _W33Any, instruments: _W33Any, cap_usd: _W33Any) -> dict:
    """Minimal-L2 orthogonal hedge h = -pinv(B_H) @ (B e) with the engine's cap + exact line-search guard."""
    lmap = _w33_mapping(loadings, "factor_loadings")
    clean: dict = {}
    factors: set = set()
    for asset, fmap in lmap.items():
        row = {}
        for fname, beta in _w33_mapping(fmap, f"factor_loadings[{asset}]").items():
            row[_w33_ident(fname, "factor name")] = _w33_parse_fx(beta, f"factor_loadings[{asset}][{fname}]", lo=-1000, hi=1000)
            factors.add(fname)
        clean[_w33_ident(asset, "factor_loadings asset").upper()] = row
    fnames = sorted(factors)
    if instruments is None:
        hedges = sorted(clean)
    else:
        if isinstance(instruments, (str, bytes)) or not isinstance(instruments, _W33Sequence):
            _w33_fail("HEDGE_INSTRUMENTS_SEQUENCE_REQUIRED", "hedge_instruments must be a sequence of asset ids")
        hedges = sorted({_w33_ident(h, "hedge instrument").upper() for h in instruments})
    if not fnames or not hedges:
        return {"factor_names": fnames, "hedge_instruments": hedges, "hedge_tickets": [], "drift_l2_before_usd": "0.00", "drift_l2_after_usd": "0.00"}

    def beta(asset: str, f: str) -> float:
        return clean.get(asset, {}).get(f, 0) / _W33_S

    e = _w33_np.array([net_usd.get(a, 0) / _W33_S for a in sorted(set(net_usd) | set(clean))], dtype=float)
    e_assets = sorted(set(net_usd) | set(clean))
    drift = _w33_np.array([sum(beta(a, f) * x for a, x in zip(e_assets, e)) for f in fnames], dtype=float)
    b_h = _w33_np.array([[beta(h, f) for h in hedges] for f in fnames], dtype=float)
    h_vec = -(_w33_np.linalg.pinv(b_h) @ drift)
    if cap_usd is not None:
        cap = _w33_parse_fx(cap_usd, "max_hedge_notional_usd", lo=0) / _W33_S
        h_clip = _w33_np.clip(h_vec, -cap, cap)
        bh = b_h @ h_clip
        denom = float(bh @ bh)
        theta = 0.0 if denom <= 0 else min(1.0, max(0.0, float(-(drift @ bh)) / denom))
        h_vec = h_clip * theta
    after = drift + b_h @ h_vec
    tickets = []
    for asset, val in zip(hedges, h_vec):
        cents = _w33_fx_from_float(round(float(val), 2))
        if abs(cents) >= _w33_parse_fx("0.01", "min_ticket"):
            tickets.append({"asset": asset, "side": "BUY" if cents > 0 else "SELL", "signed_notional_usd": _w33_fx_s(cents, 2), "reduce_only": True})
    return {
        "factor_names": fnames,
        "hedge_instruments": hedges,
        "drift_l2_before_usd": _w33_fx_s(_w33_fx_from_float(float(_w33_np.linalg.norm(drift))), 2),
        "drift_l2_after_usd": _w33_fx_s(_w33_fx_from_float(float(_w33_np.linalg.norm(after))), 2),
        "hedge_tickets": tickets,
    }


def apply_wave33_fund_overlay(
    *,
    current_weights: _W33Mapping,
    target_weights: _W33Mapping,
    conformal_halfwidths: _W33Mapping,
    snapshot_ts_ms: int,
    now_ms: int,
    max_age_ms: int = _W33_DEFAULT_MAX_AGE_MS,
    base_turnover_penalty: _W33Any = "1",
    uncertainty_gain: _W33Any = "4",
    equity_usd: _W33Any = None,
    factor_neutral: bool = True,
    factor_loadings: _W33Optional[_W33Mapping] = None,
    hedge_instruments: _W33Optional[_W33Sequence] = None,
    max_hedge_notional_usd: _W33Any = None,
    reduce_only_assets: _W33Sequence = (),
    o4_alert: _W33Optional[_W33Mapping] = None,
) -> dict:
    """Opt-in Wave 33-H overlay on a proposed rebalance (current -> target weights).

    Every risk-ADDING weight change is shrunk by ``1 / (1 + lambda_i)`` where
    ``lambda_i = base * (1 + gain * min(halfwidth_i, 5))`` and ``halfwidth_i`` is the Adaptive Conformal
    relative interval half-width of that asset's alpha forecast: the more uncertain the forecast, the more the
    optimiser is held back toward the current book. Risk-REDUCING parts (including the flatten leg of a sign
    flip) are never shrunk and are never blocked by O4 / reduce-only asset locks. The optional Center Book
    neutralizer then solves the minimal-L2 orthogonal hedge for the net factor drift of the post-trade book.
    """
    now = _w33_int(now_ms, "now_ms", lo=1, hi=_W33_MAX_EPOCH_MS)
    age = _w33_int(max_age_ms, "max_age_ms", lo=1, hi=86_400_000)
    _w33_ts(snapshot_ts_ms, "snapshot_ts_ms", now_ms=now, max_age_ms=age)
    cur = _w33_weight_map(current_weights, "current_weights")
    tgt = _w33_weight_map(target_weights, "target_weights")
    widths: dict = {}
    for key, val in _w33_mapping(conformal_halfwidths, "conformal_halfwidths").items():
        widths[_w33_ident(key, "conformal_halfwidths key").upper()] = _w33_parse_fx(val, f"conformal_halfwidths[{key}]", lo=0)
    base = _w33_parse_fx(base_turnover_penalty, "base_turnover_penalty", lo=0, hi=1000)
    gain = _w33_parse_fx(uncertainty_gain, "uncertainty_gain", lo=0, hi=1000)
    cap_u = _w33_parse_fx(WAVE33_UNCERTAINTY_CAP, "uncertainty_cap")
    _w33_bool(factor_neutral, "factor_neutral")
    if isinstance(reduce_only_assets, (str, bytes)) or not isinstance(reduce_only_assets, _W33Sequence):
        _w33_fail("REDUCE_ONLY_ASSETS_SEQUENCE_REQUIRED", "reduce_only_assets must be a sequence of asset ids")
    locked = frozenset(_w33_ident(a, "reduce_only_assets item").upper() for a in reduce_only_assets)
    gate = _w33_o4_gate(o4_alert, now)
    one = _W33_S
    rows: list = []
    vetoes: list = []
    w_out: dict = {}
    requested = 0
    executed = 0
    missing_width: list = []
    for a in sorted(set(cur) | set(tgt)):
        c = cur.get(a, 0)
        t = tgt.get(a, 0)
        red, add = _w33_split_trade(c, t)
        if a in widths:
            u = min(widths[a], cap_u)
        else:
            u = cap_u
            if red != 0 or add != 0:
                missing_width.append(a)
        lam = _w33_mul(base, one + _w33_mul(gain, u))
        blocked = add != 0 and (a in locked or gate["freeze_openings"] or a in gate["vetoed_tokens"])
        shrink = 0 if blocked else _w33_div(one, one + lam)
        if blocked:
            vetoes.append(_w33_veto("REDUCE_ONLY_ASSET_OPENING_BLOCKED" if a in locked else "O4_SELF_DEFENCE_OPENING_BLOCKED", a))
        ex = red + _w33_mul(shrink, add)
        w_out[a] = c + ex
        requested += abs(t - c)
        executed += abs(ex)
        rows.append(
            {
                "asset": a,
                "current_weight": _w33_fx_s(c),
                "target_weight": _w33_fx_s(t),
                "reducing_part": _w33_fx_s(red),
                "adding_part": _w33_fx_s(add),
                "uncertainty_halfwidth": _w33_fx_s(u, 6),
                "turnover_penalty_lambda": _w33_fx_s(lam, 6),
                "adding_shrink": _w33_fx_s(shrink, 6),
                "executed_trade": _w33_fx_s(ex),
                "weight_out": _w33_fx_s(c + ex),
            }
        )
    hedge = None
    skipped = None
    if factor_neutral:
        if equity_usd is None:
            skipped = "EQUITY_USD_NOT_SUPPLIED"
        elif factor_loadings is None:
            skipped = "FACTOR_LOADINGS_NOT_SUPPLIED"
        else:
            eq = _w33_parse_fx(equity_usd, "equity_usd", lo=0)
            if eq <= 0:
                _w33_fail("NUMERIC_OUT_OF_RANGE", "equity_usd must be > 0")
            hedge = _w33_min_l2_hedge({a: _w33_mul(w, eq) for a, w in w_out.items()}, factor_loadings, hedge_instruments, max_hedge_notional_usd)
    body = {
        "o4": {"status": gate["status"], "freeze_openings": gate["freeze_openings"]},
        "snapshot_ts_ms": snapshot_ts_ms,
        "base_turnover_penalty": _w33_fx_s(base, 6),
        "uncertainty_gain": _w33_fx_s(gain, 6),
        "turnover_requested": _w33_fx_s(requested),
        "turnover_executed": _w33_fx_s(executed),
        "turnover_saved": _w33_fx_s(requested - executed),
        "conformal_width_missing_assets": sorted(missing_width),
        "assets": rows,
        "factor_neutralizer": hedge,
        "factor_neutralizer_skipped_reason": skipped,
    }
    return _w33_envelope(now_ms=now, vetoes=vetoes, accepted=len(rows), total=len(rows), body=body)


__all__ = [
    "HYPERLIQUID_TAKER_BP",
    "HYPERLIQUID_MAKER_BP",
    "HYPERLIQUID_SLIP_LARGE_BP",
    "HYPERLIQUID_SLIP_SMALL_BP",
    "MAINNET_PILOT_MAX_COIN",
    "MAINNET_PILOT_MAX_GROSS",
    "AlphaPredictorSpec",
    "DynamicControlConfig",
    "RiccatiSolution",
    "DynamicTradeDecision",
    "StrategyPerformanceMetrics",
    "DynamicBacktestComparison",
    "decay_speed_from_half_life",
    "half_life_from_decay_speed",
    "default_apex_horizon_specs",
    "ledoit_wolf_cov",
    "solve_gp_riccati",
    "compute_aim_portfolio",
    "project_pilot_constraints",
    "step_dynamic_rebalance",
    "simulate_gp_vs_naive_causal",
    "generate_multi_horizon_market",
    "WAVE33_FUND_UPGRADED",
    "Wave33FundOverlayError",
    "apply_wave33_fund_overlay",
    "verify_wave33_overlay_seal",
]
