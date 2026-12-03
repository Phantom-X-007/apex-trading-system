"""Offline Multi-Chain MEV, Flash-Loan & Structural Extraction Venue Scoring Engine.

Pure Lane A research & capital-efficiency modeling engine
(``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``).

This module ranks multi-chain EVM and Non-EVM structural extraction venues
(flash arbitrage, flash liquidations, OEV sealed auctions, direct CDP
liquidations, intent flash fills, protocol Dutch auctions, and perp keeper
liquidations) using exact 60-digit ``decimal.Decimal`` arithmetic. It never
touches ``apex/live/``, never holds private keys, never signs or broadcasts
transactions, never opens network sockets, and never reads wall-clock time.

Mathematical Specification (exact ``Decimal`` at 60 significant digits)
-----------------------------------------------------------------------
1. **Raw Addressable Daily Pool (``raw_addressable_daily_usd``):**
   Deterministic structural yield model per vertical, scaled by
   ``dex_volume_24h_usd``, ``lending_borrows_usd``, ``pool_fragmentation_score``,
   and flash-loan fee hurdle drag ``fee_drag = max(0.40, 1 - flash_fee_bps / 25)``:
   - ``FLASH_ARB``:
       ``dex_vol * ((0.15 + 0.85 * frag) / 10_000) * fee_drag``
   - ``FLASH_LIQUIDATION``:
       ``lending_borrows * 0.000030 * fee_drag``
   - ``OEV_AUCTION``:
       ``lending_borrows * 0.000035 * fee_drag``
   - ``CDP_DIRECT_LIQ``:
       ``lending_borrows * 0.000028 * fee_drag``
   - ``INTENT_FLASH_FILL``:
       ``dex_vol * ((0.15 + 0.45 * frag) / 10_000) * fee_drag``
   - ``PROTOCOL_DUTCH_AUCTION``:
       ``(dex_vol * 0.000008 + lending_borrows * 0.000018) * (0.60 + 0.40 * frag) * fee_drag``
   - ``PERP_KEEPER_LIQ``:
       ``(dex_vol * 0.000020 + lending_borrows * 0.000025) * fee_drag``

2. **OEV Skim Adjustment & OEV Solver Unlock:**
   - When ``oev_solver_enabled is False``:
       ``effective_oev_skim_fraction = venue.oev_skim_fraction``
       ``gross_addressable_daily_usd = raw_addressable_daily_usd * (1 - effective_oev_skim_fraction)``
       ``effective_ordering_model    = venue.ordering_model``
       ``effective_burn_fraction     = ORDERING_BASE_BURN_FRACTION[effective_ordering_model]``
       ``effective_revert_base_usd   = ORDERING_REVERT_DRAG_USD[effective_ordering_model]``
   - When ``oev_solver_enabled is True`` (e.g., RedStone Atom / Chainlink SVR solver):
       ``effective_oev_skim_fraction = 0``  (full OEV auction pool unlocked)
       ``gross_addressable_daily_usd = raw_addressable_daily_usd``
       ``effective_ordering_model    = "OEV_SEALED_AUCTION"``
       ``effective_burn_fraction     = venue.oev_solver_bid_share``  (higher sealed bid share)
       ``effective_revert_base_usd   = 0``  (off-chain sealed bids burn zero on-chain revert gas)

3. **Nonlinear Competition-Adjusted Capture Probability & Net Daily EV:**
   - Exact rational saturation decay:
       * ``OEV_SEALED_AUCTION``: ``saturation_survival = (1 - s)^2`` (symmetric sealed auction)
       * All race-based models:  ``saturation_survival = (1 - s)^3`` (latency/PGA arms race)
   - Underfunded infra adequacy (when ``max_monthly_infra_budget_usd`` is configured and
     below ``venue.monthly_infra_usd``):
       ``infra_adequacy = (max_monthly_infra_budget_usd / venue.monthly_infra_usd)^2``
     else ``1``.
   - ``capture_probability = clamp(0.20 * saturation_survival * ordering_factor * infra_mult * infra_adequacy, 0, 0.85)``
   - Exact daily PnL conservation identity:
       ``gross_captured_daily_usd        = gross_addressable_daily_usd * capture_probability``
       ``priority_and_bid_burn_daily_usd = gross_captured_daily_usd * effective_burn_fraction``
       ``revert_gas_drag_daily_usd       = effective_revert_base_usd * s^2``
       ``amortized_daily_infra_usd       = monthly_infra_usd / amortization_days``
       ``expected_net_daily_usd          = gross_captured_daily_usd - priority_and_bid_burn_daily_usd
                                           - revert_gas_drag_daily_usd - amortized_daily_infra_usd``

4. **Capital-Efficiency, Engineering Velocity & Payback Metrics:**
   - ``net_daily_per_100_infra = expected_net_daily_usd * 100 / monthly_infra_usd``
     (``None`` if ``monthly_infra_usd == 0``)
   - ``net_daily_per_eng_day   = expected_net_daily_usd / eng_days_to_live``
   - ``launch_cost_usd         = monthly_infra_usd + gas_float_usd``
   - ``payback_days            = None`` (``payback_status = "UNPROFITABLE"``) when ``expected_net_daily_usd <= 0``;
     otherwise ``launch_cost_usd / max(expected_net_daily_usd, payback_epsilon_usd)``.

5. **Budget-Constrained Non-Overlapping Portfolio Optimizer:**
   ``select_optimal_venue_stack(venues, max_launch_budget_usd, max_eng_days, zero_collateral_only=True)``
   solves the exact grouped 0/1 multidimensional knapsack (budget + engineering days +
   mutual exclusivity per ``exclusivity_group``) via branch-and-bound for up to 24 groups
   with deterministic efficiency-greedy fallback for oversized catalogs.

6. **Causal Prefix-Invariance Proof & Host-Path-Free Atomic CLI:**
   - ``venue_ranking_digest_series`` + ``prove_causality`` verify counterfactual future
     perturbation invariance (``truncate``, ``shuffle``, ``reverse``, ``negate``, ``perturb``)
     via ``prefix_sha256`` digests.
   - ``python -m apex.multichain_mev_venue_scorer --offline-sample --out state/multichain_mev_venues.json``
     writes a canonical, host-path-free, tamper-evident JSON report atomically.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import hmac
import json
import os
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass, replace
from decimal import (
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

# ---------------------------------------------------------------------------
# Module-level Lane A boundary & schema constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED = True
SCHEMA = "apex.multichain_mev_venue_scorer.v1"

SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z

_D = Decimal
_ZERO = _D(0)
_ONE = _D(1)
_HUNDRED = _D(100)
_BPS = _D(10_000)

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
_JSON_QUANTUM = _D("1e-12")
_MAX_VENUES = 2_000
_MAX_EPOCH_MS = 253_402_300_799_999
_MAX_EXACT_GROUPS = 24
_MAX_BNB_NODES = 150_000

# ---------------------------------------------------------------------------
# Controlled vocabularies
# ---------------------------------------------------------------------------

CHAIN_FAMILY_EVM = "EVM"
CHAIN_FAMILY_NON_EVM = "NON_EVM"
VALID_CHAIN_FAMILIES: frozenset[str] = frozenset({CHAIN_FAMILY_EVM, CHAIN_FAMILY_NON_EVM})

EVM_CHAINS: tuple[str, ...] = (
    "HyperEVM",
    "Sonic",
    "Berachain",
    "Monad",
    "Unichain",
    "Sei EVM",
    "Avalanche",
    "BNB Chain",
    "Polygon",
    "Arbitrum",
    "Base",
    "Optimism",
    "Ethereum",
)
NON_EVM_CHAINS: tuple[str, ...] = (
    "Sui PTB",
    "Solana Jito",
    "Aptos",
)
SUPPORTED_CHAINS: frozenset[str] = frozenset(EVM_CHAINS + NON_EVM_CHAINS)

VALID_VERTICALS: tuple[str, ...] = (
    "FLASH_ARB",
    "FLASH_LIQUIDATION",
    "OEV_AUCTION",
    "CDP_DIRECT_LIQ",
    "INTENT_FLASH_FILL",
    "PROTOCOL_DUTCH_AUCTION",
    "PERP_KEEPER_LIQ",
)
_VERTICAL_SET: frozenset[str] = frozenset(VALID_VERTICALS)

VALID_ORDERING_MODELS: tuple[str, ...] = (
    "PUBLIC_PGA",
    "PRIORITY_FEE_BURN",
    "FCFS_TIMEBOOST",
    "FLASHBLOCKS_200MS",
    "PRIVATE_PBS",
    "SUI_MYSTICETI_PTB",
    "OEV_SEALED_AUCTION",
)
_ORDERING_SET: frozenset[str] = frozenset(VALID_ORDERING_MODELS)

VALID_EXECUTOR_COMPAT: tuple[str, ...] = (
    "DROP_IN_V21",
    "MINOR_ADAPTER",
    "DIRECT_EOA_NO_CONTRACT",
    "SUI_PTB_NO_CONTRACT",
    "NEW_RUST_PROGRAM",
)
_COMPAT_SET: frozenset[str] = frozenset(VALID_EXECUTOR_COMPAT)

VALID_TIERS: tuple[str, ...] = (
    "DEPLOY_NOW",
    "NEXT_WAVE",
    "WATCHLIST",
    "AVOID_SATURATED",
)
TIER_PRIORITY: Mapping[str, int] = {
    "DEPLOY_NOW": 0,
    "NEXT_WAVE": 1,
    "WATCHLIST": 2,
    "AVOID_SATURATED": 3,
}

VALID_INFRA_TIERS: tuple[str, ...] = (
    "PUBLIC_RPC",
    "LEAN_VPS",
    "DEDICATED_NODE",
    "COLOCATED_RUST",
)
INFRA_TIER_MULTIPLIER: Mapping[str, Decimal] = {
    "PUBLIC_RPC": _D("0.35"),
    "LEAN_VPS": _D("1.00"),
    "DEDICATED_NODE": _D("1.45"),
    "COLOCATED_RUST": _D("1.90"),
}

ORDERING_CAPTURE_FACTOR: Mapping[str, Decimal] = {
    "PUBLIC_PGA": _D("0.65"),
    "PRIORITY_FEE_BURN": _D("0.78"),
    "FCFS_TIMEBOOST": _D("0.18"),
    "FLASHBLOCKS_200MS": _D("0.14"),
    "PRIVATE_PBS": _D("0.16"),
    "SUI_MYSTICETI_PTB": _D("0.88"),
    "OEV_SEALED_AUCTION": _D("0.82"),
}

ORDERING_BASE_BURN_FRACTION: Mapping[str, Decimal] = {
    "PUBLIC_PGA": _D("0.45"),
    "PRIORITY_FEE_BURN": _D("0.38"),
    "FCFS_TIMEBOOST": _D("0.62"),
    "FLASHBLOCKS_200MS": _D("0.72"),
    "PRIVATE_PBS": _D("0.92"),
    "SUI_MYSTICETI_PTB": _D("0.18"),
    "OEV_SEALED_AUCTION": _D("0.78"),
}

ORDERING_REVERT_DRAG_USD: Mapping[str, Decimal] = {
    "PUBLIC_PGA": _D("18.00"),
    "PRIORITY_FEE_BURN": _D("8.00"),
    "FCFS_TIMEBOOST": _D("28.00"),
    "FLASHBLOCKS_200MS": _D("32.00"),
    "PRIVATE_PBS": _D("6.00"),
    "SUI_MYSTICETI_PTB": _D("2.50"),
    "OEV_SEALED_AUCTION": _D("0.00"),
}

EXECUTOR_COMPAT_MULTIPLIER: Mapping[str, Decimal] = {
    "DROP_IN_V21": _D("1.25"),
    "DIRECT_EOA_NO_CONTRACT": _D("1.20"),
    "SUI_PTB_NO_CONTRACT": _D("1.15"),
    "MINOR_ADAPTER": _D("1.00"),
    "NEW_RUST_PROGRAM": _D("0.70"),
}

_SATURATED_ORDERING_MODELS: frozenset[str] = frozenset({
    "FLASHBLOCKS_200MS",
    "FCFS_TIMEBOOST",
    "PRIVATE_PBS",
})

_BASE_CAPTURE_CEILING = _D("0.20")
_MAX_CAPTURE_PROBABILITY = _D("0.85")

# ---------------------------------------------------------------------------
# Security redaction & three-plane isolation
# ---------------------------------------------------------------------------

_HEX64_RE = re.compile(r"(?<![0-9a-fA-F])0x[a-fA-F0-9]{64}(?![0-9a-fA-F])")
_ADDRESS_RE = re.compile(r"(?<![0-9a-fA-F])0x[a-fA-F0-9]{40}(?![0-9a-fA-F])")
_URL_RE = re.compile(r"(?:https?|wss?)://[^\s'\"`<>)]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_SK_TOKEN_RE = re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}\b")
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:\\[^\s'\"`<>|]+")
_UNIX_HOME_RE = re.compile(r"(?:/Users/|/home/|/root/)[^\s'\"`<>|]+")
_DECIMAL_TEXT_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")

_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization", "authtoken",
    "bearertoken", "clientsecret", "credential", "credentials", "mnemonic", "passphrase",
    "password", "privatekey", "deployerkey", "operatorkey", "hlmainnetagentkey",
    "hltestnetkey", "apextoken", "refreshtoken", "secret", "secretkey", "seedphrase",
    "signingkey", "solverkey", "token", "walletkey", "walletprivatekey",
    "customerid", "customer", "customers", "customername", "customeremail",
    "customerwallet", "email", "emailaddress", "phone", "phonenumber", "fullname",
    "firstname", "lastname", "ssn", "taxid", "passport", "nationalid", "homeaddress",
    "ipaddress", "kyc", "kycdata", "pii", "userorders", "clientorders",
})
_FORBIDDEN_PREFIXES: tuple[str, ...] = ("customer",)


class ThreePlaneIsolationError(ValueError):
    """Input carried forbidden secret, signing, or customer/PII fields."""


# ---------------------------------------------------------------------------
# Public data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VenueSpec:
    """Economic & technical specification for one chain/vertical extraction venue."""

    venue_id: str
    chain: str
    chain_family: str
    vertical: str
    dex_volume_24h_usd: Decimal
    lending_borrows_usd: Decimal
    pool_fragmentation_score: Decimal
    ordering_model: str
    oev_skim_fraction: Decimal
    competitor_saturation: Decimal
    sealed_executor_compat: str
    collateral_required_usd: Decimal
    monthly_infra_usd: Decimal
    gas_float_usd: Decimal
    eng_days_to_live: Decimal
    tvl_usd: Decimal = _ZERO
    flash_fee_bps: Decimal = _ZERO
    oev_solver_enabled: bool = False
    oev_solver_bid_share: Decimal = _D("0.78")
    exclusivity_group: str = ""
    notes: str = ""

    def __post_init__(self) -> None:
        validated = _validate_venue_fields(self)
        for name, val in validated.items():
            object.__setattr__(self, name, val)


@dataclass(frozen=True, slots=True)
class ScoringConfig:
    """Configurable guardrails and budget context for venue scoring."""

    infra_tier: str = "LEAN_VPS"
    max_monthly_infra_budget_usd: Decimal | None = None
    amortization_days: Decimal = _D("30")
    min_net_daily_for_deploy_usd: Decimal = _D("15")
    min_net_daily_for_next_wave_usd: Decimal = _D("5")
    max_payback_days_deploy: Decimal = _D("30")
    max_payback_days_next_wave: Decimal = _D("90")
    saturation_avoid_threshold: Decimal = _D("0.85")
    max_eng_days_for_deploy_now: Decimal = _D("4")
    payback_epsilon_usd: Decimal = _D("0.000001")

    def __post_init__(self) -> None:
        tier = self.infra_tier
        if not isinstance(tier, str) or tier not in INFRA_TIER_MULTIPLIER:
            raise ValueError(f"infra_tier must be one of {VALID_INFRA_TIERS}")
        budget = None
        if self.max_monthly_infra_budget_usd is not None:
            budget = _strict_decimal(self.max_monthly_infra_budget_usd, "max_monthly_infra_budget_usd")
            if budget <= _ZERO:
                raise ValueError("max_monthly_infra_budget_usd must be strictly positive when set")
        amort = _positive_decimal(self.amortization_days, "amortization_days")
        min_deploy = _nonneg_decimal(self.min_net_daily_for_deploy_usd, "min_net_daily_for_deploy_usd")
        min_next = _nonneg_decimal(self.min_net_daily_for_next_wave_usd, "min_net_daily_for_next_wave_usd")
        if min_next > min_deploy:
            raise ValueError("min_net_daily_for_next_wave_usd cannot exceed min_net_daily_for_deploy_usd")
        pb_deploy = _positive_decimal(self.max_payback_days_deploy, "max_payback_days_deploy")
        pb_next = _positive_decimal(self.max_payback_days_next_wave, "max_payback_days_next_wave")
        if pb_next < pb_deploy:
            raise ValueError("max_payback_days_next_wave must be >= max_payback_days_deploy")
        sat_thresh = _unit_decimal(self.saturation_avoid_threshold, "saturation_avoid_threshold")
        max_eng_deploy = _positive_decimal(self.max_eng_days_for_deploy_now, "max_eng_days_for_deploy_now")
        eps = _positive_decimal(self.payback_epsilon_usd, "payback_epsilon_usd")
        if eps > _D("1"):
            raise ValueError("payback_epsilon_usd must be <= 1")

        object.__setattr__(self, "infra_tier", tier)
        object.__setattr__(self, "max_monthly_infra_budget_usd", budget)
        object.__setattr__(self, "amortization_days", amort)
        object.__setattr__(self, "min_net_daily_for_deploy_usd", min_deploy)
        object.__setattr__(self, "min_net_daily_for_next_wave_usd", min_next)
        object.__setattr__(self, "max_payback_days_deploy", pb_deploy)
        object.__setattr__(self, "max_payback_days_next_wave", pb_next)
        object.__setattr__(self, "saturation_avoid_threshold", sat_thresh)
        object.__setattr__(self, "max_eng_days_for_deploy_now", max_eng_deploy)
        object.__setattr__(self, "payback_epsilon_usd", eps)


@dataclass(frozen=True, slots=True)
class VenueScore:
    """Exact-Decimal economic & capital-efficiency score for one venue."""

    venue_id: str
    chain: str
    chain_family: str
    vertical: str
    ordering_model: str
    effective_ordering_model: str
    sealed_executor_compat: str
    exclusivity_group: str
    oev_solver_enabled: bool
    competitor_saturation: Decimal
    collateral_required_usd: Decimal
    monthly_infra_usd: Decimal
    gas_float_usd: Decimal
    eng_days_to_live: Decimal
    raw_addressable_daily_usd: Decimal
    effective_oev_skim_fraction: Decimal
    gross_addressable_daily_usd: Decimal
    capture_probability: Decimal
    gross_captured_daily_usd: Decimal
    effective_burn_fraction: Decimal
    priority_and_bid_burn_daily_usd: Decimal
    revert_gas_drag_daily_usd: Decimal
    amortized_daily_infra_usd: Decimal
    expected_net_daily_usd: Decimal
    net_daily_per_100_infra: Decimal | None
    net_daily_per_eng_day: Decimal
    launch_cost_usd: Decimal
    total_capital_required_usd: Decimal
    payback_days: Decimal | None
    payback_status: str
    executor_compat_multiplier: Decimal
    composite_score: Decimal
    tier: str
    tier_reasons: tuple[str, ...]
    rank: int = 0


@dataclass(frozen=True, slots=True)
class PortfolioSelection:
    """Optimal non-overlapping budget- & engineering-constrained venue stack."""

    selected_venues: tuple[VenueScore, ...]
    excluded_venues: tuple[tuple[str, str], ...]
    max_launch_budget_usd: Decimal
    max_eng_days: Decimal
    zero_collateral_only: bool
    solver_mode: str
    total_monthly_infra_usd: Decimal
    total_gas_float_usd: Decimal
    total_collateral_usd: Decimal
    total_launch_cost_usd: Decimal
    remaining_budget_usd: Decimal
    total_eng_days: Decimal
    remaining_eng_days: Decimal
    total_expected_net_daily_usd: Decimal
    portfolio_net_daily_per_100_infra: Decimal | None
    portfolio_net_daily_per_eng_day: Decimal | None
    portfolio_payback_days: Decimal | None
    portfolio_payback_status: str
    conservation_ok: bool


# ---------------------------------------------------------------------------
# Scrubbing & strict fail-closed validation
# ---------------------------------------------------------------------------


def scrub_text(text: str) -> str:
    """Mask 0x addresses/hex64 literals, URLs, tokens, and host filesystem paths."""
    cleaned = _HEX64_RE.sub(
        lambda m: "[redacted64]-" + hashlib.sha256(m[0].lower().encode("ascii")).hexdigest()[:16],
        text,
    )
    cleaned = _ADDRESS_RE.sub(
        lambda m: "[redacted]-" + hashlib.sha256(m[0].lower().encode("ascii")).hexdigest()[:16],
        cleaned,
    )
    cleaned = _URL_RE.sub("[redacted-url]", cleaned)
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _SK_TOKEN_RE.sub("sk-[REDACTED]", cleaned)
    cleaned = _WIN_PATH_RE.sub("[redacted-path]", cleaned)
    cleaned = _UNIX_HOME_RE.sub("[redacted-path]", cleaned)
    return cleaned


def _refuse_forbidden_keys(value: object, *, _depth: int = 0) -> None:
    if _depth > 64:
        raise ThreePlaneIsolationError("payload nesting depth exceeded")
    if is_dataclass(value) and not isinstance(value, type):
        for f in fields(value):
            _refuse_forbidden_keys(getattr(value, f.name), _depth=_depth + 1)
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ThreePlaneIsolationError("non-string mapping key rejected")
            norm = re.sub(r"[^a-z0-9]", "", key.lower())
            if norm in _FORBIDDEN_KEYS or norm.startswith(_FORBIDDEN_PREFIXES):
                raise ThreePlaneIsolationError(
                    "Three-Plane Isolation: forbidden secret, signing, or customer field rejected"
                )
            _refuse_forbidden_keys(item, _depth=_depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _refuse_forbidden_keys(item, _depth=_depth + 1)


def _strict_decimal(value: object, name: str) -> Decimal:
    """Parse exact finite Decimal; fail closed on float, bool, None, NaN, Inf."""
    if type(value) not in (Decimal, int, str):
        raise ValueError(
            f"{name} must be Decimal, int, or decimal string (float/bool/None refused for exact Decimal safety)"
        )
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped or len(stripped) > 80 or not _DECIMAL_TEXT_RE.fullmatch(stripped):
            raise ValueError(f"{name} must be a finite decimal literal")
        value = stripped
    try:
        parsed = _D(value)
    except InvalidOperation:
        raise ValueError(f"{name} must be finite decimal data") from None
    if (
        not parsed.is_finite()
        or len(parsed.as_tuple().digits) > 60
        or not -70 <= parsed.as_tuple().exponent <= 24
        or parsed.adjusted() > 24
    ):
        raise ValueError(f"{name} is non-finite or out of supported decimal precision bounds")
    return parsed


def _nonneg_decimal(value: object, name: str) -> Decimal:
    parsed = _strict_decimal(value, name)
    if parsed < _ZERO:
        raise ValueError(f"{name} must be non-negative")
    return parsed


def _positive_decimal(value: object, name: str) -> Decimal:
    parsed = _strict_decimal(value, name)
    if parsed <= _ZERO:
        raise ValueError(f"{name} must be strictly positive")
    return parsed


def _unit_decimal(value: object, name: str, *, strict_upper: bool = False) -> Decimal:
    parsed = _strict_decimal(value, name)
    if parsed < _ZERO or parsed > _ONE or (strict_upper and parsed == _ONE):
        bound = "[0, 1)" if strict_upper else "[0, 1]"
        raise ValueError(f"{name} must lie in {bound}")
    return parsed


def _strict_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{name} must be a strict boolean")
    return value


def _strict_int(value: object, name: str, minimum: int = 0, maximum: int = _MAX_EPOCH_MS) -> int:
    if type(value) is not int or not (minimum <= value <= maximum):
        raise ValueError(f"{name} must be an integer in [{minimum}, {maximum}]")
    return value


def _clean_text(value: object, name: str, *, allow_empty: bool = False, max_len: int = 160) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    cleaned = value.strip()
    if not allow_empty and not cleaned:
        raise ValueError(f"{name} must be non-empty")
    if len(cleaned) > max_len or any(not ch.isprintable() for ch in cleaned):
        raise ValueError(f"{name} contains unprintable characters or exceeds length {max_len}")
    return scrub_text(cleaned)


def _validate_venue_fields(raw: VenueSpec) -> dict[str, object]:
    venue_id = _clean_text(raw.venue_id, "venue_id", max_len=96)
    chain = _clean_text(raw.chain, "chain", max_len=64)
    chain_family = raw.chain_family
    if not isinstance(chain_family, str) or chain_family not in VALID_CHAIN_FAMILIES:
        raise ValueError(f"chain_family must be one of {sorted(VALID_CHAIN_FAMILIES)}")
    vertical = raw.vertical
    if not isinstance(vertical, str) or vertical not in _VERTICAL_SET:
        raise ValueError(f"vertical must be one of {VALID_VERTICALS}")
    ordering_model = raw.ordering_model
    if not isinstance(ordering_model, str) or ordering_model not in _ORDERING_SET:
        raise ValueError(f"ordering_model must be one of {VALID_ORDERING_MODELS}")
    compat = raw.sealed_executor_compat
    if not isinstance(compat, str) or compat not in _COMPAT_SET:
        raise ValueError(f"sealed_executor_compat must be one of {VALID_EXECUTOR_COMPAT}")

    dex_vol = _nonneg_decimal(raw.dex_volume_24h_usd, "dex_volume_24h_usd")
    borrows = _nonneg_decimal(raw.lending_borrows_usd, "lending_borrows_usd")
    frag = _unit_decimal(raw.pool_fragmentation_score, "pool_fragmentation_score")
    oev_skim = _unit_decimal(raw.oev_skim_fraction, "oev_skim_fraction")
    saturation = _unit_decimal(raw.competitor_saturation, "competitor_saturation")
    collateral = _nonneg_decimal(raw.collateral_required_usd, "collateral_required_usd")
    monthly_infra = _nonneg_decimal(raw.monthly_infra_usd, "monthly_infra_usd")
    gas_float = _nonneg_decimal(raw.gas_float_usd, "gas_float_usd")
    eng_days = _positive_decimal(raw.eng_days_to_live, "eng_days_to_live")
    tvl = _nonneg_decimal(raw.tvl_usd, "tvl_usd")
    flash_fee_bps = _nonneg_decimal(raw.flash_fee_bps, "flash_fee_bps")
    if flash_fee_bps > _D("1000"):
        raise ValueError("flash_fee_bps must lie in [0, 1000]")
    oev_enabled = _strict_bool(raw.oev_solver_enabled, "oev_solver_enabled")
    oev_bid_share = _unit_decimal(raw.oev_solver_bid_share, "oev_solver_bid_share", strict_upper=True)

    raw_group = _clean_text(raw.exclusivity_group, "exclusivity_group", allow_empty=True, max_len=128)
    group = raw_group if raw_group else f"{chain.lower()}::{vertical.lower()}"
    notes = _clean_text(raw.notes, "notes", allow_empty=True, max_len=320)

    return {
        "venue_id": venue_id,
        "chain": chain,
        "chain_family": chain_family,
        "vertical": vertical,
        "dex_volume_24h_usd": dex_vol,
        "lending_borrows_usd": borrows,
        "pool_fragmentation_score": frag,
        "ordering_model": ordering_model,
        "oev_skim_fraction": oev_skim,
        "competitor_saturation": saturation,
        "sealed_executor_compat": compat,
        "collateral_required_usd": collateral,
        "monthly_infra_usd": monthly_infra,
        "gas_float_usd": gas_float,
        "eng_days_to_live": eng_days,
        "tvl_usd": tvl,
        "flash_fee_bps": flash_fee_bps,
        "oev_solver_enabled": oev_enabled,
        "oev_solver_bid_share": oev_bid_share,
        "exclusivity_group": group,
        "notes": notes,
    }


_VENUE_FIELD_NAMES: frozenset[str] = frozenset(f.name for f in fields(VenueSpec))


def _coerce_venue(item: VenueSpec | Mapping[str, object]) -> VenueSpec:
    if isinstance(item, VenueSpec):
        return item
    if not isinstance(item, Mapping):
        raise ValueError("venue must be a VenueSpec or mapping")
    _refuse_forbidden_keys(item)
    unknown = set(item.keys()) - _VENUE_FIELD_NAMES
    if unknown:
        raise ValueError(f"unknown VenueSpec fields: {sorted(unknown)}")
    try:
        return VenueSpec(**dict(item))
    except TypeError as exc:
        raise ValueError(f"missing or invalid VenueSpec fields: {exc}") from None


def _coerce_config(cfg: ScoringConfig | Mapping[str, object] | None) -> ScoringConfig:
    if cfg is None:
        return ScoringConfig()
    if isinstance(cfg, ScoringConfig):
        return cfg
    if isinstance(cfg, Mapping):
        _refuse_forbidden_keys(cfg)
        cfg_fields = {f.name for f in fields(ScoringConfig)}
        unknown = set(cfg.keys()) - cfg_fields
        if unknown:
            raise ValueError(f"unknown ScoringConfig fields: {sorted(unknown)}")
        return ScoringConfig(**dict(cfg))
    raise ValueError("config must be a ScoringConfig, mapping, or None")


def _coerce_venues(venues: Sequence[VenueSpec | Mapping[str, object]]) -> list[VenueSpec]:
    if not isinstance(venues, (list, tuple)):
        raise ValueError("venues must be a list or tuple of VenueSpec objects")
    if len(venues) > _MAX_VENUES:
        raise ValueError(f"venues exceeds maximum supported count ({_MAX_VENUES})")
    parsed: list[VenueSpec] = []
    seen_ids: set[str] = set()
    for item in venues:
        v = _coerce_venue(item)
        if v.venue_id in seen_ids:
            raise ValueError(f"duplicate venue_id detected: {v.venue_id}")
        seen_ids.add(v.venue_id)
        parsed.append(v)
    return parsed


# ---------------------------------------------------------------------------
# Core exact-Decimal venue scoring & ranking engine
# ---------------------------------------------------------------------------


def with_oev_solver_unlock(
    venue: VenueSpec,
    *,
    bid_share: Decimal | int | str | None = None,
    venue_id_suffix: str = "",
) -> VenueSpec:
    """Return a copy of ``venue`` with OEV sealed-bid solver access unlocked.

    Unlocks the skimmed ``oev_skim_fraction`` pool (effective skim -> ``0``)
    while paying the explicit OEV auction ``bid_share`` and eliminating
    on-chain revert-gas burn.
    """
    if not isinstance(venue, VenueSpec):
        raise ValueError("venue must be a VenueSpec")
    new_bid_share = (
        venue.oev_solver_bid_share
        if bid_share is None
        else _unit_decimal(bid_share, "bid_share", strict_upper=True)
    )
    new_id = venue.venue_id + venue_id_suffix if venue_id_suffix else venue.venue_id
    return replace(
        venue,
        venue_id=new_id,
        oev_solver_enabled=True,
        oev_solver_bid_share=new_bid_share,
    )


def _raw_addressable_daily_usd(venue: VenueSpec) -> Decimal:
    """Compute exact daily gross addressable MEV pool before OEV skim."""
    fee_drag = max(_D("0.40"), _ONE - venue.flash_fee_bps / _D("25"))
    v = venue.vertical
    if v == "FLASH_ARB":
        bps = _D("0.15") + _D("0.85") * venue.pool_fragmentation_score
        return venue.dex_volume_24h_usd * (bps / _BPS) * fee_drag
    if v == "FLASH_LIQUIDATION":
        return venue.lending_borrows_usd * _D("0.000030") * fee_drag
    if v == "OEV_AUCTION":
        return venue.lending_borrows_usd * _D("0.000035") * fee_drag
    if v == "CDP_DIRECT_LIQ":
        return venue.lending_borrows_usd * _D("0.000028") * fee_drag
    if v == "INTENT_FLASH_FILL":
        bps = _D("0.15") + _D("0.45") * venue.pool_fragmentation_score
        return venue.dex_volume_24h_usd * (bps / _BPS) * fee_drag
    if v == "PROTOCOL_DUTCH_AUCTION":
        base = venue.dex_volume_24h_usd * _D("0.000008") + venue.lending_borrows_usd * _D("0.000018")
        return base * (_D("0.60") + _D("0.40") * venue.pool_fragmentation_score) * fee_drag
    if v == "PERP_KEEPER_LIQ":
        base = venue.dex_volume_24h_usd * _D("0.000020") + venue.lending_borrows_usd * _D("0.000025")
        return base * fee_drag
    raise ValueError(f"unsupported vertical: {v!r}")


def _classify_tier(
    venue: VenueSpec,
    *,
    effective_ordering: str,
    expected_net_daily: Decimal,
    launch_cost: Decimal,
    payback_days: Decimal | None,
    cfg: ScoringConfig,
) -> tuple[str, tuple[str, ...]]:
    reasons: list[str] = []
    high_sat = venue.competitor_saturation >= cfg.saturation_avoid_threshold
    saturated_ordering = effective_ordering in _SATURATED_ORDERING_MODELS
    over_infra_budget = (
        cfg.max_monthly_infra_budget_usd is not None
        and venue.monthly_infra_usd > cfg.max_monthly_infra_budget_usd
    )
    over_launch_budget = (
        cfg.max_monthly_infra_budget_usd is not None
        and launch_cost > cfg.max_monthly_infra_budget_usd
    )

    if high_sat and (
        expected_net_daily <= _ZERO
        or saturated_ordering
        or payback_days is None
        or payback_days > cfg.max_payback_days_next_wave
    ):
        reasons.append("HIGH_COMPETITOR_SATURATION")
        if saturated_ordering:
            reasons.append(f"SATURATED_ORDERING_{effective_ordering}")
        if expected_net_daily <= _ZERO:
            reasons.append("NON_POSITIVE_NET_EV")
        return "AVOID_SATURATED", tuple(reasons)

    if expected_net_daily < _D("-5"):
        reasons.append("SEVERE_NEGATIVE_NET_EV")
        if saturated_ordering:
            reasons.append(f"SATURATED_ORDERING_{effective_ordering}")
        return "AVOID_SATURATED", tuple(reasons)

    if over_infra_budget and venue.competitor_saturation >= _D("0.75"):
        reasons.append("OVER_INFRA_BUDGET_AND_CROWDED")
        return "AVOID_SATURATED", tuple(reasons)

    deploy_ready_compat = (
        venue.sealed_executor_compat != "NEW_RUST_PROGRAM"
        and venue.eng_days_to_live <= cfg.max_eng_days_for_deploy_now
    )
    if (
        expected_net_daily >= cfg.min_net_daily_for_deploy_usd
        and payback_days is not None
        and payback_days <= cfg.max_payback_days_deploy
        and not high_sat
        and deploy_ready_compat
        and not over_launch_budget
    ):
        reasons.append("POSITIVE_HIGH_NET_EV")
        reasons.append(f"FAST_PAYBACK_WITHIN_{cfg.max_payback_days_deploy}D")
        reasons.append(f"EXECUTOR_{venue.sealed_executor_compat}")
        return "DEPLOY_NOW", tuple(reasons)

    if (
        expected_net_daily >= cfg.min_net_daily_for_next_wave_usd
        and payback_days is not None
        and payback_days <= cfg.max_payback_days_next_wave
        and not over_infra_budget
    ):
        reasons.append("PROFITABLE_NEXT_WAVE")
        if not deploy_ready_compat:
            reasons.append("REQUIRES_LONGER_ENGINEERING_BUILD")
        if over_launch_budget:
            reasons.append("LAUNCH_COST_EXCEEDS_BUDGET_CAP")
        if expected_net_daily < cfg.min_net_daily_for_deploy_usd:
            reasons.append("MODERATE_DAILY_EV")
        return "NEXT_WAVE", tuple(reasons)

    if expected_net_daily <= _ZERO:
        reasons.append("NON_POSITIVE_NET_EV")
        if venue.oev_skim_fraction >= _D("0.50") and not venue.oev_solver_enabled:
            reasons.append("OEV_SKIM_BLOCKS_PUBLIC_EV")
    else:
        reasons.append("BELOW_NEXT_WAVE_THRESHOLD")
        if over_infra_budget:
            reasons.append("INFRA_EXCEEDS_BUDGET_CAP")
        if payback_days is not None and payback_days > cfg.max_payback_days_next_wave:
            reasons.append("SLOW_PAYBACK")
    return "WATCHLIST", tuple(reasons)


def score_extraction_venue(
    venue: VenueSpec | Mapping[str, object],
    config: ScoringConfig | Mapping[str, object] | None = None,
) -> VenueScore:
    """Compute exact-Decimal EV, infra ROI, payback days, and tier for one venue."""
    v = _coerce_venue(venue)
    cfg = _coerce_config(config)

    with localcontext(_CTX):
        raw_daily = _raw_addressable_daily_usd(v)

        if v.oev_solver_enabled:
            effective_skim = _ZERO
            effective_ordering = "OEV_SEALED_AUCTION"
            effective_burn = v.oev_solver_bid_share
            effective_revert_base = _ZERO
        else:
            effective_skim = v.oev_skim_fraction
            effective_ordering = v.ordering_model
            effective_burn = ORDERING_BASE_BURN_FRACTION[effective_ordering]
            effective_revert_base = ORDERING_REVERT_DRAG_USD[effective_ordering]

        gross_addressable = raw_daily * (_ONE - effective_skim)

        one_minus_sat = _ONE - v.competitor_saturation
        if effective_ordering == "OEV_SEALED_AUCTION":
            saturation_survival = one_minus_sat * one_minus_sat
        else:
            saturation_survival = one_minus_sat * one_minus_sat * one_minus_sat

        ordering_factor = ORDERING_CAPTURE_FACTOR[effective_ordering]
        infra_mult = INFRA_TIER_MULTIPLIER[cfg.infra_tier]

        if (
            cfg.max_monthly_infra_budget_usd is not None
            and v.monthly_infra_usd > cfg.max_monthly_infra_budget_usd
        ):
            ratio = cfg.max_monthly_infra_budget_usd / v.monthly_infra_usd
            infra_adequacy = ratio * ratio
        else:
            infra_adequacy = _ONE

        raw_capture = (
            _BASE_CAPTURE_CEILING
            * saturation_survival
            * ordering_factor
            * infra_mult
            * infra_adequacy
        )
        capture_prob = min(_MAX_CAPTURE_PROBABILITY, max(_ZERO, raw_capture))

        gross_captured = gross_addressable * capture_prob
        priority_burn = gross_captured * effective_burn
        revert_drag = effective_revert_base * v.competitor_saturation * v.competitor_saturation
        amortized_infra = v.monthly_infra_usd / cfg.amortization_days
        expected_net_daily = gross_captured - priority_burn - revert_drag - amortized_infra

        if v.monthly_infra_usd > _ZERO:
            net_per_100_infra: Decimal | None = (expected_net_daily * _HUNDRED) / v.monthly_infra_usd
        else:
            net_per_100_infra = None

        net_per_eng_day = expected_net_daily / v.eng_days_to_live
        launch_cost = v.monthly_infra_usd + v.gas_float_usd
        total_capital = launch_cost + v.collateral_required_usd

        if expected_net_daily <= _ZERO:
            payback_days: Decimal | None = None
            payback_status = "UNPROFITABLE"
        else:
            denom = max(expected_net_daily, cfg.payback_epsilon_usd)
            payback_days = launch_cost / denom
            payback_status = "PROFITABLE"

        compat_mult = EXECUTOR_COMPAT_MULTIPLIER[v.sealed_executor_compat]
        tier, tier_reasons = _classify_tier(
            v,
            effective_ordering=effective_ordering,
            expected_net_daily=expected_net_daily,
            launch_cost=launch_cost,
            payback_days=payback_days,
            cfg=cfg,
        )

        if expected_net_daily > _ZERO and payback_days is not None:
            infra_eff_term = (
                net_per_100_infra
                if net_per_100_infra is not None
                else expected_net_daily * _D("10")
            )
            payback_speed_term = _HUNDRED / (_ONE + payback_days)
            base_composite = (
                _D("0.40") * expected_net_daily
                + _D("0.30") * infra_eff_term
                + _D("0.20") * net_per_eng_day
                + _D("0.10") * payback_speed_term
            )
            sat_hygiene = _ONE - _D("0.50") * v.competitor_saturation * v.competitor_saturation
            composite_score = base_composite * compat_mult * sat_hygiene
        else:
            composite_score = expected_net_daily * (_ONE + v.competitor_saturation)

        return VenueScore(
            venue_id=v.venue_id,
            chain=v.chain,
            chain_family=v.chain_family,
            vertical=v.vertical,
            ordering_model=v.ordering_model,
            effective_ordering_model=effective_ordering,
            sealed_executor_compat=v.sealed_executor_compat,
            exclusivity_group=v.exclusivity_group,
            oev_solver_enabled=v.oev_solver_enabled,
            competitor_saturation=v.competitor_saturation,
            collateral_required_usd=v.collateral_required_usd,
            monthly_infra_usd=v.monthly_infra_usd,
            gas_float_usd=v.gas_float_usd,
            eng_days_to_live=v.eng_days_to_live,
            raw_addressable_daily_usd=raw_daily,
            effective_oev_skim_fraction=effective_skim,
            gross_addressable_daily_usd=gross_addressable,
            capture_probability=capture_prob,
            gross_captured_daily_usd=gross_captured,
            effective_burn_fraction=effective_burn,
            priority_and_bid_burn_daily_usd=priority_burn,
            revert_gas_drag_daily_usd=revert_drag,
            amortized_daily_infra_usd=amortized_infra,
            expected_net_daily_usd=expected_net_daily,
            net_daily_per_100_infra=net_per_100_infra,
            net_daily_per_eng_day=net_per_eng_day,
            launch_cost_usd=launch_cost,
            total_capital_required_usd=total_capital,
            payback_days=payback_days,
            payback_status=payback_status,
            executor_compat_multiplier=compat_mult,
            composite_score=composite_score,
            tier=tier,
            tier_reasons=tier_reasons,
            rank=0,
        )


def rank_extraction_venues(
    venues: Sequence[VenueSpec | Mapping[str, object]],
    cfg: ScoringConfig | Mapping[str, object] | None = None,
) -> tuple[VenueScore, ...]:
    """Pure, deterministic multi-chain venue ranker (exact Decimal).

    Ordering is invariant to input permutation: sorted by
    ``(TIER_PRIORITY[tier], -composite_score, -expected_net_daily_usd, venue_id)``.
    """
    parsed = _coerce_venues(venues)
    config = _coerce_config(cfg)
    scored = [score_extraction_venue(v, config) for v in parsed]
    scored.sort(
        key=lambda s: (
            TIER_PRIORITY[s.tier],
            -s.composite_score,
            -s.expected_net_daily_usd,
            s.venue_id,
        )
    )
    return tuple(replace(s, rank=idx) for idx, s in enumerate(scored, start=1))


# ---------------------------------------------------------------------------
# Budget-constrained optimal non-overlapping portfolio selector
# ---------------------------------------------------------------------------


def _portfolio_cost(score: VenueScore, *, zero_collateral_only: bool) -> Decimal:
    return score.launch_cost_usd if zero_collateral_only else score.total_capital_required_usd


def _solve_exact_grouped_knapsack(
    groups: list[list[VenueScore]],
    max_budget: Decimal,
    max_eng: Decimal,
    *,
    zero_collateral_only: bool,
) -> tuple[list[VenueScore], bool]:
    """Exact branch-and-bound over mutually exclusive venue groups.

    Returns ``(chosen_venues, completed_exact)``. If node budget is exceeded,
    ``completed_exact`` is ``False`` so caller falls back cleanly to greedy.
    """
    # Order groups by best efficiency ratio descending for strong initial incumbents & tight bounds.
    ordered_groups = sorted(
        groups,
        key=lambda grp: (
            -max(s.expected_net_daily_usd for s in grp),
            grp[0].exclusivity_group,
        ),
    )
    n = len(ordered_groups)
    suffix_max_net: list[Decimal] = [_ZERO] * (n + 1)
    for i in range(n - 1, -1, -1):
        suffix_max_net[i] = suffix_max_net[i + 1] + max(
            s.expected_net_daily_usd for s in ordered_groups[i]
        )

    best_metrics: tuple[Decimal, Decimal, Decimal, Decimal, tuple[str, ...]] | None = None
    best_items: list[VenueScore] = []
    nodes_visited = 0
    aborted = False

    def _is_better(
        cand: tuple[Decimal, Decimal, Decimal, Decimal, tuple[str, ...]],
        incumbent: tuple[Decimal, Decimal, Decimal, Decimal, tuple[str, ...]] | None,
    ) -> bool:
        if incumbent is None:
            return True
        if cand[:4] != incumbent[:4]:
            return cand[:4] > incumbent[:4]
        return cand[4] < incumbent[4]

    def dfs(
        idx: int,
        rem_budget: Decimal,
        rem_eng: Decimal,
        cur_net: Decimal,
        cur_cost: Decimal,
        cur_eng: Decimal,
        chosen: list[VenueScore],
    ) -> None:
        nonlocal best_metrics, best_items, nodes_visited, aborted
        if aborted:
            return
        nodes_visited += 1
        if nodes_visited > _MAX_BNB_NODES:
            aborted = True
            return

        if best_metrics is not None and cur_net + suffix_max_net[idx] < best_metrics[0]:
            return

        if idx == n:
            comp_sum = sum((s.composite_score for s in chosen), _ZERO)
            ids = tuple(sorted(s.venue_id for s in chosen))
            cand_metrics = (cur_net, comp_sum, -cur_cost, -cur_eng, ids)
            if _is_better(cand_metrics, best_metrics):
                best_metrics = cand_metrics
                best_items = list(chosen)
            return

        # Branch 1: try picking each feasible option in this exclusivity group
        for cand in ordered_groups[idx]:
            cand_cost = _portfolio_cost(cand, zero_collateral_only=zero_collateral_only)
            cand_eng = cand.eng_days_to_live
            if cand_cost <= rem_budget and cand_eng <= rem_eng:
                chosen.append(cand)
                dfs(
                    idx + 1,
                    rem_budget - cand_cost,
                    rem_eng - cand_eng,
                    cur_net + cand.expected_net_daily_usd,
                    cur_cost + cand_cost,
                    cur_eng + cand_eng,
                    chosen,
                )
                chosen.pop()

        # Branch 2: skip this group
        dfs(idx + 1, rem_budget, rem_eng, cur_net, cur_cost, cur_eng, chosen)

    dfs(0, max_budget, max_eng, _ZERO, _ZERO, _ZERO, [])
    return best_items, (not aborted)


def _solve_greedy_grouped_knapsack(
    candidates: list[VenueScore],
    max_budget: Decimal,
    max_eng: Decimal,
    *,
    zero_collateral_only: bool,
) -> list[VenueScore]:
    """Deterministic efficiency-ratio greedy selector respecting group exclusivity."""
    def _efficiency(s: VenueScore) -> tuple[Decimal, Decimal, Decimal, str]:
        cost = _portfolio_cost(s, zero_collateral_only=zero_collateral_only)
        budget_ratio = (cost / max_budget) if max_budget > _ZERO else _ZERO
        eng_ratio = (s.eng_days_to_live / max_eng) if max_eng > _ZERO else _ZERO
        denom = max(_D("0.000001"), budget_ratio + eng_ratio)
        return (-(s.expected_net_daily_usd / denom), -s.composite_score, -s.expected_net_daily_usd, s.venue_id)

    ordered = sorted(candidates, key=_efficiency)
    used_groups: set[str] = set()
    chosen: list[VenueScore] = []
    rem_budget = max_budget
    rem_eng = max_eng
    for cand in ordered:
        if cand.exclusivity_group in used_groups:
            continue
        cost = _portfolio_cost(cand, zero_collateral_only=zero_collateral_only)
        if cost <= rem_budget and cand.eng_days_to_live <= rem_eng:
            chosen.append(cand)
            used_groups.add(cand.exclusivity_group)
            rem_budget -= cost
            rem_eng -= cand.eng_days_to_live
    return chosen


def select_optimal_venue_stack(
    venues: Sequence[VenueSpec | Mapping[str, object]],
    max_launch_budget_usd: Decimal | int | str,
    max_eng_days: Decimal | int | str,
    zero_collateral_only: bool = True,
    *,
    config: ScoringConfig | Mapping[str, object] | None = None,
    allow_same_chain_different_vertical: bool = True,
    exclude_avoid_saturated: bool = True,
) -> PortfolioSelection:
    """Select the optimal non-overlapping extraction venue stack within budget & eng caps.

    Guarantees:
    - Exact ``Decimal`` sums & budget feasibility (``total_launch_cost_usd <= max_launch_budget_usd``,
      ``total_eng_days <= max_eng_days``).
    - When ``zero_collateral_only=True``, every selected venue strictly has
      ``collateral_required_usd == 0``.
    - Non-overlapping: never selects two venues in the same ``exclusivity_group``
      (or same ``chain`` when ``allow_same_chain_different_vertical=False``).
    - Never selects unprofitable (``expected_net_daily_usd <= 0``) or ``AVOID_SATURATED``
      venues (when ``exclude_avoid_saturated=True``).
    """
    budget_cap = _nonneg_decimal(max_launch_budget_usd, "max_launch_budget_usd")
    eng_cap = _nonneg_decimal(max_eng_days, "max_eng_days")
    zero_collat = _strict_bool(zero_collateral_only, "zero_collateral_only")
    same_chain_ok = _strict_bool(allow_same_chain_different_vertical, "allow_same_chain_different_vertical")
    drop_avoid = _strict_bool(exclude_avoid_saturated, "exclude_avoid_saturated")

    cfg = _coerce_config(config)
    ranked = rank_extraction_venues(venues, cfg)

    with localcontext(_CTX):
        eligible: list[VenueScore] = []
        excluded: list[tuple[str, str]] = []

        for s in ranked:
            if zero_collat and s.collateral_required_usd > _ZERO:
                excluded.append((s.venue_id, "COLLATERAL_REQUIRED"))
                continue
            if drop_avoid and s.tier == "AVOID_SATURATED":
                excluded.append((s.venue_id, "AVOID_SATURATED"))
                continue
            if s.expected_net_daily_usd <= _ZERO:
                excluded.append((s.venue_id, "NON_POSITIVE_NET_EV"))
                continue
            cost = _portfolio_cost(s, zero_collateral_only=zero_collat)
            if cost > budget_cap:
                excluded.append((s.venue_id, "OVER_BUDGET"))
                continue
            if s.eng_days_to_live > eng_cap:
                excluded.append((s.venue_id, "OVER_ENG_DAYS"))
                continue
            eligible.append(s)

        # Group by exclusivity key
        group_map: dict[str, list[VenueScore]] = {}
        for s in eligible:
            key = s.exclusivity_group if same_chain_ok else s.chain.lower()
            group_map.setdefault(key, []).append(s)

        groups = [
            sorted(items, key=lambda x: (-x.expected_net_daily_usd, -x.composite_score, x.venue_id))
            for _k, items in sorted(group_map.items())
        ]

        if not groups:
            chosen: list[VenueScore] = []
            solver_mode = "EXACT_BRANCH_AND_BOUND"
        elif len(groups) <= _MAX_EXACT_GROUPS:
            chosen, completed = _solve_exact_grouped_knapsack(
                groups, budget_cap, eng_cap, zero_collateral_only=zero_collat
            )
            if completed:
                solver_mode = "EXACT_BRANCH_AND_BOUND"
            else:
                # Re-map exclusivity keys for greedy if same_chain_ok is False
                chosen = _solve_greedy_grouped_knapsack(
                    [replace(s, exclusivity_group=(s.exclusivity_group if same_chain_ok else s.chain.lower())) for s in eligible],
                    budget_cap,
                    eng_cap,
                    zero_collateral_only=zero_collat,
                )
                chosen_ids_tmp = {s.venue_id for s in chosen}
                chosen = [s for s in eligible if s.venue_id in chosen_ids_tmp]
                solver_mode = "GREEDY_EFFICIENCY"
        else:
            chosen = _solve_greedy_grouped_knapsack(
                [replace(s, exclusivity_group=(s.exclusivity_group if same_chain_ok else s.chain.lower())) for s in eligible],
                budget_cap,
                eng_cap,
                zero_collateral_only=zero_collat,
            )
            chosen_ids_tmp = {s.venue_id for s in chosen}
            chosen = [s for s in eligible if s.venue_id in chosen_ids_tmp]
            solver_mode = "GREEDY_EFFICIENCY"

        chosen_sorted = tuple(sorted(chosen, key=lambda s: (s.rank, s.venue_id)))
        chosen_ids = {s.venue_id for s in chosen_sorted}
        chosen_groups = {
            (s.exclusivity_group if same_chain_ok else s.chain.lower()) for s in chosen_sorted
        }

        for s in eligible:
            if s.venue_id not in chosen_ids:
                gkey = s.exclusivity_group if same_chain_ok else s.chain.lower()
                reason = "EXCLUSIVITY_CONFLICT" if gkey in chosen_groups else "NOT_SELECTED_BY_OPTIMIZER"
                excluded.append((s.venue_id, reason))

        excluded.sort(key=lambda pair: pair[0])

        total_infra = sum((s.monthly_infra_usd for s in chosen_sorted), _ZERO)
        total_gas = sum((s.gas_float_usd for s in chosen_sorted), _ZERO)
        total_collat = sum((s.collateral_required_usd for s in chosen_sorted), _ZERO)
        total_cost = total_infra + total_gas + total_collat
        total_eng = sum((s.eng_days_to_live for s in chosen_sorted), _ZERO)
        total_net = sum((s.expected_net_daily_usd for s in chosen_sorted), _ZERO)

        rem_budget = budget_cap - total_cost
        rem_eng = eng_cap - total_eng

        if total_infra > _ZERO:
            port_per_100: Decimal | None = (total_net * _HUNDRED) / total_infra
        else:
            port_per_100 = None

        if total_eng > _ZERO:
            port_per_eng: Decimal | None = total_net / total_eng
        else:
            port_per_eng = None

        if not chosen_sorted:
            port_payback: Decimal | None = None
            port_status = "EMPTY"
        elif total_net <= _ZERO:
            port_payback = None
            port_status = "UNPROFITABLE"
        else:
            port_payback = total_cost / max(total_net, cfg.payback_epsilon_usd)
            port_status = "PROFITABLE"

        expected_cost_sum = sum(
            (_portfolio_cost(s, zero_collateral_only=zero_collat) for s in chosen_sorted), _ZERO
        )
        conservation_ok = (
            total_cost == expected_cost_sum
            and rem_budget >= _ZERO
            and rem_eng >= _ZERO
            and (not zero_collat or total_collat == _ZERO)
            and len(chosen_sorted) + len(excluded) == len(ranked)
        )

        return PortfolioSelection(
            selected_venues=chosen_sorted,
            excluded_venues=tuple(excluded),
            max_launch_budget_usd=budget_cap,
            max_eng_days=eng_cap,
            zero_collateral_only=zero_collat,
            solver_mode=solver_mode,
            total_monthly_infra_usd=total_infra,
            total_gas_float_usd=total_gas,
            total_collateral_usd=total_collat,
            total_launch_cost_usd=total_cost,
            remaining_budget_usd=rem_budget,
            total_eng_days=total_eng,
            remaining_eng_days=rem_eng,
            total_expected_net_daily_usd=total_net,
            portfolio_net_daily_per_100_infra=port_per_100,
            portfolio_net_daily_per_eng_day=port_per_eng,
            portfolio_payback_days=port_payback,
            portfolio_payback_status=port_status,
            conservation_ok=conservation_ok,
        )


# ---------------------------------------------------------------------------
# Default multi-chain extraction venue registry (13 EVM + 3 Non-EVM chains)
# ---------------------------------------------------------------------------


def default_multichain_venue_registry() -> tuple[VenueSpec, ...]:
    """Deterministic 2026 multi-chain MEV & structural extraction venue catalog.

    Covers all 13 EVM chains, all 3 Non-EVM chains (Sui PTB, Solana Jito, Aptos),
    all 7 structural verticals, all 7 ordering models, and all 5 executor
    compatibility classes. Calibrated offline for lean-budget deployment modeling.
    """
    return (
        # --- HyperEVM (APEX native venue; DROP_IN_V21 + Felix direct EOA + RedStone Atom OEV) ---
        VenueSpec(
            venue_id="hyperevm_flash_arb_v21",
            chain="HyperEVM",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="FLASH_ARB",
            dex_volume_24h_usd=_D("45000000"),
            lending_borrows_usd=_D("0"),
            pool_fragmentation_score=_D("0.78"),
            ordering_model="PRIORITY_FEE_BURN",
            oev_skim_fraction=_D("0.00"),
            competitor_saturation=_D("0.42"),
            sealed_executor_compat="DROP_IN_V21",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("60"),
            gas_float_usd=_D("40"),
            eng_days_to_live=_D("1.0"),
            tvl_usd=_D("380000000"),
            flash_fee_bps=_D("0"),
            notes="HyperEVM fragmented AMMs (ProjectX/KittenSwap/HyperSwap) via sealed V2.1 flash executor",
        ),
        VenueSpec(
            venue_id="hyperevm_felix_cdp_direct_liq",
            chain="HyperEVM",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="CDP_DIRECT_LIQ",
            dex_volume_24h_usd=_D("10000000"),
            lending_borrows_usd=_D("65000000"),
            pool_fragmentation_score=_D("0.68"),
            ordering_model="PRIORITY_FEE_BURN",
            oev_skim_fraction=_D("0.00"),
            competitor_saturation=_D("0.30"),
            sealed_executor_compat="DIRECT_EOA_NO_CONTRACT",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("45"),
            gas_float_usd=_D("30"),
            eng_days_to_live=_D("1.5"),
            tvl_usd=_D("210000000"),
            flash_fee_bps=_D("0"),
            notes="Felix feUSD CDP direct EOA liquidation keeper; zero contract deploy and zero OEV skim",
        ),
        VenueSpec(
            venue_id="hyperevm_morpho_public_liq",
            chain="HyperEVM",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="FLASH_LIQUIDATION",
            dex_volume_24h_usd=_D("15000000"),
            lending_borrows_usd=_D("140000000"),
            pool_fragmentation_score=_D("0.72"),
            ordering_model="PRIORITY_FEE_BURN",
            oev_skim_fraction=_D("0.85"),
            competitor_saturation=_D("0.58"),
            sealed_executor_compat="DROP_IN_V21",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("75"),
            gas_float_usd=_D("50"),
            eng_days_to_live=_D("2.0"),
            tvl_usd=_D("350000000"),
            flash_fee_bps=_D("0"),
            oev_solver_enabled=False,
            oev_solver_bid_share=_D("0.78"),
            exclusivity_group="hyperevm::lending_liq",
            notes="HyperEVM Morpho/HyperLend public mempool keeper; 85% skimmed by RedStone Atom OEV",
        ),
        VenueSpec(
            venue_id="hyperevm_redstone_atom_oev",
            chain="HyperEVM",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="OEV_AUCTION",
            dex_volume_24h_usd=_D("15000000"),
            lending_borrows_usd=_D("140000000"),
            pool_fragmentation_score=_D("0.72"),
            ordering_model="OEV_SEALED_AUCTION",
            oev_skim_fraction=_D("0.85"),
            competitor_saturation=_D("0.58"),
            sealed_executor_compat="MINOR_ADAPTER",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("75"),
            gas_float_usd=_D("50"),
            eng_days_to_live=_D("2.5"),
            tvl_usd=_D("350000000"),
            flash_fee_bps=_D("0"),
            oev_solver_enabled=True,
            oev_solver_bid_share=_D("0.78"),
            exclusivity_group="hyperevm::lending_liq",
            notes="HyperEVM RedStone Atom sealed-bid OEV solver unlocking 100% flow with zero revert burn",
        ),
        # --- Non-EVM Top Tier: Sui PTB (no Move contract deploy, open liquidations) ---
        VenueSpec(
            venue_id="sui_ptb_open_flash_liq",
            chain="Sui PTB",
            chain_family=CHAIN_FAMILY_NON_EVM,
            vertical="FLASH_LIQUIDATION",
            dex_volume_24h_usd=_D("180000000"),
            lending_borrows_usd=_D("320000000"),
            pool_fragmentation_score=_D("0.75"),
            ordering_model="SUI_MYSTICETI_PTB",
            oev_skim_fraction=_D("0.00"),
            competitor_saturation=_D("0.56"),
            sealed_executor_compat="SUI_PTB_NO_CONTRACT",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("60"),
            gas_float_usd=_D("25"),
            eng_days_to_live=_D("3.0"),
            tvl_usd=_D("1400000000"),
            flash_fee_bps=_D("0"),
            notes="Sui Mysticeti Programmable Transaction Blocks across Scallop/Navi/Cetus; zero contract deploy",
        ),
        # --- Emerging Low-Saturation EVM Venues ---
        VenueSpec(
            venue_id="monad_open_flash_liq",
            chain="Monad",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="FLASH_LIQUIDATION",
            dex_volume_24h_usd=_D("140000000"),
            lending_borrows_usd=_D("160000000"),
            pool_fragmentation_score=_D("0.80"),
            ordering_model="PRIORITY_FEE_BURN",
            oev_skim_fraction=_D("0.00"),
            competitor_saturation=_D("0.48"),
            sealed_executor_compat="DROP_IN_V21",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("80"),
            gas_float_usd=_D("40"),
            eng_days_to_live=_D("2.0"),
            tvl_usd=_D("520000000"),
            flash_fee_bps=_D("0"),
            notes="Monad emerging parallel-EVM open flash liquidations; V2.1 drop-in compatible",
        ),
        VenueSpec(
            venue_id="sonic_flash_arb_v21",
            chain="Sonic",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="FLASH_ARB",
            dex_volume_24h_usd=_D("110000000"),
            lending_borrows_usd=_D("90000000"),
            pool_fragmentation_score=_D("0.76"),
            ordering_model="PRIORITY_FEE_BURN",
            oev_skim_fraction=_D("0.00"),
            competitor_saturation=_D("0.56"),
            sealed_executor_compat="DROP_IN_V21",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("70"),
            gas_float_usd=_D("35"),
            eng_days_to_live=_D("1.5"),
            tvl_usd=_D("480000000"),
            flash_fee_bps=_D("0"),
            notes="Sonic fragmented AMM flash arb (Shadow/SwapX/Beets) with V2.1 drop-in",
        ),
        VenueSpec(
            venue_id="berachain_protocol_dutch_auction",
            chain="Berachain",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="PROTOCOL_DUTCH_AUCTION",
            dex_volume_24h_usd=_D("85000000"),
            lending_borrows_usd=_D("135000000"),
            pool_fragmentation_score=_D("0.74"),
            ordering_model="PUBLIC_PGA",
            oev_skim_fraction=_D("0.00"),
            competitor_saturation=_D("0.42"),
            sealed_executor_compat="MINOR_ADAPTER",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("75"),
            gas_float_usd=_D("40"),
            eng_days_to_live=_D("2.5"),
            tvl_usd=_D("610000000"),
            flash_fee_bps=_D("0"),
            notes="Berachain Proof-of-Liquidity Dutch auctions & fee-burner clearing",
        ),
        VenueSpec(
            venue_id="sei_evm_flash_arb_v21",
            chain="Sei EVM",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="FLASH_ARB",
            dex_volume_24h_usd=_D("60000000"),
            lending_borrows_usd=_D("40000000"),
            pool_fragmentation_score=_D("0.70"),
            ordering_model="PRIORITY_FEE_BURN",
            oev_skim_fraction=_D("0.00"),
            competitor_saturation=_D("0.56"),
            sealed_executor_compat="DROP_IN_V21",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("70"),
            gas_float_usd=_D("30"),
            eng_days_to_live=_D("2.0"),
            tvl_usd=_D("260000000"),
            flash_fee_bps=_D("0"),
            notes="Sei EVM parallel-execution DEX flash arbitrage with V2.1 drop-in",
        ),
        # --- Next-Wave / Higher-Eng or Moderate-Saturation Venues ---
        VenueSpec(
            venue_id="aptos_open_flash_liq",
            chain="Aptos",
            chain_family=CHAIN_FAMILY_NON_EVM,
            vertical="FLASH_LIQUIDATION",
            dex_volume_24h_usd=_D("70000000"),
            lending_borrows_usd=_D("150000000"),
            pool_fragmentation_score=_D("0.68"),
            ordering_model="PRIORITY_FEE_BURN",
            oev_skim_fraction=_D("0.00"),
            competitor_saturation=_D("0.44"),
            sealed_executor_compat="NEW_RUST_PROGRAM",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("75"),
            gas_float_usd=_D("30"),
            eng_days_to_live=_D("6.0"),
            tvl_usd=_D("620000000"),
            flash_fee_bps=_D("0"),
            notes="Aptos Move open lending liquidations; strong EV but requires Move/Rust module build",
        ),
        VenueSpec(
            venue_id="avalanche_open_flash_liq",
            chain="Avalanche",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="FLASH_LIQUIDATION",
            dex_volume_24h_usd=_D("140000000"),
            lending_borrows_usd=_D("280000000"),
            pool_fragmentation_score=_D("0.58"),
            ordering_model="PUBLIC_PGA",
            oev_skim_fraction=_D("0.20"),
            competitor_saturation=_D("0.62"),
            sealed_executor_compat="MINOR_ADAPTER",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("110"),
            gas_float_usd=_D("55"),
            eng_days_to_live=_D("3.0"),
            tvl_usd=_D("980000000"),
            flash_fee_bps=_D("5"),
            notes="Avalanche C-Chain lending liquidations (Aave 5bp fallback + Benqi/Euler)",
        ),
        VenueSpec(
            venue_id="solana_jito_perp_keeper_liq",
            chain="Solana Jito",
            chain_family=CHAIN_FAMILY_NON_EVM,
            vertical="PERP_KEEPER_LIQ",
            dex_volume_24h_usd=_D("520000000"),
            lending_borrows_usd=_D("260000000"),
            pool_fragmentation_score=_D("0.65"),
            ordering_model="PRIORITY_FEE_BURN",
            oev_skim_fraction=_D("0.10"),
            competitor_saturation=_D("0.74"),
            sealed_executor_compat="NEW_RUST_PROGRAM",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("220"),
            gas_float_usd=_D("80"),
            eng_days_to_live=_D("10.0"),
            tvl_usd=_D("4200000000"),
            flash_fee_bps=_D("0"),
            notes="Solana Jito Jupiter, Kamino and MarginFi keeper liquidations; needs Rust program + ShredStream",
        ),
        VenueSpec(
            venue_id="bnb_intent_flash_fill",
            chain="BNB Chain",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="INTENT_FLASH_FILL",
            dex_volume_24h_usd=_D("580000000"),
            lending_borrows_usd=_D("310000000"),
            pool_fragmentation_score=_D("0.62"),
            ordering_model="PUBLIC_PGA",
            oev_skim_fraction=_D("0.25"),
            competitor_saturation=_D("0.60"),
            sealed_executor_compat="MINOR_ADAPTER",
            collateral_required_usd=_D("2500"),
            monthly_infra_usd=_D("130"),
            gas_float_usd=_D("50"),
            eng_days_to_live=_D("5.0"),
            tvl_usd=_D("3100000000"),
            flash_fee_bps=_D("0"),
            notes="BNB Chain intent solver fill; requires $2,500 solver bond (filtered out in zero-collateral mode)",
        ),
        # --- Saturated / Colocated Graveyard Venues (AVOID_SATURATED at lean $200 budget) ---
        VenueSpec(
            venue_id="polygon_pga_flash_liq",
            chain="Polygon",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="FLASH_LIQUIDATION",
            dex_volume_24h_usd=_D("150000000"),
            lending_borrows_usd=_D("190000000"),
            pool_fragmentation_score=_D("0.52"),
            ordering_model="PUBLIC_PGA",
            oev_skim_fraction=_D("0.30"),
            competitor_saturation=_D("0.86"),
            sealed_executor_compat="MINOR_ADAPTER",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("140"),
            gas_float_usd=_D("50"),
            eng_days_to_live=_D("3.5"),
            tvl_usd=_D("920000000"),
            flash_fee_bps=_D("5"),
            notes="Polygon PoS congested PGA spam & FastLane relays; negative EV on lean infra",
        ),
        VenueSpec(
            venue_id="unichain_flashblocks_arb",
            chain="Unichain",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="FLASH_ARB",
            dex_volume_24h_usd=_D("340000000"),
            lending_borrows_usd=_D("60000000"),
            pool_fragmentation_score=_D("0.45"),
            ordering_model="FLASHBLOCKS_200MS",
            oev_skim_fraction=_D("0.00"),
            competitor_saturation=_D("0.88"),
            sealed_executor_compat="MINOR_ADAPTER",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("160"),
            gas_float_usd=_D("50"),
            eng_days_to_live=_D("3.0"),
            tvl_usd=_D("410000000"),
            flash_fee_bps=_D("0"),
            notes="Unichain 200ms Flashblocks TEE builder; colocated searchers dominate sub-200ms races",
        ),
        VenueSpec(
            venue_id="optimism_flashblocks_liq",
            chain="Optimism",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="FLASH_LIQUIDATION",
            dex_volume_24h_usd=_D("180000000"),
            lending_borrows_usd=_D("210000000"),
            pool_fragmentation_score=_D("0.48"),
            ordering_model="FLASHBLOCKS_200MS",
            oev_skim_fraction=_D("0.45"),
            competitor_saturation=_D("0.89"),
            sealed_executor_compat="MINOR_ADAPTER",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("160"),
            gas_float_usd=_D("50"),
            eng_days_to_live=_D("3.0"),
            tvl_usd=_D("750000000"),
            flash_fee_bps=_D("5"),
            notes="Optimism Superchain Flashblocks + SVR/OEV skim; saturated for lean VPS",
        ),
        VenueSpec(
            venue_id="arbitrum_timeboost_flash_arb",
            chain="Arbitrum",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="FLASH_ARB",
            dex_volume_24h_usd=_D("650000000"),
            lending_borrows_usd=_D("850000000"),
            pool_fragmentation_score=_D("0.52"),
            ordering_model="FCFS_TIMEBOOST",
            oev_skim_fraction=_D("0.00"),
            competitor_saturation=_D("0.92"),
            sealed_executor_compat="MINOR_ADAPTER",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("190"),
            gas_float_usd=_D("60"),
            eng_days_to_live=_D("4.0"),
            tvl_usd=_D("2800000000"),
            flash_fee_bps=_D("0"),
            notes="Arbitrum Timeboost express lane auctioned to capitalized HFT desks; avoid at $200 budget",
        ),
        VenueSpec(
            venue_id="base_flashblocks_flash_arb",
            chain="Base",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="FLASH_ARB",
            dex_volume_24h_usd=_D("900000000"),
            lending_borrows_usd=_D("720000000"),
            pool_fragmentation_score=_D("0.55"),
            ordering_model="FLASHBLOCKS_200MS",
            oev_skim_fraction=_D("0.00"),
            competitor_saturation=_D("0.94"),
            sealed_executor_compat="DROP_IN_V21",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("180"),
            gas_float_usd=_D("60"),
            eng_days_to_live=_D("2.0"),
            tvl_usd=_D("3400000000"),
            flash_fee_bps=_D("0"),
            notes="Base 200ms Flashblocks colocated Rust/REVM graveyard; structurally negative EV at $200 budget",
        ),
        VenueSpec(
            venue_id="ethereum_pbs_flash_arb",
            chain="Ethereum",
            chain_family=CHAIN_FAMILY_EVM,
            vertical="FLASH_ARB",
            dex_volume_24h_usd=_D("2200000000"),
            lending_borrows_usd=_D("6500000000"),
            pool_fragmentation_score=_D("0.50"),
            ordering_model="PRIVATE_PBS",
            oev_skim_fraction=_D("0.65"),
            competitor_saturation=_D("0.97"),
            sealed_executor_compat="MINOR_ADAPTER",
            collateral_required_usd=_D("0"),
            monthly_infra_usd=_D("300"),
            gas_float_usd=_D("200"),
            eng_days_to_live=_D("5.0"),
            tvl_usd=_D("48000000000"),
            flash_fee_bps=_D("0"),
            notes="Ethereum L1 PBS/MEV-Boost 90-99% builder auction tax + EOF; avoid on lean budget",
        ),
    )


# ---------------------------------------------------------------------------
# Canonical JSON serialization & tamper-evident snapshots
# ---------------------------------------------------------------------------


def _fmt_decimal(value: Decimal) -> str:
    with localcontext(_JSON_CTX):
        q = value.quantize(_JSON_QUANTUM, rounding=ROUND_HALF_EVEN)
        normalized = q.normalize()
        if normalized == _ZERO:
            return "0"
        text = format(normalized, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text


def _jsonable(value: object) -> object:
    if isinstance(value, Decimal):
        return _fmt_decimal(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {f.name: _jsonable(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, str):
        return scrub_text(value)
    return value


def _canonical_bytes(payload: object) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        ensure_ascii=True,
    ).encode("ascii")


def _sha256_payload(payload: object) -> str:
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


# ---------------------------------------------------------------------------
# Causal replay & deterministic prefix_sha256 proof
# ---------------------------------------------------------------------------


def sample_causal_frames(n_frames: int = 8, now_ms: int = SAMPLE_NOW_MS) -> list[dict[str, object]]:
    """Build deterministic multi-step venue telemetry frames for causality proofs."""
    count = _strict_int(n_frames, "n_frames", 2, 128)
    base_now = _strict_int(now_ms, "now_ms", 0)
    base_subset = (
        default_multichain_venue_registry()[0],  # hyperevm_flash_arb_v21
        default_multichain_venue_registry()[1],  # hyperevm_felix_cdp_direct_liq
        default_multichain_venue_registry()[4],  # sui_ptb_open_flash_liq
        default_multichain_venue_registry()[17],  # base_flashblocks_flash_arb
    )
    frames: list[dict[str, object]] = []
    with localcontext(_CTX):
        for i in range(count):
            vol_mult = _ONE + _D(i) * _D("0.04")
            sat_shift = _D(i % 3) * _D("0.01")
            step_venues: list[dict[str, object]] = []
            for v in base_subset:
                new_sat = min(_D("0.98"), v.competitor_saturation + sat_shift)
                step_venues.append({
                    "venue_id": v.venue_id,
                    "chain": v.chain,
                    "chain_family": v.chain_family,
                    "vertical": v.vertical,
                    "dex_volume_24h_usd": v.dex_volume_24h_usd * vol_mult,
                    "lending_borrows_usd": v.lending_borrows_usd * vol_mult,
                    "pool_fragmentation_score": v.pool_fragmentation_score,
                    "ordering_model": v.ordering_model,
                    "oev_skim_fraction": v.oev_skim_fraction,
                    "competitor_saturation": new_sat,
                    "sealed_executor_compat": v.sealed_executor_compat,
                    "collateral_required_usd": v.collateral_required_usd,
                    "monthly_infra_usd": v.monthly_infra_usd,
                    "gas_float_usd": v.gas_float_usd,
                    "eng_days_to_live": v.eng_days_to_live,
                    "tvl_usd": v.tvl_usd,
                    "flash_fee_bps": v.flash_fee_bps,
                    "oev_solver_enabled": v.oev_solver_enabled,
                    "oev_solver_bid_share": v.oev_solver_bid_share,
                    "exclusivity_group": v.exclusivity_group,
                    "notes": v.notes,
                })
            frames.append({
                "now_ms": base_now + i * 3_600_000,
                "venues": step_venues,
            })
    return frames


def venue_ranking_digest_series(
    frames: Sequence[Mapping[str, object]],
    config: ScoringConfig | Mapping[str, object] | None = None,
) -> list[int]:
    """Emit one causal 256-bit integer digest per frame using strictly frames [0..i].

    Compatible directly with ``apex.replay_harness.prove_causality`` as well as
    ``prove_causality`` in this module. Invalid, corrupt, or non-advancing frames
    fail closed to a fixed unavailable digest without mutating causal state.
    """
    cfg = _coerce_config(config)
    unavailable = int(_sha256_payload({"schema": SCHEMA, "status": "INVALID_CAUSAL_FRAME"}), 16)
    digests: list[int] = []
    chain = "0" * 64
    last_now = -1

    for frame in frames:
        _refuse_forbidden_keys(frame)
        if not isinstance(frame, Mapping) or "now_ms" not in frame or "venues" not in frame:
            digests.append(unavailable)
            continue
        raw_now = frame["now_ms"]
        if type(raw_now) is not int or raw_now <= last_now or raw_now > _MAX_EPOCH_MS:
            digests.append(unavailable)
            continue
        try:
            ranked = rank_extraction_venues(frame["venues"], cfg)  # type: ignore[arg-type]
        except ThreePlaneIsolationError:
            raise
        except (ValueError, ArithmeticError):
            digests.append(unavailable)
            continue

        payload = _jsonable({
            "schema": SCHEMA,
            "previous_digest": chain,
            "now_ms": raw_now,
            "ranking_order": [s.venue_id for s in ranked],
            "tiers": {s.venue_id: s.tier for s in ranked},
            "expected_net_daily_usd": {s.venue_id: s.expected_net_daily_usd for s in ranked},
            "composite_scores": {s.venue_id: s.composite_score for s in ranked},
        })
        chain = _sha256_payload(payload)
        digests.append(int(chain, 16))
        last_now = raw_now

    return digests


def _perturb_value(value: object, rng: random.Random, *, negate: bool) -> object:
    if isinstance(value, Mapping):
        return {k: _perturb_value(v, rng, negate=negate) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_perturb_value(v, rng, negate=negate) for v in value)
    if type(value) is Decimal:
        if negate:
            return value.copy_negate()
        return value * _D(rng.randint(2, 7)) + _D(rng.randint(1, 13))
    if type(value) is int:
        if negate:
            return -value
        return value * rng.randint(2, 7) + rng.randint(1, 13)
    return value


def _prefix_digest(values: Sequence[int]) -> str:
    h = hashlib.sha256()
    for val in values:
        encoded = f"i{val}".encode("ascii")
        h.update(len(encoded).to_bytes(4, "big"))
        h.update(encoded)
    return h.hexdigest()


def prove_causality(
    frames: Sequence[Mapping[str, object]] | None = None,
    *,
    config: ScoringConfig | Mapping[str, object] | None = None,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    series_fn=None,
) -> dict[str, object]:
    """Prove deterministic causal ranking invariance via ``prefix_sha256`` falsification.

    Holds prefix ``[0, cut)`` fixed while perturbing the future suffix ``[cut, n)``
    across five counterfactuals (``truncate``, ``shuffle``, ``reverse``, ``negate``,
    ``perturb``). Any leakage from future frames into prefix ``[0, cut)`` fails
    immediately with the exact ``offending_index`` and ``perturbation``.
    """
    cfg = _coerce_config(config)
    seed_int = _strict_int(seed, "seed", 0, 2**31 - 1)
    rows = list(sample_causal_frames(8) if frames is None else frames)
    if len(rows) < 2:
        raise ValueError("prove_causality requires at least 2 frames")

    if cuts is None:
        boundaries = list(range(1, len(rows)))
    else:
        boundaries = sorted({_strict_int(c, "cut", 1, len(rows) - 1) for c in cuts})
        if not boundaries:
            raise ValueError("provide at least one cut strictly between 0 and len(frames)")

    evaluator = (
        (lambda seq: venue_ranking_digest_series(seq, cfg))
        if series_fn is None
        else series_fn
    )

    baseline = list(evaluator(copy.deepcopy(rows)))
    if len(baseline) != len(rows):
        raise ValueError("series_fn must emit exactly one digest per frame")

    rng = random.Random(seed_int)
    prefix_hashes: dict[int, str] = {}
    perturbations_tested = ("truncate", "shuffle", "reverse", "negate", "perturb")

    for cut in boundaries:
        prefix, suffix = rows[:cut], rows[cut:]
        shuffled = list(suffix)
        rng.shuffle(shuffled)
        variants = {
            "truncate": [],
            "shuffle": shuffled,
            "reverse": list(reversed(suffix)),
            "negate": [_perturb_value(row, rng, negate=True) for row in suffix],
            "perturb": [_perturb_value(row, rng, negate=False) for row in shuffled],
        }
        expected = baseline[:cut]
        prefix_hashes[cut] = _prefix_digest(expected)

        for name in perturbations_tested:
            observed = list(evaluator(copy.deepcopy(prefix + variants[name])))[:cut]
            if observed != expected:
                offending = next(
                    i for i, (a, b) in enumerate(zip(expected, observed)) if a != b
                )
                return {
                    "passed": False,
                    "schema": SCHEMA,
                    "seed": seed_int,
                    "cuts": boundaries,
                    "prefix_sha256": prefix_hashes,
                    "cut": cut,
                    "perturbation": name,
                    "offending_index": offending,
                    "actual_sha256": _prefix_digest(observed),
                    "perturbations_tested": list(perturbations_tested),
                }

    return {
        "passed": True,
        "schema": SCHEMA,
        "seed": seed_int,
        "cuts": boundaries,
        "prefix_sha256": prefix_hashes,
        "offending_index": None,
        "perturbations_tested": list(perturbations_tested),
    }


# ---------------------------------------------------------------------------
# Tamper-evident snapshot builder, verifier & atomic CLI
# ---------------------------------------------------------------------------


def build_venue_scoring_snapshot(
    venues: Sequence[VenueSpec | Mapping[str, object]] | None = None,
    *,
    config: ScoringConfig | Mapping[str, object] | None = None,
    budgets: Sequence[Decimal | int | str] = (_D("250"), _D("500"), _D("1000")),
    max_eng_days: Decimal | int | str = _D("14"),
    zero_collateral_only: bool = True,
    now_ms: int = SAMPLE_NOW_MS,
) -> dict[str, object]:
    """Build a host-path-free, tamper-evident canonical JSON ranking report."""
    now = _strict_int(now_ms, "now_ms", 0)
    cfg = _coerce_config(config)
    eng_cap = _nonneg_decimal(max_eng_days, "max_eng_days")
    zero_collat = _strict_bool(zero_collateral_only, "zero_collateral_only")
    venue_list = list(default_multichain_venue_registry() if venues is None else venues)

    ranked = rank_extraction_venues(venue_list, cfg)
    parsed_budgets = [_nonneg_decimal(b, "budget") for b in budgets]

    portfolios: dict[str, object] = {}
    for b in parsed_budgets:
        key = f"usd_{_fmt_decimal(b)}"
        portfolios[key] = _jsonable(
            select_optimal_venue_stack(
                venue_list,
                b,
                eng_cap,
                zero_collateral_only=zero_collat,
                config=cfg,
            )
        )

    # Compute OEV unlock counterfactual on the highest-skim non-unlocked venue if present
    oev_comparison: dict[str, object] | None = None
    parsed_specs = _coerce_venues(venue_list)
    skim_candidates = [v for v in parsed_specs if v.oev_skim_fraction > _ZERO and not v.oev_solver_enabled]
    if skim_candidates:
        skim_candidates.sort(key=lambda v: (-v.oev_skim_fraction, v.venue_id))
        target = skim_candidates[0]
        before = score_extraction_venue(target, cfg)
        after = score_extraction_venue(with_oev_solver_unlock(target), cfg)
        with localcontext(_CTX):
            net_delta = after.expected_net_daily_usd - before.expected_net_daily_usd
        oev_comparison = _jsonable({
            "venue_id": target.venue_id,
            "chain": target.chain,
            "before_oev_skim_fraction": before.effective_oev_skim_fraction,
            "after_oev_skim_fraction": after.effective_oev_skim_fraction,
            "before_burn_fraction": before.effective_burn_fraction,
            "after_burn_fraction": after.effective_burn_fraction,
            "before_expected_net_daily_usd": before.expected_net_daily_usd,
            "after_expected_net_daily_usd": after.expected_net_daily_usd,
            "net_daily_ev_delta_usd": net_delta,
            "before_tier": before.tier,
            "after_tier": after.tier,
            "flipped_positive": (before.expected_net_daily_usd <= _ZERO and after.expected_net_daily_usd > _ZERO),
        })

    tier_counts = {t: sum(1 for s in ranked if s.tier == t) for t in VALID_TIERS}
    deploy_now_net = sum(
        (s.expected_net_daily_usd for s in ranked if s.tier == "DEPLOY_NOW"), _ZERO
    )
    top_venue = ranked[0] if ranked else None

    proof_raw = prove_causality(config=cfg, cuts=(2, 4, 6), seed=0)
    proof_json = _jsonable({
        "passed": proof_raw["passed"],
        "cuts": proof_raw["cuts"],
        "prefix_sha256": {str(k): v for k, v in proof_raw["prefix_sha256"].items()},  # type: ignore[union-attr]
        "offending_index": proof_raw["offending_index"],
        "perturbations_tested": proof_raw["perturbations_tested"],
        "seed": proof_raw["seed"],
    })

    body: dict[str, object] = {
        "schema": SCHEMA,
        "now_ms": now,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "config": _jsonable(cfg),
        "summary": _jsonable({
            "venues_evaluated": len(ranked),
            "chains_covered": len({s.chain for s in ranked}),
            "evm_chains_covered": len({s.chain for s in ranked if s.chain_family == CHAIN_FAMILY_EVM}),
            "non_evm_chains_covered": len({s.chain for s in ranked if s.chain_family == CHAIN_FAMILY_NON_EVM}),
            "verticals_covered": len({s.vertical for s in ranked}),
            "tier_counts": tier_counts,
            "deploy_now_total_net_daily_usd": deploy_now_net,
            "top_venue_id": None if top_venue is None else top_venue.venue_id,
            "top_venue_chain": None if top_venue is None else top_venue.chain,
            "top_venue_tier": None if top_venue is None else top_venue.tier,
            "top_venue_net_daily_usd": None if top_venue is None else top_venue.expected_net_daily_usd,
            "causality_proof_passed": bool(proof_raw["passed"]),
        }),
        "rankings": _jsonable(ranked),
        "portfolios": portfolios,
        "oev_unlock_comparison": oev_comparison,
        "causality_proof": proof_json,
    }
    body["content_sha256"] = _sha256_payload(body)
    return body


def verify_venue_scoring_snapshot(snapshot: object) -> bool:
    """Return True iff ``snapshot`` is untampered, Lane-A-safe, and host-path-free."""
    if not isinstance(snapshot, Mapping) or snapshot.get("schema") != SCHEMA:
        return False
    if (
        snapshot.get("paper_shadow_only") is not True
        or snapshot.get("live_order_capable") is not False
        or snapshot.get("execution_mode") != EXECUTION_MODE
        or snapshot.get("three_plane_isolated") is not True
    ):
        return False
    body = dict(snapshot)
    digest = body.pop("content_sha256", None)
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False
    try:
        serialized = _canonical_bytes(body)
    except (TypeError, ValueError, RecursionError):
        return False
    text = serialized.decode("ascii")
    if (
        _HEX64_RE.search(text)
        or _ADDRESS_RE.search(text)
        or _WIN_PATH_RE.search(text)
        or _UNIX_HOME_RE.search(text)
    ):
        return False
    expected = hashlib.sha256(serialized).hexdigest()
    return hmac.compare_digest(digest, expected)


def _write_snapshot_atomic(path: Path, snapshot: Mapping[str, object]) -> None:
    path = Path(path)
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
        ) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    """Offline read-only CLI emitting a host-path-free canonical JSON report."""
    parser = argparse.ArgumentParser(
        prog="python -m apex.multichain_mev_venue_scorer",
        description="Offline Multi-Chain MEV, Flash-Loan & Structural Extraction Venue Scorer.",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run built-in deterministic multi-chain venue registry (zero network).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional destination path for atomic host-path-free JSON ranking report.",
    )
    parser.add_argument(
        "--infra-tier",
        choices=VALID_INFRA_TIERS,
        default="LEAN_VPS",
        help="Operator infrastructure tier (default: LEAN_VPS).",
    )
    parser.add_argument(
        "--budget",
        type=str,
        default=None,
        help="Optional monthly infra budget context in USD (e.g. 200).",
    )
    parser.add_argument(
        "--max-eng-days",
        type=str,
        default="14",
        help="Max engineering days for portfolio selection (default: 14).",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=SAMPLE_NOW_MS,
        help="Explicit UTC epoch millisecond timestamp (no wall-clock reads).",
    )
    args = parser.parse_args(argv)

    if args.now_ms < 0 or args.now_ms > _MAX_EPOCH_MS:
        parser.error("--now-ms must be a valid non-negative epoch millisecond timestamp")

    try:
        max_infra_budget = None if args.budget is None else _positive_decimal(args.budget, "--budget")
        max_eng = _nonneg_decimal(args.max_eng_days, "--max-eng-days")
        cfg = ScoringConfig(
            infra_tier=args.infra_tier,
            max_monthly_infra_budget_usd=max_infra_budget,
        )
    except ValueError as exc:
        parser.error(str(exc))

    budgets: tuple[Decimal, ...] = (_D("250"), _D("500"), _D("1000"))
    if max_infra_budget is not None and max_infra_budget not in budgets:
        budgets = tuple(sorted((*budgets, max_infra_budget)))

    snapshot = build_venue_scoring_snapshot(
        default_multichain_venue_registry(),
        config=cfg,
        budgets=budgets,
        max_eng_days=max_eng,
        now_ms=args.now_ms,
    )
    if args.out is not None:
        _write_snapshot_atomic(args.out, snapshot)

    # Host-path-free stdout summary (never prints absolute local filesystem paths).
    stdout_summary = {
        "schema": snapshot["schema"],
        "paper_shadow_only": snapshot["paper_shadow_only"],
        "live_order_capable": snapshot["live_order_capable"],
        "content_sha256": snapshot["content_sha256"],
        "summary": snapshot["summary"],
        "written": args.out is not None,
    }
    print(_canonical_bytes(stdout_summary).decode("ascii"))
    return 0


__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "THREE_PLANE_ISOLATED",
    "SCHEMA",
    "SAMPLE_NOW_MS",
    "CHAIN_FAMILY_EVM",
    "CHAIN_FAMILY_NON_EVM",
    "VALID_CHAIN_FAMILIES",
    "EVM_CHAINS",
    "NON_EVM_CHAINS",
    "SUPPORTED_CHAINS",
    "VALID_VERTICALS",
    "VALID_ORDERING_MODELS",
    "VALID_EXECUTOR_COMPAT",
    "VALID_TIERS",
    "TIER_PRIORITY",
    "VALID_INFRA_TIERS",
    "INFRA_TIER_MULTIPLIER",
    "ORDERING_CAPTURE_FACTOR",
    "ORDERING_BASE_BURN_FRACTION",
    "ORDERING_REVERT_DRAG_USD",
    "EXECUTOR_COMPAT_MULTIPLIER",
    "ThreePlaneIsolationError",
    "VenueSpec",
    "ScoringConfig",
    "VenueScore",
    "PortfolioSelection",
    "scrub_text",
    "with_oev_solver_unlock",
    "score_extraction_venue",
    "rank_extraction_venues",
    "select_optimal_venue_stack",
    "default_multichain_venue_registry",
    "sample_causal_frames",
    "venue_ranking_digest_series",
    "prove_causality",
    "build_venue_scoring_snapshot",
    "verify_venue_scoring_snapshot",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
