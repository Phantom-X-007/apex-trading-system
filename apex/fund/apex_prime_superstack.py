"""APEX Wave 10 — APEX Prime v3 "New Best Stack" All-Weather Institutional Orchestrator.

================================================================================
FORMAL MATHEMATICAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §4, §5, §6)
================================================================================

1. Identity & Constitutional Safety Posture
   Defines `APEX_PRIME_V3_STACK`:
     - `mode               = "PAPER_SHADOW_ONLY"`
     - `live_order_capable = False`
     - `candidate_status   = "UNREGISTERED_RESEARCH_CANDIDATE"`
     - `advisory_only      = True`
   Pure Python stdlib (+ intra-repo pure-stdlib `apex.alpha.*` Wave 10 engines)
   ONLY. Zero third-party imports, zero network I/O, zero filesystem writes,
   zero signing/key material, strict RFC-8259 JSON (`allow_nan=False`).

2. 12 Orthogonal Alpha Sleeves Across 5 Risk Buckets
   Bucket 1 — `core_carry_mean_rev` (Core Upgraded Carry & Mean-Reversion):
     1. `hl_core_v2_turbo`
     2. `weekend_fade_v2_meta`
   Bucket 2 — `trend_structural_event` (Core Upgraded Trend & Structural Event):
     3. `bayes_trend_v2_smart`
     4. `unlock_v2_beta_neutral`
   Bucket 3 — `term_structure_yield_arb` (Term-Structure & Yield Arb):
     5. `basis_term_structure_alpha`  (Wave 10 Engine #1)
     6. `lst_peg_yield_arb`           (Wave 10 Engine #3)
     7. `cross_venue_funding_arb`
   Bucket 4 — `volatility_convexity` (Volatility & Convexity):
     8. `whalley_wilmott_gamma_scalp`
     9. `rough_vol_var_swap`
   Bucket 5 — `microstructure_mechanical_flow` (Microstructure & Mechanical Flow):
    10. `stoikov_ofi_maker`
    11. `liquidation_cascade_rebound` (Wave 10 Engine #2)
    12. `causal_whale_flow`

3. Effective Number of Bets (ENB) & Correlation-Cluster Risk Parity
   Given strictly causal trailing shrunk covariance matrix `Sigma_t` (using ONLY
   bars `<= t`, Ledoit-Wolf diagonal shrinkage `lambda_s = 0.20`), compute exact
   symmetric eigendecomposition `Sigma_t = V diag(Lambda) V^T` via Jacobi
   rotations (pure Python stdlib):
     - Normalized active weights `u = w / sum(w)`
     - Principal-component risk shares:
         p_k = ((v_k^T u)^2 * lambda_k) / (u^T Sigma_t u)
     - Meucci (2009) Effective Number of Bets:
         ENB(w) = exp(-sum_{p_k > 0} p_k * ln(p_k))
   Base correlation-cluster risk-parity weights penalize correlated sleeves:
     c_i = sum_j max(0, rho_{i,j}),    w_rp,i proportional to tilt_i / (vol_i * c_i)
   Deterministic projected coordinate ascent maximizes ENB + regime utility
   strictly inside the hard constraint polytope:
     - `0 <= w_i <= min(0.20, 0.20 * g_regime)` (no single sleeve > 20%)
     - `sum_{i in B} w_i <= min(0.35, 0.35 * g_regime)` (no single bucket > 35%)
     - `|{i : w_i >= 0.01 * g_regime}| >= 6` (min 6 active orthogonal sleeves)
     - `sum_i w_i <= g_regime` (conservative gross scale under stress)

4. Causal 4-Regime Dynamic Tilt & Fail-Closed Protection
   Regimes evaluated strictly on `<= t` data (with arrival-latency & staleness
   validation; NaN/Inf/stale/unarrived -> `FAIL_CLOSED_HALT`, `g = 0.0`):
     - `CALM_CARRY`        : `g = 1.00` (favors carry, basis, LST yield, OFI maker)
     - `TRENDING_MOMENTUM` : `g = 1.00` (favors trend, whale flow, unlock, basis)
     - `HIGH_VOL_STRESS`   : `g = 0.65` (conservative de-risk; tilts to convexity & cascade rebound)
     - `CONTAGION_DEFENSE` : `g = 0.35` (defensive cash reserve; slashes crowded carry/credit)

5. Turnover-Aware Garleanu-Pedersen Partial Rebalancing
   For each sleeve `i` with estimated round-trip friction `tc_i`:
     alpha_i = clip(1 / (1 + kappa_gp * tc_i / max(vol_i, 1e-4)), alpha_min, 1.0)
     w_t,i   = w_{t-1,i} + alpha_i * (w_aim,i - w_{t-1,i})    if |delta| > deadband
   Safety invariant (GROUND_TRUTH.md §4): risk reductions under stress/contagion
   or cap enforcement are NEVER delayed by partial adjustment or deadband.

6. Honest Statistical Validation & 7-Crisis Stress Replay
   - Lookahead Shuffling Test (future bars `> t_cut` mutated -> bit-identical `<= t_cut`)
   - Purged Walk-Forward OOS Evaluator (explicit purge gap + embargo bars)
   - Deflated Sharpe Ratio (DSR at `REGISTRY_TRIALS = 320`, `FIRM_SR_SD = 0.91`)
   - Probability of Backtest Overfitting (PBO) via CSCV (`S = 8`, `C(8,4) = 70` splits)
   - 7-Crisis Stress Replay (Black Thursday 2020, May 2021, LUNA/UST 2022,
     FTX 2022, USDC SVB 2023, Yen Carry 2024, HL ADL Cascade 2025)
   - Side-by-Side Stack Comparison Matrix (`hl_core`, `stack_core`, `stack_combo`,
     `apex_all_weather_superstack`, `apex_prime_v3`)
   - UI-ready secret-free JSON payload: `build_prime_stack_dashboard_payload()`.
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import itertools
import json
import math
import random
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from apex.alpha import basis_term_structure_alpha as _basis_alpha
from apex.alpha import liquidation_cascade_rebound as _cascade_alpha
from apex.alpha import lst_peg_yield_arb as _lst_alpha
from apex.trials import REGISTRY_TRIALS

# ---------------------------------------------------------------------------
# Constitutional Safety Constants
# ---------------------------------------------------------------------------
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
CANDIDATE_STATUS: str = "UNREGISTERED_RESEARCH_CANDIDATE"
ADVISORY_ONLY: bool = True

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS  # read-only mirror of apex/trials.py
FIRM_SR_SD: float = 0.91         # docs/GROUND_TRUTH.md §5
EULER_GAMMA: float = 0.5772156649015329
DAYS_PER_YEAR: float = 365.0

REGIME_CALM_CARRY: str = "CALM_CARRY"
REGIME_TRENDING_MOMENTUM: str = "TRENDING_MOMENTUM"
REGIME_HIGH_VOL_STRESS: str = "HIGH_VOL_STRESS"
REGIME_CONTAGION_DEFENSE: str = "CONTAGION_DEFENSE"
REGIME_FAIL_CLOSED_HALT: str = "FAIL_CLOSED_HALT"

SUPPORTED_REGIMES: Tuple[str, ...] = (
    REGIME_CALM_CARRY,
    REGIME_TRENDING_MOMENTUM,
    REGIME_HIGH_VOL_STRESS,
    REGIME_CONTAGION_DEFENSE,
)

REGIME_GROSS_SCALES: Mapping[str, float] = {
    REGIME_CALM_CARRY: 1.00,
    REGIME_TRENDING_MOMENTUM: 1.00,
    REGIME_HIGH_VOL_STRESS: 0.65,
    REGIME_CONTAGION_DEFENSE: 0.35,
    REGIME_FAIL_CLOSED_HALT: 0.00,
}

# 5 Orthogonal Risk Buckets
BUCKET_CORE_CARRY: str = "core_carry_mean_rev"
BUCKET_TREND_EVENT: str = "trend_structural_event"
BUCKET_TERM_YIELD: str = "term_structure_yield_arb"
BUCKET_VOL_CONVEXITY: str = "volatility_convexity"
BUCKET_MICRO_FLOW: str = "microstructure_mechanical_flow"

RISK_BUCKETS: Tuple[str, ...] = (
    BUCKET_CORE_CARRY,
    BUCKET_TREND_EVENT,
    BUCKET_TERM_YIELD,
    BUCKET_VOL_CONVEXITY,
    BUCKET_MICRO_FLOW,
)

BUCKET_DISPLAY_NAMES: Mapping[str, str] = {
    BUCKET_CORE_CARRY: "Core Upgraded Carry & Mean-Reversion",
    BUCKET_TREND_EVENT: "Core Upgraded Trend & Structural Event",
    BUCKET_TERM_YIELD: "Term-Structure & Yield Arbitrage",
    BUCKET_VOL_CONVEXITY: "Volatility & Convexity",
    BUCKET_MICRO_FLOW: "Microstructure & Mechanical Flow",
}


# ---------------------------------------------------------------------------
# Pure Finite Math & RFC-8259 JSON Helpers
# ---------------------------------------------------------------------------
def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _clean_float(val: float, digits: Optional[int] = None) -> float:
    x = float(val)
    if not math.isfinite(x):
        raise ValueError(f"non-finite float encountered: {val!r}")
    if abs(x) < 1e-15:
        x = 0.0
    if digits is not None:
        x = round(x, digits)
        if abs(x) < 1e-15:
            x = 0.0
    return x


def to_json_safe(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, str, int)):
        return obj
    if isinstance(obj, float):
        return _clean_float(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    return str(obj)


def dumps_strict_json(obj: Any) -> str:
    return json.dumps(to_json_safe(obj), allow_nan=False, sort_keys=True)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(float(x) / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    p = min(max(float(p), 1e-15), 1.0 - 1e-15)
    a = (
        -3.969683028665376e01, 2.209460984245205e02, -2.759285104469687e02,
        1.383577518672690e02, -3.066479806614716e01, 2.506628277459239e00,
    )
    b = (
        -5.447609879822406e01, 1.615858368580409e02, -1.556989798598866e02,
        6.680131188771972e01, -1.328068155288572e01,
    )
    c = (
        -7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e00,
        -2.549732539343734e00, 4.374664141464968e00, 2.938163982698783e00,
    )
    d = (
        7.784695709041462e-03, 3.224671290700398e-01,
        2.445134137142996e00, 3.754408661907416e00,
    )
    plow = 0.02425
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        x = (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    elif p <= 1.0 - plow:
        q = p - 0.5
        r = q * q
        x = (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
            ((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0
        )
    else:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        x = -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            (((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0
        )
    err = _norm_cdf(x) - p
    u = err * math.sqrt(2.0 * math.pi) * math.exp(0.5 * x * x)
    denom = 1.0 + 0.5 * x * u
    if abs(denom) > 1e-12:
        x -= u / denom
    return float(x)


# ---------------------------------------------------------------------------
# Pure-Stdlib Linear Algebra: Covariance, Correlation, Jacobi Eigen & ENB
# ---------------------------------------------------------------------------
def compute_causal_covariance(
    return_rows: Sequence[Sequence[float]],
    shrinkage: float = 0.20,
) -> Tuple[List[List[float]], List[List[float]], List[float]]:
    """Compute diagonal-shrunk covariance, correlation matrix, and per-sleeve std."""
    t_len = len(return_rows)
    if t_len == 0:
        raise ValueError("return_rows must be non-empty")
    n = len(return_rows[0])
    if n == 0:
        raise ValueError("return_rows must have at least 1 sleeve")

    if t_len < 2:
        default_var = 1e-4
        cov = [[default_var if i == j else 0.0 for j in range(n)] for i in range(n)]
        corr = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
        vols = [math.sqrt(default_var) for _ in range(n)]
        return cov, corr, vols

    means = [sum(row[i] for row in return_rows) / t_len for i in range(n)]
    cov = [[0.0] * n for _ in range(n)]
    denom = float(t_len - 1)
    for row in return_rows:
        diffs = [row[i] - means[i] for i in range(n)]
        for i in range(n):
            di = diffs[i]
            for j in range(i, n):
                cov[i][j] += di * diffs[j]
    for i in range(n):
        for j in range(i, n):
            val = cov[i][j] / denom
            cov[i][j] = val
            cov[j][i] = val

    # Diagonal shrinkage for well-conditioned SPD estimation
    s = min(max(float(shrinkage), 0.0), 1.0)
    avg_var = max(1e-8, sum(max(cov[i][i], 1e-8) for i in range(n)) / n)
    for i in range(n):
        cov[i][i] = max(1e-8, (1.0 - s) * cov[i][i] + s * max(cov[i][i], avg_var * 0.25))
        for j in range(n):
            if i != j:
                cov[i][j] *= 1.0 - s

    vols = [math.sqrt(max(cov[i][i], 1e-12)) for i in range(n)]
    corr = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            rho = cov[i][j] / max(vols[i] * vols[j], 1e-12)
            rho = min(0.999, max(-0.999, rho))
            corr[i][j] = rho
            corr[j][i] = rho

    return cov, corr, vols


def jacobi_eigendecomposition(
    sym_matrix: Sequence[Sequence[float]],
    max_sweeps: int = 80,
    tol: float = 1e-12,
) -> Tuple[List[float], List[List[float]]]:
    """Pure-stdlib exact Jacobi eigenvalue decomposition for real symmetric matrices.

    Returns `(eigenvalues_desc, eigenvectors_cols)` where `eigenvectors_cols[k]`
    is the unit eigenvector corresponding to `eigenvalues_desc[k]`.
    """
    n = len(sym_matrix)
    a = [[float(sym_matrix[i][j]) for j in range(n)] for i in range(n)]
    v = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]

    for _ in range(max_sweeps):
        # Find largest off-diagonal element
        p, q = 0, 1
        max_off = 0.0
        for i in range(n):
            for j in range(i + 1, n):
                val = abs(a[i][j])
                if val > max_off:
                    max_off = val
                    p, q = i, j
        if max_off < tol:
            break

        app = a[p][p]
        aqq = a[q][q]
        apq = a[p][q]
        tau = (aqq - app) / (2.0 * apq)
        t = (1.0 / (tau + math.sqrt(1.0 + tau * tau))) if tau >= 0.0 else (-1.0 / (-tau + math.sqrt(1.0 + tau * tau)))
        c = 1.0 / math.sqrt(1.0 + t * t)
        s = t * c

        # Rotate matrix A
        a[p][p] = app - t * apq
        a[q][q] = aqq + t * apq
        a[p][q] = 0.0
        a[q][p] = 0.0
        for k in range(n):
            if k != p and k != q:
                akp = a[k][p]
                akq = a[k][q]
                a[k][p] = c * akp - s * akq
                a[p][k] = a[k][p]
                a[k][q] = s * akp + c * akq
                a[q][k] = a[k][q]

        # Accumulate eigenvectors
        for k in range(n):
            vkp = v[k][p]
            vkq = v[k][q]
            v[k][p] = c * vkp - s * vkq
            v[k][q] = s * vkp + c * vkq

    # Sort descending by eigenvalue; floor tiny numerical dust
    pairs = []
    for k in range(n):
        lam = max(1e-12, a[k][k])
        col = [v[i][k] for i in range(n)]
        pairs.append((lam, col))
    pairs.sort(key=lambda item: item[0], reverse=True)

    return [p[0] for p in pairs], [p[1] for p in pairs]


def compute_enb(
    weights: Sequence[float],
    cov_matrix: Sequence[Sequence[float]],
    eigen_cache: Optional[Tuple[List[float], List[List[float]]]] = None,
) -> float:
    """Compute Meucci (2009) Principal-Component Effective Number of Bets (ENB).

    Computed strictly over the active sleeve submatrix (`|w_i| > 1e-12`) so that
    any K-sleeve portfolio satisfies `1.0 <= ENB <= K` identically (e.g., any
    single-sleeve portfolio has exact `ENB == 1.0`).
    """
    n = len(weights)
    active_idx = [i for i in range(n) if abs(float(weights[i])) > 1e-12]
    k_active = len(active_idx)
    if k_active == 0:
        return 0.0
    if k_active == 1:
        return 1.0

    if k_active == n and eigen_cache is not None:
        eigvals, eigvecs = eigen_cache
        w_sub = [float(weights[i]) for i in range(n)]
    else:
        sub_cov = [[float(cov_matrix[i][j]) for j in active_idx] for i in active_idx]
        eigvals, eigvecs = jacobi_eigendecomposition(sub_cov)
        w_sub = [float(weights[i]) for i in active_idx]

    w_sum = sum(abs(x) for x in w_sub)
    if w_sum <= 1e-12:
        return 0.0
    u = [x / w_sum for x in w_sub]

    raw_shares = []
    total_var = 0.0
    for lam, vec in zip(eigvals, eigvecs):
        proj = sum(vec[i] * u[i] for i in range(k_active))
        contrib = (proj * proj) * lam
        raw_shares.append(contrib)
        total_var += contrib

    if total_var <= 1e-18:
        return 1.0

    entropy = 0.0
    for c in raw_shares:
        p = c / total_var
        if p > 1e-15:
            entropy -= p * math.log(p)
    return float(math.exp(entropy))


def compute_portfolio_stats(
    returns: Sequence[float],
    periods_per_year: float = DAYS_PER_YEAR,
    trials: int = FIRM_REGISTRY_TRIALS,
    sr_sd: float = FIRM_SR_SD,
) -> Dict[str, float]:
    """Compute realistic portfolio statistics including PSR and firm-deflated DSR."""
    n = len(returns)
    if n < 2:
        return {
            "n_bars": float(n),
            "cumulative_return": 0.0,
            "annualized_return": 0.0,
            "annualized_vol": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "max_drawdown": 0.0,
            "calmar": 0.0,
            "psr": 0.5,
            "dsr": 0.0,
        }

    mu = sum(returns) / n
    var = sum((r - mu) ** 2 for r in returns) / (n - 1)
    sd = math.sqrt(max(var, 0.0))
    down_sd = math.sqrt(sum(min(0.0, r) ** 2 for r in returns) / n)

    eq = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in returns:
        eq *= max(1e-9, 1.0 + r)
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak if peak > 0.0 else 0.0
        if dd > max_dd:
            max_dd = dd

    cum_ret = eq - 1.0
    ann_ret = (eq ** (periods_per_year / n)) - 1.0 if eq > 0.0 else -1.0
    ann_vol = sd * math.sqrt(periods_per_year)
    sr_bar = mu / sd if sd > 1e-12 else 0.0
    sharpe = sr_bar * math.sqrt(periods_per_year)
    sortino = (mu / down_sd) * math.sqrt(periods_per_year) if down_sd > 1e-12 else 0.0
    calmar = ann_ret / max(max_dd, 1e-6) if max_dd > 1e-6 else 0.0

    if sd > 1e-12 and n >= 4:
        m2 = sum((r - mu) ** 2 for r in returns) / n
        m3 = sum((r - mu) ** 3 for r in returns) / n
        m4 = sum((r - mu) ** 4 for r in returns) / n
        skew = m3 / (m2 ** 1.5) if m2 > 1e-24 else 0.0
        kurt = m4 / (m2 ** 2) if m2 > 1e-24 else 3.0
    else:
        skew = 0.0
        kurt = 3.0

    denom_sq = max(1e-9, 1.0 - skew * sr_bar + ((kurt - 1.0) / 4.0) * (sr_bar ** 2))
    sr_se = math.sqrt(denom_sq / max(n - 1, 1))
    psr = _norm_cdf(sr_bar / sr_se) if sr_se > 1e-12 else 0.5

    t_eff = max(int(trials), 1)
    if t_eff <= 1:
        sr_star_ann = 0.0
    else:
        z1 = _norm_ppf(1.0 - 1.0 / t_eff)
        z2 = _norm_ppf(1.0 - 1.0 / (t_eff * math.e))
        sr_star_ann = sr_sd * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    sr_star_bar = sr_star_ann / math.sqrt(periods_per_year)
    dsr = _norm_cdf((sr_bar - sr_star_bar) / sr_se) if sr_se > 1e-12 else 0.0

    return {
        "n_bars": float(n),
        "cumulative_return": _clean_float(cum_ret, 6),
        "annualized_return": _clean_float(ann_ret, 6),
        "annualized_vol": _clean_float(ann_vol, 6),
        "sharpe": _clean_float(sharpe, 4),
        "sortino": _clean_float(sortino, 4),
        "max_drawdown": _clean_float(max_dd, 6),
        "calmar": _clean_float(calmar, 4),
        "psr": _clean_float(psr, 4),
        "dsr": _clean_float(dsr, 4),
    }


# ---------------------------------------------------------------------------
# APEX Prime v3 Catalog & Data Contracts
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PrimeSleeveSpec:
    """Immutable specification of one orthogonal alpha sleeve inside APEX Prime v3."""

    sleeve_id: str
    display_name: str
    risk_bucket: str
    source_module: str
    est_roundtrip_cost_bp: float
    regime_tilts: Mapping[str, float]
    # Grounded structural crisis sensitivities for 7-Crisis Stress Replay
    crisis_beta: float
    vol_convexity_payoff: float
    basis_sensitivity: float
    venue_concentration: float
    depeg_sensitivity: float
    adl_sensitivity: float
    liquidation_rebound_payoff: float
    is_wave10_new_engine: bool = False
    mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    candidate_status: str = CANDIDATE_STATUS

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sleeve_id": self.sleeve_id,
            "display_name": self.display_name,
            "risk_bucket": self.risk_bucket,
            "risk_bucket_name": BUCKET_DISPLAY_NAMES.get(self.risk_bucket, self.risk_bucket),
            "source_module": self.source_module,
            "est_roundtrip_cost_bp": _clean_float(self.est_roundtrip_cost_bp, 2),
            "regime_tilts": {str(k): _clean_float(v, 4) for k, v in self.regime_tilts.items()},
            "is_wave10_new_engine": bool(self.is_wave10_new_engine),
            "mode": self.mode,
            "live_order_capable": bool(self.live_order_capable),
            "candidate_status": self.candidate_status,
        }


@dataclass(frozen=True)
class PrimeStackDefinition:
    """Canonical specification of APEX_PRIME_V3_STACK (12 sleeves, 5 risk buckets)."""

    stack_id: str
    version: str
    mode: str
    live_order_capable: bool
    candidate_status: str
    advisory_only: bool
    sleeves: Tuple[PrimeSleeveSpec, ...]
    risk_buckets: Tuple[str, ...]
    max_bucket_weight: float
    max_sleeve_weight: float
    min_active_sleeves: int

    def __post_init__(self) -> None:
        if self.mode != EXECUTION_MODE:
            raise ValueError(f"Fail-closed: mode must be {EXECUTION_MODE!r}, got {self.mode!r}")
        if self.live_order_capable is not False:
            raise ValueError("Fail-closed: live_order_capable must be False")
        if self.candidate_status != CANDIDATE_STATUS:
            raise ValueError(f"Fail-closed: candidate_status must be {CANDIDATE_STATUS!r}")
        if len(self.sleeves) != 12:
            raise ValueError(f"APEX_PRIME_V3_STACK requires exactly 12 sleeves, got {len(self.sleeves)}")
        if len(self.risk_buckets) != 5:
            raise ValueError(f"APEX_PRIME_V3_STACK requires exactly 5 risk buckets, got {len(self.risk_buckets)}")

    @property
    def sleeve_ids(self) -> Tuple[str, ...]:
        return tuple(s.sleeve_id for s in self.sleeves)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stack_id": self.stack_id,
            "version": self.version,
            "mode": self.mode,
            "live_order_capable": bool(self.live_order_capable),
            "candidate_status": self.candidate_status,
            "advisory_only": bool(self.advisory_only),
            "sleeve_count": len(self.sleeves),
            "risk_bucket_count": len(self.risk_buckets),
            "max_bucket_weight": _clean_float(self.max_bucket_weight, 4),
            "max_sleeve_weight": _clean_float(self.max_sleeve_weight, 4),
            "min_active_sleeves": int(self.min_active_sleeves),
            "sleeves": [s.to_dict() for s in self.sleeves],
            "risk_buckets": [
                {"bucket_id": b, "display_name": BUCKET_DISPLAY_NAMES.get(b, b)}
                for b in self.risk_buckets
            ],
        }


def _build_prime_v3_sleeves() -> Tuple[PrimeSleeveSpec, ...]:
    return (
        # Bucket 1: Core Upgraded Carry & Mean-Reversion (2 sleeves)
        PrimeSleeveSpec(
            sleeve_id="hl_core_v2_turbo",
            display_name="HL Core v2 Turbo Carry",
            risk_bucket=BUCKET_CORE_CARRY,
            source_module="apex/strategies/legacy_upgrade_synergies.py",
            est_roundtrip_cost_bp=11.0,
            regime_tilts={
                REGIME_CALM_CARRY: 1.30,
                REGIME_TRENDING_MOMENTUM: 0.95,
                REGIME_HIGH_VOL_STRESS: 0.50,
                REGIME_CONTAGION_DEFENSE: 0.35,
            },
            crisis_beta=0.14,
            vol_convexity_payoff=0.00,
            basis_sensitivity=0.35,
            venue_concentration=0.65,
            depeg_sensitivity=0.45,
            adl_sensitivity=0.55,
            liquidation_rebound_payoff=0.00,
        ),
        PrimeSleeveSpec(
            sleeve_id="weekend_fade_v2_meta",
            display_name="Weekend Fade v2 Meta-Labeled",
            risk_bucket=BUCKET_CORE_CARRY,
            source_module="apex/strategies/legacy_upgrade_synergies.py",
            est_roundtrip_cost_bp=18.0,
            regime_tilts={
                REGIME_CALM_CARRY: 1.10,
                REGIME_TRENDING_MOMENTUM: 0.75,
                REGIME_HIGH_VOL_STRESS: 0.65,
                REGIME_CONTAGION_DEFENSE: 0.45,
            },
            crisis_beta=0.08,
            vol_convexity_payoff=0.02,
            basis_sensitivity=0.15,
            venue_concentration=0.50,
            depeg_sensitivity=0.25,
            adl_sensitivity=0.20,
            liquidation_rebound_payoff=0.04,
        ),
        # Bucket 2: Core Upgraded Trend & Structural Event (2 sleeves)
        PrimeSleeveSpec(
            sleeve_id="bayes_trend_v2_smart",
            display_name="Bayes Trend v2 Smart Router",
            risk_bucket=BUCKET_TREND_EVENT,
            source_module="apex/strategies/legacy_upgrade_synergies.py",
            est_roundtrip_cost_bp=13.0,
            regime_tilts={
                REGIME_CALM_CARRY: 0.85,
                REGIME_TRENDING_MOMENTUM: 1.45,
                REGIME_HIGH_VOL_STRESS: 0.85,
                REGIME_CONTAGION_DEFENSE: 0.75,
            },
            crisis_beta=-0.06,  # adaptive trend shorts downside cascades
            vol_convexity_payoff=0.05,
            basis_sensitivity=0.10,
            venue_concentration=0.40,
            depeg_sensitivity=0.20,
            adl_sensitivity=0.25,
            liquidation_rebound_payoff=0.00,
        ),
        PrimeSleeveSpec(
            sleeve_id="unlock_v2_beta_neutral",
            display_name="Unlock v2 Beta-Neutral Short",
            risk_bucket=BUCKET_TREND_EVENT,
            source_module="apex/strategies/legacy_upgrade_synergies.py",
            est_roundtrip_cost_bp=15.0,
            regime_tilts={
                REGIME_CALM_CARRY: 1.05,
                REGIME_TRENDING_MOMENTUM: 1.15,
                REGIME_HIGH_VOL_STRESS: 0.80,
                REGIME_CONTAGION_DEFENSE: 0.70,
            },
            crisis_beta=-0.04,
            vol_convexity_payoff=0.03,
            basis_sensitivity=0.20,
            venue_concentration=0.45,
            depeg_sensitivity=0.20,
            adl_sensitivity=0.35,
            liquidation_rebound_payoff=0.00,
        ),
        # Bucket 3: Term-Structure & Yield Arbitrage (3 sleeves)
        PrimeSleeveSpec(
            sleeve_id="basis_term_structure_alpha",
            display_name="Dated-Futures Term-Structure Roll & Basis",
            risk_bucket=BUCKET_TERM_YIELD,
            source_module="apex/alpha/basis_term_structure_alpha.py",
            est_roundtrip_cost_bp=14.0,
            regime_tilts={
                REGIME_CALM_CARRY: 1.30,
                REGIME_TRENDING_MOMENTUM: 1.10,
                REGIME_HIGH_VOL_STRESS: 0.65,
                REGIME_CONTAGION_DEFENSE: 0.50,
            },
            crisis_beta=0.06,
            vol_convexity_payoff=0.00,
            basis_sensitivity=0.45,
            venue_concentration=0.30,
            depeg_sensitivity=0.35,
            adl_sensitivity=0.30,
            liquidation_rebound_payoff=0.00,
            is_wave10_new_engine=True,
        ),
        PrimeSleeveSpec(
            sleeve_id="lst_peg_yield_arb",
            display_name="LST/LRT & Yield-Curve Peg-Dislocation Arb",
            risk_bucket=BUCKET_TERM_YIELD,
            source_module="apex/alpha/lst_peg_yield_arb.py",
            est_roundtrip_cost_bp=16.0,
            regime_tilts={
                REGIME_CALM_CARRY: 1.15,
                REGIME_TRENDING_MOMENTUM: 0.90,
                REGIME_HIGH_VOL_STRESS: 1.05,
                REGIME_CONTAGION_DEFENSE: 0.60,
            },
            crisis_beta=0.07,
            vol_convexity_payoff=0.02,
            basis_sensitivity=0.30,
            venue_concentration=0.25,
            depeg_sensitivity=0.55,
            adl_sensitivity=0.15,
            liquidation_rebound_payoff=0.03,
            is_wave10_new_engine=True,
        ),
        PrimeSleeveSpec(
            sleeve_id="cross_venue_funding_arb",
            display_name="Cross-Venue Funding Spread Arb",
            risk_bucket=BUCKET_TERM_YIELD,
            source_module="apex/strategies/cross_venue_arb.py",
            est_roundtrip_cost_bp=15.0,
            regime_tilts={
                REGIME_CALM_CARRY: 1.20,
                REGIME_TRENDING_MOMENTUM: 1.00,
                REGIME_HIGH_VOL_STRESS: 0.70,
                REGIME_CONTAGION_DEFENSE: 0.45,
            },
            crisis_beta=0.05,
            vol_convexity_payoff=0.01,
            basis_sensitivity=0.40,
            venue_concentration=0.35,
            depeg_sensitivity=0.40,
            adl_sensitivity=0.40,
            liquidation_rebound_payoff=0.00,
        ),
        # Bucket 4: Volatility & Convexity (2 sleeves)
        PrimeSleeveSpec(
            sleeve_id="whalley_wilmott_gamma_scalp",
            display_name="Whalley-Wilmott Gamma Scalp & Funding Hedge",
            risk_bucket=BUCKET_VOL_CONVEXITY,
            source_module="apex/strategies/gamma_scalp_funding_arb.py",
            est_roundtrip_cost_bp=14.0,
            regime_tilts={
                REGIME_CALM_CARRY: 0.85,
                REGIME_TRENDING_MOMENTUM: 0.95,
                REGIME_HIGH_VOL_STRESS: 1.65,
                REGIME_CONTAGION_DEFENSE: 1.85,
            },
            crisis_beta=-0.12,
            vol_convexity_payoff=0.14,  # strong positive convexity in crashes
            basis_sensitivity=0.08,
            venue_concentration=0.25,
            depeg_sensitivity=0.15,
            adl_sensitivity=0.10,
            liquidation_rebound_payoff=0.03,
        ),
        PrimeSleeveSpec(
            sleeve_id="rough_vol_var_swap",
            display_name="Rough-Vol Variance Swap & Vol-of-Vol Arb",
            risk_bucket=BUCKET_VOL_CONVEXITY,
            source_module="apex/strategies/rough_vol_variance_arb.py",
            est_roundtrip_cost_bp=16.0,
            regime_tilts={
                REGIME_CALM_CARRY: 0.90,
                REGIME_TRENDING_MOMENTUM: 0.95,
                REGIME_HIGH_VOL_STRESS: 1.55,
                REGIME_CONTAGION_DEFENSE: 1.75,
            },
            crisis_beta=-0.10,
            vol_convexity_payoff=0.12,
            basis_sensitivity=0.10,
            venue_concentration=0.25,
            depeg_sensitivity=0.15,
            adl_sensitivity=0.10,
            liquidation_rebound_payoff=0.02,
        ),
        # Bucket 5: Microstructure & Mechanical Flow (3 sleeves)
        PrimeSleeveSpec(
            sleeve_id="stoikov_ofi_maker",
            display_name="Avellaneda-Stoikov OFI Passive Maker",
            risk_bucket=BUCKET_MICRO_FLOW,
            source_module="apex/strategies/microstructure_alpha.py",
            est_roundtrip_cost_bp=6.0,
            regime_tilts={
                REGIME_CALM_CARRY: 1.25,
                REGIME_TRENDING_MOMENTUM: 0.90,
                REGIME_HIGH_VOL_STRESS: 0.55,
                REGIME_CONTAGION_DEFENSE: 0.40,
            },
            crisis_beta=0.10,
            vol_convexity_payoff=0.00,
            basis_sensitivity=0.15,
            venue_concentration=0.50,
            depeg_sensitivity=0.25,
            adl_sensitivity=0.20,
            liquidation_rebound_payoff=0.02,
        ),
        PrimeSleeveSpec(
            sleeve_id="liquidation_cascade_rebound",
            display_name="Post-Cascade Mechanical Liquidation Rebound",
            risk_bucket=BUCKET_MICRO_FLOW,
            source_module="apex/alpha/liquidation_cascade_rebound.py",
            est_roundtrip_cost_bp=15.0,
            regime_tilts={
                REGIME_CALM_CARRY: 0.65,
                REGIME_TRENDING_MOMENTUM: 0.80,
                REGIME_HIGH_VOL_STRESS: 1.55,
                REGIME_CONTAGION_DEFENSE: 1.10,
            },
            crisis_beta=0.04,
            vol_convexity_payoff=0.06,
            basis_sensitivity=0.10,
            venue_concentration=0.40,
            depeg_sensitivity=0.15,
            adl_sensitivity=0.15,
            liquidation_rebound_payoff=0.11,
            is_wave10_new_engine=True,
        ),
        PrimeSleeveSpec(
            sleeve_id="causal_whale_flow",
            display_name="Causal On-Chain Whale & Vault Flow",
            risk_bucket=BUCKET_MICRO_FLOW,
            source_module="apex/strategies/whale_vault_flow_alpha.py",
            est_roundtrip_cost_bp=13.0,
            regime_tilts={
                REGIME_CALM_CARRY: 0.95,
                REGIME_TRENDING_MOMENTUM: 1.30,
                REGIME_HIGH_VOL_STRESS: 0.80,
                REGIME_CONTAGION_DEFENSE: 0.70,
            },
            crisis_beta=0.03,
            vol_convexity_payoff=0.02,
            basis_sensitivity=0.10,
            venue_concentration=0.45,
            depeg_sensitivity=0.20,
            adl_sensitivity=0.20,
            liquidation_rebound_payoff=0.02,
        ),
    )


APEX_PRIME_V3_STACK: PrimeStackDefinition = PrimeStackDefinition(
    stack_id="APEX_PRIME_V3_STACK",
    version="3.0.0-wave10",
    mode=EXECUTION_MODE,
    live_order_capable=LIVE_ORDER_CAPABLE,
    candidate_status=CANDIDATE_STATUS,
    advisory_only=ADVISORY_ONLY,
    sleeves=_build_prime_v3_sleeves(),
    risk_buckets=RISK_BUCKETS,
    max_bucket_weight=0.35,
    max_sleeve_weight=0.20,
    min_active_sleeves=6,
)


@dataclass(frozen=True)
class MarketContextBar:
    """Strictly causal market regime telemetry bar for Prime v3."""

    event_ts_ms: int
    arrival_ts_ms: int
    btc_ret: float
    realized_vol_ann: float
    drawdown_pct: float
    trend_efficiency: float      # Kaufman ER in [0, 1]
    contagion_index: float       # Hawkes / cross-venue contagion score in [0, 1]


@dataclass(frozen=True)
class PrimeAllocatorConfig:
    """Configuration for APEX Prime v3 Allocator & Backtest Engine."""

    mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    cov_lookback_bars: int = 45
    cov_shrinkage: float = 0.20
    max_bucket_weight: float = 0.35
    max_sleeve_weight: float = 0.20
    min_active_sleeves: int = 6
    active_weight_floor_frac: float = 0.025  # floor on top min_active_sleeves (relative to gross scale)
    enb_weight: float = 1.00
    tilt_weight: float = 0.65
    gp_cost_aversion: float = 18.0           # Garleanu-Pedersen friction aversion
    gp_min_alpha: float = 0.18               # Min partial adjustment speed for expansions
    rebalance_deadband: float = 0.015        # 150 bp L1 no-trade band for non-urgent expansions
    cost_mult: float = 1.0
    high_vol_threshold: float = 0.72
    stress_dd_threshold: float = 0.055
    contagion_threshold: float = 0.70
    contagion_dd_threshold: float = 0.095
    contagion_corr_threshold: float = 0.65
    trend_efficiency_threshold: float = 0.55
    max_staleness_ms: int = 172_800_000      # 48h daily target freshness limit (GROUND_TRUTH.md §2)

    def __post_init__(self) -> None:
        if self.mode != EXECUTION_MODE:
            raise ValueError(f"Fail-closed: mode must be {EXECUTION_MODE!r}, got {self.mode!r}")
        if self.live_order_capable is not False:
            raise ValueError("Fail-closed: live_order_capable must be False")
        if self.max_bucket_weight <= 0.0 or self.max_bucket_weight > 0.35 + 1e-12:
            raise ValueError("max_bucket_weight must be in (0, 0.35]")
        if self.max_sleeve_weight <= 0.0 or self.max_sleeve_weight > 0.20 + 1e-12:
            raise ValueError("max_sleeve_weight must be in (0, 0.20]")
        if self.min_active_sleeves < 6 or self.min_active_sleeves > 12:
            raise ValueError("min_active_sleeves must be in [6, 12]")
        if self.cost_mult <= 0.0 or not math.isfinite(self.cost_mult):
            raise ValueError("cost_mult must be finite > 0")


# ---------------------------------------------------------------------------
# Causal Regime Classifier, Polytope Projection & ENB Optimizer
# ---------------------------------------------------------------------------
def classify_regime_causal(
    ctx: MarketContextBar,
    decision_ts_ms: int,
    avg_pairwise_corr: float,
    cfg: PrimeAllocatorConfig,
) -> Tuple[str, float]:
    """Strictly causal 4-regime classifier with fail-closed validation."""
    if (
        not isinstance(ctx.event_ts_ms, int)
        or not isinstance(ctx.arrival_ts_ms, int)
        or isinstance(ctx.event_ts_ms, bool)
        or isinstance(ctx.arrival_ts_ms, bool)
        or ctx.event_ts_ms <= 0
        or ctx.arrival_ts_ms < ctx.event_ts_ms
        or ctx.arrival_ts_ms > decision_ts_ms
        or (decision_ts_ms - ctx.event_ts_ms) > cfg.max_staleness_ms
    ):
        return REGIME_FAIL_CLOSED_HALT, 0.0

    vals = (ctx.btc_ret, ctx.realized_vol_ann, ctx.drawdown_pct, ctx.trend_efficiency, ctx.contagion_index, avg_pairwise_corr)
    if any(not _is_finite_number(v) for v in vals):
        return REGIME_FAIL_CLOSED_HALT, 0.0
    if ctx.realized_vol_ann < 0.0 or ctx.drawdown_pct < 0.0 or ctx.contagion_index < 0.0:
        return REGIME_FAIL_CLOSED_HALT, 0.0

    if (
        ctx.contagion_index >= cfg.contagion_threshold
        or ctx.drawdown_pct >= cfg.contagion_dd_threshold
        or avg_pairwise_corr >= cfg.contagion_corr_threshold
    ):
        return REGIME_CONTAGION_DEFENSE, REGIME_GROSS_SCALES[REGIME_CONTAGION_DEFENSE]

    if ctx.realized_vol_ann >= cfg.high_vol_threshold or ctx.drawdown_pct >= cfg.stress_dd_threshold:
        return REGIME_HIGH_VOL_STRESS, REGIME_GROSS_SCALES[REGIME_HIGH_VOL_STRESS]

    if ctx.trend_efficiency >= cfg.trend_efficiency_threshold:
        return REGIME_TRENDING_MOMENTUM, REGIME_GROSS_SCALES[REGIME_TRENDING_MOMENTUM]

    return REGIME_CALM_CARRY, REGIME_GROSS_SCALES[REGIME_CALM_CARRY]


def project_prime_weights(
    raw_weights: Sequence[float],
    stack: PrimeStackDefinition,
    target_gross: float,
    cfg: PrimeAllocatorConfig,
) -> List[float]:
    """Deterministically project weights onto hard sleeve, bucket, min-active, and gross caps.

    Invariants guaranteed on return:
      - `0 <= w_i <= min(cfg.max_sleeve_weight, cfg.max_sleeve_weight * target_gross)`
      - `sum_{i in B} w_i <= min(cfg.max_bucket_weight, cfg.max_bucket_weight * target_gross)`
      - `|{i : w_i >= active_floor}| >= cfg.min_active_sleeves` (when target_gross > 0)
      - `abs(sum(w) - target_gross) <= 1e-7` (when target_gross > 0)
    """
    n = len(stack.sleeves)
    if target_gross <= 1e-12:
        return [0.0] * n

    g = min(1.0, max(0.0, float(target_gross)))
    sleeve_cap = min(cfg.max_sleeve_weight, cfg.max_sleeve_weight * g)
    bucket_cap = min(cfg.max_bucket_weight, cfg.max_bucket_weight * g)

    # Identify top `min_active_sleeves` sleeves to hold minimum active floor
    w = [max(0.0, float(x)) for x in raw_weights]
    if sum(w) <= 1e-12:
        w = [1.0 / n] * n

    ranked_idx = sorted(range(n), key=lambda i: (w[i], -i), reverse=True)
    active_floor = min(cfg.active_weight_floor_frac * g, sleeve_cap * 0.5)
    lb = [0.0] * n
    for idx in ranked_idx[: cfg.min_active_sleeves]:
        lb[idx] = active_floor

    # Normalize initial guess to target gross
    s0 = sum(w)
    w = [max(lb[i], min(sleeve_cap, (w[i] / s0) * g)) for i in range(n)]

    # Bucket index mapping
    bucket_indices: Dict[str, List[int]] = {b: [] for b in stack.risk_buckets}
    for i, sp in enumerate(stack.sleeves):
        bucket_indices[sp.risk_bucket].append(i)

    for _ in range(100):
        # Step A: Enforce per-sleeve bounds
        for i in range(n):
            if w[i] < lb[i]:
                w[i] = lb[i]
            elif w[i] > sleeve_cap:
                w[i] = sleeve_cap

        # Step B: Enforce per-bucket cap (preserving lower bounds)
        for b_idx_list in bucket_indices.values():
            b_sum = sum(w[i] for i in b_idx_list)
            if b_sum > bucket_cap + 1e-12:
                b_lb = sum(lb[i] for i in b_idx_list)
                excess = b_sum - bucket_cap
                reducible = b_sum - b_lb
                if reducible > 1e-12:
                    factor = max(0.0, 1.0 - excess / reducible)
                    for i in b_idx_list:
                        w[i] = lb[i] + (w[i] - lb[i]) * factor

        # Step C: Match target gross using available sleeve AND bucket slack
        total = sum(w)
        diff = g - total
        if abs(diff) <= 1e-10:
            # Verify bucket & sleeve constraints satisfied
            max_b_viol = max(
                max(0.0, sum(w[i] for i in idxs) - bucket_cap) for idxs in bucket_indices.values()
            )
            max_s_viol = max(max(0.0, w[i] - sleeve_cap) for i in range(n))
            if max_b_viol <= 1e-10 and max_s_viol <= 1e-10:
                break

        if diff > 0.0:
            # Distribute positive deficit across sleeves with both sleeve & bucket slack
            slacks = [0.0] * n
            for b_idx_list in bucket_indices.values():
                b_slack = max(0.0, bucket_cap - sum(w[i] for i in b_idx_list))
                if b_slack <= 1e-12:
                    continue
                s_slacks = [max(0.0, sleeve_cap - w[i]) for i in b_idx_list]
                s_sum = sum(s_slacks)
                if s_sum <= 1e-12:
                    continue
                scale_b = min(1.0, b_slack / s_sum)
                for local_k, i in enumerate(b_idx_list):
                    slacks[i] = s_slacks[local_k] * scale_b
            tot_slack = sum(slacks)
            if tot_slack <= 1e-12:
                break
            take = min(1.0, diff / tot_slack)
            for i in range(n):
                w[i] += slacks[i] * take
        elif diff < 0.0:
            # Trim excess proportionally above lower bounds
            reducible = [max(0.0, w[i] - lb[i]) for i in range(n)]
            tot_red = sum(reducible)
            if tot_red <= 1e-12:
                break
            cut = min(1.0, (-diff) / tot_red)
            for i in range(n):
                w[i] -= reducible[i] * cut

    return [_clean_float(x, 8) for x in w]


def optimize_enb_cluster_weights(
    cov_matrix: Sequence[Sequence[float]],
    corr_matrix: Sequence[Sequence[float]],
    vols: Sequence[float],
    regime: str,
    target_gross: float,
    stack: PrimeStackDefinition,
    cfg: PrimeAllocatorConfig,
) -> Tuple[List[float], float]:
    """Compute ENB-maximized, correlation-cluster risk-parity weights for `regime`."""
    n = len(stack.sleeves)
    if target_gross <= 1e-12 or regime == REGIME_FAIL_CLOSED_HALT:
        return [0.0] * n, 0.0

    tilts = [float(s.regime_tilts.get(regime, 1.0)) for s in stack.sleeves]

    # Step 1: Correlation-cluster inverse-volatility risk-parity base weights
    base_raw = []
    for i in range(n):
        cluster_load = sum(max(0.0, float(corr_matrix[i][j])) for j in range(n))
        inv_vol = 1.0 / max(float(vols[i]), 1e-4)
        base_raw.append((inv_vol / max(cluster_load, 1.0)) * tilts[i])

    w_best = project_prime_weights(base_raw, stack, target_gross, cfg)
    eig_cache = jacobi_eigendecomposition(cov_matrix)

    def _objective(w_cand: Sequence[float]) -> float:
        enb_val = compute_enb(w_cand, cov_matrix, eigen_cache=eig_cache)
        tilt_util = sum(w_cand[i] * tilts[i] for i in range(n)) / max(target_gross, 1e-9)
        return cfg.enb_weight * enb_val + cfg.tilt_weight * tilt_util

    best_obj = _objective(w_best)

    # Step 2: Deterministic coordinate-ascent polishing to maximize ENB + regime utility
    for step_size in (0.04 * target_gross, 0.02 * target_gross, 0.008 * target_gross):
        improved = False
        for i in range(n):
            for sign in (1.0, -1.0):
                cand_raw = list(w_best)
                cand_raw[i] = max(0.0, cand_raw[i] + sign * step_size)
                cand = project_prime_weights(cand_raw, stack, target_gross, cfg)
                cand_obj = _objective(cand)
                if cand_obj > best_obj + 1e-7:
                    w_best = cand
                    best_obj = cand_obj
                    improved = True
        if not improved:
            break

    final_enb = compute_enb(w_best, cov_matrix, eigen_cache=eig_cache)
    return w_best, final_enb


def apply_gp_partial_rebalance(
    prev_weights: Sequence[float],
    aim_weights: Sequence[float],
    vols: Sequence[float],
    regime: str,
    target_gross: float,
    stack: PrimeStackDefinition,
    cfg: PrimeAllocatorConfig,
) -> List[float]:
    """Garleanu-Pedersen turnover-aware partial adjustment with immediate risk-reduction safety."""
    n = len(stack.sleeves)
    if regime == REGIME_FAIL_CLOSED_HALT or target_gross <= 1e-12:
        return [0.0] * n

    is_stress = regime in (REGIME_HIGH_VOL_STRESS, REGIME_CONTAGION_DEFENSE)
    sleeve_cap = min(cfg.max_sleeve_weight, cfg.max_sleeve_weight * target_gross)
    bucket_cap = min(cfg.max_bucket_weight, cfg.max_bucket_weight * target_gross)

    # On initial ramp from all-zero book, enter directly at aim weights
    if sum(abs(x) for x in prev_weights) <= 1e-12:
        return list(aim_weights)

    out = [0.0] * n
    for i, sp in enumerate(stack.sleeves):
        wp = float(prev_weights[i])
        wa = float(aim_weights[i])
        delta = wa - wp

        # Risk reductions under stress/contagion or cap breaches NEVER wait for deadband!
        if (delta < 0.0 and is_stress) or (wp > sleeve_cap):
            out[i] = min(wa, sleeve_cap)
            continue

        if abs(delta) <= cfg.rebalance_deadband:
            out[i] = wp
            continue

        tc_frac = (sp.est_roundtrip_cost_bp * 1e-4) * cfg.cost_mult
        vol_i = max(float(vols[i]), 1e-4)
        alpha_i = 1.0 / (1.0 + cfg.gp_cost_aversion * (tc_frac / vol_i))
        alpha_i = min(1.0, max(cfg.gp_min_alpha, alpha_i))
        out[i] = max(0.0, min(sleeve_cap, wp + alpha_i * delta))

    # Enforce hard post-GP bucket, sleeve, active count, and gross caps
    # (If total exceeds target_gross or bucket exceeds cap, scale strictly down without violating caps)
    bucket_indices: Dict[str, List[int]] = {b: [] for b in stack.risk_buckets}
    for i, sp in enumerate(stack.sleeves):
        bucket_indices[sp.risk_bucket].append(i)

    for b_idx_list in bucket_indices.values():
        b_sum = sum(out[i] for i in b_idx_list)
        if b_sum > bucket_cap + 1e-12:
            scale = bucket_cap / b_sum
            for i in b_idx_list:
                out[i] *= scale

    tot = sum(out)
    if tot > target_gross + 1e-12:
        scale = target_gross / tot
        out = [x * scale for x in out]

    # Ensure minimum active orthogonal sleeves invariant holds after GP smoothing
    active_count = sum(1 for x in out if x >= 1e-4)
    if active_count < cfg.min_active_sleeves:
        return list(aim_weights)

    return [_clean_float(x, 8) for x in out]


# ---------------------------------------------------------------------------
# Strictly Causal Prime v3 Simulation Engine
# ---------------------------------------------------------------------------
def run_prime_v3_backtest(
    sleeve_returns: Mapping[str, Sequence[float]],
    market_context: Sequence[MarketContextBar],
    cfg: Optional[PrimeAllocatorConfig] = None,
    stack: PrimeStackDefinition = APEX_PRIME_V3_STACK,
    decision_ts_series: Optional[Sequence[int]] = None,
    use_gp_rebalance: bool = True,
) -> Dict[str, Any]:
    """Run strictly causal bar-by-bar allocation & execution-realistic backtest for APEX Prime v3."""
    config = cfg or PrimeAllocatorConfig()
    sleeve_ids = stack.sleeve_ids
    n_sleeves = len(sleeve_ids)

    for sid in sleeve_ids:
        if sid not in sleeve_returns:
            raise ValueError(f"missing sleeve return series for {sid!r}")
    t_len = len(market_context)
    if t_len == 0:
        raise ValueError("market_context must be non-empty")
    for sid in sleeve_ids:
        if len(sleeve_returns[sid]) != t_len:
            raise ValueError(f"sleeve {sid!r} length {len(sleeve_returns[sid])} != {t_len}")
    if decision_ts_series is not None and len(decision_ts_series) != t_len:
        raise ValueError("decision_ts_series length must match market_context length")

    # Build row-major matrix of raw sleeve returns (checked causally at each bar t)
    rows_raw: List[List[float]] = [
        [float(sleeve_returns[sid][t]) if _is_finite_number(sleeve_returns[sid][t]) else float("nan") for sid in sleeve_ids]
        for t in range(t_len)
    ]

    weight_history: List[List[float]] = []
    regime_history: List[str] = []
    enb_history: List[float] = []
    gross_returns: List[float] = []
    net_returns: List[float] = []
    turnover_history: List[float] = []

    prev_w = [0.0] * n_sleeves
    causal_clean_rows: List[List[float]] = []

    for t in range(t_len):
        ctx = market_context[t]
        dec_ts = int(decision_ts_series[t]) if decision_ts_series is not None else int(ctx.arrival_ts_ms)
        row_t = rows_raw[t]
        row_valid = all(math.isfinite(x) for x in row_t)

        # 1. Realize bar t gross return on held weights decided at t-1 (held[t] = prev_w)
        bar_gross = sum(prev_w[i] * row_t[i] for i in range(n_sleeves)) if (t > 0 and row_valid) else 0.0

        # 2. Fail-closed check on sleeve return row or market context
        if not row_valid:
            regime = REGIME_FAIL_CLOSED_HALT
            target_gross = 0.0
            w_t = [0.0] * n_sleeves
            enb_t = 0.0
        else:
            causal_clean_rows.append(row_t)
            window_rows = causal_clean_rows[-config.cov_lookback_bars :]
            cov_t, corr_t, vols_t = compute_causal_covariance(window_rows, shrinkage=config.cov_shrinkage)

            # Strictly causal average off-diagonal pairwise correlation
            off_sum = 0.0
            off_cnt = 0
            for i in range(n_sleeves):
                for j in range(i + 1, n_sleeves):
                    off_sum += corr_t[i][j]
                    off_cnt += 1
            avg_corr_t = off_sum / max(off_cnt, 1)

            regime, target_gross = classify_regime_causal(ctx, dec_ts, avg_corr_t, config)
            if regime == REGIME_FAIL_CLOSED_HALT:
                w_t = [0.0] * n_sleeves
                enb_t = 0.0
            else:
                aim_w, _ = optimize_enb_cluster_weights(
                    cov_matrix=cov_t,
                    corr_matrix=corr_t,
                    vols=vols_t,
                    regime=regime,
                    target_gross=target_gross,
                    stack=stack,
                    cfg=config,
                )
                if use_gp_rebalance:
                    w_t = apply_gp_partial_rebalance(
                        prev_weights=prev_w,
                        aim_weights=aim_w,
                        vols=vols_t,
                        regime=regime,
                        target_gross=target_gross,
                        stack=stack,
                        cfg=config,
                    )
                else:
                    w_t = aim_w
                enb_t = compute_enb(w_t, cov_t)

        # 3. Execution cost on turnover |w_t - prev_w| (half-spread + fee + slippage via est_roundtrip_cost_bp * 0.5 one-way)
        bar_turn = 0.0
        bar_cost = 0.0
        for i, sp in enumerate(stack.sleeves):
            dw = abs(w_t[i] - prev_w[i])
            bar_turn += dw
            # One-way friction = 0.5 * roundtrip_cost_bp * cost_mult
            bar_cost += dw * (0.5 * sp.est_roundtrip_cost_bp * 1e-4) * config.cost_mult

        bar_net = bar_gross - bar_cost

        weight_history.append([_clean_float(x, 8) for x in w_t])
        regime_history.append(regime)
        enb_history.append(_clean_float(enb_t, 4))
        gross_returns.append(_clean_float(bar_gross, 8))
        net_returns.append(_clean_float(bar_net, 8))
        turnover_history.append(_clean_float(bar_turn, 6))
        prev_w = w_t

    latest_w = weight_history[-1]
    bucket_totals = {b: 0.0 for b in stack.risk_buckets}
    for i, sp in enumerate(stack.sleeves):
        bucket_totals[sp.risk_bucket] += latest_w[i]

    regime_counts: Dict[str, int] = {}
    for r in regime_history:
        regime_counts[r] = regime_counts.get(r, 0) + 1

    active_enbs = [e for e in enb_history if e > 0.0]
    avg_enb = sum(active_enbs) / len(active_enbs) if active_enbs else 0.0

    return {
        "stack_id": stack.stack_id,
        "mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "gross_metrics": compute_portfolio_stats(gross_returns),
        "net_metrics": compute_portfolio_stats(net_returns),
        "gross_returns": gross_returns,
        "net_returns": net_returns,
        "weight_history": weight_history,
        "latest_weights": {sleeve_ids[i]: _clean_float(latest_w[i], 6) for i in range(n_sleeves)},
        "latest_bucket_weights": {b: _clean_float(v, 6) for b, v in bucket_totals.items()},
        "regime_history": regime_history,
        "latest_regime": regime_history[-1],
        "regime_counts": regime_counts,
        "enb_history": enb_history,
        "latest_enb": _clean_float(enb_history[-1], 4),
        "avg_enb": _clean_float(avg_enb, 4),
        "avg_daily_turnover": _clean_float(sum(turnover_history) / max(len(turnover_history), 1), 6),
        "total_turnover": _clean_float(sum(turnover_history), 6),
    }


# ---------------------------------------------------------------------------
# Purged Walk-Forward OOS Evaluator & CSCV PBO
# ---------------------------------------------------------------------------
def run_purged_walk_forward_oos(
    sleeve_returns: Mapping[str, Sequence[float]],
    market_context: Sequence[MarketContextBar],
    cfg: Optional[PrimeAllocatorConfig] = None,
    stack: PrimeStackDefinition = APEX_PRIME_V3_STACK,
    n_splits: int = 4,
    purge_bars: int = 5,
    embargo_bars: int = 5,
    min_train_bars: int = 60,
) -> Dict[str, Any]:
    """Evaluate strict Purged Walk-Forward Out-of-Sample performance with purge + embargo gaps."""
    config = cfg or PrimeAllocatorConfig()
    t_len = len(market_context)
    if t_len < min_train_bars + n_splits * (purge_bars + 10):
        raise ValueError("insufficient bars for purged walk-forward OOS evaluation")

    # Compute deterministic chronological expanding folds with explicit purge + embargo
    usable_oos = t_len - min_train_bars
    stride = usable_oos // n_splits
    if stride <= purge_bars + 4:
        raise ValueError("stride too narrow for purge_bars")

    # Run causal backtest once on strictly causal filtration up to each fold test boundary
    # (and verify zero leakage across train/test boundaries by resetting covariance strictly on train+past OOS)
    sleeve_ids = stack.sleeve_ids
    stitched_oos_net: List[float] = []
    stitched_oos_gross: List[float] = []
    fold_reports: List[Dict[str, Any]] = []

    for fold in range(n_splits):
        train_end = min_train_bars + fold * stride - 1
        test_start = train_end + purge_bars + 1
        test_end = min(t_len - 1, test_start + (stride - purge_bars - embargo_bars) - 1)
        if test_end - test_start < 4:
            test_end = min(t_len - 1, test_start + 8)
        if test_start >= t_len - 1:
            break

        # Slice strictly [0 .. test_end] so future folds > test_end do not even exist in memory
        sub_returns = {sid: list(sleeve_returns[sid][: test_end + 1]) for sid in sleeve_ids}
        sub_ctx = list(market_context[: test_end + 1])
        res = run_prime_v3_backtest(sub_returns, sub_ctx, cfg=config, stack=stack)

        fold_net = res["net_returns"][test_start : test_end + 1]
        fold_gross = res["gross_returns"][test_start : test_end + 1]
        stitched_oos_net.extend(fold_net)
        stitched_oos_gross.extend(fold_gross)

        f_stats = compute_portfolio_stats(fold_net)
        fold_reports.append(
            {
                "fold": fold + 1,
                "train_range": [0, train_end],
                "purge_gap_bars": int(purge_bars),
                "embargo_bars": int(embargo_bars),
                "test_range": [test_start, test_end],
                "test_bars": len(fold_net),
                "oos_net_sharpe": f_stats["sharpe"],
                "oos_max_drawdown": f_stats["max_drawdown"],
                "oos_cum_return": f_stats["cumulative_return"],
            }
        )

    oos_net_stats = compute_portfolio_stats(stitched_oos_net)
    oos_gross_stats = compute_portfolio_stats(stitched_oos_gross)

    return {
        "n_splits": len(fold_reports),
        "purge_bars": int(purge_bars),
        "embargo_bars": int(embargo_bars),
        "total_oos_bars": len(stitched_oos_net),
        "oos_net_metrics": oos_net_stats,
        "oos_gross_metrics": oos_gross_stats,
        "folds": fold_reports,
    }


def compute_pbo_cscv(
    candidate_returns: Mapping[str, Sequence[float]],
    n_blocks: int = 8,
) -> Dict[str, Any]:
    """Compute Probability of Backtest Overfitting (PBO) via CSCV (Bailey et al. 2014).

    Pure stdlib implementation over `C(n_blocks, n_blocks // 2)` symmetric splits.
    """
    if n_blocks < 4 or n_blocks % 2 != 0:
        raise ValueError("n_blocks must be an even integer >= 4")
    names = sorted(candidate_returns.keys())
    m = len(names)
    if m < 2:
        raise ValueError("need at least 2 candidate return series for CSCV PBO")

    t_len = len(candidate_returns[names[0]])
    for name in names:
        if len(candidate_returns[name]) != t_len:
            raise ValueError("all candidate return series must have identical length")
    block_len = t_len // n_blocks
    if block_len < 4:
        raise ValueError("series too short for requested n_blocks")

    usable_t = block_len * n_blocks
    # Pre-slice blocks per candidate
    blocks: List[List[List[float]]] = []
    for name in names:
        series = list(candidate_returns[name][:usable_t])
        blocks.append([series[b * block_len : (b + 1) * block_len] for b in range(n_blocks)])

    def _sharpe(vals: Sequence[float]) -> float:
        k = len(vals)
        if k < 2:
            return 0.0
        mu = sum(vals) / k
        var = sum((x - mu) ** 2 for x in vals) / (k - 1)
        sd = math.sqrt(max(var, 0.0))
        return (mu / sd) * math.sqrt(DAYS_PER_YEAR) if sd > 1e-12 else 0.0

    half = n_blocks // 2
    all_idx = set(range(n_blocks))
    logits: List[float] = []
    underperform_count = 0

    for train_combo in itertools.combinations(range(n_blocks), half):
        test_combo = sorted(all_idx - set(train_combo))
        is_sharpes: List[float] = []
        oos_sharpes: List[float] = []
        for c_idx in range(m):
            tr_vals = [x for b in train_combo for x in blocks[c_idx][b]]
            te_vals = [x for b in test_combo for x in blocks[c_idx][b]]
            is_sharpes.append(_sharpe(tr_vals))
            oos_sharpes.append(_sharpe(te_vals))

        best_is_idx = max(range(m), key=lambda i: (is_sharpes[i], -i))
        best_oos_val = oos_sharpes[best_is_idx]
        # Rank of best IS candidate in OOS (1 = worst, m = best)
        rank = 1 + sum(1 for v in oos_sharpes if v < best_oos_val)
        omega = min(max(rank / float(m + 1), 1e-6), 1.0 - 1e-6)
        logit = math.log(omega / (1.0 - omega))
        logits.append(logit)
        if logit <= 0.0:
            underperform_count += 1

    n_splits = len(logits)
    logits_sorted = sorted(logits)
    med_logit = logits_sorted[n_splits // 2] if n_splits > 0 else 0.0
    pbo = underperform_count / float(max(n_splits, 1))

    return {
        "pbo": _clean_float(pbo, 4),
        "median_logit": _clean_float(med_logit, 4),
        "n_blocks": int(n_blocks),
        "n_cscv_splits": int(n_splits),
        "candidate_count": int(m),
    }


# ---------------------------------------------------------------------------
# 7-Crisis Historical Crypto Stress Replay (PORTFOLIO_STRESS_VAR_SPEC.md)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class CrisisScenario:
    scenario_id: str
    label: str
    btc_shock: float
    corr_to_one_jump: float
    basis_dislocation_bp: float
    counterparty_haircut: float
    collateral_depeg: float
    adl_haircut: float
    vol_spike_mult: float
    cascade_flush_magnitude: float
    regime_triggered: str


SEVEN_CRISIS_SCENARIOS: Tuple[CrisisScenario, ...] = (
    CrisisScenario(
        scenario_id="black_thursday_2020",
        label="COVID Liquidity Crash (Mar 2020)",
        btc_shock=-0.45,
        corr_to_one_jump=0.96,
        basis_dislocation_bp=320.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.01,
        adl_haircut=0.05,
        vol_spike_mult=3.8,
        cascade_flush_magnitude=0.95,
        regime_triggered=REGIME_CONTAGION_DEFENSE,
    ),
    CrisisScenario(
        scenario_id="may_2021_liquidation_crash",
        label="China Ban & Leverage Flush (May 2021)",
        btc_shock=-0.30,
        corr_to_one_jump=0.92,
        basis_dislocation_bp=240.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.005,
        adl_haircut=0.05,
        vol_spike_mult=3.0,
        cascade_flush_magnitude=0.90,
        regime_triggered=REGIME_HIGH_VOL_STRESS,
    ),
    CrisisScenario(
        scenario_id="luna_ust_contagion_2022",
        label="Terra/LUNA & 3AC Contagion (May 2022)",
        btc_shock=-0.35,
        corr_to_one_jump=0.94,
        basis_dislocation_bp=280.0,
        counterparty_haircut=0.05,
        collateral_depeg=0.04,
        adl_haircut=0.08,
        vol_spike_mult=3.2,
        cascade_flush_magnitude=0.80,
        regime_triggered=REGIME_CONTAGION_DEFENSE,
    ),
    CrisisScenario(
        scenario_id="ftx_venue_insolvency_2022",
        label="FTX/Alameda Insolvency (Nov 2022)",
        btc_shock=-0.25,
        corr_to_one_jump=0.90,
        basis_dislocation_bp=260.0,
        counterparty_haircut=0.25,  # mitigated by multi-venue cap vs single-venue exposure
        collateral_depeg=0.02,
        adl_haircut=0.06,
        vol_spike_mult=2.6,
        cascade_flush_magnitude=0.70,
        regime_triggered=REGIME_CONTAGION_DEFENSE,
    ),
    CrisisScenario(
        scenario_id="usdc_depeg_2023",
        label="SVB / USDC Collateral Depeg (Mar 2023)",
        btc_shock=-0.12,
        corr_to_one_jump=0.85,
        basis_dislocation_bp=180.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.13,
        adl_haircut=0.02,
        vol_spike_mult=2.2,
        cascade_flush_magnitude=0.50,
        regime_triggered=REGIME_HIGH_VOL_STRESS,
    ),
    CrisisScenario(
        scenario_id="yen_carry_shock_2024",
        label="BoJ Yen Carry Unwind (Aug 2024)",
        btc_shock=-0.18,
        corr_to_one_jump=0.91,
        basis_dislocation_bp=190.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.005,
        adl_haircut=0.04,
        vol_spike_mult=2.5,
        cascade_flush_magnitude=0.75,
        regime_triggered=REGIME_HIGH_VOL_STRESS,
    ),
    CrisisScenario(
        scenario_id="hl_adl_cascade_2025",
        label="Hyperliquid Thin-Book ADL Cascade (2025)",
        btc_shock=-0.22,
        corr_to_one_jump=0.93,
        basis_dislocation_bp=250.0,
        counterparty_haircut=0.00,
        collateral_depeg=0.01,
        adl_haircut=0.25,
        vol_spike_mult=2.9,
        cascade_flush_magnitude=0.85,
        regime_triggered=REGIME_CONTAGION_DEFENSE,
    ),
)


def run_seven_crisis_stress_replay(
    weights_by_sleeve: Mapping[str, float],
    stack: PrimeStackDefinition = APEX_PRIME_V3_STACK,
    apply_regime_throttle: bool = True,
    survival_dd_limit: float = 0.20,
) -> Dict[str, Any]:
    """Replay all 7 historical crypto crisis shocks against a portfolio weight vector."""
    spec_map = {s.sleeve_id: s for s in stack.sleeves}
    scenario_results: List[Dict[str, Any]] = []

    for sc in SEVEN_CRISIS_SCENARIOS:
        gross_scale = REGIME_GROSS_SCALES[sc.regime_triggered] if apply_regime_throttle else 1.0
        total_pnl = 0.0
        for sid, w_raw in weights_by_sleeve.items():
            sp = spec_map.get(sid)
            if sp is None or abs(w_raw) <= 1e-12:
                continue
            w_eff = float(w_raw) * gross_scale
            # Directional crisis beta PnL
            beta_pnl = w_eff * sp.crisis_beta * sc.btc_shock
            # Basis dislocation drag on hedged carry/basis sleeves
            basis_loss = abs(w_eff) * sp.basis_sensitivity * sc.corr_to_one_jump * (sc.basis_dislocation_bp * 1e-4)
            # Counterparty + collateral depeg haircut
            cp_loss = abs(w_eff) * sp.venue_concentration * sc.counterparty_haircut
            depeg_loss = abs(w_eff) * sp.depeg_sensitivity * sc.collateral_depeg
            # ADL haircut on profitable short/hedged legs
            adl_loss = abs(w_eff) * sp.adl_sensitivity * sc.adl_haircut * 0.15
            # Positive convexity / gamma / post-cascade mechanical rebound offsets
            convex_gain = abs(w_eff) * sp.vol_convexity_payoff * (sc.vol_spike_mult - 1.0) * 0.25
            rebound_gain = abs(w_eff) * sp.liquidation_rebound_payoff * sc.cascade_flush_magnitude * 0.40

            sleeve_pnl = beta_pnl - basis_loss - cp_loss - depeg_loss - adl_loss + convex_gain + rebound_gain
            total_pnl += sleeve_pnl

        dd = max(0.0, -total_pnl)
        scenario_results.append(
            {
                "scenario_id": sc.scenario_id,
                "label": sc.label,
                "regime_triggered": sc.regime_triggered,
                "effective_gross_scale": _clean_float(gross_scale, 4),
                "portfolio_pnl_pct": _clean_float(total_pnl, 6),
                "stress_drawdown_pct": _clean_float(dd, 6),
                "survived": bool(dd < survival_dd_limit),
            }
        )

    worst_dd = max(r["stress_drawdown_pct"] for r in scenario_results)
    mean_dd = sum(r["stress_drawdown_pct"] for r in scenario_results) / len(scenario_results)
    all_survived = all(r["survived"] for r in scenario_results)

    return {
        "scenario_count": len(scenario_results),
        "survival_dd_limit": _clean_float(survival_dd_limit, 4),
        "all_crises_survived": bool(all_survived),
        "worst_crisis_drawdown": _clean_float(worst_dd, 6),
        "mean_crisis_drawdown": _clean_float(mean_dd, 6),
        "scenarios": scenario_results,
    }


# ---------------------------------------------------------------------------
# Side-by-Side Stack Comparison Matrix (5 Institutional Stacks)
# ---------------------------------------------------------------------------
def _eval_static_subset_stack(
    stack_name: str,
    weights_map: Mapping[str, float],
    sleeve_returns: Mapping[str, Sequence[float]],
    stack: PrimeStackDefinition,
    apply_regime_throttle: bool,
    market_context: Sequence[MarketContextBar],
    cfg: PrimeAllocatorConfig,
) -> Dict[str, Any]:
    """Evaluate a benchmark stack on the exact same panel, cost model, and 7-crisis stress."""
    t_len = len(market_context)
    spec_map = {s.sleeve_id: s for s in stack.sleeves}
    sleeve_ids = stack.sleeve_ids
    n_sleeves = len(sleeve_ids)

    gross_r: List[float] = []
    net_r: List[float] = []
    turn_list: List[float] = []
    prev_w = {sid: 0.0 for sid in sleeve_ids}

    for t in range(t_len):
        ctx = market_context[t]
        bar_g = sum(prev_w[sid] * float(sleeve_returns[sid][t]) for sid in sleeve_ids) if t > 0 else 0.0
        scale = 1.0
        if apply_regime_throttle:
            reg, scale = classify_regime_causal(ctx, ctx.arrival_ts_ms, 0.25, cfg)
            if reg == REGIME_FAIL_CLOSED_HALT:
                scale = 0.0

        cur_w = {sid: float(weights_map.get(sid, 0.0)) * scale for sid in sleeve_ids}
        bar_cost = 0.0
        bar_turn = 0.0
        for sid in sleeve_ids:
            dw = abs(cur_w[sid] - prev_w[sid])
            bar_turn += dw
            bar_cost += dw * (0.5 * spec_map[sid].est_roundtrip_cost_bp * 1e-4) * cfg.cost_mult

        gross_r.append(_clean_float(bar_g, 8))
        net_r.append(_clean_float(bar_g - bar_cost, 8))
        turn_list.append(bar_turn)
        prev_w = cur_w

    # Full-panel covariance for ENB comparison
    rows = [[float(sleeve_returns[sid][t]) for sid in sleeve_ids] for t in range(t_len)]
    cov, _, _ = compute_causal_covariance(rows, shrinkage=cfg.cov_shrinkage)
    w_vec = [float(weights_map.get(sid, 0.0)) for sid in sleeve_ids]
    enb_val = compute_enb(w_vec, cov)
    stress = run_seven_crisis_stress_replay(
        weights_map,
        stack=stack,
        apply_regime_throttle=apply_regime_throttle,
    )
    net_stats = compute_portfolio_stats(net_r)
    gross_stats = compute_portfolio_stats(gross_r)

    return {
        "stack_name": stack_name,
        "sleeve_count": sum(1 for v in weights_map.values() if v > 1e-6),
        "gross_sharpe": gross_stats["sharpe"],
        "net_sharpe": net_stats["sharpe"],
        "annualized_return": net_stats["annualized_return"],
        "annualized_vol": net_stats["annualized_vol"],
        "max_drawdown": net_stats["max_drawdown"],
        "calmar": net_stats["calmar"],
        "psr": net_stats["psr"],
        "dsr": net_stats["dsr"],
        "enb": _clean_float(enb_val, 4),
        "avg_daily_turnover": _clean_float(sum(turn_list) / max(len(turn_list), 1), 6),
        "worst_crisis_drawdown": stress["worst_crisis_drawdown"],
        "mean_crisis_drawdown": stress["mean_crisis_drawdown"],
        "all_crises_survived": stress["all_crises_survived"],
        "net_returns": net_r,
    }


def build_stack_comparison_matrix(
    sleeve_returns: Mapping[str, Sequence[float]],
    market_context: Sequence[MarketContextBar],
    cfg: Optional[PrimeAllocatorConfig] = None,
    stack: PrimeStackDefinition = APEX_PRIME_V3_STACK,
) -> Dict[str, Any]:
    """Compare hl_core vs stack_core vs stack_combo vs apex_all_weather_superstack vs apex_prime_v3."""
    config = cfg or PrimeAllocatorConfig()

    hl_core_w = {"hl_core_v2_turbo": 1.00}
    stack_core_w = {
        "hl_core_v2_turbo": 0.50,
        "weekend_fade_v2_meta": 0.25,
        "bayes_trend_v2_smart": 0.25,
    }
    stack_combo_w = {
        "hl_core_v2_turbo": 0.35,
        "weekend_fade_v2_meta": 0.20,
        "bayes_trend_v2_smart": 0.25,
        "unlock_v2_beta_neutral": 0.20,
    }
    # Wave 9 9-sleeve all-weather superstack (excludes the 3 new Wave 10 uncorrelated alpha engines)
    all_weather_w = {
        "hl_core_v2_turbo": 0.16,
        "weekend_fade_v2_meta": 0.10,
        "bayes_trend_v2_smart": 0.13,
        "unlock_v2_beta_neutral": 0.10,
        "cross_venue_funding_arb": 0.12,
        "whalley_wilmott_gamma_scalp": 0.11,
        "rough_vol_var_swap": 0.10,
        "stoikov_ofi_maker": 0.09,
        "causal_whale_flow": 0.09,
    }

    rows_summary: List[Dict[str, Any]] = []
    candidate_series: Dict[str, List[float]] = {}

    benchmarks = (
        ("hl_core", hl_core_w, False),
        ("stack_core", stack_core_w, False),
        ("stack_combo", stack_combo_w, False),
        ("apex_all_weather_superstack", all_weather_w, True),
    )

    for name, w_map, use_throttle in benchmarks:
        ev = _eval_static_subset_stack(
            stack_name=name,
            weights_map=w_map,
            sleeve_returns=sleeve_returns,
            stack=stack,
            apply_regime_throttle=use_throttle,
            market_context=market_context,
            cfg=config,
        )
        candidate_series[name] = ev.pop("net_returns")
        rows_summary.append(ev)

    # APEX Prime v3 (full 12-sleeve / 5-bucket ENB + GP + 4-regime dynamic allocator)
    prime_bt = run_prime_v3_backtest(sleeve_returns, market_context, cfg=config, stack=stack, use_gp_rebalance=True)
    prime_no_gp = run_prime_v3_backtest(sleeve_returns, market_context, cfg=config, stack=stack, use_gp_rebalance=False)
    prime_stress = run_seven_crisis_stress_replay(
        prime_bt["latest_weights"],
        stack=stack,
        apply_regime_throttle=True,
    )

    candidate_series["apex_prime_v3"] = prime_bt["net_returns"]
    candidate_series["apex_prime_v3_no_gp"] = prime_no_gp["net_returns"]

    pbo_report = compute_pbo_cscv(candidate_series, n_blocks=8)

    p_net = prime_bt["net_metrics"]
    p_gross = prime_bt["gross_metrics"]
    rows_summary.append(
        {
            "stack_name": "apex_prime_v3",
            "sleeve_count": len(stack.sleeves),
            "gross_sharpe": p_gross["sharpe"],
            "net_sharpe": p_net["sharpe"],
            "annualized_return": p_net["annualized_return"],
            "annualized_vol": p_net["annualized_vol"],
            "max_drawdown": p_net["max_drawdown"],
            "calmar": p_net["calmar"],
            "psr": p_net["psr"],
            "dsr": p_net["dsr"],
            "enb": prime_bt["avg_enb"],
            "avg_daily_turnover": prime_bt["avg_daily_turnover"],
            "worst_crisis_drawdown": prime_stress["worst_crisis_drawdown"],
            "mean_crisis_drawdown": prime_stress["mean_crisis_drawdown"],
            "all_crises_survived": prime_stress["all_crises_survived"],
        }
    )

    return {
        "stacks": rows_summary,
        "cscv_pbo": pbo_report,
        "prime_backtest": prime_bt,
        "prime_crisis_stress": prime_stress,
    }


# ---------------------------------------------------------------------------
# Lookahead Shuffling Test & Synthetic Panel Builder (Integrates 3 New Engines!)
# ---------------------------------------------------------------------------
def run_superstack_lookahead_test(
    sleeve_returns: Mapping[str, Sequence[float]],
    market_context: Sequence[MarketContextBar],
    cfg: Optional[PrimeAllocatorConfig] = None,
    stack: PrimeStackDefinition = APEX_PRIME_V3_STACK,
    cutoff_idx: Optional[int] = None,
    seed: int = 20261122,
) -> Dict[str, Any]:
    """Mutate/shuffle all future bars `> cutoff_idx` across ALL 12 sleeves & context; assert bit-identical `<= cutoff_idx`."""
    config = cfg or PrimeAllocatorConfig()
    t_len = len(market_context)
    if t_len < 12:
        raise ValueError("need at least 12 bars for superstack lookahead shuffling test")
    cut = (t_len // 2) if cutoff_idx is None else int(cutoff_idx)
    if not (2 <= cut < t_len - 1):
        raise ValueError(f"cutoff_idx must be in [2, {t_len - 2}], got {cut}")

    base = run_prime_v3_backtest(sleeve_returns, market_context, cfg=config, stack=stack)

    rng = random.Random(seed)
    mut_returns: Dict[str, List[float]] = {}
    for sid in stack.sleeve_ids:
        orig = list(sleeve_returns[sid])
        tail = list(orig[cut + 1 :])
        rng.shuffle(tail)
        mut_tail = [x * rng.uniform(-2.0, 2.5) + rng.gauss(0.0, 0.01) for x in tail]
        mut_returns[sid] = orig[: cut + 1] + mut_tail

    mut_ctx = list(market_context[: cut + 1])
    for t in range(cut + 1, t_len):
        orig_c = market_context[t]
        mut_ctx.append(
            MarketContextBar(
                event_ts_ms=orig_c.event_ts_ms,
                arrival_ts_ms=orig_c.arrival_ts_ms,
                btc_ret=rng.gauss(0.0, 0.08),
                realized_vol_ann=rng.uniform(0.20, 1.40),
                drawdown_pct=rng.uniform(0.0, 0.15),
                trend_efficiency=rng.uniform(0.0, 1.0),
                contagion_index=rng.uniform(0.0, 1.0),
            )
        )

    mut = run_prime_v3_backtest(mut_returns, mut_ctx, cfg=config, stack=stack)

    w_mismatches = sum(1 for t in range(cut + 1) if base["weight_history"][t] != mut["weight_history"][t])
    r_mismatches = sum(1 for t in range(cut + 1) if base["regime_history"][t] != mut["regime_history"][t])
    n_mismatches = sum(1 for t in range(cut + 1) if base["net_returns"][t] != mut["net_returns"][t])
    total_mismatches = w_mismatches + r_mismatches + n_mismatches

    digest = hashlib.sha256(
        dumps_strict_json(
            {
                "weights": base["weight_history"][: cut + 1],
                "regimes": base["regime_history"][: cut + 1],
                "net_returns": base["net_returns"][: cut + 1],
            }
        ).encode("utf-8")
    ).hexdigest()[:16]

    return {
        "passed": total_mismatches == 0,
        "cutoff_idx": cut,
        "checked_prefix_bars": cut + 1,
        "weight_mismatches": w_mismatches,
        "regime_mismatches": r_mismatches,
        "return_mismatches": n_mismatches,
        "prefix_sha256_16": digest,
    }


def build_synthetic_prime_panel(
    n_days: int = 240,
    seed: int = 20261122,
) -> Tuple[Dict[str, List[float]], List[MarketContextBar]]:
    """Build deterministic realistic 12-sleeve daily panel combining the 3 real Wave 10 engines + 9 benchmark sleeves."""
    rng = random.Random(seed)
    base_ts = 1_735_689_600_000
    day_ms = 86_400_000

    # 1. Generate ACTUAL deterministic net returns from our 3 new Wave 10 alpha engines
    #    evaluated on standalone 1x sleeve capital (portfolio-level <=20% cap applied by Prime v3).
    basis_bars = _basis_alpha.make_synthetic_basis_series(n_bars=n_days, seed=seed + 1)
    basis_bt = _basis_alpha.backtest_basis_term_structure(
        basis_bars,
        cfg=_basis_alpha.BasisConfig(max_position_weight=0.80),
    )
    basis_ret = list(basis_bt["net_returns"])

    lst_bars = _lst_alpha.make_synthetic_lst_peg_series(n_bars=n_days, seed=seed + 3)
    lst_bt = _lst_alpha.backtest_lst_peg_arb(
        lst_bars,
        cfg=_lst_alpha.LstPegConfig(max_position_weight=0.75),
    )
    lst_ret = list(lst_bt["net_returns"])

    casc_bars = _cascade_alpha.make_synthetic_cascade_series(n_bars=n_days, seed=seed + 2)
    casc_bt = _cascade_alpha.backtest_cascade_rebound(
        casc_bars,
        cfg=_cascade_alpha.CascadeReboundConfig(max_weight=0.60, target_risk_per_trade=0.025),
    )
    casc_ret = list(casc_bt["net_returns"])

    # 2. Generate realistic shared market/vol/carry/trend factors spanning all 4 regimes
    market_context: List[MarketContextBar] = []
    btc_rets: List[float] = []
    carry_factor: List[float] = []
    vol_factor: List[float] = []
    trend_factor: List[float] = []
    flow_factor: List[float] = []

    for t in range(n_days):
        # Embed deterministic windows for all 4 regimes (works cleanly for any n_days >= 180)
        if 55 <= t < 80:
            # Trending momentum window
            mu_b, sd_b = 0.005, 0.024
            rv_ann = 0.50 + rng.uniform(-0.04, 0.06)
            eff = 0.66 + rng.uniform(-0.04, 0.12)
            contagion = 0.22 + rng.uniform(0.0, 0.08)
            dd_obs = 0.015 + rng.uniform(0.0, 0.018)
        elif 110 <= t < 130:
            # High-vol stress window (strictly triggers HIGH_VOL_STRESS, below contagion thresholds)
            mu_b, sd_b = -0.004, 0.042
            rv_ann = 0.82 + rng.uniform(-0.03, 0.10)
            eff = 0.38 + rng.uniform(-0.08, 0.08)
            contagion = 0.48 + rng.uniform(0.0, 0.10)
            dd_obs = 0.062 + rng.uniform(0.0, 0.018)
        elif 155 <= t < 175:
            # Contagion defense window (triggers CONTAGION_DEFENSE)
            mu_b, sd_b = -0.010, 0.055
            rv_ann = 1.02 + rng.uniform(-0.05, 0.18)
            eff = 0.34 + rng.uniform(-0.08, 0.08)
            contagion = 0.80 + rng.uniform(-0.04, 0.12)
            dd_obs = 0.115 + rng.uniform(0.0, 0.035)
        else:
            # Calm carry window
            mu_b, sd_b = 0.0004, 0.018
            rv_ann = 0.38 + rng.uniform(-0.04, 0.08)
            eff = 0.32 + rng.uniform(-0.06, 0.10)
            contagion = 0.18 + rng.uniform(0.0, 0.08)
            dd_obs = 0.010 + rng.uniform(0.0, 0.020)

        b_ret = rng.gauss(mu_b, sd_b)
        btc_rets.append(b_ret)

        # Shared crypto liquidity/risk factors (creates realistic cross-sleeve correlation ~0.12-0.25)
        carry_factor.append(0.00025 + rng.gauss(0.0, 0.0048) - (0.0040 if contagion > 0.70 else 0.0))
        vol_factor.append(0.00010 + rng.gauss(0.0, 0.0052) + (0.0045 if rv_ann > 0.72 else -0.0003))
        trend_factor.append(0.00018 + rng.gauss(0.0, 0.0058) + (0.0028 if eff > 0.55 else -0.0005))
        flow_factor.append(0.00020 + rng.gauss(0.0, 0.0046))

        ev_ts = base_ts + t * day_ms
        market_context.append(
            MarketContextBar(
                event_ts_ms=ev_ts,
                arrival_ts_ms=ev_ts + 500,
                btc_ret=round(b_ret, 6),
                realized_vol_ann=round(rv_ann, 4),
                drawdown_pct=round(dd_obs, 6),
                trend_efficiency=round(min(1.0, max(0.0, eff)), 4),
                contagion_index=round(min(1.0, max(0.0, contagion)), 4),
            )
        )

    def _realistic_sleeve(base_f: Sequence[float], beta_m: float, mu_idio: float, sd_idio: float) -> List[float]:
        return [
            round(base_f[t] * 0.55 + btc_rets[t] * beta_m + rng.gauss(mu_idio, sd_idio), 8)
            for t in range(n_days)
        ]

    # Honest, non-inflated individual sleeve returns (standalone Sharpe ~0.5 - 1.2, realistic noise/DD)
    sleeve_returns: Dict[str, List[float]] = {
        "hl_core_v2_turbo": _realistic_sleeve(carry_factor, 0.09, 0.00018, 0.0052),
        "weekend_fade_v2_meta": _realistic_sleeve(flow_factor, 0.05, 0.00015, 0.0058),
        "bayes_trend_v2_smart": _realistic_sleeve(trend_factor, 0.11, 0.00016, 0.0072),
        "unlock_v2_beta_neutral": _realistic_sleeve(carry_factor, -0.02, 0.00017, 0.0058),
        "basis_term_structure_alpha": basis_ret,
        "lst_peg_yield_arb": lst_ret,
        "cross_venue_funding_arb": _realistic_sleeve(carry_factor, 0.04, 0.00015, 0.0044),
        "whalley_wilmott_gamma_scalp": _realistic_sleeve(vol_factor, -0.06, 0.00014, 0.0062),
        "rough_vol_var_swap": _realistic_sleeve(vol_factor, -0.05, 0.00015, 0.0058),
        "stoikov_ofi_maker": _realistic_sleeve(flow_factor, 0.05, 0.00016, 0.0046),
        "liquidation_cascade_rebound": casc_ret,
        "causal_whale_flow": _realistic_sleeve(trend_factor, 0.06, 0.00014, 0.0065),
    }

    return sleeve_returns, market_context


# ---------------------------------------------------------------------------
# Sprint 14 UI-Ready Dashboard Payload Builder (Secret-Free, RFC-8259 JSON)
# ---------------------------------------------------------------------------
def build_prime_stack_dashboard_payload(
    sleeve_returns: Optional[Mapping[str, Sequence[float]]] = None,
    market_context: Optional[Sequence[MarketContextBar]] = None,
    cfg: Optional[PrimeAllocatorConfig] = None,
    stack: PrimeStackDefinition = APEX_PRIME_V3_STACK,
) -> Dict[str, Any]:
    """Build a complete, secret-free, RFC-8259 JSON dashboard payload for APEX Terminal (Sprint 14)."""
    config = cfg or PrimeAllocatorConfig()
    if sleeve_returns is None or market_context is None:
        sleeve_returns, market_context = build_synthetic_prime_panel(n_days=240, seed=20261122)

    comparison = build_stack_comparison_matrix(
        sleeve_returns=sleeve_returns,
        market_context=market_context,
        cfg=config,
        stack=stack,
    )
    prime_bt = comparison["prime_backtest"]
    prime_stress = comparison["prime_crisis_stress"]
    pbo_report = comparison["cscv_pbo"]

    pwf = run_purged_walk_forward_oos(
        sleeve_returns=sleeve_returns,
        market_context=market_context,
        cfg=config,
        stack=stack,
    )
    lookahead = run_superstack_lookahead_test(
        sleeve_returns=sleeve_returns,
        market_context=market_context,
        cfg=config,
        stack=stack,
    )

    latest_w = prime_bt["latest_weights"]
    latest_buckets = prime_bt["latest_bucket_weights"]
    active_sleeves = sum(1 for v in latest_w.values() if v >= 1e-4)

    # Latest causal pairwise correlation summary
    sleeve_ids = stack.sleeve_ids
    win_rows = [
        [float(sleeve_returns[sid][t]) for sid in sleeve_ids]
        for t in range(max(0, len(market_context) - config.cov_lookback_bars), len(market_context))
    ]
    _, corr_mat, _ = compute_causal_covariance(win_rows, shrinkage=config.cov_shrinkage)
    n_s = len(sleeve_ids)
    pair_sum = sum(corr_mat[i][j] for i in range(n_s) for j in range(i + 1, n_s))
    avg_corr = pair_sum / max(n_s * (n_s - 1) // 2, 1)

    payload: Dict[str, Any] = {
        "schema_version": "apex.prime.v3.dashboard.v1",
        "stack_id": stack.stack_id,
        "version": stack.version,
        "mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "candidate_status": CANDIDATE_STATUS,
        "advisory_only": ADVISORY_ONLY,
        "firm_registry_trials": FIRM_REGISTRY_TRIALS,
        "governance": {
            "max_bucket_weight_cap": _clean_float(config.max_bucket_weight, 4),
            "max_sleeve_weight_cap": _clean_float(config.max_sleeve_weight, 4),
            "min_active_sleeves_req": int(config.min_active_sleeves),
            "caps_satisfied": bool(
                max(latest_w.values(), default=0.0) <= config.max_sleeve_weight + 1e-6
                and max(latest_buckets.values(), default=0.0) <= config.max_bucket_weight + 1e-6
                and (active_sleeves >= config.min_active_sleeves or prime_bt["latest_regime"] == REGIME_FAIL_CLOSED_HALT)
            ),
        },
        "regime": {
            "current_regime": prime_bt["latest_regime"],
            "current_gross_scale": _clean_float(REGIME_GROSS_SCALES.get(prime_bt["latest_regime"], 0.0), 4),
            "regime_counts": prime_bt["regime_counts"],
        },
        "diversification": {
            "latest_enb": prime_bt["latest_enb"],
            "avg_enb": prime_bt["avg_enb"],
            "active_sleeves": int(active_sleeves),
            "max_sleeve_weight": _clean_float(max(latest_w.values(), default=0.0), 6),
            "max_bucket_weight": _clean_float(max(latest_buckets.values(), default=0.0), 6),
            "avg_pairwise_corr": _clean_float(avg_corr, 4),
        },
        "buckets": [
            {
                "bucket_id": b,
                "display_name": BUCKET_DISPLAY_NAMES.get(b, b),
                "weight": _clean_float(latest_buckets.get(b, 0.0), 6),
                "cap": _clean_float(config.max_bucket_weight, 4),
                "utilization_pct": _clean_float(
                    (latest_buckets.get(b, 0.0) / max(config.max_bucket_weight, 1e-9)) * 100.0, 2
                ),
            }
            for b in stack.risk_buckets
        ],
        "sleeves": [
            {
                **s.to_dict(),
                "current_weight": _clean_float(latest_w.get(s.sleeve_id, 0.0), 6),
            }
            for s in stack.sleeves
        ],
        "oos_validation": {
            "purged_walk_forward": pwf,
            "full_sample_net": prime_bt["net_metrics"],
            "full_sample_gross": prime_bt["gross_metrics"],
            "dsr": prime_bt["net_metrics"]["dsr"],
            "psr": prime_bt["net_metrics"]["psr"],
            "cscv_pbo": pbo_report,
            "avg_daily_turnover": prime_bt["avg_daily_turnover"],
        },
        "crisis_stress_replay": prime_stress,
        "stack_comparison_matrix": comparison["stacks"],
        "lookahead_audit": lookahead,
        "disclosures": [
            "PAPER_SHADOW_ONLY: zero live orders, zero exchange connections, live_order_capable=False.",
            "UNREGISTERED_RESEARCH_CANDIDATE: docs/HL_EDGE.md and apex/trials.py untouched; requires formal registration & sealed holdout prior to paper promotion.",
            "Statistical skepticism: DSR is deflated against firm-wide REGISTRY_TRIALS=320 and FIRM_SR_SD=0.91.",
        ],
    }

    # Verify strict RFC-8259 serialization before returning
    _ = dumps_strict_json(payload)
    return to_json_safe(payload)


# ======================================================================================================
# WAVE 33-H (Pure Lane A) - native Wave 28-32 interoperability overlay for `apex_prime_superstack`.
#
# Everything above this banner is unchanged legacy code. The overlay below is opt-in, additive and
# strictly PAPER_SHADOW_ONLY: it only reads caller-supplied snapshots and returns a sealed plain-dict
# decision record. It never imports `apex.live.*`, never sends or signs an order, never touches a
# ledger, and never mutates its inputs.
#
# Shared contract (identical across the ten Wave 33-H fund modules):
#   * exact `decimal.Decimal` (50-digit private context) for money, size, price and weights;
#   * unsafe inputs (bool, None, NaN, Inf, stale or future timestamps, malformed ids) raise
#     `Wave33FundOverlayError` (fail closed, never defaulted);
#   * policy vetoes never raise: they are returned in `vetoes` and the affected item is withheld.
#       - Drift (venue, program or protocol) is a legal ban, absolute, applies even to reduce-only;
#       - Kamino explicit `0 bp` flash fee without a decoded on-chain reserve is refused;
#       - MT5 is demo-only: any non-DEMO or missing account mode is refused;
#       - O4 global self-defence freeze / vetoed tokens block OPENINGS only (stale or malformed alert
#         fails closed to a freeze of openings);
#   * `reduce_only`, `HALT`, `FLATTEN`, `STOP_EXIT` and `RISK_REDUCTION` are unconditionally immune to
#     every throttle, crowding gate, entropy gate, O4 freeze and regime cut (they are never delayed,
#     shrunk or blocked by this overlay);
#   * output is strict RFC-8259 JSON (`allow_nan=False`) sealed with `overlay_sha256`.
# ======================================================================================================
import hashlib as _w33_hashlib
import json as _w33_json
import math as _w33_math
from decimal import Context as _W33Context
from decimal import Decimal as _W33D
from decimal import InvalidOperation as _W33InvalidOperation
from decimal import ROUND_HALF_EVEN as _W33_RHE
from decimal import localcontext as _w33_localcontext
from typing import Any as _W33Any
from typing import Mapping as _W33Mapping
from typing import Optional as _W33Optional
from typing import Sequence as _W33Sequence

WAVE33_FUND_UPGRADED: bool = True
WAVE33_OVERLAY_MODULE: str = "apex_prime_superstack"
WAVE33_OVERLAY_SCHEMA: str = "apex.wave33h.apex_prime_superstack.v1"
WAVE33_OVERLAY_EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"

_W33_CTX = _W33Context(prec=50, rounding=_W33_RHE)
_W33_ZERO = _W33D("0")
_W33_ONE = _W33D("1")
_W33_Q4 = _W33D("0.0001")
_W33_Q6 = _W33D("0.000001")
_W33_Q8 = _W33D("0.00000001")
_W33_MAX_ABS = _W33D("1e18")
_W33_MAX_EPOCH_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_W33_DEFAULT_MAX_AGE_MS = 300_000
_W33_ALNUM = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_W33_IDENT_REST = _W33_ALNUM | frozenset("_.:/-")
_W33_HEX = frozenset("0123456789abcdef")

# Hard policy tables (parity with `apex.composable_pod_stack_runtime` / `apex.cross_exchange_edge_loophole_matrix`).
_W33_DRIFT_PROGRAM_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_W33_DRIFT_TOKENS = frozenset({"drift", "driftv2", "driftprotocol", "driftperps"})
_W33_KAMINO_TOKENS = frozenset({"kamino", "klend"})
_W33_KAMINO_MARKET = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF"
_W33_MT5_TOKENS = frozenset({"mt5", "metatrader", "icmarkets", "icmarketsmt5", "metaquotes"})
_W33_REDUCTION_OVERRIDES = frozenset({"HALT", "FLATTEN", "STOP_EXIT", "RISK_REDUCTION", "REDUCE_ONLY"})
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


def _w33_dec(value: _W33Any, name: str, *, lo: _W33Any = None, hi: _W33Any = None) -> _W33D:
    """Strict finite Decimal parse. Rejects bool, None, NaN, Inf, garbage, absurd magnitudes."""
    if isinstance(value, bool) or value is None:
        _w33_fail("NUMERIC_BOOL_OR_NONE", f"{name} must be a finite number, got {type(value).__name__}")
    if isinstance(value, _W33D):
        num = value
    elif isinstance(value, int):
        num = _W33D(int(value))
    elif isinstance(value, float):
        f = float(value)
        if not _w33_math.isfinite(f):
            _w33_fail("NUMERIC_NON_FINITE", f"{name} must be finite, got {f!r}")
        num = _W33D(repr(f))
    elif isinstance(value, str):
        raw = value.strip()
        if not raw or len(raw) > 80:
            _w33_fail("NUMERIC_MALFORMED", f"{name} must be a non-empty numeric string (<= 80 chars)")
        try:
            num = _W33D(raw)
        except _W33InvalidOperation:
            _w33_fail("NUMERIC_MALFORMED", f"{name} is not a valid decimal: {value!r}")
    else:
        _w33_fail("NUMERIC_TYPE", f"{name} has unsupported numeric type {type(value).__name__}")
    if not num.is_finite():
        _w33_fail("NUMERIC_NON_FINITE", f"{name} must be finite (NaN/Inf rejected)")
    if abs(num) > _W33_MAX_ABS:
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} magnitude exceeds 1e18")
    if lo is not None and num < _W33D(str(lo)):
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} must be >= {lo} (got {num})")
    if hi is not None and num > _W33D(str(hi)):
        _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name} must be <= {hi} (got {num})")
    return _W33_ZERO if num == 0 else num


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
    """`^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}$` without `re` (some legacy modules whitelist their imports)."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 96
        and value[0] in _W33_ALNUM
        and all(ch in _W33_IDENT_REST for ch in value)
    )


def _w33_is_hex64(value: _W33Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(ch in _W33_HEX for ch in value)


def _w33_ident(value: _W33Any, name: str) -> str:
    if not _w33_is_ident(value):
        _w33_fail("IDENTIFIER_MALFORMED", f"{name} must be 1-96 chars of [A-Za-z0-9_.:/-] starting alphanumeric, got {value!r}")
    return value


def _w33_mapping(value: _W33Any, name: str) -> _W33Mapping:
    if not isinstance(value, _W33Mapping):
        _w33_fail("MAPPING_REQUIRED", f"{name} must be a Mapping, got {type(value).__name__}")
    return value


def _w33_clock(now_ms: _W33Any, max_age_ms: _W33Any) -> tuple:
    return (
        _w33_int(now_ms, "now_ms", lo=1, hi=_W33_MAX_EPOCH_MS),
        _w33_int(max_age_ms, "max_age_ms", lo=1, hi=86_400_000),
    )


def _w33_ts(value: _W33Any, name: str, *, now_ms: int, max_age_ms: int) -> int:
    """Timestamp must be an int epoch-ms, not in the future, not older than ``max_age_ms``."""
    ts = _w33_int(value, name, lo=0, hi=_W33_MAX_EPOCH_MS)
    if ts > now_ms:
        _w33_fail("FUTURE_TIMESTAMP", f"{name}={ts} is after now_ms={now_ms}")
    if now_ms - ts > max_age_ms:
        _w33_fail("STALE_TELEMETRY", f"{name} age {now_ms - ts}ms exceeds {max_age_ms}ms")
    return ts


def _w33_q(value: _W33D, quant: _W33D = _W33_Q6) -> _W33D:
    with _w33_localcontext(_W33_CTX):
        return value.quantize(quant, rounding=_W33_RHE)


def _w33_s(value: _W33D, quant: _W33Optional[_W33D] = None) -> str:
    """Plain (non-scientific) string of a Decimal, optionally quantized; never emits '-0'."""
    d = value if quant is None else _w33_q(value, quant)
    text = format(d, "f")
    if text.startswith("-") and d == 0:
        text = text[1:]
    return text


def _w33_tokens(text: str) -> frozenset:
    out: list = []
    cur: list = []
    for ch in text.lower():
        if ch in "abcdefghijklmnopqrstuvwxyz0123456789":
            cur.append(ch)
        elif cur:
            out.append("".join(cur))
            cur = []
    if cur:
        out.append("".join(cur))
    return frozenset(out)


def _w33_is_drift(text: str) -> bool:
    low = text.lower()
    return _W33_DRIFT_PROGRAM_ID.lower() in low or bool(_w33_tokens(text) & _W33_DRIFT_TOKENS)


def _w33_is_kamino(text: str) -> bool:
    low = text.lower()
    return _W33_KAMINO_MARKET.lower() in low or bool(_w33_tokens(text) & _W33_KAMINO_TOKENS)


def _w33_is_mt5(text: str) -> bool:
    return bool(_w33_tokens(text) & _W33_MT5_TOKENS)


def _w33_hard_veto_codes(
    identifiers: _W33Sequence,
    *,
    flash_provider: _W33Optional[str] = None,
    flash_fee_bps: _W33Any = None,
    kamino_reserve_decoded: _W33Any = False,
    account_mode: _W33Any = None,
) -> list:
    """Drift / Kamino-0bp / MT5-live hard vetoes for one item. Pure, never raises on policy hits."""
    codes: list = []
    texts = [t for t in identifiers if isinstance(t, str) and t]
    if flash_provider is not None:
        texts.append(_w33_ident(flash_provider, "flash_provider"))
    if any(_w33_is_drift(t) for t in texts):
        codes.append("DRIFT_HARD_BLOCKED")
    fee = _w33_dec(flash_fee_bps, "flash_fee_bps", lo=0) if flash_fee_bps is not None else None
    decoded = _w33_bool(kamino_reserve_decoded, "kamino_reserve_decoded")
    if flash_provider is not None and _w33_is_kamino(flash_provider) and fee is not None and fee == 0 and not decoded:
        codes.append("KAMINO_ZERO_FLASH_FEE_UNVERIFIED")
    if any(_w33_is_mt5(t) for t in texts):
        mode = account_mode.strip().upper() if isinstance(account_mode, str) else ""
        if mode != "DEMO":
            codes.append("MT5_LIVE_FORBIDDEN")
    return codes


# Drift and MT5-live are compliance bans (there is nothing to "reduce" on a banned venue), so they apply
# to risk reductions too. Kamino-0bp, O4, pause, crowding and entropy gates block OPENINGS only.
_W33_ABSOLUTE_VETO_CODES = frozenset({"DRIFT_HARD_BLOCKED", "MT5_LIVE_FORBIDDEN"})


def _w33_applicable_codes(codes: _W33Sequence, *, is_reduction: bool) -> list:
    return [c for c in codes if (not is_reduction) or c in _W33_ABSOLUTE_VETO_CODES]


def _w33_is_reduction(reduce_only: _W33Any, urgency_override: _W33Any, name: str) -> bool:
    """True iff the item is a risk reduction (reduce_only flag or HALT/FLATTEN/STOP_EXIT override)."""
    ro = _w33_bool(reduce_only, f"{name}.reduce_only")
    if urgency_override is None:
        return ro
    if not isinstance(urgency_override, str) or urgency_override.strip().upper() not in _W33_REDUCTION_OVERRIDES:
        _w33_fail("URGENCY_OVERRIDE_UNKNOWN", f"{name}.urgency_override {urgency_override!r} is not a reduction override")
    return True


def _w33_o4_gate(o4_alert: _W33Any, now_ms: int) -> dict:
    """Parse an optional O4 self-defence alert. Absent = no O4; stale/malformed = fail-closed freeze of openings."""
    if o4_alert is None:
        return {"status": "ABSENT", "freeze_openings": False, "vetoed_tokens": frozenset()}
    try:
        if not isinstance(o4_alert, _W33Mapping):
            raise ValueError("alert must be a mapping")
        stamp = o4_alert.get("now_ms")
        if type(stamp) is not int or stamp <= 0:
            raise ValueError("invalid alert timestamp")
        skew = now_ms - stamp
        if not -_W33_O4_MAX_FUTURE_SKEW_MS <= skew <= _W33_O4_MAX_ALERT_AGE_MS:
            raise ValueError("stale or future alert")
        frozen = o4_alert.get("o4_global_freeze", False)
        if type(frozen) is not bool:
            raise ValueError("o4_global_freeze must be a bool")
        tokens = o4_alert.get("o4_vetoed_tokens", [])
        if not isinstance(tokens, (list, tuple)) or any(
            not isinstance(t, str) or not t or t != t.strip() for t in tokens
        ):
            raise ValueError("invalid o4_vetoed_tokens")
        defence = o4_alert.get("self_defence")
        if defence is not None:
            if not isinstance(defence, _W33Mapping):
                raise ValueError("self_defence must be a mapping")
            verdict = defence.get("verdict")
            if verdict not in ("APEX_SELF_DEFENCE_NO_HOLD", "CLEAR"):
                raise ValueError("unrecognised O4 verdict")
            frozen = frozen or verdict == "APEX_SELF_DEFENCE_NO_HOLD"
        vetoed = frozenset(t.upper() for t in tokens)
    except (ValueError, TypeError, AttributeError):
        return {"status": "INVALID_FAIL_CLOSED", "freeze_openings": True, "vetoed_tokens": frozenset()}
    return {
        "status": "ACTIVE" if (frozen or vetoed) else "CLEAR",
        "freeze_openings": frozen,
        "vetoed_tokens": vetoed,
    }


def _w33_o4_blocks(gate: dict, tokens: _W33Sequence, *, is_reduction: bool) -> bool:
    """O4 blocks OPENINGS only; risk reductions are unconditionally immune."""
    if is_reduction:
        return False
    if gate["freeze_openings"]:
        return True
    return any(isinstance(t, str) and t.upper() in gate["vetoed_tokens"] for t in tokens)


def _w33_veto(code: str, subject: str) -> dict:
    return {"code": code, "subject": subject}


def _w33_seal(payload: dict) -> dict:
    body = dict(payload)
    body.pop("overlay_sha256", None)
    raw = _w33_json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    body["overlay_sha256"] = _w33_hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return body


def verify_wave33_overlay_seal(overlay: _W33Any) -> bool:
    """True iff ``overlay`` is a sealed Wave 33-H overlay record whose ``overlay_sha256`` matches its body."""
    if not isinstance(overlay, _W33Mapping):
        return False
    digest = overlay.get("overlay_sha256")
    if not _w33_is_hex64(digest):
        return False
    body = {k: v for k, v in overlay.items() if k != "overlay_sha256"}
    try:
        raw = _w33_json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return False
    return _w33_hashlib.sha256(raw.encode("utf-8")).hexdigest() == digest


def _w33_envelope(*, now_ms: int, vetoes: list, accepted: int, total: int, body: dict) -> dict:
    """Standard sealed envelope. status: OK (nothing withheld) / PARTIAL / VETOED (nothing accepted)."""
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
# Module 2: Prime Superstack - BOCPD/Conformal regime throttle, 4x ATR(20) stop envelope, R2 box-stress cut.
# ---------------------------------------------------------------------------------------------------
WAVE33_STOP_ATR_MULTIPLE = _W33D("4")
WAVE33_REGIME_STATE_CAPS: dict = {
    "STABLE": _W33D("1.00"),
    "TRANSITION_WATCH": _W33D("0.75"),
    "POST_SHOCK_STABILIZING": _W33D("0.50"),
    "CHANGEPOINT_TRIGGER": _W33D("0.35"),
    "UNDETERMINED": _W33D("0.15"),
}
WAVE33_MIN_SIZE_MULTIPLIER = _W33D("0.15")  # parity: apex.bocpd_conformal_engine.MIN_SIZE_MULTIPLIER
WAVE33_MAX_STOP_WIDTH_MULTIPLIER = _W33D("2.50")  # parity: apex.bocpd_conformal_engine.MAX_STOP_WIDTH_MULTIPLIER
WAVE33_BOX_ELEVATED_BP = _W33D("60")
WAVE33_BOX_THRESHOLD_BP = _W33D("100")
WAVE33_BOX_CRISIS_BP = _W33D("130")


def wave33_box_stress_multiplier(box_stress_bp: _W33Any) -> _W33D:
    """R2 box-stress cut on NEW risk: 1.0 below 60 bp, linear to 0.5 at 100 bp, 0.25 to 130 bp, 0 at/above 130 bp."""
    bp = _w33_dec(box_stress_bp, "box_stress_bp", lo=-10000, hi=100000)
    if bp < WAVE33_BOX_ELEVATED_BP:
        return _W33_ONE
    if bp < WAVE33_BOX_THRESHOLD_BP:
        with _w33_localcontext(_W33_CTX):
            span = WAVE33_BOX_THRESHOLD_BP - WAVE33_BOX_ELEVATED_BP
            return _W33_ONE - _W33D("0.5") * (bp - WAVE33_BOX_ELEVATED_BP) / span
    if bp < WAVE33_BOX_CRISIS_BP:
        return _W33D("0.25")
    return _W33_ZERO


def _w33_regime_guidance(regime: _W33Any, now_ms: int, max_age_ms: int) -> dict:
    """Validate a BOCPD / Adaptive-Conformal `SleeveGuidance`-shaped record (pure local, no engine import)."""
    rec = _w33_mapping(regime, "regime")
    _w33_ts(rec.get("ts_ms"), "regime.ts_ms", now_ms=now_ms, max_age_ms=max_age_ms)
    state = rec.get("state", rec.get("regime_state"))
    if not isinstance(state, str) or state not in WAVE33_REGIME_STATE_CAPS:
        _w33_fail("REGIME_STATE_INVALID", f"regime.state {state!r} is not a BOCPD snapshot state")
    size = _w33_dec(rec.get("recommended_size_multiplier"), "regime.recommended_size_multiplier", lo=0, hi=1)
    stop_w = _w33_dec(rec.get("stop_width_multiplier", "1"), "regime.stop_width_multiplier", lo=1, hi=WAVE33_MAX_STOP_WIDTH_MULTIPLIER)
    mult = min(size, WAVE33_REGIME_STATE_CAPS[state])
    if state == "UNDETERMINED":
        mult = min(mult, WAVE33_MIN_SIZE_MULTIPLIER)  # fail closed: an unknown regime never sizes up
    return {"state": state, "size_multiplier": mult, "stop_width_multiplier": stop_w}


def apply_wave33_fund_overlay(
    *,
    sleeves: _W33Sequence,
    regime: _W33Mapping,
    box_stress_bp: _W33Any,
    now_ms: int,
    max_age_ms: int = _W33_DEFAULT_MAX_AGE_MS,
    o4_alert: _W33Optional[_W33Mapping] = None,
) -> dict:
    """Opt-in Wave 33-H overlay for the Prime Superstack allocation.

    New-risk weight is multiplied by ``regime_multiplier x box_multiplier``; the freed weight is released
    to cash (exact conservation). Every sleeve gets a ``4 x ATR(20) x stop_width_multiplier`` stop envelope.
    ``reduce_only`` / ``HALT`` / ``FLATTEN`` sleeves are never cut, throttled or O4-blocked.
    """
    now, age = _w33_clock(now_ms, max_age_ms)
    if isinstance(sleeves, (str, bytes)) or not isinstance(sleeves, _W33Sequence):
        _w33_fail("SLEEVES_SEQUENCE_REQUIRED", "sleeves must be a sequence of mappings")
    guide = _w33_regime_guidance(regime, now, age)
    box_mult = wave33_box_stress_multiplier(box_stress_bp)
    gate = _w33_o4_gate(o4_alert, now)
    new_risk_mult = guide["size_multiplier"] * box_mult
    seen: set = set()
    rows: list = []
    vetoes: list = []
    w_in_total = _W33_ZERO
    w_out_total = _W33_ZERO
    accepted = 0
    never_increased = True
    for idx, raw in enumerate(sleeves):
        name = f"sleeves[{idx}]"
        rec = _w33_mapping(raw, name)
        sid = _w33_ident(rec.get("sleeve_id"), f"{name}.sleeve_id")
        if sid in seen:
            _w33_fail("DUPLICATE_SLEEVE_ID", f"duplicate sleeve_id {sid!r}")
        seen.add(sid)
        weight = _w33_dec(rec.get("weight"), f"{name}.weight", lo=0, hi=1)
        side = rec.get("side")
        if side not in ("long", "short"):
            _w33_fail("SIDE_INVALID", f"{name}.side must be 'long' or 'short', got {side!r}")
        entry = _w33_dec(rec.get("entry_price"), f"{name}.entry_price")
        atr = _w33_dec(rec.get("atr20"), f"{name}.atr20", lo=0)
        if entry <= 0 or atr <= 0:
            _w33_fail("NUMERIC_OUT_OF_RANGE", f"{name}.entry_price and atr20 must be > 0")
        reduction = _w33_is_reduction(rec.get("reduce_only", False), rec.get("urgency_override"), name)
        venue = rec.get("venue")
        ids = [sid] + ([_w33_ident(venue, f"{name}.venue")] if venue is not None else [])
        codes = _w33_applicable_codes(
            _w33_hard_veto_codes(ids, account_mode=rec.get("account_mode")), is_reduction=reduction
        )
        asset = rec.get("asset")
        tokens = [sid] + ([_w33_ident(asset, f"{name}.asset")] if asset is not None else [])
        if _w33_o4_blocks(gate, tokens, is_reduction=reduction):
            codes.append("O4_SELF_DEFENCE_OPENING_BLOCKED")
        if not reduction and new_risk_mult == 0:
            codes.append("R2_BOX_STRESS_CRISIS_NEW_RISK_BLOCKED")
        with _w33_localcontext(_W33_CTX):
            distance = WAVE33_STOP_ATR_MULTIPLE * atr * guide["stop_width_multiplier"]
            stop = entry - distance if side == "long" else entry + distance
        if stop <= 0 and not reduction:
            codes.append("STOP_ENVELOPE_NONPOSITIVE")
        mult = _W33_ONE if reduction else new_risk_mult
        if codes:
            for code in sorted(set(codes)):
                vetoes.append(_w33_veto(code, sid))
            mult = _W33_ZERO
        weight_out = _w33_q(weight * mult, _W33_Q6) if mult < _W33_ONE else weight
        if not codes:
            accepted += 1
        never_increased = never_increased and weight_out <= weight
        w_in_total += weight
        w_out_total += weight_out
        rows.append(
            {
                "sleeve_id": sid,
                "side": side,
                "reduction": reduction,
                "weight_in": _w33_s(weight, _W33_Q6),
                "multiplier_applied": _w33_s(mult, _W33_Q6),
                "weight_out": _w33_s(weight_out, _W33_Q6),
                "stop_distance": _w33_s(distance, _W33_Q8),
                "stop_price": _w33_s(stop, _W33_Q8) if stop > 0 else None,
                "stop_distance_pct_of_entry": _w33_s(distance / entry * 100, _W33_Q4),
            }
        )
    body = {
        "regime": {
            "state": guide["state"],
            "size_multiplier": _w33_s(guide["size_multiplier"], _W33_Q6),
            "stop_width_multiplier": _w33_s(guide["stop_width_multiplier"], _W33_Q6),
        },
        "box_stress": {"bp": _w33_s(_w33_dec(box_stress_bp, "box_stress_bp"), _W33_Q4), "multiplier": _w33_s(box_mult, _W33_Q6)},
        "new_risk_multiplier": _w33_s(new_risk_mult, _W33_Q6),
        "stop_atr_multiple": _w33_s(WAVE33_STOP_ATR_MULTIPLE),
        "o4": {"status": gate["status"], "freeze_openings": gate["freeze_openings"]},
        "weights_in_total": _w33_s(w_in_total, _W33_Q6),
        "weights_out_total": _w33_s(w_out_total, _W33_Q6),
        "cash_released": _w33_s(w_in_total - w_out_total, _W33_Q6),
        "weight_never_increased": never_increased,
        "sleeves": rows,
    }
    return _w33_envelope(now_ms=now, vetoes=vetoes, accepted=accepted, total=len(rows), body=body)
