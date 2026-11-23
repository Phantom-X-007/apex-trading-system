"""Regime-Switching Meta-Allocator & Multi-Sleeve Portfolio Combiner for APEX.

Pure Python stdlib + numpy/pandas implementation (zero I/O, zero network, JSON-safe outputs).
Mathematical pre-registration specification: `docs/pending/STRAT_REGIME_META_ALLOCATOR.md`.
Adheres strictly to `docs/GROUND_TRUTH.md` sections 0, 4, 5, and 6:
  - Strictly causal closed-bar architecture: bar `t` uses ONLY data `<= t`.
  - Lagged execution: weights decided at bar `t` earn bar `t + 1` sleeve returns net of exact
    L1 sleeve-rebalance turnover costs.
  - 4-state causal market regime classifier (`CALM_CARRY`, `TRENDING_MOMENTUM`,
    `STRESS_LIQUIDATION`, `CHOPPY_MEAN_REVERT`) with calibrated simplex probabilities.
  - Pre-registered regime priors + online regime-conditional exponential weights with Bayesian
    prior shrinkage + drawdown-aware inverse-volatility risk parity.
  - Cross-sleeve correlation-spike diversification guard, ex-ante volatility targeting, and
    smooth causal drawdown de-risking ladder with safe recovery.
  - Hard convex constraint projection (non-negativity, per-sleeve cap, gross cap) preserved
    provably under smooth per-bar turnover capping.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd
from apex.trials import REGISTRY_TRIALS


# ---------------------------------------------------------------------------
# Constants & Pre-Registered Regime Archetype Tables
# ---------------------------------------------------------------------------

REGIME_CALM_CARRY = "CALM_CARRY"
REGIME_TRENDING_MOMENTUM = "TRENDING_MOMENTUM"
REGIME_STRESS_LIQUIDATION = "STRESS_LIQUIDATION"
REGIME_CHOPPY_MEAN_REVERT = "CHOPPY_MEAN_REVERT"

REGIMES: Tuple[str, ...] = (
    REGIME_CALM_CARRY,
    REGIME_TRENDING_MOMENTUM,
    REGIME_STRESS_LIQUIDATION,
    REGIME_CHOPPY_MEAN_REVERT,
)

# Deterministic tie-breaking order when probabilities are exactly equal.
REGIME_TIEBREAK_ORDER: Tuple[str, ...] = (
    REGIME_CALM_CARRY,
    REGIME_TRENDING_MOMENTUM,
    REGIME_CHOPPY_MEAN_REVERT,
    REGIME_STRESS_LIQUIDATION,
)

PROB_COLUMNS: Tuple[str, ...] = tuple(f"prob_{r}" for r in REGIMES)

DEFAULT_REGIME_GROSS_SCALES: Dict[str, float] = {
    REGIME_CALM_CARRY: 1.00,
    REGIME_TRENDING_MOMENTUM: 1.00,
    REGIME_CHOPPY_MEAN_REVERT: 0.85,
    REGIME_STRESS_LIQUIDATION: 0.55,
}

# Priority-ordered keyword matching -> pre-registered APEX sleeve archetypes.
# More specific names (stat_arb, cross_venue, vol_disp) precede generic keywords (arb, vol).
_ARCHETYPE_KEYWORDS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("liquidation", ("liquidation", "cascade", "tail")),
    ("vol_dispersion", ("vol_disp", "dispersion", "vrp", "vol_tail")),
    ("stat_arb", ("stat_arb", "statarb", "pca", "mean_revert", "fade")),
    ("cross_venue", ("cross_venue", "xvenue", "arb")),
    ("microstructure", ("ofi", "vpin", "microstructure", "maker")),
    ("basis", ("basis", "term_structure")),
    ("carry", ("carry", "funding")),
    ("momentum", ("xs_ml", "momentum", "trend", "ml")),
)

ARCHETYPE_REGIME_TILTS: Dict[str, Dict[str, float]] = {
    "liquidation": {
        REGIME_CALM_CARRY: 0.50,
        REGIME_TRENDING_MOMENTUM: 0.85,
        REGIME_STRESS_LIQUIDATION: 2.10,
        REGIME_CHOPPY_MEAN_REVERT: 0.75,
    },
    "vol_dispersion": {
        REGIME_CALM_CARRY: 1.10,
        REGIME_TRENDING_MOMENTUM: 0.90,
        REGIME_STRESS_LIQUIDATION: 1.75,
        REGIME_CHOPPY_MEAN_REVERT: 1.15,
    },
    "stat_arb": {
        REGIME_CALM_CARRY: 1.10,
        REGIME_TRENDING_MOMENTUM: 0.60,
        REGIME_STRESS_LIQUIDATION: 0.75,
        REGIME_CHOPPY_MEAN_REVERT: 1.85,
    },
    "cross_venue": {
        REGIME_CALM_CARRY: 1.20,
        REGIME_TRENDING_MOMENTUM: 1.05,
        REGIME_STRESS_LIQUIDATION: 1.45,
        REGIME_CHOPPY_MEAN_REVERT: 1.20,
    },
    "microstructure": {
        REGIME_CALM_CARRY: 1.15,
        REGIME_TRENDING_MOMENTUM: 0.85,
        REGIME_STRESS_LIQUIDATION: 0.90,
        REGIME_CHOPPY_MEAN_REVERT: 1.65,
    },
    "basis": {
        REGIME_CALM_CARRY: 1.65,
        REGIME_TRENDING_MOMENTUM: 1.05,
        REGIME_STRESS_LIQUIDATION: 0.40,
        REGIME_CHOPPY_MEAN_REVERT: 0.95,
    },
    "carry": {
        REGIME_CALM_CARRY: 1.80,
        REGIME_TRENDING_MOMENTUM: 1.00,
        REGIME_STRESS_LIQUIDATION: 0.30,
        REGIME_CHOPPY_MEAN_REVERT: 0.90,
    },
    "momentum": {
        REGIME_CALM_CARRY: 0.90,
        REGIME_TRENDING_MOMENTUM: 1.90,
        REGIME_STRESS_LIQUIDATION: 0.50,
        REGIME_CHOPPY_MEAN_REVERT: 0.55,
    },
    "generic": {
        REGIME_CALM_CARRY: 1.00,
        REGIME_TRENDING_MOMENTUM: 1.00,
        REGIME_STRESS_LIQUIDATION: 1.00,
        REGIME_CHOPPY_MEAN_REVERT: 1.00,
    },
}

DEFAULT_FIRM_TRIALS = REGISTRY_TRIALS   # apex/trials.py:REGISTRY_TRIALS (read-only mirror)
DEFAULT_FIRM_SR_SD = 0.91   # docs/GROUND_TRUTH.md section 5


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class MetaAllocatorConfig:
    """Configuration for the strictly causal regime-switching meta-allocator."""

    # 1. Regime classifier
    realized_vol_window: int = 24
    trend_window: int = 72
    stress_vol_z: float = 2.0
    vol_baseline_window: Optional[int] = None
    regime_prob_ema_alpha: float = 0.35

    # 2. Bayesian shrinkage & Online Exponential-Weights (Hedge)
    prior_shrinkage: float = 0.35
    ew_learning_rate: float = 1.25
    ew_decay: float = 0.96
    ew_global_weight: float = 0.40
    ew_warmup_bars: float = 36.0
    regime_score_decay: float = 0.985
    regime_prior_strength: float = 24.0
    use_archetype_tilts: bool = True
    regime_prior_tilts: Optional[Mapping[str, Mapping[str, float]]] = None

    # 3. Drawdown-aware inverse-volatility risk parity
    vol_window: int = 48
    vol_min_periods: int = 12
    vol_floor: float = 1e-4
    risk_parity_blend: float = 0.60
    sleeve_dd_window: int = 240
    sleeve_dd_penalty: float = 4.0
    cov_diag_shrinkage: float = 0.15

    # 4. Cross-sleeve correlation-spike diversification guard
    corr_window: int = 48
    corr_min_periods: int = 12
    corr_threshold: float = 0.45
    corr_ceiling: float = 0.90
    corr_min_scale: float = 0.35

    # 5. Ex-ante volatility targeting & regime gross scale
    target_ann_vol: float = 0.15
    min_vol_scale: float = 0.25
    max_vol_scale: float = 2.0
    periods_per_year: Optional[float] = None
    regime_gross_scales: Optional[Mapping[str, float]] = None

    # 6. Portfolio drawdown de-risking ladder
    dd_window: Optional[int] = 720
    dd_start: float = 0.03
    dd_hard: float = 0.10
    dd_floor: float = 0.15
    rebalance_cost_bp: float = 5.0

    # 7. Hard constraints & turnover smoothing
    min_sleeve_weight: float = 0.0
    max_sleeve_weight: float = 0.50
    max_gross: float = 1.0
    max_turnover_per_bar: float = 0.35
    no_trade_band: float = 0.0

    # 8. Statistical skepticism defaults (simulate_meta_portfolio)
    n_trials: int = DEFAULT_FIRM_TRIALS
    firm_sr_sd: float = DEFAULT_FIRM_SR_SD
    nw_lags: int = 7

    def __post_init__(self) -> None:
        if self.realized_vol_window < 2:
            raise ValueError(f"realized_vol_window must be >= 2, got {self.realized_vol_window}")
        if self.trend_window < 2:
            raise ValueError(f"trend_window must be >= 2, got {self.trend_window}")
        if not math.isfinite(self.stress_vol_z):
            raise ValueError(f"stress_vol_z must be finite, got {self.stress_vol_z}")
        if self.vol_baseline_window is not None and self.vol_baseline_window < 2:
            raise ValueError(f"vol_baseline_window must be >= 2, got {self.vol_baseline_window}")
        if not (0.0 < self.regime_prob_ema_alpha <= 1.0):
            raise ValueError(f"regime_prob_ema_alpha must be in (0, 1], got {self.regime_prob_ema_alpha}")
        if not (0.0 <= self.prior_shrinkage <= 1.0):
            raise ValueError(f"prior_shrinkage must be in [0, 1], got {self.prior_shrinkage}")
        if self.ew_learning_rate < 0.0 or not math.isfinite(self.ew_learning_rate):
            raise ValueError(f"ew_learning_rate must be finite >= 0, got {self.ew_learning_rate}")
        if not (0.0 < self.ew_decay <= 1.0):
            raise ValueError(f"ew_decay must be in (0, 1], got {self.ew_decay}")
        if self.ew_global_weight < 0.0 or not math.isfinite(self.ew_global_weight):
            raise ValueError(f"ew_global_weight must be finite >= 0, got {self.ew_global_weight}")
        if self.ew_warmup_bars < 0.0 or not math.isfinite(self.ew_warmup_bars):
            raise ValueError(f"ew_warmup_bars must be finite >= 0, got {self.ew_warmup_bars}")
        if not (0.0 < self.regime_score_decay <= 1.0):
            raise ValueError(f"regime_score_decay must be in (0, 1], got {self.regime_score_decay}")
        if self.regime_prior_strength <= 0.0 or not math.isfinite(self.regime_prior_strength):
            raise ValueError(f"regime_prior_strength must be finite > 0, got {self.regime_prior_strength}")
        if self.vol_window < 2 or self.vol_min_periods < 2:
            raise ValueError("vol_window and vol_min_periods must be >= 2")
        if self.vol_floor <= 0.0 or not math.isfinite(self.vol_floor):
            raise ValueError(f"vol_floor must be finite > 0, got {self.vol_floor}")
        if not (0.0 <= self.risk_parity_blend <= 1.0):
            raise ValueError(f"risk_parity_blend must be in [0, 1], got {self.risk_parity_blend}")
        if self.sleeve_dd_window < 2:
            raise ValueError(f"sleeve_dd_window must be >= 2, got {self.sleeve_dd_window}")
        if self.sleeve_dd_penalty < 0.0 or not math.isfinite(self.sleeve_dd_penalty):
            raise ValueError(f"sleeve_dd_penalty must be finite >= 0, got {self.sleeve_dd_penalty}")
        if not (0.0 <= self.cov_diag_shrinkage <= 1.0):
            raise ValueError(f"cov_diag_shrinkage must be in [0, 1], got {self.cov_diag_shrinkage}")
        if self.corr_window < 2 or self.corr_min_periods < 2:
            raise ValueError("corr_window and corr_min_periods must be >= 2")
        if not (-1.0 <= self.corr_threshold < self.corr_ceiling <= 1.0):
            raise ValueError(
                f"require -1 <= corr_threshold ({self.corr_threshold}) < corr_ceiling ({self.corr_ceiling}) <= 1"
            )
        if not (0.0 < self.corr_min_scale <= 1.0):
            raise ValueError(f"corr_min_scale must be in (0, 1], got {self.corr_min_scale}")
        if self.target_ann_vol <= 0.0 or not math.isfinite(self.target_ann_vol):
            raise ValueError(f"target_ann_vol must be finite > 0, got {self.target_ann_vol}")
        if not (0.0 < self.min_vol_scale <= self.max_vol_scale) or not math.isfinite(self.max_vol_scale):
            raise ValueError("require 0 < min_vol_scale <= max_vol_scale < inf")
        if self.periods_per_year is not None and (
            self.periods_per_year <= 0.0 or not math.isfinite(self.periods_per_year)
        ):
            raise ValueError(f"periods_per_year must be finite > 0, got {self.periods_per_year}")
        if self.dd_window is not None and self.dd_window < 2:
            raise ValueError(f"dd_window must be None or >= 2, got {self.dd_window}")
        if not (0.0 <= self.dd_start < self.dd_hard <= 1.0):
            raise ValueError(f"require 0 <= dd_start ({self.dd_start}) < dd_hard ({self.dd_hard}) <= 1")
        if not (0.0 <= self.dd_floor <= 1.0):
            raise ValueError(f"dd_floor must be in [0, 1], got {self.dd_floor}")
        if self.rebalance_cost_bp < 0.0 or not math.isfinite(self.rebalance_cost_bp):
            raise ValueError(f"rebalance_cost_bp must be finite >= 0, got {self.rebalance_cost_bp}")
        if self.min_sleeve_weight < 0.0 or self.max_sleeve_weight < self.min_sleeve_weight:
            raise ValueError(
                f"require 0 <= min_sleeve_weight ({self.min_sleeve_weight}) <= max_sleeve_weight ({self.max_sleeve_weight})"
            )
        if self.max_gross < 0.0 or not math.isfinite(self.max_gross):
            raise ValueError(f"max_gross must be finite >= 0, got {self.max_gross}")
        if self.max_turnover_per_bar <= 0.0 or not math.isfinite(self.max_turnover_per_bar):
            raise ValueError(f"max_turnover_per_bar must be finite > 0, got {self.max_turnover_per_bar}")
        if self.no_trade_band < 0.0 or not math.isfinite(self.no_trade_band):
            raise ValueError(f"no_trade_band must be finite >= 0, got {self.no_trade_band}")
        if self.n_trials < 1:
            raise ValueError(f"n_trials must be >= 1, got {self.n_trials}")
        if self.firm_sr_sd < 0.0 or not math.isfinite(self.firm_sr_sd):
            raise ValueError(f"firm_sr_sd must be finite >= 0, got {self.firm_sr_sd}")
        if self.nw_lags < 0:
            raise ValueError(f"nw_lags must be >= 0, got {self.nw_lags}")

    def to_dict(self) -> Dict[str, Any]:
        """Return a strictly JSON-safe dictionary representation."""
        gross_scales = dict(DEFAULT_REGIME_GROSS_SCALES)
        if self.regime_gross_scales is not None:
            for k, v in self.regime_gross_scales.items():
                gross_scales[str(k)] = _json_float(v)
        tilts_out: Optional[Dict[str, Dict[str, float]]] = None
        if self.regime_prior_tilts is not None:
            tilts_out = {
                str(reg): {str(sl): _json_float(val) for sl, val in mapping.items()}
                for reg, mapping in self.regime_prior_tilts.items()
            }
        return {
            "realized_vol_window": int(self.realized_vol_window),
            "trend_window": int(self.trend_window),
            "stress_vol_z": _json_float(self.stress_vol_z),
            "vol_baseline_window": int(self.vol_baseline_window) if self.vol_baseline_window is not None else None,
            "regime_prob_ema_alpha": _json_float(self.regime_prob_ema_alpha),
            "prior_shrinkage": _json_float(self.prior_shrinkage),
            "ew_learning_rate": _json_float(self.ew_learning_rate),
            "ew_decay": _json_float(self.ew_decay),
            "ew_global_weight": _json_float(self.ew_global_weight),
            "ew_warmup_bars": _json_float(self.ew_warmup_bars),
            "regime_score_decay": _json_float(self.regime_score_decay),
            "regime_prior_strength": _json_float(self.regime_prior_strength),
            "use_archetype_tilts": bool(self.use_archetype_tilts),
            "regime_prior_tilts": tilts_out,
            "vol_window": int(self.vol_window),
            "vol_min_periods": int(self.vol_min_periods),
            "vol_floor": _json_float(self.vol_floor),
            "risk_parity_blend": _json_float(self.risk_parity_blend),
            "sleeve_dd_window": int(self.sleeve_dd_window),
            "sleeve_dd_penalty": _json_float(self.sleeve_dd_penalty),
            "cov_diag_shrinkage": _json_float(self.cov_diag_shrinkage),
            "corr_window": int(self.corr_window),
            "corr_min_periods": int(self.corr_min_periods),
            "corr_threshold": _json_float(self.corr_threshold),
            "corr_ceiling": _json_float(self.corr_ceiling),
            "corr_min_scale": _json_float(self.corr_min_scale),
            "target_ann_vol": _json_float(self.target_ann_vol),
            "min_vol_scale": _json_float(self.min_vol_scale),
            "max_vol_scale": _json_float(self.max_vol_scale),
            "periods_per_year": _json_float(self.periods_per_year) if self.periods_per_year is not None else None,
            "regime_gross_scales": gross_scales,
            "dd_window": int(self.dd_window) if self.dd_window is not None else None,
            "dd_start": _json_float(self.dd_start),
            "dd_hard": _json_float(self.dd_hard),
            "dd_floor": _json_float(self.dd_floor),
            "rebalance_cost_bp": _json_float(self.rebalance_cost_bp),
            "min_sleeve_weight": _json_float(self.min_sleeve_weight),
            "max_sleeve_weight": _json_float(self.max_sleeve_weight),
            "max_gross": _json_float(self.max_gross),
            "max_turnover_per_bar": _json_float(self.max_turnover_per_bar),
            "no_trade_band": _json_float(self.no_trade_band),
            "n_trials": int(self.n_trials),
            "firm_sr_sd": _json_float(self.firm_sr_sd),
            "nw_lags": int(self.nw_lags),
        }


def _parse_config(config: Optional[Union[MetaAllocatorConfig, Mapping[str, Any]]]) -> MetaAllocatorConfig:
    if config is None:
        return MetaAllocatorConfig()
    if isinstance(config, MetaAllocatorConfig):
        return config
    if isinstance(config, Mapping):
        return MetaAllocatorConfig(**dict(config))
    raise TypeError(f"config must be MetaAllocatorConfig, Mapping, or None, got {type(config).__name__}")


# ---------------------------------------------------------------------------
# Pure Math & JSON-Safety Helpers
# ---------------------------------------------------------------------------

def _json_float(val: Any, default: float = 0.0) -> float:
    try:
        x = float(val)
    except (TypeError, ValueError):
        return float(default)
    return x if math.isfinite(x) else float(default)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam's rational approximation for standard normal inverse CDF (<1.2e-9 error, stdlib only)."""
    p = max(1e-12, min(1.0 - 1e-12, float(p)))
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
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        )
    if p > phigh:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / (
            ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        )
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / (
        (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)
    )


def _infer_periods_per_year(index: pd.Index, override: Optional[float]) -> float:
    """Resolve annualization factor strictly causally (using only index[0:2] if DatetimeIndex)."""
    if override is not None:
        return float(override)
    if isinstance(index, pd.DatetimeIndex) and len(index) >= 2:
        dt_sec = (index[1] - index[0]).total_seconds()
        if math.isfinite(dt_sec) and dt_sec > 0.0:
            bars_per_year = (365.0 * 86400.0) / dt_sec
            if 1.0 <= bars_per_year <= 365.0 * 86400.0:
                return float(bars_per_year)
    # Default consistent with 24h vol / 72h trend hourly crypto bars (365 * 24).
    return 8760.0


def _match_sleeve_archetype(sleeve_name: str) -> str:
    low = str(sleeve_name).strip().lower()
    for archetype, keywords in _ARCHETYPE_KEYWORDS:
        if any(kw in low for kw in keywords):
            return archetype
    return "generic"


def _resolve_base_prior(
    sleeves: Sequence[str],
    prior_weights: Optional[Union[Mapping[str, float], Sequence[float], pd.Series]],
) -> np.ndarray:
    k = len(sleeves)
    if prior_weights is None:
        return np.full(k, 1.0 / k, dtype=float)
    if isinstance(prior_weights, pd.Series):
        mapping: Mapping[str, float] = {str(idx): float(val) for idx, val in prior_weights.items()}
        vec = np.array([float(mapping.get(s, 0.0)) for s in sleeves], dtype=float)
    elif isinstance(prior_weights, Mapping):
        vec = np.array([float(prior_weights.get(s, 0.0)) for s in sleeves], dtype=float)
    else:
        vec = np.asarray(list(prior_weights), dtype=float)
        if vec.shape != (k,):
            raise ValueError(f"prior_weights sequence length {vec.shape} != number of sleeves {k}")
    if not np.all(np.isfinite(vec)) or np.any(vec < 0.0):
        raise ValueError("prior_weights must contain finite non-negative numbers")
    tot = float(vec.sum())
    if tot <= 0.0:
        raise ValueError("prior_weights must have a strictly positive sum")
    return vec / tot


def _build_regime_prior_matrix(
    sleeves: Sequence[str],
    base_prior: np.ndarray,
    cfg: MetaAllocatorConfig,
) -> np.ndarray:
    """Build (4, K) matrix of normalized per-regime prior weights aligned to REGIMES."""
    k = len(sleeves)
    mat = np.zeros((len(REGIMES), k), dtype=float)
    custom = cfg.regime_prior_tilts or {}
    for r_idx, reg in enumerate(REGIMES):
        reg_override = custom.get(reg, {})
        tilts = np.ones(k, dtype=float)
        for j, name in enumerate(sleeves):
            if name in reg_override:
                mult = float(reg_override[name])
                if not math.isfinite(mult) or mult < 0.0:
                    raise ValueError(f"invalid regime_prior_tilt for ({reg}, {name}): {mult!r}")
                tilts[j] = mult
            elif cfg.use_archetype_tilts:
                arch = _match_sleeve_archetype(name)
                tilts[j] = float(ARCHETYPE_REGIME_TILTS[arch][reg])
        weighted = base_prior * tilts
        tot = float(weighted.sum())
        if tot <= 1e-15:
            mat[r_idx] = base_prior.copy()
        else:
            mat[r_idx] = weighted / tot
    return mat


def _project_capped_weights(
    raw_weights: np.ndarray,
    target_gross: float,
    min_w: float,
    max_w: float,
    max_gross: float,
) -> np.ndarray:
    """Exact water-filling projection onto {w: min_w <= w_i <= max_w, sum(w) <= max_gross}."""
    k = len(raw_weights)
    if k == 0 or max_gross <= 1e-15:
        return np.zeros(k, dtype=float)

    base = np.maximum(np.asarray(raw_weights, dtype=float), 0.0)
    s_base = float(base.sum())
    has_positive_base = s_base > 1e-15
    if has_positive_base:
        base = base / s_base
    else:
        base = np.full(k, 1.0 / k, dtype=float)

    lo_gross = min(max_gross, k * min_w)
    if has_positive_base:
        active_cap = float(np.sum(np.where(base > 1e-15, max_w, min_w)))
    else:
        active_cap = k * max_w
    hi_gross = min(max_gross, active_cap)
    g_target = max(lo_gross, min(hi_gross, float(target_gross)))
    if g_target <= 1e-15:
        return np.zeros(k, dtype=float)

    w = np.full(k, min_w, dtype=float)
    rem = g_target - float(w.sum())
    if rem <= 1e-15:
        return np.clip(w, min_w, max_w)

    cap_room = np.full(k, max_w - min_w, dtype=float)
    free = (cap_room > 1e-15) & ((base > 1e-15) if has_positive_base else True)

    for _ in range(k + 2):
        if rem <= 1e-15 or not np.any(free):
            break
        free_base = base[free]
        fb_sum = float(free_base.sum())
        if fb_sum <= 1e-15:
            alloc = np.full(int(free.sum()), rem / int(free.sum()), dtype=float)
        else:
            alloc = rem * (free_base / fb_sum)
        room_f = cap_room[free]
        over = alloc > room_f + 1e-15
        if not np.any(over):
            w[free] += alloc
            rem = 0.0
            break
        free_idx = np.flatnonzero(free)
        for pos, is_over in zip(free_idx, over):
            if is_over:
                w[pos] = max_w
                rem -= cap_room[pos]
                cap_room[pos] = 0.0
                free[pos] = False
        rem = max(0.0, rem)

    w = np.clip(w, min_w, max_w)
    tot = float(w.sum())
    if tot > max_gross + 1e-15 and tot > 0.0:
        w *= max_gross / tot
    return w


# ---------------------------------------------------------------------------
# 1. Strictly Causal 4-State Online Market Regime Classifier
# ---------------------------------------------------------------------------

def classify_market_regime_causal(
    btc_returns: pd.Series,
    realized_vol_window: int = 24,
    trend_window: int = 72,
    stress_vol_z: float = 2.0,
    *,
    vol_baseline_window: Optional[int] = None,
    prob_ema_alpha: float = 0.35,
) -> pd.DataFrame:
    """Strictly causal 4-state online market regime classifier.

    Uses ONLY market returns at indices `<= t` to emit a discrete regime label and
    continuous calibrated probabilities summing to 1.0 at every bar `t`.

    Regimes:
      - `CALM_CARRY`
      - `TRENDING_MOMENTUM`
      - `STRESS_LIQUIDATION`
      - `CHOPPY_MEAN_REVERT`

    Returns a DataFrame aligned to `btc_returns.index` containing `regime`,
    `prob_<REGIME>` columns (summing to 1.0), and causal diagnostic features
    (`realized_vol`, `vol_z`, `trend_tstat`, `efficiency_ratio`, `choppiness`, `rolling_dd`).
    """
    if realized_vol_window < 2:
        raise ValueError(f"realized_vol_window must be >= 2, got {realized_vol_window}")
    if trend_window < 2:
        raise ValueError(f"trend_window must be >= 2, got {trend_window}")
    if not math.isfinite(stress_vol_z):
        raise ValueError(f"stress_vol_z must be finite, got {stress_vol_z}")
    if vol_baseline_window is not None and vol_baseline_window < 2:
        raise ValueError(f"vol_baseline_window must be >= 2, got {vol_baseline_window}")
    if not (0.0 < prob_ema_alpha <= 1.0):
        raise ValueError(f"prob_ema_alpha must be in (0, 1], got {prob_ema_alpha}")

    if isinstance(btc_returns, pd.Series):
        index = btc_returns.index
        raw = btc_returns.to_numpy(dtype=float, copy=False)
    else:
        raw = np.asarray(btc_returns, dtype=float)
        if raw.ndim != 1:
            raise ValueError(f"btc_returns must be 1D, got shape {raw.shape}")
        index = pd.RangeIndex(len(raw))

    n = len(raw)
    cols = [
        "regime",
        *PROB_COLUMNS,
        "realized_vol",
        "vol_z",
        "trend_tstat",
        "efficiency_ratio",
        "choppiness",
        "rolling_dd",
    ]
    if n == 0:
        return pd.DataFrame(columns=cols, index=index)

    w_v = int(realized_vol_window)
    w_tr = int(trend_window)
    w_fast = max(4, w_v // 3)
    w_base = int(vol_baseline_window) if vol_baseline_window is not None else max(24 * w_v, 576)
    min_base = min(w_v, 12)
    min_tr = min(w_tr, 8)
    alpha = float(prob_ema_alpha)
    theta_s = float(stress_vol_z)

    r_clean = np.zeros(n, dtype=float)
    mkt_eq = np.ones(n, dtype=float)
    rv_arr = np.zeros(n, dtype=float)
    vol_z_arr = np.zeros(n, dtype=float)
    trend_t_arr = np.zeros(n, dtype=float)
    er_arr = np.zeros(n, dtype=float)
    chop_arr = np.zeros(n, dtype=float)
    dd_arr = np.zeros(n, dtype=float)
    probs = np.zeros((n, len(REGIMES)), dtype=float)
    labels: List[str] = []

    tiebreak_indices = tuple(REGIMES.index(r) for r in REGIME_TIEBREAK_ORDER)
    p_prev = np.zeros(len(REGIMES), dtype=float)

    for t in range(n):
        val = float(raw[t])
        r_t = val if math.isfinite(val) else 0.0
        r_clean[t] = r_t

        prev_eq = mkt_eq[t - 1] if t > 0 else 1.0
        mkt_eq[t] = max(1e-12, prev_eq * (1.0 + max(-0.95, min(10.0, r_t))))

        # Causal rolling realized vol over [t - w_v + 1, t]
        lo_v = max(0, t - w_v + 1)
        win_v = r_clean[lo_v : t + 1]
        rv_t = float(np.std(win_v, ddof=1)) if len(win_v) >= 2 else 0.0
        rv_arr[t] = rv_t

        lo_f = max(0, t - w_fast + 1)
        win_f = r_clean[lo_f : t + 1]
        rv_fast_t = float(np.std(win_f, ddof=1)) if len(win_f) >= 2 else 0.0

        # Causal rolling market drawdown over trend_window
        lo_tr = max(0, t - w_tr + 1)
        peak_mkt = float(np.max(mkt_eq[lo_tr : t + 1]))
        dd_mkt = max(0.0, 1.0 - mkt_eq[t] / peak_mkt) if peak_mkt > 0.0 else 0.0
        dd_arr[t] = dd_mkt

        # Causal trend t-stat, Kaufman efficiency ratio, and variance-ratio choppiness
        win_tr = r_clean[lo_tr : t + 1]
        m_tr = len(win_tr)
        trend_t_signed = 0.0
        t_abs = 0.0
        er_t = 0.0
        e_norm = 0.0
        chop_t = 0.0
        vr_t = 1.0
        if m_tr >= min_tr:
            sum_r = float(np.sum(win_tr))
            sd_tr = float(np.std(win_tr, ddof=1))
            if sd_tr > 1e-12:
                trend_t_signed = sum_r / (sd_tr * math.sqrt(m_tr))
            elif abs(sum_r) > 1e-12:
                trend_t_signed = 8.0 if sum_r > 0.0 else -8.0
            t_abs = min(8.0, abs(trend_t_signed))

            sum_abs = float(np.sum(np.abs(win_tr)))
            er_t = abs(sum_r) / sum_abs if sum_abs > 1e-12 else 0.0
            e_norm = min(6.0, er_t * math.sqrt(m_tr))

            q = min(4, max(2, m_tr // 4))
            var1 = sd_tr * sd_tr
            if var1 > 1e-18 and m_tr >= q + 2:
                q_sums = np.convolve(win_tr, np.ones(q, dtype=float), mode="valid")
                varq = float(np.var(q_sums, ddof=1))
                vr_t = varq / (q * var1)
                chop_t = max(-1.0, min(1.0, 1.0 - vr_t))

        trend_t_arr[t] = trend_t_signed
        er_arr[t] = er_t
        chop_arr[t] = chop_t

        # Robust strictly prior volatility baseline over [t - w_base, t - 1]
        vol_z = 0.0
        stress_score = 0.0
        z_dd = 0.0
        vr_scale = math.sqrt(max(0.25, min(1.0, vr_t)))
        if t >= min_base:
            lo_b = max(0, t - w_base)
            prev_rv = rv_arr[lo_b:t]
            mu_vol = float(np.median(prev_rv))
            if mu_vol > 1e-10:
                mad = float(np.median(np.abs(prev_rv - mu_vol)))
                s_vol = max(1.4826 * mad, 0.25 * mu_vol, 1e-8)
                vol_z = (rv_t - mu_vol) / s_vol
                vol_z_eff = (rv_t * vr_scale - mu_vol) / s_vol
                s_fast = max(s_vol, 0.35 * mu_vol, 1e-8)
                fast_z = 0.85 * (rv_fast_t * vr_scale - mu_vol) / s_fast
                z_dd = dd_mkt / max(mu_vol * math.sqrt(w_v), 1e-6)
                stress_score = max(-3.0, min(10.0, max(vol_z_eff, fast_z) + 0.35 * max(0.0, z_dd - 2.5)))
            elif rv_t > 1e-8:
                vol_z = 5.0
                stress_score = 5.0
        vol_z_arr[t] = vol_z

        # Four regime logits (order matches REGIMES)
        zv = max(-3.0, min(8.0, vol_z))
        excess_stress = max(0.0, stress_score - theta_s)
        l_calm = (
            1.2
            - 1.2 * max(0.0, zv - 0.50)
            - 1.2 * max(0.0, t_abs - 1.50)
            - 1.8 * max(0.0, chop_t - 0.20)
            - 1.6 * excess_stress
        )
        l_trend = 1.8 * (t_abs - 1.75) + 0.7 * (e_norm - 1.40) - 1.6 * excess_stress
        l_stress = 2.6 * (stress_score - theta_s) + 0.5 * max(0.0, z_dd - 2.0)
        l_choppy = (
            1.6 * max(0.0, zv - 0.55)
            + 2.4 * max(0.0, chop_t - 0.15)
            - 1.4 * max(0.0, t_abs - 1.50)
            - 1.6 * excess_stress
            - 0.25
        )

        logits = np.array([l_calm, l_trend, l_stress, l_choppy], dtype=float)
        logits -= float(np.max(logits))
        exp_l = np.exp(logits)
        p_raw = exp_l / float(np.sum(exp_l))

        if t == 0:
            p_cur = p_raw
        else:
            p_cur = alpha * p_raw + (1.0 - alpha) * p_prev
            p_cur /= float(np.sum(p_cur))
        p_prev = p_cur
        probs[t] = p_cur

        # Deterministic argmax with explicit tie-break order
        best_idx = tiebreak_indices[0]
        best_p = float(p_cur[best_idx])
        for idx in tiebreak_indices[1:]:
            if float(p_cur[idx]) > best_p:
                best_p = float(p_cur[idx])
                best_idx = idx
        labels.append(REGIMES[best_idx])

    out = pd.DataFrame(
        {
            "regime": labels,
            PROB_COLUMNS[0]: probs[:, 0],
            PROB_COLUMNS[1]: probs[:, 1],
            PROB_COLUMNS[2]: probs[:, 2],
            PROB_COLUMNS[3]: probs[:, 3],
            "realized_vol": rv_arr,
            "vol_z": vol_z_arr,
            "trend_tstat": trend_t_arr,
            "efficiency_ratio": er_arr,
            "choppiness": chop_arr,
            "rolling_dd": dd_arr,
        },
        index=index,
    )
    return out


# ---------------------------------------------------------------------------
# 2. Strictly Causal Online Meta-Allocator Core
# ---------------------------------------------------------------------------

def _compute_meta_allocation_core(
    sleeve_returns_df: pd.DataFrame,
    market_returns: pd.Series,
    prior_weights: Optional[Union[Mapping[str, float], Sequence[float], pd.Series]],
    cfg: MetaAllocatorConfig,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, float]:
    """Internal single-source-of-truth causal allocation engine.

    Returns `(weights_df, regime_df, diagnostics_df, periods_per_year)`.
    """
    if not isinstance(sleeve_returns_df, pd.DataFrame):
        raise TypeError(f"sleeve_returns_df must be a pandas DataFrame, got {type(sleeve_returns_df).__name__}")
    sleeves = [str(c) for c in sleeve_returns_df.columns]
    k = len(sleeves)
    if k == 0:
        raise ValueError("sleeve_returns_df must have at least one sleeve column")
    if k * cfg.min_sleeve_weight > cfg.max_gross + 1e-12:
        raise ValueError(
            f"infeasible constraints: {k} * min_sleeve_weight ({cfg.min_sleeve_weight}) > max_gross ({cfg.max_gross})"
        )

    index = sleeve_returns_df.index
    n = len(index)
    periods_per_year = _infer_periods_per_year(index, cfg.periods_per_year)

    base_prior = _resolve_base_prior(sleeves, prior_weights)
    regime_prior_mat = _build_regime_prior_matrix(sleeves, base_prior, cfg)

    # Align market_returns strictly causally to sleeve_returns_df.index (no bfill!)
    if isinstance(market_returns, pd.Series):
        mkt_aligned = market_returns.reindex(index)
    else:
        mkt_arr = np.asarray(market_returns, dtype=float)
        if len(mkt_arr) != n:
            raise ValueError(f"market_returns length {len(mkt_arr)} != sleeve_returns_df length {n}")
        mkt_aligned = pd.Series(mkt_arr, index=index)

    regime_df = classify_market_regime_causal(
        mkt_aligned,
        realized_vol_window=cfg.realized_vol_window,
        trend_window=cfg.trend_window,
        stress_vol_z=cfg.stress_vol_z,
        vol_baseline_window=cfg.vol_baseline_window,
        prob_ema_alpha=cfg.regime_prob_ema_alpha,
    )

    if n == 0:
        empty_w = pd.DataFrame(columns=sleeve_returns_df.columns, index=index, dtype=float)
        empty_diag = pd.DataFrame(
            columns=[
                "avg_corr",
                "corr_scale",
                "vol_scale",
                "regime_scale",
                "dd_scale",
                "portfolio_dd",
                "target_gross",
                "decided_gross",
            ],
            index=index,
            dtype=float,
        )
        return empty_w, regime_df, empty_diag, periods_per_year

    # Sanitize sleeve returns causally (non-finite -> 0.0)
    raw_r = sleeve_returns_df.to_numpy(dtype=float, copy=True)
    r_mat = np.where(np.isfinite(raw_r), raw_r, 0.0)

    prob_mat = regime_df[list(PROB_COLUMNS)].to_numpy(dtype=float, copy=False)

    gross_scales_map = dict(DEFAULT_REGIME_GROSS_SCALES)
    if cfg.regime_gross_scales is not None:
        for reg_name, val in cfg.regime_gross_scales.items():
            if reg_name not in gross_scales_map:
                raise ValueError(f"unknown regime in regime_gross_scales: {reg_name!r}")
            fval = float(val)
            if not math.isfinite(fval) or fval < 0.0:
                raise ValueError(f"regime_gross_scales[{reg_name!r}] must be finite >= 0, got {val!r}")
            gross_scales_map[reg_name] = fval
    regime_gross_vec = np.array([gross_scales_map[r] for r in REGIMES], dtype=float)

    # Online causal state buffers
    weights_out = np.zeros((n, k), dtype=float)
    sleeve_eq = np.ones((n, k), dtype=float)
    sleeve_vol_hist = np.full(k, cfg.vol_floor, dtype=float)
    port_eq = np.ones(n, dtype=float)

    reg_counts = np.zeros(len(REGIMES), dtype=float)
    reg_score_num = np.zeros((len(REGIMES), k), dtype=float)
    global_ew_score = np.zeros(k, dtype=float)

    avg_corr_arr = np.zeros(n, dtype=float)
    corr_scale_arr = np.ones(n, dtype=float)
    vol_scale_arr = np.ones(n, dtype=float)
    reg_scale_arr = np.ones(n, dtype=float)
    dd_scale_arr = np.ones(n, dtype=float)
    port_dd_arr = np.zeros(n, dtype=float)
    target_gross_arr = np.zeros(n, dtype=float)
    decided_gross_arr = np.zeros(n, dtype=float)

    cost_rate = cfg.rebalance_cost_bp * 1e-4
    sqrt_ppy = math.sqrt(periods_per_year)
    tri_idx = np.triu_indices(k, k=1) if k >= 2 else None

    for t in range(n):
        r_t = r_mat[t]

        # 1. Update causal per-sleeve equity curve at bar t
        prev_s_eq = sleeve_eq[t - 1] if t > 0 else np.ones(k, dtype=float)
        sleeve_eq[t] = np.maximum(1e-12, prev_s_eq * (1.0 + np.clip(r_t, -0.95, 10.0)))

        # 2. Update strictly causal realized portfolio equity & online exponential-weight stats (t >= 1)
        if t == 0:
            port_eq[0] = 1.0
            port_dd = 0.0
        else:
            w_held_t = weights_out[t - 1]
            prev_held = weights_out[t - 2] if t >= 2 else np.zeros(k, dtype=float)
            turn_t = float(np.sum(np.abs(w_held_t - prev_held)))
            r_port_net = float(np.dot(w_held_t, r_t)) - turn_t * cost_rate
            port_eq[t] = max(1e-12, port_eq[t - 1] * (1.0 + r_port_net))

            # Rolling or all-time portfolio peak up to bar t
            if cfg.dd_window is None:
                lo_dd = 0
            else:
                lo_dd = max(0, t - cfg.dd_window + 1)
            peak_p = float(np.max(port_eq[lo_dd : t + 1]))
            port_dd = max(0.0, 1.0 - port_eq[t] / peak_p) if peak_p > 0.0 else 0.0

            # Standardized sleeve return using strictly PRIOR causal sleeve vol (at t - 1)
            z_ret = np.clip(r_t / np.maximum(sleeve_vol_hist, cfg.vol_floor), -3.0, 3.0)
            p_prev_reg = prob_mat[t - 1]  # regime probability known BEFORE bar t

            reg_counts = cfg.regime_score_decay * reg_counts + p_prev_reg
            reg_score_num = cfg.regime_score_decay * reg_score_num + np.outer(p_prev_reg, z_ret)
            global_ew_score = cfg.ew_decay * global_ew_score + (1.0 - cfg.ew_decay) * z_ret

        port_dd_arr[t] = port_dd
        p_t = prob_mat[t]

        # 3. Regime-tilted prior & Bayesian shrunk Online Exponential-Weights
        w_reg_prior = p_t @ regime_prior_mat
        s_rp_prior = float(w_reg_prior.sum())
        if s_rp_prior > 1e-15:
            w_reg_prior = w_reg_prior / s_rp_prior
        else:
            w_reg_prior = base_prior.copy()

        reg_mu = reg_score_num / (reg_counts[:, None] + cfg.regime_prior_strength)
        omega_t = float(t) / (float(t) + cfg.ew_warmup_bars) if cfg.ew_warmup_bars > 0.0 else 1.0
        combined_score = np.clip(
            (p_t @ reg_mu) + cfg.ew_global_weight * omega_t * global_ew_score,
            -2.0,
            2.0,
        )

        if cfg.ew_learning_rate > 0.0:
            scaled_logits = cfg.ew_learning_rate * combined_score
            scaled_logits -= float(np.max(scaled_logits))
            ew_raw = w_reg_prior * np.exp(scaled_logits)
            ew_sum = float(ew_raw.sum())
            w_ew = (ew_raw / ew_sum) if ew_sum > 1e-15 else w_reg_prior.copy()
        else:
            w_ew = w_reg_prior.copy()

        w_bayes = cfg.prior_shrinkage * w_reg_prior + (1.0 - cfg.prior_shrinkage) * w_ew
        wb_sum = float(w_bayes.sum())
        w_bayes = (w_bayes / wb_sum) if wb_sum > 1e-15 else base_prior.copy()

        # 4. Drawdown-aware inverse-volatility risk parity & shrunk causal covariance
        lo_vol = max(0, t - cfg.vol_window + 1)
        win_vol = r_mat[lo_vol : t + 1]
        m_vol = len(win_vol)

        # Causal per-sleeve rolling drawdown
        lo_sdd = max(0, t - cfg.sleeve_dd_window + 1)
        s_peaks = np.max(sleeve_eq[lo_sdd : t + 1], axis=0)
        s_dds = np.maximum(0.0, 1.0 - sleeve_eq[t] / np.maximum(s_peaks, 1e-12))
        dd_penalties = np.exp(-cfg.sleeve_dd_penalty * s_dds)

        if m_vol >= cfg.vol_min_periods:
            cur_sds = np.std(win_vol, axis=0, ddof=1)
            eff_sds = np.maximum(cur_sds, cfg.vol_floor)
            sleeve_vol_hist = eff_sds.copy()

            centered_v = win_vol - np.mean(win_vol, axis=0, keepdims=True)
            cov_sample = (centered_v.T @ centered_v) / max(m_vol - 1, 1)
            cov_shrunk = (
                (1.0 - cfg.cov_diag_shrinkage) * cov_sample
                + cfg.cov_diag_shrinkage * np.diag(np.diag(cov_sample))
            )
            inv_vol = dd_penalties / eff_sds
        else:
            if m_vol >= 2:
                sleeve_vol_hist = np.maximum(np.std(win_vol, axis=0, ddof=1), cfg.vol_floor)
            cov_shrunk = None
            inv_vol = dd_penalties.copy()

        inv_sum = float(inv_vol.sum())
        w_rp = (inv_vol / inv_sum) if inv_sum > 1e-15 else np.full(k, 1.0 / k, dtype=float)

        if cfg.risk_parity_blend > 0.0:
            w_comb_raw = w_bayes * np.power(np.maximum(w_rp, 1e-15), cfg.risk_parity_blend)
            wc_sum = float(w_comb_raw.sum())
            w_comb = (w_comb_raw / wc_sum) if wc_sum > 1e-15 else w_bayes.copy()
        else:
            w_comb = w_bayes.copy()

        # 5. Cross-sleeve correlation-spike diversification guard
        avg_corr = 0.0
        if k >= 2:
            lo_c = max(0, t - cfg.corr_window + 1)
            win_c = r_mat[lo_c : t + 1]
            if len(win_c) >= cfg.corr_min_periods:
                c_sds = np.std(win_c, axis=0, ddof=1)
                active = c_sds > 1e-12
                n_act = int(np.sum(active))
                if n_act >= 2:
                    sub = win_c[:, active]
                    centered_c = sub - np.mean(sub, axis=0, keepdims=True)
                    cov_c = (centered_c.T @ centered_c) / max(len(sub) - 1, 1)
                    inv_c = 1.0 / c_sds[active]
                    corr_c = np.clip(cov_c * np.outer(inv_c, inv_c), -1.0, 1.0)
                    if n_act == k and tri_idx is not None:
                        avg_corr = float(np.mean(corr_c[tri_idx]))
                    else:
                        avg_corr = float(np.mean(corr_c[np.triu_indices(n_act, k=1)]))

        if avg_corr <= cfg.corr_threshold:
            g_corr = 1.0
        elif avg_corr >= cfg.corr_ceiling:
            g_corr = cfg.corr_min_scale
        else:
            frac = (avg_corr - cfg.corr_threshold) / (cfg.corr_ceiling - cfg.corr_threshold)
            g_corr = 1.0 - (1.0 - cfg.corr_min_scale) * frac

        avg_corr_arr[t] = avg_corr
        corr_scale_arr[t] = g_corr

        # 6. Ex-ante volatility targeting & regime gross scaling
        g_reg = float(np.dot(p_t, regime_gross_vec))
        reg_scale_arr[t] = g_reg

        if cov_shrunk is not None:
            port_var_bar = float(w_comb @ cov_shrunk @ w_comb)
            port_vol_ann = math.sqrt(max(port_var_bar, 0.0)) * sqrt_ppy
            if port_vol_ann > cfg.vol_floor * sqrt_ppy * 0.5:
                g_vol = max(cfg.min_vol_scale, min(cfg.max_vol_scale, cfg.target_ann_vol / port_vol_ann))
            else:
                g_vol = 1.0
        else:
            g_vol = 1.0
        vol_scale_arr[t] = g_vol

        # 7. Smooth causal drawdown de-risking ladder (C^1 cosine curve)
        if port_dd <= cfg.dd_start:
            g_dd = 1.0
        elif port_dd >= cfg.dd_hard:
            g_dd = cfg.dd_floor
        else:
            u_dd = (port_dd - cfg.dd_start) / (cfg.dd_hard - cfg.dd_start)
            g_dd = cfg.dd_floor + (1.0 - cfg.dd_floor) * 0.5 * (1.0 + math.cos(math.pi * u_dd))
        dd_scale_arr[t] = g_dd

        # Cap base risk budget at max_gross BEFORE applying defensive guards so
        # correlation-spike and drawdown guards are never masked by cap clipping.
        base_gross = min(cfg.max_gross, g_vol * g_reg)
        target_gross = base_gross * g_corr * g_dd
        target_gross_arr[t] = target_gross

        # 8. Exact projection onto hard constraints + smooth turnover cap
        w_proj = _project_capped_weights(
            w_comb,
            target_gross=target_gross,
            min_w=cfg.min_sleeve_weight,
            max_w=cfg.max_sleeve_weight,
            max_gross=cfg.max_gross,
        )

        if t == 0:
            w_final = w_proj
        else:
            w_prev = weights_out[t - 1]
            if cfg.no_trade_band > 0.0:
                diff = np.abs(w_proj - w_prev)
                must_trade = (w_proj <= cfg.min_sleeve_weight + 1e-12) | (diff > cfg.no_trade_band)
                w_cand = np.where(must_trade, w_proj, w_prev)
                # Ensure candidate still obeys gross cap after selective hold
                c_tot = float(w_cand.sum())
                if c_tot > cfg.max_gross + 1e-12 and c_tot > 0.0:
                    w_cand = _project_capped_weights(
                        w_cand,
                        target_gross=cfg.max_gross,
                        min_w=cfg.min_sleeve_weight,
                        max_w=cfg.max_sleeve_weight,
                        max_gross=cfg.max_gross,
                    )
            else:
                w_cand = w_proj

            delta = w_cand - w_prev
            l1_turn = float(np.sum(np.abs(delta)))
            if l1_turn > cfg.max_turnover_per_bar + 1e-15:
                step = cfg.max_turnover_per_bar / l1_turn
                w_final = w_prev + step * delta
            else:
                w_final = w_cand

            # Numerical guard against floating-point drift (convexity guarantees feasibility)
            w_final = np.clip(w_final, cfg.min_sleeve_weight, cfg.max_sleeve_weight)
            f_tot = float(w_final.sum())
            if f_tot > cfg.max_gross + 1e-15 and f_tot > 0.0:
                w_final *= cfg.max_gross / f_tot

        weights_out[t] = w_final
        decided_gross_arr[t] = float(np.sum(w_final))

    weights_df = pd.DataFrame(weights_out, index=index, columns=sleeve_returns_df.columns, dtype=float)
    diag_df = pd.DataFrame(
        {
            "avg_corr": avg_corr_arr,
            "corr_scale": corr_scale_arr,
            "vol_scale": vol_scale_arr,
            "regime_scale": reg_scale_arr,
            "dd_scale": dd_scale_arr,
            "portfolio_dd": port_dd_arr,
            "target_gross": target_gross_arr,
            "decided_gross": decided_gross_arr,
        },
        index=index,
        dtype=float,
    )
    return weights_df, regime_df, diag_df, periods_per_year


def compute_meta_weights(
    sleeve_returns_df: pd.DataFrame,
    market_returns: pd.Series,
    prior_weights: Optional[Union[Mapping[str, float], Sequence[float], pd.Series]] = None,
    config: Optional[Union[MetaAllocatorConfig, Mapping[str, Any]]] = None,
) -> pd.DataFrame:
    """Strictly causal online meta-allocator producing sleeve weights at every bar `t`.

    At every bar `t`, uses ONLY `sleeve_returns_df[:t+1]` and `market_returns[:t+1]`.
    Combines:
      - 4-state causal market regime tilting + online exponential-weights Bayesian shrinkage
      - Inverse-volatility & per-sleeve drawdown-aware risk parity
      - Cross-sleeve correlation-spike gross-scale dampener
      - Ex-ante volatility targeting & smooth causal portfolio drawdown de-risking ladder
      - Hard caps: non-negativity (`min_sleeve_weight`), `max_sleeve_weight`, `max_gross`,
        and smooth L1 `max_turnover_per_bar`.

    Returns a float64 DataFrame aligned to `sleeve_returns_df.index` and `columns`.
    """
    cfg = _parse_config(config)
    weights_df, _, _, _ = _compute_meta_allocation_core(sleeve_returns_df, market_returns, prior_weights, cfg)
    return weights_df


# ---------------------------------------------------------------------------
# 3. Statistical Metrics & Portfolio Simulation Engine
# ---------------------------------------------------------------------------

def _newey_west_tstat(returns: np.ndarray, lags: int = 7) -> float:
    r = returns[np.isfinite(returns)]
    n = len(r)
    if n < 3:
        return 0.0
    mu = float(np.mean(r))
    e = r - mu
    lrv = float(np.dot(e, e)) / n
    max_lag = min(max(0, int(lags)), n - 1)
    for lag in range(1, max_lag + 1):
        w = 1.0 - lag / (max_lag + 1.0)
        cov = float(np.dot(e[lag:], e[:-lag])) / n
        lrv += 2.0 * w * cov
    if lrv <= 1e-18:
        return 0.0
    se = math.sqrt(lrv / n)
    return _json_float(mu / se if se > 0.0 else 0.0)


def _psr_and_dsr(
    returns: np.ndarray,
    *,
    periods_per_year: float,
    n_trials: int,
    firm_sr_sd: float,
) -> Tuple[float, float]:
    """Probabilistic Sharpe Ratio (PSR) and Deflated Sharpe Ratio (DSR) per Bailey & LdP (2014)."""
    r = returns[np.isfinite(returns)]
    n = len(r)
    if n < 5:
        return 0.0, 0.0
    sd = float(np.std(r, ddof=1))
    if sd <= 1e-15:
        return 0.0, 0.0
    mu = float(np.mean(r))
    sr_bar = mu / sd
    z = (r - mu) / sd
    skew = float(np.mean(z ** 3))
    kurt = float(np.mean(z ** 4))

    def _prob_above(sr_bench_bar: float) -> float:
        denom_sq = max(1e-12, 1.0 - skew * sr_bar + ((kurt - 1.0) / 4.0) * (sr_bar ** 2))
        stat = (sr_bar - sr_bench_bar) * math.sqrt(n - 1.0) / math.sqrt(denom_sq)
        return _json_float(_norm_cdf(stat))

    psr = _prob_above(0.0)
    if n_trials <= 1 or firm_sr_sd <= 0.0:
        sr_star_ann = 0.0
    else:
        euler_gamma = 0.5772156649015329
        z1 = _norm_ppf(1.0 - 1.0 / n_trials)
        z2 = _norm_ppf(1.0 - 1.0 / (n_trials * math.e))
        sr_star_ann = firm_sr_sd * ((1.0 - euler_gamma) * z1 + euler_gamma * z2)
    dsr = _prob_above(sr_star_ann / math.sqrt(periods_per_year))
    return psr, dsr


def _compute_series_metrics(
    net_returns: np.ndarray,
    equity_curve: np.ndarray,
    gross_exposure: np.ndarray,
    turnover: np.ndarray,
    rebalance_costs: np.ndarray,
    *,
    periods_per_year: float,
    n_trials: int,
    firm_sr_sd: float,
    nw_lags: int,
) -> Dict[str, Any]:
    """Compute JSON-safe performance metrics over invested return bars (index 1..T-1)."""
    n = len(net_returns)
    # Invested bars start at t = 1 (bar 0 is initial decision with zero held exposure)
    r_inv = net_returns[1:] if n > 1 else np.zeros(0, dtype=float)
    n_inv = len(r_inv)

    if n == 0:
        dd_series = np.zeros(0, dtype=float)
        max_dd = 0.0
        total_ret = 0.0
    else:
        peaks = np.maximum.accumulate(equity_curve)
        dd_series = np.where(peaks > 0.0, np.maximum(0.0, 1.0 - equity_curve / peaks), 0.0)
        max_dd = float(np.max(dd_series))
        total_ret = float(equity_curve[-1] - 1.0)

    if n_inv >= 2:
        mean_r = float(np.mean(r_inv))
        sd_r = float(np.std(r_inv, ddof=1))
        ann_vol = sd_r * math.sqrt(periods_per_year)
        sharpe = (mean_r / sd_r) * math.sqrt(periods_per_year) if sd_r > 1e-15 else 0.0
        downside = np.minimum(r_inv, 0.0)
        downside_dev = math.sqrt(float(np.mean(downside * downside)))
        sortino = (mean_r / downside_dev) * math.sqrt(periods_per_year) if downside_dev > 1e-15 else 0.0
        years = float(n_inv) / periods_per_year
        final_eq = float(equity_curve[-1])
        cagr = (final_eq ** (1.0 / years) - 1.0) if (final_eq > 0.0 and years > 1e-12) else -1.0
        calmar = (cagr / max_dd) if max_dd > 1e-12 else 0.0
        psr, dsr = _psr_and_dsr(
            r_inv,
            periods_per_year=periods_per_year,
            n_trials=n_trials,
            firm_sr_sd=firm_sr_sd,
        )
        nw_t = _newey_west_tstat(r_inv, lags=nw_lags)
    else:
        ann_vol = 0.0
        sharpe = 0.0
        sortino = 0.0
        cagr = 0.0
        calmar = 0.0
        psr = 0.0
        dsr = 0.0
        nw_t = 0.0

    avg_gross = float(np.mean(gross_exposure[1:])) if n > 1 else 0.0
    total_turn = float(np.sum(turnover))
    avg_turn = float(np.mean(turnover[1:])) if n > 1 else 0.0
    total_cost = float(np.sum(rebalance_costs))

    return {
        "sharpe": _json_float(sharpe),
        "sortino": _json_float(sortino),
        "max_drawdown": _json_float(max_dd),
        "calmar": _json_float(calmar),
        "cagr": _json_float(cagr),
        "total_return": _json_float(total_ret),
        "ann_vol": _json_float(ann_vol),
        "avg_gross": _json_float(avg_gross),
        "total_turnover": _json_float(total_turn),
        "avg_turnover_per_bar": _json_float(avg_turn),
        "total_cost_drag": _json_float(total_cost),
        "psr": _json_float(psr),
        "dsr": _json_float(dsr),
        "newey_west_t": _json_float(nw_t),
        "drawdown_series": [_json_float(x) for x in dd_series],
    }


def _simulate_weight_matrix(
    weights_arr: np.ndarray,
    r_mat: np.ndarray,
    cost_bp: float,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Execute lagged weights(t-1) against sleeve_returns(t) with exact L1 rebalance costs."""
    n, k = r_mat.shape
    w_held = np.zeros((n, k), dtype=float)
    if n > 1:
        w_held[1:] = weights_arr[:-1]

    gross_ret = np.sum(w_held * r_mat, axis=1)
    turnover = np.zeros(n, dtype=float)
    if n > 1:
        turnover[1] = float(np.sum(np.abs(w_held[1])))
        if n > 2:
            turnover[2:] = np.sum(np.abs(w_held[2:] - w_held[1:-1]), axis=1)

    costs = turnover * (cost_bp * 1e-4)
    net_ret = gross_ret - costs
    gross_exposure = np.sum(np.abs(w_held), axis=1)

    eq = np.ones(n, dtype=float)
    gross_eq = np.ones(n, dtype=float)
    for t in range(1, n):
        eq[t] = max(1e-12, eq[t - 1] * (1.0 + net_ret[t]))
        gross_eq[t] = max(1e-12, gross_eq[t - 1] * (1.0 + gross_ret[t]))

    return gross_ret, net_ret, turnover, costs, gross_exposure, eq, gross_eq


def simulate_meta_portfolio(
    sleeve_returns_df: pd.DataFrame,
    market_returns: pd.Series,
    prior_weights: Optional[Union[Mapping[str, float], Sequence[float], pd.Series]] = None,
    sleeve_rebalance_cost_bp: float = 5.0,
    config: Optional[Union[MetaAllocatorConfig, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Simulate the strictly causal regime-switching meta-allocator vs Naive Equal-Weight.

    Executes lagged `weights(t)` against `sleeve_returns(t+1)` with exact L1 sleeve-rebalance
    turnover costs (`sleeve_rebalance_cost_bp`), returning a strictly JSON-safe dictionary
    containing net equity curve, Sharpe, Sortino, max drawdown, Calmar, PSR/DSR/Newey-West t,
    causal regime attribution table, and head-to-head comparison vs Naive Equal-Weight.
    """
    cost_bp = float(sleeve_rebalance_cost_bp)
    if not math.isfinite(cost_bp) or cost_bp < 0.0:
        raise ValueError(f"sleeve_rebalance_cost_bp must be finite >= 0, got {sleeve_rebalance_cost_bp!r}")

    base_cfg = _parse_config(config)
    eff_cfg = replace(base_cfg, rebalance_cost_bp=cost_bp)

    weights_df, regime_df, diag_df, periods_per_year = _compute_meta_allocation_core(
        sleeve_returns_df, market_returns, prior_weights, eff_cfg
    )

    sleeves = [str(c) for c in sleeve_returns_df.columns]
    n = len(sleeve_returns_df)
    k = len(sleeves)

    raw_r = sleeve_returns_df.to_numpy(dtype=float, copy=True)
    r_mat = np.where(np.isfinite(raw_r), raw_r, 0.0)
    w_arr = weights_df.to_numpy(dtype=float, copy=False)

    # Meta-allocator lagged simulation
    gross_ret, net_ret, turnover, costs, gross_exp, eq, gross_eq = _simulate_weight_matrix(
        w_arr, r_mat, cost_bp
    )
    meta_stats = _compute_series_metrics(
        net_ret,
        eq,
        gross_exp,
        turnover,
        costs,
        periods_per_year=periods_per_year,
        n_trials=eff_cfg.n_trials,
        firm_sr_sd=eff_cfg.firm_sr_sd,
        nw_lags=eff_cfg.nw_lags,
    )

    # Naive Equal-Weight benchmark (constant 1/K weights, same lagged execution & entry cost)
    ew_w = np.full((n, k), 1.0 / k, dtype=float)
    _, ew_net, ew_turn, ew_costs, ew_gross_exp, ew_eq, _ = _simulate_weight_matrix(
        ew_w, r_mat, cost_bp
    )
    ew_stats = _compute_series_metrics(
        ew_net,
        ew_eq,
        ew_gross_exp,
        ew_turn,
        ew_costs,
        periods_per_year=periods_per_year,
        n_trials=1,
        firm_sr_sd=0.0,
        nw_lags=eff_cfg.nw_lags,
    )

    # Head-to-head comparison & Information Ratio
    if n > 2:
        active_r = net_ret[1:] - ew_net[1:]
        act_sd = float(np.std(active_r, ddof=1))
        info_ratio = (float(np.mean(active_r)) / act_sd) * math.sqrt(periods_per_year) if act_sd > 1e-15 else 0.0
    else:
        info_ratio = 0.0

    comparison = {
        "sharpe_diff": _json_float(meta_stats["sharpe"] - ew_stats["sharpe"]),
        "sortino_diff": _json_float(meta_stats["sortino"] - ew_stats["sortino"]),
        "calmar_diff": _json_float(meta_stats["calmar"] - ew_stats["calmar"]),
        "max_drawdown_reduction": _json_float(ew_stats["max_drawdown"] - meta_stats["max_drawdown"]),
        "total_return_diff": _json_float(meta_stats["total_return"] - ew_stats["total_return"]),
        "cagr_diff": _json_float(meta_stats["cagr"] - ew_stats["cagr"]),
        "information_ratio": _json_float(info_ratio),
        "outperforms_sharpe": bool(meta_stats["sharpe"] > ew_stats["sharpe"]),
        "lower_max_drawdown": bool(meta_stats["max_drawdown"] < ew_stats["max_drawdown"]),
    }

    # Causal regime attribution: attribute bar t >= 1 return to active pre-bar regime[t - 1]
    regimes_list = [str(x) for x in regime_df["regime"].tolist()] if n > 0 else []
    n_inv = max(0, n - 1)
    regime_attribution: Dict[str, Dict[str, Any]] = {}
    for reg in REGIMES:
        if n_inv > 0:
            mask = np.array([regimes_list[t - 1] == reg for t in range(1, n)], dtype=bool)
            bars = int(np.sum(mask))
        else:
            mask = np.zeros(0, dtype=bool)
            bars = 0

        if bars > 0:
            r_sub = net_ret[1:][mask]
            g_sub = gross_exp[1:][mask]
            t_sub = turnover[1:][mask]
            w_sub = w_arr[:-1][mask]
            mean_r = float(np.mean(r_sub))
            sd_r = float(np.std(r_sub, ddof=1)) if bars >= 2 else 0.0
            reg_sr = (mean_r / sd_r) * math.sqrt(periods_per_year) if sd_r > 1e-15 else 0.0
            cum_r = float(np.prod(1.0 + r_sub) - 1.0)
            pnl_contrib = float(np.sum(r_sub))
            avg_w_map = {sleeves[j]: _json_float(np.mean(w_sub[:, j])) for j in range(k)}
            avg_g = float(np.mean(g_sub))
            avg_t = float(np.mean(t_sub))
        else:
            mean_r = 0.0
            reg_sr = 0.0
            cum_r = 0.0
            pnl_contrib = 0.0
            avg_w_map = {s: 0.0 for s in sleeves}
            avg_g = 0.0
            avg_t = 0.0

        regime_attribution[reg] = {
            "bars": bars,
            "pct_time": _json_float(bars / n_inv if n_inv > 0 else 0.0),
            "mean_bar_return": _json_float(mean_r),
            "cum_net_return": _json_float(cum_r),
            "pnl_contribution": _json_float(pnl_contrib),
            "sharpe": _json_float(reg_sr),
            "avg_gross": _json_float(avg_g),
            "avg_turnover": _json_float(avg_t),
            "avg_sleeve_weights": avg_w_map,
        }

    timestamps = [
        ts.isoformat() if hasattr(ts, "isoformat") else str(ts)
        for ts in sleeve_returns_df.index
    ]

    return {
        "config": eff_cfg.to_dict(),
        "n_bars": int(n),
        "n_sleeves": int(k),
        "sleeves": sleeves,
        "periods_per_year": _json_float(periods_per_year),
        "sleeve_rebalance_cost_bp": _json_float(cost_bp),
        # Summary metrics
        "sharpe": meta_stats["sharpe"],
        "sortino": meta_stats["sortino"],
        "max_drawdown": meta_stats["max_drawdown"],
        "calmar": meta_stats["calmar"],
        "cagr": meta_stats["cagr"],
        "total_return": meta_stats["total_return"],
        "ann_vol": meta_stats["ann_vol"],
        "avg_gross": meta_stats["avg_gross"],
        "total_turnover": meta_stats["total_turnover"],
        "avg_turnover_per_bar": meta_stats["avg_turnover_per_bar"],
        "total_cost_drag": meta_stats["total_cost_drag"],
        "psr": meta_stats["psr"],
        "dsr": meta_stats["dsr"],
        "newey_west_t": meta_stats["newey_west_t"],
        # Time-series outputs
        "timestamps": timestamps,
        "equity_curve": [_json_float(x) for x in eq],
        "gross_equity_curve": [_json_float(x) for x in gross_eq],
        "net_returns": [_json_float(x) for x in net_ret],
        "gross_returns": [_json_float(x) for x in gross_ret],
        "turnover": [_json_float(x) for x in turnover],
        "rebalance_costs": [_json_float(x) for x in costs],
        "gross_exposure": [_json_float(x) for x in gross_exp],
        "drawdown_series": meta_stats["drawdown_series"],
        "weights": {sleeves[j]: [_json_float(x) for x in w_arr[:, j]] for j in range(k)},
        "regimes": regimes_list,
        "diagnostics": {
            col: [_json_float(x) for x in diag_df[col].to_numpy(dtype=float)]
            for col in diag_df.columns
        },
        # Regime attribution table
        "regime_attribution": regime_attribution,
        # Naive Equal-Weight benchmark & comparison
        "equal_weight_benchmark": {
            "sharpe": ew_stats["sharpe"],
            "sortino": ew_stats["sortino"],
            "max_drawdown": ew_stats["max_drawdown"],
            "calmar": ew_stats["calmar"],
            "cagr": ew_stats["cagr"],
            "total_return": ew_stats["total_return"],
            "ann_vol": ew_stats["ann_vol"],
            "avg_gross": ew_stats["avg_gross"],
            "total_turnover": ew_stats["total_turnover"],
            "avg_turnover_per_bar": ew_stats["avg_turnover_per_bar"],
            "total_cost_drag": ew_stats["total_cost_drag"],
            "psr": ew_stats["psr"],
            "dsr": ew_stats["dsr"],
            "newey_west_t": ew_stats["newey_west_t"],
            "equity_curve": [_json_float(x) for x in ew_eq],
            "net_returns": [_json_float(x) for x in ew_net],
            "drawdown_series": ew_stats["drawdown_series"],
        },
        "comparison_vs_equal_weight": comparison,
    }
