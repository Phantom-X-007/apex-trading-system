"""APEX Diamond #16 — Multi-Objective NSGA-II Pareto Capital Allocator & Diversification-Frontier Optimizer.

Pure-math, strictly offline institutional capital allocator (Python stdlib + numpy only;
zero network, zero signing, zero disk I/O, zero wall-clock reads, deterministic seeded RNG,
and strict JSON-safe finiteness with allow_nan=False).

Evolves the exact 4-objective institutional Pareto frontier across APEX's multi-sleeve stack:
  1. f1(w) = Net Annualized Sharpe Ratio (after turnover & borrow/carry drag)    [MAXIMIZE]
  2. f2(w) = Historical 99% Tail CVaR (Acerbi-Tasche) + Max Drawdown blend       [MINIMIZE]
  3. f3(w) = Annualized Portfolio Turnover Drag (bps/yr)                         [MINIMIZE]
  4. f4(w) = Meucci (2009) Principal-Component Effective Number of Bets (ENB)    [MAXIMIZE]

Formal specification: docs/pending/PARETO_CAPITAL_ALLOCATOR_SPEC.md.
Ground-truth mandates: docs/GROUND_TRUTH.md (§0, §1, §2, §4, §6).
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import math
from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np

ANNUALIZATION_DAYS: int = 365
DEFAULT_CVAR_ALPHA: float = 0.99
DEFAULT_CVAR_BLEND_WEIGHT: float = 0.50
DEFAULT_CVAR_HORIZON_DAYS: float = 21.0
MAX_CROWDING_DISTANCE: float = 1_000_000.0

REGIME_CALM_CARRY: str = "CALM_CARRY"
REGIME_TRENDING: str = "TRENDING"
REGIME_STRESS_DEFENSIVE: str = "STRESS_DEFENSIVE"

# Weighted Utopia-distance preferences over normalized minimization objectives:
#   ( -net_sharpe, tail_risk_score, turnover_drag_bp, -enb )
REGIME_OBJECTIVE_WEIGHTS: Dict[str, Tuple[float, float, float, float]] = {
    REGIME_CALM_CARRY: (0.25, 0.20, 0.30, 0.25),
    REGIME_TRENDING: (0.70, 0.10, 0.10, 0.10),
    REGIME_STRESS_DEFENSIVE: (0.05, 0.70, 0.05, 0.20),
}


# ---------------------------------------------------------------------------
# 1. Validation & Strict JSON-Safety Helpers
# ---------------------------------------------------------------------------


def _ensure_finite_float(value: Any, name: str) -> float:
    """Convert scalar to finite Python float or raise ValueError."""
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite real number, got bool {value!r}")
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite real number, got {value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite (no NaN/Inf), got {value!r}")
    return 0.0 if out == 0.0 else out


def _as_finite_1d(values: Any, name: str, min_len: int = 1) -> np.ndarray:
    """Convert sequence to finite 1D float64 numpy array, rejecting NaN/Inf."""
    arr = np.asarray(values, dtype=np.float64)
    if arr.ndim != 1:
        raise ValueError(f"{name} must be 1-dimensional, got shape {arr.shape}")
    if arr.shape[0] < min_len:
        raise ValueError(f"{name} must have at least {min_len} element(s), got {arr.shape[0]}")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} contains NaN or infinite values")
    return arr


def _as_finite_2d(values: Any, name: str, min_rows: int = 2, min_cols: int = 1) -> np.ndarray:
    """Convert matrix to C-contiguous finite 2D float64 numpy array, rejecting NaN/Inf."""
    arr = np.ascontiguousarray(np.asarray(values, dtype=np.float64), dtype=np.float64)
    if arr.ndim != 2:
        raise ValueError(f"{name} must be 2-dimensional, got shape {arr.shape}")
    if arr.shape[0] < min_rows or arr.shape[1] < min_cols:
        raise ValueError(
            f"{name} must have shape >= ({min_rows}, {min_cols}), got {arr.shape}"
        )
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} contains NaN or infinite values")
    return arr


def _sanitize_json(obj: Any) -> Any:
    """Recursively convert values to strict JSON-safe primitives, rejecting NaN/Inf."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        v = float(obj)
        if not math.isfinite(v):
            raise ValueError(f"Non-finite float encountered during JSON sanitization: {v!r}")
        return 0.0 if v == 0.0 else v
    if isinstance(obj, str):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _sanitize_json(obj.to_dict())
    if isinstance(obj, np.ndarray):
        return [_sanitize_json(x) for x in obj.tolist()]
    if isinstance(obj, Mapping):
        return {str(k): _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(x) for x in obj]
    raise TypeError(f"Unsupported type for JSON-safe output: {type(obj).__name__}")


# ---------------------------------------------------------------------------
# 2. Institutional Data Contracts (Dataclasses)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SleeveSpec:
    """Metadata, risk limits, and cost profile for one strategy sleeve."""

    name: str
    category: str = "general"
    venue: str = "hyperliquid"
    max_weight: float = 1.0
    min_weight: float = 0.0
    annual_turnover: float = 12.0
    cost_per_turnover_bp: float = 10.0
    borrow_funding_annual_bp: float = 0.0
    rebalance_cost_bp: Optional[float] = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("SleeveSpec.name must be a non-empty string")
        if not isinstance(self.category, str) or not self.category.strip():
            raise ValueError(f"SleeveSpec({self.name!r}).category must be a non-empty string")
        if not isinstance(self.venue, str) or not self.venue.strip():
            raise ValueError(f"SleeveSpec({self.name!r}).venue must be a non-empty string")
        max_w = _ensure_finite_float(self.max_weight, f"{self.name}.max_weight")
        min_w = _ensure_finite_float(self.min_weight, f"{self.name}.min_weight")
        turn = _ensure_finite_float(self.annual_turnover, f"{self.name}.annual_turnover")
        cost_bp = _ensure_finite_float(self.cost_per_turnover_bp, f"{self.name}.cost_per_turnover_bp")
        borrow_bp = _ensure_finite_float(
            self.borrow_funding_annual_bp, f"{self.name}.borrow_funding_annual_bp"
        )
        if min_w < 0.0:
            raise ValueError(f"SleeveSpec({self.name!r}).min_weight must be >= 0, got {min_w}")
        if max_w < min_w:
            raise ValueError(
                f"SleeveSpec({self.name!r}).max_weight ({max_w}) must be >= min_weight ({min_w})"
            )
        if turn < 0.0:
            raise ValueError(f"SleeveSpec({self.name!r}).annual_turnover must be >= 0, got {turn}")
        if cost_bp < 0.0:
            raise ValueError(
                f"SleeveSpec({self.name!r}).cost_per_turnover_bp must be >= 0, got {cost_bp}"
            )
        if self.rebalance_cost_bp is not None:
            rb_bp = _ensure_finite_float(self.rebalance_cost_bp, f"{self.name}.rebalance_cost_bp")
            if rb_bp < 0.0:
                raise ValueError(
                    f"SleeveSpec({self.name!r}).rebalance_cost_bp must be >= 0, got {rb_bp}"
                )

    @property
    def effective_rebalance_cost_bp(self) -> float:
        return float(
            self.cost_per_turnover_bp if self.rebalance_cost_bp is None else self.rebalance_cost_bp
        )

    @property
    def intrinsic_turnover_drag_bp(self) -> float:
        return float(self.annual_turnover * self.cost_per_turnover_bp)

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "name": self.name,
                "category": self.category,
                "venue": self.venue,
                "max_weight": float(self.max_weight),
                "min_weight": float(self.min_weight),
                "annual_turnover": float(self.annual_turnover),
                "cost_per_turnover_bp": float(self.cost_per_turnover_bp),
                "borrow_funding_annual_bp": float(self.borrow_funding_annual_bp),
                "rebalance_cost_bp": self.effective_rebalance_cost_bp,
                "intrinsic_turnover_drag_bp": self.intrinsic_turnover_drag_bp,
            }
        )


@dataclass(frozen=True)
class ParetoConfig:
    """Configuration for constrained 4-objective NSGA-II Pareto optimization."""

    population_size: int = 80
    n_generations: int = 60
    seed: int = 42
    max_gross_weight: float = 1.0
    min_gross_weight: Optional[float] = None
    target_gross_weight: Optional[float] = None
    max_sleeve_weight: float = 0.45
    category_caps: Dict[str, float] = field(default_factory=dict)
    venue_caps: Dict[str, float] = field(default_factory=dict)
    periods_per_year: int = ANNUALIZATION_DAYS
    cvar_alpha: float = DEFAULT_CVAR_ALPHA
    cvar_blend_weight: float = DEFAULT_CVAR_BLEND_WEIGHT
    cvar_horizon_days: float = DEFAULT_CVAR_HORIZON_DAYS
    rebalance_period_days: int = 21
    risk_free_rate_annual: float = 0.0
    use_ledoit_wolf: bool = True
    crossover_prob: float = 0.90
    sbx_eta: float = 15.0
    mutation_prob: Optional[float] = None
    mutation_eta: float = 20.0

    def __post_init__(self) -> None:
        if isinstance(self.population_size, bool) or int(self.population_size) < 4:
            raise ValueError(f"population_size must be an integer >= 4, got {self.population_size!r}")
        if isinstance(self.n_generations, bool) or int(self.n_generations) < 1:
            raise ValueError(f"n_generations must be an integer >= 1, got {self.n_generations!r}")
        if isinstance(self.seed, bool):
            raise ValueError("seed must be an integer, not bool")
        max_g = _ensure_finite_float(self.max_gross_weight, "max_gross_weight")
        max_s = _ensure_finite_float(self.max_sleeve_weight, "max_sleeve_weight")
        if max_g < 0.0:
            raise ValueError(f"max_gross_weight must be >= 0, got {max_g}")
        if max_s < 0.0:
            raise ValueError(f"max_sleeve_weight must be >= 0, got {max_s}")
        if self.min_gross_weight is not None:
            min_g = _ensure_finite_float(self.min_gross_weight, "min_gross_weight")
            if min_g < 0.0 or min_g > max_g + 1e-12:
                raise ValueError(
                    f"min_gross_weight ({min_g}) must lie in [0, max_gross_weight={max_g}]"
                )
        if self.target_gross_weight is not None:
            tgt_g = _ensure_finite_float(self.target_gross_weight, "target_gross_weight")
            if tgt_g < 0.0 or tgt_g > max_g + 1e-12:
                raise ValueError(
                    f"target_gross_weight ({tgt_g}) must lie in [0, max_gross_weight={max_g}]"
                )
        if isinstance(self.periods_per_year, bool) or int(self.periods_per_year) < 1:
            raise ValueError(f"periods_per_year must be >= 1, got {self.periods_per_year!r}")
        alpha = _ensure_finite_float(self.cvar_alpha, "cvar_alpha")
        if not (0.0 < alpha < 1.0):
            raise ValueError(f"cvar_alpha must lie strictly in (0, 1), got {alpha}")
        blend = _ensure_finite_float(self.cvar_blend_weight, "cvar_blend_weight")
        if not (0.0 <= blend <= 1.0):
            raise ValueError(f"cvar_blend_weight must lie in [0, 1], got {blend}")
        horizon = _ensure_finite_float(self.cvar_horizon_days, "cvar_horizon_days")
        if horizon <= 0.0:
            raise ValueError(f"cvar_horizon_days must be > 0, got {horizon}")
        if isinstance(self.rebalance_period_days, bool) or int(self.rebalance_period_days) < 1:
            raise ValueError(
                f"rebalance_period_days must be >= 1, got {self.rebalance_period_days!r}"
            )
        _ensure_finite_float(self.risk_free_rate_annual, "risk_free_rate_annual")
        cp = _ensure_finite_float(self.crossover_prob, "crossover_prob")
        if not (0.0 <= cp <= 1.0):
            raise ValueError(f"crossover_prob must lie in [0, 1], got {cp}")
        if _ensure_finite_float(self.sbx_eta, "sbx_eta") <= 0.0:
            raise ValueError("sbx_eta must be > 0")
        if self.mutation_prob is not None:
            mp = _ensure_finite_float(self.mutation_prob, "mutation_prob")
            if not (0.0 <= mp <= 1.0):
                raise ValueError(f"mutation_prob must lie in [0, 1], got {mp}")
        if _ensure_finite_float(self.mutation_eta, "mutation_eta") <= 0.0:
            raise ValueError("mutation_eta must be > 0")
        for cap_name, cap_map in (("category_caps", self.category_caps), ("venue_caps", self.venue_caps)):
            if not isinstance(cap_map, Mapping):
                raise ValueError(f"{cap_name} must be a mapping")
            for k, v in cap_map.items():
                vf = _ensure_finite_float(v, f"{cap_name}[{k!r}]")
                if vf < 0.0:
                    raise ValueError(f"{cap_name}[{k!r}] must be >= 0, got {vf}")

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "population_size": int(self.population_size),
                "n_generations": int(self.n_generations),
                "seed": int(self.seed),
                "max_gross_weight": float(self.max_gross_weight),
                "min_gross_weight": None if self.min_gross_weight is None else float(self.min_gross_weight),
                "target_gross_weight": (
                    None if self.target_gross_weight is None else float(self.target_gross_weight)
                ),
                "max_sleeve_weight": float(self.max_sleeve_weight),
                "category_caps": {str(k): float(v) for k, v in self.category_caps.items()},
                "venue_caps": {str(k): float(v) for k, v in self.venue_caps.items()},
                "periods_per_year": int(self.periods_per_year),
                "cvar_alpha": float(self.cvar_alpha),
                "cvar_blend_weight": float(self.cvar_blend_weight),
                "cvar_horizon_days": float(self.cvar_horizon_days),
                "rebalance_period_days": int(self.rebalance_period_days),
                "risk_free_rate_annual": float(self.risk_free_rate_annual),
                "use_ledoit_wolf": bool(self.use_ledoit_wolf),
                "crossover_prob": float(self.crossover_prob),
                "sbx_eta": float(self.sbx_eta),
                "mutation_prob": None if self.mutation_prob is None else float(self.mutation_prob),
                "mutation_eta": float(self.mutation_eta),
            }
        )


@dataclass(frozen=True)
class PortfolioCandidate:
    """Evaluated candidate portfolio on or inside the 4-objective Pareto space."""

    weights: Dict[str, float]
    weights_vector: Tuple[float, ...]
    net_sharpe: float
    tail_cvar_99: float
    max_drawdown: float
    tail_risk_score: float
    turnover_drag_bp: float
    borrow_drag_bp: float
    enb: float
    net_cagr: float
    annualized_vol: float
    gross_weight: float
    pareto_rank: int = 0
    crowding_distance: float = 0.0
    is_boundary: bool = False
    utopia_distance: float = 0.0
    tag: str = "frontier"

    @property
    def minimization_objectives(self) -> Tuple[float, float, float, float]:
        """Canonical 4D minimization vector: (-net_sharpe, tail_risk_score, turnover_drag_bp, -enb)."""
        return (
            -float(self.net_sharpe),
            float(self.tail_risk_score),
            float(self.turnover_drag_bp),
            -float(self.enb),
        )

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "weights": {str(k): float(v) for k, v in self.weights.items()},
                "weights_vector": [float(x) for x in self.weights_vector],
                "net_sharpe": float(self.net_sharpe),
                "tail_cvar_99": float(self.tail_cvar_99),
                "max_drawdown": float(self.max_drawdown),
                "tail_risk_score": float(self.tail_risk_score),
                "turnover_drag_bp": float(self.turnover_drag_bp),
                "borrow_drag_bp": float(self.borrow_drag_bp),
                "enb": float(self.enb),
                "net_cagr": float(self.net_cagr),
                "annualized_vol": float(self.annualized_vol),
                "gross_weight": float(self.gross_weight),
                "pareto_rank": int(self.pareto_rank),
                "crowding_distance": float(self.crowding_distance),
                "is_boundary": bool(self.is_boundary),
                "utopia_distance": float(self.utopia_distance),
                "tag": str(self.tag),
            }
        )


@dataclass(frozen=True)
class ParetoFrontierResult:
    """Complete deterministic NSGA-II 4-objective Pareto frontier & institutional selections."""

    pareto_front: Tuple[PortfolioCandidate, ...]
    population: Tuple[PortfolioCandidate, ...]
    knee_portfolio: PortfolioCandidate
    max_sharpe_portfolio: PortfolioCandidate
    min_cvar_portfolio: PortfolioCandidate
    max_enb_portfolio: PortfolioCandidate
    min_turnover_portfolio: PortfolioCandidate
    equal_weight_benchmark: PortfolioCandidate
    regime_portfolios: Dict[str, PortfolioCandidate]
    sleeve_names: Tuple[str, ...]
    sleeve_specs: Tuple[SleeveSpec, ...]
    utopia_point: Dict[str, float]
    nadir_point: Dict[str, float]
    config: ParetoConfig
    n_obs: int
    shrinkage_intensity: float
    constraint_audit: Dict[str, Any]
    terminal_payload: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return _sanitize_json(
            {
                "sleeve_names": list(self.sleeve_names),
                "sleeve_specs": [s.to_dict() for s in self.sleeve_specs],
                "n_obs": int(self.n_obs),
                "n_pareto": len(self.pareto_front),
                "population_size": len(self.population),
                "shrinkage_intensity": float(self.shrinkage_intensity),
                "utopia_point": self.utopia_point,
                "nadir_point": self.nadir_point,
                "config": self.config.to_dict(),
                "constraint_audit": self.constraint_audit,
                "knee_portfolio": self.knee_portfolio.to_dict(),
                "max_sharpe_portfolio": self.max_sharpe_portfolio.to_dict(),
                "min_cvar_portfolio": self.min_cvar_portfolio.to_dict(),
                "max_enb_portfolio": self.max_enb_portfolio.to_dict(),
                "min_turnover_portfolio": self.min_turnover_portfolio.to_dict(),
                "equal_weight_benchmark": self.equal_weight_benchmark.to_dict(),
                "regime_portfolios": {k: v.to_dict() for k, v in self.regime_portfolios.items()},
                "pareto_front": [c.to_dict() for c in self.pareto_front],
                "terminal_payload": self.terminal_payload,
            }
        )


# ---------------------------------------------------------------------------
# 3. Pure-NumPy Ledoit-Wolf Covariance & Meucci (2009) ENB
# ---------------------------------------------------------------------------


def _ledoit_wolf_cov(returns_matrix: np.ndarray) -> Tuple[np.ndarray, float]:
    """Ledoit-Wolf (2004) analytical shrinkage covariance toward scaled identity (guaranteed PSD)."""
    t_obs, n_assets = returns_matrix.shape
    y = returns_matrix - np.mean(returns_matrix, axis=0, keepdims=True)
    sample_cov = (y.T @ y) / float(t_obs)
    sample_cov = 0.5 * (sample_cov + sample_cov.T)

    mu_tr = float(np.trace(sample_cov)) / float(n_assets)
    target = mu_tr * np.eye(n_assets, dtype=np.float64)
    diff = sample_cov - target
    delta_sq = float(np.sum(diff * diff))

    if delta_sq <= 1e-18:
        shrinkage = 0.0
        shrunk = sample_cov.copy()
    else:
        row_sq_norms = np.sum(y * y, axis=1)
        beta_bar_sq = float(
            np.sum(row_sq_norms * row_sq_norms) / float(t_obs * t_obs)
            - np.sum(sample_cov * sample_cov) / float(t_obs)
        )
        beta_sq = min(max(0.0, beta_bar_sq), delta_sq)
        shrinkage = float(min(1.0, max(0.0, beta_sq / delta_sq)))
        shrunk = (1.0 - shrinkage) * sample_cov + shrinkage * target

    shrunk = 0.5 * (shrunk + shrunk.T)
    eigvals, eigvecs = np.linalg.eigh(shrunk)
    if float(np.min(eigvals)) < 0.0:
        eigvals = np.maximum(eigvals, 0.0)
        shrunk = (eigvecs * eigvals) @ eigvecs.T
        shrunk = 0.5 * (shrunk + shrunk.T)
    return shrunk, shrinkage


def _eigendecompose_psd_cov(cov_matrix: Any) -> Tuple[np.ndarray, np.ndarray]:
    """Validate PSD symmetry and return (eigvals >= 0, orthonormal eigvecs) for Meucci PCA."""
    cov = _as_finite_2d(cov_matrix, "cov_matrix", min_rows=1, min_cols=1)
    if cov.shape[0] != cov.shape[1]:
        raise ValueError(f"cov_matrix must be square, got shape {cov.shape}")
    n = cov.shape[0]
    cov_sym = 0.5 * (cov + cov.T)

    diag = np.diag(cov_sym)
    frob_norm = float(np.linalg.norm(cov_sym))
    off_diag_norm = float(np.linalg.norm(cov_sym - np.diag(diag)))
    tol_psd = -1e-7 * max(1.0, frob_norm)

    # Canonical basis shortcut for exact diagonal covariance: prevents arbitrary LAPACK
    # basis rotation across degenerate equal eigenvalues (e.g. cov = sigma^2 * I_N).
    if off_diag_norm <= 1e-14 * max(1.0, frob_norm):
        if float(np.min(diag)) < tol_psd:
            raise ValueError(
                f"cov_matrix must be positive semi-definite (min diagonal {float(np.min(diag)):.3e})"
            )
        return np.maximum(diag, 0.0).astype(np.float64), np.eye(n, dtype=np.float64)

    eigvals, eigvecs = np.linalg.eigh(cov_sym)
    if float(np.min(eigvals)) < tol_psd:
        raise ValueError(
            f"cov_matrix must be positive semi-definite (min eigenvalue {float(np.min(eigvals)):.3e})"
        )
    return np.maximum(eigvals, 0.0), eigvecs


def _enb_from_eig_single(w: np.ndarray, eigvals: np.ndarray, eigvecs: np.ndarray) -> float:
    """Meucci (2009) ENB from pre-computed principal-component eigensystem."""
    n = w.shape[0]
    gross = float(np.sum(np.abs(w)))
    if gross <= 1e-12:
        return 0.0
    w_tilde = eigvecs.T @ w
    contrib = (w_tilde * w_tilde) * eigvals
    total_var = float(np.sum(contrib))
    if total_var <= 1e-24:
        return 1.0
    p = contrib / total_var
    mask = p > 1e-15
    entropy = -float(np.sum(p[mask] * np.log(p[mask])))
    enb = math.exp(max(0.0, entropy))
    return float(min(float(n), max(1.0, enb)))


def _enb_from_eig_batch(weights_batch: np.ndarray, eigvals: np.ndarray, eigvecs: np.ndarray) -> np.ndarray:
    """Vectorized Meucci (2009) ENB for batch of weight vectors W of shape (B, N)."""
    b_size, n = weights_batch.shape
    w_tilde = weights_batch @ eigvecs  # (B, N)
    contrib = (w_tilde * w_tilde) * eigvals[None, :]  # (B, N)
    total_var = np.sum(contrib, axis=1)  # (B,)
    gross = np.sum(np.abs(weights_batch), axis=1)

    enb = np.zeros(b_size, dtype=np.float64)
    pos_var = total_var > 1e-24
    if np.any(pos_var):
        p = contrib[pos_var] / total_var[pos_var, None]
        safe_p = np.where(p > 1e-15, p, 1.0)
        entropy = -np.sum(np.where(p > 1e-15, p * np.log(safe_p), 0.0), axis=1)
        enb[pos_var] = np.clip(np.exp(np.maximum(0.0, entropy)), 1.0, float(n))
    zero_var_pos_gross = (~pos_var) & (gross > 1e-12)
    enb[zero_var_pos_gross] = 1.0
    return enb


def compute_meucci_risk_contributions(
    weights: Sequence[float],
    cov_matrix: Any,
) -> np.ndarray:
    """Return Meucci (2009) principal-component variance-contribution shares p_k (sum = 1)."""
    w = _as_finite_1d(weights, "weights", min_len=1)
    eigvals, eigvecs = _eigendecompose_psd_cov(cov_matrix)
    if eigvals.shape[0] != w.shape[0]:
        raise ValueError(
            f"weights length ({w.shape[0]}) must match cov_matrix dimension ({eigvals.shape[0]})"
        )
    w_tilde = eigvecs.T @ w
    contrib = (w_tilde * w_tilde) * eigvals
    total_var = float(np.sum(contrib))
    if total_var <= 1e-24:
        return np.zeros(w.shape[0], dtype=np.float64)
    return contrib / total_var


def compute_meucci_enb(
    weights: Sequence[float],
    cov_matrix: Any,
) -> float:
    """Compute exact Meucci (2009) Principal-Component Effective Number of Bets (ENB).

    Formula:
        cov = E @ diag(lam) @ E^T
        w_tilde = E^T @ w
        p_k = (w_tilde_k^2 * lam_k) / (w^T cov w)
        ENB(w) = exp(-sum_k p_k * ln(p_k))

    Satisfies 1.0 <= ENB <= N for every non-zero positive-variance portfolio:
      - Single-sleeve concentrated portfolio on diagonal cov -> ENB == 1.0
      - Uncorrelated equal-vol equal-weight N sleeves        -> ENB == N
    """
    w = _as_finite_1d(weights, "weights", min_len=1)
    eigvals, eigvecs = _eigendecompose_psd_cov(cov_matrix)
    if eigvals.shape[0] != w.shape[0]:
        raise ValueError(
            f"weights length ({w.shape[0]}) must match cov_matrix dimension ({eigvals.shape[0]})"
        )
    return _enb_from_eig_single(w, eigvals, eigvecs)


# ---------------------------------------------------------------------------
# 4. Exact Feasible Simplex / Box / Category-Venue Cap Projection
# ---------------------------------------------------------------------------


def _validate_sleeve_specs(sleeve_specs: Sequence[SleeveSpec]) -> Tuple[SleeveSpec, ...]:
    if not sleeve_specs:
        raise ValueError("sleeve_specs must be non-empty")
    specs = tuple(sleeve_specs)
    names = [s.name for s in specs]
    if len(set(names)) != len(names):
        raise ValueError("SleeveSpec names must be unique")
    return specs


def _project_box_simplex(
    y: np.ndarray,
    lo: np.ndarray,
    hi: np.ndarray,
    target_lo: float,
    target_hi: float,
) -> np.ndarray:
    """Exact O(N log N) Euclidean projection onto {w : lo <= w <= hi, target_lo <= sum(w) <= target_hi}."""
    lo_sum = float(np.sum(lo))
    hi_sum = float(np.sum(hi))
    eff_hi = min(float(target_hi), hi_sum)
    eff_lo = min(max(float(target_lo), lo_sum), eff_hi)

    if eff_hi <= lo_sum + 1e-15:
        return lo.copy()
    if eff_lo >= hi_sum - 1e-15:
        return hi.copy()

    w0 = np.clip(y, lo, hi)
    s0 = float(np.sum(w0))
    if eff_lo - 1e-14 <= s0 <= eff_hi + 1e-14:
        return w0

    target = eff_hi if s0 > eff_hi else eff_lo
    if target >= hi_sum - 1e-15:
        return hi.copy()
    if target <= lo_sum + 1e-15:
        return lo.copy()

    bps = np.sort(np.concatenate([y - hi, y - lo]))
    left = 0
    right = int(bps.shape[0]) - 1
    while right - left > 1:
        mid = (left + right) // 2
        val = float(np.sum(np.clip(y - bps[mid], lo, hi)))
        if val > target:
            left = mid
        else:
            right = mid

    b_lo = float(bps[left])
    b_hi = float(bps[right])
    v_lo = float(np.sum(np.clip(y - b_lo, lo, hi)))
    v_hi = float(np.sum(np.clip(y - b_hi, lo, hi)))
    denom = v_lo - v_hi
    if abs(denom) <= 1e-18:
        tau = 0.5 * (b_lo + b_hi)
    else:
        tau = b_lo + ((v_lo - target) / denom) * (b_hi - b_lo)

    return np.clip(y - tau, lo, hi)


@dataclass(frozen=True)
class _ConstraintContext:
    lo: np.ndarray
    hi: np.ndarray
    eff_gross_lo: float
    eff_gross_hi: float
    cat_slices: Tuple[Tuple[np.ndarray, float], ...]
    venue_slices: Tuple[Tuple[np.ndarray, float], ...]
    g_mat: np.ndarray
    h_vec: np.ndarray
    g_lip: float


def _dual_qp_project(
    y: np.ndarray,
    lo: np.ndarray,
    hi: np.ndarray,
    g_mat: np.ndarray,
    h_vec: np.ndarray,
    g_lip: float,
) -> np.ndarray:
    """Exact pure-NumPy Euclidean projection min_{lo <= w <= hi, G w <= h} 0.5 ||w - y||_2^2.

    Solves the smooth convex dual:
        min_{lam >= 0} f(lam) = -0.5 ||w(lam) - y||^2 + lam^T (h - G w(lam))
    where w(lam) = clip(y - G^T lam, lo, hi) and grad f(lam) = h - G w(lam),
    using projected semismooth Newton with Armijo line search plus adaptive-restart FISTA fallback.
    """
    m = g_mat.shape[0]
    w = np.clip(y, lo, hi)
    if m == 0:
        return w
    grad = h_vec - (g_mat @ w)
    if float(np.max(-grad)) <= 1e-13:
        return w

    lip = max(float(g_lip), 1e-12)
    inv_lip = 1.0 / lip
    reg_base = 1e-10 * max(lip, 1.0)
    lam = np.zeros(m, dtype=np.float64)

    def _eval_dual(l_vec: np.ndarray) -> Tuple[float, np.ndarray, np.ndarray, np.ndarray]:
        z_v = y - (g_mat.T @ l_vec)
        w_v = np.clip(z_v, lo, hi)
        g_v = h_vec - (g_mat @ w_v)
        diff_v = w_v - y
        f_v = -0.5 * float(np.dot(diff_v, diff_v)) + float(np.dot(l_vec, g_v))
        return f_v, g_v, w_v, z_v

    def _newton_polish(
        lam_in: np.ndarray,
        f_in: float,
        grad_in: np.ndarray,
        w_in: np.ndarray,
        z_in: np.ndarray,
        max_iters: int,
    ) -> Tuple[np.ndarray, float, np.ndarray, np.ndarray, np.ndarray]:
        l_cur, f_c, g_c, w_c, z_c = lam_in, f_in, grad_in, w_in, z_in
        for _ in range(max_iters):
            p_viol = max(0.0, float(np.max(-g_c)))
            c_slack = float(np.max(np.abs(l_cur * g_c)))
            if p_viol <= 1e-13 and c_slack <= 1e-12:
                break
            if float(np.max(l_cur)) > 1e9:
                break

            active = np.flatnonzero((l_cur > 1e-15) | (g_c < -1e-15))
            if active.size == 0:
                break

            free_primal = (z_c > lo + 1e-14) & (z_c < hi - 1e-14)
            g_act = g_mat[active]
            if np.any(free_primal):
                g_sub = g_act[:, free_primal]
                hess = g_sub @ g_sub.T
            else:
                hess = np.zeros((active.size, active.size), dtype=np.float64)
            hess.flat[:: active.size + 1] += reg_base

            d_full = np.zeros(m, dtype=np.float64)
            try:
                d_act = np.linalg.solve(hess, -g_c[active])
                if np.all(np.isfinite(d_act)):
                    d_full[active] = d_act
            except np.linalg.LinAlgError:
                d_full = -inv_lip * g_c

            accepted = False
            if float(np.dot(g_c, d_full)) < -1e-18:
                alpha = 1.0
                for _ls in range(20):
                    l_try = np.maximum(0.0, l_cur + alpha * d_full)
                    step_vec = l_try - l_cur
                    if float(np.max(np.abs(step_vec))) <= 1e-16:
                        break
                    f_try, g_try, w_try, z_try = _eval_dual(l_try)
                    if f_try <= f_c + 1e-4 * float(np.dot(g_c, step_vec)) + 1e-15:
                        l_cur, f_c, g_c, w_c, z_c = l_try, f_try, g_try, w_try, z_try
                        accepted = True
                        break
                    alpha *= 0.5

            if not accepted:
                l_pg = np.maximum(0.0, l_cur - inv_lip * g_c)
                if float(np.max(np.abs(l_pg - l_cur))) <= 1e-16:
                    break
                l_cur = l_pg
                f_c, g_c, w_c, z_c = _eval_dual(l_cur)
        return l_cur, f_c, g_c, w_c, z_c

    f_cur, grad, w, z = _eval_dual(lam)
    lam, f_cur, grad, w, z = _newton_polish(lam, f_cur, grad, w, z, max_iters=60)

    if max(0.0, float(np.max(-grad))) > 1e-12:
        y_f = lam.copy()
        t_f = 1.0
        for _ in range(500):
            _, g_y, _, _ = _eval_dual(y_f)
            if max(0.0, float(np.max(-g_y))) <= 1e-13 and float(np.max(np.abs(y_f * g_y))) <= 1e-12:
                lam = y_f
                break
            lam_next = np.maximum(0.0, y_f - inv_lip * g_y)
            if float(np.max(lam_next)) > 1e9:
                lam = lam_next
                break
            if float(np.dot(y_f - lam_next, lam_next - lam)) > 0.0:
                t_f = 1.0
                y_f = lam_next.copy()
            else:
                t_next = 0.5 * (1.0 + math.sqrt(1.0 + 4.0 * t_f * t_f))
                y_f = lam_next + ((t_f - 1.0) / t_next) * (lam_next - lam)
                t_f = t_next
            lam = lam_next
        f_cur, grad, w, z = _eval_dual(lam)
        lam, f_cur, grad, w, z = _newton_polish(lam, f_cur, grad, w, z, max_iters=40)

    return np.clip(w, lo, hi)


def _build_linear_cap_system(
    n: int,
    gross_lo: Optional[float],
    gross_hi: float,
    cat_slices: Sequence[Tuple[np.ndarray, float]],
    venue_slices: Sequence[Tuple[np.ndarray, float]],
) -> Tuple[np.ndarray, np.ndarray, float]:
    """Assemble linear inequality system G w <= h and exact spectral Lipschitz constant ||G||_2^2."""
    rows: List[np.ndarray] = []
    rhs: List[float] = []

    ones = np.ones(n, dtype=np.float64)
    rows.append(ones)
    rhs.append(float(gross_hi))

    if gross_lo is not None:
        rows.append(-ones)
        rhs.append(-float(gross_lo))

    for idxs, cap in cat_slices:
        row = np.zeros(n, dtype=np.float64)
        row[idxs] = 1.0
        rows.append(row)
        rhs.append(float(cap))

    for idxs, cap in venue_slices:
        row = np.zeros(n, dtype=np.float64)
        row[idxs] = 1.0
        rows.append(row)
        rhs.append(float(cap))

    g_mat = np.vstack(rows) if rows else np.zeros((0, n), dtype=np.float64)
    h_vec = np.asarray(rhs, dtype=np.float64)
    if g_mat.shape[0] > 0:
        gram = g_mat @ g_mat.T
        g_lip = max(1e-12, float(np.linalg.eigvalsh(gram)[-1]))
    else:
        g_lip = 1.0
    return g_mat, h_vec, g_lip


def _build_constraint_context(
    specs: Tuple[SleeveSpec, ...],
    config: ParetoConfig,
) -> _ConstraintContext:
    """Resolve per-sleeve bounds, exact feasible gross band, and category/venue slices."""
    n = len(specs)
    lo = np.array([float(s.min_weight) for s in specs], dtype=np.float64)
    hi = np.array(
        [min(float(s.max_weight), float(config.max_sleeve_weight)) for s in specs],
        dtype=np.float64,
    )
    if np.any(lo > hi + 1e-12):
        raise ValueError(
            "Infeasible sleeve bounds: some SleeveSpec.min_weight exceeds effective max_sleeve_weight"
        )
    hi = np.maximum(lo, hi)

    # Category & venue cap slices
    cat_groups: Dict[str, List[int]] = {}
    venue_groups: Dict[str, List[int]] = {}
    for i, s in enumerate(specs):
        cat_groups.setdefault(s.category, []).append(i)
        venue_groups.setdefault(s.venue, []).append(i)

    cat_slices: List[Tuple[np.ndarray, float]] = []
    for cat, cap in sorted(config.category_caps.items()):
        if cat in cat_groups:
            idxs = np.asarray(cat_groups[cat], dtype=int)
            if float(np.sum(lo[idxs])) > cap + 1e-12:
                raise ValueError(
                    f"Infeasible category cap for {cat!r}: sum(min_weight) exceeds cap {cap}"
                )
            cat_slices.append((idxs, float(cap)))

    venue_slices: List[Tuple[np.ndarray, float]] = []
    for venue, cap in sorted(config.venue_caps.items()):
        if venue in venue_groups:
            idxs = np.asarray(venue_groups[venue], dtype=int)
            if float(np.sum(lo[idxs])) > cap + 1e-12:
                raise ValueError(
                    f"Infeasible venue cap for {venue!r}: sum(min_weight) exceeds cap {cap}"
                )
            venue_slices.append((idxs, float(cap)))

    lo_sum = float(np.sum(lo))
    if lo_sum > config.max_gross_weight + 1e-12:
        raise ValueError(
            f"Infeasible gross cap: sum(min_weight)={lo_sum:.6f} exceeds max_gross_weight={config.max_gross_weight}"
        )

    # Exact maximum achievable gross weight over the joint box + category + venue intersection
    if not cat_slices and not venue_slices:
        max_feasible = min(float(config.max_gross_weight), float(np.sum(hi)))
    else:
        g_up, h_up, lip_up = _build_linear_cap_system(
            n, None, float(config.max_gross_weight), cat_slices, venue_slices
        )
        w_lp = lo.copy()
        step_scale = max(10.0, 10.0 * (float(np.sum(hi - lo)) + 1.0))
        for _ in range(25):
            w_next = _dual_qp_project(w_lp + step_scale, lo, hi, g_up, h_up, lip_up)
            if float(np.sum(w_next) - np.sum(w_lp)) <= 1e-13:
                w_lp = w_next
                break
            w_lp = w_next
        max_feasible = min(float(config.max_gross_weight), float(np.sum(w_lp)))

    if config.target_gross_weight is not None:
        eff_target = min(float(config.target_gross_weight), max_feasible)
    else:
        eff_target = min(1.0, max_feasible)

    if config.min_gross_weight is None:
        # Exact fully-invested capped simplex by default (prevents degenerate collapse to w -> 0)
        eff_gross_lo = max(lo_sum, eff_target)
        eff_gross_hi = max(eff_gross_lo, eff_target)
    else:
        req_min_gross = float(config.min_gross_weight)
        if req_min_gross > max_feasible + 1e-10:
            raise ValueError(
                f"Infeasible min_gross_weight={req_min_gross:.6f}: max achievable gross under "
                f"sleeve, category, and venue caps is {max_feasible:.6f}"
            )
        eff_gross_hi = max_feasible
        eff_gross_lo = min(max(lo_sum, req_min_gross), eff_gross_hi)

    gross_lo_row = eff_gross_lo if eff_gross_lo > lo_sum + 1e-15 else None
    g_mat, h_vec, g_lip = _build_linear_cap_system(
        n, gross_lo_row, eff_gross_hi, cat_slices, venue_slices
    )

    return _ConstraintContext(
        lo=lo,
        hi=hi,
        eff_gross_lo=eff_gross_lo,
        eff_gross_hi=eff_gross_hi,
        cat_slices=tuple(cat_slices),
        venue_slices=tuple(venue_slices),
        g_mat=g_mat,
        h_vec=h_vec,
        g_lip=g_lip,
    )


def _max_all_violation(w: np.ndarray, ctx: _ConstraintContext) -> float:
    gross = float(np.sum(w))
    viol = max(
        0.0,
        float(np.max(ctx.lo - w)),
        float(np.max(w - ctx.hi)),
        gross - ctx.eff_gross_hi,
        ctx.eff_gross_lo - gross,
    )
    for idxs, cap in ctx.cat_slices:
        viol = max(viol, float(np.sum(w[idxs])) - cap)
    for idxs, cap in ctx.venue_slices:
        viol = max(viol, float(np.sum(w[idxs])) - cap)
    return viol


def _project_with_context(weights: np.ndarray, ctx: _ConstraintContext) -> np.ndarray:
    """Exact projection onto institutional box + gross + category/venue cap polytope."""
    y = np.asarray(weights, dtype=np.float64)
    if not ctx.cat_slices and not ctx.venue_slices:
        return _project_box_simplex(y, ctx.lo, ctx.hi, ctx.eff_gross_lo, ctx.eff_gross_hi)

    x = _dual_qp_project(y, ctx.lo, ctx.hi, ctx.g_mat, ctx.h_vec, ctx.g_lip)
    if _max_all_violation(x, ctx) > 1e-10:
        raise ValueError(
            f"Feasible projection failed to satisfy polytope constraints "
            f"(max_violation={_max_all_violation(x, ctx):.3e}, "
            f"eff_gross_lo={ctx.eff_gross_lo:.6f}, eff_gross_hi={ctx.eff_gross_hi:.6f})"
        )
    return x


def project_feasible_weights(
    weights: Sequence[float],
    sleeve_specs: Sequence[SleeveSpec],
    config: Optional[ParetoConfig] = None,
) -> np.ndarray:
    """Project an arbitrary weight vector onto the exact feasible institutional polytope."""
    specs = _validate_sleeve_specs(sleeve_specs)
    cfg = ParetoConfig() if config is None else config
    w = _as_finite_1d(weights, "weights", min_len=len(specs))
    if w.shape[0] != len(specs):
        raise ValueError(f"weights length ({w.shape[0]}) must match sleeve_specs ({len(specs)})")
    ctx = _build_constraint_context(specs, cfg)
    return _project_with_context(w, ctx)


# ---------------------------------------------------------------------------
# 5. Deterministic 4-Objective Portfolio Evaluator
# ---------------------------------------------------------------------------


def _acerbi_tasche_cvar_1d(losses: np.ndarray, alpha: float) -> float:
    """Exact Acerbi-Tasche (2002) discrete Expected Shortfall on 1D loss vector."""
    n = losses.shape[0]
    sorted_l = np.sort(losses)
    tail_mass = (1.0 - alpha) * float(n)
    m = int(math.floor(tail_mass))
    frac = tail_mass - float(m)
    if m <= 0:
        return float(sorted_l[-1])
    total = float(np.sum(sorted_l[n - m :]))
    if frac > 0.0 and (n - m - 1) >= 0:
        total += frac * float(sorted_l[n - m - 1])
    return float(total / tail_mass)


def _acerbi_tasche_cvar_batch(losses_2d: np.ndarray, alpha: float) -> np.ndarray:
    """Vectorized Acerbi-Tasche (2002) CVaR along axis=0 for shape (T, B) losses."""
    t_obs = losses_2d.shape[0]
    sorted_l = np.sort(losses_2d, axis=0)
    tail_mass = (1.0 - alpha) * float(t_obs)
    m = int(math.floor(tail_mass))
    frac = tail_mass - float(m)
    if m <= 0:
        return sorted_l[-1, :].astype(np.float64, copy=True)
    total = np.sum(sorted_l[t_obs - m :, :], axis=0)
    if frac > 0.0 and (t_obs - m - 1) >= 0:
        total = total + frac * sorted_l[t_obs - m - 1, :]
    return total / tail_mass


def _evaluate_batch_core(
    weights_batch: np.ndarray,
    returns_mat: np.ndarray,
    intrinsic_drag_bp_vec: np.ndarray,
    borrow_bp_vec: np.ndarray,
    rebal_cost_bp_vec: np.ndarray,
    eigvals: np.ndarray,
    eigvecs: np.ndarray,
    *,
    prev_weights: Optional[np.ndarray],
    periods_per_year: int,
    rebalance_period_days: int,
    cvar_alpha: float,
    cvar_blend_weight: float,
    cvar_horizon_days: float,
    risk_free_rate_annual: float,
) -> Dict[str, np.ndarray]:
    """Vectorized exact 4-objective evaluation for B portfolios simultaneously."""
    t_obs = returns_mat.shape[0]
    b_size = weights_batch.shape[0]
    ann_f = float(periods_per_year)
    sqrt_ann = math.sqrt(ann_f)
    rf_period = float(risk_free_rate_annual) / ann_f

    # Turnover & borrow cost drag (bps/yr)
    intrinsic_drag_bp = weights_batch @ intrinsic_drag_bp_vec  # (B,)
    if prev_weights is not None:
        rebal_scale = ann_f / float(rebalance_period_days)
        rebal_drag_bp = rebal_scale * (np.abs(weights_batch - prev_weights[None, :]) @ rebal_cost_bp_vec)
    else:
        rebal_drag_bp = np.zeros(b_size, dtype=np.float64)
    turnover_drag_bp = intrinsic_drag_bp + rebal_drag_bp
    borrow_drag_bp = weights_batch @ borrow_bp_vec

    # Net per-period return matrix (T, B)
    period_cost = ((turnover_drag_bp + borrow_drag_bp) * 1e-4) / ann_f  # (B,)
    net_returns = (returns_mat @ weights_batch.T) - period_cost[None, :]  # (T, B)

    # Net Annualized Sharpe & Annualized Vol
    mean_r = np.mean(net_returns, axis=0)
    std_r = np.std(net_returns, axis=0, ddof=1)
    net_sharpe = np.where(std_r > 1e-12, ((mean_r - rf_period) / np.where(std_r > 1e-12, std_r, 1.0)) * sqrt_ann, 0.0)
    ann_vol = std_r * sqrt_ann

    # Historical 99% Tail CVaR (Acerbi-Tasche)
    tail_cvar_99 = _acerbi_tasche_cvar_batch(-net_returns, cvar_alpha)

    # Compounded equity curve with bankruptcy floor -> Max Drawdown & Net CAGR
    gross_factors = 1.0 + net_returns  # (T, B)
    bankrupt = np.any(gross_factors <= 0.0, axis=0)
    clipped_factors = np.maximum(gross_factors, 0.0)
    eq_body = np.cumprod(clipped_factors, axis=0)  # (T, B)
    eq_full = np.vstack([np.ones((1, b_size), dtype=np.float64), eq_body])  # (T+1, B)
    running_peak = np.maximum.accumulate(eq_full, axis=0)
    dd_series = 1.0 - (eq_full / np.maximum(running_peak, 1e-18))
    max_dd = np.clip(np.max(dd_series, axis=0), 0.0, 1.0)

    end_eq = eq_body[-1, :]
    exponent = ann_f / float(t_obs)
    safe_end = np.where((~bankrupt) & (end_eq > 0.0), end_eq, 1.0)
    # Prevent floating-point overflow on extreme synthetic returns while preserving exact normal values
    log_cagr_term = np.clip(np.log(safe_end) * exponent, -700.0, 20.0)
    net_cagr = np.where((~bankrupt) & (end_eq > 0.0), np.expm1(log_cagr_term), -1.0)

    # Objective f2: Tail Risk Blend (MINIMIZE)
    cvar_scale = math.sqrt(float(cvar_horizon_days))
    tail_risk_score = (
        float(cvar_blend_weight) * (tail_cvar_99 * cvar_scale)
        + (1.0 - float(cvar_blend_weight)) * max_dd
    )

    # Objective f4: Meucci ENB (MAXIMIZE)
    enb = _enb_from_eig_batch(weights_batch, eigvals, eigvecs)
    gross_weight = np.sum(weights_batch, axis=1)

    return {
        "net_sharpe": net_sharpe,
        "tail_cvar_99": tail_cvar_99,
        "max_drawdown": max_dd,
        "tail_risk_score": tail_risk_score,
        "turnover_drag_bp": turnover_drag_bp,
        "borrow_drag_bp": borrow_drag_bp,
        "enb": enb,
        "net_cagr": net_cagr,
        "annualized_vol": ann_vol,
        "gross_weight": gross_weight,
    }


def evaluate_portfolio_objectives(
    weights: Union[Sequence[float], Mapping[str, float]],
    returns_matrix: Any,
    sleeve_specs: Sequence[SleeveSpec],
    *,
    config: Optional[ParetoConfig] = None,
    prev_weights: Optional[Union[Sequence[float], Mapping[str, float]]] = None,
    cov_matrix: Optional[Any] = None,
) -> Dict[str, Any]:
    """Deterministically evaluate all 4 institutional objectives for a candidate weight vector.

    Returns a strictly JSON-safe dict containing:
      - net_sharpe        (f1, MAXIMIZE)
      - tail_cvar_99      (99% Acerbi-Tasche Expected Shortfall, positive = loss)
      - max_drawdown      (peak-to-trough fractional drawdown in [0, 1])
      - tail_risk_score   (f2, CVaR + MaxDD blend, MINIMIZE)
      - turnover_drag_bp  (f3, annualized turnover cost drag in bps/yr, MINIMIZE)
      - borrow_drag_bp    (annualized borrow/carry financing drag in bps/yr)
      - enb               (f4, Meucci 2009 Effective Number of Bets, MAXIMIZE)
      - net_cagr          (compounded annualized net return)
      - annualized_vol    (annualized net portfolio volatility)
      - gross_weight      (sum of sleeve weights)
      - objectives_min    ([-net_sharpe, tail_risk_score, turnover_drag_bp, -enb])
    """
    specs = _validate_sleeve_specs(sleeve_specs)
    cfg = ParetoConfig() if config is None else config
    n = len(specs)
    ret_mat = _as_finite_2d(returns_matrix, "returns_matrix", min_rows=2, min_cols=n)
    if ret_mat.shape[1] != n:
        raise ValueError(f"returns_matrix columns ({ret_mat.shape[1]}) must match sleeve_specs ({n})")

    w = _coerce_weights(weights, specs, "weights")
    prev_w = None if prev_weights is None else _coerce_weights(prev_weights, specs, "prev_weights")

    if cov_matrix is not None:
        eigvals, eigvecs = _eigendecompose_psd_cov(cov_matrix)
        if eigvals.shape[0] != n:
            raise ValueError(f"cov_matrix dimension ({eigvals.shape[0]}) must match sleeves ({n})")
    else:
        cov = _ledoit_wolf_cov(ret_mat)[0] if cfg.use_ledoit_wolf else np.cov(ret_mat, rowvar=False, ddof=1)
        if n == 1:
            cov = np.asarray(cov, dtype=np.float64).reshape(1, 1)
        eigvals, eigvecs = _eigendecompose_psd_cov(cov)

    intrinsic_vec = np.array([s.intrinsic_turnover_drag_bp for s in specs], dtype=np.float64)
    borrow_vec = np.array([float(s.borrow_funding_annual_bp) for s in specs], dtype=np.float64)
    rebal_vec = np.array([s.effective_rebalance_cost_bp for s in specs], dtype=np.float64)

    batch_out = _evaluate_batch_core(
        w.reshape(1, n),
        ret_mat,
        intrinsic_vec,
        borrow_vec,
        rebal_vec,
        eigvals,
        eigvecs,
        prev_weights=prev_w,
        periods_per_year=cfg.periods_per_year,
        rebalance_period_days=cfg.rebalance_period_days,
        cvar_alpha=cfg.cvar_alpha,
        cvar_blend_weight=cfg.cvar_blend_weight,
        cvar_horizon_days=cfg.cvar_horizon_days,
        risk_free_rate_annual=cfg.risk_free_rate_annual,
    )

    ns = float(batch_out["net_sharpe"][0])
    cvar = float(batch_out["tail_cvar_99"][0])
    mdd = float(batch_out["max_drawdown"][0])
    trs = float(batch_out["tail_risk_score"][0])
    td = float(batch_out["turnover_drag_bp"][0])
    bd = float(batch_out["borrow_drag_bp"][0])
    enb = float(batch_out["enb"][0])
    cagr = float(batch_out["net_cagr"][0])
    vol = float(batch_out["annualized_vol"][0])
    gross = float(batch_out["gross_weight"][0])

    return _sanitize_json(
        {
            "weights": {specs[i].name: float(w[i]) for i in range(n)},
            "net_sharpe": ns,
            "tail_cvar_99": cvar,
            "max_drawdown": mdd,
            "tail_risk_score": trs,
            "turnover_drag_bp": td,
            "borrow_drag_bp": bd,
            "enb": enb,
            "net_cagr": cagr,
            "annualized_vol": vol,
            "gross_weight": gross,
            "objectives_min": [-ns, trs, td, -enb],
        }
    )


def _coerce_weights(
    weights: Union[Sequence[float], Mapping[str, float]],
    specs: Tuple[SleeveSpec, ...],
    name: str,
) -> np.ndarray:
    n = len(specs)
    if isinstance(weights, Mapping):
        arr = _as_finite_1d([weights.get(s.name, 0.0) for s in specs], name, min_len=n)
    else:
        arr = _as_finite_1d(weights, name, min_len=n)
        if arr.shape[0] != n:
            raise ValueError(f"{name} length ({arr.shape[0]}) must match sleeve_specs ({n})")
    return arr


# ---------------------------------------------------------------------------
# 6. Exact Deb et al. (2002) NSGA-II Primitives
# ---------------------------------------------------------------------------


def fast_non_dominated_sort(
    objectives: Any,
    maximize: Optional[Sequence[bool]] = None,
) -> List[List[int]]:
    """Exact Deb et al. (2002) O(M N^2) Fast Non-Dominated Sorting.

    By default assumes all objectives are to be MINIMIZED. Pass `maximize` (a boolean
    sequence of length M) to maximize specific columns without manual negation.

    Returns ordered list of Pareto fronts [F_0, F_1, ...] partitioning 0..N-1.
    Indices within each front are sorted ascending for 100% deterministic ordering.
    """
    obj = _as_finite_2d(objectives, "objectives", min_rows=1, min_cols=1).copy()
    n_pop, n_obj = obj.shape
    if maximize is not None:
        if len(maximize) != n_obj:
            raise ValueError(f"maximize length ({len(maximize)}) must match objectives columns ({n_obj})")
        for m, is_max in enumerate(maximize):
            if is_max:
                obj[:, m] = -obj[:, m]

    # Pairwise dominance matrix: dominates[p, q] is True iff p strictly dominates q
    le = obj[:, None, :] <= obj[None, :, :]
    lt = obj[:, None, :] < obj[None, :, :]
    dominates = np.all(le, axis=2) & np.any(lt, axis=2)

    dom_counts = np.sum(dominates, axis=0).astype(np.int64)
    dominated_by: List[np.ndarray] = [np.flatnonzero(dominates[p]) for p in range(n_pop)]

    fronts: List[List[int]] = []
    current_front = [int(i) for i in np.flatnonzero(dom_counts == 0)]
    while current_front:
        fronts.append(current_front)
        next_front: List[int] = []
        for p in current_front:
            for q in dominated_by[p]:
                q_int = int(q)
                dom_counts[q_int] -= 1
                if dom_counts[q_int] == 0:
                    next_front.append(q_int)
        next_front.sort()
        current_front = next_front

    return fronts


def crowding_distance(front_objectives: Any) -> np.ndarray:
    """Exact Deb et al. (2002) Crowding-Distance Diversity Metric for one Pareto front.

    Boundary individuals at the minimum or maximum of any objective receive +inf;
    interior points accumulate normalized neighbor distances across all M objectives.
    """
    arr = np.asarray(front_objectives, dtype=np.float64)
    if arr.ndim != 2:
        raise ValueError(f"front_objectives must be 2-dimensional, got shape {arr.shape}")
    k, m_obj = arr.shape
    if k == 0:
        return np.zeros(0, dtype=np.float64)
    if not np.all(np.isfinite(arr)):
        raise ValueError("front_objectives contains NaN or infinite values")
    if k <= 2:
        return np.full(k, np.inf, dtype=np.float64)

    distances = np.zeros(k, dtype=np.float64)
    for m in range(m_obj):
        vals = arr[:, m]
        order = np.argsort(vals, kind="mergesort")
        distances[order[0]] = np.inf
        distances[order[-1]] = np.inf
        span = float(vals[order[-1]] - vals[order[0]])
        if span > 1e-15:
            diff = vals[order[2:]] - vals[order[:-2]]
            distances[order[1:-1]] += diff / span
    return distances


# ---------------------------------------------------------------------------
# 7. Knee-Point & Regime-Conditioned Frontier Selectors
# ---------------------------------------------------------------------------


def _normalized_min_matrix(candidates: Sequence[PortfolioCandidate]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Build (K, 4) normalized minimization matrix in [0, 1]^4 along with raw min/max."""
    raw = np.array([c.minimization_objectives for c in candidates], dtype=np.float64)
    j_min = np.min(raw, axis=0)
    j_max = np.max(raw, axis=0)
    span = j_max - j_min
    normed = np.where(span[None, :] > 1e-12, (raw - j_min[None, :]) / np.where(span[None, :] > 1e-12, span[None, :], 1.0), 0.0)
    return normed, j_min, j_max


def _select_weighted_utopia(
    candidates: Sequence[PortfolioCandidate],
    weights_4d: Tuple[float, float, float, float],
) -> Tuple[int, np.ndarray]:
    """Select index minimizing weighted Euclidean distance to normalized Utopia (0, 0, 0, 0)."""
    if not candidates:
        raise ValueError("candidates must be non-empty")
    w = np.asarray(weights_4d, dtype=np.float64)
    if w.shape != (4,) or np.any(w < 0.0) or float(np.sum(w)) <= 0.0:
        raise ValueError(f"weights_4d must be 4 non-negative numbers with positive sum, got {weights_4d!r}")
    w = w / float(np.sum(w))

    normed, _, _ = _normalized_min_matrix(candidates)
    dists = np.sqrt(np.sum((normed * normed) * w[None, :], axis=1))
    best_idx = min(
        range(len(candidates)),
        key=lambda i: (
            round(float(dists[i]), 12),
            -float(candidates[i].net_sharpe),
            float(candidates[i].tail_risk_score),
            i,
        ),
    )
    return best_idx, dists


def select_knee_portfolio(candidates: Sequence[PortfolioCandidate]) -> PortfolioCandidate:
    """Select the Pareto knee portfolio minimizing unweighted Euclidean distance to Utopia."""
    idx, _ = _select_weighted_utopia(candidates, (0.25, 0.25, 0.25, 0.25))
    return candidates[idx]


def select_regime_portfolio(
    frontier_or_result: Union[ParetoFrontierResult, Sequence[PortfolioCandidate]],
    regime: str,
    custom_weights: Optional[Tuple[float, float, float, float]] = None,
) -> PortfolioCandidate:
    """Select the regime-conditioned optimal portfolio along the non-dominated Pareto frontier.

    Supported regimes: 'CALM_CARRY', 'TRENDING', 'STRESS_DEFENSIVE'.
    """
    candidates = (
        frontier_or_result.pareto_front
        if isinstance(frontier_or_result, ParetoFrontierResult)
        else tuple(frontier_or_result)
    )
    if not candidates:
        raise ValueError("Pareto frontier is empty")
    reg_key = str(regime).strip().upper()
    if custom_weights is not None:
        w = custom_weights
    elif reg_key in REGIME_OBJECTIVE_WEIGHTS:
        w = REGIME_OBJECTIVE_WEIGHTS[reg_key]
    else:
        raise ValueError(
            f"Unknown regime {regime!r}; expected one of {sorted(REGIME_OBJECTIVE_WEIGHTS.keys())}"
        )
    idx, _ = _select_weighted_utopia(candidates, w)
    return candidates[idx]


# ---------------------------------------------------------------------------
# 8. Deterministic Seeded NSGA-II Genetic Operators & Optimizer
# ---------------------------------------------------------------------------


def _build_initial_population(
    returns_mat: np.ndarray,
    cov_mat: np.ndarray,
    specs: Tuple[SleeveSpec, ...],
    ctx: _ConstraintContext,
    config: ParetoConfig,
    prev_weights: Optional[np.ndarray],
    rng: np.random.Generator,
) -> np.ndarray:
    """Construct institutional-seeded + Dirichlet-diverse feasible initial population (P, N)."""
    n = len(specs)
    pop_size = int(config.population_size)
    seeds: List[np.ndarray] = []

    def _add(raw_w: np.ndarray) -> None:
        seeds.append(_project_with_context(raw_w, ctx))

    # 1. Uniform 1/N equal-weight benchmark (guarantees 1/N is always evaluated by elitism)
    _add(np.full(n, ctx.eff_gross_hi / float(n), dtype=np.float64))

    # 2. Inverse-volatility portfolio (high ENB / low-risk seed)
    vols = np.sqrt(np.maximum(np.diag(cov_mat), 1e-12))
    inv_vol = 1.0 / vols
    _add((inv_vol / float(np.sum(inv_vol))) * ctx.eff_gross_hi)

    # 3. Minimum-turnover & minimum-total-drag seeds
    intrinsic = np.array([s.intrinsic_turnover_drag_bp for s in specs], dtype=np.float64)
    inv_turn = 1.0 / (intrinsic + 1.0)
    _add((inv_turn / float(np.sum(inv_turn))) * ctx.eff_gross_hi)
    low_turn_order = np.argsort(intrinsic, kind="mergesort")
    w_min_turn = np.zeros(n, dtype=np.float64)
    rem = ctx.eff_gross_hi
    for idx in low_turn_order:
        alloc = min(float(ctx.hi[idx]), max(0.0, rem))
        w_min_turn[idx] = alloc
        rem -= alloc
    _add(w_min_turn)

    if prev_weights is not None:
        _add(prev_weights)

    # 4. Per-sleeve net Sharpe & mean-variance ridge sweeps
    ann_f = float(config.periods_per_year)
    net_drag_period = np.array(
        [((s.intrinsic_turnover_drag_bp + s.borrow_funding_annual_bp) * 1e-4) / ann_f for s in specs],
        dtype=np.float64,
    )
    mu_net = np.mean(returns_mat, axis=0) - net_drag_period
    sd_sleeve = np.std(returns_mat, axis=0, ddof=1)
    sharpe_sleeve = np.where(sd_sleeve > 1e-12, (mu_net / np.where(sd_sleeve > 1e-12, sd_sleeve, 1.0)) * math.sqrt(ann_f), 0.0)
    top_sharpe_order = np.argsort(-sharpe_sleeve, kind="mergesort")

    # Top-k concentrated Sharpe seeds (k = 1, 2, 3)
    for k in (1, 2, 3):
        if k <= n:
            wk = np.zeros(n, dtype=np.float64)
            rem_k = ctx.eff_gross_hi
            for idx in top_sharpe_order[:k]:
                alloc = min(float(ctx.hi[idx]), max(0.0, rem_k))
                wk[idx] = alloc
                rem_k -= alloc
            _add(wk)

    # Analytical mean-variance ridge sweeps spanning aggressive -> defensive risk aversions
    cov_reg = cov_mat + (1e-6 * max(float(np.trace(cov_mat)) / float(n), 1e-8)) * np.eye(n, dtype=np.float64)
    try:
        inv_cov_mu = np.linalg.solve(cov_reg, np.maximum(mu_net, 0.0))
        inv_cov_ones = np.linalg.solve(cov_reg, np.ones(n, dtype=np.float64))
    except np.linalg.LinAlgError:
        inv_cov_mu = np.maximum(mu_net, 0.0)
        inv_cov_ones = np.ones(n, dtype=np.float64)

    # Min-variance seed
    mv_pos = np.maximum(inv_cov_ones, 0.0)
    if float(np.sum(mv_pos)) > 1e-12:
        _add((mv_pos / float(np.sum(mv_pos))) * ctx.eff_gross_hi)

    # Mean-variance frontier ridge seeds
    for gamma in (0.1, 0.5, 1.5, 5.0, 15.0):
        blend = np.maximum(inv_cov_mu, 0.0) + gamma * np.maximum(inv_cov_ones, 0.0) * max(
            float(np.max(np.abs(mu_net))), 1e-6
        )
        if float(np.sum(blend)) > 1e-12:
            _add((blend / float(np.sum(blend))) * ctx.eff_gross_hi)

    # 5. Single-sleeve vertex extremes (each sleeve pushed toward its cap)
    for i in range(n):
        v = np.full(n, 0.05 * ctx.eff_gross_hi / float(n), dtype=np.float64)
        v[i] = float(ctx.hi[i])
        _add(v)

    # 6. Deduplicate initial institutional seeds while preserving order
    unique_seeds: List[np.ndarray] = []
    for cand in seeds:
        if all(float(np.sum(np.abs(cand - u))) > 1e-9 for u in unique_seeds):
            unique_seeds.append(cand)
        if len(unique_seeds) >= pop_size:
            break

    # 7. Fill remaining slots with multi-concentration Dirichlet samples spanning corners & interior
    alphas = (0.2, 0.5, 1.0, 2.5, 6.0)
    idx_a = 0
    while len(unique_seeds) < pop_size:
        alpha_val = alphas[idx_a % len(alphas)]
        idx_a += 1
        raw_dir = rng.dirichlet(np.full(n, alpha_val, dtype=np.float64))
        if ctx.eff_gross_hi > ctx.eff_gross_lo + 1e-12:
            gross_scale = float(rng.uniform(ctx.eff_gross_lo, ctx.eff_gross_hi))
        else:
            gross_scale = ctx.eff_gross_hi
        _w = _project_with_context(raw_dir * gross_scale, ctx)
        unique_seeds.append(_w)

    return np.vstack(unique_seeds[:pop_size])


def _sbx_and_poly_mutation(
    pop: np.ndarray,
    ranks: np.ndarray,
    crowding: np.ndarray,
    ctx: _ConstraintContext,
    config: ParetoConfig,
    rng: np.random.Generator,
) -> np.ndarray:
    """Generate feasible offspring via tournament selection, SBX crossover, and polynomial mutation."""
    pop_size, n = pop.shape
    mut_prob = (1.0 / float(n)) if config.mutation_prob is None else float(config.mutation_prob)
    eta_c = float(config.sbx_eta)
    eta_m = float(config.mutation_eta)
    cx_prob = float(config.crossover_prob)

    def _tournament() -> int:
        a = int(rng.integers(0, pop_size))
        b = int(rng.integers(0, pop_size))
        if ranks[a] < ranks[b]:
            return a
        if ranks[b] < ranks[a]:
            return b
        if crowding[a] > crowding[b]:
            return a
        if crowding[b] > crowding[a]:
            return b
        return a if a <= b else b

    children = np.empty((pop_size, n), dtype=np.float64)
    out_idx = 0
    while out_idx < pop_size:
        p1 = pop[_tournament()]
        p2 = pop[_tournament()]
        c1 = p1.copy()
        c2 = p2.copy()

        # Deb & Agrawal (1995) Simulated Binary Crossover (SBX)
        if rng.random() < cx_prob:
            for i in range(n):
                if rng.random() < 0.5 and abs(p1[i] - p2[i]) > 1e-14:
                    u = float(rng.random())
                    if u <= 0.5:
                        beta = (2.0 * u) ** (1.0 / (eta_c + 1.0))
                    else:
                        beta = (1.0 / max(2.0 * (1.0 - u), 1e-15)) ** (1.0 / (eta_c + 1.0))
                    c1[i] = 0.5 * ((1.0 + beta) * p1[i] + (1.0 - beta) * p2[i])
                    c2[i] = 0.5 * ((1.0 - beta) * p1[i] + (1.0 + beta) * p2[i])

        # Bounded Polynomial Mutation + exact feasibility projection
        for child in (c1, c2):
            if out_idx >= pop_size:
                break
            for i in range(n):
                delta_box = float(ctx.hi[i] - ctx.lo[i])
                if delta_box > 1e-14 and rng.random() < mut_prob:
                    x_val = float(np.clip(child[i], ctx.lo[i], ctx.hi[i]))
                    d1 = (x_val - float(ctx.lo[i])) / delta_box
                    d2 = (float(ctx.hi[i]) - x_val) / delta_box
                    u = float(rng.random())
                    mut_pow = 1.0 / (eta_m + 1.0)
                    if u < 0.5:
                        xy = 1.0 - d1
                        val = 2.0 * u + (1.0 - 2.0 * u) * (xy ** (eta_m + 1.0))
                        delta_q = (max(val, 0.0) ** mut_pow) - 1.0
                    else:
                        xy = 1.0 - d2
                        val = 2.0 * (1.0 - u) + 2.0 * (u - 0.5) * (xy ** (eta_m + 1.0))
                        delta_q = 1.0 - (max(val, 0.0) ** mut_pow)
                    child[i] = x_val + delta_q * delta_box

            children[out_idx] = _project_with_context(child, ctx)
            out_idx += 1

    return children


def _deduplicate_population(weights: np.ndarray, tol: float = 1e-9) -> np.ndarray:
    """Return index array keeping the first occurrence of near-identical weight vectors."""
    keep: List[int] = []
    kept_rows: List[np.ndarray] = []
    for i in range(weights.shape[0]):
        row = weights[i]
        is_dup = False
        for prev in kept_rows:
            if float(np.sum(np.abs(row - prev))) <= tol:
                is_dup = True
                break
        if not is_dup:
            keep.append(i)
            kept_rows.append(row)
    return np.asarray(keep, dtype=int)


def _select_next_generation(
    combined_w: np.ndarray,
    combined_objs_min: np.ndarray,
    target_size: int,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Elitist NSGA-II environmental selection with weight deduplication."""
    keep_idx = _deduplicate_population(combined_w, tol=1e-9)
    dedup_w = combined_w[keep_idx]
    dedup_obj = combined_objs_min[keep_idx]

    fronts = fast_non_dominated_sort(dedup_obj)
    selected_indices: List[int] = []
    selected_ranks: List[int] = []
    selected_crowd: List[float] = []

    for rank, front in enumerate(fronts):
        front_arr = np.asarray(front, dtype=int)
        cd = crowding_distance(dedup_obj[front_arr])
        if len(selected_indices) + len(front) <= target_size:
            for pos, idx in enumerate(front):
                selected_indices.append(idx)
                selected_ranks.append(rank)
                selected_crowd.append(float(cd[pos]))
        else:
            needed = target_size - len(selected_indices)
            order = sorted(range(len(front)), key=lambda pos: (-float(cd[pos]), front[pos]))
            for pos in order[:needed]:
                selected_indices.append(front[pos])
                selected_ranks.append(rank)
                selected_crowd.append(float(cd[pos]))
            break

    # If heavy deduplication left fewer unique points than target_size, pad deterministically
    if len(selected_indices) < target_size:
        sel_set = set(selected_indices)
        for i in range(dedup_w.shape[0]):
            if i not in sel_set:
                selected_indices.append(i)
                selected_ranks.append(len(fronts))
                selected_crowd.append(0.0)
                if len(selected_indices) >= target_size:
                    break
        pad_pos = 0
        while len(selected_indices) < target_size:
            selected_indices.append(selected_indices[pad_pos % len(selected_indices)])
            selected_ranks.append(selected_ranks[pad_pos % len(selected_ranks)])
            selected_crowd.append(0.0)
            pad_pos += 1

    idx_arr = np.asarray(selected_indices[:target_size], dtype=int)
    return (
        dedup_w[idx_arr],
        dedup_obj[idx_arr],
        np.asarray(selected_ranks[:target_size], dtype=np.int64),
        np.asarray(selected_crowd[:target_size], dtype=np.float64),
    )


def _make_candidate(
    w: np.ndarray,
    metrics: Dict[str, np.ndarray],
    pos: int,
    specs: Tuple[SleeveSpec, ...],
    *,
    pareto_rank: int = 0,
    crowd_val: float = 0.0,
    utopia_dist: float = 0.0,
    tag: str = "frontier",
) -> PortfolioCandidate:
    is_boundary = bool(math.isinf(crowd_val))
    safe_crowd = MAX_CROWDING_DISTANCE if is_boundary else float(min(crowd_val, MAX_CROWDING_DISTANCE))
    w_vec = tuple(float(0.0 if x == 0.0 else x) for x in w)
    return PortfolioCandidate(
        weights={specs[i].name: w_vec[i] for i in range(len(specs))},
        weights_vector=w_vec,
        net_sharpe=float(metrics["net_sharpe"][pos]),
        tail_cvar_99=float(metrics["tail_cvar_99"][pos]),
        max_drawdown=float(metrics["max_drawdown"][pos]),
        tail_risk_score=float(metrics["tail_risk_score"][pos]),
        turnover_drag_bp=float(metrics["turnover_drag_bp"][pos]),
        borrow_drag_bp=float(metrics["borrow_drag_bp"][pos]),
        enb=float(metrics["enb"][pos]),
        net_cagr=float(metrics["net_cagr"][pos]),
        annualized_vol=float(metrics["annualized_vol"][pos]),
        gross_weight=float(metrics["gross_weight"][pos]),
        pareto_rank=int(pareto_rank),
        crowding_distance=safe_crowd,
        is_boundary=is_boundary,
        utopia_distance=float(utopia_dist),
        tag=tag,
    )


def _compute_constraint_audit(
    front_weights: np.ndarray,
    ctx: _ConstraintContext,
    config: ParetoConfig,
) -> Dict[str, Any]:
    """Compute exact worst-case constraint residual across all Pareto frontier solutions."""
    max_neg = float(max(0.0, np.max(-front_weights)))
    max_lo_viol = float(max(0.0, np.max(ctx.lo[None, :] - front_weights)))
    max_hi_viol = float(max(0.0, np.max(front_weights - ctx.hi[None, :])))
    gross_vals = np.sum(front_weights, axis=1)
    max_gross_viol = float(max(0.0, np.max(gross_vals - config.max_gross_weight)))
    min_gross_req = (
        float(config.min_gross_weight)
        if config.min_gross_weight is not None
        else float(ctx.eff_gross_lo)
    )
    max_min_gross_viol = float(max(0.0, np.max(min_gross_req - gross_vals)))
    max_cat_viol = 0.0
    for idxs, cap in ctx.cat_slices:
        max_cat_viol = max(max_cat_viol, float(max(0.0, np.max(np.sum(front_weights[:, idxs], axis=1) - cap))))
    max_venue_viol = 0.0
    for idxs, cap in ctx.venue_slices:
        max_venue_viol = max(
            max_venue_viol, float(max(0.0, np.max(np.sum(front_weights[:, idxs], axis=1) - cap)))
        )
    max_total = max(
        max_neg,
        max_lo_viol,
        max_hi_viol,
        max_gross_viol,
        max_min_gross_viol,
        max_cat_viol,
        max_venue_viol,
    )
    return {
        "all_feasible": bool(max_total <= 1e-10),
        "max_violation": max_total,
        "max_negativity_violation": max_neg,
        "max_sleeve_cap_violation": max_hi_viol,
        "max_gross_cap_violation": max_gross_viol,
        "max_min_gross_violation": max_min_gross_viol,
        "max_category_cap_violation": max_cat_viol,
        "max_venue_cap_violation": max_venue_viol,
        "max_sleeve_weight": float(config.max_sleeve_weight),
        "max_gross_weight": float(config.max_gross_weight),
        "min_gross_weight": None if config.min_gross_weight is None else float(config.min_gross_weight),
        "effective_gross_lo": float(ctx.eff_gross_lo),
        "effective_gross_hi": float(ctx.eff_gross_hi),
    }


def optimize_pareto_frontier(
    returns_matrix: Any,
    sleeve_specs: Sequence[SleeveSpec],
    config: Optional[ParetoConfig] = None,
    *,
    prev_weights: Optional[Union[Sequence[float], Mapping[str, float]]] = None,
    cov_matrix: Optional[Any] = None,
) -> ParetoFrontierResult:
    """Evolve the exact 4-objective institutional Pareto frontier via deterministic NSGA-II.

    Identifies:
      - `pareto_front`            (all rank-0 non-dominated feasible portfolios)
      - `knee_portfolio`          (minimum Euclidean distance to normalized Utopia)
      - `max_sharpe_portfolio`    (highest Net Sharpe corner)
      - `min_cvar_portfolio`      (lowest 99% Tail CVaR corner)
      - `max_enb_portfolio`       (highest Meucci ENB corner)
      - `min_turnover_portfolio`  (lowest annualized turnover drag corner)
      - `equal_weight_benchmark`  (feasible projected 1/N reference portfolio)
      - `regime_portfolios`       (CALM_CARRY, TRENDING, STRESS_DEFENSIVE selections)
      - `terminal_payload`        (strict JSON-safe scatter/frontier chart payload)
    """
    specs = _validate_sleeve_specs(sleeve_specs)
    cfg = ParetoConfig() if config is None else config
    n = len(specs)
    ret_mat = _as_finite_2d(returns_matrix, "returns_matrix", min_rows=2, min_cols=n)
    if ret_mat.shape[1] != n:
        raise ValueError(f"returns_matrix columns ({ret_mat.shape[1]}) must match sleeve_specs ({n})")

    prev_w = None if prev_weights is None else _coerce_weights(prev_weights, specs, "prev_weights")
    ctx = _build_constraint_context(specs, cfg)

    if cov_matrix is not None:
        cov_mat = _as_finite_2d(cov_matrix, "cov_matrix", min_rows=n, min_cols=n)
        if cov_mat.shape != (n, n):
            raise ValueError(f"cov_matrix shape {cov_mat.shape} must be ({n}, {n})")
        cov_mat = 0.5 * (cov_mat + cov_mat.T)
        shrinkage = 0.0
    elif cfg.use_ledoit_wolf:
        cov_mat, shrinkage = _ledoit_wolf_cov(ret_mat)
    else:
        cov_raw = np.cov(ret_mat, rowvar=False, ddof=1)
        cov_mat = np.asarray(cov_raw, dtype=np.float64).reshape(n, n)
        cov_mat = 0.5 * (cov_mat + cov_mat.T)
        shrinkage = 0.0

    eigvals, eigvecs = _eigendecompose_psd_cov(cov_mat)

    intrinsic_vec = np.array([s.intrinsic_turnover_drag_bp for s in specs], dtype=np.float64)
    borrow_vec = np.array([float(s.borrow_funding_annual_bp) for s in specs], dtype=np.float64)
    rebal_vec = np.array([s.effective_rebalance_cost_bp for s in specs], dtype=np.float64)

    def _eval(w_batch: np.ndarray) -> Tuple[Dict[str, np.ndarray], np.ndarray]:
        m = _evaluate_batch_core(
            w_batch,
            ret_mat,
            intrinsic_vec,
            borrow_vec,
            rebal_vec,
            eigvals,
            eigvecs,
            prev_weights=prev_w,
            periods_per_year=cfg.periods_per_year,
            rebalance_period_days=cfg.rebalance_period_days,
            cvar_alpha=cfg.cvar_alpha,
            cvar_blend_weight=cfg.cvar_blend_weight,
            cvar_horizon_days=cfg.cvar_horizon_days,
            risk_free_rate_annual=cfg.risk_free_rate_annual,
        )
        objs_min = np.column_stack(
            [-m["net_sharpe"], m["tail_risk_score"], m["turnover_drag_bp"], -m["enb"]]
        )
        return m, objs_min

    rng = np.random.default_rng(int(cfg.seed))
    pop_w = _build_initial_population(ret_mat, cov_mat, specs, ctx, cfg, prev_w, rng)
    _, pop_objs = _eval(pop_w)

    # Initial ranks & crowding distances for generation 0
    init_fronts = fast_non_dominated_sort(pop_objs)
    ranks = np.empty(pop_w.shape[0], dtype=np.int64)
    crowd = np.zeros(pop_w.shape[0], dtype=np.float64)
    for r_idx, front in enumerate(init_fronts):
        f_arr = np.asarray(front, dtype=int)
        ranks[f_arr] = r_idx
        crowd[f_arr] = crowding_distance(pop_objs[f_arr])

    # Main deterministic NSGA-II evolution loop
    for _ in range(int(cfg.n_generations)):
        offspring_w = _sbx_and_poly_mutation(pop_w, ranks, crowd, ctx, cfg, rng)
        _, offspring_objs = _eval(offspring_w)
        combined_w = np.vstack([pop_w, offspring_w])
        combined_objs = np.vstack([pop_objs, offspring_objs])
        pop_w, pop_objs, ranks, crowd = _select_next_generation(
            combined_w, combined_objs, int(cfg.population_size)
        )

    # Guarantee feasible 1/N benchmark is explicitly evaluated and checked against final population
    ew_raw = np.full(n, ctx.eff_gross_hi / float(n), dtype=np.float64)
    ew_w = _project_with_context(ew_raw, ctx)
    ew_metrics, _ = _eval(ew_w.reshape(1, n))

    # Final exact evaluation and Pareto sorting on deduplicated final population
    keep_final = _deduplicate_population(pop_w, tol=1e-9)
    final_w = pop_w[keep_final]
    final_metrics, final_objs = _eval(final_w)
    final_fronts = fast_non_dominated_sort(final_objs)

    final_ranks = np.empty(final_w.shape[0], dtype=np.int64)
    final_crowd = np.zeros(final_w.shape[0], dtype=np.float64)
    for r_idx, front in enumerate(final_fronts):
        f_arr = np.asarray(front, dtype=int)
        final_ranks[f_arr] = r_idx
        final_crowd[f_arr] = crowding_distance(final_objs[f_arr])

    # Extract Rank-0 Pareto front and sort deterministically by (-net_sharpe, tail_risk_score, turnover, -enb)
    front0_indices = sorted(
        final_fronts[0],
        key=lambda i: (
            -float(final_metrics["net_sharpe"][i]),
            float(final_metrics["tail_risk_score"][i]),
            float(final_metrics["turnover_drag_bp"][i]),
            -float(final_metrics["enb"][i]),
            i,
        ),
    )

    prelim_front: List[PortfolioCandidate] = [
        _make_candidate(
            final_w[i],
            final_metrics,
            i,
            specs,
            pareto_rank=0,
            crowd_val=float(final_crowd[i]),
        )
        for i in front0_indices
    ]

    # Compute exact Utopia/Nadir bounds and unweighted Euclidean Utopia distance for every frontier point
    normed, j_min, j_max = _normalized_min_matrix(prelim_front)
    utopia_dists = np.sqrt(np.sum(normed * normed, axis=1))
    knee_idx = min(
        range(len(prelim_front)),
        key=lambda i: (
            round(float(utopia_dists[i]), 12),
            -float(prelim_front[i].net_sharpe),
            float(prelim_front[i].tail_risk_score),
            i,
        ),
    )
    max_sharpe_idx = max(
        range(len(prelim_front)),
        key=lambda i: (
            float(prelim_front[i].net_sharpe),
            -float(prelim_front[i].tail_risk_score),
            float(prelim_front[i].enb),
            -i,
        ),
    )
    min_cvar_idx = min(
        range(len(prelim_front)),
        key=lambda i: (
            float(prelim_front[i].tail_cvar_99),
            float(prelim_front[i].tail_risk_score),
            -float(prelim_front[i].net_sharpe),
            i,
        ),
    )
    max_enb_idx = max(
        range(len(prelim_front)),
        key=lambda i: (
            float(prelim_front[i].enb),
            float(prelim_front[i].net_sharpe),
            -float(prelim_front[i].tail_risk_score),
            -i,
        ),
    )
    min_turn_idx = min(
        range(len(prelim_front)),
        key=lambda i: (
            float(prelim_front[i].turnover_drag_bp),
            -float(prelim_front[i].net_sharpe),
            float(prelim_front[i].tail_risk_score),
            i,
        ),
    )

    def _tag_for(pos: int) -> str:
        if pos == knee_idx:
            return "knee"
        if pos == max_sharpe_idx:
            return "max_sharpe"
        if pos == min_cvar_idx:
            return "min_cvar"
        if pos == max_enb_idx:
            return "max_enb"
        if pos == min_turn_idx:
            return "min_turnover"
        return "frontier"

    pareto_front = tuple(
        _make_candidate(
            final_w[front0_indices[pos]],
            final_metrics,
            front0_indices[pos],
            specs,
            pareto_rank=0,
            crowd_val=float(final_crowd[front0_indices[pos]]),
            utopia_dist=float(utopia_dists[pos]),
            tag=_tag_for(pos),
        )
        for pos in range(len(front0_indices))
    )

    population = tuple(
        _make_candidate(
            final_w[i],
            final_metrics,
            i,
            specs,
            pareto_rank=int(final_ranks[i]),
            crowd_val=float(final_crowd[i]),
            utopia_dist=0.0,
            tag="frontier" if int(final_ranks[i]) == 0 else f"rank_{int(final_ranks[i])}",
        )
        for i in range(final_w.shape[0])
    )

    knee_port = pareto_front[knee_idx]
    max_sharpe_port = pareto_front[max_sharpe_idx]
    min_cvar_port = pareto_front[min_cvar_idx]
    max_enb_port = pareto_front[max_enb_idx]
    min_turn_port = pareto_front[min_turn_idx]

    ew_benchmark = _make_candidate(
        ew_w,
        ew_metrics,
        0,
        specs,
        pareto_rank=-1,
        crowd_val=0.0,
        utopia_dist=0.0,
        tag="equal_weight",
    )

    # Regime-conditioned frontier selections
    regime_portfolios: Dict[str, PortfolioCandidate] = {}
    for reg_name, reg_w in REGIME_OBJECTIVE_WEIGHTS.items():
        r_idx, _ = _select_weighted_utopia(pareto_front, reg_w)
        regime_portfolios[reg_name] = pareto_front[r_idx]

    utopia_point = {
        "net_sharpe": float(-j_min[0]),
        "tail_risk_score": float(j_min[1]),
        "turnover_drag_bp": float(j_min[2]),
        "enb": float(-j_min[3]),
    }
    nadir_point = {
        "net_sharpe": float(-j_max[0]),
        "tail_risk_score": float(j_max[1]),
        "turnover_drag_bp": float(j_max[2]),
        "enb": float(-j_max[3]),
    }

    front_w_mat = np.array([c.weights_vector for c in pareto_front], dtype=np.float64)
    constraint_audit = _compute_constraint_audit(front_w_mat, ctx, cfg)

    terminal_payload = _sanitize_json(
        {
            "schema_version": "1.0",
            "engine": "apex_pareto_nsga2_v1",
            "seed": int(cfg.seed),
            "n_sleeves": n,
            "n_obs": int(ret_mat.shape[0]),
            "n_pareto": len(pareto_front),
            "population_size": int(cfg.population_size),
            "n_generations": int(cfg.n_generations),
            "axes": {
                "x": {"key": "tail_cvar_99", "label": "99% Tail CVaR (1-bar loss)", "direction": "minimize"},
                "y": {"key": "net_sharpe", "label": "Net Annualized Sharpe", "direction": "maximize"},
                "color": {"key": "enb", "label": "Meucci Effective Number of Bets (ENB)", "direction": "maximize"},
                "size": {"key": "turnover_drag_bp", "label": "Turnover Drag (bps/yr)", "direction": "minimize"},
                "aux_tail": {"key": "tail_risk_score", "label": "Tail CVaR + MaxDD Blend", "direction": "minimize"},
            },
            "utopia_point": utopia_point,
            "nadir_point": nadir_point,
            "constraint_audit": constraint_audit,
            "sleeve_metadata": [s.to_dict() for s in specs],
            "frontier_points": [
                {
                    "id": idx,
                    "tag": c.tag,
                    "net_sharpe": c.net_sharpe,
                    "tail_cvar_99": c.tail_cvar_99,
                    "max_drawdown": c.max_drawdown,
                    "tail_risk_score": c.tail_risk_score,
                    "turnover_drag_bp": c.turnover_drag_bp,
                    "borrow_drag_bp": c.borrow_drag_bp,
                    "enb": c.enb,
                    "net_cagr": c.net_cagr,
                    "annualized_vol": c.annualized_vol,
                    "gross_weight": c.gross_weight,
                    "utopia_distance": c.utopia_distance,
                    "crowding_distance": c.crowding_distance,
                    "is_boundary": c.is_boundary,
                    "weights": c.weights,
                }
                for idx, c in enumerate(pareto_front)
            ],
            "highlights": {
                "knee": knee_port.to_dict(),
                "max_sharpe": max_sharpe_port.to_dict(),
                "min_cvar": min_cvar_port.to_dict(),
                "max_enb": max_enb_port.to_dict(),
                "min_turnover": min_turn_port.to_dict(),
                "equal_weight_benchmark": ew_benchmark.to_dict(),
            },
            "regime_selections": {k: v.to_dict() for k, v in regime_portfolios.items()},
        }
    )

    return ParetoFrontierResult(
        pareto_front=pareto_front,
        population=population,
        knee_portfolio=knee_port,
        max_sharpe_portfolio=max_sharpe_port,
        min_cvar_portfolio=min_cvar_port,
        max_enb_portfolio=max_enb_port,
        min_turnover_portfolio=min_turn_port,
        equal_weight_benchmark=ew_benchmark,
        regime_portfolios=regime_portfolios,
        sleeve_names=tuple(s.name for s in specs),
        sleeve_specs=specs,
        utopia_point=utopia_point,
        nadir_point=nadir_point,
        config=cfg,
        n_obs=int(ret_mat.shape[0]),
        shrinkage_intensity=float(shrinkage),
        constraint_audit=constraint_audit,
        terminal_payload=terminal_payload,
    )


# ---------------------------------------------------------------------------
# 9. Strictly Causal Expanding / Rolling Walk-Forward Evaluation
# ---------------------------------------------------------------------------


def _parse_walkforward_returns(
    returns_df: Any,
    specs: Tuple[SleeveSpec, ...],
) -> Tuple[np.ndarray, List[str]]:
    """Duck-type pandas DataFrame, mapping of series, or 2D array into (T, N) matrix and labels."""
    n = len(specs)
    names = [s.name for s in specs]

    if hasattr(returns_df, "columns") and hasattr(returns_df, "to_numpy"):
        cols = [str(c) for c in returns_df.columns]
        if all(name in cols for name in names):
            col_indices = [cols.index(name) for name in names]
            raw_mat = np.asarray(returns_df.to_numpy(), dtype=np.float64)[:, col_indices]
        elif len(cols) == n:
            raw_mat = np.asarray(returns_df.to_numpy(), dtype=np.float64)
        else:
            raise ValueError(
                f"returns_df columns {cols!r} do not match sleeve_specs names {names!r}"
            )
        mat = _as_finite_2d(raw_mat, "returns_df", min_rows=2, min_cols=n)
        if hasattr(returns_df, "index"):
            labels = [str(idx) for idx in returns_df.index]
        else:
            labels = [str(i) for i in range(mat.shape[0])]
        return mat, labels

    if isinstance(returns_df, Mapping):
        if not all(name in returns_df for name in names):
            missing = [name for name in names if name not in returns_df]
            raise ValueError(f"returns_df mapping missing sleeve(s): {missing!r}")
        cols_list = [_as_finite_1d(returns_df[name], f"returns_df[{name!r}]", min_len=2) for name in names]
        lengths = {c.shape[0] for c in cols_list}
        if len(lengths) != 1:
            raise ValueError(f"All sleeve return series must share identical length, got {sorted(lengths)}")
        mat = np.column_stack(cols_list)
        return mat, [str(i) for i in range(mat.shape[0])]

    mat = _as_finite_2d(returns_df, "returns_df", min_rows=2, min_cols=n)
    if mat.shape[1] != n:
        raise ValueError(f"returns_df columns ({mat.shape[1]}) must match sleeve_specs ({n})")
    return mat, [str(i) for i in range(mat.shape[0])]


def _classify_causal_regime(hist: np.ndarray) -> str:
    """Strictly causal 3-state market regime classifier using ONLY hist = R[start : t + 1]."""
    ew_r = np.mean(hist, axis=1)
    n_h = ew_r.shape[0]
    short_len = min(21, n_h)
    recent = ew_r[-short_len:]
    vol_short = float(np.std(recent, ddof=1)) if short_len >= 2 else 0.0
    vol_base = float(np.std(ew_r, ddof=1)) if n_h >= 2 else 0.0

    eq = np.cumprod(np.maximum(1.0 + ew_r, 0.0))
    peak = float(np.max(eq)) if eq.size > 0 else 1.0
    cur_dd = 1.0 - (float(eq[-1]) / max(peak, 1e-18))

    if (vol_base > 1e-12 and vol_short >= 1.50 * vol_base) or cur_dd >= 0.08:
        return REGIME_STRESS_DEFENSIVE

    if vol_short > 1e-12:
        trend_t = (float(np.mean(recent)) / vol_short) * math.sqrt(float(short_len))
        if abs(trend_t) >= 1.25:
            return REGIME_TRENDING

    return REGIME_CALM_CARRY


def _pick_from_frontier(
    res: ParetoFrontierResult,
    selector: str,
    hist: np.ndarray,
) -> Tuple[PortfolioCandidate, str]:
    sel = str(selector).strip().lower()
    if sel == "knee":
        return res.knee_portfolio, "knee"
    if sel == "max_sharpe":
        return res.max_sharpe_portfolio, "max_sharpe"
    if sel == "min_cvar":
        return res.min_cvar_portfolio, "min_cvar"
    if sel == "max_enb":
        return res.max_enb_portfolio, "max_enb"
    if sel == "min_turnover":
        return res.min_turnover_portfolio, "min_turnover"
    if sel == "regime_adaptive":
        regime = _classify_causal_regime(hist)
        return res.regime_portfolios[regime], regime
    reg_upper = str(selector).strip().upper()
    if reg_upper in res.regime_portfolios:
        return res.regime_portfolios[reg_upper], reg_upper
    raise ValueError(
        f"Unsupported selector {selector!r}; expected 'knee', 'max_sharpe', 'min_cvar', "
        f"'max_enb', 'min_turnover', 'regime_adaptive', or one of {sorted(REGIME_OBJECTIVE_WEIGHTS)}"
    )


def _summarize_oos_track(
    oos_returns: np.ndarray,
    active_mask: np.ndarray,
    rebal_costs: np.ndarray,
    ongoing_drags: np.ndarray,
    enbs: List[float],
    *,
    periods_per_year: int,
    cvar_alpha: float,
    risk_free_rate_annual: float,
) -> Dict[str, Any]:
    """Compute realized out-of-sample summary statistics over active bars."""
    r_act = oos_returns[active_mask]
    n_act = int(r_act.shape[0])
    ann_f = float(periods_per_year)
    if n_act < 2:
        return {
            "n_active_bars": n_act,
            "net_sharpe": 0.0,
            "net_cagr": 0.0,
            "annualized_vol": 0.0,
            "tail_cvar_99": 0.0,
            "max_drawdown": 0.0,
            "realized_turnover_drag_bp": 0.0,
            "mean_enb": float(np.mean(enbs)) if enbs else 0.0,
            "total_return": 0.0,
        }

    mean_r = float(np.mean(r_act))
    std_r = float(np.std(r_act, ddof=1))
    rf_p = float(risk_free_rate_annual) / ann_f
    sharpe = ((mean_r - rf_p) / std_r) * math.sqrt(ann_f) if std_r > 1e-12 else 0.0
    cvar99 = _acerbi_tasche_cvar_1d(-r_act, cvar_alpha)

    factors = 1.0 + r_act
    bankrupt = bool(np.any(factors <= 0.0))
    eq_body = np.cumprod(np.maximum(factors, 0.0))
    eq_full = np.concatenate([[1.0], eq_body])
    peak = np.maximum.accumulate(eq_full)
    max_dd = float(np.clip(np.max(1.0 - eq_full / np.maximum(peak, 1e-18)), 0.0, 1.0))

    end_eq = float(eq_body[-1])
    if bankrupt or end_eq <= 0.0:
        cagr = -1.0
        tot_ret = -1.0
    else:
        cagr = math.expm1(min(20.0, max(-700.0, math.log(end_eq) * (ann_f / float(n_act)))))
        tot_ret = end_eq - 1.0

    total_turn_cost_frac = float(np.sum(rebal_costs[active_mask]) + np.sum(ongoing_drags[active_mask]))
    realized_turn_bp = (total_turn_cost_frac / float(n_act)) * ann_f * 1e4

    return {
        "n_active_bars": n_act,
        "net_sharpe": float(sharpe),
        "net_cagr": float(cagr),
        "annualized_vol": float(std_r * math.sqrt(ann_f)),
        "tail_cvar_99": float(cvar99),
        "max_drawdown": max_dd,
        "realized_turnover_drag_bp": float(realized_turn_bp),
        "mean_enb": float(np.mean(enbs)) if enbs else 0.0,
        "total_return": float(tot_ret),
    }


def simulate_pareto_walkforward_causal(
    returns_df: Any,
    sleeve_specs: Sequence[SleeveSpec],
    rebalance_every: int = 21,
    *,
    min_train_bars: int = 90,
    rolling_window: Optional[int] = None,
    selector: str = "knee",
    config: Optional[ParetoConfig] = None,
    compare_benchmarks: bool = True,
) -> Dict[str, Any]:
    """Strictly causal expanding/rolling walk-forward Pareto allocation simulation.

    Causality contract (GROUND_TRUTH.md §0.6 / §6.5):
      - Every rebalance decision made at the close of bar t uses EXCLUSIVELY returns[start : t + 1].
      - Seed at bar t is `config.seed + t` (independent of total horizon T).
      - Target weights decided at close of bar t execute on bar t + 1 (lagged `shift(1)`).
      - Modifying ANY future bars > t0 leaves weights_history[:t0 + 1], oos_returns[:t0 + 1],
        equity_curve[:t0 + 1], benchmarks[:t0 + 1], and rebalance decisions <= t0 bit-for-bit identical.
    """
    specs = _validate_sleeve_specs(sleeve_specs)
    cfg = ParetoConfig() if config is None else config
    if isinstance(rebalance_every, bool) or int(rebalance_every) < 1:
        raise ValueError(f"rebalance_every must be an integer >= 1, got {rebalance_every!r}")
    if isinstance(min_train_bars, bool) or int(min_train_bars) < 2:
        raise ValueError(f"min_train_bars must be an integer >= 2, got {min_train_bars!r}")
    if rolling_window is not None and (isinstance(rolling_window, bool) or int(rolling_window) < 2):
        raise ValueError(f"rolling_window must be None or an integer >= 2, got {rolling_window!r}")

    ret_mat, index_labels = _parse_walkforward_returns(returns_df, specs)
    t_total, n = ret_mat.shape
    rebal_step = int(rebalance_every)
    train_min = int(min_train_bars)
    if t_total <= train_min:
        raise ValueError(
            f"returns_df length ({t_total}) must exceed min_train_bars ({train_min}) for OOS evaluation"
        )

    ann_f = float(cfg.periods_per_year)
    intrinsic_period_vec = np.array(
        [(s.intrinsic_turnover_drag_bp * 1e-4) / ann_f for s in specs], dtype=np.float64
    )
    borrow_period_vec = np.array(
        [(float(s.borrow_funding_annual_bp) * 1e-4) / ann_f for s in specs], dtype=np.float64
    )
    rebal_cost_frac_vec = np.array([s.effective_rebalance_cost_bp * 1e-4 for s in specs], dtype=np.float64)

    # Track primary selected portfolio + matched causal benchmarks
    track_names = ["selected", "equal_weight", "max_sharpe", "min_cvar", "max_enb"] if compare_benchmarks else ["selected"]
    weights_hist: Dict[str, np.ndarray] = {k: np.zeros((t_total, n), dtype=np.float64) for k in track_names}
    oos_rets: Dict[str, np.ndarray] = {k: np.zeros(t_total, dtype=np.float64) for k in track_names}
    rebal_costs: Dict[str, np.ndarray] = {k: np.zeros(t_total, dtype=np.float64) for k in track_names}
    ongoing_turn_drags: Dict[str, np.ndarray] = {k: np.zeros(t_total, dtype=np.float64) for k in track_names}
    track_enbs: Dict[str, List[float]] = {k: [] for k in track_names}
    current_w: Dict[str, Optional[np.ndarray]] = {k: None for k in track_names}

    rebalance_records: List[Dict[str, Any]] = []
    next_rebal_close = train_min - 1
    active_mask = np.zeros(t_total, dtype=bool)

    for t in range(t_total):
        # 1. Realize bar t PnL using weights already decided at close <= t - 1
        if t >= train_min:
            active_mask[t] = True
            for k in track_names:
                w_now = weights_hist[k][t]
                w_prev_bar = weights_hist[k][t - 1]
                gross_r = float(ret_mat[t] @ w_now)
                turn_drag = float(w_now @ intrinsic_period_vec)
                borrow_drag = float(w_now @ borrow_period_vec)
                rb_cost = float(np.abs(w_now - w_prev_bar) @ rebal_cost_frac_vec)
                oos_rets[k][t] = gross_r - turn_drag - borrow_drag - rb_cost
                rebal_costs[k][t] = rb_cost
                ongoing_turn_drags[k][t] = turn_drag

        # 2. If bar t is a scheduled rebalance close (and bar t + 1 exists), fit strictly on [start : t + 1]
        if t == next_rebal_close and (t + 1) < t_total:
            start = 0 if rolling_window is None else max(0, t + 1 - int(rolling_window))
            hist = ret_mat[start : t + 1]

            step_cfg = ParetoConfig(
                population_size=cfg.population_size,
                n_generations=cfg.n_generations,
                seed=int(cfg.seed) + t,
                max_gross_weight=cfg.max_gross_weight,
                min_gross_weight=cfg.min_gross_weight,
                target_gross_weight=cfg.target_gross_weight,
                max_sleeve_weight=cfg.max_sleeve_weight,
                category_caps=dict(cfg.category_caps),
                venue_caps=dict(cfg.venue_caps),
                periods_per_year=cfg.periods_per_year,
                cvar_alpha=cfg.cvar_alpha,
                cvar_blend_weight=cfg.cvar_blend_weight,
                cvar_horizon_days=cfg.cvar_horizon_days,
                rebalance_period_days=rebal_step,
                risk_free_rate_annual=cfg.risk_free_rate_annual,
                use_ledoit_wolf=cfg.use_ledoit_wolf,
                crossover_prob=cfg.crossover_prob,
                sbx_eta=cfg.sbx_eta,
                mutation_prob=cfg.mutation_prob,
                mutation_eta=cfg.mutation_eta,
            )

            res = optimize_pareto_frontier(
                hist,
                specs,
                config=step_cfg,
                prev_weights=current_w["selected"],
            )
            sel_cand, sel_label = _pick_from_frontier(res, selector, hist)

            chosen_map: Dict[str, PortfolioCandidate] = {"selected": sel_cand}
            if compare_benchmarks:
                chosen_map["equal_weight"] = res.equal_weight_benchmark
                chosen_map["max_sharpe"] = res.max_sharpe_portfolio
                chosen_map["min_cvar"] = res.min_cvar_portfolio
                chosen_map["max_enb"] = res.max_enb_portfolio

            next_end = min(t_total, t + 1 + rebal_step)
            for k, cand in chosen_map.items():
                w_vec = np.asarray(cand.weights_vector, dtype=np.float64)
                current_w[k] = w_vec
                weights_hist[k][t + 1 : next_end] = w_vec
                track_enbs[k].append(float(cand.enb))

            rebalance_records.append(
                {
                    "decision_index": t,
                    "decision_label": index_labels[t],
                    "effective_start_index": t + 1,
                    "train_start_index": start,
                    "train_obs": int(hist.shape[0]),
                    "n_pareto": len(res.pareto_front),
                    "selector_label": sel_label,
                    "selected_weights": sel_cand.weights,
                    "in_sample_net_sharpe": sel_cand.net_sharpe,
                    "in_sample_tail_cvar_99": sel_cand.tail_cvar_99,
                    "in_sample_enb": sel_cand.enb,
                }
            )
            next_rebal_close += rebal_step

    equity_curves: Dict[str, np.ndarray] = {}
    summaries: Dict[str, Dict[str, Any]] = {}
    for k in track_names:
        equity_curves[k] = np.cumprod(np.maximum(1.0 + oos_rets[k], 0.0))
        summaries[k] = _summarize_oos_track(
            oos_rets[k],
            active_mask,
            rebal_costs[k],
            ongoing_turn_drags[k],
            track_enbs[k],
            periods_per_year=cfg.periods_per_year,
            cvar_alpha=cfg.cvar_alpha,
            risk_free_rate_annual=cfg.risk_free_rate_annual,
        )

    out: Dict[str, Any] = {
        "schema_version": "1.0",
        "selector": str(selector),
        "rebalance_every": rebal_step,
        "min_train_bars": train_min,
        "rolling_window": None if rolling_window is None else int(rolling_window),
        "n_obs": t_total,
        "n_active_oos_bars": int(np.sum(active_mask)),
        "n_rebalances": len(rebalance_records),
        "sleeve_names": [s.name for s in specs],
        "index_labels": index_labels,
        "weights_history": weights_hist["selected"].tolist(),
        "oos_returns": oos_rets["selected"].tolist(),
        "equity_curve": equity_curves["selected"].tolist(),
        "summary": summaries["selected"],
        "rebalances": rebalance_records,
    }
    if compare_benchmarks:
        out["benchmarks"] = {
            k: {
                "summary": summaries[k],
                "oos_returns": oos_rets[k].tolist(),
                "equity_curve": equity_curves[k].tolist(),
                "weights_history": weights_hist[k].tolist(),
            }
            for k in ("equal_weight", "max_sharpe", "min_cvar", "max_enb")
        }
        out["comparison_vs_benchmarks"] = {
            "sharpe_vs_equal_weight": summaries["selected"]["net_sharpe"] - summaries["equal_weight"]["net_sharpe"],
            "cvar_reduction_vs_max_sharpe": summaries["max_sharpe"]["tail_cvar_99"] - summaries["selected"]["tail_cvar_99"],
            "max_dd_reduction_vs_max_sharpe": summaries["max_sharpe"]["max_drawdown"] - summaries["selected"]["max_drawdown"],
            "enb_gain_vs_max_sharpe": summaries["selected"]["mean_enb"] - summaries["max_sharpe"]["mean_enb"],
        }
    return _sanitize_json(out)


__all__ = [
    "ANNUALIZATION_DAYS",
    "DEFAULT_CVAR_ALPHA",
    "DEFAULT_CVAR_BLEND_WEIGHT",
    "DEFAULT_CVAR_HORIZON_DAYS",
    "MAX_CROWDING_DISTANCE",
    "REGIME_CALM_CARRY",
    "REGIME_TRENDING",
    "REGIME_STRESS_DEFENSIVE",
    "REGIME_OBJECTIVE_WEIGHTS",
    "SleeveSpec",
    "ParetoConfig",
    "PortfolioCandidate",
    "ParetoFrontierResult",
    "compute_meucci_enb",
    "compute_meucci_risk_contributions",
    "project_feasible_weights",
    "evaluate_portfolio_objectives",
    "fast_non_dominated_sort",
    "crowding_distance",
    "select_knee_portfolio",
    "select_regime_portfolio",
    "optimize_pareto_frontier",
    "simulate_pareto_walkforward_causal",
]
