"""APEX Wave 41-A (Pure Lane A): Regime-Switched Hierarchical Risk Parity + Online Hedge Meta-Ensemble.

Implements a frontier institutional meta-ensemble allocator in pure Python/NumPy
with exact ``Decimal`` portfolio weights on the wire:

  1. **Ledoit-Wolf Shrinkage + Hierarchical Risk Parity (HRP)** (López de Prado 2016):
     Analytical Ledoit-Wolf (2004) optimal shrinkage toward the scaled identity
     target, correlation-distance metric clustering, quasi-diagonalization, and
     recursive bisection with ZERO covariance matrix inversion, projected onto the
     bounded exact-``Decimal`` simplex (``sum == 1.000000``, ``min_w <= w_i <= max_w``).
  2. **Online Exponential-Weights (Hedge / Multiplicative Weights) Meta-Combiner**:
     Regret-minimizing online expert aggregation that dynamically reallocates
     capital across strategy sleeves as out-of-sample evidence arrives, with
     turnover penalty / hard turnover ceiling and causal drawdown brake.
  3. **Regime-Conditioned Overlay**:
     Scales directional sleeves down under elevated Mahalanobis turbulence /
     absorption-ratio stress or drawdown brake while keeping ``delta_neutral`` and
     ``zero_collateral`` sleeves 100% intact, routing freed directional budget to
     an explicit exact-``Decimal`` ``cash_reserve_weight``.
  4. **Deterministic ``prefix_sha256`` Online Ensemble Causality Proof**:
     Proves mutating future sleeve returns and turbulence at rows ``>= cut`` never
     alters earlier ensemble weights, while a deliberate leaky hindsight HRP
     negative control FAILS as expected.
  5. **Unified Snapshot Builder & Tamper-Evident Verifier**:
     ``build_frontier_ml_ensemble_snapshot(*, data_dir=None, now_ms=None)`` emits
     schema ``"apex.frontier_ml_ensemble.v1"`` with zero raw floats anywhere on
     the wire, strict viewer safety, and constant-time SHA-256 verification via
     ``verify_frontier_ml_ensemble_snapshot(doc)``.

Constitutional invariants:
  * ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``; zero ``apex.live`` imports.
  * Risk reductions (turbulence de-risking & drawdown brake) are never blocked.
  * Sealed holdouts strictly respected (``<= 2024-12-31`` dev window, ``data/m1_oos`` refused).
"""
from __future__ import annotations

import hashlib
import hmac
import math
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from apex.features.frontier_feature_store import (
    BINANCE_DEV_END,
    SEALED_FROM,
    _assert_viewer_safe,
    _fd,
    _iso_utc,
    _load_real_dev_bundle,
    _mutate_suffix,
    _normalize_now_ms,
    _regime_code_from_scores,
    _synthetic_fallback_inputs,
    _to_json_clean,
    build_feature_store_snapshot,
    build_unified_feature_matrix,
    canonical_json,
    compute_snapshot_sha256,
    resolve_data_dir,
)
from apex.ml.causal_meta_labeler import run_real_data_meta_validation
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional flags & constants
# ---------------------------------------------------------------------------
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.frontier_ml_ensemble.v1"
WAVE: str = "41-A"

WEIGHT_QUANT = Decimal("0.000001")
_ZERO = Decimal("0.000000")
_ONE = Decimal("1.000000")
_EPS = 1e-12

VALID_SLEEVE_CLASSES: frozenset[str] = frozenset({"directional", "delta_neutral", "zero_collateral"})
REGIME_DIRECTIONAL_SCALES: Dict[str, Decimal] = {
    "CALM": Decimal("1.000000"),
    "ELEVATED": Decimal("0.700000"),
    "TURBULENT": Decimal("0.400000"),
    "CRISIS": Decimal("0.150000"),
}


class EnsembleInputError(ValueError):
    """Fail-closed exception raised on non-finite, malformed, or infeasible ensemble inputs."""


# ---------------------------------------------------------------------------
# Fail-closed helpers & exact Decimal bounded-simplex projection
# ---------------------------------------------------------------------------
def _require_2d_finite(arr: Any, name: str, *, min_rows: int = 2, min_cols: int = 1) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim != 2 or a.shape[0] < min_rows or a.shape[1] < min_cols:
        raise EnsembleInputError(f"{name}: must be a 2D numeric array with shape >= ({min_rows}, {min_cols})")
    if not np.all(np.isfinite(a)):
        raise EnsembleInputError(f"{name}: contains NaN or Inf (fail closed)")
    return a


def _require_1d_finite(arr: Any, name: str, *, expected_len: Optional[int] = None) -> np.ndarray:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim != 1 or a.size == 0:
        raise EnsembleInputError(f"{name}: must be a non-empty 1D numeric array")
    if expected_len is not None and a.size != expected_len:
        raise EnsembleInputError(f"{name}: length {a.size} != expected {expected_len}")
    if not np.all(np.isfinite(a)):
        raise EnsembleInputError(f"{name}: contains NaN or Inf (fail closed)")
    return a


def _to_decimal_bound(value: Any, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise EnsembleInputError(f"{name}: bool/None is invalid")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, (int, str)):
        try:
            d = Decimal(str(value).strip())
        except Exception as exc:  # noqa: BLE001
            raise EnsembleInputError(f"{name}: invalid decimal") from exc
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise EnsembleInputError(f"{name}: non-finite float")
        d = Decimal(repr(value))
    else:
        raise EnsembleInputError(f"{name}: unsupported bound type")
    if not d.is_finite():
        raise EnsembleInputError(f"{name}: non-finite")
    return d.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)


def _validate_sleeve_names(sleeve_names: Sequence[str], n_cols: int) -> Tuple[str, ...]:
    names = tuple(str(s) for s in sleeve_names)
    if len(names) != n_cols or n_cols == 0:
        raise EnsembleInputError(f"sleeve_names length ({len(names)}) != n_cols ({n_cols})")
    if len(set(names)) != len(names) or any(not s.strip() for s in names):
        raise EnsembleInputError("sleeve_names must be non-empty and unique")
    return names


def project_bounded_simplex_decimal(
    raw_weights: Sequence[float],
    sleeve_names: Sequence[str],
    *,
    min_weight: Any = Decimal("0.000000"),
    max_weight: Any = Decimal("1.000000"),
) -> Dict[str, Decimal]:
    """Project raw weights onto {w: sum(w) == 1.000000, min_weight <= w_i <= max_weight} in exact Decimal."""
    w_arr = _require_1d_finite(raw_weights, "raw_weights")
    n = w_arr.size
    names = _validate_sleeve_names(sleeve_names, n)
    lo_d = _to_decimal_bound(min_weight, "min_weight")
    hi_d = _to_decimal_bound(max_weight, "max_weight")
    if lo_d < _ZERO or hi_d > _ONE or lo_d > hi_d:
        raise EnsembleInputError(f"Invalid weight bounds: min={lo_d}, max={hi_d}")
    if lo_d * Decimal(n) > _ONE or hi_d * Decimal(n) < _ONE:
        raise EnsembleInputError(f"Infeasible simplex bounds for n={n}: min={lo_d}, max={hi_d}")

    lo = float(lo_d)
    hi = float(hi_d)
    # Continuous water-filling projection: find shift tau such that sum(clip(w + tau, lo, hi)) == 1
    w = np.maximum(w_arr.copy(), 0.0)
    s = float(np.sum(w))
    w = (w / s) if s > _EPS else np.full(n, 1.0 / float(n), dtype=np.float64)

    left_tau = lo - float(np.max(w)) - 1.0
    right_tau = hi - float(np.min(w)) + 1.0
    for _ in range(80):
        mid = 0.5 * (left_tau + right_tau)
        cur = float(np.sum(np.clip(w + mid, lo, hi)))
        if cur < 1.0:
            left_tau = mid
        else:
            right_tau = mid
    proj = np.clip(w + 0.5 * (left_tau + right_tau), lo, hi)

    # Quantize to 6dp Decimal and reconcile any residual ulps strictly inside [lo_d, hi_d]
    decs = [
        max(lo_d, min(hi_d, Decimal(repr(float(v))).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)))
        for v in proj
    ]
    diff = _ONE - sum(decs, _ZERO)
    step = WEIGHT_QUANT if diff > _ZERO else -WEIGHT_QUANT
    ticks = int((abs(diff) / WEIGHT_QUANT).to_integral_value())

    if ticks > 0:
        # Order deterministically by available headroom then sleeve index
        for _ in range(ticks):
            best_idx = -1
            best_room = Decimal("-1")
            for idx in range(n):
                room = (hi_d - decs[idx]) if step > _ZERO else (decs[idx] - lo_d)
                if room >= WEIGHT_QUANT and room > best_room:
                    best_room = room
                    best_idx = idx
            if best_idx < 0:
                raise EnsembleInputError("Failed exact Decimal simplex reconciliation")
            decs[best_idx] = (decs[best_idx] + step).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)

    if sum(decs, _ZERO) != _ONE:
        raise EnsembleInputError("Exact Decimal simplex sum != 1.000000")
    return {name: val for name, val in zip(names, decs)}


def _digest_array(a: Any) -> str:
    arr = np.asarray(a, dtype=np.float64)
    finite = np.isfinite(arr)
    z = np.where(finite, arr, 0.0)
    z = np.where(z == 0.0, 0.0, z)
    h = hashlib.sha256()
    h.update(np.ascontiguousarray(finite).tobytes())
    h.update(np.ascontiguousarray(z, dtype="<f8").tobytes())
    h.update(str(arr.shape).encode("ascii"))
    return h.hexdigest()


# ---------------------------------------------------------------------------
# 1. Ledoit-Wolf Shrinkage + Hierarchical Risk Parity (HRP) Allocator
# ---------------------------------------------------------------------------
def ledoit_wolf_shrinkage_cov(
    returns_matrix: Any,
    *,
    shrinkage_override: Optional[float] = None,
) -> Tuple[np.ndarray, float]:
    """Ledoit-Wolf (2004) analytical shrinkage covariance toward scaled identity target F = mu * I."""
    R = _require_2d_finite(returns_matrix, "returns_matrix", min_rows=3, min_cols=1)
    t_obs, n_assets = R.shape
    X = R - np.mean(R, axis=0, keepdims=True)
    S = (X.T @ X) / float(t_obs)
    S = 0.5 * (S + S.T)

    mu = float(np.trace(S)) / float(n_assets)
    F = mu * np.eye(n_assets, dtype=np.float64)

    if shrinkage_override is not None:
        if not math.isfinite(shrinkage_override) or not (0.0 <= shrinkage_override <= 1.0):
            raise EnsembleInputError("shrinkage_override must be in [0, 1]")
        delta = float(shrinkage_override)
    else:
        # Exact Ledoit-Wolf (2004) finite-sample optimal shrinkage intensity
        delta_sq = float(np.sum((S - F) ** 2))
        if delta_sq <= 1e-18:
            delta = 1.0
        else:
            # beta_bar^2 = (1 / T^2) * sum_t || x_t x_t^T - S ||_F^2
            x_sq_norms = np.sum(X * X, axis=1)
            term1 = float(np.sum(x_sq_norms ** 2)) / float(t_obs * t_obs)
            term2 = float(np.sum(S * S)) / float(t_obs)
            beta_sq = max(term1 - term2, 0.0)
            delta = float(np.clip(beta_sq / delta_sq, 0.0, 1.0))

    shrunk = (1.0 - delta) * S + delta * F
    shrunk = 0.5 * (shrunk + shrunk.T)
    # Tiny numerical diagonal floor for zero-variance sleeves
    diag_floor = max(mu * 1e-8, 1e-12)
    shrunk = shrunk + diag_floor * np.eye(n_assets, dtype=np.float64)
    return shrunk, delta


def _single_linkage_quasi_diag(dist_matrix: np.ndarray) -> List[int]:
    """Deterministic single-linkage agglomerative clustering + recursive quasi-diagonal leaf order."""
    n = dist_matrix.shape[0]
    if n <= 1:
        return list(range(n))

    # Maintain active clusters: cluster_id -> list of original leaf indices
    clusters: Dict[int, List[int]] = {i: [i] for i in range(n)}
    # Pairwise single-linkage distances between active cluster IDs
    c_dist: Dict[Tuple[int, int], float] = {}
    for i in range(n):
        for j in range(i + 1, n):
            c_dist[(i, j)] = float(dist_matrix[i, j])

    next_id = n
    while len(clusters) > 1:
        # Deterministic tie-breaking by (distance, id_a, id_b)
        best_pair: Optional[Tuple[int, int]] = None
        best_d = float("inf")
        for (a, b), d in c_dist.items():
            if d < best_d - 1e-15 or (abs(d - best_d) <= 1e-15 and (best_pair is None or (a, b) < best_pair)):
                best_d = d
                best_pair = (a, b)
        assert best_pair is not None
        a, b = best_pair
        leaves_a = clusters.pop(a)
        leaves_b = clusters.pop(b)
        merged_leaves = leaves_a + leaves_b
        other_ids = sorted(clusters.keys())

        # Remove pairs involving a or b and compute new single-linkage distances
        new_dist: Dict[Tuple[int, int], float] = {}
        for (u, v), d in c_dist.items():
            if u not in (a, b) and v not in (a, b):
                new_dist[(u, v)] = d
        for o in other_ids:
            da = c_dist[(min(a, o), max(a, o))]
            db = c_dist[(min(b, o), max(b, o))]
            new_dist[(o, next_id)] = min(da, db)

        clusters[next_id] = merged_leaves
        c_dist = new_dist
        next_id += 1

    only_root = next(iter(clusters.values()))
    return list(only_root)


def _cluster_ivp_variance(cov: np.ndarray, indices: Sequence[int]) -> float:
    sub = cov[np.ix_(indices, indices)]
    diag = np.maximum(np.diag(sub), 1e-12)
    inv_diag = 1.0 / diag
    ivp_w = inv_diag / float(np.sum(inv_diag))
    return float(ivp_w @ sub @ ivp_w)


@dataclass(frozen=True)
class HRPAllocation:
    """Exact-Decimal HRP allocation result."""

    weights: Dict[str, Decimal]
    cluster_order: Tuple[str, ...]
    shrinkage_intensity: Decimal
    portfolio_vol_ann: Decimal
    effective_n_sleeves: Decimal


def compute_hrp_weights(
    returns_matrix: Any,
    sleeve_names: Sequence[str],
    *,
    min_weight: Any = Decimal("0.000000"),
    max_weight: Any = Decimal("0.450000"),
    shrinkage_override: Optional[float] = None,
    periods_per_year: float = 365.0,
) -> HRPAllocation:
    """Compute Hierarchical Risk Parity weights with Ledoit-Wolf shrinkage and exact Decimal simplex caps."""
    R = _require_2d_finite(returns_matrix, "returns_matrix", min_rows=3, min_cols=1)
    n_assets = R.shape[1]
    names = _validate_sleeve_names(sleeve_names, n_assets)

    cov, delta = ledoit_wolf_shrinkage_cov(R, shrinkage_override=shrinkage_override)
    std = np.sqrt(np.maximum(np.diag(cov), 1e-12))
    corr = cov / np.outer(std, std)
    corr = np.clip(0.5 * (corr + corr.T), -1.0, 1.0)
    np.fill_diagonal(corr, 1.0)

    # Correlation distance matrix: d_ij = sqrt(0.5 * (1 - rho_ij))
    dist = np.sqrt(np.maximum(0.5 * (1.0 - corr), 0.0))
    np.fill_diagonal(dist, 0.0)

    order = _single_linkage_quasi_diag(dist)
    raw_w = np.ones(n_assets, dtype=np.float64)

    # Iterative recursive bisection (no covariance inversion)
    clusters: List[List[int]] = [list(order)]
    while clusters:
        next_clusters: List[List[int]] = []
        for cl in clusters:
            if len(cl) <= 1:
                continue
            mid = len(cl) // 2
            left = cl[:mid]
            right = cl[mid:]
            v_left = _cluster_ivp_variance(cov, left)
            v_right = _cluster_ivp_variance(cov, right)
            denom = v_left + v_right
            alpha = (1.0 - v_left / denom) if denom > _EPS else 0.5
            raw_w[left] *= alpha
            raw_w[right] *= (1.0 - alpha)
            if len(left) > 1:
                next_clusters.append(left)
            if len(right) > 1:
                next_clusters.append(right)
        clusters = next_clusters

    dec_weights = project_bounded_simplex_decimal(
        raw_w,
        names,
        min_weight=min_weight,
        max_weight=max_weight,
    )
    w_vec = np.array([float(dec_weights[nm]) for nm in names], dtype=np.float64)
    port_var = float(w_vec @ cov @ w_vec)
    port_vol_ann = math.sqrt(max(port_var, 0.0) * float(periods_per_year))
    hhi = float(np.sum(w_vec ** 2))
    eff_n = (1.0 / hhi) if hhi > _EPS else float(n_assets)

    return HRPAllocation(
        weights=dec_weights,
        cluster_order=tuple(names[i] for i in order),
        shrinkage_intensity=_fd(delta, 6) or _ZERO,
        portfolio_vol_ann=_fd(port_vol_ann, 6) or _ZERO,
        effective_n_sleeves=_fd(eff_n, 6) or _ONE,
    )


# ---------------------------------------------------------------------------
# 2. Online Exponential-Weights (Hedge) Regret-Minimizing Meta-Combiner
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class HedgeStepReceipt:
    """Audit record for one causal step of the Online Hedge Meta-Combiner."""

    step: int
    weights_before: Dict[str, Decimal]
    weights_after: Dict[str, Decimal]
    portfolio_return: Decimal
    one_way_turnover: Decimal
    equity_curve: Decimal
    drawdown: Decimal
    drawdown_brake_scale: Decimal
    cumulative_regret: Decimal


class OnlineHedgeCombiner:
    """Causal Exponential-Weights (Hedge) Meta-Combiner with turnover cap & drawdown brake."""

    def __init__(
        self,
        sleeve_names: Sequence[str],
        *,
        initial_weights: Optional[Mapping[str, Any]] = None,
        learning_rate: float = 0.35,
        reward_scale: float = 0.03,
        turnover_penalty: float = 0.30,
        max_turnover_per_step: float = 0.10,
        min_weight: Any = Decimal("0.000000"),
        max_weight: Any = Decimal("0.500000"),
        dd_soft: float = 0.05,
        dd_hard: float = 0.12,
        min_brake_scale: float = 0.20,
    ) -> None:
        self.sleeve_names = _validate_sleeve_names(sleeve_names, len(sleeve_names))
        self.n_sleeves = len(self.sleeve_names)
        if not math.isfinite(learning_rate) or learning_rate <= 0.0:
            raise EnsembleInputError("learning_rate must be finite and > 0")
        if not math.isfinite(reward_scale) or reward_scale <= 0.0:
            raise EnsembleInputError("reward_scale must be finite and > 0")
        if not math.isfinite(turnover_penalty) or not (0.0 <= turnover_penalty < 1.0):
            raise EnsembleInputError("turnover_penalty must lie in [0, 1)")
        if not math.isfinite(max_turnover_per_step) or not (0.0 < max_turnover_per_step <= 1.0):
            raise EnsembleInputError("max_turnover_per_step must lie in (0, 1]")
        if not (0.0 < dd_soft < dd_hard < 1.0):
            raise EnsembleInputError("Must satisfy 0 < dd_soft < dd_hard < 1")
        if not math.isfinite(min_brake_scale) or not (0.0 <= min_brake_scale <= 1.0):
            raise EnsembleInputError("min_brake_scale must lie in [0, 1]")

        self.learning_rate = float(learning_rate)
        self.reward_scale = float(reward_scale)
        self.turnover_penalty = float(turnover_penalty)
        self.max_turnover_per_step = float(max_turnover_per_step)
        self.min_weight = _to_decimal_bound(min_weight, "min_weight")
        self.max_weight = _to_decimal_bound(max_weight, "max_weight")
        self.dd_soft = float(dd_soft)
        self.dd_hard = float(dd_hard)
        self.min_brake_scale = float(min_brake_scale)

        if initial_weights is not None:
            raw_init = [float(initial_weights[nm]) for nm in self.sleeve_names]
        else:
            raw_init = [1.0 / float(self.n_sleeves)] * self.n_sleeves
        self.weights: Dict[str, Decimal] = project_bounded_simplex_decimal(
            raw_init, self.sleeve_names, min_weight=self.min_weight, max_weight=self.max_weight
        )

        self.step_count: int = 0
        self.equity: float = 1.0
        self.peak_equity: float = 1.0
        self.drawdown: float = 0.0
        self.brake_scale: Decimal = _ONE
        self.cum_ensemble_return: float = 0.0
        self.cum_sleeve_returns: np.ndarray = np.zeros(self.n_sleeves, dtype=np.float64)
        self.total_turnover: float = 0.0
        self.history: List[HedgeStepReceipt] = []

    def _compute_brake_scale(self, dd: float) -> Decimal:
        if dd <= self.dd_soft:
            return _ONE
        if dd >= self.dd_hard:
            return _fd(self.min_brake_scale, 6) or _ZERO
        frac = (dd - self.dd_soft) / (self.dd_hard - self.dd_soft)
        scale = 1.0 - frac * (1.0 - self.min_brake_scale)
        return _fd(max(self.min_brake_scale, min(1.0, scale)), 6) or _ZERO

    def step(
        self,
        sleeve_returns: Mapping[str, float] | Sequence[float],
        *,
        anchor_weights: Optional[Mapping[str, Any]] = None,
        anchor_blend: float = 0.0,
    ) -> HedgeStepReceipt:
        """Advance one causal period: realize return under current weights, then update weights for next step."""
        if isinstance(sleeve_returns, Mapping):
            r_vec = _require_1d_finite([sleeve_returns[nm] for nm in self.sleeve_names], "sleeve_returns", expected_len=self.n_sleeves)
        else:
            r_vec = _require_1d_finite(sleeve_returns, "sleeve_returns", expected_len=self.n_sleeves)
        if not math.isfinite(anchor_blend) or not (0.0 <= anchor_blend <= 1.0):
            raise EnsembleInputError("anchor_blend must lie in [0, 1]")

        w_before_dict = dict(self.weights)
        w_before = np.array([float(w_before_dict[nm]) for nm in self.sleeve_names], dtype=np.float64)

        # 1. Realize portfolio return strictly under pre-step causal weights w_t
        port_ret = float(np.dot(w_before, r_vec))
        self.equity = max(self.equity * (1.0 + max(port_ret, -0.999999)), 1e-9)
        self.peak_equity = max(self.peak_equity, self.equity)
        self.drawdown = max(0.0, 1.0 - self.equity / self.peak_equity)
        self.brake_scale = self._compute_brake_scale(self.drawdown)

        self.cum_ensemble_return += port_ret
        self.cum_sleeve_returns = self.cum_sleeve_returns + r_vec
        regret = float(np.max(self.cum_sleeve_returns) - self.cum_ensemble_return)

        # 2. Multiplicative weights (Hedge) update with bounded reward scaling
        g = np.clip(r_vec / self.reward_scale, -1.0, 1.0)
        log_w = np.log(np.maximum(w_before, 1e-12)) + self.learning_rate * g
        log_w -= float(np.max(log_w))
        w_hedge = np.exp(log_w)
        w_hedge /= float(np.sum(w_hedge))

        # Optional blend with causal HRP structural anchor prior
        if anchor_weights is not None and anchor_blend > 0.0:
            w_anc = _require_1d_finite([float(anchor_weights[nm]) for nm in self.sleeve_names], "anchor_weights", expected_len=self.n_sleeves)
            w_anc = w_anc / max(float(np.sum(w_anc)), _EPS)
            w_hedge = (1.0 - anchor_blend) * w_hedge + anchor_blend * w_anc

        # 3. Turnover-penalized shrinkage & bounded simplex projection
        w_shrunk = (1.0 - self.turnover_penalty) * w_hedge + self.turnover_penalty * w_before
        proj_dict = project_bounded_simplex_decimal(
            w_shrunk, self.sleeve_names, min_weight=self.min_weight, max_weight=self.max_weight
        )
        w_proj = np.array([float(proj_dict[nm]) for nm in self.sleeve_names], dtype=np.float64)

        # Hard one-way turnover ceiling (convex blend with w_before preserves simplex & bounds!)
        raw_to = 0.5 * float(np.sum(np.abs(w_proj - w_before)))
        if raw_to > self.max_turnover_per_step + 1e-12:
            lam = self.max_turnover_per_step / raw_to
            w_capped = (1.0 - lam) * w_before + lam * w_proj
            proj_dict = project_bounded_simplex_decimal(
                w_capped, self.sleeve_names, min_weight=self.min_weight, max_weight=self.max_weight
            )
            w_proj = np.array([float(proj_dict[nm]) for nm in self.sleeve_names], dtype=np.float64)

        actual_to = 0.5 * float(np.sum(np.abs(w_proj - w_before)))
        self.total_turnover += actual_to
        self.weights = proj_dict
        self.step_count += 1

        receipt = HedgeStepReceipt(
            step=self.step_count,
            weights_before=w_before_dict,
            weights_after=dict(self.weights),
            portfolio_return=_fd(port_ret, 6) or _ZERO,
            one_way_turnover=_fd(actual_to, 6) or _ZERO,
            equity_curve=_fd(self.equity, 6) or _ZERO,
            drawdown=_fd(self.drawdown, 6) or _ZERO,
            drawdown_brake_scale=self.brake_scale,
            cumulative_regret=_fd(regret, 6) or _ZERO,
        )
        self.history.append(receipt)
        return receipt

    def theoretical_regret_bound(self) -> Decimal:
        """Exact Hoeffding/Hedge regret upper bound for rewards in [-1, 1] (width=2 -> (b-a)^2/8 = 0.5)."""
        t = max(1, self.step_count)
        bound = self.reward_scale * (
            math.log(max(self.n_sleeves, 2)) / self.learning_rate + 0.5 * self.learning_rate * float(t)
        )
        return _fd(bound, 6) or _ZERO


# ---------------------------------------------------------------------------
# 3. Regime-Conditioned Overlay (scales directional, protects delta-neutral/zero-collateral)
# ---------------------------------------------------------------------------
def apply_regime_overlay(
    base_weights: Mapping[str, Decimal],
    sleeve_classes: Mapping[str, str],
    *,
    turbulence_zscore: float = 0.0,
    absorption_ratio_shift: float = 0.0,
    drawdown_brake_scale: Decimal = _ONE,
    regime_state: Optional[str] = None,
) -> Dict[str, Any]:
    """Scale directional sleeves under elevated turbulence/drawdown while preserving delta-neutral & zero-collateral sleeves."""
    if not base_weights:
        raise EnsembleInputError("base_weights must be non-empty")
    if not math.isfinite(turbulence_zscore) or not math.isfinite(absorption_ratio_shift):
        raise EnsembleInputError("Regime telemetry contains NaN or Inf (fail closed)")
    if not isinstance(drawdown_brake_scale, Decimal) or not drawdown_brake_scale.is_finite():
        raise EnsembleInputError("drawdown_brake_scale must be a finite Decimal")
    if drawdown_brake_scale < _ZERO or drawdown_brake_scale > _ONE:
        raise EnsembleInputError("drawdown_brake_scale must lie in [0, 1]")

    names = sorted(base_weights.keys())
    clean_base: Dict[str, Decimal] = {}
    for nm in names:
        w = _to_decimal_bound(base_weights[nm], f"base_weights[{nm}]")
        if w < _ZERO:
            raise EnsembleInputError(f"Negative weight for sleeve {nm}")
        cls = sleeve_classes.get(nm, "directional")
        if cls not in VALID_SLEEVE_CLASSES:
            raise EnsembleInputError(f"Invalid sleeve class '{cls}' for sleeve {nm}")
        clean_base[nm] = w

    if sum(clean_base.values(), _ZERO) != _ONE:
        raise EnsembleInputError(f"base_weights must sum to 1.000000 (got {sum(clean_base.values(), _ZERO)})")

    if regime_state is None:
        reg_label, _ = _regime_code_from_scores(turbulence_zscore, absorption_ratio_shift)
    else:
        if regime_state not in REGIME_DIRECTIONAL_SCALES:
            raise EnsembleInputError(f"Invalid regime_state: {regime_state}")
        reg_label = regime_state

    regime_dir_scale = REGIME_DIRECTIONAL_SCALES[reg_label]
    effective_dir_scale = min(regime_dir_scale, drawdown_brake_scale).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)

    deployed: Dict[str, Decimal] = {}
    dir_base_total = _ZERO
    dir_deployed_total = _ZERO
    neutral_total = _ZERO

    for nm in names:
        cls = sleeve_classes.get(nm, "directional")
        w0 = clean_base[nm]
        if cls in ("delta_neutral", "zero_collateral"):
            # Never scale down delta-neutral or zero-collateral sleeves under directional turbulence!
            deployed[nm] = w0
            neutral_total += w0
        else:
            w_adj = (w0 * effective_dir_scale).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)
            deployed[nm] = w_adj
            dir_base_total += w0
            dir_deployed_total += w_adj

    gross_deployed = sum(deployed.values(), _ZERO).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)
    cash_reserve = (_ONE - gross_deployed).quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN)
    if cash_reserve < _ZERO:
        raise EnsembleInputError("Overlay conservation failure: negative cash reserve")

    return {
        "regime_state": reg_label,
        "turbulence_zscore": _fd(turbulence_zscore, 6),
        "absorption_ratio_shift": _fd(absorption_ratio_shift, 6),
        "regime_directional_scale": regime_dir_scale,
        "drawdown_brake_scale": drawdown_brake_scale.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
        "effective_directional_scale": effective_dir_scale,
        "base_weights": clean_base,
        "deployed_weights": deployed,
        "cash_reserve_weight": cash_reserve,
        "gross_deployed_weight": gross_deployed,
        "directional_base_weight": dir_base_total.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
        "directional_deployed_weight": dir_deployed_total.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
        "protected_non_directional_weight": neutral_total.quantize(WEIGHT_QUANT, rounding=ROUND_HALF_EVEN),
        "sleeve_classes": {nm: sleeve_classes.get(nm, "directional") for nm in names},
    }


# ---------------------------------------------------------------------------
# 4. Online Causal HRP + Hedge + Regime Rollout & prefix_sha256 Proof
# ---------------------------------------------------------------------------
def run_causal_ensemble_backtest(
    sleeve_returns: np.ndarray,
    sleeve_names: Sequence[str],
    sleeve_classes: Mapping[str, str],
    turbulence_zscore: np.ndarray,
    absorption_ratio_shift: np.ndarray,
    *,
    hrp_window: int = 40,
    hrp_rebalance_every: int = 5,
    min_weight: Decimal = Decimal("0.050000"),
    max_weight: Decimal = Decimal("0.450000"),
    learning_rate: float = 0.35,
    turnover_penalty: float = 0.30,
    max_turnover_per_step: float = 0.10,
) -> Dict[str, Any]:
    """Strictly causal sequential rollout: at step t uses ONLY history [0..t-1] + regime[t-1]."""
    R = _require_2d_finite(sleeve_returns, "sleeve_returns", min_rows=hrp_window + 5, min_cols=2)
    t_len, n_sleeves = R.shape
    names = _validate_sleeve_names(sleeve_names, n_sleeves)
    tz = _require_1d_finite(turbulence_zscore, "turbulence_zscore", expected_len=t_len)
    ars = _require_1d_finite(absorption_ratio_shift, "absorption_ratio_shift", expected_len=t_len)

    init_hrp = compute_hrp_weights(R[:hrp_window], names, min_weight=min_weight, max_weight=max_weight)
    combiner = OnlineHedgeCombiner(
        names,
        initial_weights=init_hrp.weights,
        learning_rate=learning_rate,
        turnover_penalty=turnover_penalty,
        max_turnover_per_step=max_turnover_per_step,
        min_weight=min_weight,
        max_weight=max_weight,
    )

    weight_trace = np.zeros((t_len, n_sleeves + 1), dtype=np.float64)  # deployed sleeve weights + cash
    ens_returns = np.zeros(t_len, dtype=np.float64)
    latest_hrp = init_hrp
    latest_overlay: Optional[Dict[str, Any]] = None

    for t in range(hrp_window, t_len):
        # Refresh HRP anchor strictly on trailing past window [t - hrp_window .. t - 1]
        if (t - hrp_window) % max(1, hrp_rebalance_every) == 0:
            latest_hrp = compute_hrp_weights(
                R[t - hrp_window:t], names, min_weight=min_weight, max_weight=max_weight
            )
        # Apply regime overlay strictly using causal prior telemetry (t - 1) before observing R[t]
        overlay = apply_regime_overlay(
            combiner.weights,
            sleeve_classes,
            turbulence_zscore=float(tz[t - 1]),
            absorption_ratio_shift=float(ars[t - 1]),
            drawdown_brake_scale=combiner.brake_scale,
        )
        latest_overlay = overlay
        dep_vec = np.array([float(overlay["deployed_weights"][nm]) for nm in names], dtype=np.float64)
        weight_trace[t, :n_sleeves] = dep_vec
        weight_trace[t, n_sleeves] = float(overlay["cash_reserve_weight"])
        ens_returns[t] = float(np.dot(dep_vec, R[t]))

        # Advance Hedge combiner with realized R[t] and causal HRP anchor
        combiner.step(R[t], anchor_weights=latest_hrp.weights, anchor_blend=0.15)

    active_r = ens_returns[hrp_window:]
    eq = np.cumprod(1.0 + np.clip(active_r, -0.999999, None))
    peak = np.maximum.accumulate(np.concatenate(([1.0], eq)))[1:]
    max_dd = float(np.max(1.0 - eq / peak)) if eq.size else 0.0
    sd = float(np.std(active_r, ddof=1)) if active_r.size >= 3 else 0.0
    sharpe = (float(np.mean(active_r)) / sd * math.sqrt(365.0)) if sd > _EPS else None
    final_receipt = combiner.history[-1]

    return {
        "weight_trace": weight_trace,
        "ensemble_returns": ens_returns,
        "latest_hrp": latest_hrp,
        "latest_overlay": latest_overlay,
        "combiner": combiner,
        "summary_decimal": {
            "active_periods": int(active_r.size),
            "hrp_window": int(hrp_window),
            "total_return": _fd(float(eq[-1] - 1.0) if eq.size else 0.0, 6),
            "annualized_sharpe": _fd(sharpe, 6),
            "max_drawdown": _fd(max_dd, 6),
            "mean_step_turnover": _fd(combiner.total_turnover / max(combiner.step_count, 1), 6),
            "cumulative_regret": final_receipt.cumulative_regret,
            "theoretical_regret_bound": combiner.theoretical_regret_bound(),
            "final_drawdown_brake_scale": combiner.brake_scale,
        },
    }


def _leaky_hindsight_hrp_weights(R: np.ndarray, names: Sequence[str], min_w: Decimal, max_w: Decimal) -> np.ndarray:
    """Deliberate leaky negative control: fits full-sample HRP over [0..T-1] and applies retroactively."""
    full_hrp = compute_hrp_weights(R, names, min_weight=min_w, max_weight=max_w)
    w = np.array([float(full_hrp.weights[nm]) for nm in names], dtype=np.float64)
    return np.tile(w, (R.shape[0], 1))


def verify_ensemble_causality(
    sleeve_returns: np.ndarray,
    sleeve_names: Sequence[str],
    sleeve_classes: Mapping[str, str],
    turbulence_zscore: np.ndarray,
    absorption_ratio_shift: np.ndarray,
    *,
    hrp_window: int = 40,
    cut_frac: float = 0.65,
    min_weight: Decimal = Decimal("0.050000"),
    max_weight: Decimal = Decimal("0.450000"),
    seed: int = 4141,
    origin: str = "SYNTHETIC",
) -> Dict[str, Any]:
    """Prove mutating sleeve returns & regime telemetry at >= cut leaves pre-cut ensemble weights bit-identical."""
    R = _require_2d_finite(sleeve_returns, "sleeve_returns", min_rows=hrp_window + 10, min_cols=2)
    t_len = R.shape[0]
    cut = max(hrp_window + 5, min(t_len - 3, int(t_len * cut_frac)))

    base_res = run_causal_ensemble_backtest(
        R, sleeve_names, sleeve_classes, turbulence_zscore, absorption_ratio_shift,
        hrp_window=hrp_window, min_weight=min_weight, max_weight=max_weight,
    )
    R_mut = _mutate_suffix(R, cut, seed + 1)
    tz_mut = _mutate_suffix(turbulence_zscore, cut, seed + 2)
    ars_mut = _mutate_suffix(absorption_ratio_shift, cut, seed + 3)

    mut_res = run_causal_ensemble_backtest(
        R_mut, sleeve_names, sleeve_classes, tz_mut, ars_mut,
        hrp_window=hrp_window, min_weight=min_weight, max_weight=max_weight,
    )

    d0 = _digest_array(base_res["weight_trace"][:cut])
    d1 = _digest_array(mut_res["weight_trace"][:cut])

    # Deliberate leaky negative control: full-sample hindsight HRP applied retroactively
    # Perturb scale asymmetrically in suffix so covariance shifts non-trivially
    R_nc = R_mut.copy()
    R_nc[cut:, 0] = R_nc[cut:, 0] * 3.5 + 0.02
    nc0 = _digest_array(_leaky_hindsight_hrp_weights(R, sleeve_names, min_weight, max_weight)[:cut])
    nc1 = _digest_array(_leaky_hindsight_hrp_weights(R_nc, sleeve_names, min_weight, max_weight)[:cut])
    neg_detected = nc0 != nc1

    active_rows = int(np.sum(np.sum(np.abs(base_res["weight_trace"][:cut]), axis=1) > 0.0))
    vacuous = active_rows == 0

    return {
        "passed": bool(d0 == d1 and neg_detected and not vacuous),
        "prefix_rows": int(cut),
        "total_rows": int(t_len),
        "active_prefix_rows": active_rows,
        "prefix_sha256": d0,
        "shuffled_prefix_sha256": d1,
        "vacuous": bool(vacuous),
        "negative_control_detected": bool(neg_detected),
        "negative_control_base_sha256": nc0,
        "negative_control_mutated_sha256": nc1,
        "proof_input_origin": origin,
    }


# ---------------------------------------------------------------------------
# 5. Construct Real Pre-Holdout Multi-Sleeve Panel & Unified Snapshot
# ---------------------------------------------------------------------------
def _build_pre_holdout_sleeve_panel(
    data_dir: Optional[Any],
    *,
    _preloaded_bundle: Optional[Mapping[str, Any]] = None,
    _preloaded_feat_df: Optional[Any] = None,
) -> Dict[str, Any]:
    """Build 5 strictly causal paper-shadow strategy sleeve returns from pre-holdout data (<= 2024-12-31)."""
    if _preloaded_bundle is not None:
        bundle = dict(_preloaded_bundle)
    else:
        resolved = resolve_data_dir(data_dir)
        bundle = _load_real_dev_bundle(resolved, symbol="ETH", benchmark="BTC", dev_end=BINANCE_DEV_END)
    if bundle is not None:
        origin = "REAL_DATA_PRE_HOLDOUT"
        inp = bundle["inputs"]
    else:
        origin = "SYNTHETIC_FALLBACK"
        inp = _synthetic_fallback_inputs(n=260, seed=4149)

    feat_df = _preloaded_feat_df if _preloaded_feat_df is not None else build_unified_feature_matrix(**dict(inp))
    c = np.asarray(inp["close_px"], dtype=np.float64)
    bc = np.asarray(inp["btc_close"], dtype=np.float64)
    n = c.size

    r_eth = np.zeros(n, dtype=np.float64)
    r_btc = np.zeros(n, dtype=np.float64)
    r_eth[1:] = c[1:] / c[:-1] - 1.0
    r_btc[1:] = bc[1:] / bc[:-1] - 1.0

    # Strictly causal lagged signals (position decided at t-1 earns return at t; minus conservative cost on flips)
    roc20 = np.nan_to_num(feat_df["roc_20"].to_numpy(dtype=np.float64), nan=0.0)
    roc5 = np.nan_to_num(feat_df["roc_5"].to_numpy(dtype=np.float64), nan=0.0)
    fund_ann = np.nan_to_num(feat_df["funding_annualized"].to_numpy(dtype=np.float64), nan=0.0)
    vrp = np.nan_to_num(feat_df["vrp_spread"].to_numpy(dtype=np.float64), nan=0.0)
    beta_btc = np.nan_to_num(feat_df["btc_beta"].to_numpy(dtype=np.float64), nan=1.0)
    imb = np.nan_to_num(feat_df["l2_imbalance"].to_numpy(dtype=np.float64), nan=0.0)

    def _lag(x: np.ndarray) -> np.ndarray:
        return np.concatenate(([0.0], x[:-1]))

    # 5 heterogeneous sleeves spanning directional, delta-neutral, and zero-collateral profiles
    pos_trend = np.sign(_lag(roc20))
    pos_mr = -np.sign(_lag(roc5))
    pos_micro = np.sign(_lag(imb))

    r_trend = pos_trend * r_eth - 0.00065 * np.abs(np.diff(np.concatenate(([0.0], pos_trend))))
    r_mr = pos_mr * r_eth - 0.00065 * np.abs(np.diff(np.concatenate(([0.0], pos_mr))))
    # Delta-neutral funding carry sleeve: earns daily funding rate when lagged funding > 0 (short perp + long spot)
    r_carry = np.where(_lag(fund_ann) > 0.0, _lag(fund_ann) / 365.0, 0.0) - 0.00015 * np.abs(
        np.diff(np.concatenate(([0.0], (_lag(fund_ann) > 0.0).astype(np.float64))))
    )
    # Delta-neutral BTC-hedged residual alpha sleeve
    r_resid = pos_micro * (r_eth - np.clip(_lag(beta_btc), 0.2, 2.5) * r_btc) * 0.5
    # Zero-collateral VRP / cross-venue spread shadow sleeve (low vol, non-directional)
    r_vrp_arb = np.where(_lag(vrp) > 0.0, np.clip(_lag(vrp) / 365.0, 0.0, 0.004) - 0.25 * np.abs(r_btc) * 0.1, 0.0)

    # Slice after feature warmup so all sleeve series & regime scores are populated
    start = min(65, max(0, n - 90))
    sleeve_names = (
        "trend_momentum",
        "short_horizon_reversion",
        "funding_carry_neutral",
        "btc_residual_neutral",
        "vrp_zero_collateral",
    )
    sleeve_classes = {
        "trend_momentum": "directional",
        "short_horizon_reversion": "directional",
        "funding_carry_neutral": "delta_neutral",
        "btc_residual_neutral": "delta_neutral",
        "vrp_zero_collateral": "zero_collateral",
    }
    R = np.column_stack([r_trend, r_mr, r_carry, r_resid, r_vrp_arb])[start:]
    tz = np.nan_to_num(feat_df["turbulence_zscore"].to_numpy(dtype=np.float64)[start:], nan=0.0)
    ars = np.nan_to_num(feat_df["absorption_ratio_shift"].to_numpy(dtype=np.float64)[start:], nan=0.0)

    return {
        "origin": origin,
        "sleeve_names": sleeve_names,
        "sleeve_classes": sleeve_classes,
        "returns_matrix": R,
        "turbulence_zscore": tz,
        "absorption_ratio_shift": ars,
    }


def build_frontier_ml_ensemble_snapshot(
    *,
    data_dir: Any = None,
    now_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Build unified Wave 41-A snapshot (schema ``apex.frontier_ml_ensemble.v1``), zero floats, SHA-256 sealed."""
    ts_ms = _normalize_now_ms(now_ms)
    resolved = resolve_data_dir(data_dir)
    # Wave 41-F: once resolution finds no lake, the sub-builders must not re-discover one (an explicit empty or missing
    # directory means offline). ``""`` resolves to None without discovery; a resolved directory is passed through unchanged.
    sub_dir: Any = resolved if resolved is not None else ""
    bundle = _load_real_dev_bundle(resolved, symbol="ETH", benchmark="BTC", dev_end=BINANCE_DEV_END)
    shared_feat_df = build_unified_feature_matrix(**dict(bundle["inputs"])) if bundle is not None else None

    fs_snap = build_feature_store_snapshot(
        data_dir=sub_dir,
        now_ms=ts_ms,
        _preloaded_bundle=bundle,
        _preloaded_feat_df=shared_feat_df,
    )
    ml_report = run_real_data_meta_validation(
        data_dir=sub_dir,
        _preloaded_bundle=bundle,
        _preloaded_feat_df=shared_feat_df,
    )
    panel = _build_pre_holdout_sleeve_panel(
        sub_dir,
        _preloaded_bundle=bundle,
        _preloaded_feat_df=shared_feat_df,
    )

    min_w = Decimal("0.050000")
    max_w = Decimal("0.450000")
    bt = run_causal_ensemble_backtest(
        panel["returns_matrix"],
        panel["sleeve_names"],
        panel["sleeve_classes"],
        panel["turbulence_zscore"],
        panel["absorption_ratio_shift"],
        hrp_window=40,
        min_weight=min_w,
        max_weight=max_w,
    )
    ens_proof = verify_ensemble_causality(
        panel["returns_matrix"],
        panel["sleeve_names"],
        panel["sleeve_classes"],
        panel["turbulence_zscore"],
        panel["absorption_ratio_shift"],
        hrp_window=40,
        min_weight=min_w,
        max_weight=max_w,
        origin=panel["origin"],
    )

    latest_hrp: HRPAllocation = bt["latest_hrp"]
    latest_overlay = bt["latest_overlay"]

    all_proofs_passed = bool(
        fs_snap["causality_proof"]["passed"]
        and ml_report["causality_proof"]["passed"]
        and ml_report["purged_kfold_isolation"]["passed"]
        and ens_proof["passed"]
    )

    doc: Dict[str, Any] = {
        "schema": SCHEMA,
        "wave": WAVE,
        "generated_at_ms": ts_ms,
        "generated_at_utc": _iso_utc(ts_ms),
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "data_origin": panel["origin"],
        "constitutional": {
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "execution_mode": EXECUTION_MODE,
            "sealed_holdouts_respected": True,
            "sealed_from": SEALED_FROM,
            "binance_dev_end": BINANCE_DEV_END.strftime("%Y-%m-%d"),
            "registry_trials": int(REGISTRY_TRIALS),
            "all_causal_proofs_passed": all_proofs_passed,
        },
        "feature_store": {
            "schema": fs_snap["schema"],
            "data_origin": fs_snap["data_origin"],
            "symbol": fs_snap["symbol"],
            "benchmark": fs_snap["benchmark"],
            "rows_computed": fs_snap["rows_computed"],
            "total_features": fs_snap["total_features"],
            "family_count": fs_snap["family_count"],
            "latest_regime_state": fs_snap["latest_regime_state"],
            "latest_utc_session": fs_snap["latest_utc_session"],
            "sources_loaded": fs_snap["sources_loaded"],
            "families": fs_snap["families"],
            "data_lake_catalog": fs_snap["data_lake_catalog"],
            "causality_proof": fs_snap["causality_proof"],
        },
        "causal_meta_labeler": ml_report,
        "frontier_meta_ensemble": {
            "sleeve_names": list(panel["sleeve_names"]),
            "sleeve_classes": dict(panel["sleeve_classes"]),
            "hrp_allocation": {
                "weights": latest_hrp.weights,
                "cluster_order": list(latest_hrp.cluster_order),
                "shrinkage_intensity": latest_hrp.shrinkage_intensity,
                "portfolio_vol_ann": latest_hrp.portfolio_vol_ann,
                "effective_n_sleeves": latest_hrp.effective_n_sleeves,
                "min_weight_cap": min_w,
                "max_weight_cap": max_w,
            },
            "online_hedge": bt["summary_decimal"],
            "regime_overlay": latest_overlay,
            "causality_proof": ens_proof,
        },
    }

    _assert_viewer_safe(doc)
    clean_doc = _to_json_clean(doc)
    clean_doc["snapshot_sha256"] = compute_snapshot_sha256(clean_doc)
    return clean_doc


def _contains_raw_float(obj: Any) -> bool:
    if isinstance(obj, float):
        return True
    if isinstance(obj, Mapping):
        return any(_contains_raw_float(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(_contains_raw_float(v) for v in obj)
    return False


def verify_frontier_ml_ensemble_snapshot(doc: Mapping[str, Any]) -> bool:
    """Verify schema ``apex.frontier_ml_ensemble.v1``, zero raw floats, viewer safety & SHA-256."""
    if not isinstance(doc, Mapping) or doc.get("schema") != SCHEMA:
        return False
    if _contains_raw_float(doc):
        return False
    expected = doc.get("snapshot_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    try:
        _assert_viewer_safe(doc)
        actual = compute_snapshot_sha256(doc)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(actual, expected)
