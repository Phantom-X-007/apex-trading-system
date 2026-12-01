"""APEX Rate Desk (R1–R3): European Box-Spread USD Rate Map, Rate Arb & Sleeve Financing.

Pure, deterministic, offline, exact-`Decimal` research & shadow financing engine
implementing `docs/APEX_MASTER_STRATEGY.md` Section 10 (V7: R1–R3) and
`docs/pending/rate_desk_r1_r3.md`.

Hard invariants:
  - `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`. Zero network I/O,
    zero wall-clock reads (explicit `now_ms`), zero keys, zero order paths.
  - Exact `decimal.Decimal` arithmetic (50-digit context); raw Python `float`,
    `bool`, `NaN`, `sNaN`, `Inf`, `-Inf`, negative prices, crossed quotes, stale
    quotes, and future timestamps fail closed immediately.
  - European-style options ONLY (`exercise_style == "EUROPEAN"`). Any American
    or non-European option is rejected fail-closed (`AmericanOptionRejectedError`)
    because early-assignment risk invalidates fixed-rate box financing.
  - Linear USD/USDC cash-settled boxes ONLY (rejects inverse coin-settled options
    and physical delivery for USD rate extraction).
  - Executable 4-leg bid/ask crossing plus explicit per-leg fees (zero mid fills).
  - Risk reductions (auto-cut when `carry - box_rate < 2%/yr`, Box-Stress Regime
    Gate de-leveraging at `>= 100 bp` over T-bill) are never blocked.

CLI:
  python -m apex.rates.usd_rate_map --offline-sample [--out path.json]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import tempfile
from dataclasses import dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_EVEN, localcontext
from pathlib import Path
from typing import Any, Mapping, Sequence

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.usd_rate_map.v1"
WAVE33_DESK_FUSED: bool = True  # Wave 33-G opt-in cross-fusion (apply_wave33_desk_fusion); legacy paths unchanged

# --------------------------------------------------------------------------- constants
_CALC_CTX = Context(prec=50)
_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_HALF = Decimal("0.5")
_HUNDRED = Decimal("100")
_MAX_ABS = Decimal("1e18")
_MAX_NOW_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z

_Q4 = Decimal("0.0001")
_Q6 = Decimal("0.000001")
_Q2 = Decimal("0.01")

DAY_COUNT_ACT_365 = Decimal("365")
DEFAULT_MAX_QUOTE_AGE_MS: int = 3_600_000  # 1 hour

# R2 thresholds (docs/pending/rate_desk_r1_r3.md)
RATE_EDGE_MIN_PCT = Decimal("4.00")        # 4.00%/yr minimum net arb edge
BOX_STRESS_ELEVATED_BP = Decimal("60")     # 60 bp over T-bill -> 0.75x sleeve mult
BOX_STRESS_THRESHOLD_BP = Decimal("100")   # >= 100 bp over T-bill -> stress cut (0.50x)
BOX_STRESS_CRISIS_BP = Decimal("130")      # >= 130 bp (Oct 2008 level) -> crisis cut (0.25x, 0 borrow)
MIN_BOX_DTE_DAYS = Decimal("14")           # Minimum DTE (days) for box-spread stress evaluation
MAX_MEDIUM_TENOR_DTE_DAYS = Decimal("180") # Preferred liquid medium-tenor upper bound for stress gate

# R3 financing caps
MAX_BORROW_TO_EQUITY_RATIO = Decimal("0.50")        # Hard <= 50% borrowed / sleeve equity
AUTO_CUT_SPREAD_MIN_PCT = Decimal("2.00")           # Auto-cut borrow to 0 when carry - box < 2%/yr
MAX_OFFSHORE_DERIBIT_EQUITY_FRAC = Decimal("0.25")  # Counterparty cap on offshore Deribit
MIN_COLLATERAL_COVERAGE_RATIO = Decimal("1.50")     # Collateral / borrow >= 1.50x buffer

# Deribit options fee rule (apex/venue_profiles.py Audit V09): 3 bp of underlying, capped at 12.5% of premium
DERIBIT_OPTION_FEE_UNDERLYING_FRAC = Decimal("0.0003")
DERIBIT_OPTION_FEE_PREMIUM_CAP_FRAC = Decimal("0.125")

SUPPORTED_FUNDING_INTERVALS_H: tuple[int, ...] = (1, 4, 8)
ALLOWED_BOX_SETTLEMENT_CURRENCIES: frozenset[str] = frozenset({"USD", "USDC"})
VALID_RATE_CATEGORIES: frozenset[str] = frozenset({
    "TRADFI_BENCHMARK",
    "DEFI_LENDING",
    "YIELD_STABLE",
    "PERP_CARRY",
})
OFFSHORE_EXCHANGE_VENUES: frozenset[str] = frozenset({"deribit"})
DEFAULT_APEX_SLEEVES: tuple[str, ...] = ("carry", "trend", "fade", "session", "options")

_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,63}$")
_FORBIDDEN_KEY_TOKENS = frozenset({
    "apikey", "apisecret", "accesstoken", "authorization", "bearertoken",
    "clientsecret", "credential", "mnemonic", "passphrase", "password",
    "privatekey", "secret", "secretkey", "seedphrase", "signingkey",
    "walletkey", "customerorder", "customerid",
})


# --------------------------------------------------------------------------- exceptions
class RateDeskValidationError(ValueError):
    """Fail-closed validation error carrying a deterministic rejection code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class AmericanOptionRejectedError(RateDeskValidationError):
    """Raised unconditionally whenever a non-European option enters box-spread pricing."""

    def __init__(self, style: str, leg_name: str = "box") -> None:
        super().__init__(
            "AMERICAN_OPTION_ASSIGNMENT_RISK",
            f"{leg_name} exercise_style={style!r} rejected; European-style options ONLY.",
        )


# --------------------------------------------------------------------------- validation helpers
def _q4(val: Decimal) -> Decimal:
    return val.quantize(_Q4, rounding=ROUND_HALF_EVEN)


def _q6(val: Decimal) -> Decimal:
    return val.quantize(_Q6, rounding=ROUND_HALF_EVEN)


def _q2_down(val: Decimal) -> Decimal:
    return val.quantize(_Q2, rounding=ROUND_DOWN)


def _require_decimal(
    value: Any,
    *,
    name: str,
    allow_zero: bool = True,
    allow_negative: bool = False,
    max_abs: Decimal = _MAX_ABS,
) -> Decimal:
    """Strictly parse Decimal/int/str; fail closed on float, bool, NaN, Inf, or out-of-range."""
    if isinstance(value, bool):
        raise RateDeskValidationError("BOOL_NOT_ALLOWED", f"{name} cannot be bool")
    if isinstance(value, float):
        raise RateDeskValidationError("FLOAT_INPUT_FORBIDDEN", f"{name} must be Decimal/int/str, not float")
    if not isinstance(value, (Decimal, int, str)):
        raise RateDeskValidationError("INVALID_DECIMAL_TYPE", f"{name} has unsupported type {type(value).__name__}")
    try:
        d = Decimal(value) if not isinstance(value, Decimal) else value
    except (InvalidOperation, ValueError):
        raise RateDeskValidationError("INVALID_DECIMAL", f"{name} cannot be parsed as Decimal") from None
    if not d.is_finite():
        raise RateDeskValidationError("NON_FINITE_NUMBER", f"{name} must be finite (no NaN/Inf)")
    if abs(d) > max_abs:
        raise RateDeskValidationError("MAGNITUDE_EXCEEDED", f"{name} exceeds safety magnitude cap")
    if not allow_negative and d < _ZERO:
        raise RateDeskValidationError("NEGATIVE_VALUE", f"{name} must be non-negative")
    if not allow_zero and d == _ZERO:
        raise RateDeskValidationError("ZERO_NOT_ALLOWED", f"{name} must be non-zero")
    return d


def _require_int(value: Any, *, name: str, min_val: int = 0, max_val: int = _MAX_NOW_MS) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RateDeskValidationError("INVALID_INT", f"{name} must be int")
    if value < min_val or value > max_val:
        raise RateDeskValidationError("INT_OUT_OF_RANGE", f"{name}={value} outside [{min_val}, {max_val}]")
    return value


def _require_ident(value: Any, *, name: str) -> str:
    if not isinstance(value, str) or not _IDENT_RE.match(value):
        raise RateDeskValidationError("INVALID_IDENTIFIER", f"{name} must match {_IDENT_RE.pattern}")
    norm = re.sub(r"[^a-z0-9]", "", value.lower())
    for bad in _FORBIDDEN_KEY_TOKENS:
        if bad in norm:
            raise RateDeskValidationError("FORBIDDEN_KEY_TOKEN", f"{name} contains forbidden token")
    return value


def _validate_timestamp(ts_ms: Any, *, now_ms: int, max_age_ms: int, name: str = "ts_ms") -> int:
    ts = _require_int(ts_ms, name=name, min_val=1, max_val=_MAX_NOW_MS)
    if ts > now_ms:
        raise RateDeskValidationError("FUTURE_TIMESTAMP", f"{name}={ts} is after now_ms={now_ms}")
    if now_ms - ts > max_age_ms:
        raise RateDeskValidationError(
            "STALE_QUOTE",
            f"{name} age {now_ms - ts}ms exceeds max_age_ms={max_age_ms}ms",
        )
    return ts


def _require_european(exercise_style: Any, leg_name: str) -> str:
    if not isinstance(exercise_style, str):
        raise AmericanOptionRejectedError(str(exercise_style), leg_name)
    norm = exercise_style.strip().upper()
    if norm != "EUROPEAN":
        raise AmericanOptionRejectedError(norm or "<empty>", leg_name)
    return norm


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(obj)).hexdigest()


# --------------------------------------------------------------------------- data models
@dataclass(frozen=True)
class OptionLegQuote:
    """Single European option leg quote with executable bid and ask (no mid-only quotes)."""

    strike: Decimal | int | str
    option_type: str  # "CALL" or "PUT"
    bid: Decimal | int | str
    ask: Decimal | int | str
    exercise_style: str = "EUROPEAN"
    fee_per_unit: Decimal | int | str | None = None
    ts_ms: int = 0


@dataclass(frozen=True)
class BoxSpreadQuote:
    """4-leg European linear USD/USDC box spread quote (SPX or Deribit)."""

    quote_id: str
    venue: str
    underlying: str
    tenor_label: str
    dte_days: Decimal | int | str
    k1: Decimal | int | str
    k2: Decimal | int | str
    call_k1: OptionLegQuote
    put_k1: OptionLegQuote
    call_k2: OptionLegQuote
    put_k2: OptionLegQuote
    exercise_style: str = "EUROPEAN"
    settlement_type: str = "CASH"
    settlement_currency: str = "USD"
    is_linear: bool = True
    is_offshore: bool = False
    contract_multiplier: Decimal | int | str = Decimal("100")
    underlying_index_price: Decimal | int | str | None = None
    available_notional_usd: Decimal | int | str = Decimal("1000000")
    ts_ms: int = 0


@dataclass(frozen=True)
class BoxSpreadResult:
    """Exact implied USD rates and 4-leg execution cost breakdown for one European box."""

    quote_id: str
    venue: str
    underlying: str
    tenor_label: str
    dte_days: Decimal
    k1: Decimal
    k2: Decimal
    box_width: Decimal
    mid_price: Decimal
    buy_price_gross: Decimal
    sell_price_gross: Decimal
    four_leg_spread_cost: Decimal
    four_leg_fee_cost: Decimal
    total_four_leg_cost: Decimal
    lend_price_net: Decimal
    borrow_price_net: Decimal
    mid_apr_simple_pct: Decimal
    mid_apr_eff_pct: Decimal
    mid_apr_cont_pct: Decimal
    borrow_apr_simple_pct: Decimal
    borrow_apr_eff_pct: Decimal
    borrow_apr_cont_pct: Decimal
    lend_apr_simple_pct: Decimal
    lend_apr_eff_pct: Decimal
    lend_apr_cont_pct: Decimal
    borrow_cost_drag_apr_pct: Decimal
    lend_cost_drag_apr_pct: Decimal
    four_leg_cost_usd_per_contract: Decimal
    contract_multiplier: Decimal
    is_offshore: bool
    settlement_currency: str
    available_notional_usd: Decimal
    ts_ms: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "quote_id": self.quote_id,
            "venue": self.venue,
            "underlying": self.underlying,
            "tenor_label": self.tenor_label,
            "dte_days": str(self.dte_days),
            "k1": str(self.k1),
            "k2": str(self.k2),
            "box_width": str(self.box_width),
            "mid_price": str(self.mid_price),
            "buy_price_gross": str(self.buy_price_gross),
            "sell_price_gross": str(self.sell_price_gross),
            "four_leg_spread_cost": str(self.four_leg_spread_cost),
            "four_leg_fee_cost": str(self.four_leg_fee_cost),
            "total_four_leg_cost": str(self.total_four_leg_cost),
            "lend_price_net": str(self.lend_price_net),
            "borrow_price_net": str(self.borrow_price_net),
            "mid_apr_simple_pct": str(self.mid_apr_simple_pct),
            "mid_apr_eff_pct": str(self.mid_apr_eff_pct),
            "mid_apr_cont_pct": str(self.mid_apr_cont_pct),
            "borrow_apr_simple_pct": str(self.borrow_apr_simple_pct),
            "borrow_apr_eff_pct": str(self.borrow_apr_eff_pct),
            "borrow_apr_cont_pct": str(self.borrow_apr_cont_pct),
            "lend_apr_simple_pct": str(self.lend_apr_simple_pct),
            "lend_apr_eff_pct": str(self.lend_apr_eff_pct),
            "lend_apr_cont_pct": str(self.lend_apr_cont_pct),
            "borrow_cost_drag_apr_pct": str(self.borrow_cost_drag_apr_pct),
            "lend_cost_drag_apr_pct": str(self.lend_cost_drag_apr_pct),
            "four_leg_cost_usd_per_contract": str(self.four_leg_cost_usd_per_contract),
            "contract_multiplier": str(self.contract_multiplier),
            "is_offshore": self.is_offshore,
            "settlement_currency": self.settlement_currency,
            "available_notional_usd": str(self.available_notional_usd),
            "ts_ms": self.ts_ms,
        }


@dataclass(frozen=True)
class RateQuote:
    """Non-box USD rate quote: T-bills, SOFR, Aave/Morpho/Kamino, sUSDe, or perp carry/basis."""

    quote_id: str
    category: str
    venue: str
    instrument: str
    tenor_label: str = "overnight"
    lend_apr_pct: Decimal | int | str | None = None
    borrow_apr_pct: Decimal | int | str | None = None
    exec_cost_apr_pct: Decimal | int | str = Decimal("0")
    funding_rate_per_period: Decimal | int | str | None = None
    funding_interval_h: int | None = None
    spot_price: Decimal | int | str | None = None
    futures_price: Decimal | int | str | None = None
    futures_dte_days: Decimal | int | str | None = None
    utilization_pct: Decimal | int | str | None = None
    available_liquidity_usd: Decimal | int | str = Decimal("0")
    is_offshore: bool = False
    is_tbill_benchmark: bool = False
    paused: bool = False
    ts_ms: int = 0


@dataclass(frozen=True)
class BoxStressSignal:
    """R2 Box-Spread Stress Regime Gate output across all APEX sleeves."""

    regime: str  # NORMAL, ELEVATED, STRESS, CRISIS, UNKNOWN_FAIL_CLOSED
    box_over_tbill_bp: Decimal | None
    deribit_over_tbill_bp: Decimal | None
    sleeve_leverage_multiplier: Decimal
    allow_new_borrowing: bool
    lend_into_spike: bool
    per_sleeve_multipliers: dict[str, Decimal]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "regime": self.regime,
            "box_over_tbill_bp": str(self.box_over_tbill_bp) if self.box_over_tbill_bp is not None else None,
            "deribit_over_tbill_bp": (
                str(self.deribit_over_tbill_bp) if self.deribit_over_tbill_bp is not None else None
            ),
            "sleeve_leverage_multiplier": str(self.sleeve_leverage_multiplier),
            "allow_new_borrowing": self.allow_new_borrowing,
            "lend_into_spike": self.lend_into_spike,
            "per_sleeve_multipliers": {k: str(v) for k, v in sorted(self.per_sleeve_multipliers.items())},
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RateArbDecision:
    """R2 general rate arbitrage evaluation across cheapest borrow vs highest carry/lend."""

    action: str  # EXECUTE_RATE_ARB, HOLD_NO_EDGE, BLOCKED_BY_BOX_STRESS, NO_QUOTES
    borrow_quote_id: str | None
    borrow_venue: str | None
    carry_quote_id: str | None
    carry_venue: str | None
    gross_spread_pct: Decimal
    four_leg_or_borrow_cost_pct: Decimal
    carry_exec_cost_pct: Decimal
    net_edge_pct: Decimal
    rate_edge_min_pct: Decimal
    clears_min_edge: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "borrow_quote_id": self.borrow_quote_id,
            "borrow_venue": self.borrow_venue,
            "carry_quote_id": self.carry_quote_id,
            "carry_venue": self.carry_venue,
            "gross_spread_pct": str(self.gross_spread_pct),
            "four_leg_or_borrow_cost_pct": str(self.four_leg_or_borrow_cost_pct),
            "carry_exec_cost_pct": str(self.carry_exec_cost_pct),
            "net_edge_pct": str(self.net_edge_pct),
            "rate_edge_min_pct": str(self.rate_edge_min_pct),
            "clears_min_edge": self.clears_min_edge,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ThreeLegArbDecision:
    """R2 Deribit European linear USDC box vs Hyperliquid funding 3-leg arb (with auto-flip)."""

    action: str  # BORROW_BOX_FUND_HL_CARRY, FLIP_LEND_VIA_BOX, HOLD_FLAT, BLOCKED_BY_BOX_STRESS
    deribit_box_id: str
    deribit_borrow_apr_pct: Decimal
    deribit_lend_apr_pct: Decimal
    deribit_four_leg_cost_apr_pct: Decimal
    hl_funding_apr_pct: Decimal
    hl_exec_cost_apr_pct: Decimal
    hl_net_carry_apr_pct: Decimal
    arb_net_edge_pct: Decimal
    flip_lend_advantage_pct: Decimal
    rate_edge_min_pct: Decimal
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "deribit_box_id": self.deribit_box_id,
            "deribit_borrow_apr_pct": str(self.deribit_borrow_apr_pct),
            "deribit_lend_apr_pct": str(self.deribit_lend_apr_pct),
            "deribit_four_leg_cost_apr_pct": str(self.deribit_four_leg_cost_apr_pct),
            "hl_funding_apr_pct": str(self.hl_funding_apr_pct),
            "hl_exec_cost_apr_pct": str(self.hl_exec_cost_apr_pct),
            "hl_net_carry_apr_pct": str(self.hl_net_carry_apr_pct),
            "arb_net_edge_pct": str(self.arb_net_edge_pct),
            "flip_lend_advantage_pct": str(self.flip_lend_advantage_pct),
            "rate_edge_min_pct": str(self.rate_edge_min_pct),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SleeveFinancingRequest:
    """R3 financing request for one APEX strategy sleeve."""

    sleeve_id: str
    equity_usd: Decimal | int | str
    expected_carry_apr_pct: Decimal | int | str
    requested_borrow_usd: Decimal | int | str
    current_borrow_usd: Decimal | int | str = Decimal("0")
    is_proven: bool = False


@dataclass(frozen=True)
class SleeveFinancingAllocation:
    """R3 financing decision for one sleeve."""

    sleeve_id: str
    is_proven: bool
    equity_usd: Decimal
    expected_carry_apr_pct: Decimal
    box_borrow_apr_pct: Decimal
    carry_minus_box_pct: Decimal
    current_borrow_usd: Decimal
    target_borrow_usd: Decimal
    delta_borrow_usd: Decimal
    borrow_to_equity_ratio: Decimal
    status: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sleeve_id": self.sleeve_id,
            "is_proven": self.is_proven,
            "equity_usd": str(self.equity_usd),
            "expected_carry_apr_pct": str(self.expected_carry_apr_pct),
            "box_borrow_apr_pct": str(self.box_borrow_apr_pct),
            "carry_minus_box_pct": str(self.carry_minus_box_pct),
            "current_borrow_usd": str(self.current_borrow_usd),
            "target_borrow_usd": str(self.target_borrow_usd),
            "delta_borrow_usd": str(self.delta_borrow_usd),
            "borrow_to_equity_ratio": str(self.borrow_to_equity_ratio),
            "status": self.status,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class FinancingPlan:
    """R3 portfolio-level financing plan enforcing 50% cap, offshore cap, and <2% auto-cut."""

    allocations: tuple[SleeveFinancingAllocation, ...]
    total_proven_equity_usd: Decimal
    total_target_borrow_usd: Decimal
    offshore_borrow_usd: Decimal
    offshore_cap_usd: Decimal | None
    collateral_coverage_ratio: Decimal | None
    margin_buffer_breached: bool
    stress_regime: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "allocations": [a.to_dict() for a in self.allocations],
            "total_proven_equity_usd": str(self.total_proven_equity_usd),
            "total_target_borrow_usd": str(self.total_target_borrow_usd),
            "offshore_borrow_usd": str(self.offshore_borrow_usd),
            "offshore_cap_usd": str(self.offshore_cap_usd) if self.offshore_cap_usd is not None else None,
            "collateral_coverage_ratio": (
                str(self.collateral_coverage_ratio) if self.collateral_coverage_ratio is not None else None
            ),
            "margin_buffer_breached": self.margin_buffer_breached,
            "stress_regime": self.stress_regime,
        }


# --------------------------------------------------------------------------- core rate math
def annualize_funding_apr_pct(
    rate_per_period: Decimal | int | str,
    interval_h: int,
) -> Decimal:
    """Annualize a venue funding rate on its own settlement clock (GROUND_TRUTH.md §1.2).

    Formula: rate_per_period * (24 / interval_h) * 365 * 100 (percentage points/yr).
    """
    if isinstance(interval_h, bool) or not isinstance(interval_h, int) or interval_h not in SUPPORTED_FUNDING_INTERVALS_H:
        raise RateDeskValidationError(
            "INVALID_FUNDING_INTERVAL",
            f"funding_interval_h must be in {SUPPORTED_FUNDING_INTERVALS_H}, got {interval_h!r}",
        )
    rate = _require_decimal(rate_per_period, name="rate_per_period", allow_zero=True, allow_negative=True)
    with localcontext(_CALC_CTX):
        periods_per_year = (Decimal(24) / Decimal(interval_h)) * DAY_COUNT_ACT_365
        return _q4(rate * periods_per_year * _HUNDRED)


def annualize_basis_apr_pct(
    spot_price: Decimal | int | str,
    futures_price: Decimal | int | str,
    dte_days: Decimal | int | str,
    *,
    day_count: Decimal = DAY_COUNT_ACT_365,
) -> Decimal:
    """Annualize dated quarterly futures basis: ((F - S) / S) * (365 / DTE) * 100."""
    s = _require_decimal(spot_price, name="spot_price", allow_zero=False, allow_negative=False)
    f = _require_decimal(futures_price, name="futures_price", allow_zero=False, allow_negative=False)
    dte = _require_decimal(dte_days, name="dte_days", allow_zero=False, allow_negative=False)
    dc = _require_decimal(day_count, name="day_count", allow_zero=False, allow_negative=False)
    with localcontext(_CALC_CTX):
        return _q4(((f - s) / s) * (dc / dte) * _HUNDRED)


def _implied_rates_from_box_price(
    box_price: Decimal,
    box_width: Decimal,
    dte_days: Decimal,
    day_count: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return (simple_apr_pct, eff_apr_pct, cont_apr_pct) in exact Decimal."""
    if box_price <= _ZERO:
        raise RateDeskValidationError(
            "NON_POSITIVE_BOX_PRICE",
            f"Executable box price must be > 0, got {box_price}",
        )
    with localcontext(_CALC_CTX):
        ratio = box_width / box_price
        ann_factor = day_count / dte_days
        simple_pct = (ratio - _ONE) * ann_factor * _HUNDRED
        ln_ratio = ratio.ln()
        cont_rate = ln_ratio * ann_factor
        # Guard against absurd overflow in exp() from pathological tiny box_price
        if abs(cont_rate) > Decimal("50"):
            raise RateDeskValidationError(
                "IMPLAUSIBLE_IMPLIED_RATE",
                f"Continuously compounded implied rate {cont_rate} exceeds safety bound",
            )
        eff_pct = (cont_rate.exp() - _ONE) * _HUNDRED
        cont_pct = cont_rate * _HUNDRED
        return _q4(simple_pct), _q4(eff_pct), _q4(cont_pct)


def _validate_option_leg(
    leg: OptionLegQuote,
    *,
    expected_strike: Decimal,
    expected_type: str,
    leg_name: str,
    venue: str,
    underlying_index: Decimal | None,
    now_ms: int,
    max_age_ms: int,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Validate one option leg and return (bid, ask, mid, fee_per_unit)."""
    if not isinstance(leg, OptionLegQuote):
        raise RateDeskValidationError("INVALID_LEG", f"{leg_name} must be OptionLegQuote")
    _require_european(leg.exercise_style, leg_name)
    if not isinstance(leg.option_type, str) or leg.option_type.strip().upper() != expected_type:
        raise RateDeskValidationError(
            "OPTION_TYPE_MISMATCH",
            f"{leg_name} expected {expected_type}, got {leg.option_type!r}",
        )
    strike = _require_decimal(leg.strike, name=f"{leg_name}.strike", allow_zero=False, allow_negative=False)
    if strike != expected_strike:
        raise RateDeskValidationError(
            "STRIKE_MISMATCH",
            f"{leg_name}.strike={strike} != expected {expected_strike}",
        )
    bid = _require_decimal(leg.bid, name=f"{leg_name}.bid", allow_zero=True, allow_negative=False)
    ask = _require_decimal(leg.ask, name=f"{leg_name}.ask", allow_zero=False, allow_negative=False)
    if bid > ask:
        raise RateDeskValidationError("CROSSED_QUOTE", f"{leg_name} bid={bid} > ask={ask}")
    if leg.ts_ms:
        _validate_timestamp(leg.ts_ms, now_ms=now_ms, max_age_ms=max_age_ms, name=f"{leg_name}.ts_ms")
    with localcontext(_CALC_CTX):
        mid = (bid + ask) * _HALF
        if leg.fee_per_unit is not None:
            fee = _require_decimal(leg.fee_per_unit, name=f"{leg_name}.fee_per_unit", allow_zero=True, allow_negative=False)
        elif venue.lower() == "deribit" and underlying_index is not None:
            raw_fee = DERIBIT_OPTION_FEE_UNDERLYING_FRAC * underlying_index
            cap_fee = DERIBIT_OPTION_FEE_PREMIUM_CAP_FRAC * mid
            fee = min(raw_fee, cap_fee)
        else:
            fee = _ZERO
    return bid, ask, mid, fee


def price_european_box_spread(
    quote: BoxSpreadQuote,
    *,
    now_ms: int,
    max_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS,
    day_count: Decimal = DAY_COUNT_ACT_365,
) -> BoxSpreadResult:
    """Price a 4-leg European linear USD/USDC box spread strictly net of bid/ask and fees.

    Box price identity (K1 < K2):
      B_mid  = C_mid(K1) - P_mid(K1) - C_mid(K2) + P_mid(K2)
      B_buy  = C_ask(K1) - P_bid(K1) - C_bid(K2) + P_ask(K2)   (lending USD)
      B_sell = C_bid(K1) - P_ask(K1) - C_ask(K2) + P_bid(K2)   (borrowing USD)

    Rejects fail-closed on American/non-European exercise style, non-linear/non-USD
    settlement, invalid strikes, crossed quotes, stale/future timestamps, or floats.
    """
    if not isinstance(quote, BoxSpreadQuote):
        raise RateDeskValidationError("INVALID_BOX_QUOTE", "quote must be BoxSpreadQuote")
    now = _require_int(now_ms, name="now_ms", min_val=1)
    max_age = _require_int(max_age_ms, name="max_age_ms", min_val=0)
    qid = _require_ident(quote.quote_id, name="quote_id")
    venue = _require_ident(quote.venue, name="venue")
    underlying = _require_ident(quote.underlying, name="underlying")
    tenor = _require_ident(quote.tenor_label, name="tenor_label")

    # 1. Fail-closed European-only check (box-level AND every individual leg)
    _require_european(quote.exercise_style, f"{qid}.box")
    if not isinstance(quote.settlement_type, str) or quote.settlement_type.strip().upper() != "CASH":
        raise RateDeskValidationError(
            "NON_CASH_SETTLEMENT",
            f"{qid} settlement_type={quote.settlement_type!r} rejected; CASH settlement only",
        )
    if not isinstance(quote.is_linear, bool) or not quote.is_linear:
        raise RateDeskValidationError(
            "NON_LINEAR_OR_NON_USD_BOX",
            f"{qid} must be linear USD/USDC-settled (inverse coin-margined options rejected)",
        )
    if not isinstance(quote.settlement_currency, str):
        raise RateDeskValidationError("NON_LINEAR_OR_NON_USD_BOX", f"{qid} settlement_currency invalid")
    ccy = quote.settlement_currency.strip().upper()
    if ccy not in ALLOWED_BOX_SETTLEMENT_CURRENCIES:
        raise RateDeskValidationError(
            "NON_LINEAR_OR_NON_USD_BOX",
            f"{qid} settlement_currency={ccy!r} not in {sorted(ALLOWED_BOX_SETTLEMENT_CURRENCIES)}",
        )
    ts = _validate_timestamp(quote.ts_ms, now_ms=now, max_age_ms=max_age, name="quote.ts_ms")

    # 2. Numeric & strike ordering checks
    dte = _require_decimal(quote.dte_days, name="dte_days", allow_zero=False, allow_negative=False)
    dc = _require_decimal(day_count, name="day_count", allow_zero=False, allow_negative=False)
    k1 = _require_decimal(quote.k1, name="k1", allow_zero=False, allow_negative=False)
    k2 = _require_decimal(quote.k2, name="k2", allow_zero=False, allow_negative=False)
    if k1 >= k2:
        raise RateDeskValidationError("INVALID_STRIKE_ORDER", f"Require K1 < K2, got K1={k1}, K2={k2}")
    mult = _require_decimal(quote.contract_multiplier, name="contract_multiplier", allow_zero=False, allow_negative=False)
    avail_usd = _require_decimal(
        quote.available_notional_usd, name="available_notional_usd", allow_zero=True, allow_negative=False
    )
    idx_px = (
        _require_decimal(quote.underlying_index_price, name="underlying_index_price", allow_zero=False, allow_negative=False)
        if quote.underlying_index_price is not None
        else None
    )

    # 3. Validate all 4 option legs
    c1_b, c1_a, c1_m, c1_f = _validate_option_leg(
        quote.call_k1, expected_strike=k1, expected_type="CALL", leg_name="call_k1",
        venue=venue, underlying_index=idx_px, now_ms=now, max_age_ms=max_age,
    )
    p1_b, p1_a, p1_m, p1_f = _validate_option_leg(
        quote.put_k1, expected_strike=k1, expected_type="PUT", leg_name="put_k1",
        venue=venue, underlying_index=idx_px, now_ms=now, max_age_ms=max_age,
    )
    c2_b, c2_a, c2_m, c2_f = _validate_option_leg(
        quote.call_k2, expected_strike=k2, expected_type="CALL", leg_name="call_k2",
        venue=venue, underlying_index=idx_px, now_ms=now, max_age_ms=max_age,
    )
    p2_b, p2_a, p2_m, p2_f = _validate_option_leg(
        quote.put_k2, expected_strike=k2, expected_type="PUT", leg_name="put_k2",
        venue=venue, underlying_index=idx_px, now_ms=now, max_age_ms=max_age,
    )

    # 4. Exact 4-leg box prices & implied rates
    with localcontext(_CALC_CTX):
        box_width = k2 - k1
        mid_price = c1_m - p1_m - c2_m + p2_m
        buy_gross = c1_a - p1_b - c2_b + p2_a
        sell_gross = c1_b - p1_a - c2_a + p2_b
        spread_cost = buy_gross - mid_price
        fee_cost = c1_f + p1_f + c2_f + p2_f
        total_cost = spread_cost + fee_cost
        lend_net = buy_gross + fee_cost
        borrow_net = sell_gross - fee_cost
        cost_usd = total_cost * mult

    mid_s, mid_e, mid_c = _implied_rates_from_box_price(mid_price, box_width, dte, dc)
    bor_s, bor_e, bor_c = _implied_rates_from_box_price(borrow_net, box_width, dte, dc)
    lnd_s, lnd_e, lnd_c = _implied_rates_from_box_price(lend_net, box_width, dte, dc)

    with localcontext(_CALC_CTX):
        borrow_drag = _q4(bor_s - mid_s)
        lend_drag = _q4(mid_s - lnd_s)

    is_offshore = bool(quote.is_offshore) or (venue.lower() in OFFSHORE_EXCHANGE_VENUES)

    return BoxSpreadResult(
        quote_id=qid,
        venue=venue,
        underlying=underlying,
        tenor_label=tenor,
        dte_days=dte,
        k1=k1,
        k2=k2,
        box_width=_q6(box_width),
        mid_price=_q6(mid_price),
        buy_price_gross=_q6(buy_gross),
        sell_price_gross=_q6(sell_gross),
        four_leg_spread_cost=_q6(spread_cost),
        four_leg_fee_cost=_q6(fee_cost),
        total_four_leg_cost=_q6(total_cost),
        lend_price_net=_q6(lend_net),
        borrow_price_net=_q6(borrow_net),
        mid_apr_simple_pct=mid_s,
        mid_apr_eff_pct=mid_e,
        mid_apr_cont_pct=mid_c,
        borrow_apr_simple_pct=bor_s,
        borrow_apr_eff_pct=bor_e,
        borrow_apr_cont_pct=bor_c,
        lend_apr_simple_pct=lnd_s,
        lend_apr_eff_pct=lnd_e,
        lend_apr_cont_pct=lnd_c,
        borrow_cost_drag_apr_pct=borrow_drag,
        lend_cost_drag_apr_pct=lend_drag,
        four_leg_cost_usd_per_contract=_q4(cost_usd),
        contract_multiplier=mult,
        is_offshore=is_offshore,
        settlement_currency=ccy,
        available_notional_usd=_q2_down(avail_usd),
        ts_ms=ts,
    )


# --------------------------------------------------------------------------- R1 USD Rate Map
def _normalize_rate_quote(
    q: RateQuote,
    *,
    now_ms: int,
    max_age_ms: int,
) -> dict[str, Any]:
    """Validate and normalize one non-box rate quote into unified USD Rate Map row."""
    if not isinstance(q, RateQuote):
        raise RateDeskValidationError("INVALID_RATE_QUOTE", "entry must be RateQuote")
    qid = _require_ident(q.quote_id, name="quote_id")
    venue = _require_ident(q.venue, name="venue")
    instrument = _require_ident(q.instrument, name="instrument")
    tenor = _require_ident(q.tenor_label, name="tenor_label")
    if q.category not in VALID_RATE_CATEGORIES:
        raise RateDeskValidationError("INVALID_CATEGORY", f"category={q.category!r} not in {sorted(VALID_RATE_CATEGORIES)}")
    if q.paused:
        raise RateDeskValidationError("VENUE_PAUSED", f"{qid} is paused")
    ts = _validate_timestamp(q.ts_ms, now_ms=now_ms, max_age_ms=max_age_ms, name="rate_quote.ts_ms")
    exec_cost = _require_decimal(q.exec_cost_apr_pct, name="exec_cost_apr_pct", allow_zero=True, allow_negative=False)
    avail = _require_decimal(q.available_liquidity_usd, name="available_liquidity_usd", allow_zero=True, allow_negative=False)
    util = (
        _require_decimal(q.utilization_pct, name="utilization_pct", allow_zero=True, allow_negative=False)
        if q.utilization_pct is not None
        else None
    )
    if util is not None and util > _HUNDRED:
        raise RateDeskValidationError("INVALID_UTILIZATION", f"utilization_pct={util} > 100")

    gross_lend: Decimal | None = None
    gross_borrow: Decimal | None = None

    if q.funding_rate_per_period is not None:
        if q.funding_interval_h is None:
            raise RateDeskValidationError("MISSING_FUNDING_INTERVAL", f"{qid} requires funding_interval_h")
        gross_lend = annualize_funding_apr_pct(q.funding_rate_per_period, q.funding_interval_h)
    elif q.spot_price is not None or q.futures_price is not None:
        if q.spot_price is None or q.futures_price is None or q.futures_dte_days is None:
            raise RateDeskValidationError("INCOMPLETE_BASIS_QUOTE", f"{qid} needs spot_price, futures_price, futures_dte_days")
        gross_lend = annualize_basis_apr_pct(q.spot_price, q.futures_price, q.futures_dte_days)
    elif q.lend_apr_pct is not None:
        gross_lend = _q4(_require_decimal(q.lend_apr_pct, name="lend_apr_pct", allow_zero=True, allow_negative=True))

    if q.borrow_apr_pct is not None:
        gross_borrow = _q4(_require_decimal(q.borrow_apr_pct, name="borrow_apr_pct", allow_zero=True, allow_negative=False))

    if gross_lend is None and gross_borrow is None:
        raise RateDeskValidationError("EMPTY_RATE_QUOTE", f"{qid} has neither lend/carry nor borrow rate")

    with localcontext(_CALC_CTX):
        eff_lend = _q4(gross_lend - exec_cost) if gross_lend is not None else None
        eff_borrow = _q4(gross_borrow + exec_cost) if gross_borrow is not None else None

    return {
        "quote_id": qid,
        "category": q.category,
        "venue": venue,
        "instrument": instrument,
        "tenor_label": tenor,
        "gross_lend_carry_apr_pct": str(gross_lend) if gross_lend is not None else None,
        "effective_lend_carry_apr_pct": str(eff_lend) if eff_lend is not None else None,
        "gross_borrow_apr_pct": str(gross_borrow) if gross_borrow is not None else None,
        "effective_borrow_apr_pct": str(eff_borrow) if eff_borrow is not None else None,
        "cost_drag_apr_pct": str(_q4(exec_cost)),
        "utilization_pct": str(_q4(util)) if util is not None else None,
        "available_liquidity_usd": str(_q2_down(avail)),
        "is_offshore": bool(q.is_offshore) or (venue.lower() in OFFSHORE_EXCHANGE_VENUES),
        "is_tbill_benchmark": bool(q.is_tbill_benchmark),
        "ts_ms": ts,
    }


def evaluate_box_stress_gate(
    *,
    box_mid_apr_pct: Decimal | int | str | None,
    tbill_apr_pct: Decimal | int | str | None,
    deribit_box_mid_apr_pct: Decimal | int | str | None = None,
    elevated_bp: Decimal = BOX_STRESS_ELEVATED_BP,
    stress_bp: Decimal = BOX_STRESS_THRESHOLD_BP,
    crisis_bp: Decimal = BOX_STRESS_CRISIS_BP,
    active_sleeves: Sequence[str] = DEFAULT_APEX_SLEEVES,
) -> BoxStressSignal:
    """R2 Box-Spread Stress Regime Gate.

    When box spread over T-bill spikes >= 100 bp (NY Fed Oct-2008 stress was ~130 bp),
    outputs a cross-APEX leverage-cut directive and signals lending idle cash into the spike.
    Fails closed conservatively if either box rate or T-bill benchmark is missing/invalid.
    """
    sleeves = tuple(_require_ident(s, name="sleeve") for s in active_sleeves)
    elev = _require_decimal(elevated_bp, name="elevated_bp", allow_zero=False, allow_negative=False)
    st_bp = _require_decimal(stress_bp, name="stress_bp", allow_zero=False, allow_negative=False)
    cr_bp = _require_decimal(crisis_bp, name="crisis_bp", allow_zero=False, allow_negative=False)
    if not (elev < st_bp < cr_bp):
        raise RateDeskValidationError("INVALID_STRESS_THRESHOLDS", "Require elevated_bp < stress_bp < crisis_bp")

    if box_mid_apr_pct is None or tbill_apr_pct is None:
        mult = Decimal("0.50")
        return BoxStressSignal(
            regime="UNKNOWN_FAIL_CLOSED",
            box_over_tbill_bp=None,
            deribit_over_tbill_bp=None,
            sleeve_leverage_multiplier=mult,
            allow_new_borrowing=False,
            lend_into_spike=False,
            per_sleeve_multipliers={s: mult for s in sleeves},
            reason="Missing box or T-bill benchmark; fail-closed borrowing lock & 0.50x sleeve cap.",
        )

    box_r = _require_decimal(box_mid_apr_pct, name="box_mid_apr_pct", allow_zero=True, allow_negative=True)
    tbill_r = _require_decimal(tbill_apr_pct, name="tbill_apr_pct", allow_zero=True, allow_negative=True)
    deribit_spread_bp: Decimal | None = None
    with localcontext(_CALC_CTX):
        spread_bp = _q4((box_r - tbill_r) * _HUNDRED)
        if deribit_box_mid_apr_pct is not None:
            der_r = _require_decimal(deribit_box_mid_apr_pct, name="deribit_box_mid_apr_pct", allow_zero=True, allow_negative=True)
            deribit_spread_bp = _q4((der_r - tbill_r) * _HUNDRED)

    if spread_bp >= cr_bp:
        regime = "CRISIS"
        mult = Decimal("0.25")
        allow_borrow = False
        lend_spike = True
        reason = f"Box spread {spread_bp} bp >= {cr_bp} bp crisis threshold: cut all borrow to 0, cut sleeves to 0.25x, lend into spike."
    elif spread_bp >= st_bp:
        regime = "STRESS"
        mult = Decimal("0.50")
        allow_borrow = False
        lend_spike = True
        reason = f"Box spread {spread_bp} bp >= {st_bp} bp stress threshold: block new borrow, cut APEX sleeves to 0.50x, lend into spike."
    elif spread_bp >= elev:
        regime = "ELEVATED"
        mult = Decimal("0.75")
        allow_borrow = True
        lend_spike = False
        reason = f"Box spread {spread_bp} bp >= {elev} bp elevated band: trim APEX sleeves to 0.75x."
    else:
        regime = "NORMAL"
        mult = Decimal("1.00")
        allow_borrow = True
        lend_spike = False
        reason = f"Box spread {spread_bp} bp within normal funding band (< {elev} bp)."

    return BoxStressSignal(
        regime=regime,
        box_over_tbill_bp=spread_bp,
        deribit_over_tbill_bp=deribit_spread_bp,
        sleeve_leverage_multiplier=mult,
        allow_new_borrowing=allow_borrow,
        lend_into_spike=lend_spike,
        per_sleeve_multipliers={s: mult for s in sleeves},
        reason=reason,
    )


def build_usd_rate_map(
    *,
    now_ms: int,
    box_quotes: Sequence[BoxSpreadQuote],
    rate_quotes: Sequence[RateQuote],
    max_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS,
    active_sleeves: Sequence[str] = DEFAULT_APEX_SLEEVES,
) -> dict[str, Any]:
    """R1 Unified USD Rate Map: SPX/Deribit European boxes + T-bills/SOFR + DeFi + Perp carry.

    Returns canonical JSON-safe dict with `schema = "apex.usd_rate_map.v1"` and
    deterministic `snapshot_sha256`. Invalid/American/stale inputs are explicitly
    recorded under `rejected_inputs` (never silently dropped).
    """
    now = _require_int(now_ms, name="now_ms", min_val=1)
    max_age = _require_int(max_age_ms, name="max_age_ms", min_val=0)

    valid_boxes: list[BoxSpreadResult] = []
    rejected: list[dict[str, str]] = []
    borrow_rows: list[dict[str, Any]] = []
    lend_rows: list[dict[str, Any]] = []
    rate_rows: list[dict[str, Any]] = []

    tbill_by_tenor: dict[str, Decimal] = {}
    all_tbills: list[Decimal] = []

    # 1. Price box spreads (strictly fail-closed per quote)
    for idx, bq in enumerate(box_quotes):
        qid_hint = getattr(bq, "quote_id", f"box_{idx}")
        try:
            res = price_european_box_spread(bq, now_ms=now, max_age_ms=max_age)
        except RateDeskValidationError as exc:
            rejected.append({"quote_id": str(qid_hint), "source": "box_spread", "code": exc.code, "reason": exc.message})
            continue
        valid_boxes.append(res)
        cat = "DERIBIT_BOX" if res.venue.lower() == "deribit" else "SPX_BOX"
        borrow_rows.append({
            "quote_id": res.quote_id,
            "category": cat,
            "venue": res.venue,
            "instrument": f"{res.underlying}_BOX_{res.tenor_label}",
            "tenor_label": res.tenor_label,
            "mid_apr_pct": str(res.mid_apr_simple_pct),
            "effective_borrow_apr_pct": str(res.borrow_apr_simple_pct),
            "cost_drag_apr_pct": str(res.borrow_cost_drag_apr_pct),
            "is_offshore": res.is_offshore,
            "available_liquidity_usd": str(res.available_notional_usd),
            "ts_ms": res.ts_ms,
        })
        lend_rows.append({
            "quote_id": res.quote_id,
            "category": cat,
            "venue": res.venue,
            "instrument": f"{res.underlying}_BOX_{res.tenor_label}",
            "tenor_label": res.tenor_label,
            "gross_lend_carry_apr_pct": str(res.mid_apr_simple_pct),
            "effective_lend_carry_apr_pct": str(res.lend_apr_simple_pct),
            "cost_drag_apr_pct": str(res.lend_cost_drag_apr_pct),
            "is_offshore": res.is_offshore,
            "available_liquidity_usd": str(res.available_notional_usd),
            "ts_ms": res.ts_ms,
        })

    # 2. Normalize T-bills, SOFR, DeFi lending, sUSDe, and perp carry/basis
    for idx, rq in enumerate(rate_quotes):
        qid_hint = getattr(rq, "quote_id", f"rate_{idx}")
        try:
            row = _normalize_rate_quote(rq, now_ms=now, max_age_ms=max_age)
        except RateDeskValidationError as exc:
            rejected.append({"quote_id": str(qid_hint), "source": "rate_quote", "code": exc.code, "reason": exc.message})
            continue
        rate_rows.append(row)
        if row["is_tbill_benchmark"] and row["effective_lend_carry_apr_pct"] is not None:
            t_rate = Decimal(row["effective_lend_carry_apr_pct"])
            tbill_by_tenor[row["tenor_label"]] = t_rate
            all_tbills.append(t_rate)
        if row["effective_borrow_apr_pct"] is not None:
            borrow_rows.append({
                "quote_id": row["quote_id"],
                "category": row["category"],
                "venue": row["venue"],
                "instrument": row["instrument"],
                "tenor_label": row["tenor_label"],
                "mid_apr_pct": row["gross_borrow_apr_pct"],
                "effective_borrow_apr_pct": row["effective_borrow_apr_pct"],
                "cost_drag_apr_pct": row["cost_drag_apr_pct"],
                "is_offshore": row["is_offshore"],
                "available_liquidity_usd": row["available_liquidity_usd"],
                "ts_ms": row["ts_ms"],
            })
        if row["effective_lend_carry_apr_pct"] is not None:
            lend_rows.append({
                "quote_id": row["quote_id"],
                "category": row["category"],
                "venue": row["venue"],
                "instrument": row["instrument"],
                "tenor_label": row["tenor_label"],
                "gross_lend_carry_apr_pct": row["gross_lend_carry_apr_pct"],
                "effective_lend_carry_apr_pct": row["effective_lend_carry_apr_pct"],
                "cost_drag_apr_pct": row["cost_drag_apr_pct"],
                "is_offshore": row["is_offshore"],
                "available_liquidity_usd": row["available_liquidity_usd"],
                "ts_ms": row["ts_ms"],
            })

    # 3. Deterministic sorting: cheapest borrow ascending, highest carry/lend descending
    borrow_rows.sort(key=lambda r: (Decimal(r["effective_borrow_apr_pct"]), r["quote_id"]))
    lend_rows.sort(key=lambda r: (-Decimal(r["effective_lend_carry_apr_pct"]), r["quote_id"]))
    valid_boxes.sort(key=lambda b: b.quote_id)
    rate_rows.sort(key=lambda r: r["quote_id"])
    rejected.sort(key=lambda r: (r["quote_id"], r["code"]))

    # 4. Box-over-T-bill spreads & R2 stress gate
    default_tbill: Decimal | None = tbill_by_tenor.get("3m") or (all_tbills[0] if all_tbills else None)
    box_vs_tbill: dict[str, str] = {}
    eligible_spx_boxes: list[BoxSpreadResult] = []
    eligible_deribit_boxes: list[BoxSpreadResult] = []

    for b in valid_boxes:
        bench = tbill_by_tenor.get(b.tenor_label, default_tbill)
        if bench is not None:
            with localcontext(_CALC_CTX):
                sp_bp = _q4((b.mid_apr_simple_pct - bench) * _HUNDRED)
            box_vs_tbill[b.quote_id] = str(sp_bp)
            if b.dte_days >= MIN_BOX_DTE_DAYS:
                if b.venue.lower() == "deribit":
                    eligible_deribit_boxes.append(b)
                else:
                    eligible_spx_boxes.append(b)
        elif b.venue.lower() == "deribit" and b.dte_days >= MIN_BOX_DTE_DAYS:
            eligible_deribit_boxes.append(b)

    # Prefer liquid medium-tenor (>= 14d, <= 180d when available) boxes for stress evaluation so
    # sub-day/weekly expiry bid-ask noise cannot trigger false BOX_STRESS_CRISIS / DEFCON_1.
    def _prefer_medium_tenor(cands: list[BoxSpreadResult]) -> list[BoxSpreadResult]:
        med = [b for b in cands if b.dte_days <= MAX_MEDIUM_TENOR_DTE_DAYS]
        return med if med else cands

    stress_spx_pool = _prefer_medium_tenor(eligible_spx_boxes)
    stress_deribit_pool = _prefer_medium_tenor(eligible_deribit_boxes)

    # Worst (highest stress) eligible SPX box spread drives the cross-APEX stress gate (conservative)
    stress_box_apr: Decimal | None = None
    stress_tbill_apr: Decimal | None = default_tbill
    if stress_spx_pool:
        worst_box = max(
            stress_spx_pool,
            key=lambda b: Decimal(box_vs_tbill.get(b.quote_id, "-999999")),
        )
        stress_box_apr = worst_box.mid_apr_simple_pct
        stress_tbill_apr = tbill_by_tenor.get(worst_box.tenor_label, default_tbill)
    elif stress_deribit_pool and default_tbill is not None:
        stress_box_apr = max(b.mid_apr_simple_pct for b in stress_deribit_pool)

    stress_gate = evaluate_box_stress_gate(
        box_mid_apr_pct=stress_box_apr,
        tbill_apr_pct=stress_tbill_apr,
        deribit_box_mid_apr_pct=max(b.mid_apr_simple_pct for b in stress_deribit_pool) if stress_deribit_pool else None,
        active_sleeves=active_sleeves,
    )

    cheapest_borrow = borrow_rows[0] if borrow_rows else None
    highest_carry = lend_rows[0] if lend_rows else None
    headline_net_spread: str | None = None
    if cheapest_borrow is not None and highest_carry is not None:
        with localcontext(_CALC_CTX):
            headline_net_spread = str(
                _q4(Decimal(highest_carry["effective_lend_carry_apr_pct"]) - Decimal(cheapest_borrow["effective_borrow_apr_pct"]))
            )

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "as_of_ms": now,
        "max_quote_age_ms": max_age,
        "summary": {
            "valid_box_count": len(valid_boxes),
            "valid_rate_count": len(rate_rows),
            "rejected_count": len(rejected),
            "cheapest_borrow": cheapest_borrow,
            "highest_carry_or_lend": highest_carry,
            "headline_net_spread_pct": headline_net_spread,
        },
        "box_spreads": [b.to_dict() for b in valid_boxes],
        "rate_quotes": rate_rows,
        "borrow_ladder": borrow_rows,
        "lend_carry_ladder": lend_rows,
        "box_vs_tbill_spread_bp": box_vs_tbill,
        "stress_gate": stress_gate.to_dict(),
        "rejected_inputs": rejected,
    }
    digest = _sha256_canonical(payload)
    payload["snapshot_sha256"] = digest
    payload["content_sha256"] = digest
    return payload


def verify_usd_rate_map_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Verify tamper-evident SHA-256 digest of a USD Rate Map snapshot using hmac.compare_digest."""
    if not isinstance(snapshot, Mapping):
        return False
    stored = snapshot.get("snapshot_sha256")
    if not isinstance(stored, str) or len(stored) != 64:
        return False
    content = snapshot.get("content_sha256")
    if content is not None and (not isinstance(content, str) or len(content) != 64):
        return False
    body = {k: v for k, v in snapshot.items() if k not in {"snapshot_sha256", "content_sha256"}}
    expected = _sha256_canonical(body)
    if not hmac.compare_digest(stored, expected):
        return False
    if content is not None and not hmac.compare_digest(content, expected):
        return False
    return True


def build_rate_desk_full_sealed_snapshot(
    *,
    now_ms: int = 1_764_412_800_000,
    rate_map: Mapping[str, Any] | None = None,
    sleeve_requests: Sequence[SleeveFinancingRequest] | None = None,
    rate_edge_min_pct: Decimal | int | str = RATE_EDGE_MIN_PCT,
    extra_carry_exec_cost_pct: Decimal | int | str = Decimal("0"),
    hl_funding_rate_1h: Decimal | int | str = Decimal("0.000020"),
    deribit_box: BoxSpreadResult | None = None,
) -> dict[str, Any]:
    """Build a unified R1–R3 Rate Desk sealed snapshot with canonical content_sha256 & snapshot_sha256."""
    rm = dict(build_offline_sample_snapshot(now_ms=now_ms) if rate_map is None else rate_map)
    if not verify_usd_rate_map_snapshot(rm):
        raise RateDeskValidationError("INVALID_RATE_MAP_SNAPSHOT", "rate_map failed snapshot SHA-256 verification")
    arb = evaluate_rate_arbitrage(
        rate_map=rm,
        rate_edge_min_pct=rate_edge_min_pct,
        extra_carry_exec_cost_pct=extra_carry_exec_cost_pct,
    )
    three_leg: dict[str, Any] | None = None
    if deribit_box is not None:
        three_leg = evaluate_deribit_box_vs_hl_funding(
            deribit_box=deribit_box,
            hl_funding_rate_1h=hl_funding_rate_1h,
        ).to_dict()
    else:
        deribit_boxes = [b for b in rm.get("box_spreads", ()) if b.get("venue") == "deribit"]
        if deribit_boxes:
            b = deribit_boxes[0]
            hl_apr = annualize_funding_apr_pct(hl_funding_rate_1h, interval_h=1)
            box_borrow = Decimal(str(b["borrow_apr_simple_pct"]))
            box_lend = Decimal(str(b["lend_apr_simple_pct"]))
            hl_net = _q4(hl_apr - Decimal("0.50"))
            arb_net = _q4(hl_net - box_borrow)
            three_leg = {
                "box_quote_id": b["quote_id"],
                "deribit_box_borrow_apr_pct": str(box_borrow),
                "deribit_box_lend_apr_pct": str(box_lend),
                "hl_funding_apr_pct": str(hl_apr),
                "hl_net_carry_apr_pct": str(hl_net),
                "arb_net_edge_pct": str(arb_net),
                "action": (
                    "FLIP_LEND_VIA_BOX"
                    if box_lend > hl_net and box_lend > _ZERO
                    else ("OPEN_3LEG_ARB" if arb_net >= Decimal(str(rate_edge_min_pct)) else "HOLD_FLAT")
                ),
            }

    borrow_ladder = rm.get("borrow_ladder") or ()
    cheapest_borrow_apr = (
        Decimal(str(borrow_ladder[0]["effective_borrow_apr_pct"]))
        if borrow_ladder
        else Decimal("5.00")
    )
    reqs = list(sleeve_requests) if sleeve_requests is not None else [
        SleeveFinancingRequest(
            sleeve_id="carry_sameday",
            equity_usd=Decimal("100000"),
            expected_carry_apr_pct=Decimal("14.50"),
            requested_borrow_usd=Decimal("50000"),
            is_proven=True,
        ),
    ]
    financing = allocate_sleeve_financing(
        sleeves=reqs,
        box_borrow_apr_pct=cheapest_borrow_apr,
        total_collateral_usd=Decimal("100000"),
    )

    out: dict[str, Any] = {
        "schema": "apex.rate_desk_r1_r3.v1",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "as_of_ms": rm["as_of_ms"],
        "r1_usd_rate_map": rm,
        "r2_rate_arbitrage": arb.to_dict(),
        "r2_deribit_box_vs_hl_funding": three_leg,
        "r3_sleeve_financing": financing.to_dict(),
    }
    digest = _sha256_canonical(out)
    out["snapshot_sha256"] = digest
    out["content_sha256"] = digest
    return out


# --------------------------------------------------------------------------- R2 Rate Arbitrage
def evaluate_rate_arbitrage(
    *,
    rate_map: Mapping[str, Any],
    rate_edge_min_pct: Decimal | int | str = RATE_EDGE_MIN_PCT,
    extra_carry_exec_cost_pct: Decimal | int | str = Decimal("0"),
) -> RateArbDecision:
    """R2 Rate Arbitrage evaluator.

    Checks whether `(best_carry_or_lend - cheapest_borrow) > costs + RATE_EDGE_MIN (4%/yr)`
    and respects the R2 Box-Spread Stress Regime Gate.
    """
    min_edge = _require_decimal(rate_edge_min_pct, name="rate_edge_min_pct", allow_zero=False, allow_negative=False)
    extra_cost = _require_decimal(extra_carry_exec_cost_pct, name="extra_carry_exec_cost_pct", allow_zero=True, allow_negative=False)

    borrow_ladder = rate_map.get("borrow_ladder") or []
    lend_ladder = rate_map.get("lend_carry_ladder") or []
    stress = rate_map.get("stress_gate") or {}

    if not borrow_ladder or not lend_ladder:
        return RateArbDecision(
            action="NO_QUOTES",
            borrow_quote_id=None,
            borrow_venue=None,
            carry_quote_id=None,
            carry_venue=None,
            gross_spread_pct=_ZERO,
            four_leg_or_borrow_cost_pct=_ZERO,
            carry_exec_cost_pct=extra_cost,
            net_edge_pct=_ZERO,
            rate_edge_min_pct=_q4(min_edge),
            clears_min_edge=False,
            reason="Insufficient valid borrow or carry/lend quotes in USD rate map.",
        )

    cheapest = borrow_ladder[0]
    best = lend_ladder[0]

    with localcontext(_CALC_CTX):
        bor_mid = Decimal(cheapest["mid_apr_pct"])
        bor_cost = Decimal(cheapest["cost_drag_apr_pct"])
        bor_eff = Decimal(cheapest["effective_borrow_apr_pct"])

        car_gross = Decimal(best["gross_lend_carry_apr_pct"])
        car_cost = Decimal(best["cost_drag_apr_pct"]) + extra_cost
        car_eff = Decimal(best["effective_lend_carry_apr_pct"]) - extra_cost

        gross_spread = _q4(car_gross - bor_mid)
        net_edge = _q4(car_eff - bor_eff)

    clears = net_edge > min_edge
    allow_borrow = bool(stress.get("allow_new_borrowing", False))

    if not allow_borrow:
        action = "BLOCKED_BY_BOX_STRESS"
        reason = f"Box-stress regime {stress.get('regime', 'UNKNOWN')} blocks new rate-arb borrowing (net_edge={net_edge}%/yr)."
    elif clears:
        action = "EXECUTE_RATE_ARB"
        reason = (
            f"Net edge {net_edge}%/yr clears RATE_EDGE_MIN {min_edge}%/yr: borrow {cheapest['quote_id']} "
            f"({bor_eff}%/yr net) -> deploy {best['quote_id']} ({car_eff}%/yr net)."
        )
    else:
        action = "HOLD_NO_EDGE"
        reason = f"Net edge {net_edge}%/yr <= RATE_EDGE_MIN {min_edge}%/yr after 4-leg/execution costs."

    return RateArbDecision(
        action=action,
        borrow_quote_id=str(cheapest["quote_id"]),
        borrow_venue=str(cheapest["venue"]),
        carry_quote_id=str(best["quote_id"]),
        carry_venue=str(best["venue"]),
        gross_spread_pct=gross_spread,
        four_leg_or_borrow_cost_pct=_q4(bor_cost),
        carry_exec_cost_pct=_q4(car_cost),
        net_edge_pct=net_edge,
        rate_edge_min_pct=_q4(min_edge),
        clears_min_edge=clears,
        reason=reason,
    )


def evaluate_deribit_box_vs_hl_funding(
    *,
    deribit_box: BoxSpreadResult,
    hl_funding_rate_1h: Decimal | int | str,
    hl_exec_cost_apr_pct: Decimal | int | str = Decimal("0.50"),
    stress_gate: BoxStressSignal | None = None,
    rate_edge_min_pct: Decimal | int | str = RATE_EDGE_MIN_PCT,
) -> ThreeLegArbDecision:
    """R2 Deribit linear USDC European box vs Hyperliquid hourly funding 3-leg arb.

    Rules (Section 10 R2):
      - Borrow via Deribit box -> fund delta-neutral HL funding carry when
        `hl_net_carry - deribit_box.borrow_apr_simple_pct > RATE_EDGE_MIN (4%/yr)`
        and stress gate permits borrowing.
      - Auto-flip to LENDING via the Deribit box (`FLIP_LEND_VIA_BOX`) when
        `deribit_box.lend_apr_simple_pct > hl_net_carry` (and positive), or when
        the box-stress gate signals `lend_into_spike` with positive lending yield!
    """
    if not isinstance(deribit_box, BoxSpreadResult):
        raise RateDeskValidationError("INVALID_BOX_RESULT", "deribit_box must be BoxSpreadResult")
    if deribit_box.venue.lower() != "deribit":
        raise RateDeskValidationError("NON_DERIBIT_BOX", f"Expected deribit box, got venue={deribit_box.venue!r}")
    hl_apr = annualize_funding_apr_pct(hl_funding_rate_1h, interval_h=1)
    hl_cost = _require_decimal(hl_exec_cost_apr_pct, name="hl_exec_cost_apr_pct", allow_zero=True, allow_negative=False)
    min_edge = _require_decimal(rate_edge_min_pct, name="rate_edge_min_pct", allow_zero=False, allow_negative=False)

    with localcontext(_CALC_CTX):
        hl_net = _q4(hl_apr - hl_cost)
        arb_net = _q4(hl_net - deribit_box.borrow_apr_simple_pct)
        flip_adv = _q4(deribit_box.lend_apr_simple_pct - hl_net)

    # Auto-flip to lending via box whenever box lending rate exceeds net HL funding carry (or stress spike)
    if deribit_box.lend_apr_simple_pct > hl_net and deribit_box.lend_apr_simple_pct > _ZERO:
        action = "FLIP_LEND_VIA_BOX"
        reason = (
            f"Deribit box net lending rate {deribit_box.lend_apr_simple_pct}%/yr exceeds HL net funding "
            f"{hl_net}%/yr by {flip_adv}%/yr -> auto-flip to lending USD via long Deribit box."
        )
    elif stress_gate is not None and not stress_gate.allow_new_borrowing:
        if stress_gate.lend_into_spike and deribit_box.lend_apr_simple_pct > _ZERO:
            action = "FLIP_LEND_VIA_BOX"
            reason = (
                f"Box-stress regime {stress_gate.regime}: borrowing locked, auto-flip to lending into spike "
                f"at {deribit_box.lend_apr_simple_pct}%/yr."
            )
        else:
            action = "BLOCKED_BY_BOX_STRESS"
            reason = f"Box-stress regime {stress_gate.regime} blocks new Deribit box borrowing."
    elif arb_net > min_edge:
        action = "BORROW_BOX_FUND_HL_CARRY"
        reason = (
            f"3-leg arb clears RATE_EDGE_MIN ({min_edge}%/yr): short Deribit box @ "
            f"{deribit_box.borrow_apr_simple_pct}%/yr net -> HL delta-neutral funding @ {hl_net}%/yr net "
            f"(edge {arb_net}%/yr)."
        )
    else:
        action = "HOLD_FLAT"
        reason = (
            f"No actionable 3-leg arb (borrow-to-HL edge {arb_net}%/yr <= {min_edge}%/yr) "
            f"and box lend ({deribit_box.lend_apr_simple_pct}%/yr) <= HL net carry ({hl_net}%/yr)."
        )

    return ThreeLegArbDecision(
        action=action,
        deribit_box_id=deribit_box.quote_id,
        deribit_borrow_apr_pct=deribit_box.borrow_apr_simple_pct,
        deribit_lend_apr_pct=deribit_box.lend_apr_simple_pct,
        deribit_four_leg_cost_apr_pct=deribit_box.borrow_cost_drag_apr_pct,
        hl_funding_apr_pct=hl_apr,
        hl_exec_cost_apr_pct=_q4(hl_cost),
        hl_net_carry_apr_pct=hl_net,
        arb_net_edge_pct=arb_net,
        flip_lend_advantage_pct=flip_adv,
        rate_edge_min_pct=_q4(min_edge),
        reason=reason,
    )


# --------------------------------------------------------------------------- R3 Proven-Sleeve Financing Allocator
def allocate_sleeve_financing(
    *,
    sleeves: Sequence[SleeveFinancingRequest],
    box_borrow_apr_pct: Decimal | int | str,
    funding_source_is_offshore: bool = False,
    stress_gate: BoxStressSignal | None = None,
    total_collateral_usd: Decimal | int | str | None = None,
    max_borrow_to_equity: Decimal | int | str = MAX_BORROW_TO_EQUITY_RATIO,
    auto_cut_spread_min_pct: Decimal | int | str = AUTO_CUT_SPREAD_MIN_PCT,
    max_offshore_equity_frac: Decimal | int | str = MAX_OFFSHORE_DERIBIT_EQUITY_FRAC,
    max_offshore_usd: Decimal | int | str | None = None,
    min_collateral_coverage: Decimal | int | str = MIN_COLLATERAL_COVERAGE_RATIO,
) -> FinancingPlan:
    """R3 Proven-Sleeve Financing Allocator.

    Enforces ALL hard R3 invariants:
      1. Proven sleeves only (`is_proven == True`).
      2. Hard `<= 50%` borrowed-to-sleeve-equity cap (`max_borrow_to_equity <= 0.50`).
      3. Automatic leverage cut to `0` borrow when `carry - box_rate < 2%/yr`.
      4. Offshore Deribit counterparty cap (`min(max_offshore_equity_frac * proven_equity, max_offshore_usd)`).
      5. Box-stress regime gate de-leveraging (never blocks reductions!).
      6. Margin-call collateral coverage buffer (`collateral / borrow >= 1.50x`).
    """
    box_apr = _require_decimal(box_borrow_apr_pct, name="box_borrow_apr_pct", allow_zero=True, allow_negative=True)
    cap_ratio = _require_decimal(max_borrow_to_equity, name="max_borrow_to_equity", allow_zero=False, allow_negative=False)
    if cap_ratio > MAX_BORROW_TO_EQUITY_RATIO:
        raise RateDeskValidationError(
            "BORROW_CAP_EXCEEDS_HARD_LIMIT",
            f"max_borrow_to_equity={cap_ratio} exceeds hard R3 limit {MAX_BORROW_TO_EQUITY_RATIO}",
        )
    auto_cut_min = _require_decimal(
        auto_cut_spread_min_pct, name="auto_cut_spread_min_pct", allow_zero=False, allow_negative=False
    )
    offshore_frac = _require_decimal(
        max_offshore_equity_frac, name="max_offshore_equity_frac", allow_zero=True, allow_negative=False
    )
    if offshore_frac > _ONE:
        raise RateDeskValidationError("INVALID_OFFSHORE_FRAC", "max_offshore_equity_frac must be <= 1.0")
    offshore_usd_cap_in = (
        _require_decimal(max_offshore_usd, name="max_offshore_usd", allow_zero=True, allow_negative=False)
        if max_offshore_usd is not None
        else None
    )
    min_cov = _require_decimal(min_collateral_coverage, name="min_collateral_coverage", allow_zero=False, allow_negative=False)
    collat = (
        _require_decimal(total_collateral_usd, name="total_collateral_usd", allow_zero=True, allow_negative=False)
        if total_collateral_usd is not None
        else None
    )

    parsed: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    total_proven_equity = _ZERO
    for req in sleeves:
        if not isinstance(req, SleeveFinancingRequest):
            raise RateDeskValidationError("INVALID_SLEEVE_REQUEST", "sleeve entry must be SleeveFinancingRequest")
        sid = _require_ident(req.sleeve_id, name="sleeve_id")
        if sid in seen_ids:
            raise RateDeskValidationError("DUPLICATE_SLEEVE_ID", f"Duplicate sleeve_id={sid!r}")
        seen_ids.add(sid)
        eq = _require_decimal(req.equity_usd, name=f"{sid}.equity_usd", allow_zero=True, allow_negative=False)
        carry = _require_decimal(
            req.expected_carry_apr_pct, name=f"{sid}.expected_carry_apr_pct", allow_zero=True, allow_negative=True
        )
        req_b = _require_decimal(
            req.requested_borrow_usd, name=f"{sid}.requested_borrow_usd", allow_zero=True, allow_negative=False
        )
        cur_b = _require_decimal(
            req.current_borrow_usd, name=f"{sid}.current_borrow_usd", allow_zero=True, allow_negative=False
        )
        if not isinstance(req.is_proven, bool):
            raise RateDeskValidationError("INVALID_IS_PROVEN", f"{sid}.is_proven must be bool")
        if req.is_proven:
            total_proven_equity += eq
        with localcontext(_CALC_CTX):
            spread = _q4(carry - box_apr)
        parsed.append({
            "sleeve_id": sid,
            "is_proven": req.is_proven,
            "equity_usd": eq,
            "carry_apr_pct": carry,
            "spread_pct": spread,
            "requested_borrow_usd": req_b,
            "current_borrow_usd": cur_b,
        })

    regime = stress_gate.regime if stress_gate is not None else "NORMAL"
    allow_new = stress_gate.allow_new_borrowing if stress_gate is not None else True

    # Determine offshore cap in USD
    offshore_cap_usd: Decimal | None = None
    if funding_source_is_offshore:
        with localcontext(_CALC_CTX):
            frac_cap = _q2_down(total_proven_equity * offshore_frac)
        offshore_cap_usd = min(frac_cap, offshore_usd_cap_in) if offshore_usd_cap_in is not None else frac_cap

    # Per-sleeve preliminary caps before portfolio offshore / collateral caps
    # Sort eligible sleeves by highest carry spread descending so scarce offshore capacity goes to highest edge
    prelim: dict[str, tuple[Decimal, str, str]] = {}
    eligible_order: list[dict[str, Any]] = []

    for row in parsed:
        sid = row["sleeve_id"]
        eq = row["equity_usd"]
        cur_b = row["current_borrow_usd"]
        req_b = row["requested_borrow_usd"]
        spread = row["spread_pct"]

        if not row["is_proven"]:
            prelim[sid] = (_ZERO, "UNPROVEN_SLEEVE_REJECTED", "Only proven sleeves may be financed under R3.")
            continue
        if eq <= _ZERO:
            prelim[sid] = (_ZERO, "ZERO_EQUITY", "Sleeve equity is zero; no borrowing permitted.")
            continue
        if spread < auto_cut_min:
            prelim[sid] = (
                _ZERO,
                "AUTO_CUT_LOW_SPREAD",
                f"carry - box_rate = {spread}%/yr < {auto_cut_min}%/yr auto-cut floor -> cut borrow to 0.",
            )
            continue
        if regime == "CRISIS":
            prelim[sid] = (_ZERO, "STRESS_CRISIS_CUT", "Box-stress CRISIS regime cuts all financed borrowing to 0.")
            continue

        with localcontext(_CALC_CTX):
            hard_cap = _q2_down(eq * cap_ratio)
            if stress_gate is not None and regime in {"STRESS", "ELEVATED", "UNKNOWN_FAIL_CLOSED"}:
                hard_cap = _q2_down(hard_cap * stress_gate.sleeve_leverage_multiplier)

        target = min(req_b, hard_cap)
        status = "APPROVED"
        reason = f"Approved inside {cap_ratio * _HUNDRED}% borrow cap (spread {spread}%/yr)."
        if req_b > hard_cap:
            status = "CAPPED_50PCT_EQUITY" if regime == "NORMAL" else f"CAPPED_{regime}"
            reason = f"Requested {req_b} capped to {hard_cap} ({cap_ratio * _HUNDRED}% equity * regime mult)."
        if not allow_new and target > cur_b:
            target = min(cur_b, hard_cap)
            status = f"BLOCKED_NEW_BORROW_{regime}"
            reason = f"Regime {regime} forbids new borrowing; held/reduced to {target}."

        prelim[sid] = (target, status, reason)
        if target > _ZERO:
            eligible_order.append(row)

    # Apply offshore Deribit counterparty cap deterministically (highest carry spread first)
    eligible_order.sort(key=lambda r: (-r["spread_pct"], r["sleeve_id"]))
    if funding_source_is_offshore and offshore_cap_usd is not None:
        remaining_offshore = offshore_cap_usd
        for row in eligible_order:
            sid = row["sleeve_id"]
            tgt, st, rsn = prelim[sid]
            if tgt <= remaining_offshore:
                remaining_offshore -= tgt
            else:
                capped = _q2_down(max(_ZERO, remaining_offshore))
                remaining_offshore = _ZERO
                prelim[sid] = (
                    capped,
                    "CAPPED_OFFSHORE_COUNTERPARTY",
                    f"Capped to {capped} by offshore Deribit counterparty limit ({offshore_cap_usd} USD).",
                )

    # Apply margin-call collateral coverage buffer (collateral / total_borrow >= min_cov)
    total_target = sum((prelim[r["sleeve_id"]][0] for r in parsed), _ZERO)
    margin_breached = False
    if collat is not None and total_target > _ZERO:
        with localcontext(_CALC_CTX):
            max_borrow_by_collat = _q2_down(collat / min_cov)
        if total_target > max_borrow_by_collat:
            margin_breached = True
            scale = max_borrow_by_collat / total_target if total_target > _ZERO else _ZERO
            for row in parsed:
                sid = row["sleeve_id"]
                tgt, _st, _rsn = prelim[sid]
                if tgt > _ZERO:
                    with localcontext(_CALC_CTX):
                        reduced = _q2_down(tgt * scale)
                    prelim[sid] = (
                        reduced,
                        "MARGIN_BUFFER_CUT",
                        f"Scaled to {reduced} to preserve {min_cov}x collateral coverage buffer.",
                    )

    # Assemble deterministic output sorted by input sleeve order
    allocs: list[SleeveFinancingAllocation] = []
    final_total = _ZERO
    for row in parsed:
        sid = row["sleeve_id"]
        eq = row["equity_usd"]
        cur_b = row["current_borrow_usd"]
        tgt, st, rsn = prelim[sid]
        final_total += tgt
        with localcontext(_CALC_CTX):
            ratio = _q4(tgt / eq) if eq > _ZERO else _ZERO
            delta = _q2_down(tgt - cur_b) if tgt >= cur_b else -_q2_down(cur_b - tgt)
        allocs.append(
            SleeveFinancingAllocation(
                sleeve_id=sid,
                is_proven=row["is_proven"],
                equity_usd=_q2_down(eq),
                expected_carry_apr_pct=_q4(row["carry_apr_pct"]),
                box_borrow_apr_pct=_q4(box_apr),
                carry_minus_box_pct=row["spread_pct"],
                current_borrow_usd=_q2_down(cur_b),
                target_borrow_usd=_q2_down(tgt),
                delta_borrow_usd=delta,
                borrow_to_equity_ratio=ratio,
                status=st,
                reason=rsn,
            )
        )

    cov_ratio: Decimal | None = None
    if collat is not None and final_total > _ZERO:
        with localcontext(_CALC_CTX):
            cov_ratio = _q4(collat / final_total)

    return FinancingPlan(
        allocations=tuple(allocs),
        total_proven_equity_usd=_q2_down(total_proven_equity),
        total_target_borrow_usd=_q2_down(final_total),
        offshore_borrow_usd=_q2_down(final_total) if funding_source_is_offshore else _ZERO,
        offshore_cap_usd=offshore_cap_usd,
        collateral_coverage_ratio=cov_ratio,
        margin_buffer_breached=margin_breached,
        stress_regime=regime,
    )


# --------------------------------------------------------------------------- Wave 33-G desk fusion
# Opt-in cross-wiring of the Rate Desk with the Wave 31-F Collateral Stacking engine
# (jump-rate kink convexity + 5-sigma depeg buffer, Drift hard-blocked) and the R2
# box-stress gate broadcast to every master sub-desk. Pure, offline, exact Decimal.
WAVE33_FUSION_SCHEMA: str = "apex.usd_rate_map.wave33g_fusion.v1"
WAVE33_BROADCAST_DESKS: tuple[str, ...] = ("rates", "sessions", "liq_desk", "meme_desk", "ground_truth")
W33_DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
_W33_DRIFT_TOKENS: frozenset[str] = frozenset({"drift", "driftv2", "driftprotocol"})
_W33_RISK_REDUCTION_ACTIONS: frozenset[str] = frozenset({
    "HALT", "FLATTEN", "REDUCE", "REDUCE_ONLY", "CLOSE", "EMERGENCY_CLOSE", "DELEVER", "CUT",
})
# Collateral-stacking gates mirrored from apex/collateral_stacking_engine.py (Wave 31-F)
CS_TAIL_HAZARD_WEIGHT = Decimal("0.10")         # 1-in-10yr amortization of the 5-sigma depeg shock
CS_MIN_SAFETY_CUSHION = Decimal("0.01")         # >= 100 bp liquidation buffer left AFTER a 5-sigma depeg
CS_MAX_5SIGMA_DEPEG = Decimal("0.20")           # 5-sigma depeg shock above 20% is refused outright
CS_MAX_UTILIZATION = Decimal("0.95")            # >= 95% pool utilization is a liquidity crunch
CS_DEFAULT_KINK_PENALTY_WEIGHT = Decimal("0.05")
_FIVE = Decimal("5")
_BPS_PER_PCT = Decimal("100")


def w33_is_drift_reference(value: Any) -> bool:
    """True when an identifier names Drift / Drift V2 or carries the Drift program id."""
    if not isinstance(value, str):
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if W33_DRIFT_PROGRAM_ID.lower() in norm:
        return True
    return any(tok in _W33_DRIFT_TOKENS for tok in re.split(r"[^a-z0-9]+", norm))


def _w33_risk_reduction(action: Any, reduce_only: Any) -> str | None:
    """Normalized risk-reduction intent, or None for risk-increasing requests."""
    if type(reduce_only) is not bool:
        raise RateDeskValidationError("INVALID_REDUCE_ONLY", "reduce_only must be a strict bool")
    if action is not None and not isinstance(action, str):
        raise RateDeskValidationError("INVALID_ACTION", "action must be a str or None")
    act = (action or "").strip().upper()
    if act in _W33_RISK_REDUCTION_ACTIONS:
        return act
    return "REDUCE_ONLY" if reduce_only else None


def _w33_unit(value: Any, *, name: str) -> Decimal:
    return _require_decimal(value, name=name, allow_zero=True, allow_negative=False, max_abs=_ONE)


@dataclass(frozen=True)
class Wave33CollateralLeg:
    """One yield-bearing collateral leg (APRs in %/yr; utilization, LTVs and sigma as fractions)."""

    leg_id: str
    protocol: str
    base_yield_apr_pct: Decimal | int | str
    weight: Decimal | int | str
    utilization: Decimal | int | str
    kink_utilization: Decimal | int | str
    base_rate_apr_pct: Decimal | int | str
    slope1_apr_pct: Decimal | int | str
    slope2_apr_pct: Decimal | int | str
    depeg_sigma: Decimal | int | str
    effective_ltv: Decimal | int | str
    liquidation_ltv: Decimal | int | str
    ts_ms: int
    convexity_gamma: Decimal | int | str = Decimal("0")
    borrow_exposure_ratio: Decimal | int | str = Decimal("0")
    kink_penalty_weight: Decimal | int | str = CS_DEFAULT_KINK_PENALTY_WEIGHT
    is_delta_neutral: bool = True


def w33_jump_rate_borrow_apr_pct(
    utilization: Decimal,
    *,
    kink_utilization: Decimal,
    base_rate_apr_pct: Decimal,
    slope1_apr_pct: Decimal,
    slope2_apr_pct: Decimal,
    convexity_gamma: Decimal,
) -> Decimal:
    """Exact Aave/Kamino/Morpho jump-rate curve with convex excess above the utilization kink."""
    with localcontext(_CALC_CTX):
        if utilization <= kink_utilization:
            return base_rate_apr_pct + slope1_apr_pct * (utilization / kink_utilization)
        excess = (utilization - kink_utilization) / (_ONE - kink_utilization)
        return (
            base_rate_apr_pct
            + slope1_apr_pct
            + slope2_apr_pct * excess
            + convexity_gamma * slope2_apr_pct * excess * excess
        )


def evaluate_wave33_collateral_leg(
    leg: Wave33CollateralLeg | Mapping[str, Any],
    *,
    now_ms: int,
    allow_new_borrowing: bool,
    max_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS,
) -> dict[str, Any]:
    """Collateral Stacking effective net yield for one leg, gated by the 5-sigma depeg buffer.

    ``effective_net_yield = base_yield - (exposure * r(u) + penalty * kink_surcharge)
    - hazard_weight * 5 * depeg_sigma``; Drift is refused before any other check.
    """
    if isinstance(leg, Mapping):
        try:
            leg = Wave33CollateralLeg(**leg)
        except TypeError as exc:
            raise RateDeskValidationError("INVALID_COLLATERAL_LEG", f"invalid collateral leg: {exc}") from None
    if not isinstance(leg, Wave33CollateralLeg):
        raise RateDeskValidationError("INVALID_COLLATERAL_LEG", "leg must be Wave33CollateralLeg or mapping")
    if w33_is_drift_reference(leg.leg_id) or w33_is_drift_reference(leg.protocol):
        raise RateDeskValidationError("DRIFT_PROTOCOL_HARD_BLOCKED", "Drift collateral legs are hard-blocked")
    leg_id = _require_ident(leg.leg_id, name="leg_id")
    protocol = _require_ident(leg.protocol, name="protocol")
    if type(leg.is_delta_neutral) is not bool:
        raise RateDeskValidationError("BOOL_REQUIRED", "is_delta_neutral must be a strict bool")
    _validate_timestamp(leg.ts_ms, now_ms=now_ms, max_age_ms=max_age_ms, name=f"{leg_id}.ts_ms")
    base_yield = _require_decimal(leg.base_yield_apr_pct, name="base_yield_apr_pct", allow_negative=True)
    weight = _w33_unit(leg.weight, name="weight")
    u = _w33_unit(leg.utilization, name="utilization")
    kink = _w33_unit(leg.kink_utilization, name="kink_utilization")
    if not (Decimal("0.01") <= kink <= Decimal("0.99")):
        raise RateDeskValidationError("INVALID_KINK", "kink_utilization must lie in [0.01, 0.99]")
    base_rate = _require_decimal(leg.base_rate_apr_pct, name="base_rate_apr_pct")
    slope1 = _require_decimal(leg.slope1_apr_pct, name="slope1_apr_pct")
    slope2 = _require_decimal(leg.slope2_apr_pct, name="slope2_apr_pct")
    gamma = _require_decimal(leg.convexity_gamma, name="convexity_gamma")
    exposure = _w33_unit(leg.borrow_exposure_ratio, name="borrow_exposure_ratio")
    penalty_w = _w33_unit(leg.kink_penalty_weight, name="kink_penalty_weight")
    sigma = _require_decimal(leg.depeg_sigma, name="depeg_sigma", max_abs=_HALF)
    eff_ltv = _w33_unit(leg.effective_ltv, name="effective_ltv")
    liq_ltv = _require_decimal(leg.liquidation_ltv, name="liquidation_ltv", allow_zero=False, max_abs=_ONE)

    with localcontext(_CALC_CTX):
        r_u = w33_jump_rate_borrow_apr_pct(
            u, kink_utilization=kink, base_rate_apr_pct=base_rate,
            slope1_apr_pct=slope1, slope2_apr_pct=slope2, convexity_gamma=gamma,
        )
        r_kink = base_rate + slope1
        surcharge = r_u - r_kink if r_u > r_kink else _ZERO
        borrow_cost = exposure * r_u + penalty_w * surcharge
        five_sigma = _FIVE * sigma
        tail_reserve = CS_TAIL_HAZARD_WEIGHT * five_sigma * _HUNDRED
        net_yield = base_yield - borrow_cost - tail_reserve
        if eff_ltv == _ZERO:
            liq_buffer = _ONE
        elif eff_ltv >= liq_ltv:
            liq_buffer = _ZERO
        else:
            liq_buffer = _ONE - eff_ltv / liq_ltv
        surplus = liq_buffer - five_sigma

    reasons: list[str] = []
    if not leg.is_delta_neutral:
        reasons.append("UNHEDGED_DIRECTIONAL_RISK")
    if five_sigma > CS_MAX_5SIGMA_DEPEG:
        reasons.append("EXCESSIVE_5SIGMA_DEPEG_RISK")
    if surplus < CS_MIN_SAFETY_CUSHION:
        reasons.append("INSUFFICIENT_5SIGMA_DEPEG_BUFFER")
    if u >= CS_MAX_UTILIZATION:
        reasons.append("UTILIZATION_LIQUIDITY_CRUNCH")
    if exposure > _ZERO and not allow_new_borrowing:
        reasons.append("R2_BOX_STRESS_BORROW_LOCK")
    if net_yield <= _ZERO:
        reasons.append("NON_POSITIVE_EFFECTIVE_NET_YIELD")
    return {
        "leg_id": leg_id,
        "protocol": protocol,
        "weight": weight,
        "jump_rate_borrow_apr_pct": r_u,
        "kink_surcharge_apr_pct": surcharge,
        "above_kink": u > kink,
        "borrow_cost_apr_pct": borrow_cost,
        "five_sigma_depeg_shock": five_sigma,
        "tail_depeg_reserve_apr_pct": tail_reserve,
        "liquidation_buffer": liq_buffer,
        "buffer_surplus_after_5sigma": surplus,
        "effective_net_yield_apr_pct": net_yield,
        "eligible": not reasons,
        "reject_reasons": tuple(reasons),
    }


def _w33_leg_to_dict(row: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in row.items():
        if isinstance(val, Decimal):
            out[key] = str(_q6(val))
        elif isinstance(val, tuple):
            out[key] = list(val)
        else:
            out[key] = val
    return out


def apply_wave33_desk_fusion(
    *,
    now_ms: int,
    tbill_apr_pct: Decimal | int | str | None,
    box_mid_apr_pct: Decimal | int | str | None = None,
    box_quotes: Sequence[BoxSpreadQuote] = (),
    collateral_legs: Sequence[Wave33CollateralLeg | Mapping[str, Any]] = (),
    max_age_ms: int = DEFAULT_MAX_QUOTE_AGE_MS,
    action: str | None = None,
    reduce_only: bool = False,
) -> dict[str, Any]:
    """Wave 33-G Rate Desk fusion: Collateral Stacking yield boost x R2 box-stress broadcast.

    1. Every box quote is priced through ``price_european_box_spread`` (European-only;
       American legs raise ``AmericanOptionRejectedError``). The stress gate uses the
       HIGHEST box rate seen (most conservative), so one stressed venue de-levers all desks.
    2. The R2 regime (``>= 100 bp`` STRESS, ``>= 130 bp`` CRISIS, missing benchmark
       ``UNKNOWN_FAIL_CLOSED``) is broadcast as one leverage multiplier to all five master
       sub-desks plus the legacy APEX sleeves; borrow-financed collateral legs are locked
       whenever the gate forbids new borrowing.
    3. Collateral legs add ``weight * effective_net_yield`` (bp/yr) only when they pass the
       5-sigma depeg buffer, utilization crunch, delta-neutral, and positive-yield gates.
    Risk reductions (``reduce_only`` / ``HALT`` / ``FLATTEN`` ...) return before any other
    validation and are never blocked or scaled.
    """
    reduction = _w33_risk_reduction(action, reduce_only)
    base = {
        "schema": WAVE33_FUSION_SCHEMA,
        "wave": "33-G",
        "desk": "rates",
        "wave33_desk_fused": WAVE33_DESK_FUSED,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
    }
    if reduction is not None:
        out = {
            **base,
            "action": reduction,
            "risk_reduction_immune": True,
            "blocked": False,
            "size_multiplier": "1",
            "reason": "RISK_REDUCTION_NEVER_BLOCKED",
        }
        out["fusion_sha256"] = _sha256_canonical(out)
        return out

    now = _require_int(now_ms, name="now_ms", min_val=1)
    max_age = _require_int(max_age_ms, name="max_age_ms", min_val=0)
    if isinstance(box_quotes, (str, bytes)) or isinstance(collateral_legs, (str, bytes)):
        raise RateDeskValidationError("INVALID_SEQUENCE", "box_quotes / collateral_legs must be sequences")

    priced = [price_european_box_spread(q, now_ms=now, max_age_ms=max_age) for q in box_quotes]
    box_rates = [r.mid_apr_simple_pct for r in priced]
    if box_mid_apr_pct is not None:
        box_rates.append(_require_decimal(box_mid_apr_pct, name="box_mid_apr_pct", allow_negative=True))
    stress_box = max(box_rates) if box_rates else None
    stress = evaluate_box_stress_gate(
        box_mid_apr_pct=stress_box,
        tbill_apr_pct=tbill_apr_pct,
        active_sleeves=DEFAULT_APEX_SLEEVES + WAVE33_BROADCAST_DESKS,
    )

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    total_weight = _ZERO
    boost_bps = _ZERO
    for raw in collateral_legs:
        row = evaluate_wave33_collateral_leg(
            raw, now_ms=now, allow_new_borrowing=stress.allow_new_borrowing, max_age_ms=max_age,
        )
        if row["leg_id"] in seen:
            raise RateDeskValidationError("DUPLICATE_LEG_ID", f"duplicate collateral leg {row['leg_id']!r}")
        seen.add(row["leg_id"])
        with localcontext(_CALC_CTX):
            total_weight += row["weight"]
            if row["eligible"]:
                boost_bps += row["weight"] * row["effective_net_yield_apr_pct"] * _BPS_PER_PCT
        rows.append(row)
    if total_weight > _ONE:
        raise RateDeskValidationError("WEIGHT_CONSERVATION_VIOLATED", f"collateral weights sum to {total_weight} > 1")

    if stress.regime == "CRISIS":
        decision = "CRISIS_DELEVER_LEND_INTO_SPIKE"
    elif stress.regime == "STRESS":
        decision = "STRESS_DELEVER_BLOCK_NEW_BORROW"
    elif stress.regime == "UNKNOWN_FAIL_CLOSED":
        decision = "FAIL_CLOSED_NO_BENCHMARK"
    elif boost_bps > _ZERO:
        decision = "STACK_COLLATERAL"
    else:
        decision = "HOLD_IDLE_NO_ELIGIBLE_COLLATERAL"

    out = {
        **base,
        "action": decision,
        "risk_reduction_immune": False,
        "blocked": False,
        "now_ms": now,
        "european_only_enforced": True,
        "box_quotes_priced": len(priced),
        "stress_box_apr_pct": str(_q6(stress_box)) if stress_box is not None else None,
        "r2_box_stress": stress.to_dict(),
        "multi_desk_broadcast": {
            "regime": stress.regime,
            "allow_new_borrowing": stress.allow_new_borrowing,
            "lend_into_spike": stress.lend_into_spike,
            "desk_multipliers": {d: str(stress.per_sleeve_multipliers[d]) for d in WAVE33_BROADCAST_DESKS},
            "sleeve_multipliers": {s: str(stress.per_sleeve_multipliers[s]) for s in DEFAULT_APEX_SLEEVES},
        },
        "collateral_stacking": {
            "legs": [_w33_leg_to_dict(r) for r in rows],
            "eligible_leg_count": sum(1 for r in rows if r["eligible"]),
            "total_weight": str(_q6(total_weight)),
            "idle_weight": str(_q6(_ONE - total_weight)),
            "yield_boost_bps_per_yr": str(_q4(boost_bps)),
            "drift_hard_blocked": True,
        },
        "size_multiplier": str(stress.sleeve_leverage_multiplier),
    }
    out["fusion_sha256"] = _sha256_canonical(out)
    return out


# --------------------------------------------------------------------------- offline sample & CLI
def build_offline_sample_snapshot(now_ms: int = 1_764_412_800_000) -> dict[str, Any]:
    """Deterministic offline sample USD Rate Map (SPX + Deribit boxes, T-bill/SOFR, DeFi, HL/CEX funding)."""
    spx_box = BoxSpreadQuote(
        quote_id="spx_box_3m",
        venue="cboe_spx",
        underlying="SPX",
        tenor_label="3m",
        dte_days=Decimal("90"),
        k1=Decimal("5500"),
        k2=Decimal("6000"),
        call_k1=OptionLegQuote(strike=Decimal("5500"), option_type="CALL", bid=Decimal("420.10"), ask=Decimal("420.50"), fee_per_unit=Decimal("0.02"), ts_ms=now_ms - 5_000),
        put_k1=OptionLegQuote(strike=Decimal("5500"), option_type="PUT", bid=Decimal("92.20"), ask=Decimal("92.60"), fee_per_unit=Decimal("0.02"), ts_ms=now_ms - 5_000),
        call_k2=OptionLegQuote(strike=Decimal("6000"), option_type="CALL", bid=Decimal("88.10"), ask=Decimal("88.50"), fee_per_unit=Decimal("0.02"), ts_ms=now_ms - 5_000),
        put_k2=OptionLegQuote(strike=Decimal("6000"), option_type="PUT", bid=Decimal("254.60"), ask=Decimal("255.00"), fee_per_unit=Decimal("0.02"), ts_ms=now_ms - 5_000),
        exercise_style="EUROPEAN",
        settlement_type="CASH",
        settlement_currency="USD",
        is_linear=True,
        contract_multiplier=Decimal("100"),
        available_notional_usd=Decimal("5000000"),
        ts_ms=now_ms - 5_000,
    )
    deribit_box = BoxSpreadQuote(
        quote_id="deribit_btc_usdc_box_3m",
        venue="deribit",
        underlying="BTC_USDC",
        tenor_label="3m",
        dte_days=Decimal("90"),
        k1=Decimal("85000"),
        k2=Decimal("95000"),
        call_k1=OptionLegQuote(strike=Decimal("85000"), option_type="CALL", bid=Decimal("9820"), ask=Decimal("9850"), ts_ms=now_ms - 4_000),
        put_k1=OptionLegQuote(strike=Decimal("85000"), option_type="PUT", bid=Decimal("3110"), ask=Decimal("3140"), ts_ms=now_ms - 4_000),
        call_k2=OptionLegQuote(strike=Decimal("95000"), option_type="CALL", bid=Decimal("4110"), ask=Decimal("4140"), ts_ms=now_ms - 4_000),
        put_k2=OptionLegQuote(strike=Decimal("95000"), option_type="PUT", bid=Decimal("7255"), ask=Decimal("7285"), ts_ms=now_ms - 4_000),
        exercise_style="EUROPEAN",
        settlement_type="CASH",
        settlement_currency="USDC",
        is_linear=True,
        is_offshore=True,
        contract_multiplier=Decimal("1"),
        underlying_index_price=Decimal("91500"),
        available_notional_usd=Decimal("500000"),
        ts_ms=now_ms - 4_000,
    )
    rates = [
        RateQuote(quote_id="tbill_3m", category="TRADFI_BENCHMARK", venue="us_treasury", instrument="TBILL_3M", tenor_label="3m", lend_apr_pct=Decimal("4.20"), is_tbill_benchmark=True, available_liquidity_usd=Decimal("50000000"), ts_ms=now_ms - 60_000),
        RateQuote(quote_id="sofr_on", category="TRADFI_BENCHMARK", venue="ny_fed", instrument="SOFR", tenor_label="overnight", lend_apr_pct=Decimal("4.30"), available_liquidity_usd=Decimal("50000000"), ts_ms=now_ms - 60_000),
        RateQuote(quote_id="aave_usdc", category="DEFI_LENDING", venue="aave_v3", instrument="USDC", lend_apr_pct=Decimal("5.40"), borrow_apr_pct=Decimal("6.80"), utilization_pct=Decimal("82.5"), available_liquidity_usd=Decimal("25000000"), ts_ms=now_ms - 15_000),
        RateQuote(quote_id="morpho_usdc", category="DEFI_LENDING", venue="morpho", instrument="USDC", lend_apr_pct=Decimal("6.10"), borrow_apr_pct=Decimal("7.10"), utilization_pct=Decimal("86.0"), available_liquidity_usd=Decimal("12000000"), ts_ms=now_ms - 15_000),
        RateQuote(quote_id="kamino_usdc", category="DEFI_LENDING", venue="kamino", instrument="USDC", lend_apr_pct=Decimal("6.40"), borrow_apr_pct=Decimal("7.90"), utilization_pct=Decimal("84.0"), available_liquidity_usd=Decimal("8000000"), ts_ms=now_ms - 15_000),
        RateQuote(quote_id="susde_yield", category="YIELD_STABLE", venue="ethena", instrument="sUSDe", lend_apr_pct=Decimal("9.50"), exec_cost_apr_pct=Decimal("0.75"), available_liquidity_usd=Decimal("15000000"), ts_ms=now_ms - 30_000),
        RateQuote(quote_id="hl_btc_funding", category="PERP_CARRY", venue="hyperliquid", instrument="BTC-PERP", funding_rate_per_period=Decimal("0.000020"), funding_interval_h=1, exec_cost_apr_pct=Decimal("0.60"), available_liquidity_usd=Decimal("10000000"), ts_ms=now_ms - 5_000),
        RateQuote(quote_id="binance_btc_funding", category="PERP_CARRY", venue="binance", instrument="BTCUSDT-PERP", funding_rate_per_period=Decimal("0.000120"), funding_interval_h=8, exec_cost_apr_pct=Decimal("0.75"), available_liquidity_usd=Decimal("30000000"), ts_ms=now_ms - 5_000),
        RateQuote(quote_id="bybit_btc_qtr", category="PERP_CARRY", venue="bybit", instrument="BTC-QTR", tenor_label="3m", spot_price=Decimal("91500"), futures_price=Decimal("94200"), futures_dte_days=Decimal("90"), exec_cost_apr_pct=Decimal("0.65"), available_liquidity_usd=Decimal("5000000"), ts_ms=now_ms - 5_000),
        RateQuote(quote_id="okx_eth_funding", category="PERP_CARRY", venue="okx", instrument="ETH-USDT-SWAP", funding_rate_per_period=Decimal("0.000110"), funding_interval_h=8, exec_cost_apr_pct=Decimal("0.75"), available_liquidity_usd=Decimal("15000000"), ts_ms=now_ms - 5_000),
    ]
    return build_usd_rate_map(now_ms=now_ms, box_quotes=[spx_box, deribit_box], rate_quotes=rates)


def _write_atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="APEX Rate Desk (R1–R3) offline USD Rate Map & Rate Arb CLI")
    ap.add_argument("--offline-sample", action="store_true", help="Emit deterministic offline sample USD Rate Map")
    ap.add_argument("--out", type=Path, default=None, help="Optional output JSON path (atomic write)")
    args = ap.parse_args(argv)

    snap = build_offline_sample_snapshot()
    arb = evaluate_rate_arbitrage(rate_map=snap)
    out = {"usd_rate_map": snap, "rate_arb_decision": arb.to_dict()}
    if args.out is not None:
        _write_atomic_json(args.out, out)
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
