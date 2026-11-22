"""APEX Paper-vs-Live Execution Drift Forensics & Online CUSUM Alpha-Decay Circuit-Breaker.

Offline, strictly causal, deterministic execution forensics and sequential
change-point engine built for APEX research, shadow verification, and APEX
Terminal diagnostics. Pure Python stdlib + numpy only; zero network calls, zero
disk I/O, zero signing or live execution paths, strictly ``advisory_only=True``,
and strictly RFC 8259 JSON-safe (``allow_nan=False``).

Formal mathematical specification: ``docs/pending/SHADOW_DRIFT_FORENSICS_SPEC.md``.
Venue and engineering mandates: ``docs/GROUND_TRUTH.md`` (§0, §1, §2, §4, §6).
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

__all__ = [
    "ACCOUNTING_BREAK_TOL_USD",
    "STATUS_GREEN",
    "STATUS_YELLOW",
    "STATUS_RED",
    "THROTTLE_BY_STATUS",
    "DRIFT_BUCKET_NAMES",
    "EXPLAINED_BUCKET_NAMES",
    "TradeComparisonRecord",
    "DriftBreakdown",
    "CusumState",
    "SleeveHealthVerdict",
    "decompose_trade_drift",
    "aggregate_drift_forensics",
    "estimate_cusum_arl",
    "calibrate_cusum_thresholds",
    "cusum_step",
    "run_cusum_drift_detector_causal",
    "evaluate_sleeve_health",
    "diagnose_execution_drift",
]

ACCOUNTING_BREAK_TOL_USD: float = 1e-8

STATUS_GREEN: str = "GREEN"
STATUS_YELLOW: str = "YELLOW_THROTTLE_50PCT"
STATUS_RED: str = "RED_HALT_SLEEVE"

THROTTLE_BY_STATUS: Dict[str, float] = {
    STATUS_GREEN: 1.0,
    STATUS_YELLOW: 0.5,
    STATUS_RED: 0.0,
}

_STATUS_SEVERITY: Dict[str, int] = {
    STATUS_RED: 2,
    STATUS_YELLOW: 1,
    STATUS_GREEN: 0,
}

EXPLAINED_BUCKET_NAMES: Tuple[str, ...] = (
    "signal_timing_drift_usd",
    "spread_and_impact_drift_usd",
    "fill_rate_opportunity_drift_usd",
    "fee_tier_drift_usd",
    "funding_accrual_drift_usd",
    "sizing_and_rounding_drift_usd",
)

DRIFT_BUCKET_NAMES: Tuple[str, ...] = EXPLAINED_BUCKET_NAMES + (
    "unexplained_residual_usd",
)

_BUCKET_BP_NAMES: Tuple[str, ...] = (
    "signal_timing_drift_bp",
    "spread_and_impact_drift_bp",
    "fill_rate_opportunity_drift_bp",
    "fee_tier_drift_bp",
    "funding_accrual_drift_bp",
    "sizing_and_rounding_drift_bp",
    "unexplained_residual_bp",
)

_BP_SCALE = 10_000.0
_DEC_BP_SCALE = Decimal("10000")
_DEC_ZERO = Decimal("0")
_DEC_ONE = Decimal("1")
_SIEGMUND_RHO = 1.166
_MAX_ARL_CAP = 1e12
_SQRT_2 = math.sqrt(2.0)


# ---------------------------------------------------------------------------
# Validation, Exact Decimal & JSON-Safety Helpers
# ---------------------------------------------------------------------------

def _require_non_empty_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value.strip()


def _require_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"{name} must be an integer, got {value!r}")
    return int(value)


def _require_finite(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, np.integer, np.floating, Decimal)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    f = float(value)
    if not math.isfinite(f):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return f


def _require_positive(name: str, value: Any) -> float:
    f = _require_finite(name, value)
    if f <= 0.0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return f


def _require_non_negative(name: str, value: Any) -> float:
    f = _require_finite(name, value)
    if f < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return f


def _require_advisory_only(value: Any) -> bool:
    if value is not True:
        raise ValueError(
            "shadow_drift_forensics is strictly advisory_only=True; live execution control is forbidden"
        )
    return True


def _normalize_side(side: Any) -> Tuple[str, int]:
    if not isinstance(side, str):
        raise ValueError(f"side must be 'buy'/'long' or 'sell'/'short', got {side!r}")
    s = side.strip().lower()
    if s in ("buy", "long"):
        return "buy", 1
    if s in ("sell", "short"):
        return "sell", -1
    raise ValueError(f"side must be 'buy'/'long' or 'sell'/'short', got {side!r}")


def _normalize_liquidity(name: str, value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string or None, got {value!r}")
    norm = value.strip().lower()
    if norm not in ("maker", "taker", "mixed"):
        raise ValueError(f"{name} must be 'maker', 'taker', or 'mixed', got {value!r}")
    return norm


def _to_dec(value: Union[float, int, Decimal]) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(float(value)))


def _dec_to_bp(usd_val: Decimal, notional_dec: Decimal) -> float:
    if notional_dec <= _DEC_ZERO:
        return 0.0
    return float((usd_val / notional_dec) * _DEC_BP_SCALE)


def _json_safe(value: Any) -> Any:
    """Recursively coerce values into strict RFC 8259 JSON-safe primitives."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating, Decimal)):
        f = float(value)
        if not math.isfinite(f):
            raise ValueError(f"Non-finite numeric value encountered in JSON output: {value!r}")
        # Normalize -0.0 to 0.0 for deterministic canonical JSON serialization.
        return 0.0 if f == 0.0 else f
    if isinstance(value, (list, tuple, np.ndarray)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _json_safe(value.to_dict())
    raise TypeError(f"Unsupported type for JSON-safe output: {type(value).__name__}")


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / _SQRT_2))


# ---------------------------------------------------------------------------
# Core Data Contracts
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TradeComparisonRecord:
    """Single paired paper-vs-live trade observation for zero-residual drift forensics.

    Conventions (per ``docs/GROUND_TRUTH.md`` §1.1 & §2):
    - ``side``: ``"buy"``/``"long"`` (+1) or ``"sell"``/``"short"`` (-1).
    - ``decision_ts_ms`` <= ``arrival_ts_ms`` (naive UTC epoch ms).
    - ``modeled_fee_bp`` / ``live_fee_bp`` / ``live_fee_usd``: positive = fee paid,
      negative = maker rebate received. Default ``modeled_fee_bp = 4.5`` (Hyperliquid
      perp base taker tier).
    - ``modeled_funding_usd`` / ``actual_funding_usd``: signed USD cashflows where
      positive = funding received and negative = funding paid.
    - ``advisory_only`` is strictly locked to ``True``.
    """

    trade_id: str
    sleeve: str
    venue: str
    symbol: str
    side: str
    decision_ts_ms: int
    arrival_ts_ms: int
    decision_price: float
    arrival_price: float
    markout_price: float
    paper_qty: float
    live_filled_qty: float
    live_fill_price: Optional[float] = None
    submitted_qty: Optional[float] = None
    modeled_slippage_bp: float = 0.0
    paper_exec_price: Optional[float] = None
    modeled_fee_bp: float = 4.5
    live_fee_bp: Optional[float] = None
    live_fee_usd: Optional[float] = None
    modeled_funding_usd: float = 0.0
    actual_funding_usd: float = 0.0
    reported_live_pnl_usd: Optional[float] = None
    reported_expected_pnl_usd: Optional[float] = None
    liquidity_intent: str = "taker"
    live_liquidity: Optional[str] = None
    reject_reason: Optional[str] = None
    advisory_only: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "advisory_only", _require_advisory_only(self.advisory_only))
        object.__setattr__(self, "trade_id", _require_non_empty_str("trade_id", self.trade_id))
        object.__setattr__(self, "sleeve", _require_non_empty_str("sleeve", self.sleeve))
        object.__setattr__(self, "venue", _require_non_empty_str("venue", self.venue))
        object.__setattr__(self, "symbol", _require_non_empty_str("symbol", self.symbol))

        side_norm, side_sign = _normalize_side(self.side)
        object.__setattr__(self, "side", side_norm)

        dec_ts = _require_int("decision_ts_ms", self.decision_ts_ms)
        arr_ts = _require_int("arrival_ts_ms", self.arrival_ts_ms)
        if arr_ts < dec_ts:
            raise ValueError(
                f"Causality violated: arrival_ts_ms ({arr_ts}) < decision_ts_ms ({dec_ts})"
            )
        object.__setattr__(self, "decision_ts_ms", dec_ts)
        object.__setattr__(self, "arrival_ts_ms", arr_ts)

        p_dec = _require_positive("decision_price", self.decision_price)
        p_arr = _require_positive("arrival_price", self.arrival_price)
        p_mk = _require_positive("markout_price", self.markout_price)
        object.__setattr__(self, "decision_price", p_dec)
        object.__setattr__(self, "arrival_price", p_arr)
        object.__setattr__(self, "markout_price", p_mk)

        q_paper = _require_non_negative("paper_qty", self.paper_qty)
        q_fill = _require_non_negative("live_filled_qty", self.live_filled_qty)
        q_sub = q_paper if self.submitted_qty is None else _require_non_negative("submitted_qty", self.submitted_qty)
        object.__setattr__(self, "paper_qty", q_paper)
        object.__setattr__(self, "live_filled_qty", q_fill)
        object.__setattr__(self, "submitted_qty", q_sub)

        if q_fill > 0.0 and self.live_fill_price is None:
            raise ValueError("live_fill_price is required when live_filled_qty > 0")
        if self.live_fill_price is not None:
            object.__setattr__(self, "live_fill_price", _require_positive("live_fill_price", self.live_fill_price))

        slip_bp = _require_finite("modeled_slippage_bp", self.modeled_slippage_bp)
        object.__setattr__(self, "modeled_slippage_bp", slip_bp)

        if self.paper_exec_price is not None:
            object.__setattr__(self, "paper_exec_price", _require_positive("paper_exec_price", self.paper_exec_price))
        else:
            p_paper_check = p_dec * (1.0 + side_sign * slip_bp / _BP_SCALE)
            if p_paper_check <= 0.0:
                raise ValueError(
                    f"Derived paper_exec_price must be > 0, got {p_paper_check!r} "
                    f"from decision_price={p_dec}, modeled_slippage_bp={slip_bp}"
                )

        object.__setattr__(self, "modeled_fee_bp", _require_finite("modeled_fee_bp", self.modeled_fee_bp))
        if self.live_fee_bp is not None:
            object.__setattr__(self, "live_fee_bp", _require_finite("live_fee_bp", self.live_fee_bp))
        if self.live_fee_usd is not None:
            object.__setattr__(self, "live_fee_usd", _require_finite("live_fee_usd", self.live_fee_usd))

        object.__setattr__(
            self, "modeled_funding_usd", _require_finite("modeled_funding_usd", self.modeled_funding_usd)
        )
        object.__setattr__(
            self, "actual_funding_usd", _require_finite("actual_funding_usd", self.actual_funding_usd)
        )

        if self.reported_live_pnl_usd is not None:
            object.__setattr__(
                self, "reported_live_pnl_usd", _require_finite("reported_live_pnl_usd", self.reported_live_pnl_usd)
            )
        if self.reported_expected_pnl_usd is not None:
            object.__setattr__(
                self,
                "reported_expected_pnl_usd",
                _require_finite("reported_expected_pnl_usd", self.reported_expected_pnl_usd),
            )

        liq_intent = _normalize_liquidity("liquidity_intent", self.liquidity_intent)
        assert liq_intent is not None
        object.__setattr__(self, "liquidity_intent", liq_intent)
        object.__setattr__(self, "live_liquidity", _normalize_liquidity("live_liquidity", self.live_liquidity))

        if self.reject_reason is not None:
            if not isinstance(self.reject_reason, str) or not self.reject_reason.strip():
                raise ValueError("reject_reason must be a non-empty string or None")
            object.__setattr__(self, "reject_reason", self.reject_reason.strip())

    def to_dict(self) -> Dict[str, Any]:
        return _json_safe(
            {
                "trade_id": self.trade_id,
                "sleeve": self.sleeve,
                "venue": self.venue,
                "symbol": self.symbol,
                "side": self.side,
                "decision_ts_ms": self.decision_ts_ms,
                "arrival_ts_ms": self.arrival_ts_ms,
                "decision_price": self.decision_price,
                "arrival_price": self.arrival_price,
                "markout_price": self.markout_price,
                "paper_qty": self.paper_qty,
                "submitted_qty": self.submitted_qty,
                "live_filled_qty": self.live_filled_qty,
                "live_fill_price": self.live_fill_price,
                "modeled_slippage_bp": self.modeled_slippage_bp,
                "paper_exec_price": self.paper_exec_price,
                "modeled_fee_bp": self.modeled_fee_bp,
                "live_fee_bp": self.live_fee_bp,
                "live_fee_usd": self.live_fee_usd,
                "modeled_funding_usd": self.modeled_funding_usd,
                "actual_funding_usd": self.actual_funding_usd,
                "reported_live_pnl_usd": self.reported_live_pnl_usd,
                "reported_expected_pnl_usd": self.reported_expected_pnl_usd,
                "liquidity_intent": self.liquidity_intent,
                "live_liquidity": self.live_liquidity,
                "reject_reason": self.reject_reason,
                "advisory_only": self.advisory_only,
            }
        )


@dataclass(frozen=True)
class DriftBreakdown:
    """Exact 7-bucket zero-residual paper-vs-live PnL drift decomposition for one trade."""

    trade_id: str
    sleeve: str
    venue: str
    symbol: str
    side: str
    decision_ts_ms: int
    arrival_ts_ms: int
    latency_ms: int

    paper_qty: float
    submitted_qty: float
    live_filled_qty: float
    unfilled_qty: float
    fill_rate: float
    benchmark_notional_usd: float

    expected_pnl_usd: float
    live_pnl_usd: float
    total_drift_usd: float
    total_drift_bp: float

    # Exact 7-bucket USD decomposition (negative = drag, positive = tailwind)
    signal_timing_drift_usd: float
    spread_and_impact_drift_usd: float
    fill_rate_opportunity_drift_usd: float
    fee_tier_drift_usd: float
    funding_accrual_drift_usd: float
    sizing_and_rounding_drift_usd: float
    unexplained_residual_usd: float

    # Exact 7-bucket bp decomposition (scaled by benchmark_notional_usd)
    signal_timing_drift_bp: float
    spread_and_impact_drift_bp: float
    fill_rate_opportunity_drift_bp: float
    fee_tier_drift_bp: float
    funding_accrual_drift_bp: float
    sizing_and_rounding_drift_bp: float
    unexplained_residual_bp: float

    explained_drift_usd: float
    accounting_break: bool
    dominant_bucket: str
    liquidity_intent: str
    live_liquidity: Optional[str]
    reject_reason: Optional[str]
    advisory_only: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "advisory_only", _require_advisory_only(self.advisory_only))

    def to_dict(self) -> Dict[str, Any]:
        return _json_safe(
            {
                "trade_id": self.trade_id,
                "sleeve": self.sleeve,
                "venue": self.venue,
                "symbol": self.symbol,
                "side": self.side,
                "decision_ts_ms": self.decision_ts_ms,
                "arrival_ts_ms": self.arrival_ts_ms,
                "latency_ms": self.latency_ms,
                "paper_qty": self.paper_qty,
                "submitted_qty": self.submitted_qty,
                "live_filled_qty": self.live_filled_qty,
                "unfilled_qty": self.unfilled_qty,
                "fill_rate": self.fill_rate,
                "benchmark_notional_usd": self.benchmark_notional_usd,
                "expected_pnl_usd": self.expected_pnl_usd,
                "live_pnl_usd": self.live_pnl_usd,
                "total_drift_usd": self.total_drift_usd,
                "total_drift_bp": self.total_drift_bp,
                "signal_timing_drift_usd": self.signal_timing_drift_usd,
                "spread_and_impact_drift_usd": self.spread_and_impact_drift_usd,
                "fill_rate_opportunity_drift_usd": self.fill_rate_opportunity_drift_usd,
                "fee_tier_drift_usd": self.fee_tier_drift_usd,
                "funding_accrual_drift_usd": self.funding_accrual_drift_usd,
                "sizing_and_rounding_drift_usd": self.sizing_and_rounding_drift_usd,
                "unexplained_residual_usd": self.unexplained_residual_usd,
                "signal_timing_drift_bp": self.signal_timing_drift_bp,
                "spread_and_impact_drift_bp": self.spread_and_impact_drift_bp,
                "fill_rate_opportunity_drift_bp": self.fill_rate_opportunity_drift_bp,
                "fee_tier_drift_bp": self.fee_tier_drift_bp,
                "funding_accrual_drift_bp": self.funding_accrual_drift_bp,
                "sizing_and_rounding_drift_bp": self.sizing_and_rounding_drift_bp,
                "unexplained_residual_bp": self.unexplained_residual_bp,
                "explained_drift_usd": self.explained_drift_usd,
                "accounting_break": bool(self.accounting_break),
                "dominant_bucket": self.dominant_bucket,
                "liquidity_intent": self.liquidity_intent,
                "live_liquidity": self.live_liquidity,
                "reject_reason": self.reject_reason,
                "advisory_only": self.advisory_only,
            }
        )


@dataclass(frozen=True)
class CusumState:
    """Strictly causal per-step CUSUM & two-sided Page-Hinkley detector state."""

    index: int
    observation_bp: float
    target_mean_bp: float
    allowance_k_bp: float
    cusum_down_bp: float
    cusum_up_bp: float
    page_hinkley_down_bp: float
    page_hinkley_up_bp: float
    running_mean_bp: float
    running_std_bp: float
    running_m2_bp2: float
    status: str
    throttle_multiplier: float
    warn_breached: bool
    halt_breached: bool
    advisory_only: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "advisory_only", _require_advisory_only(self.advisory_only))
        if self.status not in THROTTLE_BY_STATUS:
            raise ValueError(f"Invalid CUSUM status: {self.status!r}")

    def to_dict(self) -> Dict[str, Any]:
        return _json_safe(
            {
                "index": self.index,
                "observation_bp": self.observation_bp,
                "target_mean_bp": self.target_mean_bp,
                "allowance_k_bp": self.allowance_k_bp,
                "cusum_down_bp": self.cusum_down_bp,
                "cusum_up_bp": self.cusum_up_bp,
                "page_hinkley_down_bp": self.page_hinkley_down_bp,
                "page_hinkley_up_bp": self.page_hinkley_up_bp,
                "running_mean_bp": self.running_mean_bp,
                "running_std_bp": self.running_std_bp,
                "running_m2_bp2": self.running_m2_bp2,
                "status": self.status,
                "throttle_multiplier": self.throttle_multiplier,
                "warn_breached": bool(self.warn_breached),
                "halt_breached": bool(self.halt_breached),
                "advisory_only": self.advisory_only,
            }
        )


@dataclass(frozen=True)
class SleeveHealthVerdict:
    """Advisory health verdict and recommended throttle for a strategy sleeve."""

    sleeve: str
    n_trades: int
    status: str
    recommended_throttle_multiplier: float
    total_drift_usd: float
    total_drift_bp: float
    mean_trade_drift_bp: float
    peak_cusum_down_bp: float
    final_cusum_down_bp: float
    peak_page_hinkley_down_bp: float
    first_warn_index: Optional[int]
    first_halt_index: Optional[int]
    accounting_break_count: int
    dominant_drag_bucket: str
    dominant_drag_share_pct: float
    latest_cusum: Optional[CusumState]
    executive_summary: str
    recommended_action: str
    advisory_only: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "advisory_only", _require_advisory_only(self.advisory_only))
        if self.status not in THROTTLE_BY_STATUS:
            raise ValueError(f"Invalid sleeve status: {self.status!r}")

    def to_dict(self) -> Dict[str, Any]:
        return _json_safe(
            {
                "sleeve": self.sleeve,
                "n_trades": self.n_trades,
                "status": self.status,
                "recommended_throttle_multiplier": self.recommended_throttle_multiplier,
                "total_drift_usd": self.total_drift_usd,
                "total_drift_bp": self.total_drift_bp,
                "mean_trade_drift_bp": self.mean_trade_drift_bp,
                "peak_cusum_down_bp": self.peak_cusum_down_bp,
                "final_cusum_down_bp": self.final_cusum_down_bp,
                "peak_page_hinkley_down_bp": self.peak_page_hinkley_down_bp,
                "first_warn_index": self.first_warn_index,
                "first_halt_index": self.first_halt_index,
                "accounting_break_count": self.accounting_break_count,
                "dominant_drag_bucket": self.dominant_drag_bucket,
                "dominant_drag_share_pct": self.dominant_drag_share_pct,
                "latest_cusum": None if self.latest_cusum is None else self.latest_cusum.to_dict(),
                "executive_summary": self.executive_summary,
                "recommended_action": self.recommended_action,
                "advisory_only": self.advisory_only,
            }
        )


# ---------------------------------------------------------------------------
# 1. Exact 7-Bucket Zero-Residual PnL Drift Decomposition
# ---------------------------------------------------------------------------

def decompose_trade_drift(record: TradeComparisonRecord) -> DriftBreakdown:
    """Compute exact 7-bucket zero-residual paper-vs-live PnL drift decomposition.

    Exact telescoping identity (computed in high-precision ``Decimal``):
      ``signal_timing_drift_usd + spread_and_impact_drift_usd
        + fill_rate_opportunity_drift_usd + fee_tier_drift_usd
        + funding_accrual_drift_usd + sizing_and_rounding_drift_usd
        + unexplained_residual_usd == live_pnl_usd - expected_pnl_usd``

    On every reconciled trade, ``abs(unexplained_residual_usd) < 1e-8`` (exact 0.0
    in Decimal). A non-zero residual immediately flags a data/accounting break.
    """
    if not isinstance(record, TradeComparisonRecord):
        raise TypeError(f"record must be a TradeComparisonRecord, got {type(record).__name__}")

    _, side_sign_int = _normalize_side(record.side)
    s = Decimal(side_sign_int)

    q_paper = _to_dec(record.paper_qty)
    q_sub = _to_dec(record.submitted_qty if record.submitted_qty is not None else record.paper_qty)
    q_fill = _to_dec(record.live_filled_qty)
    q_unfilled = q_sub - q_fill
    q_size_delta = q_sub - q_paper

    p_d = _to_dec(record.decision_price)
    p_a = _to_dec(record.arrival_price)
    p_m = _to_dec(record.markout_price)

    if record.paper_exec_price is not None:
        p_p = _to_dec(record.paper_exec_price)
    else:
        slip_bp = _to_dec(record.modeled_slippage_bp)
        p_p = p_d * (_DEC_ONE + s * slip_bp / _DEC_BP_SCALE)

    # Arrival-shifted modeled execution price: P_p^(a) = P_a + (P_p - P_d).
    p_p_arr = p_a + (p_p - p_d)
    p_l = _to_dec(record.live_fill_price) if record.live_fill_price is not None else p_p_arr

    f_mod = _to_dec(record.modeled_fee_bp)
    phi_p = p_p * (f_mod / _DEC_BP_SCALE)  # modeled fee per base unit
    fee_paper = q_paper * phi_p

    if record.live_fee_usd is not None:
        fee_live = _to_dec(record.live_fee_usd)
    else:
        f_live = _to_dec(record.live_fee_bp if record.live_fee_bp is not None else record.modeled_fee_bp)
        fee_live = (q_fill * p_l * (f_live / _DEC_BP_SCALE)) if q_fill > _DEC_ZERO else _DEC_ZERO

    fund_mod = _to_dec(record.modeled_funding_usd)
    fund_live = _to_dec(record.actual_funding_usd)

    # Exact Paper & Calculated Live PnL
    expected_pnl_calc = s * q_paper * (p_m - p_p) - fee_paper + fund_mod
    live_pnl_calc = (
        (s * q_fill * (p_m - p_l) if q_fill > _DEC_ZERO else _DEC_ZERO)
        - fee_live
        + fund_live
    )

    expected_pnl_eff = (
        _to_dec(record.reported_expected_pnl_usd)
        if record.reported_expected_pnl_usd is not None
        else expected_pnl_calc
    )
    live_pnl_eff = (
        _to_dec(record.reported_live_pnl_usd)
        if record.reported_live_pnl_usd is not None
        else live_pnl_calc
    )
    total_drift = live_pnl_eff - expected_pnl_eff

    # Exact 6 explained buckets (telescoping V_0 -> V_1 -> V_2 -> V_3 -> V_4 -> V_5 -> V_6)
    b_signal_timing = -s * q_sub * (p_a - p_d)
    b_spread_impact = (-s * q_fill * (p_l - p_p_arr)) if q_fill > _DEC_ZERO else _DEC_ZERO
    b_fill_opp = -q_unfilled * (s * (p_m - p_p_arr) - phi_p)
    b_fee_tier = q_fill * phi_p - fee_live
    b_funding = fund_live - fund_mod
    b_sizing = q_size_delta * (s * (p_m - p_p) - phi_p)

    explained_drift = (
        b_signal_timing
        + b_spread_impact
        + b_fill_opp
        + b_fee_tier
        + b_funding
        + b_sizing
    )
    b_residual = total_drift - explained_drift

    # Benchmark notional for basis-point scaling
    if q_paper > _DEC_ZERO:
        bench_notional = q_paper * p_d
    else:
        cand_sub = q_sub * p_d
        cand_fill = (q_fill * p_l) if q_fill > _DEC_ZERO else _DEC_ZERO
        bench_notional = cand_sub if cand_sub >= cand_fill else cand_fill

    fill_rate = float(q_fill / q_sub) if q_sub > _DEC_ZERO else (1.0 if q_fill == _DEC_ZERO else 0.0)
    fill_rate = max(0.0, fill_rate)

    bucket_map: List[Tuple[str, Decimal]] = [
        ("signal_timing_drift_usd", b_signal_timing),
        ("spread_and_impact_drift_usd", b_spread_impact),
        ("fill_rate_opportunity_drift_usd", b_fill_opp),
        ("fee_tier_drift_usd", b_fee_tier),
        ("funding_accrual_drift_usd", b_funding),
        ("sizing_and_rounding_drift_usd", b_sizing),
        ("unexplained_residual_usd", b_residual),
    ]
    max_abs_bucket = max(abs(val) for _, val in bucket_map)
    if max_abs_bucket <= _DEC_ZERO:
        dominant_bucket = "none"
    else:
        dominant_bucket = max(bucket_map, key=lambda item: abs(item[1]))[0]

    residual_float = float(b_residual)
    accounting_break = abs(residual_float) >= ACCOUNTING_BREAK_TOL_USD

    return DriftBreakdown(
        trade_id=record.trade_id,
        sleeve=record.sleeve,
        venue=record.venue,
        symbol=record.symbol,
        side=record.side,
        decision_ts_ms=record.decision_ts_ms,
        arrival_ts_ms=record.arrival_ts_ms,
        latency_ms=int(record.arrival_ts_ms - record.decision_ts_ms),
        paper_qty=float(q_paper),
        submitted_qty=float(q_sub),
        live_filled_qty=float(q_fill),
        unfilled_qty=float(q_unfilled),
        fill_rate=float(fill_rate),
        benchmark_notional_usd=float(bench_notional),
        expected_pnl_usd=float(expected_pnl_eff),
        live_pnl_usd=float(live_pnl_eff),
        total_drift_usd=float(total_drift),
        total_drift_bp=_dec_to_bp(total_drift, bench_notional),
        signal_timing_drift_usd=float(b_signal_timing),
        spread_and_impact_drift_usd=float(b_spread_impact),
        fill_rate_opportunity_drift_usd=float(b_fill_opp),
        fee_tier_drift_usd=float(b_fee_tier),
        funding_accrual_drift_usd=float(b_funding),
        sizing_and_rounding_drift_usd=float(b_sizing),
        unexplained_residual_usd=0.0 if residual_float == 0.0 else residual_float,
        signal_timing_drift_bp=_dec_to_bp(b_signal_timing, bench_notional),
        spread_and_impact_drift_bp=_dec_to_bp(b_spread_impact, bench_notional),
        fill_rate_opportunity_drift_bp=_dec_to_bp(b_fill_opp, bench_notional),
        fee_tier_drift_bp=_dec_to_bp(b_fee_tier, bench_notional),
        funding_accrual_drift_bp=_dec_to_bp(b_funding, bench_notional),
        sizing_and_rounding_drift_bp=_dec_to_bp(b_sizing, bench_notional),
        unexplained_residual_bp=_dec_to_bp(b_residual, bench_notional),
        explained_drift_usd=float(explained_drift),
        accounting_break=bool(accounting_break),
        dominant_bucket=dominant_bucket,
        liquidity_intent=record.liquidity_intent,
        live_liquidity=record.live_liquidity,
        reject_reason=record.reject_reason,
        advisory_only=True,
    )


def _summarize_breakdown_group(breakdowns: Sequence[DriftBreakdown]) -> Dict[str, Any]:
    """Exact Decimal aggregation of a group of DriftBreakdown records."""
    n = len(breakdowns)
    if n == 0:
        empty_buckets_usd = {name: 0.0 for name in DRIFT_BUCKET_NAMES}
        empty_buckets_bp = {name: 0.0 for name in _BUCKET_BP_NAMES}
        return _json_safe(
            {
                "n_trades": 0,
                "total_paper_qty": 0.0,
                "total_submitted_qty": 0.0,
                "total_live_filled_qty": 0.0,
                "total_unfilled_qty": 0.0,
                "fill_rate_weighted": 1.0,
                "mean_latency_ms": 0.0,
                "p95_latency_ms": 0.0,
                "benchmark_notional_usd": 0.0,
                "expected_pnl_usd": 0.0,
                "live_pnl_usd": 0.0,
                "total_drift_usd": 0.0,
                "total_drift_bp": 0.0,
                "mean_trade_drift_bp": 0.0,
                **empty_buckets_usd,
                **empty_buckets_bp,
                "explained_drift_usd": 0.0,
                "gross_drag_usd": 0.0,
                "dominant_drag_bucket": "none",
                "dominant_drag_share_pct": 0.0,
                "accounting_break_count": 0,
                "max_abs_residual_usd": 0.0,
                "identity_verified": True,
                "advisory_only": True,
            }
        )

    tot_paper = _DEC_ZERO
    tot_sub = _DEC_ZERO
    tot_fill = _DEC_ZERO
    tot_unfilled = _DEC_ZERO
    tot_notional = _DEC_ZERO
    tot_exp_pnl = _DEC_ZERO
    tot_live_pnl = _DEC_ZERO
    tot_drift = _DEC_ZERO
    tot_explained = _DEC_ZERO

    bucket_sums: Dict[str, Decimal] = {name: _DEC_ZERO for name in DRIFT_BUCKET_NAMES}
    latencies: List[float] = []
    trade_drifts_bp: List[float] = []
    break_count = 0
    max_abs_res = 0.0

    for bd in breakdowns:
        tot_paper += _to_dec(bd.paper_qty)
        tot_sub += _to_dec(bd.submitted_qty)
        tot_fill += _to_dec(bd.live_filled_qty)
        tot_unfilled += _to_dec(bd.unfilled_qty)
        tot_notional += _to_dec(bd.benchmark_notional_usd)
        tot_exp_pnl += _to_dec(bd.expected_pnl_usd)
        tot_live_pnl += _to_dec(bd.live_pnl_usd)
        tot_drift += _to_dec(bd.total_drift_usd)
        tot_explained += _to_dec(bd.explained_drift_usd)

        for name in DRIFT_BUCKET_NAMES:
            bucket_sums[name] += _to_dec(getattr(bd, name))

        latencies.append(float(bd.latency_ms))
        trade_drifts_bp.append(float(bd.total_drift_bp))
        if bd.accounting_break:
            break_count += 1
        max_abs_res = max(max_abs_res, abs(float(bd.unexplained_residual_usd)))

    # Re-verify group identity explicitly
    agg_residual = tot_drift - sum(bucket_sums[name] for name in EXPLAINED_BUCKET_NAMES)
    bucket_sums["unexplained_residual_usd"] = agg_residual

    # Weighted fill rate using decision-price notional proxy across heterogeneous symbols
    sub_notional = _DEC_ZERO
    fill_notional = _DEC_ZERO
    for bd in breakdowns:
        if bd.paper_qty > 0.0:
            unit_px = _to_dec(bd.benchmark_notional_usd) / _to_dec(bd.paper_qty)
        elif bd.submitted_qty > 0.0:
            unit_px = _to_dec(bd.benchmark_notional_usd) / _to_dec(bd.submitted_qty)
        else:
            unit_px = _DEC_ZERO
        sub_notional += _to_dec(bd.submitted_qty) * unit_px
        fill_notional += _to_dec(bd.live_filled_qty) * unit_px
    if sub_notional > _DEC_ZERO:
        fill_rate_weighted = float(fill_notional / sub_notional)
    elif tot_sub > _DEC_ZERO:
        fill_rate_weighted = float(tot_fill / tot_sub)
    else:
        fill_rate_weighted = 1.0

    # Gross negative drag attribution across the 7 buckets
    gross_drag = sum((-val for val in bucket_sums.values() if val < _DEC_ZERO), _DEC_ZERO)
    if gross_drag > _DEC_ZERO:
        worst_bucket, worst_val = min(bucket_sums.items(), key=lambda item: item[1])
        dominant_drag_bucket = worst_bucket
        dominant_drag_share_pct = float((-worst_val / gross_drag) * Decimal("100"))
    else:
        dominant_drag_bucket = "none"
        dominant_drag_share_pct = 0.0

    lat_arr = np.asarray(latencies, dtype=np.float64)
    mean_latency_ms = float(np.mean(lat_arr))
    p95_latency_ms = float(np.percentile(lat_arr, 95))
    mean_trade_drift_bp = float(np.mean(np.asarray(trade_drifts_bp, dtype=np.float64)))

    buckets_usd_out = {name: float(bucket_sums[name]) for name in DRIFT_BUCKET_NAMES}
    buckets_bp_out = {
        bp_name: _dec_to_bp(bucket_sums[usd_name], tot_notional)
        for usd_name, bp_name in zip(DRIFT_BUCKET_NAMES, _BUCKET_BP_NAMES)
    }

    agg_res_float = float(agg_residual)
    identity_verified = (break_count == 0) and (abs(agg_res_float) < ACCOUNTING_BREAK_TOL_USD)

    return _json_safe(
        {
            "n_trades": n,
            "total_paper_qty": float(tot_paper),
            "total_submitted_qty": float(tot_sub),
            "total_live_filled_qty": float(tot_fill),
            "total_unfilled_qty": float(tot_unfilled),
            "fill_rate_weighted": float(max(0.0, fill_rate_weighted)),
            "mean_latency_ms": mean_latency_ms,
            "p95_latency_ms": p95_latency_ms,
            "benchmark_notional_usd": float(tot_notional),
            "expected_pnl_usd": float(tot_exp_pnl),
            "live_pnl_usd": float(tot_live_pnl),
            "total_drift_usd": float(tot_drift),
            "total_drift_bp": _dec_to_bp(tot_drift, tot_notional),
            "mean_trade_drift_bp": mean_trade_drift_bp,
            **buckets_usd_out,
            **buckets_bp_out,
            "explained_drift_usd": float(tot_explained),
            "gross_drag_usd": float(gross_drag),
            "dominant_drag_bucket": dominant_drag_bucket,
            "dominant_drag_share_pct": dominant_drag_share_pct,
            "accounting_break_count": int(break_count),
            "max_abs_residual_usd": float(max(max_abs_res, abs(agg_res_float))),
            "identity_verified": bool(identity_verified),
            "advisory_only": True,
        }
    )


def _to_breakdowns(
    records: Sequence[Union[TradeComparisonRecord, DriftBreakdown]],
) -> List[DriftBreakdown]:
    out: List[DriftBreakdown] = []
    for idx, rec in enumerate(records):
        if isinstance(rec, DriftBreakdown):
            out.append(rec)
        elif isinstance(rec, TradeComparisonRecord):
            out.append(decompose_trade_drift(rec))
        else:
            raise TypeError(
                f"records[{idx}] must be TradeComparisonRecord or DriftBreakdown, got {type(rec).__name__}"
            )
    return out


def aggregate_drift_forensics(
    records: Sequence[Union[TradeComparisonRecord, DriftBreakdown]],
) -> Dict[str, Any]:
    """Aggregate exact 7-bucket drift forensics across portfolio, sleeves, and venues."""
    breakdowns = _to_breakdowns(records)

    by_sleeve_raw: Dict[str, List[DriftBreakdown]] = {}
    by_venue_raw: Dict[str, List[DriftBreakdown]] = {}
    by_pair_raw: Dict[str, List[DriftBreakdown]] = {}

    break_trade_ids: List[str] = []
    max_abs_residual = 0.0

    for bd in breakdowns:
        by_sleeve_raw.setdefault(bd.sleeve, []).append(bd)
        by_venue_raw.setdefault(bd.venue, []).append(bd)
        by_pair_raw.setdefault(f"{bd.sleeve}::{bd.venue}", []).append(bd)
        max_abs_residual = max(max_abs_residual, abs(float(bd.unexplained_residual_usd)))
        if bd.accounting_break:
            break_trade_ids.append(bd.trade_id)

    portfolio = _summarize_breakdown_group(breakdowns)
    by_sleeve = {k: _summarize_breakdown_group(by_sleeve_raw[k]) for k in sorted(by_sleeve_raw)}
    by_venue = {k: _summarize_breakdown_group(by_venue_raw[k]) for k in sorted(by_venue_raw)}
    by_sleeve_venue = {k: _summarize_breakdown_group(by_pair_raw[k]) for k in sorted(by_pair_raw)}

    max_abs_residual = max(max_abs_residual, float(portfolio["max_abs_residual_usd"]))
    zero_residual_verified = (len(break_trade_ids) == 0) and (max_abs_residual < ACCOUNTING_BREAK_TOL_USD)

    return _json_safe(
        {
            "advisory_only": True,
            "n_trades": len(breakdowns),
            "n_sleeves": len(by_sleeve),
            "n_venues": len(by_venue),
            "portfolio": portfolio,
            "by_sleeve": by_sleeve,
            "by_venue": by_venue,
            "by_sleeve_venue": by_sleeve_venue,
            "accounting_break_count": len(break_trade_ids),
            "accounting_break_trade_ids": break_trade_ids,
            "identity_max_abs_residual_usd": max_abs_residual,
            "zero_residual_verified": zero_residual_verified,
            "trades": [bd.to_dict() for bd in breakdowns],
        }
    )


# ---------------------------------------------------------------------------
# 2. Online CUSUM & Two-Sided Page-Hinkley Circuit-Breaker + ARL Calibration
# ---------------------------------------------------------------------------

def _siegmund_arl(
    threshold_h_bp: float,
    allowance_k_bp: float,
    sigma_bp: float,
    shift_bp: float,
) -> float:
    """Siegmund (1985) Brownian overshoot approximation for one-sided Gaussian CUSUM ARL."""
    h_eff = (threshold_h_bp / sigma_bp) + _SIEGMUND_RHO
    theta = (shift_bp - allowance_k_bp) / sigma_bp
    if abs(theta) < 1e-9:
        return min(_MAX_ARL_CAP, h_eff * h_eff)
    arg = -2.0 * theta * h_eff
    if arg > 500.0:
        return _MAX_ARL_CAP
    if arg < -500.0:
        val = (2.0 * theta * h_eff - 1.0) / (2.0 * theta * theta)
    else:
        val = (math.expm1(arg) + 2.0 * theta * h_eff) / (2.0 * theta * theta)
    if not math.isfinite(val) or val <= 0.0:
        return _MAX_ARL_CAP
    return float(min(_MAX_ARL_CAP, max(1.0, val)))


def _markov_chain_arl(
    threshold_h_bp: float,
    allowance_k_bp: float,
    sigma_bp: float,
    shift_bp: float,
    n_states: int,
) -> float:
    """Brook & Evans (1972) exact discrete-time Markov chain ARL for Gaussian CUSUM."""
    m = _require_int("n_states", n_states)
    if m < 8:
        raise ValueError(f"n_states must be >= 8, got {m}")
    w = threshold_h_bp / float(m - 1)
    centers = np.empty(m, dtype=np.float64)
    centers[0] = 0.0
    for j in range(1, m):
        centers[j] = (j - 0.5) * w

    mu_y = shift_bp - allowance_k_bp
    inv_sig = 1.0 / sigma_bp

    # Transition matrix R across transient states 0..m-1 (breach > h is absorbing).
    r_mat = np.zeros((m, m), dtype=np.float64)
    for i in range(m):
        ci = float(centers[i])
        r_mat[i, 0] = _norm_cdf((0.0 - ci - mu_y) * inv_sig)
        prev_cdf = r_mat[i, 0]
        for j in range(1, m):
            upper = j * w
            curr_cdf = _norm_cdf((upper - ci - mu_y) * inv_sig)
            r_mat[i, j] = max(0.0, curr_cdf - prev_cdf)
            prev_cdf = curr_cdf

    a_mat = np.eye(m, dtype=np.float64) - r_mat
    cond = float(np.linalg.cond(a_mat))
    if not math.isfinite(cond) or cond > 1e11:
        return _siegmund_arl(threshold_h_bp, allowance_k_bp, sigma_bp, shift_bp)
    try:
        arl_vec = np.linalg.solve(a_mat, np.ones(m, dtype=np.float64))
    except np.linalg.LinAlgError:
        return _siegmund_arl(threshold_h_bp, allowance_k_bp, sigma_bp, shift_bp)

    arl0 = float(arl_vec[0])
    if not math.isfinite(arl0) or arl0 <= 0.0:
        return _siegmund_arl(threshold_h_bp, allowance_k_bp, sigma_bp, shift_bp)
    return float(min(_MAX_ARL_CAP, max(1.0, arl0)))


def estimate_cusum_arl(
    threshold_h_bp: float,
    allowance_k_bp: float,
    sigma_bp: float,
    shift_bp: float = 0.0,
    *,
    method: str = "markov",
    n_states: int = 64,
) -> float:
    """Estimate one-sided downward CUSUM Average Run Length under Gaussian drift noise.

    Parameters
    ----------
    threshold_h_bp : float
        CUSUM decision boundary ``h > 0`` in bp.
    allowance_k_bp : float
        Reference slack parameter ``k > 0`` in bp.
    sigma_bp : float
        Per-observation innovation standard deviation ``sigma > 0`` in bp.
    shift_bp : float, default 0.0
        Magnitude of downward adverse mean shift ``delta >= 0`` in bp (0.0 computes
        in-control null ``ARL0``; > 0 computes out-of-control detection delay ``ARL1``).
    method : {"markov", "siegmund"}, default "markov"
        ``"markov"`` uses Brook & Evans (1972) discrete-state Markov chain;
        ``"siegmund"`` uses Siegmund (1985) closed-form overshoot approximation.
    """
    h = _require_positive("threshold_h_bp", threshold_h_bp)
    k = _require_positive("allowance_k_bp", allowance_k_bp)
    sig = _require_positive("sigma_bp", sigma_bp)
    delta = _require_non_negative("shift_bp", shift_bp)

    m_norm = _require_non_empty_str("method", method).lower()
    if m_norm == "siegmund":
        return _siegmund_arl(h, k, sig, delta)
    if m_norm == "markov":
        return _markov_chain_arl(h, k, sig, delta, n_states=n_states)
    raise ValueError(f"method must be 'markov' or 'siegmund', got {method!r}")


def calibrate_cusum_thresholds(
    sigma_bp: float,
    *,
    target_arl0_warn: float = 250.0,
    target_arl0_halt: float = 2000.0,
    target_shift_bp: float = 3.0,
    method: str = "siegmund",
    n_states: int = 64,
) -> Dict[str, Any]:
    """Calibrate ``allowance_k_bp``, ``warn_h_bp``, and ``halt_h_bp`` for target ARL0s.

    Uses the SPRT-optimal reference slack ``k = target_shift_bp / 2`` and solves
    monotonically via bisection for the warning and halt boundaries.
    """
    sig = _require_positive("sigma_bp", sigma_bp)
    t_warn = _require_positive("target_arl0_warn", target_arl0_warn)
    t_halt = _require_positive("target_arl0_halt", target_arl0_halt)
    shift = _require_positive("target_shift_bp", target_shift_bp)
    if t_warn <= 2.0:
        raise ValueError("target_arl0_warn must be > 2.0")
    if t_halt <= t_warn:
        raise ValueError("target_arl0_halt must be strictly > target_arl0_warn")

    k_bp = 0.5 * shift

    def _solve_h(target_arl: float) -> float:
        lo = 1e-4 * sig
        hi = 2.0 * sig
        while estimate_cusum_arl(hi, k_bp, sig, 0.0, method=method, n_states=n_states) < target_arl:
            hi *= 2.0
            if hi > 1e6 * sig:
                break
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            arl_mid = estimate_cusum_arl(mid, k_bp, sig, 0.0, method=method, n_states=n_states)
            if arl_mid < target_arl:
                lo = mid
            else:
                hi = mid
        return 0.5 * (lo + hi)

    warn_h = _solve_h(t_warn)
    halt_h = max(warn_h + 1e-6, _solve_h(t_halt))

    return _json_safe(
        {
            "advisory_only": True,
            "method": method.lower(),
            "sigma_bp": sig,
            "target_shift_bp": shift,
            "allowance_k_bp": k_bp,
            "warn_h_bp": warn_h,
            "halt_h_bp": halt_h,
            "target_arl0_warn": t_warn,
            "target_arl0_halt": t_halt,
            "achieved_arl0_warn": estimate_cusum_arl(warn_h, k_bp, sig, 0.0, method=method, n_states=n_states),
            "achieved_arl0_halt": estimate_cusum_arl(halt_h, k_bp, sig, 0.0, method=method, n_states=n_states),
            "expected_arl1_warn_at_shift": estimate_cusum_arl(
                warn_h, k_bp, sig, shift, method=method, n_states=n_states
            ),
            "expected_arl1_halt_at_shift": estimate_cusum_arl(
                halt_h, k_bp, sig, shift, method=method, n_states=n_states
            ),
        }
    )


def _validate_cusum_params(
    target_mean_bp: float,
    allowance_k_bp: float,
    warn_h_bp: float,
    halt_h_bp: float,
) -> Tuple[float, float, float, float]:
    mu0 = _require_finite("target_mean_bp", target_mean_bp)
    k = _require_positive("allowance_k_bp", allowance_k_bp)
    warn_h = _require_positive("warn_h_bp", warn_h_bp)
    halt_h = _require_positive("halt_h_bp", halt_h_bp)
    if halt_h <= warn_h:
        raise ValueError(f"halt_h_bp ({halt_h}) must be strictly > warn_h_bp ({warn_h})")
    return mu0, k, warn_h, halt_h


def _cusum_step_internal(
    *,
    index: int,
    x_bp: float,
    mu0: float,
    k: float,
    warn_h: float,
    halt_h: float,
    sticky_halt: bool,
    prev_down: float,
    prev_up: float,
    prev_ph_down: float,
    prev_ph_up: float,
    prev_mean: float,
    prev_m2: float,
    prev_halted: bool,
) -> Tuple[CusumState, float, bool]:
    # Strictly causal Welford online mean/std using x_0..x_index only
    n = index + 1
    delta = x_bp - prev_mean
    mean = prev_mean + delta / float(n)
    delta2 = x_bp - mean
    m2 = prev_m2 + delta * delta2
    running_std = math.sqrt(max(0.0, m2 / float(n - 1))) if n >= 2 else 0.0

    # One-sided downward CUSUM (primary alpha-decay / adverse drift breaker)
    cusum_down = max(0.0, prev_down + (mu0 - x_bp - k))
    # One-sided upward CUSUM (diagnostic positive model divergence)
    cusum_up = max(0.0, prev_up + (x_bp - mu0 - k))

    # Two-sided Page-Hinkley relative to strictly causal running mean
    ph_down = max(0.0, prev_ph_down + (mean - x_bp - k))
    ph_up = max(0.0, prev_ph_up + (x_bp - mean - k))

    halt_hit_now = cusum_down >= halt_h
    halted = (prev_halted or halt_hit_now) if sticky_halt else halt_hit_now
    warn_hit_now = cusum_down >= warn_h

    if halted:
        status = STATUS_RED
    elif warn_hit_now:
        status = STATUS_YELLOW
    else:
        status = STATUS_GREEN

    throttle = THROTTLE_BY_STATUS[status]

    state = CusumState(
        index=int(index),
        observation_bp=float(x_bp),
        target_mean_bp=float(mu0),
        allowance_k_bp=float(k),
        cusum_down_bp=float(cusum_down),
        cusum_up_bp=float(cusum_up),
        page_hinkley_down_bp=float(ph_down),
        page_hinkley_up_bp=float(ph_up),
        running_mean_bp=float(mean),
        running_std_bp=float(running_std),
        running_m2_bp2=float(m2),
        status=status,
        throttle_multiplier=float(throttle),
        warn_breached=bool(halted or warn_hit_now),
        halt_breached=bool(halted),
        advisory_only=True,
    )
    return state, m2, halted


def cusum_step(
    prev_state: Optional[CusumState],
    observation_bp: float,
    *,
    target_mean_bp: float = 0.0,
    allowance_k_bp: float = 1.5,
    warn_h_bp: float = 12.0,
    halt_h_bp: float = 25.0,
    sticky_halt: bool = True,
) -> CusumState:
    """Advance the strictly causal CUSUM & Page-Hinkley detector by one observation."""
    mu0, k, warn_h, halt_h = _validate_cusum_params(
        target_mean_bp, allowance_k_bp, warn_h_bp, halt_h_bp
    )
    x_bp = _require_finite("observation_bp", observation_bp)

    if prev_state is None:
        state, _, _ = _cusum_step_internal(
            index=0,
            x_bp=x_bp,
            mu0=mu0,
            k=k,
            warn_h=warn_h,
            halt_h=halt_h,
            sticky_halt=bool(sticky_halt),
            prev_down=0.0,
            prev_up=0.0,
            prev_ph_down=0.0,
            prev_ph_up=0.0,
            prev_mean=0.0,
            prev_m2=0.0,
            prev_halted=False,
        )
        return state

    if not isinstance(prev_state, CusumState):
        raise TypeError(f"prev_state must be CusumState or None, got {type(prev_state).__name__}")

    prev_n = prev_state.index + 1
    state, _, _ = _cusum_step_internal(
        index=prev_n,
        x_bp=x_bp,
        mu0=mu0,
        k=k,
        warn_h=warn_h,
        halt_h=halt_h,
        sticky_halt=bool(sticky_halt),
        prev_down=prev_state.cusum_down_bp,
        prev_up=prev_state.cusum_up_bp,
        prev_ph_down=prev_state.page_hinkley_down_bp,
        prev_ph_up=prev_state.page_hinkley_up_bp,
        prev_mean=prev_state.running_mean_bp,
        prev_m2=prev_state.running_m2_bp2,
        prev_halted=prev_state.halt_breached,
    )
    return state


def run_cusum_drift_detector_causal(
    drift_bp_series: Sequence[float],
    target_mean_bp: float = 0.0,
    allowance_k_bp: float = 1.5,
    warn_h_bp: float = 12.0,
    halt_h_bp: float = 25.0,
    *,
    sticky_halt: bool = True,
    sigma_bp: Optional[float] = None,
    arl_method: str = "siegmund",
) -> Dict[str, Any]:
    """Strictly causal sequential downward CUSUM & two-sided Page-Hinkley drift detector.

    Recursion (zero lookahead):
      ``S_t = max(0.0, S_{t-1} + (target_mean_bp - x_t - allowance_k_bp))``

    Escalation:
      ``GREEN`` (1.0x) -> ``YELLOW_THROTTLE_50PCT`` (0.5x at ``warn_h_bp``)
      -> ``RED_HALT_SLEEVE`` (0.0x at ``halt_h_bp``, sticky by default).
    """
    mu0, k, warn_h, halt_h = _validate_cusum_params(
        target_mean_bp, allowance_k_bp, warn_h_bp, halt_h_bp
    )
    explicit_sig = None if sigma_bp is None else _require_positive("sigma_bp", sigma_bp)

    obs_list = [_require_finite(f"drift_bp_series[{i}]", v) for i, v in enumerate(drift_bp_series)]
    n_obs = len(obs_list)

    if n_obs == 0:
        arl0_warn = (
            estimate_cusum_arl(warn_h, k, explicit_sig, 0.0, method=arl_method)
            if explicit_sig is not None
            else None
        )
        arl0_halt = (
            estimate_cusum_arl(halt_h, k, explicit_sig, 0.0, method=arl_method)
            if explicit_sig is not None
            else None
        )
        return _json_safe(
            {
                "advisory_only": True,
                "n_observations": 0,
                "target_mean_bp": mu0,
                "allowance_k_bp": k,
                "warn_h_bp": warn_h,
                "halt_h_bp": halt_h,
                "sticky_halt": bool(sticky_halt),
                "final_status": STATUS_GREEN,
                "recommended_throttle_multiplier": 1.0,
                "final_cusum_down_bp": 0.0,
                "final_cusum_up_bp": 0.0,
                "final_page_hinkley_down_bp": 0.0,
                "final_page_hinkley_up_bp": 0.0,
                "peak_cusum_down_bp": 0.0,
                "peak_cusum_down_index": None,
                "peak_cusum_up_bp": 0.0,
                "peak_page_hinkley_down_bp": 0.0,
                "peak_page_hinkley_up_bp": 0.0,
                "first_warn_index": None,
                "first_halt_index": None,
                "first_breach_index": None,
                "estimated_sigma_bp": explicit_sig,
                "calibrated_arl0_warn": arl0_warn,
                "calibrated_arl0_halt": arl0_halt,
                "steps": [],
            }
        )

    states: List[CusumState] = []
    prev_down = 0.0
    prev_up = 0.0
    prev_ph_down = 0.0
    prev_ph_up = 0.0
    prev_mean = 0.0
    prev_m2 = 0.0
    prev_halted = False

    peak_down = -1.0
    peak_down_idx = 0
    peak_up = 0.0
    peak_ph_down = 0.0
    peak_ph_up = 0.0
    first_warn_idx: Optional[int] = None
    first_halt_idx: Optional[int] = None

    for idx, x_bp in enumerate(obs_list):
        st, prev_m2, prev_halted = _cusum_step_internal(
            index=idx,
            x_bp=x_bp,
            mu0=mu0,
            k=k,
            warn_h=warn_h,
            halt_h=halt_h,
            sticky_halt=bool(sticky_halt),
            prev_down=prev_down,
            prev_up=prev_up,
            prev_ph_down=prev_ph_down,
            prev_ph_up=prev_ph_up,
            prev_mean=prev_mean,
            prev_m2=prev_m2,
            prev_halted=prev_halted,
        )
        states.append(st)
        prev_down = st.cusum_down_bp
        prev_up = st.cusum_up_bp
        prev_ph_down = st.page_hinkley_down_bp
        prev_ph_up = st.page_hinkley_up_bp
        prev_mean = st.running_mean_bp

        if st.cusum_down_bp > peak_down:
            peak_down = st.cusum_down_bp
            peak_down_idx = idx
        if st.cusum_up_bp > peak_up:
            peak_up = st.cusum_up_bp
        if st.page_hinkley_down_bp > peak_ph_down:
            peak_ph_down = st.page_hinkley_down_bp
        if st.page_hinkley_up_bp > peak_ph_up:
            peak_ph_up = st.page_hinkley_up_bp
        if first_warn_idx is None and st.warn_breached:
            first_warn_idx = idx
        if first_halt_idx is None and st.halt_breached:
            first_halt_idx = idx

    final = states[-1]
    sig_used: Optional[float] = explicit_sig
    if sig_used is None and final.running_std_bp > 0.0:
        sig_used = float(final.running_std_bp)

    arl0_warn = (
        estimate_cusum_arl(warn_h, k, sig_used, 0.0, method=arl_method)
        if sig_used is not None and sig_used > 0.0
        else None
    )
    arl0_halt = (
        estimate_cusum_arl(halt_h, k, sig_used, 0.0, method=arl_method)
        if sig_used is not None and sig_used > 0.0
        else None
    )

    first_breach_idx = first_warn_idx if first_warn_idx is not None else first_halt_idx

    return _json_safe(
        {
            "advisory_only": True,
            "n_observations": n_obs,
            "target_mean_bp": mu0,
            "allowance_k_bp": k,
            "warn_h_bp": warn_h,
            "halt_h_bp": halt_h,
            "sticky_halt": bool(sticky_halt),
            "final_status": final.status,
            "recommended_throttle_multiplier": final.throttle_multiplier,
            "final_cusum_down_bp": final.cusum_down_bp,
            "final_cusum_up_bp": final.cusum_up_bp,
            "final_page_hinkley_down_bp": final.page_hinkley_down_bp,
            "final_page_hinkley_up_bp": final.page_hinkley_up_bp,
            "peak_cusum_down_bp": float(max(0.0, peak_down)),
            "peak_cusum_down_index": int(peak_down_idx),
            "peak_cusum_up_bp": float(peak_up),
            "peak_page_hinkley_down_bp": float(peak_ph_down),
            "peak_page_hinkley_up_bp": float(peak_ph_up),
            "first_warn_index": first_warn_idx,
            "first_halt_index": first_halt_idx,
            "first_breach_index": first_breach_idx,
            "estimated_sigma_bp": sig_used,
            "calibrated_arl0_warn": arl0_warn,
            "calibrated_arl0_halt": arl0_halt,
            "steps": [s.to_dict() for s in states],
        }
    )


# ---------------------------------------------------------------------------
# 3. Root-Cause Attribution, Sleeve Verdicts & Institutional Terminal Diagnostics
# ---------------------------------------------------------------------------

def _causal_sort_breakdowns(breakdowns: Sequence[DriftBreakdown]) -> List[DriftBreakdown]:
    return sorted(
        breakdowns,
        key=lambda bd: (bd.arrival_ts_ms, bd.decision_ts_ms, bd.trade_id),
    )


def _describe_bucket_cause(
    bucket: str,
    venue: str,
    venue_breakdowns: Sequence[DriftBreakdown],
) -> Tuple[str, str]:
    """Return (cause_label, plural_verb) tailored to venue execution telemetry."""
    if bucket == "fill_rate_opportunity_drift_usd":
        total_unfilled = 0.0
        maker_unfilled = 0.0
        for bd in venue_breakdowns:
            unfilled = max(0.0, bd.unfilled_qty)
            if unfilled <= 0.0:
                continue
            total_unfilled += unfilled
            reason_l = (bd.reject_reason or "").lower()
            if bd.liquidity_intent == "maker" or "queue" in reason_l or "maker" in reason_l:
                maker_unfilled += unfilled
        if total_unfilled > 0.0 and maker_unfilled >= 0.5 * total_unfilled:
            return f"Maker queue misses on {venue}", "explain"
        return f"Partial fills and missed liquidity on {venue}", "explain"
    if bucket == "signal_timing_drift_usd":
        return f"Decision-to-arrival timing lag on {venue}", "explains"
    if bucket == "spread_and_impact_drift_usd":
        return f"Excess spread and market impact slippage on {venue}", "explains"
    if bucket == "fee_tier_drift_usd":
        return f"Higher-than-modeled fee tier / taker fallback fees on {venue}", "explain"
    if bucket == "funding_accrual_drift_usd":
        return f"Adverse funding accrual divergence on {venue}", "explains"
    if bucket == "sizing_and_rounding_drift_usd":
        return f"Lot-size, min-notional, and cap rounding drag on {venue}", "explains"
    if bucket == "unexplained_residual_usd":
        return f"ACCOUNTING BREAK (unexplained reconciliation residual) on {venue}", "explains"
    return f"Execution drift on {venue}", "explains"


def _build_root_cause_attribution(
    breakdowns: Sequence[DriftBreakdown],
) -> Tuple[List[Dict[str, Any]], float]:
    """Compute bounded [0, 100]% gross-drag root-cause attribution by (venue, bucket)."""
    by_venue: Dict[str, List[DriftBreakdown]] = {}
    for bd in breakdowns:
        by_venue.setdefault(bd.venue, []).append(bd)

    cell_drifts: List[Tuple[str, str, Decimal]] = []
    gross_drag = _DEC_ZERO
    for venue in sorted(by_venue):
        v_bds = by_venue[venue]
        for bname in DRIFT_BUCKET_NAMES:
            val = sum((_to_dec(getattr(bd, bname)) for bd in v_bds), _DEC_ZERO)
            if val < _DEC_ZERO:
                gross_drag += -val
                cell_drifts.append((venue, bname, val))

    if gross_drag <= _DEC_ZERO:
        return [], 0.0

    # Sort by most negative drag USD first, deterministic tie-breaks by venue & bucket.
    cell_drifts.sort(key=lambda item: (item[2], item[0], item[1]))

    entries: List[Dict[str, Any]] = []
    for venue, bname, val in cell_drifts:
        drag_usd = float(val)
        share_pct = float((-val / gross_drag) * Decimal("100"))
        cause_label, verb = _describe_bucket_cause(bname, venue, by_venue[venue])
        plain_english = (
            f"{cause_label} {verb} {share_pct:.1f}% of total live-vs-paper drag "
            f"(${drag_usd:.2f} of -${float(gross_drag):.2f} gross drag)."
        )
        entries.append(
            {
                "venue": venue,
                "bucket": bname,
                "cause_label": cause_label,
                "drag_usd": drag_usd,
                "drag_share_pct": share_pct,
                "plain_english": plain_english,
            }
        )
    return entries, float(gross_drag)


def _recommended_action_for(status: str, accounting_break_count: int) -> str:
    if accounting_break_count > 0:
        if status == STATUS_RED:
            return "ADVISORY_HALT_AND_RECONCILE_ACCOUNTING_BREAK"
        return "ADVISORY_RECONCILE_ACCOUNTING_BREAK"
    if status == STATUS_RED:
        return "ADVISORY_HALT_SLEEVE_PENDING_EXECUTION_REVIEW"
    if status == STATUS_YELLOW:
        return "ADVISORY_THROTTLE_SLEEVE_50PCT_AND_AUDIT_SLIPPAGE"
    return "ADVISORY_CONTINUE_MONITORING"


def _cusum_dict_to_latest_state(cusum_report: Mapping[str, Any]) -> Optional[CusumState]:
    steps = cusum_report.get("steps") or []
    if not steps:
        return None
    last = steps[-1]
    return CusumState(
        index=int(last["index"]),
        observation_bp=float(last["observation_bp"]),
        target_mean_bp=float(last["target_mean_bp"]),
        allowance_k_bp=float(last["allowance_k_bp"]),
        cusum_down_bp=float(last["cusum_down_bp"]),
        cusum_up_bp=float(last["cusum_up_bp"]),
        page_hinkley_down_bp=float(last["page_hinkley_down_bp"]),
        page_hinkley_up_bp=float(last["page_hinkley_up_bp"]),
        running_mean_bp=float(last["running_mean_bp"]),
        running_std_bp=float(last["running_std_bp"]),
        running_m2_bp2=float(last["running_m2_bp2"]),
        status=str(last["status"]),
        throttle_multiplier=float(last["throttle_multiplier"]),
        warn_breached=bool(last["warn_breached"]),
        halt_breached=bool(last["halt_breached"]),
        advisory_only=True,
    )


def evaluate_sleeve_health(
    sleeve: str,
    records: Sequence[Union[TradeComparisonRecord, DriftBreakdown]],
    *,
    target_mean_bp: float = 0.0,
    allowance_k_bp: float = 1.5,
    warn_h_bp: float = 12.0,
    halt_h_bp: float = 25.0,
    sticky_halt: bool = True,
    sigma_bp: Optional[float] = None,
    arl_method: str = "siegmund",
) -> SleeveHealthVerdict:
    """Evaluate causal CUSUM health and root-cause drag verdict for one strategy sleeve."""
    sleeve_name = _require_non_empty_str("sleeve", sleeve)
    all_bds = _to_breakdowns(records)
    sleeve_bds = _causal_sort_breakdowns([bd for bd in all_bds if bd.sleeve == sleeve_name])

    summary = _summarize_breakdown_group(sleeve_bds)
    drift_series = [bd.total_drift_bp for bd in sleeve_bds]
    cusum_rep = run_cusum_drift_detector_causal(
        drift_series,
        target_mean_bp=target_mean_bp,
        allowance_k_bp=allowance_k_bp,
        warn_h_bp=warn_h_bp,
        halt_h_bp=halt_h_bp,
        sticky_halt=sticky_halt,
        sigma_bp=sigma_bp,
        arl_method=arl_method,
    )
    latest_state = _cusum_dict_to_latest_state(cusum_rep)
    root_causes, _ = _build_root_cause_attribution(sleeve_bds)

    status = str(cusum_rep["final_status"])
    throttle = float(cusum_rep["recommended_throttle_multiplier"])
    break_count = int(summary["accounting_break_count"])

    if not sleeve_bds:
        exec_summary = f"Sleeve '{sleeve_name}' has 0 trades; status GREEN (advisory throttle 1.0x)."
    elif break_count > 0:
        lead_cause = root_causes[0]["plain_english"] if root_causes else ""
        exec_summary = (
            f"Sleeve '{sleeve_name}' flagged {break_count} ACCOUNTING BREAK(s) "
            f"(status {status}, advisory throttle {throttle:.1f}x). {lead_cause}".strip()
        )
    elif root_causes:
        exec_summary = (
            f"Sleeve '{sleeve_name}' ({status}, advisory throttle {throttle:.1f}x): "
            f"{root_causes[0]['plain_english']}"
        )
    else:
        exec_summary = (
            f"Sleeve '{sleeve_name}' ({status}, advisory throttle {throttle:.1f}x): "
            f"Live execution matched or outperformed paper by "
            f"+${summary['total_drift_usd']:.2f} (+{summary['total_drift_bp']:.2f} bp)."
        )

    return SleeveHealthVerdict(
        sleeve=sleeve_name,
        n_trades=int(summary["n_trades"]),
        status=status,
        recommended_throttle_multiplier=throttle,
        total_drift_usd=float(summary["total_drift_usd"]),
        total_drift_bp=float(summary["total_drift_bp"]),
        mean_trade_drift_bp=float(summary["mean_trade_drift_bp"]),
        peak_cusum_down_bp=float(cusum_rep["peak_cusum_down_bp"]),
        final_cusum_down_bp=float(cusum_rep["final_cusum_down_bp"]),
        peak_page_hinkley_down_bp=float(cusum_rep["peak_page_hinkley_down_bp"]),
        first_warn_index=cusum_rep["first_warn_index"],
        first_halt_index=cusum_rep["first_halt_index"],
        accounting_break_count=break_count,
        dominant_drag_bucket=str(summary["dominant_drag_bucket"]),
        dominant_drag_share_pct=float(summary["dominant_drag_share_pct"]),
        latest_cusum=latest_state,
        executive_summary=exec_summary,
        recommended_action=_recommended_action_for(status, break_count),
        advisory_only=True,
    )


def diagnose_execution_drift(
    records: Sequence[Union[TradeComparisonRecord, DriftBreakdown]],
    *,
    target_mean_bp: float = 0.0,
    allowance_k_bp: float = 1.5,
    warn_h_bp: float = 12.0,
    halt_h_bp: float = 25.0,
    sticky_halt: bool = True,
    sigma_bp: Optional[float] = None,
    arl_method: str = "siegmund",
) -> Dict[str, Any]:
    """Produce full institutional shadow-vs-live drift diagnostics for APEX Terminal.

    Sorts records causally by ``(arrival_ts_ms, decision_ts_ms, trade_id)`` prior to
    running portfolio, per-sleeve, and per-venue CUSUM detectors, reconciles all 7
    buckets with zero-residual verification, ranks venues, and synthesizes plain-English
    root-cause attribution. Strictly ``advisory_only=True`` and JSON-safe.
    """
    _validate_cusum_params(target_mean_bp, allowance_k_bp, warn_h_bp, halt_h_bp)
    raw_bds = _to_breakdowns(records)
    ordered_bds = _causal_sort_breakdowns(raw_bds)

    agg = aggregate_drift_forensics(ordered_bds)
    portfolio_summary = agg["portfolio"]

    # Causal portfolio CUSUM
    portfolio_cusum = run_cusum_drift_detector_causal(
        [bd.total_drift_bp for bd in ordered_bds],
        target_mean_bp=target_mean_bp,
        allowance_k_bp=allowance_k_bp,
        warn_h_bp=warn_h_bp,
        halt_h_bp=halt_h_bp,
        sticky_halt=sticky_halt,
        sigma_bp=sigma_bp,
        arl_method=arl_method,
    )

    # Per-sleeve verdicts
    sleeves_sorted = sorted({bd.sleeve for bd in ordered_bds})
    sleeve_verdicts_obj: Dict[str, SleeveHealthVerdict] = {}
    sleeve_cusums: Dict[str, Dict[str, Any]] = {}
    for sl in sleeves_sorted:
        sl_bds = [bd for bd in ordered_bds if bd.sleeve == sl]
        sleeve_cusums[sl] = run_cusum_drift_detector_causal(
            [bd.total_drift_bp for bd in sl_bds],
            target_mean_bp=target_mean_bp,
            allowance_k_bp=allowance_k_bp,
            warn_h_bp=warn_h_bp,
            halt_h_bp=halt_h_bp,
            sticky_halt=sticky_halt,
            sigma_bp=sigma_bp,
            arl_method=arl_method,
        )
        sleeve_verdicts_obj[sl] = evaluate_sleeve_health(
            sl,
            sl_bds,
            target_mean_bp=target_mean_bp,
            allowance_k_bp=allowance_k_bp,
            warn_h_bp=warn_h_bp,
            halt_h_bp=halt_h_bp,
            sticky_halt=sticky_halt,
            sigma_bp=sigma_bp,
            arl_method=arl_method,
        )

    sleeve_ranking_objs = sorted(
        sleeve_verdicts_obj.values(),
        key=lambda v: (-_STATUS_SEVERITY[v.status], v.total_drift_bp, v.total_drift_usd, v.sleeve),
    )
    sleeve_ranking = [
        {"rank": idx + 1, **v.to_dict()} for idx, v in enumerate(sleeve_ranking_objs)
    ]

    # Per-venue diagnostics & ranking (worst drag first)
    venues_sorted = sorted({bd.venue for bd in ordered_bds})
    venue_rows: List[Dict[str, Any]] = []
    for vn in venues_sorted:
        vn_bds = [bd for bd in ordered_bds if bd.venue == vn]
        vn_agg = agg["by_venue"][vn]
        vn_cusum = run_cusum_drift_detector_causal(
            [bd.total_drift_bp for bd in vn_bds],
            target_mean_bp=target_mean_bp,
            allowance_k_bp=allowance_k_bp,
            warn_h_bp=warn_h_bp,
            halt_h_bp=halt_h_bp,
            sticky_halt=sticky_halt,
            sigma_bp=sigma_bp,
            arl_method=arl_method,
        )
        venue_rows.append(
            {
                "venue": vn,
                "cusum_status": vn_cusum["final_status"],
                "recommended_throttle_multiplier": vn_cusum["recommended_throttle_multiplier"],
                "peak_cusum_down_bp": vn_cusum["peak_cusum_down_bp"],
                "final_cusum_down_bp": vn_cusum["final_cusum_down_bp"],
                "first_warn_index": vn_cusum["first_warn_index"],
                "first_halt_index": vn_cusum["first_halt_index"],
                **vn_agg,
            }
        )

    # Sort worst execution drag first (most negative total_drift_bp -> drag_rank 1)
    venue_rows.sort(key=lambda r: (r["total_drift_bp"], r["total_drift_usd"], r["venue"]))
    n_venues = len(venue_rows)
    venue_ranking: List[Dict[str, Any]] = [
        {
            "drag_rank": idx + 1,
            "quality_rank": n_venues - idx,
            **row,
        }
        for idx, row in enumerate(venue_rows)
    ]

    # Root-cause attribution
    root_causes, gross_drag_usd = _build_root_cause_attribution(ordered_bds)

    # Accounting breaks list
    break_details = [
        {
            "trade_id": bd.trade_id,
            "sleeve": bd.sleeve,
            "venue": bd.venue,
            "symbol": bd.symbol,
            "unexplained_residual_usd": bd.unexplained_residual_usd,
            "unexplained_residual_bp": bd.unexplained_residual_bp,
        }
        for bd in ordered_bds
        if bd.accounting_break
    ]

    # Advisory alerts
    alerts: List[Dict[str, Any]] = []
    if break_details:
        alerts.append(
            {
                "severity": "CRITICAL",
                "code": "ACCOUNTING_BREAK",
                "scope": "portfolio",
                "message": (
                    f"{len(break_details)} trade(s) failed zero-residual reconciliation "
                    f"(max |residual| = ${agg['identity_max_abs_residual_usd']:.6f})."
                ),
                "advisory_only": True,
            }
        )
    for verdict in sleeve_ranking_objs:
        if verdict.status == STATUS_RED:
            alerts.append(
                {
                    "severity": "CRITICAL",
                    "code": STATUS_RED,
                    "scope": f"sleeve:{verdict.sleeve}",
                    "message": verdict.executive_summary,
                    "recommended_throttle_multiplier": 0.0,
                    "advisory_only": True,
                }
            )
        elif verdict.status == STATUS_YELLOW:
            alerts.append(
                {
                    "severity": "WARNING",
                    "code": STATUS_YELLOW,
                    "scope": f"sleeve:{verdict.sleeve}",
                    "message": verdict.executive_summary,
                    "recommended_throttle_multiplier": 0.5,
                    "advisory_only": True,
                }
            )
    if portfolio_cusum["peak_cusum_up_bp"] >= halt_h_bp:
        alerts.append(
            {
                "severity": "INFO",
                "code": "POSITIVE_MODEL_DIVERGENCE",
                "scope": "portfolio",
                "message": (
                    f"Upward CUSUM peaked at {portfolio_cusum['peak_cusum_up_bp']:.2f} bp "
                    f"(>= {halt_h_bp:.2f} bp); live persistently outperformed paper model. "
                    "Consider recalibrating conservative paper cost assumptions."
                ),
                "advisory_only": True,
            }
        )

    # Portfolio executive summary
    port_status = str(portfolio_cusum["final_status"])
    port_throttle = float(portfolio_cusum["recommended_throttle_multiplier"])
    if not ordered_bds:
        executive_summary = "No trades supplied for shadow-vs-live drift forensics."
        top_root_cause = "none"
    elif root_causes:
        top_root_cause = root_causes[0]["plain_english"]
        break_prefix = (
            f"ACCOUNTING BREAK ({len(break_details)} trade(s))! " if break_details else ""
        )
        executive_summary = (
            f"{break_prefix}{top_root_cause} "
            f"Portfolio status: {port_status} (advisory throttle {port_throttle:.1f}x; "
            f"net drift ${portfolio_summary['total_drift_usd']:.2f} / "
            f"{portfolio_summary['total_drift_bp']:.2f} bp across {len(ordered_bds)} trades)."
        )
    else:
        top_root_cause = "No live-vs-paper drag detected."
        break_prefix = (
            f"ACCOUNTING BREAK ({len(break_details)} trade(s))! " if break_details else ""
        )
        executive_summary = (
            f"{break_prefix}No live-vs-paper drag detected; live execution matched or outperformed "
            f"paper by +${portfolio_summary['total_drift_usd']:.2f} "
            f"(+{portfolio_summary['total_drift_bp']:.2f} bp) across {len(ordered_bds)} trades. "
            f"Portfolio status: {port_status} (advisory throttle {port_throttle:.1f}x)."
        )

    terminal_summary = {
        "advisory_only": True,
        "headline": executive_summary,
        "status_badge": port_status,
        "recommended_throttle_multiplier": port_throttle,
        "recommended_action": _recommended_action_for(port_status, len(break_details)),
        "n_trades": len(ordered_bds),
        "total_drift_usd": portfolio_summary["total_drift_usd"],
        "total_drift_bp": portfolio_summary["total_drift_bp"],
        "gross_drag_usd": gross_drag_usd,
        "top_root_cause": top_root_cause,
        "worst_venue": venue_ranking[0]["venue"] if venue_ranking else None,
        "worst_sleeve": sleeve_ranking[0]["sleeve"] if sleeve_ranking else None,
        "accounting_break_count": len(break_details),
        "zero_residual_verified": agg["zero_residual_verified"],
    }

    return _json_safe(
        {
            "schema_version": "1.0",
            "advisory_only": True,
            "n_trades": len(ordered_bds),
            "n_sleeves": len(sleeves_sorted),
            "n_venues": len(venues_sorted),
            "portfolio_status": port_status,
            "portfolio_throttle_multiplier": port_throttle,
            "executive_summary": executive_summary,
            "gross_drag_usd": gross_drag_usd,
            "root_cause_attribution": root_causes,
            "portfolio_forensics": portfolio_summary,
            "portfolio_cusum": portfolio_cusum,
            "sleeve_verdicts": {sl: v.to_dict() for sl, v in sleeve_verdicts_obj.items()},
            "sleeve_cusums": sleeve_cusums,
            "sleeve_ranking": sleeve_ranking,
            "venue_ranking": venue_ranking,
            "by_sleeve": agg["by_sleeve"],
            "by_venue": agg["by_venue"],
            "by_sleeve_venue": agg["by_sleeve_venue"],
            "accounting_breaks": {
                "count": len(break_details),
                "zero_residual_verified": agg["zero_residual_verified"],
                "max_abs_residual_usd": agg["identity_max_abs_residual_usd"],
                "trades": break_details,
            },
            "alerts": alerts,
            "terminal_summary": terminal_summary,
        }
    )
