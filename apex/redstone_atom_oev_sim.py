"""Offline RedStone Atom OEV liquidation auction bidding engine & multi-regime forecaster.

Paper/shadow research only (`PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`).
This module models the HyperEVM RedStone Atom OEV sealed-bid liquidation auction economy
(Morpho Blue 0 bp flash loans vs HyperLend 4 bp flash loans, measured 80-90% Atom capture
share vs public mempool keepers, 32%-90% competitor gross bid shares). It never connects to
a network, never signs or submits transactions, never holds keys, and never reads wall-clock
time: every evaluation accepts an explicit UTC epoch millisecond clock ``now_ms: int``.

Mathematical specification (exact ``Decimal`` at 60 significant digits)
-----------------------------------------------------------------------
1. **Liquidation Valuation** for an ``OevAuctionOpportunity``:
     gross_extractable_value_usd = seize_value_usd - repay_value_usd
     swap_cost_usd               = seize_value_usd * swap_slippage_bps / 10_000
     flash_fee_usd               = repay_value_usd * flash_fee_bps / 10_000
     adverse_move_buffer_usd     = seize_value_usd * oracle_price_stale_risk_bps / 10_000
     execution_cost_usd          = swap_cost_usd + flash_fee_usd + gas_cost_usd + adverse_move_buffer_usd
     net_ev_before_bid_usd       = gross_extractable_value_usd - execution_cost_usd

2. **First-Price Sealed-Bid Shading & Winner's-Curse Protection**:
   Let ``K = competitor_count >= 0`` be the number of rival solvers, so ``N = K + 1`` is the
   total number of symmetric bidders including APEX.
   - Symmetric IPV Bayes-Nash equilibrium bid share:
       raw_shaded_share = (N - 1) / N  (= K / (K + 1); 0 when K == 0)
   - Clamped to ``[floor_share, max_bid_share_cap]`` where
     ``floor_share = protocol_oev_share_floor_pct / 100``.
   - Fail closed (``NO_BID``) if:
       * telemetry is missing, malformed, stale (``now_ms - timestamp_ms > max_opportunity_age_ms``),
         future-dated (``timestamp_ms > now_ms``), or ``oracle_price_stale_risk_bps > max_oracle_stale_risk_bps``;
       * ``net_ev_before_bid_usd <= min_profit_usd``;
       * ``floor_share > max_bid_share_cap``;
       * ``floor_bid_usd = net_ev_before_bid_usd * floor_share`` exceeds either
         ``net_ev_before_bid_usd - min_profit_usd`` or ``max_bid_usd_cap``.
   - Hard profit-preserving ceiling:
       max_profit_preserving_bid_usd = net_ev_before_bid_usd - min_profit_usd
       bid_usd = min(net_ev_before_bid_usd * clamped_share, max_profit_preserving_bid_usd[, max_bid_usd_cap])
     Guarantee: ``bid_usd + min_profit_usd <= net_ev_before_bid_usd`` ALWAYS holds for every
     ``BID`` decision, ensuring ``profit_if_won_usd = net_ev_before_bid_usd - bid_usd >= min_profit_usd > 0``.
   - Expected win probability & risk-adjusted expected net profit:
     For ``K == 0`` (uncontested): ``expected_win_prob = 1``.
     For ``K >= 1``: letting ``s = bid_usd / net_ev_before_bid_usd`` and ``s_eq = (N - 1) / N``,
       expected_win_prob = (1 / N) * (s / s_eq)^K
     In exact rational arithmetic, ``expected_win_prob(0) = 0``, ``expected_win_prob(s_eq) = 1 / N``,
     ``expected_win_prob(s) <= 1`` for all ``s in [0, 1]`` and all ``N >= 2``, and the unique
     global maximizer of ``expected_win_prob(s) * (1 - s)`` is exactly ``s = s_eq = (N - 1) / N``.
     Risk-adjusted expected net profit:
       expected_net_profit_usd = expected_win_prob * profit_if_won_usd
                                 - (1 - expected_win_prob) * loser_revert_gas_usd
     (``loser_revert_gas_usd = 0`` for off-chain RedStone Atom sealed bids).

3. **Multi-Block Volatility Regime Forecaster** (``simulate_oev_session``):
   Deterministic SHA-256-counter exact-Decimal simulation across HyperEVM volatility regimes
   (``normal``, ``hype_crash_10pct``, ``hype_crash_20pct``) and competitor gross bid shares
   in ``[0.32, 0.90]``, comparing ``redstone_atom_solver`` vs ``public_mempool_keeper`` on
   capture rate, revert-gas burn, ``max_drawdown_gas_usd``, and daily profit distribution
   (``p50``, ``mean``, ``p95``).

4. **Causal Replay & Tamper-Evident Snapshots**:
   ``oev_solver_digest_series`` emits one chained 256-bit integer digest per frame for
   ``apex.replay_harness.prove_causality``; ``build_redstone_atom_snapshot`` /
   ``verify_redstone_atom_snapshot`` seal and verify canonical JSON with constant-time
   ``hmac.compare_digest``.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import (
    ROUND_DOWN,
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
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
SCHEMA = "apex.redstone_atom_oev.v1"
THREE_PLANE_ISOLATED = True

_D = Decimal
_ZERO = _D(0)
_ONE = _D(1)
_TWO = _D(2)
_HUNDRED = _D(100)
_BPS = _D(10_000)
_DAY_MS = 86_400_000
_UINT64_DIVISOR = _D(1 << 64)

_CTX = Context(
    prec=60,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)
_JSON_CTX = Context(
    prec=80,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)
_JSON_QUANTUM = _D("1e-18")

ACTION_BID = "BID"
ACTION_NO_BID = "NO_BID"

REGIME_NORMAL = "normal"
REGIME_CRASH_10PCT = "hype_crash_10pct"
REGIME_CRASH_20PCT = "hype_crash_20pct"
DEFAULT_REGIMES: tuple[str, ...] = (REGIME_NORMAL, REGIME_CRASH_10PCT, REGIME_CRASH_20PCT)

SUPPORTED_PROTOCOLS: frozenset[str] = frozenset({"morpho", "hyperlend", "aave_v3", "felix"})
PROTOCOL_FLASH_FEE_BPS: Mapping[str, Decimal] = {
    "morpho": _D(0),
    "hyperlend": _D(4),
    "aave_v3": _D(5),
    "felix": _D(0),
}

DEFAULT_COMPETITOR_BID_SHARE_MIN = _D("0.32")
DEFAULT_COMPETITOR_BID_SHARE_MAX = _D("0.90")
SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z
SAMPLE_SEED = 20_261_127

_HEX64 = re.compile(r"0x[a-f0-9]{64}", re.IGNORECASE)
_ADDRESS = re.compile(r"0x[a-f0-9]{40}", re.IGNORECASE)
_MASKED_ADDRESS = re.compile(r"\[redacted(?:64)?\]-[a-f0-9]{16}", re.IGNORECASE)
_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    # Secrets, credentials and signing material.
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization", "authtoken",
    "bearertoken", "clientsecret", "credential", "credentials", "key", "mnemonic",
    "oevredstoneapikey", "passphrase", "password", "private", "privatekey",
    "refreshtoken", "secret", "secretkey", "seedphrase", "signingkey", "solverkey",
    "token", "walletkey", "walletprivatekey",
    # Customer PII (three-plane isolation: APEX never reads Intafaced customer data).
    "email", "emailaddress", "phone", "phonenumber", "fullname", "firstname", "lastname",
    "dateofbirth", "dob", "ssn", "taxid", "passport", "passportnumber", "nationalid",
    "homeaddress", "ipaddress", "kyc", "kycdata",
})
_FORBIDDEN_PREFIXES: tuple[str, ...] = ("customer",)

_OPPORTUNITY_FIELDS: tuple[str, ...] = (
    "auction_id",
    "protocol",
    "collateral_asset",
    "debt_asset",
    "seize_value_usd",
    "repay_value_usd",
    "liquidation_bonus_bps",
    "swap_slippage_bps",
    "flash_fee_bps",
    "gas_cost_usd",
    "oracle_price_stale_risk_bps",
    "competitor_count",
    "protocol_oev_share_floor_pct",
    "timestamp_ms",
)
_OPPORTUNITY_FIELD_SET: frozenset[str] = frozenset(_OPPORTUNITY_FIELDS)


class OevTelemetryError(ValueError):
    """Missing, stale, future-dated, or malformed OEV auction telemetry."""

    def __init__(self, reason_code: str, detail: str = ""):
        super().__init__(detail or reason_code)
        self.reason_code = reason_code


class ThreePlaneIsolationError(ValueError):
    """A payload carried a forbidden secret, signing, or customer field."""


# ---------------------------------------------------------------------------
# Configuration & records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OevBiddingConfig:
    """Risk and auction-bidding guardrails (exact Decimal; research assumptions)."""

    min_profit_usd: Decimal = _D("5")
    max_bid_share_cap: Decimal = _D("0.88")
    max_bid_usd_cap: Decimal | None = None
    max_opportunity_age_ms: int = 2_000
    max_oracle_stale_risk_bps: Decimal = _D("500")
    loser_revert_gas_usd: Decimal = _ZERO
    public_keeper_accessible_share: Decimal = _D("0.15")
    public_keeper_bid_share: Decimal = _D("0.30")
    public_keeper_bid_cap_usd: Decimal = _D("250")
    public_keeper_revert_gas_multiplier: Decimal = _D("1.5")

    def __post_init__(self) -> None:
        min_profit = _strict_decimal(self.min_profit_usd, "min_profit_usd")
        if min_profit <= _ZERO:
            raise ValueError("min_profit_usd must be strictly positive")
        max_share = _strict_decimal(self.max_bid_share_cap, "max_bid_share_cap")
        if not _ZERO < max_share < _ONE:
            raise ValueError("max_bid_share_cap must lie strictly in (0, 1)")
        max_cap = None
        if self.max_bid_usd_cap is not None:
            max_cap = _strict_decimal(self.max_bid_usd_cap, "max_bid_usd_cap")
            if max_cap <= _ZERO:
                raise ValueError("max_bid_usd_cap must be strictly positive when set")
        max_age = _strict_int(self.max_opportunity_age_ms, "max_opportunity_age_ms", 0)
        max_stale_bps = _strict_decimal(self.max_oracle_stale_risk_bps, "max_oracle_stale_risk_bps")
        if not _ZERO <= max_stale_bps < _BPS:
            raise ValueError("max_oracle_stale_risk_bps must lie in [0, 10000)")
        loser_gas = _strict_decimal(self.loser_revert_gas_usd, "loser_revert_gas_usd")
        if loser_gas < _ZERO:
            raise ValueError("loser_revert_gas_usd must be non-negative")
        pub_access = _strict_decimal(self.public_keeper_accessible_share, "public_keeper_accessible_share")
        if not _ZERO < pub_access <= _ONE:
            raise ValueError("public_keeper_accessible_share must lie in (0, 1]")
        pub_share = _strict_decimal(self.public_keeper_bid_share, "public_keeper_bid_share")
        if not _ZERO < pub_share <= _D("0.50"):
            raise ValueError("public_keeper_bid_share must lie in (0, 0.50]")
        pub_cap = _strict_decimal(self.public_keeper_bid_cap_usd, "public_keeper_bid_cap_usd")
        if pub_cap <= _ZERO:
            raise ValueError("public_keeper_bid_cap_usd must be strictly positive")
        pub_rev_mult = _strict_decimal(
            self.public_keeper_revert_gas_multiplier, "public_keeper_revert_gas_multiplier"
        )
        if pub_rev_mult < _ZERO:
            raise ValueError("public_keeper_revert_gas_multiplier must be non-negative")

        object.__setattr__(self, "min_profit_usd", min_profit)
        object.__setattr__(self, "max_bid_share_cap", max_share)
        object.__setattr__(self, "max_bid_usd_cap", max_cap)
        object.__setattr__(self, "max_opportunity_age_ms", max_age)
        object.__setattr__(self, "max_oracle_stale_risk_bps", max_stale_bps)
        object.__setattr__(self, "loser_revert_gas_usd", loser_gas)
        object.__setattr__(self, "public_keeper_accessible_share", pub_access)
        object.__setattr__(self, "public_keeper_bid_share", pub_share)
        object.__setattr__(self, "public_keeper_bid_cap_usd", pub_cap)
        object.__setattr__(self, "public_keeper_revert_gas_multiplier", pub_rev_mult)


@dataclass(frozen=True)
class OevAuctionOpportunity:
    """One liquidation opportunity entering a RedStone Atom sealed-bid auction."""

    auction_id: str
    protocol: str
    collateral_asset: str
    debt_asset: str
    seize_value_usd: Decimal
    repay_value_usd: Decimal
    liquidation_bonus_bps: Decimal
    swap_slippage_bps: Decimal
    flash_fee_bps: Decimal
    gas_cost_usd: Decimal
    oracle_price_stale_risk_bps: Decimal
    competitor_count: int
    protocol_oev_share_floor_pct: Decimal
    timestamp_ms: int


@dataclass(frozen=True)
class OevBidDecision:
    """Exact Decimal sealed-bid valuation, shading, and fail-closed decision."""

    auction_id: str
    protocol: str | None
    collateral_asset: str | None
    debt_asset: str | None
    action: str
    should_bid: bool
    telemetry_valid: bool
    now_ms: int
    timestamp_ms: int | None
    age_ms: int | None
    seize_value_usd: Decimal
    repay_value_usd: Decimal
    liquidation_bonus_bps: Decimal
    implied_bonus_bps: Decimal
    gross_extractable_value_usd: Decimal
    swap_cost_usd: Decimal
    flash_fee_usd: Decimal
    gas_cost_usd: Decimal
    adverse_move_buffer_usd: Decimal
    execution_cost_usd: Decimal
    net_ev_before_bid_usd: Decimal
    min_profit_usd: Decimal
    competitor_count: int
    total_bidders: int
    protocol_oev_share_floor_pct: Decimal
    max_bid_share_cap: Decimal
    raw_shaded_share: Decimal
    clamped_target_share: Decimal
    applied_bid_share: Decimal
    bid_usd: Decimal
    bid_limited_by: str
    profit_if_won_usd: Decimal
    on_chain_min_profit_usd: Decimal
    expected_win_prob: Decimal
    loser_revert_gas_usd: Decimal
    expected_net_profit_usd: Decimal
    rejection_reasons: tuple[str, ...]
    dry_run_only: bool = True
    requires_owner_approval: bool = True


@dataclass(frozen=True)
class RegimeProfile:
    """Calibrated HyperEVM volatility regime parameters (docs/research/mev F & G)."""

    name: str
    hype_shock_pct: Decimal
    auctions_per_day_min: int
    auctions_per_day_max: int
    repay_min_usd: Decimal
    repay_max_usd: Decimal
    slippage_bps_min: Decimal
    slippage_bps_max: Decimal
    gas_cost_min_usd: Decimal
    gas_cost_max_usd: Decimal
    public_pga_revert_gas_min_usd: Decimal
    public_pga_revert_gas_max_usd: Decimal
    oracle_stale_risk_bps_min: Decimal
    oracle_stale_risk_bps_max: Decimal
    competitors_min: int
    competitors_max: int
    morpho_share: Decimal
    protocol_floor_pct: Decimal
    public_pga_win_prob_scale: Decimal


REGIME_PROFILES: Mapping[str, RegimeProfile] = {
    REGIME_NORMAL: RegimeProfile(
        name=REGIME_NORMAL,
        hype_shock_pct=_D("0"),
        auctions_per_day_min=2,
        auctions_per_day_max=6,
        repay_min_usd=_D("1500"),
        repay_max_usd=_D("12000"),
        slippage_bps_min=_D("12"),
        slippage_bps_max=_D("35"),
        gas_cost_min_usd=_D("0.40"),
        gas_cost_max_usd=_D("1.80"),
        public_pga_revert_gas_min_usd=_D("3.00"),
        public_pga_revert_gas_max_usd=_D("14.00"),
        oracle_stale_risk_bps_min=_D("5"),
        oracle_stale_risk_bps_max=_D("20"),
        competitors_min=4,
        competitors_max=7,
        morpho_share=_D("0.65"),
        protocol_floor_pct=_D("35"),
        public_pga_win_prob_scale=_D("0.30"),
    ),
    REGIME_CRASH_10PCT: RegimeProfile(
        name=REGIME_CRASH_10PCT,
        hype_shock_pct=_D("-10"),
        auctions_per_day_min=14,
        auctions_per_day_max=28,
        repay_min_usd=_D("5000"),
        repay_max_usd=_D("75000"),
        slippage_bps_min=_D("25"),
        slippage_bps_max=_D("75"),
        gas_cost_min_usd=_D("1.20"),
        gas_cost_max_usd=_D("5.00"),
        public_pga_revert_gas_min_usd=_D("12.00"),
        public_pga_revert_gas_max_usd=_D("48.00"),
        oracle_stale_risk_bps_min=_D("15"),
        oracle_stale_risk_bps_max=_D("45"),
        competitors_min=5,
        competitors_max=8,
        morpho_share=_D("0.68"),
        protocol_floor_pct=_D("35"),
        public_pga_win_prob_scale=_D("0.22"),
    ),
    REGIME_CRASH_20PCT: RegimeProfile(
        name=REGIME_CRASH_20PCT,
        hype_shock_pct=_D("-20"),
        auctions_per_day_min=36,
        auctions_per_day_max=64,
        repay_min_usd=_D("10000"),
        repay_max_usd=_D("220000"),
        slippage_bps_min=_D("40"),
        slippage_bps_max=_D("110"),
        gas_cost_min_usd=_D("2.50"),
        gas_cost_max_usd=_D("9.00"),
        public_pga_revert_gas_min_usd=_D("25.00"),
        public_pga_revert_gas_max_usd=_D("110.00"),
        oracle_stale_risk_bps_min=_D("25"),
        oracle_stale_risk_bps_max=_D("70"),
        competitors_min=6,
        competitors_max=9,
        morpho_share=_D("0.72"),
        protocol_floor_pct=_D("35"),
        public_pga_win_prob_scale=_D("0.15"),
    ),
}


@dataclass(frozen=True)
class PathSimulationMetrics:
    """Conservation-verified aggregate and daily profit metrics for one execution path."""

    path_name: str
    auctions_seen: int
    auctions_accessible: int
    bids_submitted: int
    no_bid_count: int
    auctions_won: int
    auctions_lost: int
    capture_rate: Decimal
    bid_win_rate: Decimal
    total_gross_ev_captured_usd: Decimal
    total_execution_cost_usd: Decimal
    total_net_ev_before_bid_usd: Decimal
    total_bids_paid_usd: Decimal
    total_revert_gas_burned_usd: Decimal
    total_net_profit_usd: Decimal
    daily_profit_p50_usd: Decimal
    daily_profit_mean_usd: Decimal
    daily_profit_p95_usd: Decimal
    daily_profit_min_usd: Decimal
    daily_profit_max_usd: Decimal
    max_drawdown_gas_usd: Decimal
    max_daily_revert_gas_usd: Decimal


@dataclass(frozen=True)
class ProtocolSimulationBreakdown:
    """Per-protocol (Morpho vs HyperLend) OEV solver capture breakdown."""

    protocol: str
    flash_fee_bps: Decimal
    auctions_seen: int
    bids_submitted: int
    auctions_won: int
    total_flash_fee_usd: Decimal
    total_net_ev_before_bid_usd: Decimal
    total_bids_paid_usd: Decimal
    total_net_profit_usd: Decimal


@dataclass(frozen=True)
class OevSessionForecast:
    """Multi-day comparison between Public Mempool Keeper and RedStone Atom Solver."""

    regime: str
    hype_shock_pct: Decimal
    days: int
    seed: int
    now_ms: int
    competitor_bid_share_min: Decimal
    competitor_bid_share_max: Decimal
    redstone_atom_solver: PathSimulationMetrics
    public_mempool_keeper: PathSimulationMetrics
    atom_vs_public_profit_advantage_usd: Decimal
    atom_vs_public_capture_rate_delta: Decimal
    revert_gas_saved_usd: Decimal
    protocol_breakdown: tuple[ProtocolSimulationBreakdown, ...]
    daily_atom_profits_usd: tuple[Decimal, ...]
    daily_public_profits_usd: tuple[Decimal, ...]


# ---------------------------------------------------------------------------
# Validation, masking & three-plane isolation
# ---------------------------------------------------------------------------


def mask_eth_addresses(text: str) -> str:
    """Deterministically redact any 0x 40-hex EVM address or 64-hex literal in ``text``."""
    masked = _HEX64.sub(
        lambda m: "[redacted64]-" + hashlib.sha256(m[0].lower().encode("ascii")).hexdigest()[:16],
        text,
    )
    masked = _ADDRESS.sub(
        lambda m: "[redacted]-" + hashlib.sha256(m[0].lower().encode("ascii")).hexdigest()[:16],
        masked,
    )
    return _MASKED_ADDRESS.sub(lambda m: m[0].lower(), masked)


def _check_keys(value: object, *, _depth: int = 0) -> None:
    if _depth > 64:
        raise ThreePlaneIsolationError("payload nesting depth exceeded")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str):
                normalized = re.sub(r"[^a-z0-9]", "", key.lower())
                if normalized in _FORBIDDEN_KEYS or normalized.startswith(_FORBIDDEN_PREFIXES):
                    raise ThreePlaneIsolationError(
                        "forbidden secret, signing, or customer field in OEV solver payload"
                    )
            _check_keys(item, _depth=_depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _check_keys(item, _depth=_depth + 1)


def _strict_decimal(value: object, name: str) -> Decimal:
    if type(value) not in (Decimal, str, int):
        raise ValueError(f"{name} must be Decimal, integer, or decimal string (no float/bool)")
    try:
        parsed = _D(value)
    except InvalidOperation:
        raise ValueError(f"{name} must be finite decimal data") from None
    if (
        not parsed.is_finite()
        or len(parsed.as_tuple().digits) > 60
        or not -70 <= parsed.as_tuple().exponent <= 20
        or parsed.adjusted() > 20
    ):
        raise ValueError(f"{name} is out of supported decimal precision bounds")
    return parsed


def _strict_int(value: object, name: str, minimum: int = 0, maximum: int = 2**63 - 1) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer in [{minimum}, {maximum}]")
    return value


def _telemetry_decimal(value: object, code: str) -> Decimal:
    if type(value) not in (Decimal, str, int):
        raise OevTelemetryError(code)
    try:
        parsed = _D(value)
    except InvalidOperation:
        raise OevTelemetryError(code) from None
    if (
        not parsed.is_finite()
        or len(parsed.as_tuple().digits) > 60
        or not -70 <= parsed.as_tuple().exponent <= 20
        or parsed.adjusted() > 20
    ):
        raise OevTelemetryError(code)
    return parsed


def _telemetry_int(value: object, code: str, minimum: int = 0, maximum: int = 2**63 - 1) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise OevTelemetryError(code)
    return value


def _sanitize_label(value: object, code: str, *, upper: bool = False, lower: bool = False) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value.strip()) > 160
        or any(not ch.isprintable() for ch in value)
    ):
        raise OevTelemetryError(code)
    cleaned = value.strip()
    if upper:
        cleaned = cleaned.upper()
    elif lower:
        cleaned = cleaned.lower()
    return mask_eth_addresses(cleaned)


def _extract_raw_id(opportunity: object) -> str:
    raw = None
    if isinstance(opportunity, OevAuctionOpportunity):
        raw = opportunity.auction_id
    elif isinstance(opportunity, Mapping):
        raw = opportunity.get("auction_id")
    if isinstance(raw, str) and raw.strip() and all(ch.isprintable() for ch in raw):
        return mask_eth_addresses(raw.strip()[:160])
    return "<invalid>"


def _parse_opportunity(opportunity: OevAuctionOpportunity | Mapping) -> OevAuctionOpportunity:
    if isinstance(opportunity, Mapping):
        _check_keys(opportunity)
        unknown = set(opportunity.keys()) - _OPPORTUNITY_FIELD_SET
        if unknown:
            raise OevTelemetryError("UNEXPECTED_OPPORTUNITY_FIELDS")
        missing = _OPPORTUNITY_FIELD_SET - set(opportunity.keys())
        if missing:
            raise OevTelemetryError("MISSING_OPPORTUNITY_FIELDS")
        getter = opportunity.__getitem__
    elif isinstance(opportunity, OevAuctionOpportunity):
        getter = lambda k: getattr(opportunity, k)  # noqa: E731
    else:
        raise OevTelemetryError("MALFORMED_OPPORTUNITY")

    auction_id = _sanitize_label(getter("auction_id"), "INVALID_AUCTION_ID")
    protocol = _sanitize_label(getter("protocol"), "INVALID_PROTOCOL", lower=True)
    if protocol not in SUPPORTED_PROTOCOLS:
        raise OevTelemetryError("UNSUPPORTED_PROTOCOL")
    collateral_asset = _sanitize_label(getter("collateral_asset"), "INVALID_COLLATERAL_ASSET", upper=True)
    debt_asset = _sanitize_label(getter("debt_asset"), "INVALID_DEBT_ASSET", upper=True)

    seize_value_usd = _telemetry_decimal(getter("seize_value_usd"), "INVALID_SEIZE_VALUE_USD")
    repay_value_usd = _telemetry_decimal(getter("repay_value_usd"), "INVALID_REPAY_VALUE_USD")
    if seize_value_usd <= _ZERO:
        raise OevTelemetryError("NON_POSITIVE_SEIZE_VALUE_USD")
    if repay_value_usd <= _ZERO:
        raise OevTelemetryError("NON_POSITIVE_REPAY_VALUE_USD")

    liquidation_bonus_bps = _telemetry_decimal(getter("liquidation_bonus_bps"), "INVALID_LIQUIDATION_BONUS_BPS")
    if not _ZERO <= liquidation_bonus_bps < _BPS:
        raise OevTelemetryError("OUT_OF_RANGE_LIQUIDATION_BONUS_BPS")

    swap_slippage_bps = _telemetry_decimal(getter("swap_slippage_bps"), "INVALID_SWAP_SLIPPAGE_BPS")
    if not _ZERO <= swap_slippage_bps < _BPS:
        raise OevTelemetryError("OUT_OF_RANGE_SWAP_SLIPPAGE_BPS")

    flash_fee_bps = _telemetry_decimal(getter("flash_fee_bps"), "INVALID_FLASH_FEE_BPS")
    if not _ZERO <= flash_fee_bps < _BPS:
        raise OevTelemetryError("OUT_OF_RANGE_FLASH_FEE_BPS")

    gas_cost_usd = _telemetry_decimal(getter("gas_cost_usd"), "INVALID_GAS_COST_USD")
    if gas_cost_usd < _ZERO:
        raise OevTelemetryError("NEGATIVE_GAS_COST_USD")

    oracle_stale_bps = _telemetry_decimal(
        getter("oracle_price_stale_risk_bps"), "INVALID_ORACLE_STALE_RISK_BPS"
    )
    if not _ZERO <= oracle_stale_bps < _BPS:
        raise OevTelemetryError("OUT_OF_RANGE_ORACLE_STALE_RISK_BPS")

    competitor_count = _telemetry_int(getter("competitor_count"), "INVALID_COMPETITOR_COUNT", 0, 10_000)

    floor_pct = _telemetry_decimal(getter("protocol_oev_share_floor_pct"), "INVALID_PROTOCOL_FLOOR_PCT")
    if not _ZERO <= floor_pct <= _HUNDRED:
        raise OevTelemetryError("OUT_OF_RANGE_PROTOCOL_FLOOR_PCT")

    timestamp_ms = _telemetry_int(getter("timestamp_ms"), "INVALID_TIMESTAMP_MS", 0)

    return OevAuctionOpportunity(
        auction_id=auction_id,
        protocol=protocol,
        collateral_asset=collateral_asset,
        debt_asset=debt_asset,
        seize_value_usd=seize_value_usd,
        repay_value_usd=repay_value_usd,
        liquidation_bonus_bps=liquidation_bonus_bps,
        swap_slippage_bps=swap_slippage_bps,
        flash_fee_bps=flash_fee_bps,
        gas_cost_usd=gas_cost_usd,
        oracle_price_stale_risk_bps=oracle_stale_bps,
        competitor_count=competitor_count,
        protocol_oev_share_floor_pct=floor_pct,
        timestamp_ms=timestamp_ms,
    )


def _no_bid_corrupt(
    auction_id: str,
    now_ms: int,
    cfg: OevBiddingConfig,
    reason: str,
    *,
    protocol: str | None = None,
    collateral_asset: str | None = None,
    debt_asset: str | None = None,
    timestamp_ms: int | None = None,
    age_ms: int | None = None,
) -> OevBidDecision:
    return OevBidDecision(
        auction_id=auction_id,
        protocol=protocol,
        collateral_asset=collateral_asset,
        debt_asset=debt_asset,
        action=ACTION_NO_BID,
        should_bid=False,
        telemetry_valid=False,
        now_ms=now_ms,
        timestamp_ms=timestamp_ms,
        age_ms=age_ms,
        seize_value_usd=_ZERO,
        repay_value_usd=_ZERO,
        liquidation_bonus_bps=_ZERO,
        implied_bonus_bps=_ZERO,
        gross_extractable_value_usd=_ZERO,
        swap_cost_usd=_ZERO,
        flash_fee_usd=_ZERO,
        gas_cost_usd=_ZERO,
        adverse_move_buffer_usd=_ZERO,
        execution_cost_usd=_ZERO,
        net_ev_before_bid_usd=_ZERO,
        min_profit_usd=cfg.min_profit_usd,
        competitor_count=0,
        total_bidders=1,
        protocol_oev_share_floor_pct=_ZERO,
        max_bid_share_cap=cfg.max_bid_share_cap,
        raw_shaded_share=_ZERO,
        clamped_target_share=_ZERO,
        applied_bid_share=_ZERO,
        bid_usd=_ZERO,
        bid_limited_by="TELEMETRY_REJECTED",
        profit_if_won_usd=_ZERO,
        on_chain_min_profit_usd=_ZERO,
        expected_win_prob=_ZERO,
        loser_revert_gas_usd=cfg.loser_revert_gas_usd,
        expected_net_profit_usd=_ZERO,
        rejection_reasons=(reason,),
    )


# ---------------------------------------------------------------------------
# Component 1: OEV sealed-bid liquidation valuation & shading optimizer
# ---------------------------------------------------------------------------


def _win_probability(applied_share: Decimal, raw_shaded_share: Decimal, competitor_count: int) -> Decimal:
    """Exact rational IPV win probability for ``N = competitor_count + 1`` symmetric bidders.

    At ``applied_share == raw_shaded_share == (N - 1) / N``, returns exactly ``1 / N``.
    """
    if competitor_count == 0:
        return _ONE
    if applied_share <= _ZERO or raw_shaded_share <= _ZERO:
        return _ZERO
    total_bidders = _D(competitor_count + 1)
    ratio = applied_share / raw_shaded_share
    prob = (ratio ** competitor_count) / total_bidders
    if prob > _ONE:
        return _ONE
    if prob < _ZERO:
        return _ZERO
    return prob


def price_oev_liquidation_bid(
    opportunity: OevAuctionOpportunity | Mapping,
    *,
    now_ms: int,
    config: OevBiddingConfig | None = None,
) -> OevBidDecision:
    """Price one RedStone Atom OEV liquidation opportunity and compute optimal shaded bid.

    Guarantees:
    - Exact 60-digit ``Decimal`` arithmetic.
    - Fails closed (``NO_BID``) on stale, future-dated, corrupt, or thin/unprofitable auctions.
    - Never permits ``bid_usd + min_profit_usd > net_ev_before_bid_usd``; every ``BID``
      strictly guarantees ``profit_if_won_usd >= min_profit_usd > 0``.
    - Raises ``ThreePlaneIsolationError`` on any forbidden secret/signing/customer field.
    """
    now_ms = _strict_int(now_ms, "now_ms", 0)
    cfg = OevBiddingConfig() if config is None else config
    if not isinstance(cfg, OevBiddingConfig):
        raise ValueError("config must be an OevBiddingConfig instance")

    raw_id = _extract_raw_id(opportunity)
    try:
        opp = _parse_opportunity(opportunity)
    except OevTelemetryError as exc:
        return _no_bid_corrupt(raw_id, now_ms, cfg, exc.reason_code)

    age_ms = now_ms - opp.timestamp_ms
    if age_ms < 0:
        return _no_bid_corrupt(
            opp.auction_id,
            now_ms,
            cfg,
            "FUTURE_TIMESTAMP",
            protocol=opp.protocol,
            collateral_asset=opp.collateral_asset,
            debt_asset=opp.debt_asset,
            timestamp_ms=opp.timestamp_ms,
            age_ms=age_ms,
        )
    if age_ms > cfg.max_opportunity_age_ms:
        return _no_bid_corrupt(
            opp.auction_id,
            now_ms,
            cfg,
            "STALE_TELEMETRY",
            protocol=opp.protocol,
            collateral_asset=opp.collateral_asset,
            debt_asset=opp.debt_asset,
            timestamp_ms=opp.timestamp_ms,
            age_ms=age_ms,
        )
    if opp.oracle_price_stale_risk_bps > cfg.max_oracle_stale_risk_bps:
        return _no_bid_corrupt(
            opp.auction_id,
            now_ms,
            cfg,
            "EXCESSIVE_ORACLE_STALE_RISK",
            protocol=opp.protocol,
            collateral_asset=opp.collateral_asset,
            debt_asset=opp.debt_asset,
            timestamp_ms=opp.timestamp_ms,
            age_ms=age_ms,
        )

    with localcontext(_CTX):
        gross_ev = opp.seize_value_usd - opp.repay_value_usd
        implied_bonus_bps = (gross_ev / opp.repay_value_usd) * _BPS
        swap_cost = (opp.seize_value_usd * opp.swap_slippage_bps) / _BPS
        flash_fee = (opp.repay_value_usd * opp.flash_fee_bps) / _BPS
        adverse_buffer = (opp.seize_value_usd * opp.oracle_price_stale_risk_bps) / _BPS
        execution_cost = swap_cost + flash_fee + opp.gas_cost_usd + adverse_buffer
        net_ev_before_bid = gross_ev - execution_cost

        total_bidders = opp.competitor_count + 1
        raw_shaded_share = _D(total_bidders - 1) / _D(total_bidders)
        floor_share = opp.protocol_oev_share_floor_pct / _HUNDRED

        def _make_no_bid(reasons: tuple[str, ...], limited_by: str, clamped_target: Decimal) -> OevBidDecision:
            return OevBidDecision(
                auction_id=opp.auction_id,
                protocol=opp.protocol,
                collateral_asset=opp.collateral_asset,
                debt_asset=opp.debt_asset,
                action=ACTION_NO_BID,
                should_bid=False,
                telemetry_valid=True,
                now_ms=now_ms,
                timestamp_ms=opp.timestamp_ms,
                age_ms=age_ms,
                seize_value_usd=opp.seize_value_usd,
                repay_value_usd=opp.repay_value_usd,
                liquidation_bonus_bps=opp.liquidation_bonus_bps,
                implied_bonus_bps=implied_bonus_bps,
                gross_extractable_value_usd=gross_ev,
                swap_cost_usd=swap_cost,
                flash_fee_usd=flash_fee,
                gas_cost_usd=opp.gas_cost_usd,
                adverse_move_buffer_usd=adverse_buffer,
                execution_cost_usd=execution_cost,
                net_ev_before_bid_usd=net_ev_before_bid,
                min_profit_usd=cfg.min_profit_usd,
                competitor_count=opp.competitor_count,
                total_bidders=total_bidders,
                protocol_oev_share_floor_pct=opp.protocol_oev_share_floor_pct,
                max_bid_share_cap=cfg.max_bid_share_cap,
                raw_shaded_share=raw_shaded_share,
                clamped_target_share=clamped_target,
                applied_bid_share=_ZERO,
                bid_usd=_ZERO,
                bid_limited_by=limited_by,
                profit_if_won_usd=_ZERO,
                on_chain_min_profit_usd=_ZERO,
                expected_win_prob=_ZERO,
                loser_revert_gas_usd=cfg.loser_revert_gas_usd,
                expected_net_profit_usd=_ZERO,
                rejection_reasons=reasons,
            )

        if net_ev_before_bid <= cfg.min_profit_usd:
            clamped_preview = min(max(raw_shaded_share, floor_share), cfg.max_bid_share_cap)
            return _make_no_bid(("NET_EV_AT_OR_BELOW_MIN_PROFIT",), "MIN_PROFIT_FLOOR", clamped_preview)

        if floor_share > cfg.max_bid_share_cap:
            return _make_no_bid(("FLOOR_EXCEEDS_MAX_BID_CAP",), "MAX_BID_SHARE_CAP", cfg.max_bid_share_cap)

        # Game-theoretic (n - 1) / n shading clamped between [floor_share, max_bid_share_cap].
        if raw_shaded_share < floor_share:
            clamped_share = floor_share
            limited_by = "PROTOCOL_FLOOR"
        elif raw_shaded_share > cfg.max_bid_share_cap:
            clamped_share = cfg.max_bid_share_cap
            limited_by = "MAX_BID_SHARE_CAP"
        else:
            clamped_share = raw_shaded_share
            limited_by = "EQUILIBRIUM_SHADING"

        floor_bid_usd = net_ev_before_bid * floor_share
        profit_preserving_cap_usd = net_ev_before_bid - cfg.min_profit_usd
        if floor_bid_usd > profit_preserving_cap_usd:
            return _make_no_bid(("FLOOR_BREACHES_MIN_PROFIT",), "MIN_PROFIT_FLOOR", clamped_share)
        if cfg.max_bid_usd_cap is not None and floor_bid_usd > cfg.max_bid_usd_cap:
            return _make_no_bid(("FLOOR_EXCEEDS_PER_TX_CAP",), "PER_TX_BID_CAP", clamped_share)

        bid_usd = net_ev_before_bid * clamped_share
        if cfg.max_bid_usd_cap is not None and bid_usd > cfg.max_bid_usd_cap:
            bid_usd = cfg.max_bid_usd_cap
            limited_by = "PER_TX_BID_CAP"
        if bid_usd > profit_preserving_cap_usd:
            bid_usd = profit_preserving_cap_usd
            limited_by = "MIN_PROFIT_FLOOR"

        # Floor to 1e-18 quantum so serialization can never round bid_usd upward past the cap.
        bid_usd = bid_usd.quantize(_JSON_QUANTUM, rounding=ROUND_DOWN)
        if bid_usd < floor_bid_usd and floor_bid_usd <= profit_preserving_cap_usd:
            bid_usd = floor_bid_usd.quantize(_JSON_QUANTUM, rounding=ROUND_DOWN)

        profit_if_won = net_ev_before_bid - bid_usd
        if profit_if_won < cfg.min_profit_usd or profit_if_won <= _ZERO:
            return _make_no_bid(("MIN_PROFIT_INVARIANT_BREACHED",), "MIN_PROFIT_FLOOR", clamped_share)

        applied_share = bid_usd / net_ev_before_bid
        win_prob = _win_probability(applied_share, raw_shaded_share, opp.competitor_count)
        expected_net_profit = win_prob * profit_if_won - (_ONE - win_prob) * cfg.loser_revert_gas_usd
        if expected_net_profit <= _ZERO:
            return _make_no_bid(("NON_POSITIVE_EXPECTED_NET_PROFIT",), "EXPECTED_EV_FLOOR", clamped_share)

        on_chain_min_profit = bid_usd + cfg.min_profit_usd

        return OevBidDecision(
            auction_id=opp.auction_id,
            protocol=opp.protocol,
            collateral_asset=opp.collateral_asset,
            debt_asset=opp.debt_asset,
            action=ACTION_BID,
            should_bid=True,
            telemetry_valid=True,
            now_ms=now_ms,
            timestamp_ms=opp.timestamp_ms,
            age_ms=age_ms,
            seize_value_usd=opp.seize_value_usd,
            repay_value_usd=opp.repay_value_usd,
            liquidation_bonus_bps=opp.liquidation_bonus_bps,
            implied_bonus_bps=implied_bonus_bps,
            gross_extractable_value_usd=gross_ev,
            swap_cost_usd=swap_cost,
            flash_fee_usd=flash_fee,
            gas_cost_usd=opp.gas_cost_usd,
            adverse_move_buffer_usd=adverse_buffer,
            execution_cost_usd=execution_cost,
            net_ev_before_bid_usd=net_ev_before_bid,
            min_profit_usd=cfg.min_profit_usd,
            competitor_count=opp.competitor_count,
            total_bidders=total_bidders,
            protocol_oev_share_floor_pct=opp.protocol_oev_share_floor_pct,
            max_bid_share_cap=cfg.max_bid_share_cap,
            raw_shaded_share=raw_shaded_share,
            clamped_target_share=clamped_share,
            applied_bid_share=applied_share,
            bid_usd=bid_usd,
            bid_limited_by=limited_by,
            profit_if_won_usd=profit_if_won,
            on_chain_min_profit_usd=on_chain_min_profit,
            expected_win_prob=win_prob,
            loser_revert_gas_usd=cfg.loser_revert_gas_usd,
            expected_net_profit_usd=expected_net_profit,
            rejection_reasons=(),
        )


# ---------------------------------------------------------------------------
# Component 2: Multi-block volatility regime OEV revenue forecaster
# ---------------------------------------------------------------------------


def _hash_u64(seed: int, *tags: object) -> int:
    h = hashlib.sha256()
    h.update(str(seed).encode("ascii"))
    for tag in tags:
        h.update(b"|")
        h.update(str(tag).encode("ascii"))
    return int.from_bytes(h.digest()[:8], "big")


def _det_unit_decimal(seed: int, *tags: object) -> Decimal:
    """Deterministic exact Decimal in [0, 1) from SHA-256 counter (zero float, cross-version stable)."""
    return _D(_hash_u64(seed, *tags)) / _UINT64_DIVISOR


def _det_range_decimal(
    lo: Decimal, hi: Decimal, seed: int, *tags: object, quantum: Decimal | None = None
) -> Decimal:
    if lo == hi:
        return lo
    val = lo + (hi - lo) * _det_unit_decimal(seed, *tags)
    if quantum is not None:
        return val.quantize(quantum, rounding=ROUND_HALF_EVEN)
    return val


def _det_range_int(lo: int, hi: int, seed: int, *tags: object) -> int:
    if lo == hi:
        return lo
    return lo + (_hash_u64(seed, *tags) % (hi - lo + 1))


def _percentile_decimal(sorted_values: Sequence[Decimal], pct: Decimal) -> Decimal:
    """Exact Decimal linear-interpolation percentile (R-7 / numpy default) for pct in [0, 100]."""
    if not sorted_values:
        return _ZERO
    n = len(sorted_values)
    if n == 1:
        return sorted_values[0]
    rank = (pct / _HUNDRED) * _D(n - 1)
    lo_idx = int(rank.to_integral_value(rounding=ROUND_DOWN))
    hi_idx = min(lo_idx + 1, n - 1)
    frac = rank - _D(lo_idx)
    return sorted_values[lo_idx] + (sorted_values[hi_idx] - sorted_values[lo_idx]) * frac


def _max_peak_to_trough_drawdown(pnl_deltas: Sequence[Decimal]) -> Decimal:
    """Maximum cumulative peak-to-trough drawdown across sequential P&L events (always >= 0)."""
    cum = _ZERO
    peak = _ZERO
    max_dd = _ZERO
    for delta in pnl_deltas:
        cum += delta
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd
    return max_dd


def _summarize_path(
    path_name: str,
    *,
    auctions_seen: int,
    auctions_accessible: int,
    bids_submitted: int,
    no_bid_count: int,
    auctions_won: int,
    auctions_lost: int,
    total_gross_ev: Decimal,
    total_exec_cost: Decimal,
    total_net_ev_before_bid: Decimal,
    total_bids_paid: Decimal,
    total_revert_gas: Decimal,
    daily_profits: Sequence[Decimal],
    daily_revert_gas: Sequence[Decimal],
    event_deltas: Sequence[Decimal],
) -> PathSimulationMetrics:
    total_net_profit = total_net_ev_before_bid - total_bids_paid - total_revert_gas
    capture_rate = _D(auctions_won) / _D(auctions_seen) if auctions_seen > 0 else _ZERO
    bid_win_rate = _D(auctions_won) / _D(bids_submitted) if bids_submitted > 0 else _ZERO
    ordered = sorted(daily_profits)
    mean_daily = sum(daily_profits, _ZERO) / _D(len(daily_profits)) if daily_profits else _ZERO
    return PathSimulationMetrics(
        path_name=path_name,
        auctions_seen=auctions_seen,
        auctions_accessible=auctions_accessible,
        bids_submitted=bids_submitted,
        no_bid_count=no_bid_count,
        auctions_won=auctions_won,
        auctions_lost=auctions_lost,
        capture_rate=capture_rate,
        bid_win_rate=bid_win_rate,
        total_gross_ev_captured_usd=total_gross_ev,
        total_execution_cost_usd=total_exec_cost,
        total_net_ev_before_bid_usd=total_net_ev_before_bid,
        total_bids_paid_usd=total_bids_paid,
        total_revert_gas_burned_usd=total_revert_gas,
        total_net_profit_usd=total_net_profit,
        daily_profit_p50_usd=_percentile_decimal(ordered, _D("50")),
        daily_profit_mean_usd=mean_daily,
        daily_profit_p95_usd=_percentile_decimal(ordered, _D("95")),
        daily_profit_min_usd=ordered[0] if ordered else _ZERO,
        daily_profit_max_usd=ordered[-1] if ordered else _ZERO,
        max_drawdown_gas_usd=_max_peak_to_trough_drawdown(event_deltas),
        max_daily_revert_gas_usd=max(daily_revert_gas) if daily_revert_gas else _ZERO,
    )


def simulate_oev_session(
    *,
    regime: str = REGIME_CRASH_10PCT,
    days: int = 30,
    now_ms: int = SAMPLE_NOW_MS,
    seed: int = SAMPLE_SEED,
    config: OevBiddingConfig | None = None,
    competitor_bid_share_min: Decimal = DEFAULT_COMPETITOR_BID_SHARE_MIN,
    competitor_bid_share_max: Decimal = DEFAULT_COMPETITOR_BID_SHARE_MAX,
) -> OevSessionForecast:
    """Simulate multi-day HyperEVM OEV liquidation sessions across volatility regimes.

    Compares ``redstone_atom_solver`` (direct Atom sealed-bid participation with zero
    losing revert-gas burn) against ``public_mempool_keeper`` (restricted to the ~15%
    non-Atom remainder and exposed to priority-gas auction revert-gas burn) on the exact
    same deterministic stream of Morpho (0 bp flash) and HyperLend (4 bp flash) auctions.
    """
    if not isinstance(regime, str) or regime not in REGIME_PROFILES:
        raise ValueError(f"unsupported regime {regime!r}; expected one of {sorted(REGIME_PROFILES)}")
    days = _strict_int(days, "days", 1, 365)
    now_ms = _strict_int(now_ms, "now_ms", 0)
    seed = _strict_int(seed, "seed", 0)
    cfg = OevBiddingConfig() if config is None else config
    if not isinstance(cfg, OevBiddingConfig):
        raise ValueError("config must be an OevBiddingConfig instance")
    share_min = _strict_decimal(competitor_bid_share_min, "competitor_bid_share_min")
    share_max = _strict_decimal(competitor_bid_share_max, "competitor_bid_share_max")
    if not (_ZERO <= share_min <= share_max <= _ONE):
        raise ValueError("competitor bid share bounds must satisfy 0 <= min <= max <= 1")

    profile = REGIME_PROFILES[regime]

    with localcontext(_CTX):
        # Atom solver accumulators
        a_seen = a_bids = a_no_bids = a_won = a_lost = 0
        a_gross = a_exec = a_net_ev = a_paid = a_revert = _ZERO
        a_daily_profits: list[Decimal] = []
        a_daily_reverts: list[Decimal] = []
        a_event_deltas: list[Decimal] = []

        # Public mempool keeper accumulators
        p_accessible = p_bids = p_no_bids = p_won = p_lost = 0
        p_gross = p_exec = p_net_ev = p_paid = p_revert = _ZERO
        p_daily_profits: list[Decimal] = []
        p_daily_reverts: list[Decimal] = []
        p_event_deltas: list[Decimal] = []

        # Per-protocol breakdown for Atom solver
        proto_stats: dict[str, dict[str, object]] = {
            proto: {
                "seen": 0,
                "bids": 0,
                "won": 0,
                "flash_fee": _ZERO,
                "net_ev": _ZERO,
                "paid": _ZERO,
                "profit": _ZERO,
            }
            for proto in ("morpho", "hyperlend")
        }

        for day_idx in range(days):
            day_now_ms = now_ms + day_idx * _DAY_MS
            n_auctions = _det_range_int(
                profile.auctions_per_day_min, profile.auctions_per_day_max, seed, regime, day_idx, "n"
            )
            a_day_profit = _ZERO
            a_day_revert = _ZERO
            p_day_profit = _ZERO
            p_day_revert = _ZERO

            for auc_idx in range(n_auctions):
                a_seen += 1
                auction_now_ms = day_now_ms + (auc_idx + 1) * 1_000
                opp_ts_ms = auction_now_ms - _det_range_int(50, 450, seed, regime, day_idx, auc_idx, "age")

                is_morpho = _det_unit_decimal(seed, regime, day_idx, auc_idx, "proto") < profile.morpho_share
                protocol = "morpho" if is_morpho else "hyperlend"
                flash_fee_bps = PROTOCOL_FLASH_FEE_BPS[protocol]
                if is_morpho:
                    # Morpho LIF bonuses measured on HyperEVM: 438 bps (0.86 LLTV) to 741 bps (0.77 LLTV)
                    bonus_bps = _det_range_decimal(
                        _D("438"), _D("741"), seed, regime, day_idx, auc_idx, "bonus", quantum=_D("0.01")
                    )
                    collateral_asset = "HYPE" if (auc_idx % 3 != 0) else "kHYPE"
                    debt_asset = "USDC"
                else:
                    bonus_bps = _D("500")
                    collateral_asset = "HYPE" if (auc_idx % 2 == 0) else "UBTC"
                    debt_asset = "USDT0"

                # Log-skewed repay sizing within regime range via quadratic draw (exact cent tick)
                u_size = _det_unit_decimal(seed, regime, day_idx, auc_idx, "size")
                repay_usd = (
                    profile.repay_min_usd + (profile.repay_max_usd - profile.repay_min_usd) * (u_size * u_size)
                ).quantize(_D("0.01"), rounding=ROUND_HALF_EVEN)
                seize_usd = (repay_usd * (_ONE + bonus_bps / _BPS)).quantize(
                    _D("0.0001"), rounding=ROUND_HALF_EVEN
                )
                slippage_bps = _det_range_decimal(
                    profile.slippage_bps_min,
                    profile.slippage_bps_max,
                    seed,
                    regime,
                    day_idx,
                    auc_idx,
                    "slip",
                    quantum=_D("0.01"),
                )
                gas_usd = _det_range_decimal(
                    profile.gas_cost_min_usd,
                    profile.gas_cost_max_usd,
                    seed,
                    regime,
                    day_idx,
                    auc_idx,
                    "gas",
                    quantum=_D("0.01"),
                )
                stale_risk_bps = _det_range_decimal(
                    profile.oracle_stale_risk_bps_min,
                    profile.oracle_stale_risk_bps_max,
                    seed,
                    regime,
                    day_idx,
                    auc_idx,
                    "stale",
                    quantum=_D("0.01"),
                )
                competitors = _det_range_int(
                    profile.competitors_min, profile.competitors_max, seed, regime, day_idx, auc_idx, "comp"
                )

                opp = OevAuctionOpportunity(
                    auction_id=f"{regime}-d{day_idx:03d}-a{auc_idx:03d}-{protocol}",
                    protocol=protocol,
                    collateral_asset=collateral_asset,
                    debt_asset=debt_asset,
                    seize_value_usd=seize_usd,
                    repay_value_usd=repay_usd,
                    liquidation_bonus_bps=bonus_bps,
                    swap_slippage_bps=slippage_bps,
                    flash_fee_bps=flash_fee_bps,
                    gas_cost_usd=gas_usd,
                    oracle_price_stale_risk_bps=stale_risk_bps,
                    competitor_count=competitors,
                    protocol_oev_share_floor_pct=profile.protocol_floor_pct,
                    timestamp_ms=opp_ts_ms,
                )

                # Highest rival gross bid share spans [share_min, share_max] (default 32%-90%).
                # Maximum of 4 rival draws models order-statistic competition (~78% mean / ~81% median,
                # matching Track G §1.3 measured HyperEVM Atom bids while retaining lightly contested pockets).
                u_rival_max = max(
                    _det_unit_decimal(seed, regime, day_idx, auc_idx, f"rival{j}") for j in range(4)
                )
                rival_gross_share = (share_min + (share_max - share_min) * u_rival_max).quantize(
                    _D("0.0001"), rounding=ROUND_HALF_EVEN
                )
                gross_ev = seize_usd - repay_usd
                rival_bid_usd = gross_ev * rival_gross_share

                # --- Path 1: RedStone Atom Solver (100% accessible, 0 revert gas on off-chain loss) ---
                decision = price_oev_liquidation_bid(opp, now_ms=auction_now_ms, config=cfg)
                ps = proto_stats[protocol]
                ps["seen"] = int(ps["seen"]) + 1

                if not decision.should_bid:
                    a_no_bids += 1
                else:
                    a_bids += 1
                    ps["bids"] = int(ps["bids"]) + 1
                    if decision.bid_usd >= rival_bid_usd:
                        a_won += 1
                        a_gross += decision.gross_extractable_value_usd
                        a_exec += decision.execution_cost_usd
                        a_net_ev += decision.net_ev_before_bid_usd
                        a_paid += decision.bid_usd
                        won_profit = decision.net_ev_before_bid_usd - decision.bid_usd
                        a_day_profit += won_profit
                        a_event_deltas.append(won_profit)

                        ps["won"] = int(ps["won"]) + 1
                        ps["flash_fee"] = ps["flash_fee"] + decision.flash_fee_usd
                        ps["net_ev"] = ps["net_ev"] + decision.net_ev_before_bid_usd
                        ps["paid"] = ps["paid"] + decision.bid_usd
                        ps["profit"] = ps["profit"] + won_profit
                    else:
                        a_lost += 1
                        if cfg.loser_revert_gas_usd > _ZERO:
                            a_revert += cfg.loser_revert_gas_usd
                            a_day_revert += cfg.loser_revert_gas_usd
                            a_day_profit -= cfg.loser_revert_gas_usd
                            a_event_deltas.append(-cfg.loser_revert_gas_usd)

                # --- Path 2: Public Mempool Keeper (only non-Atom remainder ~15%, PGA revert burn) ---
                is_public = (
                    _det_unit_decimal(seed, regime, day_idx, auc_idx, "public")
                    < cfg.public_keeper_accessible_share
                )
                if is_public:
                    p_accessible += 1
                    if decision.net_ev_before_bid_usd <= cfg.min_profit_usd:
                        p_no_bids += 1
                    else:
                        p_bids += 1
                        pub_bid = min(
                            decision.net_ev_before_bid_usd * cfg.public_keeper_bid_share,
                            cfg.public_keeper_bid_cap_usd,
                            decision.net_ev_before_bid_usd - cfg.min_profit_usd,
                        )
                        pga_revert_gas = (
                            _det_range_decimal(
                                profile.public_pga_revert_gas_min_usd,
                                profile.public_pga_revert_gas_max_usd,
                                seed,
                                regime,
                                day_idx,
                                auc_idx,
                                "pga_rev",
                                quantum=_D("0.01"),
                            )
                            * cfg.public_keeper_revert_gas_multiplier
                        ).quantize(_D("0.0001"), rounding=ROUND_HALF_EVEN)
                        # In public N+1 blocks, rival PGA keepers bid priority fees; win only when
                        # our priority bid clears the public rival draw.
                        u_pub_win = _det_unit_decimal(seed, regime, day_idx, auc_idx, "pub_win")
                        won_public = (pub_bid >= rival_bid_usd * _D("0.35")) and (
                            u_pub_win < profile.public_pga_win_prob_scale
                        )
                        if won_public:
                            p_won += 1
                            p_gross += decision.gross_extractable_value_usd
                            p_exec += decision.execution_cost_usd
                            p_net_ev += decision.net_ev_before_bid_usd
                            p_paid += pub_bid
                            pub_profit = decision.net_ev_before_bid_usd - pub_bid
                            p_day_profit += pub_profit
                            p_event_deltas.append(pub_profit)
                        else:
                            p_lost += 1
                            p_revert += pga_revert_gas
                            p_day_revert += pga_revert_gas
                            p_day_profit -= pga_revert_gas
                            p_event_deltas.append(-pga_revert_gas)

            a_daily_profits.append(a_day_profit)
            a_daily_reverts.append(a_day_revert)
            p_daily_profits.append(p_day_profit)
            p_daily_reverts.append(p_day_revert)

        atom_metrics = _summarize_path(
            "redstone_atom_solver",
            auctions_seen=a_seen,
            auctions_accessible=a_seen,
            bids_submitted=a_bids,
            no_bid_count=a_no_bids,
            auctions_won=a_won,
            auctions_lost=a_lost,
            total_gross_ev=a_gross,
            total_exec_cost=a_exec,
            total_net_ev_before_bid=a_net_ev,
            total_bids_paid=a_paid,
            total_revert_gas=a_revert,
            daily_profits=a_daily_profits,
            daily_revert_gas=a_daily_reverts,
            event_deltas=a_event_deltas,
        )
        public_metrics = _summarize_path(
            "public_mempool_keeper",
            auctions_seen=a_seen,
            auctions_accessible=p_accessible,
            bids_submitted=p_bids,
            no_bid_count=p_no_bids,
            auctions_won=p_won,
            auctions_lost=p_lost,
            total_gross_ev=p_gross,
            total_exec_cost=p_exec,
            total_net_ev_before_bid=p_net_ev,
            total_bids_paid=p_paid,
            total_revert_gas=p_revert,
            daily_profits=p_daily_profits,
            daily_revert_gas=p_daily_reverts,
            event_deltas=p_event_deltas,
        )

        breakdown = tuple(
            ProtocolSimulationBreakdown(
                protocol=proto,
                flash_fee_bps=PROTOCOL_FLASH_FEE_BPS[proto],
                auctions_seen=int(proto_stats[proto]["seen"]),
                bids_submitted=int(proto_stats[proto]["bids"]),
                auctions_won=int(proto_stats[proto]["won"]),
                total_flash_fee_usd=proto_stats[proto]["flash_fee"],
                total_net_ev_before_bid_usd=proto_stats[proto]["net_ev"],
                total_bids_paid_usd=proto_stats[proto]["paid"],
                total_net_profit_usd=proto_stats[proto]["profit"],
            )
            for proto in ("morpho", "hyperlend")
        )

        return OevSessionForecast(
            regime=regime,
            hype_shock_pct=profile.hype_shock_pct,
            days=days,
            seed=seed,
            now_ms=now_ms,
            competitor_bid_share_min=share_min,
            competitor_bid_share_max=share_max,
            redstone_atom_solver=atom_metrics,
            public_mempool_keeper=public_metrics,
            atom_vs_public_profit_advantage_usd=(
                atom_metrics.total_net_profit_usd - public_metrics.total_net_profit_usd
            ),
            atom_vs_public_capture_rate_delta=(atom_metrics.capture_rate - public_metrics.capture_rate),
            revert_gas_saved_usd=(
                public_metrics.total_revert_gas_burned_usd - atom_metrics.total_revert_gas_burned_usd
            ),
            protocol_breakdown=breakdown,
            daily_atom_profits_usd=tuple(a_daily_profits),
            daily_public_profits_usd=tuple(p_daily_profits),
        )


# ---------------------------------------------------------------------------
# Component 3: Canonical serialization, tamper-evident snapshot & causal replay
# ---------------------------------------------------------------------------


def _json_value(value: object) -> object:
    if isinstance(value, Decimal):
        with localcontext(_JSON_CTX):
            rounded = value.quantize(_JSON_QUANTUM, rounding=ROUND_HALF_EVEN)
        if rounded.is_zero():
            return "0"
        text = format(rounded, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    if isinstance(value, Mapping):
        return {str(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    return value


def _canonical_bytes(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=True,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")


def _sha256(value: object) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


_SNAPSHOT_FIELDS: frozenset[str] = frozenset({
    "schema",
    "paper_shadow_only",
    "live_order_capable",
    "three_plane_isolated",
    "execution_mode",
    "now_ms",
    "config",
    "bid_decisions",
    "regime_forecasts",
    "summary",
    "warnings",
    "content_sha256",
})


def build_redstone_atom_snapshot(
    opportunities: Iterable[OevAuctionOpportunity | Mapping],
    *,
    now_ms: int,
    config: OevBiddingConfig | None = None,
    regimes: Sequence[str] = DEFAULT_REGIMES,
    simulation_days: int = 30,
    seed: int = SAMPLE_SEED,
) -> dict:
    """Build a canonical, SHA-256-sealed ``apex.redstone_atom_oev.v1`` paper snapshot."""
    now_ms = _strict_int(now_ms, "now_ms", 0)
    cfg = OevBiddingConfig() if config is None else config
    if not isinstance(cfg, OevBiddingConfig):
        raise ValueError("config must be an OevBiddingConfig instance")
    simulation_days = _strict_int(simulation_days, "simulation_days", 1, 365)
    seed = _strict_int(seed, "seed", 0)
    if isinstance(regimes, (str, bytes)) or not isinstance(regimes, Sequence):
        raise ValueError("regimes must be a sequence of regime names")
    dedup_regimes: list[str] = []
    for r in regimes:
        if r not in REGIME_PROFILES:
            raise ValueError(f"unsupported regime {r!r}")
        if r not in dedup_regimes:
            dedup_regimes.append(r)

    decisions: list[OevBidDecision] = []
    for raw in opportunities:
        decisions.append(price_oev_liquidation_bid(raw, now_ms=now_ms, config=cfg))

    decisions.sort(key=lambda d: (-d.expected_net_profit_usd, d.auction_id))

    forecasts: dict[str, dict] = {}
    for regime_name in dedup_regimes:
        forecast = simulate_oev_session(
            regime=regime_name,
            days=simulation_days,
            now_ms=now_ms,
            seed=seed,
            config=cfg,
        )
        forecasts[regime_name] = asdict(forecast)

    warnings: set[str] = set()
    if not decisions:
        warnings.add("NO_OPPORTUNITIES")
    invalid_count = sum(1 for d in decisions if not d.telemetry_valid)
    if invalid_count:
        warnings.add("INVALID_OR_STALE_TELEMETRY_PRESENT")

    with localcontext(_CTX):
        bid_rows = [d for d in decisions if d.should_bid]
        no_bid_rows = [d for d in decisions if not d.should_bid]
        total_expected_net_profit = sum((d.expected_net_profit_usd for d in bid_rows), _ZERO)
        total_bid_commitment = sum((d.bid_usd for d in bid_rows), _ZERO)
        total_profit_if_all_won = sum((d.profit_if_won_usd for d in bid_rows), _ZERO)
        morpho_rows = [d for d in bid_rows if d.protocol == "morpho"]
        hyperlend_rows = [d for d in bid_rows if d.protocol == "hyperlend"]

        summary = {
            "opportunities_evaluated": len(decisions),
            "valid_telemetry_count": len(decisions) - invalid_count,
            "invalid_telemetry_count": invalid_count,
            "bids_recommended": len(bid_rows),
            "no_bid_count": len(no_bid_rows),
            "total_bid_commitment_usd": total_bid_commitment,
            "total_profit_if_all_won_usd": total_profit_if_all_won,
            "total_expected_net_profit_usd": total_expected_net_profit,
            "morpho_bids": len(morpho_rows),
            "hyperlend_bids": len(hyperlend_rows),
            "regimes_simulated": dedup_regimes,
            "simulation_days": simulation_days,
        }

    payload = _json_value({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "execution_mode": EXECUTION_MODE,
        "now_ms": now_ms,
        "config": asdict(cfg),
        "bid_decisions": [asdict(d) for d in decisions],
        "regime_forecasts": forecasts,
        "summary": summary,
        "warnings": sorted(warnings),
    })
    return {**payload, "content_sha256": _sha256(payload)}


def verify_redstone_atom_snapshot(snapshot: object) -> bool:
    """Verify schema, Lane A safety flags, bid invariants, 0x redaction, and SHA-256 seal."""
    if not isinstance(snapshot, Mapping) or snapshot.keys() != _SNAPSHOT_FIELDS:
        return False
    if (
        snapshot["schema"] != SCHEMA
        or snapshot["paper_shadow_only"] is not True
        or snapshot["live_order_capable"] is not False
        or snapshot["three_plane_isolated"] is not True
        or snapshot["execution_mode"] != EXECUTION_MODE
        or type(snapshot["now_ms"]) is not int
        or snapshot["now_ms"] < 0
        or not isinstance(snapshot["config"], dict)
        or not isinstance(snapshot["bid_decisions"], list)
        or not isinstance(snapshot["regime_forecasts"], dict)
        or not isinstance(snapshot["summary"], dict)
        or not isinstance(snapshot["warnings"], list)
    ):
        return False

    for dec in snapshot["bid_decisions"]:
        if not isinstance(dec, dict):
            return False
        if dec.get("dry_run_only") is not True or dec.get("requires_owner_approval") is not True:
            return False
        if dec.get("should_bid") is True:
            try:
                bid_u = _D(str(dec["bid_usd"]))
                min_p = _D(str(dec["min_profit_usd"]))
                net_ev = _D(str(dec["net_ev_before_bid_usd"]))
                profit_won = _D(str(dec["profit_if_won_usd"]))
            except (KeyError, InvalidOperation, ValueError):
                return False
            if bid_u + min_p > net_ev or profit_won <= _ZERO or bid_u < _ZERO:
                return False

    expected = snapshot["content_sha256"]
    if not isinstance(expected, str) or re.fullmatch("[0-9a-f]{64}", expected) is None:
        return False

    payload = dict(snapshot)
    del payload["content_sha256"]
    try:
        _check_keys(payload)
        canonical = _canonical_bytes(payload)
    except (TypeError, ValueError, RecursionError):
        return False

    decoded = canonical.decode("ascii")
    if _ADDRESS.search(decoded) or _HEX64.search(decoded):
        return False

    actual = hashlib.sha256(canonical).hexdigest()
    return hmac.compare_digest(expected, actual)


_FRAME_FIELDS: frozenset[str] = frozenset({
    "now_ms",
    "opportunities",
    "observed_competitor_bid_share",
})


def oev_solver_digest_series(
    frames: Iterable[Mapping],
    *,
    config: OevBiddingConfig | None = None,
) -> list[int]:
    """Causal chained SHA-256 digest series for ``apex.replay_harness.prove_causality``.

    Each frame is ``{"now_ms": int, "opportunities": [...], "observed_competitor_bid_share"?: Decimal}``.
    Frame ``i``'s digest depends strictly on frames ``[0..i]`` (current opportunities priced at
    ``now_ms``, prior chain digest, and running causal counts). Malformed or non-advancing
    frames emit a fixed unavailable digest and leave the causal chain untouched.
    """
    cfg = OevBiddingConfig() if config is None else config
    if not isinstance(cfg, OevBiddingConfig):
        raise ValueError("config must be an OevBiddingConfig instance")

    unavailable = int(_sha256({"schema": SCHEMA, "status": "INVALID_REPLAY_FRAME"}), 16)
    digests: list[int] = []
    last_now = -1
    chain = "0" * 64
    cum_bids = 0
    cum_expected_profit = _ZERO
    prior_rival_share_sum = _ZERO
    prior_rival_count = 0

    for frame in frames:
        _check_keys(frame)
        if (
            not isinstance(frame, Mapping)
            or not {"now_ms", "opportunities"} <= frame.keys() <= _FRAME_FIELDS
        ):
            digests.append(unavailable)
            continue

        raw_now = frame["now_ms"]
        if type(raw_now) is not int or raw_now <= last_now or raw_now > 2**63 - 1:
            digests.append(unavailable)
            continue

        raw_opps = frame["opportunities"]
        if not isinstance(raw_opps, (list, tuple)):
            digests.append(unavailable)
            continue

        obs_share: Decimal | None = None
        if "observed_competitor_bid_share" in frame and frame["observed_competitor_bid_share"] is not None:
            try:
                obs_share = _telemetry_decimal(frame["observed_competitor_bid_share"], "INVALID_SHARE")
            except OevTelemetryError:
                digests.append(unavailable)
                continue
            if not _ZERO <= obs_share <= _ONE:
                digests.append(unavailable)
                continue

        # Causal prior empirical mean (strictly from frames < i, never from i or future).
        prior_mean_rival = (
            prior_rival_share_sum / _D(prior_rival_count) if prior_rival_count > 0 else None
        )

        decisions = [price_oev_liquidation_bid(opp, now_ms=raw_now, config=cfg) for opp in raw_opps]
        decisions.sort(key=lambda d: (-d.expected_net_profit_usd, d.auction_id))

        with localcontext(_CTX):
            frame_bids = sum(1 for d in decisions if d.should_bid)
            frame_expected_profit = sum(
                (d.expected_net_profit_usd for d in decisions if d.should_bid), _ZERO
            )
            cum_bids += frame_bids
            cum_expected_profit += frame_expected_profit

        frame_payload = _json_value({
            "schema": SCHEMA,
            "previous_digest": chain,
            "now_ms": raw_now,
            "decisions": [asdict(d) for d in decisions],
            "prior_mean_competitor_bid_share": prior_mean_rival,
            "cumulative_bids": cum_bids,
            "cumulative_expected_profit_usd": cum_expected_profit,
        })
        chain = _sha256(frame_payload)
        digests.append(int(chain, 16))
        last_now = raw_now

        if obs_share is not None:
            with localcontext(_CTX):
                prior_rival_share_sum += obs_share
                prior_rival_count += 1

    return digests


# ---------------------------------------------------------------------------
# Offline synthetic sample & atomic CLI
# ---------------------------------------------------------------------------


def sample_oev_opportunities(now_ms: int = SAMPLE_NOW_MS) -> list[OevAuctionOpportunity]:
    """Deterministic, synthetic HyperEVM OEV liquidation opportunities (zero network)."""
    now_ms = _strict_int(now_ms, "now_ms", 0)
    return [
        # 1. Morpho Blue HYPE/USDC (0 bp flash loan, 741 bps bonus, 6 competitors) -> profitable BID.
        OevAuctionOpportunity(
            auction_id="syn-atom-morpho-hype-001",
            protocol="morpho",
            collateral_asset="HYPE",
            debt_asset="USDC",
            seize_value_usd=_D("53705"),
            repay_value_usd=_D("50000"),
            liquidation_bonus_bps=_D("741"),
            swap_slippage_bps=_D("32"),
            flash_fee_bps=_D("0"),
            gas_cost_usd=_D("1.80"),
            oracle_price_stale_risk_bps=_D("15"),
            competitor_count=6,
            protocol_oev_share_floor_pct=_D("35"),
            timestamp_ms=now_ms - 180,
        ),
        # 2. HyperLend HYPE/USDT0 (4 bp flash loan, 500 bps bonus, 5 competitors) -> profitable BID.
        OevAuctionOpportunity(
            auction_id="syn-atom-hyperlend-hype-002",
            protocol="hyperlend",
            collateral_asset="HYPE",
            debt_asset="USDT0",
            seize_value_usd=_D("31500"),
            repay_value_usd=_D("30000"),
            liquidation_bonus_bps=_D("500"),
            swap_slippage_bps=_D("28"),
            flash_fee_bps=_D("4"),
            gas_cost_usd=_D("1.60"),
            oracle_price_stale_risk_bps=_D("12"),
            competitor_count=5,
            protocol_oev_share_floor_pct=_D("35"),
            timestamp_ms=now_ms - 220,
        ),
        # 3. Morpho Blue UBTC/USDC uncontested pocket (0 competitors -> floor bid 35%).
        OevAuctionOpportunity(
            auction_id="syn-atom-morpho-ubtc-003",
            protocol="morpho",
            collateral_asset="UBTC",
            debt_asset="USDC",
            seize_value_usd=_D("104384.13"),
            repay_value_usd=_D("100000"),
            liquidation_bonus_bps=_D("438.41"),
            swap_slippage_bps=_D("45"),
            flash_fee_bps=_D("0"),
            gas_cost_usd=_D("2.20"),
            oracle_price_stale_risk_bps=_D("10"),
            competitor_count=0,
            protocol_oev_share_floor_pct=_D("35"),
            timestamp_ms=now_ms - 150,
        ),
        # 4. Thin HyperLend dust liquidation -> fail-closed NO_BID (net EV <= min_profit_usd).
        OevAuctionOpportunity(
            auction_id="syn-atom-hyperlend-dust-004",
            protocol="hyperlend",
            collateral_asset="HYPE",
            debt_asset="USDC",
            seize_value_usd=_D("157.50"),
            repay_value_usd=_D("150"),
            liquidation_bonus_bps=_D("500"),
            swap_slippage_bps=_D("60"),
            flash_fee_bps=_D("4"),
            gas_cost_usd=_D("2.50"),
            oracle_price_stale_risk_bps=_D("20"),
            competitor_count=6,
            protocol_oev_share_floor_pct=_D("35"),
            timestamp_ms=now_ms - 120,
        ),
        # 5. Stale telemetry auction (> 2,000 ms old) -> fail-closed NO_BID.
        OevAuctionOpportunity(
            auction_id="syn-atom-morpho-stale-005",
            protocol="morpho",
            collateral_asset="kHYPE",
            debt_asset="USDC",
            seize_value_usd=_D("21482"),
            repay_value_usd=_D("20000"),
            liquidation_bonus_bps=_D("741"),
            swap_slippage_bps=_D("30"),
            flash_fee_bps=_D("0"),
            gas_cost_usd=_D("1.50"),
            oracle_price_stale_risk_bps=_D("15"),
            competitor_count=5,
            protocol_oev_share_floor_pct=_D("35"),
            timestamp_ms=now_ms - 9_500,
        ),
    ]


def _write_snapshot_atomic(path: Path, snapshot: Mapping) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _canonical_bytes(snapshot) + b"\n"
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary = Path(file.name)
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.redstone_atom_oev_sim",
        description="Offline RedStone Atom OEV liquidation bidder & multi-regime forecaster.",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run built-in deterministic HyperEVM OEV sample (zero network).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination path for atomic canonical JSON snapshot.",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=SAMPLE_NOW_MS,
        help="Explicit UTC epoch millisecond clock (no wall-clock reads).",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=30,
        help="Number of days per volatility regime simulation (1-365).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=SAMPLE_SEED,
        help="Deterministic simulation seed.",
    )
    args = parser.parse_args(argv)
    if args.now_ms < 0:
        parser.error("--now-ms must be non-negative")
    if not 1 <= args.days <= 365:
        parser.error("--days must be in [1, 365]")
    if args.seed < 0:
        parser.error("--seed must be non-negative")

    snapshot = build_redstone_atom_snapshot(
        sample_oev_opportunities(args.now_ms),
        now_ms=args.now_ms,
        simulation_days=args.days,
        seed=args.seed,
    )
    _write_snapshot_atomic(args.out, snapshot)
    print(
        _canonical_bytes({
            "out": str(args.out),
            "schema": snapshot["schema"],
            "content_sha256": snapshot["content_sha256"],
            "summary": snapshot["summary"],
        }).decode("ascii")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
