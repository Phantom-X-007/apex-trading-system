"""Offline, as-of-time research for two-leg funding and basis carry.

Quote timestamps are UTC milliseconds at which the input became available.
Positive funding is paid by longs. APR is period rate times 8,760 hours
divided by cadence, in percentage points. Basis is (mark / spot - 1),
annualized over time to delivery for futures and one funding period as a
comparison proxy for perps. The 1/8/24/168-hour EWMAs use elapsed-time
half-lives on annualized rates. Seven-day population volatility uses
hour-normalized observations and scales by sqrt(8,760 * latest cadence);
sign flips compare consecutive nonzero observations.

Carry uses a common USD hedge notional for sizing both legs. Dated convergence
uses the entry price difference divided by the spot or perp hedge price,
held to delivery. Funding and borrow are
projected at the current rates. Both legs pay taker fees plus 1–10 bps each
way inside observed 10 bps depth. Spot book and fees can be supplied
separately, otherwise the quote's shared estimates apply. A research margin
schedule reserves 100% cash for long spot and 20% initial/5% maintenance
for other legs. Each leg independently adds 30% wick capital by default
and tops up when modeled maintenance at the stressed mark calls for more.
Net APR divides by the sum of both legs' reserves and amortizes round-trip
costs over the holding term. Breakeven divides friction by positive
pre-friction carry after borrow, funding volatility and ADL haircuts.
These are paper sizing and stress assumptions, with no account margin reads.

Portfolio gross counts each leg. Concentration limits are shares of the
DEFCON-scaled gross budget, leaving unused dollars available as cash.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import Context, Decimal, InvalidOperation, ROUND_DOWN, localcontext
from itertools import combinations
from pathlib import Path
from tempfile import NamedTemporaryFile


PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.funding_basis.v1"

_D = Decimal
_ZERO = _D(0)
_ONE = _D(1)
_CENT = _D("0.01")
_HOURS_YEAR = 8760
_HOUR_MS = 3_600_000
_DAY_MS = 24 * _HOUR_MS
_WINDOW_MS = 7 * _DAY_MS
_HALF_LIVES = (1, 8, 24, 168)
_DEFAULT_MAX_AGE_MS = 300_000
_DECIMAL_CONTEXT = Context(prec=50)
_ADL_HIGH = _D("0.70")
# The research brief uses 4% per hour. GROUND_TRUTH records a binding 0.5%
# cap for native perps and distinguishes builder markets by their dex prefix.
_HL_RESEARCH_CAP = _D("0.04")
_HL_NATIVE_CAP = _D("0.005")
_ADDRESS = re.compile(r"0x[a-f0-9]{40}", re.IGNORECASE)
_MASKED_ADDRESS = re.compile(r"\[redacted\]-[a-f0-9]{16}", re.IGNORECASE)
_FORBIDDEN_KEYS = {
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization", "authtoken",
    "bearertoken", "clientsecret", "credential", "credentials", "key", "mnemonic",
    "passphrase", "password", "private", "privatekey", "refreshtoken", "secret",
    "secretkey", "seedphrase", "signingkey", "token", "walletkey", "walletprivatekey",
}

DEFCON_5_CALM = "DEFCON_5_CALM"
DEFCON_4_GUARDED = "DEFCON_4_GUARDED"
DEFCON_3_ELEVATED = "DEFCON_3_ELEVATED"
DEFCON_2_SEVERE = "DEFCON_2_SEVERE"
DEFCON_1_EMERGENCY = "DEFCON_1_EMERGENCY"
_DEFCON_SCALE = {
    DEFCON_5_CALM: _ONE,
    DEFCON_4_GUARDED: _D("0.75"),
    DEFCON_3_ELEVATED: _D("0.50"),
    DEFCON_2_SEVERE: _D("0.25"),
    DEFCON_1_EMERGENCY: _ZERO,
}


class _TelemetryError(ValueError):
    """Malformed market input that can veto entries without blocking reductions."""


@dataclass(frozen=True)
class VenueFundingQuote:
    venue: str
    symbol: str
    cadence_hours: int
    funding_rate_per_period: Decimal
    mark_price: Decimal
    index_price: Decimal
    spot_price: Decimal
    open_interest_usd: Decimal
    l2_depth_10bps_usd: Decimal
    maker_fee_bps: Decimal
    taker_fee_bps: Decimal
    borrow_apr_pct: Decimal
    adl_quantile: Decimal
    timestamp_ms: int
    maturity_ms: int | None = None
    spot_l2_depth_10bps_usd: Decimal | None = None
    spot_taker_fee_bps: Decimal | None = None


@dataclass(frozen=True)
class FundingSurface:
    quote: VenueFundingQuote
    as_of_ms: int
    fresh_until_ms: int
    funding_apr_pct: Decimal
    basis_bps: Decimal
    basis_annualized_pct: Decimal | None
    hours_to_maturity: Decimal | None
    ewma_funding_apr_pct: Mapping[int, Decimal]
    realized_funding_vol_pct: Decimal | None
    negative_rate_probability: Decimal | None
    sign_flip_probability: Decimal | None
    funding_samples: int
    utc_weekend: bool
    low_liquidity: bool
    carry_hazard: bool
    adl_high: bool
    rejection_reasons: tuple[str, ...]


@dataclass(frozen=True)
class CarryLeg:
    venue: str
    kind: str
    side: str
    maturity_ms: int | None
    isolated_margin_usd: Decimal
    wick_buffer_usd: Decimal
    liquidation_buffer_pct: Decimal


@dataclass(frozen=True)
class CarryOpportunity:
    opportunity_id: str
    archetype: str
    symbol: str
    legs: tuple[CarryLeg, CarryLeg]
    as_of_ms: int
    fresh_until_ms: int
    recommended_notional_usd: Decimal
    holding_hours: Decimal
    total_deployed_capital_usd: Decimal
    gross_apr_pct: Decimal | None
    borrow_apr_pct: Decimal
    funding_vol_haircut_apr_pct: Decimal | None
    adl_penalty_apr_pct: Decimal
    round_trip_fee_usd: Decimal
    round_trip_slippage_usd: Decimal | None
    round_trip_friction_usd: Decimal | None
    net_apr_pct: Decimal | None
    breakeven_hours: Decimal | None
    carry_to_vol_ratio: Decimal | None
    liquidation_buffer_pct: Decimal
    eligible: bool
    rejection_reasons: tuple[str, ...]
    risk_warnings: tuple[str, ...]


@dataclass(frozen=True)
class AllocationLimits:
    max_gross_carry_usd: Decimal = _D(10_000)
    max_asset_share: Decimal = _ONE
    max_venue_share: Decimal = _ONE
    min_net_apr_pct: Decimal = _ZERO
    max_breakeven_hours: Decimal = _D(168)
    min_liquidation_buffer_pct: Decimal = _D(30)


@dataclass(frozen=True)
class CarryPosition:
    """Unsigned per-leg USD notional. The opportunity ID fixes direction."""

    opportunity_id: str
    symbol: str
    venues: tuple[str, str]
    notional_usd: Decimal


@dataclass(frozen=True)
class CarryAllocation:
    opportunity_id: str
    symbol: str
    venues: tuple[str, str]
    current_notional_usd: Decimal
    target_notional_usd: Decimal
    delta_notional_usd: Decimal
    reduce_only: bool


@dataclass(frozen=True)
class CarryPortfolio:
    defcon: str
    gross_budget_usd: Decimal
    gross_target_usd: Decimal
    unallocated_gross_usd: Decimal
    asset_gross_usd: Mapping[str, Decimal]
    venue_gross_usd: Mapping[str, Decimal]
    allocations: tuple[CarryAllocation, ...]
    risk_warnings: tuple[str, ...]


def _decimal(value: object, name: str) -> Decimal:
    if type(value) not in (Decimal, str, int):
        raise _TelemetryError(f"{name} must be Decimal, integer, or a decimal string")
    try:
        value = _D(value)
    except InvalidOperation:
        raise _TelemetryError(f"{name} must be finite decimal data") from None
    # A bounded representation prevents pathological exponents in arithmetic and JSON.
    if (not value.is_finite() or len(value.as_tuple().digits) > 30
            or not -30 <= value.as_tuple().exponent <= 20 or value.adjusted() > 20):
        raise _TelemetryError(f"{name} must be finite decimal data within supported precision")
    return value


def _bounded(value: object, name: str, low: Decimal, high: Decimal) -> Decimal:
    value = _decimal(value, name)
    if not low <= value <= high:
        raise _TelemetryError(f"{name} is out of range")
    return value


def _integer(value: object, name: str, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value <= 2**63 - 1:
        raise _TelemetryError(f"{name} must be an integer in the supported range")
    return value


def _label(value: object, name: str, *, lower: bool = False) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > 160
            or any(not char.isprintable() for char in value)):
        raise _TelemetryError(f"{name} must be a printable identifier")
    value = value.strip()
    value = value.lower() if lower else value.upper()
    value = _ADDRESS.sub(
        lambda match: "[redacted]-" + hashlib.sha256(match[0].lower().encode("ascii")).hexdigest()[:16],
        value,
    )
    return _MASKED_ADDRESS.sub(lambda match: match[0].lower(), value)


def _check_keys(value: object) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str) and re.sub(r"[^a-z0-9]", "", key.lower()) in _FORBIDDEN_KEYS:
                raise ValueError("forbidden key in funding basis payload")
            _check_keys(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_keys(item)


def _quote(raw: VenueFundingQuote | Mapping, now_ms: int) -> VenueFundingQuote:
    if isinstance(raw, Mapping):
        _check_keys(raw)
        try:
            raw = VenueFundingQuote(**raw)
        except TypeError:
            raise _TelemetryError("quote fields are missing or unexpected") from None
    if not isinstance(raw, VenueFundingQuote):
        raise _TelemetryError("observation must be a venue funding quote")
    venue = _label(raw.venue, "venue", lower=True)
    if venue == "hl":
        venue = "hyperliquid"
    symbol = _label(raw.symbol, "symbol")
    timestamp = _integer(raw.timestamp_ms, "timestamp_ms")
    if timestamp > now_ms:
        raise _TelemetryError("quote is not available at now_ms")
    cadence = _integer(raw.cadence_hours, "cadence_hours", 1)
    if 24 % cadence or (venue == "hyperliquid" and cadence != 1 and raw.maturity_ms is None):
        raise _TelemetryError("unsupported venue funding cadence")
    maturity = None if raw.maturity_ms is None else _integer(raw.maturity_ms, "maturity_ms", 1)
    rate = _decimal(raw.funding_rate_per_period, "funding_rate_per_period")
    if (maturity is not None and rate != 0) or (
        venue == "hyperliquid" and rate.copy_abs() > _HL_RESEARCH_CAP
    ):
        raise _TelemetryError("funding rate is incompatible with the instrument")
    prices = [_decimal(getattr(raw, name), name) for name in ("mark_price", "index_price", "spot_price")]
    if min(prices) <= 0:
        raise _TelemetryError("mark, index, and spot prices must be positive")
    ceiling = _D("1e20")
    return VenueFundingQuote(
        venue, symbol, cadence, rate, *prices,
        _bounded(raw.open_interest_usd, "open_interest_usd", _ZERO, ceiling),
        _bounded(raw.l2_depth_10bps_usd, "l2_depth_10bps_usd", _ZERO, ceiling),
        _bounded(raw.maker_fee_bps, "maker_fee_bps", -_D(1000), _D(1000)),
        _bounded(raw.taker_fee_bps, "taker_fee_bps", _ZERO, _D(1000)),
        _bounded(raw.borrow_apr_pct, "borrow_apr_pct", _ZERO, ceiling),
        _bounded(raw.adl_quantile, "adl_quantile", _ZERO, _ONE),
        timestamp, maturity,
        None if raw.spot_l2_depth_10bps_usd is None else
        _bounded(raw.spot_l2_depth_10bps_usd, "spot_l2_depth_10bps_usd", _ZERO, ceiling),
        None if raw.spot_taker_fee_bps is None else
        _bounded(raw.spot_taker_fee_bps, "spot_taker_fee_bps", _ZERO, _D(1000)),
    )


def _observations(observations: Iterable, now_ms: int) -> list[VenueFundingQuote]:
    if not isinstance(observations, Iterable) or isinstance(observations, (Mapping, str, bytes)):
        raise _TelemetryError("quotes must be an iterable of observations")
    return [_quote(raw, now_ms) for raw in observations]


def _instrument(quote: VenueFundingQuote) -> tuple[str, str, int]:
    return quote.symbol, quote.venue, quote.maturity_ms or 0


def _funding_statistics(
    history: Sequence[VenueFundingQuote], cadence_hours: int,
) -> tuple[dict[int, Decimal], Decimal | None, Decimal, Decimal | None]:
    hourly = [q.funding_rate_per_period / q.cadence_hours for q in history]
    ewm = dict.fromkeys(_HALF_LIVES, hourly[0])
    for previous, current, rate in zip(history, history[1:], hourly[1:]):
        elapsed_hours = _D(current.timestamp_ms - previous.timestamp_ms) / _HOUR_MS
        for hours in _HALF_LIVES:
            retention = _D(2) ** (-elapsed_hours / hours)
            ewm[hours] = ewm[hours] * retention + rate * (_ONE - retention)
    count = len(history)
    volatility = None
    if count >= 2:
        mean = sum(hourly) / count
        variance = sum((rate - mean) ** 2 for rate in hourly) / count
        volatility = variance.sqrt() * _D(_HOURS_YEAR * cadence_hours).sqrt() * 100
    signs = [rate > 0 for rate in hourly if rate]
    flips = None
    if len(signs) >= 2:
        flips = _D(sum(a != b for a, b in zip(signs, signs[1:]))) / (len(signs) - 1)
    negative = _D(sum(rate < 0 for rate in hourly)) / count
    return {hours: rate * (_HOURS_YEAR * 100) for hours, rate in ewm.items()}, volatility, negative, flips


def analyze_funding_surface(
    observations: Iterable[VenueFundingQuote | Mapping],
    *,
    now_ms: int,
    max_quote_age_ms: int = _DEFAULT_MAX_AGE_MS,
    min_depth_usd: Decimal = _D(10_000),
) -> list[FundingSurface]:
    """Analyze the latest quote per instrument with trailing, normalized funding history."""
    now_ms = _integer(now_ms, "now_ms")
    max_quote_age_ms = _integer(max_quote_age_ms, "max_quote_age_ms")
    groups: dict[tuple, dict[int, VenueFundingQuote]] = defaultdict(dict)
    with localcontext(_DECIMAL_CONTEXT):
        min_depth = _bounded(min_depth_usd, "min_depth_usd", _ZERO, _D("1e20"))
        for q in _observations(observations, now_ms):
            existing = groups[_instrument(q)].setdefault(q.timestamp_ms, q)
            if existing != q:
                raise _TelemetryError("conflicting quotes for the same instrument and timestamp")
        return [
            _surface(sorted(group.values(), key=lambda q: q.timestamp_ms),
                     now_ms, max_quote_age_ms, min_depth)
            for _, group in sorted(groups.items())
        ]


def _surface(
    history: Sequence[VenueFundingQuote], now: int, max_age: int, min_depth: Decimal,
) -> FundingSurface:
    q = history[-1]
    basis = (q.mark_price - q.spot_price) / q.spot_price
    expiry_hours = None
    reasons = []
    if now - q.timestamp_ms > max_age:
        reasons.append("STALE_QUOTE")
    if q.maturity_ms is None:
        basis_hours = _D(q.cadence_hours)
        recent = [sample for sample in history if sample.timestamp_ms >= now - _WINDOW_MS]
        if (q.venue == "hyperliquid" and ":" not in q.symbol
                and any(sample.funding_rate_per_period.copy_abs() > _HL_NATIVE_CAP
                        for sample in (recent or [q]))):
            reasons.append("NATIVE_FUNDING_CAP_EXCEEDED")
        count = len(recent)
        ewma, vol, neg, flips = _funding_statistics(recent, q.cadence_hours) if recent else ({}, None, None, None)
    else:
        expiry_hours = _D(q.maturity_ms - now) / _HOUR_MS
        basis_hours = expiry_hours
        if expiry_hours <= 0:
            reasons.append("EXPIRED_CONTRACT")
        count, ewma, vol, neg, flips = 0, {}, None, None, None
    # 1970-01-01 was Thursday. Integer arithmetic keeps the UTC day exact.
    weekend = (q.timestamp_ms // _DAY_MS + 3) % 7 >= 5
    low_depth = q.l2_depth_10bps_usd < min_depth or (
        q.spot_l2_depth_10bps_usd is not None and q.spot_l2_depth_10bps_usd < min_depth
    )
    return FundingSurface(
        q, now, q.timestamp_ms + max_age,
        q.funding_rate_per_period * (_D(_HOURS_YEAR) / q.cadence_hours) * 100,
        basis * 10_000, basis * (_D(_HOURS_YEAR) / basis_hours) * 100 if basis_hours > 0 else None,
        expiry_hours, ewma, vol, neg, flips, count, weekend, low_depth,
        weekend or low_depth, q.adl_quantile >= _ADL_HIGH, tuple(reasons),
    )


@dataclass(frozen=True)
class _LegInput:
    surface: FundingSurface
    kind: str

    @property
    def price(self) -> Decimal:
        quote = self.surface.quote
        return quote.spot_price if self.kind == "SPOT" else quote.mark_price

    @property
    def depth(self) -> Decimal:
        quote = self.surface.quote
        if self.kind == "SPOT" and quote.spot_l2_depth_10bps_usd is not None:
            return quote.spot_l2_depth_10bps_usd
        return quote.l2_depth_10bps_usd

    @property
    def fee_bps(self) -> Decimal:
        quote = self.surface.quote
        if self.kind == "SPOT" and quote.spot_taker_fee_bps is not None:
            return quote.spot_taker_fee_bps
        return quote.taker_fee_bps


def _paper_margin(src: _LegInput, side: str, notional: Decimal, wick: Decimal) -> CarryLeg:
    if src.kind == "SPOT" and side == "LONG":
        initial, maintenance, stressed_slope = _ONE, _ZERO, _ONE
    else:
        initial, maintenance = _D("0.20"), _D("0.05")
        stressed_slope = _ONE + maintenance if side == "SHORT" else _ONE - maintenance
    posted = max(initial + wick, maintenance + stressed_slope * wick)
    return CarryLeg(
        src.surface.quote.venue, src.kind, side,
        src.surface.quote.maturity_ms if src.kind == "DATED" else None,
        initial * notional, (posted - initial) * notional,
        (posted - maintenance) / stressed_slope * 100,
    )


def _score_pair(
    archetype: str, long: _LegInput, short: _LegInput, notional: Decimal, horizon: Decimal,
    wick: Decimal, vol_haircut: Decimal, adl_penalty: Decimal,
) -> CarryOpportunity:
    legs = (_paper_margin(long, "LONG", notional, wick),
            _paper_margin(short, "SHORT", notional, wick))
    capital = sum(leg.isolated_margin_usd + leg.wick_buffer_usd for leg in legs)
    quote = long.surface.quote
    symbol = quote.symbol
    now = long.surface.as_of_ms
    identity = [archetype, symbol, [(leg.venue, leg.kind, leg.side, leg.maturity_ms) for leg in legs]]
    opportunity_id = _sha256(identity)
    expiry = min(src.surface.fresh_until_ms for src in (long, short))
    reasons = set()
    warnings = set()
    funding: Decimal = _ZERO
    volatilities = []
    borrow = short.surface.quote.borrow_apr_pct if short.kind == "SPOT" else _ZERO
    adl = _ZERO
    for src, side in ((long, "LONG"), (short, "SHORT")):
        surface = src.surface
        if surface.utc_weekend:
            warnings.add("UTC_WEEKEND")
        if surface.low_liquidity:
            warnings.add("LOW_LIQUIDITY")
        if "STALE_QUOTE" in surface.rejection_reasons:
            reasons.add("STALE_QUOTE")
        if src.kind != "SPOT":
            reasons.update(surface.rejection_reasons)
            if surface.quote.open_interest_usd == 0:
                reasons.add("NO_OPEN_INTEREST")
            if surface.adl_high:
                warnings.add("HIGH_ADL_RANK")
                adl += adl_penalty
        if src.kind == "PERP":
            funding += surface.funding_apr_pct if side == "SHORT" else -surface.funding_apr_pct
            if surface.realized_funding_vol_pct is None:
                reasons.add("INSUFFICIENT_FUNDING_HISTORY")
            else:
                volatilities.append(surface.realized_funding_vol_pct)

    gross = funding
    if archetype == "CALENDAR_BASIS":
        future, hedge = (long, short) if long.kind == "DATED" else (short, long)
        horizon = future.surface.hours_to_maturity
        expiry = min(expiry, future.surface.quote.maturity_ms - 1)
        gross = None if horizon <= 0 else (
            (short.price - long.price) / hedge.price * (_D(_HOURS_YEAR) / horizon) * 100 + funding
        )
    fees = 2 * notional * (long.fee_bps + short.fee_bps) / 10_000
    slippage = friction = None
    if min(long.depth, short.depth) < notional:
        reasons.add("INSUFFICIENT_DEPTH")
    else:
        # One basis point of crossing cost plus a linear depth impact up to 10 bps.
        participation = notional / long.depth + notional / short.depth
        slippage = 2 * notional * (2 + 9 * participation) / 10_000
        friction = fees + slippage

    volatility = sum(volatilities, _ZERO)
    haircut = None if "INSUFFICIENT_FUNDING_HISTORY" in reasons else volatility * vol_haircut
    net_apr = breakeven = ratio = None
    if gross is not None and haircut is not None and friction is not None:
        annual_carry_usd = (gross - borrow - haircut - adl) * notional / 100
        net_usd = annual_carry_usd - friction * _HOURS_YEAR / horizon
        net_apr = net_usd * 100 / capital
        if annual_carry_usd > 0:
            breakeven = friction * _HOURS_YEAR / annual_carry_usd
        if volatility > 0:
            ratio = net_usd * 100 / (volatility * notional)
        if net_apr <= 0:
            reasons.add("NON_POSITIVE_NET_CARRY")
    return CarryOpportunity(
        opportunity_id, archetype, symbol, legs, now, expiry, notional, horizon, capital, gross,
        borrow, haircut, adl, fees, slippage, friction, net_apr, breakeven, ratio,
        min(leg.liquidation_buffer_pct for leg in legs), not reasons,
        tuple(sorted(reasons)), tuple(sorted(warnings)),
    )


def _pairs(surfaces: Sequence[FundingSurface]) -> Iterable[tuple[str, _LegInput, _LegInput]]:
    by_symbol: dict[str, list[FundingSurface]] = defaultdict(list)
    for surface in surfaces:
        by_symbol[surface.quote.symbol].append(surface)
    for symbol in sorted(by_symbol):
        spots: dict[str, _LegInput] = {}
        perps = []
        dated = []
        # For each venue, prefer the freshest spot observation, breaking ties in
        # favor of a perp-sourced quote and then the nearest maturity.
        for surface in sorted(by_symbol[symbol], key=lambda s: (-s.quote.timestamp_ms, _instrument(s.quote))):
            q = surface.quote
            spots.setdefault(q.venue, _LegInput(surface, "SPOT"))
            if q.maturity_ms is None:
                perps.append(_LegInput(surface, "PERP"))
            else:
                dated.append(_LegInput(surface, "DATED"))
        for perp in perps:
            spot = spots[perp.surface.quote.venue]
            yield "CARRY_SPOT_PERP", spot, perp
            yield "REVERSE_CARRY", perp, spot
        for first, second in combinations(perps, 2):
            long, short = sorted((first, second), key=lambda leg: leg.surface.funding_apr_pct)
            yield "CROSS_VENUE_FUNDING_ARB", long, short
        for future in dated:
            for hedge in (*spots.values(), *perps):
                yield "CALENDAR_BASIS", hedge, future
                yield "CALENDAR_BASIS", future, hedge


def score_carry_opportunities(
    surfaces: Iterable[FundingSurface], *, now_ms: int,
    notional_usd: Decimal = _D(1000), holding_hours: Decimal = _D(168),
    wick_buffer_pct: Decimal = _D(30), funding_vol_haircut: Decimal = _D("0.50"),
    adl_penalty_apr_pct: Decimal = _ONE,
) -> list[CarryOpportunity]:
    """Score directed pairs at one matched per-leg notional and as-of time."""
    now_ms = _integer(now_ms, "now_ms")
    rows = list(surfaces)
    if any(not isinstance(row, FundingSurface) or row.as_of_ms != now_ms for row in rows):
        raise ValueError("scoring requires analyzed surfaces at now_ms")
    if len({_instrument(row.quote) for row in rows}) != len(rows):
        raise ValueError("duplicate funding surface")
    with localcontext(_DECIMAL_CONTEXT):
        notional = _bounded(notional_usd, "notional_usd", _CENT, _D("1e20"))
        if notional != notional.quantize(_CENT):
            raise ValueError("notional_usd must be a whole number of cents")
        hold = _bounded(holding_hours, "holding_hours", _D("0.000001"), _D("1e6"))
        wick = _bounded(wick_buffer_pct, "wick_buffer_pct", _ZERO, _D(100)) / 100
        haircut = _bounded(funding_vol_haircut, "funding_vol_haircut", _ZERO, _ONE)
        adl = _bounded(adl_penalty_apr_pct, "adl_penalty_apr_pct", _ZERO, _D("1e6"))
        scored = [
            _score_pair(archetype, long, short, notional, hold, wick, haircut, adl)
            for archetype, long, short in _pairs(rows)
        ]
        return sorted(scored, key=_rank)


def _rank(op: CarryOpportunity) -> tuple[bool, bool, Decimal, str]:
    return not op.eligible, op.net_apr_pct is None, (op.net_apr_pct or _ZERO).copy_negate(), op.opportunity_id


def _position(raw: CarryPosition | Mapping) -> CarryPosition:
    if isinstance(raw, Mapping):
        _check_keys(raw)
        try:
            raw = CarryPosition(**raw)
        except TypeError:
            raise ValueError("current position fields are missing or unexpected") from None
    if not isinstance(raw, CarryPosition) or not isinstance(raw.venues, (tuple, list)) or len(raw.venues) != 2:
        raise ValueError("current positions must identify both legs")
    amount = _bounded(raw.notional_usd, "current notional", _ZERO, _D("1e20"))
    if amount != amount.quantize(_CENT):
        raise ValueError("current positions must be stated in whole cents")
    venues = tuple(_label(venue, "venue", lower=True) for venue in raw.venues)
    return CarryPosition(
        _label(raw.opportunity_id, "opportunity_id", lower=True), _label(raw.symbol, "symbol"),
        tuple("hyperliquid" if venue == "hl" else venue for venue in venues), amount,
    )


def _limits(limits: AllocationLimits) -> AllocationLimits:
    return AllocationLimits(
        _bounded(limits.max_gross_carry_usd, "max_gross_carry_usd", _ZERO, _D("1e20")),
        _bounded(limits.max_asset_share, "max_asset_share", _ZERO, _ONE),
        _bounded(limits.max_venue_share, "max_venue_share", _ZERO, _ONE),
        _decimal(limits.min_net_apr_pct, "min_net_apr_pct"),
        _bounded(limits.max_breakeven_hours, "max_breakeven_hours", _ZERO, _D("1e9")),
        _bounded(limits.min_liquidation_buffer_pct, "min_liquidation_buffer_pct", _ZERO, _D(100)),
    )


def _eligible_op(op: CarryOpportunity, now_ms: int, limits: AllocationLimits) -> bool:
    return (
        not op.rejection_reasons and 0 <= op.as_of_ms <= now_ms <= op.fresh_until_ms
        and op.net_apr_pct > 0 and op.net_apr_pct >= limits.min_net_apr_pct
        and 0 <= op.breakeven_hours <= limits.max_breakeven_hours
        and op.liquidation_buffer_pct >= limits.min_liquidation_buffer_pct
        and _CENT <= op.recommended_notional_usd <= _D("1e20")
    )


def _valid_score(op: CarryOpportunity) -> bool:
    if (type(op.as_of_ms) is not int or type(op.fresh_until_ms) is not int
            or not isinstance(op.legs, tuple) or len(op.legs) != 2
            or not all(isinstance(leg, CarryLeg) for leg in op.legs)):
        return False
    try:
        if (op.opportunity_id != _label(op.opportunity_id, "opportunity_id", lower=True)
                or op.symbol != _label(op.symbol, "symbol")
                or any(leg.venue != _label(leg.venue, "venue", lower=True) for leg in op.legs)):
            return False
    except _TelemetryError:
        return False
    return all(
        type(value) is Decimal and value.is_finite()
        for value in (op.net_apr_pct, op.breakeven_hours, op.liquidation_buffer_pct,
                      op.recommended_notional_usd)
    )


def allocate_carry_portfolio(
    opportunities: Iterable[CarryOpportunity] | None, *,
    now_ms: int, defcon: str = DEFCON_5_CALM, limits: AllocationLimits = AllocationLimits(),
    current_positions: Iterable[CarryPosition | Mapping] = (),
) -> CarryPortfolio:
    """Allocate each target in cents; severe and emergency use current positions only."""
    now_ms = _integer(now_ms, "now_ms")
    if not isinstance(defcon, str) or defcon not in _DEFCON_SCALE:
        raise ValueError("unknown DEFCON level")
    scale = _DEFCON_SCALE[defcon]
    with localcontext(_DECIMAL_CONTEXT):
        limits = _limits(limits)
        current = {}
        for raw in current_positions:
            position = _position(raw)
            if position.opportunity_id in current:
                raise ValueError("duplicate current opportunity ID")
            current[position.opportunity_id] = position

        gross_budget = (limits.max_gross_carry_usd * scale).quantize(_CENT, rounding=ROUND_DOWN)
        asset_cap = gross_budget * limits.max_asset_share
        venue_cap = gross_budget * limits.max_venue_share
        asset_usage: dict[str, Decimal] = defaultdict(Decimal)
        venue_usage: dict[str, Decimal] = defaultdict(Decimal)
        targets = {}
        warnings = set()
        candidates = []
        if defcon == DEFCON_2_SEVERE:
            for key in sorted(current):
                position = current[key]
                candidates.append((key, position.symbol, position.venues, position.notional_usd * scale))
        elif defcon != DEFCON_1_EMERGENCY:
            seen_ids = set()
            if (not isinstance(opportunities, Iterable)
                    or isinstance(opportunities, (Mapping, str, bytes))):
                warnings.add("INVALID_OPPORTUNITY")
                opportunities = ()
            for op in opportunities:
                if not isinstance(op, CarryOpportunity) or not isinstance(op.opportunity_id, str):
                    warnings.add("INVALID_OPPORTUNITY")
                    continue
                if op.opportunity_id in seen_ids:
                    warnings.add("INVALID_OPPORTUNITY")
                seen_ids.add(op.opportunity_id)
                if op.eligible is not True:
                    continue
                if not _valid_score(op):
                    warnings.add("INVALID_OPPORTUNITY")
                elif _eligible_op(op, now_ms, limits):
                    candidates.append(op)
            if warnings:
                candidates = []
            else:
                candidates = [
                    (op.opportunity_id, op.symbol, tuple(leg.venue for leg in op.legs),
                     op.recommended_notional_usd)
                    for op in sorted(candidates, key=_rank)
                ]

        remaining = gross_budget
        for key, symbol, venues, maximum in candidates:
            previous = current.get(key)
            if previous and (previous.symbol, previous.venues) != (symbol, venues):
                warnings.add("POSITION_IDENTITY_MISMATCH")
                continue
            venue_legs = Counter(venues)
            room = min(
                maximum, remaining / 2, (asset_cap - asset_usage[symbol]) / 2,
                *((venue_cap - venue_usage[venue]) / count for venue, count in venue_legs.items()),
            )
            target = max(_ZERO, room).quantize(_CENT, rounding=ROUND_DOWN)
            if target == 0:
                continue
            targets[key] = CarryPosition(key, symbol, venues, target)
            asset_usage[symbol] += target * 2
            remaining -= target * 2
            for venue, count in venue_legs.items():
                venue_usage[venue] += target * count

        allocations = []
        for key, position in sorted((current | targets).items()):
            before = current[key].notional_usd if key in current else _ZERO
            after = targets[key].notional_usd if key in targets else _ZERO
            delta = after - before
            allocations.append(CarryAllocation(key, position.symbol, position.venues, before,
                                               after, delta, delta < 0 or scale <= _D("0.25")))
        return CarryPortfolio(
            defcon, gross_budget, gross_budget - remaining, remaining,
            {key: amount for key, amount in sorted(asset_usage.items()) if amount},
            {key: amount for key, amount in sorted(venue_usage.items()) if amount},
            tuple(allocations), tuple(sorted(warnings)),
        )


def _json_value(value: object) -> object:
    if isinstance(value, Decimal):
        result = format(value, "f")
        if "." in result:
            result = result.rstrip("0").rstrip(".")
        return result if value else "0"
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


def build_funding_basis_snapshot(
    observations: Iterable[VenueFundingQuote | Mapping], *, now_ms: int,
    max_quote_age_ms: int = _DEFAULT_MAX_AGE_MS, min_depth_usd: Decimal = _D(10_000),
    notional_usd: Decimal = _D(1000), holding_hours: Decimal = _D(168),
    wick_buffer_pct: Decimal = _D(30), defcon: str = DEFCON_5_CALM,
    limits: AllocationLimits = AllocationLimits(),
    current_positions: Iterable[CarryPosition | Mapping] = (),
) -> dict:
    """Build JSON-ready paper results; malformed market input vetoes all entries."""
    now_ms = _integer(now_ms, "now_ms")
    warnings = set()
    try:
        surfaces = analyze_funding_surface(observations, now_ms=now_ms,
                                           max_quote_age_ms=max_quote_age_ms, min_depth_usd=min_depth_usd)
    except _TelemetryError:
        surfaces = []
        warnings.add("INVALID_TELEMETRY")
    else:
        if not surfaces:
            warnings.add("MISSING_TELEMETRY")
    opportunities = score_carry_opportunities(
        surfaces, now_ms=now_ms, notional_usd=notional_usd, holding_hours=holding_hours,
        wick_buffer_pct=wick_buffer_pct,
    )
    portfolio = allocate_carry_portfolio(opportunities, now_ms=now_ms, limits=limits,
                                         defcon=defcon, current_positions=current_positions)
    for surface in surfaces:
        warnings.update(surface.rejection_reasons)
    for op in opportunities:
        warnings.update(op.risk_warnings)
    warnings.update(portfolio.risk_warnings)
    allocation_payload = asdict(portfolio)
    # Keep market identifiers as values so they cannot be confused with schema fields.
    allocation_payload["asset_gross_usd"] = list(portfolio.asset_gross_usd.items())
    allocation_payload["venue_gross_usd"] = list(portfolio.venue_gross_usd.items())
    payload = _json_value({
        "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE, "now_ms": now_ms,
        "summary": {
            "surface_count": len(surfaces), "opportunity_count": len(opportunities),
            "eligible_count": sum(op.eligible for op in opportunities),
            "gross_target_usd": portfolio.gross_target_usd,
        },
        "surfaces": [asdict(surface) for surface in surfaces],
        "opportunities": [asdict(op) for op in opportunities],
        "allocations": allocation_payload, "risk_warnings": sorted(warnings),
    })
    return {**payload, "content_sha256": _sha256(payload)}


def verify_funding_basis_snapshot(snapshot: Mapping) -> bool:
    """Verify the canonical digest and the snapshot's paper-only schema."""
    if not isinstance(snapshot, Mapping):
        return False
    fields = {
        "schema", "paper_shadow_only", "live_order_capable", "now_ms", "summary",
        "surfaces", "opportunities", "allocations", "risk_warnings", "content_sha256",
    }
    if (snapshot.keys() != fields or snapshot["schema"] != SCHEMA
            or snapshot["paper_shadow_only"] is not True or snapshot["live_order_capable"] is not False
            or type(snapshot["now_ms"]) is not int
            or any(not isinstance(snapshot[key], dict) for key in ("summary", "allocations"))
            or any(not isinstance(snapshot[key], list) for key in ("surfaces", "opportunities", "risk_warnings"))):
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


def funding_basis_digest_series(
    bars: Iterable[Mapping], *, max_quote_age_ms: int = _DEFAULT_MAX_AGE_MS,
    limits: AllocationLimits = AllocationLimits(), defcon: str = DEFCON_5_CALM,
) -> list[int]:
    """Hash one snapshot per arriving frame of `{"now_ms": int, "quotes": [...]}`.

    Only the received prefix can update observed history. An invalid frame
    gets an unavailable-data digest and its observations do not update state.
    The replay harness accepts integer signals, so each digest is a 256-bit int.
    """
    max_quote_age_ms = _integer(max_quote_age_ms, "max_quote_age_ms")
    history: dict[tuple, dict[int, VenueFundingQuote]] = {}
    digests = []
    last_now = -1
    unavailable = int(_sha256({"schema": SCHEMA, "risk_warnings": ["INVALID_REPLAY_FRAME"]}), 16)
    for bar in bars:
        try:
            _check_keys(bar)
            if not isinstance(bar, Mapping) or bar.keys() != {"now_ms", "quotes"}:
                raise _TelemetryError("invalid replay frame")
            now = _integer(bar["now_ms"], "now_ms", last_now + 1)
            updates: dict[tuple, dict[int, VenueFundingQuote]] = defaultdict(dict)
            with localcontext(_DECIMAL_CONTEXT):
                for q in _observations(bar["quotes"], now):
                    key = _instrument(q)
                    old = history.get(key, {}).get(q.timestamp_ms)
                    observed = updates[key].setdefault(q.timestamp_ms, q)
                    if observed != q or (old is not None and old != q):
                        raise _TelemetryError("replay quote conflicts with observed history")
        except _TelemetryError:
            digests.append(unavailable)
            continue
        last_now = now
        for key, group in updates.items():
            history.setdefault(key, {}).update(group)
        for key, group in history.items():
            keep_from = min(now - max(_WINDOW_MS, max_quote_age_ms), max(group))
            history[key] = {ts: q for ts, q in group.items() if ts >= keep_from}
        snapshot = build_funding_basis_snapshot(
            (q for group in history.values() for q in group.values()), now_ms=now,
            max_quote_age_ms=max_quote_age_ms, limits=limits, defcon=defcon,
        )
        digests.append(int(snapshot["content_sha256"], 16))
    return digests


def _offline_sample() -> dict:
    now = 1_767_355_200_000  # A fixed Friday in January 2026, UTC.
    quotes = [
        VenueFundingQuote(venue, "BTC", cadence, _D(rate), _D(mark), _D(100), _D(100),
                          _D(5_000_000), _D(100_000), _D(2), _D(5), _D(3), _D("0.2"),
                          now - ago * _HOUR_MS, maturity)
        for venue, cadence, rate, mark, ago, maturity in (
            ("hyperliquid", 1, "0.00018", "101", 1, None),
            ("hyperliquid", 1, "0.00020", "101", 0, None),
            ("binance", 8, "0.00078", "100.2", 8, None),
            ("binance", 8, "0.00080", "100.2", 0, None),
            ("binance", 8, "0", "103", 0, now + 30 * _DAY_MS),
        )
    ]
    return build_funding_basis_snapshot(quotes, now_ms=now)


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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    _write_snapshot(args.out, _offline_sample())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
