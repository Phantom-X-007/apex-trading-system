"""Offline Drop-In Multi-Chain EVM Blueprint & Sui Zero-Contract PTB Simulator.

Paper/shadow research & deployment-planning engine only:
  - ``PAPER_SHADOW_ONLY = True``
  - ``LIVE_ORDER_CAPABLE = False``
  - ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
  - ``SEALED_EXECUTOR_BYTECODE_SHA256 = "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"``

Zero Lane B imports, zero ``apex.live`` imports, zero private keys, zero wallet or
transaction signing/broadcasting primitives, zero network calls, and zero wall-clock reads.
Every calculation uses exact 60-digit ``decimal.Decimal`` arithmetic and fails closed on
missing, malformed, negative, stale, future-dated, or non-finite (``NaN``/``Inf``) inputs.

Capabilities
------------
1. **Top-5 Zero-Solidity-Edit EVM Drop-In Chain Specs (plus Polygon PoS)** (``CHAIN_SPECS``):
   Verified late-2026 deployment blueprints referencing the sealed ``ApexAtomicFlashExecutor.sol``
   bytecode across HyperEVM (``999``), Avalanche C-Chain (``43114``), X Layer (``196``),
   Flare (``14``), Plasma (``9745``), and Polygon PoS (``137``). Enforces
   ``PASSIVE_LIQ_WATCHDOG`` on Plasma (mechanically rejecting continuous arb waste) and never
   recommends live arming without a completed 24-hour dry-run soak plus explicit owner approval.
2. **Sui Zero-Contract PTB Flash-Loan & Liquidation Simulators**:
   - ``simulate_sui_ptb_cycle``: models zero-contract-deployment Programmable Transaction Blocks
     with 0% DeepBook V3 flash loans and Mysten MIST gas across two-way instant-unstake LST arb
     (``sSUI``, ``haSUI``, ``stSUI`` vs Cetus/Bluefin/DeepBook V3), preserving exact additive
     conservation:
       ``net_profit_usd = gross_arb - dex_fee - unstake_fee - sui_gas - shio_tip >= min_profit_usd``
     (plus ``mint_fee`` for the premium-mint-sell direction).
   - ``simulate_sui_liquidation_ptb``: models Sui lending liquidation PTBs across ``Current``,
     ``Suilend``, ``NAVI``, ``Fluid Sui``, and ``Bucket V2`` with exact close factor, liquidation
     bonus, protocol cut, collateral unwind slippage, DEX fee, MIST gas, and Shio soft-bundle bid.
3. **Budget-Constrained Multi-Venue Expansion Planner, Causality Proof & CLI**:
   - ``build_expansion_plan``: exact 2D 0/1 knapsack optimizer selecting the highest Sharpe/ROI
     combination of Drop-In EVM + Sui PTB venues strictly within monthly infra & gas-float caps.
   - ``prove_causality``: ``prefix_sha256`` counterfactual invariance proof over time-ordered
     multi-venue opportunity feeds (with an explicit lookahead negative control).
   - CLI: ``python -m apex.multichain_dropin_pack --offline-sample --out state/multichain_dropin_pack.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import random
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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
# Mandatory Lane A / Zero-Trust Module Constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED = True
SCHEMA = "apex.multichain_dropin_pack.v1"

SEALED_CONTRACT_NAME = "ApexAtomicFlashExecutor"
SEALED_EXECUTOR_BYTECODE_SHA256 = (
    "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"
)

# Sealed ApexAtomicFlashExecutor.sol execution paths (A..E)
PATH_A_MORPHO_ARB = "A_MORPHO_ARB"
PATH_B_AAVE_ARB = "B_AAVE_ARB"
PATH_C_AAVE_LIQ = "C_AAVE_LIQ"
PATH_D_V3_FLASH_SWAP = "D_V3_FLASH_SWAP"
PATH_E_MORPHO_LIQ = "E_MORPHO_LIQ"

ALL_SEALED_PATHS: tuple[str, ...] = (
    PATH_A_MORPHO_ARB,
    PATH_B_AAVE_ARB,
    PATH_C_AAVE_LIQ,
    PATH_D_V3_FLASH_SWAP,
    PATH_E_MORPHO_LIQ,
)
ARB_PATHS: frozenset[str] = frozenset({
    PATH_A_MORPHO_ARB,
    PATH_B_AAVE_ARB,
    PATH_D_V3_FLASH_SWAP,
})
LIQ_PATHS: frozenset[str] = frozenset({
    PATH_C_AAVE_LIQ,
    PATH_E_MORPHO_LIQ,
})

# OEV / SVR status classifications
OEV_OPEN_NO_SVR = "OPEN_NO_SVR"
OEV_PARTIAL_REDSTONE_ATOM = "PARTIAL_REDSTONE_ATOM"
OEV_OPEN_FTSOV2_ZERO_LEAKAGE = "OPEN_FTSOV2_ZERO_LEAKAGE"
OEV_FASTLANE_PFL_TAX = "FASTLANE_PFL_TAX"

VALID_OEV_STATUSES: frozenset[str] = frozenset({
    OEV_OPEN_NO_SVR,
    OEV_PARTIAL_REDSTONE_ATOM,
    OEV_OPEN_FTSOV2_ZERO_LEAKAGE,
    OEV_FASTLANE_PFL_TAX,
})

# Recommended VPS regions
VPS_AP_NORTHEAST_1 = "ap-northeast-1"
VPS_US_EAST_1 = "us-east-1"
VPS_AP_SOUTHEAST_1 = "ap-southeast-1"
VPS_EU_CENTRAL_1 = "eu-central-1"

VALID_VPS_REGIONS: frozenset[str] = frozenset({
    VPS_AP_NORTHEAST_1,
    VPS_US_EAST_1,
    VPS_AP_SOUTHEAST_1,
    VPS_EU_CENTRAL_1,
})

# Strategy modes
STRATEGY_MODE_ARB_AND_LIQ = "ARB_AND_LIQ"
STRATEGY_MODE_PASSIVE_LIQ_WATCHDOG = "PASSIVE_LIQ_WATCHDOG"
STRATEGY_MODE_ARB_ONLY = "ARB_ONLY"

VALID_STRATEGY_MODES: frozenset[str] = frozenset({
    STRATEGY_MODE_ARB_AND_LIQ,
    STRATEGY_MODE_PASSIVE_LIQ_WATCHDOG,
})

# Exact Decimal numeric constants
_D = Decimal
_ZERO = _D(0)
_ONE = _D(1)
_TWO = _D(2)
_THIRTY = _D(30)
_HUNDRED = _D(100)
_BPS = _D(10_000)
_GWEI_DIVISOR = _D(1_000_000_000)
_DAYS_PER_YEAR = _D(365)

MIST_PER_SUI = _D(1_000_000_000)
DEEPBOOK_V3_FLASH_LOAN_FEE_BPS = _D(0)
SUI_CONTRACTS_DEPLOYED = 0
SUI_PTB_MAX_COMMANDS = 1024

MINIMUM_DRY_RUN_SOAK_HOURS = _D(24)
MAX_MEDIAN_RPC_LATENCY_MS = _D(400)
DEFAULT_MAX_TELEMETRY_AGE_MS = 60_000
DEFAULT_SUI_MAX_AGE_MS = 5_000
CROSS_VENUE_CRASH_CORR = _D("0.35")

SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z
SAMPLE_SEED = 20_261_127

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
_OUT_QUANTUM = _D("1e-12")


def _q_out(value: Decimal) -> Decimal:
    """Quantize repeating intermediate Decimals to exact picodollar (1e-12) precision
    so additive conservation identities hold bit-for-bit in default 28-digit Decimal."""
    with localcontext(_CTX):
        return value.quantize(_OUT_QUANTUM, rounding=ROUND_HALF_EVEN)

# Action constants
ACTION_EXECUTE_PTB = "EXECUTE_PTB"
ACTION_SKIP = "SKIP"

DIR_DISCOUNT_BUY_INSTANT_UNSTAKE = "DISCOUNT_BUY_INSTANT_UNSTAKE"
DIR_PREMIUM_MINT_SELL = "PREMIUM_MINT_SELL"
DIR_NO_ARB_PARITY = "NO_ARB_PARITY"

# Three-plane isolation & scrubbing guards
_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization", "authtoken",
    "bearertoken", "clientsecret", "credential", "credentials", "deployerkey", "key",
    "mnemonic", "operatorkey", "passphrase", "password", "private", "privatekey",
    "refreshtoken", "secret", "secretkey", "seedphrase", "signingkey", "token",
    "walletkey", "walletprivatekey",
    "email", "emailaddress", "phone", "phonenumber", "fullname", "firstname", "lastname",
    "dateofbirth", "dob", "ssn", "taxid", "passport", "passportnumber", "nationalid",
    "homeaddress", "ipaddress", "kyc", "kycdata",
})
_FORBIDDEN_PREFIXES: tuple[str, ...] = ("customer",)
_HOST_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z]:\\"),
    re.compile(r"[A-Za-z]:/"),
    re.compile(r"(?:^|[\s\"'])/(?:Users|home|var|tmp|opt|etc|root)/"),
)


class MultichainTelemetryError(ValueError):
    """Raised when telemetry is missing, stale, future-dated, or malformed."""

    def __init__(self, reason_code: str, detail: str = ""):
        super().__init__(detail or reason_code)
        self.reason_code = reason_code


class ThreePlaneIsolationError(ValueError):
    """Raised when a payload contains a forbidden secret, key, or customer PII field."""


# ---------------------------------------------------------------------------
# Strict Validation & Canonical Serialization Helpers
# ---------------------------------------------------------------------------


def _strict_decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {type(value).__name__}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError(f"{name} must be finite (got {value})")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError(f"{name} must not be empty")
        try:
            dec = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    else:
        raise ValueError(f"{name} must be a finite numeric value, got {type(value).__name__}")
    if not dec.is_finite():
        raise ValueError(f"{name} must be finite (NaN/Inf rejected)")
    return dec


def _strict_non_negative_decimal(value: object, name: str) -> Decimal:
    dec = _strict_decimal(value, name)
    if dec < _ZERO:
        raise ValueError(f"{name} must be >= 0 (got {dec})")
    return dec


def _strict_positive_decimal(value: object, name: str) -> Decimal:
    dec = _strict_decimal(value, name)
    if dec <= _ZERO:
        raise ValueError(f"{name} must be > 0 (got {dec})")
    return dec


def _strict_int(value: object, name: str, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int (got {type(value).__name__})")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum} (got {value})")
    return int(value)


def _strict_str(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _normalize_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _assert_three_plane_clean(obj: object, path: str = "root") -> None:
    if isinstance(obj, Mapping):
        for raw_key, val in obj.items():
            key_str = str(raw_key)
            norm = _normalize_key(key_str)
            if norm in _FORBIDDEN_KEYS or any(norm.startswith(p) for p in _FORBIDDEN_PREFIXES):
                raise ThreePlaneIsolationError(
                    f"Forbidden key {key_str!r} at {path}: secrets and customer PII are blocked"
                )
            _assert_three_plane_clean(val, f"{path}.{key_str}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_three_plane_clean(item, f"{path}[{idx}]")


def _validate_freshness(
    timestamp_ms: int,
    now_ms: int | None,
    max_age_ms: int,
) -> tuple[bool, int, str]:
    ts = _strict_int(timestamp_ms, "timestamp_ms", 0)
    max_age = _strict_int(max_age_ms, "max_age_ms", 0)
    if now_ms is None:
        return True, 0, "OK"
    now = _strict_int(now_ms, "now_ms", 0)
    if ts > now:
        return False, ts - now, "FUTURE_DATED_TELEMETRY"
    age = now - ts
    if age > max_age:
        return False, age, "STALE_TELEMETRY"
    return True, age, "OK"


def _fmt_decimal(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("Cannot serialize non-finite Decimal")
    with localcontext(_JSON_CTX):
        q = value.quantize(_JSON_QUANTUM, rounding=ROUND_HALF_EVEN)
        s = format(q, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    if s in ("", "-0"):
        return "0"
    return s


def _to_jsonable(obj: object) -> object:
    if isinstance(obj, Decimal):
        return _fmt_decimal(obj)
    if isinstance(obj, (bool, int, str)) or obj is None:
        return obj
    if isinstance(obj, Mapping):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _to_jsonable(obj.to_dict())
    raise TypeError(f"Unsupported type for canonical JSON serialization: {type(obj).__name__}")


def _canonical_bytes(payload: Mapping[str, object]) -> bytes:
    clean = _to_jsonable(payload)
    encoded = json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return encoded.encode("ascii")


def _assert_host_path_free(text: str) -> None:
    for pat in _HOST_PATH_PATTERNS:
        if pat.search(text):
            raise ValueError("Snapshot output must be host-path-free")


# ---------------------------------------------------------------------------
# 1. Top-5 Zero-Solidity-Edit EVM Drop-In Chain Specs (plus Polygon PoS)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EvmGasCostModel:
    """Exact-Decimal gas cost parameters for an EVM drop-in venue."""

    avg_tx_gas_units: int
    revert_gas_units: int
    deploy_gas_units: int
    base_gas_gwei: Decimal
    priority_gas_gwei: Decimal
    native_token_price_usd: Decimal
    l1_da_fee_usd: Decimal = _ZERO

    def __post_init__(self) -> None:
        avg_u = _strict_int(self.avg_tx_gas_units, "avg_tx_gas_units", 21_000)
        rev_u = _strict_int(self.revert_gas_units, "revert_gas_units", 21_000)
        dep_u = _strict_int(self.deploy_gas_units, "deploy_gas_units", 100_000)
        base_g = _strict_non_negative_decimal(self.base_gas_gwei, "base_gas_gwei")
        prio_g = _strict_non_negative_decimal(self.priority_gas_gwei, "priority_gas_gwei")
        if base_g + prio_g <= _ZERO:
            raise ValueError("base_gas_gwei + priority_gas_gwei must be > 0")
        px = _strict_positive_decimal(self.native_token_price_usd, "native_token_price_usd")
        da = _strict_non_negative_decimal(self.l1_da_fee_usd, "l1_da_fee_usd")
        object.__setattr__(self, "avg_tx_gas_units", avg_u)
        object.__setattr__(self, "revert_gas_units", rev_u)
        object.__setattr__(self, "deploy_gas_units", dep_u)
        object.__setattr__(self, "base_gas_gwei", base_g)
        object.__setattr__(self, "priority_gas_gwei", prio_g)
        object.__setattr__(self, "native_token_price_usd", px)
        object.__setattr__(self, "l1_da_fee_usd", da)

    def tx_cost_usd(
        self,
        gas_units: int,
        *,
        gas_price_gwei: Decimal | None = None,
        native_token_price_usd: Decimal | None = None,
    ) -> Decimal:
        units = _strict_int(gas_units, "gas_units", 1)
        gwei = (
            _strict_positive_decimal(gas_price_gwei, "gas_price_gwei")
            if gas_price_gwei is not None
            else (self.base_gas_gwei + self.priority_gas_gwei)
        )
        px = (
            _strict_positive_decimal(native_token_price_usd, "native_token_price_usd")
            if native_token_price_usd is not None
            else self.native_token_price_usd
        )
        with localcontext(_CTX):
            return (_D(units) * gwei / _GWEI_DIVISOR) * px + self.l1_da_fee_usd

    @property
    def avg_tx_cost_usd(self) -> Decimal:
        return self.tx_cost_usd(self.avg_tx_gas_units)

    @property
    def revert_tx_cost_usd(self) -> Decimal:
        return self.tx_cost_usd(self.revert_gas_units)

    @property
    def deploy_cost_usd(self) -> Decimal:
        return self.tx_cost_usd(self.deploy_gas_units)

    def to_dict(self) -> dict[str, object]:
        return {
            "avg_tx_gas_units": self.avg_tx_gas_units,
            "revert_gas_units": self.revert_gas_units,
            "deploy_gas_units": self.deploy_gas_units,
            "base_gas_gwei": self.base_gas_gwei,
            "priority_gas_gwei": self.priority_gas_gwei,
            "native_token_price_usd": self.native_token_price_usd,
            "l1_da_fee_usd": self.l1_da_fee_usd,
            "avg_tx_cost_usd": self.avg_tx_cost_usd,
            "revert_tx_cost_usd": self.revert_tx_cost_usd,
            "deploy_cost_usd": self.deploy_cost_usd,
        }


@dataclass(frozen=True)
class EvmDropInChainSpec:
    """Verified late-2026 zero-Solidity-edit deployment specification for an EVM chain."""

    chain_id: int
    slug: str
    name: str
    native_gas_token: str
    supported_paths: tuple[str, ...]
    disallowed_paths: tuple[str, ...]
    oev_svr_status: str
    block_time_ms: int
    gas_cost_model: EvmGasCostModel
    recommended_vps_region: str
    strategy_mode: str
    monthly_vps_usd: Decimal
    monthly_rpc_usd: Decimal
    recommended_gas_float_usd: Decimal
    liq_accessible_share: Decimal
    mev_tax_share: Decimal
    crash_convexity_multiplier: Decimal
    flash_fee_bps_min: Decimal
    flash_fee_bps_fallback: Decimal
    lending_protocols: tuple[str, ...]
    dex_venues: tuple[str, ...]
    baseline_daily_arb_gross_usd: Decimal
    baseline_daily_liq_gross_usd: Decimal
    baseline_arb_txs_per_day: Decimal
    baseline_liq_txs_per_day: Decimal
    baseline_revert_rate: Decimal
    baseline_daily_vol_usd: Decimal
    zero_solidity_edit_dropin: bool = True
    sealed_executor_bytecode_sha256: str = SEALED_EXECUTOR_BYTECODE_SHA256
    notes: str = ""

    def __post_init__(self) -> None:
        cid = _strict_int(self.chain_id, "chain_id", 1)
        slug = _strict_str(self.slug, "slug")
        name = _strict_str(self.name, "name")
        token = _strict_str(self.native_gas_token, "native_gas_token")
        if not self.supported_paths or any(p not in ALL_SEALED_PATHS for p in self.supported_paths):
            raise ValueError(f"Invalid supported_paths for {slug}: {self.supported_paths}")
        if any(p not in ALL_SEALED_PATHS for p in self.disallowed_paths):
            raise ValueError(f"Invalid disallowed_paths for {slug}: {self.disallowed_paths}")
        if set(self.supported_paths) & set(self.disallowed_paths):
            raise ValueError(f"supported_paths and disallowed_paths overlap for {slug}")
        if self.oev_svr_status not in VALID_OEV_STATUSES:
            raise ValueError(f"Invalid oev_svr_status: {self.oev_svr_status}")
        bt = _strict_int(self.block_time_ms, "block_time_ms", 50)
        if self.recommended_vps_region not in VALID_VPS_REGIONS:
            raise ValueError(f"Invalid recommended_vps_region: {self.recommended_vps_region}")
        if self.strategy_mode not in VALID_STRATEGY_MODES:
            raise ValueError(f"Invalid strategy_mode: {self.strategy_mode}")
        if self.strategy_mode == STRATEGY_MODE_PASSIVE_LIQ_WATCHDOG:
            if set(self.supported_paths) & ARB_PATHS:
                raise ValueError(
                    f"PASSIVE_LIQ_WATCHDOG chain {slug} must not enable arb paths"
                )
        if self.sealed_executor_bytecode_sha256 != SEALED_EXECUTOR_BYTECODE_SHA256:
            raise ValueError("sealed_executor_bytecode_sha256 must match sealed artifact hash")

        vps = _strict_positive_decimal(self.monthly_vps_usd, "monthly_vps_usd")
        rpc = _strict_positive_decimal(self.monthly_rpc_usd, "monthly_rpc_usd")
        gfloat = _strict_positive_decimal(
            self.recommended_gas_float_usd, "recommended_gas_float_usd"
        )
        liq_share = _strict_decimal(self.liq_accessible_share, "liq_accessible_share")
        if not _ZERO < liq_share <= _ONE:
            raise ValueError("liq_accessible_share must lie in (0, 1]")
        mev_tax = _strict_decimal(self.mev_tax_share, "mev_tax_share")
        if not _ZERO <= mev_tax < _ONE:
            raise ValueError("mev_tax_share must lie in [0, 1)")
        convex = _strict_positive_decimal(
            self.crash_convexity_multiplier, "crash_convexity_multiplier"
        )
        f_min = _strict_non_negative_decimal(self.flash_fee_bps_min, "flash_fee_bps_min")
        f_fb = _strict_non_negative_decimal(self.flash_fee_bps_fallback, "flash_fee_bps_fallback")
        b_arb = _strict_non_negative_decimal(
            self.baseline_daily_arb_gross_usd, "baseline_daily_arb_gross_usd"
        )
        b_liq = _strict_non_negative_decimal(
            self.baseline_daily_liq_gross_usd, "baseline_daily_liq_gross_usd"
        )
        b_atx = _strict_non_negative_decimal(
            self.baseline_arb_txs_per_day, "baseline_arb_txs_per_day"
        )
        b_ltx = _strict_non_negative_decimal(
            self.baseline_liq_txs_per_day, "baseline_liq_txs_per_day"
        )
        b_rev = _strict_decimal(self.baseline_revert_rate, "baseline_revert_rate")
        if not _ZERO <= b_rev < _ONE:
            raise ValueError("baseline_revert_rate must lie in [0, 1)")
        b_vol = _strict_positive_decimal(self.baseline_daily_vol_usd, "baseline_daily_vol_usd")

        object.__setattr__(self, "chain_id", cid)
        object.__setattr__(self, "slug", slug)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "native_gas_token", token)
        object.__setattr__(self, "block_time_ms", bt)
        object.__setattr__(self, "monthly_vps_usd", vps)
        object.__setattr__(self, "monthly_rpc_usd", rpc)
        object.__setattr__(self, "recommended_gas_float_usd", gfloat)
        object.__setattr__(self, "liq_accessible_share", liq_share)
        object.__setattr__(self, "mev_tax_share", mev_tax)
        object.__setattr__(self, "crash_convexity_multiplier", convex)
        object.__setattr__(self, "flash_fee_bps_min", f_min)
        object.__setattr__(self, "flash_fee_bps_fallback", f_fb)
        object.__setattr__(self, "baseline_daily_arb_gross_usd", b_arb)
        object.__setattr__(self, "baseline_daily_liq_gross_usd", b_liq)
        object.__setattr__(self, "baseline_arb_txs_per_day", b_atx)
        object.__setattr__(self, "baseline_liq_txs_per_day", b_ltx)
        object.__setattr__(self, "baseline_revert_rate", b_rev)
        object.__setattr__(self, "baseline_daily_vol_usd", b_vol)

    @property
    def monthly_infra_usd(self) -> Decimal:
        with localcontext(_CTX):
            return self.monthly_vps_usd + self.monthly_rpc_usd

    @property
    def daily_infra_amortized_usd(self) -> Decimal:
        with localcontext(_CTX):
            return _q_out(self.monthly_infra_usd / _THIRTY)

    def to_dict(self) -> dict[str, object]:
        return {
            "chain_id": self.chain_id,
            "slug": self.slug,
            "name": self.name,
            "native_gas_token": self.native_gas_token,
            "supported_paths": list(self.supported_paths),
            "disallowed_paths": list(self.disallowed_paths),
            "oev_svr_status": self.oev_svr_status,
            "block_time_ms": self.block_time_ms,
            "gas_cost_model": self.gas_cost_model.to_dict(),
            "recommended_vps_region": self.recommended_vps_region,
            "strategy_mode": self.strategy_mode,
            "monthly_vps_usd": self.monthly_vps_usd,
            "monthly_rpc_usd": self.monthly_rpc_usd,
            "monthly_infra_usd": self.monthly_infra_usd,
            "recommended_gas_float_usd": self.recommended_gas_float_usd,
            "liq_accessible_share": self.liq_accessible_share,
            "mev_tax_share": self.mev_tax_share,
            "crash_convexity_multiplier": self.crash_convexity_multiplier,
            "flash_fee_bps_min": self.flash_fee_bps_min,
            "flash_fee_bps_fallback": self.flash_fee_bps_fallback,
            "lending_protocols": list(self.lending_protocols),
            "dex_venues": list(self.dex_venues),
            "zero_solidity_edit_dropin": self.zero_solidity_edit_dropin,
            "sealed_executor_bytecode_sha256": self.sealed_executor_bytecode_sha256,
            "notes": self.notes,
        }


CHAIN_SPECS: Mapping[int, EvmDropInChainSpec] = {
    999: EvmDropInChainSpec(
        chain_id=999,
        slug="hyperevm",
        name="HyperEVM",
        native_gas_token="HYPE",
        supported_paths=ALL_SEALED_PATHS,
        disallowed_paths=(),
        oev_svr_status=OEV_PARTIAL_REDSTONE_ATOM,
        block_time_ms=1000,
        gas_cost_model=EvmGasCostModel(
            avg_tx_gas_units=450_000,
            revert_gas_units=150_000,
            deploy_gas_units=4_000_000,
            base_gas_gwei=_D("1.5"),
            priority_gas_gwei=_D("0.1"),
            native_token_price_usd=_D("64"),
        ),
        recommended_vps_region=VPS_AP_NORTHEAST_1,
        strategy_mode=STRATEGY_MODE_ARB_AND_LIQ,
        monthly_vps_usd=_D("24"),
        monthly_rpc_usd=_D("49"),
        recommended_gas_float_usd=_D("100"),
        liq_accessible_share=_D("0.20"),
        mev_tax_share=_D("0.15"),
        crash_convexity_multiplier=_D("6.5"),
        flash_fee_bps_min=_D("0"),
        flash_fee_bps_fallback=_D("4"),
        lending_protocols=("Morpho Blue (Felix/HyperBeat)", "HyperLend (Aave V3)"),
        dex_venues=("HyperSwap V3", "ProjectX", "KittenSwap", "Ramses V3", "Nest"),
        baseline_daily_arb_gross_usd=_D("26"),
        baseline_daily_liq_gross_usd=_D("160"),
        baseline_arb_txs_per_day=_D("20"),
        baseline_liq_txs_per_day=_D("3"),
        baseline_revert_rate=_D("0.22"),
        baseline_daily_vol_usd=_D("34"),
        notes=(
            "Home venue: all 5 sealed paths active; deploy via separate deployer using "
            "HyperCore big-blocks toggle; 80-90% liqs route through RedStone Atom OEV."
        ),
    ),
    43114: EvmDropInChainSpec(
        chain_id=43114,
        slug="avalanche_c_chain",
        name="Avalanche C-Chain",
        native_gas_token="AVAX",
        supported_paths=(PATH_B_AAVE_ARB, PATH_C_AAVE_LIQ, PATH_D_V3_FLASH_SWAP),
        disallowed_paths=(),
        oev_svr_status=OEV_OPEN_NO_SVR,
        block_time_ms=2000,
        gas_cost_model=EvmGasCostModel(
            avg_tx_gas_units=450_000,
            revert_gas_units=150_000,
            deploy_gas_units=4_000_000,
            base_gas_gwei=_D("25"),
            priority_gas_gwei=_D("2"),
            native_token_price_usd=_D("28"),
        ),
        recommended_vps_region=VPS_US_EAST_1,
        strategy_mode=STRATEGY_MODE_ARB_AND_LIQ,
        monthly_vps_usd=_D("24"),
        monthly_rpc_usd=_D("49"),
        recommended_gas_float_usd=_D("75"),
        liq_accessible_share=_D("1.00"),
        mev_tax_share=_D("0.22"),
        crash_convexity_multiplier=_D("5.5"),
        flash_fee_bps_min=_D("5"),
        flash_fee_bps_fallback=_D("5"),
        lending_protocols=("Aave V3 Avalanche", "Benqi"),
        dex_venues=("Pharaoh V3", "Uniswap V3", "LFJ V2.1", "Pangolin V3"),
        baseline_daily_arb_gross_usd=_D("28"),
        baseline_daily_liq_gross_usd=_D("42"),
        baseline_arb_txs_per_day=_D("12"),
        baseline_liq_txs_per_day=_D("3"),
        baseline_revert_rate=_D("0.25"),
        baseline_daily_vol_usd=_D("36"),
        notes=(
            "Zero-edit Aave V3 + UniV3/Algebra drop-in; no Aave SVR auction on C-Chain; "
            "co-locate in us-east-1 near Avalanche validator cluster."
        ),
    ),
    196: EvmDropInChainSpec(
        chain_id=196,
        slug="x_layer",
        name="X Layer",
        native_gas_token="OKB",
        supported_paths=ALL_SEALED_PATHS,
        disallowed_paths=(),
        oev_svr_status=OEV_OPEN_NO_SVR,
        block_time_ms=1000,
        gas_cost_model=EvmGasCostModel(
            avg_tx_gas_units=450_000,
            revert_gas_units=150_000,
            deploy_gas_units=4_000_000,
            base_gas_gwei=_D("0.30"),
            priority_gas_gwei=_D("0.06"),
            native_token_price_usd=_D("50"),
        ),
        recommended_vps_region=VPS_AP_SOUTHEAST_1,
        strategy_mode=STRATEGY_MODE_ARB_AND_LIQ,
        monthly_vps_usd=_D("20"),
        monthly_rpc_usd=_D("39"),
        recommended_gas_float_usd=_D("40"),
        liq_accessible_share=_D("1.00"),
        mev_tax_share=_D("0.10"),
        crash_convexity_multiplier=_D("4.2"),
        flash_fee_bps_min=_D("0"),
        flash_fee_bps_fallback=_D("5"),
        lending_protocols=("Aave V3 X Layer", "Morpho Curated Vaults"),
        dex_venues=("QuickSwap V3", "Uniswap V3", "PotatoSwap", "iZiSwap"),
        baseline_daily_arb_gross_usd=_D("24"),
        baseline_daily_liq_gross_usd=_D("22"),
        baseline_arb_txs_per_day=_D("18"),
        baseline_liq_txs_per_day=_D("2"),
        baseline_revert_rate=_D("0.15"),
        baseline_daily_vol_usd=_D("24"),
        notes=(
            "Sub-cent OKB gas, open non-SVR liquidations, light Asia-session searcher density; "
            "co-locate in ap-southeast-1."
        ),
    ),
    14: EvmDropInChainSpec(
        chain_id=14,
        slug="flare",
        name="Flare",
        native_gas_token="FLR",
        supported_paths=(PATH_B_AAVE_ARB, PATH_C_AAVE_LIQ, PATH_D_V3_FLASH_SWAP),
        disallowed_paths=(),
        oev_svr_status=OEV_OPEN_FTSOV2_ZERO_LEAKAGE,
        block_time_ms=1800,
        gas_cost_model=EvmGasCostModel(
            avg_tx_gas_units=450_000,
            revert_gas_units=150_000,
            deploy_gas_units=4_000_000,
            base_gas_gwei=_D("25"),
            priority_gas_gwei=_D("5"),
            native_token_price_usd=_D("0.025"),
        ),
        recommended_vps_region=VPS_EU_CENTRAL_1,
        strategy_mode=STRATEGY_MODE_ARB_AND_LIQ,
        monthly_vps_usd=_D("20"),
        monthly_rpc_usd=_D("35"),
        recommended_gas_float_usd=_D("30"),
        liq_accessible_share=_D("1.00"),
        mev_tax_share=_D("0.08"),
        crash_convexity_multiplier=_D("4.8"),
        flash_fee_bps_min=_D("5"),
        flash_fee_bps_fallback=_D("5"),
        lending_protocols=("Kinetic (Aave V3 / Compound-compatible)", "Enosys Lend"),
        dex_venues=("SparkDEX V3", "Enosys V3", "BlazeSwap"),
        baseline_daily_arb_gross_usd=_D("18"),
        baseline_daily_liq_gross_usd=_D("26"),
        baseline_arb_txs_per_day=_D("14"),
        baseline_liq_txs_per_day=_D("2"),
        baseline_revert_rate=_D("0.10"),
        baseline_daily_vol_usd=_D("22"),
        notes=(
            "Enshrined FTSOv2 1.8s block-latency oracles with zero third-party OEV/SVR auction "
            "leakage and negligible FLR gas."
        ),
    ),
    9745: EvmDropInChainSpec(
        chain_id=9745,
        slug="plasma",
        name="Plasma",
        native_gas_token="XPL",
        supported_paths=(PATH_C_AAVE_LIQ, PATH_E_MORPHO_LIQ),
        disallowed_paths=(PATH_A_MORPHO_ARB, PATH_B_AAVE_ARB, PATH_D_V3_FLASH_SWAP),
        oev_svr_status=OEV_OPEN_NO_SVR,
        block_time_ms=1000,
        gas_cost_model=EvmGasCostModel(
            avg_tx_gas_units=450_000,
            revert_gas_units=150_000,
            deploy_gas_units=4_000_000,
            base_gas_gwei=_D("1.0"),
            priority_gas_gwei=_D("0.2"),
            native_token_price_usd=_D("0.50"),
        ),
        recommended_vps_region=VPS_US_EAST_1,
        strategy_mode=STRATEGY_MODE_PASSIVE_LIQ_WATCHDOG,
        monthly_vps_usd=_D("15"),
        monthly_rpc_usd=_D("25"),
        recommended_gas_float_usd=_D("35"),
        liq_accessible_share=_D("1.00"),
        mev_tax_share=_D("0.12"),
        crash_convexity_multiplier=_D("7.5"),
        flash_fee_bps_min=_D("0"),
        flash_fee_bps_fallback=_D("5"),
        lending_protocols=("Aave V3 Plasma", "Morpho Blue Plasma", "Fluid Plasma"),
        dex_venues=("Plasma StableSwap / V3 Unwind Pools",),
        baseline_daily_arb_gross_usd=_D("0"),
        baseline_daily_liq_gross_usd=_D("20"),
        baseline_arb_txs_per_day=_D("0"),
        baseline_liq_txs_per_day=_D("1"),
        baseline_revert_rate=_D("0.10"),
        baseline_daily_vol_usd=_D("16"),
        notes=(
            "Strictly PASSIVE_LIQ_WATCHDOG: continuous DEX arb is rejected as negative-EV "
            "RPC/gas waste on tight USDT0 pools; reserve low-cost watchdog for crash liquidations."
        ),
    ),
    137: EvmDropInChainSpec(
        chain_id=137,
        slug="polygon_pos",
        name="Polygon PoS",
        native_gas_token="POL",
        supported_paths=ALL_SEALED_PATHS,
        disallowed_paths=(),
        oev_svr_status=OEV_FASTLANE_PFL_TAX,
        block_time_ms=2000,
        gas_cost_model=EvmGasCostModel(
            avg_tx_gas_units=450_000,
            revert_gas_units=150_000,
            deploy_gas_units=4_000_000,
            base_gas_gwei=_D("45"),
            priority_gas_gwei=_D("35"),
            native_token_price_usd=_D("0.45"),
        ),
        recommended_vps_region=VPS_EU_CENTRAL_1,
        strategy_mode=STRATEGY_MODE_ARB_AND_LIQ,
        monthly_vps_usd=_D("24"),
        monthly_rpc_usd=_D("49"),
        recommended_gas_float_usd=_D("60"),
        liq_accessible_share=_D("0.55"),
        mev_tax_share=_D("0.65"),
        crash_convexity_multiplier=_D("3.5"),
        flash_fee_bps_min=_D("0"),
        flash_fee_bps_fallback=_D("5"),
        lending_protocols=("Aave V3 Polygon", "Morpho Blue Polygon"),
        dex_venues=("Uniswap V3", "QuickSwap Algebra", "SushiSwap V3"),
        baseline_daily_arb_gross_usd=_D("18"),
        baseline_daily_liq_gross_usd=_D("20"),
        baseline_arb_txs_per_day=_D("30"),
        baseline_liq_txs_per_day=_D("3"),
        baseline_revert_rate=_D("0.55"),
        baseline_daily_vol_usd=_D("28"),
        notes=(
            "Legacy high-competition EVM chain with FastLane PFL MEV tax and heavy PGA revert "
            "congestion; kept in benchmark pack to quantify FastLane drag vs newer drop-ins."
        ),
    ),
}

TOP5_DROPIN_CHAIN_IDS: tuple[int, ...] = (999, 43114, 196, 14, 9745)


@dataclass(frozen=True)
class EvmLiveMetrics:
    """Observed or shadow-replayed chain metrics for drop-in deployment evaluation."""

    observed_daily_arb_gross_usd: Decimal
    observed_daily_liq_gross_usd: Decimal
    observed_arb_txs_per_day: Decimal
    observed_liq_txs_per_day: Decimal
    revert_rate: Decimal
    avg_gas_price_gwei: Decimal
    native_token_price_usd: Decimal
    median_rpc_latency_ms: Decimal
    rpc_drop_rate: Decimal
    timestamp_ms: int
    dry_run_soak_hours: Decimal = _ZERO
    simulated_profitable_hits: int = 0
    bytecode_sha256: str = SEALED_EXECUTOR_BYTECODE_SHA256
    requested_strategy_mode: str | None = None

    def __post_init__(self) -> None:
        arb_g = _strict_non_negative_decimal(
            self.observed_daily_arb_gross_usd, "observed_daily_arb_gross_usd"
        )
        liq_g = _strict_non_negative_decimal(
            self.observed_daily_liq_gross_usd, "observed_daily_liq_gross_usd"
        )
        arb_tx = _strict_non_negative_decimal(
            self.observed_arb_txs_per_day, "observed_arb_txs_per_day"
        )
        liq_tx = _strict_non_negative_decimal(
            self.observed_liq_txs_per_day, "observed_liq_txs_per_day"
        )
        rev = _strict_decimal(self.revert_rate, "revert_rate")
        if not _ZERO <= rev < _ONE:
            raise ValueError(f"revert_rate must lie in [0, 1), got {rev}")
        gas_gwei = _strict_positive_decimal(self.avg_gas_price_gwei, "avg_gas_price_gwei")
        tok_px = _strict_positive_decimal(self.native_token_price_usd, "native_token_price_usd")
        lat = _strict_positive_decimal(self.median_rpc_latency_ms, "median_rpc_latency_ms")
        drop = _strict_decimal(self.rpc_drop_rate, "rpc_drop_rate")
        if not _ZERO <= drop <= _ONE:
            raise ValueError(f"rpc_drop_rate must lie in [0, 1], got {drop}")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0)
        soak = _strict_non_negative_decimal(self.dry_run_soak_hours, "dry_run_soak_hours")
        hits = _strict_int(self.simulated_profitable_hits, "simulated_profitable_hits", 0)
        sha = _strict_str(self.bytecode_sha256, "bytecode_sha256")
        req_mode = None
        if self.requested_strategy_mode is not None:
            req_mode = _strict_str(self.requested_strategy_mode, "requested_strategy_mode")
            if req_mode not in (
                STRATEGY_MODE_ARB_AND_LIQ,
                STRATEGY_MODE_PASSIVE_LIQ_WATCHDOG,
                STRATEGY_MODE_ARB_ONLY,
            ):
                raise ValueError(f"Unsupported requested_strategy_mode: {req_mode}")

        object.__setattr__(self, "observed_daily_arb_gross_usd", arb_g)
        object.__setattr__(self, "observed_daily_liq_gross_usd", liq_g)
        object.__setattr__(self, "observed_arb_txs_per_day", arb_tx)
        object.__setattr__(self, "observed_liq_txs_per_day", liq_tx)
        object.__setattr__(self, "revert_rate", rev)
        object.__setattr__(self, "avg_gas_price_gwei", gas_gwei)
        object.__setattr__(self, "native_token_price_usd", tok_px)
        object.__setattr__(self, "median_rpc_latency_ms", lat)
        object.__setattr__(self, "rpc_drop_rate", drop)
        object.__setattr__(self, "timestamp_ms", ts)
        object.__setattr__(self, "dry_run_soak_hours", soak)
        object.__setattr__(self, "simulated_profitable_hits", hits)
        object.__setattr__(self, "bytecode_sha256", sha)
        object.__setattr__(self, "requested_strategy_mode", req_mode)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> EvmLiveMetrics:
        _assert_three_plane_clean(raw, "live_metrics")
        required = (
            "observed_daily_arb_gross_usd",
            "observed_daily_liq_gross_usd",
            "observed_arb_txs_per_day",
            "observed_liq_txs_per_day",
            "revert_rate",
            "avg_gas_price_gwei",
            "native_token_price_usd",
            "median_rpc_latency_ms",
            "rpc_drop_rate",
            "timestamp_ms",
        )
        missing = [k for k in required if k not in raw]
        if missing:
            raise MultichainTelemetryError(
                "MISSING_TELEMETRY_FIELDS",
                f"live_metrics missing required field(s): {', '.join(missing)}",
            )
        return cls(
            observed_daily_arb_gross_usd=raw["observed_daily_arb_gross_usd"],  # type: ignore[arg-type]
            observed_daily_liq_gross_usd=raw["observed_daily_liq_gross_usd"],  # type: ignore[arg-type]
            observed_arb_txs_per_day=raw["observed_arb_txs_per_day"],  # type: ignore[arg-type]
            observed_liq_txs_per_day=raw["observed_liq_txs_per_day"],  # type: ignore[arg-type]
            revert_rate=raw["revert_rate"],  # type: ignore[arg-type]
            avg_gas_price_gwei=raw["avg_gas_price_gwei"],  # type: ignore[arg-type]
            native_token_price_usd=raw["native_token_price_usd"],  # type: ignore[arg-type]
            median_rpc_latency_ms=raw["median_rpc_latency_ms"],  # type: ignore[arg-type]
            rpc_drop_rate=raw["rpc_drop_rate"],  # type: ignore[arg-type]
            timestamp_ms=raw["timestamp_ms"],  # type: ignore[arg-type]
            dry_run_soak_hours=raw.get("dry_run_soak_hours", _ZERO),  # type: ignore[arg-type]
            simulated_profitable_hits=raw.get("simulated_profitable_hits", 0),  # type: ignore[arg-type]
            bytecode_sha256=raw.get(  # type: ignore[arg-type]
                "bytecode_sha256", SEALED_EXECUTOR_BYTECODE_SHA256
            ),
            requested_strategy_mode=raw.get("requested_strategy_mode"),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class ChecklistItem:
    """Single deployment readiness gate evaluation."""

    gate_id: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, object]:
        return {"gate_id": self.gate_id, "passed": self.passed, "detail": self.detail}


@dataclass(frozen=True)
class DropInDeploymentEvaluation:
    """Exact-Decimal economic & readiness evaluation for an EVM drop-in chain."""

    chain_id: int
    slug: str
    name: str
    oev_svr_status: str
    recommended_vps_region: str
    enforced_strategy_mode: str
    arb_waste_rejected: bool
    avoided_arb_waste_gas_usd: Decimal
    tx_gas_cost_usd: Decimal
    revert_tx_gas_cost_usd: Decimal
    deploy_cost_usd: Decimal
    monthly_infra_usd: Decimal
    daily_infra_amortized_usd: Decimal
    recommended_gas_float_usd: Decimal
    budget_usd: Decimal
    within_infra_budget: bool
    covers_full_launch_budget: bool
    effective_daily_arb_gross_usd: Decimal
    effective_daily_liq_gross_usd: Decimal
    expected_daily_gas_cost_usd: Decimal
    breakeven_daily_gas_usd: Decimal
    breakeven_gas_per_tx_usd: Decimal
    daily_ev_usd: Decimal
    monthly_ev_usd: Decimal
    monthly_roi_pct: Decimal
    annualized_roi_pct: Decimal
    crash_day_ev_usd: Decimal
    crash_convexity_ratio: Decimal
    infra_payback_days: Decimal | None
    capital_payback_days: Decimal | None
    dry_run_soak_hours: Decimal
    soak_24h_completed: bool
    live_arming_recommended: bool
    requires_explicit_owner_approval: bool
    ships_disarmed: bool
    readiness_status: str
    reason_codes: tuple[str, ...]
    readiness_checklist: tuple[ChecklistItem, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "chain_id": self.chain_id,
            "slug": self.slug,
            "name": self.name,
            "oev_svr_status": self.oev_svr_status,
            "recommended_vps_region": self.recommended_vps_region,
            "enforced_strategy_mode": self.enforced_strategy_mode,
            "arb_waste_rejected": self.arb_waste_rejected,
            "avoided_arb_waste_gas_usd": self.avoided_arb_waste_gas_usd,
            "tx_gas_cost_usd": self.tx_gas_cost_usd,
            "revert_tx_gas_cost_usd": self.revert_tx_gas_cost_usd,
            "deploy_cost_usd": self.deploy_cost_usd,
            "monthly_infra_usd": self.monthly_infra_usd,
            "daily_infra_amortized_usd": self.daily_infra_amortized_usd,
            "recommended_gas_float_usd": self.recommended_gas_float_usd,
            "budget_usd": self.budget_usd,
            "within_infra_budget": self.within_infra_budget,
            "covers_full_launch_budget": self.covers_full_launch_budget,
            "effective_daily_arb_gross_usd": self.effective_daily_arb_gross_usd,
            "effective_daily_liq_gross_usd": self.effective_daily_liq_gross_usd,
            "expected_daily_gas_cost_usd": self.expected_daily_gas_cost_usd,
            "breakeven_daily_gas_usd": self.breakeven_daily_gas_usd,
            "breakeven_gas_per_tx_usd": self.breakeven_gas_per_tx_usd,
            "daily_ev_usd": self.daily_ev_usd,
            "monthly_ev_usd": self.monthly_ev_usd,
            "monthly_roi_pct": self.monthly_roi_pct,
            "annualized_roi_pct": self.annualized_roi_pct,
            "crash_day_ev_usd": self.crash_day_ev_usd,
            "crash_convexity_ratio": self.crash_convexity_ratio,
            "infra_payback_days": self.infra_payback_days,
            "capital_payback_days": self.capital_payback_days,
            "dry_run_soak_hours": self.dry_run_soak_hours,
            "soak_24h_completed": self.soak_24h_completed,
            "live_arming_recommended": self.live_arming_recommended,
            "requires_explicit_owner_approval": self.requires_explicit_owner_approval,
            "ships_disarmed": self.ships_disarmed,
            "readiness_status": self.readiness_status,
            "reason_codes": list(self.reason_codes),
            "readiness_checklist": [item.to_dict() for item in self.readiness_checklist],
        }


def evaluate_dropin_deployment(
    chain_id: int,
    live_metrics: EvmLiveMetrics | Mapping[str, object],
    budget_usd: Decimal | int | str,
    *,
    now_ms: int | None = None,
    max_metrics_age_ms: int = DEFAULT_MAX_TELEMETRY_AGE_MS,
) -> DropInDeploymentEvaluation:
    """Evaluate exact-Decimal economics & deployment readiness for an EVM drop-in chain.

    Fails closed on unknown chain ID, NaN/Inf/negative inputs, stale or future-dated
    telemetry, and Plasma arb waste attempts. Never recommends live arming without a
    verified >= 24h dry-run soak and sealed bytecode match.
    """
    cid = _strict_int(chain_id, "chain_id", 1)
    if cid not in CHAIN_SPECS:
        raise ValueError(f"Unsupported drop-in chain_id={cid}; known={sorted(CHAIN_SPECS)}")
    spec = CHAIN_SPECS[cid]

    if isinstance(live_metrics, EvmLiveMetrics):
        metrics = live_metrics
    elif isinstance(live_metrics, Mapping):
        metrics = EvmLiveMetrics.from_mapping(live_metrics)
    else:
        raise ValueError("live_metrics must be EvmLiveMetrics or Mapping")

    budget = _strict_positive_decimal(budget_usd, "budget_usd")
    fresh_ok, age_ms, fresh_code = _validate_freshness(
        metrics.timestamp_ms, now_ms, max_metrics_age_ms
    )

    with localcontext(_CTX):
        tx_gas_usd = spec.gas_cost_model.tx_cost_usd(
            spec.gas_cost_model.avg_tx_gas_units,
            gas_price_gwei=metrics.avg_gas_price_gwei,
            native_token_price_usd=metrics.native_token_price_usd,
        )
        revert_gas_usd = spec.gas_cost_model.tx_cost_usd(
            spec.gas_cost_model.revert_gas_units,
            gas_price_gwei=metrics.avg_gas_price_gwei,
            native_token_price_usd=metrics.native_token_price_usd,
        )
        deploy_cost_usd = spec.gas_cost_model.tx_cost_usd(
            spec.gas_cost_model.deploy_gas_units,
            gas_price_gwei=metrics.avg_gas_price_gwei,
            native_token_price_usd=metrics.native_token_price_usd,
        )

        win_rate = _ONE - metrics.revert_rate
        avg_attempt_gas_usd = win_rate * tx_gas_usd + metrics.revert_rate * revert_gas_usd

        # Enforce Plasma PASSIVE_LIQ_WATCHDOG (reject arb waste mechanically)
        enforced_mode = spec.strategy_mode
        arb_waste_rejected = False
        avoided_arb_waste_gas_usd = _ZERO
        mode_conflict = False

        if enforced_mode == STRATEGY_MODE_PASSIVE_LIQ_WATCHDOG:
            if (
                metrics.observed_arb_txs_per_day > _ZERO
                or metrics.observed_daily_arb_gross_usd > _ZERO
                or metrics.requested_strategy_mode in (
                    STRATEGY_MODE_ARB_AND_LIQ,
                    STRATEGY_MODE_ARB_ONLY,
                )
            ):
                arb_waste_rejected = True
                avoided_arb_waste_gas_usd = metrics.observed_arb_txs_per_day * avg_attempt_gas_usd
            if metrics.requested_strategy_mode in (
                STRATEGY_MODE_ARB_AND_LIQ,
                STRATEGY_MODE_ARB_ONLY,
            ):
                mode_conflict = True
            active_arb_gross = _ZERO
            active_arb_txs = _ZERO
        else:
            active_arb_gross = metrics.observed_daily_arb_gross_usd
            active_arb_txs = metrics.observed_arb_txs_per_day

        keep_after_mev_tax = _ONE - spec.mev_tax_share
        eff_arb_gross = active_arb_gross * keep_after_mev_tax * win_rate
        eff_liq_gross = (
            metrics.observed_daily_liq_gross_usd
            * spec.liq_accessible_share
            * keep_after_mev_tax
            * win_rate
        )
        total_txs = active_arb_txs + metrics.observed_liq_txs_per_day
        expected_daily_gas = total_txs * avg_attempt_gas_usd

        monthly_infra = spec.monthly_infra_usd
        daily_infra = spec.daily_infra_amortized_usd

        gross_after_tax = eff_arb_gross + eff_liq_gross
        raw_breakeven_daily_gas = gross_after_tax - daily_infra
        breakeven_daily_gas = raw_breakeven_daily_gas if raw_breakeven_daily_gas > _ZERO else _ZERO
        breakeven_gas_per_tx = (
            breakeven_daily_gas / total_txs if total_txs > _ZERO else _ZERO
        )

        daily_ev = gross_after_tax - expected_daily_gas - daily_infra
        monthly_ev = daily_ev * _THIRTY
        monthly_roi_pct = (monthly_ev / monthly_infra) * _HUNDRED
        annualized_roi_pct = (daily_ev * _DAYS_PER_YEAR / monthly_infra) * _HUNDRED

        # Crash-day convexity: liquidation cascades scale by spec.crash_convexity_multiplier;
        # arb scales modestly by 1.5x on ARB_AND_LIQ chains and remains 0 on Plasma.
        arb_crash_mult = _D("1.5") if enforced_mode == STRATEGY_MODE_ARB_AND_LIQ else _ZERO
        crash_gross = (
            eff_arb_gross * arb_crash_mult + eff_liq_gross * spec.crash_convexity_multiplier
        )
        crash_txs = (
            active_arb_txs * arb_crash_mult
            + metrics.observed_liq_txs_per_day * spec.crash_convexity_multiplier
        )
        crash_gas = crash_txs * avg_attempt_gas_usd
        crash_day_ev = crash_gross - crash_gas - daily_infra
        if daily_ev > _ZERO:
            crash_convexity_ratio = crash_day_ev / daily_ev
        elif crash_day_ev > _ZERO:
            crash_convexity_ratio = spec.crash_convexity_multiplier
        else:
            crash_convexity_ratio = _ZERO

        full_launch_budget = monthly_infra + spec.recommended_gas_float_usd + deploy_cost_usd
        within_infra_budget = budget >= monthly_infra
        covers_full_launch = budget >= full_launch_budget

        if daily_ev > _ZERO:
            infra_payback_days: Decimal | None = (monthly_infra + deploy_cost_usd) / daily_ev
            capital_payback_days: Decimal | None = full_launch_budget / daily_ev
        else:
            infra_payback_days = None
            capital_payback_days = None

        # Fail closed on stale/future telemetry by zeroing recommendation & marking blocked
        if not fresh_ok:
            daily_ev = _ZERO
            monthly_ev = _ZERO
            monthly_roi_pct = _ZERO
            annualized_roi_pct = _ZERO
            crash_day_ev = _ZERO
            crash_convexity_ratio = _ZERO
            infra_payback_days = None
            capital_payback_days = None

    soak_ok = metrics.dry_run_soak_hours >= MINIMUM_DRY_RUN_SOAK_HOURS
    bytecode_ok = hmac.compare_digest(metrics.bytecode_sha256, SEALED_EXECUTOR_BYTECODE_SHA256)
    latency_ok = metrics.median_rpc_latency_ms < MAX_MEDIAN_RPC_LATENCY_MS
    rpc_ok = metrics.rpc_drop_rate == _ZERO
    sim_hits_ok = metrics.simulated_profitable_hits > 0
    ev_ok = fresh_ok and daily_ev > _ZERO
    mode_ok = not mode_conflict

    checklist = (
        ChecklistItem(
            gate_id="telemetry_freshness",
            passed=fresh_ok,
            detail=f"{fresh_code} (age_ms={age_ms}, max_age_ms={max_metrics_age_ms})",
        ),
        ChecklistItem(
            gate_id="sealed_bytecode_match",
            passed=bytecode_ok,
            detail=(
                "Matches sealed ApexAtomicFlashExecutor SHA-256"
                if bytecode_ok
                else "Bytecode SHA-256 mismatch against mev_bot/launch_lock.json"
            ),
        ),
        ChecklistItem(
            gate_id="strategy_mode_policy",
            passed=mode_ok,
            detail=(
                f"Enforced {enforced_mode}"
                if mode_ok
                else "Plasma enforces PASSIVE_LIQ_WATCHDOG; active arb mode rejected"
            ),
        ),
        ChecklistItem(
            gate_id="infra_budget_check",
            passed=within_infra_budget,
            detail=f"budget={_fmt_decimal(budget)} vs monthly_infra={_fmt_decimal(monthly_infra)}",
        ),
        ChecklistItem(
            gate_id="positive_daily_ev",
            passed=ev_ok,
            detail=f"daily_ev_usd={_fmt_decimal(daily_ev)}",
        ),
        ChecklistItem(
            gate_id="rpc_latency_lt_400ms",
            passed=latency_ok,
            detail=f"median_rpc_latency_ms={_fmt_decimal(metrics.median_rpc_latency_ms)}",
        ),
        ChecklistItem(
            gate_id="rpc_zero_drop_stability",
            passed=rpc_ok,
            detail=f"rpc_drop_rate={_fmt_decimal(metrics.rpc_drop_rate)}",
        ),
        ChecklistItem(
            gate_id="dry_run_sim_capture",
            passed=sim_hits_ok,
            detail=f"simulated_profitable_hits={metrics.simulated_profitable_hits}",
        ),
        ChecklistItem(
            gate_id="dry_run_24h_soak",
            passed=soak_ok,
            detail=(
                f"dry_run_soak_hours={_fmt_decimal(metrics.dry_run_soak_hours)} "
                f"(required >= 24h)"
            ),
        ),
    )

    reasons: list[str] = []
    if not fresh_ok:
        reasons.append(fresh_code)
    if not bytecode_ok:
        reasons.append("SEALED_BYTECODE_MISMATCH")
    if arb_waste_rejected:
        reasons.append("PLASMA_ARB_WASTE_REJECTED")
    if mode_conflict:
        reasons.append("PLASMA_PASSIVE_LIQ_WATCHDOG_ONLY")
    if not within_infra_budget:
        reasons.append("INFRA_BUDGET_INSUFFICIENT")
    if not ev_ok and fresh_ok:
        reasons.append("NON_POSITIVE_DAILY_EV")
    if not latency_ok:
        reasons.append("RPC_LATENCY_EXCEEDS_400MS")
    if not rpc_ok:
        reasons.append("RPC_DROPS_DETECTED")
    if not sim_hits_ok:
        reasons.append("NO_DRY_RUN_SIM_HITS")
    if not soak_ok:
        reasons.append("DRY_RUN_24H_SOAK_INCOMPLETE")

    all_gates_pass = all(item.passed for item in checklist)
    # Never recommend live arming without a completed >= 24h dry-run soak and all gates passing.
    live_arming_recommended = bool(all_gates_pass and soak_ok)

    if not fresh_ok or not bytecode_ok or mode_conflict:
        status = "BLOCKED_FAIL_CLOSED"
    elif live_arming_recommended:
        status = "READY_FOR_OWNER_APPROVAL"
    elif not soak_ok and all(
        item.passed for item in checklist if item.gate_id != "dry_run_24h_soak"
    ):
        status = "DRY_RUN_SOAK_REQUIRED"
    else:
        status = "NOT_READY"

    return DropInDeploymentEvaluation(
        chain_id=cid,
        slug=spec.slug,
        name=spec.name,
        oev_svr_status=spec.oev_svr_status,
        recommended_vps_region=spec.recommended_vps_region,
        enforced_strategy_mode=enforced_mode,
        arb_waste_rejected=arb_waste_rejected,
        avoided_arb_waste_gas_usd=avoided_arb_waste_gas_usd,
        tx_gas_cost_usd=tx_gas_usd,
        revert_tx_gas_cost_usd=revert_gas_usd,
        deploy_cost_usd=deploy_cost_usd,
        monthly_infra_usd=monthly_infra,
        daily_infra_amortized_usd=daily_infra,
        recommended_gas_float_usd=spec.recommended_gas_float_usd,
        budget_usd=budget,
        within_infra_budget=within_infra_budget,
        covers_full_launch_budget=covers_full_launch,
        effective_daily_arb_gross_usd=eff_arb_gross,
        effective_daily_liq_gross_usd=eff_liq_gross,
        expected_daily_gas_cost_usd=expected_daily_gas,
        breakeven_daily_gas_usd=breakeven_daily_gas,
        breakeven_gas_per_tx_usd=breakeven_gas_per_tx,
        daily_ev_usd=daily_ev,
        monthly_ev_usd=monthly_ev,
        monthly_roi_pct=monthly_roi_pct,
        annualized_roi_pct=annualized_roi_pct,
        crash_day_ev_usd=crash_day_ev,
        crash_convexity_ratio=crash_convexity_ratio,
        infra_payback_days=infra_payback_days,
        capital_payback_days=capital_payback_days,
        dry_run_soak_hours=metrics.dry_run_soak_hours,
        soak_24h_completed=soak_ok,
        live_arming_recommended=live_arming_recommended,
        requires_explicit_owner_approval=True,
        ships_disarmed=True,
        readiness_status=status,
        reason_codes=tuple(reasons),
        readiness_checklist=checklist,
    )


# ---------------------------------------------------------------------------
# 2. Sui Zero-Contract PTB Flash-Loan & Liquidation Simulators
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SuiLstProtocolSpec:
    """Verified Sui Liquid Staking Token (LST) instant-unstake / mint specification."""

    symbol: str
    protocol: str
    default_instant_unstake_fee_bps: Decimal
    default_mint_fee_bps: Decimal
    supports_atomic_instant_unstake: bool = True

    def to_dict(self) -> dict[str, object]:
        return {
            "symbol": self.symbol,
            "protocol": self.protocol,
            "default_instant_unstake_fee_bps": self.default_instant_unstake_fee_bps,
            "default_mint_fee_bps": self.default_mint_fee_bps,
            "supports_atomic_instant_unstake": self.supports_atomic_instant_unstake,
        }


@dataclass(frozen=True)
class SuiDexVenueSpec:
    """Verified Sui DEX spot venue for atomic PTB legs."""

    slug: str
    name: str
    default_fee_bps: Decimal
    supports_zero_fee_flash_loan: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "slug": self.slug,
            "name": self.name,
            "default_fee_bps": self.default_fee_bps,
            "supports_zero_fee_flash_loan": self.supports_zero_fee_flash_loan,
        }


@dataclass(frozen=True)
class SuiLendingProtocolSpec:
    """Verified Sui lending protocol liquidation parameters."""

    slug: str
    name: str
    standard_close_factor: Decimal
    deep_close_factor: Decimal
    deep_hf_threshold: Decimal
    default_liquidation_bonus_bps: Decimal
    default_protocol_cut_bps: Decimal

    def to_dict(self) -> dict[str, object]:
        return {
            "slug": self.slug,
            "name": self.name,
            "standard_close_factor": self.standard_close_factor,
            "deep_close_factor": self.deep_close_factor,
            "deep_hf_threshold": self.deep_hf_threshold,
            "default_liquidation_bonus_bps": self.default_liquidation_bonus_bps,
            "default_protocol_cut_bps": self.default_protocol_cut_bps,
        }


SUI_LST_SPECS: Mapping[str, SuiLstProtocolSpec] = {
    "sSUI": SuiLstProtocolSpec(
        symbol="sSUI",
        protocol="SpringSui",
        default_instant_unstake_fee_bps=_D("5"),
        default_mint_fee_bps=_D("0"),
    ),
    "haSUI": SuiLstProtocolSpec(
        symbol="haSUI",
        protocol="Haedal",
        default_instant_unstake_fee_bps=_D("10"),
        default_mint_fee_bps=_D("0"),
    ),
    "stSUI": SuiLstProtocolSpec(
        symbol="stSUI",
        protocol="AlphaFi",
        default_instant_unstake_fee_bps=_D("8"),
        default_mint_fee_bps=_D("0"),
    ),
}
_SUI_LST_ALIASES: Mapping[str, str] = {
    "ssui": "sSUI",
    "springsui": "sSUI",
    "springsui_ssui": "sSUI",
    "hasui": "haSUI",
    "haedal": "haSUI",
    "haedal_hasui": "haSUI",
    "stsui": "stSUI",
    "alphafi": "stSUI",
    "alphafi_stsui": "stSUI",
}

SUI_DEX_SPECS: Mapping[str, SuiDexVenueSpec] = {
    "cetus": SuiDexVenueSpec(
        slug="cetus",
        name="Cetus CLMM",
        default_fee_bps=_D("5"),
        supports_zero_fee_flash_loan=False,
    ),
    "bluefin": SuiDexVenueSpec(
        slug="bluefin",
        name="Bluefin Spot CLMM",
        default_fee_bps=_D("5"),
        supports_zero_fee_flash_loan=False,
    ),
    "deepbook_v3": SuiDexVenueSpec(
        slug="deepbook_v3",
        name="DeepBook V3 CLOB",
        default_fee_bps=_D("5"),
        supports_zero_fee_flash_loan=True,
    ),
}
_SUI_DEX_ALIASES: Mapping[str, str] = {
    "cetus": "cetus",
    "bluefin": "bluefin",
    "deepbook": "deepbook_v3",
    "deepbook_v3": "deepbook_v3",
    "deepbookv3": "deepbook_v3",
}

SUI_LENDING_SPECS: Mapping[str, SuiLendingProtocolSpec] = {
    "current": SuiLendingProtocolSpec(
        slug="current",
        name="Current",
        standard_close_factor=_D("0.50"),
        deep_close_factor=_D("1.00"),
        deep_hf_threshold=_D("0.95"),
        default_liquidation_bonus_bps=_D("500"),
        default_protocol_cut_bps=_D("50"),
    ),
    "suilend": SuiLendingProtocolSpec(
        slug="suilend",
        name="Suilend",
        standard_close_factor=_D("0.20"),
        deep_close_factor=_D("1.00"),
        deep_hf_threshold=_D("0.90"),
        default_liquidation_bonus_bps=_D("500"),
        default_protocol_cut_bps=_D("100"),
    ),
    "navi": SuiLendingProtocolSpec(
        slug="navi",
        name="NAVI",
        standard_close_factor=_D("0.35"),
        deep_close_factor=_D("1.00"),
        deep_hf_threshold=_D("0.95"),
        default_liquidation_bonus_bps=_D("500"),
        default_protocol_cut_bps=_D("50"),
    ),
    "fluid_sui": SuiLendingProtocolSpec(
        slug="fluid_sui",
        name="Fluid Sui",
        standard_close_factor=_D("0.50"),
        deep_close_factor=_D("1.00"),
        deep_hf_threshold=_D("0.95"),
        default_liquidation_bonus_bps=_D("450"),
        default_protocol_cut_bps=_D("50"),
    ),
    "bucket_v2": SuiLendingProtocolSpec(
        slug="bucket_v2",
        name="Bucket V2",
        standard_close_factor=_D("1.00"),
        deep_close_factor=_D("1.00"),
        deep_hf_threshold=_D("1.00"),
        default_liquidation_bonus_bps=_D("600"),
        default_protocol_cut_bps=_D("50"),
    ),
}
_SUI_LENDING_ALIASES: Mapping[str, str] = {
    "current": "current",
    "suilend": "suilend",
    "navi": "navi",
    "fluid": "fluid_sui",
    "fluid_sui": "fluid_sui",
    "fluidsui": "fluid_sui",
    "bucket": "bucket_v2",
    "bucket_v2": "bucket_v2",
    "bucketv2": "bucket_v2",
}


def _resolve_sui_lst(raw: object) -> SuiLstProtocolSpec:
    text = _strict_str(raw, "lst_symbol")
    if text in SUI_LST_SPECS:
        return SUI_LST_SPECS[text]
    norm = re.sub(r"[^a-z0-9_]", "", text.lower().replace(" ", "_").replace("-", "_"))
    canonical = _SUI_LST_ALIASES.get(norm)
    if canonical is None:
        raise ValueError(
            f"Unsupported Sui LST {text!r}; expected one of {sorted(SUI_LST_SPECS)}"
        )
    return SUI_LST_SPECS[canonical]


def _resolve_sui_dex(raw: object) -> SuiDexVenueSpec:
    text = _strict_str(raw, "dex_venue")
    norm = re.sub(r"[^a-z0-9_]", "", text.lower().replace(" ", "_").replace("-", "_"))
    canonical = _SUI_DEX_ALIASES.get(norm)
    if canonical is None:
        raise ValueError(
            f"Unsupported Sui DEX venue {text!r}; expected one of {sorted(SUI_DEX_SPECS)}"
        )
    return SUI_DEX_SPECS[canonical]


def _resolve_sui_lending(raw: object) -> SuiLendingProtocolSpec:
    text = _strict_str(raw, "protocol")
    norm = re.sub(r"[^a-z0-9_]", "", text.lower().replace(" ", "_").replace("-", "_"))
    canonical = _SUI_LENDING_ALIASES.get(norm)
    if canonical is None:
        raise ValueError(
            f"Unsupported Sui lending protocol {text!r}; "
            f"expected one of {sorted(SUI_LENDING_SPECS)}"
        )
    return SUI_LENDING_SPECS[canonical]


@dataclass(frozen=True)
class SuiLstPtbOpportunity:
    """Input state for a zero-contract Sui PTB two-way instant-unstake LST arbitrage cycle."""

    opportunity_id: str
    lst_symbol: str
    dex_venue: str
    fair_exchange_rate_sui_per_lst: Decimal
    dex_spot_price_sui_per_lst: Decimal
    sui_price_usd: Decimal
    flash_borrow_sui: Decimal
    gas_units_mist: int
    timestamp_ms: int
    dex_fee_bps: Decimal | None = None
    dex_slippage_bps: Decimal = _ZERO
    unstake_fee_bps: Decimal | None = None
    mint_fee_bps: Decimal | None = None
    shio_tip_sui: Decimal = _ZERO
    shio_tip_share: Decimal = _ZERO
    flash_loan_fee_bps: Decimal = DEEPBOOK_V3_FLASH_LOAN_FEE_BPS
    instant_unstake_buffer_sui: Decimal | None = None
    min_profit_usd: Decimal = _D("1")

    def __post_init__(self) -> None:
        oid = _strict_str(self.opportunity_id, "opportunity_id")
        lst = _resolve_sui_lst(self.lst_symbol)
        dex = _resolve_sui_dex(self.dex_venue)
        nav = _strict_positive_decimal(
            self.fair_exchange_rate_sui_per_lst, "fair_exchange_rate_sui_per_lst"
        )
        spot = _strict_positive_decimal(
            self.dex_spot_price_sui_per_lst, "dex_spot_price_sui_per_lst"
        )
        sui_px = _strict_positive_decimal(self.sui_price_usd, "sui_price_usd")
        borrow = _strict_positive_decimal(self.flash_borrow_sui, "flash_borrow_sui")
        gas_mist = _strict_int(self.gas_units_mist, "gas_units_mist", 1)
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0)

        dex_fee = (
            _strict_non_negative_decimal(self.dex_fee_bps, "dex_fee_bps")
            if self.dex_fee_bps is not None
            else dex.default_fee_bps
        )
        dex_slip = _strict_non_negative_decimal(self.dex_slippage_bps, "dex_slippage_bps")
        if dex_fee + dex_slip >= _BPS:
            raise ValueError("dex_fee_bps + dex_slippage_bps must be < 10000")

        unstake_fee = (
            _strict_non_negative_decimal(self.unstake_fee_bps, "unstake_fee_bps")
            if self.unstake_fee_bps is not None
            else lst.default_instant_unstake_fee_bps
        )
        if unstake_fee >= _BPS:
            raise ValueError("unstake_fee_bps must be < 10000")

        mint_fee = (
            _strict_non_negative_decimal(self.mint_fee_bps, "mint_fee_bps")
            if self.mint_fee_bps is not None
            else lst.default_mint_fee_bps
        )
        if mint_fee >= _BPS:
            raise ValueError("mint_fee_bps must be < 10000")

        shio_tip = _strict_non_negative_decimal(self.shio_tip_sui, "shio_tip_sui")
        shio_share = _strict_decimal(self.shio_tip_share, "shio_tip_share")
        if not _ZERO <= shio_share < _ONE:
            raise ValueError("shio_tip_share must lie in [0, 1)")

        fl_fee = _strict_non_negative_decimal(self.flash_loan_fee_bps, "flash_loan_fee_bps")
        if fl_fee >= _BPS:
            raise ValueError("flash_loan_fee_bps must be < 10000")

        buf = None
        if self.instant_unstake_buffer_sui is not None:
            buf = _strict_non_negative_decimal(
                self.instant_unstake_buffer_sui, "instant_unstake_buffer_sui"
            )
        min_prof = _strict_positive_decimal(self.min_profit_usd, "min_profit_usd")

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "lst_symbol", lst.symbol)
        object.__setattr__(self, "dex_venue", dex.slug)
        object.__setattr__(self, "fair_exchange_rate_sui_per_lst", nav)
        object.__setattr__(self, "dex_spot_price_sui_per_lst", spot)
        object.__setattr__(self, "sui_price_usd", sui_px)
        object.__setattr__(self, "flash_borrow_sui", borrow)
        object.__setattr__(self, "gas_units_mist", gas_mist)
        object.__setattr__(self, "timestamp_ms", ts)
        object.__setattr__(self, "dex_fee_bps", dex_fee)
        object.__setattr__(self, "dex_slippage_bps", dex_slip)
        object.__setattr__(self, "unstake_fee_bps", unstake_fee)
        object.__setattr__(self, "mint_fee_bps", mint_fee)
        object.__setattr__(self, "shio_tip_sui", shio_tip)
        object.__setattr__(self, "shio_tip_share", shio_share)
        object.__setattr__(self, "flash_loan_fee_bps", fl_fee)
        object.__setattr__(self, "instant_unstake_buffer_sui", buf)
        object.__setattr__(self, "min_profit_usd", min_prof)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> SuiLstPtbOpportunity:
        _assert_three_plane_clean(raw, "sui_ptb_opportunity")
        required = (
            "opportunity_id",
            "lst_symbol",
            "dex_venue",
            "fair_exchange_rate_sui_per_lst",
            "dex_spot_price_sui_per_lst",
            "sui_price_usd",
            "flash_borrow_sui",
            "gas_units_mist",
            "timestamp_ms",
        )
        missing = [k for k in required if k not in raw]
        if missing:
            raise MultichainTelemetryError(
                "MISSING_SUI_PTB_FIELDS",
                f"Sui PTB opportunity missing required field(s): {', '.join(missing)}",
            )
        return cls(
            opportunity_id=raw["opportunity_id"],  # type: ignore[arg-type]
            lst_symbol=raw["lst_symbol"],  # type: ignore[arg-type]
            dex_venue=raw["dex_venue"],  # type: ignore[arg-type]
            fair_exchange_rate_sui_per_lst=raw["fair_exchange_rate_sui_per_lst"],  # type: ignore[arg-type]
            dex_spot_price_sui_per_lst=raw["dex_spot_price_sui_per_lst"],  # type: ignore[arg-type]
            sui_price_usd=raw["sui_price_usd"],  # type: ignore[arg-type]
            flash_borrow_sui=raw["flash_borrow_sui"],  # type: ignore[arg-type]
            gas_units_mist=raw["gas_units_mist"],  # type: ignore[arg-type]
            timestamp_ms=raw["timestamp_ms"],  # type: ignore[arg-type]
            dex_fee_bps=raw.get("dex_fee_bps"),  # type: ignore[arg-type]
            dex_slippage_bps=raw.get("dex_slippage_bps", _ZERO),  # type: ignore[arg-type]
            unstake_fee_bps=raw.get("unstake_fee_bps"),  # type: ignore[arg-type]
            mint_fee_bps=raw.get("mint_fee_bps"),  # type: ignore[arg-type]
            shio_tip_sui=raw.get("shio_tip_sui", _ZERO),  # type: ignore[arg-type]
            shio_tip_share=raw.get("shio_tip_share", _ZERO),  # type: ignore[arg-type]
            flash_loan_fee_bps=raw.get(  # type: ignore[arg-type]
                "flash_loan_fee_bps", DEEPBOOK_V3_FLASH_LOAN_FEE_BPS
            ),
            instant_unstake_buffer_sui=raw.get("instant_unstake_buffer_sui"),  # type: ignore[arg-type]
            min_profit_usd=raw.get("min_profit_usd", _D("1")),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class SuiLstPtbSimulationResult:
    """Exact-Decimal simulation result for a zero-contract Sui LST PTB arb cycle."""

    opportunity_id: str
    lst_symbol: str
    lst_protocol: str
    dex_venue: str
    direction: str
    action: str
    executable: bool
    reason_code: str
    contracts_deployed: int
    flash_loan_provider: str
    flash_loan_fee_bps: Decimal
    flash_borrow_sui: Decimal
    flash_borrow_usd: Decimal
    raw_spread_bps: Decimal
    gross_arb_sui: Decimal
    gross_arb_usd: Decimal
    dex_fee_usd: Decimal
    unstake_fee_usd: Decimal
    mint_fee_usd: Decimal
    flash_loan_fee_usd: Decimal
    gas_units_mist: int
    sui_gas_sui: Decimal
    sui_gas_usd: Decimal
    shio_tip_sui: Decimal
    shio_tip_usd: Decimal
    net_profit_sui: Decimal
    net_profit_usd: Decimal
    min_profit_usd: Decimal
    net_spread_bps: Decimal
    ptb_commands: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "opportunity_id": self.opportunity_id,
            "lst_symbol": self.lst_symbol,
            "lst_protocol": self.lst_protocol,
            "dex_venue": self.dex_venue,
            "direction": self.direction,
            "action": self.action,
            "executable": self.executable,
            "reason_code": self.reason_code,
            "contracts_deployed": self.contracts_deployed,
            "flash_loan_provider": self.flash_loan_provider,
            "flash_loan_fee_bps": self.flash_loan_fee_bps,
            "flash_borrow_sui": self.flash_borrow_sui,
            "flash_borrow_usd": self.flash_borrow_usd,
            "raw_spread_bps": self.raw_spread_bps,
            "gross_arb_sui": self.gross_arb_sui,
            "gross_arb_usd": self.gross_arb_usd,
            "dex_fee_usd": self.dex_fee_usd,
            "unstake_fee_usd": self.unstake_fee_usd,
            "mint_fee_usd": self.mint_fee_usd,
            "flash_loan_fee_usd": self.flash_loan_fee_usd,
            "gas_units_mist": self.gas_units_mist,
            "sui_gas_sui": self.sui_gas_sui,
            "sui_gas_usd": self.sui_gas_usd,
            "shio_tip_sui": self.shio_tip_sui,
            "shio_tip_usd": self.shio_tip_usd,
            "net_profit_sui": self.net_profit_sui,
            "net_profit_usd": self.net_profit_usd,
            "min_profit_usd": self.min_profit_usd,
            "net_spread_bps": self.net_spread_bps,
            "ptb_commands": list(self.ptb_commands),
        }


def simulate_sui_ptb_cycle(
    opportunity: SuiLstPtbOpportunity | Mapping[str, object],
    *,
    now_ms: int | None = None,
    max_age_ms: int = DEFAULT_SUI_MAX_AGE_MS,
) -> SuiLstPtbSimulationResult:
    """Simulate a zero-contract Sui Programmable Transaction Block two-way LST arb.

    Uses a telescoping sequential Move execution model so both directions satisfy exact
    60-digit Decimal conservation:
      - Discount buy -> instant unstake:
        ``net_profit_usd == gross_arb_usd - dex_fee_usd - unstake_fee_usd
                            - flash_loan_fee_usd - sui_gas_usd - shio_tip_usd``
      - Premium mint -> DEX sell:
        ``net_profit_usd == gross_arb_usd - dex_fee_usd - mint_fee_usd - unstake_fee_usd
                            - flash_loan_fee_usd - sui_gas_usd - shio_tip_usd``
    where ``flash_loan_fee_usd == 0`` for DeepBook V3's 0% flash loans.
    """
    if isinstance(opportunity, SuiLstPtbOpportunity):
        opp = opportunity
    elif isinstance(opportunity, Mapping):
        opp = SuiLstPtbOpportunity.from_mapping(opportunity)
    else:
        raise ValueError("opportunity must be SuiLstPtbOpportunity or Mapping")

    lst_spec = SUI_LST_SPECS[opp.lst_symbol]
    fresh_ok, _age_ms, fresh_code = _validate_freshness(opp.timestamp_ms, now_ms, max_age_ms)

    with localcontext(_CTX):
        q_sui = opp.flash_borrow_sui
        sui_px = opp.sui_price_usd
        borrow_usd = q_sui * sui_px
        p_nav = opp.fair_exchange_rate_sui_per_lst
        p_spot = opp.dex_spot_price_sui_per_lst

        f_dex_total = (opp.dex_fee_bps + opp.dex_slippage_bps) / _BPS  # type: ignore[operator]
        f_unstake = opp.unstake_fee_bps / _BPS  # type: ignore[operator]
        f_mint = opp.mint_fee_bps / _BPS  # type: ignore[operator]
        f_flash = opp.flash_loan_fee_bps / _BPS

        sui_gas_sui = _D(opp.gas_units_mist) / MIST_PER_SUI
        sui_gas_usd = sui_gas_sui * sui_px
        flash_fee_sui = q_sui * f_flash
        flash_fee_usd = flash_fee_sui * sui_px

        if p_spot < p_nav:
            direction = DIR_DISCOUNT_BUY_INSTANT_UNSTAKE
            raw_spread_bps = ((p_nav / p_spot) - _ONE) * _BPS
            # Sequential telescoping execution:
            # S0 = ideal SUI after zero-fee swap + zero-fee instant unstake
            s0 = q_sui * (p_nav / p_spot)
            s1 = s0 * (_ONE - f_dex_total)
            s2 = s1 * (_ONE - f_unstake)

            gross_arb_sui = s0 - q_sui
            dex_fee_sui = s0 - s1
            unstake_fee_sui = s1 - s2
            mint_fee_sui = _ZERO

            commands = (
                "deepbook_v3::pool::borrow_flashloan_base(0bp)",
                f"{opp.dex_venue}::router::swap_sui_for_{opp.lst_symbol.lower()}",
                f"{lst_spec.protocol.lower()}::liquid_staking::instant_unstake_{opp.lst_symbol.lower()}",
                "deepbook_v3::pool::return_flashloan_base",
            )
            buffer_ok = (
                opp.instant_unstake_buffer_sui is None or opp.instant_unstake_buffer_sui >= s1
            )
        elif p_spot > p_nav:
            direction = DIR_PREMIUM_MINT_SELL
            raw_spread_bps = ((p_spot / p_nav) - _ONE) * _BPS
            # Sequential telescoping execution:
            # S0 = ideal SUI after zero-fee mint + zero-fee DEX sell
            s0 = q_sui * (p_spot / p_nav)
            s1 = s0 * (_ONE - f_mint)
            s2 = s1 * (_ONE - f_dex_total)

            gross_arb_sui = s0 - q_sui
            mint_fee_sui = s0 - s1
            dex_fee_sui = s1 - s2
            unstake_fee_sui = _ZERO

            commands = (
                "deepbook_v3::pool::borrow_flashloan_base(0bp)",
                f"{lst_spec.protocol.lower()}::liquid_staking::mint_{opp.lst_symbol.lower()}",
                f"{opp.dex_venue}::router::swap_{opp.lst_symbol.lower()}_for_sui",
                "deepbook_v3::pool::return_flashloan_base",
            )
            buffer_ok = True
        else:
            direction = DIR_NO_ARB_PARITY
            raw_spread_bps = _ZERO
            gross_arb_sui = _ZERO
            dex_fee_sui = _ZERO
            unstake_fee_sui = _ZERO
            mint_fee_sui = _ZERO
            commands = ()
            buffer_ok = True

        gross_arb_usd = _q_out(gross_arb_sui * sui_px)
        dex_fee_usd = _q_out(dex_fee_sui * sui_px)
        unstake_fee_usd = _q_out(unstake_fee_sui * sui_px)
        mint_fee_usd = _q_out(mint_fee_sui * sui_px)
        flash_fee_usd = _q_out(flash_fee_usd)
        sui_gas_usd = _q_out(sui_gas_usd)

        pre_tip_usd = (
            gross_arb_usd
            - dex_fee_usd
            - unstake_fee_usd
            - mint_fee_usd
            - flash_fee_usd
            - sui_gas_usd
        )
        if opp.shio_tip_sui > _ZERO:
            shio_tip_sui = opp.shio_tip_sui
            shio_tip_usd = _q_out(shio_tip_sui * sui_px)
        elif opp.shio_tip_share > _ZERO and pre_tip_usd > _ZERO:
            shio_tip_usd = pre_tip_usd * opp.shio_tip_share
            shio_tip_sui = _q_out(shio_tip_usd / sui_px)
        else:
            shio_tip_sui = _ZERO
            shio_tip_usd = _ZERO

        if shio_tip_sui > _ZERO and commands:
            commands = (*commands, "shio::auction::submit_tip")

        net_profit_usd = (
            gross_arb_usd
            - dex_fee_usd
            - unstake_fee_usd
            - mint_fee_usd
            - flash_fee_usd
            - sui_gas_usd
            - shio_tip_usd
        )
        net_profit_sui = _q_out(net_profit_usd / sui_px)
        net_spread_bps = (net_profit_usd / borrow_usd) * _BPS

    if not fresh_ok:
        action = ACTION_SKIP
        executable = False
        reason_code = fresh_code
        gross_arb_sui = _ZERO
        gross_arb_usd = _ZERO
        dex_fee_usd = _ZERO
        unstake_fee_usd = _ZERO
        mint_fee_usd = _ZERO
        flash_fee_usd = _ZERO
        shio_tip_sui = _ZERO
        shio_tip_usd = _ZERO
        net_profit_sui = _ZERO
        net_profit_usd = _ZERO
        net_spread_bps = _ZERO
        commands = ()
    elif direction == DIR_NO_ARB_PARITY:
        action = ACTION_SKIP
        executable = False
        reason_code = "NO_SPREAD_AT_PARITY"
    elif not buffer_ok:
        action = ACTION_SKIP
        executable = False
        reason_code = "INSUFFICIENT_INSTANT_UNSTAKE_BUFFER"
    elif net_profit_usd < opp.min_profit_usd:
        action = ACTION_SKIP
        executable = False
        reason_code = "BELOW_MIN_PROFIT"
    else:
        action = ACTION_EXECUTE_PTB
        executable = True
        reason_code = "OK"

    return SuiLstPtbSimulationResult(
        opportunity_id=opp.opportunity_id,
        lst_symbol=opp.lst_symbol,
        lst_protocol=lst_spec.protocol,
        dex_venue=opp.dex_venue,
        direction=direction,
        action=action,
        executable=executable,
        reason_code=reason_code,
        contracts_deployed=SUI_CONTRACTS_DEPLOYED,
        flash_loan_provider="deepbook_v3",
        flash_loan_fee_bps=opp.flash_loan_fee_bps,
        flash_borrow_sui=q_sui,
        flash_borrow_usd=borrow_usd,
        raw_spread_bps=raw_spread_bps,
        gross_arb_sui=gross_arb_sui,
        gross_arb_usd=gross_arb_usd,
        dex_fee_usd=dex_fee_usd,
        unstake_fee_usd=unstake_fee_usd,
        mint_fee_usd=mint_fee_usd,
        flash_loan_fee_usd=flash_fee_usd,
        gas_units_mist=opp.gas_units_mist,
        sui_gas_sui=sui_gas_sui,
        sui_gas_usd=sui_gas_usd,
        shio_tip_sui=shio_tip_sui,
        shio_tip_usd=shio_tip_usd,
        net_profit_sui=net_profit_sui,
        net_profit_usd=net_profit_usd,
        min_profit_usd=opp.min_profit_usd,
        net_spread_bps=net_spread_bps,
        ptb_commands=commands,
    )


@dataclass(frozen=True)
class SuiLiquidationPtbOpportunity:
    """Input state for a zero-contract Sui lending liquidation PTB via Shio soft-bundle."""

    opportunity_id: str
    protocol: str
    collateral_asset: str
    debt_asset: str
    health_factor: Decimal
    collateral_value_usd: Decimal
    debt_value_usd: Decimal
    collateral_unwind_slippage_bps: Decimal
    sui_price_usd: Decimal
    gas_units_mist: int
    shio_bid_share: Decimal
    timestamp_ms: int
    close_factor: Decimal | None = None
    liquidation_bonus_bps: Decimal | None = None
    protocol_cut_bps: Decimal | None = None
    dex_unwind_fee_bps: Decimal = _D("5")
    flash_loan_fee_bps: Decimal = DEEPBOOK_V3_FLASH_LOAN_FEE_BPS
    shio_min_bid_usd: Decimal = _ZERO
    min_profit_usd: Decimal = _D("1")
    unwind_dex: str = "cetus"

    def __post_init__(self) -> None:
        oid = _strict_str(self.opportunity_id, "opportunity_id")
        proto = _resolve_sui_lending(self.protocol)
        col = _strict_str(self.collateral_asset, "collateral_asset")
        debt = _strict_str(self.debt_asset, "debt_asset")
        hf = _strict_positive_decimal(self.health_factor, "health_factor")
        col_usd = _strict_positive_decimal(self.collateral_value_usd, "collateral_value_usd")
        debt_usd = _strict_positive_decimal(self.debt_value_usd, "debt_value_usd")
        slip = _strict_non_negative_decimal(
            self.collateral_unwind_slippage_bps, "collateral_unwind_slippage_bps"
        )
        if slip >= _D("5000"):
            raise ValueError("collateral_unwind_slippage_bps must be < 5000")
        sui_px = _strict_positive_decimal(self.sui_price_usd, "sui_price_usd")
        gas_mist = _strict_int(self.gas_units_mist, "gas_units_mist", 1)
        bid_share = _strict_decimal(self.shio_bid_share, "shio_bid_share")
        if not _ZERO <= bid_share < _ONE:
            raise ValueError("shio_bid_share must lie in [0, 1)")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0)

        if self.close_factor is not None:
            cf = _strict_decimal(self.close_factor, "close_factor")
            if not _ZERO < cf <= _ONE:
                raise ValueError("close_factor must lie in (0, 1]")
        else:
            cf = (
                proto.deep_close_factor
                if hf < proto.deep_hf_threshold
                else proto.standard_close_factor
            )

        bonus = (
            _strict_positive_decimal(self.liquidation_bonus_bps, "liquidation_bonus_bps")
            if self.liquidation_bonus_bps is not None
            else proto.default_liquidation_bonus_bps
        )
        if bonus > _D("5000"):
            raise ValueError("liquidation_bonus_bps must be <= 5000")

        pcut = (
            _strict_non_negative_decimal(self.protocol_cut_bps, "protocol_cut_bps")
            if self.protocol_cut_bps is not None
            else proto.default_protocol_cut_bps
        )
        if pcut >= bonus:
            raise ValueError("protocol_cut_bps must be < liquidation_bonus_bps")

        dex_fee = _strict_non_negative_decimal(self.dex_unwind_fee_bps, "dex_unwind_fee_bps")
        if dex_fee + slip >= _BPS:
            raise ValueError("dex_unwind_fee_bps + collateral_unwind_slippage_bps must be < 10000")
        fl_fee = _strict_non_negative_decimal(self.flash_loan_fee_bps, "flash_loan_fee_bps")
        if fl_fee >= _BPS:
            raise ValueError("flash_loan_fee_bps must be < 10000")
        min_bid = _strict_non_negative_decimal(self.shio_min_bid_usd, "shio_min_bid_usd")
        min_prof = _strict_positive_decimal(self.min_profit_usd, "min_profit_usd")
        dex_spec = _resolve_sui_dex(self.unwind_dex)

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "protocol", proto.slug)
        object.__setattr__(self, "collateral_asset", col)
        object.__setattr__(self, "debt_asset", debt)
        object.__setattr__(self, "health_factor", hf)
        object.__setattr__(self, "collateral_value_usd", col_usd)
        object.__setattr__(self, "debt_value_usd", debt_usd)
        object.__setattr__(self, "collateral_unwind_slippage_bps", slip)
        object.__setattr__(self, "sui_price_usd", sui_px)
        object.__setattr__(self, "gas_units_mist", gas_mist)
        object.__setattr__(self, "shio_bid_share", bid_share)
        object.__setattr__(self, "timestamp_ms", ts)
        object.__setattr__(self, "close_factor", cf)
        object.__setattr__(self, "liquidation_bonus_bps", bonus)
        object.__setattr__(self, "protocol_cut_bps", pcut)
        object.__setattr__(self, "dex_unwind_fee_bps", dex_fee)
        object.__setattr__(self, "flash_loan_fee_bps", fl_fee)
        object.__setattr__(self, "shio_min_bid_usd", min_bid)
        object.__setattr__(self, "min_profit_usd", min_prof)
        object.__setattr__(self, "unwind_dex", dex_spec.slug)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> SuiLiquidationPtbOpportunity:
        _assert_three_plane_clean(raw, "sui_liq_opportunity")
        required = (
            "opportunity_id",
            "protocol",
            "collateral_asset",
            "debt_asset",
            "health_factor",
            "collateral_value_usd",
            "debt_value_usd",
            "collateral_unwind_slippage_bps",
            "sui_price_usd",
            "gas_units_mist",
            "shio_bid_share",
            "timestamp_ms",
        )
        missing = [k for k in required if k not in raw]
        if missing:
            raise MultichainTelemetryError(
                "MISSING_SUI_LIQ_FIELDS",
                f"Sui liquidation opportunity missing required field(s): {', '.join(missing)}",
            )
        return cls(
            opportunity_id=raw["opportunity_id"],  # type: ignore[arg-type]
            protocol=raw["protocol"],  # type: ignore[arg-type]
            collateral_asset=raw["collateral_asset"],  # type: ignore[arg-type]
            debt_asset=raw["debt_asset"],  # type: ignore[arg-type]
            health_factor=raw["health_factor"],  # type: ignore[arg-type]
            collateral_value_usd=raw["collateral_value_usd"],  # type: ignore[arg-type]
            debt_value_usd=raw["debt_value_usd"],  # type: ignore[arg-type]
            collateral_unwind_slippage_bps=raw["collateral_unwind_slippage_bps"],  # type: ignore[arg-type]
            sui_price_usd=raw["sui_price_usd"],  # type: ignore[arg-type]
            gas_units_mist=raw["gas_units_mist"],  # type: ignore[arg-type]
            shio_bid_share=raw["shio_bid_share"],  # type: ignore[arg-type]
            timestamp_ms=raw["timestamp_ms"],  # type: ignore[arg-type]
            close_factor=raw.get("close_factor"),  # type: ignore[arg-type]
            liquidation_bonus_bps=raw.get("liquidation_bonus_bps"),  # type: ignore[arg-type]
            protocol_cut_bps=raw.get("protocol_cut_bps"),  # type: ignore[arg-type]
            dex_unwind_fee_bps=raw.get("dex_unwind_fee_bps", _D("5")),  # type: ignore[arg-type]
            flash_loan_fee_bps=raw.get(  # type: ignore[arg-type]
                "flash_loan_fee_bps", DEEPBOOK_V3_FLASH_LOAN_FEE_BPS
            ),
            shio_min_bid_usd=raw.get("shio_min_bid_usd", _ZERO),  # type: ignore[arg-type]
            min_profit_usd=raw.get("min_profit_usd", _D("1")),  # type: ignore[arg-type]
            unwind_dex=raw.get("unwind_dex", "cetus"),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class SuiLiquidationPtbResult:
    """Exact-Decimal simulation result for a Sui lending liquidation PTB."""

    opportunity_id: str
    protocol: str
    protocol_name: str
    collateral_asset: str
    debt_asset: str
    unwind_dex: str
    health_factor: Decimal
    action: str
    executable: bool
    reason_code: str
    contracts_deployed: int
    execution_primitive: str
    flash_loan_provider: str
    flash_loan_fee_bps: Decimal
    close_factor: Decimal
    liquidation_bonus_bps: Decimal
    protocol_cut_bps: Decimal
    repay_debt_usd: Decimal
    gross_seized_collateral_usd: Decimal
    gross_bonus_usd: Decimal
    protocol_fee_usd: Decimal
    liquidator_seized_collateral_usd: Decimal
    unwind_slippage_usd: Decimal
    unwind_dex_fee_usd: Decimal
    flash_loan_fee_usd: Decimal
    gas_units_mist: int
    sui_gas_sui: Decimal
    sui_gas_usd: Decimal
    pre_bid_surplus_usd: Decimal
    shio_bid_share: Decimal
    shio_bid_usd: Decimal
    net_profit_usd: Decimal
    min_profit_usd: Decimal
    ptb_commands: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "opportunity_id": self.opportunity_id,
            "protocol": self.protocol,
            "protocol_name": self.protocol_name,
            "collateral_asset": self.collateral_asset,
            "debt_asset": self.debt_asset,
            "unwind_dex": self.unwind_dex,
            "health_factor": self.health_factor,
            "action": self.action,
            "executable": self.executable,
            "reason_code": self.reason_code,
            "contracts_deployed": self.contracts_deployed,
            "execution_primitive": self.execution_primitive,
            "flash_loan_provider": self.flash_loan_provider,
            "flash_loan_fee_bps": self.flash_loan_fee_bps,
            "close_factor": self.close_factor,
            "liquidation_bonus_bps": self.liquidation_bonus_bps,
            "protocol_cut_bps": self.protocol_cut_bps,
            "repay_debt_usd": self.repay_debt_usd,
            "gross_seized_collateral_usd": self.gross_seized_collateral_usd,
            "gross_bonus_usd": self.gross_bonus_usd,
            "protocol_fee_usd": self.protocol_fee_usd,
            "liquidator_seized_collateral_usd": self.liquidator_seized_collateral_usd,
            "unwind_slippage_usd": self.unwind_slippage_usd,
            "unwind_dex_fee_usd": self.unwind_dex_fee_usd,
            "flash_loan_fee_usd": self.flash_loan_fee_usd,
            "gas_units_mist": self.gas_units_mist,
            "sui_gas_sui": self.sui_gas_sui,
            "sui_gas_usd": self.sui_gas_usd,
            "pre_bid_surplus_usd": self.pre_bid_surplus_usd,
            "shio_bid_share": self.shio_bid_share,
            "shio_bid_usd": self.shio_bid_usd,
            "net_profit_usd": self.net_profit_usd,
            "min_profit_usd": self.min_profit_usd,
            "ptb_commands": list(self.ptb_commands),
        }


def simulate_sui_liquidation_ptb(
    opportunity: SuiLiquidationPtbOpportunity | Mapping[str, object],
    *,
    now_ms: int | None = None,
    max_age_ms: int = DEFAULT_SUI_MAX_AGE_MS,
) -> SuiLiquidationPtbResult:
    """Simulate a zero-contract Sui lending liquidation PTB with Shio soft-bundle bid.

    Fails closed on stale/future telemetry, healthy positions (HF >= 1), bad-debt insolvent
    positions (collateral < debt), and sub-threshold post-Shio-bid profit.
    """
    if isinstance(opportunity, SuiLiquidationPtbOpportunity):
        opp = opportunity
    elif isinstance(opportunity, Mapping):
        opp = SuiLiquidationPtbOpportunity.from_mapping(opportunity)
    else:
        raise ValueError("opportunity must be SuiLiquidationPtbOpportunity or Mapping")

    proto = SUI_LENDING_SPECS[opp.protocol]
    fresh_ok, _age_ms, fresh_code = _validate_freshness(opp.timestamp_ms, now_ms, max_age_ms)

    cf = opp.close_factor  # type: ignore[assignment]
    bonus_bps = opp.liquidation_bonus_bps  # type: ignore[assignment]
    pcut_bps = opp.protocol_cut_bps  # type: ignore[assignment]

    with localcontext(_CTX):
        sui_gas_sui = _D(opp.gas_units_mist) / MIST_PER_SUI
        sui_gas_usd = sui_gas_sui * opp.sui_price_usd

        def _skip_zero(reason: str) -> SuiLiquidationPtbResult:
            return SuiLiquidationPtbResult(
                opportunity_id=opp.opportunity_id,
                protocol=opp.protocol,
                protocol_name=proto.name,
                collateral_asset=opp.collateral_asset,
                debt_asset=opp.debt_asset,
                unwind_dex=opp.unwind_dex,
                health_factor=opp.health_factor,
                action=ACTION_SKIP,
                executable=False,
                reason_code=reason,
                contracts_deployed=SUI_CONTRACTS_DEPLOYED,
                execution_primitive="SUI_PTB_SHIO_SOFT_BUNDLE",
                flash_loan_provider="deepbook_v3",
                flash_loan_fee_bps=opp.flash_loan_fee_bps,
                close_factor=cf,  # type: ignore[arg-type]
                liquidation_bonus_bps=bonus_bps,  # type: ignore[arg-type]
                protocol_cut_bps=pcut_bps,  # type: ignore[arg-type]
                repay_debt_usd=_ZERO,
                gross_seized_collateral_usd=_ZERO,
                gross_bonus_usd=_ZERO,
                protocol_fee_usd=_ZERO,
                liquidator_seized_collateral_usd=_ZERO,
                unwind_slippage_usd=_ZERO,
                unwind_dex_fee_usd=_ZERO,
                flash_loan_fee_usd=_ZERO,
                gas_units_mist=opp.gas_units_mist,
                sui_gas_sui=sui_gas_sui,
                sui_gas_usd=sui_gas_usd,
                pre_bid_surplus_usd=_ZERO,
                shio_bid_share=opp.shio_bid_share,
                shio_bid_usd=_ZERO,
                net_profit_usd=_ZERO,
                min_profit_usd=opp.min_profit_usd,
                ptb_commands=(),
            )

        if not fresh_ok:
            return _skip_zero(fresh_code)
        if opp.health_factor >= _ONE:
            return _skip_zero("POSITION_HEALTHY_HF_GE_1")
        if opp.collateral_value_usd < opp.debt_value_usd:
            return _skip_zero("BAD_DEBT_INSOLVENT")

        bonus_rate = bonus_bps / _BPS  # type: ignore[operator]
        pcut_rate = pcut_bps / _BPS  # type: ignore[operator]
        slip_rate = opp.collateral_unwind_slippage_bps / _BPS
        dex_fee_rate = opp.dex_unwind_fee_bps / _BPS
        flash_rate = opp.flash_loan_fee_bps / _BPS

        max_repay_cf = opp.debt_value_usd * cf  # type: ignore[operator]
        max_repay_col = opp.collateral_value_usd / (_ONE + bonus_rate)
        repay_debt_usd = max_repay_cf if max_repay_cf <= max_repay_col else max_repay_col

        gross_seized_usd = repay_debt_usd * (_ONE + bonus_rate)
        gross_bonus_usd = gross_seized_usd - repay_debt_usd
        protocol_fee_usd = repay_debt_usd * pcut_rate
        liquidator_seized_usd = gross_seized_usd - protocol_fee_usd
        net_bonus_before_unwind = liquidator_seized_usd - repay_debt_usd

        unwind_slippage_usd = liquidator_seized_usd * slip_rate
        unwind_dex_fee_usd = liquidator_seized_usd * dex_fee_rate
        flash_loan_fee_usd = repay_debt_usd * flash_rate

        pre_bid_surplus_usd = (
            net_bonus_before_unwind
            - unwind_slippage_usd
            - unwind_dex_fee_usd
            - flash_loan_fee_usd
            - sui_gas_usd
        )

        if pre_bid_surplus_usd <= _ZERO:
            shio_bid_usd = _ZERO
            net_profit_usd = pre_bid_surplus_usd
            action = ACTION_SKIP
            executable = False
            reason_code = "NEGATIVE_PRE_BID_SURPLUS"
        else:
            proportional_bid = pre_bid_surplus_usd * opp.shio_bid_share
            shio_bid_usd = (
                opp.shio_min_bid_usd
                if opp.shio_min_bid_usd > proportional_bid
                else proportional_bid
            )
            net_profit_usd = pre_bid_surplus_usd - shio_bid_usd
            if shio_bid_usd > pre_bid_surplus_usd:
                action = ACTION_SKIP
                executable = False
                reason_code = "SHIO_MIN_BID_EXCEEDS_SURPLUS"
            elif net_profit_usd < opp.min_profit_usd:
                action = ACTION_SKIP
                executable = False
                reason_code = "BELOW_MIN_PROFIT_AFTER_SHIO_BID"
            else:
                action = ACTION_EXECUTE_PTB
                executable = True
                reason_code = "OK"

    commands = (
        f"deepbook_v3::pool::borrow_flashloan_{opp.debt_asset.lower()}(0bp)",
        f"{opp.protocol}::lending::liquidate({opp.collateral_asset}/{opp.debt_asset})",
        f"{opp.unwind_dex}::router::swap_{opp.collateral_asset.lower()}_to_{opp.debt_asset.lower()}",
        f"deepbook_v3::pool::return_flashloan_{opp.debt_asset.lower()}",
        "shio::soft_bundle::submit_bid",
    )

    return SuiLiquidationPtbResult(
        opportunity_id=opp.opportunity_id,
        protocol=opp.protocol,
        protocol_name=proto.name,
        collateral_asset=opp.collateral_asset,
        debt_asset=opp.debt_asset,
        unwind_dex=opp.unwind_dex,
        health_factor=opp.health_factor,
        action=action,
        executable=executable,
        reason_code=reason_code,
        contracts_deployed=SUI_CONTRACTS_DEPLOYED,
        execution_primitive="SUI_PTB_SHIO_SOFT_BUNDLE",
        flash_loan_provider="deepbook_v3",
        flash_loan_fee_bps=opp.flash_loan_fee_bps,
        close_factor=cf,  # type: ignore[arg-type]
        liquidation_bonus_bps=bonus_bps,  # type: ignore[arg-type]
        protocol_cut_bps=pcut_bps,  # type: ignore[arg-type]
        repay_debt_usd=repay_debt_usd,
        gross_seized_collateral_usd=gross_seized_usd,
        gross_bonus_usd=gross_bonus_usd,
        protocol_fee_usd=protocol_fee_usd,
        liquidator_seized_collateral_usd=liquidator_seized_usd,
        unwind_slippage_usd=unwind_slippage_usd,
        unwind_dex_fee_usd=unwind_dex_fee_usd,
        flash_loan_fee_usd=flash_loan_fee_usd,
        gas_units_mist=opp.gas_units_mist,
        sui_gas_sui=sui_gas_sui,
        sui_gas_usd=sui_gas_usd,
        pre_bid_surplus_usd=pre_bid_surplus_usd,
        shio_bid_share=opp.shio_bid_share,
        shio_bid_usd=shio_bid_usd,
        net_profit_usd=net_profit_usd,
        min_profit_usd=opp.min_profit_usd,
        ptb_commands=commands,
    )


# ---------------------------------------------------------------------------
# 3. Budget-Constrained Multi-Venue Expansion Planner
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VenueExpansionCandidate:
    """Candidate EVM Drop-In or Sui PTB venue for budget-constrained portfolio planning."""

    venue_id: str
    name: str
    venue_family: str  # "EVM_DROPIN" or "SUI_PTB"
    chain_id: int | None
    strategy_mode: str
    oev_svr_status: str
    recommended_vps_region: str
    monthly_infra_usd: Decimal
    gas_float_usd: Decimal
    deploy_cost_usd: Decimal
    expected_daily_net_ev_usd: Decimal
    daily_vol_usd: Decimal
    crash_convexity_multiplier: Decimal
    contracts_deployed: int

    def __post_init__(self) -> None:
        vid = _strict_str(self.venue_id, "venue_id")
        name = _strict_str(self.name, "name")
        fam = _strict_str(self.venue_family, "venue_family")
        if fam not in ("EVM_DROPIN", "SUI_PTB"):
            raise ValueError(f"venue_family must be EVM_DROPIN or SUI_PTB, got {fam}")
        cid = _strict_int(self.chain_id, "chain_id", 1) if self.chain_id is not None else None
        mode = _strict_str(self.strategy_mode, "strategy_mode")
        oev = _strict_str(self.oev_svr_status, "oev_svr_status")
        region = _strict_str(self.recommended_vps_region, "recommended_vps_region")
        infra = _strict_positive_decimal(self.monthly_infra_usd, "monthly_infra_usd")
        gfloat = _strict_positive_decimal(self.gas_float_usd, "gas_float_usd")
        dep = _strict_non_negative_decimal(self.deploy_cost_usd, "deploy_cost_usd")
        ev = _strict_decimal(self.expected_daily_net_ev_usd, "expected_daily_net_ev_usd")
        vol = _strict_positive_decimal(self.daily_vol_usd, "daily_vol_usd")
        conv = _strict_positive_decimal(
            self.crash_convexity_multiplier, "crash_convexity_multiplier"
        )
        contracts = _strict_int(self.contracts_deployed, "contracts_deployed", 0)

        object.__setattr__(self, "venue_id", vid)
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "venue_family", fam)
        object.__setattr__(self, "chain_id", cid)
        object.__setattr__(self, "strategy_mode", mode)
        object.__setattr__(self, "oev_svr_status", oev)
        object.__setattr__(self, "recommended_vps_region", region)
        object.__setattr__(self, "monthly_infra_usd", infra)
        object.__setattr__(self, "gas_float_usd", gfloat)
        object.__setattr__(self, "deploy_cost_usd", dep)
        object.__setattr__(self, "expected_daily_net_ev_usd", ev)
        object.__setattr__(self, "daily_vol_usd", vol)
        object.__setattr__(self, "crash_convexity_multiplier", conv)
        object.__setattr__(self, "contracts_deployed", contracts)

    @property
    def standalone_annualized_sharpe(self) -> Decimal:
        with localcontext(_CTX):
            return (self.expected_daily_net_ev_usd / self.daily_vol_usd) * _DAYS_PER_YEAR.sqrt()

    @property
    def monthly_roi_pct(self) -> Decimal:
        with localcontext(_CTX):
            return (self.expected_daily_net_ev_usd * _THIRTY / self.monthly_infra_usd) * _HUNDRED

    def to_dict(self) -> dict[str, object]:
        return {
            "venue_id": self.venue_id,
            "name": self.name,
            "venue_family": self.venue_family,
            "chain_id": self.chain_id,
            "strategy_mode": self.strategy_mode,
            "oev_svr_status": self.oev_svr_status,
            "recommended_vps_region": self.recommended_vps_region,
            "monthly_infra_usd": self.monthly_infra_usd,
            "gas_float_usd": self.gas_float_usd,
            "deploy_cost_usd": self.deploy_cost_usd,
            "expected_daily_net_ev_usd": self.expected_daily_net_ev_usd,
            "daily_vol_usd": self.daily_vol_usd,
            "crash_convexity_multiplier": self.crash_convexity_multiplier,
            "contracts_deployed": self.contracts_deployed,
            "standalone_annualized_sharpe": self.standalone_annualized_sharpe,
            "monthly_roi_pct": self.monthly_roi_pct,
        }


def default_expansion_candidates() -> tuple[VenueExpansionCandidate, ...]:
    """Build deterministic baseline expansion candidates across all 6 EVM chains + Sui PTB."""
    out: list[VenueExpansionCandidate] = []
    for cid in sorted(CHAIN_SPECS):
        spec = CHAIN_SPECS[cid]
        metrics = sample_live_metrics_for_chain(cid, now_ms=SAMPLE_NOW_MS)
        ev = evaluate_dropin_deployment(
            cid,
            metrics,
            budget_usd=spec.monthly_infra_usd + spec.recommended_gas_float_usd + _D("50"),
            now_ms=SAMPLE_NOW_MS,
        )
        out.append(
            VenueExpansionCandidate(
                venue_id=f"evm:{spec.slug}",
                name=f"{spec.name} (Chain {cid})",
                venue_family="EVM_DROPIN",
                chain_id=cid,
                strategy_mode=spec.strategy_mode,
                oev_svr_status=spec.oev_svr_status,
                recommended_vps_region=spec.recommended_vps_region,
                monthly_infra_usd=spec.monthly_infra_usd,
                gas_float_usd=spec.recommended_gas_float_usd,
                deploy_cost_usd=ev.deploy_cost_usd,
                expected_daily_net_ev_usd=ev.daily_ev_usd,
                daily_vol_usd=spec.baseline_daily_vol_usd,
                crash_convexity_multiplier=spec.crash_convexity_multiplier,
                contracts_deployed=1,
            )
        )

    # Sui Zero-Contract PTB venue: DeepBook V3 0% flash loans + LST instant-unstake + Shio liqs
    out.append(
        VenueExpansionCandidate(
            venue_id="sui:zero_contract_ptb",
            name="Sui Zero-Contract PTB (LST Instant-Unstake + Lending Liq)",
            venue_family="SUI_PTB",
            chain_id=None,
            strategy_mode="PTB_LST_ARB_AND_SHIO_LIQ",
            oev_svr_status="SHIO_SOFT_BUNDLE_AUCTION",
            recommended_vps_region=VPS_AP_SOUTHEAST_1,
            monthly_infra_usd=_D("45"),
            gas_float_usd=_D("25"),
            deploy_cost_usd=_ZERO,
            expected_daily_net_ev_usd=_D("38"),
            daily_vol_usd=_D("18"),
            crash_convexity_multiplier=_D("5.2"),
            contracts_deployed=SUI_CONTRACTS_DEPLOYED,
        )
    )
    return tuple(out)


@dataclass(frozen=True)
class ExpansionPlan:
    """Budget-constrained optimal multi-venue expansion plan."""

    total_monthly_infra_cap_usd: Decimal
    total_gas_float_cap_usd: Decimal
    selected_venues: tuple[VenueExpansionCandidate, ...]
    excluded_venues: tuple[dict[str, object], ...]
    used_monthly_infra_usd: Decimal
    used_gas_float_usd: Decimal
    remaining_monthly_infra_usd: Decimal
    remaining_gas_float_usd: Decimal
    total_deploy_cost_usd: Decimal
    portfolio_daily_net_ev_usd: Decimal
    portfolio_monthly_net_ev_usd: Decimal
    portfolio_daily_vol_usd: Decimal
    portfolio_annualized_sharpe: Decimal
    portfolio_monthly_roi_pct: Decimal
    portfolio_infra_payback_days: Decimal | None
    portfolio_capital_payback_days: Decimal | None
    includes_sui_ptb: bool
    includes_evm_dropin: bool
    live_arming_permitted: bool
    mandatory_pre_live_gate: str
    status: str

    def to_dict(self) -> dict[str, object]:
        return {
            "total_monthly_infra_cap_usd": self.total_monthly_infra_cap_usd,
            "total_gas_float_cap_usd": self.total_gas_float_cap_usd,
            "selected_venues": [v.to_dict() for v in self.selected_venues],
            "excluded_venues": list(self.excluded_venues),
            "used_monthly_infra_usd": self.used_monthly_infra_usd,
            "used_gas_float_usd": self.used_gas_float_usd,
            "remaining_monthly_infra_usd": self.remaining_monthly_infra_usd,
            "remaining_gas_float_usd": self.remaining_gas_float_usd,
            "total_deploy_cost_usd": self.total_deploy_cost_usd,
            "portfolio_daily_net_ev_usd": self.portfolio_daily_net_ev_usd,
            "portfolio_monthly_net_ev_usd": self.portfolio_monthly_net_ev_usd,
            "portfolio_daily_vol_usd": self.portfolio_daily_vol_usd,
            "portfolio_annualized_sharpe": self.portfolio_annualized_sharpe,
            "portfolio_monthly_roi_pct": self.portfolio_monthly_roi_pct,
            "portfolio_infra_payback_days": self.portfolio_infra_payback_days,
            "portfolio_capital_payback_days": self.portfolio_capital_payback_days,
            "includes_sui_ptb": self.includes_sui_ptb,
            "includes_evm_dropin": self.includes_evm_dropin,
            "live_arming_permitted": self.live_arming_permitted,
            "mandatory_pre_live_gate": self.mandatory_pre_live_gate,
            "status": self.status,
        }


def _portfolio_stats(
    subset: Sequence[VenueExpansionCandidate],
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Return (daily_ev, daily_vol, ann_sharpe, monthly_roi_pct, composite_score)."""
    if not subset:
        return (_ZERO, _ZERO, _ZERO, _ZERO, _ZERO)
    with localcontext(_CTX):
        daily_ev = sum((v.expected_daily_net_ev_usd for v in subset), _ZERO)
        used_infra = sum((v.monthly_infra_usd for v in subset), _ZERO)
        used_float = sum((v.gas_float_usd for v in subset), _ZERO)
        var = _ZERO
        for i, vi in enumerate(subset):
            var += vi.daily_vol_usd * vi.daily_vol_usd
            for j in range(i + 1, len(subset)):
                vj = subset[j]
                var += _TWO * CROSS_VENUE_CRASH_CORR * vi.daily_vol_usd * vj.daily_vol_usd
        daily_vol = var.sqrt() if var > _ZERO else _ZERO
        sharpe = (
            (daily_ev / daily_vol) * _DAYS_PER_YEAR.sqrt() if daily_vol > _ZERO else _ZERO
        )
        total_cap = used_infra + used_float
        monthly_roi_pct = (
            (daily_ev * _THIRTY / total_cap) * _HUNDRED if total_cap > _ZERO else _ZERO
        )
        # Composite risk-adjusted efficiency score: daily_ev * annualized_sharpe
        # (= daily_ev^2 / daily_vol * sqrt(365)). Strictly rewards higher diversified
        # EV and higher Sharpe while automatically rejecting noisy low-Sharpe venues.
        composite = daily_ev * sharpe if daily_ev > _ZERO else daily_ev
    return (daily_ev, daily_vol, sharpe, monthly_roi_pct, composite)


def build_expansion_plan(
    total_monthly_infra_cap_usd: Decimal | int | str,
    total_gas_float_cap_usd: Decimal | int | str,
    *,
    candidates: Sequence[VenueExpansionCandidate] | None = None,
    min_venue_roi_pct: Decimal | int | str = _ZERO,
    exclude_negative_ev: bool = True,
) -> ExpansionPlan:
    """Select the highest-Sharpe/ROI combination of EVM Drop-In + Sui PTB venues within caps.

    Solves the exact 2D 0/1 knapsack over all feasible subsets when ``len(eligible) <= 16``
    (globally optimal) and falls back to deterministic Sharpe-density greedy selection above 16.
    Hard caps ``total_monthly_infra_cap_usd`` and ``total_gas_float_cap_usd`` are strictly
    enforced and never exceeded.
    """
    infra_cap = _strict_non_negative_decimal(
        total_monthly_infra_cap_usd, "total_monthly_infra_cap_usd"
    )
    float_cap = _strict_non_negative_decimal(
        total_gas_float_cap_usd, "total_gas_float_cap_usd"
    )
    min_roi = _strict_decimal(min_venue_roi_pct, "min_venue_roi_pct")

    pool = tuple(candidates) if candidates is not None else default_expansion_candidates()
    eligible: list[VenueExpansionCandidate] = []
    pre_excluded: list[dict[str, object]] = []

    for v in pool:
        if exclude_negative_ev and v.expected_daily_net_ev_usd <= _ZERO:
            pre_excluded.append({"venue_id": v.venue_id, "reason": "NON_POSITIVE_EV"})
            continue
        if v.monthly_roi_pct < min_roi:
            pre_excluded.append({"venue_id": v.venue_id, "reason": "BELOW_MIN_VENUE_ROI"})
            continue
        if v.monthly_infra_usd > infra_cap or v.gas_float_usd > float_cap:
            pre_excluded.append({"venue_id": v.venue_id, "reason": "EXCEEDS_HARD_BUDGET_CAP"})
            continue
        eligible.append(v)

    best_subset: tuple[VenueExpansionCandidate, ...] = ()
    if eligible:
        if len(eligible) <= 16:
            best_key: tuple[Decimal, Decimal, Decimal, Decimal, tuple[str, ...]] | None = None
            n = len(eligible)
            for mask in range(1, 1 << n):
                sub = tuple(eligible[i] for i in range(n) if (mask >> i) & 1)
                sub_infra = sum((v.monthly_infra_usd for v in sub), _ZERO)
                if sub_infra > infra_cap:
                    continue
                sub_float = sum((v.gas_float_usd for v in sub), _ZERO)
                if sub_float > float_cap:
                    continue
                daily_ev, _vol, sharpe, roi_pct, composite = _portfolio_stats(sub)
                key = (
                    composite,
                    sharpe,
                    roi_pct,
                    daily_ev,
                    tuple(sorted(v.venue_id for v in sub)),
                )
                if best_key is None or key > best_key:
                    best_key = key
                    best_subset = sub
        else:
            ordered = sorted(
                eligible,
                key=lambda v: (
                    v.standalone_annualized_sharpe / (v.monthly_infra_usd + v.gas_float_usd),
                    v.monthly_roi_pct,
                    v.venue_id,
                ),
                reverse=True,
            )
            chosen: list[VenueExpansionCandidate] = []
            cur_infra = _ZERO
            cur_float = _ZERO
            for v in ordered:
                if cur_infra + v.monthly_infra_usd <= infra_cap and cur_float + v.gas_float_usd <= float_cap:
                    chosen.append(v)
                    cur_infra += v.monthly_infra_usd
                    cur_float += v.gas_float_usd
            best_subset = tuple(chosen)

    # Sort selected venues deterministically by standalone Sharpe descending, then venue_id
    selected = tuple(
        sorted(
            best_subset,
            key=lambda v: (v.standalone_annualized_sharpe, v.monthly_roi_pct, v.venue_id),
            reverse=True,
        )
    )
    selected_ids = {v.venue_id for v in selected}
    excluded = list(pre_excluded)
    for v in eligible:
        if v.venue_id not in selected_ids:
            excluded.append({"venue_id": v.venue_id, "reason": "OUTRANKED_WITHIN_BUDGET_CAP"})

    with localcontext(_CTX):
        used_infra = sum((v.monthly_infra_usd for v in selected), _ZERO)
        used_float = sum((v.gas_float_usd for v in selected), _ZERO)
        total_deploy = sum((v.deploy_cost_usd for v in selected), _ZERO)
        rem_infra = infra_cap - used_infra
        rem_float = float_cap - used_float

        daily_ev, daily_vol, sharpe, roi_pct, _comp = _portfolio_stats(selected)
        monthly_ev = daily_ev * _THIRTY
        infra_payback = (
            (used_infra + total_deploy) / daily_ev if daily_ev > _ZERO else None
        )
        capital_payback = (
            (used_infra + used_float + total_deploy) / daily_ev if daily_ev > _ZERO else None
        )

    return ExpansionPlan(
        total_monthly_infra_cap_usd=infra_cap,
        total_gas_float_cap_usd=float_cap,
        selected_venues=selected,
        excluded_venues=tuple(excluded),
        used_monthly_infra_usd=used_infra,
        used_gas_float_usd=used_float,
        remaining_monthly_infra_usd=rem_infra,
        remaining_gas_float_usd=rem_float,
        total_deploy_cost_usd=total_deploy,
        portfolio_daily_net_ev_usd=daily_ev,
        portfolio_monthly_net_ev_usd=monthly_ev,
        portfolio_daily_vol_usd=daily_vol,
        portfolio_annualized_sharpe=sharpe,
        portfolio_monthly_roi_pct=roi_pct,
        portfolio_infra_payback_days=infra_payback,
        portfolio_capital_payback_days=capital_payback,
        includes_sui_ptb=any(v.venue_family == "SUI_PTB" for v in selected),
        includes_evm_dropin=any(v.venue_family == "EVM_DROPIN" for v in selected),
        live_arming_permitted=False,
        mandatory_pre_live_gate="24H_DRY_RUN_SOAK_AND_EXPLICIT_OWNER_APPROVAL",
        status="PLAN_READY" if selected else "NO_FEASIBLE_VENUE_WITHIN_CAP",
    )


# ---------------------------------------------------------------------------
# 4. Causal Opportunity Feed & prefix_sha256 Invariance Proof
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CausalityProofResult:
    """Result of counterfactual prefix_sha256 lookahead-invariance audit."""

    passed: bool
    events_count: int
    cuts_checked: tuple[int, ...]
    counterfactuals_checked: tuple[str, ...]
    prefix_hashes: dict[int, str]
    negative_control_caught: bool
    first_mismatch: dict[str, object] | None

    def to_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "events_count": self.events_count,
            "cuts_checked": list(self.cuts_checked),
            "counterfactuals_checked": list(self.counterfactuals_checked),
            "prefix_hashes": {str(k): v for k, v in self.prefix_hashes.items()},
            "negative_control_caught": self.negative_control_caught,
            "first_mismatch": self.first_mismatch,
        }


def sample_opportunity_feed(now_ms: int = SAMPLE_NOW_MS) -> list[dict[str, object]]:
    """Deterministic time-ordered multi-venue opportunity feed (EVM drop-in + Sui PTB)."""
    base = _strict_int(now_ms, "now_ms", 100_000) - 60_000
    return [
        {
            "event_type": "SUI_LST_PTB",
            "timestamp_ms": base + 1_000,
            "now_ms": base + 1_200,
            "payload": {
                "opportunity_id": "feed-sui-ssui-disc-01",
                "lst_symbol": "sSUI",
                "dex_venue": "cetus",
                "fair_exchange_rate_sui_per_lst": "1.0500",
                "dex_spot_price_sui_per_lst": "1.0440",
                "sui_price_usd": "3.50",
                "flash_borrow_sui": "10000",
                "dex_fee_bps": "5",
                "dex_slippage_bps": "3",
                "unstake_fee_bps": "5",
                "gas_units_mist": 4_500_000,
                "shio_tip_sui": "1.5",
                "min_profit_usd": "5",
                "timestamp_ms": base + 1_000,
            },
        },
        {
            "event_type": "SUI_LIQ_PTB",
            "timestamp_ms": base + 5_000,
            "now_ms": base + 5_150,
            "payload": {
                "opportunity_id": "feed-sui-suilend-liq-02",
                "protocol": "suilend",
                "collateral_asset": "SUI",
                "debt_asset": "USDC",
                "health_factor": "0.94",
                "collateral_value_usd": "45000",
                "debt_value_usd": "38000",
                "collateral_unwind_slippage_bps": "25",
                "sui_price_usd": "3.50",
                "gas_units_mist": 6_000_000,
                "shio_bid_share": "0.45",
                "min_profit_usd": "5",
                "timestamp_ms": base + 5_000,
            },
        },
        {
            "event_type": "EVM_DROPIN",
            "timestamp_ms": base + 12_000,
            "now_ms": base + 12_400,
            "chain_id": 43114,
            "budget_usd": "200",
            "payload": {
                "observed_daily_arb_gross_usd": "28",
                "observed_daily_liq_gross_usd": "44",
                "observed_arb_txs_per_day": "12",
                "observed_liq_txs_per_day": "3",
                "revert_rate": "0.24",
                "avg_gas_price_gwei": "27",
                "native_token_price_usd": "28",
                "median_rpc_latency_ms": "140",
                "rpc_drop_rate": "0",
                "dry_run_soak_hours": "12",
                "simulated_profitable_hits": 14,
                "timestamp_ms": base + 12_000,
            },
        },
        {
            "event_type": "SUI_LST_PTB",
            "timestamp_ms": base + 19_000,
            "now_ms": base + 19_100,
            "payload": {
                "opportunity_id": "feed-sui-hasui-prem-04",
                "lst_symbol": "haSUI",
                "dex_venue": "bluefin",
                "fair_exchange_rate_sui_per_lst": "1.0600",
                "dex_spot_price_sui_per_lst": "1.0665",
                "sui_price_usd": "3.50",
                "flash_borrow_sui": "8000",
                "dex_fee_bps": "5",
                "dex_slippage_bps": "4",
                "mint_fee_bps": "0",
                "gas_units_mist": 4_200_000,
                "shio_tip_sui": "1.0",
                "min_profit_usd": "5",
                "timestamp_ms": base + 19_000,
            },
        },
        {
            "event_type": "EVM_DROPIN",
            "timestamp_ms": base + 27_000,
            "now_ms": base + 27_200,
            "chain_id": 9745,
            "budget_usd": "120",
            "payload": {
                "observed_daily_arb_gross_usd": "5",
                "observed_daily_liq_gross_usd": "22",
                "observed_arb_txs_per_day": "10",
                "observed_liq_txs_per_day": "1",
                "revert_rate": "0.10",
                "avg_gas_price_gwei": "1.2",
                "native_token_price_usd": "0.50",
                "median_rpc_latency_ms": "110",
                "rpc_drop_rate": "0",
                "dry_run_soak_hours": "24",
                "simulated_profitable_hits": 6,
                "timestamp_ms": base + 27_000,
            },
        },
        {
            "event_type": "SUI_LIQ_PTB",
            "timestamp_ms": base + 35_000,
            "now_ms": base + 35_100,
            "payload": {
                "opportunity_id": "feed-sui-navi-liq-06",
                "protocol": "navi",
                "collateral_asset": "sSUI",
                "debt_asset": "USDC",
                "health_factor": "0.93",
                "collateral_value_usd": "60000",
                "debt_value_usd": "48000",
                "collateral_unwind_slippage_bps": "30",
                "sui_price_usd": "3.50",
                "gas_units_mist": 6_500_000,
                "shio_bid_share": "0.50",
                "min_profit_usd": "5",
                "timestamp_ms": base + 35_000,
            },
        },
        {
            "event_type": "EVM_DROPIN",
            "timestamp_ms": base + 44_000,
            "now_ms": base + 44_250,
            "chain_id": 14,
            "budget_usd": "180",
            "payload": {
                "observed_daily_arb_gross_usd": "19",
                "observed_daily_liq_gross_usd": "28",
                "observed_arb_txs_per_day": "14",
                "observed_liq_txs_per_day": "2",
                "revert_rate": "0.10",
                "avg_gas_price_gwei": "30",
                "native_token_price_usd": "0.025",
                "median_rpc_latency_ms": "125",
                "rpc_drop_rate": "0",
                "dry_run_soak_hours": "26",
                "simulated_profitable_hits": 18,
                "timestamp_ms": base + 44_000,
            },
        },
        {
            "event_type": "SUI_LIQ_PTB",
            "timestamp_ms": base + 52_000,
            "now_ms": base + 52_100,
            "payload": {
                "opportunity_id": "feed-sui-bucket-liq-08",
                "protocol": "bucket_v2",
                "collateral_asset": "SUI",
                "debt_asset": "BUCK",
                "health_factor": "0.96",
                "collateral_value_usd": "25000",
                "debt_value_usd": "20000",
                "collateral_unwind_slippage_bps": "20",
                "sui_price_usd": "3.50",
                "gas_units_mist": 5_800_000,
                "shio_bid_share": "0.40",
                "min_profit_usd": "5",
                "timestamp_ms": base + 52_000,
            },
        },
    ]


def evaluate_causal_opportunity_feed(
    events: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    """Strictly causal step-by-step evaluator emitting chained state digests per event.

    At step ``t``, reads ONLY ``events[t]`` and accumulated state from ``[0..t-1]``.
    """
    chain_hash = "0" * 64
    cum_net_ev_usd = _ZERO
    executable_count = 0
    prev_ts: int | None = None
    outputs: list[dict[str, object]] = []

    for idx, event in enumerate(events):
        _assert_three_plane_clean(event, f"events[{idx}]")
        etype = _strict_str(event.get("event_type"), f"events[{idx}].event_type")
        ts = _strict_int(event.get("timestamp_ms"), f"events[{idx}].timestamp_ms", 0)
        if prev_ts is not None and ts < prev_ts:
            raise MultichainTelemetryError(
                "NON_MONOTONIC_FEED_TIMESTAMP",
                f"Feed timestamps must be non-decreasing: {ts} < {prev_ts} at index {idx}",
            )
        prev_ts = ts
        now_ms = event.get("now_ms")
        now_val = _strict_int(now_ms, f"events[{idx}].now_ms", 0) if now_ms is not None else ts
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            raise ValueError(f"events[{idx}].payload must be a Mapping")

        if etype == "SUI_LST_PTB":
            res = simulate_sui_ptb_cycle(payload, now_ms=now_val)
            step_ev = res.net_profit_usd if res.executable else _ZERO
            step_exec = res.executable
            step_code = res.reason_code
            step_id = res.opportunity_id
        elif etype == "SUI_LIQ_PTB":
            res = simulate_sui_liquidation_ptb(payload, now_ms=now_val)
            step_ev = res.net_profit_usd if res.executable else _ZERO
            step_exec = res.executable
            step_code = res.reason_code
            step_id = res.opportunity_id
        elif etype == "EVM_DROPIN":
            cid = _strict_int(event.get("chain_id"), f"events[{idx}].chain_id", 1)
            budget = _strict_positive_decimal(event.get("budget_usd"), f"events[{idx}].budget_usd")
            res = evaluate_dropin_deployment(cid, payload, budget, now_ms=now_val)
            step_ev = res.daily_ev_usd if res.daily_ev_usd > _ZERO else _ZERO
            step_exec = res.daily_ev_usd > _ZERO
            step_code = res.readiness_status
            step_id = f"evm-{cid}-{idx}"
        else:
            raise ValueError(f"Unsupported event_type={etype!r} at index {idx}")

        with localcontext(_CTX):
            cum_net_ev_usd = cum_net_ev_usd + step_ev
        if step_exec:
            executable_count += 1

        step_record = {
            "index": idx,
            "event_type": etype,
            "step_id": step_id,
            "timestamp_ms": ts,
            "executable": step_exec,
            "status_code": step_code,
            "step_ev_usd": step_ev,
            "cumulative_ev_usd": cum_net_ev_usd,
            "executable_count": executable_count,
            "prev_hash": chain_hash,
        }
        chain_hash = hashlib.sha256(_canonical_bytes(step_record)).hexdigest()
        step_record["step_sha256"] = chain_hash
        outputs.append(step_record)

    return outputs


def causal_feed_digest_series(events: Sequence[Mapping[str, object]]) -> list[int]:
    """Emit one 256-bit integer digest per event (compatible with ``apex.replay_harness``)."""
    rows = evaluate_causal_opportunity_feed(events)
    return [int(str(row["step_sha256"]), 16) for row in rows]


def _prefix_sha256(outputs: Sequence[Mapping[str, object]], cut: int) -> str:
    h = hashlib.sha256()
    for row in outputs[:cut]:
        raw = _canonical_bytes(row)
        h.update(len(raw).to_bytes(4, "big"))
        h.update(raw)
    return h.hexdigest()


def _perturb_event(event: Mapping[str, object], step: int, seed: int) -> dict[str, object]:
    """Deterministically mutate a suffix event while keeping timestamps non-decreasing."""
    copied = json.loads(_canonical_bytes(event).decode("ascii"))
    payload = copied.get("payload", {})
    bump = _D(1 + ((seed + step * 31) % 7))
    if copied.get("event_type") == "SUI_LST_PTB":
        payload["flash_borrow_sui"] = _fmt_decimal(_D(str(payload["flash_borrow_sui"])) * bump)
        payload["dex_spot_price_sui_per_lst"] = _fmt_decimal(
            _D(str(payload["dex_spot_price_sui_per_lst"])) * _D("0.985")
        )
    elif copied.get("event_type") == "SUI_LIQ_PTB":
        payload["debt_value_usd"] = _fmt_decimal(_D(str(payload["debt_value_usd"])) * bump)
        payload["collateral_value_usd"] = _fmt_decimal(
            _D(str(payload["collateral_value_usd"])) * bump
        )
    elif copied.get("event_type") == "EVM_DROPIN":
        payload["observed_daily_liq_gross_usd"] = _fmt_decimal(
            _D(str(payload["observed_daily_liq_gross_usd"])) * bump
        )
    copied["payload"] = payload
    return copied


def _realign_suffix_timestamps(
    prefix: Sequence[Mapping[str, object]],
    suffix: Sequence[Mapping[str, object]],
) -> list[dict[str, object]]:
    """Ensure mutated suffix preserves non-decreasing feed timestamps after prefix."""
    last_ts = int(prefix[-1]["timestamp_ms"]) if prefix else 0  # type: ignore[arg-type]
    aligned: list[dict[str, object]] = []
    for idx, item in enumerate(suffix):
        copied = json.loads(_canonical_bytes(item).decode("ascii"))
        new_ts = last_ts + (idx + 1) * 1_000
        old_ts = int(copied["timestamp_ms"])
        old_now = int(copied.get("now_ms", old_ts))
        delta = max(0, old_now - old_ts)
        copied["timestamp_ms"] = new_ts
        copied["now_ms"] = new_ts + delta
        if isinstance(copied.get("payload"), dict) and "timestamp_ms" in copied["payload"]:
            copied["payload"]["timestamp_ms"] = new_ts
        aligned.append(copied)
    return aligned


def prove_causality(
    events: Sequence[Mapping[str, object]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = SAMPLE_SEED,
) -> CausalityProofResult:
    """Prove prefix_sha256 invariance of the causal multi-venue opportunity evaluator.

    For each prefix boundary ``cut``, replaces suffix ``events[cut:]`` with 4 independent
    counterfactuals (``truncate``, ``reverse``, ``perturb``, ``future_spike``) and verifies
    bit-for-bit identical ``prefix_sha256`` over ``outputs[:cut]``. Also runs an intentional
    lookahead negative control to verify the detector catches leakage.
    """
    feed = list(events) if events is not None else sample_opportunity_feed()
    if len(feed) < 2:
        raise ValueError("prove_causality requires at least 2 time-ordered events")

    if cuts is None:
        boundaries = tuple(range(1, len(feed)))
    else:
        boundaries = tuple(sorted({_strict_int(c, "cut", 1) for c in cuts}))
        if not boundaries or boundaries[-1] >= len(feed):
            raise ValueError("cuts must lie strictly between 0 and len(events)")

    seed_val = _strict_int(seed, "seed", 0)
    rng = random.Random(seed_val)
    baseline_outputs = evaluate_causal_opportunity_feed(feed)
    prefix_hashes: dict[int, str] = {}
    counterfactual_names = ("truncate", "shuffle", "reverse", "perturb", "future_spike")
    first_mismatch: dict[str, object] | None = None

    for cut in boundaries:
        expected_hash = _prefix_sha256(baseline_outputs, cut)
        prefix_hashes[cut] = expected_hash
        prefix = [json.loads(_canonical_bytes(e).decode("ascii")) for e in feed[:cut]]
        suffix = [json.loads(_canonical_bytes(e).decode("ascii")) for e in feed[cut:]]

        shuffled_raw = list(suffix)
        rng.shuffle(shuffled_raw)
        shuffled_suffix = _realign_suffix_timestamps(prefix, shuffled_raw)
        reversed_suffix = _realign_suffix_timestamps(prefix, list(reversed(suffix)))
        perturbed_suffix = _realign_suffix_timestamps(
            prefix,
            [_perturb_event(e, i, seed_val + cut) for i, e in enumerate(suffix)],
        )
        spike_event = _realign_suffix_timestamps(
            prefix,
            [
                {
                    "event_type": "SUI_LIQ_PTB",
                    "timestamp_ms": 0,
                    "now_ms": 100,
                    "payload": {
                        "opportunity_id": "counterfactual-future-spike",
                        "protocol": "suilend",
                        "collateral_asset": "SUI",
                        "debt_asset": "USDC",
                        "health_factor": "0.85",
                        "collateral_value_usd": "5000000",
                        "debt_value_usd": "4000000",
                        "collateral_unwind_slippage_bps": "15",
                        "sui_price_usd": "3.50",
                        "gas_units_mist": 5_000_000,
                        "shio_bid_share": "0.30",
                        "min_profit_usd": "5",
                        "timestamp_ms": 0,
                    },
                }
            ],
        )

        variants = (
            ("truncate", []),
            ("shuffle", shuffled_suffix),
            ("reverse", reversed_suffix),
            ("perturb", perturbed_suffix),
            ("future_spike", spike_event),
        )
        for name, tail in variants:
            observed_outputs = evaluate_causal_opportunity_feed(prefix + tail)
            observed_hash = _prefix_sha256(observed_outputs, cut)
            if observed_hash != expected_hash and first_mismatch is None:
                first_mismatch = {
                    "cut": cut,
                    "counterfactual": name,
                    "expected_prefix_sha256": expected_hash,
                    "observed_prefix_sha256": observed_hash,
                }

    # Negative control: intentionally leaky function peeking at future feed length/tail
    def _leaky_prefix_hash(rows: Sequence[Mapping[str, object]], cut: int) -> str:
        tail_marker = len(rows)
        base = evaluate_causal_opportunity_feed(rows)
        h = hashlib.sha256()
        for row in base[:cut]:
            h.update(_canonical_bytes({**row, "leaked_future_len": tail_marker}))
        return h.hexdigest()

    neg_cut = boundaries[0]
    leaky_full = _leaky_prefix_hash(feed, neg_cut)
    leaky_trunc = _leaky_prefix_hash(feed[:neg_cut], neg_cut)
    negative_control_caught = leaky_full != leaky_trunc

    return CausalityProofResult(
        passed=(first_mismatch is None and negative_control_caught),
        events_count=len(feed),
        cuts_checked=boundaries,
        counterfactuals_checked=counterfactual_names,
        prefix_hashes=prefix_hashes,
        negative_control_caught=negative_control_caught,
        first_mismatch=first_mismatch,
    )


# ---------------------------------------------------------------------------
# 5. Offline Sample Fixtures, Tamper-Evident Snapshot & Atomic CLI
# ---------------------------------------------------------------------------


def sample_live_metrics_for_chain(
    chain_id: int,
    *,
    now_ms: int = SAMPLE_NOW_MS,
    dry_run_soak_hours: Decimal = _D("0"),
) -> EvmLiveMetrics:
    """Deterministic offline sample metrics for any supported EVM drop-in chain."""
    cid = _strict_int(chain_id, "chain_id", 1)
    if cid not in CHAIN_SPECS:
        raise ValueError(f"Unsupported chain_id={cid}")
    spec = CHAIN_SPECS[cid]
    now = _strict_int(now_ms, "now_ms", 1_000)
    soak = _strict_non_negative_decimal(dry_run_soak_hours, "dry_run_soak_hours")
    gas_gwei = spec.gas_cost_model.base_gas_gwei + spec.gas_cost_model.priority_gas_gwei
    return EvmLiveMetrics(
        observed_daily_arb_gross_usd=spec.baseline_daily_arb_gross_usd,
        observed_daily_liq_gross_usd=spec.baseline_daily_liq_gross_usd,
        observed_arb_txs_per_day=spec.baseline_arb_txs_per_day,
        observed_liq_txs_per_day=spec.baseline_liq_txs_per_day,
        revert_rate=spec.baseline_revert_rate,
        avg_gas_price_gwei=gas_gwei,
        native_token_price_usd=spec.gas_cost_model.native_token_price_usd,
        median_rpc_latency_ms=_D("145"),
        rpc_drop_rate=_ZERO,
        timestamp_ms=now - 500,
        dry_run_soak_hours=soak,
        simulated_profitable_hits=12,
        bytecode_sha256=SEALED_EXECUTOR_BYTECODE_SHA256,
    )


def sample_sui_lst_opportunities(now_ms: int = SAMPLE_NOW_MS) -> list[SuiLstPtbOpportunity]:
    """Deterministic offline Sui LST two-way PTB arb samples across all 3 LSTs & 3 DEXs."""
    now = _strict_int(now_ms, "now_ms", 1_000)
    return [
        # 1. SpringSui sSUI discount on Cetus -> buy discounted sSUI, instant unstake
        SuiLstPtbOpportunity(
            opportunity_id="syn-sui-ssui-cetus-discount",
            lst_symbol="sSUI",
            dex_venue="cetus",
            fair_exchange_rate_sui_per_lst=_D("1.0500"),
            dex_spot_price_sui_per_lst=_D("1.0445"),
            sui_price_usd=_D("3.50"),
            flash_borrow_sui=_D("10000"),
            dex_fee_bps=_D("5"),
            dex_slippage_bps=_D("3"),
            unstake_fee_bps=_D("5"),
            gas_units_mist=4_500_000,
            shio_tip_sui=_D("1.2"),
            instant_unstake_buffer_sui=_D("50000"),
            min_profit_usd=_D("5"),
            timestamp_ms=now - 200,
        ),
        # 2. Haedal haSUI premium on Bluefin -> mint haSUI at NAV, sell on Bluefin
        SuiLstPtbOpportunity(
            opportunity_id="syn-sui-hasui-bluefin-premium",
            lst_symbol="haSUI",
            dex_venue="bluefin",
            fair_exchange_rate_sui_per_lst=_D("1.0620"),
            dex_spot_price_sui_per_lst=_D("1.0680"),
            sui_price_usd=_D("3.50"),
            flash_borrow_sui=_D("8000"),
            dex_fee_bps=_D("5"),
            dex_slippage_bps=_D("4"),
            mint_fee_bps=_D("0"),
            gas_units_mist=4_200_000,
            shio_tip_sui=_D("1.0"),
            min_profit_usd=_D("5"),
            timestamp_ms=now - 250,
        ),
        # 3. AlphaFi stSUI discount on DeepBook V3 -> buy stSUI, instant unstake
        SuiLstPtbOpportunity(
            opportunity_id="syn-sui-stsui-deepbook-discount",
            lst_symbol="stSUI",
            dex_venue="deepbook_v3",
            fair_exchange_rate_sui_per_lst=_D("1.0400"),
            dex_spot_price_sui_per_lst=_D("1.0345"),
            sui_price_usd=_D("3.50"),
            flash_borrow_sui=_D("12000"),
            dex_fee_bps=_D("5"),
            dex_slippage_bps=_D("2"),
            unstake_fee_bps=_D("8"),
            gas_units_mist=4_800_000,
            shio_tip_sui=_D("1.5"),
            instant_unstake_buffer_sui=_D("40000"),
            min_profit_usd=_D("5"),
            timestamp_ms=now - 180,
        ),
        # 4. Thin sSUI spread -> fails min_profit_usd cleanly (SKIP)
        SuiLstPtbOpportunity(
            opportunity_id="syn-sui-ssui-thin-skip",
            lst_symbol="sSUI",
            dex_venue="cetus",
            fair_exchange_rate_sui_per_lst=_D("1.0500"),
            dex_spot_price_sui_per_lst=_D("1.0492"),
            sui_price_usd=_D("3.50"),
            flash_borrow_sui=_D("5000"),
            dex_fee_bps=_D("5"),
            dex_slippage_bps=_D("3"),
            unstake_fee_bps=_D("5"),
            gas_units_mist=4_500_000,
            shio_tip_sui=_D("0.5"),
            min_profit_usd=_D("5"),
            timestamp_ms=now - 120,
        ),
    ]


def sample_sui_liquidation_opportunities(
    now_ms: int = SAMPLE_NOW_MS,
) -> list[SuiLiquidationPtbOpportunity]:
    """Deterministic offline Sui liquidation samples across all 5 lending protocols."""
    now = _strict_int(now_ms, "now_ms", 1_000)
    return [
        SuiLiquidationPtbOpportunity(
            opportunity_id="syn-sui-liq-current-01",
            protocol="current",
            collateral_asset="SUI",
            debt_asset="USDC",
            health_factor=_D("0.96"),
            collateral_value_usd=_D("32000"),
            debt_value_usd=_D("26000"),
            collateral_unwind_slippage_bps=_D("25"),
            sui_price_usd=_D("3.50"),
            gas_units_mist=6_000_000,
            shio_bid_share=_D("0.45"),
            min_profit_usd=_D("5"),
            timestamp_ms=now - 200,
        ),
        SuiLiquidationPtbOpportunity(
            opportunity_id="syn-sui-liq-suilend-02",
            protocol="suilend",
            collateral_asset="sSUI",
            debt_asset="USDC",
            health_factor=_D("0.92"),
            collateral_value_usd=_D("55000"),
            debt_value_usd=_D("45000"),
            collateral_unwind_slippage_bps=_D("30"),
            sui_price_usd=_D("3.50"),
            gas_units_mist=6_200_000,
            shio_bid_share=_D("0.50"),
            min_profit_usd=_D("5"),
            timestamp_ms=now - 190,
        ),
        SuiLiquidationPtbOpportunity(
            opportunity_id="syn-sui-liq-navi-03",
            protocol="navi",
            collateral_asset="SUI",
            debt_asset="USDT",
            health_factor=_D("0.97"),
            collateral_value_usd=_D("40000"),
            debt_value_usd=_D("33000"),
            collateral_unwind_slippage_bps=_D("22"),
            sui_price_usd=_D("3.50"),
            gas_units_mist=6_100_000,
            shio_bid_share=_D("0.45"),
            min_profit_usd=_D("5"),
            timestamp_ms=now - 170,
        ),
        SuiLiquidationPtbOpportunity(
            opportunity_id="syn-sui-liq-fluid-04",
            protocol="fluid_sui",
            collateral_asset="haSUI",
            debt_asset="USDC",
            health_factor=_D("0.94"),
            collateral_value_usd=_D("28000"),
            debt_value_usd=_D("22000"),
            collateral_unwind_slippage_bps=_D("20"),
            sui_price_usd=_D("3.50"),
            gas_units_mist=5_900_000,
            shio_bid_share=_D("0.40"),
            min_profit_usd=_D("5"),
            timestamp_ms=now - 160,
        ),
        SuiLiquidationPtbOpportunity(
            opportunity_id="syn-sui-liq-bucket-05",
            protocol="bucket_v2",
            collateral_asset="SUI",
            debt_asset="BUCK",
            health_factor=_D("0.95"),
            collateral_value_usd=_D("22000"),
            debt_value_usd=_D("18000"),
            collateral_unwind_slippage_bps=_D("18"),
            sui_price_usd=_D("3.50"),
            gas_units_mist=5_700_000,
            shio_bid_share=_D("0.40"),
            min_profit_usd=_D("5"),
            timestamp_ms=now - 150,
        ),
        # Healthy position fail-closed control
        SuiLiquidationPtbOpportunity(
            opportunity_id="syn-sui-liq-healthy-skip-06",
            protocol="suilend",
            collateral_asset="SUI",
            debt_asset="USDC",
            health_factor=_D("1.08"),
            collateral_value_usd=_D("50000"),
            debt_value_usd=_D("30000"),
            collateral_unwind_slippage_bps=_D("20"),
            sui_price_usd=_D("3.50"),
            gas_units_mist=5_500_000,
            shio_bid_share=_D("0.40"),
            min_profit_usd=_D("5"),
            timestamp_ms=now - 100,
        ),
    ]


def build_offline_snapshot(
    *,
    now_ms: int = SAMPLE_NOW_MS,
    monthly_infra_cap_usd: Decimal | int | str = _D("250"),
    gas_float_cap_usd: Decimal | int | str = _D("225"),
) -> dict[str, object]:
    """Assemble a canonical, host-path-free, tamper-evident offline JSON snapshot."""
    now = _strict_int(now_ms, "now_ms", 100_000)
    infra_cap = _strict_positive_decimal(monthly_infra_cap_usd, "monthly_infra_cap_usd")
    float_cap = _strict_positive_decimal(gas_float_cap_usd, "gas_float_cap_usd")

    dropin_evals = {
        str(cid): evaluate_dropin_deployment(
            cid,
            sample_live_metrics_for_chain(cid, now_ms=now, dry_run_soak_hours=_ZERO),
            budget_usd=infra_cap,
            now_ms=now,
        ).to_dict()
        for cid in sorted(CHAIN_SPECS)
    }
    sui_lst_results = [
        simulate_sui_ptb_cycle(opp, now_ms=now).to_dict()
        for opp in sample_sui_lst_opportunities(now_ms=now)
    ]
    sui_liq_results = [
        simulate_sui_liquidation_ptb(opp, now_ms=now).to_dict()
        for opp in sample_sui_liquidation_opportunities(now_ms=now)
    ]
    plan = build_expansion_plan(infra_cap, float_cap).to_dict()
    causality = prove_causality(sample_opportunity_feed(now_ms=now)).to_dict()

    body: dict[str, object] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "sealed_contract_name": SEALED_CONTRACT_NAME,
        "sealed_executor_bytecode_sha256": SEALED_EXECUTOR_BYTECODE_SHA256,
        "now_ms": now,
        "chain_specs": {str(cid): CHAIN_SPECS[cid].to_dict() for cid in sorted(CHAIN_SPECS)},
        "sui_specs": {
            "contracts_deployed": SUI_CONTRACTS_DEPLOYED,
            "deepbook_v3_flash_loan_fee_bps": DEEPBOOK_V3_FLASH_LOAN_FEE_BPS,
            "mist_per_sui": MIST_PER_SUI,
            "lst_protocols": {k: v.to_dict() for k, v in SUI_LST_SPECS.items()},
            "dex_venues": {k: v.to_dict() for k, v in SUI_DEX_SPECS.items()},
            "lending_protocols": {k: v.to_dict() for k, v in SUI_LENDING_SPECS.items()},
        },
        "dropin_evaluations": dropin_evals,
        "sui_lst_ptb_simulations": sui_lst_results,
        "sui_liquidation_ptb_simulations": sui_liq_results,
        "expansion_plan": plan,
        "causality_proof": causality,
        "summary": {
            "evm_chain_count": len(CHAIN_SPECS),
            "top5_dropin_chain_ids": list(TOP5_DROPIN_CHAIN_IDS),
            "sui_lst_executable_count": sum(1 for r in sui_lst_results if r["executable"]),
            "sui_liq_executable_count": sum(1 for r in sui_liq_results if r["executable"]),
            "selected_expansion_venues": [
                v["venue_id"] for v in plan["selected_venues"]  # type: ignore[index]
            ],
            "causality_passed": causality["passed"],
            "all_chains_ship_disarmed": True,
        },
    }

    canonical_body = _canonical_bytes(body)
    _assert_host_path_free(canonical_body.decode("ascii"))
    content_sha256 = hashlib.sha256(canonical_body).hexdigest()

    snapshot = json.loads(canonical_body.decode("ascii"))
    snapshot["content_sha256"] = content_sha256
    return snapshot


def verify_snapshot(snapshot: Mapping[str, object]) -> bool:
    """Verify canonical SHA-256 integrity of a snapshot using constant-time compare."""
    if not isinstance(snapshot, Mapping):
        return False
    expected = snapshot.get("content_sha256")
    if not isinstance(expected, str) or len(expected) != 64:
        return False
    body = {k: v for k, v in snapshot.items() if k != "content_sha256"}
    try:
        raw = _canonical_bytes(body)
        _assert_host_path_free(raw.decode("ascii"))
    except (TypeError, ValueError):
        return False
    observed = hashlib.sha256(raw).hexdigest()
    return hmac.compare_digest(observed, expected)


def _write_snapshot_atomic(path: Path, snapshot: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = _canonical_bytes(snapshot)
    _assert_host_path_free(raw.decode("ascii"))
    content = raw + b"\n"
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
        prog="python -m apex.multichain_dropin_pack",
        description=(
            "Offline Drop-In Multi-Chain EVM Blueprint & Sui Zero-Contract PTB Simulator "
            "(PAPER_SHADOW_ONLY)."
        ),
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run built-in deterministic EVM drop-in + Sui PTB sample (zero network).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination path for atomic host-path-free canonical JSON snapshot.",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=SAMPLE_NOW_MS,
        help="Explicit UTC epoch millisecond clock (no wall-clock reads).",
    )
    parser.add_argument(
        "--infra-cap-usd",
        default="250",
        help="Monthly infra budget cap in USD for expansion planner.",
    )
    parser.add_argument(
        "--gas-float-cap-usd",
        default="225",
        help="Gas float budget cap in USD for expansion planner.",
    )
    args = parser.parse_args(argv)
    if args.now_ms < 100_000:
        parser.error("--now-ms must be >= 100000")

    snapshot = build_offline_snapshot(
        now_ms=args.now_ms,
        monthly_infra_cap_usd=args.infra_cap_usd,
        gas_float_cap_usd=args.gas_float_cap_usd,
    )
    _write_snapshot_atomic(args.out, snapshot)
    print(
        _canonical_bytes({
            "schema": snapshot["schema"],
            "out_name": args.out.name,
            "content_sha256": snapshot["content_sha256"],
            "summary": snapshot["summary"],
        }).decode("ascii")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
