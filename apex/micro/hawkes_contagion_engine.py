"""Multivariate Exponential Hawkes Self-Exciting Order-Flow & Flash-Crash Contagion Engine.

Diamond #13 — strictly offline, deterministic, pure stdlib + numpy/scipy module with
zero network, disk, signing, or wall-clock I/O.

Why this module exists:
Bar-level volatility reacts only after a liquidity cascade has already hit passive quotes.
Modeling multi-venue order flow and liquidations as a multivariate self- and cross-exciting
Hawkes point process yields:
  1. An exact O(N) causal intensity trajectory lambda(t_k^-) (strictly < t_k, zero lookahead).
  2. Exact O(N) closed-form log-likelihood + analytical gradient MLE via L-BFGS-B under
     strict positivity and stationarity constraints.
  3. The branching matrix Gamma_ij = alpha_ij / beta_ij and Perron-Frobenius spectral
     radius rho(Gamma) measuring endogeneity / flash-crash criticality:
       - rho < 0.50:        CALM_EXOGENOUS      (1.0x spread, NORMAL_QUOTING)
       - 0.50 <= rho < 0.80: ELEVATED_CLUSTERING (1.0x..3.0x spread, WIDEN_SPREADS)
       - rho >= 0.80:       CRITICAL_CONTAGION  (3.0x cap, PULL_QUOTES on toxic side)
  4. Cross-venue spillover attribution (instantaneous & Neumann-series steady state) and
     a strictly causal post-cascade peak-decay contrarian fade readiness detector.

Mathematical specification: docs/pending/HAWKES_CONTAGION_SPEC.md
Governing rules: docs/GROUND_TRUTH.md (§0, §5, §6).
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Sequence

import numpy as np
from scipy.optimize import minimize

REGIME_CALM = "CALM_EXOGENOUS"
REGIME_ELEVATED = "ELEVATED_CLUSTERING"
REGIME_CRITICAL = "CRITICAL_CONTAGION"

ACTION_NORMAL = "NORMAL_QUOTING"
ACTION_WIDEN = "WIDEN_SPREADS"
ACTION_PULL = "PULL_QUOTES"

_EPS = 1e-12
_LOG_ZERO_FLOOR = 1e-300


def _check_finite_float(value: float, name: str) -> float:
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return fval


def _clean_matrix(mat: np.ndarray, name: str) -> tuple[tuple[float, ...], ...]:
    arr = np.asarray(mat, dtype=np.float64)
    if arr.ndim != 2 or arr.shape[0] != arr.shape[1]:
        raise ValueError(f"{name} must be a square 2D matrix, got shape {arr.shape}")
    if not np.all(np.isfinite(arr)):
        raise ValueError(f"{name} contains non-finite entries")
    return tuple(tuple(float(v) for v in row) for row in arr)


def _matrix_to_lists(mat: tuple[tuple[float, ...], ...]) -> list[list[float]]:
    return [[_check_finite_float(v, "matrix_entry") for v in row] for row in mat]


@dataclass(frozen=True)
class PointEvent:
    """Single point-process arrival in a single monotonic clock domain.

    Attributes:
        ts: Event timestamp in seconds (must be finite; streams must be non-decreasing).
        dim: Dimension index in {0, ..., M - 1}.
        mark: Positive finite weight (1.0 for standard unmarked Hawkes).
        venue: Optional venue tag (e.g. "binance", "hyperliquid", "intafaced").
        side: Optional flow direction/kind tag (e.g. "buy", "sell", "liquidation").
        ts_clock: Clock domain identifier (GROUND_TRUTH.md §0.2 — never mix domains).
    """

    ts: float
    dim: int
    mark: float = 1.0
    venue: str = ""
    side: str = ""
    ts_clock: str = "exch"

    def __post_init__(self) -> None:
        ts_val = _check_finite_float(self.ts, "ts")
        if isinstance(self.dim, bool) or not isinstance(self.dim, (int, np.integer)):
            raise ValueError(f"dim must be an integer, got {self.dim!r}")
        dim_val = int(self.dim)
        if dim_val < 0:
            raise ValueError(f"dim must be >= 0, got {dim_val}")
        mark_val = _check_finite_float(self.mark, "mark")
        if mark_val <= 0.0:
            raise ValueError(f"mark must be > 0, got {mark_val}")
        if not isinstance(self.ts_clock, str) or not self.ts_clock:
            raise ValueError("ts_clock must be a non-empty string")
        object.__setattr__(self, "ts", ts_val)
        object.__setattr__(self, "dim", dim_val)
        object.__setattr__(self, "mark", mark_val)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": _check_finite_float(self.ts, "ts"),
            "dim": int(self.dim),
            "mark": _check_finite_float(self.mark, "mark"),
            "venue": str(self.venue),
            "side": str(self.side),
            "ts_clock": str(self.ts_clock),
        }


@dataclass(frozen=True)
class HawkesParams:
    """Parameters (mu, A, B) of an M-dimensional exponential Hawkes process.

    lambda_i(t^-) = mu_i + sum_{j=1}^M sum_{t_k^j < t} alpha_{ij} * exp(-beta_{ij} * (t - t_k^j)).
    """

    mu: tuple[float, ...]
    alpha: tuple[tuple[float, ...], ...]
    beta: tuple[tuple[float, ...], ...]
    dim_names: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        mu_arr = np.asarray(self.mu, dtype=np.float64)
        alpha_arr = np.asarray(self.alpha, dtype=np.float64)
        beta_arr = np.asarray(self.beta, dtype=np.float64)
        if mu_arr.ndim != 1 or mu_arr.size < 1:
            raise ValueError("mu must be a non-empty 1D sequence")
        m = int(mu_arr.size)
        if alpha_arr.shape != (m, m):
            raise ValueError(f"alpha must have shape ({m}, {m}), got {alpha_arr.shape}")
        if beta_arr.shape != (m, m):
            raise ValueError(f"beta must have shape ({m}, {m}), got {beta_arr.shape}")
        if not (np.all(np.isfinite(mu_arr)) and np.all(np.isfinite(alpha_arr)) and np.all(np.isfinite(beta_arr))):
            raise ValueError("HawkesParams must contain only finite values")
        if np.any(mu_arr <= 0.0):
            raise ValueError("all baseline intensities mu_i must be strictly > 0")
        if np.any(alpha_arr < 0.0):
            raise ValueError("all excitation entries alpha_ij must be >= 0")
        if np.any(beta_arr <= 0.0):
            raise ValueError("all decay rates beta_ij must be strictly > 0")

        names = tuple(str(x) for x in self.dim_names) if self.dim_names else tuple(f"dim_{i}" for i in range(m))
        if len(names) != m:
            raise ValueError(f"dim_names length {len(names)} != n_dims {m}")

        object.__setattr__(self, "mu", tuple(float(v) for v in mu_arr))
        object.__setattr__(self, "alpha", _clean_matrix(alpha_arr, "alpha"))
        object.__setattr__(self, "beta", _clean_matrix(beta_arr, "beta"))
        object.__setattr__(self, "dim_names", names)

    @property
    def n_dims(self) -> int:
        return len(self.mu)

    def mu_array(self) -> np.ndarray:
        return np.asarray(self.mu, dtype=np.float64)

    def alpha_array(self) -> np.ndarray:
        return np.asarray(self.alpha, dtype=np.float64)

    def beta_array(self) -> np.ndarray:
        return np.asarray(self.beta, dtype=np.float64)

    def branching_matrix(self) -> np.ndarray:
        """Return branching matrix Gamma_ij = alpha_ij / beta_ij."""
        return compute_branching_matrix(self.alpha_array(), self.beta_array())

    def spectral_radius(self) -> float:
        """Return Perron-Frobenius spectral radius rho(Gamma)."""
        return compute_spectral_radius(self.branching_matrix())

    def is_stationary(self) -> bool:
        """Return True iff rho(Gamma) < 1."""
        return self.spectral_radius() < 1.0

    def stationary_intensities(self) -> tuple[float, ...] | None:
        """Return stationary mean intensity vector (I - Gamma)^{-1} mu if rho(Gamma) < 1."""
        gamma = self.branching_matrix()
        if compute_spectral_radius(gamma) >= 1.0 - 1e-12:
            return None
        eye = np.eye(self.n_dims, dtype=np.float64)
        mean_lam = np.linalg.solve(eye - gamma, self.mu_array())
        if not np.all(np.isfinite(mean_lam)) or np.any(mean_lam <= 0.0):
            return None
        return tuple(float(v) for v in mean_lam)

    def to_dict(self) -> dict[str, Any]:
        gamma = self.branching_matrix()
        rho = compute_spectral_radius(gamma)
        stat_lam = self.stationary_intensities()
        return {
            "n_dims": self.n_dims,
            "dim_names": list(self.dim_names),
            "mu": [_check_finite_float(v, "mu") for v in self.mu],
            "alpha": _matrix_to_lists(self.alpha),
            "beta": _matrix_to_lists(self.beta),
            "branching_matrix": [[_check_finite_float(v, "gamma") for v in row] for row in gamma],
            "spectral_radius": _check_finite_float(rho, "spectral_radius"),
            "is_stationary": bool(rho < 1.0),
            "stationary_intensities": None if stat_lam is None else [_check_finite_float(v, "stat_lam") for v in stat_lam],
        }


@dataclass(frozen=True)
class HawkesFitResult:
    """Output of exact recursive O(N) L-BFGS-B multivariate Hawkes MLE."""

    params: HawkesParams
    branching_matrix: tuple[tuple[float, ...], ...]
    spectral_radius: float
    log_likelihood: float
    converged: bool
    n_events: int
    n_iter: int
    window_duration_s: float
    stationarity_projected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "params": self.params.to_dict(),
            "branching_matrix": _matrix_to_lists(self.branching_matrix),
            "spectral_radius": _check_finite_float(self.spectral_radius, "spectral_radius"),
            "log_likelihood": _check_finite_float(self.log_likelihood, "log_likelihood"),
            "converged": bool(self.converged),
            "n_events": int(self.n_events),
            "n_iter": int(self.n_iter),
            "window_duration_s": _check_finite_float(self.window_duration_s, "window_duration_s"),
            "stationarity_projected": bool(self.stationarity_projected),
        }


@dataclass(frozen=True)
class HawkesContagionState:
    """Causal rolling contagion & Intafaced House MM risk state snapshot at timestamp ts."""

    ts: float
    window_start_ts: float
    window_s: float
    n_window_events: int
    regime: str
    spectral_radius: float
    intensities: tuple[float, ...]
    total_intensity: float
    exogenous_intensities: tuple[float, ...]
    endogenous_share: float
    directional_imbalance: float
    buy_intensity: float
    sell_intensity: float
    cross_venue_spillover: float
    cross_venue_spillover_eq: float
    mm_spread_multiplier: float
    mm_quote_action: str
    toxic_side: str
    post_cascade_fade_ready: bool
    fade_direction: str
    cascade_peak_intensity: float
    cascade_decay_ratio: float
    branching_matrix: tuple[tuple[float, ...], ...]
    params: HawkesParams

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": _check_finite_float(self.ts, "ts"),
            "window_start_ts": _check_finite_float(self.window_start_ts, "window_start_ts"),
            "window_s": _check_finite_float(self.window_s, "window_s"),
            "n_window_events": int(self.n_window_events),
            "regime": str(self.regime),
            "spectral_radius": _check_finite_float(self.spectral_radius, "spectral_radius"),
            "intensities": [_check_finite_float(v, "intensity") for v in self.intensities],
            "total_intensity": _check_finite_float(self.total_intensity, "total_intensity"),
            "exogenous_intensities": [_check_finite_float(v, "mu") for v in self.exogenous_intensities],
            "endogenous_share": _check_finite_float(self.endogenous_share, "endogenous_share"),
            "directional_imbalance": _check_finite_float(self.directional_imbalance, "directional_imbalance"),
            "buy_intensity": _check_finite_float(self.buy_intensity, "buy_intensity"),
            "sell_intensity": _check_finite_float(self.sell_intensity, "sell_intensity"),
            "cross_venue_spillover": _check_finite_float(self.cross_venue_spillover, "cross_venue_spillover"),
            "cross_venue_spillover_eq": _check_finite_float(self.cross_venue_spillover_eq, "cross_venue_spillover_eq"),
            "mm_spread_multiplier": _check_finite_float(self.mm_spread_multiplier, "mm_spread_multiplier"),
            "mm_quote_action": str(self.mm_quote_action),
            "toxic_side": str(self.toxic_side),
            "post_cascade_fade_ready": bool(self.post_cascade_fade_ready),
            "fade_direction": str(self.fade_direction),
            "cascade_peak_intensity": _check_finite_float(self.cascade_peak_intensity, "cascade_peak_intensity"),
            "cascade_decay_ratio": _check_finite_float(self.cascade_decay_ratio, "cascade_decay_ratio"),
            "branching_matrix": _matrix_to_lists(self.branching_matrix),
            "params": self.params.to_dict(),
        }


@dataclass(frozen=True)
class ContagionRegimeAlert:
    """Actionable regime-transition, critical quote-pull, or post-cascade fade alert."""

    ts: float
    alert_type: str
    regime: str
    prev_regime: str
    spectral_radius: float
    mm_spread_multiplier: float
    mm_quote_action: str
    toxic_side: str
    directional_imbalance: float
    cross_venue_spillover: float
    post_cascade_fade_ready: bool
    fade_direction: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": _check_finite_float(self.ts, "ts"),
            "alert_type": str(self.alert_type),
            "regime": str(self.regime),
            "prev_regime": str(self.prev_regime),
            "spectral_radius": _check_finite_float(self.spectral_radius, "spectral_radius"),
            "mm_spread_multiplier": _check_finite_float(self.mm_spread_multiplier, "mm_spread_multiplier"),
            "mm_quote_action": str(self.mm_quote_action),
            "toxic_side": str(self.toxic_side),
            "directional_imbalance": _check_finite_float(self.directional_imbalance, "directional_imbalance"),
            "cross_venue_spillover": _check_finite_float(self.cross_venue_spillover, "cross_venue_spillover"),
            "post_cascade_fade_ready": bool(self.post_cascade_fade_ready),
            "fade_direction": str(self.fade_direction),
            "message": str(self.message),
        }


# ---------------------------------------------------------------------------
# Validation & Linear-Algebra Helpers
# ---------------------------------------------------------------------------


def validate_events(events: Sequence[PointEvent], n_dims: int | None = None) -> tuple[PointEvent, ...]:
    """Validate event stream ordering, dimension bounds, finiteness, and single clock domain."""
    ev_tuple = tuple(events)
    if not ev_tuple:
        return ev_tuple
    if n_dims is not None and n_dims < 1:
        raise ValueError(f"n_dims must be >= 1, got {n_dims}")

    clock = ev_tuple[0].ts_clock
    prev_ts = -math.inf
    for idx, ev in enumerate(ev_tuple):
        if not isinstance(ev, PointEvent):
            raise TypeError(f"event[{idx}] must be PointEvent, got {type(ev).__name__}")
        if ev.ts_clock != clock:
            raise ValueError(
                f"mixed clock domains in event stream ({clock!r} vs {ev.ts_clock!r} at index {idx}): "
                "all events must share one ts_clock domain (GROUND_TRUTH.md §0.2)"
            )
        if ev.ts < prev_ts:
            raise ValueError(
                f"events must be sorted in non-decreasing timestamp order "
                f"(event[{idx}].ts={ev.ts} < event[{idx - 1}].ts={prev_ts})"
            )
        if n_dims is not None and ev.dim >= n_dims:
            raise ValueError(f"event[{idx}].dim={ev.dim} out of range for n_dims={n_dims}")
        prev_ts = ev.ts
    return ev_tuple


def compute_branching_matrix(alpha: np.ndarray | Sequence[Sequence[float]], beta: np.ndarray | Sequence[Sequence[float]]) -> np.ndarray:
    """Compute exact branching matrix Gamma_ij = alpha_ij / beta_ij."""
    a = np.asarray(alpha, dtype=np.float64)
    b = np.asarray(beta, dtype=np.float64)
    if a.ndim != 2 or b.ndim != 2 or a.shape != b.shape or a.shape[0] != a.shape[1]:
        raise ValueError(f"alpha {a.shape} and beta {b.shape} must be square matrices of identical shape")
    if np.any(a < 0.0) or np.any(b <= 0.0):
        raise ValueError("alpha must be >= 0 and beta must be > 0")
    return a / b


def compute_spectral_radius(branching_matrix: np.ndarray | Sequence[Sequence[float]]) -> float:
    """Compute Perron-Frobenius spectral radius rho(Gamma) = max_k |eig_k(Gamma)|."""
    g = np.asarray(branching_matrix, dtype=np.float64)
    if g.size == 0:
        return 0.0
    if g.ndim != 2 or g.shape[0] != g.shape[1]:
        raise ValueError(f"branching_matrix must be square, got shape {g.shape}")
    if not np.all(np.isfinite(g)):
        raise ValueError("branching_matrix contains non-finite values")
    if float(np.max(np.abs(g))) == 0.0:
        return 0.0
    eigvals = np.linalg.eigvals(g)
    rho = float(np.max(np.abs(eigvals)))
    return _check_finite_float(rho, "spectral_radius")


def _perron_sensitivity(gamma: np.ndarray) -> tuple[float, np.ndarray]:
    """Return (rho(Gamma), d rho / d Gamma) for a non-negative square matrix Gamma."""
    m = gamma.shape[0]
    rho = compute_spectral_radius(gamma)
    if m == 1:
        return rho, np.ones((1, 1), dtype=np.float64)

    eigvals, right_vecs = np.linalg.eig(gamma)
    # Prefer the non-negative real Perron eigenvalue
    real_mask = np.abs(np.imag(eigvals)) < 1e-7
    if np.any(real_mask):
        real_indices = np.where(real_mask)[0]
        idx_r = int(real_indices[int(np.argmax(np.real(eigvals[real_indices])))])
    else:
        idx_r = int(np.argmax(np.abs(eigvals)))

    v = np.real(right_vecs[:, idx_r])
    if np.sum(v) < 0.0:
        v = -v

    eigvals_l, left_vecs = np.linalg.eig(gamma.T)
    idx_l = int(np.argmin(np.abs(eigvals_l - eigvals[idx_r])))
    u = np.real(left_vecs[:, idx_l])
    if np.sum(u) < 0.0:
        u = -u

    denom = float(np.dot(u, v))
    # Verify simple Perron eigenvalue & valid inner product; otherwise fall back to central FD
    sorted_mags = np.sort(np.abs(eigvals))[::-1]
    is_simple = m == 1 or (sorted_mags[0] - sorted_mags[1] > 1e-7)
    if is_simple and abs(denom) > 1e-10 and np.all(np.isfinite(u)) and np.all(np.isfinite(v)):
        grad = np.outer(u, v) / denom
        if np.all(np.isfinite(grad)):
            return rho, grad

    # Deterministic finite-difference fallback for reducible/degenerate matrices
    grad = np.zeros((m, m), dtype=np.float64)
    eps = 1e-6
    for i in range(m):
        for j in range(m):
            gp = gamma.copy()
            gp[i, j] += eps
            gm = gamma.copy()
            gm[i, j] = max(0.0, gm[i, j] - eps)
            step = gp[i, j] - gm[i, j]
            if step > 0.0:
                grad[i, j] = (compute_spectral_radius(gp) - compute_spectral_radius(gm)) / step
    return rho, grad


def classify_contagion_regime(
    spectral_radius: float,
    elevated_threshold: float = 0.50,
    critical_threshold: float = 0.80,
) -> str:
    """Classify endogeneity / criticality regime from Perron-Frobenius spectral radius."""
    rho = _check_finite_float(spectral_radius, "spectral_radius")
    if not (0.0 < elevated_threshold < critical_threshold <= 1.0):
        raise ValueError("thresholds must satisfy 0 < elevated_threshold < critical_threshold <= 1.0")
    if rho >= critical_threshold:
        return REGIME_CRITICAL
    if rho >= elevated_threshold:
        return REGIME_ELEVATED
    return REGIME_CALM


def compute_mm_defense(
    spectral_radius: float,
    directional_imbalance: float,
    elevated_threshold: float = 0.50,
    critical_threshold: float = 0.80,
    max_spread_multiplier: float = 3.0,
    imbalance_deadband: float = 0.15,
) -> tuple[float, str, str]:
    """Map (spectral_radius, directional_imbalance) to Intafaced House MM defense posture.

    Returns:
        (mm_spread_multiplier, mm_quote_action, toxic_side)
    """
    rho = _check_finite_float(spectral_radius, "spectral_radius")
    imb = _check_finite_float(directional_imbalance, "directional_imbalance")
    if max_spread_multiplier < 1.0 or not math.isfinite(max_spread_multiplier):
        raise ValueError("max_spread_multiplier must be finite and >= 1.0")

    regime = classify_contagion_regime(rho, elevated_threshold, critical_threshold)
    if regime == REGIME_CALM:
        return 1.0, ACTION_NORMAL, "none"
    if regime == REGIME_ELEVATED:
        frac = (rho - elevated_threshold) / (critical_threshold - elevated_threshold)
        mult = 1.0 + (max_spread_multiplier - 1.0) * max(0.0, min(1.0, frac))
        return float(mult), ACTION_WIDEN, "none"

    # CRITICAL_CONTAGION: cap spread multiplier finitely and pull toxic-side quotes
    if imb < -imbalance_deadband:
        toxic_side = "bid"
    elif imb > imbalance_deadband:
        toxic_side = "ask"
    else:
        toxic_side = "both"
    return float(max_spread_multiplier), ACTION_PULL, toxic_side


def compute_cross_venue_spillover(
    params: HawkesParams,
    source_dims: Sequence[int] | None = None,
    target_dims: Sequence[int] | None = None,
    instantaneous_r: np.ndarray | None = None,
) -> dict[str, Any]:
    """Compute exact cross-venue excitation matrices and spillover fractions.

    When source_dims and target_dims are supplied (e.g. source=(0,) for Binance trades,
    target=(1, 2) for Hyperliquid trades & liquidations), quantifies both:
      - instantaneous_spillover: share of target intensity at t^- driven by source_dims.
      - equilibrium_spillover: exact Neumann-series share of target activity whose root
        exogenous shock originated in source_dims (requires rho(Gamma) < 1).
    When omitted, computes total cross-dimension (off-diagonal) excitation share.
    """
    m = params.n_dims
    mu = params.mu_array()
    alpha = params.alpha_array()
    gamma = params.branching_matrix()
    rho = compute_spectral_radius(gamma)

    src = tuple(range(m)) if source_dims is None else tuple(int(d) for d in source_dims)
    tgt = tuple(range(m)) if target_dims is None else tuple(int(d) for d in target_dims)
    for d in src + tgt:
        if d < 0 or d >= m:
            raise ValueError(f"dimension index {d} out of range for n_dims={m}")

    off_diag_only = source_dims is None and target_dims is None

    # Steady-state Neumann-series attribution (stationary regime)
    direct_mat: list[list[float]] | None = None
    root_mat: list[list[float]] | None = None
    eq_spillover = 0.0
    if rho < 1.0 - 1e-12:
        eye = np.eye(m, dtype=np.float64)
        q_mat = np.linalg.inv(eye - gamma)
        mean_lam = q_mat @ mu
        if np.all(np.isfinite(mean_lam)) and np.all(mean_lam > 0.0):
            d_arr = (gamma * mean_lam[None, :]) / mean_lam[:, None]
            r_arr = (q_mat * mu[None, :]) / mean_lam[:, None]
            direct_mat = [[float(v) for v in row] for row in d_arr]
            root_mat = [[float(v) for v in row] for row in r_arr]

            denom_eq = float(sum(mean_lam[i] for i in tgt))
            if denom_eq > 0.0:
                num_eq = 0.0
                for i in tgt:
                    for j in src:
                        if (off_diag_only or i in src) and i == j:
                            continue
                        num_eq += float(q_mat[i, j] * mu[j])
                eq_spillover = float(max(0.0, min(1.0, num_eq / denom_eq)))

    # Instantaneous causal excitation decomposition C_ij(t^-) = alpha_ij * R_ij(t^-)
    inst_spillover = eq_spillover
    if instantaneous_r is not None:
        r_arr = np.asarray(instantaneous_r, dtype=np.float64)
        if r_arr.shape != (m, m):
            raise ValueError(f"instantaneous_r must have shape ({m}, {m}), got {r_arr.shape}")
        c_mat = alpha * r_arr
        lam = mu + np.sum(c_mat, axis=1)
        denom_inst = float(sum(lam[i] for i in tgt))
        if denom_inst > 0.0:
            num_inst = 0.0
            for i in tgt:
                for j in src:
                    if (off_diag_only or i in src) and i == j:
                        continue
                    num_inst += float(c_mat[i, j])
            inst_spillover = float(max(0.0, min(1.0, num_inst / denom_inst)))
        else:
            inst_spillover = 0.0

    return {
        "source_dims": list(src),
        "target_dims": list(tgt),
        "instantaneous_spillover": _check_finite_float(inst_spillover, "instantaneous_spillover"),
        "equilibrium_spillover": _check_finite_float(eq_spillover, "equilibrium_spillover"),
        "direct_spillover_matrix": direct_mat,
        "root_attribution_matrix": root_mat,
    }


# ---------------------------------------------------------------------------
# Deterministic Multivariate Ogata Thinning Simulator
# ---------------------------------------------------------------------------


def simulate_hawkes_ogata(
    params: HawkesParams,
    t_end: float,
    seed: int = 42,
    t_start: float = 0.0,
    max_events: int = 100_000,
    allow_supercritical: bool = False,
    dim_venues: Sequence[str] | None = None,
    dim_sides: Sequence[str] | None = None,
    ts_clock: str = "exch",
) -> list[PointEvent]:
    """Simulate a multivariate exponential Hawkes process via exact Ogata thinning.

    Strictly deterministic for a fixed seed (uses numpy.random.default_rng(seed)).
    """
    t0 = _check_finite_float(t_start, "t_start")
    t1 = _check_finite_float(t_end, "t_end")
    if t1 <= t0:
        raise ValueError(f"t_end ({t1}) must be strictly greater than t_start ({t0})")
    if max_events < 1:
        raise ValueError("max_events must be >= 1")
    if not allow_supercritical and not params.is_stationary():
        raise ValueError(
            f"HawkesParams is non-stationary (rho(Gamma)={params.spectral_radius():.4f} >= 1.0); "
            "pass allow_supercritical=True explicitly to simulate explosive cascades"
        )

    m = params.n_dims
    mu = params.mu_array()
    alpha = params.alpha_array()
    beta = params.beta_array()

    venues = tuple("" for _ in range(m)) if dim_venues is None else tuple(str(v) for v in dim_venues)
    sides = tuple("" for _ in range(m)) if dim_sides is None else tuple(str(s) for s in dim_sides)
    if len(venues) != m or len(sides) != m:
        raise ValueError(f"dim_venues and dim_sides must have length n_dims={m}")

    rng = np.random.default_rng(seed)
    events: list[PointEvent] = []
    r_state = np.zeros((m, m), dtype=np.float64)
    t_cur = t0

    while len(events) < max_events:
        # Since alpha_ij >= 0 and beta_ij > 0, total intensity is non-increasing between events
        lam_star = float(np.sum(mu) + np.sum(alpha * r_state))
        if lam_star <= 0.0:
            break
        dt = float(rng.exponential(1.0 / lam_star))
        t_cand = t_cur + dt
        if t_cand >= t1:
            break

        r_cand = r_state * np.exp(-beta * dt)
        lam_vec = mu + np.sum(alpha * r_cand, axis=1)
        lam_total = float(np.sum(lam_vec))

        u = float(rng.random()) * lam_star
        t_cur = t_cand
        r_state = r_cand

        if u <= lam_total:
            cdf = np.cumsum(lam_vec)
            dim = int(np.searchsorted(cdf, u, side="right"))
            if dim >= m:
                dim = m - 1
            events.append(
                PointEvent(
                    ts=t_cur,
                    dim=dim,
                    mark=1.0,
                    venue=venues[dim],
                    side=sides[dim],
                    ts_clock=ts_clock,
                )
            )
            r_state[:, dim] += 1.0

    return events


# ---------------------------------------------------------------------------
# Exact O(N) Causal Intensities & Exact Log-Likelihood (Recursive & Brute-Force)
# ---------------------------------------------------------------------------


def _compress_timestamps(
    events: tuple[PointEvent, ...],
    n_dims: int,
    use_marks: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, list[tuple[np.ndarray, np.ndarray]]]:
    """Compress ordered events into strictly increasing unique timestamps for O(N) tie-safe recursion.

    Returns:
        uniq_ts: shape (K,), strictly increasing unique timestamps
        dt: shape (K - 1,), strictly positive inter-timestamp gaps
        n_occ: shape (K, M), integer event counts per (unique_ts, dim)
        mark_sum: shape (K, M), excitation weight sums per (unique_ts, dim)
        dim_events: list of M tuples (ts_j, weights_j) for exact compensator calculation
    """
    n = len(events)
    ts_all = np.fromiter((e.ts for e in events), dtype=np.float64, count=n)
    dims_all = np.fromiter((e.dim for e in events), dtype=np.int64, count=n)
    weights_all = (
        np.fromiter((e.mark for e in events), dtype=np.float64, count=n)
        if use_marks
        else np.ones(n, dtype=np.float64)
    )

    if n == 0:
        empty_f = np.empty(0, dtype=np.float64)
        empty_2d = np.empty((0, n_dims), dtype=np.float64)
        return empty_f, empty_f, empty_2d, empty_2d, [(empty_f, empty_f) for _ in range(n_dims)]

    change = np.empty(n, dtype=bool)
    change[0] = True
    change[1:] = ts_all[1:] != ts_all[:-1]
    group_idx = np.cumsum(change) - 1
    k = int(group_idx[-1]) + 1

    uniq_ts = ts_all[change]
    dt = np.diff(uniq_ts) if k > 1 else np.empty(0, dtype=np.float64)
    n_occ = np.zeros((k, n_dims), dtype=np.float64)
    mark_sum = np.zeros((k, n_dims), dtype=np.float64)
    np.add.at(n_occ, (group_idx, dims_all), 1.0)
    np.add.at(mark_sum, (group_idx, dims_all), weights_all)

    dim_events: list[tuple[np.ndarray, np.ndarray]] = []
    for j in range(n_dims):
        mask = dims_all == j
        dim_events.append((ts_all[mask], weights_all[mask]))

    return uniq_ts, dt, n_occ, mark_sum, dim_events


def compute_hawkes_intensity_state_at(
    events: Sequence[PointEvent],
    params: HawkesParams,
    t_eval: float,
    use_marks: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute exact strictly causal (lambda(t_eval^-), R^-(t_eval)) using only events with ts < t_eval."""
    t_q = _check_finite_float(t_eval, "t_eval")
    ev_tuple = validate_events(events, n_dims=params.n_dims)
    m = params.n_dims
    mu = params.mu_array()
    alpha = params.alpha_array()
    beta = params.beta_array()

    r_left = np.zeros((m, m), dtype=np.float64)
    pending = np.zeros(m, dtype=np.float64)
    prev_ts: float | None = None

    for ev in ev_tuple:
        if ev.ts >= t_q:
            break
        w = ev.mark if use_marks else 1.0
        if prev_ts is None:
            prev_ts = ev.ts
            pending[ev.dim] += w
        elif ev.ts > prev_ts:
            r_post = r_left + pending[None, :]
            r_left = np.exp(-beta * (ev.ts - prev_ts)) * r_post
            pending.fill(0.0)
            pending[ev.dim] += w
            prev_ts = ev.ts
        else:
            pending[ev.dim] += w

    if prev_ts is not None:
        r_post = r_left + pending[None, :]
        r_left = np.exp(-beta * (t_q - prev_ts)) * r_post

    lam = mu + np.sum(alpha * r_left, axis=1)
    return lam, r_left


def compute_hawkes_intensities_causal(
    events: Sequence[PointEvent],
    params: HawkesParams,
    eval_times: Sequence[float] | None = None,
    use_marks: bool = False,
) -> np.ndarray:
    """Compute exact O(N) strictly causal left-continuous intensities lambda(t^-).

    When eval_times is None, evaluates lambda(t_k^-) at every event timestamp t_k using
    strictly prior events (ts < t_k, zero lookahead, exact tie handling).
    When eval_times is provided (non-decreasing), evaluates lambda(t_q^-) at each query time.

    Returns:
        Array of shape (N, M) (or (len(eval_times), M)).
    """
    m = params.n_dims
    ev_tuple = validate_events(events, n_dims=m)
    mu = params.mu_array()
    alpha = params.alpha_array()
    beta = params.beta_array()

    if eval_times is None:
        n = len(ev_tuple)
        out = np.empty((n, m), dtype=np.float64)
        if n == 0:
            return out

        r_left = np.zeros((m, m), dtype=np.float64)
        pending = np.zeros(m, dtype=np.float64)
        prev_ts = ev_tuple[0].ts

        for idx, ev in enumerate(ev_tuple):
            if ev.ts > prev_ts:
                r_post = r_left + pending[None, :]
                r_left = np.exp(-beta * (ev.ts - prev_ts)) * r_post
                pending.fill(0.0)
                prev_ts = ev.ts
            out[idx] = mu + np.sum(alpha * r_left, axis=1)
            pending[ev.dim] += ev.mark if use_marks else 1.0
        return out

    q_times = [_check_finite_float(t, "eval_time") for t in eval_times]
    for i in range(1, len(q_times)):
        if q_times[i] < q_times[i - 1]:
            raise ValueError("eval_times must be non-decreasing")

    out = np.empty((len(q_times), m), dtype=np.float64)
    if not q_times:
        return out

    r_left = np.zeros((m, m), dtype=np.float64)
    pending = np.zeros(m, dtype=np.float64)
    prev_ts: float | None = None
    ev_idx = 0
    n_ev = len(ev_tuple)

    for q_idx, t_q in enumerate(q_times):
        while ev_idx < n_ev and ev_tuple[ev_idx].ts < t_q:
            ev = ev_tuple[ev_idx]
            w = ev.mark if use_marks else 1.0
            if prev_ts is None:
                prev_ts = ev.ts
                pending[ev.dim] += w
            elif ev.ts > prev_ts:
                r_post = r_left + pending[None, :]
                r_left = np.exp(-beta * (ev.ts - prev_ts)) * r_post
                pending.fill(0.0)
                pending[ev.dim] += w
                prev_ts = ev.ts
            else:
                pending[ev.dim] += w
            ev_idx += 1

        if prev_ts is None:
            out[q_idx] = mu
        else:
            r_post = r_left + pending[None, :]
            r_at_q = np.exp(-beta * (t_q - prev_ts)) * r_post
            out[q_idx] = mu + np.sum(alpha * r_at_q, axis=1)
    return out


def _resolve_window_bounds(
    events: tuple[PointEvent, ...],
    t_start: float | None,
    t_end: float | None,
) -> tuple[float, float]:
    if not events:
        if t_start is None or t_end is None:
            raise ValueError("t_start and t_end are required when events is empty")
        t0 = _check_finite_float(t_start, "t_start")
        t1 = _check_finite_float(t_end, "t_end")
    else:
        t0 = events[0].ts if t_start is None else _check_finite_float(t_start, "t_start")
        t1 = events[-1].ts if t_end is None else _check_finite_float(t_end, "t_end")
        if t0 > events[0].ts:
            raise ValueError(f"t_start ({t0}) must be <= first event timestamp ({events[0].ts})")
        if t1 < events[-1].ts:
            raise ValueError(f"t_end ({t1}) must be >= last event timestamp ({events[-1].ts})")
    if t1 <= t0:
        raise ValueError(f"window duration t_end - t_start must be > 0 (got {t0}..{t1})")
    return t0, t1


def _kernel_integral_and_deriv(beta_val: float, dt_end: np.ndarray, weights: np.ndarray) -> tuple[float, float]:
    """Compute sum_m w_m * (1 - exp(-beta * u_m)) / beta and its derivative wrt beta."""
    if dt_end.size == 0:
        return 0.0, 0.0
    x = beta_val * dt_end
    one_minus_exp = -np.expm1(-x)
    integral = float(np.sum(weights * one_minus_exp) / beta_val)

    small = x < 1e-5
    deriv_terms = np.empty_like(x)
    if np.any(small):
        xs = x[small]
        us = dt_end[small]
        deriv_terms[small] = (us * us) * (-0.5 + xs / 3.0 - (xs * xs) / 8.0 + (xs * xs * xs) / 30.0)
    if np.any(~small):
        xl = x[~small]
        ul = dt_end[~small]
        el = np.exp(-xl)
        deriv_terms[~small] = (ul * beta_val * el - one_minus_exp[~small]) / (beta_val * beta_val)
    deriv = float(np.sum(weights * deriv_terms))
    return integral, deriv


def _recursive_ll_and_grad(
    mu: np.ndarray,
    alpha: np.ndarray,
    beta: np.ndarray,
    dt: np.ndarray,
    n_occ: np.ndarray,
    mark_sum: np.ndarray,
    dim_events: list[tuple[np.ndarray, np.ndarray]],
    t_start: float,
    t_end: float,
    compute_grad: bool = True,
) -> tuple[float, np.ndarray, np.ndarray, np.ndarray]:
    """Exact O(N) recursive log-likelihood and analytical gradients wrt (mu, alpha, beta)."""
    m = mu.size
    k = n_occ.shape[0]
    horizon = t_end - t_start

    grad_mu = np.full(m, -horizon, dtype=np.float64) if compute_grad else np.empty(0, dtype=np.float64)
    grad_alpha = np.zeros((m, m), dtype=np.float64) if compute_grad else np.empty((0, 0), dtype=np.float64)
    grad_beta = np.zeros((m, m), dtype=np.float64) if compute_grad else np.empty((0, 0), dtype=np.float64)

    ll = -float(np.sum(mu)) * horizon

    # Precompute all inter-timestamp decays in one vectorized call
    decays = np.exp(-dt[:, None, None] * beta[None, :, :]) if k > 1 else np.empty((0, m, m), dtype=np.float64)

    r_state = np.zeros((m, m), dtype=np.float64)
    s_state = np.zeros((m, m), dtype=np.float64)

    for step in range(k):
        occ_row = n_occ[step]
        lam = mu + np.sum(alpha * r_state, axis=1)
        for i in range(m):
            c_i = occ_row[i]
            if c_i > 0.0:
                li = float(lam[i])
                if li <= _LOG_ZERO_FLOOR:
                    return -1e30, grad_mu, grad_alpha, grad_beta
                ll += c_i * math.log(li)
                if compute_grad:
                    inv_li = c_i / li
                    grad_mu[i] += inv_li
                    grad_alpha[i] += inv_li * r_state[i]
                    grad_beta[i] -= inv_li * alpha[i] * s_state[i]

        if step + 1 < k:
            e = decays[step]
            r_post = r_state + mark_sum[step][None, :]
            r_next = e * r_post
            if compute_grad:
                s_state = e * s_state + dt[step] * r_next
            r_state = r_next

    # Exact O(N) compensator integrals and derivatives
    for j in range(m):
        ts_j, w_j = dim_events[j]
        if ts_j.size == 0:
            continue
        dt_end_j = t_end - ts_j
        for i in range(m):
            b_ij = float(beta[i, j])
            a_ij = float(alpha[i, j])
            if compute_grad:
                integ, d_integ = _kernel_integral_and_deriv(b_ij, dt_end_j, w_j)
                ll -= a_ij * integ
                grad_alpha[i, j] -= integ
                grad_beta[i, j] -= a_ij * d_integ
            else:
                one_minus_exp = -np.expm1(-b_ij * dt_end_j)
                ll -= (a_ij / b_ij) * float(np.sum(w_j * one_minus_exp))

    return float(ll), grad_mu, grad_alpha, grad_beta


def hawkes_log_likelihood_recursive(
    events: Sequence[PointEvent],
    params: HawkesParams,
    t_start: float | None = None,
    t_end: float | None = None,
    use_marks: bool = False,
) -> float:
    """Compute exact O(N) recursive log-likelihood of a multivariate exponential Hawkes process."""
    ev_tuple = validate_events(events, n_dims=params.n_dims)
    t0, t1 = _resolve_window_bounds(ev_tuple, t_start, t_end)
    _, dt, n_occ, mark_sum, dim_events = _compress_timestamps(ev_tuple, params.n_dims, use_marks)
    ll, _, _, _ = _recursive_ll_and_grad(
        mu=params.mu_array(),
        alpha=params.alpha_array(),
        beta=params.beta_array(),
        dt=dt,
        n_occ=n_occ,
        mark_sum=mark_sum,
        dim_events=dim_events,
        t_start=t0,
        t_end=t1,
        compute_grad=False,
    )
    return _check_finite_float(ll, "log_likelihood")


def hawkes_log_likelihood_bruteforce(
    events: Sequence[PointEvent],
    params: HawkesParams,
    t_start: float | None = None,
    t_end: float | None = None,
    use_marks: bool = False,
) -> float:
    """Reference O(N^2) direct double-sum log-likelihood for exact verification."""
    ev_tuple = validate_events(events, n_dims=params.n_dims)
    t0, t1 = _resolve_window_bounds(ev_tuple, t_start, t_end)
    m = params.n_dims
    mu = params.mu_array()
    alpha = params.alpha_array()
    beta = params.beta_array()

    n = len(ev_tuple)
    ts = np.fromiter((e.ts for e in ev_tuple), dtype=np.float64, count=n)
    dims = np.fromiter((e.dim for e in ev_tuple), dtype=np.int64, count=n)
    weights = (
        np.fromiter((e.mark for e in ev_tuple), dtype=np.float64, count=n)
        if use_marks
        else np.ones(n, dtype=np.float64)
    )

    ll = -float(np.sum(mu)) * (t1 - t0)

    # Direct strict-< t_k double sum for log intensities
    for k in range(n):
        i = int(dims[k])
        t_k = float(ts[k])
        lam_i = float(mu[i])
        for p in range(k):
            if ts[p] < t_k:
                j = int(dims[p])
                lam_i += float(alpha[i, j]) * float(weights[p]) * math.exp(-float(beta[i, j]) * (t_k - float(ts[p])))
        ll += math.log(lam_i)

    # Direct compensator integral
    for p in range(n):
        j = int(dims[p])
        u = t1 - float(ts[p])
        w = float(weights[p])
        for i in range(m):
            b_ij = float(beta[i, j])
            ll -= (float(alpha[i, j]) / b_ij) * w * (-math.expm1(-b_ij * u))

    return _check_finite_float(ll, "log_likelihood_bruteforce")


# ---------------------------------------------------------------------------
# Exact O(N) L-BFGS-B Multivariate Hawkes MLE
# ---------------------------------------------------------------------------


def _parse_beta_init(beta_init: float | Sequence[Sequence[float]] | np.ndarray | None, n_dims: int) -> np.ndarray | None:
    if beta_init is None:
        return None
    if isinstance(beta_init, (int, float, np.floating, np.integer)):
        b = _check_finite_float(float(beta_init), "beta_init")
        if b <= 0.0:
            raise ValueError("beta_init must be strictly > 0")
        return np.full((n_dims, n_dims), b, dtype=np.float64)
    arr = np.asarray(beta_init, dtype=np.float64)
    if arr.shape != (n_dims, n_dims) or not np.all(np.isfinite(arr)) or np.any(arr <= 0.0):
        raise ValueError(f"beta_init matrix must have shape ({n_dims}, {n_dims}) with all entries > 0")
    return arr.copy()


def _optimize_mu_only(
    gamma: np.ndarray,
    beta: np.ndarray,
    dt: np.ndarray,
    n_occ: np.ndarray,
    mark_sum: np.ndarray,
    dim_events: list[tuple[np.ndarray, np.ndarray]],
    t_start: float,
    t_end: float,
    mu_init: np.ndarray,
    mu_min: float,
    mu_max: float,
) -> tuple[np.ndarray, float]:
    """Re-optimize strictly concave baseline mu given fixed (Gamma, Beta)."""
    alpha = gamma * beta

    def obj_and_grad(x_mu: np.ndarray) -> tuple[float, np.ndarray]:
        ll, g_mu, _, _ = _recursive_ll_and_grad(
            mu=x_mu,
            alpha=alpha,
            beta=beta,
            dt=dt,
            n_occ=n_occ,
            mark_sum=mark_sum,
            dim_events=dim_events,
            t_start=t_start,
            t_end=t_end,
            compute_grad=True,
        )
        return -ll, -g_mu

    res = minimize(
        obj_and_grad,
        x0=np.clip(mu_init, mu_min, mu_max),
        method="L-BFGS-B",
        jac=True,
        bounds=[(mu_min, mu_max)] * mu_init.size,
        options={"maxiter": 100, "ftol": 1e-12},
    )
    mu_opt = np.clip(res.x, mu_min, mu_max)
    ll_opt, _, _, _ = _recursive_ll_and_grad(
        mu=mu_opt,
        alpha=alpha,
        beta=beta,
        dt=dt,
        n_occ=n_occ,
        mark_sum=mark_sum,
        dim_events=dim_events,
        t_start=t_start,
        t_end=t_end,
        compute_grad=False,
    )
    return mu_opt, ll_opt


def fit_multivariate_hawkes_mle(
    events: Sequence[PointEvent],
    n_dims: int,
    beta_init: float | Sequence[Sequence[float]] | np.ndarray | None = None,
    t_start: float | None = None,
    t_end: float | None = None,
    fix_beta: bool = False,
    shared_beta: bool = False,
    enforce_stationarity: bool = True,
    max_spectral_radius: float = 0.995,
    beta_bounds: tuple[float, float] = (1e-3, 100.0),
    max_iter: int = 300,
    dim_names: Sequence[str] | None = None,
    use_marks: bool = False,
) -> HawkesFitResult:
    """Fit an M-dimensional exponential Hawkes process by exact O(N) L-BFGS-B MLE.

    Optimizes in well-conditioned (mu, Gamma, log(beta)) coordinates with exact analytical
    gradients, strict positivity bounds, globally concave fixed-beta warm starts, and
    optional Perron-Frobenius stationarity constraint rho(Gamma) <= max_spectral_radius < 1.
    """
    if n_dims < 1:
        raise ValueError(f"n_dims must be >= 1, got {n_dims}")
    ev_tuple = validate_events(events, n_dims=n_dims)
    if not ev_tuple:
        raise ValueError("events must be non-empty for MLE estimation")
    t0, t1 = _resolve_window_bounds(ev_tuple, t_start, t_end)
    horizon = t1 - t0

    b_lo, b_hi = _check_finite_float(beta_bounds[0], "beta_bounds[0]"), _check_finite_float(beta_bounds[1], "beta_bounds[1]")
    if not (0.0 < b_lo < b_hi):
        raise ValueError(f"beta_bounds must satisfy 0 < lo < hi, got {beta_bounds}")
    if enforce_stationarity and not (0.0 < max_spectral_radius < 1.0):
        raise ValueError(f"max_spectral_radius must be in (0, 1), got {max_spectral_radius}")

    b_init_mat = _parse_beta_init(beta_init, n_dims)
    if fix_beta and b_init_mat is None:
        raise ValueError("beta_init must be provided when fix_beta=True")

    uniq_ts, dt, n_occ, mark_sum, dim_events = _compress_timestamps(ev_tuple, n_dims, use_marks)
    n_events = len(ev_tuple)
    counts_per_dim = np.sum(n_occ, axis=0)
    emp_rates = counts_per_dim / horizon

    mu_min = 1e-6
    mu_max = max(1e3, float(np.max(emp_rates)) * 20.0 + 10.0)
    gamma_upper = max_spectral_radius if enforce_stationarity else 5.0
    rho_soft = max(0.0, max_spectral_radius - 0.005)
    penalty_weight = 1e4 * float(max(n_events, 10))

    # Active-source mask: dimensions with zero events have no identifiable outgoing coupling
    active_source = counts_per_dim > 0.0

    def _fit_fixed_beta(beta_mat: np.ndarray, mu_start: np.ndarray, gamma_start: np.ndarray, iters: int) -> tuple[np.ndarray, np.ndarray, float, bool, int]:
        x0 = np.concatenate([mu_start, gamma_start.ravel()])
        bounds_mu = [(mu_min, mu_max)] * n_dims
        bounds_g = [
            (0.0, gamma_upper if active_source[j] else 0.0)
            for _i in range(n_dims)
            for j in range(n_dims)
        ]

        def obj(x: np.ndarray) -> tuple[float, np.ndarray]:
            mu_v = x[:n_dims]
            g_mat = x[n_dims:].reshape(n_dims, n_dims)
            a_mat = g_mat * beta_mat
            ll, g_mu, g_a, _ = _recursive_ll_and_grad(
                mu=mu_v,
                alpha=a_mat,
                beta=beta_mat,
                dt=dt,
                n_occ=n_occ,
                mark_sum=mark_sum,
                dim_events=dim_events,
                t_start=t0,
                t_end=t1,
                compute_grad=True,
            )
            nll = -ll
            grad_mu_out = -g_mu
            grad_g_out = -(g_a * beta_mat)

            if enforce_stationarity:
                rho_val, d_rho = _perron_sensitivity(g_mat)
                if rho_val > rho_soft:
                    excess = rho_val - rho_soft
                    nll += 0.5 * penalty_weight * excess * excess
                    grad_g_out = grad_g_out + penalty_weight * excess * d_rho

            return float(nll), np.concatenate([grad_mu_out, grad_g_out.ravel()])

        res = minimize(
            obj,
            x0=x0,
            method="L-BFGS-B",
            jac=True,
            bounds=bounds_mu + bounds_g,
            options={"maxiter": iters, "ftol": 1e-11},
        )
        mu_f = np.clip(res.x[:n_dims], mu_min, mu_max)
        g_f = np.clip(res.x[n_dims:].reshape(n_dims, n_dims), 0.0, gamma_upper)
        ll_f, _, _, _ = _recursive_ll_and_grad(
            mu=mu_f,
            alpha=g_f * beta_mat,
            beta=beta_mat,
            dt=dt,
            n_occ=n_occ,
            mark_sum=mark_sum,
            dim_events=dim_events,
            t_start=t0,
            t_end=t1,
            compute_grad=False,
        )
        return mu_f, g_f, ll_f, bool(res.success), int(getattr(res, "nit", 0))

    # Deterministic initial baseline & branching guess
    mu_seed = np.clip(0.6 * emp_rates, mu_min, mu_max)
    gamma_seed = np.zeros((n_dims, n_dims), dtype=np.float64)
    for i in range(n_dims):
        for j in range(n_dims):
            if active_source[j]:
                gamma_seed[i, j] = (0.25 if i == j else 0.05) / max(1.0, float(n_dims) * 0.5)

    # Candidate initial decay matrices
    if dt.size > 0:
        dt_med = float(np.median(dt))
        b_data = float(np.clip(1.0 / max(dt_med, 1e-3), b_lo * 1.5, b_hi * 0.5))
    else:
        b_data = float(np.clip(float(n_events) / horizon, b_lo * 1.5, b_hi * 0.5))

    if fix_beta:
        assert b_init_mat is not None
        mu_opt, gamma_opt, ll_opt, converged, n_iter = _fit_fixed_beta(b_init_mat, mu_seed, gamma_seed, max_iter)
        beta_opt = b_init_mat.copy()
    else:
        candidates: list[np.ndarray] = []
        if b_init_mat is not None:
            candidates.append(np.clip(b_init_mat, b_lo, b_hi))
            if np.allclose(b_init_mat, b_init_mat[0, 0]):
                b0 = float(b_init_mat[0, 0])
                for mult in (0.35, 2.5):
                    candidates.append(np.full((n_dims, n_dims), float(np.clip(b0 * mult, b_lo, b_hi)), dtype=np.float64))
        else:
            for mult in (0.25, 1.0, 4.0):
                candidates.append(np.full((n_dims, n_dims), float(np.clip(b_data * mult, b_lo, b_hi)), dtype=np.float64))

        # Stage 1: globally concave warm-start across decay scales
        best_ll = -math.inf
        best_mu = mu_seed
        best_gamma = gamma_seed
        best_beta = candidates[0]
        for cand_b in candidates:
            m_c, g_c, ll_c, _, _ = _fit_fixed_beta(cand_b, mu_seed, gamma_seed, iters=45)
            if ll_c > best_ll:
                best_ll = ll_c
                best_mu = m_c
                best_gamma = g_c
                best_beta = cand_b

        # Stage 2: full joint L-BFGS-B in (mu, Gamma, log(beta)) coordinates
        log_b_lo = math.log(b_lo)
        log_b_hi = math.log(b_hi)
        if shared_beta:
            eta0 = np.array([math.log(float(np.clip(np.mean(best_beta), b_lo, b_hi)))], dtype=np.float64)
            bounds_eta = [(log_b_lo, log_b_hi)]
        else:
            eta0 = np.log(np.clip(best_beta, b_lo, b_hi)).ravel()
            bounds_eta = [(log_b_lo, log_b_hi)] * (n_dims * n_dims)

        bounds_mu = [(mu_min, mu_max)] * n_dims
        bounds_g = [
            (0.0, gamma_upper if active_source[j] else 0.0)
            for _i in range(n_dims)
            for j in range(n_dims)
        ]
        x0 = np.concatenate([best_mu, best_gamma.ravel(), eta0])
        g_end = n_dims + n_dims * n_dims

        def joint_obj(x: np.ndarray) -> tuple[float, np.ndarray]:
            mu_v = x[:n_dims]
            g_mat = x[n_dims:g_end].reshape(n_dims, n_dims)
            if shared_beta:
                b_scalar = math.exp(float(x[g_end]))
                b_mat = np.full((n_dims, n_dims), b_scalar, dtype=np.float64)
            else:
                b_mat = np.exp(x[g_end:].reshape(n_dims, n_dims))

            a_mat = g_mat * b_mat
            ll, g_mu, g_a, g_b_fixed_a = _recursive_ll_and_grad(
                mu=mu_v,
                alpha=a_mat,
                beta=b_mat,
                dt=dt,
                n_occ=n_occ,
                mark_sum=mark_sum,
                dim_events=dim_events,
                t_start=t0,
                t_end=t1,
                compute_grad=True,
            )
            nll = -ll
            grad_mu_out = -g_mu
            # Chain rule for alpha_ij = gamma_ij * beta_ij, beta_ij = exp(eta_ij):
            # dL/dGamma = beta * dL/dAlpha
            # dL/dBeta|_Gamma = Gamma * dL/dAlpha + dL/dBeta|_Alpha
            # dL/dEta = beta * dL/dBeta|_Gamma = alpha * dL/dAlpha + beta * dL/dBeta|_Alpha
            grad_g_out = -(g_a * b_mat)
            grad_eta_mat = -(a_mat * g_a + b_mat * g_b_fixed_a)

            if enforce_stationarity:
                rho_val, d_rho = _perron_sensitivity(g_mat)
                if rho_val > rho_soft:
                    excess = rho_val - rho_soft
                    nll += 0.5 * penalty_weight * excess * excess
                    grad_g_out = grad_g_out + penalty_weight * excess * d_rho

            if shared_beta:
                grad_eta_out = np.array([float(np.sum(grad_eta_mat))], dtype=np.float64)
            else:
                grad_eta_out = grad_eta_mat.ravel()

            return float(nll), np.concatenate([grad_mu_out, grad_g_out.ravel(), grad_eta_out])

        res = minimize(
            joint_obj,
            x0=x0,
            method="L-BFGS-B",
            jac=True,
            bounds=bounds_mu + bounds_g + bounds_eta,
            options={"maxiter": max_iter, "ftol": 1e-11},
        )
        mu_opt = np.clip(res.x[:n_dims], mu_min, mu_max)
        gamma_opt = np.clip(res.x[n_dims:g_end].reshape(n_dims, n_dims), 0.0, gamma_upper)
        if shared_beta:
            beta_opt = np.full((n_dims, n_dims), float(np.clip(math.exp(float(res.x[g_end])), b_lo, b_hi)), dtype=np.float64)
        else:
            beta_opt = np.clip(np.exp(res.x[g_end:].reshape(n_dims, n_dims)), b_lo, b_hi)
        converged = bool(res.success)
        n_iter = int(getattr(res, "nit", 0))

    # Hard stationarity projection guarantee if an explosive sample crossed max_spectral_radius
    stationarity_projected = False
    rho_opt = compute_spectral_radius(gamma_opt)
    if enforce_stationarity and rho_opt > max_spectral_radius:
        scale = max_spectral_radius / rho_opt
        gamma_opt = gamma_opt * scale
        rho_opt = compute_spectral_radius(gamma_opt)
        stationarity_projected = True
        mu_opt, ll_opt = _optimize_mu_only(
            gamma=gamma_opt,
            beta=beta_opt,
            dt=dt,
            n_occ=n_occ,
            mark_sum=mark_sum,
            dim_events=dim_events,
            t_start=t0,
            t_end=t1,
            mu_init=mu_opt,
            mu_min=mu_min,
            mu_max=mu_max,
        )
    else:
        ll_opt, _, _, _ = _recursive_ll_and_grad(
            mu=mu_opt,
            alpha=gamma_opt * beta_opt,
            beta=beta_opt,
            dt=dt,
            n_occ=n_occ,
            mark_sum=mark_sum,
            dim_events=dim_events,
            t_start=t0,
            t_end=t1,
            compute_grad=False,
        )

    alpha_opt = gamma_opt * beta_opt
    names = tuple(dim_names) if dim_names is not None else tuple(f"dim_{i}" for i in range(n_dims))
    params = HawkesParams(
        mu=tuple(float(v) for v in mu_opt),
        alpha=_clean_matrix(alpha_opt, "alpha_opt"),
        beta=_clean_matrix(beta_opt, "beta_opt"),
        dim_names=names,
    )
    return HawkesFitResult(
        params=params,
        branching_matrix=_clean_matrix(gamma_opt, "gamma_opt"),
        spectral_radius=_check_finite_float(rho_opt, "spectral_radius"),
        log_likelihood=_check_finite_float(ll_opt, "log_likelihood"),
        converged=converged,
        n_events=n_events,
        n_iter=n_iter,
        window_duration_s=_check_finite_float(horizon, "window_duration_s"),
        stationarity_projected=stationarity_projected,
    )


# ---------------------------------------------------------------------------
# Strictly Causal Rolling Contagion Monitor & Post-Cascade Fade Detector
# ---------------------------------------------------------------------------


def evaluate_contagion_stream_causal(
    events: Sequence[PointEvent],
    window_s: float = 300.0,
    n_dims: int | None = None,
    refit_interval_s: float | None = None,
    min_window_s: float | None = None,
    min_events: int = 12,
    eval_timestamps: Sequence[float] | None = None,
    buy_dims: Sequence[int] | None = None,
    sell_dims: Sequence[int] | None = None,
    source_venue_dims: Sequence[int] | None = None,
    target_venue_dims: Sequence[int] | None = None,
    elevated_threshold: float = 0.50,
    critical_threshold: float = 0.80,
    max_spread_multiplier: float = 3.0,
    imbalance_deadband: float = 0.15,
    fade_decay_ratio: float = 0.50,
    fade_rho_threshold: float | None = None,
    fade_horizon_s: float | None = None,
    beta_init: float | Sequence[Sequence[float]] | np.ndarray | None = None,
    shared_beta: bool = False,
    enforce_stationarity: bool = True,
    max_spectral_radius: float = 0.995,
    beta_bounds: tuple[float, float] = (1e-3, 100.0),
    dim_names: Sequence[str] | None = None,
    use_marks: bool = False,
) -> tuple[list[HawkesContagionState], list[ContagionRegimeAlert]]:
    """Run strictly causal rolling Hawkes contagion & House MM risk monitoring.

    At every evaluation timestamp t_eval, fits MLE strictly on events in
    [max(t_0, t_eval - window_s), t_eval] and evaluates predictable intensity
    lambda(t_eval^-) strictly on events with ts < t_eval.

    Guarantees GROUND_TRUTH.md §6.5 lookahead invariance: mutating, shuffling, or
    deleting any event with ts > T_cut leaves every state and alert with ts <= T_cut
    bit-for-bit identical.
    """
    win_s = _check_finite_float(window_s, "window_s")
    if win_s <= 0.0:
        raise ValueError(f"window_s must be > 0, got {win_s}")
    if min_events < 2:
        raise ValueError(f"min_events must be >= 2, got {min_events}")
    if not (0.0 < fade_decay_ratio < 1.0):
        raise ValueError(f"fade_decay_ratio must be in (0, 1), got {fade_decay_ratio}")

    ev_tuple = validate_events(events, n_dims=n_dims)
    if not ev_tuple:
        return [], []

    if n_dims is not None:
        fixed_dims: int | None = int(n_dims)
    elif dim_names is not None:
        if len(dim_names) < 1:
            raise ValueError("dim_names must be non-empty")
        fixed_dims = len(dim_names)
        validate_events(ev_tuple, n_dims=fixed_dims)
    elif beta_init is not None and not isinstance(beta_init, (int, float, np.floating, np.integer)):
        b_arr = np.asarray(beta_init, dtype=np.float64)
        if b_arr.ndim != 2 or b_arr.shape[0] != b_arr.shape[1] or b_arr.shape[0] < 1:
            raise ValueError(f"beta_init matrix must be non-empty square 2D, got shape {b_arr.shape}")
        fixed_dims = int(b_arr.shape[0])
        validate_events(ev_tuple, n_dims=fixed_dims)
    else:
        # Never infer dimensionality from future events beyond current evaluation timestamp t.
        fixed_dims = None

    min_arg_dims = 1
    for grp in (buy_dims, sell_dims, source_venue_dims, target_venue_dims):
        if grp:
            for d in grp:
                di = int(d)
                if di < 0:
                    raise ValueError(f"dimension index {di} must be >= 0")
                if fixed_dims is not None and di >= fixed_dims:
                    raise ValueError(f"buy/sell or venue dim {di} out of range for n_dims={fixed_dims}")
                min_arg_dims = max(min_arg_dims, di + 1)

    if beta_init is not None:
        _parse_beta_init(beta_init, fixed_dims if fixed_dims is not None else 1)

    step_s = max(1.0, win_s / 20.0) if refit_interval_s is None else _check_finite_float(refit_interval_s, "refit_interval_s")
    if step_s <= 0.0:
        raise ValueError(f"refit_interval_s must be > 0, got {step_s}")

    min_win = min(win_s, 60.0) if min_window_s is None else _check_finite_float(min_window_s, "min_window_s")
    if min_win <= 0.0:
        raise ValueError(f"min_window_s must be > 0, got {min_win}")

    fade_rho = critical_threshold if fade_rho_threshold is None else _check_finite_float(fade_rho_threshold, "fade_rho_threshold")
    fade_horiz = max(2.0 * win_s, 300.0) if fade_horizon_s is None else _check_finite_float(fade_horizon_s, "fade_horizon_s")
    if fade_horiz <= 0.0:
        raise ValueError(f"fade_horizon_s must be > 0, got {fade_horiz}")

    t_first = ev_tuple[0].ts
    t_last = ev_tuple[-1].ts

    # Build strictly past-anchored evaluation schedule (depends only on t_first and step_s)
    if eval_timestamps is not None:
        schedule = [_check_finite_float(t, "eval_timestamp") for t in eval_timestamps]
        for i in range(1, len(schedule)):
            if schedule[i] < schedule[i - 1]:
                raise ValueError("eval_timestamps must be non-decreasing")
    else:
        schedule = []
        k = 0
        while True:
            t_ev = t_first + min_win + k * step_s
            if t_ev > t_last + 1e-12:
                break
            schedule.append(t_ev)
            k += 1

    if not schedule:
        return [], []

    ts_arr = np.fromiter((e.ts for e in ev_tuple), dtype=np.float64, count=len(ev_tuple))
    states: list[HawkesContagionState] = []
    alerts: list[ContagionRegimeAlert] = []

    # Strictly causal cascade peak-decay state machine
    prev_regime = REGIME_CALM
    in_cascade_episode = False
    cascade_direction = ""
    peak_dom_intensity = 0.0
    peak_ts = -math.inf
    prev_fade_ready = False
    warm_beta: np.ndarray | None = _parse_beta_init(beta_init, fixed_dims) if fixed_dims is not None else None
    dim_scan_idx = 0
    seen_max_dim = 0

    for t_eval in schedule:
        win_start = max(t_first, t_eval - win_s)
        if t_eval <= win_start:
            continue

        # Slice strictly causal window events [win_start, t_eval]
        lo = int(np.searchsorted(ts_arr, win_start, side="left"))
        hi = int(np.searchsorted(ts_arr, t_eval, side="right"))
        while dim_scan_idx < hi:
            if ev_tuple[dim_scan_idx].dim > seen_max_dim:
                seen_max_dim = ev_tuple[dim_scan_idx].dim
            dim_scan_idx += 1

        win_events = ev_tuple[lo:hi]
        if len(win_events) < min_events:
            continue

        step_dims = fixed_dims if fixed_dims is not None else max(min_arg_dims, seen_max_dim + 1)
        b_dims = (0,) if buy_dims is None else tuple(int(d) for d in buy_dims)
        s_dims = ((1,) if step_dims >= 2 else ()) if sell_dims is None else tuple(int(d) for d in sell_dims)

        if warm_beta is None:
            step_beta_init = _parse_beta_init(beta_init, step_dims)
        elif warm_beta.shape == (step_dims, step_dims):
            step_beta_init = warm_beta
        else:
            fill_val = (
                float(beta_init)
                if isinstance(beta_init, (int, float, np.floating, np.integer))
                else float(np.mean(warm_beta))
            )
            step_beta_init = np.full((step_dims, step_dims), fill_val, dtype=np.float64)
            old_m = warm_beta.shape[0]
            step_beta_init[:old_m, :old_m] = warm_beta

        fit = fit_multivariate_hawkes_mle(
            events=win_events,
            n_dims=step_dims,
            beta_init=step_beta_init,
            t_start=win_start,
            t_end=t_eval,
            shared_beta=shared_beta,
            enforce_stationarity=enforce_stationarity,
            max_spectral_radius=max_spectral_radius,
            beta_bounds=beta_bounds,
            dim_names=dim_names,
            use_marks=use_marks,
        )
        warm_beta = fit.params.beta_array()

        # Predictable intensity lambda(t_eval^-) strictly from events < t_eval
        lam_vec, r_left = compute_hawkes_intensity_state_at(
            win_events,
            fit.params,
            t_eval=t_eval,
            use_marks=use_marks,
        )
        total_lam = float(np.sum(lam_vec))
        total_mu = float(np.sum(fit.params.mu_array()))
        endog_share = float(max(0.0, min(1.0, 1.0 - total_mu / total_lam))) if total_lam > 0.0 else 0.0

        buy_lam = float(sum(lam_vec[d] for d in b_dims)) if b_dims else 0.0
        sell_lam = float(sum(lam_vec[d] for d in s_dims)) if s_dims else 0.0
        dir_denom = buy_lam + sell_lam
        dir_imb = float((buy_lam - sell_lam) / dir_denom) if dir_denom > 0.0 else 0.0

        spill = compute_cross_venue_spillover(
            fit.params,
            source_dims=source_venue_dims,
            target_dims=target_venue_dims,
            instantaneous_r=r_left,
        )

        rho = fit.spectral_radius
        regime = classify_contagion_regime(rho, elevated_threshold, critical_threshold)
        spread_mult, quote_action, toxic_side = compute_mm_defense(
            spectral_radius=rho,
            directional_imbalance=dir_imb,
            elevated_threshold=elevated_threshold,
            critical_threshold=critical_threshold,
            max_spread_multiplier=max_spread_multiplier,
            imbalance_deadband=imbalance_deadband,
        )

        # Causal cascade peak-decay contrarian entry tracker
        post_fade_ready = False
        fade_dir = "none"
        decay_ratio = 1.0

        if regime == REGIME_CRITICAL:
            # Determine or preserve dominant cascade side
            if not in_cascade_episode:
                in_cascade_episode = True
                cascade_direction = "sell" if sell_lam >= buy_lam else "buy"
                dom_lam = sell_lam if cascade_direction == "sell" else buy_lam
                if dom_lam <= 0.0:
                    dom_lam = total_lam
                peak_dom_intensity = dom_lam
                peak_ts = t_eval
            else:
                dom_lam = sell_lam if cascade_direction == "sell" else buy_lam
                if dom_lam <= 0.0:
                    dom_lam = total_lam
                if dom_lam >= peak_dom_intensity:
                    peak_dom_intensity = dom_lam
                    peak_ts = t_eval
            decay_ratio = float(min(1.0, dom_lam / peak_dom_intensity)) if peak_dom_intensity > 0.0 else 1.0
        elif in_cascade_episode:
            elapsed = t_eval - peak_ts
            if elapsed > fade_horiz:
                in_cascade_episode = False
                cascade_direction = ""
                peak_dom_intensity = 0.0
                peak_ts = -math.inf
                decay_ratio = 1.0
            else:
                dom_lam = sell_lam if cascade_direction == "sell" else buy_lam
                if dom_lam <= 0.0:
                    dom_lam = total_lam
                decay_ratio = float(min(1.0, dom_lam / peak_dom_intensity)) if peak_dom_intensity > 0.0 else 1.0
                if rho < fade_rho and elapsed > 0.0 and decay_ratio <= fade_decay_ratio:
                    post_fade_ready = True
                    fade_dir = "long" if cascade_direction == "sell" else "short"

        state = HawkesContagionState(
            ts=t_eval,
            window_start_ts=win_start,
            window_s=t_eval - win_start,
            n_window_events=len(win_events),
            regime=regime,
            spectral_radius=rho,
            intensities=tuple(float(v) for v in lam_vec),
            total_intensity=total_lam,
            exogenous_intensities=fit.params.mu,
            endogenous_share=endog_share,
            directional_imbalance=dir_imb,
            buy_intensity=buy_lam,
            sell_intensity=sell_lam,
            cross_venue_spillover=float(spill["instantaneous_spillover"]),
            cross_venue_spillover_eq=float(spill["equilibrium_spillover"]),
            mm_spread_multiplier=spread_mult,
            mm_quote_action=quote_action,
            toxic_side=toxic_side,
            post_cascade_fade_ready=post_fade_ready,
            fade_direction=fade_dir,
            cascade_peak_intensity=float(peak_dom_intensity),
            cascade_decay_ratio=decay_ratio,
            branching_matrix=fit.branching_matrix,
            params=fit.params,
        )
        states.append(state)

        # Emit deterministic alerts on regime transitions, critical pulls, and fade readiness
        if regime != prev_regime:
            alert_type = "CRITICAL_CONTAGION_PULL_QUOTES" if regime == REGIME_CRITICAL else "REGIME_TRANSITION"
            alerts.append(
                ContagionRegimeAlert(
                    ts=t_eval,
                    alert_type=alert_type,
                    regime=regime,
                    prev_regime=prev_regime,
                    spectral_radius=rho,
                    mm_spread_multiplier=spread_mult,
                    mm_quote_action=quote_action,
                    toxic_side=toxic_side,
                    directional_imbalance=dir_imb,
                    cross_venue_spillover=state.cross_venue_spillover,
                    post_cascade_fade_ready=post_fade_ready,
                    fade_direction=fade_dir,
                    message=(
                        f"Hawkes regime {prev_regime} -> {regime} "
                        f"(rho={rho:.3f}, action={quote_action}, toxic_side={toxic_side}, mult={spread_mult:.2f}x)"
                    ),
                )
            )

        if post_fade_ready and not prev_fade_ready:
            alerts.append(
                ContagionRegimeAlert(
                    ts=t_eval,
                    alert_type="POST_CASCADE_FADE_READY",
                    regime=regime,
                    prev_regime=prev_regime,
                    spectral_radius=rho,
                    mm_spread_multiplier=spread_mult,
                    mm_quote_action=quote_action,
                    toxic_side=toxic_side,
                    directional_imbalance=dir_imb,
                    cross_venue_spillover=state.cross_venue_spillover,
                    post_cascade_fade_ready=True,
                    fade_direction=fade_dir,
                    message=(
                        f"Post-cascade peak-decay fade ready: direction={fade_dir} "
                        f"(rho={rho:.3f}, decay_ratio={decay_ratio:.3f}, peak_intensity={peak_dom_intensity:.2f}/s)"
                    ),
                )
            )

        prev_regime = regime
        prev_fade_ready = post_fade_ready

    return states, alerts


# ===========================================================================
# Wave 33-C opt-in infrastructure overlay (Lane A: offline, advisory, PAPER_SHADOW_ONLY)
# ---------------------------------------------------------------------------
# Nothing below places, signs, routes or cancels an order, and nothing here is imported by the live
# money path. The helper is opt-in (no existing function in this module changed), self-contained
# (stdlib only, zero `apex.live.*` import) and fail-closed: a missing (under `strict`), stale,
# future-dated, non-finite or `bool` telemetry block blocks risk-ADDING requests. `reduce_only`,
# `HALT`, `FLATTEN` and the other exit actions bypass every gate unconditionally. This module's purity
# test forbids `decimal` and it prices no money, so its overlay stays in float; see the helper docstring
# for the module-specific telemetry blocks.
# ===========================================================================
_W33_N = float  # this module's own numeric convention is float; the overlay stays in it

WAVE33_OVERLAY_SCHEMA = "apex.wave33c.hawkes_contagion_engine.v1"
WAVE33_OVERLAY_EXECUTION_MODE = "PAPER_SHADOW_ONLY"
WAVE33_OVERLAY_LIVE_ORDER_CAPABLE = False

_W33_ZERO = _W33_N("0")
_W33_ONE = _W33_N("1")
_W33_HALF = _W33_N("0.5")
_W33_MAX_AGE_MS = 3_600_000
_W33_MAX_TS_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_W33_MAX_ABS = _W33_N("1e15")  # bound on any parsed number: keeps later arithmetic from overflowing
_W33_MIN_SIZE_MULT = _W33_N("0.15")  # floor of the BOCPD / conformal engines' size multiplier
_W33_EXIT_ACTIONS = frozenset({"HALT", "FLATTEN", "REDUCE_ONLY", "REDUCE", "CLOSE", "EXIT"})


def _w33_val(value):
    """Strict finite float or None: `bool`, None, NaN, +/-Inf and non-numeric input all fail closed."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except OverflowError:   # an int beyond float range
        return None
    return out if math.isfinite(out) and abs(out) <= _W33_MAX_ABS else None


def _w33_get(obj, key, default=None):
    """Read `key` from a mapping, or the attribute of that name from an object; never raises."""
    getter = getattr(obj, "get", None)
    if callable(getter):
        try:
            return getter(key, default)
        except (TypeError, ValueError):
            return default
    return getattr(obj, key, default)


def _w33_is_map(obj):
    return callable(getattr(obj, "get", None)) and callable(getattr(obj, "keys", None))


def _w33_ts(value):
    """Strict integer epoch-ms or None (no `bool`, no floats, bounded)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= _W33_MAX_TS_MS else None


def _w33_check_age(max_age_ms):
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms <= 0:
        raise ValueError("max_age_ms must be a positive int (milliseconds)")
    return max_age_ms


def _w33_block(ctx, name, now_ms, max_age_ms, strict, reasons):
    """The named telemetry block when present and fresh. A stale / future-dated / un-stamped block is a
    fail-closed reason; a missing one is a reason only under `strict`."""
    block = _w33_get(ctx, name)
    tag = name.upper()
    if block is None:
        if strict:
            reasons.append("W33_MISSING_" + tag)
        return None
    ts = _w33_ts(_w33_get(block, "ts_ms")) if _w33_is_map(block) else None
    if ts is None or now_ms is None or ts > now_ms or now_ms - ts > max_age_ms:
        reasons.append("W33_STALE_OR_INVALID_" + tag)
        return None
    return block


def _w33_risk_reducing(ctx):
    """True for `reduce_only=True` (a strict bool) or an exit action: such requests are never gated."""
    if _w33_get(ctx, "reduce_only") is True:
        return True
    action = _w33_get(ctx, "action")
    return isinstance(action, str) and action.strip().upper() in _W33_EXIT_ACTIONS


def _w33_symbol(signal, ctx):
    for src in (ctx, signal):
        for key in ("symbol", "pair"):
            value = _w33_get(src, key)
            if isinstance(value, str) and value.strip():
                return value.strip().upper()
    return None


def _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict):
    """O4 manipulation-radar self-defence (no hold in an attacked market), Drift hard-block and the
    Kamino 0 bp flash-fee refusal. Returns fail-closed reasons for a risk-adding request."""
    reasons = []
    if strict and symbol is None:
        reasons.append("W33_MISSING_SYMBOL")
    o4 = _w33_block(ctx, "o4", now_ms, max_age_ms, strict, reasons)
    if o4 is not None:
        symbols = _w33_get(o4, "symbols")
        if not isinstance(symbols, (list, tuple, set, frozenset)) or not all(isinstance(s, str) for s in symbols):
            reasons.append("W33_INVALID_O4")
        elif symbol is not None and symbol in {s.strip().upper() for s in symbols}:
            reasons.append("W33_O4_APEX_SELF_DEFENCE_NO_HOLD")
    for key in ("venue", "flash_lender"):
        name = _w33_get(ctx, key)
        if isinstance(name, str) and "drift" in name.strip().lower():
            reasons.append("W33_DRIFT_PROTOCOL_HARD_BLOCKED")
            break
    lender = _w33_get(ctx, "flash_lender")
    if isinstance(lender, str) and "kamino" in lender.strip().lower():
        fee = _w33_val(_w33_get(ctx, "flash_fee_bp"))
        if fee is None or fee < _W33_ONE:
            reasons.append("W33_KAMINO_ZERO_BP_REFUSED")
    return reasons


def _w33_opt(src, key, default):
    """Optional numeric field: a missing key takes `default`, a present-but-invalid one returns None."""
    raw = _w33_get(src, key)
    return default if raw is None else _w33_val(raw)


def _w33_result(module, symbol, risk_reducing, reasons, multiplier, components, **extra):
    """Uniform decision record. Any reason blocks a risk-adding request (size 0); risk reductions pass at 1."""
    reasons = () if risk_reducing else tuple(dict.fromkeys(reasons))
    allowed = not reasons
    if risk_reducing:
        size = _W33_ONE
    elif not allowed:
        size = _W33_ZERO
    else:
        size = min(max(multiplier, _W33_ZERO), _W33_ONE)
    out = {
        "schema": WAVE33_OVERLAY_SCHEMA,
        "module": module,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": WAVE33_OVERLAY_LIVE_ORDER_CAPABLE,
        "symbol": symbol,
        "risk_reducing": risk_reducing,
        "allowed": allowed,
        "size_multiplier": size,
        "reasons": reasons,
        "components": components,
    }
    out.update(extra)
    return out

_W33_BOCPD_STATE_MULT = {
    "STABLE": _W33_ONE,
    "TRANSITION_WATCH": _W33_N("0.75"),
    "POST_SHOCK_STABILIZING": _W33_HALF,
    "CHANGEPOINT_TRIGGER": _W33_N("0.25"),
}


def _w33_unc(ctx, name, now_ms, max_age_ms, strict, reasons, veto_on_trigger=False):
    """BOCPD / adaptive-conformal uncertainty sizing (`name` block) -> (multiplier, state). The engine's own
    `recommended_size_multiplier` (bounded [0.15, 1.00]) wins; a bare BOCPD `state` falls back to a fixed
    table. An unknown state or an out-of-range multiplier fails closed; with `veto_on_trigger` a
    CHANGEPOINT_TRIGGER state blocks risk-adding requests."""
    block = _w33_block(ctx, name, now_ms, max_age_ms, strict, reasons)
    if block is None:
        return _W33_ONE, None
    state = _w33_get(block, "state")
    state = state.strip().upper() if isinstance(state, str) else None
    mult = _w33_val(_w33_get(block, "recommended_size_multiplier"))
    if mult is None:
        mult = _W33_BOCPD_STATE_MULT.get(state)
    if mult is None or not (_W33_MIN_SIZE_MULT <= mult <= _W33_ONE):
        reasons.append("W33_INVALID_" + name.upper())
        return _W33_ZERO, state
    if veto_on_trigger and state == "CHANGEPOINT_TRIGGER":
        reasons.append("W33_" + name.upper() + "_CHANGEPOINT_TRIGGER")
        return _W33_ZERO, state
    return mult, state

_W33_REGIMES = (REGIME_CALM, REGIME_ELEVATED, REGIME_CRITICAL)
_W33_ACTIONS = (ACTION_NORMAL, ACTION_WIDEN, ACTION_PULL)
_W33_WATCH_SPREAD_MULT = _W33_N("1.25")
_W33_TRIGGER_SPREAD_MULT = _W33_N("1.5")
_W33_O2_MIN_CLUSTER_USD = _W33_N("1000000")  # O2_MIN_CLUSTER_USD: what counts as a dense liquidation cluster


def apply_wave33_infra_overlay(signal, context=None, *, strict=False, max_age_ms=_W33_MAX_AGE_MS):
    """Opt-in Wave 33 overlay for a `HawkesContagionState` / `ContagionRegimeAlert`. Pure and advisory: returns a
    decision record (it never mutates `signal` and places nothing). Float-only, like the rest of this module; it has no
    money or rate to price and may only make the house market maker MORE defensive, never less.

    `context` keys (optional; bad blocks fail closed, missing ones only under `strict`):
      * `poisson_bocpd`: Gamma-Poisson BOCPD on the event counts. CHANGEPOINT_TRIGGER escalates the contagion
        regime (CALM -> ELEVATED -> CRITICAL) and the quote action (NORMAL -> WIDEN -> PULL) one step and widens
        spreads x1.5; TRANSITION_WATCH widens spreads x1.25; nothing here de-escalates;
      * `o2`: O2 liquidation map (`active` strict bool, `cluster_usd`, optional `min_cluster_usd`). A post-cascade
        fade that would trade into an active dense cluster is withdrawn (`fade_ready` False) and handed to the
        cascade-follow shadow desk as `cascade_follow_direction` (cascades continue, C244);
      * `o4`, `venue`, `flash_lender`, `flash_fee_bp`: O4 / Drift / Kamino 0 bp safety vetoes (`allowed` False
        means: post no NEW risk-adding quote).
    A final PULL_QUOTES action also sets `allowed` False. `reduce_only=True` or an exit `action` (HALT, FLATTEN,
    ...) is never gated."""
    max_age_ms = _w33_check_age(max_age_ms)
    ctx = {} if context is None else context
    symbol = _w33_symbol(signal, ctx)
    if _w33_risk_reducing(ctx):
        return _w33_result("hawkes_contagion_engine", symbol, True, (), _W33_ONE, {})
    now_ms = _w33_ts(_w33_get(ctx, "now_ms"))
    reasons = _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict)
    regime = _w33_get(signal, "regime")
    action = _w33_get(signal, "mm_quote_action")
    spread = _w33_val(_w33_get(signal, "mm_spread_multiplier"))
    if regime not in _W33_REGIMES or action not in _W33_ACTIONS or spread is None or spread <= _W33_ZERO:
        reasons.append("W33_INVALID_HAWKES_STATE")
        return _w33_result("hawkes_contagion_engine", symbol, False, reasons, _W33_ZERO, {})
    mult, state = _w33_unc(ctx, "poisson_bocpd", now_ms, max_age_ms, strict, reasons)
    r_idx = _W33_REGIMES.index(regime)
    a_idx = _W33_ACTIONS.index(action)
    if state == "CHANGEPOINT_TRIGGER":
        r_idx = min(r_idx + 1, len(_W33_REGIMES) - 1)
        a_idx = min(a_idx + 1, len(_W33_ACTIONS) - 1)
        spread = spread * _W33_TRIGGER_SPREAD_MULT
    elif state == "TRANSITION_WATCH":
        spread = spread * _W33_WATCH_SPREAD_MULT
    fade_ready = _w33_get(signal, "post_cascade_fade_ready") is True
    fade_dir = _w33_get(signal, "fade_direction")
    follow = None
    comps = {"poisson_bocpd": {"state": state, "multiplier": mult}}
    o2 = _w33_block(ctx, "o2", now_ms, max_age_ms, strict, reasons)
    if o2 is not None:
        active = _w33_get(o2, "active")
        cluster = _w33_val(_w33_get(o2, "cluster_usd"))
        floor = _w33_opt(o2, "min_cluster_usd", _W33_O2_MIN_CLUSTER_USD)
        if not isinstance(active, bool) or cluster is None or cluster < _W33_ZERO or floor is None or floor <= _W33_ZERO:
            reasons.append("W33_INVALID_O2")
        elif active and cluster >= floor and fade_ready:
            fade_ready = False
            follow = {"long": "short", "short": "long"}.get(fade_dir) if isinstance(fade_dir, str) else None
            comps["o2"] = {"cluster_usd": cluster, "fade_withdrawn": True}
    if _W33_ACTIONS[a_idx] == ACTION_PULL:
        reasons.append("W33_HAWKES_CRITICAL_PULL_QUOTES")
    return _w33_result("hawkes_contagion_engine", symbol, False, reasons, mult, comps,
                       escalated_regime=_W33_REGIMES[r_idx], escalated_quote_action=_W33_ACTIONS[a_idx],
                       spread_multiplier=spread, fade_ready=fade_ready, cascade_follow_direction=follow)
