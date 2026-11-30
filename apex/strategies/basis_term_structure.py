"""Multi-Horizon Cross-Venue Basis, Quarterly Futures Term-Structure & Funding Cash-and-Carry Optimizer.

Why (docs/pending/STRAT_BASIS_TERM_STRUCTURE.md; docs/GROUND_TRUTH.md §0, §1, §4, §5, §6):
  - Crypto carry spans spot, perpetuals on heterogeneous funding clocks (Hyperliquid 1h vs
    Binance/OKX/Bybit/Deribit 8h, plus 4h/1h symbols), and dated quarterly/bi-quarterly futures.
  - Comparing raw funding rates across venues or ignoring round-trip bid/ask spreads, venue fees,
    borrow drag, and cross-venue margin splits systematically overstates carry and causes churn.
  - Even when terminal futures-spot convergence is guaranteed at expiry, an interim basis blowout
    or spot rally can liquidate an under-buffered short future leg on a separate venue before expiry.
  - This engine provides strictly causal, pure-Python (stdlib + numpy/pandas only), zero-I/O,
    zero-network, JSON-safe term-structure analytics, opportunity scoring, calendar-spread roll
    optimization, and multi-asset/multi-venue portfolio simulation with hysteresis, caps, and
    mark-to-market basis-widening margin drawdown tracking.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field, fields, is_dataclass, replace
from datetime import date, datetime
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from typing import Any, Deque, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

PAPER_SHADOW_ONLY: bool = True
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
WAVE33_INFRA_UPGRADED: bool = True

__all__ = [
    "PAPER_SHADOW_ONLY",
    "EXECUTION_MODE",
    "LIVE_ORDER_CAPABLE",
    "live_order_capable",
    "WAVE33_INFRA_UPGRADED",
    "apply_wave33_infra_overlay",
    "DAYS_PER_YEAR",
    "VALID_FUNDING_INTERVALS",
    "VENUE_SPECS",
    "VenueFeeSpec",
    "BasisInstrument",
    "BasisOpportunity",
    "TermStructurePoint",
    "CalendarSpread",
    "RollDecision",
    "TermStructureCurve",
    "MarginDrawdownSnapshot",
    "BasisConfig",
    "annualize_funding",
    "annualize_futures_basis",
    "compute_liquidation_buffer",
    "size_with_liquidation_buffer",
    "evaluate_calendar_roll",
    "build_term_structure_curve",
    "score_basis_opportunities",
    "generate_basis_weights_causal",
    "simulate_basis_portfolio",
    "to_json_safe",
]

DAYS_PER_YEAR: float = 365.0
HOURS_PER_DAY: float = 24.0
VALID_FUNDING_INTERVALS: Tuple[int, int, int] = (1, 4, 8)
_FUTURE_TYPES = frozenset({"future", "quarterly", "bi_quarterly"})
_INSTRUMENT_TYPES = frozenset({"spot", "perp", "future", "quarterly", "bi_quarterly"})
_EPS: float = 1e-12
_LIQUIDATION_PENALTY_BP: float = 50.0


@dataclass(frozen=True)
class VenueFeeSpec:
    """Base-tier venue defaults grounded in docs/GROUND_TRUTH.md §1.1-§1.2 & apex/venue_profiles.py."""

    name: str
    default_interval_hours: int
    perp_taker_bp: float
    perp_maker_bp: float
    future_taker_bp: float
    future_maker_bp: float
    spot_taker_bp: float
    spot_maker_bp: float
    margin_currency: str
    contract_unit: str = "coin"
    verified_fees: bool = False
    order_path: str = "none"


# Defaults mirror apex/venue_profiles.py & docs/GROUND_TRUTH.md §0.1, §1.1-§1.2.
# Non-verified fields must be confirmed against the live account schedule before capital deployment.
VENUE_SPECS: Dict[str, VenueFeeSpec] = {
    "hyperliquid": VenueFeeSpec(
        name="hyperliquid",
        default_interval_hours=1,
        perp_taker_bp=4.5,
        perp_maker_bp=1.5,
        future_taker_bp=4.5,
        future_maker_bp=1.5,
        spot_taker_bp=7.0,
        spot_maker_bp=4.0,
        margin_currency="USDC",
        contract_unit="coin",
        verified_fees=False,
        order_path="live_disarmed",
    ),
    "binance": VenueFeeSpec(
        name="binance",
        default_interval_hours=8,
        perp_taker_bp=5.0,
        perp_maker_bp=2.0,
        future_taker_bp=5.0,
        future_maker_bp=2.0,
        spot_taker_bp=10.0,
        spot_maker_bp=10.0,
        margin_currency="USDT",
        contract_unit="coin",
        verified_fees=False,
        order_path="none",
    ),
    "okx": VenueFeeSpec(
        name="okx",
        default_interval_hours=8,
        perp_taker_bp=5.0,
        perp_maker_bp=2.0,
        future_taker_bp=5.0,
        future_maker_bp=2.0,
        spot_taker_bp=10.0,
        spot_maker_bp=8.0,
        margin_currency="USDT",
        contract_unit="contract_ctVal",
        verified_fees=False,
        order_path="none",
    ),
    "bybit": VenueFeeSpec(
        name="bybit",
        default_interval_hours=8,
        perp_taker_bp=5.5,
        perp_maker_bp=2.0,
        future_taker_bp=5.5,
        future_maker_bp=2.0,
        spot_taker_bp=10.0,
        spot_maker_bp=10.0,
        margin_currency="USDT",
        contract_unit="coin",
        verified_fees=False,
        order_path="none",
    ),
    "deribit": VenueFeeSpec(
        name="deribit",
        default_interval_hours=8,
        perp_taker_bp=3.5,
        perp_maker_bp=1.5,
        future_taker_bp=3.5,
        future_maker_bp=1.5,
        spot_taker_bp=0.0,
        spot_maker_bp=0.0,
        margin_currency="BTC/ETH",
        contract_unit="inverse_usd",
        verified_fees=True,
        order_path="none",
    ),
    "intafaced": VenueFeeSpec(
        name="intafaced",
        default_interval_hours=1,
        perp_taker_bp=5.0,
        perp_maker_bp=1.5,
        future_taker_bp=5.0,
        future_maker_bp=1.5,
        spot_taker_bp=5.0,
        spot_maker_bp=1.5,
        margin_currency="USDC",
        contract_unit="coin",
        verified_fees=False,
        order_path="none",
    ),
}

_FALLBACK_VENUE_SPEC = VenueFeeSpec(
    name="unknown",
    default_interval_hours=8,
    perp_taker_bp=5.0,
    perp_maker_bp=2.0,
    future_taker_bp=5.0,
    future_maker_bp=2.0,
    spot_taker_bp=10.0,
    spot_maker_bp=10.0,
    margin_currency="USD",
    contract_unit="coin",
    verified_fees=False,
    order_path="none",
)


# ---------------------------------------------------------------------------
# Validation & JSON-safety utilities
# ---------------------------------------------------------------------------


def _require_finite_float(value: Any, name: str) -> float:
    if isinstance(value, (bool, str, bytes)):
        raise ValueError(f"{name} must be a finite number, not {type(value).__name__} ({value!r})")
    try:
        out = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric, got {value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def _require_positive_float(value: Any, name: str) -> float:
    out = _require_finite_float(value, name)
    if out <= 0.0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return out


def _require_non_negative_float(value: Any, name: str) -> float:
    out = _require_finite_float(value, name)
    if out < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return out


def _validate_interval_hours(interval_hours: Any) -> int:
    if isinstance(interval_hours, bool):
        raise ValueError(f"interval_hours must be in {VALID_FUNDING_INTERVALS}, not bool ({interval_hours!r})")
    if isinstance(interval_hours, (int, np.integer)):
        ih = int(interval_hours)
    elif isinstance(interval_hours, (float, np.floating)):
        if not math.isfinite(float(interval_hours)) or not float(interval_hours).is_integer():
            raise ValueError(f"interval_hours must be an integer in {VALID_FUNDING_INTERVALS}, got {interval_hours!r}")
        ih = int(round(float(interval_hours)))
    else:
        raise ValueError(f"interval_hours must be an integer in {VALID_FUNDING_INTERVALS}, got {interval_hours!r}")
    if ih not in VALID_FUNDING_INTERVALS:
        raise ValueError(f"interval_hours must be in {VALID_FUNDING_INTERVALS}, got {ih}")
    return ih


def _venue_spec(venue: str) -> VenueFeeSpec:
    return VENUE_SPECS.get(venue.strip().lower(), _FALLBACK_VENUE_SPEC)


def to_json_safe(obj: Any) -> Any:
    """Recursively convert dataclasses, pandas/numpy structures, and timestamps to strict JSON-safe primitives.

    Non-finite floats (NaN, +Inf, -Inf) are converted to None so `json.dumps(..., allow_nan=False)` always succeeds.
    """
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        fval = float(obj)
        return fval if math.isfinite(fval) else None
    if isinstance(obj, pd.Timestamp):
        return obj.isoformat()
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_json_safe(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, pd.DataFrame):
        return {
            "index": [to_json_safe(idx) for idx in obj.index],
            "columns": [str(col) for col in obj.columns],
            "data": [[to_json_safe(val) for val in row] for row in obj.to_numpy()],
        }
    if isinstance(obj, pd.Series):
        return {str(to_json_safe(k)): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, np.ndarray):
        return [to_json_safe(v) for v in obj.tolist()]
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [to_json_safe(v) for v in obj]
    return str(obj)


# ---------------------------------------------------------------------------
# Core Primitives: Annualization & Liquidation Buffer
# ---------------------------------------------------------------------------


def annualize_funding(rate: float, interval_hours: int) -> float:
    """Annualize a raw per-interval funding rate onto a 365-day simple annual basis.

    Formula (docs/GROUND_TRUTH.md §1.2):
        annualized = rate * (24 / interval_hours) * 365
    Sign convention (docs/GROUND_TRUTH.md §1.1):
        Positive rate means longs pay and shorts receive.
    Strict validation: `rate` finite, `interval_hours` in (1, 4, 8).
    """
    r = _require_finite_float(rate, "rate")
    ih = _validate_interval_hours(interval_hours)
    return r * (HOURS_PER_DAY / float(ih)) * DAYS_PER_YEAR


def annualize_futures_basis(spot_px: float, future_px: float, dte_days: float) -> float:
    """Compute exact simple annualized implied futures basis.

    Formula:
        b_ann = ((F - S) / S) * (365 / DTE)
    Strict validation: `spot_px > 0`, `future_px > 0`, `dte_days > 0`, all finite.
    """
    s = _require_positive_float(spot_px, "spot_px")
    f = _require_positive_float(future_px, "future_px")
    dte = _require_positive_float(dte_days, "dte_days")
    return ((f - s) / s) * (DAYS_PER_YEAR / dte)


def compute_liquidation_buffer(margin_req: float, maint_margin_req: float = 0.05) -> float:
    """Exact adverse upward move fraction on a short derivative leg before maintenance margin breach.

    For $1 short notional posted with initial margin `m` and maintenance margin `mm`:
        m - delta = mm * (1 + delta)  =>  delta* = (m - mm) / (1 + mm).
    """
    m = _require_non_negative_float(margin_req, "margin_req")
    if m > 1.0:
        raise ValueError(f"margin_req must be in [0, 1], got {margin_req!r}")
    mm = _require_non_negative_float(maint_margin_req, "maint_margin_req")
    if mm >= 1.0:
        raise ValueError(f"maint_margin_req must be < 1, got {maint_margin_req!r}")
    if m <= mm:
        return 0.0
    return (m - mm) / (1.0 + mm)


def size_with_liquidation_buffer(
    equity_usd: float,
    margin_req: float,
    stress_adverse_move: float,
    *,
    maint_margin_req: float = 0.05,
    min_buffer_ratio: float = 0.50,
) -> Dict[str, Any]:
    """Size a cross-venue cash-and-carry notional so the short leg survives an adverse basis/price shock.

    Returns JSON-safe sizing diagnostics including required margin fraction, liquidation distance,
    and maximum safe notional given `equity_usd` under cross-venue collateral split `(1 + m)`.
    """
    eq = _require_non_negative_float(equity_usd, "equity_usd")
    m = _require_positive_float(margin_req, "margin_req")
    if m > 1.0:
        raise ValueError(f"margin_req must be in (0, 1], got {margin_req!r}")
    shock = _require_non_negative_float(stress_adverse_move, "stress_adverse_move")
    mm = _require_non_negative_float(maint_margin_req, "maint_margin_req")
    if mm >= m:
        raise ValueError(f"maint_margin_req ({mm}) must be < margin_req ({m})")
    buf_ratio = _require_non_negative_float(min_buffer_ratio, "min_buffer_ratio")
    if buf_ratio >= 1.0:
        raise ValueError(f"min_buffer_ratio must be in [0, 1), got {min_buffer_ratio!r}")

    required_margin_for_stress = mm + (shock * (1.0 + mm)) / (1.0 - buf_ratio)
    effective_margin = min(1.0, max(m, required_margin_for_stress))
    feasible = required_margin_for_stress <= 1.0
    capital_multiplier = 1.0 + effective_margin
    max_safe_notional_usd = eq / capital_multiplier if eq > 0.0 else 0.0
    base_notional_usd = eq / (1.0 + m) if eq > 0.0 else 0.0
    liquidation_distance = compute_liquidation_buffer(effective_margin, mm)

    return to_json_safe(
        {
            "equity_usd": eq,
            "base_margin_req": m,
            "maint_margin_req": mm,
            "stress_adverse_move": shock,
            "min_buffer_ratio": buf_ratio,
            "required_margin_for_stress": required_margin_for_stress,
            "effective_margin_req": effective_margin,
            "capital_multiplier": capital_multiplier,
            "base_notional_usd": base_notional_usd,
            "max_safe_notional_usd": max_safe_notional_usd,
            "notional_scale_factor": (1.0 + m) / capital_multiplier,
            "liquidation_distance_pct": liquidation_distance,
            "survives_stress_with_buffer": feasible and (liquidation_distance > shock),
        }
    )


# ---------------------------------------------------------------------------
# Dataclasses: Instruments, Term Structure, Calendar Roll & Opportunities
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BasisInstrument:
    """Single executable leg quote (spot, perpetual, quarterly/bi-quarterly future) on one venue."""

    asset: str
    venue: str
    instrument_type: str
    price: float
    bid: Optional[float] = None
    ask: Optional[float] = None
    dte_days: Optional[float] = None
    funding_rate: Optional[float] = None
    funding_interval_hours: Optional[int] = None
    taker_fee_bp: Optional[float] = None
    maker_fee_bp: Optional[float] = None
    half_spread_bp: float = 2.0
    use_maker: bool = False
    expiry_label: str = ""
    margin_currency: str = ""
    contract_unit: str = ""
    open_interest_usd: Optional[float] = None

    def __post_init__(self) -> None:
        if not isinstance(self.asset, str) or not self.asset.strip():
            raise ValueError(f"asset must be a non-empty string, got {self.asset!r}")
        if not isinstance(self.venue, str) or not self.venue.strip():
            raise ValueError(f"venue must be a non-empty string, got {self.venue!r}")
        itype = self.instrument_type.strip().lower() if isinstance(self.instrument_type, str) else ""
        if itype not in _INSTRUMENT_TYPES:
            raise ValueError(f"instrument_type must be in {sorted(_INSTRUMENT_TYPES)}, got {self.instrument_type!r}")
        object.__setattr__(self, "instrument_type", itype)
        object.__setattr__(self, "asset", self.asset.strip())
        object.__setattr__(self, "venue", self.venue.strip().lower())

        px = _require_positive_float(self.price, "price")
        object.__setattr__(self, "price", px)
        hs = _require_non_negative_float(self.half_spread_bp, "half_spread_bp")
        object.__setattr__(self, "half_spread_bp", hs)

        if self.bid is not None:
            b = _require_positive_float(self.bid, "bid")
            object.__setattr__(self, "bid", b)
        if self.ask is not None:
            a = _require_positive_float(self.ask, "ask")
            object.__setattr__(self, "ask", a)
        if self.bid is not None and self.ask is not None and self.bid > self.ask:
            raise ValueError(f"crossed book: bid ({self.bid}) > ask ({self.ask})")

        if self.taker_fee_bp is not None:
            object.__setattr__(self, "taker_fee_bp", _require_non_negative_float(self.taker_fee_bp, "taker_fee_bp"))
        if self.maker_fee_bp is not None:
            object.__setattr__(self, "maker_fee_bp", _require_non_negative_float(self.maker_fee_bp, "maker_fee_bp"))

        if itype in _FUTURE_TYPES:
            if self.dte_days is None:
                raise ValueError("dated future instrument requires dte_days > 0")
            object.__setattr__(self, "dte_days", _require_positive_float(self.dte_days, "dte_days"))
        elif self.dte_days is not None:
            object.__setattr__(self, "dte_days", _require_non_negative_float(self.dte_days, "dte_days"))

        if self.funding_rate is not None:
            object.__setattr__(self, "funding_rate", _require_finite_float(self.funding_rate, "funding_rate"))
        if self.funding_interval_hours is not None:
            object.__setattr__(
                self, "funding_interval_hours", _validate_interval_hours(self.funding_interval_hours)
            )
        if self.open_interest_usd is not None:
            object.__setattr__(
                self, "open_interest_usd", _require_non_negative_float(self.open_interest_usd, "open_interest_usd")
            )

        spec = _venue_spec(self.venue)
        if not self.margin_currency:
            object.__setattr__(self, "margin_currency", spec.margin_currency)
        if not self.contract_unit:
            object.__setattr__(self, "contract_unit", spec.contract_unit)

    @property
    def is_future(self) -> bool:
        return self.instrument_type in _FUTURE_TYPES

    @property
    def is_perp(self) -> bool:
        return self.instrument_type == "perp"

    @property
    def is_spot(self) -> bool:
        return self.instrument_type == "spot"

    @property
    def resolved_interval_hours(self) -> Optional[int]:
        if not self.is_perp:
            return None
        if self.funding_interval_hours is not None:
            return self.funding_interval_hours
        return _venue_spec(self.venue).default_interval_hours

    @property
    def resolved_taker_fee_bp(self) -> float:
        if self.taker_fee_bp is not None:
            return self.taker_fee_bp
        spec = _venue_spec(self.venue)
        if self.is_spot:
            return spec.spot_taker_bp
        if self.is_future:
            return spec.future_taker_bp
        return spec.perp_taker_bp

    @property
    def resolved_maker_fee_bp(self) -> float:
        if self.maker_fee_bp is not None:
            return self.maker_fee_bp
        spec = _venue_spec(self.venue)
        if self.is_spot:
            return spec.spot_maker_bp
        if self.is_future:
            return spec.future_maker_bp
        return spec.perp_maker_bp

    @property
    def effective_fee_bp(self) -> float:
        return self.resolved_maker_fee_bp if self.use_maker else self.resolved_taker_fee_bp

    @property
    def effective_half_spread_bp(self) -> float:
        if self.bid is not None and self.ask is not None:
            mid = 0.5 * (self.bid + self.ask)
            return ((self.ask - self.bid) / (2.0 * mid)) * 1e4
        return self.half_spread_bp

    @property
    def exec_bid(self) -> float:
        if self.bid is not None:
            return self.bid
        return self.price * (1.0 - self.half_spread_bp * 1e-4)

    @property
    def exec_ask(self) -> float:
        if self.ask is not None:
            return self.ask
        return self.price * (1.0 + self.half_spread_bp * 1e-4)

    @property
    def one_way_cost_bp(self) -> float:
        return self.effective_half_spread_bp + self.effective_fee_bp

    @property
    def one_way_cost_frac(self) -> float:
        return self.one_way_cost_bp * 1e-4

    def to_dict(self) -> Dict[str, Any]:
        d = to_json_safe(self)
        d["effective_fee_bp"] = self.effective_fee_bp
        d["effective_half_spread_bp"] = self.effective_half_spread_bp
        d["one_way_cost_bp"] = self.one_way_cost_bp
        return d


@dataclass(frozen=True)
class BasisOpportunity:
    """Two-leg hedged basis, cash-and-carry, or calendar-spread opportunity (input or scored)."""

    asset: str
    long_leg: BasisInstrument
    short_leg: BasisInstrument
    strategy_kind: str = ""
    opportunity_id: str = ""
    gross_ann_yield: Optional[float] = None
    effective_hold_days: float = 0.0
    entry_cost_frac: float = 0.0
    exit_cost_frac: float = 0.0
    round_trip_cost_frac: float = 0.0
    round_trip_cost_bp: float = 0.0
    amortized_exec_cost_ann: float = 0.0
    borrow_cost_frac: float = 0.0
    borrow_cost_ann: float = 0.0
    expected_gross_carry_frac: float = 0.0
    hurdle_frac: float = 0.0
    hurdle_ann: float = 0.0
    net_ann_yield: float = 0.0
    margin_req: float = 0.20
    capital_multiplier: float = 1.20
    roe: float = 0.0
    breakeven_days: Optional[float] = None
    liquidation_buffer_pct: float = 0.0
    accepted: bool = False
    reject_reason: Optional[str] = None

    def __post_init__(self) -> None:
        if not isinstance(self.asset, str) or not self.asset.strip():
            raise ValueError(f"asset must be a non-empty string, got {self.asset!r}")
        object.__setattr__(self, "asset", self.asset.strip())
        if not self.strategy_kind:
            inferred = _infer_strategy_kind(self.long_leg, self.short_leg)
            object.__setattr__(self, "strategy_kind", inferred)
        if not self.opportunity_id:
            l_tag = self.long_leg.expiry_label or self.long_leg.instrument_type
            s_tag = self.short_leg.expiry_label or self.short_leg.instrument_type
            oid = f"{self.asset}:{self.long_leg.venue}:{l_tag}->short:{self.short_leg.venue}:{s_tag}"
            object.__setattr__(self, "opportunity_id", oid)

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(self)


def _infer_strategy_kind(long_leg: BasisInstrument, short_leg: BasisInstrument) -> str:
    if (long_leg.is_spot and short_leg.is_future) or (long_leg.is_future and short_leg.is_spot):
        return "spot_future"
    if (long_leg.is_spot and short_leg.is_perp) or (long_leg.is_perp and short_leg.is_spot):
        return "spot_perp"
    if long_leg.is_perp and short_leg.is_perp:
        return "perp_perp"
    if long_leg.is_future and short_leg.is_future:
        return "calendar_spread"
    if (long_leg.is_perp and short_leg.is_future) or (long_leg.is_future and short_leg.is_perp):
        return "perp_future"
    return "spot_spot"


@dataclass(frozen=True)
class TermStructurePoint:
    """Single point on the cross-venue term-structure curve (perp at DTE=0 or dated future at DTE>0)."""

    asset: str
    venue: str
    instrument_type: str
    expiry_label: str
    price: float
    bid: float
    ask: float
    dte_days: float
    raw_basis: float
    annualized_yield: float
    funding_rate: Optional[float] = None
    funding_interval_hours: Optional[int] = None
    one_way_cost_bp: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(self)


@dataclass(frozen=True)
class CalendarSpread:
    """Implied forward yield structure between a front maturity (T1) and a back maturity (T2 > T1)."""

    asset: str
    front_venue: str
    back_venue: str
    same_venue: bool
    front_label: str
    back_label: str
    front_dte_days: float
    back_dte_days: float
    delta_days: float
    front_px: float
    back_px: float
    front_basis_ann: float
    back_basis_ann: float
    raw_spread_pct: float
    implied_forward_ann: float
    spot_normalized_forward_ann: float
    log_forward_ann: float
    basis_slope_ann: float

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(self)


@dataclass(frozen=True)
class RollDecision:
    """Output of the front-quarterly vs next-quarterly calendar-spread roll optimizer."""

    asset: str
    venue: str
    front_label: str
    back_label: str
    front_dte_days: float
    back_dte_days: float
    delta_days: float
    front_basis_ann: float
    back_basis_ann: float
    implied_forward_ann: float
    roll_cost_frac: float
    roll_cost_bp: float
    amortized_roll_cost_ann: float
    borrow_apr: float
    net_roll_yield_ann: float
    roll_hurdle_frac: float
    action: str  # "roll_now", "hold_to_expiry", "close_unprofitable"
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(self)


@dataclass(frozen=True)
class TermStructureCurve:
    """Complete cross-venue spot/perp/futures term-structure snapshot, calendar spreads, and opportunities."""

    asset: str
    spot_px: float
    regime: str  # "contango", "backwardation", "flat", "mixed"
    curve_slope: str  # "upward", "downward", "flat", "mixed"
    points: Tuple[TermStructurePoint, ...]
    calendar_spreads: Tuple[CalendarSpread, ...]
    perp_mean_ann_funding: Optional[float]
    futures_mean_ann_basis: Optional[float]
    front_basis_ann: Optional[float]
    back_basis_ann: Optional[float]
    opportunities: Tuple[BasisOpportunity, ...]
    roll_recommendations: Tuple[RollDecision, ...]

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(self)


@dataclass(frozen=True)
class MarginDrawdownSnapshot:
    """Bar-level mark-to-market basis-widening & short-leg margin stress diagnostic."""

    timestamp: str
    slot_id: str
    asset: str
    venue: str
    held_weight: float
    entry_spot_px: float
    entry_deriv_px: float
    spot_px: float
    deriv_px: float
    entry_basis_pct: float
    current_basis_pct: float
    basis_widening_pct: float
    hedged_mtm_pnl_frac: float
    short_leg_upnl_frac: float
    posted_margin_frac: float
    margin_equity_frac: float
    maint_margin_frac: float
    margin_drawdown_frac: float
    mmr_ratio: float
    status: str  # "ok", "warn", "deleverage", "liquidation"

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(self)


@dataclass(frozen=True)
class BasisConfig:
    """Configuration for strictly causal basis allocation & portfolio simulation."""

    hold_days: float = 14.0
    safety_mult: float = 1.5
    borrow_apr: float = 0.04
    margin_req: float = 0.20
    maint_margin_req: float = 0.05
    entry_hurdle_ann: float = 0.04
    exit_hurdle_ann: float = 0.01
    rebalance_deadband: float = 0.01
    ema_span: int = 1
    signal_lag_bars: int = 0
    per_asset_cap: float = 0.25
    per_venue_cap: float = 0.40
    gross_cap: float = 1.00
    margin_warn_util: float = 0.70
    margin_deleverage_util: float = 0.85
    margin_liquidation_util: float = 1.00
    roll_min_dte_days: float = 3.0
    default_spot_half_spread_bp: float = 2.0
    default_deriv_half_spread_bp: float = 2.0
    cost_mult: float = 1.0
    bar_hours: float = 24.0
    weighting_mode: str = "roe_proportional"  # "roe_proportional" or "equal"

    def __post_init__(self) -> None:
        _require_positive_float(self.hold_days, "hold_days")
        _require_positive_float(self.safety_mult, "safety_mult")
        _require_non_negative_float(self.borrow_apr, "borrow_apr")
        m = _require_positive_float(self.margin_req, "margin_req")
        if m > 1.0:
            raise ValueError(f"margin_req must be in (0, 1], got {self.margin_req!r}")
        mm = _require_non_negative_float(self.maint_margin_req, "maint_margin_req")
        if mm >= m:
            raise ValueError(f"maint_margin_req ({mm}) must be < margin_req ({m})")
        en = _require_finite_float(self.entry_hurdle_ann, "entry_hurdle_ann")
        ex = _require_finite_float(self.exit_hurdle_ann, "exit_hurdle_ann")
        if en <= ex:
            raise ValueError(f"hysteresis requires entry_hurdle_ann ({en}) > exit_hurdle_ann ({ex})")
        _require_non_negative_float(self.rebalance_deadband, "rebalance_deadband")
        if isinstance(self.ema_span, bool) or not isinstance(self.ema_span, int) or self.ema_span < 1:
            raise ValueError(f"ema_span must be an int >= 1, got {self.ema_span!r}")
        if isinstance(self.signal_lag_bars, bool) or not isinstance(self.signal_lag_bars, int) or self.signal_lag_bars < 0:
            raise ValueError(f"signal_lag_bars must be an int >= 0, got {self.signal_lag_bars!r}")
        _require_positive_float(self.per_asset_cap, "per_asset_cap")
        _require_positive_float(self.per_venue_cap, "per_venue_cap")
        _require_positive_float(self.gross_cap, "gross_cap")
        w_u = _require_positive_float(self.margin_warn_util, "margin_warn_util")
        d_u = _require_positive_float(self.margin_deleverage_util, "margin_deleverage_util")
        l_u = _require_positive_float(self.margin_liquidation_util, "margin_liquidation_util")
        if not (w_u <= d_u <= l_u):
            raise ValueError(
                f"margin thresholds must satisfy warn ({w_u}) <= deleverage ({d_u}) <= liquidation ({l_u})"
            )
        _require_non_negative_float(self.roll_min_dte_days, "roll_min_dte_days")
        _require_non_negative_float(self.default_spot_half_spread_bp, "default_spot_half_spread_bp")
        _require_non_negative_float(self.default_deriv_half_spread_bp, "default_deriv_half_spread_bp")
        _require_non_negative_float(self.cost_mult, "cost_mult")
        _require_positive_float(self.bar_hours, "bar_hours")
        if self.weighting_mode not in ("roe_proportional", "equal"):
            raise ValueError(f"weighting_mode must be 'roe_proportional' or 'equal', got {self.weighting_mode!r}")

    def to_dict(self) -> Dict[str, Any]:
        return to_json_safe(self)


# ---------------------------------------------------------------------------
# Calendar-Spread Roll Optimizer
# ---------------------------------------------------------------------------


def evaluate_calendar_roll(
    spot_px: float,
    front_future: BasisInstrument,
    back_future: BasisInstrument,
    *,
    safety_mult: float = 1.5,
    borrow_apr: float = 0.04,
    roll_min_dte_days: float = 5.0,
) -> RollDecision:
    """Optimize rolling a short front-quarterly cash-and-carry leg into the next quarterly.

    Compares extension implied forward yield against roll execution cost + borrow drag + safety hurdle,
    and respects the mandatory pre-expiry roll window `roll_min_dte_days`.
    """
    s = _require_positive_float(spot_px, "spot_px")
    sm = _require_positive_float(safety_mult, "safety_mult")
    b_apr = _require_non_negative_float(borrow_apr, "borrow_apr")
    min_dte = _require_non_negative_float(roll_min_dte_days, "roll_min_dte_days")

    if not front_future.is_future or not back_future.is_future:
        raise ValueError("evaluate_calendar_roll requires two dated future BasisInstrument legs")
    assert front_future.dte_days is not None and back_future.dte_days is not None
    t1 = float(front_future.dte_days)
    t2 = float(back_future.dte_days)
    if t2 <= t1:
        raise ValueError(f"back_future dte_days ({t2}) must be strictly greater than front_future ({t1})")

    dt = t2 - t1
    f1 = float(front_future.price)
    f2 = float(back_future.price)
    b1_ann = annualize_futures_basis(s, f1, t1)
    b2_ann = annualize_futures_basis(s, f2, t2)
    raw_fwd = (f2 - f1) / f1
    fwd_ann = raw_fwd * (DAYS_PER_YEAR / dt)

    roll_cost_frac = front_future.one_way_cost_frac + back_future.one_way_cost_frac
    roll_cost_bp = roll_cost_frac * 1e4
    amort_roll_ann = roll_cost_frac * (DAYS_PER_YEAR / dt)
    borrow_ext_frac = b_apr * (dt / DAYS_PER_YEAR)
    roll_hurdle_frac = sm * (roll_cost_frac + borrow_ext_frac)
    net_roll_ann = fwd_ann - amort_roll_ann - b_apr

    clears_extension_hurdle = (raw_fwd > roll_hurdle_frac) and (net_roll_ann > 0.0) and (b2_ann > 0.0)

    if t1 <= min_dte:
        if clears_extension_hurdle:
            action = "roll_now"
            reason = "expiry_roll_window_profitable"
        else:
            action = "close_unprofitable"
            reason = "expiry_roll_window_next_below_hurdle"
    elif b1_ann <= 0.0 and clears_extension_hurdle:
        action = "roll_now"
        reason = "front_inverted_next_profitable"
    elif (
        clears_extension_hurdle
        and net_roll_ann > (b1_ann - b_apr)
        and ((fwd_ann - b1_ann) * (dt / DAYS_PER_YEAR) > sm * roll_cost_frac)
    ):
        action = "roll_now"
        reason = "opportunistic_steep_contango_pickup"
    else:
        action = "hold_to_expiry"
        reason = "hold_front_harvest_convergence"

    return RollDecision(
        asset=front_future.asset,
        venue=front_future.venue if front_future.venue == back_future.venue else f"{front_future.venue}->{back_future.venue}",
        front_label=front_future.expiry_label or f"DTE{t1:.0f}",
        back_label=back_future.expiry_label or f"DTE{t2:.0f}",
        front_dte_days=t1,
        back_dte_days=t2,
        delta_days=dt,
        front_basis_ann=b1_ann,
        back_basis_ann=b2_ann,
        implied_forward_ann=fwd_ann,
        roll_cost_frac=roll_cost_frac,
        roll_cost_bp=roll_cost_bp,
        amortized_roll_cost_ann=amort_roll_ann,
        borrow_apr=b_apr,
        net_roll_yield_ann=net_roll_ann,
        roll_hurdle_frac=roll_hurdle_frac,
        action=action,
        reason=reason,
    )


# ---------------------------------------------------------------------------
# Cross-Venue Term-Structure Curve Builder
# ---------------------------------------------------------------------------


def _coerce_future_instrument(raw: Union[BasisInstrument, Mapping[str, Any]], default_asset: str) -> BasisInstrument:
    if isinstance(raw, BasisInstrument):
        if not raw.is_future:
            raise ValueError(f"expected dated future instrument, got instrument_type={raw.instrument_type!r}")
        return raw
    if not isinstance(raw, Mapping):
        raise TypeError(f"futures quote must be BasisInstrument or mapping, got {type(raw).__name__}")
    venue = str(raw.get("venue", "")).strip()
    if not venue:
        raise ValueError("futures quote missing required key 'venue'")
    if "price" not in raw:
        raise ValueError(f"{venue}: futures quote missing required key 'price'")
    if "dte_days" not in raw:
        raise ValueError(f"{venue}: futures quote missing required key 'dte_days'")
    return BasisInstrument(
        asset=str(raw.get("asset", default_asset)),
        venue=venue,
        instrument_type=str(raw.get("instrument_type", "future")),
        price=raw["price"],
        bid=raw.get("bid"),
        ask=raw.get("ask"),
        dte_days=raw["dte_days"],
        taker_fee_bp=raw.get("taker_fee_bp"),
        maker_fee_bp=raw.get("maker_fee_bp"),
        half_spread_bp=raw.get("half_spread_bp", 2.0),
        use_maker=bool(raw.get("use_maker", False)),
        expiry_label=str(raw.get("expiry_label", "")),
        margin_currency=str(raw.get("margin_currency", "")),
        contract_unit=str(raw.get("contract_unit", "")),
        open_interest_usd=raw.get("open_interest_usd"),
    )


def _coerce_funding_instruments(
    raw_quotes: Union[Sequence[Union[BasisInstrument, Mapping[str, Any]]], Mapping[str, Mapping[str, Any]]],
    spot_px: float,
    default_asset: str,
) -> List[BasisInstrument]:
    out: List[BasisInstrument] = []
    if isinstance(raw_quotes, Mapping):
        items: List[Tuple[Optional[str], Any]] = [(str(k), v) for k, v in sorted(raw_quotes.items())]
    else:
        items = [(None, v) for v in raw_quotes]

    for venue_key, item in items:
        if isinstance(item, BasisInstrument):
            if not item.is_perp:
                raise ValueError(f"expected perp instrument in funding_quotes, got {item.instrument_type!r}")
            if item.funding_rate is None:
                raise ValueError(f"{item.venue}: perp instrument missing funding_rate")
            out.append(item)
            continue
        if not isinstance(item, Mapping):
            raise TypeError(f"funding quote must be BasisInstrument or mapping, got {type(item).__name__}")
        venue = str(item.get("venue") or venue_key or "").strip()
        if not venue:
            raise ValueError("funding quote missing required 'venue'")
        rate_val = item.get("funding_rate", item.get("rate"))
        if rate_val is None:
            raise ValueError(f"{venue}: funding quote missing required 'funding_rate' or 'rate'")
        ih_val = item.get("funding_interval_hours", item.get("interval_hours", item.get("interval_h")))
        if ih_val is None:
            ih_val = _venue_spec(venue).default_interval_hours
        px_val = item.get("price", item.get("perp_px", spot_px))
        out.append(
            BasisInstrument(
                asset=str(item.get("asset", default_asset)),
                venue=venue,
                instrument_type="perp",
                price=px_val,
                bid=item.get("bid"),
                ask=item.get("ask"),
                funding_rate=rate_val,
                funding_interval_hours=ih_val,
                taker_fee_bp=item.get("taker_fee_bp"),
                maker_fee_bp=item.get("maker_fee_bp"),
                half_spread_bp=item.get("half_spread_bp", 2.0),
                use_maker=bool(item.get("use_maker", False)),
                expiry_label=str(item.get("expiry_label", "PERP")),
                margin_currency=str(item.get("margin_currency", "")),
                contract_unit=str(item.get("contract_unit", "")),
                open_interest_usd=item.get("open_interest_usd"),
            )
        )
    return out


def _classify_regime(values: Sequence[float], flat_band: float) -> str:
    if not values:
        return "flat"
    has_pos = any(v > flat_band for v in values)
    has_neg = any(v < -flat_band for v in values)
    if has_pos and has_neg:
        return "mixed"
    if has_pos:
        return "contango"
    if has_neg:
        return "backwardation"
    return "flat"


def _classify_slope(spreads: Sequence[CalendarSpread], flat_band: float) -> str:
    same_venue = [sp for sp in spreads if sp.same_venue]
    target = same_venue if same_venue else list(spreads)
    if not target:
        return "flat"
    has_up = any(sp.implied_forward_ann > flat_band for sp in target)
    has_dn = any(sp.implied_forward_ann < -flat_band for sp in target)
    if has_up and has_dn:
        return "mixed"
    if has_up:
        return "upward"
    if has_dn:
        return "downward"
    return "flat"


def build_term_structure_curve(
    spot_px: float,
    futures_quotes: Sequence[Union[BasisInstrument, Mapping[str, Any]]],
    funding_quotes: Union[Sequence[Union[BasisInstrument, Mapping[str, Any]]], Mapping[str, Mapping[str, Any]]],
    *,
    asset: str = "BTC",
    spot_venue: str = "binance",
    spot_half_spread_bp: float = 2.0,
    spot_taker_fee_bp: Optional[float] = None,
    spot_maker_fee_bp: Optional[float] = None,
    spot_use_maker: bool = False,
    flat_band_ann: float = 0.005,
    roll_safety_mult: float = 1.5,
    roll_borrow_apr: float = 0.04,
    roll_min_dte_days: float = 5.0,
) -> TermStructureCurve:
    """Construct complete cross-venue term-structure curve, calendar-spread forwards, regime tag, and opportunities.

    Parameters
    ----------
    spot_px : float
        Reference spot price (> 0).
    futures_quotes : sequence of BasisInstrument or dict
        Dated quarterly / bi-quarterly futures quotes across venues.
    funding_quotes : sequence of BasisInstrument/dict or mapping venue -> dict
        Perpetual funding quotes across venues (each normalized strictly on its own funding clock).
    """
    s = _require_positive_float(spot_px, "spot_px")
    fb = _require_non_negative_float(flat_band_ann, "flat_band_ann")

    futures_list = [_coerce_future_instrument(q, asset) for q in futures_quotes]
    perps_list = _coerce_funding_instruments(funding_quotes, s, asset)

    resolved_asset = asset
    if futures_list:
        resolved_asset = futures_list[0].asset
    elif perps_list:
        resolved_asset = perps_list[0].asset

    # Deterministic ordering: perps by venue, futures by (dte_days, venue, expiry_label)
    perps_sorted = sorted(perps_list, key=lambda p: (p.venue, p.expiry_label))
    futures_sorted = sorted(
        futures_list,
        key=lambda f: (float(f.dte_days or 0.0), f.venue, f.expiry_label),
    )

    points: List[TermStructurePoint] = []
    perp_yields: List[float] = []
    for p in perps_sorted:
        ih = p.resolved_interval_hours
        assert ih is not None and p.funding_rate is not None
        ann = annualize_funding(p.funding_rate, ih)
        perp_yields.append(ann)
        points.append(
            TermStructurePoint(
                asset=p.asset,
                venue=p.venue,
                instrument_type="perp",
                expiry_label=p.expiry_label or "PERP",
                price=p.price,
                bid=p.exec_bid,
                ask=p.exec_ask,
                dte_days=0.0,
                raw_basis=(p.price - s) / s,
                annualized_yield=ann,
                funding_rate=p.funding_rate,
                funding_interval_hours=ih,
                one_way_cost_bp=p.one_way_cost_bp,
            )
        )

    fut_yields: List[float] = []
    for f in futures_sorted:
        assert f.dte_days is not None
        ann = annualize_futures_basis(s, f.price, f.dte_days)
        fut_yields.append(ann)
        points.append(
            TermStructurePoint(
                asset=f.asset,
                venue=f.venue,
                instrument_type=f.instrument_type,
                expiry_label=f.expiry_label or f"DTE{f.dte_days:.0f}",
                price=f.price,
                bid=f.exec_bid,
                ask=f.exec_ask,
                dte_days=float(f.dte_days),
                raw_basis=(f.price - s) / s,
                annualized_yield=ann,
                funding_rate=None,
                funding_interval_hours=None,
                one_way_cost_bp=f.one_way_cost_bp,
            )
        )

    # Calendar spreads between all ordered maturities (T1 < T2); same-venue first, then cross-venue.
    calendar_spreads: List[CalendarSpread] = []
    for i in range(len(futures_sorted)):
        f1 = futures_sorted[i]
        assert f1.dte_days is not None
        for j in range(i + 1, len(futures_sorted)):
            f2 = futures_sorted[j]
            assert f2.dte_days is not None
            if f2.dte_days <= f1.dte_days + _EPS:
                continue
            t1, t2 = float(f1.dte_days), float(f2.dte_days)
            dt = t2 - t1
            b1_ann = annualize_futures_basis(s, f1.price, t1)
            b2_ann = annualize_futures_basis(s, f2.price, t2)
            raw_sp = (f2.price - f1.price) / f1.price
            imp_fwd = raw_sp * (DAYS_PER_YEAR / dt)
            spot_norm_fwd = ((f2.price - f1.price) / s) * (DAYS_PER_YEAR / dt)
            log_fwd = math.log(f2.price / f1.price) * (DAYS_PER_YEAR / dt)
            calendar_spreads.append(
                CalendarSpread(
                    asset=resolved_asset,
                    front_venue=f1.venue,
                    back_venue=f2.venue,
                    same_venue=(f1.venue == f2.venue),
                    front_label=f1.expiry_label or f"DTE{t1:.0f}",
                    back_label=f2.expiry_label or f"DTE{t2:.0f}",
                    front_dte_days=t1,
                    back_dte_days=t2,
                    delta_days=dt,
                    front_px=f1.price,
                    back_px=f2.price,
                    front_basis_ann=b1_ann,
                    back_basis_ann=b2_ann,
                    raw_spread_pct=raw_sp,
                    implied_forward_ann=imp_fwd,
                    spot_normalized_forward_ann=spot_norm_fwd,
                    log_forward_ann=log_fwd,
                    basis_slope_ann=b2_ann - b1_ann,
                )
            )
    calendar_spreads.sort(
        key=lambda sp: (
            not sp.same_venue,
            sp.front_venue,
            sp.back_venue,
            sp.front_dte_days,
            sp.back_dte_days,
        )
    )

    # Candidate opportunities (spot vs future, spot vs perp, same-venue calendar spreads, perp vs perp)
    spot_leg = BasisInstrument(
        asset=resolved_asset,
        venue=spot_venue,
        instrument_type="spot",
        price=s,
        half_spread_bp=spot_half_spread_bp,
        taker_fee_bp=spot_taker_fee_bp,
        maker_fee_bp=spot_maker_fee_bp,
        use_maker=spot_use_maker,
        expiry_label="SPOT",
    )

    opps: List[BasisOpportunity] = []
    for f in futures_sorted:
        assert f.dte_days is not None
        opps.append(
            BasisOpportunity(
                asset=f.asset,
                long_leg=spot_leg,
                short_leg=f,
                strategy_kind="spot_future",
                gross_ann_yield=annualize_futures_basis(s, f.price, f.dte_days),
            )
        )
    for p in perps_sorted:
        ih = p.resolved_interval_hours
        assert ih is not None and p.funding_rate is not None
        opps.append(
            BasisOpportunity(
                asset=p.asset,
                long_leg=spot_leg,
                short_leg=p,
                strategy_kind="spot_perp",
                gross_ann_yield=annualize_funding(p.funding_rate, ih),
            )
        )
    # Cross-venue perp funding pairs (long lower funding, short higher funding)
    for i in range(len(perps_sorted)):
        for j in range(i + 1, len(perps_sorted)):
            pa, pb = perps_sorted[i], perps_sorted[j]
            if pa.venue == pb.venue:
                continue
            assert pa.funding_rate is not None and pb.funding_rate is not None
            assert pa.resolved_interval_hours is not None and pb.resolved_interval_hours is not None
            ya = annualize_funding(pa.funding_rate, pa.resolved_interval_hours)
            yb = annualize_funding(pb.funding_rate, pb.resolved_interval_hours)
            if ya >= yb:
                short_p, long_p, spread = pa, pb, ya - yb
            else:
                short_p, long_p, spread = pb, pa, yb - ya
            opps.append(
                BasisOpportunity(
                    asset=resolved_asset,
                    long_leg=long_p,
                    short_leg=short_p,
                    strategy_kind="perp_perp",
                    gross_ann_yield=spread,
                )
            )
    # Calendar-spread opportunities & roll recommendations for adjacent maturities per venue
    by_venue: Dict[str, List[BasisInstrument]] = {}
    for f in futures_sorted:
        by_venue.setdefault(f.venue, []).append(f)

    rolls: List[RollDecision] = []
    for venue_name in sorted(by_venue):
        vfuts = by_venue[venue_name]
        for idx in range(len(vfuts) - 1):
            f1, f2 = vfuts[idx], vfuts[idx + 1]
            assert f1.dte_days is not None and f2.dte_days is not None
            if f2.dte_days <= f1.dte_days + _EPS:
                continue
            dt = f2.dte_days - f1.dte_days
            fwd_ann = ((f2.price - f1.price) / f1.price) * (DAYS_PER_YEAR / dt)
            opps.append(
                BasisOpportunity(
                    asset=resolved_asset,
                    long_leg=f1,
                    short_leg=f2,
                    strategy_kind="calendar_spread",
                    gross_ann_yield=fwd_ann,
                )
            )
            rolls.append(
                evaluate_calendar_roll(
                    s,
                    f1,
                    f2,
                    safety_mult=roll_safety_mult,
                    borrow_apr=roll_borrow_apr,
                    roll_min_dte_days=roll_min_dte_days,
                )
            )

    regime_inputs = fut_yields if fut_yields else perp_yields
    regime = _classify_regime(regime_inputs, fb)
    slope = _classify_slope(calendar_spreads, fb)

    return TermStructureCurve(
        asset=resolved_asset,
        spot_px=s,
        regime=regime,
        curve_slope=slope,
        points=tuple(points),
        calendar_spreads=tuple(calendar_spreads),
        perp_mean_ann_funding=(float(np.mean(perp_yields)) if perp_yields else None),
        futures_mean_ann_basis=(float(np.mean(fut_yields)) if fut_yields else None),
        front_basis_ann=(fut_yields[0] if fut_yields else None),
        back_basis_ann=(fut_yields[-1] if fut_yields else None),
        opportunities=tuple(opps),
        roll_recommendations=tuple(rolls),
    )


# ---------------------------------------------------------------------------
# Basis Opportunity Scorer (Entry Hurdle + Exact Friction + Margin ROE)
# ---------------------------------------------------------------------------


def _compute_opportunity_gross_ann(opp: BasisOpportunity) -> float:
    """Derive gross annualized yield directly from the long and short legs (falling back to provided yield)."""
    long_leg = opp.long_leg
    short_leg = opp.short_leg

    if long_leg.is_spot and short_leg.is_future:
        assert short_leg.dte_days is not None
        return annualize_futures_basis(long_leg.price, short_leg.price, short_leg.dte_days)
    if long_leg.is_future and short_leg.is_spot:
        assert long_leg.dte_days is not None
        return -annualize_futures_basis(short_leg.price, long_leg.price, long_leg.dte_days)
    if long_leg.is_spot and short_leg.is_perp:
        if short_leg.funding_rate is not None and short_leg.resolved_interval_hours is not None:
            return annualize_funding(short_leg.funding_rate, short_leg.resolved_interval_hours)
    if long_leg.is_perp and short_leg.is_spot:
        if long_leg.funding_rate is not None and long_leg.resolved_interval_hours is not None:
            return -annualize_funding(long_leg.funding_rate, long_leg.resolved_interval_hours)
    if long_leg.is_perp and short_leg.is_perp:
        if (
            short_leg.funding_rate is not None
            and long_leg.funding_rate is not None
            and short_leg.resolved_interval_hours is not None
            and long_leg.resolved_interval_hours is not None
        ):
            return annualize_funding(short_leg.funding_rate, short_leg.resolved_interval_hours) - annualize_funding(
                long_leg.funding_rate, long_leg.resolved_interval_hours
            )
    if long_leg.is_future and short_leg.is_future:
        assert long_leg.dte_days is not None and short_leg.dte_days is not None
        dt = float(short_leg.dte_days) - float(long_leg.dte_days)
        if abs(dt) > _EPS:
            if dt > 0.0:
                return ((short_leg.price - long_leg.price) / long_leg.price) * (DAYS_PER_YEAR / dt)
            return ((long_leg.price - short_leg.price) / short_leg.price) * (DAYS_PER_YEAR / abs(dt))
    if long_leg.is_perp and short_leg.is_future:
        assert short_leg.dte_days is not None
        if long_leg.funding_rate is not None and long_leg.resolved_interval_hours is not None:
            b_ann = annualize_futures_basis(long_leg.price, short_leg.price, short_leg.dte_days)
            f_ann = annualize_funding(long_leg.funding_rate, long_leg.resolved_interval_hours)
            return b_ann - f_ann
    if long_leg.is_future and short_leg.is_perp:
        assert long_leg.dte_days is not None
        if short_leg.funding_rate is not None and short_leg.resolved_interval_hours is not None:
            b_ann = annualize_futures_basis(short_leg.price, long_leg.price, long_leg.dte_days)
            f_ann = annualize_funding(short_leg.funding_rate, short_leg.resolved_interval_hours)
            return f_ann - b_ann

    if opp.gross_ann_yield is not None:
        return _require_finite_float(opp.gross_ann_yield, "gross_ann_yield")
    raise ValueError(f"{opp.opportunity_id}: unable to derive gross_ann_yield from legs")


def score_basis_opportunities(
    opportunities: Sequence[BasisOpportunity],
    hold_days: float = 14.0,
    safety_mult: float = 1.5,
    borrow_apr: float = 0.04,
    margin_req: float = 0.20,
    *,
    maint_margin_req: float = 0.05,
    cost_mult: float = 1.0,
    accepted_only: bool = False,
) -> List[BasisOpportunity]:
    """Score basis opportunities after round-trip spreads, venue fees, borrow drag, and margin efficiency.

    Enforces strict entry hurdle:
        expected_gross_carry(H_eff) > safety_mult * (entry_cost + exit_cost + borrow_cost(H_eff))
        and net_ann_yield > 0
    Computes exact margin-efficiency return on equity:
        ROE = net_ann_yield / (1 + margin_req)
    """
    h_days = _require_positive_float(hold_days, "hold_days")
    s_mult = _require_positive_float(safety_mult, "safety_mult")
    b_apr = _require_non_negative_float(borrow_apr, "borrow_apr")
    m_req = _require_non_negative_float(margin_req, "margin_req")
    if m_req > 1.0:
        raise ValueError(f"margin_req must be in [0, 1], got {margin_req!r}")
    c_mult = _require_non_negative_float(cost_mult, "cost_mult")
    mm_req = min(_require_non_negative_float(maint_margin_req, "maint_margin_req"), m_req)

    liq_buf = compute_liquidation_buffer(m_req, mm_req) if m_req > mm_req else 0.0
    cap_mult = 1.0 + m_req

    scored: List[BasisOpportunity] = []
    for opp in opportunities:
        if not isinstance(opp, BasisOpportunity):
            raise TypeError(f"expected BasisOpportunity, got {type(opp).__name__}")

        gross_ann = (
            _require_finite_float(opp.gross_ann_yield, "gross_ann_yield")
            if opp.gross_ann_yield is not None
            else _compute_opportunity_gross_ann(opp)
        )

        # Effective holding horizon cannot exceed maturity of any dated future leg
        eff_h = h_days
        if opp.short_leg.is_future and opp.short_leg.dte_days is not None:
            eff_h = min(eff_h, float(opp.short_leg.dte_days))
        if opp.long_leg.is_future and opp.long_leg.dte_days is not None:
            eff_h = min(eff_h, float(opp.long_leg.dte_days))

        one_way_total = (opp.long_leg.one_way_cost_frac + opp.short_leg.one_way_cost_frac) * c_mult
        entry_cost = one_way_total
        exit_cost = one_way_total
        rt_cost = entry_cost + exit_cost
        rt_cost_bp = rt_cost * 1e4

        amort_exec_ann = rt_cost * (DAYS_PER_YEAR / eff_h)
        borrow_cost_frac = b_apr * (eff_h / DAYS_PER_YEAR)
        expected_gross_carry = gross_ann * (eff_h / DAYS_PER_YEAR)
        total_horizon_cost = entry_cost + exit_cost + borrow_cost_frac
        hurdle_frac = s_mult * total_horizon_cost
        hurdle_ann = hurdle_frac * (DAYS_PER_YEAR / eff_h)

        net_ann = gross_ann - amort_exec_ann - b_apr
        roe = net_ann / cap_mult

        net_steady_ann = gross_ann - b_apr
        breakeven_days: Optional[float] = (
            (DAYS_PER_YEAR * rt_cost / net_steady_ann) if net_steady_ann > _EPS else None
        )

        if gross_ann <= 0.0:
            accepted = False
            reject_reason: Optional[str] = "non_positive_gross_yield"
        elif expected_gross_carry <= hurdle_frac + _EPS:
            accepted = False
            reject_reason = "below_entry_hurdle"
        elif net_ann <= 0.0:
            accepted = False
            reject_reason = "non_positive_net_yield"
        else:
            accepted = True
            reject_reason = None

        scored_opp = replace(
            opp,
            gross_ann_yield=gross_ann,
            effective_hold_days=eff_h,
            entry_cost_frac=entry_cost,
            exit_cost_frac=exit_cost,
            round_trip_cost_frac=rt_cost,
            round_trip_cost_bp=rt_cost_bp,
            amortized_exec_cost_ann=amort_exec_ann,
            borrow_cost_frac=borrow_cost_frac,
            borrow_cost_ann=b_apr,
            expected_gross_carry_frac=expected_gross_carry,
            hurdle_frac=hurdle_frac,
            hurdle_ann=hurdle_ann,
            net_ann_yield=net_ann,
            margin_req=m_req,
            capital_multiplier=cap_mult,
            roe=roe,
            breakeven_days=breakeven_days,
            liquidation_buffer_pct=liq_buf,
            accepted=accepted,
            reject_reason=reject_reason,
        )
        if not accepted_only or accepted:
            scored.append(scored_opp)

    scored.sort(
        key=lambda o: (
            not o.accepted,
            -o.roe,
            -o.net_ann_yield,
            o.round_trip_cost_bp,
            o.opportunity_id,
        )
    )
    return scored


# ---------------------------------------------------------------------------
# Strictly Causal Multi-Asset / Multi-Venue Allocator & Portfolio Simulator
# ---------------------------------------------------------------------------


@dataclass
class _SlotPositionState:
    """Mutable internal per-slot causal state tracked strictly bar-by-bar."""

    weight: float = 0.0
    entry_spot_px: float = 0.0
    entry_deriv_px: float = 0.0
    entry_margin_req: float = 0.20
    cum_funding_frac: float = 0.0  # cumulative settled funding as fraction of portfolio equity
    asset: str = ""
    venue: str = ""
    spot_venue: str = ""
    instrument_type: str = ""
    one_way_cost_frac: float = 0.0


@dataclass
class _BarObservation:
    """Normalized single-bar observation for one tradeable basis slot."""

    slot_id: str
    asset: str
    venue: str
    spot_venue: str
    instrument_type: str
    expiry_label: str
    spot_px: float
    deriv_px: float
    dte_days: Optional[float]
    funding_rate: Optional[float]
    funding_interval_hours: Optional[int]
    spot_one_way_cost_frac: float
    deriv_one_way_cost_frac: float
    borrow_apr: float
    margin_req: float
    raw_ann_yield: float


def _opt_finite(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"unexpected bool value: {val!r}")
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _parse_panel_by_timestamp(
    panel_df: pd.DataFrame,
    cfg: BasisConfig,
) -> Tuple[List[Any], Dict[Any, Dict[str, _BarObservation]]]:
    """Group panel rows by timestamp without peeking across timestamps."""
    if not isinstance(panel_df, pd.DataFrame):
        raise TypeError(f"panel_df must be a pandas DataFrame, got {type(panel_df).__name__}")
    if panel_df.empty:
        return [], {}

    required = {"timestamp", "asset", "venue", "spot_px"}
    missing = required - set(panel_df.columns)
    if missing:
        raise ValueError(f"panel_df missing required columns: {sorted(missing)}")

    # Stable sort by timestamp only; never inspect values across future bars.
    df = panel_df.sort_values("timestamp", kind="mergesort")
    cols = set(df.columns)

    has_slot_id = "slot_id" in cols
    has_itype = "instrument_type" in cols
    has_expiry = "expiry_label" in cols
    has_spot_venue = "spot_venue" in cols
    has_future_px = "future_px" in cols
    has_perp_px = "perp_px" in cols
    has_dte = "dte_days" in cols
    has_fr = "funding_rate" in cols
    has_fih = "funding_interval_hours" in cols
    has_hs = "half_spread_bp" in cols
    has_spot_hs = "spot_half_spread_bp" in cols
    has_deriv_hs = "deriv_half_spread_bp" in cols
    has_spot_fee = "spot_fee_bp" in cols
    has_deriv_fee = "deriv_fee_bp" in cols
    has_taker_fee = "taker_fee_bp" in cols
    has_borrow = "borrow_apr" in cols
    has_margin = "margin_req" in cols

    timestamps_order: List[Any] = []
    by_ts: Dict[Any, Dict[str, _BarObservation]] = {}

    for row in df.itertuples(index=False):
        ts = getattr(row, "timestamp")
        asset = str(getattr(row, "asset")).strip()
        venue = str(getattr(row, "venue")).strip().lower()
        if not asset or not venue:
            raise ValueError(f"empty asset/venue at timestamp {ts!r}")

        spot_px = _require_positive_float(getattr(row, "spot_px"), "spot_px")
        dte_raw = _opt_finite(getattr(row, "dte_days")) if has_dte else None
        fut_raw = _opt_finite(getattr(row, "future_px")) if has_future_px else None
        perp_raw = _opt_finite(getattr(row, "perp_px")) if has_perp_px else None
        fr_raw = _opt_finite(getattr(row, "funding_rate")) if has_fr else None
        fih_raw = getattr(row, "funding_interval_hours") if has_fih else None

        if has_itype and pd.notna(getattr(row, "instrument_type")):
            itype = str(getattr(row, "instrument_type")).strip().lower()
        elif fut_raw is not None and dte_raw is not None:
            itype = "future"
        elif fr_raw is not None:
            itype = "perp"
        else:
            raise ValueError(f"cannot infer instrument_type for {asset}/{venue} at {ts!r}")

        if itype not in ("perp", "future", "quarterly", "bi_quarterly"):
            raise ValueError(f"panel derivative instrument_type must be perp/future, got {itype!r}")

        expiry_label = ""
        if has_expiry and pd.notna(getattr(row, "expiry_label")):
            expiry_label = str(getattr(row, "expiry_label")).strip()

        spot_venue = venue
        if has_spot_venue and pd.notna(getattr(row, "spot_venue")):
            sv = str(getattr(row, "spot_venue")).strip().lower()
            if sv:
                spot_venue = sv

        if has_slot_id and pd.notna(getattr(row, "slot_id")):
            slot_id = str(getattr(row, "slot_id")).strip()
        elif expiry_label:
            slot_id = f"{asset}|{venue}|{itype}|{expiry_label}"
        else:
            slot_id = f"{asset}|{venue}|{itype}"

        spec_deriv = _venue_spec(venue)
        spec_spot = _venue_spec(spot_venue)

        if itype in _FUTURE_TYPES:
            if fut_raw is None or dte_raw is None:
                raise ValueError(f"{slot_id} at {ts!r}: future row requires finite future_px and dte_days")
            deriv_px = _require_positive_float(fut_raw, "future_px")
            dte_days: Optional[float] = _require_positive_float(dte_raw, "dte_days")
            raw_ann = annualize_futures_basis(spot_px, deriv_px, dte_days)
            funding_rate: Optional[float] = None
            funding_ih: Optional[int] = None
            default_deriv_fee = spec_deriv.future_taker_bp
        else:
            if fr_raw is None:
                raise ValueError(f"{slot_id} at {ts!r}: perp row requires finite funding_rate")
            deriv_px = _require_positive_float(perp_raw, "perp_px") if perp_raw is not None else spot_px
            dte_days = None
            funding_rate = _require_finite_float(fr_raw, "funding_rate")
            if fih_raw is not None and pd.notna(fih_raw):
                funding_ih = _validate_interval_hours(fih_raw)
            else:
                funding_ih = spec_deriv.default_interval_hours
            raw_ann = annualize_funding(funding_rate, funding_ih)
            default_deriv_fee = spec_deriv.perp_taker_bp

        base_hs = _opt_finite(getattr(row, "half_spread_bp")) if has_hs else None
        spot_hs = _opt_finite(getattr(row, "spot_half_spread_bp")) if has_spot_hs else None
        deriv_hs = _opt_finite(getattr(row, "deriv_half_spread_bp")) if has_deriv_hs else None
        s_hs = spot_hs if spot_hs is not None else (base_hs if base_hs is not None else cfg.default_spot_half_spread_bp)
        d_hs = deriv_hs if deriv_hs is not None else (base_hs if base_hs is not None else cfg.default_deriv_half_spread_bp)

        s_fee_opt = _opt_finite(getattr(row, "spot_fee_bp")) if has_spot_fee else None
        d_fee_opt = _opt_finite(getattr(row, "deriv_fee_bp")) if has_deriv_fee else None
        t_fee_opt = _opt_finite(getattr(row, "taker_fee_bp")) if has_taker_fee else None
        s_fee = s_fee_opt if s_fee_opt is not None else (t_fee_opt if t_fee_opt is not None else spec_spot.spot_taker_bp)
        d_fee = d_fee_opt if d_fee_opt is not None else (t_fee_opt if t_fee_opt is not None else default_deriv_fee)

        s_one_way = (_require_non_negative_float(s_hs, "spot_half_spread_bp") + _require_non_negative_float(s_fee, "spot_fee_bp")) * 1e-4
        d_one_way = (_require_non_negative_float(d_hs, "deriv_half_spread_bp") + _require_non_negative_float(d_fee, "deriv_fee_bp")) * 1e-4

        row_borrow = _opt_finite(getattr(row, "borrow_apr")) if has_borrow else None
        borrow_apr = _require_non_negative_float(row_borrow, "borrow_apr") if row_borrow is not None else cfg.borrow_apr

        row_margin = _opt_finite(getattr(row, "margin_req")) if has_margin else None
        margin_req = _require_positive_float(row_margin, "margin_req") if row_margin is not None else cfg.margin_req
        if margin_req > 1.0:
            raise ValueError(f"{slot_id} at {ts!r}: margin_req must be <= 1.0, got {margin_req}")

        if ts not in by_ts:
            timestamps_order.append(ts)
            by_ts[ts] = {}
        if slot_id in by_ts[ts]:
            raise ValueError(f"duplicate slot_id {slot_id!r} at timestamp {ts!r}")

        by_ts[ts][slot_id] = _BarObservation(
            slot_id=slot_id,
            asset=asset,
            venue=venue,
            spot_venue=spot_venue,
            instrument_type=itype,
            expiry_label=expiry_label,
            spot_px=spot_px,
            deriv_px=deriv_px,
            dte_days=dte_days,
            funding_rate=funding_rate,
            funding_interval_hours=funding_ih,
            spot_one_way_cost_frac=s_one_way,
            deriv_one_way_cost_frac=d_one_way,
            borrow_apr=borrow_apr,
            margin_req=margin_req,
            raw_ann_yield=raw_ann,
        )

    return timestamps_order, by_ts


def _slot_venues(obs: _BarObservation) -> Tuple[str, ...]:
    if obs.spot_venue and obs.spot_venue != obs.venue:
        return (obs.venue, obs.spot_venue)
    return (obs.venue,)


def _project_caps_exact(
    desired: Mapping[str, float],
    obs_map: Mapping[str, _BarObservation],
    upper_bounds: Mapping[str, float],
    cfg: BasisConfig,
) -> Dict[str, float]:
    """Deterministic multi-constraint water-filling & cap projection (per-asset, per-venue, gross).

    Guarantees:
      - 0 <= w[s] <= upper_bounds[s] for every slot s
      - sum_{s in asset} w[s] <= cfg.per_asset_cap
      - sum_{s in venue} w[s] <= cfg.per_venue_cap (for both deriv venue and distinct spot_venue)
      - sum_s w[s] <= cfg.gross_cap
    """
    active = sorted(s for s, val in desired.items() if val > _EPS and upper_bounds.get(s, 0.0) > _EPS)
    if not active:
        return {}

    scores = {s: float(desired[s]) for s in active}
    weights = {s: 0.0 for s in active}
    rem_gross = float(cfg.gross_cap)

    # Water-filling: repeatedly allocate remaining feasible gross budget proportionally to score
    # among slots that still have positive headroom across slot bound, asset cap, and venue cap(s).
    for _ in range(len(active) + 4):
        if rem_gross <= _EPS:
            break
        asset_used: Dict[str, float] = {}
        venue_used: Dict[str, float] = {}
        for s in active:
            w = weights[s]
            a = obs_map[s].asset
            asset_used[a] = asset_used.get(a, 0.0) + w
            for v in _slot_venues(obs_map[s]):
                venue_used[v] = venue_used.get(v, 0.0) + w

        headroom: Dict[str, float] = {}
        for s in active:
            obs = obs_map[s]
            slot_rem = upper_bounds[s] - weights[s]
            asset_rem = cfg.per_asset_cap - asset_used.get(obs.asset, 0.0)
            venue_rem = min(cfg.per_venue_cap - venue_used.get(v, 0.0) for v in _slot_venues(obs))
            hr = min(slot_rem, asset_rem, venue_rem)
            if hr > _EPS:
                headroom[s] = hr

        if not headroom:
            break

        total_score = sum(scores[s] for s in headroom)
        if total_score <= _EPS:
            break

        # Compute tentative proportional increments and clamp by asset/venue/slot caps simultaneously.
        inc = {s: rem_gross * (scores[s] / total_score) for s in headroom}

        # Enforce single-slot bound
        for s in headroom:
            if inc[s] > headroom[s]:
                inc[s] = headroom[s]

        # Enforce group asset cap on increments
        asset_inc: Dict[str, float] = {}
        for s, dw in inc.items():
            a = obs_map[s].asset
            asset_inc[a] = asset_inc.get(a, 0.0) + dw
        for a, sum_dw in asset_inc.items():
            a_rem = max(0.0, cfg.per_asset_cap - asset_used.get(a, 0.0))
            if sum_dw > a_rem + _EPS:
                scale = a_rem / sum_dw
                for s in list(inc):
                    if obs_map[s].asset == a:
                        inc[s] *= scale

        # Enforce group venue cap on increments
        venue_inc: Dict[str, float] = {}
        for s, dw in inc.items():
            for v in _slot_venues(obs_map[s]):
                venue_inc[v] = venue_inc.get(v, 0.0) + dw
        for v, sum_dw in venue_inc.items():
            v_rem = max(0.0, cfg.per_venue_cap - venue_used.get(v, 0.0))
            if sum_dw > v_rem + _EPS:
                scale = v_rem / sum_dw
                for s in list(inc):
                    if v in _slot_venues(obs_map[s]):
                        inc[s] *= scale

        added = 0.0
        for s, dw in inc.items():
            if dw > 0.0:
                weights[s] += dw
                added += dw
        rem_gross = max(0.0, cfg.gross_cap - sum(weights.values()))
        if added <= _EPS:
            break

    # Final hard clamp pass ensuring zero cap violations under any rounding edge case
    return _hard_clamp_caps(weights, obs_map, upper_bounds, cfg)


def _hard_clamp_caps(
    weights: Mapping[str, float],
    obs_map: Mapping[str, _BarObservation],
    upper_bounds: Mapping[str, float],
    cfg: BasisConfig,
) -> Dict[str, float]:
    out = {s: max(0.0, min(float(w), float(upper_bounds.get(s, cfg.gross_cap)))) for s, w in weights.items() if w > 0.0}
    if not out:
        return {}
    for _ in range(5):
        changed = False
        # Per-asset clamp
        asset_sums: Dict[str, float] = {}
        for s, w in out.items():
            a = obs_map[s].asset
            asset_sums[a] = asset_sums.get(a, 0.0) + w
        for a, tot in asset_sums.items():
            if tot > cfg.per_asset_cap + _EPS:
                scale = cfg.per_asset_cap / tot
                for s in out:
                    if obs_map[s].asset == a:
                        out[s] *= scale
                changed = True
        # Per-venue clamp
        venue_sums: Dict[str, float] = {}
        for s, w in out.items():
            for v in _slot_venues(obs_map[s]):
                venue_sums[v] = venue_sums.get(v, 0.0) + w
        for v, tot in venue_sums.items():
            if tot > cfg.per_venue_cap + _EPS:
                scale = cfg.per_venue_cap / tot
                for s in out:
                    if v in _slot_venues(obs_map[s]):
                        out[s] *= scale
                changed = True
        # Gross clamp
        gross = sum(out.values())
        if gross > cfg.gross_cap + _EPS:
            scale = cfg.gross_cap / gross
            for s in out:
                out[s] *= scale
            changed = True
        if not changed:
            break
    return {s: w for s, w in out.items() if w > _EPS}


def _evaluate_margin_snapshot(
    ts: Any,
    slot_id: str,
    pos: _SlotPositionState,
    obs: _BarObservation,
    bar_funding_frac: float,
    cfg: BasisConfig,
) -> MarginDrawdownSnapshot:
    """Evaluate exact mark-to-market basis-widening and short-leg margin stress for an open slot."""
    w = pos.weight
    s0 = pos.entry_spot_px
    f0 = pos.entry_deriv_px
    st = obs.spot_px
    ft = obs.deriv_px

    entry_basis = (f0 - s0) / s0
    curr_basis = (ft - st) / st
    basis_widening = curr_basis - entry_basis

    spot_ret_since_entry = (st - s0) / s0
    deriv_ret_since_entry = (ft - f0) / f0
    hedged_mtm = w * (spot_ret_since_entry - deriv_ret_since_entry)

    cum_funding = pos.cum_funding_frac + bar_funding_frac
    short_upnl = -w * deriv_ret_since_entry + cum_funding
    posted_margin = pos.entry_margin_req * w
    margin_equity = posted_margin + short_upnl
    maint_margin = cfg.maint_margin_req * w * (ft / f0)

    margin_dd = max(0.0, (posted_margin - margin_equity) / posted_margin) if posted_margin > _EPS else 0.0
    if margin_equity <= _EPS:
        mmr_ratio = 2.0
    else:
        mmr_ratio = maint_margin / margin_equity

    if mmr_ratio >= cfg.margin_liquidation_util:
        status = "liquidation"
    elif mmr_ratio >= cfg.margin_deleverage_util:
        status = "deleverage"
    elif mmr_ratio >= cfg.margin_warn_util:
        status = "warn"
    else:
        status = "ok"

    return MarginDrawdownSnapshot(
        timestamp=to_json_safe(ts),
        slot_id=slot_id,
        asset=obs.asset,
        venue=obs.venue,
        held_weight=w,
        entry_spot_px=s0,
        entry_deriv_px=f0,
        spot_px=st,
        deriv_px=ft,
        entry_basis_pct=entry_basis,
        current_basis_pct=curr_basis,
        basis_widening_pct=basis_widening,
        hedged_mtm_pnl_frac=hedged_mtm,
        short_leg_upnl_frac=short_upnl,
        posted_margin_frac=posted_margin,
        margin_equity_frac=margin_equity,
        maint_margin_frac=maint_margin,
        margin_drawdown_frac=margin_dd,
        mmr_ratio=mmr_ratio,
        status=status,
    )


def _run_causal_engine(
    panel_df: pd.DataFrame,
    cfg: BasisConfig,
) -> Tuple[pd.DataFrame, List[Dict[str, Any]], List[MarginDrawdownSnapshot], Dict[str, Any]]:
    """Core strictly causal bar-by-bar basis allocation and simulation engine."""
    timestamps, by_ts = _parse_panel_by_timestamp(panel_df, cfg)
    if not timestamps:
        empty_w = pd.DataFrame(dtype=float)
        empty_summary = {
            "n_bars": 0,
            "final_equity": 1.0,
            "total_return": 0.0,
            "annualized_return": 0.0,
            "annualized_vol": 0.0,
            "sharpe": 0.0,
            "max_equity_drawdown": 0.0,
            "total_basis_mtm_pnl": 0.0,
            "total_funding_pnl": 0.0,
            "total_borrow_cost": 0.0,
            "total_exec_cost": 0.0,
            "total_liquidation_penalty": 0.0,
            "total_turnover": 0.0,
            "avg_gross_weight": 0.0,
            "max_gross_weight": 0.0,
            "max_asset_weight": 0.0,
            "max_venue_weight": 0.0,
            "max_short_leg_margin_dd": 0.0,
            "max_short_leg_mmr_ratio": 0.0,
            "warn_events": 0,
            "deleverage_events": 0,
            "liquidation_events": 0,
        }
        return empty_w, [], [], empty_summary

    # Causal state dictionaries (updated strictly from bar 0 -> bar t)
    ema_state: Dict[str, float] = {}
    sig_history: Dict[str, Deque[float]] = {}
    positions: Dict[str, _SlotPositionState] = {}
    prev_obs: Dict[str, _BarObservation] = {}

    ema_alpha = 2.0 / (float(cfg.ema_span) + 1.0)
    bar_frac_year = cfg.bar_hours / (HOURS_PER_DAY * DAYS_PER_YEAR)

    # Track per-bar weights in list-of-dicts (avoids peeking at future slot IDs during calculation)
    weight_rows: List[Dict[str, float]] = []
    seen_slots_ordered: List[str] = []
    seen_slots_set: set[str] = set()

    ledger_bars: List[Dict[str, Any]] = []
    margin_events: List[MarginDrawdownSnapshot] = []

    equity = 1.0
    peak_equity = 1.0
    max_eq_dd = 0.0
    max_gross_seen = 0.0
    max_asset_seen = 0.0
    max_venue_seen = 0.0
    max_margin_dd_seen = 0.0
    max_mmr_seen = 0.0
    warn_count = 0
    delev_count = 0
    liq_count = 0

    for ts in timestamps:
        obs_map = by_ts[ts]
        active_slots_today = sorted(obs_map.keys())
        for s in active_slots_today:
            if s not in seen_slots_set:
                seen_slots_set.add(s)
                seen_slots_ordered.append(s)

        # ------------------------------------------------------------------
        # 1. Realize strictly closed-bar PnL & margin stress on held w[t-1]
        # ------------------------------------------------------------------
        bar_spot_pnl = 0.0
        bar_deriv_pnl = 0.0
        bar_funding_pnl = 0.0
        bar_borrow_cost = 0.0
        bar_liq_penalty = 0.0
        bar_max_margin_dd = 0.0
        bar_max_mmr = 0.0
        bar_worst_status = "ok"

        forced_liquidate_slots: set[str] = set()
        deleverage_cap_slots: Dict[str, float] = {}

        for s in sorted(list(positions.keys())):
            pos = positions[s]
            if pos.weight <= _EPS:
                continue
            w_held = pos.weight
            if s not in obs_map:
                # Instrument disappeared / expired: close at prior known cost + delist/expiry exit
                forced_liquidate_slots.add(s)
                continue

            obs = obs_map[s]
            p_prev = prev_obs.get(s)
            if p_prev is not None:
                s_ret = (obs.spot_px - p_prev.spot_px) / p_prev.spot_px
                d_ret = (obs.deriv_px - p_prev.deriv_px) / p_prev.deriv_px
            else:
                s_ret = 0.0
                d_ret = 0.0

            bar_spot_pnl += w_held * s_ret
            bar_deriv_pnl += -w_held * d_ret

            slot_funding = 0.0
            if obs.instrument_type == "perp" and obs.funding_rate is not None and obs.funding_interval_hours is not None:
                n_settlements = cfg.bar_hours / float(obs.funding_interval_hours)
                slot_funding = w_held * obs.funding_rate * n_settlements
                bar_funding_pnl += slot_funding

            bar_borrow_cost += w_held * obs.borrow_apr * bar_frac_year

            # Evaluate exact short-leg mark-to-market basis-widening margin stress
            snap = _evaluate_margin_snapshot(ts, s, pos, obs, slot_funding, cfg)
            pos.cum_funding_frac += slot_funding

            if snap.margin_drawdown_frac > bar_max_margin_dd:
                bar_max_margin_dd = snap.margin_drawdown_frac
            if snap.mmr_ratio > bar_max_mmr:
                bar_max_mmr = snap.mmr_ratio

            if snap.status == "liquidation":
                forced_liquidate_slots.add(s)
                bar_liq_penalty += w_held * (_LIQUIDATION_PENALTY_BP * cfg.cost_mult * 1e-4)
                margin_events.append(snap)
                liq_count += 1
                bar_worst_status = "liquidation"
            elif snap.status == "deleverage":
                deleverage_cap_slots[s] = 0.5 * w_held
                margin_events.append(snap)
                delev_count += 1
                if bar_worst_status != "liquidation":
                    bar_worst_status = "deleverage"
            elif snap.status == "warn":
                margin_events.append(snap)
                warn_count += 1
                if bar_worst_status == "ok":
                    bar_worst_status = "warn"

        # ------------------------------------------------------------------
        # 2. Causal Signal Update & Hysteresis Eligibility at Bar t
        # ------------------------------------------------------------------
        desired_scores: Dict[str, float] = {}
        upper_bounds: Dict[str, float] = {}
        held_continuing: set[str] = set()

        for s in active_slots_today:
            obs = obs_map[s]

            # Causal EMA smoothing
            if s not in ema_state:
                smoothed = obs.raw_ann_yield
            else:
                smoothed = ema_alpha * obs.raw_ann_yield + (1.0 - ema_alpha) * ema_state[s]
            ema_state[s] = smoothed

            # Causal signal lag buffer
            if s not in sig_history:
                sig_history[s] = deque(maxlen=cfg.signal_lag_bars + 1)
            sig_history[s].append(smoothed)
            if len(sig_history[s]) < cfg.signal_lag_bars + 1:
                continue
            signal_ann = sig_history[s][0]

            prev_pos = positions.get(s)
            prev_w = prev_pos.weight if prev_pos is not None else 0.0

            # Forced liquidation or expiry roll-window exit overrides everything
            if s in forced_liquidate_slots:
                continue
            if obs.dte_days is not None and obs.dte_days <= cfg.roll_min_dte_days:
                continue

            eff_h = min(cfg.hold_days, obs.dte_days) if obs.dte_days is not None else cfg.hold_days
            one_way = (obs.spot_one_way_cost_frac + obs.deriv_one_way_cost_frac) * cfg.cost_mult
            entry_cost = one_way
            exit_cost = one_way
            rt_cost = entry_cost + exit_cost
            amort_exec_ann = rt_cost * (DAYS_PER_YEAR / eff_h)
            borrow_horizon = obs.borrow_apr * (eff_h / DAYS_PER_YEAR)

            expected_carry_horizon = signal_ann * (eff_h / DAYS_PER_YEAR)
            hurdle_horizon = cfg.safety_mult * (entry_cost + exit_cost + borrow_horizon)
            net_ann_entry = signal_ann - amort_exec_ann - obs.borrow_apr
            ongoing_net_ann = signal_ann - obs.borrow_apr
            cap_mult = 1.0 + obs.margin_req

            if prev_w <= _EPS:
                # Flat -> require strict safety-scaled entry hurdle AND entry_hurdle_ann
                if (
                    signal_ann > 0.0
                    and expected_carry_horizon > hurdle_horizon + _EPS
                    and net_ann_entry > cfg.entry_hurdle_ann
                ):
                    roe = net_ann_entry / cap_mult
                    desired_scores[s] = 1.0 if cfg.weighting_mode == "equal" else max(roe, 1e-6)
                    upper_bounds[s] = cfg.per_asset_cap
            else:
                # Already open -> hysteresis: stay open while ongoing net carry >= exit_hurdle_ann
                if ongoing_net_ann >= cfg.exit_hurdle_ann:
                    held_continuing.add(s)
                    roe_hold = max(ongoing_net_ann, _EPS) / cap_mult
                    desired_scores[s] = 1.0 if cfg.weighting_mode == "equal" else max(roe_hold, 1e-6)
                    slot_cap = deleverage_cap_slots.get(s, cfg.per_asset_cap)
                    upper_bounds[s] = min(cfg.per_asset_cap, slot_cap)

        # ------------------------------------------------------------------
        # 3. Exact Cap Projection & Rebalance Deadband
        # ------------------------------------------------------------------
        raw_targets = _project_caps_exact(desired_scores, obs_map, upper_bounds, cfg)

        # Apply rebalance deadband ONLY to continuing held positions (never block exits or deleveraging!)
        final_targets: Dict[str, float] = {}
        for s in active_slots_today:
            prev_w = positions[s].weight if s in positions else 0.0
            cand_w = raw_targets.get(s, 0.0)
            if (
                s in held_continuing
                and s not in deleverage_cap_slots
                and cand_w > _EPS
                and abs(cand_w - prev_w) < cfg.rebalance_deadband
            ):
                final_targets[s] = prev_w
            elif cand_w > _EPS:
                final_targets[s] = cand_w

        # Re-clamp after deadband so caps are NEVER breached
        final_targets = _hard_clamp_caps(final_targets, obs_map, upper_bounds, cfg)

        # ------------------------------------------------------------------
        # 4. Compute Turnover, Execution Cost & Update Causal Position State
        # ------------------------------------------------------------------
        bar_turnover = 0.0
        bar_exec_cost = 0.0
        all_touched = sorted(set(positions.keys()) | set(final_targets.keys()))

        for s in all_touched:
            prev_pos = positions.get(s)
            prev_w = prev_pos.weight if prev_pos is not None else 0.0
            new_w = final_targets.get(s, 0.0)
            dw = abs(new_w - prev_w)
            if dw > _EPS:
                bar_turnover += dw
                if s in obs_map:
                    one_way = (obs_map[s].spot_one_way_cost_frac + obs_map[s].deriv_one_way_cost_frac) * cfg.cost_mult
                elif prev_pos is not None:
                    one_way = prev_pos.one_way_cost_frac
                else:
                    one_way = 0.0
                bar_exec_cost += dw * one_way

            # Update causal position cost basis & state
            if new_w <= _EPS:
                positions.pop(s, None)
            else:
                obs = obs_map[s]
                one_way = (obs.spot_one_way_cost_frac + obs.deriv_one_way_cost_frac) * cfg.cost_mult
                if prev_pos is None or prev_w <= _EPS:
                    positions[s] = _SlotPositionState(
                        weight=new_w,
                        entry_spot_px=obs.spot_px,
                        entry_deriv_px=obs.deriv_px,
                        entry_margin_req=obs.margin_req,
                        cum_funding_frac=0.0,
                        asset=obs.asset,
                        venue=obs.venue,
                        spot_venue=obs.spot_venue,
                        instrument_type=obs.instrument_type,
                        one_way_cost_frac=one_way,
                    )
                elif new_w > prev_w + _EPS:
                    add_w = new_w - prev_w
                    prev_pos.entry_spot_px = (prev_w * prev_pos.entry_spot_px + add_w * obs.spot_px) / new_w
                    prev_pos.entry_deriv_px = (prev_w * prev_pos.entry_deriv_px + add_w * obs.deriv_px) / new_w
                    prev_pos.entry_margin_req = (prev_w * prev_pos.entry_margin_req + add_w * obs.margin_req) / new_w
                    prev_pos.weight = new_w
                    prev_pos.one_way_cost_frac = one_way
                else:
                    # Partial reduction preserves average entry price and scales accumulated funding
                    prev_pos.cum_funding_frac *= new_w / prev_w
                    prev_pos.weight = new_w
                    prev_pos.one_way_cost_frac = one_way

        # Record observations as previous bar for next iteration
        for s, obs in obs_map.items():
            prev_obs[s] = obs

        # ------------------------------------------------------------------
        # 5. Bar Accounting & Cap Audit
        # ------------------------------------------------------------------
        weight_rows.append(dict(final_targets))

        basis_mtm_pnl = bar_spot_pnl + bar_deriv_pnl
        net_pnl = basis_mtm_pnl + bar_funding_pnl - bar_borrow_cost - bar_exec_cost - bar_liq_penalty
        equity = max(0.0, equity * (1.0 + net_pnl))
        if equity > peak_equity:
            peak_equity = equity
        eq_dd = (peak_equity - equity) / peak_equity if peak_equity > _EPS else 0.0
        if eq_dd > max_eq_dd:
            max_eq_dd = eq_dd

        gross_w = sum(final_targets.values())
        asset_totals: Dict[str, float] = {}
        venue_totals: Dict[str, float] = {}
        for s, w in final_targets.items():
            a = obs_map[s].asset
            asset_totals[a] = asset_totals.get(a, 0.0) + w
            for v in _slot_venues(obs_map[s]):
                venue_totals[v] = venue_totals.get(v, 0.0) + w

        bar_max_asset = max(asset_totals.values(), default=0.0)
        bar_max_venue = max(venue_totals.values(), default=0.0)
        max_gross_seen = max(max_gross_seen, gross_w)
        max_asset_seen = max(max_asset_seen, bar_max_asset)
        max_venue_seen = max(max_venue_seen, bar_max_venue)
        max_margin_dd_seen = max(max_margin_dd_seen, bar_max_margin_dd)
        max_mmr_seen = max(max_mmr_seen, bar_max_mmr)

        ledger_bars.append(
            {
                "timestamp": to_json_safe(ts),
                "spot_pnl": bar_spot_pnl,
                "deriv_pnl": bar_deriv_pnl,
                "basis_mtm_pnl": basis_mtm_pnl,
                "funding_pnl": bar_funding_pnl,
                "borrow_cost": bar_borrow_cost,
                "exec_cost": bar_exec_cost,
                "liquidation_penalty": bar_liq_penalty,
                "net_pnl": net_pnl,
                "equity": equity,
                "equity_drawdown": eq_dd,
                "gross_weight": gross_w,
                "max_asset_weight": bar_max_asset,
                "max_venue_weight": bar_max_venue,
                "turnover": bar_turnover,
                "active_slots": len(final_targets),
                "short_leg_max_margin_dd": bar_max_margin_dd,
                "short_leg_max_mmr_ratio": bar_max_mmr,
                "margin_status": bar_worst_status,
            }
        )

    # Assemble clean weight DataFrame preserving deterministic slot columns
    cols_sorted = sorted(seen_slots_ordered)
    mat = np.zeros((len(timestamps), len(cols_sorted)), dtype=float)
    col_idx = {c: j for j, c in enumerate(cols_sorted)}
    for i, row_w in enumerate(weight_rows):
        for s, val in row_w.items():
            mat[i, col_idx[s]] = val
    weights_df = pd.DataFrame(mat, index=timestamps, columns=cols_sorted)
    weights_df.index.name = "timestamp"

    # Compute summary performance metrics
    net_arr = np.array([b["net_pnl"] for b in ledger_bars], dtype=float)
    n_bars = len(net_arr)
    bars_per_year = (HOURS_PER_DAY * DAYS_PER_YEAR) / cfg.bar_hours
    total_ret = equity - 1.0
    ann_ret = (equity ** (bars_per_year / float(n_bars)) - 1.0) if (n_bars > 0 and equity > 0.0) else -1.0
    if n_bars > 1:
        vol_bar = float(np.std(net_arr, ddof=1))
        ann_vol = vol_bar * math.sqrt(bars_per_year)
        sharpe = (float(np.mean(net_arr)) / vol_bar * math.sqrt(bars_per_year)) if vol_bar > _EPS else 0.0
    else:
        ann_vol = 0.0
        sharpe = 0.0

    summary: Dict[str, Any] = {
        "n_bars": n_bars,
        "final_equity": equity,
        "total_return": total_ret,
        "annualized_return": ann_ret,
        "annualized_vol": ann_vol,
        "sharpe": sharpe,
        "max_equity_drawdown": max_eq_dd,
        "total_basis_mtm_pnl": float(sum(b["basis_mtm_pnl"] for b in ledger_bars)),
        "total_funding_pnl": float(sum(b["funding_pnl"] for b in ledger_bars)),
        "total_borrow_cost": float(sum(b["borrow_cost"] for b in ledger_bars)),
        "total_exec_cost": float(sum(b["exec_cost"] for b in ledger_bars)),
        "total_liquidation_penalty": float(sum(b["liquidation_penalty"] for b in ledger_bars)),
        "total_turnover": float(sum(b["turnover"] for b in ledger_bars)),
        "avg_gross_weight": float(np.mean([b["gross_weight"] for b in ledger_bars])) if n_bars else 0.0,
        "max_gross_weight": max_gross_seen,
        "max_asset_weight": max_asset_seen,
        "max_venue_weight": max_venue_seen,
        "max_short_leg_margin_dd": max_margin_dd_seen,
        "max_short_leg_mmr_ratio": max_mmr_seen,
        "warn_events": warn_count,
        "deleverage_events": delev_count,
        "liquidation_events": liq_count,
    }
    return weights_df, ledger_bars, margin_events, summary


def _resolve_config(config: Optional[Union[BasisConfig, Mapping[str, Any]]]) -> BasisConfig:
    if config is None:
        return BasisConfig()
    if isinstance(config, BasisConfig):
        return config
    if isinstance(config, Mapping):
        return BasisConfig(**dict(config))
    raise TypeError(f"config must be BasisConfig, mapping, or None, got {type(config).__name__}")


def generate_basis_weights_causal(
    panel_df: pd.DataFrame,
    config: Optional[Union[BasisConfig, Mapping[str, Any]]] = None,
) -> pd.DataFrame:
    """Strictly causal bar-by-bar basis portfolio target weights (timestamps x slot_id).

    Enforces:
      - Zero lookahead: bar t uses strictly observations at timestamps <= t.
      - Entry/exit hysteresis (`entry_hurdle_ann > exit_hurdle_ann`) + rebalance deadband.
      - Exact per-asset cap, per-venue cap, and gross cap at every bar.
      - Causal short-leg margin stress detection (deleverage / liquidation cuts).
    """
    cfg = _resolve_config(config)
    weights_df, _, _, _ = _run_causal_engine(panel_df, cfg)
    return weights_df


def simulate_basis_portfolio(
    panel_df: pd.DataFrame,
    config: Optional[Union[BasisConfig, Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run strictly causal basis allocation & closed-bar portfolio simulation, returning JSON-safe output.

    Output keys:
      - `summary`: aggregate return, Sharpe, drawdown, costs, turnover, cap maxima, margin-stress counts
      - `bars`: per-bar PnL decomposition, equity curve, weights, turnover, short-leg margin drawdown
      - `weights`: per-bar mapping `{timestamp_iso: {slot_id: weight}}`
      - `margin_events`: list of every warn / deleverage / liquidation event on short legs
      - `cap_audit`: exact verification of per-asset, per-venue, and gross cap compliance
      - `config`: serialized `BasisConfig`
    """
    cfg = _resolve_config(config)
    weights_df, ledger_bars, margin_events, summary = _run_causal_engine(panel_df, cfg)

    weights_by_bar: Dict[str, Dict[str, float]] = {}
    for ts, row in weights_df.iterrows():
        ts_key = str(to_json_safe(ts))
        weights_by_bar[ts_key] = {str(col): float(val) for col, val in row.items()}

    cap_audit = {
        "per_asset_cap": cfg.per_asset_cap,
        "max_asset_weight_observed": summary["max_asset_weight"],
        "per_asset_cap_ok": summary["max_asset_weight"] <= cfg.per_asset_cap + 1e-9,
        "per_venue_cap": cfg.per_venue_cap,
        "max_venue_weight_observed": summary["max_venue_weight"],
        "per_venue_cap_ok": summary["max_venue_weight"] <= cfg.per_venue_cap + 1e-9,
        "gross_cap": cfg.gross_cap,
        "max_gross_weight_observed": summary["max_gross_weight"],
        "gross_cap_ok": summary["max_gross_weight"] <= cfg.gross_cap + 1e-9,
    }

    return to_json_safe(
        {
            "summary": summary,
            "bars": ledger_bars,
            "weights": weights_by_bar,
            "margin_events": [ev.to_dict() for ev in margin_events],
            "cap_audit": cap_audit,
            "config": cfg.to_dict(),
        }
    )


# ---------------------------------------------------------------------------
# Wave 33-D: Native Institutional Infrastructure Overlay
#   R1/R2 Box Financing (> 200 bp) + H5/H6 Settlement-Clock + O4/Drift Veto
# ---------------------------------------------------------------------------

_W33_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)
_W33_D0 = Decimal("0")
_W33_D1 = Decimal("1")
_W33_Q4 = Decimal("0.0001")
_W33_Q6 = Decimal("0.000001")

_W33_R2_MIN_NET_SPREAD_BPS = Decimal("200")
_W33_R3_MAX_BORROW_TO_EQUITY = Decimal("0.50")
_W33_BOX_ELEVATED_BP = Decimal("60")
_W33_BOX_STRESS_BP = Decimal("100")
_W33_BOX_CRISIS_BP = Decimal("130")
_W33_O4_VETO_SCORE = Decimal("0.70")
_W33_H5_WINDOW_MIN = 45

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
_W33_DRIFT_PROGRAM_ID = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_W33_BLOCKED_DRIFT_TOKENS = frozenset({
    "drift",
    "drift_v2",
    "driftv2",
    "drift-v2",
    "drift_protocol",
    "driftprotocol",
    _W33_DRIFT_PROGRAM_ID.lower(),
})


def _w33_is_drift_blocked(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if norm in _W33_BLOCKED_DRIFT_TOKENS or _W33_DRIFT_PROGRAM_ID.lower() in norm:
        return True
    tokens: List[str] = []
    buf: List[str] = []
    for ch in norm:
        if ch.isalnum():
            buf.append(ch)
        elif buf:
            tokens.append("".join(buf))
            buf.clear()
    if buf:
        tokens.append("".join(buf))
    return any(tok in ("drift", "driftv2", "driftprotocol") for tok in tokens)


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
    gross_carry_apr_bps: Any,
    box_financing_apr_bps: Any = Decimal("450"),
    box_spread_over_tbill_bp: Optional[Any] = Decimal("30"),
    four_leg_cross_bps: Any = Decimal("25"),
    commission_bps: Any = Decimal("10"),
    haircut_drag_bps: Any = Decimal("15"),
    borrow_to_equity_ratio: Any = Decimal("0.25"),
    exercise_style: str = "EUROPEAN",
    long_venue: str = "hyperliquid",
    short_venue: str = "binance",
    financing_venue: str = "deribit",
    long_clock_hours: int = 1,
    short_clock_hours: int = 8,
    minutes_to_cex_settlement: Optional[int] = 120,
    base_notional_usd: Any = Decimal("10000"),
    o4_manipulation_veto: bool = False,
    o4_manipulation_score: Any = Decimal("0"),
    telemetry_ts_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    max_age_ms: int = 3_600_000,
    reduce_only: bool = False,
    order_intent: str = "ENTRY",
    live: bool = False,
) -> Dict[str, Any]:
    """Wave 33-D native infrastructure overlay for `basis_term_structure`.

    Enforces:
      - R1/R2 European box financing net carry spread strictly > 200 bp/yr + R3 borrow cap <= 50%
      - R2 box-stress over T-bill regime throttle (>=60/100/130 bp)
      - H5/H6 venue settlement-clock alignment (1h HL vs 4h/8h CEX)
      - O4 manipulation radar self-defence veto & Drift Protocol permanent hard-block
      - Unconditional risk-reduction immunity (`reduce_only`, `HALT`, `FLATTEN`)
    """
    if live is not False:
        raise PermissionError("PAPER_SHADOW_ONLY: basis_term_structure refuses live=True")
    if not isinstance(reduce_only, bool) or not isinstance(o4_manipulation_veto, bool):
        raise ValueError("reduce_only and o4_manipulation_veto must be bool")
    if isinstance(long_clock_hours, bool) or long_clock_hours not in VALID_FUNDING_INTERVALS:
        raise ValueError(f"long_clock_hours must be in {VALID_FUNDING_INTERVALS}, got {long_clock_hours!r}")
    if isinstance(short_clock_hours, bool) or short_clock_hours not in VALID_FUNDING_INTERVALS:
        raise ValueError(f"short_clock_hours must be in {VALID_FUNDING_INTERVALS}, got {short_clock_hours!r}")
    if minutes_to_cex_settlement is not None:
        if isinstance(minutes_to_cex_settlement, bool) or not isinstance(minutes_to_cex_settlement, int) or minutes_to_cex_settlement < 0:
            raise ValueError(f"minutes_to_cex_settlement must be non-negative int, got {minutes_to_cex_settlement!r}")

    gross_apr = _w33_dec(gross_carry_apr_bps, "gross_carry_apr_bps", allow_negative=True)
    box_apr = _w33_dec(box_financing_apr_bps, "box_financing_apr_bps", allow_negative=False)
    cross_bp = _w33_dec(four_leg_cross_bps, "four_leg_cross_bps", allow_negative=False)
    comm_bp = _w33_dec(commission_bps, "commission_bps", allow_negative=False)
    haircut_bp = _w33_dec(haircut_drag_bps, "haircut_drag_bps", allow_negative=False)
    borrow_ratio = _w33_dec(borrow_to_equity_ratio, "borrow_to_equity_ratio", allow_negative=False)
    notional = _w33_dec(base_notional_usd, "base_notional_usd", allow_negative=False)
    o4_score = _w33_dec(o4_manipulation_score, "o4_manipulation_score", allow_negative=False)
    if o4_score > _W33_D1:
        raise ValueError(f"o4_manipulation_score must be in [0, 1], got {o4_score!r}")
    box_stress = (
        None
        if box_spread_over_tbill_bp is None
        else _w33_dec(box_spread_over_tbill_bp, "box_spread_over_tbill_bp", allow_negative=True)
    )

    is_fresh, age_ms, clock_status = _w33_check_clock(telemetry_ts_ms, now_ms, max_age_ms)
    intent = str(order_intent or "ENTRY").strip().upper()
    risk_red = bool(reduce_only or intent in _W33_RISK_REDUCTION_INTENTS)
    style_norm = str(exercise_style or "").strip().upper()

    with localcontext(_W33_CTX):
        friction_bps = cross_bp + comm_bp + haircut_bp
        net_box_carry_bps = gross_apr - box_apr - friction_bps
        clock_ratio = Decimal(max(long_clock_hours, short_clock_hours)) / Decimal(min(long_clock_hours, short_clock_hours))

        if box_stress is None:
            stress_regime = "MISSING_BOX_STRESS_FAIL_CLOSED"
            stress_mult = Decimal("0.50")
        elif box_stress >= _W33_BOX_CRISIS_BP:
            stress_regime = "CRISIS"
            stress_mult = Decimal("0.25")
        elif box_stress >= _W33_BOX_STRESS_BP:
            stress_regime = "STRESS"
            stress_mult = Decimal("0.50")
        elif box_stress >= _W33_BOX_ELEVATED_BP:
            stress_regime = "ELEVATED"
            stress_mult = Decimal("0.75")
        else:
            stress_regime = "NORMAL"
            stress_mult = _W33_D1

    h6_mismatch = long_clock_hours != short_clock_hours
    h5_window_active = bool(minutes_to_cex_settlement is not None and minutes_to_cex_settlement <= _W33_H5_WINDOW_MIN)
    drift_blocked = any(_w33_is_drift_blocked(v) for v in (long_venue, short_venue, financing_venue))
    o4_triggered = bool(o4_manipulation_veto or o4_score >= _W33_O4_VETO_SCORE)

    raw_vetoes: List[str] = []
    if not is_fresh:
        raw_vetoes.append(clock_status)
    if drift_blocked:
        raw_vetoes.append("DRIFT_PROTOCOL_BLOCKED")
    if o4_triggered:
        raw_vetoes.append("O4_MANIPULATION_SELF_DEFENCE")
    if style_norm != "EUROPEAN":
        raw_vetoes.append("AMERICAN_OPTION_ASSIGNMENT_RISK")
    if borrow_ratio > _W33_R3_MAX_BORROW_TO_EQUITY:
        raw_vetoes.append("R3_BORROW_TO_EQUITY_CAP_EXCEEDED")
    if net_box_carry_bps <= _W33_R2_MIN_NET_SPREAD_BPS:
        raw_vetoes.append("R2_NET_SPREAD_AT_OR_BELOW_200BP_GATE")

    if risk_red:
        allowed = True
        eff_mult = _W33_D1
        veto_reasons: List[str] = []
        bypassed_vetoes = list(raw_vetoes)
        action = f"ALLOW_{intent}"
    else:
        allowed = len(raw_vetoes) == 0
        eff_mult = stress_mult if allowed else _W33_D0
        veto_reasons = list(raw_vetoes)
        bypassed_vetoes = []
        action = "ALLOW_BOX_CARRY_ENTRY" if allowed else "BLOCKED_ENTRY"

    with localcontext(_W33_CTX):
        eff_notional = notional * eff_mult

    return to_json_safe(
        {
            "strategy": "basis_term_structure",
            "wave33_infra_upgraded": WAVE33_INFRA_UPGRADED,
            "execution_mode": EXECUTION_MODE,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "order_intent": intent,
            "reduce_only": risk_red,
            "risk_reduction_bypass": risk_red,
            "allowed": allowed,
            "action": action,
            "exercise_style": style_norm,
            "long_venue": str(long_venue).strip().lower(),
            "short_venue": str(short_venue).strip().lower(),
            "financing_venue": str(financing_venue).strip().lower(),
            "gross_carry_apr_bps": _w33_dec_str(gross_apr, _W33_Q4),
            "box_financing_apr_bps": _w33_dec_str(box_apr, _W33_Q4),
            "friction_bps": _w33_dec_str(friction_bps, _W33_Q4),
            "net_box_carry_spread_bps": _w33_dec_str(net_box_carry_bps, _W33_Q4),
            "r2_min_net_spread_bps": _w33_dec_str(_W33_R2_MIN_NET_SPREAD_BPS, _W33_Q4),
            "r2_gate_passed": bool(net_box_carry_bps > _W33_R2_MIN_NET_SPREAD_BPS),
            "borrow_to_equity_ratio": _w33_dec_str(borrow_ratio, _W33_Q4),
            "box_stress_regime": stress_regime,
            "box_spread_over_tbill_bp": None if box_stress is None else _w33_dec_str(box_stress, _W33_Q4),
            "long_clock_hours": int(long_clock_hours),
            "short_clock_hours": int(short_clock_hours),
            "settlement_clock_ratio": _w33_dec_str(clock_ratio, _W33_Q4),
            "h5_settlement_window_active": h5_window_active,
            "h6_schedule_mismatch_active": h6_mismatch,
            "o4_veto_active": o4_triggered,
            "drift_blocked": drift_blocked,
            "effective_size_mult": _w33_dec_str(eff_mult, _W33_Q4),
            "base_notional_usd": _w33_dec_str(notional, _W33_Q4),
            "effective_notional_usd": _w33_dec_str(eff_notional, _W33_Q4),
            "telemetry_fresh": is_fresh,
            "telemetry_age_ms": age_ms,
            "clock_status": clock_status,
            "veto_reasons": veto_reasons,
            "bypassed_vetoes": bypassed_vetoes,
        }
    )
