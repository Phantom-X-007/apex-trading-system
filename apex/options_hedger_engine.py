"""Offline multi-leg options Greeks book, expiry pin-risk scan and dry-run hedger.

Paper/shadow research only. Nothing here can place, cancel or sign an order:
hedge orders and unwind flags are dry-run records that need the owner's approval.

Units and conventions
---------------------
* Times are UTC epoch milliseconds. Every function prices at an explicit
  ``now_ms``; leg timestamps say when the leg's spot/IV/mark became available.
  A leg is usable when ``now_ms - max_age_ms <= timestamp_ms <= now_ms`` and
  ``expiry_ms > now_ms``. Time to expiry is ACT/365 in calendar time,
  ``T = (expiry_ms - now_ms) / (365 * 86_400_000)``, because crypto trades 24/7.
* ``iv``, ``rate`` and ``carry_yield`` are annualized decimal fractions with
  continuous compounding (``0.55`` is 55 vol). A "vol point" is ``0.01`` IV.
* ``strike``, ``underlying_spot`` and ``mark_price_usd`` are USD per one unit of
  the underlying. ``contracts`` is signed (negative is short) and
  ``contract_multiplier`` is underlying units per contract, so a leg holds
  ``q = contracts * contract_multiplier`` units.

Model (generalized Black-Scholes-Merton with continuous carry yield ``q``)::

    d1 = (ln(S/K) + (r - q + s^2/2) T) / (s sqrt T),  d2 = d1 - s sqrt T
    C  = S e^{-qT} N(d1) - K e^{-rT} N(d2)
    P  = K e^{-rT} N(-d2) - S e^{-qT} N(-d1)

Black-76 on a forward/future ``F`` is the same formula with ``S = F, q = r``.
Per-unit Greeks: delta ``e^{-qT}N(d1)`` (call) or ``-e^{-qT}N(-d1)`` (put);
gamma ``e^{-qT} n(d1) / (S s sqrt T)``; ``vega`` is ``S e^{-qT} n(d1) sqrt T``
times 0.01 (per +1 vol point); ``theta`` is ``-dV/dT / 365`` (per calendar
day, the value change as one day passes); ``vanna`` is ``-e^{-qT} n(d1) d2/s``
times 0.01 (delta change per +1 vol point); ``volga`` is ``vega d1 d2 / s``
times 0.01, i.e. ``d2V/ds2 * 1e-4`` (per-vol-point vega change per +1 vol point).

N is evaluated in ``decimal`` at 60 significant digits: the all-positive
Taylor series ``N(x) = 1/2 + n(x) sum x^(2k+1)/(1*3*...*(2k+1))``
(Abramowitz-Stegun 26.2.11) for ``|x| < 5`` and Laplace's continued fraction
``1 - N(x) = n(x) / (x + 1/(x + 2/(x + 3/(x + ...))))`` (A-S 26.2.14, 240 terms
evaluated backward) for ``5 <= |x| <= 50``. Beyond 50 the tail is below
1e-540 and is set to exactly 0 or 1. The tails are computed directly, so
``N(-x)`` never comes from a cancelling ``1 - N(x)`` outside the series range.

Position (dollar) Greeks: ``delta_units = delta q``; ``dollar_delta_usd = delta q S``;
``dollar_gamma_1pct_usd = gamma q S^2 / 100`` (dollar-delta change for a +1%
spot move); ``dollar_vega_1vol_usd = vega q``; ``daily_theta_usd = theta q``;
``dollar_vanna_1vol_usd = vanna q S`` and ``dollar_volga_1vol_usd = volga q``.
Perp/spot hedge legs carry ``quantity`` units at ``mark_price``. Book totals in
USD add across underlyings; unit deltas are only netted inside one underlying.

Stress ladder: instantaneous full revaluation with T held fixed, spot times
``(1 + shock/100)`` for every underlying at once, IV plus ``shift/100`` floored
at ``min(original IV, min_stress_iv)``. Perp legs move linearly with their own
mark. Convexity P&L is the zero-IV-shift P&L minus ``book dollar delta *
shock/100``; ``gamma_bleed_shock`` is the shock with the most negative convexity
P&L and ``short_gamma_convexity_flag`` is set when convexity P&L is negative at
the nearest shock on both sides of zero.

Pin risk: a short option leg with ``dte_hours <= 48`` and
``|S - K| / S <= 3%`` is ``WATCH_PIN_RISK``; within 24 hours and 1% it is
``HIGH_PIN_RISK``. Notional at risk is ``|q| S``: settlement moves the position
delta between 0 (OTM) and ``-q`` units for a short call / ``+|q|`` for a short
put. ``gamma_spike_multiplier`` is today's gamma over the same contract's gamma
with 30 days left.

Hedge band (per underlying, in underlying units): the Whalley-Wilmott (1997)
asymptotic half-width ``H_ww = (3/2 * D * lambda * S * G^2 / gamma_ra)^(1/3)``
plus Zakamouline's (2006) fixed term ``H_0 = lambda / (gamma_ra S s^2 T)``.
``G`` is the net position gamma in units per USD, ``lambda`` the one-way cost
fraction ``(taker_fee_bps + slippage_bps) / 10_000``, ``gamma_ra`` absolute
risk aversion per USD, and ``s``, ``T`` and ``D = e^{-rT}`` are
``|q gamma|``-weighted over the underlying's option legs. Zakamouline's fitted
``H_w`` and modified-volatility delta are not used. DEFCON_2 halves the band and
DEFCON_1 sets it to 0; the band is capped at ``max_delta_band_usd``. Inside the
band nothing trades. Outside it the dry-run perp order moves net delta to the
nearest band edge (or to zero with ``hedge_to_center``), snapped to whole lots;
when a lot is coarser than the band, it takes the lot count nearest to neutral.
Costs: one-way fee ``|Q| mark fee_bps/1e4``; round trip doubles fee and slippage.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import (
    ROUND_CEILING,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from pathlib import Path
from tempfile import NamedTemporaryFile


PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
THREE_PLANE_ISOLATED = True
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.options_hedger.v1"

_D = Decimal
_ZERO = _D(0)
_ONE = _D(1)
_TWO = _D(2)
_HALF = _D("0.5")
_HUNDRED = _D(100)
_BPS = _D(10_000)
_DAYS_PER_YEAR = _D(365)
_HOUR_MS = 3_600_000
_DAY_MS = 24 * _HOUR_MS
_YEAR_MS = 365 * _DAY_MS
_MAX_TENOR_MS = 10 * _YEAR_MS
_DEFAULT_MAX_AGE_MS = 300_000

_CTX = Context(prec=60, rounding=ROUND_HALF_EVEN, Emax=999_999, Emin=-999_999,
               traps=[InvalidOperation, DivisionByZero, Overflow])
_JSON_CTX = Context(prec=80, rounding=ROUND_HALF_EVEN, Emax=999_999, Emin=-999_999,
                    traps=[InvalidOperation, DivisionByZero, Overflow])
_JSON_SIGNIFICANT = Context(prec=20, rounding=ROUND_HALF_EVEN, Emax=999_999, Emin=-999_999,
                            traps=[InvalidOperation, DivisionByZero, Overflow])
_JSON_QUANTUM = _D("1e-18")

# 110 digits of pi; tests check it against an independent series.
_PI = _D("3.14159265358979323846264338327950288419716939937510"
         "58209749445923078164062862089986280348253421170679821480865")
with localcontext(_CTX):
    _SQRT_2PI = (_TWO * _PI).sqrt()
    _GAMMA_REFERENCE_YEARS = _D(30) / _DAYS_PER_YEAR
_CDF_CLAMP = _D(50)
_SERIES_LIMIT = _D(5)
_SERIES_EPSILON = _D("1e-66")
_CONTINUED_FRACTION_TERMS = 240

DEFAULT_SPOT_SHOCKS_PCT = tuple(_D(x) for x in (-20, -10, -5, 0, 5, 10, 20))
DEFAULT_IV_SHIFTS_VOL = tuple(_D(x) for x in (-10, 0, 10, 25))
_DEFAULT_MIN_STRESS_IV = _D("0.01")
_PIN_MAX_DTE_HOURS = _D(48)
_PIN_MAX_DISTANCE = _D("0.03")
_PIN_HIGH_DTE_HOURS = _D(24)
_PIN_HIGH_DISTANCE = _D("0.01")

HIGH_PIN_RISK = "HIGH_PIN_RISK"
WATCH_PIN_RISK = "WATCH_PIN_RISK"
CALL = "CALL"
PUT = "PUT"

DEFCON_5_CALM = "DEFCON_5_CALM"
DEFCON_4_GUARDED = "DEFCON_4_GUARDED"
DEFCON_3_ELEVATED = "DEFCON_3_ELEVATED"
DEFCON_2_SEVERE = "DEFCON_2_SEVERE"
DEFCON_1_EMERGENCY = "DEFCON_1_EMERGENCY"
_DEFCON_BAND_MULTIPLIER = {
    DEFCON_5_CALM: _ONE,
    DEFCON_4_GUARDED: _ONE,
    DEFCON_3_ELEVATED: _ONE,
    DEFCON_2_SEVERE: _HALF,
    DEFCON_1_EMERGENCY: _ZERO,
}

_ADDRESS = re.compile(r"0x[a-f0-9]{40}", re.IGNORECASE)
_MASKED_ADDRESS = re.compile(r"\[redacted\]-[a-f0-9]{16}", re.IGNORECASE)
_FORBIDDEN_KEYS = frozenset({
    # Secrets and signing material.
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization", "authtoken",
    "bearertoken", "clientsecret", "credential", "credentials", "key", "mnemonic",
    "passphrase", "password", "private", "privatekey", "refreshtoken", "secret",
    "secretkey", "seed", "seedphrase", "signingkey", "token", "walletkey",
    "walletprivatekey",
    # Customer PII. APEX never reads Intafaced customer data (three-plane isolation).
    "email", "emailaddress", "phone", "phonenumber", "fullname", "firstname", "lastname",
    "dateofbirth", "dob", "ssn", "taxid", "passport", "passportnumber", "nationalid",
    "homeaddress", "ipaddress", "kyc", "kycdata",
})
_FORBIDDEN_PREFIXES = ("customer",)


class OptionsTelemetryError(ValueError):
    """Missing, stale, future-dated or malformed market input; planning fails closed."""


class ThreePlaneIsolationError(ValueError):
    """A payload carried a secret, signing or customer field; it is refused outright."""


# ---------------------------------------------------------------------------
# Input records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OptionPositionLeg:
    leg_id: str
    underlying: str
    option_type: str
    strike: Decimal
    expiry_ms: int
    contracts: Decimal
    contract_multiplier: Decimal
    iv: Decimal
    underlying_spot: Decimal
    rate: Decimal
    carry_yield: Decimal
    mark_price_usd: Decimal
    timestamp_ms: int


@dataclass(frozen=True)
class PerpDeltaLeg:
    """An existing perp or spot delta position in underlying units (signed)."""

    leg_id: str
    underlying: str
    quantity: Decimal
    mark_price: Decimal
    timestamp_ms: int


@dataclass(frozen=True)
class HedgeInstrument:
    """The perp used for dry-run delta hedges of one underlying."""

    underlying: str
    lot_size: Decimal
    taker_fee_bps: Decimal
    slippage_bps: Decimal
    mark_price: Decimal
    timestamp_ms: int
    min_order_usd: Decimal = _D(10)


@dataclass(frozen=True)
class HedgeMandate:
    risk_aversion_per_usd: Decimal = _D("0.0001")
    max_abs_dollar_vega_usd: Decimal = _D(50_000)
    max_short_dollar_gamma_1pct_usd: Decimal = _D(25_000)
    max_delta_band_usd: Decimal = _D(250_000)
    hedge_to_center: bool = False


# ---------------------------------------------------------------------------
# Output records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OptionGreeks:
    option_type: str
    fair_value: Decimal
    intrinsic_value: Decimal
    extrinsic_value: Decimal
    d1: Decimal
    d2: Decimal
    delta: Decimal
    gamma: Decimal
    vega: Decimal
    theta: Decimal
    vanna: Decimal
    volga: Decimal


@dataclass(frozen=True)
class PricedOptionLeg:
    leg: OptionPositionLeg
    years_to_expiry: Decimal
    dte_hours: Decimal
    greeks: OptionGreeks
    quantity_units: Decimal
    fair_value_usd: Decimal
    mark_value_usd: Decimal
    model_edge_usd: Decimal
    intrinsic_value_usd: Decimal
    extrinsic_value_usd: Decimal
    delta_units: Decimal
    dollar_delta_usd: Decimal
    gamma_units_per_usd: Decimal
    dollar_gamma_1pct_usd: Decimal
    dollar_vega_1vol_usd: Decimal
    daily_theta_usd: Decimal
    dollar_vanna_1vol_usd: Decimal
    dollar_volga_1vol_usd: Decimal


@dataclass(frozen=True)
class UnderlyingGreeks:
    underlying: str
    spot: Decimal | None
    option_leg_count: int
    perp_leg_count: int
    short_option_leg_count: int
    option_delta_units: Decimal
    perp_delta_units: Decimal
    net_delta_units: Decimal
    dollar_delta_usd: Decimal
    gamma_units_per_usd: Decimal
    dollar_gamma_1pct_usd: Decimal
    dollar_vega_1vol_usd: Decimal
    daily_theta_usd: Decimal
    dollar_vanna_1vol_usd: Decimal
    dollar_volga_1vol_usd: Decimal
    fair_value_usd: Decimal
    mark_value_usd: Decimal
    model_edge_usd: Decimal


@dataclass(frozen=True)
class BookTotals:
    dollar_delta_usd: Decimal
    dollar_gamma_1pct_usd: Decimal
    dollar_vega_1vol_usd: Decimal
    daily_theta_usd: Decimal
    dollar_vanna_1vol_usd: Decimal
    dollar_volga_1vol_usd: Decimal
    fair_value_usd: Decimal
    mark_value_usd: Decimal
    model_edge_usd: Decimal


@dataclass(frozen=True)
class OptionsBook:
    now_ms: int
    max_age_ms: int
    option_legs: tuple[PricedOptionLeg, ...]
    perp_legs: tuple[PerpDeltaLeg, ...]
    underlyings: tuple[UnderlyingGreeks, ...]
    totals: BookTotals


@dataclass(frozen=True)
class UnderlyingPnl:
    underlying: str
    pnl_usd: Decimal


@dataclass(frozen=True)
class StressScenario:
    spot_shock_pct: Decimal
    iv_shift_vol: Decimal


@dataclass(frozen=True)
class StressCell:
    spot_shock_pct: Decimal
    iv_shift_vol: Decimal
    pnl_usd: Decimal
    pnl_by_underlying: tuple[UnderlyingPnl, ...]


@dataclass(frozen=True)
class ConvexityPoint:
    spot_shock_pct: Decimal
    linear_delta_pnl_usd: Decimal
    convexity_pnl_usd: Decimal


@dataclass(frozen=True)
class SpotVolLadder:
    spot_shocks_pct: tuple[Decimal, ...]
    iv_shifts_vol: tuple[Decimal, ...]
    min_stress_iv: Decimal
    cells: tuple[StressCell, ...]
    worst_case_pnl_usd: Decimal
    worst_case_scenario: StressScenario
    best_case_pnl_usd: Decimal
    best_case_scenario: StressScenario
    convexity: tuple[ConvexityPoint, ...]
    gamma_bleed_shock: ConvexityPoint | None
    short_gamma_convexity_flag: bool


@dataclass(frozen=True)
class PinRiskAlert:
    leg_id: str
    underlying: str
    option_type: str
    strike: Decimal
    expiry_ms: int
    dte_hours: Decimal
    spot: Decimal
    distance_pct: Decimal
    contracts: Decimal
    quantity_units: Decimal
    severity: str
    notional_at_risk_usd: Decimal
    gamma: Decimal
    gamma_reference_30d: Decimal
    gamma_spike_multiplier: Decimal | None
    current_delta_units: Decimal
    itm_settlement_delta_units: Decimal
    otm_settlement_delta_units: Decimal
    max_delta_flip_units: Decimal


@dataclass(frozen=True)
class DryRunHedgeOrder:
    client_order_id: str
    underlying: str
    instrument: str
    side: str
    quantity: Decimal
    lots: int
    lot_size: Decimal
    reference_price: Decimal
    notional_usd: Decimal
    entry_fee_usd: Decimal
    round_trip_fee_usd: Decimal
    round_trip_slippage_usd: Decimal
    round_trip_cost_usd: Decimal
    pre_hedge_delta_units: Decimal
    post_hedge_delta_units: Decimal
    delta_band_units: Decimal
    reduces_existing_perp: bool
    reason: str
    dry_run_only: bool = True
    requires_owner_approval: bool = True


@dataclass(frozen=True)
class UnderlyingHedge:
    underlying: str
    action: str
    net_delta_units: Decimal
    net_dollar_delta_usd: Decimal
    hedge_price: Decimal | None
    cost_fraction: Decimal | None
    effective_iv: Decimal | None
    effective_years: Decimal | None
    gamma_units_per_usd: Decimal
    whalley_wilmott_band_units: Decimal | None
    zakamouline_floor_units: Decimal | None
    raw_band_units: Decimal | None
    defcon_multiplier: Decimal
    delta_band_units: Decimal | None
    delta_band_usd: Decimal | None
    band_capped: bool
    post_hedge_delta_units: Decimal
    order_client_id: str | None


@dataclass(frozen=True)
class UnwindFlag:
    leg_id: str
    underlying: str
    option_type: str
    strike: Decimal
    expiry_ms: int
    contracts: Decimal
    close_contracts: Decimal
    side: str
    mark_price_usd: Decimal
    est_close_premium_usd: Decimal
    dollar_gamma_1pct_usd: Decimal
    reason: str
    dry_run_only: bool = True
    requires_owner_approval: bool = True


@dataclass(frozen=True)
class RiskAdvisory:
    code: str
    scope: str
    value_usd: Decimal | None
    limit_usd: Decimal | None


@dataclass(frozen=True)
class HedgePlan:
    now_ms: int
    defcon: str
    band_multiplier: Decimal
    new_short_gamma_allowed: bool
    underlyings: tuple[UnderlyingHedge, ...]
    orders: tuple[DryRunHedgeOrder, ...]
    unwind_flags: tuple[UnwindFlag, ...]
    advisories: tuple[RiskAdvisory, ...]
    dry_run_only: bool = True
    requires_owner_approval: bool = True


@dataclass(frozen=True)
class OptionTradeScreen:
    allowed: bool
    adds_short_gamma: bool
    resulting_contracts: Decimal
    reason: str


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _decimal(value: object, name: str) -> Decimal:
    # Floats are inexact and bools are integers in Python; both are refused.
    if type(value) not in (Decimal, str, int):
        raise OptionsTelemetryError(f"{name} must be Decimal, integer, or a decimal string")
    try:
        value = _D(value)
    except InvalidOperation:
        raise OptionsTelemetryError(f"{name} must be finite decimal data") from None
    # A bounded representation prevents pathological exponents in arithmetic and JSON.
    if (not value.is_finite() or len(value.as_tuple().digits) > 60
            or not -70 <= value.as_tuple().exponent <= 20 or value.adjusted() > 20):
        raise OptionsTelemetryError(f"{name} must be finite decimal data within supported precision")
    return value


def _bounded(value: object, name: str, low: Decimal, high: Decimal) -> Decimal:
    value = _decimal(value, name)
    if not low <= value <= high:
        raise OptionsTelemetryError(f"{name} is out of range")
    return value


def _integer(value: object, name: str, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= 2**63 - 1:
        raise OptionsTelemetryError(f"{name} must be an integer in the supported range")
    return value


def _label(value: object, name: str, *, upper: bool = False) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > 160
            or any(not char.isprintable() for char in value)):
        raise OptionsTelemetryError(f"{name} must be a printable identifier")
    value = value.strip()
    if upper:
        value = value.upper()
    value = _ADDRESS.sub(
        lambda match: "[redacted]-" + hashlib.sha256(match[0].lower().encode("ascii")).hexdigest()[:16],
        value,
    )
    return _MASKED_ADDRESS.sub(lambda match: match[0].lower(), value)


def _check_keys(value: object) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str):
                normalized = re.sub(r"[^a-z0-9]", "", key.lower())
                if normalized in _FORBIDDEN_KEYS or normalized.startswith(_FORBIDDEN_PREFIXES):
                    raise ThreePlaneIsolationError(
                        "forbidden secret, signing or customer field in options hedger payload")
            _check_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_keys(item)


def _record(raw: object, cls: type, name: str):
    if isinstance(raw, Mapping):
        _check_keys(raw)
        try:
            raw = cls(**raw)
        except TypeError:
            raise OptionsTelemetryError(f"{name} fields are missing or unexpected") from None
    if not isinstance(raw, cls):
        raise OptionsTelemetryError(f"{name} has the wrong type")
    return raw


def _rows(rows: object, name: str) -> list:
    if not isinstance(rows, Iterable) or isinstance(rows, (Mapping, str, bytes)):
        raise OptionsTelemetryError(f"{name} must be an iterable of records")
    return list(rows)


def _available(timestamp: object, now_ms: int, max_age_ms: int, name: str) -> int:
    timestamp = _integer(timestamp, f"{name}.timestamp_ms")
    if timestamp > now_ms:
        raise OptionsTelemetryError(f"{name} is not available at now_ms")
    if now_ms - timestamp > max_age_ms:
        raise OptionsTelemetryError(f"{name} is stale")
    return timestamp


def _option_leg(raw: object, now_ms: int, max_age_ms: int) -> OptionPositionLeg:
    raw = _record(raw, OptionPositionLeg, "option leg")
    option_type = _label(raw.option_type, "option_type", upper=True)
    if option_type not in (CALL, PUT):
        raise OptionsTelemetryError("option_type must be CALL or PUT")
    expiry = _integer(raw.expiry_ms, "expiry_ms")
    if expiry <= now_ms:
        raise OptionsTelemetryError("option leg has expired at now_ms")
    if expiry - now_ms > _MAX_TENOR_MS:
        raise OptionsTelemetryError("option expiry is beyond the supported tenor")
    price_floor, price_cap = _D("1e-8"), _D("1e12")
    return OptionPositionLeg(
        _label(raw.leg_id, "leg_id"), _label(raw.underlying, "underlying", upper=True),
        option_type, _bounded(raw.strike, "strike", price_floor, price_cap), expiry,
        _bounded(raw.contracts, "contracts", _D("-1e9"), _D("1e9")),
        _bounded(raw.contract_multiplier, "contract_multiplier", price_floor, _D("1e6")),
        _bounded(raw.iv, "iv", _D("0.001"), _D(10)),
        _bounded(raw.underlying_spot, "underlying_spot", price_floor, price_cap),
        _bounded(raw.rate, "rate", -_ONE, _ONE),
        _bounded(raw.carry_yield, "carry_yield", -_ONE, _ONE),
        _bounded(raw.mark_price_usd, "mark_price_usd", _ZERO, price_cap),
        _available(raw.timestamp_ms, now_ms, max_age_ms, "option leg"),
    )


def _perp_leg(raw: object, now_ms: int, max_age_ms: int) -> PerpDeltaLeg:
    raw = _record(raw, PerpDeltaLeg, "perp leg")
    return PerpDeltaLeg(
        _label(raw.leg_id, "leg_id"), _label(raw.underlying, "underlying", upper=True),
        _bounded(raw.quantity, "quantity", _D("-1e12"), _D("1e12")),
        _bounded(raw.mark_price, "mark_price", _D("1e-8"), _D("1e12")),
        _available(raw.timestamp_ms, now_ms, max_age_ms, "perp leg"),
    )


def _instrument(raw: object, now_ms: int) -> HedgeInstrument:
    raw = _record(raw, HedgeInstrument, "hedge instrument")
    timestamp = _integer(raw.timestamp_ms, "hedge instrument.timestamp_ms")
    if timestamp > now_ms:
        raise OptionsTelemetryError("hedge instrument is not available at now_ms")
    return HedgeInstrument(
        _label(raw.underlying, "underlying", upper=True),
        _bounded(raw.lot_size, "lot_size", _D("1e-12"), _D("1e9")),
        _bounded(raw.taker_fee_bps, "taker_fee_bps", _ZERO, _D(1000)),
        _bounded(raw.slippage_bps, "slippage_bps", _ZERO, _D(1000)),
        _bounded(raw.mark_price, "mark_price", _D("1e-8"), _D("1e12")),
        timestamp,
        _bounded(raw.min_order_usd, "min_order_usd", _ZERO, _D("1e9")),
    )


def _mandate(mandate: object) -> HedgeMandate:
    if not isinstance(mandate, HedgeMandate) or type(mandate.hedge_to_center) is not bool:
        raise ValueError("mandate must be a HedgeMandate")
    try:
        return HedgeMandate(
            _bounded(mandate.risk_aversion_per_usd, "risk_aversion_per_usd", _D("1e-12"), _ONE),
            _bounded(mandate.max_abs_dollar_vega_usd, "max_abs_dollar_vega_usd", _ZERO, _D("1e15")),
            _bounded(mandate.max_short_dollar_gamma_1pct_usd, "max_short_dollar_gamma_1pct_usd",
                     _ZERO, _D("1e15")),
            _bounded(mandate.max_delta_band_usd, "max_delta_band_usd", _ZERO, _D("1e15")),
            mandate.hedge_to_center,
        )
    except OptionsTelemetryError as exc:
        raise ValueError(str(exc)) from None


def _defcon(defcon: object) -> str:
    if not isinstance(defcon, str) or defcon not in _DEFCON_BAND_MULTIPLIER:
        raise ValueError("unknown DEFCON level")
    return defcon


# ---------------------------------------------------------------------------
# Exact Decimal normal distribution and Black-Scholes-Merton
# ---------------------------------------------------------------------------


def _pdf(x: Decimal) -> Decimal:
    if x.copy_abs() > _CDF_CLAMP:
        return _ZERO
    return (-(x * x) / 2).exp() / _SQRT_2PI


def _cdf(x: Decimal) -> Decimal:
    if x > _CDF_CLAMP:
        return _ONE
    if x < -_CDF_CLAMP:
        return _ZERO
    a = x.copy_abs()
    if a < _SERIES_LIMIT:
        term = total = a
        n = 0
        while True:
            n += 1
            term = term * a * a / (2 * n + 1)
            total += term
            if term <= total * _SERIES_EPSILON:
                break
        upper = _HALF + _pdf(a) * total
        return upper if x >= 0 else _ONE - upper
    denominator = a
    for k in range(_CONTINUED_FRACTION_TERMS, 0, -1):
        denominator = a + k / denominator
    tail = _pdf(a) / denominator
    return _ONE - tail if x > 0 else tail


def normal_pdf(x: object) -> Decimal:
    """Standard normal density at a finite Decimal ``x``, 60 significant digits."""
    with localcontext(_CTX):
        return +_pdf(_decimal(x, "x"))


def normal_cdf(x: object) -> Decimal:
    """Standard normal distribution function at a finite Decimal ``x``."""
    with localcontext(_CTX):
        return +_cdf(_decimal(x, "x"))


def _cbrt(x: Decimal) -> Decimal:
    return _ZERO if x == 0 else (x.ln() / 3).exp()


def _d1_d2(s: Decimal, k: Decimal, t: Decimal, r: Decimal, q: Decimal, sigma: Decimal):
    vol_sqrt_t = sigma * t.sqrt()
    d1 = ((s / k).ln() + (r - q + sigma * sigma / 2) * t) / vol_sqrt_t
    return d1, d1 - vol_sqrt_t, vol_sqrt_t


def _price(option_type: str, s: Decimal, k: Decimal, t: Decimal, r: Decimal, q: Decimal,
           sigma: Decimal) -> Decimal:
    d1, d2, _ = _d1_d2(s, k, t, r, q, sigma)
    df_r, df_q = (-r * t).exp(), (-q * t).exp()
    if option_type == CALL:
        return s * df_q * _cdf(d1) - k * df_r * _cdf(d2)
    return k * df_r * _cdf(-d2) - s * df_q * _cdf(-d1)


def _gamma(s: Decimal, k: Decimal, t: Decimal, r: Decimal, q: Decimal, sigma: Decimal) -> Decimal:
    d1, _, vol_sqrt_t = _d1_d2(s, k, t, r, q, sigma)
    return (-q * t).exp() * _pdf(d1) / (s * vol_sqrt_t)


def _greeks(option_type: str, s: Decimal, k: Decimal, t: Decimal, r: Decimal, q: Decimal,
            sigma: Decimal) -> OptionGreeks:
    d1, d2, vol_sqrt_t = _d1_d2(s, k, t, r, q, sigma)
    sqrt_t = t.sqrt()
    df_r, df_q = (-r * t).exp(), (-q * t).exp()
    density = _pdf(d1)
    decay = -s * df_q * density * sigma / (2 * sqrt_t)
    if option_type == CALL:
        nd1, nd2 = _cdf(d1), _cdf(d2)
        value = s * df_q * nd1 - k * df_r * nd2
        delta = df_q * nd1
        theta_year = decay - r * k * df_r * nd2 + q * s * df_q * nd1
        intrinsic = max(s - k, _ZERO)
    else:
        nmd1, nmd2 = _cdf(-d1), _cdf(-d2)
        value = k * df_r * nmd2 - s * df_q * nmd1
        delta = -df_q * nmd1
        theta_year = decay + r * k * df_r * nmd2 - q * s * df_q * nmd1
        intrinsic = max(k - s, _ZERO)
    vega_raw = s * df_q * density * sqrt_t
    return OptionGreeks(
        option_type, value, intrinsic, value - intrinsic, d1, d2, delta,
        df_q * density / (s * vol_sqrt_t),
        vega_raw / _HUNDRED,
        theta_year / _DAYS_PER_YEAR,
        -df_q * density * d2 / sigma / _HUNDRED,
        vega_raw * d1 * d2 / sigma / _BPS,
    )


def black_scholes_greeks(*, option_type: str, spot: object, strike: object, years: object,
                         iv: object, rate: object = _ZERO, carry_yield: object = _ZERO) -> OptionGreeks:
    """Price and Greeks per unit of underlying under generalized Black-Scholes-Merton."""
    with localcontext(_CTX):
        option_type = _label(option_type, "option_type", upper=True)
        if option_type not in (CALL, PUT):
            raise OptionsTelemetryError("option_type must be CALL or PUT")
        return _greeks(
            option_type,
            _bounded(spot, "spot", _D("1e-8"), _D("1e12")),
            _bounded(strike, "strike", _D("1e-8"), _D("1e12")),
            _bounded(years, "years", _D("1e-12"), _D(10)),
            _bounded(rate, "rate", -_ONE, _ONE),
            _bounded(carry_yield, "carry_yield", -_ONE, _ONE),
            _bounded(iv, "iv", _D("0.001"), _D(10)),
        )


def black76_greeks(*, option_type: str, forward: object, strike: object, years: object,
                   iv: object, rate: object = _ZERO) -> OptionGreeks:
    """Black-76 on a forward or future: generalized BSM with ``S = F`` and ``q = r``.

    Delta, gamma and vanna are with respect to the forward price.
    """
    return black_scholes_greeks(option_type=option_type, spot=forward, strike=strike,
                                years=years, iv=iv, rate=rate, carry_yield=rate)


def _priced(leg: OptionPositionLeg, now_ms: int) -> PricedOptionLeg:
    remaining = _D(leg.expiry_ms - now_ms)
    years = remaining / _YEAR_MS
    g = _greeks(leg.option_type, leg.underlying_spot, leg.strike, years, leg.rate,
                leg.carry_yield, leg.iv)
    q = leg.contracts * leg.contract_multiplier
    s = leg.underlying_spot
    return PricedOptionLeg(
        leg, years, remaining / _HOUR_MS, g, q,
        g.fair_value * q, leg.mark_price_usd * q, (leg.mark_price_usd - g.fair_value) * q,
        g.intrinsic_value * q, g.extrinsic_value * q,
        g.delta * q, g.delta * q * s, g.gamma * q, g.gamma * q * s * s / _HUNDRED,
        g.vega * q, g.theta * q, g.vanna * q * s, g.volga * q,
    )


def price_option_leg(leg: OptionPositionLeg | Mapping, *, now_ms: int,
                     max_age_ms: int = _DEFAULT_MAX_AGE_MS) -> PricedOptionLeg:
    """Validate one leg at ``now_ms`` and return per-unit and position Greeks."""
    now_ms = _integer(now_ms, "now_ms")
    max_age_ms = _integer(max_age_ms, "max_age_ms")
    with localcontext(_CTX):
        return _priced(_option_leg(leg, now_ms, max_age_ms), now_ms)


# ---------------------------------------------------------------------------
# Book aggregation
# ---------------------------------------------------------------------------

_LEG_SUM_FIELDS = (
    "dollar_gamma_1pct_usd", "dollar_vega_1vol_usd", "daily_theta_usd",
    "dollar_vanna_1vol_usd", "dollar_volga_1vol_usd", "fair_value_usd", "mark_value_usd",
    "model_edge_usd",
)


def _leg_order(leg: PricedOptionLeg) -> tuple:
    raw = leg.leg
    return raw.underlying, raw.expiry_ms, raw.strike, raw.option_type, raw.leg_id


def aggregate_options_book(
    option_legs: Iterable[OptionPositionLeg | Mapping],
    perp_legs: Iterable[PerpDeltaLeg | Mapping] = (),
    *, now_ms: int, max_age_ms: int = _DEFAULT_MAX_AGE_MS,
) -> OptionsBook:
    """Price every leg at ``now_ms`` and net Greeks per underlying and for the book.

    Any missing, stale, future-dated or malformed leg raises; a partial book
    would understate risk, so nothing is aggregated from it.
    """
    now_ms = _integer(now_ms, "now_ms")
    max_age_ms = _integer(max_age_ms, "max_age_ms")
    with localcontext(_CTX):
        priced = sorted((_priced(_option_leg(raw, now_ms, max_age_ms), now_ms)
                         for raw in _rows(option_legs, "option_legs")), key=_leg_order)
        perps = sorted((_perp_leg(raw, now_ms, max_age_ms) for raw in _rows(perp_legs, "perp_legs")),
                       key=lambda p: (p.underlying, p.leg_id))
        ids = [leg.leg.leg_id for leg in priced] + [perp.leg_id for perp in perps]
        if len(set(ids)) != len(ids):
            raise OptionsTelemetryError("duplicate leg_id")
        spots: dict[str, Decimal] = {}
        for leg in priced:
            if spots.setdefault(leg.leg.underlying, leg.leg.underlying_spot) != leg.leg.underlying_spot:
                raise OptionsTelemetryError("inconsistent underlying_spot within one underlying")

        underlyings = []
        for name in sorted({leg.leg.underlying for leg in priced} | {p.underlying for p in perps}):
            legs = [leg for leg in priced if leg.leg.underlying == name]
            hedges = [p for p in perps if p.underlying == name]
            option_delta = sum((leg.delta_units for leg in legs), _ZERO)
            perp_delta = sum((p.quantity for p in hedges), _ZERO)
            sums = {field: sum((getattr(leg, field) for leg in legs), _ZERO) for field in _LEG_SUM_FIELDS}
            underlyings.append(UnderlyingGreeks(
                name, spots.get(name), len(legs), len(hedges),
                sum(1 for leg in legs if leg.leg.contracts < 0),
                option_delta, perp_delta, option_delta + perp_delta,
                sum((leg.dollar_delta_usd for leg in legs), _ZERO)
                + sum((p.quantity * p.mark_price for p in hedges), _ZERO),
                sum((leg.gamma_units_per_usd for leg in legs), _ZERO),
                **sums,
            ))
        totals = BookTotals(
            sum((leg.dollar_delta_usd for leg in priced), _ZERO)
            + sum((p.quantity * p.mark_price for p in perps), _ZERO),
            **{field: sum((getattr(leg, field) for leg in priced), _ZERO) for field in _LEG_SUM_FIELDS},
        )
        return OptionsBook(now_ms, max_age_ms, tuple(priced), tuple(perps), tuple(underlyings), totals)


def _book(book: object) -> OptionsBook:
    if not isinstance(book, OptionsBook):
        raise ValueError("an aggregated OptionsBook is required")
    return book


# ---------------------------------------------------------------------------
# Spot x volatility stress ladder
# ---------------------------------------------------------------------------


def _axis(values: object, name: str, low: Decimal, high: Decimal) -> tuple[Decimal, ...]:
    rows = tuple(_bounded(value, name, low, high) for value in _rows(values, name))
    if not rows or _ZERO not in rows or any(a >= b for a, b in zip(rows, rows[1:])):
        raise ValueError(f"{name} must be strictly increasing and include 0")
    return rows


def compute_spot_vol_ladder(
    book: OptionsBook, *,
    spot_shocks_pct: Sequence = DEFAULT_SPOT_SHOCKS_PCT,
    iv_shifts_vol: Sequence = DEFAULT_IV_SHIFTS_VOL,
    min_stress_iv: object = _DEFAULT_MIN_STRESS_IV,
) -> SpotVolLadder:
    """Fully revalue the book on a spot-shock x IV-shift grid; P&L is vs. the model value."""
    book = _book(book)
    with localcontext(_CTX):
        try:
            shocks = _axis(spot_shocks_pct, "spot_shocks_pct", _D("-99"), _D(1000))
            shifts = _axis(iv_shifts_vol, "iv_shifts_vol", _D(-1000), _D(1000))
            floor = _bounded(min_stress_iv, "min_stress_iv", _D("0.001"), _ONE)
        except OptionsTelemetryError as exc:
            raise ValueError(str(exc)) from None
        names = [u.underlying for u in book.underlyings]
        base = [_price(leg.leg.option_type, leg.leg.underlying_spot, leg.leg.strike,
                       leg.years_to_expiry, leg.leg.rate, leg.leg.carry_yield, leg.leg.iv)
                for leg in book.option_legs]
        cells = []
        for shock in shocks:
            for shift in shifts:
                pnl = dict.fromkeys(names, _ZERO)
                for leg, value in zip(book.option_legs, base):
                    raw = leg.leg
                    sigma = max(raw.iv + shift / _HUNDRED, min(raw.iv, floor))
                    spot = raw.underlying_spot * (_ONE + shock / _HUNDRED)
                    revalued = _price(raw.option_type, spot, raw.strike, leg.years_to_expiry,
                                      raw.rate, raw.carry_yield, sigma)
                    pnl[raw.underlying] += (revalued - value) * leg.quantity_units
                for perp in book.perp_legs:
                    pnl[perp.underlying] += perp.quantity * perp.mark_price * shock / _HUNDRED
                cells.append(StressCell(
                    shock, shift, sum(pnl.values(), _ZERO),
                    tuple(UnderlyingPnl(name, pnl[name]) for name in names),
                ))
        worst = min(cells, key=lambda cell: cell.pnl_usd)
        best = max(cells, key=lambda cell: cell.pnl_usd)
        convexity = []
        for cell in cells:
            if cell.iv_shift_vol == 0:
                linear = book.totals.dollar_delta_usd * cell.spot_shock_pct / _HUNDRED
                convexity.append(ConvexityPoint(cell.spot_shock_pct, linear, cell.pnl_usd - linear))
        losing = [point for point in convexity if point.convexity_pnl_usd < 0]
        bleed = min(losing, key=lambda point: point.convexity_pnl_usd) if losing else None
        below = [point for point in convexity if point.spot_shock_pct < 0]
        above = [point for point in convexity if point.spot_shock_pct > 0]
        flag = bool(below and above and below[-1].convexity_pnl_usd < 0 and above[0].convexity_pnl_usd < 0)
        return SpotVolLadder(
            shocks, shifts, floor, tuple(cells),
            worst.pnl_usd, StressScenario(worst.spot_shock_pct, worst.iv_shift_vol),
            best.pnl_usd, StressScenario(best.spot_shock_pct, best.iv_shift_vol),
            tuple(convexity), bleed, flag,
        )


# ---------------------------------------------------------------------------
# Expiry pin risk
# ---------------------------------------------------------------------------


def detect_expiry_pin_risk(book: OptionsBook) -> tuple[PinRiskAlert, ...]:
    """Flag short options close to the strike and close to expiry."""
    book = _book(book)
    alerts = []
    with localcontext(_CTX):
        for leg in book.option_legs:
            raw = leg.leg
            if raw.contracts >= 0 or leg.dte_hours > _PIN_MAX_DTE_HOURS:
                continue
            spot = raw.underlying_spot
            distance = (spot - raw.strike).copy_abs() / spot
            if distance > _PIN_MAX_DISTANCE:
                continue
            high = leg.dte_hours <= _PIN_HIGH_DTE_HOURS and distance <= _PIN_HIGH_DISTANCE
            reference = _gamma(spot, raw.strike, _GAMMA_REFERENCE_YEARS, raw.rate, raw.carry_yield, raw.iv)
            # Settled ITM a short call is short |q| units and a short put is long |q| units.
            itm_delta = leg.quantity_units if raw.option_type == CALL else -leg.quantity_units
            alerts.append(PinRiskAlert(
                raw.leg_id, raw.underlying, raw.option_type, raw.strike, raw.expiry_ms,
                leg.dte_hours, spot, distance * _HUNDRED, raw.contracts, leg.quantity_units,
                HIGH_PIN_RISK if high else WATCH_PIN_RISK,
                leg.quantity_units.copy_abs() * spot, leg.greeks.gamma, reference,
                leg.greeks.gamma / reference if reference > 0 else None,
                leg.delta_units, itm_delta, _ZERO,
                max((itm_delta - leg.delta_units).copy_abs(), leg.delta_units.copy_abs()),
            ))
    return tuple(sorted(alerts, key=lambda a: (a.severity != HIGH_PIN_RISK, a.dte_hours,
                                               a.distance_pct, a.leg_id)))


# ---------------------------------------------------------------------------
# Dynamic delta hedge planner
# ---------------------------------------------------------------------------


def _weighted(legs: Sequence[PricedOptionLeg]) -> tuple[Decimal, Decimal, Decimal]:
    weights = [leg.gamma_units_per_usd.copy_abs() for leg in legs]
    total = sum(weights, _ZERO)
    if total == 0:
        weights, total = [_ONE] * len(legs), _D(len(legs))
    sigma = sum((w * leg.leg.iv for w, leg in zip(weights, legs)), _ZERO) / total
    years = sum((w * leg.years_to_expiry for w, leg in zip(weights, legs)), _ZERO) / total
    discount = sum((w * (-leg.leg.rate * leg.years_to_expiry).exp()
                    for w, leg in zip(weights, legs)), _ZERO) / total
    return sigma, years, discount


def _client_order_id(now_ms: int, underlying: str, side: str, quantity: Decimal) -> str:
    return "dryrun-" + _sha256([SCHEMA, now_ms, underlying, side, _json_value(quantity)])[:32]


def _hedge_underlying(
    u: UnderlyingGreeks, legs: Sequence[PricedOptionLeg], instrument: HedgeInstrument | None,
    *, now_ms: int, max_age_ms: int, mandate: HedgeMandate, defcon: str,
    advisories: list[RiskAdvisory],
) -> tuple[UnderlyingHedge, DryRunHedgeOrder | None]:
    multiplier = _DEFCON_BAND_MULTIPLIER[defcon]
    net = u.net_delta_units

    def result(action, *, price=None, cost=None, sigma=None, years=None, ww=None, h0=None,
               raw_band=None, band=None, band_usd=None, capped=False, post=net, order=None):
        return UnderlyingHedge(
            u.underlying, action, net, u.dollar_delta_usd, price, cost, sigma, years,
            u.gamma_units_per_usd, ww, h0, raw_band, multiplier, band, band_usd, capped, post,
            None if order is None else order.client_order_id,
        ), order

    if instrument is None:
        if net == 0:
            return result("FLAT")
        advisories.append(RiskAdvisory("NO_HEDGE_INSTRUMENT", u.underlying, u.dollar_delta_usd, None))
        return result("BLOCKED_NO_HEDGE_INSTRUMENT")
    if now_ms - instrument.timestamp_ms > max_age_ms:
        advisories.append(RiskAdvisory("STALE_HEDGE_INSTRUMENT", u.underlying, u.dollar_delta_usd, None))
        return result("BLOCKED_STALE_HEDGE_INSTRUMENT")

    price = instrument.mark_price
    spot = u.spot if u.spot is not None else price
    cost = (instrument.taker_fee_bps + instrument.slippage_bps) / _BPS
    gamma_ra = mandate.risk_aversion_per_usd
    sigma = years = None
    ww = h0 = _ZERO
    if legs:
        sigma, years, discount = _weighted(legs)
        gamma = u.gamma_units_per_usd
        if cost > 0 and gamma != 0:
            ww = _cbrt(3 * discount * cost * spot * gamma * gamma / (2 * gamma_ra))
        if cost > 0:
            h0 = cost / (gamma_ra * spot * sigma * sigma * years)
    raw_band = ww + h0
    band = raw_band * multiplier
    capped = band * price > mandate.max_delta_band_usd
    if capped:
        band = mandate.max_delta_band_usd / price
        advisories.append(RiskAdvisory("DELTA_BAND_CAPPED", u.underlying, raw_band * multiplier * price,
                                       mandate.max_delta_band_usd))
    details = dict(price=price, cost=cost, sigma=sigma, years=years, ww=ww, h0=h0,
                   raw_band=raw_band, band=band, band_usd=band * price, capped=capped)
    if net == 0:
        return result("FLAT", **details)
    if net.copy_abs() <= band:
        return result("NO_TRADE_INSIDE_BAND", **details)

    lot = instrument.lot_size
    exposure = net.copy_abs()
    nearest_neutral = int((exposure / lot).to_integral_value(rounding=ROUND_HALF_EVEN))
    if mandate.hedge_to_center or band == 0:
        lots = nearest_neutral
    else:
        lots = int(((exposure - band) / lot).to_integral_value(rounding=ROUND_CEILING))
        if exposure - lots * lot < -band:
            lots = nearest_neutral
    if lots == 0:
        return result("SUPPRESSED_BELOW_LOT_SIZE", **details)
    quantity = lots * lot
    notional = quantity * price
    if notional < instrument.min_order_usd:
        return result("SUPPRESSED_BELOW_MIN_ORDER_USD", **details)
    side = "SELL" if net > 0 else "BUY"
    signed = -quantity if net > 0 else quantity
    post = net + signed
    perp = u.perp_delta_units
    reduces = perp != 0 and (perp > 0) != (signed > 0) and quantity <= perp.copy_abs()
    fee = notional * instrument.taker_fee_bps / _BPS
    slippage = 2 * notional * instrument.slippage_bps / _BPS
    reason = "DEFCON_1_FULL_NEUTRALIZATION" if defcon == DEFCON_1_EMERGENCY else "OUTSIDE_NO_TRADE_BAND"
    order = DryRunHedgeOrder(
        _client_order_id(now_ms, u.underlying, side, quantity), u.underlying, "PERP", side,
        quantity, lots, lot, price, notional, fee, 2 * fee, slippage, 2 * fee + slippage,
        net, post, band, reduces, reason,
    )
    action = "DEFCON_1_FULL_NEUTRALIZATION" if defcon == DEFCON_1_EMERGENCY else "HEDGE_OUTSIDE_BAND"
    return result(action, post=post, order=order, **details)


def plan_dynamic_hedge(
    book: OptionsBook, *, now_ms: int,
    instruments: Iterable[HedgeInstrument | Mapping] = (),
    mandate: HedgeMandate = HedgeMandate(), defcon: str = DEFCON_5_CALM,
) -> HedgePlan:
    """Plan dry-run perp delta hedges inside a transaction-cost no-trade band.

    Nothing is sent anywhere: orders and unwind flags are records for the
    owner to approve. Emergency unwind flags never depend on hedge instruments.
    """
    book = _book(book)
    now_ms = _integer(now_ms, "now_ms")
    if now_ms != book.now_ms:
        raise ValueError("hedge plan now_ms must match the book's pricing time")
    defcon = _defcon(defcon)
    mandate = _mandate(mandate)
    with localcontext(_CTX):
        by_underlying: dict[str, HedgeInstrument] = {}
        for raw in _rows(instruments, "instruments"):
            instrument = _instrument(raw, now_ms)
            if by_underlying.setdefault(instrument.underlying, instrument) != instrument:
                raise OptionsTelemetryError("duplicate hedge instrument for one underlying")
        advisories: list[RiskAdvisory] = []
        hedges, orders = [], []
        for u in book.underlyings:
            legs = [leg for leg in book.option_legs if leg.leg.underlying == u.underlying]
            hedge, order = _hedge_underlying(
                u, legs, by_underlying.get(u.underlying), now_ms=now_ms, max_age_ms=book.max_age_ms,
                mandate=mandate, defcon=defcon, advisories=advisories,
            )
            hedges.append(hedge)
            if order is not None:
                orders.append(order)

        totals = book.totals
        if totals.dollar_vega_1vol_usd.copy_abs() > mandate.max_abs_dollar_vega_usd:
            advisories.append(RiskAdvisory("VEGA_LIMIT_BREACH", "BOOK", totals.dollar_vega_1vol_usd,
                                           mandate.max_abs_dollar_vega_usd))
        if totals.dollar_gamma_1pct_usd < -mandate.max_short_dollar_gamma_1pct_usd:
            advisories.append(RiskAdvisory("SHORT_GAMMA_BREACH", "BOOK", totals.dollar_gamma_1pct_usd,
                                           -mandate.max_short_dollar_gamma_1pct_usd))
        if defcon == DEFCON_2_SEVERE:
            advisories.append(RiskAdvisory("DEFCON_2_NEW_SHORT_GAMMA_BANNED", "BOOK", None, None))
        unwinds = []
        if defcon == DEFCON_1_EMERGENCY:
            for leg in book.option_legs:
                raw = leg.leg
                if raw.contracts < 0:
                    unwinds.append(UnwindFlag(
                        raw.leg_id, raw.underlying, raw.option_type, raw.strike, raw.expiry_ms,
                        raw.contracts, -raw.contracts, "BUY_TO_CLOSE", raw.mark_price_usd,
                        -leg.quantity_units * raw.mark_price_usd, leg.dollar_gamma_1pct_usd,
                        "DEFCON_1_EMERGENCY_SHORT_GAMMA_UNWIND",
                    ))
            if unwinds:
                advisories.append(RiskAdvisory("DEFCON_1_EMERGENCY_UNWIND", "BOOK", None, None))
        return HedgePlan(
            now_ms, defcon, _DEFCON_BAND_MULTIPLIER[defcon],
            defcon not in (DEFCON_2_SEVERE, DEFCON_1_EMERGENCY),
            tuple(hedges), tuple(orders),
            tuple(sorted(unwinds, key=lambda f: (f.dollar_gamma_1pct_usd, f.leg_id))),
            tuple(sorted(advisories, key=lambda a: (a.code, a.scope))),
        )


def screen_option_trade(*, existing_contracts: object, trade_contracts: object,
                        defcon: str = DEFCON_5_CALM) -> OptionTradeScreen:
    """Gate a proposed option trade: at DEFCON 2 and 1 no trade may add short gamma.

    Buying, and selling that only closes an existing long, never add short
    gamma and are always allowed. A sale that closes a long and then goes
    short is judged as a whole, so it is blocked; the closing part alone is not.
    """
    defcon = _defcon(defcon)
    with localcontext(_CTX):
        existing = _bounded(existing_contracts, "existing_contracts", _D("-1e9"), _D("1e9"))
        trade = _bounded(trade_contracts, "trade_contracts", _D("-1e9"), _D("1e9"))
        result = existing + trade
        adds_short = max(-result, _ZERO) > max(-existing, _ZERO)
        if adds_short and defcon in (DEFCON_2_SEVERE, DEFCON_1_EMERGENCY):
            return OptionTradeScreen(False, True, result, "BLOCKED_DEFCON_NEW_SHORT_GAMMA")
        reduces = result.copy_abs() < existing.copy_abs() and result * existing >= 0
        return OptionTradeScreen(True, adds_short, result,
                                 "ALLOWED_RISK_REDUCTION" if reduces else "ALLOWED")


# ---------------------------------------------------------------------------
# Wave 30-B opt-in cross-asset event-risk overlay hooks (100% backwards-compatible)
# ---------------------------------------------------------------------------

_DEFCON_SEVERITY = {
    DEFCON_5_CALM: 5,
    DEFCON_4_GUARDED: 4,
    DEFCON_3_ELEVATED: 3,
    DEFCON_2_SEVERE: 2,
    DEFCON_1_EMERGENCY: 1,
}
_VALID_MESH_ACTION_MODES = frozenset({"NORMAL", "REDUCE_ONLY", "HALT", "FLATTEN"})
_VALID_BOX_STRESS_REGIMES = frozenset({
    "NORMAL", "ELEVATED", "STRESS", "CRISIS", "UNKNOWN_FAIL_CLOSED",
})


def _more_severe_defcon(left: str, right: str) -> str:
    return left if _DEFCON_SEVERITY[left] <= _DEFCON_SEVERITY[right] else right


def _validate_mesh_action_mode(action_mode: object) -> str:
    if not isinstance(action_mode, str) or action_mode not in _VALID_MESH_ACTION_MODES:
        raise ValueError("unknown action_mode")
    return action_mode


def _validate_box_stress_regime(regime: object) -> str:
    if not isinstance(regime, str) or regime not in _VALID_BOX_STRESS_REGIMES:
        raise ValueError("unknown box_stress_regime")
    return regime


def screen_event_conditioned_option_trade(
    *,
    existing_contracts: object,
    trade_contracts: object,
    defcon: str = DEFCON_5_CALM,
    pre_event_tail_alert: bool = False,
    box_stress_regime: str = "NORMAL",
    action_mode: str = "NORMAL",
) -> OptionTradeScreen:
    """Opt-in Wave 30-B trade screen: block new short gamma on event/box alerts; never block reductions."""
    defcon = _defcon(defcon)
    mode = _validate_mesh_action_mode(action_mode)
    regime = _validate_box_stress_regime(box_stress_regime)
    if type(pre_event_tail_alert) is not bool:
        raise ValueError("pre_event_tail_alert must be bool")
    with localcontext(_CTX):
        existing = _bounded(existing_contracts, "existing_contracts", _D("-1e9"), _D("1e9"))
        trade = _bounded(trade_contracts, "trade_contracts", _D("-1e9"), _D("1e9"))
        result = existing + trade
        adds_short = max(-result, _ZERO) > max(-existing, _ZERO)
        reduces = result.copy_abs() < existing.copy_abs() and result * existing >= 0
        if reduces:
            return OptionTradeScreen(True, False, result, "ALLOWED_RISK_REDUCTION_EXEMPT")
        if mode in ("REDUCE_ONLY", "HALT", "FLATTEN"):
            if trade == _ZERO:
                return OptionTradeScreen(True, False, result, "ALLOWED_NOOP")
            return OptionTradeScreen(False, adds_short, result, f"BLOCKED_{mode}_NEW_RISK")
        eff_defcon = defcon
        if pre_event_tail_alert or regime in ("STRESS", "UNKNOWN_FAIL_CLOSED"):
            eff_defcon = _more_severe_defcon(eff_defcon, DEFCON_2_SEVERE)
        if regime == "CRISIS":
            eff_defcon = DEFCON_1_EMERGENCY
        return screen_option_trade(
            existing_contracts=existing, trade_contracts=trade, defcon=eff_defcon,
        )


def apply_event_risk_overlay_to_hedge_plan(
    book: OptionsBook,
    *,
    now_ms: int,
    instruments: Iterable[HedgeInstrument | Mapping] = (),
    mandate: HedgeMandate = HedgeMandate(),
    defcon: str = DEFCON_5_CALM,
    event_entropy_score: object = _ZERO,
    pre_event_tail_alert: bool = False,
    vol_collapse_detected: bool = False,
    box_stress_regime: str = "NORMAL",
    action_mode: str = "NORMAL",
) -> dict:
    """Opt-in Wave 30-B hook: condition delta hedge band, OTM tail-hedge lock, and VRP timing."""
    book = _book(book)
    now_ms = _integer(now_ms, "now_ms")
    defcon = _defcon(defcon)
    mandate = _mandate(mandate)
    mode = _validate_mesh_action_mode(action_mode)
    regime = _validate_box_stress_regime(box_stress_regime)
    if type(pre_event_tail_alert) is not bool or type(vol_collapse_detected) is not bool:
        raise ValueError("boolean event flags required")

    with localcontext(_CTX):
        entropy = _bounded(event_entropy_score, "event_entropy_score", _ZERO, _ONE)
        eff_defcon = defcon
        if regime == "CRISIS" or mode == "FLATTEN":
            eff_defcon = DEFCON_1_EMERGENCY
        elif pre_event_tail_alert or regime in ("STRESS", "UNKNOWN_FAIL_CLOSED"):
            eff_defcon = _more_severe_defcon(eff_defcon, DEFCON_2_SEVERE)
        elif entropy >= _D("0.55") or regime == "ELEVATED":
            eff_defcon = _more_severe_defcon(eff_defcon, DEFCON_3_ELEVATED)

        plan = plan_dynamic_hedge(
            book, now_ms=now_ms, instruments=instruments, mandate=mandate, defcon=eff_defcon,
        )
        otm_tail_hedge_lock = pre_event_tail_alert or eff_defcon in (DEFCON_2_SEVERE, DEFCON_1_EMERGENCY)
        pause_short_vol_vrp = (
            otm_tail_hedge_lock
            or regime in ("STRESS", "CRISIS", "UNKNOWN_FAIL_CLOSED")
            or mode in ("REDUCE_ONLY", "HALT", "FLATTEN")
        )
        vrp_reenable_wing_hedged = (
            vol_collapse_detected
            and not pause_short_vol_vrp
            and entropy < _D("0.45")
            and regime == "NORMAL"
            and mode == "NORMAL"
        )

        short_gamma_abs = max(_ZERO, -book.totals.dollar_gamma_1pct_usd)
        short_vega_abs = max(_ZERO, -book.totals.dollar_vega_1vol_usd)
        recommended_wing_delta = _D("0.12")
        recommended_tail_notional = (
            short_gamma_abs * _D("10") + short_vega_abs * _D("2")
            if otm_tail_hedge_lock else _ZERO
        )
        tail_directive = {
            "lock_otm_tail_hedges": otm_tail_hedge_lock,
            "target_wing_delta": recommended_wing_delta,
            "reference_tail_hedge_budget_usd": recommended_tail_notional,
            "reason": (
                "PRE_EVENT_HIGH_ENTROPY_TAIL_HEDGE_LOCK"
                if pre_event_tail_alert
                else (f"BOX_STRESS_{regime}_TAIL_HEDGE_LOCK" if otm_tail_hedge_lock else "CALM_NO_TAIL_LOCK")
            ),
            "dry_run_only": True,
            "requires_owner_approval": True,
        }

    return {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "now_ms": now_ms,
        "action_mode": mode,
        "base_defcon": defcon,
        "effective_defcon": eff_defcon,
        "event_entropy_score": entropy,
        "pre_event_tail_alert": pre_event_tail_alert,
        "vol_collapse_detected": vol_collapse_detected,
        "box_stress_regime": regime,
        "otm_tail_hedge_lock": otm_tail_hedge_lock,
        "otm_tail_hedge_directive": tail_directive,
        "pause_short_vol_vrp": pause_short_vol_vrp,
        "vrp_reenable_wing_hedged": vrp_reenable_wing_hedged,
        "risk_reduction_unblocked": True,
        "hedge_plan": plan,
        "dry_run_only": True,
        "requires_owner_approval": True,
    }


# ---------------------------------------------------------------------------
# Snapshot, verification, causal replay and CLI
# ---------------------------------------------------------------------------


def _json_value(value: object) -> object:
    if isinstance(value, Decimal):
        with localcontext(_JSON_CTX):
            rounded = _JSON_SIGNIFICANT.plus(value.quantize(_JSON_QUANTUM))
        if not rounded:
            return "0"
        text = format(rounded, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    return value


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=True, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("ascii")


def _sha256(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


_SNAPSHOT_FIELDS = frozenset({
    "schema", "paper_shadow_only", "live_order_capable", "three_plane_isolated", "now_ms",
    "defcon", "summary", "underlyings", "spot_vol_matrix", "pin_risk_alerts", "hedge_plan",
    "risk_warnings", "content_sha256",
})


def _build(option_legs, perp_legs, instruments, *, now_ms: int, defcon: str, mandate: HedgeMandate,
           max_age_ms: int) -> tuple[dict, OptionsBook | None]:
    now_ms = _integer(now_ms, "now_ms")
    max_age_ms = _integer(max_age_ms, "max_age_ms")
    defcon = _defcon(defcon)
    mandate = _mandate(mandate)
    warnings: set[str] = set()
    book = ladder = None
    pins: tuple[PinRiskAlert, ...] = ()
    try:
        book = aggregate_options_book(option_legs, perp_legs, now_ms=now_ms, max_age_ms=max_age_ms)
        ladder = compute_spot_vol_ladder(book)
        pins = detect_expiry_pin_risk(book)
        plan = plan_dynamic_hedge(book, now_ms=now_ms, instruments=instruments, mandate=mandate,
                                  defcon=defcon)
    except OptionsTelemetryError:
        book = ladder = None
        pins = ()
        # Fail closed: no Greeks, no hedge and no new short gamma until inputs are clean.
        plan = HedgePlan(now_ms, defcon, _DEFCON_BAND_MULTIPLIER[defcon], False, (), (), (),
                         (RiskAdvisory("INVALID_TELEMETRY", "BOOK", None, None),))
        warnings.update(("INVALID_TELEMETRY", "MANUAL_RISK_REVIEW_REQUIRED"))
    else:
        if not book.option_legs and not book.perp_legs:
            warnings.add("MISSING_TELEMETRY")
        if ladder.short_gamma_convexity_flag:
            warnings.add("SHORT_GAMMA_CONVEXITY")
    warnings.update(alert.severity for alert in pins)
    warnings.update(advisory.code for advisory in plan.advisories)

    underlyings = []
    if book is not None:
        for u in book.underlyings:
            underlyings.append({
                **asdict(u),
                "option_legs": [asdict(leg) for leg in book.option_legs if leg.leg.underlying == u.underlying],
                "perp_legs": [asdict(perp) for perp in book.perp_legs if perp.underlying == u.underlying],
            })
    totals = asdict(book.totals) if book is not None else None
    summary = {
        "telemetry_valid": book is not None,
        "option_leg_count": len(book.option_legs) if book else 0,
        "perp_leg_count": len(book.perp_legs) if book else 0,
        "underlying_count": len(book.underlyings) if book else 0,
        "totals": totals,
        "worst_case_pnl_usd": ladder.worst_case_pnl_usd if ladder else None,
        "worst_case_scenario": asdict(ladder.worst_case_scenario) if ladder else None,
        "short_gamma_convexity_flag": ladder.short_gamma_convexity_flag if ladder else None,
        "high_pin_risk_count": sum(alert.severity == HIGH_PIN_RISK for alert in pins),
        "watch_pin_risk_count": sum(alert.severity == WATCH_PIN_RISK for alert in pins),
        "hedge_order_count": len(plan.orders),
        "unwind_flag_count": len(plan.unwind_flags),
        "new_short_gamma_allowed": plan.new_short_gamma_allowed,
    }
    payload = _json_value({
        "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "three_plane_isolated": THREE_PLANE_ISOLATED,
        "now_ms": now_ms, "defcon": defcon, "summary": summary, "underlyings": underlyings,
        "spot_vol_matrix": asdict(ladder) if ladder else None,
        "pin_risk_alerts": [asdict(alert) for alert in pins],
        "hedge_plan": asdict(plan), "risk_warnings": sorted(warnings),
    })
    return {**payload, "content_sha256": _sha256(payload)}, book


def build_options_hedger_snapshot(
    option_legs: Iterable[OptionPositionLeg | Mapping],
    perp_legs: Iterable[PerpDeltaLeg | Mapping] = (),
    instruments: Iterable[HedgeInstrument | Mapping] = (),
    *, now_ms: int, defcon: str = DEFCON_5_CALM, mandate: HedgeMandate = HedgeMandate(),
    max_age_ms: int = _DEFAULT_MAX_AGE_MS,
) -> dict:
    """Build the canonical, hash-sealed paper snapshot.

    Malformed or stale legs, or a malformed hedge instrument, degrade to a
    snapshot with no Greeks, no hedge orders and ``INVALID_TELEMETRY`` (a merely
    stale instrument blocks only its underlying). Secret or customer fields raise
    ``ThreePlaneIsolationError`` instead, so they never reach an output.
    """
    return _build(option_legs, perp_legs, instruments, now_ms=now_ms, defcon=defcon,
                  mandate=mandate, max_age_ms=max_age_ms)[0]


def verify_options_hedger_snapshot(snapshot: object) -> bool:
    """Check the paper-only schema, dry-run flags and the canonical SHA-256 digest."""
    if not isinstance(snapshot, Mapping) or snapshot.keys() != _SNAPSHOT_FIELDS:
        return False
    plan = snapshot["hedge_plan"]
    if (snapshot["schema"] != SCHEMA or snapshot["paper_shadow_only"] is not True
            or snapshot["live_order_capable"] is not False
            or snapshot["three_plane_isolated"] is not True
            or type(snapshot["now_ms"]) is not int
            or not isinstance(snapshot["defcon"], str)
            or snapshot["defcon"] not in _DEFCON_BAND_MULTIPLIER
            or not isinstance(snapshot["summary"], dict) or not isinstance(plan, dict)
            or not isinstance(snapshot["spot_vol_matrix"], (dict, type(None)))
            or any(not isinstance(snapshot[key], list)
                   for key in ("underlyings", "pin_risk_alerts", "risk_warnings"))):
        return False
    orders, unwinds = plan.get("orders"), plan.get("unwind_flags")
    if not isinstance(orders, list) or not isinstance(unwinds, list) or any(
            not isinstance(item, dict) or item.get("dry_run_only") is not True
            or item.get("requires_owner_approval") is not True for item in [plan, *orders, *unwinds]):
        return False
    expected = snapshot["content_sha256"]
    if not isinstance(expected, str) or re.fullmatch("[0-9a-f]{64}", expected) is None:
        return False
    payload = dict(snapshot)
    del payload["content_sha256"]
    try:
        _check_keys(payload)
        content = _canonical_bytes(payload)
    except (TypeError, ValueError, RecursionError):
        return False
    return not _ADDRESS.search(content.decode("ascii")) and hmac.compare_digest(
        expected, hashlib.sha256(content).hexdigest(),
    )


_FRAME_FIELDS = frozenset({"now_ms", "option_legs", "perp_legs", "instruments"})


def options_hedger_digest_series(
    frames: Iterable[Mapping], *, max_age_ms: int = _DEFAULT_MAX_AGE_MS,
    mandate: HedgeMandate = HedgeMandate(), defcon: str = DEFCON_5_CALM,
) -> list[int]:
    """Hash one chained snapshot per arriving frame.

    A frame is ``{"now_ms", "option_legs", "perp_legs"?, "instruments"?}``.
    Each digest covers that frame's sealed snapshot, the previous valid digest
    and the largest IV move (vol points) of legs seen in the previous valid
    frame, so it depends only on the frames received so far. A malformed,
    stale or non-advancing frame yields a fixed unavailable-data digest and
    leaves the chain untouched. Digests are 256-bit ints for the replay harness.
    """
    max_age_ms = _integer(max_age_ms, "max_age_ms")
    defcon = _defcon(defcon)
    mandate = _mandate(mandate)
    unavailable = int(_sha256({"schema": SCHEMA, "risk_warnings": ["INVALID_REPLAY_FRAME"]}), 16)
    digests = []
    last_now = -1
    chain = "0" * 64
    previous_iv: dict[str, Decimal] = {}
    for frame in frames:
        _check_keys(frame)
        try:
            if not isinstance(frame, Mapping) or not {"now_ms", "option_legs"} <= frame.keys() <= _FRAME_FIELDS:
                raise OptionsTelemetryError("invalid replay frame")
            now = _integer(frame["now_ms"], "now_ms", last_now + 1)
            snapshot, book = _build(
                frame["option_legs"], frame.get("perp_legs", ()), frame.get("instruments", ()),
                now_ms=now, defcon=defcon, mandate=mandate, max_age_ms=max_age_ms,
            )
            if book is None:
                raise OptionsTelemetryError("invalid replay frame telemetry")
        except OptionsTelemetryError:
            digests.append(unavailable)
            continue
        ivs = {leg.leg.leg_id: leg.leg.iv for leg in book.option_legs}
        with localcontext(_CTX):
            moves = [(ivs[key] - previous_iv[key]).copy_abs() * _HUNDRED for key in ivs if key in previous_iv]
        chain = _sha256({
            "content_sha256": snapshot["content_sha256"], "previous_digest": chain, "now_ms": now,
            "max_abs_iv_change_vol": _json_value(max(moves)) if moves else None,
        })
        digests.append(int(chain, 16))
        last_now = now
        previous_iv = ivs
    return digests


def _offline_sample() -> dict:
    now = 1_767_355_200_000  # Friday 2026-01-02 12:00 UTC.
    seen = now - 1_000

    def leg(leg_id, underlying, kind, strike, hours, contracts, iv, spot, mark):
        return OptionPositionLeg(leg_id, underlying, kind, _D(strike), now + hours * _HOUR_MS,
                                 _D(contracts), _ONE, _D(iv), _D(spot), _D("0.04"), _D("0.02"),
                                 _D(mark), seen)

    options = [
        leg("btc-20260103-c100000-short", "BTC", CALL, "100000", 20, "-5", "0.55", "100000", "1060"),
        leg("btc-20260130-p90000-long", "BTC", PUT, "90000", 668, "3", "0.62", "100000", "1650"),
        leg("btc-20260130-c110000-short", "BTC", CALL, "110000", 668, "-4", "0.58", "100000", "2950"),
        leg("eth-20260109-p3900-short", "ETH", PUT, "3900", 164, "-50", "0.70", "4000", "95"),
    ]
    perps = [PerpDeltaLeg("btc-perp-hedge", "BTC", _D("2"), _D("100020"), seen)]
    instruments = [
        HedgeInstrument("BTC", _D("0.001"), _D("4.5"), _D("2"), _D("100020"), seen),
        HedgeInstrument("ETH", _D("0.01"), _D("4.5"), _D("2"), _D("4001"), seen),
    ]
    return build_options_hedger_snapshot(options, perps, instruments, now_ms=now)


def _write_snapshot(path: Path, snapshot: Mapping) -> None:
    content = _canonical_bytes(snapshot) + b"\n"
    temporary = None
    try:
        with NamedTemporaryFile(mode="wb", dir=path.parent, prefix=f".{path.name}.",
                                suffix=".tmp", delete=False) as file:
            temporary = Path(file.name)
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the offline options hedger sample snapshot.")
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    _write_snapshot(args.out, _offline_sample())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
