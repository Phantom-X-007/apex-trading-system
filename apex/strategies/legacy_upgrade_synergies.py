"""Legacy-to-Frontier Strategy Upgrade & Creative Synergy Super-Engine (`legacy_upgrade_synergies`).

Why this module exists (docs/pending/LEGACY_UPGRADE_SYNERGIES_SPEC.md; docs/GROUND_TRUTH.md §0, §1, §4, §5, §6):
  - Upgrades APEX's proven legacy core strategies (`hl_core` = `binance_carry + hype_carry`,
    `weekend_fade`, `bayes_band`, `unlock_hl`, `carry_maker24`) by composing them strictly causally
    with next-generation institutional profit, risk, and execution engines — without mutating any
    existing registered strategy file, `docs/HL_EDGE.md`, or `apex/trials.py`.
  - Runs an honest head-to-head Baseline (A) vs Upgraded (B) attribution protocol on identical
    realistic execution cost models (`4.5 bp` perp taker, `1.5 bp` perp maker, `2.0–6.0 bp`
    slippage, `9.0 bp` builder standard taker, exact funding sign: positive = long pays / short
    receives).
  - Guarantees exact additive telescoping lever attribution (`sum(lever_uplifts) == total_uplift`
    within `1e-9`) and transparently outputs `KEEP_UPGRADE` vs `REJECT_NO_EDGE` whenever costs,
    switching friction, adverse selection, or hedge drag erase an upgrade's net edge.
  - Unifies upgraded legacy sleeves and frontier engines (`multi_venue_basis`, `peg_lst_pendle`,
    `vol_gamma_scalp`, `crypto_6factor`, `flashloan_oev`) under Central-Book Internal Netting,
    causal 4-state regime tilt, online drift/drawdown throttling, and hard post-netting mainnet
    pilot caps (`max_coin <= 0.05`, `max_gross <= 2.0`, `|net| <= 0.25`).

Safety boundaries:
  - Pure Python stdlib + numpy + pandas ONLY.
  - Zero network calls, zero file I/O, zero signing/credentials, zero live order routing.
  - Every report carries `advisory_only = True` and serializes cleanly via
    `json.dumps(..., allow_nan=False)`.
"""
from __future__ import annotations

from dataclasses import dataclass, is_dataclass
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd
from apex.trials import REGISTRY_TRIALS


# ---------------------------------------------------------------------------
# Constants (grounded in docs/GROUND_TRUTH.md §1.1, §4, §5)
# ---------------------------------------------------------------------------

HL_PERP_TAKER_BP: float = 4.5
HL_PERP_MAKER_BP: float = 1.5
HL_SPOT_TAKER_BP: float = 7.0
HL_SPOT_MAKER_BP: float = 4.0
HL_SLIP_LARGE_BP: float = 2.0
HL_SLIP_SMALL_BP: float = 6.0
BUILDER_STANDARD_TAKER_BP: float = 9.0
BUILDER_GROWTH_TAKER_BP: float = 0.9
BUILDER_WEEKEND_SLIP_BP: float = 4.0

PILOT_MAX_COIN: float = 0.05
PILOT_MAX_GROSS: float = 2.0
PILOT_MAX_NET: float = 0.25
PILOT_MAX_DD: float = 0.10

FIRM_REGISTRY_TRIALS: int = REGISTRY_TRIALS  # read-only mirror of apex/trials.py:REGISTRY_TRIALS
FIRM_SR_SD: float = 0.91         # docs/GROUND_TRUTH.md §5
EULER_GAMMA: float = 0.5772156649015329
_EPS: float = 1e-12

VERDICT_KEEP: str = "KEEP_UPGRADE"
VERDICT_REJECT: str = "REJECT_NO_EDGE"

REGIME_CALM_CARRY: str = "CALM_CARRY"
REGIME_TRENDING_MOMENTUM: str = "TRENDING_MOMENTUM"
REGIME_STRESS_LIQUIDATION: str = "STRESS_LIQUIDATION"
REGIME_CHOPPY_MEAN_REVERT: str = "CHOPPY_MEAN_REVERT"

REGIMES: Tuple[str, ...] = (
    REGIME_CALM_CARRY,
    REGIME_TRENDING_MOMENTUM,
    REGIME_STRESS_LIQUIDATION,
    REGIME_CHOPPY_MEAN_REVERT,
)

REGIME_TIEBREAK_ORDER: Tuple[str, ...] = (
    REGIME_CALM_CARRY,
    REGIME_TRENDING_MOMENTUM,
    REGIME_CHOPPY_MEAN_REVERT,
    REGIME_STRESS_LIQUIDATION,
)

# Priority-ordered keyword table mapping legacy + frontier sleeve names -> pre-registered archetypes
_SLEEVE_ARCHETYPE_KEYWORDS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("flashloan_oev", ("flashloan", "oev", "mev", "atomic", "liquidation_keeper")),
    ("vol_gamma_scalp", ("vol_gamma", "gamma", "vol_disp", "vrp", "vol_tail")),
    ("peg_lst_pendle", ("peg", "lst", "pendle", "yield_strip", "stablecoin")),
    ("multi_venue_basis", ("basis", "term_structure", "cross_venue", "xvenue")),
    ("weekend_fade", ("weekend_fade", "fade", "mean_revert", "stat_arb", "pca")),
    ("unlock_beta_neutral", ("unlock", "event", "rebalance")),
    ("bayes_trend", ("bayes", "trend", "momentum")),
    ("crypto_6factor", ("6factor", "factor", "xs_ml", "orthogonal")),
    ("hl_core_carry", ("hl_core", "carry", "funding", "hype")),
)

SUPERSTACK_ARCHETYPE_TILTS: Dict[str, Dict[str, float]] = {
    "hl_core_carry": {
        REGIME_CALM_CARRY: 1.35,
        REGIME_TRENDING_MOMENTUM: 1.00,
        REGIME_STRESS_LIQUIDATION: 0.35,
        REGIME_CHOPPY_MEAN_REVERT: 0.90,
    },
    "weekend_fade": {
        REGIME_CALM_CARRY: 1.10,
        REGIME_TRENDING_MOMENTUM: 0.70,
        REGIME_STRESS_LIQUIDATION: 0.50,
        REGIME_CHOPPY_MEAN_REVERT: 1.35,
    },
    "bayes_trend": {
        REGIME_CALM_CARRY: 0.90,
        REGIME_TRENDING_MOMENTUM: 1.55,
        REGIME_STRESS_LIQUIDATION: 0.65,
        REGIME_CHOPPY_MEAN_REVERT: 0.60,
    },
    "unlock_beta_neutral": {
        REGIME_CALM_CARRY: 1.10,
        REGIME_TRENDING_MOMENTUM: 1.05,
        REGIME_STRESS_LIQUIDATION: 0.55,
        REGIME_CHOPPY_MEAN_REVERT: 1.05,
    },
    "multi_venue_basis": {
        REGIME_CALM_CARRY: 1.30,
        REGIME_TRENDING_MOMENTUM: 1.05,
        REGIME_STRESS_LIQUIDATION: 0.50,
        REGIME_CHOPPY_MEAN_REVERT: 1.00,
    },
    "peg_lst_pendle": {
        REGIME_CALM_CARRY: 1.10,
        REGIME_TRENDING_MOMENTUM: 0.95,
        REGIME_STRESS_LIQUIDATION: 1.15,
        REGIME_CHOPPY_MEAN_REVERT: 1.20,
    },
    "vol_gamma_scalp": {
        REGIME_CALM_CARRY: 0.85,
        REGIME_TRENDING_MOMENTUM: 0.95,
        REGIME_STRESS_LIQUIDATION: 1.80,
        REGIME_CHOPPY_MEAN_REVERT: 1.15,
    },
    "crypto_6factor": {
        REGIME_CALM_CARRY: 1.10,
        REGIME_TRENDING_MOMENTUM: 1.15,
        REGIME_STRESS_LIQUIDATION: 0.60,
        REGIME_CHOPPY_MEAN_REVERT: 1.10,
    },
    "flashloan_oev": {
        REGIME_CALM_CARRY: 0.70,
        REGIME_TRENDING_MOMENTUM: 0.90,
        REGIME_STRESS_LIQUIDATION: 1.85,
        REGIME_CHOPPY_MEAN_REVERT: 1.00,
    },
    "generic": {
        REGIME_CALM_CARRY: 1.00,
        REGIME_TRENDING_MOMENTUM: 1.00,
        REGIME_STRESS_LIQUIDATION: 1.00,
        REGIME_CHOPPY_MEAN_REVERT: 1.00,
    },
}


# ---------------------------------------------------------------------------
# Pure Math, Statistical Skepticism & JSON-Safety Primitives
# ---------------------------------------------------------------------------

def _clean_float(value: Any, default: float = 0.0) -> float:
    """Return a strictly finite plain Python float (eliminates NaN, Inf, and -0.0)."""
    try:
        x = float(value)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(x):
        return float(default)
    return 0.0 if abs(x) == 0.0 else x


def to_json_safe(obj: Any) -> Any:
    """Recursively convert objects into strict RFC-8259 JSON-safe primitives (allow_nan=False)."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        return _clean_float(obj, default=0.0)
    if hasattr(obj, "to_dict") and callable(obj.to_dict) and not isinstance(obj, (pd.DataFrame, pd.Series)):
        return to_json_safe(obj.to_dict())
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_json_safe(getattr(obj, f.name)) for f in obj.__dataclass_fields__.values()}
    if isinstance(obj, pd.Timestamp):
        return obj.isoformat()
    if isinstance(obj, pd.Series):
        return [_clean_float(v, 0.0) for v in obj.to_numpy(dtype=float, copy=False)]
    if isinstance(obj, pd.DataFrame):
        return {
            str(col): [_clean_float(v, 0.0) for v in obj[col].to_numpy(dtype=float, copy=False)]
            for col in obj.columns
        }
    if isinstance(obj, np.ndarray):
        return [to_json_safe(x) for x in obj.tolist()]
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(x) for x in obj]
    return str(obj)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(float(x) / math.sqrt(2.0)))


def _norm_ppf(p: float) -> float:
    """Acklam rational inverse normal CDF + one Halley polish iteration (stdlib only)."""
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
    plow = 0.02425
    phigh = 1.0 - plow
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        x = (
            (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5])
            / ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
        )
    elif p <= phigh:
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
    err = _norm_cdf(x) - p
    u = err * math.sqrt(2.0 * math.pi) * math.exp(0.5 * x * x)
    denom = 1.0 + 0.5 * x * u
    if abs(denom) > 1e-12:
        x -= u / denom
    return float(x)


def _infer_periods_per_year(
    index: pd.Index,
    override: Optional[float],
    default: float = 365.0,
) -> float:
    """Strictly causal annualization inference using ONLY `index[0:2]` when DatetimeIndex."""
    if override is not None:
        val = float(override)
        if not math.isfinite(val) or val <= 0.0:
            raise ValueError(f"periods_per_year must be finite > 0, got {override!r}")
        return val
    if isinstance(index, pd.DatetimeIndex) and len(index) >= 2:
        dt_sec = (index[1] - index[0]).total_seconds()
        if math.isfinite(dt_sec) and dt_sec > 0.0:
            bars_yr = (365.0 * 86400.0) / dt_sec
            if 1.0 <= bars_yr <= 365.0 * 86400.0:
                return float(bars_yr)
    return float(default)


def _sample_moments(r: np.ndarray) -> Tuple[float, float, float, float]:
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
    return mu, sd, float(m3 / (m2 ** 1.5)), float(m4 / (m2 * m2))


def _probabilistic_sharpe(r: np.ndarray, sr_benchmark: float = 0.0) -> float:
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


def _deflated_sharpe(
    r: np.ndarray,
    periods_per_year: float,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd_ann: float = FIRM_SR_SD,
) -> float:
    if n_trials <= 1 or firm_sr_sd_ann <= 0.0:
        return _probabilistic_sharpe(r, sr_benchmark=0.0)
    var_sr_per_period = (firm_sr_sd_ann * firm_sr_sd_ann) / max(float(periods_per_year), 1.0)
    z1 = _norm_ppf(1.0 - 1.0 / float(n_trials))
    z2 = _norm_ppf(1.0 - 1.0 / (float(n_trials) * math.e))
    sr_star = math.sqrt(var_sr_per_period) * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
    return _probabilistic_sharpe(r, sr_benchmark=sr_star)


def _newey_west_tstat(r: np.ndarray, lags: int = 7) -> float:
    vals = r[np.isfinite(r)]
    n = int(len(vals))
    if n < 3:
        return 0.0
    mu = float(np.mean(vals))
    xc = vals - mu
    gamma0 = float(np.dot(xc, xc)) / float(n)
    l_eff = min(max(0, int(lags)), n - 2)
    lrv = gamma0
    for lag in range(1, l_eff + 1):
        weight = 1.0 - float(lag) / float(l_eff + 1)
        cov_l = float(np.dot(xc[lag:], xc[:-lag])) / float(n)
        lrv += 2.0 * weight * cov_l
    if lrv <= 1e-24 or not math.isfinite(lrv):
        return 0.0
    se = math.sqrt(lrv / float(n))
    return float(mu / se) if se > 1e-18 else 0.0


def _project_pilot_caps(
    weights: np.ndarray,
    max_coin: float,
    max_gross: float,
    max_net: float,
) -> np.ndarray:
    """Exact single-pass contractive, sign-preserving pilot cap projection.

    Simultaneously enforces:
      1. `|w_i| <= max_coin` for every coin `i`
      2. `|sum(w)| <= max_net`
      3. `sum(|w|) <= max_gross`
    """
    x = np.where(np.isfinite(weights), weights, 0.0).astype(float, copy=True)
    if x.size == 0 or max_coin <= 0.0 or max_gross <= 0.0:
        return np.zeros_like(x)

    # 1. Per-coin cap
    np.clip(x, -max_coin, max_coin, out=x)

    # 2. Net exposure cap by shrinking ONLY the dominant side (strictly contractive)
    pos_mask = x > 0.0
    neg_mask = x < 0.0
    pos_sum = float(np.sum(x[pos_mask]))
    neg_sum = float(-np.sum(x[neg_mask]))
    net = pos_sum - neg_sum
    if net > max_net + _EPS and pos_sum > _EPS:
        target_pos = max(0.0, neg_sum + max_net)
        x[pos_mask] *= target_pos / pos_sum
    elif -net > max_net + _EPS and neg_sum > _EPS:
        target_neg = max(0.0, pos_sum + max_net)
        x[neg_mask] *= target_neg / neg_sum

    # 3. Gross exposure cap by uniform contraction (preserves coin & net caps)
    gross = float(np.sum(np.abs(x)))
    if gross > max_gross + _EPS and gross > _EPS:
        x *= max_gross / gross

    # Final numerical hygiene clip
    np.clip(x, -max_coin, max_coin, out=x)
    return x


def _match_superstack_archetype(sleeve_name: str) -> str:
    low = str(sleeve_name).strip().lower()
    for archetype, keywords in _SLEEVE_ARCHETYPE_KEYWORDS:
        if any(kw in low for kw in keywords):
            return archetype
    return "generic"


# ---------------------------------------------------------------------------
# Public Dataclasses (JSON-safe, advisory_only=True)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PerformanceSummary:
    """Comprehensive net-of-costs statistical summary for one strategy track."""

    name: str
    net_sharpe: float
    gross_sharpe: float
    sortino: float
    annual_return: float
    annual_vol: float
    max_drawdown: float
    calmar: float
    total_return: float
    cumulative_simple_return: float
    total_turnover: float
    avg_turnover_per_bar: float
    total_cost_drag: float
    total_funding_pnl: float
    win_rate: float
    profit_factor: float
    psr: float
    dsr: float
    nw_tstat: float
    n_bars: int
    n_active_bars: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": str(self.name),
            "net_sharpe": _clean_float(self.net_sharpe),
            "gross_sharpe": _clean_float(self.gross_sharpe),
            "sortino": _clean_float(self.sortino),
            "annual_return": _clean_float(self.annual_return),
            "annual_vol": _clean_float(self.annual_vol),
            "max_drawdown": _clean_float(self.max_drawdown),
            "calmar": _clean_float(self.calmar),
            "total_return": _clean_float(self.total_return),
            "cumulative_simple_return": _clean_float(self.cumulative_simple_return),
            "total_turnover": _clean_float(self.total_turnover),
            "avg_turnover_per_bar": _clean_float(self.avg_turnover_per_bar),
            "total_cost_drag": _clean_float(self.total_cost_drag),
            "total_funding_pnl": _clean_float(self.total_funding_pnl),
            "win_rate": _clean_float(self.win_rate),
            "profit_factor": _clean_float(self.profit_factor),
            "psr": _clean_float(self.psr),
            "dsr": _clean_float(self.dsr),
            "nw_tstat": _clean_float(self.nw_tstat),
            "n_bars": int(self.n_bars),
            "n_active_bars": int(self.n_active_bars),
        }


@dataclass(frozen=True)
class UpgradeComparisonReport:
    """Head-to-head Baseline vs Upgraded causal A/B report with exact additive lever attribution."""

    combo_id: str
    baseline_name: str
    upgraded_name: str
    verdict: str
    verdict_reasons: Tuple[str, ...]
    baseline_metrics: PerformanceSummary
    upgraded_metrics: PerformanceSummary
    sharpe_delta: float
    total_return_delta: float
    cumulative_pnl_uplift: float
    annual_return_delta: float
    max_dd_delta: float
    turnover_reduction_pct: float
    fee_savings: float
    lever_attribution: Dict[str, float]
    lever_annualized_bps: Dict[str, float]
    diagnostics: Dict[str, Any]
    baseline_returns: pd.Series
    upgraded_returns: pd.Series
    baseline_weights: pd.DataFrame
    upgraded_weights: pd.DataFrame
    lever_pnl_frame: pd.DataFrame
    advisory_only: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "advisory_only": bool(self.advisory_only),
            "combo_id": str(self.combo_id),
            "baseline_name": str(self.baseline_name),
            "upgraded_name": str(self.upgraded_name),
            "verdict": str(self.verdict),
            "verdict_reasons": [str(r) for r in self.verdict_reasons],
            "baseline_metrics": self.baseline_metrics.to_dict(),
            "upgraded_metrics": self.upgraded_metrics.to_dict(),
            "sharpe_delta": _clean_float(self.sharpe_delta),
            "total_return_delta": _clean_float(self.total_return_delta),
            "cumulative_pnl_uplift": _clean_float(self.cumulative_pnl_uplift),
            "annual_return_delta": _clean_float(self.annual_return_delta),
            "max_dd_delta": _clean_float(self.max_dd_delta),
            "turnover_reduction_pct": _clean_float(self.turnover_reduction_pct),
            "fee_savings": _clean_float(self.fee_savings),
            "lever_attribution": {str(k): _clean_float(v) for k, v in self.lever_attribution.items()},
            "lever_annualized_bps": {str(k): _clean_float(v) for k, v in self.lever_annualized_bps.items()},
            "diagnostics": to_json_safe(self.diagnostics),
        }


@dataclass(frozen=True)
class SynergyStackResult:
    """Unified multi-sleeve netted superstack audit + transparent upgrade ranking across all combos."""

    combo_reports: Dict[str, UpgradeComparisonReport]
    superstack_report: UpgradeComparisonReport
    upgrade_rankings: Tuple[Dict[str, Any], ...]
    netted_weights: pd.DataFrame
    sleeve_weights_history: pd.DataFrame
    unnetted_gross_turnover: float
    netted_gross_turnover: float
    avoided_turnover: float
    netting_efficiency_pct: float
    internal_netting_fee_savings: float
    max_observed_coin_weight: float
    max_observed_gross_leverage: float
    max_observed_net_exposure: float
    pilot_caps_enforced: bool
    correlation_matrix: Dict[str, Dict[str, float]]
    diversification_ratio: float
    regime_shares: Dict[str, float]
    drift_throttle_active_bars: int
    advisory_only: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "advisory_only": bool(self.advisory_only),
            "combo_reports": {str(k): v.to_dict() for k, v in self.combo_reports.items()},
            "superstack_report": self.superstack_report.to_dict(),
            "upgrade_rankings": [to_json_safe(row) for row in self.upgrade_rankings],
            "unnetted_gross_turnover": _clean_float(self.unnetted_gross_turnover),
            "netted_gross_turnover": _clean_float(self.netted_gross_turnover),
            "avoided_turnover": _clean_float(self.avoided_turnover),
            "netting_efficiency_pct": _clean_float(self.netting_efficiency_pct),
            "internal_netting_fee_savings": _clean_float(self.internal_netting_fee_savings),
            "max_observed_coin_weight": _clean_float(self.max_observed_coin_weight),
            "max_observed_gross_leverage": _clean_float(self.max_observed_gross_leverage),
            "max_observed_net_exposure": _clean_float(self.max_observed_net_exposure),
            "pilot_caps_enforced": bool(self.pilot_caps_enforced),
            "correlation_matrix": {
                str(r): {str(c): _clean_float(v) for c, v in row.items()}
                for r, row in self.correlation_matrix.items()
            },
            "diversification_ratio": _clean_float(self.diversification_ratio),
            "regime_shares": {str(k): _clean_float(v) for k, v in self.regime_shares.items()},
            "drift_throttle_active_bars": int(self.drift_throttle_active_bars),
        }


# ---------------------------------------------------------------------------
# Configuration Dataclasses
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CarryV2Config:
    """Configuration for Combo 1 (`hl_core_v2_turbo`)."""

    funding_window: int = 7
    signal_lag_bars: int = 0
    vol_window: int = 20
    top_bottom_quantile: float = 1.0 / 3.0
    carry_sleeve_gross: float = 0.80
    hype_sleeve_share: float = 0.50
    hype_capital_mult: float = 1.50
    hype_margin_borrow_apr: float = 0.02
    hype_neg_funding_veto_apr: float = 0.15
    max_coin: float = PILOT_MAX_COIN
    max_gross: float = PILOT_MAX_GROSS
    max_net: float = PILOT_MAX_NET

    # Execution costs (GROUND_TRUTH.md §1.1)
    taker_fee_bp: float = HL_PERP_TAKER_BP
    maker_fee_bp: float = HL_PERP_MAKER_BP
    half_spread_bp: float = HL_SLIP_LARGE_BP
    cost_mult: float = 1.0

    # Lever 1: Collateral yield stack
    tbill_yield_apr: float = 0.0525
    collateral_haircut: float = 0.05
    collateral_fee_apr: float = 0.0025
    perp_margin_req: float = 0.25
    hype_margin_req: float = 0.30

    # Lever 2: Squeeze-magnet veto
    squeeze_liq_weight: float = 1.0
    squeeze_mom_weight: float = 0.75
    squeeze_threshold: float = 1.0
    squeeze_full_veto: float = 2.0
    squeeze_min_mult: float = 0.0

    # Lever 3: L1 / GP turnover smoothing
    gp_alpha: float = 0.35
    no_trade_band: float = 0.004

    # Lever 4: Adverse-selection-aware maker execution
    maker_toxicity_cap: float = 0.55
    maker_base_fill_prob: float = 0.80
    maker_adverse_scale_bp: float = 3.0
    maker_spread_capture_frac: float = 0.0

    # Evaluation / verdict gates
    periods_per_year: Optional[float] = None
    min_sharpe_uplift: float = 0.05
    max_dd_worsening_tol: float = 0.02
    n_trials: int = FIRM_REGISTRY_TRIALS
    firm_sr_sd: float = FIRM_SR_SD

    def __post_init__(self) -> None:
        if self.funding_window < 1 or self.vol_window < 2 or self.signal_lag_bars < 0:
            raise ValueError("funding_window >= 1, vol_window >= 2, signal_lag_bars >= 0 required")
        if not (0.0 < self.top_bottom_quantile <= 0.5):
            raise ValueError("top_bottom_quantile must be in (0, 0.5]")
        if self.max_coin <= 0.0 or self.max_gross <= 0.0 or self.max_net < 0.0:
            raise ValueError("risk caps must be valid positive bounds")
        if not (0.0 < self.gp_alpha <= 1.0) or self.no_trade_band < 0.0:
            raise ValueError("gp_alpha must be in (0, 1] and no_trade_band >= 0")
        if self.squeeze_full_veto <= self.squeeze_threshold:
            raise ValueError("squeeze_full_veto must exceed squeeze_threshold")
        if not (0.0 <= self.collateral_haircut < 1.0):
            raise ValueError("collateral_haircut must be in [0, 1)")


@dataclass(frozen=True)
class WeekendFadeV2Config:
    """Configuration for Combo 2 (`weekend_fade_v2_meta`)."""

    move_threshold: float = 0.01
    min_volume_usd: float = 1_000_000.0
    max_coin: float = 0.25
    max_gross: float = 1.0
    builder_standard_taker_bp: float = BUILDER_STANDARD_TAKER_BP
    builder_growth_taker_bp: float = BUILDER_GROWTH_TAKER_BP
    weekend_slip_bp: float = BUILDER_WEEKEND_SLIP_BP
    cost_mult: float = 1.0

    # Lever 1: Causal volatility-regime conditioning
    vol_shock_z: float = 2.0
    vol_shock_slope: float = 0.35
    vol_min_mult: float = 0.15

    # Lever 2: Purged expanding-window logistic meta-labeler
    min_train_events: int = 12
    embargo_hours: float = 0.0
    l2_reg: float = 2.0
    prior_strength: float = 6.0
    ref_depth_usd: float = 2_000_000.0
    p_veto: float = 0.45
    p_full: float = 0.62

    # Evaluation / verdict gates
    periods_per_year: float = 52.0
    min_sharpe_uplift: float = 0.05
    max_dd_worsening_tol: float = 0.02
    n_trials: int = FIRM_REGISTRY_TRIALS
    firm_sr_sd: float = FIRM_SR_SD

    def __post_init__(self) -> None:
        if self.move_threshold <= 0.0 or self.min_volume_usd < 0.0:
            raise ValueError("move_threshold > 0 and min_volume_usd >= 0 required")
        if not (0.0 < self.p_veto < self.p_full <= 1.0):
            raise ValueError("require 0 < p_veto < p_full <= 1")
        if self.min_train_events < 4 or self.l2_reg <= 0.0:
            raise ValueError("min_train_events >= 4 and l2_reg > 0 required")


@dataclass(frozen=True)
class TrendV2Config:
    """Configuration for Combo 3 (`bayes_trend_v2_smart`)."""

    lookbacks: Tuple[int, ...] = (15, 30, 60)
    vol_window: int = 20
    target_ann_vol: float = 0.15
    drift_band: float = 0.25
    max_coin: float = PILOT_MAX_COIN
    max_gross: float = PILOT_MAX_GROSS
    max_net: float = PILOT_MAX_GROSS  # directional trend chassis permits net exposure up to gross

    # Execution costs
    taker_fee_bp: float = HL_PERP_TAKER_BP
    half_spread_bp: float = HL_SLIP_LARGE_BP
    future_switch_cost_bp: float = 3.0
    cost_mult: float = 1.0

    # Lever 1: Chop-regime down-weighting
    chop_window: int = 20
    er_low: float = 0.18
    er_high: float = 0.45
    chop_min_mult: float = 0.15

    # Lever 2: Hawkes / Vol crash-cascade compression
    hawkes_decay: float = 0.18
    hawkes_alpha: float = 0.65
    hawkes_jump_z: float = 2.0
    hawkes_thresh: float = 0.60
    crash_slope: float = 0.85
    crash_min_scale: float = 0.25

    # Lever 3: Perp-vs-Quarterly-Future funding carry router
    funding_ema_bars: int = 5
    expected_hold_bars: float = 14.0
    switch_back_margin_mult: float = 0.50

    # Evaluation / verdict gates
    periods_per_year: Optional[float] = None
    min_sharpe_uplift: float = 0.05
    max_dd_worsening_tol: float = 0.02
    n_trials: int = FIRM_REGISTRY_TRIALS
    firm_sr_sd: float = FIRM_SR_SD

    def __post_init__(self) -> None:
        if not self.lookbacks or any(int(lb) < 2 for lb in self.lookbacks):
            raise ValueError("lookbacks must be non-empty integers >= 2")
        if self.vol_window < 2 or self.chop_window < 2:
            raise ValueError("vol_window and chop_window must be >= 2")
        if not (0.0 <= self.er_low < self.er_high <= 1.0):
            raise ValueError("require 0 <= er_low < er_high <= 1")
        if self.expected_hold_bars <= 0.0:
            raise ValueError("expected_hold_bars must be > 0")


@dataclass(frozen=True)
class UnlockV2Config:
    """Configuration for Combo 4 (`unlock_v2_beta_neutral`)."""

    min_unlock_pct: float = 0.02
    vol_window: int = 20
    max_coin: float = PILOT_MAX_COIN
    max_short_gross: float = 0.50
    max_gross: float = PILOT_MAX_GROSS
    max_hedge_weight: float = 1.0

    # Execution costs
    taker_fee_bp: float = HL_PERP_TAKER_BP
    half_spread_bp: float = HL_SLIP_LARGE_BP
    hedge_taker_fee_bp: float = HL_PERP_TAKER_BP
    hedge_half_spread_bp: float = HL_SLIP_LARGE_BP
    cost_mult: float = 1.0

    # Lever 1: Borrow / negative-funding floor filter
    funding_ema_bars: int = 5
    unlock_hold_bars: float = 14.0
    unlock_alpha_mult: float = 0.60
    min_net_unlock_edge: float = 0.002
    max_neg_funding_apr: float = 0.40

    # Lever 2: Causal rolling beta / PCA market neutralization
    beta_window: int = 40
    beta_min_periods: int = 10
    beta_prior: float = 1.0
    beta_max: float = 3.0
    neutralize_mode: str = "btc"  # "btc" or "pca"

    # Evaluation / verdict gates
    periods_per_year: Optional[float] = None
    min_sharpe_uplift: float = 0.05
    max_dd_worsening_tol: float = 0.02
    n_trials: int = FIRM_REGISTRY_TRIALS
    firm_sr_sd: float = FIRM_SR_SD

    def __post_init__(self) -> None:
        if self.min_unlock_pct <= 0.0 or self.vol_window < 2 or self.beta_window < 4:
            raise ValueError("invalid window or min_unlock_pct")
        if self.neutralize_mode not in ("btc", "pca"):
            raise ValueError("neutralize_mode must be 'btc' or 'pca'")


@dataclass(frozen=True)
class SuperstackConfig:
    """Configuration for Combo 5 (`apex_all_weather_superstack`)."""

    max_coin: float = PILOT_MAX_COIN
    max_gross: float = PILOT_MAX_GROSS
    max_net: float = PILOT_MAX_NET

    # Execution costs
    taker_fee_bp: float = HL_PERP_TAKER_BP
    half_spread_bp: float = HL_SLIP_LARGE_BP
    cost_mult: float = 1.0

    # Causal 4-state regime classifier
    realized_vol_window: int = 20
    trend_window: int = 45
    stress_vol_z: float = 2.0
    vol_baseline_window: int = 180
    regime_prob_ema_alpha: float = 0.35

    # Online sleeve drift & portfolio drawdown throttle
    drift_window: int = 30
    drift_min_periods: int = 10
    drift_z_cut: float = 1.0
    drift_dd_start: float = 0.04
    drift_dd_hard: float = 0.12
    drift_min_scale: float = 0.25
    dd_start: float = 0.03
    dd_hard: float = PILOT_MAX_DD
    dd_floor: float = 0.20

    # Evaluation / verdict gates
    periods_per_year: Optional[float] = None
    min_sharpe_uplift: float = 0.05
    max_dd_worsening_tol: float = 0.02
    n_trials: int = FIRM_REGISTRY_TRIALS
    firm_sr_sd: float = FIRM_SR_SD

    def __post_init__(self) -> None:
        if self.max_coin <= 0.0 or self.max_gross <= 0.0 or self.max_net < 0.0:
            raise ValueError("pilot risk caps must be valid")
        if not (0.0 <= self.dd_start < self.dd_hard <= 1.0):
            raise ValueError("require 0 <= dd_start < dd_hard <= 1")
        if not (0.0 <= self.dd_floor <= 1.0):
            raise ValueError("dd_floor must be in [0, 1]")


# ---------------------------------------------------------------------------
# Performance Summary & Honest Verdict Helpers
# ---------------------------------------------------------------------------

def _compute_performance_summary(
    name: str,
    net_returns: np.ndarray,
    gross_returns: np.ndarray,
    turnover: np.ndarray,
    cost_drag: np.ndarray,
    funding_pnl: np.ndarray,
    periods_per_year: float,
    *,
    n_trials: int = FIRM_REGISTRY_TRIALS,
    firm_sr_sd: float = FIRM_SR_SD,
    nw_lags: int = 7,
) -> PerformanceSummary:
    r_net = np.where(np.isfinite(net_returns), net_returns, 0.0).astype(float)
    r_gross = np.where(np.isfinite(gross_returns), gross_returns, 0.0).astype(float)
    to = np.where(np.isfinite(turnover), turnover, 0.0).astype(float)
    cd = np.where(np.isfinite(cost_drag), cost_drag, 0.0).astype(float)
    fp = np.where(np.isfinite(funding_pnl), funding_pnl, 0.0).astype(float)

    n = int(len(r_net))
    if n == 0:
        return PerformanceSummary(
            name=name,
            net_sharpe=0.0,
            gross_sharpe=0.0,
            sortino=0.0,
            annual_return=0.0,
            annual_vol=0.0,
            max_drawdown=0.0,
            calmar=0.0,
            total_return=0.0,
            cumulative_simple_return=0.0,
            total_turnover=0.0,
            avg_turnover_per_bar=0.0,
            total_cost_drag=0.0,
            total_funding_pnl=0.0,
            win_rate=0.0,
            profit_factor=0.0,
            psr=0.0,
            dsr=0.0,
            nw_tstat=0.0,
            n_bars=0,
            n_active_bars=0,
        )

    p_yr = max(float(periods_per_year), 1.0)
    mu_net = float(np.mean(r_net))
    sd_net = float(np.std(r_net, ddof=1)) if n >= 2 else 0.0
    net_sr = (mu_net / sd_net) * math.sqrt(p_yr) if sd_net > 1e-15 else 0.0

    mu_gross = float(np.mean(r_gross))
    sd_gross = float(np.std(r_gross, ddof=1)) if n >= 2 else 0.0
    gross_sr = (mu_gross / sd_gross) * math.sqrt(p_yr) if sd_gross > 1e-15 else 0.0

    down = r_net[r_net < 0.0]
    down_sd = float(math.sqrt(np.mean(down * down))) if len(down) > 0 else 0.0
    sortino = (mu_net / down_sd) * math.sqrt(p_yr) if down_sd > 1e-15 else (10.0 if mu_net > 0 else 0.0)

    clipped = np.clip(r_net, -0.999999, 100.0)
    eq = np.cumprod(1.0 + clipped)
    total_ret = float(eq[-1] - 1.0)
    years = float(n) / p_yr
    ann_ret = float((max(eq[-1], 1e-12) ** (1.0 / max(years, 1e-9))) - 1.0) if eq[-1] > 0 else -1.0
    ann_vol = sd_net * math.sqrt(p_yr)

    peak = np.maximum.accumulate(np.concatenate(([1.0], eq)))[1:]
    dd = np.where(peak > 0.0, 1.0 - eq / peak, 0.0)
    max_dd = float(np.max(dd)) if len(dd) else 0.0
    calmar = ann_ret / max_dd if max_dd > 1e-9 else (10.0 if ann_ret > 0 else 0.0)

    active_mask = np.abs(r_net) > 1e-12
    n_active = int(np.sum(active_mask))
    if n_active > 0:
        act = r_net[active_mask]
        win_rate = float(np.mean(act > 0.0))
        gains = float(np.sum(act[act > 0.0]))
        losses = float(-np.sum(act[act < 0.0]))
        profit_factor = (gains / losses) if losses > 1e-15 else (10.0 if gains > 0.0 else 0.0)
    else:
        win_rate = 0.0
        profit_factor = 0.0

    psr = _probabilistic_sharpe(r_net, sr_benchmark=0.0)
    dsr = _deflated_sharpe(r_net, periods_per_year=p_yr, n_trials=n_trials, firm_sr_sd_ann=firm_sr_sd)
    nw_t = _newey_west_tstat(r_net, lags=nw_lags)

    return PerformanceSummary(
        name=str(name),
        net_sharpe=_clean_float(net_sr),
        gross_sharpe=_clean_float(gross_sr),
        sortino=_clean_float(sortino),
        annual_return=_clean_float(ann_ret),
        annual_vol=_clean_float(ann_vol),
        max_drawdown=_clean_float(max_dd),
        calmar=_clean_float(calmar),
        total_return=_clean_float(total_ret),
        cumulative_simple_return=_clean_float(float(np.sum(r_net))),
        total_turnover=_clean_float(float(np.sum(to))),
        avg_turnover_per_bar=_clean_float(float(np.mean(to))),
        total_cost_drag=_clean_float(float(np.sum(cd))),
        total_funding_pnl=_clean_float(float(np.sum(fp))),
        win_rate=_clean_float(win_rate),
        profit_factor=_clean_float(profit_factor),
        psr=_clean_float(psr),
        dsr=_clean_float(dsr),
        nw_tstat=_clean_float(nw_t),
        n_bars=n,
        n_active_bars=n_active,
    )


def _evaluate_upgrade_verdict(
    baseline: PerformanceSummary,
    upgraded: PerformanceSummary,
    cumulative_pnl_uplift: float,
    *,
    min_sharpe_uplift: float = 0.05,
    max_dd_worsening_tol: float = 0.02,
    gross_uplift: Optional[float] = None,
) -> Tuple[str, Tuple[str, ...]]:
    """Honest, pre-registered KEEP_UPGRADE vs REJECT_NO_EDGE decision gate."""
    reasons: List[str] = []
    sharpe_delta = upgraded.net_sharpe - baseline.net_sharpe
    dd_delta = upgraded.max_drawdown - baseline.max_drawdown

    if sharpe_delta < float(min_sharpe_uplift):
        reasons.append("insufficient_sharpe_uplift")
    if upgraded.net_sharpe <= 0.0:
        reasons.append("non_positive_upgraded_sharpe")
    if cumulative_pnl_uplift <= 0.0:
        reasons.append("negative_net_pnl_uplift")
        if gross_uplift is not None and gross_uplift > 0.0:
            reasons.append("cost_erased_edge")
    if dd_delta > float(max_dd_worsening_tol):
        reasons.append("drawdown_degradation")

    if not reasons:
        return VERDICT_KEEP, ("passed_all_net_upgrade_gates",)
    return VERDICT_REJECT, tuple(reasons)


def _build_comparison_report(
    *,
    combo_id: str,
    baseline_name: str,
    upgraded_name: str,
    index: pd.Index,
    columns: Sequence[str],
    base_net: np.ndarray,
    base_gross: np.ndarray,
    base_to: np.ndarray,
    base_cost: np.ndarray,
    base_fund: np.ndarray,
    base_weights: np.ndarray,
    upg_net: np.ndarray,
    upg_gross: np.ndarray,
    upg_to: np.ndarray,
    upg_cost: np.ndarray,
    upg_fund: np.ndarray,
    upg_weights: np.ndarray,
    lever_series: Mapping[str, np.ndarray],
    diagnostics: Mapping[str, Any],
    periods_per_year: float,
    min_sharpe_uplift: float,
    max_dd_worsening_tol: float,
    n_trials: int,
    firm_sr_sd: float,
) -> UpgradeComparisonReport:
    base_summary = _compute_performance_summary(
        baseline_name, base_net, base_gross, base_to, base_cost, base_fund,
        periods_per_year, n_trials=n_trials, firm_sr_sd=firm_sr_sd,
    )
    upg_summary = _compute_performance_summary(
        upgraded_name, upg_net, upg_gross, upg_to, upg_cost, upg_fund,
        periods_per_year, n_trials=n_trials, firm_sr_sd=firm_sr_sd,
    )
    cum_uplift = float(np.sum(upg_net - base_net))
    gross_uplift = float(np.sum(upg_gross - base_gross))

    verdict, reasons = _evaluate_upgrade_verdict(
        base_summary,
        upg_summary,
        cum_uplift,
        min_sharpe_uplift=min_sharpe_uplift,
        max_dd_worsening_tol=max_dd_worsening_tol,
        gross_uplift=gross_uplift,
    )

    n = max(len(index), 1)
    ann_factor_bps = (float(periods_per_year) / float(n)) * 1e4
    lever_attr = {k: _clean_float(float(np.sum(v))) for k, v in lever_series.items()}
    lever_ann_bps = {k: _clean_float(float(np.sum(v)) * ann_factor_bps) for k, v in lever_series.items()}

    to_red_pct = (
        100.0 * (1.0 - upg_summary.total_turnover / base_summary.total_turnover)
        if base_summary.total_turnover > _EPS
        else 0.0
    )
    fee_savings = base_summary.total_cost_drag - upg_summary.total_cost_drag

    lever_df = pd.DataFrame(
        {k: np.asarray(v, dtype=float) for k, v in lever_series.items()},
        index=index,
    )
    return UpgradeComparisonReport(
        combo_id=combo_id,
        baseline_name=baseline_name,
        upgraded_name=upgraded_name,
        verdict=verdict,
        verdict_reasons=reasons,
        baseline_metrics=base_summary,
        upgraded_metrics=upg_summary,
        sharpe_delta=_clean_float(upg_summary.net_sharpe - base_summary.net_sharpe),
        total_return_delta=_clean_float(upg_summary.total_return - base_summary.total_return),
        cumulative_pnl_uplift=_clean_float(cum_uplift),
        annual_return_delta=_clean_float(upg_summary.annual_return - base_summary.annual_return),
        max_dd_delta=_clean_float(upg_summary.max_drawdown - base_summary.max_drawdown),
        turnover_reduction_pct=_clean_float(to_red_pct),
        fee_savings=_clean_float(fee_savings),
        lever_attribution=lever_attr,
        lever_annualized_bps=lever_ann_bps,
        diagnostics=dict(diagnostics),
        baseline_returns=pd.Series(base_net, index=index, name=baseline_name, dtype=float),
        upgraded_returns=pd.Series(upg_net, index=index, name=upgraded_name, dtype=float),
        baseline_weights=pd.DataFrame(base_weights, index=index, columns=list(columns), dtype=float),
        upgraded_weights=pd.DataFrame(upg_weights, index=index, columns=list(columns), dtype=float),
        lever_pnl_frame=lever_df,
        advisory_only=True,
    )


def _align_optional_frame(
    frame: Optional[pd.DataFrame],
    index: pd.Index,
    columns: Sequence[str],
    fill_value: float = 0.0,
) -> np.ndarray:
    if frame is None:
        return np.full((len(index), len(columns)), float(fill_value), dtype=float)
    aligned = frame.reindex(index=index, columns=list(columns))
    arr = aligned.to_numpy(dtype=float, copy=True)
    return np.where(np.isfinite(arr), arr, float(fill_value))


def _causal_returns_from_prices(prices_arr: np.ndarray) -> np.ndarray:
    t_len, n_assets = prices_arr.shape
    rets = np.zeros((t_len, n_assets), dtype=float)
    if t_len < 2:
        return rets
    prev = prices_arr[:-1]
    curr = prices_arr[1:]
    ok = np.isfinite(prev) & np.isfinite(curr) & (prev > 0.0) & (curr > 0.0)
    raw = np.zeros_like(curr)
    raw[ok] = curr[ok] / prev[ok] - 1.0
    rets[1:] = np.clip(raw, -0.95, 10.0)
    return rets


# ---------------------------------------------------------------------------
# COMBO 1 — hl_core_v2_turbo
# ---------------------------------------------------------------------------

def _simulate_carry_stage(
    rets: np.ndarray,
    fund: np.ndarray,
    target_w: np.ndarray,
    hype_notional: np.ndarray,
    hype_fund: np.ndarray,
    unit_cost_mat: np.ndarray,
    *,
    hype_margin_borrow_per_bar: float,
    hype_entry_cost_rate: float,
    collateral_yield_per_bar: Optional[np.ndarray] = None,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Simulate lagged execution (`held[t] = target[t-1]`) for one stage of Combo 1."""
    t_len, n_assets = target_w.shape
    held = np.zeros((t_len, n_assets), dtype=float)
    if t_len >= 2:
        held[1:] = target_w[:-1]
    prev_held = np.zeros_like(held)
    if t_len >= 2:
        prev_held[1:] = held[:-1]
    dw = held - prev_held
    to_perp = np.sum(np.abs(dw), axis=1)

    hype_held = np.zeros(t_len, dtype=float)
    if t_len >= 2:
        hype_held[1:] = hype_notional[:-1]
    hype_prev = np.zeros(t_len, dtype=float)
    if t_len >= 2:
        hype_prev[1:] = hype_held[:-1]
    hype_dw = np.abs(hype_held - hype_prev)

    # Funding sign: positive rate -> long pays, short receives (-w * fund)
    # HYPE sleeve is long spot + short perp -> receives +hype_held * hype_fund
    perp_price_pnl = np.sum(held * rets, axis=1)
    perp_fund_pnl = np.sum(-held * fund, axis=1)
    hype_fund_pnl = hype_held * hype_fund
    hype_borrow_drag = hype_held * hype_margin_borrow_per_bar
    total_fund_pnl = perp_fund_pnl + hype_fund_pnl

    perp_cost = np.sum(np.abs(dw) * unit_cost_mat, axis=1)
    hype_cost = hype_dw * hype_entry_cost_rate + hype_borrow_drag
    total_cost = perp_cost + hype_cost

    col_y = collateral_yield_per_bar if collateral_yield_per_bar is not None else np.zeros(t_len, dtype=float)
    gross = perp_price_pnl + total_fund_pnl + col_y
    net = gross - total_cost
    total_to = to_perp + hype_dw
    return net, gross, total_to, total_cost, total_fund_pnl


def evaluate_carry_v2_upgrade_causal(
    prices: pd.DataFrame,
    funding_rates: pd.DataFrame,
    *,
    signal_funding: Optional[pd.DataFrame] = None,
    hype_funding: Optional[pd.Series] = None,
    liquidation_magnet: Optional[pd.DataFrame] = None,
    spread_bp: Optional[pd.DataFrame] = None,
    toxicity: Optional[pd.DataFrame] = None,
    config: Optional[Union[CarryV2Config, Mapping[str, Any]]] = None,
) -> UpgradeComparisonReport:
    """Combo 1: Strictly causal A/B evaluation of `hl_core_baseline` vs `hl_core_v2_turbo`.

    Preserves the untouched `hl_core` (`binance_carry + hype_carry`) baseline and decomposes
    exact additive incremental PnL across all 4 orthogonal causal levers:
      - `collateral_yield_uplift`
      - `squeeze_veto_uplift`
      - `turnover_smoothing_uplift`
      - `maker_execution_uplift`
    """
    if not isinstance(prices, pd.DataFrame) or prices.empty:
        raise ValueError("prices must be a non-empty DataFrame")
    if not isinstance(funding_rates, pd.DataFrame) or funding_rates.empty:
        raise ValueError("funding_rates must be a non-empty DataFrame")

    cfg = config if isinstance(config, CarryV2Config) else CarryV2Config(**dict(config or {}))
    index = prices.index
    columns = list(prices.columns)
    t_len, n_assets = len(index), len(columns)
    p_yr = _infer_periods_per_year(index, cfg.periods_per_year, default=365.0)

    px = prices.to_numpy(dtype=float, copy=True)
    rets = _causal_returns_from_prices(px)
    fund = _align_optional_frame(funding_rates, index, columns, fill_value=0.0)
    sig_fund = (
        fund.copy()
        if signal_funding is None
        else _align_optional_frame(signal_funding, index, columns, fill_value=0.0)
    )
    liq_in = (
        None
        if liquidation_magnet is None
        else _align_optional_frame(liquidation_magnet, index, columns, fill_value=0.0)
    )
    hs_mat = (
        np.full((t_len, n_assets), float(cfg.half_spread_bp), dtype=float)
        if spread_bp is None
        else np.maximum(0.0, _align_optional_frame(spread_bp, index, columns, fill_value=cfg.half_spread_bp))
    )
    tox_in = (
        None
        if toxicity is None
        else np.clip(_align_optional_frame(toxicity, index, columns, fill_value=0.0), 0.0, 1.0)
    )

    if hype_funding is not None:
        hype_f = np.where(
            np.isfinite(hype_funding.reindex(index).to_numpy(dtype=float)),
            hype_funding.reindex(index).to_numpy(dtype=float),
            0.0,
        )
        has_hype = cfg.hype_sleeve_share > 0.0
    elif "HYPE" in columns and cfg.hype_sleeve_share > 0.0:
        hype_f = fund[:, columns.index("HYPE")].copy()
        has_hype = True
    else:
        hype_f = np.zeros(t_len, dtype=float)
        has_hype = False

    base_hype_notional = (cfg.hype_sleeve_share / cfg.hype_capital_mult) if has_hype else 0.0
    hype_w_s0 = np.full(t_len, base_hype_notional, dtype=float)
    hype_w_s1 = np.full(t_len, base_hype_notional, dtype=float)

    w_s0 = np.zeros((t_len, n_assets), dtype=float)
    w_s1 = np.zeros((t_len, n_assets), dtype=float)
    w_s2 = np.zeros((t_len, n_assets), dtype=float)
    squeeze_flags = np.zeros((t_len, n_assets), dtype=bool)
    tox_causal = np.zeros((t_len, n_assets), dtype=float)

    n_side = max(1, int(math.floor(n_assets * cfg.top_bottom_quantile)))
    side_target = 0.5 * cfg.carry_sleeve_gross

    for t in range(t_len):
        # Strictly causal trailing volatility over [t - vol_window + 1 .. t]
        lo_v = max(0, t - cfg.vol_window + 1)
        win_r = rets[lo_v : t + 1]
        if len(win_r) >= 2:
            vol_t = np.std(win_r, axis=0, ddof=1)
        else:
            vol_t = np.full(n_assets, 0.02, dtype=float)
        vol_t = np.where(np.isfinite(vol_t) & (vol_t > 1e-6), vol_t, 0.02)

        # Strictly causal funding signal with optional lag
        t_sig = t - cfg.signal_lag_bars
        if t_sig >= 0:
            lo_f = max(0, t_sig - cfg.funding_window + 1)
            mean_sig_f = np.mean(sig_fund[lo_f : t_sig + 1], axis=0)
        else:
            mean_sig_f = np.zeros(n_assets, dtype=float)

        # Causal toxicity at bar t (for execution of target[t] on bar t+1)
        if tox_in is not None:
            tox_causal[t] = tox_in[t]
        else:
            tox_causal[t] = np.clip(np.abs(rets[t]) / (2.5 * vol_t + 1e-6), 0.0, 1.0)

        # Stage 0: Untouched hl_core baseline weights
        if t >= max(2, cfg.signal_lag_bars + 1) and n_assets >= 2:
            # Deterministic tie-break by column index
            order = np.argsort(mean_sig_f, kind="mergesort")
            long_idx = order[:n_side]
            short_idx = order[n_assets - n_side :]
            # Prevent overlap when n_assets is tiny
            short_idx = np.array([i for i in short_idx if i not in set(long_idx)], dtype=int)
            raw = np.zeros(n_assets, dtype=float)
            if len(long_idx) > 0:
                inv_l = 1.0 / vol_t[long_idx]
                raw[long_idx] = side_target * (inv_l / float(np.sum(inv_l)))
            if len(short_idx) > 0:
                inv_s = 1.0 / vol_t[short_idx]
                raw[short_idx] = -side_target * (inv_s / float(np.sum(inv_s)))
            w_s0[t] = _project_pilot_caps(raw, cfg.max_coin, cfg.max_gross, cfg.max_net)

        # Stage 1: Causal Squeeze-Magnet Veto on short positions
        w1 = w_s0[t].copy()
        lo_m = max(0, t - 2)
        mom_3 = np.sum(rets[lo_m : t + 1], axis=0)
        mom_z = mom_3 / (vol_t * math.sqrt(max(1, t - lo_m + 1)) + 1e-6)
        lo_hf = max(0, t - cfg.funding_window + 1)
        mean_hl_f = np.mean(fund[lo_hf : t + 1], axis=0)

        for i in range(n_assets):
            if w1[i] < -_EPS:
                if liq_in is not None:
                    liq_val = max(0.0, float(liq_in[t, i]))
                else:
                    # Causal proxy: upward breakout + positive funding crowding
                    crowd = 1.0 if mean_hl_f[i] > 0.0 else 0.0
                    liq_val = max(0.0, float(mom_z[i]) - 1.2) * crowd
                sq_score = (
                    cfg.squeeze_liq_weight * liq_val
                    + cfg.squeeze_mom_weight * max(0.0, float(mom_z[i]) - 1.0) * (1.0 if mean_hl_f[i] > 0.0 else 0.0)
                )
                if sq_score >= cfg.squeeze_threshold:
                    span = max(cfg.squeeze_full_veto - cfg.squeeze_threshold, 1e-9)
                    gamma = max(cfg.squeeze_min_mult, min(1.0, 1.0 - (sq_score - cfg.squeeze_threshold) / span))
                    w1[i] *= gamma
                    squeeze_flags[t, i] = True
        w_s1[t] = _project_pilot_caps(w1, cfg.max_coin, cfg.max_gross, cfg.max_net)

        if has_hype:
            hype_trail_ann = float(np.mean(hype_f[lo_hf : t + 1])) * p_yr
            if hype_trail_ann < -cfg.hype_neg_funding_veto_apr:
                hype_w_s1[t] = 0.0

        # Stage 2: L1 / Dynamic Turnover Smoothing (NEVER delays squeeze vetoes or cap cuts)
        if t == 0:
            w_s2[t] = w_s1[t].copy()
        else:
            prev = w_s2[t - 1]
            nxt = np.empty(n_assets, dtype=float)
            for i in range(n_assets):
                tgt = float(w_s1[t, i])
                prv = float(prev[i])
                urgent_cut = squeeze_flags[t, i] and (abs(tgt) < abs(prv))
                if urgent_cut or abs(prv) > cfg.max_coin + _EPS:
                    nxt[i] = tgt
                else:
                    w_gp = (1.0 - cfg.gp_alpha) * prv + cfg.gp_alpha * tgt
                    if abs(tgt) <= _EPS and abs(w_gp) <= cfg.no_trade_band:
                        nxt[i] = 0.0
                    elif abs(w_gp - prv) <= cfg.no_trade_band:
                        nxt[i] = prv
                    else:
                        nxt[i] = w_gp
            w_s2[t] = _project_pilot_caps(nxt, cfg.max_coin, cfg.max_gross, cfg.max_net)

    # Cost matrices aligned to execution bar t (using decision bar t-1 parameters -> strictly causal!)
    taker_cost_mat = np.zeros((t_len, n_assets), dtype=float)
    maker_cost_mat = np.zeros((t_len, n_assets), dtype=float)
    maker_fill_frac_mat = np.zeros((t_len, n_assets), dtype=float)
    for t in range(1, t_len):
        hs_prev = hs_mat[t - 1]
        c_taker = (cfg.taker_fee_bp + hs_prev) * 1e-4 * cfg.cost_mult
        taker_cost_mat[t] = c_taker
        for i in range(n_assets):
            tox = float(tox_causal[t - 1, i])
            urg = bool(squeeze_flags[t - 1, i])
            if (not urg) and (tox <= cfg.maker_toxicity_cap):
                fill_f = cfg.maker_base_fill_prob * (1.0 - 0.5 * tox / max(cfg.maker_toxicity_cap, 1e-9))
                fill_f = max(0.0, min(1.0, fill_f))
                c_mk = (
                    cfg.maker_fee_bp * cfg.cost_mult
                    + cfg.maker_adverse_scale_bp * tox
                    - cfg.maker_spread_capture_frac * float(hs_prev[i])
                ) * 1e-4
                maker_cost_mat[t, i] = fill_f * c_mk + (1.0 - fill_f) * float(c_taker[i])
                maker_fill_frac_mat[t, i] = fill_f
            else:
                maker_cost_mat[t, i] = float(c_taker[i])
                maker_fill_frac_mat[t, i] = 0.0

    hype_borrow_bar = cfg.hype_margin_borrow_apr / p_yr
    hype_entry_cost = (HL_SPOT_TAKER_BP + cfg.taker_fee_bp + 2.0 * cfg.half_spread_bp) * 1e-4 * cfg.cost_mult

    # Stage 4: Collateral yield on idle margin buffer of Stage 3 held positions
    held_s3 = np.zeros_like(w_s2)
    hype_held_s3 = np.zeros(t_len, dtype=float)
    if t_len >= 2:
        held_s3[1:] = w_s2[:-1]
        hype_held_s3[1:] = hype_w_s1[:-1]
    margin_used = np.minimum(
        1.0,
        np.sum(np.abs(held_s3), axis=1) * cfg.perp_margin_req + hype_held_s3 * cfg.hype_margin_req,
    )
    idle_buf = np.maximum(0.0, 1.0 - margin_used)
    net_tbill_apr = cfg.tbill_yield_apr * (1.0 - cfg.collateral_haircut) - cfg.collateral_fee_apr
    col_yield_bar = np.zeros(t_len, dtype=float)
    if t_len >= 2:
        col_yield_bar[1:] = idle_buf[1:] * (net_tbill_apr / p_yr)

    # Simulate exact telescoping chain S0 -> S1 -> S2 -> S3 -> S4
    r0_net, r0_gross, to0, c0, f0 = _simulate_carry_stage(
        rets, fund, w_s0, hype_w_s0, hype_f, taker_cost_mat,
        hype_margin_borrow_per_bar=hype_borrow_bar, hype_entry_cost_rate=hype_entry_cost,
    )
    r1_net, _, _, _, _ = _simulate_carry_stage(
        rets, fund, w_s1, hype_w_s1, hype_f, taker_cost_mat,
        hype_margin_borrow_per_bar=hype_borrow_bar, hype_entry_cost_rate=hype_entry_cost,
    )
    r2_net, _, _, _, _ = _simulate_carry_stage(
        rets, fund, w_s2, hype_w_s1, hype_f, taker_cost_mat,
        hype_margin_borrow_per_bar=hype_borrow_bar, hype_entry_cost_rate=hype_entry_cost,
    )
    r3_net, _, _, _, _ = _simulate_carry_stage(
        rets, fund, w_s2, hype_w_s1, hype_f, maker_cost_mat,
        hype_margin_borrow_per_bar=hype_borrow_bar, hype_entry_cost_rate=hype_entry_cost,
    )
    r4_net, r4_gross, to4, c4, f4 = _simulate_carry_stage(
        rets, fund, w_s2, hype_w_s1, hype_f, maker_cost_mat,
        hype_margin_borrow_per_bar=hype_borrow_bar, hype_entry_cost_rate=hype_entry_cost,
        collateral_yield_per_bar=col_yield_bar,
    )

    lever_series = {
        "collateral_yield_uplift": r4_net - r3_net,
        "squeeze_veto_uplift": r1_net - r0_net,
        "turnover_smoothing_uplift": r2_net - r1_net,
        "maker_execution_uplift": r3_net - r2_net,
    }
    diagnostics = {
        "squeeze_veto_coin_bars": int(np.sum(squeeze_flags)),
        "avg_idle_margin_buffer": _clean_float(float(np.mean(idle_buf[1:])) if t_len > 1 else 0.0),
        "net_tbill_apr": _clean_float(net_tbill_apr),
        "avg_maker_fill_fraction": _clean_float(float(np.mean(maker_fill_frac_mat[1:])) if t_len > 1 else 0.0),
        "max_coin_weight": _clean_float(float(np.max(np.abs(w_s2))) if w_s2.size else 0.0),
        "max_gross_leverage": _clean_float(float(np.max(np.sum(np.abs(w_s2), axis=1))) if t_len else 0.0),
        "hype_carry_active": bool(has_hype),
    }
    return _build_comparison_report(
        combo_id="hl_core_v2_turbo",
        baseline_name="hl_core_baseline",
        upgraded_name="hl_core_v2_turbo",
        index=index,
        columns=columns,
        base_net=r0_net,
        base_gross=r0_gross,
        base_to=to0,
        base_cost=c0,
        base_fund=f0,
        base_weights=w_s0,
        upg_net=r4_net,
        upg_gross=r4_gross,
        upg_to=to4,
        upg_cost=c4,
        upg_fund=f4,
        upg_weights=w_s2,
        lever_series=lever_series,
        diagnostics=diagnostics,
        periods_per_year=p_yr,
        min_sharpe_uplift=cfg.min_sharpe_uplift,
        max_dd_worsening_tol=cfg.max_dd_worsening_tol,
        n_trials=cfg.n_trials,
        firm_sr_sd=cfg.firm_sr_sd,
    )


# ---------------------------------------------------------------------------
# COMBO 2 — weekend_fade_v2_meta
# ---------------------------------------------------------------------------

def _fit_l2_logistic_irls(
    x_train: np.ndarray,
    y_train: np.ndarray,
    l2_reg: float = 2.0,
    max_iter: int = 25,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Deterministic pure-NumPy L2-regularized logistic regression via damped Newton-Raphson (IRLS)."""
    n_obs, n_feat = x_train.shape
    mu = np.mean(x_train, axis=0)
    sd = np.std(x_train, axis=0, ddof=1) if n_obs >= 2 else np.ones(n_feat, dtype=float)
    sd = np.where(np.isfinite(sd) & (sd > 1e-8), sd, 1.0)
    z = np.clip((x_train - mu[None, :]) / sd[None, :], -5.0, 5.0)

    # Augment with intercept column at position 0 (unpenalized)
    x_aug = np.concatenate([np.ones((n_obs, 1), dtype=float), z], axis=1)
    y = np.asarray(y_train, dtype=float)
    p_bar = min(max(float(np.mean(y)), 0.05), 0.95)
    beta = np.zeros(n_feat + 1, dtype=float)
    beta[0] = math.log(p_bar / (1.0 - p_bar))

    reg_vec = np.full(n_feat + 1, float(l2_reg), dtype=float)
    reg_vec[0] = 1e-6  # tiny numerical stabilizer on intercept

    for _ in range(max_iter):
        eta = np.clip(x_aug @ beta, -25.0, 25.0)
        p = 1.0 / (1.0 + np.exp(-eta))
        w = np.maximum(p * (1.0 - p), 1e-6)
        grad = x_aug.T @ (y - p) - reg_vec * beta
        hess = (x_aug.T * w[None, :]) @ x_aug + np.diag(reg_vec)
        try:
            step = np.linalg.solve(hess, grad)
        except np.linalg.LinAlgError:
            step = np.linalg.lstsq(hess, grad, rcond=None)[0]
        if not np.all(np.isfinite(step)):
            break
        beta = beta + np.clip(step, -2.5, 2.5)
        if float(np.max(np.abs(step))) < 1e-7:
            break
    return beta, mu, sd


def _predict_l2_logistic(
    x_row: np.ndarray,
    beta: np.ndarray,
    mu: np.ndarray,
    sd: np.ndarray,
) -> float:
    z = np.clip((x_row - mu) / sd, -5.0, 5.0)
    eta = float(beta[0] + np.dot(beta[1:], z))
    eta = max(-25.0, min(25.0, eta))
    return float(1.0 / (1.0 + math.exp(-eta)))


def _infer_bar_duration_causal(index: pd.DatetimeIndex) -> pd.Timedelta:
    """Strictly causal candle duration inferred from the first positive timestamp spacing."""
    if len(index) >= 2:
        diffs = index[1:] - index[:-1]
        pos = diffs[diffs > pd.Timedelta(0)]
        if len(pos) > 0:
            return pd.Timedelta(pos[0])
    return pd.Timedelta(hours=4)


def extract_weekend_fade_events_causal(
    ohlcv_by_symbol: Mapping[str, pd.DataFrame],
    *,
    funding_by_symbol: Optional[Mapping[str, pd.Series]] = None,
    vol_window_bars: int = 30,
    bar_duration: Optional[pd.Timedelta] = None,
    timestamp_label: str = "open",
) -> pd.DataFrame:
    """Extract exact HIP-3 weekend fade events (`Sat 00:00 -> Sun 20:00 -> Mon 04:00 UTC`).

    Pure causal event extractor for 4h or 1h naive UTC OHLCV candles (`close`, `volume`).
    Follows `docs/GROUND_TRUTH.md` §2 open-labelled candle conventions by default
    (`timestamp_label="open"`): a bar labelled by its open time `bar_ts` closes and
    becomes observable at `bar_end = bar_ts + bar_duration`. At Sunday `20:00 UTC`
    entry, ONLY bars already closed (`bar_end <= entry_time`) are read for the weekend
    move, volatility regime, and trailing 24 elapsed hours of `daily_volume_usd`.
    """
    label_mode = str(timestamp_label).strip().lower()
    if label_mode not in ("open", "close"):
        raise ValueError(f"timestamp_label must be 'open' or 'close', got {timestamp_label!r}")

    rows: List[Dict[str, Any]] = []
    fund_map = funding_by_symbol or {}
    for sym in sorted(ohlcv_by_symbol.keys()):
        df = ohlcv_by_symbol[sym].sort_index()
        if df.empty or not isinstance(df.index, pd.DatetimeIndex):
            continue
        df = df[~df.index.duplicated(keep="last")]
        close_col = "close" if "close" in df.columns else "c"
        vol_col = "volume" if "volume" in df.columns else ("v" if "v" in df.columns else None)
        bar_td = (
            pd.Timedelta(bar_duration)
            if bar_duration is not None
            else _infer_bar_duration_causal(df.index)
        )
        if bar_td <= pd.Timedelta(0):
            raise ValueError(f"bar_duration must be strictly positive, got {bar_td!r}")

        # Translate candle open labels to close/availability timestamps per GROUND_TRUTH.md §2
        avail_index = df.index + bar_td if label_mode == "open" else df.index
        closes_arr = df[close_col].astype(float).to_numpy(copy=True)
        closes = pd.Series(closes_arr, index=avail_index)
        rets = closes.pct_change().fillna(0.0)
        usd_vols = (
            pd.Series(
                (df[vol_col].astype(float).to_numpy(copy=True) * closes_arr),
                index=avail_index,
            )
            if vol_col is not None
            else None
        )

        # Identify Sunday 20:00 UTC entry instants where the closing bar has just finished
        sun_mask = (
            (avail_index.dayofweek == 6)
            & (avail_index.hour == 20)
            & (avail_index.minute == 0)
            & (avail_index.second == 0)
        )
        for entry_ts in avail_index[sun_mask]:
            sat_ts = entry_ts - pd.Timedelta(hours=44)   # Saturday 00:00 UTC close availability
            exit_ts = entry_ts + pd.Timedelta(hours=8)   # Monday 04:00 UTC close availability
            if sat_ts not in closes.index or exit_ts not in closes.index:
                continue
            p_sat = float(closes.loc[sat_ts])
            p_entry = float(closes.loc[entry_ts])
            p_exit = float(closes.loc[exit_ts])
            if not (p_sat > 0 and p_entry > 0 and p_exit > 0):
                continue
            wk_move = p_entry / p_sat - 1.0
            fade_ret = p_exit / p_entry - 1.0
            hist_rets = rets.loc[:entry_ts].tail(vol_window_bars)
            rv = float(hist_rets.std(ddof=1)) if len(hist_rets) >= 3 else 0.015
            rv = rv if (math.isfinite(rv) and rv > 1e-5) else 0.015
            hist_long = rets.loc[:entry_ts].tail(vol_window_bars * 4)
            rv_long = float(hist_long.std(ddof=1)) if len(hist_long) >= 5 else rv
            vol_z = (rv - rv_long) / max(0.35 * rv_long, 1e-5)
            if usd_vols is not None:
                vol_window_start = entry_ts - pd.Timedelta(hours=24)
                hist_v = usd_vols.loc[(usd_vols.index > vol_window_start) & (usd_vols.index <= entry_ts)]
                day_vol = float(hist_v.sum())
            else:
                day_vol = 2_000_000.0
            f_8h = 0.0
            if sym in fund_map:
                fs = fund_map[sym]
                f_slice = fs.loc[(fs.index > entry_ts) & (fs.index <= exit_ts)]
                if len(f_slice):
                    f_8h = float(f_slice.sum())
            rows.append(
                {
                    "weekend_id": entry_ts.strftime("%Y-%m-%d"),
                    "entry_time": entry_ts,
                    "exit_time": exit_ts,
                    "symbol": str(sym),
                    "weekend_move": wk_move,
                    "fade_return": fade_ret,
                    "realized_vol": rv,
                    "daily_volume_usd": day_vol,
                    "liquidity_depth_usd": max(1.0, 0.10 * day_vol),
                    "vol_regime_z": vol_z,
                    "funding_8h": f_8h,
                    "is_growth_mode": False,
                }
            )
    if not rows:
        return pd.DataFrame(
            columns=[
                "weekend_id", "entry_time", "exit_time", "symbol",
                "weekend_move", "fade_return", "realized_vol",
                "daily_volume_usd", "liquidity_depth_usd", "vol_regime_z",
                "funding_8h", "is_growth_mode",
            ]
        )
    return pd.DataFrame(rows).sort_values(["entry_time", "symbol"]).reset_index(drop=True)


def evaluate_weekend_fade_v2_causal(
    events: pd.DataFrame,
    *,
    config: Optional[Union[WeekendFadeV2Config, Mapping[str, Any]]] = None,
) -> UpgradeComparisonReport:
    """Combo 2: Strictly causal head-to-head `weekend_fade_baseline` vs `weekend_fade_v2_meta`.

    Preserves the exact HIP-3 weekend fade trigger (`Sat 00:00 -> Sun 20:00 UTC` move >= 1%,
    exit `Mon 04:00 UTC`, daily volume >= $1M) and adds strictly purged expanding-window
    regularized logistic meta-labeling bet-sizing (`meta_size in [0, 1]`).
    """
    if not isinstance(events, pd.DataFrame) or events.empty:
        raise ValueError("events must be a non-empty DataFrame")

    required = {"symbol", "weekend_move", "fade_return", "realized_vol", "daily_volume_usd"}
    missing = required - set(events.columns)
    if missing:
        raise ValueError(f"events missing required columns: {sorted(missing)}")

    cfg = config if isinstance(config, WeekendFadeV2Config) else WeekendFadeV2Config(**dict(config or {}))
    df = events.copy()

    # Resolve entry/exit timestamps deterministically
    if "entry_time" in df.columns:
        df["_entry_ts"] = pd.to_datetime(df["entry_time"])
    elif "weekend_id" in df.columns:
        df["_entry_ts"] = pd.to_datetime(df["weekend_id"])
    else:
        raise ValueError("events must include 'entry_time' or 'weekend_id'")

    if "exit_time" in df.columns:
        df["_exit_ts"] = pd.to_datetime(df["exit_time"])
    else:
        df["_exit_ts"] = df["_entry_ts"] + pd.Timedelta(hours=8)

    if "weekend_id" not in df.columns:
        df["weekend_id"] = df["_entry_ts"].dt.strftime("%Y-%m-%d")

    df["_depth"] = (
        df["liquidity_depth_usd"].astype(float)
        if "liquidity_depth_usd" in df.columns
        else np.maximum(1.0, 0.10 * df["daily_volume_usd"].astype(float))
    )
    df["_vol_z"] = df["vol_regime_z"].astype(float) if "vol_regime_z" in df.columns else 0.0
    df["_fund8"] = df["funding_8h"].astype(float) if "funding_8h" in df.columns else 0.0
    df["_growth"] = df["is_growth_mode"].astype(bool) if "is_growth_mode" in df.columns else False

    df = df.sort_values(["_entry_ts", "symbol"], kind="mergesort").reset_index(drop=True)
    unique_entries = sorted(df["_entry_ts"].unique())
    symbols = sorted(df["symbol"].astype(str).unique())
    sym_to_idx = {s: j for j, s in enumerate(symbols)}

    k_len = len(unique_entries)
    n_syms = len(symbols)
    wk_index = pd.DatetimeIndex(unique_entries, name="entry_time")

    w_s0 = np.zeros((k_len, n_syms), dtype=float)
    w_s1 = np.zeros((k_len, n_syms), dtype=float)
    w_s2 = np.zeros((k_len, n_syms), dtype=float)

    r0_net = np.zeros(k_len, dtype=float)
    r0_gross = np.zeros(k_len, dtype=float)
    to0 = np.zeros(k_len, dtype=float)
    c0 = np.zeros(k_len, dtype=float)
    f0 = np.zeros(k_len, dtype=float)

    r1_net = np.zeros(k_len, dtype=float)
    r2_net = np.zeros(k_len, dtype=float)
    r2_gross = np.zeros(k_len, dtype=float)
    to2 = np.zeros(k_len, dtype=float)
    c2 = np.zeros(k_len, dtype=float)
    f2 = np.zeros(k_len, dtype=float)

    # Strictly purged expanding training store: tuples of (exit_ts, weekend_idx, feature_vec_4d, label_01)
    completed_history: List[Tuple[pd.Timestamp, int, np.ndarray, float]] = []
    embargo_td = pd.Timedelta(hours=float(cfg.embargo_hours))

    meta_sizes_all: List[float] = []
    vetoed_trades = 0
    total_triggered = 0
    full_sized_trades = 0

    for k, entry_ts in enumerate(unique_entries):
        sub = df[df["_entry_ts"] == entry_ts]
        # Filter strictly purged past completed trades
        cutoff_ts = entry_ts - embargo_td
        train_x_list: List[np.ndarray] = []
        train_y_list: List[float] = []
        for h_exit, h_k, h_x, h_y in completed_history:
            if h_k < k and h_exit <= cutoff_ts:
                train_x_list.append(h_x)
                train_y_list.append(h_y)

        model_ready = len(train_y_list) >= cfg.min_train_events
        beta_hat: Optional[np.ndarray] = None
        mu_hat: Optional[np.ndarray] = None
        sd_hat: Optional[np.ndarray] = None
        prior_p = 0.55
        n_tr = len(train_y_list)
        if n_tr > 0:
            y_arr = np.asarray(train_y_list, dtype=float)
            prior_p = float((np.sum(y_arr) + 0.5 * cfg.prior_strength) / (n_tr + cfg.prior_strength))
            if model_ready and 0.0 < float(np.mean(y_arr)) < 1.0:
                x_tr = np.vstack(train_x_list)
                beta_hat, mu_hat, sd_hat = _fit_l2_logistic_irls(x_tr, y_arr, l2_reg=cfg.l2_reg)

        # Triggered symbols on weekend k
        trig_rows: List[Tuple[int, float, float, float, float, float, float, np.ndarray, pd.Timestamp]] = []
        for _, row in sub.iterrows():
            wk_mv = float(row["weekend_move"])
            day_v = float(row["daily_volume_usd"])
            rv = float(row["realized_vol"])
            if not (math.isfinite(wk_mv) and math.isfinite(day_v) and math.isfinite(rv)):
                continue
            if abs(wk_mv) < cfg.move_threshold or day_v < cfg.min_volume_usd:
                continue
            side = -1.0 if wk_mv > 0.0 else 1.0
            rv_eff = max(rv, 1e-4)
            depth = max(float(row["_depth"]), 1.0)
            vol_z = _clean_float(row["_vol_z"], 0.0)
            fade_ret = _clean_float(row["fade_return"], 0.0)
            fund8 = _clean_float(row["_fund8"], 0.0)
            taker_bp = cfg.builder_growth_taker_bp if bool(row["_growth"]) else cfg.builder_standard_taker_bp
            rt_cost = 2.0 * (taker_bp + cfg.weekend_slip_bp) * 1e-4 * cfg.cost_mult

            z_move = abs(wk_mv) / rv_eff
            thinness = -math.log(depth / max(cfg.ref_depth_usd, 1.0))
            shock_inter = abs(wk_mv) * max(0.0, vol_z)
            feat = np.array([z_move, thinness, vol_z, shock_inter], dtype=float)
            j = sym_to_idx[str(row["symbol"])]
            trig_rows.append((j, side, rv_eff, vol_z, fade_ret, fund8, rt_cost, feat, pd.Timestamp(row["_exit_ts"])))

        if not trig_rows:
            continue

        total_triggered += len(trig_rows)
        inv_vols = np.array([1.0 / tr[2] for tr in trig_rows], dtype=float)
        inv_sum = float(np.sum(inv_vols))
        raw_base = np.zeros(n_syms, dtype=float)
        raw_s1 = np.zeros(n_syms, dtype=float)
        raw_s2 = np.zeros(n_syms, dtype=float)

        meta_map: Dict[int, float] = {}
        vol_map: Dict[int, float] = {}

        for idx_tr, (j, side, _, vol_z, _, _, _, feat, _) in enumerate(trig_rows):
            base_sz = min(cfg.max_coin, cfg.max_gross * (inv_vols[idx_tr] / inv_sum))
            w_b = side * base_sz
            raw_base[j] = w_b

            # Stage 1: Causal vol-regime damper
            v_mult = max(cfg.vol_min_mult, min(1.0, 1.0 - cfg.vol_shock_slope * max(0.0, vol_z - cfg.vol_shock_z)))
            vol_map[j] = v_mult
            raw_s1[j] = w_b * v_mult

            # Stage 2: Purged expanding meta-labeling bet-sizing in [0, 1]
            if model_ready and beta_hat is not None and mu_hat is not None and sd_hat is not None:
                p_raw = _predict_l2_logistic(feat, beta_hat, mu_hat, sd_hat)
                shrink = float(n_tr) / float(n_tr + cfg.prior_strength)
                p_hat = shrink * p_raw + (1.0 - shrink) * prior_p
                m_sz = max(0.0, min(1.0, (p_hat - cfg.p_veto) / (cfg.p_full - cfg.p_veto)))
            elif model_ready:
                m_sz = max(0.0, min(1.0, (prior_p - cfg.p_veto) / (cfg.p_full - cfg.p_veto)))
            else:
                m_sz = 1.0

            meta_map[j] = m_sz
            meta_sizes_all.append(m_sz)
            if m_sz <= 1e-9:
                vetoed_trades += 1
            elif m_sz >= 0.999:
                full_sized_trades += 1
            raw_s2[j] = raw_s1[j] * m_sz

        w_s0[k] = _project_pilot_caps(raw_base, cfg.max_coin, cfg.max_gross, cfg.max_gross)
        w_s1[k] = _project_pilot_caps(raw_s1, cfg.max_coin, cfg.max_gross, cfg.max_gross)
        w_s2[k] = _project_pilot_caps(raw_s2, cfg.max_coin, cfg.max_gross, cfg.max_gross)

        # Realize weekend k PnL (and append completed labels strictly AFTER weekend k exits!)
        for j, side, _, _, fade_ret, fund8, rt_cost, feat, exit_ts in trig_rows:
            wb = float(w_s0[k, j])
            w1 = float(w_s1[k, j])
            w2 = float(w_s2[k, j])

            # Round-trip turnover = 2 * |w| (open Sun 20:00, close Mon 04:00)
            g0 = wb * fade_ret - wb * fund8
            cost0 = abs(wb) * rt_cost
            r0_gross[k] += g0
            r0_net[k] += g0 - cost0
            c0[k] += cost0
            f0[k] += -wb * fund8
            to0[k] += 2.0 * abs(wb)

            g1 = w1 * fade_ret - w1 * fund8
            r1_net[k] += g1 - abs(w1) * rt_cost

            g2 = w2 * fade_ret - w2 * fund8
            cost2 = abs(w2) * rt_cost
            r2_gross[k] += g2
            r2_net[k] += g2 - cost2
            c2[k] += cost2
            f2[k] += -w2 * fund8
            to2[k] += 2.0 * abs(w2)

            # Completed trade outcome added to purged history ONLY for future weekends > k
            unit_net = side * fade_ret - side * fund8 - rt_cost
            label = 1.0 if unit_net > 0.0 else 0.0
            completed_history.append((exit_ts, k, feat, label))

    lever_series = {
        "vol_regime_conditioning_uplift": r1_net - r0_net,
        "meta_labeling_sizing_uplift": r2_net - r1_net,
    }
    diagnostics = {
        "n_weekends": int(k_len),
        "total_triggered_trades": int(total_triggered),
        "meta_vetoed_trades": int(vetoed_trades),
        "meta_full_sized_trades": int(full_sized_trades),
        "avg_meta_size": _clean_float(float(np.mean(meta_sizes_all)) if meta_sizes_all else 0.0),
    }
    return _build_comparison_report(
        combo_id="weekend_fade_v2_meta",
        baseline_name="weekend_fade_baseline",
        upgraded_name="weekend_fade_v2_meta",
        index=wk_index,
        columns=symbols,
        base_net=r0_net,
        base_gross=r0_gross,
        base_to=to0,
        base_cost=c0,
        base_fund=f0,
        base_weights=w_s0,
        upg_net=r2_net,
        upg_gross=r2_gross,
        upg_to=to2,
        upg_cost=c2,
        upg_fund=f2,
        upg_weights=w_s2,
        lever_series=lever_series,
        diagnostics=diagnostics,
        periods_per_year=cfg.periods_per_year,
        min_sharpe_uplift=cfg.min_sharpe_uplift,
        max_dd_worsening_tol=cfg.max_dd_worsening_tol,
        n_trials=cfg.n_trials,
        firm_sr_sd=cfg.firm_sr_sd,
    )


# ---------------------------------------------------------------------------
# COMBO 3 — bayes_trend_v2_smart
# ---------------------------------------------------------------------------

def _simulate_trend_stage(
    rets: np.ndarray,
    perp_fund: np.ndarray,
    fut_roll: np.ndarray,
    target_w: np.ndarray,
    inst_target: np.ndarray,
    *,
    one_way_cost: float,
    switch_cost_rate: float,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Simulate lagged trend execution with optional perp-vs-quarterly-future routing."""
    t_len, n_assets = target_w.shape
    held_w = np.zeros((t_len, n_assets), dtype=float)
    held_inst = np.zeros((t_len, n_assets), dtype=int)
    if t_len >= 2:
        held_w[1:] = target_w[:-1]
        held_inst[1:] = inst_target[:-1]

    prev_w = np.zeros_like(held_w)
    prev_inst = np.zeros_like(held_inst)
    if t_len >= 2:
        prev_w[1:] = held_w[:-1]
        prev_inst[1:] = held_inst[:-1]

    dw = np.abs(held_w - prev_w)
    # Switching between PERP (0) and FUTURE (1) on continuing notional pays close + open + switch friction
    switched = (held_inst != prev_inst) & (np.abs(held_w) > _EPS) & (np.abs(prev_w) > _EPS)
    overlap_notional = np.where(switched, np.minimum(np.abs(held_w), np.abs(prev_w)), 0.0)

    carry_rate = np.where(held_inst == 1, fut_roll, perp_fund)
    price_pnl = np.sum(held_w * rets, axis=1)
    fund_pnl = np.sum(-held_w * carry_rate, axis=1)
    gross = price_pnl + fund_pnl

    to = np.sum(dw + 2.0 * overlap_notional, axis=1)
    cost = np.sum(dw * one_way_cost + overlap_notional * switch_cost_rate, axis=1)
    net = gross - cost
    return net, gross, to, cost, fund_pnl


def evaluate_trend_v2_causal(
    prices: pd.DataFrame,
    perp_funding: pd.DataFrame,
    future_roll_cost: pd.DataFrame,
    *,
    config: Optional[Union[TrendV2Config, Mapping[str, Any]]] = None,
) -> UpgradeComparisonReport:
    """Combo 3: Strictly causal A/B `bayes_band_baseline` vs `bayes_trend_v2_smart`.

    Decomposes exact additive PnL across 3 strictly causal levers:
      - `chop_regime_uplift`: Kaufman efficiency-ratio down-weighting in choppy markets
      - `crash_defense_uplift`: Hawkes jump-intensity / vol crash-cascade compression
      - `funding_router_uplift`: Perp-vs-Quarterly-Future funding-aware instrument routing
    """
    if not isinstance(prices, pd.DataFrame) or prices.empty:
        raise ValueError("prices must be a non-empty DataFrame")

    cfg = config if isinstance(config, TrendV2Config) else TrendV2Config(**dict(config or {}))
    index = prices.index
    columns = list(prices.columns)
    t_len, n_assets = len(index), len(columns)
    p_yr = _infer_periods_per_year(index, cfg.periods_per_year, default=365.0)

    px = prices.to_numpy(dtype=float, copy=True)
    rets = _causal_returns_from_prices(px)
    log_rets = np.log(np.maximum(1.0 + rets, 1e-6))
    pfund = _align_optional_frame(perp_funding, index, columns, fill_value=0.0)
    froll = _align_optional_frame(future_roll_cost, index, columns, fill_value=0.0)

    one_way_cost = (cfg.taker_fee_bp + cfg.half_spread_bp) * 1e-4 * cfg.cost_mult
    # Full close + open + incremental future roll/spread friction on switched notional
    switch_cost_rate = (2.0 * (cfg.taker_fee_bp + cfg.half_spread_bp) + cfg.future_switch_cost_bp) * 1e-4 * cfg.cost_mult
    enter_hurdle = switch_cost_rate / cfg.expected_hold_bars
    exit_hurdle = enter_hurdle * cfg.switch_back_margin_mult

    w_s0 = np.zeros((t_len, n_assets), dtype=float)
    w_s1 = np.zeros((t_len, n_assets), dtype=float)
    w_s2 = np.zeros((t_len, n_assets), dtype=float)
    inst_s0 = np.zeros((t_len, n_assets), dtype=int)
    inst_s3 = np.zeros((t_len, n_assets), dtype=int)

    min_lb = min(cfg.lookbacks)
    per_coin_risk = cfg.target_ann_vol / (math.sqrt(p_yr) * math.sqrt(max(1, n_assets)))
    ema_alpha = 2.0 / (float(cfg.funding_ema_bars) + 1.0)
    ema_pf = np.zeros(n_assets, dtype=float)
    ema_fr = np.zeros(n_assets, dtype=float)

    mkt_rets = np.mean(rets, axis=1)
    hawkes_lam = 0.0
    crash_scales = np.ones(t_len, dtype=float)
    chop_mults = np.ones((t_len, n_assets), dtype=float)

    for t in range(t_len):
        # Update causal funding EMAs
        if t == 0:
            ema_pf = pfund[0].copy()
            ema_fr = froll[0].copy()
        else:
            ema_pf = ema_alpha * pfund[t] + (1.0 - ema_alpha) * ema_pf
            ema_fr = ema_alpha * froll[t] + (1.0 - ema_alpha) * ema_fr

        # Trailing coin volatility over [t - vol_window + 1 .. t]
        lo_v = max(0, t - cfg.vol_window + 1)
        win_r = rets[lo_v : t + 1]
        vol_t = np.std(win_r, axis=0, ddof=1) if len(win_r) >= 2 else np.full(n_assets, 0.02, dtype=float)
        vol_t = np.where(np.isfinite(vol_t) & (vol_t > 1e-6), vol_t, 0.02)

        # Stage 0: Multi-lookback Bayesian trend posterior + vol-target + drift_band hysteresis
        if t >= min_lb:
            scores = np.zeros(n_assets, dtype=float)
            active_lbs = 0
            for lb in cfg.lookbacks:
                if t >= lb:
                    win_lr = log_rets[t - lb + 1 : t + 1]
                    sum_lr = np.sum(win_lr, axis=0)
                    sd_lr = np.std(win_lr, axis=0, ddof=1)
                    z = sum_lr / (np.maximum(sd_lr, 1e-6) * math.sqrt(float(lb)))
                    for i in range(n_assets):
                        scores[i] += 2.0 * _norm_cdf(float(z[i])) - 1.0
                    active_lbs += 1
            if active_lbs > 0:
                scores /= float(active_lbs)
            raw_w = scores * (per_coin_risk / vol_t)
            raw_w = _project_pilot_caps(raw_w, cfg.max_coin, cfg.max_gross, cfg.max_net)

            if t > 0:
                prev0 = w_s0[t - 1]
                w0_cur = np.empty(n_assets, dtype=float)
                for i in range(n_assets):
                    p_i = float(prev0[i])
                    r_i = float(raw_w[i])
                    sign_flip = (p_i * r_i) < 0.0
                    drift = abs(r_i - p_i) / max(abs(p_i), 1e-6)
                    if abs(p_i) <= _EPS or sign_flip or drift >= cfg.drift_band or abs(p_i) > cfg.max_coin:
                        w0_cur[i] = r_i
                    else:
                        w0_cur[i] = p_i
                w_s0[t] = _project_pilot_caps(w0_cur, cfg.max_coin, cfg.max_gross, cfg.max_net)
            else:
                w_s0[t] = raw_w

        # Stage 1: Causal Kaufman Efficiency Ratio chop-regime down-weighting
        if t >= cfg.chop_window:
            net_move = np.abs(px[t] - px[t - cfg.chop_window])
            path_len = np.sum(np.abs(np.diff(px[t - cfg.chop_window : t + 1], axis=0)), axis=0)
            er = np.where(path_len > _EPS, net_move / path_len, 0.0)
            er_span = max(cfg.er_high - cfg.er_low, 1e-9)
            m_chop = np.clip(
                cfg.chop_min_mult + (1.0 - cfg.chop_min_mult) * (er - cfg.er_low) / er_span,
                cfg.chop_min_mult,
                1.0,
            )
        else:
            m_chop = np.ones(n_assets, dtype=float)
        chop_mults[t] = m_chop
        w_s1[t] = _project_pilot_caps(w_s0[t] * m_chop, cfg.max_coin, cfg.max_gross, cfg.max_net)

        # Stage 2: Hawkes downward-jump / vol-spike crash-cascade vol-target compression
        hawkes_lam *= math.exp(-cfg.hawkes_decay)
        vol_spike_excess = 0.0
        if t >= max(5, cfg.vol_window // 2):
            prev_mkt = mkt_rets[max(0, t - cfg.vol_window) : t]  # strictly prior [.. t-1]
            mkt_sd = float(np.std(prev_mkt, ddof=1)) if len(prev_mkt) >= 2 else 0.02
            mkt_sd = max(mkt_sd, 1e-5)
            down_z = -float(mkt_rets[t]) / mkt_sd
            if down_z > cfg.hawkes_jump_z:
                hawkes_lam += cfg.hawkes_alpha * (down_z - cfg.hawkes_jump_z)
            fast_win = mkt_rets[max(0, t - 4) : t + 1]
            fast_sd = float(np.std(fast_win, ddof=1)) if len(fast_win) >= 2 else mkt_sd
            vol_spike_excess = max(0.0, fast_sd / mkt_sd - 1.6)

        stress = max(0.0, hawkes_lam - cfg.hawkes_thresh) + 0.5 * vol_spike_excess
        c_scale = max(cfg.crash_min_scale, 1.0 / (1.0 + cfg.crash_slope * stress))
        crash_scales[t] = c_scale
        w_s2[t] = _project_pilot_caps(w_s1[t] * c_scale, cfg.max_coin, cfg.max_gross, cfg.max_net)

        # Stage 3: Perp-vs-Quarterly-Future funding-aware instrument router (same directional weights!)
        for i in range(n_assets):
            prev_inst = int(inst_s3[t - 1, i]) if t > 0 else 0
            if w_s2[t, i] <= _EPS:
                inst_s3[t, i] = 0  # flat or short stays on PERP (shorts receive positive funding)
            else:
                spread_f = float(ema_pf[i] - ema_fr[i])
                if prev_inst == 0:
                    inst_s3[t, i] = 1 if spread_f > enter_hurdle else 0
                else:
                    inst_s3[t, i] = 0 if (-spread_f) > exit_hurdle else 1

    r0_net, r0_gross, to0, c0, f0 = _simulate_trend_stage(
        rets, pfund, froll, w_s0, inst_s0, one_way_cost=one_way_cost, switch_cost_rate=switch_cost_rate,
    )
    r1_net, _, _, _, _ = _simulate_trend_stage(
        rets, pfund, froll, w_s1, inst_s0, one_way_cost=one_way_cost, switch_cost_rate=switch_cost_rate,
    )
    r2_net, _, _, _, f2 = _simulate_trend_stage(
        rets, pfund, froll, w_s2, inst_s0, one_way_cost=one_way_cost, switch_cost_rate=switch_cost_rate,
    )
    r3_net, r3_gross, to3, c3, f3 = _simulate_trend_stage(
        rets, pfund, froll, w_s2, inst_s3, one_way_cost=one_way_cost, switch_cost_rate=switch_cost_rate,
    )

    long_mask = w_s2 > _EPS
    long_bars = int(np.sum(long_mask))
    routed_bars = int(np.sum((inst_s3 == 1) & long_mask))
    n_switches = int(np.sum(inst_s3[1:] != inst_s3[:-1])) if t_len > 1 else 0

    lever_series = {
        "chop_regime_uplift": r1_net - r0_net,
        "crash_defense_uplift": r2_net - r1_net,
        "funding_router_uplift": r3_net - r2_net,
    }
    diagnostics = {
        "avg_chop_multiplier": _clean_float(float(np.mean(chop_mults))),
        "min_crash_scale": _clean_float(float(np.min(crash_scales)) if t_len else 1.0),
        "long_bars_routed_to_future": routed_bars,
        "future_route_fraction_of_longs": _clean_float(routed_bars / float(long_bars) if long_bars > 0 else 0.0),
        "instrument_switch_count": n_switches,
        "raw_funding_carry_saved": _clean_float(float(np.sum(f3 - f2))),
    }
    return _build_comparison_report(
        combo_id="bayes_trend_v2_smart",
        baseline_name="bayes_band_baseline",
        upgraded_name="bayes_trend_v2_smart",
        index=index,
        columns=columns,
        base_net=r0_net,
        base_gross=r0_gross,
        base_to=to0,
        base_cost=c0,
        base_fund=f0,
        base_weights=w_s0,
        upg_net=r3_net,
        upg_gross=r3_gross,
        upg_to=to3,
        upg_cost=c3,
        upg_fund=f3,
        upg_weights=w_s2,
        lever_series=lever_series,
        diagnostics=diagnostics,
        periods_per_year=p_yr,
        min_sharpe_uplift=cfg.min_sharpe_uplift,
        max_dd_worsening_tol=cfg.max_dd_worsening_tol,
        n_trials=cfg.n_trials,
        firm_sr_sd=cfg.firm_sr_sd,
    )


# ---------------------------------------------------------------------------
# COMBO 4 — unlock_v2_beta_neutral
# ---------------------------------------------------------------------------

def _simulate_unlock_stage(
    rets: np.ndarray,
    fund: np.ndarray,
    target_w: np.ndarray,
    cost_vec: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    t_len, n_assets = target_w.shape
    held = np.zeros((t_len, n_assets), dtype=float)
    if t_len >= 2:
        held[1:] = target_w[:-1]
    prev = np.zeros_like(held)
    if t_len >= 2:
        prev[1:] = held[:-1]
    dw = np.abs(held - prev)
    price_pnl = np.sum(held * rets, axis=1)
    fund_pnl = np.sum(-held * fund, axis=1)
    gross = price_pnl + fund_pnl
    to = np.sum(dw, axis=1)
    cost = np.sum(dw * cost_vec[None, :], axis=1)
    net = gross - cost
    return net, gross, to, cost, fund_pnl


def evaluate_unlock_v2_causal(
    prices: pd.DataFrame,
    unlock_schedule: pd.DataFrame,
    funding_rates: pd.DataFrame,
    *,
    btc_col: str = "BTC",
    btc_prices: Optional[pd.Series] = None,
    config: Optional[Union[UnlockV2Config, Mapping[str, Any]]] = None,
) -> UpgradeComparisonReport:
    """Combo 4: Strictly causal A/B `unlock_baseline` vs `unlock_v2_beta_neutral`.

    Decomposes exact additive PnL across 2 strictly causal levers:
      - `funding_filter_uplift`: Borrow / negative-funding floor filter vetoing toxic shorts
      - `beta_neutralization_uplift`: Causal rolling BTC / PCA market-beta neutralization
    """
    if not isinstance(prices, pd.DataFrame) or prices.empty:
        raise ValueError("prices must be a non-empty DataFrame")

    cfg = config if isinstance(config, UnlockV2Config) else UnlockV2Config(**dict(config or {}))
    index = prices.index
    columns = list(prices.columns)
    t_len = len(index)
    p_yr = _infer_periods_per_year(index, cfg.periods_per_year, default=365.0)

    # Ensure BTC hedge leg is represented in the book columns cleanly
    px_df = prices.copy()
    added_btc = False
    if btc_col not in px_df.columns:
        if btc_prices is not None:
            px_df[btc_col] = btc_prices.reindex(index).astype(float)
            columns = list(px_df.columns)
            added_btc = True
        else:
            # Equal-weight synthetic market index proxy (strictly causal)
            mkt_r_proxy = _causal_returns_from_prices(px_df.to_numpy(dtype=float)).mean(axis=1)
            px_df[btc_col] = np.cumprod(1.0 + mkt_r_proxy)
            columns = list(px_df.columns)
            added_btc = True

    n_assets = len(columns)
    btc_idx = columns.index(btc_col)

    px = px_df.to_numpy(dtype=float, copy=True)
    rets = _causal_returns_from_prices(px)
    unlock = _align_optional_frame(unlock_schedule, index, columns, fill_value=0.0)
    if added_btc:
        unlock[:, btc_idx] = 0.0
    fund = _align_optional_frame(funding_rates, index, columns, fill_value=0.0)

    one_way_alt = (cfg.taker_fee_bp + cfg.half_spread_bp) * 1e-4 * cfg.cost_mult
    one_way_hedge = (cfg.hedge_taker_fee_bp + cfg.hedge_half_spread_bp) * 1e-4 * cfg.cost_mult
    rt_cost_alt = 2.0 * one_way_alt
    cost_vec = np.full(n_assets, one_way_alt, dtype=float)
    cost_vec[btc_idx] = one_way_hedge

    w_s0 = np.zeros((t_len, n_assets), dtype=float)
    w_s1 = np.zeros((t_len, n_assets), dtype=float)
    w_s2 = np.zeros((t_len, n_assets), dtype=float)

    ema_alpha = 2.0 / (float(cfg.funding_ema_bars) + 1.0)
    ema_fund = np.zeros(n_assets, dtype=float)
    funding_vetoed_bars = 0

    for t in range(t_len):
        ema_fund = fund[0].copy() if t == 0 else (ema_alpha * fund[t] + (1.0 - ema_alpha) * ema_fund)

        lo_v = max(0, t - cfg.vol_window + 1)
        win_r = rets[lo_v : t + 1]
        vol_t = np.std(win_r, axis=0, ddof=1) if len(win_r) >= 2 else np.full(n_assets, 0.03, dtype=float)
        vol_t = np.where(np.isfinite(vol_t) & (vol_t > 1e-6), vol_t, 0.03)

        # Stage 0: Baseline unlock short book
        raw0 = np.zeros(n_assets, dtype=float)
        for i in range(n_assets):
            if i == btc_idx:
                continue
            u_val = float(unlock[t, i])
            if u_val >= cfg.min_unlock_pct:
                raw0[i] = -(u_val / vol_t[i])
        tot0 = float(np.sum(np.abs(raw0)))
        if tot0 > _EPS:
            scale0 = min(cfg.max_short_gross, tot0)
            # Allocate proportional to unlock pressure / inv-vol, capped at max_coin
            w0_scaled = raw0 * (scale0 / tot0)
            # Clip individually without redistributing into uncapped coins past max_coin
            w0_clipped = np.clip(w0_scaled, -cfg.max_coin, 0.0)
            g0 = float(np.sum(np.abs(w0_clipped)))
            if g0 > cfg.max_short_gross + _EPS:
                w0_clipped *= cfg.max_short_gross / g0
            w_s0[t] = w0_clipped

        # Stage 1: Borrow / Negative-Funding Floor Filter
        w1 = w_s0[t].copy()
        for i in range(n_assets):
            if w1[i] < -_EPS:
                expected_alpha = cfg.unlock_alpha_mult * float(unlock[t, i])
                # Short receives positive funding, pays negative funding
                expected_short_fund = float(ema_fund[i]) * cfg.unlock_hold_bars
                ann_short_fund = float(ema_fund[i]) * p_yr
                net_edge = expected_alpha + expected_short_fund - rt_cost_alt
                if (net_edge <= cfg.min_net_unlock_edge) or (ann_short_fund < -cfg.max_neg_funding_apr):
                    w1[i] = 0.0
                    funding_vetoed_bars += 1
        w_s1[t] = w1

        # Stage 2: Strictly causal rolling BTC / PCA market-beta neutralization
        w2 = w1.copy()
        lo_b = max(0, t - cfg.beta_window + 1)
        win_b = rets[lo_b : t + 1]
        m_obs = len(win_b)

        if cfg.neutralize_mode == "pca" and m_obs >= cfg.beta_min_periods and n_assets >= 3:
            # Top-1 causal market factor via deterministic SVD on strictly trailing returns
            xc = win_b - np.mean(win_b, axis=0, keepdims=True)
            sd_b = np.std(xc, axis=0, ddof=1)
            ok_b = sd_b > 1e-8
            if int(np.sum(ok_b)) >= 2:
                z_b = xc[:, ok_b] / sd_b[ok_b][None, :]
                u_mat, s_vals, vt_mat = np.linalg.svd(z_b, full_matrices=False)
                v1 = vt_mat[0]
                if float(np.sum(v1)) < 0.0:
                    v1 = -v1
                    u_mat[:, 0] = -u_mat[:, 0]
                mkt_fac = u_mat[:, 0] * s_vals[0]
                # Rescale factor to BTC return variance units
                btc_col_r = win_b[:, btc_idx]
                f_var = float(np.var(mkt_fac, ddof=1))
                if f_var > 1e-12:
                    btc_cov = float(np.cov(btc_col_r, mkt_fac, ddof=1)[0, 1])
                    fac_scale = btc_cov / f_var if abs(btc_cov) > 1e-12 else 1.0
                    mkt_series = mkt_fac * fac_scale
                else:
                    mkt_series = btc_col_r
            else:
                mkt_series = win_b[:, btc_idx]
        else:
            mkt_series = win_b[:, btc_idx]

        mkt_var = float(np.var(mkt_series, ddof=1)) if m_obs >= 2 else 0.0
        shrink_w = min(1.0, float(m_obs) / float(cfg.beta_window))
        port_beta = 0.0
        for i in range(n_assets):
            if i == btc_idx or abs(w2[i]) <= _EPS:
                continue
            if m_obs >= cfg.beta_min_periods and mkt_var > 1e-12:
                cov_im = float(np.cov(win_b[:, i], mkt_series, ddof=1)[0, 1])
                raw_beta = cov_im / mkt_var
                beta_i = shrink_w * raw_beta + (1.0 - shrink_w) * cfg.beta_prior
                beta_i = max(0.0, min(cfg.beta_max, beta_i))
            else:
                beta_i = cfg.beta_prior
            port_beta += float(w2[i]) * beta_i

        hedge_w = max(-cfg.max_hedge_weight, min(cfg.max_hedge_weight, -port_beta))
        w2[btc_idx] = hedge_w
        gross2 = float(np.sum(np.abs(w2)))
        if gross2 > cfg.max_gross + _EPS:
            w2 *= cfg.max_gross / gross2
        w_s2[t] = w2

    r0_net, r0_gross, to0, c0, f0 = _simulate_unlock_stage(rets, fund, w_s0, cost_vec)
    r1_net, _, _, _, _ = _simulate_unlock_stage(rets, fund, w_s1, cost_vec)
    r2_net, r2_gross, to2, c2, f2 = _simulate_unlock_stage(rets, fund, w_s2, cost_vec)

    # Post-run realized BTC beta diagnostics (post-trade analytics only)
    btc_r = rets[:, btc_idx]
    btc_var_all = float(np.var(btc_r, ddof=1)) if t_len >= 2 else 0.0
    base_real_beta = (
        float(np.cov(r0_net, btc_r, ddof=1)[0, 1] / btc_var_all) if btc_var_all > 1e-12 else 0.0
    )
    upg_real_beta = (
        float(np.cov(r2_net, btc_r, ddof=1)[0, 1] / btc_var_all) if btc_var_all > 1e-12 else 0.0
    )
    beta_red_pct = (
        100.0 * (1.0 - abs(upg_real_beta) / abs(base_real_beta))
        if abs(base_real_beta) > 1e-9
        else 0.0
    )

    lever_series = {
        "funding_filter_uplift": r1_net - r0_net,
        "beta_neutralization_uplift": r2_net - r1_net,
    }
    diagnostics = {
        "baseline_realized_btc_beta": _clean_float(base_real_beta),
        "upgraded_realized_btc_beta": _clean_float(upg_real_beta),
        "beta_reduction_pct": _clean_float(beta_red_pct),
        "funding_vetoed_coin_bars": int(funding_vetoed_bars),
        "neutralize_mode": str(cfg.neutralize_mode),
    }
    return _build_comparison_report(
        combo_id="unlock_v2_beta_neutral",
        baseline_name="unlock_baseline",
        upgraded_name="unlock_v2_beta_neutral",
        index=index,
        columns=columns,
        base_net=r0_net,
        base_gross=r0_gross,
        base_to=to0,
        base_cost=c0,
        base_fund=f0,
        base_weights=w_s0,
        upg_net=r2_net,
        upg_gross=r2_gross,
        upg_to=to2,
        upg_cost=c2,
        upg_fund=f2,
        upg_weights=w_s2,
        lever_series=lever_series,
        diagnostics=diagnostics,
        periods_per_year=p_yr,
        min_sharpe_uplift=cfg.min_sharpe_uplift,
        max_dd_worsening_tol=cfg.max_dd_worsening_tol,
        n_trials=cfg.n_trials,
        firm_sr_sd=cfg.firm_sr_sd,
    )


# ---------------------------------------------------------------------------
# COMBO 5 — apex_all_weather_superstack
# ---------------------------------------------------------------------------

def _classify_regime_causal_arrays(
    market_rets: np.ndarray,
    *,
    rv_window: int,
    trend_window: int,
    stress_vol_z: float,
    vol_baseline_window: int,
    prob_ema_alpha: float,
) -> Tuple[np.ndarray, List[str]]:
    """Self-contained strictly causal 4-state market regime classifier (data <= t only)."""
    n = len(market_rets)
    probs = np.zeros((n, len(REGIMES)), dtype=float)
    labels: List[str] = []
    if n == 0:
        return probs, labels

    w_v = max(2, int(rv_window))
    w_tr = max(2, int(trend_window))
    w_fast = max(4, w_v // 3)
    w_base = max(w_v, int(vol_baseline_window))
    min_base = min(w_v, 10)
    min_tr = min(w_tr, 8)
    tie_idx = tuple(REGIMES.index(r) for r in REGIME_TIEBREAK_ORDER)

    r_clean = np.zeros(n, dtype=float)
    eq = np.ones(n, dtype=float)
    rv_arr = np.zeros(n, dtype=float)
    p_prev = np.full(len(REGIMES), 0.25, dtype=float)

    for t in range(n):
        val = float(market_rets[t])
        rt = val if math.isfinite(val) else 0.0
        r_clean[t] = rt
        eq[t] = max(1e-12, (eq[t - 1] if t > 0 else 1.0) * (1.0 + max(-0.95, min(10.0, rt))))

        win_v = r_clean[max(0, t - w_v + 1) : t + 1]
        rv_t = float(np.std(win_v, ddof=1)) if len(win_v) >= 2 else 0.0
        rv_arr[t] = rv_t

        win_f = r_clean[max(0, t - w_fast + 1) : t + 1]
        rv_fast = float(np.std(win_f, ddof=1)) if len(win_f) >= 2 else 0.0

        lo_tr = max(0, t - w_tr + 1)
        peak_eq = float(np.max(eq[lo_tr : t + 1]))
        dd_mkt = max(0.0, 1.0 - eq[t] / peak_eq) if peak_eq > 0.0 else 0.0

        win_tr = r_clean[lo_tr : t + 1]
        m_tr = len(win_tr)
        t_abs = 0.0
        e_norm = 0.0
        chop_t = 0.0
        vr_t = 1.0
        if m_tr >= min_tr:
            sum_r = float(np.sum(win_tr))
            sd_tr = float(np.std(win_tr, ddof=1))
            if sd_tr > 1e-12:
                t_abs = min(8.0, abs(sum_r) / (sd_tr * math.sqrt(m_tr)))
            sum_abs = float(np.sum(np.abs(win_tr)))
            er_t = abs(sum_r) / sum_abs if sum_abs > 1e-12 else 0.0
            e_norm = min(6.0, er_t * math.sqrt(m_tr))
            q = min(4, max(2, m_tr // 4))
            var1 = sd_tr * sd_tr
            if var1 > 1e-18 and m_tr >= q + 2:
                q_sums = np.convolve(win_tr, np.ones(q, dtype=float), mode="valid")
                vr_t = float(np.var(q_sums, ddof=1)) / (q * var1)
                chop_t = max(-1.0, min(1.0, 1.0 - vr_t))

        vol_z = 0.0
        stress_score = 0.0
        z_dd = 0.0
        vr_scale = math.sqrt(max(0.25, min(1.0, vr_t)))
        if t >= min_base:
            prev_rv = rv_arr[max(0, t - w_base) : t]
            mu_vol = float(np.median(prev_rv))
            if mu_vol > 1e-10:
                mad = float(np.median(np.abs(prev_rv - mu_vol)))
                s_vol = max(1.4826 * mad, 0.25 * mu_vol, 1e-8)
                vol_z = (rv_t - mu_vol) / s_vol
                vol_z_eff = (rv_t * vr_scale - mu_vol) / s_vol
                fast_z = 0.85 * (rv_fast * vr_scale - mu_vol) / max(s_vol, 0.35 * mu_vol, 1e-8)
                z_dd = dd_mkt / max(mu_vol * math.sqrt(w_v), 1e-6)
                stress_score = max(-3.0, min(10.0, max(vol_z_eff, fast_z) + 0.35 * max(0.0, z_dd - 2.5)))
            elif rv_t > 1e-8:
                vol_z = 5.0
                stress_score = 5.0

        zv = max(-3.0, min(8.0, vol_z))
        excess_s = max(0.0, stress_score - stress_vol_z)
        l_calm = (
            1.2
            - 1.2 * max(0.0, zv - 0.50)
            - 1.2 * max(0.0, t_abs - 1.50)
            - 1.8 * max(0.0, chop_t - 0.20)
            - 1.6 * excess_s
        )
        l_trend = 1.8 * (t_abs - 1.75) + 0.7 * (e_norm - 1.40) - 1.6 * excess_s
        l_stress = 2.6 * (stress_score - stress_vol_z) + 0.5 * max(0.0, z_dd - 2.0)
        l_choppy = (
            1.6 * max(0.0, zv - 0.55)
            + 2.4 * max(0.0, chop_t - 0.15)
            - 1.4 * max(0.0, t_abs - 1.50)
            - 1.6 * excess_s
            - 0.25
        )
        logits = np.array([l_calm, l_trend, l_stress, l_choppy], dtype=float)
        logits -= float(np.max(logits))
        exp_l = np.exp(logits)
        p_raw = exp_l / float(np.sum(exp_l))
        if t == 0:
            p_cur = p_raw
        else:
            p_cur = prob_ema_alpha * p_raw + (1.0 - prob_ema_alpha) * p_prev
            p_cur /= float(np.sum(p_cur))
        p_prev = p_cur
        probs[t] = p_cur

        best_i = tie_idx[0]
        best_p = float(p_cur[best_i])
        for idx in tie_idx[1:]:
            if float(p_cur[idx]) > best_p:
                best_p = float(p_cur[idx])
                best_i = idx
        labels.append(REGIMES[best_i])

    return probs, labels


def _simulate_superstack_stage(
    rets: np.ndarray,
    fund: np.ndarray,
    sleeve_w_3d: np.ndarray,
    sleeve_extra_2d: np.ndarray,
    sleeve_alloc_2d: np.ndarray,
    *,
    use_netting: bool,
    max_coin: float,
    max_gross: float,
    max_net: float,
    one_way_cost: float,
    dd_throttle_enabled: bool = False,
    dd_start: float = 0.03,
    dd_hard: float = 0.10,
    dd_floor: float = 0.20,
    drift_enabled: bool = False,
    drift_window: int = 30,
    drift_min_periods: int = 10,
    drift_z_cut: float = 1.0,
    drift_dd_start: float = 0.04,
    drift_dd_hard: float = 0.12,
    drift_min_scale: float = 0.25,
) -> Dict[str, Any]:
    """Single-source-of-truth strictly causal bar-by-bar simulator for Combo 5 stages."""
    n_sleeves, t_len, n_assets = sleeve_w_3d.shape
    netted_target = np.zeros((t_len, n_assets), dtype=float)
    eff_alloc = np.zeros((t_len, n_sleeves), dtype=float)
    u_adj_prev = np.zeros((n_sleeves, n_assets), dtype=float)
    u_adj_held = np.zeros((n_sleeves, n_assets), dtype=float)
    w_held = np.zeros(n_assets, dtype=float)
    w_prev_held = np.zeros(n_assets, dtype=float)
    alloc_held = np.zeros(n_sleeves, dtype=float)

    net_r = np.zeros(t_len, dtype=float)
    gross_r = np.zeros(t_len, dtype=float)
    fund_r = np.zeros(t_len, dtype=float)
    cost_r = np.zeros(t_len, dtype=float)
    netted_to = np.zeros(t_len, dtype=float)
    siloed_to = np.zeros(t_len, dtype=float)

    # Strictly causal sleeve standalone return history (for drift throttle & correlation/DR)
    sleeve_own_ret = np.zeros((t_len, n_sleeves), dtype=float)
    sleeve_eq = np.ones(n_sleeves, dtype=float)
    sleeve_peak = np.ones(n_sleeves, dtype=float)
    port_eq = 1.0
    port_peak = 1.0
    throttle_bars = 0

    for t in range(t_len):
        # 1. Realize bar t returns on positions decided at bar t-1 (strictly causal shift(1))
        if t > 0:
            w_prev_held = w_held.copy()
            u_adj_prev = u_adj_held.copy()
            w_held = netted_target[t - 1].copy()
            alloc_held = eff_alloc[t - 1].copy()

            # Recompute exact cap-aligned sleeve contribution at bar t-1
            raw_u_prev = alloc_held[:, None] * sleeve_w_3d[:, t - 1, :]
            raw_sum_prev = np.sum(raw_u_prev, axis=0)
            rho = np.where(np.abs(raw_sum_prev) > _EPS, w_held / raw_sum_prev, 0.0)
            rho = np.clip(rho, 0.0, 1.0)
            u_adj_held = raw_u_prev * rho[None, :]

            # Realize individual sleeve returns on bar t (strictly using bar t-1 sleeve weights)
            # Use IEEE-754 exact `math.fsum` so results are bit-for-bit invariant across BLAS/memory alignment.
            r_t = rets[t]
            f_t = fund[t]
            for s in range(n_sleeves):
                sw_prev = sleeve_w_3d[s, t - 1]
                s_ret = math.fsum(sw_prev * r_t) - math.fsum(sw_prev * f_t) + float(sleeve_extra_2d[s, t])
                sleeve_own_ret[t, s] = s_ret
                sleeve_eq[s] = max(1e-12, sleeve_eq[s] * (1.0 + max(-0.95, min(10.0, s_ret))))
                if sleeve_eq[s] > sleeve_peak[s]:
                    sleeve_peak[s] = sleeve_eq[s]

            p_price = math.fsum(w_held * r_t)
            p_fund = math.fsum((-w_held) * f_t)
            p_extra = math.fsum(alloc_held * sleeve_extra_2d[:, t])
            gross_r[t] = p_price + p_fund + p_extra
            fund_r[t] = p_fund

            nt_t = math.fsum(np.abs(w_held - w_prev_held))
            st_t = math.fsum(np.abs(u_adj_held - u_adj_prev).ravel())
            netted_to[t] = nt_t
            siloed_to[t] = st_t

            billed_to = nt_t if use_netting else st_t
            cost_r[t] = billed_to * one_way_cost
            net_r[t] = gross_r[t] - cost_r[t]

            port_eq = max(1e-12, port_eq * (1.0 + max(-0.95, min(10.0, net_r[t]))))
            if port_eq > port_peak:
                port_peak = port_eq

        # 2. Decide bar t target allocations & post-netting pilot-capped weights (using ONLY data <= t)
        alloc_t = sleeve_alloc_2d[t].copy()
        bar_throttled = False

        if drift_enabled and t >= drift_min_periods:
            lo_d = max(1, t - drift_window + 1)
            for s in range(n_sleeves):
                win_s = sleeve_own_ret[lo_d : t + 1, s]
                s_dd = max(0.0, 1.0 - sleeve_eq[s] / max(sleeve_peak[s], 1e-12))
                s_scale = 1.0
                if len(win_s) >= drift_min_periods:
                    mu_s = float(np.mean(win_s))
                    sd_s = float(np.std(win_s, ddof=1))
                    t_stat = (mu_s / sd_s) * math.sqrt(len(win_s)) if sd_s > 1e-12 else 0.0
                    if t_stat < -drift_z_cut:
                        z_excess = (-t_stat) - drift_z_cut
                        s_scale = min(s_scale, max(drift_min_scale, 1.0 / (1.0 + 0.5 * z_excess)))
                if s_dd > drift_dd_start:
                    span = max(drift_dd_hard - drift_dd_start, 1e-9)
                    dd_s = max(drift_min_scale, 1.0 - (1.0 - drift_min_scale) * (s_dd - drift_dd_start) / span)
                    s_scale = min(s_scale, dd_s)
                if s_scale < 0.999:
                    bar_throttled = True
                alloc_t[s] *= s_scale

        port_dd_scale = 1.0
        if dd_throttle_enabled:
            p_dd = max(0.0, 1.0 - port_eq / max(port_peak, 1e-12))
            if p_dd > dd_start:
                span = max(dd_hard - dd_start, 1e-9)
                frac = min(1.0, (p_dd - dd_start) / span)
                port_dd_scale = max(dd_floor, 1.0 - (1.0 - dd_floor) * frac)
                bar_throttled = True

        if bar_throttled:
            throttle_bars += 1

        alloc_t *= port_dd_scale
        eff_alloc[t] = alloc_t

        raw_net_t = np.sum(alloc_t[:, None] * sleeve_w_3d[:, t, :], axis=0)
        eff_gross_cap = max_gross * port_dd_scale
        netted_target[t] = _project_pilot_caps(raw_net_t, max_coin, eff_gross_cap, max_net)

    return {
        "net_r": net_r,
        "gross_r": gross_r,
        "fund_r": fund_r,
        "cost_r": cost_r,
        "netted_to": netted_to,
        "siloed_to": siloed_to,
        "netted_target": netted_target,
        "eff_alloc": eff_alloc,
        "sleeve_own_ret": sleeve_own_ret,
        "throttle_bars": throttle_bars,
    }


def run_all_weather_superstack_audit(
    asset_returns: pd.DataFrame,
    sleeve_weights: Mapping[str, pd.DataFrame],
    market_returns: pd.Series,
    *,
    funding_rates: Optional[pd.DataFrame] = None,
    sleeve_extra_returns: Optional[Mapping[str, pd.Series]] = None,
    base_sleeve_budgets: Optional[Mapping[str, float]] = None,
    combo_reports: Optional[Mapping[str, UpgradeComparisonReport]] = None,
    carry_kwargs: Optional[Mapping[str, Any]] = None,
    weekend_kwargs: Optional[Mapping[str, Any]] = None,
    trend_kwargs: Optional[Mapping[str, Any]] = None,
    unlock_kwargs: Optional[Mapping[str, Any]] = None,
    config: Optional[Union[SuperstackConfig, Mapping[str, Any]]] = None,
) -> SynergyStackResult:
    """Combo 5: Unified All-Weather Netted Superstack Audit & Transparent Upgrade Ranking.

    Evaluates any supplied combo inputs (`carry_kwargs`, `weekend_kwargs`, `trend_kwargs`,
    `unlock_kwargs`), blends upgraded legacy + frontier sleeves under Central-Book Internal
    Netting, causal 4-state regime tilt, online drift/drawdown throttling, and strict
    `GROUND_TRUTH.md §4` pilot caps (`max_coin=0.05`, `max_gross=2.0`, `max_net=0.25`).
    """
    if not isinstance(asset_returns, pd.DataFrame) or asset_returns.empty:
        raise ValueError("asset_returns must be a non-empty DataFrame")
    if not sleeve_weights:
        raise ValueError("sleeve_weights must contain at least one sleeve")

    cfg = config if isinstance(config, SuperstackConfig) else SuperstackConfig(**dict(config or {}))

    # 1. Collect / evaluate individual combo reports (Combos 1–4) if provided
    reports: Dict[str, UpgradeComparisonReport] = dict(combo_reports or {})
    if carry_kwargs is not None:
        rep = evaluate_carry_v2_upgrade_causal(**dict(carry_kwargs))
        reports[rep.combo_id] = rep
    if weekend_kwargs is not None:
        rep = evaluate_weekend_fade_v2_causal(**dict(weekend_kwargs))
        reports[rep.combo_id] = rep
    if trend_kwargs is not None:
        rep = evaluate_trend_v2_causal(**dict(trend_kwargs))
        reports[rep.combo_id] = rep
    if unlock_kwargs is not None:
        rep = evaluate_unlock_v2_causal(**dict(unlock_kwargs))
        reports[rep.combo_id] = rep

    index = asset_returns.index
    columns = list(asset_returns.columns)
    t_len, n_assets = len(index), len(columns)
    p_yr = _infer_periods_per_year(index, cfg.periods_per_year, default=365.0)

    rets = np.where(
        np.isfinite(asset_returns.to_numpy(dtype=float)),
        asset_returns.to_numpy(dtype=float),
        0.0,
    )
    fund = _align_optional_frame(funding_rates, index, columns, fill_value=0.0)
    mkt_arr = np.where(
        np.isfinite(market_returns.reindex(index).to_numpy(dtype=float)),
        market_returns.reindex(index).to_numpy(dtype=float),
        0.0,
    )

    sleeve_names = sorted(str(k) for k in sleeve_weights.keys())
    n_sleeves = len(sleeve_names)
    sleeve_w_3d = np.zeros((n_sleeves, t_len, n_assets), dtype=float)
    sleeve_extra_2d = np.zeros((n_sleeves, t_len), dtype=float)
    extra_map = sleeve_extra_returns or {}

    for s_idx, s_name in enumerate(sleeve_names):
        sleeve_w_3d[s_idx] = _align_optional_frame(sleeve_weights[s_name], index, columns, fill_value=0.0)
        if s_name in extra_map:
            ex = extra_map[s_name].reindex(index).to_numpy(dtype=float)
            sleeve_extra_2d[s_idx] = np.where(np.isfinite(ex), ex, 0.0)

    # Resolve base sleeve budgets (positive sum)
    if base_sleeve_budgets is not None:
        raw_b = np.array([max(0.0, float(base_sleeve_budgets.get(s, 0.0))) for s in sleeve_names], dtype=float)
        if float(np.sum(raw_b)) <= _EPS:
            raise ValueError("base_sleeve_budgets must have positive sum across provided sleeves")
        base_b = raw_b
    else:
        base_b = np.ones(n_sleeves, dtype=float)

    # 2. Strictly causal 4-state market regime classification
    probs, regime_labels = _classify_regime_causal_arrays(
        mkt_arr,
        rv_window=cfg.realized_vol_window,
        trend_window=cfg.trend_window,
        stress_vol_z=cfg.stress_vol_z,
        vol_baseline_window=cfg.vol_baseline_window,
        prob_ema_alpha=cfg.regime_prob_ema_alpha,
    )

    # Build (T, K) static budget matrix and regime-tilted budget matrix
    alloc_static = np.broadcast_to(base_b[None, :], (t_len, n_sleeves)).copy()
    tilt_mat = np.zeros((len(REGIMES), n_sleeves), dtype=float)
    for r_i, reg in enumerate(REGIMES):
        for s_i, s_name in enumerate(sleeve_names):
            arch = _match_superstack_archetype(s_name)
            tilt_mat[r_i, s_i] = float(SUPERSTACK_ARCHETYPE_TILTS[arch][reg])

    alloc_regime = np.zeros((t_len, n_sleeves), dtype=float)
    for t in range(t_len):
        mult_t = probs[t] @ tilt_mat  # (n_sleeves,)
        raw_t = base_b * mult_t
        # Preserve total budget scale comparable to base_b so tilt is pure reallocation
        sum_raw = float(np.sum(raw_t))
        sum_base = float(np.sum(base_b))
        alloc_regime[t] = raw_t * (sum_base / sum_raw) if sum_raw > _EPS else base_b.copy()

    one_way_cost = (cfg.taker_fee_bp + cfg.half_spread_bp) * 1e-4 * cfg.cost_mult

    # 3. Exact telescoping chain S0 -> S1 -> S2 -> S3
    # S0: Static budgets, UNNETTED (siloed external turnover per sleeve)
    s0 = _simulate_superstack_stage(
        rets, fund, sleeve_w_3d, sleeve_extra_2d, alloc_static,
        use_netting=False, max_coin=cfg.max_coin, max_gross=cfg.max_gross,
        max_net=cfg.max_net, one_way_cost=one_way_cost,
    )
    # S1: Static budgets + Central-Book Internal Netting
    s1 = _simulate_superstack_stage(
        rets, fund, sleeve_w_3d, sleeve_extra_2d, alloc_static,
        use_netting=True, max_coin=cfg.max_coin, max_gross=cfg.max_gross,
        max_net=cfg.max_net, one_way_cost=one_way_cost,
    )
    # S2: Internal Netting + Causal 4-State Regime Tilt
    s2 = _simulate_superstack_stage(
        rets, fund, sleeve_w_3d, sleeve_extra_2d, alloc_regime,
        use_netting=True, max_coin=cfg.max_coin, max_gross=cfg.max_gross,
        max_net=cfg.max_net, one_way_cost=one_way_cost,
    )
    # S3: Full All-Weather Superstack (+ Online Drift & Drawdown Throttle)
    s3 = _simulate_superstack_stage(
        rets, fund, sleeve_w_3d, sleeve_extra_2d, alloc_regime,
        use_netting=True, max_coin=cfg.max_coin, max_gross=cfg.max_gross,
        max_net=cfg.max_net, one_way_cost=one_way_cost,
        dd_throttle_enabled=True, dd_start=cfg.dd_start, dd_hard=cfg.dd_hard, dd_floor=cfg.dd_floor,
        drift_enabled=True, drift_window=cfg.drift_window, drift_min_periods=cfg.drift_min_periods,
        drift_z_cut=cfg.drift_z_cut, drift_dd_start=cfg.drift_dd_start,
        drift_dd_hard=cfg.drift_dd_hard, drift_min_scale=cfg.drift_min_scale,
    )

    unnetted_to_tot = float(np.sum(s3["siloed_to"]))
    netted_to_tot = float(np.sum(s3["netted_to"]))
    avoided_to = max(0.0, unnetted_to_tot - netted_to_tot)
    netting_eff_pct = (100.0 * avoided_to / unnetted_to_tot) if unnetted_to_tot > _EPS else 0.0
    netting_fee_savings = avoided_to * one_way_cost

    w_final = s3["netted_target"]
    max_obs_coin = float(np.max(np.abs(w_final))) if w_final.size else 0.0
    max_obs_gross = float(np.max(np.sum(np.abs(w_final), axis=1))) if t_len else 0.0
    max_obs_net = float(np.max(np.abs(np.sum(w_final, axis=1)))) if t_len else 0.0
    caps_ok = bool(
        (max_obs_coin <= cfg.max_coin + 1e-9)
        and (max_obs_gross <= cfg.max_gross + 1e-9)
        and (max_obs_net <= cfg.max_net + 1e-9)
    )

    # 4. Sleeve correlation matrix & Choueifaty-Coignard Diversification Ratio
    sr_mat = s3["sleeve_own_ret"]
    corr_dict: Dict[str, Dict[str, float]] = {}
    sds = np.std(sr_mat, axis=0, ddof=1) if t_len >= 2 else np.zeros(n_sleeves, dtype=float)
    for i, si in enumerate(sleeve_names):
        corr_dict[si] = {}
        for j, sj in enumerate(sleeve_names):
            if i == j:
                corr_dict[si][sj] = 1.0
            elif sds[i] > 1e-12 and sds[j] > 1e-12 and t_len >= 2:
                c_val = float(np.corrcoef(sr_mat[:, i], sr_mat[:, j])[0, 1])
                corr_dict[si][sj] = _clean_float(max(-1.0, min(1.0, c_val)))
            else:
                corr_dict[si][sj] = 0.0

    avg_alloc = np.mean(s3["eff_alloc"], axis=0)
    alloc_sum = float(np.sum(avg_alloc))
    w_bar = avg_alloc / alloc_sum if alloc_sum > _EPS else np.full(n_sleeves, 1.0 / n_sleeves)
    weighted_vol_sum = float(np.dot(w_bar, sds))
    blended_sleeve_ret = sr_mat @ w_bar
    port_sleeve_sd = float(np.std(blended_sleeve_ret, ddof=1)) if t_len >= 2 else 0.0
    div_ratio = (weighted_vol_sum / port_sleeve_sd) if port_sleeve_sd > 1e-12 else 1.0
    div_ratio = max(1.0, div_ratio)

    regime_counts = {r: 0 for r in REGIMES}
    for lbl in regime_labels:
        regime_counts[lbl] = regime_counts.get(lbl, 0) + 1
    regime_shares = {r: _clean_float(regime_counts[r] / float(max(t_len, 1))) for r in REGIMES}

    lever_series = {
        "internal_netting_uplift": s1["net_r"] - s0["net_r"],
        "regime_tilt_uplift": s2["net_r"] - s1["net_r"],
        "drift_drawdown_throttle_uplift": s3["net_r"] - s2["net_r"],
    }
    diagnostics = {
        "n_sleeves": int(n_sleeves),
        "sleeve_names": list(sleeve_names),
        "unnetted_gross_turnover": _clean_float(unnetted_to_tot),
        "netted_gross_turnover": _clean_float(netted_to_tot),
        "avoided_turnover": _clean_float(avoided_to),
        "netting_efficiency_pct": _clean_float(netting_eff_pct),
        "internal_netting_fee_savings": _clean_float(netting_fee_savings),
        "diversification_ratio": _clean_float(div_ratio),
        "pilot_caps_enforced": caps_ok,
        "max_observed_coin_weight": _clean_float(max_obs_coin),
        "max_observed_gross_leverage": _clean_float(max_obs_gross),
        "max_observed_net_exposure": _clean_float(max_obs_net),
        "drift_throttle_active_bars": int(s3["throttle_bars"]),
    }

    superstack_rep = _build_comparison_report(
        combo_id="apex_all_weather_superstack",
        baseline_name="unnetted_equal_stack_baseline",
        upgraded_name="apex_all_weather_superstack",
        index=index,
        columns=columns,
        base_net=s0["net_r"],
        base_gross=s0["gross_r"],
        base_to=s0["siloed_to"],
        base_cost=s0["cost_r"],
        base_fund=s0["fund_r"],
        base_weights=s0["netted_target"],
        upg_net=s3["net_r"],
        upg_gross=s3["gross_r"],
        upg_to=s3["netted_to"],
        upg_cost=s3["cost_r"],
        upg_fund=s3["fund_r"],
        upg_weights=w_final,
        lever_series=lever_series,
        diagnostics=diagnostics,
        periods_per_year=p_yr,
        min_sharpe_uplift=cfg.min_sharpe_uplift,
        max_dd_worsening_tol=cfg.max_dd_worsening_tol,
        n_trials=cfg.n_trials,
        firm_sr_sd=cfg.firm_sr_sd,
    )

    all_reports = dict(reports)
    all_reports[superstack_rep.combo_id] = superstack_rep

    # Transparent deterministic ranking across all evaluated combos
    ranking_rows: List[Dict[str, Any]] = []
    for cid, rep in all_reports.items():
        ranking_rows.append(
            {
                "combo_id": str(cid),
                "baseline_name": str(rep.baseline_name),
                "upgraded_name": str(rep.upgraded_name),
                "verdict": str(rep.verdict),
                "verdict_reasons": [str(r) for r in rep.verdict_reasons],
                "baseline_net_sharpe": _clean_float(rep.baseline_metrics.net_sharpe),
                "upgraded_net_sharpe": _clean_float(rep.upgraded_metrics.net_sharpe),
                "sharpe_delta": _clean_float(rep.sharpe_delta),
                "cumulative_pnl_uplift": _clean_float(rep.cumulative_pnl_uplift),
                "max_dd_delta": _clean_float(rep.max_dd_delta),
                "turnover_reduction_pct": _clean_float(rep.turnover_reduction_pct),
            }
        )
    ranking_rows.sort(
        key=lambda r: (
            r["verdict"] != VERDICT_KEEP,
            -r["sharpe_delta"],
            -r["cumulative_pnl_uplift"],
            r["combo_id"],
        )
    )
    for idx_rank, row in enumerate(ranking_rows, start=1):
        row["rank"] = idx_rank

    return SynergyStackResult(
        combo_reports=all_reports,
        superstack_report=superstack_rep,
        upgrade_rankings=tuple(ranking_rows),
        netted_weights=pd.DataFrame(w_final, index=index, columns=columns, dtype=float),
        sleeve_weights_history=pd.DataFrame(s3["eff_alloc"], index=index, columns=sleeve_names, dtype=float),
        unnetted_gross_turnover=_clean_float(unnetted_to_tot),
        netted_gross_turnover=_clean_float(netted_to_tot),
        avoided_turnover=_clean_float(avoided_to),
        netting_efficiency_pct=_clean_float(netting_eff_pct),
        internal_netting_fee_savings=_clean_float(netting_fee_savings),
        max_observed_coin_weight=_clean_float(max_obs_coin),
        max_observed_gross_leverage=_clean_float(max_obs_gross),
        max_observed_net_exposure=_clean_float(max_obs_net),
        pilot_caps_enforced=caps_ok,
        correlation_matrix=corr_dict,
        diversification_ratio=_clean_float(div_ratio),
        regime_shares=regime_shares,
        drift_throttle_active_bars=int(s3["throttle_bars"]),
        advisory_only=True,
    )


__all__ = [
    "HL_PERP_TAKER_BP",
    "HL_PERP_MAKER_BP",
    "HL_SPOT_TAKER_BP",
    "HL_SPOT_MAKER_BP",
    "HL_SLIP_LARGE_BP",
    "HL_SLIP_SMALL_BP",
    "BUILDER_STANDARD_TAKER_BP",
    "BUILDER_GROWTH_TAKER_BP",
    "BUILDER_WEEKEND_SLIP_BP",
    "PILOT_MAX_COIN",
    "PILOT_MAX_GROSS",
    "PILOT_MAX_NET",
    "PILOT_MAX_DD",
    "FIRM_REGISTRY_TRIALS",
    "FIRM_SR_SD",
    "VERDICT_KEEP",
    "VERDICT_REJECT",
    "REGIMES",
    "SUPERSTACK_ARCHETYPE_TILTS",
    "PerformanceSummary",
    "UpgradeComparisonReport",
    "SynergyStackResult",
    "CarryV2Config",
    "WeekendFadeV2Config",
    "TrendV2Config",
    "UnlockV2Config",
    "SuperstackConfig",
    "to_json_safe",
    "extract_weekend_fade_events_causal",
    "evaluate_carry_v2_upgrade_causal",
    "evaluate_weekend_fade_v2_causal",
    "evaluate_trend_v2_causal",
    "evaluate_unlock_v2_causal",
    "run_all_weather_superstack_audit",
]
