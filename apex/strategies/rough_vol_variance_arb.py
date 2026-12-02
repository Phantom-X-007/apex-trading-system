"""Rough-Volatility Hurst Exponent, Carr-Madan Model-Free Variance-Swap Replication
& Skew Term-Structure Arbitrage Engine (APEX Diamond #14).

Pure offline quantitative engine (Python stdlib + numpy + scipy only):
- Zero network calls, zero disk I/O, zero RNG, zero signing or exchange credentials.
- Strict JSON-safe outputs (finite Python primitives only; never NaN/Inf/numpy scalars).
- Strictly causal estimators and historical replay (zero lookahead; GROUND_TRUTH.md §6.5).
- Implements the formal mathematical specification in
  ``docs/pending/STRAT_ROUGH_VOL_VARIANCE_ARB.md`` per ``docs/GROUND_TRUTH.md`` §0, §5, §6.

Modules & Capabilities
----------------------
1. Gatheral-Jaisson-Rosenbaum (2018) multi-lag log-volatility variogram causal Hurst
   exponent estimator ``estimate_hurst_exponent_causal`` (and rolling causal stream
   ``estimate_hurst_series_causal`` + closed-form RFSV conditional volatility forecast
   ``forecast_rough_vol_causal``) with R^2 goodness-of-fit and ``ROUGH`` / ``BROWNIAN`` /
   ``PERSISTENT`` regime classification.
2. Exact discrete Carr-Madan (1998) / CBOE model-free fair variance-swap replication
   ``compute_carr_madan_variance_swap`` with exact static OTM option weights
   ``w_i = 2 * exp(r*T) / T * dK_i / K_i^2``, full bid/ask replication width including
   conservative Deribit/OKX/Bybit option fee caps, exact Black-76 wing-truncation error
   bounds, strike-spacing Euler-Maclaurin + ATM kink discretization error bounds, and
   wing-truncation safety warnings.
3. Rough-volatility ATM implied-volatility skew term-structure arbitrage engine
   ``detect_rough_skew_term_structure_arb`` fitting the outlier-resistant power law
   ``psi(T) = c * T^(H - 0.5)``, sizing exact ``c``-neutral calendar skew hedge ratios
   ``h = (T_f / T_b)^(H - 0.5)`` net of both legs' bid-ask spreads, and enforcing
   mandatory crash-put wing protection on all short-front-skew trades.
4. Strictly causal variance-arbitrage & rough-skew historical replay simulator
   ``simulate_variance_arb_stream_causal`` tracking fair variance strikes vs. subsequent
   realized variance, bid-ask & fee replication drag, mandatory variance tail caps,
   clock-domain freshness guards, drawdown halts, and net PnL / annualized Sharpe.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
from scipy.special import gamma as scipy_gamma

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True

DAYS_PER_YEAR: float = 365.0
BP_PER_UNIT: float = 10_000.0
VOL_PTS_PER_UNIT: float = 100.0
_SQRT_2: float = math.sqrt(2.0)
_SQRT_PI: float = math.sqrt(math.pi)
_INV_SQRT_2PI: float = 1.0 / math.sqrt(2.0 * math.pi)

# Conservative crypto options base-tier fee schedules (see docs/GROUND_TRUTH.md §1.2 & §6.2:
# options fee schedules for Deribit, OKX, and Bybit are UNVERIFIED in apex/venue_profiles.py
# and must be confirmed before any paper/live execution test).
VENUE_OPTION_FEE_PROFILES: dict[str, dict[str, float]] = {
    "deribit": {"fee_under_bp": 3.0, "fee_prem_cap": 0.125},
    "okx": {"fee_under_bp": 3.0, "fee_prem_cap": 0.070},
    "bybit": {"fee_under_bp": 3.0, "fee_prem_cap": 0.070},
    "zero": {"fee_under_bp": 0.0, "fee_prem_cap": 0.0},
}


# ---------------------------------------------------------------------------
# Internal Numerics, Validation & JSON-Safety Helpers
# ---------------------------------------------------------------------------


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float, np.integer, np.floating))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _require_finite(value: Any, name: str) -> float:
    if not _is_finite_number(value):
        raise ValueError(f"{name} must be a finite real number, got {value!r}")
    return float(value)


def _require_positive(value: Any, name: str) -> float:
    val = _require_finite(value, name)
    if val <= 0.0:
        raise ValueError(f"{name} must be strictly positive, got {val!r}")
    return val


def _require_non_negative(value: Any, name: str) -> float:
    val = _require_finite(value, name)
    if val < 0.0:
        raise ValueError(f"{name} must be non-negative, got {val!r}")
    return val


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) * _INV_SQRT_2PI


def _to_json_safe(obj: Any) -> Any:
    """Recursively convert nested containers into strict JSON-safe Python primitives."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        val = float(obj)
        if not math.isfinite(val):
            raise ValueError(f"Non-finite float encountered in JSON serialization: {val!r}")
        return val
    if isinstance(obj, np.ndarray):
        return [_to_json_safe(item) for item in obj.tolist()]
    if isinstance(obj, Mapping):
        return {str(k): _to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_json_safe(item) for item in obj]
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _to_json_safe(obj.to_dict())
    raise TypeError(f"Unsupported type for JSON-safe output: {type(obj).__name__}")


def _venue_option_fee(
    forward: float,
    option_price: float,
    fee_under_bp: float,
    fee_prem_cap: float,
) -> float:
    """Conservative crypto option fee per 1-coin contract capped at a fraction of premium."""
    if option_price <= 0.0 or fee_under_bp <= 0.0 or fee_prem_cap <= 0.0:
        return 0.0
    return float(min((fee_under_bp / BP_PER_UNIT) * forward, fee_prem_cap * option_price))


# ---------------------------------------------------------------------------
# Public Dataclasses (Strictly Validated & JSON-Safe)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OptionStripQuote:
    """Single European option quote in a listed strike strip (USD per 1-coin contract)."""

    strike: float
    is_call: bool
    bid: float
    ask: float
    mid: float | None = None
    iv: float | None = None
    volume: float = 0.0
    open_interest: float = 0.0

    def __post_init__(self) -> None:
        strike_f = _require_positive(self.strike, "strike")
        call_b = bool(self.is_call)
        bid_f = _require_non_negative(self.bid, "bid")
        ask_f = _require_non_negative(self.ask, "ask")
        if ask_f + 1.0e-12 < bid_f:
            raise ValueError(f"ask ({ask_f}) must be >= bid ({bid_f}) at strike {strike_f}")
        if ask_f < bid_f:
            ask_f = bid_f
        if self.mid is None:
            mid_f = 0.5 * (bid_f + ask_f)
        else:
            mid_f = _require_non_negative(self.mid, "mid")
            if mid_f < bid_f - 1.0e-12 or mid_f > ask_f + 1.0e-12:
                raise ValueError(
                    f"mid ({mid_f}) must lie within [bid, ask] = [{bid_f}, {ask_f}]"
                )
        iv_f = _require_positive(self.iv, "iv") if self.iv is not None else None
        vol_f = _require_non_negative(self.volume, "volume")
        oi_f = _require_non_negative(self.open_interest, "open_interest")

        object.__setattr__(self, "strike", strike_f)
        object.__setattr__(self, "is_call", call_b)
        object.__setattr__(self, "bid", bid_f)
        object.__setattr__(self, "ask", ask_f)
        object.__setattr__(self, "mid", mid_f)
        object.__setattr__(self, "iv", iv_f)
        object.__setattr__(self, "volume", vol_f)
        object.__setattr__(self, "open_interest", oi_f)

    def to_dict(self) -> dict[str, Any]:
        return _to_json_safe(asdict(self))

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "OptionStripQuote":
        return cls(
            strike=float(data["strike"]),
            is_call=bool(data["is_call"]),
            bid=float(data["bid"]),
            ask=float(data["ask"]),
            mid=(None if data.get("mid") is None else float(data["mid"])),
            iv=(None if data.get("iv") is None else float(data["iv"])),
            volume=float(data.get("volume", 0.0)),
            open_interest=float(data.get("open_interest", 0.0)),
        )


@dataclass(frozen=True)
class VarianceSwapReplication:
    """Exact discrete Carr-Madan model-free fair variance-swap replication output."""

    forward_price: float
    time_to_expiry_yr: float
    rate: float
    k0_strike: float
    fair_var_ann: float
    fair_vol_ann: float
    bid_var_ann: float
    bid_vol_ann: float
    ask_var_ann: float
    ask_vol_ann: float
    replication_spread_ann: float
    replication_spread_vol_pts: float
    quote_spread_vol_pts: float
    fee_drag_vol_pts: float
    atm_adjustment_var: float
    n_strikes: int
    k_min: float
    k_max: float
    left_wing_sd: float
    right_wing_sd: float
    wing_truncation_error_var: float
    wing_truncation_error_vol_pts: float
    strike_spacing_error_var: float
    strike_spacing_error_vol_pts: float
    total_discretization_error_vol_pts: float
    wing_truncation_warning: bool
    wing_truncation_reasons: tuple[str, ...]
    venue: str
    fee_under_bp: float
    fee_prem_cap: float
    weights: tuple[dict[str, Any], ...]

    def __post_init__(self) -> None:
        _require_positive(self.forward_price, "forward_price")
        _require_positive(self.time_to_expiry_yr, "time_to_expiry_yr")
        _require_finite(self.rate, "rate")
        _require_positive(self.k0_strike, "k0_strike")
        _require_non_negative(self.fair_var_ann, "fair_var_ann")
        _require_non_negative(self.fair_vol_ann, "fair_vol_ann")
        _require_non_negative(self.bid_var_ann, "bid_var_ann")
        _require_non_negative(self.bid_vol_ann, "bid_vol_ann")
        _require_non_negative(self.ask_var_ann, "ask_var_ann")
        _require_non_negative(self.ask_vol_ann, "ask_vol_ann")
        _require_non_negative(self.replication_spread_ann, "replication_spread_ann")
        _require_non_negative(self.replication_spread_vol_pts, "replication_spread_vol_pts")
        _require_non_negative(self.quote_spread_vol_pts, "quote_spread_vol_pts")
        _require_non_negative(self.fee_drag_vol_pts, "fee_drag_vol_pts")
        _require_non_negative(self.atm_adjustment_var, "atm_adjustment_var")
        _require_non_negative(self.left_wing_sd, "left_wing_sd")
        _require_non_negative(self.right_wing_sd, "right_wing_sd")
        _require_non_negative(self.wing_truncation_error_var, "wing_truncation_error_var")
        _require_non_negative(self.wing_truncation_error_vol_pts, "wing_truncation_error_vol_pts")
        _require_non_negative(self.strike_spacing_error_var, "strike_spacing_error_var")
        _require_non_negative(self.strike_spacing_error_vol_pts, "strike_spacing_error_vol_pts")
        _require_non_negative(
            self.total_discretization_error_vol_pts, "total_discretization_error_vol_pts"
        )

    def to_dict(self) -> dict[str, Any]:
        return _to_json_safe(asdict(self))


@dataclass(frozen=True)
class RoughVolEstimate:
    """Strictly causal Gatheral-Jaisson-Rosenbaum multi-lag variogram Hurst estimate."""

    hurst_h: float
    hurst_raw: float
    r2: float
    regime: str
    vol_of_vol: float
    skew_power_exponent: float
    n_obs: int
    valid_lags: tuple[int, ...]
    q_orders: tuple[float, ...]
    zeta_by_q: dict[str, float]
    hurst_by_q: dict[str, float]
    r2_by_q: dict[str, float]
    variogram: dict[str, dict[str, float]]
    is_valid: bool

    def __post_init__(self) -> None:
        h = _require_finite(self.hurst_h, "hurst_h")
        if not (0.0 < h < 1.0):
            raise ValueError(f"hurst_h must lie strictly in (0, 1), got {h!r}")
        _require_finite(self.hurst_raw, "hurst_raw")
        r2 = _require_finite(self.r2, "r2")
        if not (0.0 <= r2 <= 1.0):
            raise ValueError(f"r2 must lie in [0, 1], got {r2!r}")
        if self.regime not in ("ROUGH", "BROWNIAN", "PERSISTENT"):
            raise ValueError(f"regime must be ROUGH, BROWNIAN, or PERSISTENT, got {self.regime!r}")
        _require_non_negative(self.vol_of_vol, "vol_of_vol")
        _require_finite(self.skew_power_exponent, "skew_power_exponent")

    def to_dict(self) -> dict[str, Any]:
        return _to_json_safe(asdict(self))


@dataclass(frozen=True)
class SkewTermStructureArb:
    """Rough-volatility ATM skew term-structure power-law dislocation & hedged trade structure."""

    hurst_h: float
    theoretical_exponent: float
    implied_exponent: float
    implied_hurst_h: float
    fitted_c: float
    power_law_r2: float
    signal: str
    front_tte_yr: float
    back_tte_yr: float
    front_tte_days: float
    back_tte_days: float
    front_observed_skew: float
    front_fair_skew: float
    back_observed_skew: float
    back_fair_skew: float
    calendar_hedge_ratio: float
    gross_dislocation_skew: float
    relative_dislocation: float
    replication_cost_skew: float
    net_edge_skew: float
    dislocation_zscore: float
    crash_wing_hedge_required: bool
    crash_wing_spec: dict[str, Any]
    trade_legs: tuple[dict[str, Any], ...]
    tenor_diagnostics: tuple[dict[str, Any], ...]

    def __post_init__(self) -> None:
        h = _require_finite(self.hurst_h, "hurst_h")
        if not (0.0 < h < 1.0):
            raise ValueError(f"hurst_h must lie strictly in (0, 1), got {h!r}")
        if self.signal not in ("SELL_FRONT_BUY_BACK_SKEW", "BUY_FRONT_SELL_BACK_SKEW", "FLAT"):
            raise ValueError(f"Invalid skew arb signal: {self.signal!r}")
        _require_positive(self.fitted_c, "fitted_c")
        _require_positive(self.front_tte_yr, "front_tte_yr")
        _require_positive(self.back_tte_yr, "back_tte_yr")
        _require_positive(self.calendar_hedge_ratio, "calendar_hedge_ratio")
        _require_non_negative(self.replication_cost_skew, "replication_cost_skew")
        _require_non_negative(self.net_edge_skew, "net_edge_skew")
        _require_finite(self.gross_dislocation_skew, "gross_dislocation_skew")
        _require_finite(self.relative_dislocation, "relative_dislocation")
        _require_finite(self.dislocation_zscore, "dislocation_zscore")

    def to_dict(self) -> dict[str, Any]:
        return _to_json_safe(asdict(self))


@dataclass(frozen=True)
class VarianceArbConfig:
    """Configuration for strictly causal rough-vol variance-swap & skew replay."""

    initial_equity_usd: float = 100_000.0
    vega_risk_frac: float = 0.0020          # 0.20% of equity per 1 vol point move
    skew_risk_frac: float = 0.0050          # 0.50% of equity per 1.0 skew-unit move
    hurst_window: int = 120
    min_history: int = 24
    hurst_lags: tuple[int, ...] = (1, 2, 4, 8, 16)
    hurst_q_orders: tuple[float, ...] = (1.0, 2.0)
    forecast_horizon: int = 1
    venue: str = "deribit"
    fee_under_bp: float | None = None
    fee_prem_cap: float | None = None
    var_cap_multiplier: float = 2.5         # Mandatory crash-wing cap at 2.5x fair strike
    min_wing_cap_cost_vol: float = 0.005    # Minimum 0.50 vol pts insurance cost for short var
    wing_cap_trunc_mult: float = 1.0        # Extra wing-cap surcharge per vol pt of wing truncation
    min_vrp_edge_vol: float = 0.015         # Minimum 1.5 vol pts net edge to enter variance swap
    vrp_scale_vol: float = 0.08             # Smooth sizing saturation scale (8 vol pts -> 1.0x)
    crash_rv_spike_ratio: float = 1.75      # Block short variance if RV >= 1.75x trailing median
    max_drawdown_halt: float = 0.10         # 10% drawdown halt (GROUND_TRUTH.md §4 mainnet pilot)
    skew_bid_ask_spread: float = 0.04
    skew_min_net_edge: float = 0.02
    skew_min_rel_dislocation: float = 0.10
    skew_min_zscore: float = 2.0
    max_quote_age_ms: float = 30_000.0      # Clock-domain freshness guard (GROUND_TRUTH.md §6.1)
    period_dt_yr: float | None = None       # Optional sub-period holding fraction dt / T
    periods_per_year: float = DAYS_PER_YEAR

    def __post_init__(self) -> None:
        _require_positive(self.initial_equity_usd, "initial_equity_usd")
        _require_positive(self.vega_risk_frac, "vega_risk_frac")
        _require_non_negative(self.skew_risk_frac, "skew_risk_frac")
        if self.hurst_window < 4:
            raise ValueError(f"hurst_window must be >= 4, got {self.hurst_window!r}")
        if self.min_history < 4 or self.min_history > self.hurst_window:
            raise ValueError(
                f"min_history must lie in [4, hurst_window], got {self.min_history!r}"
            )
        if self.forecast_horizon < 1:
            raise ValueError(f"forecast_horizon must be >= 1, got {self.forecast_horizon!r}")
        if self.var_cap_multiplier <= 1.0:
            raise ValueError(
                f"var_cap_multiplier must be > 1.0, got {self.var_cap_multiplier!r}"
            )
        _require_non_negative(self.min_wing_cap_cost_vol, "min_wing_cap_cost_vol")
        _require_non_negative(self.wing_cap_trunc_mult, "wing_cap_trunc_mult")
        _require_non_negative(self.min_vrp_edge_vol, "min_vrp_edge_vol")
        _require_positive(self.vrp_scale_vol, "vrp_scale_vol")
        _require_positive(self.crash_rv_spike_ratio, "crash_rv_spike_ratio")
        dd = _require_positive(self.max_drawdown_halt, "max_drawdown_halt")
        if dd >= 1.0:
            raise ValueError(f"max_drawdown_halt must lie in (0, 1), got {dd!r}")
        _require_non_negative(self.skew_bid_ask_spread, "skew_bid_ask_spread")
        _require_non_negative(self.skew_min_net_edge, "skew_min_net_edge")
        _require_non_negative(self.skew_min_rel_dislocation, "skew_min_rel_dislocation")
        _require_non_negative(self.skew_min_zscore, "skew_min_zscore")
        _require_non_negative(self.max_quote_age_ms, "max_quote_age_ms")
        if self.period_dt_yr is not None:
            _require_positive(self.period_dt_yr, "period_dt_yr")
        _require_positive(self.periods_per_year, "periods_per_year")

    def to_dict(self) -> dict[str, Any]:
        return _to_json_safe(asdict(self))


def _coerce_variance_arb_config(
    config: VarianceArbConfig | Mapping[str, Any] | None,
) -> VarianceArbConfig:
    if config is None:
        return VarianceArbConfig()
    if isinstance(config, VarianceArbConfig):
        return config
    if isinstance(config, Mapping):
        raw = dict(config)
        if "hurst_lags" in raw and not isinstance(raw["hurst_lags"], tuple):
            raw["hurst_lags"] = tuple(int(x) for x in raw["hurst_lags"])
        if "hurst_q_orders" in raw and not isinstance(raw["hurst_q_orders"], tuple):
            raw["hurst_q_orders"] = tuple(float(x) for x in raw["hurst_q_orders"])
        return VarianceArbConfig(**raw)
    raise TypeError(
        f"config must be VarianceArbConfig, mapping, or None, got {type(config).__name__}"
    )


# ---------------------------------------------------------------------------
# 1. Gatheral-Jaisson-Rosenbaum Causal Hurst Exponent & RFSV Vol Forecast
# ---------------------------------------------------------------------------


def _gaussian_abs_moment(q: float) -> float:
    """Exact E[|Z|^q] for Z ~ N(0, 1): 2^(q/2) * Gamma((q + 1)/2) / sqrt(pi)."""
    return float((2.0 ** (0.5 * q)) * float(scipy_gamma(0.5 * (q + 1.0))) / _SQRT_PI)


def estimate_hurst_exponent_causal(
    rv_series: Sequence[float] | np.ndarray,
    lags: Sequence[int] = (1, 2, 4, 8, 16),
    q_orders: Sequence[float] = (1.0, 2.0),
    *,
    as_of_idx: int | None = None,
    window: int | None = None,
    rough_threshold: float = 0.40,
    persistent_threshold: float = 0.60,
) -> RoughVolEstimate:
    """Strictly causal Gatheral-Jaisson-Rosenbaum multi-lag variogram Hurst estimator.

    Computes sample q-th order log-volatility structure functions strictly from
    observations ``<= as_of_idx`` (default: end of ``rv_series``):

        m(q, delta) = mean_{s >= delta}(|ln(sigma_s) - ln(sigma_{s - delta})|^q)
                    ~ C_q * nu^q * delta^(q * H)

    and estimates ``H`` via OLS regression of ``ln m(q, delta)`` on ``ln delta``
    across all requested moment orders ``q_orders``.

    Causality Guarantee:
        Slices ``rv_series`` to ``[start_idx : end_idx + 1]`` BEFORE reading or
        validating any entry beyond ``as_of_idx``, guaranteeing bit-for-bit
        invariance under any mutation or truncation of future values ``> as_of_idx``.
    """
    total_len = len(rv_series)
    if total_len == 0:
        raise ValueError("rv_series must be non-empty")

    if as_of_idx is None:
        end_idx = total_len - 1
    else:
        if isinstance(as_of_idx, bool) or not isinstance(as_of_idx, (int, np.integer)):
            raise TypeError(f"as_of_idx must be an integer or None, got {as_of_idx!r}")
        end_idx = int(as_of_idx)
        if end_idx < 0 or end_idx >= total_len:
            raise ValueError(f"as_of_idx {end_idx} out of bounds for length {total_len}")

    if window is None:
        start_idx = 0
    else:
        if isinstance(window, bool) or not isinstance(window, (int, np.integer)) or int(window) < 1:
            raise ValueError(f"window must be a positive integer or None, got {window!r}")
        start_idx = max(0, end_idx - int(window) + 1)

    if not (0.0 < rough_threshold < persistent_threshold < 1.0):
        raise ValueError(
            "Thresholds must satisfy 0 < rough_threshold < persistent_threshold < 1"
        )

    # Validate lags and q_orders before computation.
    clean_lags_set: set[int] = set()
    for lag in lags:
        if isinstance(lag, bool) or not isinstance(lag, (int, np.integer)) or int(lag) < 1:
            raise ValueError(f"All lags must be positive integers, got {lag!r}")
        clean_lags_set.add(int(lag))
    sorted_lags = tuple(sorted(clean_lags_set))
    if len(sorted_lags) < 2:
        raise ValueError("lags must contain at least 2 distinct positive integers")

    clean_qs: list[float] = []
    for q in q_orders:
        qf = _require_positive(q, "q_order")
        if qf not in clean_qs:
            clean_qs.append(qf)
    q_tuple = tuple(clean_qs)
    if len(q_tuple) == 0:
        raise ValueError("q_orders must be non-empty")

    # Strictly causal extraction: entries strictly after end_idx are never read.
    causal_arr = np.asarray(rv_series[start_idx : end_idx + 1], dtype=np.float64)
    if causal_arr.ndim != 1:
        raise ValueError("rv_series must be 1D")
    if not (np.all(np.isfinite(causal_arr)) and np.all(causal_arr > 0.0)):
        raise ValueError("All realized volatility observations in causal window must be finite and > 0")

    n_obs = int(causal_arr.size)
    valid_lags = tuple(lag for lag in sorted_lags if n_obs - lag >= 2)
    if len(valid_lags) < 2:
        return RoughVolEstimate(
            hurst_h=0.5,
            hurst_raw=0.5,
            r2=0.0,
            regime="BROWNIAN",
            vol_of_vol=0.0,
            skew_power_exponent=0.0,
            n_obs=n_obs,
            valid_lags=valid_lags,
            q_orders=q_tuple,
            zeta_by_q={},
            hurst_by_q={},
            r2_by_q={},
            variogram={},
            is_valid=False,
        )

    log_rv = np.log(causal_arr)
    x = np.log(np.asarray(valid_lags, dtype=np.float64))
    x_mean = float(np.mean(x))
    dx = x - x_mean
    sxx = float(np.dot(dx, dx))

    zeta_by_q: dict[str, float] = {}
    hurst_by_q: dict[str, float] = {}
    r2_by_q: dict[str, float] = {}
    variogram: dict[str, dict[str, float]] = {}
    nu_estimates: list[float] = []

    degenerate = False
    for q in q_tuple:
        q_key = f"{q:g}"
        m_vals: list[float] = []
        lag_map: dict[str, float] = {}
        for lag in valid_lags:
            abs_inc = np.abs(log_rv[lag:] - log_rv[:-lag])
            m_ql = float(np.mean(abs_inc ** q))
            lag_map[str(lag)] = m_ql
            m_vals.append(m_ql)
        variogram[q_key] = lag_map

        if any(val <= 1.0e-30 for val in m_vals):
            degenerate = True
            zeta_by_q[q_key] = 0.0
            hurst_by_q[q_key] = 0.5
            r2_by_q[q_key] = 0.0
            continue

        y = np.log(np.asarray(m_vals, dtype=np.float64))
        y_mean = float(np.mean(y))
        dy = y - y_mean
        slope = float(np.dot(dx, dy) / sxx)
        intercept = float(y_mean - slope * x_mean)

        y_hat = intercept + slope * x
        sst = float(np.dot(dy, dy))
        sse = float(np.dot(y - y_hat, y - y_hat))
        r2_q = float(np.clip(1.0 - sse / sst, 0.0, 1.0)) if sst > 1.0e-15 else 0.0

        h_q = slope / q
        c_q = _gaussian_abs_moment(q)
        nu_q = math.exp(max(-50.0, min(50.0, (intercept - math.log(c_q)) / q)))

        zeta_by_q[q_key] = slope
        hurst_by_q[q_key] = h_q
        r2_by_q[q_key] = r2_q
        nu_estimates.append(nu_q)

    if degenerate or not nu_estimates:
        return RoughVolEstimate(
            hurst_h=0.5,
            hurst_raw=0.5,
            r2=0.0,
            regime="BROWNIAN",
            vol_of_vol=0.0,
            skew_power_exponent=0.0,
            n_obs=n_obs,
            valid_lags=valid_lags,
            q_orders=q_tuple,
            zeta_by_q=zeta_by_q,
            hurst_by_q=hurst_by_q,
            r2_by_q=r2_by_q,
            variogram=variogram,
            is_valid=False,
        )

    hurst_raw = float(np.mean(list(hurst_by_q.values())))
    hurst_h = float(np.clip(hurst_raw, 0.01, 0.99))
    r2_mean = float(np.mean(list(r2_by_q.values())))
    vol_of_vol = float(np.mean(nu_estimates))

    if hurst_h < rough_threshold:
        regime = "ROUGH"
    elif hurst_h > persistent_threshold:
        regime = "PERSISTENT"
    else:
        regime = "BROWNIAN"

    return RoughVolEstimate(
        hurst_h=hurst_h,
        hurst_raw=hurst_raw,
        r2=r2_mean,
        regime=regime,
        vol_of_vol=vol_of_vol,
        skew_power_exponent=hurst_h - 0.5,
        n_obs=n_obs,
        valid_lags=valid_lags,
        q_orders=q_tuple,
        zeta_by_q=zeta_by_q,
        hurst_by_q=hurst_by_q,
        r2_by_q=r2_by_q,
        variogram=variogram,
        is_valid=True,
    )


def estimate_hurst_series_causal(
    rv_series: Sequence[float] | np.ndarray,
    *,
    window: int | None = 120,
    lags: Sequence[int] = (1, 2, 4, 8, 16),
    q_orders: Sequence[float] = (1.0, 2.0),
    rough_threshold: float = 0.40,
    persistent_threshold: float = 0.60,
) -> list[RoughVolEstimate]:
    """Compute a full chronological sequence of strictly causal ``RoughVolEstimate`` objects."""
    n = len(rv_series)
    if n == 0:
        raise ValueError("rv_series must be non-empty")
    return [
        estimate_hurst_exponent_causal(
            rv_series,
            lags=lags,
            q_orders=q_orders,
            as_of_idx=idx,
            window=window,
            rough_threshold=rough_threshold,
            persistent_threshold=persistent_threshold,
        )
        for idx in range(n)
    ]


def forecast_rough_vol_causal(
    rv_series: Sequence[float] | np.ndarray,
    hurst_h: float,
    *,
    horizon: int = 1,
    vol_of_vol: float = 0.0,
    as_of_idx: int | None = None,
    max_lags: int = 120,
) -> dict[str, float]:
    """Closed-form causal RFSV conditional realized-volatility forecast (Gatheral et al. 2018 §5.1).

    For rough volatility (``H < 0.5``), predicts ``E[ln sigma_{t+Delta} | F_t]`` via the
    normalized power-law kernel weighting past causal log-volatilities ``<= t``, converging
    continuously to the exact Brownian martingale predictor ``ln sigma_t`` as ``H -> 0.5^-``.
    Adds the bounded conditional variance Jensen adjustment to return ``forecast_var_ann``
    and ``forecast_vol_ann``.
    """
    total_len = len(rv_series)
    if total_len == 0:
        raise ValueError("rv_series must be non-empty")
    h = _require_finite(hurst_h, "hurst_h")
    if not (0.0 < h < 1.0):
        raise ValueError(f"hurst_h must lie strictly in (0, 1), got {h!r}")
    if isinstance(horizon, bool) or not isinstance(horizon, (int, np.integer)) or int(horizon) < 1:
        raise ValueError(f"horizon must be a positive integer, got {horizon!r}")
    delta = float(int(horizon))
    nu = _require_non_negative(vol_of_vol, "vol_of_vol")

    end_idx = (total_len - 1) if as_of_idx is None else int(as_of_idx)
    if end_idx < 0 or end_idx >= total_len:
        raise ValueError(f"as_of_idx {end_idx} out of bounds for length {total_len}")
    start_idx = max(0, end_idx - max(1, int(max_lags)) + 1)

    causal_arr = np.asarray(rv_series[start_idx : end_idx + 1], dtype=np.float64)
    if not (np.all(np.isfinite(causal_arr)) and np.all(causal_arr > 0.0)):
        raise ValueError("All realized volatility values in causal window must be finite and > 0")

    log_rv_rev = np.log(causal_arr)[::-1]  # index 0 is time t, index j is t - j
    m = int(log_rv_rev.size)

    if h < 0.499 and m > 1:
        # Exact singular-pole integral on [0, 0.5] for j=0, midpoint kernel for j >= 1.
        weights = np.empty(m, dtype=np.float64)
        weights[0] = (0.5 ** (0.5 - h)) / (delta * (0.5 - h))
        j_idx = np.arange(1, m, dtype=np.float64)
        weights[1:] = 1.0 / ((j_idx + delta) * (j_idx ** (h + 0.5)))
        weights /= float(np.sum(weights))
        pred_log_vol = float(np.dot(weights, log_rv_rev))
        c_rfsv = float(
            scipy_gamma(1.5 - h) / (scipy_gamma(h + 0.5) * scipy_gamma(2.0 - 2.0 * h))
        )
    else:
        pred_log_vol = float(log_rv_rev[0])
        c_rfsv = 1.0

    cond_log_var = float(min(0.25, max(0.0, c_rfsv * (nu * nu) * (delta ** (2.0 * h)))))
    forecast_var = float(math.exp(2.0 * pred_log_vol + 2.0 * cond_log_var))
    forecast_vol = float(math.sqrt(forecast_var))

    return _to_json_safe(
        {
            "forecast_log_vol": pred_log_vol,
            "cond_log_vol_var": cond_log_var,
            "forecast_var_ann": forecast_var,
            "forecast_vol_ann": forecast_vol,
            "spot_rv_ann": float(causal_arr[-1]),
        }
    )


# ---------------------------------------------------------------------------
# 2. Exact Discrete Carr-Madan Model-Free Fair Variance-Swap Replication
# ---------------------------------------------------------------------------


def _coerce_option_quote(item: OptionStripQuote | Mapping[str, Any]) -> OptionStripQuote:
    if isinstance(item, OptionStripQuote):
        return item
    if isinstance(item, Mapping):
        return OptionStripQuote.from_mapping(item)
    raise TypeError(f"Expected OptionStripQuote or mapping, got {type(item).__name__}")


def _bs_left_wing_truncation_var(
    forward: float,
    k_min: float,
    tte_yr: float,
    sigma_left: float,
) -> float:
    """Exact Black-76 omitted left-tail Carr-Madan variance: (2*e^{rT}/T) * int_0^{K_min} P(K)/K^2 dK."""
    if sigma_left <= 1.0e-12:
        return 0.0
    vol_sqt = sigma_left * math.sqrt(tte_yr)
    k_log = math.log(k_min / forward)
    d1 = (-k_log + 0.5 * vol_sqt * vol_sqt) / vol_sqt
    d2 = d1 - vol_sqt
    val = (2.0 / tte_yr) * (
        (forward / k_min) * _norm_cdf(-d1)
        + (k_log + 0.5 * vol_sqt * vol_sqt - 1.0) * _norm_cdf(-d2)
        + vol_sqt * _norm_pdf(d2)
    )
    return float(max(0.0, val))


def _bs_right_wing_truncation_var(
    forward: float,
    k_max: float,
    tte_yr: float,
    sigma_right: float,
) -> float:
    """Exact Black-76 omitted right-tail Carr-Madan variance: (2*e^{rT}/T) * int_{K_max}^inf C(K)/K^2 dK."""
    if sigma_right <= 1.0e-12:
        return 0.0
    vol_sqt = sigma_right * math.sqrt(tte_yr)
    k_log = math.log(k_max / forward)
    d1 = (-k_log + 0.5 * vol_sqt * vol_sqt) / vol_sqt
    d2 = d1 - vol_sqt
    val = (2.0 / tte_yr) * (
        (forward / k_max) * _norm_cdf(d1)
        + (k_log + 0.5 * vol_sqt * vol_sqt - 1.0) * _norm_cdf(d2)
        - vol_sqt * _norm_pdf(d2)
    )
    return float(max(0.0, val))


def compute_carr_madan_variance_swap(
    quotes: Sequence[OptionStripQuote | Mapping[str, Any]],
    forward_price: float,
    time_to_expiry_yr: float,
    rate: float = 0.0,
    *,
    venue: str = "deribit",
    fee_under_bp: float | None = None,
    fee_prem_cap: float | None = None,
    min_wing_sd_warn: float = 2.5,
    max_trunc_error_vol_pts_warn: float = 0.50,
) -> VarianceSwapReplication:
    """Compute exact discrete Carr-Madan model-free fair variance-swap volatility & bounds.

    Implements:
        sigma_var^2(T) = (2 * exp(r*T) / T) * sum_i (dK_i / K_i^2) * Q(K_i)
                         - (1 / T) * (F / K_0 - 1)^2

    with exact static OTM option weights ``w_i = 2 * exp(r*T) / T * dK_i / K_i^2``,
    full bid/ask strip replication costs including venue option fee schedules,
    exact Black-76 left/right wing-truncation variance bounds, strike-spacing
    Euler-Maclaurin + ATM kink discretization error bounds, and safety warnings.
    """
    fwd = _require_positive(forward_price, "forward_price")
    tte = _require_positive(time_to_expiry_yr, "time_to_expiry_yr")
    r = _require_finite(rate, "rate")
    min_sd = _require_non_negative(min_wing_sd_warn, "min_wing_sd_warn")
    max_trunc_warn = _require_non_negative(
        max_trunc_error_vol_pts_warn, "max_trunc_error_vol_pts_warn"
    )

    venue_key = str(venue).lower()
    if venue_key not in VENUE_OPTION_FEE_PROFILES:
        raise ValueError(
            f"Unsupported venue {venue!r}; expected one of {sorted(VENUE_OPTION_FEE_PROFILES)}"
        )
    profile = VENUE_OPTION_FEE_PROFILES[venue_key]
    fee_bp = (
        profile["fee_under_bp"]
        if fee_under_bp is None
        else _require_non_negative(fee_under_bp, "fee_under_bp")
    )
    fee_cap = (
        profile["fee_prem_cap"]
        if fee_prem_cap is None
        else _require_non_negative(fee_prem_cap, "fee_prem_cap")
    )

    if len(quotes) == 0:
        raise ValueError("quotes must be non-empty")

    # Organize quotes by strike and option type, rejecting duplicates.
    by_strike: dict[float, dict[str, OptionStripQuote]] = {}
    for raw in quotes:
        q = _coerce_option_quote(raw)
        side = "call" if q.is_call else "put"
        bucket = by_strike.setdefault(q.strike, {})
        if side in bucket:
            raise ValueError(f"Duplicate {side} quote at strike {q.strike}")
        bucket[side] = q

    all_strikes = sorted(by_strike.keys())
    le_strikes = [k for k in all_strikes if k <= fwd]
    k0_strike = le_strikes[-1] if le_strikes else all_strikes[0]

    # Select strictly OTM strip: puts for K < K_0, calls for K > K_0, put/call avg at K_0.
    selected: list[dict[str, Any]] = []
    for k in all_strikes:
        bucket = by_strike[k]
        if k < k0_strike:
            opt = bucket.get("put")
            if opt is None:
                continue
            assert opt.mid is not None
            fee_bid = _venue_option_fee(fwd, opt.bid, fee_bp, fee_cap)
            fee_ask = _venue_option_fee(fwd, opt.ask, fee_bp, fee_cap)
            selected.append(
                {
                    "strike": k,
                    "option_type": "put",
                    "q_mid": opt.mid,
                    "q_bid": opt.bid,
                    "q_ask": opt.ask,
                    "fee_bid": fee_bid,
                    "fee_ask": fee_ask,
                    "iv": opt.iv,
                }
            )
        elif k > k0_strike:
            opt = bucket.get("call")
            if opt is None:
                continue
            assert opt.mid is not None
            fee_bid = _venue_option_fee(fwd, opt.bid, fee_bp, fee_cap)
            fee_ask = _venue_option_fee(fwd, opt.ask, fee_bp, fee_cap)
            selected.append(
                {
                    "strike": k,
                    "option_type": "call",
                    "q_mid": opt.mid,
                    "q_bid": opt.bid,
                    "q_ask": opt.ask,
                    "fee_bid": fee_bid,
                    "fee_ask": fee_ask,
                    "iv": opt.iv,
                }
            )
        else:
            put_opt = bucket.get("put")
            call_opt = bucket.get("call")
            if put_opt is not None and call_opt is not None:
                assert put_opt.mid is not None and call_opt.mid is not None
                q_mid = 0.5 * (put_opt.mid + call_opt.mid)
                q_bid = 0.5 * (put_opt.bid + call_opt.bid)
                q_ask = 0.5 * (put_opt.ask + call_opt.ask)
                fee_bid = 0.5 * (
                    _venue_option_fee(fwd, put_opt.bid, fee_bp, fee_cap)
                    + _venue_option_fee(fwd, call_opt.bid, fee_bp, fee_cap)
                )
                fee_ask = 0.5 * (
                    _venue_option_fee(fwd, put_opt.ask, fee_bp, fee_cap)
                    + _venue_option_fee(fwd, call_opt.ask, fee_bp, fee_cap)
                )
                if put_opt.iv is not None and call_opt.iv is not None:
                    iv_val: float | None = 0.5 * (put_opt.iv + call_opt.iv)
                else:
                    iv_val = put_opt.iv if put_opt.iv is not None else call_opt.iv
                selected.append(
                    {
                        "strike": k,
                        "option_type": "put_call_avg",
                        "q_mid": q_mid,
                        "q_bid": q_bid,
                        "q_ask": q_ask,
                        "fee_bid": fee_bid,
                        "fee_ask": fee_ask,
                        "iv": iv_val,
                    }
                )
            else:
                opt = put_opt if put_opt is not None else call_opt
                assert opt is not None and opt.mid is not None
                fee_bid = _venue_option_fee(fwd, opt.bid, fee_bp, fee_cap)
                fee_ask = _venue_option_fee(fwd, opt.ask, fee_bp, fee_cap)
                selected.append(
                    {
                        "strike": k,
                        "option_type": "put" if put_opt is not None else "call",
                        "q_mid": opt.mid,
                        "q_bid": opt.bid,
                        "q_ask": opt.ask,
                        "fee_bid": fee_bid,
                        "fee_ask": fee_ask,
                        "iv": opt.iv,
                    }
                )

    n_strikes = len(selected)
    if n_strikes < 2:
        raise ValueError(
            f"At least 2 distinct OTM strikes are required for Carr-Madan replication, got {n_strikes}"
        )

    strikes = [row["strike"] for row in selected]
    prefactor = (2.0 * math.exp(r * tte)) / tte

    # Compute exact discrete strike spacing dK_i and static weights w_i.
    weights_out: list[dict[str, Any]] = []
    sum_mid = 0.0
    sum_quote_bid = 0.0
    sum_quote_ask = 0.0
    sum_allin_bid = 0.0
    sum_allin_ask = 0.0
    dks: list[float] = []
    h_vals: list[float] = []
    k0_idx = 0

    for i, row in enumerate(selected):
        k_i = row["strike"]
        if k_i == k0_strike:
            k0_idx = i
        if i == 0:
            dk_i = strikes[1] - strikes[0]
        elif i == n_strikes - 1:
            dk_i = strikes[-1] - strikes[-2]
        else:
            dk_i = 0.5 * (strikes[i + 1] - strikes[i - 1])
        dks.append(dk_i)

        w_i = prefactor * (dk_i / (k_i * k_i))
        q_mid = row["q_mid"]
        q_bid = row["q_bid"]
        q_ask = row["q_ask"]
        fee_bid = row["fee_bid"]
        fee_ask = row["fee_ask"]
        q_bid_net = max(0.0, q_bid - fee_bid)
        q_ask_net = q_ask + fee_ask

        var_contrib_mid = w_i * q_mid
        sum_mid += var_contrib_mid
        sum_quote_bid += w_i * q_bid
        sum_quote_ask += w_i * q_ask
        sum_allin_bid += w_i * q_bid_net
        sum_allin_ask += w_i * q_ask_net
        h_vals.append(prefactor * q_mid / (k_i * k_i))

        weights_out.append(
            _to_json_safe(
                {
                    "strike": k_i,
                    "option_type": row["option_type"],
                    "delta_k": dk_i,
                    "weight": w_i,
                    "q_mid": q_mid,
                    "q_bid": q_bid,
                    "q_ask": q_ask,
                    "fee_bid": fee_bid,
                    "fee_ask": fee_ask,
                    "var_contrib_mid": var_contrib_mid,
                }
            )
        )

    atm_adj = ((fwd / k0_strike - 1.0) ** 2) / tte

    fair_var_ann = float(max(0.0, sum_mid - atm_adj))
    fair_vol_ann = float(math.sqrt(fair_var_ann))

    quote_bid_vol = float(math.sqrt(max(0.0, sum_quote_bid - atm_adj)))
    quote_ask_vol = float(math.sqrt(max(0.0, sum_quote_ask - atm_adj)))

    bid_var_ann = float(max(0.0, sum_allin_bid - atm_adj))
    bid_vol_ann = float(math.sqrt(bid_var_ann))
    ask_var_ann = float(max(0.0, sum_allin_ask - atm_adj))
    ask_vol_ann = float(math.sqrt(ask_var_ann))

    rep_spread_ann = float(max(0.0, ask_vol_ann - bid_vol_ann))
    rep_spread_pts = rep_spread_ann * VOL_PTS_PER_UNIT
    quote_spread_pts = float(max(0.0, quote_ask_vol - quote_bid_vol) * VOL_PTS_PER_UNIT)
    fee_drag_pts = float(max(0.0, rep_spread_pts - quote_spread_pts))

    # Wing-truncation analytical Black-76 bounds.
    k_min = strikes[0]
    k_max = strikes[-1]
    sigma_fallback = max(fair_vol_ann, 0.05)
    sigma_left = selected[0]["iv"] if selected[0]["iv"] is not None else sigma_fallback
    sigma_right = selected[-1]["iv"] if selected[-1]["iv"] is not None else sigma_fallback

    trunc_left_var = _bs_left_wing_truncation_var(fwd, k_min, tte, float(sigma_left))
    trunc_right_var = _bs_right_wing_truncation_var(fwd, k_max, tte, float(sigma_right))
    wing_trunc_var = float(trunc_left_var + trunc_right_var)
    wing_trunc_pts = float(
        (math.sqrt(fair_var_ann + wing_trunc_var) - fair_vol_ann) * VOL_PTS_PER_UNIT
    )

    vol_sqt = max(fair_vol_ann, 1.0e-6) * math.sqrt(tte)
    left_wing_sd = float(max(0.0, -math.log(k_min / fwd)) / vol_sqt)
    right_wing_sd = float(max(0.0, math.log(k_max / fwd)) / vol_sqt)

    # Strike-spacing discretization error bound: ATM kink + smooth Euler-Maclaurin bound.
    dk_atm = dks[k0_idx]
    e_kink = ((dk_atm / k0_strike) ** 2) / (4.0 * tte)
    e_smooth = 0.0
    for i in range(1, n_strikes - 1):
        if abs(i - k0_idx) <= 1:
            continue
        dx_l = strikes[i] - strikes[i - 1]
        dx_r = strikes[i + 1] - strikes[i]
        span = strikes[i + 1] - strikes[i - 1]
        h2 = 2.0 * (((h_vals[i + 1] - h_vals[i]) / dx_r) - ((h_vals[i] - h_vals[i - 1]) / dx_l)) / span
        e_smooth += ((dks[i] ** 3) / 12.0) * abs(h2)
    spacing_var = float(e_kink + e_smooth)
    spacing_pts = float(
        (math.sqrt(fair_var_ann + spacing_var) - fair_vol_ann) * VOL_PTS_PER_UNIT
    )
    total_disc_pts = float(
        (math.sqrt(fair_var_ann + wing_trunc_var + spacing_var) - fair_vol_ann) * VOL_PTS_PER_UNIT
    )

    reasons: list[str] = []
    if n_strikes < 5:
        reasons.append("fewer_than_5_strikes")
    if k_min >= fwd:
        reasons.append("missing_left_wing")
    elif left_wing_sd < min_sd:
        reasons.append("left_wing_sd_below_threshold")
    if k_max <= fwd:
        reasons.append("missing_right_wing")
    elif right_wing_sd < min_sd:
        reasons.append("right_wing_sd_below_threshold")
    if wing_trunc_pts > max_trunc_warn:
        reasons.append("truncation_error_above_threshold")

    return VarianceSwapReplication(
        forward_price=fwd,
        time_to_expiry_yr=tte,
        rate=r,
        k0_strike=float(k0_strike),
        fair_var_ann=fair_var_ann,
        fair_vol_ann=fair_vol_ann,
        bid_var_ann=bid_var_ann,
        bid_vol_ann=bid_vol_ann,
        ask_var_ann=ask_var_ann,
        ask_vol_ann=ask_vol_ann,
        replication_spread_ann=rep_spread_ann,
        replication_spread_vol_pts=rep_spread_pts,
        quote_spread_vol_pts=quote_spread_pts,
        fee_drag_vol_pts=fee_drag_pts,
        atm_adjustment_var=float(atm_adj),
        n_strikes=n_strikes,
        k_min=float(k_min),
        k_max=float(k_max),
        left_wing_sd=left_wing_sd,
        right_wing_sd=right_wing_sd,
        wing_truncation_error_var=wing_trunc_var,
        wing_truncation_error_vol_pts=wing_trunc_pts,
        strike_spacing_error_var=spacing_var,
        strike_spacing_error_vol_pts=spacing_pts,
        total_discretization_error_vol_pts=total_disc_pts,
        wing_truncation_warning=bool(reasons),
        wing_truncation_reasons=tuple(reasons),
        venue=venue_key,
        fee_under_bp=float(fee_bp),
        fee_prem_cap=float(fee_cap),
        weights=tuple(weights_out),
    )


# ---------------------------------------------------------------------------
# 3. Rough-Vol ATM Skew Term-Structure Arbitrage Detector
# ---------------------------------------------------------------------------


def _parse_term_skews(
    term_skews: Mapping[float, float | Mapping[str, Any]] | Sequence[Mapping[str, Any]],
    default_spread: float,
) -> list[dict[str, float]]:
    """Normalize term-structure skew inputs into sorted positive-(tte, psi, spread) records."""
    parsed: list[dict[str, float]] = []

    if isinstance(term_skews, Mapping):
        for raw_tte, val in term_skews.items():
            tte = _require_positive(raw_tte, "tte_years")
            if isinstance(val, Mapping):
                raw_skew = val.get("skew", val.get("atm_skew", val.get("psi")))
                if raw_skew is None:
                    raise ValueError(f"Missing skew value for expiry {tte}")
                skew_signed = _require_finite(raw_skew, "skew")
                spread_val = val.get("spread", val.get("bid_ask_spread", default_spread))
                spread = _require_non_negative(spread_val, "spread")
            else:
                skew_signed = _require_finite(val, "skew")
                spread = default_spread
            psi = abs(skew_signed)
            if psi <= 0.0:
                raise ValueError(f"ATM skew magnitude must be strictly positive at tte={tte}")
            parsed.append(
                {
                    "tte_yr": tte,
                    "raw_skew": skew_signed,
                    "psi": psi,
                    "spread": spread,
                }
            )
    elif isinstance(term_skews, Sequence):
        for idx, entry in enumerate(term_skews):
            if not isinstance(entry, Mapping):
                raise TypeError(f"term_skews[{idx}] must be a mapping, got {type(entry).__name__}")
            if "tte_years" in entry:
                tte = _require_positive(entry["tte_years"], "tte_years")
            elif "tte_yr" in entry:
                tte = _require_positive(entry["tte_yr"], "tte_yr")
            elif "tte_days" in entry:
                tte = _require_positive(entry["tte_days"], "tte_days") / DAYS_PER_YEAR
            else:
                raise ValueError(f"term_skews[{idx}] missing tte_years / tte_yr / tte_days")
            raw_skew = entry.get("skew", entry.get("atm_skew", entry.get("psi")))
            if raw_skew is None:
                raise ValueError(f"term_skews[{idx}] missing skew / atm_skew / psi")
            skew_signed = _require_finite(raw_skew, "skew")
            psi = abs(skew_signed)
            if psi <= 0.0:
                raise ValueError(f"term_skews[{idx}] ATM skew magnitude must be strictly positive")
            spread_val = entry.get("spread", entry.get("bid_ask_spread", default_spread))
            spread = _require_non_negative(spread_val, "spread")
            parsed.append(
                {
                    "tte_yr": tte,
                    "raw_skew": skew_signed,
                    "psi": psi,
                    "spread": spread,
                }
            )
    else:
        raise TypeError("term_skews must be a mapping {tte_yr: skew} or sequence of tenor dicts")

    if len(parsed) < 2:
        raise ValueError(f"At least 2 distinct expiries are required, got {len(parsed)}")

    parsed.sort(key=lambda item: item["tte_yr"])
    for i in range(len(parsed) - 1):
        if parsed[i + 1]["tte_yr"] <= parsed[i]["tte_yr"]:
            raise ValueError(f"Duplicate expiry tte_yr detected: {parsed[i]['tte_yr']!r}")
    return parsed


def detect_rough_skew_term_structure_arb(
    term_skews: Mapping[float, float | Mapping[str, Any]] | Sequence[Mapping[str, Any]],
    hurst_h: float,
    *,
    skew_bid_ask_spread: float = 0.04,
    min_net_edge: float = 0.02,
    min_rel_dislocation: float = 0.10,
    min_dislocation_zscore: float = 2.0,
    crash_wing_delta_target: float = -0.10,
    crash_wing_var_cap_mult: float = 2.5,
) -> SkewTermStructureArb:
    """Detect mispriced calendar/skew convexity against the rough-vol power law psi(T) = c * T^(H - 0.5).

    Fits an outlier-resistant geometric-median power-law scale constant ``c`` given the
    causal Hurst exponent ``hurst_h``, evaluates exact ``c``-neutral calendar risk-reversal
    spreads ``psi(T_f) - (T_f / T_b)^(H - 0.5) * psi(T_b)`` net of both legs' bid-ask
    spreads, enforces robust cross-tenor statistical significance ``|z| >= min_dislocation_zscore``
    when 3+ expiries are available, and emits hedged trade structures
    (``SELL_FRONT_BUY_BACK_SKEW``, ``BUY_FRONT_SELL_BACK_SKEW``, or ``FLAT``) with
    mandatory crash-wing protection on short-front-skew legs.
    """
    h = _require_finite(hurst_h, "hurst_h")
    if not (0.0 < h < 1.0):
        raise ValueError(f"hurst_h must lie strictly in (0, 1), got {h!r}")
    default_spread = _require_non_negative(skew_bid_ask_spread, "skew_bid_ask_spread")
    min_edge = _require_non_negative(min_net_edge, "min_net_edge")
    min_rel = _require_non_negative(min_rel_dislocation, "min_rel_dislocation")
    min_z = _require_non_negative(min_dislocation_zscore, "min_dislocation_zscore")
    wing_delta = _require_finite(crash_wing_delta_target, "crash_wing_delta_target")
    cap_mult = _require_positive(crash_wing_var_cap_mult, "crash_wing_var_cap_mult")

    tenors = _parse_term_skews(term_skews, default_spread)
    n = len(tenors)

    ttes = np.array([row["tte_yr"] for row in tenors], dtype=np.float64)
    psis = np.array([row["psi"] for row in tenors], dtype=np.float64)
    spreads = np.array([row["spread"] for row in tenors], dtype=np.float64)
    log_t = np.log(ttes)
    log_psi = np.log(psis)

    alpha_theo = h - 0.5
    # Outlier-resistant geometric median fit for scale constant c in psi(T) = c * T^(H - 0.5).
    log_c_each = log_psi - alpha_theo * log_t
    log_c_hat = float(np.median(log_c_each))
    fitted_c = float(math.exp(log_c_hat))

    fair_psis = fitted_c * (ttes ** alpha_theo)
    log_resids = log_psi - np.log(fair_psis)
    med_lr = float(np.median(log_resids))
    mad_lr = float(np.median(np.abs(log_resids - med_lr)))
    robust_scale = max(1.4826 * mad_lr, 0.05)
    zscores = (log_resids - med_lr) / robust_scale

    # Unconstrained empirical power-law slope diagnostic.
    lt_mean = float(np.mean(log_t))
    lp_mean = float(np.mean(log_psi))
    dlt = log_t - lt_mean
    dlp = log_psi - lp_mean
    sxx = float(np.dot(dlt, dlt))
    implied_exp = float(np.dot(dlt, dlp) / sxx) if sxx > 1.0e-15 else alpha_theo
    implied_h = float(np.clip(implied_exp + 0.5, 0.01, 0.99))

    sst = float(np.dot(dlp, dlp))
    sse_theo = float(np.dot(log_resids, log_resids))
    power_law_r2 = float(np.clip(1.0 - sse_theo / sst, 0.0, 1.0)) if sst > 1.0e-15 else 0.0

    # Evaluate every front/back pair using the exact c-neutral hedge ratio h = (T_f / T_b)^(H - 0.5).
    best_pair: dict[str, Any] | None = None
    best_key: tuple[float, float, float] = (-1.0, -1.0, -1.0)

    for i in range(n - 1):
        for j in range(i + 1, n):
            hedge_ratio = float((ttes[i] / ttes[j]) ** alpha_theo)
            gross = float(psis[i] - hedge_ratio * psis[j])
            cost = float(spreads[i] + hedge_ratio * spreads[j])
            net = float(max(0.0, abs(gross) - cost))
            rel_disloc = float(gross / max(float(fair_psis[i]), 1.0e-12))
            norm_score = net / (1.0 + hedge_ratio)
            # When all pairs have net == 0, still pick the largest relative dislocation pair for diagnostics.
            key = (norm_score, net, abs(rel_disloc))
            if key > best_key:
                best_key = key
                best_pair = {
                    "i": i,
                    "j": j,
                    "hedge_ratio": hedge_ratio,
                    "gross": gross,
                    "cost": cost,
                    "net": net,
                    "rel_disloc": rel_disloc,
                }

    assert best_pair is not None
    fi = best_pair["i"]
    bi = best_pair["j"]
    hedge_ratio = best_pair["hedge_ratio"]
    gross_disloc = best_pair["gross"]
    rep_cost = best_pair["cost"]
    net_edge = best_pair["net"]
    rel_disloc = best_pair["rel_disloc"]

    disloc_z = float(
        zscores[fi] if abs(float(zscores[fi])) >= abs(float(zscores[bi])) else zscores[bi]
    )
    stat_ok = (n < 3) or (abs(disloc_z) >= min_z)

    if net_edge > min_edge and abs(rel_disloc) >= min_rel and stat_ok:
        signal = (
            "SELL_FRONT_BUY_BACK_SKEW"
            if gross_disloc > 0.0
            else "BUY_FRONT_SELL_BACK_SKEW"
        )
    else:
        signal = "FLAT"

    front_tte_yr = float(ttes[fi])
    back_tte_yr = float(ttes[bi])
    front_tte_days = front_tte_yr * DAYS_PER_YEAR
    back_tte_days = back_tte_yr * DAYS_PER_YEAR

    crash_wing_required = bool(signal == "SELL_FRONT_BUY_BACK_SKEW")
    crash_wing_spec: dict[str, Any] = _to_json_safe(
        {
            "required": crash_wing_required,
            "expiry_tte_days": front_tte_days,
            "target_put_delta": wing_delta,
            "var_cap_multiplier": cap_mult,
            "rationale": (
                "Mandatory deep-OTM front crash-put wing caps unbounded left-tail jump gamma when selling front skew."
                if crash_wing_required
                else "No short front put-skew tail exposure."
            ),
        }
    )

    if signal == "SELL_FRONT_BUY_BACK_SKEW":
        trade_legs = (
            _to_json_safe(
                {
                    "leg": "front_skew",
                    "action": "SELL_RISK_REVERSAL_SKEW",
                    "tte_days": front_tte_days,
                    "weight": -1.0,
                }
            ),
            _to_json_safe(
                {
                    "leg": "back_skew_hedge",
                    "action": "BUY_RISK_REVERSAL_SKEW",
                    "tte_days": back_tte_days,
                    "weight": hedge_ratio,
                }
            ),
            _to_json_safe(
                {
                    "leg": "crash_wing_protection",
                    "action": "BUY_OTM_CRASH_PUT_WING",
                    "tte_days": front_tte_days,
                    "target_put_delta": wing_delta,
                    "var_cap_multiplier": cap_mult,
                }
            ),
        )
    elif signal == "BUY_FRONT_SELL_BACK_SKEW":
        trade_legs = (
            _to_json_safe(
                {
                    "leg": "front_skew",
                    "action": "BUY_RISK_REVERSAL_SKEW",
                    "tte_days": front_tte_days,
                    "weight": 1.0,
                }
            ),
            _to_json_safe(
                {
                    "leg": "back_skew_hedge",
                    "action": "SELL_RISK_REVERSAL_SKEW",
                    "tte_days": back_tte_days,
                    "weight": -hedge_ratio,
                }
            ),
        )
    else:
        trade_legs = ()

    tenor_diags: list[dict[str, Any]] = []
    for k_idx, row in enumerate(tenors):
        fair_val = float(fair_psis[k_idx])
        obs_val = float(psis[k_idx])
        resid = obs_val - fair_val
        rel_r = resid / max(fair_val, 1.0e-12)
        tenor_diags.append(
            _to_json_safe(
                {
                    "tte_yr": row["tte_yr"],
                    "tte_days": row["tte_yr"] * DAYS_PER_YEAR,
                    "raw_skew": row["raw_skew"],
                    "observed_skew": obs_val,
                    "fair_skew": fair_val,
                    "residual_skew": resid,
                    "relative_residual": rel_r,
                    "spread": row["spread"],
                    "zscore": float(zscores[k_idx]),
                    "is_dislocated": bool(abs(resid) > row["spread"] and abs(rel_r) >= min_rel),
                }
            )
        )

    return SkewTermStructureArb(
        hurst_h=h,
        theoretical_exponent=alpha_theo,
        implied_exponent=implied_exp,
        implied_hurst_h=implied_h,
        fitted_c=fitted_c,
        power_law_r2=power_law_r2,
        signal=signal,
        front_tte_yr=front_tte_yr,
        back_tte_yr=back_tte_yr,
        front_tte_days=front_tte_days,
        back_tte_days=back_tte_days,
        front_observed_skew=float(psis[fi]),
        front_fair_skew=float(fair_psis[fi]),
        back_observed_skew=float(psis[bi]),
        back_fair_skew=float(fair_psis[bi]),
        calendar_hedge_ratio=hedge_ratio,
        gross_dislocation_skew=gross_disloc,
        relative_dislocation=rel_disloc,
        replication_cost_skew=rep_cost,
        net_edge_skew=net_edge,
        dislocation_zscore=disloc_z,
        crash_wing_hedge_required=crash_wing_required,
        crash_wing_spec=crash_wing_spec,
        trade_legs=trade_legs,
        tenor_diagnostics=tuple(tenor_diags),
    )


# ---------------------------------------------------------------------------
# 4. Strictly Causal Variance-Arbitrage & Rough-Skew Historical Replay
# ---------------------------------------------------------------------------


def _lookup_skew_magnitude(
    term_skews: Mapping[float, float | Mapping[str, Any]] | Sequence[Mapping[str, Any]] | None,
    target_tte_yr: float,
) -> float | None:
    """Find observed ATM skew magnitude at matching tenor (within 1e-6 yr tolerance)."""
    if term_skews is None:
        return None
    try:
        parsed = _parse_term_skews(term_skews, 0.0)
    except (ValueError, TypeError):
        return None
    for row in parsed:
        if abs(row["tte_yr"] - target_tte_yr) <= 1.0e-6:
            return float(row["psi"])
    return None


def simulate_variance_arb_stream_causal(
    stream: Sequence[Mapping[str, Any]],
    config: VarianceArbConfig | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Strictly causal historical replay of variance-swap & rough-skew arbitrage.

    At each chronological bar ``t``:
      1. Settles any variance-swap and rough-skew calendar position held from ``t - 1``
         using ONLY bar ``t``'s observed realized volatility / term skews, enforcing
         bid/ask + venue fee entry strikes and mandatory crash-wing variance caps on
         short-variance positions.
      2. Appends bar ``t``'s realized volatility to the causal trailing buffer and
         estimates the causal Hurst exponent ``H_t`` and RFSV realized-vol forecast
         using strictly observations ``<= t``.
      3. Replicates bar ``t``'s listed option strip via ``compute_carr_madan_variance_swap``
         and detects rough-vol skew term-structure arbitrage when ``term_skews`` are supplied.
      4. Emits a new bounded position ``position_t in [-1, +1]`` (zero during warmup,
         stale quotes, drawdown halt, or insufficient net edge; short variance blocked
         on wing-truncation warnings or realized-vol spikes).

    Causality Guarantee (GROUND_TRUTH.md §6.5):
        Mutating, scrambling, or truncating any snapshot strictly after ``t0`` leaves
        every record for ``t <= t0`` (including Hurst estimates, forecasts, fair variance
        strikes, positions, PnL, and equity) bit-for-bit identical.
    """
    cfg = _coerce_variance_arb_config(config)
    if not isinstance(stream, Sequence):
        raise TypeError("stream must be a sequence of snapshot mappings")

    equity = float(cfg.initial_equity_usd)
    peak_equity = equity
    drawdown_halted = False
    rv_history: list[float] = []
    prev_numeric_ts: float | None = None

    # Active position state carried from bar t - 1 into bar t.
    prev_var_pos: float = 0.0
    prev_var_notional: float = 0.0
    prev_fair_vol: float = 0.0
    prev_bid_vol: float = 0.0
    prev_eff_strike: float = 0.0
    prev_hold_frac: float = 1.0

    prev_skew_trade: dict[str, Any] | None = None

    records: list[dict[str, Any]] = []
    period_returns: list[float] = []

    gross_pnl_total = 0.0
    net_pnl_total = 0.0
    rep_drag_total = 0.0
    wing_cap_cost_total = 0.0
    tail_cap_saved_total = 0.0
    skew_arb_net_total = 0.0
    max_drawdown_pct = 0.0

    n_trades = 0
    n_short_var = 0
    n_long_var = 0
    n_tail_cap_triggers = 0
    n_skew_arb_trades = 0
    n_stale_steps = 0
    n_wing_warnings = 0

    for idx, snap in enumerate(stream):
        if not isinstance(snap, Mapping):
            raise TypeError(f"stream[{idx}] must be a mapping, got {type(snap).__name__}")

        ts = snap.get("timestamp", snap.get("as_of", snap.get("event_ms", idx)))
        if _is_finite_number(ts):
            ts_num = float(ts)
            if prev_numeric_ts is not None and ts_num < prev_numeric_ts:
                raise ValueError(
                    f"stream timestamps must be non-decreasing: index {idx} ({ts_num}) < ({prev_numeric_ts})"
                )
            prev_numeric_ts = ts_num

        # Clock-domain freshness check (event_ms and recv_ms kept strictly separate).
        event_ms = snap.get("event_ms")
        recv_ms = snap.get("recv_ms")
        is_stale = False
        quote_age_ms = 0.0
        if event_ms is not None and recv_ms is not None:
            ev_f = _require_finite(event_ms, "event_ms")
            rv_f = _require_finite(recv_ms, "recv_ms")
            quote_age_ms = rv_f - ev_f
            if quote_age_ms < 0.0 or quote_age_ms > cfg.max_quote_age_ms:
                is_stale = True

        rv_t = _require_positive(snap["realized_vol"], "realized_vol")
        realized_var_t = rv_t * rv_t

        # ------------------------------------------------------------------
        # Step 1: Settle prior position (entered at t - 1) against bar t RV.
        # ------------------------------------------------------------------
        equity_before = equity
        gross_var_pnl = 0.0
        net_var_pnl = 0.0
        step_rep_drag = 0.0
        step_wing_cap_cost = 0.0
        step_tail_cap_saved = 0.0
        tail_cap_triggered = False

        if idx > 0 and prev_var_pos != 0.0:
            fair_var_prev = prev_fair_vol * prev_fair_vol
            eff_var_prev = prev_eff_strike * prev_eff_strike
            gross_var_pnl = (
                prev_var_pos * prev_var_notional * (realized_var_t - fair_var_prev) * prev_hold_frac
            )
            if prev_var_pos < 0.0:
                cap_vol = cfg.var_cap_multiplier * prev_fair_vol
                cap_var = cap_vol * cap_vol
                tail_cap_triggered = bool(realized_var_t > cap_var)
                if tail_cap_triggered:
                    n_tail_cap_triggers += 1
                settled_var = min(realized_var_t, cap_var)
                net_var_pnl = (
                    prev_var_pos * prev_var_notional * (settled_var - eff_var_prev) * prev_hold_frac
                )
                step_tail_cap_saved = (
                    (-prev_var_pos)
                    * prev_var_notional
                    * max(0.0, realized_var_t - cap_var)
                    * prev_hold_frac
                )
                bid_var_prev = prev_bid_vol * prev_bid_vol
                step_wing_cap_cost = (
                    (-prev_var_pos)
                    * prev_var_notional
                    * max(0.0, bid_var_prev - eff_var_prev)
                    * prev_hold_frac
                )
                step_rep_drag = (
                    (-prev_var_pos)
                    * prev_var_notional
                    * max(0.0, fair_var_prev - bid_var_prev)
                    * prev_hold_frac
                )
            else:
                settled_var = realized_var_t
                net_var_pnl = (
                    prev_var_pos * prev_var_notional * (settled_var - eff_var_prev) * prev_hold_frac
                )
                step_rep_drag = (
                    prev_var_pos
                    * prev_var_notional
                    * max(0.0, eff_var_prev - fair_var_prev)
                    * prev_hold_frac
                )

        # Settle prior rough-skew calendar trade (if active at t - 1 and tenors quoted at t).
        gross_skew_pnl = 0.0
        net_skew_pnl = 0.0
        term_skews_t = snap.get("term_skews")
        if idx > 0 and prev_skew_trade is not None:
            psi_f_now = _lookup_skew_magnitude(term_skews_t, prev_skew_trade["front_tte_yr"])
            psi_b_now = _lookup_skew_magnitude(term_skews_t, prev_skew_trade["back_tte_yr"])
            if psi_f_now is not None and psi_b_now is not None:
                curr_spread = psi_f_now - prev_skew_trade["hedge_ratio"] * psi_b_now
                direction = prev_skew_trade["direction"]  # -1 for SELL_FRONT, +1 for BUY_FRONT
                notional = prev_skew_trade["notional_usd"]
                gross_skew_pnl = direction * (curr_spread - prev_skew_trade["entry_spread"]) * notional
                skew_cost_usd = prev_skew_trade["cost_skew"] * notional
                net_skew_pnl = gross_skew_pnl - skew_cost_usd
                step_rep_drag += skew_cost_usd

        step_gross_pnl = gross_var_pnl + gross_skew_pnl
        step_net_pnl = net_var_pnl + net_skew_pnl
        step_ret = (step_net_pnl / equity_before) if equity_before > 1.0e-12 else 0.0

        equity = max(0.0, equity_before + step_net_pnl)
        peak_equity = max(peak_equity, equity)
        drawdown_pct = (
            max(0.0, 1.0 - equity / peak_equity) if peak_equity > 1.0e-12 else 0.0
        )
        max_drawdown_pct = max(max_drawdown_pct, drawdown_pct)
        if drawdown_pct >= cfg.max_drawdown_halt:
            drawdown_halted = True

        gross_pnl_total += step_gross_pnl
        net_pnl_total += step_net_pnl
        rep_drag_total += step_rep_drag
        wing_cap_cost_total += step_wing_cap_cost
        tail_cap_saved_total += step_tail_cap_saved
        skew_arb_net_total += net_skew_pnl
        if idx > 0:
            period_returns.append(step_ret)

        # ------------------------------------------------------------------
        # Step 2: Update strictly causal RV history & estimate Hurst + RFSV.
        # ------------------------------------------------------------------
        rv_history.append(rv_t)
        rough_est = estimate_hurst_exponent_causal(
            rv_history,
            lags=cfg.hurst_lags,
            q_orders=cfg.hurst_q_orders,
            window=cfg.hurst_window,
        )
        rv_fc = forecast_rough_vol_causal(
            rv_history,
            rough_est.hurst_h,
            horizon=cfg.forecast_horizon,
            vol_of_vol=rough_est.vol_of_vol,
            max_lags=cfg.hurst_window,
        )
        forecast_vol = float(rv_fc["forecast_vol_ann"])

        # ------------------------------------------------------------------
        # Step 3: Replicate option strip & evaluate rough-skew calendar arb.
        # ------------------------------------------------------------------
        rep: VarianceSwapReplication | None = None
        skew_arb: SkewTermStructureArb | None = None

        if is_stale:
            n_stale_steps += 1
        else:
            raw_quotes = snap.get("quotes")
            if raw_quotes is not None:
                fwd_t = _require_positive(snap["forward_price"], "forward_price")
                tte_t = _require_positive(
                    snap.get("time_to_expiry_yr", 30.0 / DAYS_PER_YEAR),
                    "time_to_expiry_yr",
                )
                rate_t = _require_finite(snap.get("rate", 0.0), "rate")
                rep = compute_carr_madan_variance_swap(
                    raw_quotes,
                    forward_price=fwd_t,
                    time_to_expiry_yr=tte_t,
                    rate=rate_t,
                    venue=cfg.venue,
                    fee_under_bp=cfg.fee_under_bp,
                    fee_prem_cap=cfg.fee_prem_cap,
                )
                if rep.wing_truncation_warning:
                    n_wing_warnings += 1

            if term_skews_t is not None and len(rv_history) >= cfg.min_history:
                skew_arb = detect_rough_skew_term_structure_arb(
                    term_skews_t,
                    hurst_h=rough_est.hurst_h,
                    skew_bid_ask_spread=cfg.skew_bid_ask_spread,
                    min_net_edge=cfg.skew_min_net_edge,
                    min_rel_dislocation=cfg.skew_min_rel_dislocation,
                    min_dislocation_zscore=cfg.skew_min_zscore,
                    crash_wing_var_cap_mult=cfg.var_cap_multiplier,
                )

        # ------------------------------------------------------------------
        # Step 4: Causal variance-swap & skew sizing for interval (t -> t+1).
        # ------------------------------------------------------------------
        warmup_complete = len(rv_history) >= cfg.min_history
        trailing_window = rv_history[-cfg.hurst_window :]
        trailing_med_rv = float(np.median(np.asarray(trailing_window, dtype=np.float64)))
        rv_spike_ratio = rv_t / max(trailing_med_rv, 1.0e-6)

        new_var_pos = 0.0
        new_var_notional = 0.0
        new_eff_strike = 0.0
        new_hold_frac = 1.0
        short_edge_vol = 0.0
        long_edge_vol = 0.0
        wing_cap_cost_vol = cfg.min_wing_cap_cost_vol
        action = "FLAT"

        if is_stale:
            action = "STALE"
        elif not warmup_complete or rep is None or equity <= 0.0:
            action = "WARMUP" if not warmup_complete else "NO_QUOTES"
        else:
            wing_cap_cost_vol = float(
                max(
                    cfg.min_wing_cap_cost_vol,
                    cfg.wing_cap_trunc_mult * (rep.wing_truncation_error_vol_pts / VOL_PTS_PER_UNIT),
                )
            )
            eff_short_strike = float(max(0.0, rep.bid_vol_ann - wing_cap_cost_vol))
            short_edge_vol = eff_short_strike - forecast_vol
            long_edge_vol = forecast_vol - rep.ask_vol_ann

            short_blocked = (
                drawdown_halted
                or rep.wing_truncation_warning
                or (rv_spike_ratio >= cfg.crash_rv_spike_ratio)
            )
            new_hold_frac = (
                float(min(1.0, cfg.period_dt_yr / rep.time_to_expiry_yr))
                if cfg.period_dt_yr is not None
                else 1.0
            )
            vega_notional = equity * cfg.vega_risk_frac
            var_notional = (50.0 * vega_notional) / max(rep.fair_vol_ann, 0.05)

            if (not short_blocked) and short_edge_vol >= cfg.min_vrp_edge_vol:
                size = float(min(1.0, short_edge_vol / cfg.vrp_scale_vol))
                new_var_pos = -size
                new_var_notional = var_notional
                new_eff_strike = eff_short_strike
                action = "SHORT_VARIANCE_CAPPED"
                n_trades += 1
                n_short_var += 1
            elif long_edge_vol >= cfg.min_vrp_edge_vol:
                size = float(min(1.0, long_edge_vol / cfg.vrp_scale_vol))
                new_var_pos = size
                new_var_notional = var_notional
                new_eff_strike = rep.ask_vol_ann
                action = "LONG_VARIANCE"
                n_trades += 1
                n_long_var += 1
            elif short_edge_vol >= cfg.min_vrp_edge_vol and short_blocked:
                if drawdown_halted:
                    action = "DRAWDOWN_HALT"
                elif rep.wing_truncation_warning:
                    action = "WING_TRUNCATION_BLOCK"
                else:
                    action = "CRASH_RV_BLOCK"

        # Optional rough-skew calendar trade state for interval (t -> t+1).
        new_skew_trade: dict[str, Any] | None = None
        skew_signal = "FLAT"
        if (
            (not is_stale)
            and (not drawdown_halted)
            and warmup_complete
            and skew_arb is not None
            and skew_arb.signal != "FLAT"
            and equity > 0.0
        ):
            skew_signal = skew_arb.signal
            skew_dir = -1.0 if skew_signal == "SELL_FRONT_BUY_BACK_SKEW" else 1.0
            new_skew_trade = {
                "signal": skew_signal,
                "direction": skew_dir,
                "front_tte_yr": skew_arb.front_tte_yr,
                "back_tte_yr": skew_arb.back_tte_yr,
                "hedge_ratio": skew_arb.calendar_hedge_ratio,
                "entry_spread": skew_arb.gross_dislocation_skew,
                "cost_skew": skew_arb.replication_cost_skew,
                "notional_usd": equity * cfg.skew_risk_frac,
            }
            n_skew_arb_trades += 1

        records.append(
            _to_json_safe(
                {
                    "index": idx,
                    "timestamp": ts,
                    "is_stale": is_stale,
                    "quote_age_ms": quote_age_ms,
                    "warmup_complete": warmup_complete,
                    "realized_vol_ann": rv_t,
                    "hurst_h": rough_est.hurst_h,
                    "hurst_r2": rough_est.r2,
                    "hurst_regime": rough_est.regime,
                    "hurst_valid": rough_est.is_valid,
                    "forecast_vol_ann": forecast_vol,
                    "fair_vol_ann": (0.0 if rep is None else rep.fair_vol_ann),
                    "bid_vol_ann": (0.0 if rep is None else rep.bid_vol_ann),
                    "ask_vol_ann": (0.0 if rep is None else rep.ask_vol_ann),
                    "replication_spread_vol_pts": (
                        0.0 if rep is None else rep.replication_spread_vol_pts
                    ),
                    "wing_truncation_warning": (
                        False if rep is None else rep.wing_truncation_warning
                    ),
                    "wing_cap_cost_vol_pts": wing_cap_cost_vol * VOL_PTS_PER_UNIT,
                    "short_net_edge_vol_pts": short_edge_vol * VOL_PTS_PER_UNIT,
                    "long_net_edge_vol_pts": long_edge_vol * VOL_PTS_PER_UNIT,
                    "rv_spike_ratio": rv_spike_ratio,
                    "action": action,
                    "position": new_var_pos,
                    "effective_entry_vol_ann": new_eff_strike,
                    "skew_signal": skew_signal,
                    "skew_net_edge": (0.0 if skew_arb is None else skew_arb.net_edge_skew),
                    "tail_cap_triggered": tail_cap_triggered,
                    "gross_pnl_usd": step_gross_pnl,
                    "net_pnl_usd": step_net_pnl,
                    "var_net_pnl_usd": net_var_pnl,
                    "skew_net_pnl_usd": net_skew_pnl,
                    "replication_drag_usd": step_rep_drag,
                    "wing_cap_cost_usd": step_wing_cap_cost,
                    "tail_cap_saved_usd": step_tail_cap_saved,
                    "period_return": step_ret,
                    "equity_usd": equity,
                    "drawdown_pct": drawdown_pct,
                    "drawdown_halted": drawdown_halted,
                }
            )
        )

        # Carry active position into next bar t + 1.
        prev_var_pos = new_var_pos
        prev_var_notional = new_var_notional
        prev_fair_vol = 0.0 if rep is None else rep.fair_vol_ann
        prev_bid_vol = 0.0 if rep is None else rep.bid_vol_ann
        prev_eff_strike = new_eff_strike
        prev_hold_frac = new_hold_frac
        prev_skew_trade = new_skew_trade

    # Summary performance statistics (annualized Sharpe on realized net period returns).
    if len(period_returns) >= 2:
        ret_arr = np.asarray(period_returns, dtype=np.float64)
        mean_r = float(np.mean(ret_arr))
        sd_r = float(np.std(ret_arr, ddof=1))
        sharpe_ann = (
            float((mean_r / sd_r) * math.sqrt(cfg.periods_per_year))
            if sd_r > 1.0e-12
            else 0.0
        )
    else:
        sharpe_ann = 0.0

    net_return_pct = (
        (equity - cfg.initial_equity_usd) / cfg.initial_equity_usd
        if cfg.initial_equity_usd > 0.0
        else 0.0
    )

    return _to_json_safe(
        {
            "config": cfg.to_dict(),
            "records": records,
            "summary": {
                "n_steps": len(records),
                "initial_equity_usd": cfg.initial_equity_usd,
                "final_equity_usd": equity,
                "gross_pnl_usd": gross_pnl_total,
                "net_pnl_usd": net_pnl_total,
                "total_replication_drag_usd": rep_drag_total,
                "total_wing_cap_cost_usd": wing_cap_cost_total,
                "total_tail_cap_saved_usd": tail_cap_saved_total,
                "total_skew_arb_net_pnl_usd": skew_arb_net_total,
                "net_return_pct": net_return_pct,
                "sharpe_ann": sharpe_ann,
                "max_drawdown_pct": max_drawdown_pct,
                "drawdown_halted": drawdown_halted,
                "n_trades": n_trades,
                "n_short_var": n_short_var,
                "n_long_var": n_long_var,
                "n_tail_cap_triggers": n_tail_cap_triggers,
                "n_skew_arb_trades": n_skew_arb_trades,
                "n_stale_steps": n_stale_steps,
                "n_wing_warnings": n_wing_warnings,
            },
        }
    )


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   Long-Wing Tail Hedge + R2 Box-Stress De-Leveraging +
#   Macro/Weather Event Entropy Pause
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


def _w33_rat_max(a: Tuple[int, int], b: Tuple[int, int]) -> Tuple[int, int]:
    return a if _w33_rat_cmp(a, b) >= 0 else b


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
    exposure_mode: str = "SHORT_VARIANCE",
    base_notional_usd: Any = "10000",
    has_long_wing_hedge: bool = True,
    wing_put_ratio: Any = "1.25",
    wing_call_ratio: Any = "1.00",
    exercise_style: str = "EUROPEAN",
    box_spread_over_tbill_bp: Optional[Any] = "30",
    macro_event_entropy: Any = "0.20",
    weather_ensemble_entropy: Any = "0.15",
    weather_tail_prob: Any = "0.05",
    entropy_pause_threshold: Any = "0.65",
    o4_manipulation_veto: bool = False,
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `rough_vol_variance_arb`.

    Enforces:
      - Mandatory long-wing tail hedge on all short-variance / short-skew structures (no naked short gamma)
      - European-only exercise style guard
      - R2 box-stress de-leveraging (>=60/100/130 bp) blocking short-variance under stress/crisis
      - Macro & weather ensemble event entropy pause (>= 0.65 threshold)
      - Unconditional risk-reduction immunity (`reduce_only`, `HALT`, `FLATTEN`)
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: rough_vol_variance_arb refuses live=True")
    for bval, bname in (
        (reduce_only, "reduce_only"),
        (has_long_wing_hedge, "has_long_wing_hedge"),
        (o4_manipulation_veto, "o4_manipulation_veto"),
    ):
        if not isinstance(bval, bool):
            raise ValueError(f"{bname} must be bool, got {bval!r}")

    exp_norm = str(exposure_mode or "SHORT_VARIANCE").strip().upper()
    if exp_norm not in ("SHORT_VARIANCE", "LONG_VARIANCE", "SKEW_CALENDAR"):
        raise ValueError(f"Unsupported exposure_mode {exposure_mode!r}")
    style_norm = str(exercise_style or "").strip().upper()

    notional_r = _w33_parse_rat(base_notional_usd, "base_notional_usd", allow_negative=False)
    wp_r = _w33_parse_rat(wing_put_ratio, "wing_put_ratio", allow_negative=False)
    wc_r = _w33_parse_rat(wing_call_ratio, "wing_call_ratio", allow_negative=False)
    box_r = None if box_spread_over_tbill_bp is None else _w33_parse_rat(box_spread_over_tbill_bp, "box_spread_over_tbill_bp", allow_negative=True)
    m_ent_r = _w33_parse_rat(macro_event_entropy, "macro_event_entropy", allow_negative=False)
    w_ent_r = _w33_parse_rat(weather_ensemble_entropy, "weather_ensemble_entropy", allow_negative=False)
    w_tail_r = _w33_parse_rat(weather_tail_prob, "weather_tail_prob", allow_negative=False)
    ent_th_r = _w33_parse_rat(entropy_pause_threshold, "entropy_pause_threshold", allow_negative=False, allow_zero=False)
    for rv, rname in (
        (m_ent_r, "macro_event_entropy"),
        (w_ent_r, "weather_ensemble_entropy"),
        (w_tail_r, "weather_tail_prob"),
        (ent_th_r, "entropy_pause_threshold"),
    ):
        if _w33_rat_cmp(rv, (1, 1)) > 0:
            raise ValueError(f"{rname} must lie in [0, 1]")

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)

    if box_r is None:
        stress_regime = "MISSING_BOX_STRESS_FAIL_CLOSED"
        stress_mult_r = (1, 2)
        allow_short_vol = False
    elif _w33_rat_cmp(box_r, (130, 1)) >= 0:
        stress_regime = "CRISIS"
        stress_mult_r = (1, 4)
        allow_short_vol = False
    elif _w33_rat_cmp(box_r, (100, 1)) >= 0:
        stress_regime = "STRESS"
        stress_mult_r = (1, 2)
        allow_short_vol = False
    elif _w33_rat_cmp(box_r, (60, 1)) >= 0:
        stress_regime = "ELEVATED"
        stress_mult_r = (3, 4)
        allow_short_vol = True
    else:
        stress_regime = "NORMAL"
        stress_mult_r = (1, 1)
        allow_short_vol = True

    joint_entropy_r = _w33_rat_max(m_ent_r, _w33_rat_max(w_ent_r, w_tail_r))
    entropy_pause = _w33_rat_cmp(joint_entropy_r, ent_th_r) >= 0

    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)
    if o4_manipulation_veto:
        raw_vetoes.append("O4_MANIPULATION_SELF_DEFENCE")
    if style_norm != "EUROPEAN":
        raw_vetoes.append("AMERICAN_OPTION_ASSIGNMENT_RISK")
    if exp_norm in ("SHORT_VARIANCE", "SKEW_CALENDAR") and (not has_long_wing_hedge or _w33_rat_cmp(wp_r, (1, 1)) < 0):
        raw_vetoes.append("NAKED_SHORT_VARIANCE_PROHIBITED")
    if exp_norm == "SHORT_VARIANCE" and not allow_short_vol:
        raw_vetoes.append(
            "R2_CRISIS_SHORT_VOL_BLOCKED"
            if stress_regime == "CRISIS"
            else (
                "R2_STRESS_SHORT_VOL_BLOCKED"
                if stress_regime == "STRESS"
                else "MISSING_R2_BOX_STRESS_SHORT_VOL_BLOCKED"
            )
        )
    if entropy_pause and exp_norm != "LONG_VARIANCE":
        raw_vetoes.append("MACRO_WEATHER_EVENT_ENTROPY_PAUSE")

    if risk_red:
        allowed = True
        eff_mult_r = (1, 1)
        eff_exposure = f"ALLOW_{intent}"
        veto_reasons: List[str] = []
        bypassed_vetoes = list(raw_vetoes)
        action = f"ALLOW_{intent}"
    else:
        allowed = len(raw_vetoes) == 0
        eff_mult_r = stress_mult_r if allowed else (0, 1)
        eff_exposure = exp_norm if allowed else "DEFENSIVE_LONG_WINGS_ONLY"
        veto_reasons = list(raw_vetoes)
        bypassed_vetoes = []
        action = "ALLOW_WING_HEDGED_VARIANCE_ARB" if allowed else "BLOCKED_ENTRY"

    eff_notional_r = _w33_rat_mul(notional_r, eff_mult_r)

    return _to_json_safe(
        {
            "strategy": "rough_vol_variance_arb",
            "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "exposure_mode": exp_norm,
            "effective_exposure": eff_exposure,
            "exercise_style": style_norm,
            "order_intent": intent,
            "reduce_only": risk_red,
            "risk_reduction_bypass": risk_red,
            "allowed": allowed,
            "action": action,
            "has_long_wing_hedge": has_long_wing_hedge,
            "wing_put_ratio": _w33_rat_str(wp_r, 4),
            "wing_call_ratio": _w33_rat_str(wc_r, 4),
            "box_stress_regime": stress_regime,
            "box_spread_over_tbill_bp": None if box_r is None else _w33_rat_str(box_r, 4),
            "joint_event_entropy": _w33_rat_str(joint_entropy_r, 4),
            "entropy_pause_active": entropy_pause,
            "effective_size_mult": _w33_rat_str(eff_mult_r, 4),
            "base_notional_usd": _w33_rat_str(notional_r, 4),
            "effective_notional_usd": _w33_rat_str(eff_notional_r, 4),
            "telemetry_fresh": is_fresh,
            "telemetry_age_ms": age_ms,
            "clock_status": clock_status,
            "veto_reasons": veto_reasons,
            "bypassed_vetoes": bypassed_vetoes,
        }
    )


# ---------------------------------------------------------------------------
# Wave 52-5: Fail-Closed Rust-Kernel Fast-Path (apex_core / core_bridge) +
#            Startup Self-Parity Canary + Exact Python Fallback +
#            Native Wave 33 Interoperability Metadata & Causal prefix_sha256 Proof
# ---------------------------------------------------------------------------
WAVE33_OVERLAY_MODULE: str = "rough_vol_variance_arb"
WAVE33_OVERLAY_SCHEMA: str = "apex.wave33.rough_vol_variance_arb.v1"
WAVE33_OVERLAY_EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
WAVE33_OVERLAY_LIVE_ORDER_CAPABLE: bool = False
RUST_KERNELS: Tuple[str, ...] = ("hl_alo", "jito_ev")

_RV_I64_MAX: int = (1 << 63) - 1
_RV_I128_MIN: int = -(1 << 127)
_RV_I128_MAX: int = (1 << 127) - 1
_RV_MAX_SIG_FIGS: int = 36
_RV_MAX_PRICE_DECIMALS: int = 8
_RV_I64_DIGITS: int = 19

_RV_BOUND_RUST_BRIDGE: List[Any] = [None]
_RV_RUST_PARITY_CACHE: Dict[int, Tuple[Any, bool, str]] = {}

_RV_SHA256_K: Tuple[int, ...] = (
    0x428A2F98, 0x71374491, 0xB5C0FBCF, 0xE9B5DBA5, 0x3956C25B, 0x59F111F1, 0x923F82A4, 0xAB1C5ED5,
    0xD807AA98, 0x12835B01, 0x243185BE, 0x550C7DC3, 0x72BE5D74, 0x80DEB1FE, 0x9BDC06A7, 0xC19BF174,
    0xE49B69C1, 0xEFBE4786, 0x0FC19DC6, 0x240CA1CC, 0x2DE92C6F, 0x4A7484AA, 0x5CB0A9DC, 0x76F988DA,
    0x983E5152, 0xA831C66D, 0xB00327C8, 0xBF597FC7, 0xC6E00BF3, 0xD5A79147, 0x06CA6351, 0x14292967,
    0x27B70A85, 0x2E1B2138, 0x4D2C6DFC, 0x53380D13, 0x650A7354, 0x766A0ABB, 0x81C2C92E, 0x92722C85,
    0xA2BFE8A1, 0xA81A664B, 0xC24B8B70, 0xC76C51A3, 0xD192E819, 0xD6990624, 0xF40E3585, 0x106AA070,
    0x19A4C116, 0x1E376C08, 0x2748774C, 0x34B0BCB5, 0x391C0CB3, 0x4ED8AA4A, 0x5B9CCA4F, 0x682E6FF3,
    0x748F82EE, 0x78A5636F, 0x84C87814, 0x8CC70208, 0x90BEFFFA, 0xA4506CEB, 0xBEF9A3F7, 0xC67178F2,
)


def _rv_pure_sha256_hex(data: bytes) -> str:
    """Pure-Python FIPS 180-4 SHA-256 (bit-exact with hashlib.sha256, zero extra imports)."""
    mask = 0xFFFFFFFF
    h0, h1, h2, h3 = 0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A
    h4, h5, h6, h7 = 0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19
    bit_len = len(data) * 8
    msg = bytearray(data)
    msg.append(0x80)
    while (len(msg) % 64) != 56:
        msg.append(0)
    msg.extend(bit_len.to_bytes(8, "big"))
    for offset in range(0, len(msg), 64):
        w = [int.from_bytes(msg[offset + 4 * i : offset + 4 * (i + 1)], "big") for i in range(16)]
        for i in range(16, 64):
            x0 = w[i - 15]
            s0 = ((x0 >> 7) | ((x0 << 25) & mask)) ^ ((x0 >> 18) | ((x0 << 14) & mask)) ^ (x0 >> 3)
            x1 = w[i - 2]
            s1 = ((x1 >> 17) | ((x1 << 15) & mask)) ^ ((x1 >> 19) | ((x1 << 13) & mask)) ^ (x1 >> 10)
            w.append((w[i - 16] + s0 + w[i - 7] + s1) & mask)
        a, b, c, d, e, f, g, h = h0, h1, h2, h3, h4, h5, h6, h7
        for i in range(64):
            s1 = ((e >> 6) | ((e << 26) & mask)) ^ ((e >> 11) | ((e << 21) & mask)) ^ ((e >> 25) | ((e << 7) & mask))
            ch = (e & f) ^ ((~e & mask) & g)
            t1 = (h + s1 + ch + _RV_SHA256_K[i] + w[i]) & mask
            s0 = ((a >> 2) | ((a << 30) & mask)) ^ ((a >> 13) | ((a << 19) & mask)) ^ ((a >> 22) | ((a << 10) & mask))
            maj = (a & b) ^ (a & c) ^ (b & c)
            t2 = (s0 + maj) & mask
            h, g, f, e = g, f, e, (d + t1) & mask
            d, c, b, a = c, b, a, (t1 + t2) & mask
        h0, h1, h2, h3 = (h0 + a) & mask, (h1 + b) & mask, (h2 + c) & mask, (h3 + d) & mask
        h4, h5, h6, h7 = (h4 + e) & mask, (h5 + f) & mask, (h6 + g) & mask, (h7 + h) & mask
    return f"{h0:08x}{h1:08x}{h2:08x}{h3:08x}{h4:08x}{h5:08x}{h6:08x}{h7:08x}"


def _rv_canonical_str(obj: Any) -> str:
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, (int, np.integer)):
        return str(int(obj))
    if isinstance(obj, (float, np.floating)):
        fv = float(obj)
        if not math.isfinite(fv):
            raise ValueError(f"Non-finite float in canonical encoding: {fv!r}")
        return repr(0.0 if fv == 0.0 else fv)
    if isinstance(obj, str):
        return repr(obj)
    if isinstance(obj, Mapping):
        items = ",".join(f"{repr(str(k))}:{_rv_canonical_str(obj[k])}" for k in sorted(obj, key=str))
        return "{" + items + "}"
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_rv_canonical_str(v) for v in obj) + "]"
    return repr(str(obj))


def _rv_py_pairwise_sum(values: Sequence[float]) -> float:
    """Bit-for-bit Python twin of rust/apex-core/src/pynum.rs::pairwise_sum."""
    n = len(values)
    if n < 8:
        res = 0.0
        for x in values:
            res += x
        return res
    if n <= 128:
        r0, r1, r2, r3, r4, r5, r6, r7 = (
            values[0], values[1], values[2], values[3],
            values[4], values[5], values[6], values[7],
        )
        limit = n - (n % 8)
        i = 8
        while i < limit:
            r0 += values[i]
            r1 += values[i + 1]
            r2 += values[i + 2]
            r3 += values[i + 3]
            r4 += values[i + 4]
            r5 += values[i + 5]
            r6 += values[i + 6]
            r7 += values[i + 7]
            i += 8
        res = ((r0 + r1) + (r2 + r3)) + ((r4 + r5) + (r6 + r7))
        while i < n:
            res += values[i]
            i += 1
        return res
    n2 = n // 2
    n2 -= n2 % 8
    return _rv_py_pairwise_sum(values[:n2]) + _rv_py_pairwise_sum(values[n2:])


def _rv_parse_scaled_int(value: Any, name: str, decimals: int, *, allow_negative: bool = False) -> int:
    if isinstance(value, bool) or value is None or isinstance(value, (float, np.floating)):
        raise ValueError(f"{name} must be exact Decimal, int, or decimal string")
    cls = type(value)
    if isinstance(value, (int, np.integer)):
        s = str(int(value))
    elif (cls.__module__, cls.__name__) == ("decimal", "Decimal"):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite")
        s = format(value, "f")
    elif isinstance(value, str):
        s = value.strip()
    else:
        raise ValueError(f"{name} has unsupported exact numeric type {cls.__name__}")
    if not s:
        raise ValueError(f"{name} is empty")
    neg = False
    if s[0] in "+-":
        neg = s[0] == "-"
        s = s[1:]
    if not s:
        raise ValueError(f"{name} is invalid decimal text")
    exp = 0
    if "e" in s or "E" in s:
        idx = s.lower().find("e")
        mant, exp_s = s[:idx], s[idx + 1 :]
        exp = int(exp_s)
    else:
        mant = s
    if mant.count(".") > 1:
        raise ValueError(f"{name} has multiple decimal points")
    int_p, frac_p = mant.split(".", 1) if "." in mant else (mant, "")
    digits = int_p + frac_p
    if not digits or not digits.isdigit():
        raise ValueError(f"{name} is not valid decimal text")
    shift = decimals + exp - len(frac_p)
    raw = int(digits)
    if shift >= 0:
        scaled = raw * (10**shift)
    else:
        denom = 10 ** (-shift)
        if raw % denom != 0:
            raise ValueError(f"{name} has more than {decimals} fractional decimals")
        scaled = raw // denom
    out = -scaled if neg else scaled
    if not allow_negative and out < 0:
        raise ValueError(f"{name} must be non-negative")
    return out


def _rv_format_scaled_int(units: int, decimals: int) -> str:
    neg = units < 0
    mag = abs(units)
    scale = 10**decimals
    whole, frac = divmod(mag, scale)
    prefix = "-" if (neg and mag != 0) else ""
    if frac == 0:
        return f"{prefix}{whole}"
    return f"{prefix}{whole}.{frac:0{decimals}d}".rstrip("0")


def _rv_py_jito_ev(gross: int, c1: int, c2: int, c3: int, floor: int) -> Tuple[bool, int]:
    """Exact i128 Python twin of apex_core.eval_jito_ev_lamports."""
    for v in (gross, c1, c2, c3, floor):
        if isinstance(v, bool) or not isinstance(v, int) or v < _RV_I128_MIN or v > _RV_I128_MAX:
            return False, _RV_I128_MIN
    if min(c1, c2, c3, floor) < 0:
        return False, _RV_I128_MIN
    net = gross - c1 - c2 - c3
    if net <= _RV_I128_MIN:
        return False, _RV_I128_MIN
    return net > floor, net


def _rv_py_hl_alo_maker_price(
    best_bid: Any,
    best_ask: Any,
    is_buy: bool,
    tick: Any,
    sig_figs: int,
    max_decimals: int,
) -> str:
    """Bit-for-bit Python twin of apex_core.hl_alo_maker_price_str."""
    if not isinstance(is_buy, bool):
        raise ValueError("is_buy must be bool")
    if isinstance(sig_figs, bool) or not isinstance(sig_figs, int) or not (1 <= sig_figs <= _RV_MAX_SIG_FIGS):
        raise ValueError(f"sig_figs must be int in 1..{_RV_MAX_SIG_FIGS}")
    if (
        isinstance(max_decimals, bool)
        or not isinstance(max_decimals, int)
        or not (0 <= max_decimals <= _RV_MAX_PRICE_DECIMALS)
    ):
        raise ValueError(f"max_decimals must be int in 0..{_RV_MAX_PRICE_DECIMALS}")
    bid = _rv_parse_scaled_int(best_bid, "best_bid", _RV_MAX_PRICE_DECIMALS)
    ask = _rv_parse_scaled_int(best_ask, "best_ask", _RV_MAX_PRICE_DECIMALS)
    step_tick = _rv_parse_scaled_int(tick, "tick", _RV_MAX_PRICE_DECIMALS)
    if min(bid, ask, step_tick) <= 0 or max(bid, ask, step_tick) > _RV_I64_MAX:
        raise ValueError("prices and tick must be positive within i64 price bounds")
    if ask <= bid:
        raise ValueError("best_ask must be strictly greater than best_bid")
    decimals_step = 10 ** (_RV_MAX_PRICE_DECIMALS - max_decimals)

    def _class_step(digits: int) -> int:
        fig_step = 10 ** min(max(digits - sig_figs, 0), _RV_MAX_PRICE_DECIMALS)
        return math.lcm(step_tick, max(decimals_step, fig_step))

    snapped: Optional[int] = None
    if is_buy:
        for digits in range(len(str(bid)), 0, -1):
            top = min(bid, 10**digits - 1)
            q = top - (top % _class_step(digits))
            if q >= 10 ** (digits - 1):
                snapped = q
                break
        if snapped is None:
            raise ValueError("snapped price must be positive")
    else:
        for digits in range(len(str(ask)), _RV_I64_DIGITS + 1):
            bottom = max(ask, 10 ** (digits - 1))
            st = _class_step(digits)
            q = bottom + ((-bottom) % st)
            if q < 10**digits:
                if q > _RV_I64_MAX:
                    raise ValueError("snapped price out of range")
                snapped = q
                break
        if snapped is None:
            raise ValueError("snapped price out of range")
    return _rv_format_scaled_int(snapped, _RV_MAX_PRICE_DECIMALS)


def _rv_extract_rust_handles(bridge: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    """Inspect a bound apex.core_bridge object; return compiled Rust callables or reason."""
    if bridge is None:
        return None, "python: rust bridge not bound (call bind_rust_kernel_bridge(core_bridge))"
    try:
        avail_fn = getattr(bridge, "available", None)
        if not callable(avail_fn) or not avail_fn():
            return None, "python: apex_core not built or switched off (APEX_RUST_CORE=0)"
        core = getattr(bridge, "_core", None)
        speed_route = getattr(bridge, "_speed_route", None)
        if core is None or not callable(speed_route):
            return None, "python: bridge missing required apex_core routing interface"
        hl_alo_fn, hl_why = speed_route("hl_alo")
        if hl_alo_fn is None:
            return None, f"python: hl_alo route inactive ({hl_why})"
        jito_ev_fn, jito_why = speed_route("jito_ev")
        if jito_ev_fn is None:
            return None, f"python: jito_ev route inactive ({jito_why})"
        pw_sum_fn = getattr(core, "pairwise_sum", None)
        if not callable(pw_sum_fn):
            return None, "python: apex_core.pairwise_sum missing"
        ver_fn = getattr(bridge, "version", None)
        ver = ver_fn() if callable(ver_fn) else None
        return {
            "core": core,
            "pairwise_sum": pw_sum_fn,
            "hl_alo": hl_alo_fn,
            "jito_ev": jito_ev_fn,
            "rust_version": ver,
        }, "rust"
    except Exception as exc:
        return None, f"python: rust bridge inspection error ({type(exc).__name__})"


def verify_rust_kernel_parity(bridge: Any) -> Dict[str, Any]:
    """Run deterministic 0-tolerance startup self-parity canary across rough_vol_variance_arb Rust kernels."""
    handles, why = _rv_extract_rust_handles(bridge)
    if handles is None:
        return {
            "parity_verified": False,
            "rust_kernel_used": False,
            "engine": "python",
            "kernels": list(RUST_KERNELS),
            "reason": why,
            "vectors_checked": 0,
        }
    vectors_checked = 0
    try:
        pw_vectors = (
            [],
            [0.36],
            [abs(math.sin(i * 0.41)) ** 1.5 for i in range(7)],
            [abs(math.log(0.5 + 0.05 * math.sin(i * 0.3))) ** 2.0 for i in range(64)],
            [abs(math.cos(i * 0.17)) ** 1.5 + 0.01 for i in range(192)],
        )
        for vec in pw_vectors:
            buf = np.ascontiguousarray(np.asarray(vec, dtype=np.float64), dtype="<f8").tobytes()
            got = float(handles["pairwise_sum"](buf))
            exp = _rv_py_pairwise_sum(vec)
            vectors_checked += 1
            if got != exp:
                return {
                    "parity_verified": False,
                    "rust_kernel_used": False,
                    "engine": "python",
                    "kernels": list(RUST_KERNELS),
                    "reason": "python: parity canary mismatch on pairwise_sum",
                    "vectors_checked": vectors_checked,
                }

        alo_vectors = (
            ("0.0125", "0.0135", True, "0.0005", 5, 4),
            ("0.0125", "0.0135", False, "0.0005", 5, 4),
            ("1280.25", "1284.75", True, "0.25", 5, 2),
            ("1280.25", "1284.75", False, "0.25", 5, 2),
        )
        for bid_s, ask_s, is_buy, tick_s, sig_f, max_d in alo_vectors:
            got_s = str(handles["hl_alo"](bid_s, ask_s, is_buy, tick_s, sig_f, max_d))
            exp_s = _rv_py_hl_alo_maker_price(bid_s, ask_s, is_buy, tick_s, sig_f, max_d)
            vectors_checked += 1
            if got_s != exp_s:
                return {
                    "parity_verified": False,
                    "rust_kernel_used": False,
                    "engine": "python",
                    "kernels": list(RUST_KERNELS),
                    "reason": "python: parity canary mismatch on hl_alo",
                    "vectors_checked": vectors_checked,
                }

        ev_vectors = (
            (45_000_000, 12_000_000, 8_000_000, 3_000_000, 0),
            (23_000_000, 12_000_000, 8_000_000, 3_000_000, 0),
            (20_000_000, 12_000_000, 8_000_000, 3_000_000, 0),
        )
        for gross, c1, c2, c3, floor in ev_vectors:
            got_p, got_n = handles["jito_ev"](gross, c1, c2, c3, floor)
            exp_p, exp_n = _rv_py_jito_ev(gross, c1, c2, c3, floor)
            vectors_checked += 1
            if (bool(got_p), int(got_n)) != (exp_p, exp_n):
                return {
                    "parity_verified": False,
                    "rust_kernel_used": False,
                    "engine": "python",
                    "kernels": list(RUST_KERNELS),
                    "reason": "python: parity canary mismatch on jito_ev",
                    "vectors_checked": vectors_checked,
                }
    except Exception as exc:
        return {
            "parity_verified": False,
            "rust_kernel_used": False,
            "engine": "python",
            "kernels": list(RUST_KERNELS),
            "reason": f"python: parity canary exception ({type(exc).__name__})",
            "vectors_checked": vectors_checked,
        }

    return {
        "parity_verified": True,
        "rust_kernel_used": True,
        "engine": "rust",
        "rust_version": handles["rust_version"],
        "kernels": list(RUST_KERNELS),
        "reason": "rust",
        "vectors_checked": vectors_checked,
    }


def _rv_resolve_active_rust(
    rust_bridge: Any = None,
    use_rust: bool = True,
) -> Tuple[Optional[Dict[str, Any]], str]:
    if not isinstance(use_rust, bool):
        raise ValueError(f"use_rust must be bool, got {type(use_rust).__name__}")
    if not use_rust:
        return None, "python: exact fallback forced (use_rust=False)"
    bridge = rust_bridge if rust_bridge is not None else _RV_BOUND_RUST_BRIDGE[0]
    handles, why = _rv_extract_rust_handles(bridge)
    if handles is None:
        return None, why
    core = handles["core"]
    cached = _RV_RUST_PARITY_CACHE.get(id(core))
    if cached is not None and cached[0] is core:
        ok, reason = cached[1], cached[2]
    else:
        report = verify_rust_kernel_parity(bridge)
        ok = bool(report["parity_verified"])
        reason = str(report["reason"])
        _RV_RUST_PARITY_CACHE[id(core)] = (core, ok, reason)
    if not ok:
        return None, reason
    return handles, "rust"


def bind_rust_kernel_bridge(bridge: Any) -> Dict[str, Any]:
    """Bind apex.core_bridge and execute mandatory startup self-parity check (fail-closed)."""
    if bridge is None:
        _RV_BOUND_RUST_BRIDGE[0] = None
        return rust_kernel_status()
    report = verify_rust_kernel_parity(bridge)
    core = getattr(bridge, "_core", None)
    if core is not None:
        _RV_RUST_PARITY_CACHE[id(core)] = (core, bool(report["parity_verified"]), str(report["reason"]))
    if report["parity_verified"]:
        _RV_BOUND_RUST_BRIDGE[0] = bridge
    else:
        _RV_BOUND_RUST_BRIDGE[0] = None
    return report


def unbind_rust_kernel_bridge() -> Dict[str, Any]:
    """Clear bound Rust bridge and parity cache (restoring exact Python fallback)."""
    _RV_BOUND_RUST_BRIDGE[0] = None
    _RV_RUST_PARITY_CACHE.clear()
    return rust_kernel_status()


def rust_kernel_status(rust_bridge: Any = None) -> Dict[str, Any]:
    """Report current rough_vol_variance_arb Rust-kernel fast-path availability and parity status."""
    handles, reason = _rv_resolve_active_rust(rust_bridge=rust_bridge, use_rust=True)
    used = handles is not None
    return {
        "module": WAVE33_OVERLAY_MODULE,
        "engine": "rust" if used else "python",
        "rust_kernel_used": used,
        "rust_version": handles["rust_version"] if used else None,
        "kernels": list(RUST_KERNELS),
        "reason": reason,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def fast_realized_variance_and_rough_vol_scaling(
    rv_series: Sequence[float] | np.ndarray,
    *,
    lags: Sequence[int] = (1, 2, 4, 8),
    q_orders: Sequence[float] = (1.0, 2.0),
    front_tte_yr: float = 7.0 / DAYS_PER_YEAR,
    back_tte_yr: float = 30.0 / DAYS_PER_YEAR,
    rust_bridge: Any = None,
    use_rust: bool = True,
) -> Dict[str, Any]:
    """Rust-accelerated realized-variance & multi-lag rough-volatility Hurst/skew scaling kernel.

    Uses compiled ``apex_core.pairwise_sum`` with a bit-for-bit (0-tolerance) Python fallback.
    """
    arr = np.asarray(rv_series, dtype=np.float64)
    if arr.ndim != 1 or arr.size < 4 or not np.all(np.isfinite(arr)) or not np.all(arr > 0.0):
        raise ValueError("rv_series must be a 1D sequence of >= 4 strictly positive finite vols")
    ftte = _require_positive(front_tte_yr, "front_tte_yr")
    btte = _require_positive(back_tte_yr, "back_tte_yr")
    lag_list = sorted({int(lg) for lg in lags if isinstance(lg, (int, np.integer)) and not isinstance(lg, bool) and int(lg) >= 1 and int(lg) < arr.size})
    q_list = [_require_positive(q, "q_order") for q in q_orders]
    if len(lag_list) < 2 or not q_list:
        raise ValueError("Need at least 2 valid lags (< len(rv_series)) and >= 1 positive q_order")

    handles, reason = _rv_resolve_active_rust(rust_bridge=rust_bridge, use_rust=use_rust)
    used_rust = False

    def _sum(seq: Sequence[float]) -> float:
        nonlocal used_rust
        if handles is not None:
            try:
                buf = np.ascontiguousarray(np.asarray(seq, dtype=np.float64), dtype="<f8").tobytes()
                val = float(handles["pairwise_sum"](buf))
                used_rust = True
                return val
            except Exception:
                pass
        return _rv_py_pairwise_sum(seq)

    rv_vals = arr.tolist()
    rv_sq = [v * v for v in rv_vals]
    mean_realized_var = _sum(rv_sq) / float(len(rv_sq))
    mean_realized_vol = math.sqrt(max(0.0, mean_realized_var))
    log_rv = [math.log(v) for v in rv_vals]
    n_obs = len(log_rv)

    log_lags = [math.log(float(lg)) for lg in lag_list]
    mean_x = _sum(log_lags) / float(len(log_lags))
    denom_x = _sum([(x - mean_x) * (x - mean_x) for x in log_lags])
    if denom_x <= 1.0e-15:
        raise ValueError("Degenerate lag grid for Hurst regression")

    h_by_q: Dict[str, float] = {}
    h_vals: List[float] = []
    for q in q_list:
        log_mq: List[float] = []
        valid_q = True
        for lg in lag_list:
            diffs_q = [abs(log_rv[i] - log_rv[i - lg]) ** q for i in range(lg, n_obs)]
            mq = _sum(diffs_q) / float(len(diffs_q))
            if mq <= 1.0e-30:
                valid_q = False
                break
            log_mq.append(math.log(mq))
        if not valid_q:
            continue
        mean_y = _sum(log_mq) / float(len(log_mq))
        cov_xy = _sum([(log_lags[j] - mean_x) * (log_mq[j] - mean_y) for j in range(len(lag_list))])
        slope_q = cov_xy / denom_x
        h_q = max(0.01, min(0.99, slope_q / q))
        h_by_q[f"q={q:g}"] = h_q
        h_vals.append(h_q)

    hurst_h = (_sum(h_vals) / float(len(h_vals))) if h_vals else 0.5
    if hurst_h < 0.35:
        regime = "ROUGH"
    elif hurst_h <= 0.65:
        regime = "BROWNIAN"
    else:
        regime = "PERSISTENT"

    skew_power_exponent = hurst_h - 0.5
    calendar_skew_hedge_ratio = (ftte / btte) ** skew_power_exponent

    return _to_json_safe(
        {
            "module": WAVE33_OVERLAY_MODULE,
            "schema": WAVE33_OVERLAY_SCHEMA,
            "engine": "rust" if used_rust else "python",
            "rust_kernel_used": used_rust,
            "rust_kernels_invoked": ["pairwise_sum"] if used_rust else [],
            "engine_reason": "rust" if used_rust else reason,
            "n_obs": n_obs,
            "mean_realized_var": mean_realized_var,
            "mean_realized_vol": mean_realized_vol,
            "hurst_h": hurst_h,
            "hurst_by_q": h_by_q,
            "regime": regime,
            "skew_power_exponent": skew_power_exponent,
            "calendar_skew_hedge_ratio": calendar_skew_hedge_ratio,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
        }
    )


def fast_variance_swap_ev_and_tick_gate(
    *,
    best_bid: Any,
    best_ask: Any,
    is_buy: bool,
    tick: Any,
    gross_var_edge_bp: Any,
    replication_spread_bp: Any,
    wing_cap_cost_bp: Any,
    fee_drag_bp: Any,
    min_net_edge_bp: Any = "0",
    sig_figs: int = 5,
    max_decimals: int = 6,
    rust_bridge: Any = None,
    use_rust: bool = True,
) -> Dict[str, Any]:
    """Snap passive variance-strip quote via Rust ``hl_alo`` and gate net EV via Rust ``jito_ev``."""
    bid_u = _rv_parse_scaled_int(best_bid, "best_bid", _RV_MAX_PRICE_DECIMALS)
    ask_u = _rv_parse_scaled_int(best_ask, "best_ask", _RV_MAX_PRICE_DECIMALS)
    tick_u = _rv_parse_scaled_int(tick, "tick", _RV_MAX_PRICE_DECIMALS)
    bid_s = _rv_format_scaled_int(bid_u, _RV_MAX_PRICE_DECIMALS)
    ask_s = _rv_format_scaled_int(ask_u, _RV_MAX_PRICE_DECIMALS)
    tick_s = _rv_format_scaled_int(tick_u, _RV_MAX_PRICE_DECIMALS)

    gross_u = _rv_parse_scaled_int(gross_var_edge_bp, "gross_var_edge_bp", 6, allow_negative=True)
    rep_u = _rv_parse_scaled_int(replication_spread_bp, "replication_spread_bp", 6, allow_negative=False)
    wing_u = _rv_parse_scaled_int(wing_cap_cost_bp, "wing_cap_cost_bp", 6, allow_negative=False)
    fee_u = _rv_parse_scaled_int(fee_drag_bp, "fee_drag_bp", 6, allow_negative=False)
    floor_u = _rv_parse_scaled_int(min_net_edge_bp, "min_net_edge_bp", 6, allow_negative=False)

    handles, reason = _rv_resolve_active_rust(rust_bridge=rust_bridge, use_rust=use_rust)
    invoked: List[str] = []

    passive_price: Optional[str] = None
    if handles is not None:
        try:
            passive_price = str(handles["hl_alo"](bid_s, ask_s, bool(is_buy), tick_s, int(sig_figs), int(max_decimals)))
            invoked.append("hl_alo")
        except Exception:
            passive_price = None
    if passive_price is None:
        passive_price = _rv_py_hl_alo_maker_price(bid_s, ask_s, bool(is_buy), tick_s, int(sig_figs), int(max_decimals))

    ev_passed: Optional[bool] = None
    net_u: Optional[int] = None
    if handles is not None:
        try:
            p_raw, n_raw = handles["jito_ev"](gross_u, rep_u, wing_u, fee_u, floor_u)
            ev_passed, net_u = bool(p_raw), int(n_raw)
            invoked.append("jito_ev")
        except Exception:
            ev_passed = None
    if ev_passed is None or net_u is None:
        ev_passed, net_u = _rv_py_jito_ev(gross_u, rep_u, wing_u, fee_u, floor_u)

    used_rust = len(invoked) == 2
    return {
        "module": WAVE33_OVERLAY_MODULE,
        "schema": WAVE33_OVERLAY_SCHEMA,
        "engine": "rust" if used_rust else "python",
        "rust_kernel_used": used_rust,
        "rust_kernels_invoked": invoked,
        "engine_reason": "rust" if used_rust else reason,
        "passive_price": passive_price,
        "ev_passed": bool(ev_passed),
        "net_edge_ubp": int(net_u),
        "net_edge_bp": _rv_format_scaled_int(int(net_u), 6),
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def prove_wave33_causality(
    rv_series: Optional[Sequence[float]] = None,
    *,
    cutoff_index: Optional[int] = None,
    rust_bridge: Any = None,
    use_rust: bool = True,
) -> Dict[str, Any]:
    """Causal lookahead-shuffling ``prefix_sha256`` proof + leaky negative control."""
    if rv_series is None:
        series = [0.45 + 0.12 * math.sin(i * 0.55) + 0.04 * math.cos(i * 1.13) for i in range(28)]
    else:
        series = [_require_positive(v, f"rv_series[{i}]") for i, v in enumerate(rv_series)]
    if len(series) < 16:
        raise ValueError("prove_wave33_causality requires at least 16 positive RV points")
    cut = len(series) // 2 if cutoff_index is None else int(cutoff_index)
    if not (10 <= cut <= len(series) - 2):
        raise ValueError(f"cutoff_index must lie in [10, {len(series) - 2}], got {cut}")

    mutated = list(series)
    tail = list(reversed(mutated[cut + 1 :]))
    for idx_off, val in enumerate(tail):
        mutated[cut + 1 + idx_off] = val * 1.65 + 0.09

    def _causal_trace(seq: Sequence[float]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for idx in range(10, len(seq)):
            res = fast_realized_variance_and_rough_vol_scaling(
                seq[: idx + 1],
                lags=(1, 2, 4),
                rust_bridge=rust_bridge,
                use_rust=use_rust,
            )
            ov = apply_wave33_infra_overlay(
                exposure_mode="SHORT_VARIANCE",
                has_long_wing_hedge=True,
                box_spread_over_tbill_bp="35",
                macro_event_entropy="0.20",
                weather_ensemble_entropy="0.15",
            )
            out.append({
                "idx": idx,
                "hurst_h": res["hurst_h"],
                "mean_realized_var": res["mean_realized_var"],
                "calendar_skew_hedge_ratio": res["calendar_skew_hedge_ratio"],
                "allowed": ov["allowed"],
            })
        return out

    base_trace = _causal_trace(series)
    mut_trace = _causal_trace(mutated)
    prefix_len = (cut - 10) + 1
    prefix_base = _rv_pure_sha256_hex(_rv_canonical_str(base_trace[:prefix_len]).encode("utf-8"))
    prefix_mut = _rv_pure_sha256_hex(_rv_canonical_str(mut_trace[:prefix_len]).encode("utf-8"))
    full_base = _rv_pure_sha256_hex(_rv_canonical_str(base_trace).encode("utf-8"))
    full_mut = _rv_pure_sha256_hex(_rv_canonical_str(mut_trace).encode("utf-8"))

    def _leaky_prefix(seq: Sequence[float]) -> str:
        peak = max(seq)
        scaled = [round(v / peak, 8) for v in seq[: cut + 1]]
        return _rv_pure_sha256_hex(_rv_canonical_str(scaled).encode("utf-8"))

    leaky_base = _leaky_prefix(series)
    leaky_mut = _leaky_prefix(mutated)
    prefix_identical = prefix_base == prefix_mut
    full_changed = full_base != full_mut
    leak_detected = leaky_base != leaky_mut
    return _to_json_safe(
        {
            "schema": WAVE33_OVERLAY_SCHEMA,
            "module": WAVE33_OVERLAY_MODULE,
            "causal_invariant_holds": prefix_identical and full_changed,
            "prefix_identical": prefix_identical,
            "full_changed": full_changed,
            "negative_control_detects_lookahead": leak_detected,
            "proof_has_power": prefix_identical and full_changed and leak_detected,
            "cutoff_index": cut,
            "frame_count": len(series),
            "prefix_sha256": prefix_base,
            "full_base_sha256": full_base,
            "full_mutated_sha256": full_mut,
            "leaky_prefix_base_sha256": leaky_base,
            "leaky_prefix_mutated_sha256": leaky_mut,
        }
    )
