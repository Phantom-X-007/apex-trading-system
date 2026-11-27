"""Offline Sui Zero-Contract PTB Flash-Loan Arbitrage & Liquidation Engine (Wave 15-A).

Pure Lane A research and shadow-execution planner (``PAPER_SHADOW_ONLY = True``,
``LIVE_ORDER_CAPABLE = False``, ``CONTRACTS_DEPLOYED_REQUIRED = 0``).

ZERO Move contracts are deployed or audited. Sui Programmable Transaction Blocks
(PTBs) natively compose up to 1,024 Move calls atomically inside a single transaction,
enforcing Sui's Move **Hot-Potato (`FlashLoan`) Receipt** invariant (a struct with no
``drop``/``store``/``copy``/``key`` abilities that MUST be repaid and destroyed inside
the exact same PTB or the Move VM aborts atomically with zero principal loss).

Engine Architecture
-------------------
1. **Declarative Sui PTB Move-Call Graph Builder (`build_sui_ptb_plan`):**
   - Emits explicit, ordered zero-contract PTB command graphs
     ``[flash_borrow -> swap/unstake/liquidate -> split_repay -> flash_repay -> shio_bid -> cold_treasury_sweep]``.
   - Mechanically enforces the Move Hot-Potato receipt invariant
     (``verify_hot_potato_invariant``) and the protocol ``<= 1,024`` PTB command cap.
   - Prefers **DeepBook V3 (`0%` flash-loan fee)** first and falls back automatically
     to **Scallop** / **NAVI** when DeepBook pool liquidity is insufficient.
2. **Exact MIST Gas & Storage-Rebate Accounting (`compute_sui_gas_cost`):**
   - Exact 60-digit ``decimal.Decimal`` math with ``1 MIST = 10^-9 SUI``, computing
     ``computation_units * (reference_gas_price + priority_gas_price) + storage_cost - applied_rebate``.
3. **Two-Way Instant-Unstake LST PTB Arbitrage (`plan_sui_lst_instant_arb`):**
   - Covers **SpringSui (`sSUI`, $46M)**, **Haedal (`haSUI`, $24M)**, and
     **AlphaFi (`stSUI`, 0.01% instant-unstake fee)** across **Cetus CLMM**,
     **DeepBook V3**, **Bluefin Spot**, and **Turbos**.
   - Discount leg: ``0% DeepBook flash SUI -> buy discounted LST -> instant unstake -> repay -> keep net SUI``.
   - Premium leg: ``0% DeepBook flash SUI -> mint/stake LST at NAV -> sell premium LST -> repay -> keep net SUI``.
   - Closed-form concave optimal size solver deducting DEX fee, quadratic price impact,
     instant-unstake/mint fee, flash fee, MIST gas, and Shio tip.
4. **5-Protocol Sui Lending & CDP Liquidation Planner (`plan_sui_liquidation_ptb`)
   & Bucket V2 USDB PSM/Redemption Arb (`plan_bucket_v2_usdb_arb`):**
   - **Current ($64.2M borr)**: 50%/100% close factor, 5% bonus, treasury split.
   - **Suilend ($59.7M borr)**: 20% close factor (100% deep/dust), 5% bonus.
   - **NAVI ($45.6M borr)**: 35% close factor, explicit protocol treasury bonus split.
   - **Fluid Sui ($10.0M borr)**: tick-based batch liquidation amortizing gas across
     multiple underwater ticks in one PTB.
   - **Bucket V2 ($24.5M CDP)**: Stability Pool trigger liquidation, direct CDP
     liquidation, AND two-way **USDB PSM / Redemption parity arbitrage**.
   - **Multi-Hop Collateral Unwind Router (`route_collateral_unwind`)**: optimal 1-to-3
     hop routing across Cetus, DeepBook V3, Bluefin, Turbos, and Aftermath.
   - **Shio SIP-19 Soft-Bundle Auction vs Shared-Object PGA Optimizer (`optimize_shio_vs_pga_bid`)**:
     exact closed-form Tullock-contest bid optimization modeling Shio's $0 losing-bid
     asymmetry vs shared-object PGA revert-gas burn.
5. **Full Suite Evaluator, Causality Proof & Atomic Host-Path-Free CLI:**
   - ``evaluate_sui_ptb_suite(snapshot, now_ms)`` guarantees exact additive PnL
     conservation (``gross - fees - gas - shio_bid == net``), tamper-evident
     ``plan_sha256`` verified in constant time by ``verify_sui_ptb_report``, and
     5-counterfactual ``prefix_sha256`` causality proof via ``prove_causality()``.

Zero-Trust & Purity Guarantees
------------------------------
- ZERO imports from ``apex.live`` or wallet/signing/network libraries.
- ZERO network calls, ZERO wall-clock reads (explicit ``now_ms`` required), ZERO
  private keys, ZERO transaction signing or broadcasting.
- Exact 60-digit ``decimal.Decimal`` arithmetic inside an isolated trapping context.
- Fail closed on NaN, sNaN, Inf, bool, stale/future timestamps, negative values,
  three-plane isolation violations, hot-potato violations, or >1,024 PTB commands.

Usage
-----
    python -m apex.sui_ptb_zero_contract_engine --offline-sample --out state/sui_ptb_engine.json
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import random
import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from numbers import Integral
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import urlsplit

# ---------------------------------------------------------------------------
# Module-level Lane A safety & protocol boundary constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
CONTRACTS_DEPLOYED_REQUIRED = 0
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED = True
SCHEMA = "apex.sui_ptb_zero_contract_engine.v1"

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_BPS = _D("10000")
_QUANTUM = _D("1e-18")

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

# Sui protocol constants
MIST_PER_SUI = _D("1000000000")
SUI_PTB_MAX_COMMANDS = 1024
SUI_MAX_GAS_BUDGET_MIST = 50_000_000_000  # 50 SUI protocol gas budget cap
SUI_DEFAULT_REF_GAS_PRICE_MIST = 750
SUI_STORAGE_REBATE_RATIO = _D("0.99")
MAX_UNWIND_HOPS = 3

DEFAULT_MAX_AGE_MS = 5_000
SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z
_MAX_EPOCH_MS = 253_402_300_799_999

# Actions & directions
ACTION_EXECUTE_PTB = "EXECUTE_PTB"
ACTION_SKIP = "SKIP"

DIR_DISCOUNT_BUY_INSTANT_UNSTAKE = "DISCOUNT_BUY_INSTANT_UNSTAKE"
DIR_PREMIUM_MINT_SELL = "PREMIUM_MINT_SELL"
DIR_NO_ARB_PARITY = "NO_ARB_PARITY"

CHANNEL_SHIO_SIP19 = "shio_sip19_soft_bundle"
CHANNEL_SHARED_OBJECT_PGA = "shared_object_pga"

FLASH_DEEPBOOK_V3 = "deepbook_v3"
FLASH_SCALLOP = "scallop"
FLASH_NAVI = "navi"

DEEPBOOK_V3_FLASH_FEE_BPS = _D("0")
SCALLOP_FLASH_FEE_BPS = _D("9")
NAVI_FLASH_FEE_BPS = _D("6")

BUCKET_MODE_AUTO = "auto"
BUCKET_MODE_DIRECT = "direct_liquidation"
BUCKET_MODE_STABILITY_POOL = "stability_pool"

USDB_MODE_AUTO = "auto"
USDB_MODE_PSM = "psm"
USDB_MODE_REDEMPTION = "redemption"

# Sanitization & zero-trust isolation patterns (no 64-hex 0x literals)
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.:/#-]{1,128}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_URL_RE = re.compile(r"(?:https?|wss?)://[^\s'\"`<>()\[\]{}]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_API_TOKEN_RE = re.compile(
    r"\b(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|AKIA[0-9A-Z]{16})\b"
)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|secret|password|passwd|private[_-]?key)\s*([:=])\s*([^\s&;,'\"`<>()\[\]{}]+)"
)
_HEX64_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{64}(?![0-9a-fA-F])")
_HEX40_RE = re.compile(r"(?<![0-9a-fA-F])0x([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})(?![0-9a-fA-F])")
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s'\"`<>|]+")
_UNC_PATH_RE = re.compile(r"\\\\[A-Za-z0-9._-]+\\[^\s'\"`<>|]+")
_POSIX_HOST_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.:/-])/(?:home|Users|root|var|etc|opt|srv|tmp|mnt|private)/[^\s'\"`<>|]+"
)
_TILDE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.:/-])~/[^\s'\"`<>|]+")
_TRAILING_URL_PUNCT = ".,;:!?"

_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "apikey", "apisecret", "accesstoken", "accesskey", "authorization", "authtoken",
    "bearertoken", "clientsecret", "credential", "credentials", "deployerkey",
    "hlmainnetagentkey", "hltestnetkey", "mnemonic", "operatorkey", "passphrase",
    "password", "privatekey", "refreshtoken", "secret", "secretkey", "seedphrase",
    "signingkey", "solverkey", "suiprivatekey", "suikeystore", "token", "walletkey",
    "walletprivatekey", "customerid", "customer", "customers", "customeremail",
    "customerwallet", "customerorders", "email", "emailaddress", "phone", "phonenumber",
    "fullname", "firstname", "lastname", "ssn", "taxid", "passport", "kyc", "pii",
})
_FORBIDDEN_PREFIXES: tuple[str, ...] = ("customer",)

__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "CONTRACTS_DEPLOYED_REQUIRED",
    "EXECUTION_MODE",
    "THREE_PLANE_ISOLATED",
    "SCHEMA",
    "MIST_PER_SUI",
    "SUI_PTB_MAX_COMMANDS",
    "SUI_MAX_GAS_BUDGET_MIST",
    "SUI_DEFAULT_REF_GAS_PRICE_MIST",
    "SUI_STORAGE_REBATE_RATIO",
    "MAX_UNWIND_HOPS",
    "DEFAULT_MAX_AGE_MS",
    "SAMPLE_NOW_MS",
    "ACTION_EXECUTE_PTB",
    "ACTION_SKIP",
    "DIR_DISCOUNT_BUY_INSTANT_UNSTAKE",
    "DIR_PREMIUM_MINT_SELL",
    "DIR_NO_ARB_PARITY",
    "CHANNEL_SHIO_SIP19",
    "CHANNEL_SHARED_OBJECT_PGA",
    "FLASH_DEEPBOOK_V3",
    "FLASH_SCALLOP",
    "FLASH_NAVI",
    "DEEPBOOK_V3_FLASH_FEE_BPS",
    "SCALLOP_FLASH_FEE_BPS",
    "NAVI_FLASH_FEE_BPS",
    "BUCKET_MODE_AUTO",
    "BUCKET_MODE_DIRECT",
    "BUCKET_MODE_STABILITY_POOL",
    "USDB_MODE_AUTO",
    "USDB_MODE_PSM",
    "USDB_MODE_REDEMPTION",
    "SuiPtbValidationError",
    "ThreePlaneIsolationError",
    "SuiFlashProviderSpec",
    "SuiLstProtocolSpec",
    "SuiDexVenueSpec",
    "SuiLendingProtocolSpec",
    "SUI_FLASH_PROVIDERS",
    "SUI_LST_SPECS",
    "SUI_DEX_SPECS",
    "SUI_LENDING_SPECS",
    "SuiGasSpec",
    "SuiFlashPoolQuote",
    "PtbCommandSpec",
    "SuiDexPoolEdge",
    "SuiAuctionContext",
    "SuiLstArbOpportunity",
    "FluidTickSpec",
    "SuiLiquidationOpportunity",
    "BucketUsdbArbOpportunity",
    "scrub_telemetry_str",
    "sui_storage_rebate_split",
    "compute_sui_gas_cost",
    "select_sui_flash_loan_provider",
    "verify_hot_potato_invariant",
    "build_sui_ptb_plan",
    "route_collateral_unwind",
    "optimize_shio_vs_pga_bid",
    "plan_sui_lst_instant_arb",
    "plan_sui_liquidation_ptb",
    "plan_bucket_v2_usdb_arb",
    "evaluate_sui_ptb_suite",
    "verify_sui_ptb_report",
    "causal_suite_digest_series",
    "prove_causality",
    "build_offline_sample_snapshot",
    "build_offline_sample_timeline",
    "main",
]


# ---------------------------------------------------------------------------
# Exceptions & strict validation helpers
# ---------------------------------------------------------------------------


class SuiPtbValidationError(ValueError):
    """Raised when Sui PTB telemetry, configuration, or Move-call graph fails closed."""

    def __init__(self, reason_code: str, detail: str = "") -> None:
        self.reason_code = reason_code
        self.detail = detail
        super().__init__(f"{reason_code}: {detail}" if detail else reason_code)


class ThreePlaneIsolationError(ValueError):
    """Raised when customer PII, secrets, or key fields attempt to enter APEX telemetry."""


def _strict_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise SuiPtbValidationError("INVALID_BOOL", f"{name} must be bool, got {type(value).__name__}")
    return value


def _strict_int(
    value: object,
    name: str,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise SuiPtbValidationError("INVALID_INT", f"{name} must be int, got {type(value).__name__}")
    out = int(value)
    if minimum is not None and out < minimum:
        raise SuiPtbValidationError("INT_BELOW_MIN", f"{name}={out} < {minimum}")
    if maximum is not None and out > maximum:
        raise SuiPtbValidationError("INT_ABOVE_MAX", f"{name}={out} > {maximum}")
    return out


def _strict_decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise SuiPtbValidationError("INVALID_DECIMAL", f"{name} must be finite numeric, got {value!r}")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, Integral):
        d = _D(int(value))
    elif isinstance(value, float):
        try:
            d = _D(str(value))
        except InvalidOperation as exc:
            raise SuiPtbValidationError("INVALID_DECIMAL", f"{name} invalid float {value!r}") from exc
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise SuiPtbValidationError("INVALID_DECIMAL", f"{name} cannot be empty string")
        try:
            d = _D(text)
        except InvalidOperation as exc:
            raise SuiPtbValidationError("INVALID_DECIMAL", f"{name} invalid decimal {value!r}") from exc
    else:
        raise SuiPtbValidationError("INVALID_DECIMAL", f"{name} unsupported type {type(value).__name__}")

    if d.is_snan() or not d.is_finite():
        raise SuiPtbValidationError("NON_FINITE_DECIMAL", f"{name} must be finite, got {value!r}")
    return d


def _strict_non_negative_decimal(value: object, name: str) -> Decimal:
    d = _strict_decimal(value, name)
    if d < _ZERO:
        raise SuiPtbValidationError("NEGATIVE_VALUE", f"{name} must be >= 0, got {d}")
    return d


def _strict_positive_decimal(value: object, name: str) -> Decimal:
    d = _strict_decimal(value, name)
    if d <= _ZERO:
        raise SuiPtbValidationError("NON_POSITIVE_VALUE", f"{name} must be > 0, got {d}")
    return d


def _strict_str(value: object, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise SuiPtbValidationError("INVALID_STR", f"{name} must be str, got {type(value).__name__}")
    text = value.strip()
    if not text and not allow_empty:
        raise SuiPtbValidationError("EMPTY_STR", f"{name} must be non-empty")
    return text


def _strict_identifier(value: object, name: str) -> str:
    text = _strict_str(value, name)
    if not _IDENTIFIER_RE.match(text):
        raise SuiPtbValidationError("INVALID_IDENTIFIER", f"{name} contains disallowed characters: {text!r}")
    return text


def _normalize_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _assert_three_plane_clean(obj: object, path: str = "root") -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if not isinstance(k, str):
                continue
            norm = _normalize_key(k)
            if norm in _FORBIDDEN_KEYS or any(norm.startswith(p) for p in _FORBIDDEN_PREFIXES):
                raise ThreePlaneIsolationError(
                    f"Forbidden key/secret/customer field at {path}.{k!r}"
                )
            _assert_three_plane_clean(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _assert_three_plane_clean(item, f"{path}[{idx}]")


def scrub_telemetry_str(text: str) -> str:
    """Scrub host paths, URLs, credentials, and raw 0x addresses from telemetry strings."""
    if not isinstance(text, str):
        raise SuiPtbValidationError("INVALID_STR", f"scrub_telemetry_str expects str, got {type(text).__name__}")
    out = _PEM_RE.sub("[REDACTED_PEM]", text)

    def _scrub_url(m: re.Match[str]) -> str:
        raw = m.group(0)
        trimmed = raw.rstrip(_TRAILING_URL_PUNCT)
        suffix = raw[len(trimmed):]
        parsed = urlsplit(trimmed)
        scheme = (parsed.scheme or "https").lower()
        host = (parsed.hostname or "redacted").lower()
        return f"{scheme}://{host}/[REDACTED_URL]{suffix}"

    out = _URL_RE.sub(_scrub_url, out)
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _API_TOKEN_RE.sub("[REDACTED_TOKEN]", out)
    out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", out)
    out = _HEX64_RE.sub("[REDACTED_HEX64]", out)
    out = _HEX40_RE.sub(lambda m: f"0x{m.group(1)}...{m.group(2)}", out)
    out = _WIN_PATH_RE.sub("[REDACTED_PATH]", out)
    out = _UNC_PATH_RE.sub("[REDACTED_PATH]", out)
    out = _POSIX_HOST_PATH_RE.sub("[REDACTED_PATH]", out)
    out = _TILDE_PATH_RE.sub("[REDACTED_PATH]", out)
    return out


def _q(value: Decimal) -> Decimal:
    with localcontext(_JSON_CTX):
        out = value.quantize(_QUANTUM, rounding=ROUND_HALF_EVEN)
        return _ZERO if out == _ZERO else out


def _fmt_decimal(value: Decimal) -> str:
    if value.is_snan() or not value.is_finite():
        raise SuiPtbValidationError("NON_FINITE_DECIMAL", f"Cannot serialize non-finite decimal: {value!r}")
    q = _q(value)
    if q == _ZERO:
        return "0"
    text = format(q, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _to_jsonable(obj: object) -> Any:
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, Decimal):
        return _fmt_decimal(obj)
    if isinstance(obj, Integral):
        return int(obj)
    if isinstance(obj, float):
        return _fmt_decimal(_strict_decimal(obj, "float_value"))
    if isinstance(obj, str):
        return scrub_telemetry_str(obj)
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _to_jsonable(obj.to_dict())
    if isinstance(obj, Mapping):
        return {str(k): _to_jsonable(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(item) for item in obj]
    raise SuiPtbValidationError("UNSERIALIZABLE_TYPE", f"Unsupported JSON type: {type(obj).__name__}")


def _canonical_bytes(payload: Mapping[str, Any]) -> bytes:
    cleaned = _to_jsonable(payload)
    encoded = json.dumps(cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    _assert_host_path_free(encoded)
    return encoded.encode("ascii")


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def _assert_host_path_free(text: str) -> None:
    for pattern in (_WIN_PATH_RE, _UNC_PATH_RE, _POSIX_HOST_PATH_RE, _TILDE_PATH_RE):
        if pattern.search(text):
            raise SuiPtbValidationError("HOST_PATH_LEAK", "Serialized telemetry contains host filesystem path")


def _validate_freshness(
    timestamp_ms: int,
    now_ms: int,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
) -> tuple[bool, int, str]:
    ts = _strict_int(timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    limit = _strict_int(max_age_ms, "max_age_ms", 0)
    age_ms = now - ts
    if age_ms < 0:
        return False, age_ms, "FUTURE_TIMESTAMP"
    if age_ms > limit:
        return False, age_ms, "STALE_TELEMETRY"
    return True, age_ms, "OK"


# ---------------------------------------------------------------------------
# Protocol, LST, DEX & Flash-Loan Registries (Verified 2026-11-27)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SuiFlashProviderSpec:
    """Sui native Move flash-loan provider using Hot-Potato receipt semantics."""

    slug: str
    name: str
    default_fee_bps: Decimal
    priority_rank: int
    package_tag: str
    module: str
    borrow_base_fn: str
    borrow_quote_fn: str
    repay_base_fn: str
    repay_quote_fn: str
    receipt_type_tag: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "default_fee_bps": self.default_fee_bps,
            "priority_rank": self.priority_rank,
            "package_tag": self.package_tag,
            "module": self.module,
            "borrow_base_fn": self.borrow_base_fn,
            "borrow_quote_fn": self.borrow_quote_fn,
            "repay_base_fn": self.repay_base_fn,
            "repay_quote_fn": self.repay_quote_fn,
            "receipt_type_tag": self.receipt_type_tag,
        }


@dataclass(frozen=True)
class SuiLstProtocolSpec:
    """Verified Sui Liquid Staking Token (LST) instant-unstake / mint specification."""

    symbol: str
    protocol: str
    verified_tvl_usd: Decimal
    default_instant_unstake_fee_bps: Decimal
    default_mint_fee_bps: Decimal
    package_tag: str
    module: str
    instant_unstake_fn: str
    mint_fn: str
    coin_type_tag: str
    supports_atomic_instant_unstake: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "protocol": self.protocol,
            "verified_tvl_usd": self.verified_tvl_usd,
            "default_instant_unstake_fee_bps": self.default_instant_unstake_fee_bps,
            "default_mint_fee_bps": self.default_mint_fee_bps,
            "package_tag": self.package_tag,
            "module": self.module,
            "instant_unstake_fn": self.instant_unstake_fn,
            "mint_fn": self.mint_fn,
            "coin_type_tag": self.coin_type_tag,
            "supports_atomic_instant_unstake": self.supports_atomic_instant_unstake,
        }


@dataclass(frozen=True)
class SuiDexVenueSpec:
    """Verified Sui spot/CLMM/CLOB DEX venue composable inside PTBs."""

    slug: str
    name: str
    venue_type: str
    default_fee_bps: Decimal
    package_tag: str
    module: str
    swap_fn: str
    supports_zero_fee_flash_loan: bool = False
    supports_lst_arb: bool = True
    supports_unwind_routing: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "venue_type": self.venue_type,
            "default_fee_bps": self.default_fee_bps,
            "package_tag": self.package_tag,
            "module": self.module,
            "swap_fn": self.swap_fn,
            "supports_zero_fee_flash_loan": self.supports_zero_fee_flash_loan,
            "supports_lst_arb": self.supports_lst_arb,
            "supports_unwind_routing": self.supports_unwind_routing,
        }


@dataclass(frozen=True)
class SuiLendingProtocolSpec:
    """Verified Sui lending & CDP protocol liquidation parameters (2026-11-27)."""

    slug: str
    name: str
    category: str  # "lending" | "cdp"
    verified_borrow_usd: Decimal
    standard_close_factor: Decimal
    deep_close_factor: Decimal
    deep_hf_threshold: Decimal
    default_liquidation_bonus_bps: Decimal
    default_treasury_split_share: Decimal  # Fraction of liquidation bonus retained by protocol treasury
    supports_tick_batch: bool
    supports_stability_pool: bool
    supports_usdb_psm: bool
    package_tag: str
    module: str
    liquidate_fn: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "slug": self.slug,
            "name": self.name,
            "category": self.category,
            "verified_borrow_usd": self.verified_borrow_usd,
            "standard_close_factor": self.standard_close_factor,
            "deep_close_factor": self.deep_close_factor,
            "deep_hf_threshold": self.deep_hf_threshold,
            "default_liquidation_bonus_bps": self.default_liquidation_bonus_bps,
            "default_treasury_split_share": self.default_treasury_split_share,
            "supports_tick_batch": self.supports_tick_batch,
            "supports_stability_pool": self.supports_stability_pool,
            "supports_usdb_psm": self.supports_usdb_psm,
            "package_tag": self.package_tag,
            "module": self.module,
            "liquidate_fn": self.liquidate_fn,
        }


SUI_FLASH_PROVIDERS: Mapping[str, SuiFlashProviderSpec] = {
    FLASH_DEEPBOOK_V3: SuiFlashProviderSpec(
        slug=FLASH_DEEPBOOK_V3,
        name="DeepBook V3",
        default_fee_bps=DEEPBOOK_V3_FLASH_FEE_BPS,
        priority_rank=1,
        package_tag="pkg::deepbook_v3",
        module="pool",
        borrow_base_fn="borrow_flashloan_base",
        borrow_quote_fn="borrow_flashloan_quote",
        repay_base_fn="return_flashloan_base",
        repay_quote_fn="return_flashloan_quote",
        receipt_type_tag="pkg::deepbook_v3::vault::FlashLoan",
    ),
    FLASH_NAVI: SuiFlashProviderSpec(
        slug=FLASH_NAVI,
        name="NAVI Protocol",
        default_fee_bps=NAVI_FLASH_FEE_BPS,
        priority_rank=2,
        package_tag="pkg::navi_protocol",
        module="lending",
        borrow_base_fn="flash_loan_with_ctx",
        borrow_quote_fn="flash_loan_with_ctx",
        repay_base_fn="flash_repay_with_ctx",
        repay_quote_fn="flash_repay_with_ctx",
        receipt_type_tag="pkg::navi_protocol::flash_loan::FlashLoanReceipt",
    ),
    FLASH_SCALLOP: SuiFlashProviderSpec(
        slug=FLASH_SCALLOP,
        name="Scallop",
        default_fee_bps=SCALLOP_FLASH_FEE_BPS,
        priority_rank=3,
        package_tag="pkg::scallop_protocol",
        module="flash_loan",
        borrow_base_fn="borrow_flash_loan",
        borrow_quote_fn="borrow_flash_loan",
        repay_base_fn="repay_flash_loan",
        repay_quote_fn="repay_flash_loan",
        receipt_type_tag="pkg::scallop_protocol::flash_loan::Loan",
    ),
}
_FLASH_ALIASES: Mapping[str, str] = {
    "deepbook": FLASH_DEEPBOOK_V3,
    "deepbook_v3": FLASH_DEEPBOOK_V3,
    "deepbookv3": FLASH_DEEPBOOK_V3,
    "scallop": FLASH_SCALLOP,
    "navi": FLASH_NAVI,
    "navi_protocol": FLASH_NAVI,
}

SUI_LST_SPECS: Mapping[str, SuiLstProtocolSpec] = {
    "sSUI": SuiLstProtocolSpec(
        symbol="sSUI",
        protocol="SpringSui",
        verified_tvl_usd=_D("46000000"),
        default_instant_unstake_fee_bps=_D("1"),  # 0.01%
        default_mint_fee_bps=_D("0"),
        package_tag="pkg::springsui",
        module="liquid_staking",
        instant_unstake_fn="redeem_lst_instant",
        mint_fn="mint_lst",
        coin_type_tag="pkg::springsui::s_sui::S_SUI",
    ),
    "haSUI": SuiLstProtocolSpec(
        symbol="haSUI",
        protocol="Haedal",
        verified_tvl_usd=_D("24000000"),
        default_instant_unstake_fee_bps=_D("1"),  # 0.01%
        default_mint_fee_bps=_D("0"),
        package_tag="pkg::haedal",
        module="staking",
        instant_unstake_fn="request_unstake_instant_coin",
        mint_fn="request_stake_coin",
        coin_type_tag="pkg::haedal::hasui::HASUI",
    ),
    "stSUI": SuiLstProtocolSpec(
        symbol="stSUI",
        protocol="AlphaFi",
        verified_tvl_usd=_D("18000000"),
        default_instant_unstake_fee_bps=_D("1"),  # 0.01% verified AlphaFi instant-unstake fee
        default_mint_fee_bps=_D("0"),
        package_tag="pkg::alphafi",
        module="liquid_staking",
        instant_unstake_fn="instant_unstake",
        mint_fn="mint_stsui",
        coin_type_tag="pkg::alphafi::st_sui::ST_SUI",
    ),
}
_LST_ALIASES: Mapping[str, str] = {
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
        venue_type="clmm",
        default_fee_bps=_D("5"),
        package_tag="pkg::cetus_clmm",
        module="pool",
        swap_fn="swap_exact_in",
        supports_zero_fee_flash_loan=False,
        supports_lst_arb=True,
        supports_unwind_routing=True,
    ),
    "deepbook_v3": SuiDexVenueSpec(
        slug="deepbook_v3",
        name="DeepBook V3",
        venue_type="clob",
        default_fee_bps=_D("5"),
        package_tag="pkg::deepbook_v3",
        module="pool",
        swap_fn="swap_exact_quantity",
        supports_zero_fee_flash_loan=True,
        supports_lst_arb=True,
        supports_unwind_routing=True,
    ),
    "bluefin": SuiDexVenueSpec(
        slug="bluefin",
        name="Bluefin Spot",
        venue_type="clmm",
        default_fee_bps=_D("5"),
        package_tag="pkg::bluefin_spot",
        module="pool",
        swap_fn="swap_exact_in",
        supports_zero_fee_flash_loan=False,
        supports_lst_arb=True,
        supports_unwind_routing=True,
    ),
    "turbos": SuiDexVenueSpec(
        slug="turbos",
        name="Turbos",
        venue_type="clmm",
        default_fee_bps=_D("5"),
        package_tag="pkg::turbos_clmm",
        module="swap_router",
        swap_fn="swap_a_b_with_return",
        supports_zero_fee_flash_loan=False,
        supports_lst_arb=True,
        supports_unwind_routing=True,
    ),
    "aftermath": SuiDexVenueSpec(
        slug="aftermath",
        name="Aftermath",
        venue_type="amm_router",
        default_fee_bps=_D("10"),
        package_tag="pkg::aftermath_amm",
        module="swap",
        swap_fn="swap_exact_in",
        supports_zero_fee_flash_loan=False,
        supports_lst_arb=False,
        supports_unwind_routing=True,
    ),
}
_DEX_ALIASES: Mapping[str, str] = {
    "cetus": "cetus",
    "cetus_clmm": "cetus",
    "deepbook": "deepbook_v3",
    "deepbook_v3": "deepbook_v3",
    "deepbookv3": "deepbook_v3",
    "bluefin": "bluefin",
    "bluefin_spot": "bluefin",
    "turbos": "turbos",
    "turbos_clmm": "turbos",
    "aftermath": "aftermath",
    "aftermath_amm": "aftermath",
}

SUI_LENDING_SPECS: Mapping[str, SuiLendingProtocolSpec] = {
    "current": SuiLendingProtocolSpec(
        slug="current",
        name="Current",
        category="lending",
        verified_borrow_usd=_D("64200000"),
        standard_close_factor=_D("0.50"),
        deep_close_factor=_D("1.00"),
        deep_hf_threshold=_D("0.95"),
        default_liquidation_bonus_bps=_D("500"),
        default_treasury_split_share=_D("0.10"),
        supports_tick_batch=False,
        supports_stability_pool=False,
        supports_usdb_psm=False,
        package_tag="pkg::current_lending",
        module="liquidation",
        liquidate_fn="liquidate_obligation",
    ),
    "suilend": SuiLendingProtocolSpec(
        slug="suilend",
        name="Suilend",
        category="lending",
        verified_borrow_usd=_D("59700000"),
        standard_close_factor=_D("0.20"),  # Verified 20% close factor
        deep_close_factor=_D("1.00"),
        deep_hf_threshold=_D("0.90"),
        default_liquidation_bonus_bps=_D("500"),  # Verified 5% liquidation bonus
        default_treasury_split_share=_D("0.00"),  # Liquidator receives full 5% bonus
        supports_tick_batch=False,
        supports_stability_pool=False,
        supports_usdb_psm=False,
        package_tag="pkg::suilend",
        module="lending_market",
        liquidate_fn="liquidate",
    ),
    "navi": SuiLendingProtocolSpec(
        slug="navi",
        name="NAVI",
        category="lending",
        verified_borrow_usd=_D("45600000"),
        standard_close_factor=_D("0.35"),  # Verified 35% close factor
        deep_close_factor=_D("1.00"),
        deep_hf_threshold=_D("0.95"),
        default_liquidation_bonus_bps=_D("500"),
        default_treasury_split_share=_D("0.30"),  # Verified treasury bonus split (30% treasury / 70% liquidator)
        supports_tick_batch=False,
        supports_stability_pool=False,
        supports_usdb_psm=False,
        package_tag="pkg::navi_protocol",
        module="incentive_v2",
        liquidate_fn="liquidation_call",
    ),
    "fluid_sui": SuiLendingProtocolSpec(
        slug="fluid_sui",
        name="Fluid Sui",
        category="lending",
        verified_borrow_usd=_D("10000000"),
        standard_close_factor=_D("1.00"),  # Tick-batch absorbs full underwater ticks
        deep_close_factor=_D("1.00"),
        deep_hf_threshold=_D("1.00"),
        default_liquidation_bonus_bps=_D("450"),
        default_treasury_split_share=_D("0.10"),
        supports_tick_batch=True,
        supports_stability_pool=False,
        supports_usdb_psm=False,
        package_tag="pkg::fluid_sui",
        module="vault_tick_engine",
        liquidate_fn="liquidate_tick_batch",
    ),
    "bucket_v2": SuiLendingProtocolSpec(
        slug="bucket_v2",
        name="Bucket V2",
        category="cdp",
        verified_borrow_usd=_D("24500000"),
        standard_close_factor=_D("1.00"),
        deep_close_factor=_D("1.00"),
        deep_hf_threshold=_D("1.00"),
        default_liquidation_bonus_bps=_D("600"),
        default_treasury_split_share=_D("0.08"),
        supports_tick_batch=False,
        supports_stability_pool=True,
        supports_usdb_psm=True,
        package_tag="pkg::bucket_v2",
        module="cdp_vault",
        liquidate_fn="liquidate_trove",
    ),
}
_LENDING_ALIASES: Mapping[str, str] = {
    "current": "current",
    "current_lending": "current",
    "suilend": "suilend",
    "navi": "navi",
    "navi_protocol": "navi",
    "fluid": "fluid_sui",
    "fluid_sui": "fluid_sui",
    "fluidsui": "fluid_sui",
    "bucket": "bucket_v2",
    "bucket_v2": "bucket_v2",
    "bucketv2": "bucket_v2",
}


def _norm_slug(raw: object, name: str) -> str:
    text = _strict_str(raw, name)
    return re.sub(r"[^a-z0-9_]", "", text.lower().replace(" ", "_").replace("-", "_"))


def _resolve_flash_provider(raw: object) -> SuiFlashProviderSpec:
    norm = _norm_slug(raw, "flash_provider")
    canonical = _FLASH_ALIASES.get(norm)
    if canonical is None:
        raise SuiPtbValidationError(
            "UNSUPPORTED_FLASH_PROVIDER",
            f"Unsupported Sui flash-loan provider {raw!r}; expected {sorted(SUI_FLASH_PROVIDERS)}",
        )
    return SUI_FLASH_PROVIDERS[canonical]


def _resolve_lst_spec(raw: object) -> SuiLstProtocolSpec:
    text = _strict_str(raw, "lst_symbol")
    if text in SUI_LST_SPECS:
        return SUI_LST_SPECS[text]
    norm = _norm_slug(text, "lst_symbol")
    canonical = _LST_ALIASES.get(norm)
    if canonical is None:
        raise SuiPtbValidationError(
            "UNSUPPORTED_SUI_LST",
            f"Unsupported Sui LST {raw!r}; expected {sorted(SUI_LST_SPECS)}",
        )
    return SUI_LST_SPECS[canonical]


def _resolve_dex_spec(raw: object, *, require_lst_arb: bool = False) -> SuiDexVenueSpec:
    norm = _norm_slug(raw, "dex_venue")
    canonical = _DEX_ALIASES.get(norm)
    if canonical is None:
        raise SuiPtbValidationError(
            "UNSUPPORTED_SUI_DEX",
            f"Unsupported Sui DEX {raw!r}; expected {sorted(SUI_DEX_SPECS)}",
        )
    spec = SUI_DEX_SPECS[canonical]
    if require_lst_arb and not spec.supports_lst_arb:
        raise SuiPtbValidationError(
            "DEX_NOT_ENABLED_FOR_LST_ARB",
            f"Sui DEX {spec.slug!r} is unwind-only and not enabled for LST instant arb",
        )
    return spec


def _resolve_lending_spec(raw: object) -> SuiLendingProtocolSpec:
    norm = _norm_slug(raw, "protocol")
    canonical = _LENDING_ALIASES.get(norm)
    if canonical is None:
        raise SuiPtbValidationError(
            "UNSUPPORTED_SUI_LENDING_PROTOCOL",
            f"Unsupported Sui lending/CDP protocol {raw!r}; expected {sorted(SUI_LENDING_SPECS)}",
        )
    return SUI_LENDING_SPECS[canonical]


# ---------------------------------------------------------------------------
# Component 0: Exact Sui MIST Gas & Storage-Rebate Engine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SuiGasSpec:
    """Exact integer MIST gas & storage-rebate parameters for a Sui PTB."""

    computation_units: int = 3_000
    reference_gas_price_mist: int = SUI_DEFAULT_REF_GAS_PRICE_MIST
    priority_gas_price_mist: int = 0
    storage_cost_mist: int = 2_400_000
    storage_rebate_mist: int = 2_000_000
    non_refundable_storage_fee_mist: int = 0
    gas_budget_multiplier: Decimal = _D("1.25")

    def __post_init__(self) -> None:
        comp = _strict_int(self.computation_units, "computation_units", 1)
        ref = _strict_int(self.reference_gas_price_mist, "reference_gas_price_mist", 1)
        prio = _strict_int(self.priority_gas_price_mist, "priority_gas_price_mist", 0)
        stor = _strict_int(self.storage_cost_mist, "storage_cost_mist", 0)
        reb = _strict_int(self.storage_rebate_mist, "storage_rebate_mist", 0)
        non_ref = _strict_int(self.non_refundable_storage_fee_mist, "non_refundable_storage_fee_mist", 0)
        mult = _strict_decimal(self.gas_budget_multiplier, "gas_budget_multiplier")
        if mult < _ONE or mult > _D("10"):
            raise SuiPtbValidationError("INVALID_GAS_MULTIPLIER", "gas_budget_multiplier must lie in [1, 10]")
        if non_ref > reb and reb > 0:
            raise SuiPtbValidationError(
                "INVALID_STORAGE_REBATE",
                "non_refundable_storage_fee_mist cannot exceed storage_rebate_mist",
            )
        object.__setattr__(self, "computation_units", comp)
        object.__setattr__(self, "reference_gas_price_mist", ref)
        object.__setattr__(self, "priority_gas_price_mist", prio)
        object.__setattr__(self, "storage_cost_mist", stor)
        object.__setattr__(self, "storage_rebate_mist", reb)
        object.__setattr__(self, "non_refundable_storage_fee_mist", non_ref)
        object.__setattr__(self, "gas_budget_multiplier", mult)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> SuiGasSpec:
        _assert_three_plane_clean(raw, "gas_spec")
        return cls(
            computation_units=raw.get("computation_units", 3_000),
            reference_gas_price_mist=raw.get("reference_gas_price_mist", SUI_DEFAULT_REF_GAS_PRICE_MIST),
            priority_gas_price_mist=raw.get("priority_gas_price_mist", 0),
            storage_cost_mist=raw.get("storage_cost_mist", 2_400_000),
            storage_rebate_mist=raw.get("storage_rebate_mist", 2_000_000),
            non_refundable_storage_fee_mist=raw.get("non_refundable_storage_fee_mist", 0),
            gas_budget_multiplier=raw.get("gas_budget_multiplier", _D("1.25")),
        )


def sui_storage_rebate_split(gross_rebate_mist: int) -> tuple[int, int]:
    """Split a gross Sui storage rebate into (99% refundable MIST, 1% non-refundable storage fee MIST)."""
    gross = _strict_int(gross_rebate_mist, "gross_rebate_mist", 0)
    with localcontext(_CTX):
        refundable = int((_D(gross) * SUI_STORAGE_REBATE_RATIO).to_integral_value(rounding=ROUND_FLOOR))
    non_refundable = gross - refundable
    return refundable, non_refundable


def compute_sui_gas_cost(
    gas_spec: SuiGasSpec | Mapping[str, Any],
    sui_price_usd: Decimal | int | str,
) -> dict[str, Any]:
    """Compute exact MIST, SUI, and USD gas costs including Sui storage rebate accounting.

    Exact conservation in MIST:
        ``gross_gas_mist == computation_cost_mist + storage_cost_mist``
        ``net_gas_mist   == gross_gas_mist - applied_storage_rebate_mist``
        ``net_gas_sui    == Decimal(net_gas_mist) / Decimal("1000000000")``
        ``net_gas_usd    == net_gas_sui * sui_price_usd``
    """
    spec = gas_spec if isinstance(gas_spec, SuiGasSpec) else SuiGasSpec.from_mapping(gas_spec)
    sui_px = _strict_positive_decimal(sui_price_usd, "sui_price_usd")

    gas_price_mist = spec.reference_gas_price_mist + spec.priority_gas_price_mist
    computation_cost_mist = spec.computation_units * gas_price_mist
    base_computation_cost_mist = spec.computation_units * spec.reference_gas_price_mist
    priority_cost_mist = spec.computation_units * spec.priority_gas_price_mist

    gross_gas_mist = computation_cost_mist + spec.storage_cost_mist
    net_rebate_available_mist = max(0, spec.storage_rebate_mist - spec.non_refundable_storage_fee_mist)
    # Conservative MEV cost accounting: storage rebate offsets up to gross_gas_mist (never phantom gas profit)
    applied_rebate_mist = min(net_rebate_available_mist, gross_gas_mist)
    excess_rebate_mist = net_rebate_available_mist - applied_rebate_mist
    net_gas_mist = gross_gas_mist - applied_rebate_mist

    with localcontext(_CTX):
        budget_raw = (_D(gross_gas_mist) * spec.gas_budget_multiplier).to_integral_value(
            rounding=ROUND_CEILING
        )
        gas_budget_mist = int(budget_raw)
        if gas_budget_mist > SUI_MAX_GAS_BUDGET_MIST:
            raise SuiPtbValidationError(
                "GAS_BUDGET_EXCEEDS_PROTOCOL_MAX",
                f"gas_budget_mist={gas_budget_mist} exceeds SUI_MAX_GAS_BUDGET_MIST={SUI_MAX_GAS_BUDGET_MIST}",
            )
        computation_cost_sui = _D(computation_cost_mist) / MIST_PER_SUI
        storage_cost_sui = _D(spec.storage_cost_mist) / MIST_PER_SUI
        applied_rebate_sui = _D(applied_rebate_mist) / MIST_PER_SUI
        net_gas_sui = _D(net_gas_mist) / MIST_PER_SUI
        priority_cost_sui = _D(priority_cost_mist) / MIST_PER_SUI
        net_gas_usd = _q(net_gas_sui * sui_px)
        priority_cost_usd = _q(priority_cost_sui * sui_px)
        gross_gas_usd = _q((_D(gross_gas_mist) / MIST_PER_SUI) * sui_px)
        applied_rebate_usd = _q(applied_rebate_sui * sui_px)

    return {
        "computation_units": spec.computation_units,
        "reference_gas_price_mist": spec.reference_gas_price_mist,
        "priority_gas_price_mist": spec.priority_gas_price_mist,
        "effective_gas_price_mist": gas_price_mist,
        "base_computation_cost_mist": base_computation_cost_mist,
        "priority_cost_mist": priority_cost_mist,
        "computation_cost_mist": computation_cost_mist,
        "storage_cost_mist": spec.storage_cost_mist,
        "storage_rebate_mist": spec.storage_rebate_mist,
        "non_refundable_storage_fee_mist": spec.non_refundable_storage_fee_mist,
        "applied_storage_rebate_mist": applied_rebate_mist,
        "excess_rebate_mist": excess_rebate_mist,
        "gross_gas_mist": gross_gas_mist,
        "net_gas_mist": net_gas_mist,
        "gas_budget_mist": gas_budget_mist,
        "computation_cost_sui": _q(computation_cost_sui),
        "storage_cost_sui": _q(storage_cost_sui),
        "applied_storage_rebate_sui": _q(applied_rebate_sui),
        "net_gas_sui": _q(net_gas_sui),
        "priority_cost_sui": _q(priority_cost_sui),
        "gross_gas_usd": gross_gas_usd,
        "applied_storage_rebate_usd": applied_rebate_usd,
        "priority_cost_usd": priority_cost_usd,
        "net_gas_usd": net_gas_usd,
    }


# ---------------------------------------------------------------------------
# Component 1: Flash-Loan Provider Selector & Declarative PTB Graph Builder
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SuiFlashPoolQuote:
    """Available flash-loan pool liquidity quote for DeepBook V3, Scallop, or NAVI."""

    provider: str
    pool_id: str
    asset: str
    available_amount: Decimal
    fee_bps: Decimal | None = None
    side: str = "base"  # "base" | "quote" (for DeepBook V3)
    is_active: bool = True

    def __post_init__(self) -> None:
        spec = _resolve_flash_provider(self.provider)
        pid = _strict_identifier(self.pool_id, "pool_id")
        asset = _strict_identifier(self.asset, "asset")
        avail = _strict_non_negative_decimal(self.available_amount, "available_amount")
        fee = (
            _strict_non_negative_decimal(self.fee_bps, "fee_bps")
            if self.fee_bps is not None
            else spec.default_fee_bps
        )
        if fee >= _BPS:
            raise SuiPtbValidationError("INVALID_FLASH_FEE", f"fee_bps={fee} must be < 10000")
        side = _strict_str(self.side, "side").lower()
        if side not in ("base", "quote"):
            raise SuiPtbValidationError("INVALID_FLASH_SIDE", f"side must be 'base' or 'quote', got {side!r}")
        active = _strict_bool(self.is_active, "is_active")
        object.__setattr__(self, "provider", spec.slug)
        object.__setattr__(self, "pool_id", pid)
        object.__setattr__(self, "asset", asset)
        object.__setattr__(self, "available_amount", avail)
        object.__setattr__(self, "fee_bps", fee)
        object.__setattr__(self, "side", side)
        object.__setattr__(self, "is_active", active)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> SuiFlashPoolQuote:
        _assert_three_plane_clean(raw, "flash_pool_quote")
        for req in ("provider", "pool_id", "asset", "available_amount"):
            if req not in raw:
                raise SuiPtbValidationError("MISSING_FLASH_POOL_FIELD", f"Missing required field {req!r}")
        return cls(
            provider=raw["provider"],
            pool_id=raw["pool_id"],
            asset=raw["asset"],
            available_amount=raw["available_amount"],
            fee_bps=raw.get("fee_bps"),
            side=raw.get("side", "base"),
            is_active=raw.get("is_active", True),
        )


def select_sui_flash_loan_provider(
    *,
    asset: str,
    required_amount: Decimal | int | str,
    flash_pools: Sequence[SuiFlashPoolQuote | Mapping[str, Any]],
) -> dict[str, Any]:
    """Select optimal Sui flash-loan provider: DeepBook V3 (0%) first, then Scallop/NAVI fallback.

    Fails closed (``available = False``, ``reason_code = "INSUFFICIENT_FLASH_LOAN_LIQUIDITY"``)
    if no active pool for ``asset`` holds ``>= required_amount``.
    """
    target_asset = _strict_identifier(asset, "asset")
    req_amt = _strict_positive_decimal(required_amount, "required_amount")

    parsed: list[SuiFlashPoolQuote] = [
        p if isinstance(p, SuiFlashPoolQuote) else SuiFlashPoolQuote.from_mapping(p)
        for p in flash_pools
    ]

    asset_pools = [p for p in parsed if p.asset == target_asset and p.is_active]
    eligible = [p for p in asset_pools if p.available_amount >= req_amt]

    deepbook_pools = [p for p in asset_pools if p.provider == FLASH_DEEPBOOK_V3]
    deepbook_max_avail = max((p.available_amount for p in deepbook_pools), default=_ZERO)

    if not eligible:
        return {
            "available": False,
            "reason_code": "INSUFFICIENT_FLASH_LOAN_LIQUIDITY",
            "asset": target_asset,
            "required_amount": _q(req_amt),
            "provider": None,
            "pool_id": None,
            "side": None,
            "fee_bps": None,
            "flash_fee_amount": _ZERO,
            "available_amount": max((p.available_amount for p in asset_pools), default=_ZERO),
            "deepbook_available_amount": _q(deepbook_max_avail),
            "used_fallback": False,
        }

    # Priority: DeepBook V3 (0%) first whenever eligible; otherwise cheapest fallback (NAVI/Scallop),
    # tie-broken by priority rank, highest available liquidity, and deterministic pool_id.
    def _sort_key(p: SuiFlashPoolQuote) -> tuple[int, Decimal, int, Decimal, str]:
        spec = SUI_FLASH_PROVIDERS[p.provider]
        is_non_deepbook = 0 if p.provider == FLASH_DEEPBOOK_V3 else 1
        return (is_non_deepbook, p.fee_bps, spec.priority_rank, -p.available_amount, p.pool_id)

    eligible.sort(key=_sort_key)
    chosen = eligible[0]
    with localcontext(_CTX):
        fee_amount = _q(req_amt * (chosen.fee_bps / _BPS))

    return {
        "available": True,
        "reason_code": "OK_DEEPBOOK_ZERO_FEE" if chosen.provider == FLASH_DEEPBOOK_V3 else "OK_FALLBACK_PROVIDER",
        "asset": target_asset,
        "required_amount": _q(req_amt),
        "provider": chosen.provider,
        "provider_name": SUI_FLASH_PROVIDERS[chosen.provider].name,
        "pool_id": chosen.pool_id,
        "side": chosen.side,
        "fee_bps": _q(chosen.fee_bps),
        "flash_fee_amount": fee_amount,
        "available_amount": _q(chosen.available_amount),
        "deepbook_available_amount": _q(deepbook_max_avail),
        "used_fallback": chosen.provider != FLASH_DEEPBOOK_V3,
    }


@dataclass(frozen=True)
class PtbCommandSpec:
    """Declarative Sui Programmable Transaction Block command node."""

    kind: str  # "MoveCall" | "SplitCoins" | "MergeCoins" | "TransferObjects"
    package: str
    module: str
    function: str
    type_arguments: tuple[str, ...] = ()
    arguments: tuple[str, ...] = ()
    produces_handles: tuple[str, ...] = ()
    consumes_handles: tuple[str, ...] = ()
    creates_hot_potato: str | None = None
    destroys_hot_potato: str | None = None
    hot_potato_provider: str | None = None
    hot_potato_asset: str | None = None
    shared_objects: tuple[str, ...] = ()
    label: str = ""

    def __post_init__(self) -> None:
        kind = _strict_str(self.kind, "kind")
        if kind not in ("MoveCall", "SplitCoins", "MergeCoins", "TransferObjects"):
            raise SuiPtbValidationError("INVALID_PTB_COMMAND_KIND", f"Unsupported PTB command kind {kind!r}")
        pkg = _strict_identifier(self.package, "package")
        mod = _strict_identifier(self.module, "module")
        fn = _strict_identifier(self.function, "function")
        targs = tuple(_strict_str(x, "type_argument") for x in self.type_arguments)
        args = tuple(_strict_str(x, "argument") for x in self.arguments)
        prod = tuple(_strict_str(x, "produces_handle") for x in self.produces_handles)
        cons = tuple(_strict_str(x, "consumes_handle") for x in self.consumes_handles)
        chp = _strict_str(self.creates_hot_potato, "creates_hot_potato") if self.creates_hot_potato is not None else None
        dhp = _strict_str(self.destroys_hot_potato, "destroys_hot_potato") if self.destroys_hot_potato is not None else None
        hp_prov = _strict_str(self.hot_potato_provider, "hot_potato_provider") if self.hot_potato_provider is not None else None
        hp_asset = _strict_str(self.hot_potato_asset, "hot_potato_asset") if self.hot_potato_asset is not None else None
        shared = tuple(_strict_identifier(x, "shared_object") for x in self.shared_objects)
        lbl = _strict_str(self.label, "label", allow_empty=True)

        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "package", pkg)
        object.__setattr__(self, "module", mod)
        object.__setattr__(self, "function", fn)
        object.__setattr__(self, "type_arguments", targs)
        object.__setattr__(self, "arguments", args)
        object.__setattr__(self, "produces_handles", prod)
        object.__setattr__(self, "consumes_handles", cons)
        object.__setattr__(self, "creates_hot_potato", chp)
        object.__setattr__(self, "destroys_hot_potato", dhp)
        object.__setattr__(self, "hot_potato_provider", hp_prov)
        object.__setattr__(self, "hot_potato_asset", hp_asset)
        object.__setattr__(self, "shared_objects", shared)
        object.__setattr__(self, "label", lbl)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> PtbCommandSpec:
        _assert_three_plane_clean(raw, "ptb_command")
        for req in ("kind", "package", "module", "function"):
            if req not in raw:
                raise SuiPtbValidationError("MISSING_PTB_COMMAND_FIELD", f"Missing required field {req!r}")
        return cls(
            kind=raw["kind"],
            package=raw["package"],
            module=raw["module"],
            function=raw["function"],
            type_arguments=tuple(raw.get("type_arguments", ())),
            arguments=tuple(raw.get("arguments", ())),
            produces_handles=tuple(raw.get("produces_handles", ())),
            consumes_handles=tuple(raw.get("consumes_handles", ())),
            creates_hot_potato=raw.get("creates_hot_potato"),
            destroys_hot_potato=raw.get("destroys_hot_potato"),
            hot_potato_provider=raw.get("hot_potato_provider"),
            hot_potato_asset=raw.get("hot_potato_asset"),
            shared_objects=tuple(raw.get("shared_objects", ())),
            label=raw.get("label", ""),
        )

    def to_indexed_dict(self, index: int) -> dict[str, Any]:
        return {
            "index": index,
            "kind": self.kind,
            "target": f"{self.package}::{self.module}::{self.function}",
            "package": self.package,
            "module": self.module,
            "function": self.function,
            "type_arguments": list(self.type_arguments),
            "arguments": list(self.arguments),
            "produces_handles": list(self.produces_handles),
            "consumes_handles": list(self.consumes_handles),
            "creates_hot_potato": self.creates_hot_potato,
            "destroys_hot_potato": self.destroys_hot_potato,
            "hot_potato_provider": self.hot_potato_provider,
            "hot_potato_asset": self.hot_potato_asset,
            "shared_objects": list(self.shared_objects),
            "label": self.label,
        }


def verify_hot_potato_invariant(
    commands: Sequence[PtbCommandSpec | Mapping[str, Any]],
) -> dict[str, Any]:
    """Mechanically verify Sui's Move Hot-Potato (`FlashLoan`) receipt & <=1,024 PTB command invariants.

    Rules enforced:
      1. ``1 <= len(commands) <= SUI_PTB_MAX_COMMANDS`` (1,024 protocol ceiling).
      2. Every created Hot-Potato receipt ID is unique (no duplicate creation).
      3. Every destroyed Hot-Potato receipt MUST have been created strictly earlier
         in the exact same PTB by the matching flash-loan provider & asset.
      4. Linear resource rule: a Hot-Potato receipt cannot be consumed more than once.
      5. Zero open receipts at PTB termination (else Sui Move VM aborts atomically).
    """
    parsed: list[PtbCommandSpec] = [
        c if isinstance(c, PtbCommandSpec) else PtbCommandSpec.from_mapping(c)
        for c in commands
    ]
    violations: list[str] = []
    if not parsed:
        violations.append("EMPTY_PTB_COMMANDS")
    if len(parsed) > SUI_PTB_MAX_COMMANDS:
        violations.append(
            f"PTB_COMMAND_LIMIT_EXCEEDED: {len(parsed)} > {SUI_PTB_MAX_COMMANDS}"
        )

    created: dict[str, tuple[int, str | None, str | None]] = {}
    destroyed: dict[str, int] = {}

    for idx, cmd in enumerate(parsed):
        if cmd.creates_hot_potato is not None:
            rid = cmd.creates_hot_potato
            if rid in created:
                violations.append(f"DUPLICATE_HOT_POTATO_RECEIPT: {rid} at cmd {idx}")
            else:
                created[rid] = (idx, cmd.hot_potato_provider, cmd.hot_potato_asset)

        if cmd.destroys_hot_potato is not None:
            rid = cmd.destroys_hot_potato
            if rid not in created:
                violations.append(f"UNKNOWN_OR_PREMATURE_HOT_POTATO_REPAY: {rid} at cmd {idx}")
            elif rid in destroyed:
                violations.append(f"DOUBLE_CONSUMED_HOT_POTATO: {rid} at cmd {idx}")
            else:
                create_idx, create_prov, create_asset = created[rid]
                if idx <= create_idx:
                    violations.append(f"RECEIPT_ORDER_VIOLATION: {rid} created={create_idx} destroyed={idx}")
                if create_prov and cmd.hot_potato_provider and create_prov != cmd.hot_potato_provider:
                    violations.append(
                        f"RECEIPT_PROVIDER_MISMATCH: {rid} created_by={create_prov} repaid_to={cmd.hot_potato_provider}"
                    )
                if create_asset and cmd.hot_potato_asset and create_asset != cmd.hot_potato_asset:
                    violations.append(
                        f"RECEIPT_ASSET_MISMATCH: {rid} borrowed={create_asset} repaid={cmd.hot_potato_asset}"
                    )
                destroyed[rid] = idx

    unrepaid = sorted(set(created.keys()) - set(destroyed.keys()))
    for rid in unrepaid:
        violations.append(f"UNREPAID_HOT_POTATO_RECEIPT: {rid}")

    return {
        "valid": len(violations) == 0,
        "command_count": len(parsed),
        "command_limit": SUI_PTB_MAX_COMMANDS,
        "within_command_limit": 1 <= len(parsed) <= SUI_PTB_MAX_COMMANDS,
        "receipts_created": len(created),
        "receipts_repaid": len(destroyed),
        "open_receipts": unrepaid,
        "violations": violations,
    }


def build_sui_ptb_plan(
    *,
    plan_id: str,
    strategy_kind: str,
    middle_commands: Sequence[PtbCommandSpec | Mapping[str, Any]],
    flash_provider: str | None = FLASH_DEEPBOOK_V3,
    flash_asset: str | None = "SUI",
    flash_amount: Decimal | int | str = _ZERO,
    flash_fee_amount: Decimal | int | str = _ZERO,
    flash_pool_id: str | None = "deepbook_v3_sui_usdc",
    flash_side: str = "base",
    profit_asset: str | None = None,
    min_profit_amount: Decimal | int | str = _ZERO,
    shio_bid_sui: Decimal | int | str = _ZERO,
    treasury_tag: str = "cold_sui_treasury",
    gas_spec: SuiGasSpec | Mapping[str, Any] | None = None,
    sui_price_usd: Decimal | int | str = _D("3.50"),
) -> dict[str, Any]:
    """Build and verify an explicit, zero-contract Sui PTB Move-call command graph.

    Enforces:
      - ``CONTRACTS_DEPLOYED_REQUIRED == 0`` (pure Move-call composition).
      - Move Hot-Potato (`FlashLoan`) receipt borrowed & repaid in exact same PTB.
      - ``len(commands) <= 1,024`` protocol limit.
      - Deterministic ``ptb_sha256`` seal and cold-treasury profit sweep.
    """
    pid = _strict_identifier(plan_id, "plan_id")
    strat = _strict_identifier(strategy_kind, "strategy_kind")
    fl_amt = _strict_non_negative_decimal(flash_amount, "flash_amount")
    fl_fee = _strict_non_negative_decimal(flash_fee_amount, "flash_fee_amount")
    min_prof = _strict_non_negative_decimal(min_profit_amount, "min_profit_amount")
    shio_sui = _strict_non_negative_decimal(shio_bid_sui, "shio_bid_sui")
    treasury = _strict_identifier(treasury_tag, "treasury_tag")
    sui_px = _strict_positive_decimal(sui_price_usd, "sui_price_usd")

    uses_flash = fl_amt > _ZERO
    commands: list[PtbCommandSpec] = []
    receipt_id: str | None = None
    fl_spec: SuiFlashProviderSpec | None = None
    fl_asset_clean: str | None = None
    fl_pool_clean: str | None = None
    fl_side_clean = _strict_str(flash_side, "flash_side").lower()
    if fl_side_clean not in ("base", "quote"):
        raise SuiPtbValidationError("INVALID_FLASH_SIDE", f"flash_side must be 'base' or 'quote', got {flash_side!r}")

    if uses_flash:
        if flash_provider is None or flash_asset is None or flash_pool_id is None:
            raise SuiPtbValidationError(
                "MISSING_FLASH_PARAMS",
                "flash_provider, flash_asset, and flash_pool_id are required when flash_amount > 0",
            )
        fl_spec = _resolve_flash_provider(flash_provider)
        fl_asset_clean = _strict_identifier(flash_asset, "flash_asset")
        fl_pool_clean = _strict_identifier(flash_pool_id, "flash_pool_id")
        receipt_id = f"hot_potato::{fl_spec.slug}::{fl_asset_clean}::0"
        borrow_fn = fl_spec.borrow_base_fn if fl_side_clean == "base" else fl_spec.borrow_quote_fn
        commands.append(
            PtbCommandSpec(
                kind="MoveCall",
                package=fl_spec.package_tag,
                module=fl_spec.module,
                function=borrow_fn,
                type_arguments=(f"coin::{fl_asset_clean}",),
                arguments=(
                    f"SharedObject({fl_pool_clean})",
                    f"Pure(u64:{_fmt_decimal(fl_amt)})",
                ),
                produces_handles=("coin_flash_borrowed", receipt_id),
                creates_hot_potato=receipt_id,
                hot_potato_provider=fl_spec.slug,
                hot_potato_asset=fl_asset_clean,
                shared_objects=(fl_pool_clean,),
                label=f"flash_borrow_{fl_spec.slug}_{fl_asset_clean}",
            )
        )

    for raw_cmd in middle_commands:
        cmd = raw_cmd if isinstance(raw_cmd, PtbCommandSpec) else PtbCommandSpec.from_mapping(raw_cmd)
        commands.append(cmd)

    repay_total = fl_amt + fl_fee
    if uses_flash and fl_spec is not None and fl_asset_clean is not None and fl_pool_clean is not None and receipt_id is not None:
        repay_fn = fl_spec.repay_base_fn if fl_side_clean == "base" else fl_spec.repay_quote_fn
        commands.append(
            PtbCommandSpec(
                kind="SplitCoins",
                package="builtin",
                module="ptb",
                function="SplitCoins",
                type_arguments=(f"coin::{fl_asset_clean}",),
                arguments=(
                    "Result(working_proceeds_coin)",
                    f"Pure(u64:{_fmt_decimal(repay_total)})",
                ),
                produces_handles=("coin_flash_repay",),
                consumes_handles=("working_proceeds_coin",),
                label="split_exact_flash_repayment",
            )
        )
        commands.append(
            PtbCommandSpec(
                kind="MoveCall",
                package=fl_spec.package_tag,
                module=fl_spec.module,
                function=repay_fn,
                type_arguments=(f"coin::{fl_asset_clean}",),
                arguments=(
                    f"SharedObject({fl_pool_clean})",
                    "Result(coin_flash_repay)",
                    f"Result({receipt_id})",
                ),
                consumes_handles=("coin_flash_repay", receipt_id),
                destroys_hot_potato=receipt_id,
                hot_potato_provider=fl_spec.slug,
                hot_potato_asset=fl_asset_clean,
                shared_objects=(fl_pool_clean,),
                label=f"flash_repay_{fl_spec.slug}_{fl_asset_clean}",
            )
        )

    p_asset = _strict_identifier(profit_asset or fl_asset_clean or "SUI", "profit_asset")

    if shio_sui > _ZERO:
        commands.append(
            PtbCommandSpec(
                kind="MoveCall",
                package="pkg::shio_sip19",
                module="auction",
                function="submit_bid",
                type_arguments=("0x2::sui::SUI",),
                arguments=(
                    "SharedObject(shio_auction_state)",
                    f"Pure(u64_sui:{_fmt_decimal(shio_sui)})",
                ),
                shared_objects=("shio_auction_state",),
                label="shio_sip19_conditional_bid",
            )
        )

    commands.append(
        PtbCommandSpec(
            kind="TransferObjects",
            package="builtin",
            module="ptb",
            function="TransferObjects",
            type_arguments=(f"coin::{p_asset}",),
            arguments=(
                "Result(net_profit_coin)",
                f"Pure(recipient_tag:{treasury})",
                f"Pure(min_profit:{_fmt_decimal(min_prof)})",
            ),
            consumes_handles=("net_profit_coin",),
            label="cold_treasury_profit_sweep",
        )
    )

    hp_check = verify_hot_potato_invariant(commands)
    if not hp_check["valid"]:
        raise SuiPtbValidationError(
            "PTB_INVARIANT_VIOLATION",
            "; ".join(hp_check["violations"]),
        )

    shared_objs = sorted({obj for c in commands for obj in c.shared_objects})
    gas_info = compute_sui_gas_cost(gas_spec if gas_spec is not None else SuiGasSpec(), sui_px)

    body = {
        "plan_id": pid,
        "strategy_kind": strat,
        "contracts_deployed": CONTRACTS_DEPLOYED_REQUIRED,
        "uses_flash_loan": uses_flash,
        "flash_provider": fl_spec.slug if fl_spec is not None else None,
        "flash_asset": fl_asset_clean,
        "flash_side": fl_side_clean if uses_flash else None,
        "flash_pool_id": fl_pool_clean,
        "flash_amount": _q(fl_amt),
        "flash_fee_amount": _q(fl_fee),
        "flash_repay_total": _q(repay_total),
        "profit_asset": p_asset,
        "min_profit_amount": _q(min_prof),
        "shio_bid_sui": _q(shio_sui),
        "treasury_tag": treasury,
        "command_count": len(commands),
        "command_limit": SUI_PTB_MAX_COMMANDS,
        "shared_objects_touched": shared_objs,
        "hot_potato_verification": hp_check,
        "gas_estimate": gas_info,
        "commands": [cmd.to_indexed_dict(idx) for idx, cmd in enumerate(commands)],
    }
    ptb_sha256 = _sha256_canonical(body)
    return {**body, "ptb_sha256": ptb_sha256}


# ---------------------------------------------------------------------------
# Component 2: Multi-Hop Collateral Unwind Router (1 to 3 hops)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SuiDexPoolEdge:
    """Bidirectional liquidity edge across Sui DEX venues for collateral unwind routing."""

    pool_id: str
    dex_venue: str
    asset_a: str
    asset_b: str
    liquidity_usd: Decimal
    fee_bps: Decimal | None = None
    impact_coeff: Decimal = _ONE
    is_active: bool = True

    def __post_init__(self) -> None:
        pid = _strict_identifier(self.pool_id, "pool_id")
        dex = _resolve_dex_spec(self.dex_venue)
        a = _strict_identifier(self.asset_a, "asset_a")
        b = _strict_identifier(self.asset_b, "asset_b")
        if a == b:
            raise SuiPtbValidationError("SELF_LOOP_POOL", f"Pool {pid!r} cannot connect {a!r} to itself")
        liq = _strict_positive_decimal(self.liquidity_usd, "liquidity_usd")
        fee = (
            _strict_non_negative_decimal(self.fee_bps, "fee_bps")
            if self.fee_bps is not None
            else dex.default_fee_bps
        )
        if fee >= _BPS:
            raise SuiPtbValidationError("INVALID_DEX_FEE", f"fee_bps={fee} must be < 10000")
        k = _strict_non_negative_decimal(self.impact_coeff, "impact_coeff")
        active = _strict_bool(self.is_active, "is_active")

        object.__setattr__(self, "pool_id", pid)
        object.__setattr__(self, "dex_venue", dex.slug)
        object.__setattr__(self, "asset_a", a)
        object.__setattr__(self, "asset_b", b)
        object.__setattr__(self, "liquidity_usd", liq)
        object.__setattr__(self, "fee_bps", fee)
        object.__setattr__(self, "impact_coeff", k)
        object.__setattr__(self, "is_active", active)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> SuiDexPoolEdge:
        _assert_three_plane_clean(raw, "dex_pool_edge")
        for req in ("pool_id", "dex_venue", "asset_a", "asset_b", "liquidity_usd"):
            if req not in raw:
                raise SuiPtbValidationError("MISSING_DEX_POOL_FIELD", f"Missing required field {req!r}")
        return cls(
            pool_id=raw["pool_id"],
            dex_venue=raw["dex_venue"],
            asset_a=raw["asset_a"],
            asset_b=raw["asset_b"],
            liquidity_usd=raw["liquidity_usd"],
            fee_bps=raw.get("fee_bps"),
            impact_coeff=raw.get("impact_coeff", _ONE),
            is_active=raw.get("is_active", True),
        )


def route_collateral_unwind(
    *,
    collateral_asset: str,
    debt_asset: str,
    amount_in_usd: Decimal | int | str,
    pools: Sequence[SuiDexPoolEdge | Mapping[str, Any]],
    max_hops: int = MAX_UNWIND_HOPS,
) -> dict[str, Any]:
    """Find the maximum-output 1-to-3 hop collateral unwind route across Sui DEXs.

    Supports Cetus, DeepBook V3, Bluefin, Turbos, and Aftermath.
    Enforces exact additive conservation:
        ``amount_out_usd == amount_in_usd - total_dex_fee_usd - total_slippage_usd``
    """
    src = _strict_identifier(collateral_asset, "collateral_asset")
    dst = _strict_identifier(debt_asset, "debt_asset")
    amt_in = _q(_strict_positive_decimal(amount_in_usd, "amount_in_usd"))
    hop_cap = _strict_int(max_hops, "max_hops", 1, MAX_UNWIND_HOPS)

    if src == dst:
        return {
            "found": True,
            "reason_code": "SAME_ASSET_NO_SWAP",
            "collateral_asset": src,
            "debt_asset": dst,
            "hop_count": 0,
            "amount_in_usd": amt_in,
            "amount_out_usd": amt_in,
            "total_dex_fee_usd": _ZERO,
            "total_slippage_usd": _ZERO,
            "effective_cost_bps": _ZERO,
            "hops": [],
            "ptb_commands": [],
        }

    edges: list[SuiDexPoolEdge] = [
        e if isinstance(e, SuiDexPoolEdge) else SuiDexPoolEdge.from_mapping(e)
        for e in pools
    ]
    adj: dict[str, list[tuple[str, SuiDexPoolEdge]]] = {}
    for edge in edges:
        if not edge.is_active:
            continue
        adj.setdefault(edge.asset_a, []).append((edge.asset_b, edge))
        adj.setdefault(edge.asset_b, []).append((edge.asset_a, edge))

    # Enumerate all simple paths of length 1..hop_cap via deterministic DFS
    candidate_paths: list[list[tuple[str, str, SuiDexPoolEdge]]] = []

    def _dfs(
        current: str,
        visited: set[str],
        path: list[tuple[str, str, SuiDexPoolEdge]],
    ) -> None:
        if len(path) >= hop_cap:
            return
        for nxt, edge in sorted(adj.get(current, ()), key=lambda x: (x[0], x[1].pool_id)):
            if nxt in visited:
                continue
            nxt_path = [*path, (current, nxt, edge)]
            if nxt == dst:
                candidate_paths.append(nxt_path)
            elif len(nxt_path) < hop_cap:
                _dfs(nxt, visited | {nxt}, nxt_path)

    _dfs(src, {src}, [])

    best_route: dict[str, Any] | None = None
    best_key: tuple[Decimal, int, tuple[str, ...]] | None = None

    with localcontext(_CTX):
        for path in candidate_paths:
            cur_val = amt_in
            total_fee = _ZERO
            total_slip = _ZERO
            hop_rows: list[dict[str, Any]] = []
            feasible = True

            for hop_idx, (a_in, a_out, edge) in enumerate(path):
                fee_usd = _q(cur_val * (edge.fee_bps / _BPS))
                after_fee = cur_val - fee_usd
                if after_fee <= _ZERO:
                    feasible = False
                    break
                # Quadratic price impact: k * after_fee^2 / liquidity_usd
                impact_frac = (edge.impact_coeff * after_fee) / edge.liquidity_usd
                if impact_frac >= _ONE:
                    feasible = False
                    break
                slip_usd = _q(after_fee * impact_frac)
                out_val = after_fee - slip_usd
                if out_val <= _ZERO:
                    feasible = False
                    break
                total_fee += fee_usd
                total_slip += slip_usd
                dex_spec = SUI_DEX_SPECS[edge.dex_venue]
                hop_rows.append({
                    "hop_index": hop_idx,
                    "pool_id": edge.pool_id,
                    "dex_venue": edge.dex_venue,
                    "dex_name": dex_spec.name,
                    "asset_in": a_in,
                    "asset_out": a_out,
                    "amount_in_usd": cur_val,
                    "dex_fee_usd": fee_usd,
                    "slippage_usd": slip_usd,
                    "amount_out_usd": out_val,
                    "liquidity_usd": edge.liquidity_usd,
                    "fee_bps": edge.fee_bps,
                })
                cur_val = out_val

            if not feasible:
                continue

            # Exact conservation check across hops
            total_fee = _q(total_fee)
            total_slip = _q(total_slip)
            out_usd = amt_in - total_fee - total_slip
            if out_usd <= _ZERO:
                continue

            pool_tuple = tuple(h["pool_id"] for h in hop_rows)
            rank_key = (-out_usd, len(hop_rows), pool_tuple)
            if best_key is None or rank_key < best_key:
                best_key = rank_key
                eff_cost_bps = _q(((amt_in - out_usd) / amt_in) * _BPS)
                ptb_cmds = []
                last_hop_idx = len(hop_rows) - 1
                for h in hop_rows:
                    dspec = SUI_DEX_SPECS[h["dex_venue"]]
                    out_handle = (
                        "working_proceeds_coin"
                        if h["hop_index"] == last_hop_idx
                        else f"coin_{h['asset_out']}_hop_{h['hop_index'] + 1}"
                    )
                    ptb_cmds.append(
                        PtbCommandSpec(
                            kind="MoveCall",
                            package=dspec.package_tag,
                            module=dspec.module,
                            function=dspec.swap_fn,
                            type_arguments=(f"coin::{h['asset_in']}", f"coin::{h['asset_out']}"),
                            arguments=(
                                f"SharedObject({h['pool_id']})",
                                f"Result(coin_{h['asset_in']}_hop_{h['hop_index']})",
                            ),
                            produces_handles=(out_handle,),
                            consumes_handles=(f"coin_{h['asset_in']}_hop_{h['hop_index']}",),
                            shared_objects=(h["pool_id"],),
                            label=f"unwind_hop_{h['hop_index']}_{h['dex_venue']}_{h['asset_in']}_to_{h['asset_out']}",
                        )
                    )
                best_route = {
                    "found": True,
                    "reason_code": "OK",
                    "collateral_asset": src,
                    "debt_asset": dst,
                    "hop_count": len(hop_rows),
                    "amount_in_usd": amt_in,
                    "amount_out_usd": out_usd,
                    "total_dex_fee_usd": total_fee,
                    "total_slippage_usd": total_slip,
                    "effective_cost_bps": eff_cost_bps,
                    "hops": hop_rows,
                    "ptb_commands": ptb_cmds,
                }

    if best_route is None:
        return {
            "found": False,
            "reason_code": "NO_UNWIND_ROUTE",
            "collateral_asset": src,
            "debt_asset": dst,
            "hop_count": 0,
            "amount_in_usd": amt_in,
            "amount_out_usd": _ZERO,
            "total_dex_fee_usd": _ZERO,
            "total_slippage_usd": _ZERO,
            "effective_cost_bps": _ZERO,
            "hops": [],
            "ptb_commands": [],
        }
    return best_route


# ---------------------------------------------------------------------------
# Component 3: Shio SIP-19 Soft-Bundle Auction vs Shared-Object PGA Optimizer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SuiAuctionContext:
    """Contention & bidding environment comparing Shio SIP-19 vs shared-object PGA."""

    competitor_count: int = 2
    competitor_aggressiveness: Decimal = _D("0.55")
    shio_available: bool = True
    shio_min_bid_usd: Decimal = _D("0.05")
    shio_max_bid_share: Decimal = _D("0.85")
    pga_revert_gas_fraction: Decimal = _D("0.80")
    pga_contention_multiplier: Decimal = _D("1.25")
    pga_max_bid_share: Decimal = _D("0.75")
    fixed_shio_bid_usd: Decimal | None = None

    def __post_init__(self) -> None:
        n = _strict_int(self.competitor_count, "competitor_count", 0, 500)
        agg = _strict_decimal(self.competitor_aggressiveness, "competitor_aggressiveness")
        if not (_ZERO <= agg <= _D("2")):
            raise SuiPtbValidationError(
                "INVALID_AGGRESSIVENESS",
                "competitor_aggressiveness must lie in [0, 2]",
            )
        shio_avail = _strict_bool(self.shio_available, "shio_available")
        shio_min = _strict_non_negative_decimal(self.shio_min_bid_usd, "shio_min_bid_usd")
        shio_max = _strict_decimal(self.shio_max_bid_share, "shio_max_bid_share")
        if not (_ZERO < shio_max < _ONE):
            raise SuiPtbValidationError("INVALID_SHIO_MAX_SHARE", "shio_max_bid_share must lie in (0, 1)")
        rev_frac = _strict_decimal(self.pga_revert_gas_fraction, "pga_revert_gas_fraction")
        if not (_ZERO <= rev_frac <= _ONE):
            raise SuiPtbValidationError("INVALID_REVERT_FRAC", "pga_revert_gas_fraction must lie in [0, 1]")
        pga_mult = _strict_positive_decimal(self.pga_contention_multiplier, "pga_contention_multiplier")
        pga_max = _strict_decimal(self.pga_max_bid_share, "pga_max_bid_share")
        if not (_ZERO < pga_max < _ONE):
            raise SuiPtbValidationError("INVALID_PGA_MAX_SHARE", "pga_max_bid_share must lie in (0, 1)")
        fixed_bid = (
            _strict_non_negative_decimal(self.fixed_shio_bid_usd, "fixed_shio_bid_usd")
            if self.fixed_shio_bid_usd is not None
            else None
        )

        object.__setattr__(self, "competitor_count", n)
        object.__setattr__(self, "competitor_aggressiveness", agg)
        object.__setattr__(self, "shio_available", shio_avail)
        object.__setattr__(self, "shio_min_bid_usd", shio_min)
        object.__setattr__(self, "shio_max_bid_share", shio_max)
        object.__setattr__(self, "pga_revert_gas_fraction", rev_frac)
        object.__setattr__(self, "pga_contention_multiplier", pga_mult)
        object.__setattr__(self, "pga_max_bid_share", pga_max)
        object.__setattr__(self, "fixed_shio_bid_usd", fixed_bid)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> SuiAuctionContext:
        _assert_three_plane_clean(raw, "auction_context")
        return cls(
            competitor_count=raw.get("competitor_count", 2),
            competitor_aggressiveness=raw.get("competitor_aggressiveness", _D("0.55")),
            shio_available=raw.get("shio_available", True),
            shio_min_bid_usd=raw.get("shio_min_bid_usd", _D("0.05")),
            shio_max_bid_share=raw.get("shio_max_bid_share", _D("0.85")),
            pga_revert_gas_fraction=raw.get("pga_revert_gas_fraction", _D("0.80")),
            pga_contention_multiplier=raw.get("pga_contention_multiplier", _D("1.25")),
            pga_max_bid_share=raw.get("pga_max_bid_share", _D("0.75")),
            fixed_shio_bid_usd=raw.get("fixed_shio_bid_usd"),
        )


def optimize_shio_vs_pga_bid(
    *,
    pre_gas_surplus_usd: Decimal | int | str,
    base_gas_spec: SuiGasSpec | Mapping[str, Any],
    sui_price_usd: Decimal | int | str,
    auction: SuiAuctionContext | Mapping[str, Any] | None = None,
    min_profit_usd: Decimal | int | str = _D("0.50"),
) -> dict[str, Any]:
    """Optimize execution channel & bid between Shio SIP-19 Soft-Bundle Auction and shared-object PGA.

    Mathematical Model (exact 60-digit Decimal Tullock contest):
      Let ``S_gross = pre_gas_surplus_usd`` and ``G_base`` be base MIST gas USD.
      Let ``S = S_gross - G_base`` be net surplus available before auction/priority bidding.

      1. **Shio SIP-19 Soft-Bundle Auction** (losing bids pay ``$0``):
         Competitive bid pressure ``K_shio = alpha * (N / (N + 1)) * S``.
         Win probability ``p_shio(B) = B / (B + K_shio)`` (or ``1`` when ``N == 0``).
         Expected net EV ``E[Pi_shio(B)] = p_shio(B) * (S - B)``.
         Unique concave global maximizer:
             ``B*_shio = sqrt(K_shio * (S + K_shio)) - K_shio``
         clamped to ``[shio_min_bid_usd, min(shio_max_bid_share * S, S - min_profit_usd)]``.

      2. **Shared-Object PGA Gas-Bid** (losing txs still pay ``r_rev * (G_base + B_pga)``):
         Total gas spend ``x = G_base + B_pga``, pressure ``K_pga = pga_mult * K_shio``.
         Expected net EV ``E[Pi_pga(x)] = (x * (S_gross - r_rev * K_pga - x)) / (x + K_pga)``.
         Unique concave global maximizer (when ``M = S_gross - r_rev * K_pga > 0``):
             ``x* = sqrt(K_pga * (M + K_pga)) - K_pga``
         mapped cleanly to exact integer ``priority_gas_price_mist``.

    Selects the channel with strictly higher positive expected net EV while honoring
    the realized win-case ``min_profit_usd`` floor.
    """
    s_gross = _strict_decimal(pre_gas_surplus_usd, "pre_gas_surplus_usd")
    g_spec = base_gas_spec if isinstance(base_gas_spec, SuiGasSpec) else SuiGasSpec.from_mapping(base_gas_spec)
    sui_px = _strict_positive_decimal(sui_price_usd, "sui_price_usd")
    ctx = (
        SuiAuctionContext()
        if auction is None
        else (auction if isinstance(auction, SuiAuctionContext) else SuiAuctionContext.from_mapping(auction))
    )
    min_prof = _strict_non_negative_decimal(min_profit_usd, "min_profit_usd")

    base_gas = compute_sui_gas_cost(g_spec, sui_px)
    g_base = base_gas["net_gas_usd"]

    with localcontext(_CTX):
        s_net = s_gross - g_base
        if s_net <= _ZERO or s_net < min_prof:
            return {
                "viable": False,
                "selected_channel": None,
                "reason_code": "INSUFFICIENT_PRE_BID_SURPLUS",
                "pre_gas_surplus_usd": _q(s_gross),
                "base_gas_usd": g_base,
                "effective_gas_usd": g_base,
                "shio_bid_usd": _ZERO,
                "shio_bid_sui": _ZERO,
                "pga_priority_gas_price_mist": 0,
                "pga_priority_cost_usd": _ZERO,
                "win_probability": _ZERO,
                "realized_net_profit_usd": _q(s_net),
                "expected_net_ev_usd": _ZERO,
                "shio_candidate": {"viable": False, "expected_net_ev_usd": _ZERO},
                "pga_candidate": {"viable": False, "expected_net_ev_usd": _ZERO},
            }

        n = ctx.competitor_count
        pressure_ratio = (
            (ctx.competitor_aggressiveness * _D(n)) / _D(n + 1) if n > 0 else _ZERO
        )

        # ---- 1. Shio SIP-19 Soft-Bundle candidate ----
        shio_viable = False
        shio_bid = _ZERO
        shio_win_prob = _ZERO
        shio_realized = _ZERO
        shio_ev = _ZERO
        if ctx.shio_available:
            shio_max_allowed = min(ctx.shio_max_bid_share * s_net, s_net - min_prof)
            if shio_max_allowed >= ctx.shio_min_bid_usd:
                if ctx.fixed_shio_bid_usd is not None:
                    raw_bid = ctx.fixed_shio_bid_usd
                elif n == 0 or pressure_ratio == _ZERO:
                    raw_bid = ctx.shio_min_bid_usd
                else:
                    k_shio = pressure_ratio * s_net
                    raw_bid = (k_shio * (s_net + k_shio)).sqrt() - k_shio
                shio_bid = _q(min(max(raw_bid, ctx.shio_min_bid_usd), shio_max_allowed))
                if n == 0 or pressure_ratio == _ZERO:
                    shio_win_prob = _ONE
                else:
                    k_shio = pressure_ratio * s_net
                    shio_win_prob = shio_bid / (shio_bid + k_shio) if (shio_bid + k_shio) > _ZERO else _ZERO
                shio_realized = _q(s_net - shio_bid)
                shio_ev = _q(shio_win_prob * shio_realized)
                shio_viable = shio_realized >= min_prof and shio_ev > _ZERO

        shio_cand = {
            "channel": CHANNEL_SHIO_SIP19,
            "viable": shio_viable,
            "bid_usd": shio_bid,
            "bid_sui": _q(shio_bid / sui_px),
            "gas_usd": g_base,
            "win_probability": _q(shio_win_prob),
            "revert_gas_loss_usd": _ZERO,  # SIP-19 soft bundles pay $0 on lost auction
            "realized_net_profit_usd": shio_realized,
            "expected_net_ev_usd": shio_ev,
        }

        # ---- 2. Shared-Object PGA candidate ----
        pga_viable = False
        pga_prio_price_mist = 0
        pga_eff_gas_usd = g_base
        pga_prio_cost_usd = _ZERO
        pga_win_prob = _ZERO
        pga_realized = _ZERO
        pga_ev = _ZERO
        pga_revert_loss_usd = _ZERO

        pga_max_extra = min(ctx.pga_max_bid_share * s_net, s_net - min_prof)
        if pga_max_extra >= _ZERO:
            if n == 0 or pressure_ratio == _ZERO:
                target_extra_usd = _ZERO
                k_pga = _ZERO
            else:
                k_pga = ctx.pga_contention_multiplier * pressure_ratio * s_net
                m_val = s_gross - ctx.pga_revert_gas_fraction * k_pga
                if m_val > _ZERO:
                    x_star = (k_pga * (m_val + k_pga)).sqrt() - k_pga
                    target_extra_usd = max(_ZERO, min(x_star - g_base, pga_max_extra))
                else:
                    target_extra_usd = _ZERO

            if target_extra_usd > _ZERO:
                extra_mist_total = (target_extra_usd / sui_px) * MIST_PER_SUI
                pga_prio_price_mist = int(
                    (extra_mist_total / _D(g_spec.computation_units)).to_integral_value(rounding=ROUND_FLOOR)
                )
            else:
                pga_prio_price_mist = 0

            pga_gas_spec = SuiGasSpec(
                computation_units=g_spec.computation_units,
                reference_gas_price_mist=g_spec.reference_gas_price_mist,
                priority_gas_price_mist=g_spec.priority_gas_price_mist + pga_prio_price_mist,
                storage_cost_mist=g_spec.storage_cost_mist,
                storage_rebate_mist=g_spec.storage_rebate_mist,
                non_refundable_storage_fee_mist=g_spec.non_refundable_storage_fee_mist,
                gas_budget_multiplier=g_spec.gas_budget_multiplier,
            )
            try:
                pga_gas_info = compute_sui_gas_cost(pga_gas_spec, sui_px)
                pga_eff_gas_usd = pga_gas_info["net_gas_usd"]
                pga_prio_cost_usd = _q(pga_eff_gas_usd - g_base)
                if n == 0 or k_pga == _ZERO:
                    pga_win_prob = _ONE
                else:
                    pga_win_prob = pga_eff_gas_usd / (pga_eff_gas_usd + k_pga)
                pga_realized = _q(s_gross - pga_eff_gas_usd)
                pga_revert_loss_usd = _q(ctx.pga_revert_gas_fraction * pga_eff_gas_usd)
                pga_ev = _q(pga_win_prob * pga_realized - (_ONE - pga_win_prob) * pga_revert_loss_usd)
                pga_viable = pga_realized >= min_prof and pga_ev > _ZERO
            except SuiPtbValidationError:
                pga_viable = False

        pga_cand = {
            "channel": CHANNEL_SHARED_OBJECT_PGA,
            "viable": pga_viable,
            "priority_gas_price_mist": pga_prio_price_mist,
            "priority_cost_usd": pga_prio_cost_usd,
            "gas_usd": pga_eff_gas_usd,
            "win_probability": _q(pga_win_prob),
            "revert_gas_loss_usd": pga_revert_loss_usd,
            "realized_net_profit_usd": pga_realized,
            "expected_net_ev_usd": pga_ev,
        }

        # Select strictly highest positive EV channel (Shio tie-breaker on exact equality due to $0 revert risk)
        if not shio_viable and not pga_viable:
            return {
                "viable": False,
                "selected_channel": None,
                "reason_code": "NO_POSITIVE_EV_AUCTION_CHANNEL",
                "pre_gas_surplus_usd": _q(s_gross),
                "base_gas_usd": g_base,
                "effective_gas_usd": g_base,
                "shio_bid_usd": _ZERO,
                "shio_bid_sui": _ZERO,
                "pga_priority_gas_price_mist": 0,
                "pga_priority_cost_usd": _ZERO,
                "win_probability": _ZERO,
                "realized_net_profit_usd": _q(s_net),
                "expected_net_ev_usd": _ZERO,
                "shio_candidate": shio_cand,
                "pga_candidate": pga_cand,
            }

        if shio_viable and (not pga_viable or shio_ev >= pga_ev):
            return {
                "viable": True,
                "selected_channel": CHANNEL_SHIO_SIP19,
                "reason_code": "OK_SHIO_SIP19",
                "pre_gas_surplus_usd": _q(s_gross),
                "base_gas_usd": g_base,
                "effective_gas_usd": g_base,
                "shio_bid_usd": shio_bid,
                "shio_bid_sui": _q(shio_bid / sui_px),
                "pga_priority_gas_price_mist": 0,
                "pga_priority_cost_usd": _ZERO,
                "win_probability": _q(shio_win_prob),
                "realized_net_profit_usd": shio_realized,
                "expected_net_ev_usd": shio_ev,
                "shio_candidate": shio_cand,
                "pga_candidate": pga_cand,
            }

        return {
            "viable": True,
            "selected_channel": CHANNEL_SHARED_OBJECT_PGA,
            "reason_code": "OK_SHARED_OBJECT_PGA",
            "pre_gas_surplus_usd": _q(s_gross),
            "base_gas_usd": g_base,
            "effective_gas_usd": pga_eff_gas_usd,
            "shio_bid_usd": _ZERO,
            "shio_bid_sui": _ZERO,
            "pga_priority_gas_price_mist": pga_prio_price_mist,
            "pga_priority_cost_usd": pga_prio_cost_usd,
            "win_probability": _q(pga_win_prob),
            "realized_net_profit_usd": pga_realized,
            "expected_net_ev_usd": pga_ev,
            "shio_candidate": shio_cand,
            "pga_candidate": pga_cand,
        }


# ---------------------------------------------------------------------------
# Component 4: Two-Way Instant-Unstake LST PTB Arbitrage Engine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SuiLstArbOpportunity:
    """Two-way instant-unstake / mint Sui LST parity arbitrage opportunity."""

    opportunity_id: str
    lst_symbol: str
    dex_venue: str
    pool_id: str
    fair_nav_sui_per_lst: Decimal
    dex_spot_sui_per_lst: Decimal
    dex_liquidity_sui: Decimal
    sui_price_usd: Decimal
    timestamp_ms: int
    dex_fee_bps: Decimal | None = None
    impact_coeff: Decimal = _ONE
    unstake_fee_bps: Decimal | None = None
    mint_fee_bps: Decimal | None = None
    instant_unstake_buffer_sui: Decimal | None = None
    max_borrow_sui: Decimal = _D("500000")
    max_pool_utilization: Decimal = _D("0.25")
    min_profit_usd: Decimal = _D("0.50")
    gas_spec: SuiGasSpec | None = None
    auction_context: SuiAuctionContext | None = None

    def __post_init__(self) -> None:
        oid = _strict_identifier(self.opportunity_id, "opportunity_id")
        lst = _resolve_lst_spec(self.lst_symbol)
        dex = _resolve_dex_spec(self.dex_venue, require_lst_arb=True)
        pid = _strict_identifier(self.pool_id, "pool_id")
        nav = _strict_positive_decimal(self.fair_nav_sui_per_lst, "fair_nav_sui_per_lst")
        spot = _strict_positive_decimal(self.dex_spot_sui_per_lst, "dex_spot_sui_per_lst")
        liq = _strict_positive_decimal(self.dex_liquidity_sui, "dex_liquidity_sui")
        sui_px = _strict_positive_decimal(self.sui_price_usd, "sui_price_usd")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        dex_fee = (
            _strict_non_negative_decimal(self.dex_fee_bps, "dex_fee_bps")
            if self.dex_fee_bps is not None
            else dex.default_fee_bps
        )
        if dex_fee >= _BPS:
            raise SuiPtbValidationError("INVALID_DEX_FEE", "dex_fee_bps must be < 10000")
        k_imp = _strict_positive_decimal(self.impact_coeff, "impact_coeff")
        u_fee = (
            _strict_non_negative_decimal(self.unstake_fee_bps, "unstake_fee_bps")
            if self.unstake_fee_bps is not None
            else lst.default_instant_unstake_fee_bps
        )
        if u_fee >= _BPS:
            raise SuiPtbValidationError("INVALID_UNSTAKE_FEE", "unstake_fee_bps must be < 10000")
        m_fee = (
            _strict_non_negative_decimal(self.mint_fee_bps, "mint_fee_bps")
            if self.mint_fee_bps is not None
            else lst.default_mint_fee_bps
        )
        if m_fee >= _BPS:
            raise SuiPtbValidationError("INVALID_MINT_FEE", "mint_fee_bps must be < 10000")
        buf = (
            _strict_non_negative_decimal(self.instant_unstake_buffer_sui, "instant_unstake_buffer_sui")
            if self.instant_unstake_buffer_sui is not None
            else None
        )
        max_b = _strict_positive_decimal(self.max_borrow_sui, "max_borrow_sui")
        max_util = _strict_decimal(self.max_pool_utilization, "max_pool_utilization")
        if not (_ZERO < max_util <= _ONE):
            raise SuiPtbValidationError("INVALID_POOL_UTIL", "max_pool_utilization must lie in (0, 1]")
        min_p = _strict_non_negative_decimal(self.min_profit_usd, "min_profit_usd")

        g_spec = (
            self.gas_spec
            if isinstance(self.gas_spec, SuiGasSpec)
            else (SuiGasSpec.from_mapping(self.gas_spec) if isinstance(self.gas_spec, Mapping) else SuiGasSpec())
        )
        a_ctx = (
            self.auction_context
            if isinstance(self.auction_context, SuiAuctionContext)
            else (
                SuiAuctionContext.from_mapping(self.auction_context)
                if isinstance(self.auction_context, Mapping)
                else SuiAuctionContext()
            )
        )

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "lst_symbol", lst.symbol)
        object.__setattr__(self, "dex_venue", dex.slug)
        object.__setattr__(self, "pool_id", pid)
        object.__setattr__(self, "fair_nav_sui_per_lst", nav)
        object.__setattr__(self, "dex_spot_sui_per_lst", spot)
        object.__setattr__(self, "dex_liquidity_sui", liq)
        object.__setattr__(self, "sui_price_usd", sui_px)
        object.__setattr__(self, "timestamp_ms", ts)
        object.__setattr__(self, "dex_fee_bps", dex_fee)
        object.__setattr__(self, "impact_coeff", k_imp)
        object.__setattr__(self, "unstake_fee_bps", u_fee)
        object.__setattr__(self, "mint_fee_bps", m_fee)
        object.__setattr__(self, "instant_unstake_buffer_sui", buf)
        object.__setattr__(self, "max_borrow_sui", max_b)
        object.__setattr__(self, "max_pool_utilization", max_util)
        object.__setattr__(self, "min_profit_usd", min_p)
        object.__setattr__(self, "gas_spec", g_spec)
        object.__setattr__(self, "auction_context", a_ctx)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> SuiLstArbOpportunity:
        _assert_three_plane_clean(raw, "sui_lst_opportunity")
        required = (
            "opportunity_id",
            "lst_symbol",
            "dex_venue",
            "pool_id",
            "fair_nav_sui_per_lst",
            "dex_spot_sui_per_lst",
            "dex_liquidity_sui",
            "sui_price_usd",
            "timestamp_ms",
        )
        missing = [k for k in required if k not in raw]
        if missing:
            raise SuiPtbValidationError(
                "MISSING_LST_FIELDS",
                f"LST opportunity missing required field(s): {', '.join(missing)}",
            )
        return cls(
            opportunity_id=raw["opportunity_id"],
            lst_symbol=raw["lst_symbol"],
            dex_venue=raw["dex_venue"],
            pool_id=raw["pool_id"],
            fair_nav_sui_per_lst=raw["fair_nav_sui_per_lst"],
            dex_spot_sui_per_lst=raw["dex_spot_sui_per_lst"],
            dex_liquidity_sui=raw["dex_liquidity_sui"],
            sui_price_usd=raw["sui_price_usd"],
            timestamp_ms=raw["timestamp_ms"],
            dex_fee_bps=raw.get("dex_fee_bps"),
            impact_coeff=raw.get("impact_coeff", _ONE),
            unstake_fee_bps=raw.get("unstake_fee_bps"),
            mint_fee_bps=raw.get("mint_fee_bps"),
            instant_unstake_buffer_sui=raw.get("instant_unstake_buffer_sui"),
            max_borrow_sui=raw.get("max_borrow_sui", _D("500000")),
            max_pool_utilization=raw.get("max_pool_utilization", _D("0.25")),
            min_profit_usd=raw.get("min_profit_usd", _D("0.50")),
            gas_spec=raw.get("gas_spec"),
            auction_context=raw.get("auction_context"),
        )


def _default_sui_flash_pools() -> tuple[SuiFlashPoolQuote, ...]:
    return (
        SuiFlashPoolQuote(FLASH_DEEPBOOK_V3, "deepbook_v3_sui_usdc", "SUI", _D("2000000"), _D("0"), "base"),
        SuiFlashPoolQuote(FLASH_DEEPBOOK_V3, "deepbook_v3_sui_usdc", "USDC", _D("5000000"), _D("0"), "quote"),
        SuiFlashPoolQuote(FLASH_DEEPBOOK_V3, "deepbook_v3_usdb_usdc", "USDB", _D("1500000"), _D("0"), "base"),
        SuiFlashPoolQuote(FLASH_NAVI, "navi_sui_reserve", "SUI", _D("3000000"), NAVI_FLASH_FEE_BPS, "base"),
        SuiFlashPoolQuote(FLASH_NAVI, "navi_usdc_reserve", "USDC", _D("6000000"), NAVI_FLASH_FEE_BPS, "base"),
        SuiFlashPoolQuote(FLASH_SCALLOP, "scallop_sui_market", "SUI", _D("4000000"), SCALLOP_FLASH_FEE_BPS, "base"),
        SuiFlashPoolQuote(FLASH_SCALLOP, "scallop_usdc_market", "USDC", _D("8000000"), SCALLOP_FLASH_FEE_BPS, "base"),
    )


def _skip_lst_result(
    opp: SuiLstArbOpportunity,
    lst_spec: SuiLstProtocolSpec,
    direction: str,
    raw_spread_bps: Decimal,
    reason_code: str,
) -> dict[str, Any]:
    return {
        "opportunity_id": opp.opportunity_id,
        "strategy_kind": "lst_instant_arb",
        "lst_symbol": opp.lst_symbol,
        "lst_protocol": lst_spec.protocol,
        "lst_tvl_usd": lst_spec.verified_tvl_usd,
        "dex_venue": opp.dex_venue,
        "pool_id": opp.pool_id,
        "direction": direction,
        "action": ACTION_SKIP,
        "executable": False,
        "reason_code": reason_code,
        "contracts_deployed": CONTRACTS_DEPLOYED_REQUIRED,
        "flash_provider": None,
        "flash_pool_id": None,
        "used_flash_fallback": False,
        "execution_channel": None,
        "optimal_borrow_sui": _ZERO,
        "optimal_borrow_usd": _ZERO,
        "raw_spread_bps": _q(raw_spread_bps),
        "gross_profit_usd": _ZERO,
        "dex_fee_usd": _ZERO,
        "price_impact_usd": _ZERO,
        "unstake_fee_usd": _ZERO,
        "mint_fee_usd": _ZERO,
        "flash_loan_fee_usd": _ZERO,
        "total_fees_usd": _ZERO,
        "gas_usd": _ZERO,
        "shio_bid_usd": _ZERO,
        "net_profit_usd": _ZERO,
        "net_profit_sui": _ZERO,
        "expected_net_ev_usd": _ZERO,
        "win_probability": _ZERO,
        "ptb_plan": None,
    }


def plan_sui_lst_instant_arb(
    opportunity: SuiLstArbOpportunity | Mapping[str, Any],
    *,
    now_ms: int,
    flash_pools: Sequence[SuiFlashPoolQuote | Mapping[str, Any]] | None = None,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
) -> dict[str, Any]:
    """Plan an optimal zero-contract Sui PTB two-way instant-unstake LST arbitrage.

    Exact concave size solver in 60-digit Decimal:
      - **Discount leg** (``P_spot < P_nav``):
        ``0% DeepBook flash SUI -> buy discounted LST -> instant unstake -> repay -> keep net SUI``
        ``g = P_nav / P_spot - 1``
        ``e = g - f_dex*(1+g) - f_unstake*(1-f_dex)*(1+g) - f_flash``
        ``c = k_imp * (1+g) / D_sui``
        ``Q*_unc = e / (2*c)``
      - **Premium leg** (``P_spot > P_nav``):
        ``0% DeepBook flash SUI -> stake/mint LST at NAV -> sell premium LST -> repay -> keep net SUI``
        ``g = P_spot / P_nav - 1``
        ``e = g - f_mint*(1+g) - f_dex*(1-f_mint)*(1+g) - f_flash``
        ``c = k_imp * (1-f_mint) * (1+g) / D_sui``
        ``Q*_unc = e / (2*c)``

    Exact additive PnL conservation:
        ``gross_profit_usd - total_fees_usd - gas_usd - shio_bid_usd == net_profit_usd``
    """
    opp = (
        opportunity
        if isinstance(opportunity, SuiLstArbOpportunity)
        else SuiLstArbOpportunity.from_mapping(opportunity)
    )
    lst_spec = SUI_LST_SPECS[opp.lst_symbol]
    dex_spec = SUI_DEX_SPECS[opp.dex_venue]
    fresh_ok, _age_ms, fresh_code = _validate_freshness(opp.timestamp_ms, now_ms, max_age_ms)

    with localcontext(_CTX):
        p_nav = opp.fair_nav_sui_per_lst
        p_spot = opp.dex_spot_sui_per_lst
        if p_spot < p_nav:
            direction = DIR_DISCOUNT_BUY_INSTANT_UNSTAKE
            g = (p_nav / p_spot) - _ONE
            raw_spread_bps = g * _BPS
        elif p_spot > p_nav:
            direction = DIR_PREMIUM_MINT_SELL
            g = (p_spot / p_nav) - _ONE
            raw_spread_bps = g * _BPS
        else:
            direction = DIR_NO_ARB_PARITY
            g = _ZERO
            raw_spread_bps = _ZERO

    if not fresh_ok:
        return _skip_lst_result(opp, lst_spec, direction, raw_spread_bps, fresh_code)
    if direction == DIR_NO_ARB_PARITY:
        return _skip_lst_result(opp, lst_spec, direction, raw_spread_bps, "NO_SPREAD_AT_PARITY")

    pools = (
        _default_sui_flash_pools()
        if flash_pools is None
        else tuple(
            p if isinstance(p, SuiFlashPoolQuote) else SuiFlashPoolQuote.from_mapping(p)
            for p in flash_pools
        )
    )
    sui_flash_pools = [p for p in pools if p.asset == "SUI" and p.is_active and p.available_amount > _ZERO]
    if not sui_flash_pools:
        return _skip_lst_result(opp, lst_spec, direction, raw_spread_bps, "INSUFFICIENT_FLASH_LOAN_LIQUIDITY")

    assert opp.gas_spec is not None and opp.auction_context is not None

    with localcontext(_CTX):
        f_dex = opp.dex_fee_bps / _BPS  # type: ignore[operator]
        f_unstake = opp.unstake_fee_bps / _BPS  # type: ignore[operator]
        f_mint = opp.mint_fee_bps / _BPS  # type: ignore[operator]
        d_sui = opp.dex_liquidity_sui
        sui_px = opp.sui_price_usd

        # Physical/protocol size cap before flash-loan pool cap
        size_cap = min(opp.max_borrow_sui, opp.max_pool_utilization * d_sui)
        if direction == DIR_DISCOUNT_BUY_INSTANT_UNSTAKE and opp.instant_unstake_buffer_sui is not None:
            if opp.instant_unstake_buffer_sui <= _ZERO:
                return _skip_lst_result(
                    opp, lst_spec, direction, raw_spread_bps, "INSUFFICIENT_INSTANT_UNSTAKE_BUFFER"
                )
            denom = (_ONE - f_dex) * (_ONE + g)
            buf_cap = opp.instant_unstake_buffer_sui / denom if denom > _ZERO else _ZERO
            size_cap = min(size_cap, buf_cap)

        if size_cap <= _ZERO:
            return _skip_lst_result(
                opp, lst_spec, direction, raw_spread_bps, "INSUFFICIENT_INSTANT_UNSTAKE_BUFFER"
            )

        # Evaluate each candidate flash pool (DeepBook V3 0% evaluated alongside Scallop/NAVI fallback)
        best_eval: dict[str, Any] | None = None
        best_rank: tuple[Decimal, int, Decimal, str] | None = None
        any_positive_linear_edge = False

        for fp in sui_flash_pools:
            f_flash = fp.fee_bps / _BPS
            if direction == DIR_DISCOUNT_BUY_INSTANT_UNSTAKE:
                e_rate = g - f_dex * (_ONE + g) - f_unstake * (_ONE - f_dex) * (_ONE + g) - f_flash
                c_quad = (opp.impact_coeff * (_ONE + g)) / d_sui
            else:
                e_rate = g - f_mint * (_ONE + g) - f_dex * (_ONE - f_mint) * (_ONE + g) - f_flash
                c_quad = (opp.impact_coeff * (_ONE - f_mint) * (_ONE + g)) / d_sui

            if e_rate <= _ZERO:
                continue
            any_positive_linear_edge = True

            q_unc = e_rate / (_TWO * c_quad)
            q_opt = _q(min(q_unc, size_cap, fp.available_amount))
            if q_opt <= _ZERO:
                continue

            gross_sui = g * q_opt
            if direction == DIR_DISCOUNT_BUY_INSTANT_UNSTAKE:
                dex_fee_sui = f_dex * (_ONE + g) * q_opt
                unstake_fee_sui = f_unstake * (_ONE - f_dex) * (_ONE + g) * q_opt
                mint_fee_sui = _ZERO
            else:
                mint_fee_sui = f_mint * (_ONE + g) * q_opt
                dex_fee_sui = f_dex * (_ONE - f_mint) * (_ONE + g) * q_opt
                unstake_fee_sui = _ZERO

            impact_sui = c_quad * q_opt * q_opt
            flash_fee_sui = f_flash * q_opt

            gross_usd = _q(gross_sui * sui_px)
            dex_fee_usd = _q(dex_fee_sui * sui_px)
            impact_usd = _q(impact_sui * sui_px)
            unstake_fee_usd = _q(unstake_fee_sui * sui_px)
            mint_fee_usd = _q(mint_fee_sui * sui_px)
            flash_fee_usd = _q(flash_fee_sui * sui_px)
            total_fees_usd = dex_fee_usd + impact_usd + unstake_fee_usd + mint_fee_usd + flash_fee_usd
            pre_gas_surplus_usd = gross_usd - total_fees_usd

            auction_res = optimize_shio_vs_pga_bid(
                pre_gas_surplus_usd=pre_gas_surplus_usd,
                base_gas_spec=opp.gas_spec,
                sui_price_usd=sui_px,
                auction=opp.auction_context,
                min_profit_usd=opp.min_profit_usd,
            )
            if not auction_res["viable"]:
                continue

            gas_usd = auction_res["effective_gas_usd"]
            shio_bid_usd = auction_res["shio_bid_usd"]
            net_usd = gross_usd - total_fees_usd - gas_usd - shio_bid_usd
            if net_usd < opp.min_profit_usd:
                continue

            is_non_deepbook = 0 if fp.provider == FLASH_DEEPBOOK_V3 else 1
            rank = (-auction_res["expected_net_ev_usd"], is_non_deepbook, fp.fee_bps, fp.pool_id)
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_eval = {
                    "fp": fp,
                    "q_opt": q_opt,
                    "q_unc": _q(q_unc),
                    "flash_fee_sui": _q(flash_fee_sui),
                    "gross_usd": gross_usd,
                    "dex_fee_usd": dex_fee_usd,
                    "impact_usd": impact_usd,
                    "unstake_fee_usd": unstake_fee_usd,
                    "mint_fee_usd": mint_fee_usd,
                    "flash_fee_usd": flash_fee_usd,
                    "total_fees_usd": total_fees_usd,
                    "gas_usd": gas_usd,
                    "shio_bid_usd": shio_bid_usd,
                    "net_usd": net_usd,
                    "net_sui": _q(net_usd / sui_px),
                    "auction_res": auction_res,
                }

    if not any_positive_linear_edge:
        return _skip_lst_result(opp, lst_spec, direction, raw_spread_bps, "INSIDE_FEE_BAND")
    if best_eval is None:
        return _skip_lst_result(opp, lst_spec, direction, raw_spread_bps, "BELOW_MIN_PROFIT")

    fp = best_eval["fp"]
    auction_res = best_eval["auction_res"]
    q_opt = best_eval["q_opt"]

    # Build explicit zero-contract PTB Move-call sequence
    if direction == DIR_DISCOUNT_BUY_INSTANT_UNSTAKE:
        middle_cmds = [
            PtbCommandSpec(
                kind="MoveCall",
                package=dex_spec.package_tag,
                module=dex_spec.module,
                function=dex_spec.swap_fn,
                type_arguments=("0x2::sui::SUI", lst_spec.coin_type_tag),
                arguments=(f"SharedObject({opp.pool_id})", "Result(coin_flash_borrowed)"),
                produces_handles=(f"coin_{opp.lst_symbol.lower()}",),
                consumes_handles=("coin_flash_borrowed",),
                shared_objects=(opp.pool_id,),
                label=f"buy_discounted_{opp.lst_symbol}_on_{opp.dex_venue}",
            ),
            PtbCommandSpec(
                kind="MoveCall",
                package=lst_spec.package_tag,
                module=lst_spec.module,
                function=lst_spec.instant_unstake_fn,
                type_arguments=(lst_spec.coin_type_tag, "0x2::sui::SUI"),
                arguments=(
                    "SharedObject(0x5::sui_system_state)",
                    f"SharedObject({lst_spec.protocol.lower()}_staking_pool)",
                    f"Result(coin_{opp.lst_symbol.lower()})",
                ),
                produces_handles=("working_proceeds_coin",),
                consumes_handles=(f"coin_{opp.lst_symbol.lower()}",),
                shared_objects=("0x5::sui_system_state", f"{lst_spec.protocol.lower()}_staking_pool"),
                label=f"instant_unstake_{opp.lst_symbol}_to_sui",
            ),
        ]
        strat_kind = "lst_discount_arb"
    else:
        middle_cmds = [
            PtbCommandSpec(
                kind="MoveCall",
                package=lst_spec.package_tag,
                module=lst_spec.module,
                function=lst_spec.mint_fn,
                type_arguments=("0x2::sui::SUI", lst_spec.coin_type_tag),
                arguments=(
                    "SharedObject(0x5::sui_system_state)",
                    f"SharedObject({lst_spec.protocol.lower()}_staking_pool)",
                    "Result(coin_flash_borrowed)",
                ),
                produces_handles=(f"coin_{opp.lst_symbol.lower()}",),
                consumes_handles=("coin_flash_borrowed",),
                shared_objects=("0x5::sui_system_state", f"{lst_spec.protocol.lower()}_staking_pool"),
                label=f"stake_mint_{opp.lst_symbol}_at_nav",
            ),
            PtbCommandSpec(
                kind="MoveCall",
                package=dex_spec.package_tag,
                module=dex_spec.module,
                function=dex_spec.swap_fn,
                type_arguments=(lst_spec.coin_type_tag, "0x2::sui::SUI"),
                arguments=(f"SharedObject({opp.pool_id})", f"Result(coin_{opp.lst_symbol.lower()})"),
                produces_handles=("working_proceeds_coin",),
                consumes_handles=(f"coin_{opp.lst_symbol.lower()}",),
                shared_objects=(opp.pool_id,),
                label=f"sell_premium_{opp.lst_symbol}_on_{opp.dex_venue}",
            ),
        ]
        strat_kind = "lst_premium_arb"

    eff_gas_spec = SuiGasSpec(
        computation_units=opp.gas_spec.computation_units,
        reference_gas_price_mist=opp.gas_spec.reference_gas_price_mist,
        priority_gas_price_mist=(
            opp.gas_spec.priority_gas_price_mist + auction_res["pga_priority_gas_price_mist"]
        ),
        storage_cost_mist=opp.gas_spec.storage_cost_mist,
        storage_rebate_mist=opp.gas_spec.storage_rebate_mist,
        non_refundable_storage_fee_mist=opp.gas_spec.non_refundable_storage_fee_mist,
        gas_budget_multiplier=opp.gas_spec.gas_budget_multiplier,
    )
    ptb_plan = build_sui_ptb_plan(
        plan_id=f"ptb_{opp.opportunity_id}",
        strategy_kind=strat_kind,
        middle_commands=middle_cmds,
        flash_provider=fp.provider,
        flash_asset="SUI",
        flash_amount=q_opt,
        flash_fee_amount=best_eval["flash_fee_sui"],
        flash_pool_id=fp.pool_id,
        flash_side=fp.side,
        profit_asset="SUI",
        min_profit_amount=_q(opp.min_profit_usd / opp.sui_price_usd),
        shio_bid_sui=auction_res["shio_bid_sui"],
        gas_spec=eff_gas_spec,
        sui_price_usd=opp.sui_price_usd,
    )

    return {
        "opportunity_id": opp.opportunity_id,
        "strategy_kind": strat_kind,
        "lst_symbol": opp.lst_symbol,
        "lst_protocol": lst_spec.protocol,
        "lst_tvl_usd": lst_spec.verified_tvl_usd,
        "dex_venue": opp.dex_venue,
        "pool_id": opp.pool_id,
        "direction": direction,
        "action": ACTION_EXECUTE_PTB,
        "executable": True,
        "reason_code": "OK",
        "contracts_deployed": CONTRACTS_DEPLOYED_REQUIRED,
        "flash_provider": fp.provider,
        "flash_pool_id": fp.pool_id,
        "flash_fee_bps": fp.fee_bps,
        "used_flash_fallback": fp.provider != FLASH_DEEPBOOK_V3,
        "execution_channel": auction_res["selected_channel"],
        "optimal_borrow_sui": q_opt,
        "unconstrained_optimal_borrow_sui": best_eval["q_unc"],
        "optimal_borrow_usd": _q(q_opt * opp.sui_price_usd),
        "raw_spread_bps": _q(raw_spread_bps),
        "gross_profit_usd": best_eval["gross_usd"],
        "dex_fee_usd": best_eval["dex_fee_usd"],
        "price_impact_usd": best_eval["impact_usd"],
        "unstake_fee_usd": best_eval["unstake_fee_usd"],
        "mint_fee_usd": best_eval["mint_fee_usd"],
        "flash_loan_fee_usd": best_eval["flash_fee_usd"],
        "total_fees_usd": best_eval["total_fees_usd"],
        "gas_usd": best_eval["gas_usd"],
        "shio_bid_usd": best_eval["shio_bid_usd"],
        "net_profit_usd": best_eval["net_usd"],
        "net_profit_sui": best_eval["net_sui"],
        "expected_net_ev_usd": auction_res["expected_net_ev_usd"],
        "win_probability": auction_res["win_probability"],
        "auction_analysis": auction_res,
        "ptb_plan": ptb_plan,
    }


# ---------------------------------------------------------------------------
# Component 5: 5-Protocol Sui Lending & CDP Liquidation + Bucket V2 USDB Arb
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FluidTickSpec:
    """Single Fluid Sui debt-to-collateral tick inside a tick-batch liquidation PTB."""

    tick_id: str
    health_factor: Decimal
    collateral_value_usd: Decimal
    debt_value_usd: Decimal
    positions_in_tick: int = 1

    def __post_init__(self) -> None:
        tid = _strict_identifier(self.tick_id, "tick_id")
        hf = _strict_positive_decimal(self.health_factor, "health_factor")
        col = _strict_positive_decimal(self.collateral_value_usd, "collateral_value_usd")
        debt = _strict_positive_decimal(self.debt_value_usd, "debt_value_usd")
        cnt = _strict_int(self.positions_in_tick, "positions_in_tick", 1, 10_000)
        object.__setattr__(self, "tick_id", tid)
        object.__setattr__(self, "health_factor", hf)
        object.__setattr__(self, "collateral_value_usd", col)
        object.__setattr__(self, "debt_value_usd", debt)
        object.__setattr__(self, "positions_in_tick", cnt)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> FluidTickSpec:
        _assert_three_plane_clean(raw, "fluid_tick")
        for req in ("tick_id", "health_factor", "collateral_value_usd", "debt_value_usd"):
            if req not in raw:
                raise SuiPtbValidationError("MISSING_FLUID_TICK_FIELD", f"Missing required field {req!r}")
        return cls(
            tick_id=raw["tick_id"],
            health_factor=raw["health_factor"],
            collateral_value_usd=raw["collateral_value_usd"],
            debt_value_usd=raw["debt_value_usd"],
            positions_in_tick=raw.get("positions_in_tick", 1),
        )


@dataclass(frozen=True)
class SuiLiquidationOpportunity:
    """Sui lending or CDP liquidation opportunity across Current, Suilend, NAVI, Fluid Sui, Bucket V2."""

    opportunity_id: str
    protocol: str
    collateral_asset: str
    debt_asset: str
    debt_asset_price_usd: Decimal
    health_factor: Decimal
    collateral_value_usd: Decimal
    debt_value_usd: Decimal
    sui_price_usd: Decimal
    timestamp_ms: int
    close_factor: Decimal | None = None
    liquidation_bonus_bps: Decimal | None = None
    treasury_bonus_split_share: Decimal | None = None
    ticks: tuple[FluidTickSpec, ...] = ()
    per_tick_computation_units: int = 450
    bucket_mode: str = BUCKET_MODE_AUTO
    stability_pool_usdb: Decimal = _ZERO
    sp_gas_compensation_usd: Decimal = _D("5.00")
    sp_keeper_bonus_bps: Decimal = _D("50")
    max_unwind_hops: int = MAX_UNWIND_HOPS
    min_profit_usd: Decimal = _D("1.00")
    gas_spec: SuiGasSpec | None = None
    auction_context: SuiAuctionContext | None = None

    def __post_init__(self) -> None:
        oid = _strict_identifier(self.opportunity_id, "opportunity_id")
        proto = _resolve_lending_spec(self.protocol)
        col = _strict_identifier(self.collateral_asset, "collateral_asset")
        debt = _strict_identifier(self.debt_asset, "debt_asset")
        debt_px = _strict_positive_decimal(self.debt_asset_price_usd, "debt_asset_price_usd")
        hf = _strict_positive_decimal(self.health_factor, "health_factor")
        col_usd = _strict_positive_decimal(self.collateral_value_usd, "collateral_value_usd")
        debt_usd = _strict_positive_decimal(self.debt_value_usd, "debt_value_usd")
        sui_px = _strict_positive_decimal(self.sui_price_usd, "sui_price_usd")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        if self.close_factor is not None:
            cf = _strict_decimal(self.close_factor, "close_factor")
            if not (_ZERO < cf <= _ONE):
                raise SuiPtbValidationError("INVALID_CLOSE_FACTOR", "close_factor must lie in (0, 1]")
        else:
            cf = proto.deep_close_factor if hf < proto.deep_hf_threshold else proto.standard_close_factor

        bonus = (
            _strict_positive_decimal(self.liquidation_bonus_bps, "liquidation_bonus_bps")
            if self.liquidation_bonus_bps is not None
            else proto.default_liquidation_bonus_bps
        )
        if bonus > _D("5000"):
            raise SuiPtbValidationError("INVALID_LIQ_BONUS", "liquidation_bonus_bps must be <= 5000")

        tsplit = (
            _strict_decimal(self.treasury_bonus_split_share, "treasury_bonus_split_share")
            if self.treasury_bonus_split_share is not None
            else proto.default_treasury_split_share
        )
        if not (_ZERO <= tsplit < _ONE):
            raise SuiPtbValidationError(
                "INVALID_TREASURY_SPLIT", "treasury_bonus_split_share must lie in [0, 1)"
            )

        parsed_ticks = tuple(
            t if isinstance(t, FluidTickSpec) else FluidTickSpec.from_mapping(t)
            for t in self.ticks
        )
        per_tick_cu = _strict_int(self.per_tick_computation_units, "per_tick_computation_units", 1)

        b_mode = _strict_str(self.bucket_mode, "bucket_mode").lower()
        if b_mode not in (BUCKET_MODE_AUTO, BUCKET_MODE_DIRECT, BUCKET_MODE_STABILITY_POOL):
            raise SuiPtbValidationError(
                "INVALID_BUCKET_MODE",
                f"bucket_mode must be auto/direct_liquidation/stability_pool, got {b_mode!r}",
            )
        sp_usdb = _strict_non_negative_decimal(self.stability_pool_usdb, "stability_pool_usdb")
        sp_comp = _strict_non_negative_decimal(self.sp_gas_compensation_usd, "sp_gas_compensation_usd")
        sp_bps = _strict_non_negative_decimal(self.sp_keeper_bonus_bps, "sp_keeper_bonus_bps")
        if sp_bps >= _BPS:
            raise SuiPtbValidationError("INVALID_SP_KEEPER_BPS", "sp_keeper_bonus_bps must be < 10000")

        max_h = _strict_int(self.max_unwind_hops, "max_unwind_hops", 1, MAX_UNWIND_HOPS)
        min_p = _strict_non_negative_decimal(self.min_profit_usd, "min_profit_usd")

        g_spec = (
            self.gas_spec
            if isinstance(self.gas_spec, SuiGasSpec)
            else (SuiGasSpec.from_mapping(self.gas_spec) if isinstance(self.gas_spec, Mapping) else SuiGasSpec())
        )
        a_ctx = (
            self.auction_context
            if isinstance(self.auction_context, SuiAuctionContext)
            else (
                SuiAuctionContext.from_mapping(self.auction_context)
                if isinstance(self.auction_context, Mapping)
                else SuiAuctionContext()
            )
        )

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "protocol", proto.slug)
        object.__setattr__(self, "collateral_asset", col)
        object.__setattr__(self, "debt_asset", debt)
        object.__setattr__(self, "debt_asset_price_usd", debt_px)
        object.__setattr__(self, "health_factor", hf)
        object.__setattr__(self, "collateral_value_usd", col_usd)
        object.__setattr__(self, "debt_value_usd", debt_usd)
        object.__setattr__(self, "sui_price_usd", sui_px)
        object.__setattr__(self, "timestamp_ms", ts)
        object.__setattr__(self, "close_factor", cf)
        object.__setattr__(self, "liquidation_bonus_bps", bonus)
        object.__setattr__(self, "treasury_bonus_split_share", tsplit)
        object.__setattr__(self, "ticks", parsed_ticks)
        object.__setattr__(self, "per_tick_computation_units", per_tick_cu)
        object.__setattr__(self, "bucket_mode", b_mode)
        object.__setattr__(self, "stability_pool_usdb", sp_usdb)
        object.__setattr__(self, "sp_gas_compensation_usd", sp_comp)
        object.__setattr__(self, "sp_keeper_bonus_bps", sp_bps)
        object.__setattr__(self, "max_unwind_hops", max_h)
        object.__setattr__(self, "min_profit_usd", min_p)
        object.__setattr__(self, "gas_spec", g_spec)
        object.__setattr__(self, "auction_context", a_ctx)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> SuiLiquidationOpportunity:
        _assert_three_plane_clean(raw, "sui_liquidation_opportunity")
        required = (
            "opportunity_id",
            "protocol",
            "collateral_asset",
            "debt_asset",
            "health_factor",
            "collateral_value_usd",
            "debt_value_usd",
            "sui_price_usd",
            "timestamp_ms",
        )
        missing = [k for k in required if k not in raw]
        if missing:
            raise SuiPtbValidationError(
                "MISSING_LIQ_FIELDS",
                f"Liquidation opportunity missing required field(s): {', '.join(missing)}",
            )
        return cls(
            opportunity_id=raw["opportunity_id"],
            protocol=raw["protocol"],
            collateral_asset=raw["collateral_asset"],
            debt_asset=raw["debt_asset"],
            debt_asset_price_usd=raw.get("debt_asset_price_usd", _ONE),
            health_factor=raw["health_factor"],
            collateral_value_usd=raw["collateral_value_usd"],
            debt_value_usd=raw["debt_value_usd"],
            sui_price_usd=raw["sui_price_usd"],
            timestamp_ms=raw["timestamp_ms"],
            close_factor=raw.get("close_factor"),
            liquidation_bonus_bps=raw.get("liquidation_bonus_bps"),
            treasury_bonus_split_share=raw.get("treasury_bonus_split_share"),
            ticks=tuple(raw.get("ticks", ())),
            per_tick_computation_units=raw.get("per_tick_computation_units", 450),
            bucket_mode=raw.get("bucket_mode", BUCKET_MODE_AUTO),
            stability_pool_usdb=raw.get("stability_pool_usdb", _ZERO),
            sp_gas_compensation_usd=raw.get("sp_gas_compensation_usd", _D("5.00")),
            sp_keeper_bonus_bps=raw.get("sp_keeper_bonus_bps", _D("50")),
            max_unwind_hops=raw.get("max_unwind_hops", MAX_UNWIND_HOPS),
            min_profit_usd=raw.get("min_profit_usd", _D("1.00")),
            gas_spec=raw.get("gas_spec"),
            auction_context=raw.get("auction_context"),
        )


def _skip_liq_result(
    opp: SuiLiquidationOpportunity,
    proto: SuiLendingProtocolSpec,
    reason_code: str,
    *,
    execution_mode_detail: str = "standard_liquidation",
) -> dict[str, Any]:
    return {
        "opportunity_id": opp.opportunity_id,
        "strategy_kind": "cdp_liquidation" if proto.category == "cdp" else "lending_liquidation",
        "protocol": proto.slug,
        "protocol_name": proto.name,
        "protocol_verified_borrow_usd": proto.verified_borrow_usd,
        "execution_mode_detail": execution_mode_detail,
        "collateral_asset": opp.collateral_asset,
        "debt_asset": opp.debt_asset,
        "health_factor": opp.health_factor,
        "close_factor": opp.close_factor,
        "liquidation_bonus_bps": opp.liquidation_bonus_bps,
        "treasury_bonus_split_share": opp.treasury_bonus_split_share,
        "action": ACTION_SKIP,
        "executable": False,
        "reason_code": reason_code,
        "contracts_deployed": CONTRACTS_DEPLOYED_REQUIRED,
        "flash_provider": None,
        "used_flash_fallback": False,
        "execution_channel": None,
        "repay_debt_usd": _ZERO,
        "repay_debt_tokens": _ZERO,
        "seized_collateral_total_usd": _ZERO,
        "protocol_gross_bonus_usd": _ZERO,
        "treasury_bonus_cut_usd": _ZERO,
        "gross_profit_usd": _ZERO,
        "dex_fee_usd": _ZERO,
        "price_impact_usd": _ZERO,
        "flash_loan_fee_usd": _ZERO,
        "total_fees_usd": _ZERO,
        "gas_usd": _ZERO,
        "shio_bid_usd": _ZERO,
        "net_profit_usd": _ZERO,
        "expected_net_ev_usd": _ZERO,
        "win_probability": _ZERO,
        "unwind_route": None,
        "ticks_liquidated": 0,
        "ptb_plan": None,
    }


def plan_sui_liquidation_ptb(
    opportunity: SuiLiquidationOpportunity | Mapping[str, Any],
    *,
    now_ms: int,
    dex_pools: Sequence[SuiDexPoolEdge | Mapping[str, Any]],
    flash_pools: Sequence[SuiFlashPoolQuote | Mapping[str, Any]] | None = None,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
) -> dict[str, Any]:
    """Plan a zero-contract Sui PTB liquidation across Current, Suilend, NAVI, Fluid Sui, or Bucket V2.

    Supports:
      - Exact close factors (Suilend 20%, NAVI 35%, Current 50%, Fluid/Bucket 100%).
      - Explicit NAVI / protocol treasury bonus splits (``protocol_gross_bonus - treasury_cut == liquidator_gross``).
      - Fluid Sui tick-batch liquidation (batching multiple underwater ticks into one PTB).
      - Bucket V2 Stability Pool liquidation (zero flash-loan keeper trigger) vs direct CDP liquidation.
      - Optimal 1-to-3 hop collateral unwind routing across Cetus, DeepBook V3, Bluefin, Turbos, Aftermath.
      - Shio SIP-19 soft-bundle vs shared-object PGA bid optimization.
      - Exact additive PnL conservation: ``gross_profit_usd - total_fees_usd - gas_usd - shio_bid_usd == net_profit_usd``.
    """
    opp = (
        opportunity
        if isinstance(opportunity, SuiLiquidationOpportunity)
        else SuiLiquidationOpportunity.from_mapping(opportunity)
    )
    proto = SUI_LENDING_SPECS[opp.protocol]
    fresh_ok, _age_ms, fresh_code = _validate_freshness(opp.timestamp_ms, now_ms, max_age_ms)
    if not fresh_ok:
        return _skip_liq_result(opp, proto, fresh_code)

    assert opp.gas_spec is not None and opp.auction_context is not None
    assert opp.close_factor is not None and opp.liquidation_bonus_bps is not None
    assert opp.treasury_bonus_split_share is not None

    # ---- Fluid Sui tick-batch aggregation ----
    active_ticks: list[FluidTickSpec] = []
    if proto.supports_tick_batch and opp.ticks:
        active_ticks = [t for t in opp.ticks if t.health_factor < _ONE]
        if not active_ticks:
            return _skip_liq_result(opp, proto, "HEALTH_FACTOR_SAFE", execution_mode_detail="fluid_tick_batch")
        eff_debt_usd = sum((t.debt_value_usd for t in active_ticks), _ZERO)
        eff_col_usd = sum((t.collateral_value_usd for t in active_ticks), _ZERO)
        eff_hf = min(t.health_factor for t in active_ticks)
        mode_detail = "fluid_tick_batch"
        extra_tick_cu = opp.per_tick_computation_units * max(0, len(active_ticks) - 1)
    else:
        if opp.health_factor >= _ONE:
            return _skip_liq_result(opp, proto, "HEALTH_FACTOR_SAFE")
        eff_debt_usd = opp.debt_value_usd
        eff_col_usd = opp.collateral_value_usd
        eff_hf = opp.health_factor
        mode_detail = "standard_liquidation"
        extra_tick_cu = 0

    eff_base_gas = SuiGasSpec(
        computation_units=opp.gas_spec.computation_units + extra_tick_cu,
        reference_gas_price_mist=opp.gas_spec.reference_gas_price_mist,
        priority_gas_price_mist=opp.gas_spec.priority_gas_price_mist,
        storage_cost_mist=opp.gas_spec.storage_cost_mist,
        storage_rebate_mist=opp.gas_spec.storage_rebate_mist,
        non_refundable_storage_fee_mist=opp.gas_spec.non_refundable_storage_fee_mist,
        gas_budget_multiplier=opp.gas_spec.gas_budget_multiplier,
    )

    # ---- Bucket V2 Stability Pool Keeper Trigger path (zero flash loan needed) ----
    use_bucket_sp = (
        proto.supports_stability_pool
        and opp.bucket_mode in (BUCKET_MODE_STABILITY_POOL, BUCKET_MODE_AUTO)
        and opp.stability_pool_usdb >= eff_debt_usd
        and opp.stability_pool_usdb > _ZERO
    )
    if proto.supports_stability_pool and opp.bucket_mode == BUCKET_MODE_STABILITY_POOL and not use_bucket_sp:
        return _skip_liq_result(
            opp, proto, "INSUFFICIENT_STABILITY_POOL", execution_mode_detail="bucket_stability_pool"
        )

    if use_bucket_sp:
        with localcontext(_CTX):
            sp_bonus_usd = _q(eff_debt_usd * (opp.sp_keeper_bonus_bps / _BPS))
            gross_usd = _q(opp.sp_gas_compensation_usd + sp_bonus_usd)
            auction_res = optimize_shio_vs_pga_bid(
                pre_gas_surplus_usd=gross_usd,
                base_gas_spec=eff_base_gas,
                sui_price_usd=opp.sui_price_usd,
                auction=opp.auction_context,
                min_profit_usd=opp.min_profit_usd,
            )
            if not auction_res["viable"]:
                if opp.bucket_mode == BUCKET_MODE_STABILITY_POOL:
                    return _skip_liq_result(
                        opp, proto, "BELOW_MIN_PROFIT", execution_mode_detail="bucket_stability_pool"
                    )
                use_bucket_sp = False  # Fall back to direct liquidation in auto mode
            else:
                gas_usd = auction_res["effective_gas_usd"]
                shio_bid_usd = auction_res["shio_bid_usd"]
                net_usd = gross_usd - gas_usd - shio_bid_usd
                if net_usd < opp.min_profit_usd:
                    if opp.bucket_mode == BUCKET_MODE_STABILITY_POOL:
                        return _skip_liq_result(
                            opp, proto, "BELOW_MIN_PROFIT", execution_mode_detail="bucket_stability_pool"
                        )
                    use_bucket_sp = False
                else:
                    sp_cmd = PtbCommandSpec(
                        kind="MoveCall",
                        package=proto.package_tag,
                        module="tank",
                        function="liquidate_trove_via_stability_pool",
                        type_arguments=(f"coin::{opp.collateral_asset}", f"coin::{opp.debt_asset}"),
                        arguments=(
                            "SharedObject(bucket_v2_protocol)",
                            f"SharedObject(bucket_v2_tank_{opp.collateral_asset.lower()})",
                            f"Pure(trove_id:{opp.opportunity_id})",
                        ),
                        produces_handles=("net_profit_coin",),
                        shared_objects=("bucket_v2_protocol", f"bucket_v2_tank_{opp.collateral_asset.lower()}"),
                        label="bucket_v2_stability_pool_liquidation",
                    )
                    eff_gas_final = SuiGasSpec(
                        computation_units=eff_base_gas.computation_units,
                        reference_gas_price_mist=eff_base_gas.reference_gas_price_mist,
                        priority_gas_price_mist=(
                            eff_base_gas.priority_gas_price_mist + auction_res["pga_priority_gas_price_mist"]
                        ),
                        storage_cost_mist=eff_base_gas.storage_cost_mist,
                        storage_rebate_mist=eff_base_gas.storage_rebate_mist,
                        non_refundable_storage_fee_mist=eff_base_gas.non_refundable_storage_fee_mist,
                        gas_budget_multiplier=eff_base_gas.gas_budget_multiplier,
                    )
                    ptb_plan = build_sui_ptb_plan(
                        plan_id=f"ptb_{opp.opportunity_id}",
                        strategy_kind="cdp_stability_pool_liquidation",
                        middle_commands=[sp_cmd],
                        flash_provider=None,
                        flash_asset=None,
                        flash_amount=_ZERO,
                        flash_fee_amount=_ZERO,
                        flash_pool_id=None,
                        profit_asset=opp.collateral_asset,
                        min_profit_amount=_q(opp.min_profit_usd),
                        shio_bid_sui=auction_res["shio_bid_sui"],
                        gas_spec=eff_gas_final,
                        sui_price_usd=opp.sui_price_usd,
                    )
                    return {
                        "opportunity_id": opp.opportunity_id,
                        "strategy_kind": "cdp_liquidation",
                        "protocol": proto.slug,
                        "protocol_name": proto.name,
                        "protocol_verified_borrow_usd": proto.verified_borrow_usd,
                        "execution_mode_detail": "bucket_stability_pool",
                        "collateral_asset": opp.collateral_asset,
                        "debt_asset": opp.debt_asset,
                        "health_factor": eff_hf,
                        "close_factor": _ONE,
                        "liquidation_bonus_bps": opp.sp_keeper_bonus_bps,
                        "treasury_bonus_split_share": _ZERO,
                        "action": ACTION_EXECUTE_PTB,
                        "executable": True,
                        "reason_code": "OK",
                        "contracts_deployed": CONTRACTS_DEPLOYED_REQUIRED,
                        "flash_provider": None,
                        "flash_pool_id": None,
                        "used_flash_fallback": False,
                        "execution_channel": auction_res["selected_channel"],
                        "repay_debt_usd": _q(eff_debt_usd),
                        "repay_debt_tokens": _q(eff_debt_usd / opp.debt_asset_price_usd),
                        "seized_collateral_total_usd": _ZERO,
                        "protocol_gross_bonus_usd": gross_usd,
                        "treasury_bonus_cut_usd": _ZERO,
                        "gross_profit_usd": gross_usd,
                        "dex_fee_usd": _ZERO,
                        "price_impact_usd": _ZERO,
                        "flash_loan_fee_usd": _ZERO,
                        "total_fees_usd": _ZERO,
                        "gas_usd": gas_usd,
                        "shio_bid_usd": shio_bid_usd,
                        "net_profit_usd": net_usd,
                        "expected_net_ev_usd": auction_res["expected_net_ev_usd"],
                        "win_probability": auction_res["win_probability"],
                        "auction_analysis": auction_res,
                        "unwind_route": None,
                        "ticks_liquidated": 0,
                        "ptb_plan": ptb_plan,
                    }

    # ---- Flash-funded Liquidation (Current, Suilend, NAVI, Fluid Sui tick-batch, Bucket V2 direct) ----
    if proto.supports_stability_pool:
        mode_detail = "bucket_direct_cdp_liquidation"

    with localcontext(_CTX):
        bonus_rate = opp.liquidation_bonus_bps / _BPS
        max_repay_cf = eff_debt_usd * opp.close_factor
        # Cannot seize more collateral than exists in the vault
        max_repay_col = eff_col_usd / (_ONE + bonus_rate)
        repay_usd = _q(min(max_repay_cf, max_repay_col))
        if repay_usd <= _ZERO:
            return _skip_liq_result(opp, proto, "INSUFFICIENT_COLLATERAL", execution_mode_detail=mode_detail)

        repay_tokens = _q(repay_usd / opp.debt_asset_price_usd)
        seized_total_usd = _q(repay_usd * (_ONE + bonus_rate))
        protocol_gross_bonus_usd = _q(seized_total_usd - repay_usd)
        treasury_cut_usd = _q(protocol_gross_bonus_usd * opp.treasury_bonus_split_share)
        liquidator_gross_bonus_usd = protocol_gross_bonus_usd - treasury_cut_usd
        liquidator_seized_usd = repay_usd + liquidator_gross_bonus_usd

        if liquidator_gross_bonus_usd <= _ZERO:
            return _skip_liq_result(opp, proto, "NO_LIQUIDATOR_BONUS", execution_mode_detail=mode_detail)

    # Select flash-loan provider for debt_asset (DeepBook V3 0% first, Scallop/NAVI fallback)
    fl_pools = _default_sui_flash_pools() if flash_pools is None else flash_pools
    fl_sel = select_sui_flash_loan_provider(
        asset=opp.debt_asset,
        required_amount=repay_tokens,
        flash_pools=fl_pools,
    )
    if not fl_sel["available"]:
        return _skip_liq_result(
            opp, proto, "INSUFFICIENT_FLASH_LOAN_LIQUIDITY", execution_mode_detail=mode_detail
        )

    # Route collateral -> debt unwind (1 to 3 hops across Cetus/DeepBook V3/Bluefin/Turbos/Aftermath)
    unwind = route_collateral_unwind(
        collateral_asset=opp.collateral_asset,
        debt_asset=opp.debt_asset,
        amount_in_usd=liquidator_seized_usd,
        pools=dex_pools,
        max_hops=opp.max_unwind_hops,
    )
    if not unwind["found"]:
        return _skip_liq_result(opp, proto, "NO_UNWIND_ROUTE", execution_mode_detail=mode_detail)

    with localcontext(_CTX):
        dex_fee_usd = unwind["total_dex_fee_usd"]
        impact_usd = unwind["total_slippage_usd"]
        flash_fee_usd = _q(fl_sel["flash_fee_amount"] * opp.debt_asset_price_usd)
        total_fees_usd = dex_fee_usd + impact_usd + flash_fee_usd
        pre_gas_surplus_usd = liquidator_gross_bonus_usd - total_fees_usd

    auction_res = optimize_shio_vs_pga_bid(
        pre_gas_surplus_usd=pre_gas_surplus_usd,
        base_gas_spec=eff_base_gas,
        sui_price_usd=opp.sui_price_usd,
        auction=opp.auction_context,
        min_profit_usd=opp.min_profit_usd,
    )
    if not auction_res["viable"]:
        return _skip_liq_result(opp, proto, "BELOW_MIN_PROFIT", execution_mode_detail=mode_detail)

    gas_usd = auction_res["effective_gas_usd"]
    shio_bid_usd = auction_res["shio_bid_usd"]
    net_usd = liquidator_gross_bonus_usd - total_fees_usd - gas_usd - shio_bid_usd
    if net_usd < opp.min_profit_usd:
        return _skip_liq_result(opp, proto, "BELOW_MIN_PROFIT", execution_mode_detail=mode_detail)

    # Build Move-call middle commands: liquidation (or tick-batch) + multi-hop unwind
    middle_cmds: list[PtbCommandSpec] = []
    liq_out_handle = "working_proceeds_coin" if unwind["hop_count"] == 0 else f"coin_{opp.collateral_asset}_hop_0"
    if proto.supports_tick_batch and active_ticks:
        for tick in active_ticks:
            tick_handle = liq_out_handle if len(active_ticks) == 1 else f"seized_{tick.tick_id}"
            middle_cmds.append(
                PtbCommandSpec(
                    kind="MoveCall",
                    package=proto.package_tag,
                    module=proto.module,
                    function=proto.liquidate_fn,
                    type_arguments=(f"coin::{opp.debt_asset}", f"coin::{opp.collateral_asset}"),
                    arguments=(
                        f"SharedObject({proto.slug}_vault_state)",
                        f"Pure(tick_id:{tick.tick_id})",
                        "Result(coin_flash_borrowed)",
                    ),
                    produces_handles=(tick_handle,),
                    shared_objects=(f"{proto.slug}_vault_state",),
                    label=f"fluid_sui_liquidate_tick_{tick.tick_id}",
                )
            )
        if len(active_ticks) > 1:
            middle_cmds.append(
                PtbCommandSpec(
                    kind="MergeCoins",
                    package="builtin",
                    module="ptb",
                    function="MergeCoins",
                    type_arguments=(f"coin::{opp.collateral_asset}",),
                    arguments=tuple(f"Result(seized_{t.tick_id})" for t in active_ticks),
                    produces_handles=(liq_out_handle,),
                    label="merge_fluid_tick_batch_collateral",
                )
            )
    else:
        middle_cmds.append(
            PtbCommandSpec(
                kind="MoveCall",
                package=proto.package_tag,
                module=proto.module,
                function=proto.liquidate_fn,
                type_arguments=(f"coin::{opp.debt_asset}", f"coin::{opp.collateral_asset}"),
                arguments=(
                    f"SharedObject({proto.slug}_market_state)",
                    f"Pure(obligation:{opp.opportunity_id})",
                    "Result(coin_flash_borrowed)",
                ),
                produces_handles=(liq_out_handle,),
                consumes_handles=("coin_flash_borrowed",),
                shared_objects=(f"{proto.slug}_market_state",),
                label=f"{proto.slug}_liquidate_{opp.collateral_asset}_{opp.debt_asset}",
            )
        )

    middle_cmds.extend(unwind["ptb_commands"])

    eff_gas_final = SuiGasSpec(
        computation_units=eff_base_gas.computation_units,
        reference_gas_price_mist=eff_base_gas.reference_gas_price_mist,
        priority_gas_price_mist=(
            eff_base_gas.priority_gas_price_mist + auction_res["pga_priority_gas_price_mist"]
        ),
        storage_cost_mist=eff_base_gas.storage_cost_mist,
        storage_rebate_mist=eff_base_gas.storage_rebate_mist,
        non_refundable_storage_fee_mist=eff_base_gas.non_refundable_storage_fee_mist,
        gas_budget_multiplier=eff_base_gas.gas_budget_multiplier,
    )

    try:
        ptb_plan = build_sui_ptb_plan(
            plan_id=f"ptb_{opp.opportunity_id}",
            strategy_kind="cdp_liquidation" if proto.category == "cdp" else "lending_liquidation",
            middle_commands=middle_cmds,
            flash_provider=fl_sel["provider"],
            flash_asset=opp.debt_asset,
            flash_amount=repay_tokens,
            flash_fee_amount=fl_sel["flash_fee_amount"],
            flash_pool_id=fl_sel["pool_id"],
            flash_side=fl_sel["side"],
            profit_asset=opp.debt_asset,
            min_profit_amount=_q(opp.min_profit_usd / opp.debt_asset_price_usd),
            shio_bid_sui=auction_res["shio_bid_sui"],
            gas_spec=eff_gas_final,
            sui_price_usd=opp.sui_price_usd,
        )
    except SuiPtbValidationError as exc:
        if "PTB_COMMAND_LIMIT_EXCEEDED" in str(exc):
            return _skip_liq_result(opp, proto, "PTB_COMMAND_LIMIT_EXCEEDED", execution_mode_detail=mode_detail)
        raise

    unwind_summary = {k: v for k, v in unwind.items() if k != "ptb_commands"}

    return {
        "opportunity_id": opp.opportunity_id,
        "strategy_kind": "cdp_liquidation" if proto.category == "cdp" else "lending_liquidation",
        "protocol": proto.slug,
        "protocol_name": proto.name,
        "protocol_verified_borrow_usd": proto.verified_borrow_usd,
        "execution_mode_detail": mode_detail,
        "collateral_asset": opp.collateral_asset,
        "debt_asset": opp.debt_asset,
        "health_factor": eff_hf,
        "close_factor": opp.close_factor,
        "liquidation_bonus_bps": opp.liquidation_bonus_bps,
        "treasury_bonus_split_share": opp.treasury_bonus_split_share,
        "action": ACTION_EXECUTE_PTB,
        "executable": True,
        "reason_code": "OK",
        "contracts_deployed": CONTRACTS_DEPLOYED_REQUIRED,
        "flash_provider": fl_sel["provider"],
        "flash_pool_id": fl_sel["pool_id"],
        "flash_fee_bps": fl_sel["fee_bps"],
        "used_flash_fallback": fl_sel["used_fallback"],
        "execution_channel": auction_res["selected_channel"],
        "repay_debt_usd": repay_usd,
        "repay_debt_tokens": repay_tokens,
        "seized_collateral_total_usd": seized_total_usd,
        "protocol_gross_bonus_usd": protocol_gross_bonus_usd,
        "treasury_bonus_cut_usd": treasury_cut_usd,
        "gross_profit_usd": liquidator_gross_bonus_usd,
        "dex_fee_usd": dex_fee_usd,
        "price_impact_usd": impact_usd,
        "flash_loan_fee_usd": flash_fee_usd,
        "total_fees_usd": total_fees_usd,
        "gas_usd": gas_usd,
        "shio_bid_usd": shio_bid_usd,
        "net_profit_usd": net_usd,
        "expected_net_ev_usd": auction_res["expected_net_ev_usd"],
        "win_probability": auction_res["win_probability"],
        "auction_analysis": auction_res,
        "unwind_route": unwind_summary,
        "ticks_liquidated": len(active_ticks) if active_ticks else 1,
        "ptb_plan": ptb_plan,
    }


@dataclass(frozen=True)
class BucketUsdbArbOpportunity:
    """Bucket V2 USDB stablecoin PSM & CDP Redemption parity arbitrage opportunity."""

    opportunity_id: str
    dex_venue: str
    pool_id: str
    usdb_dex_price_usd: Decimal
    dex_liquidity_usd: Decimal
    sui_price_usd: Decimal
    timestamp_ms: int
    mode: str = USDB_MODE_AUTO  # "auto" | "psm" | "redemption"
    dex_fee_bps: Decimal | None = None
    impact_coeff: Decimal = _ONE
    psm_in_fee_bps: Decimal = _D("5")    # USDC -> USDB mint fee
    psm_out_fee_bps: Decimal = _D("10")  # USDB -> USDC redeem fee
    psm_usdc_reserve_usd: Decimal = _D("1500000")
    psm_mint_cap_usd: Decimal = _D("1500000")
    redemption_fee_bps: Decimal = _D("50")  # CDP redemption base fee
    redeemable_cdp_usd: Decimal = _D("2000000")
    redemption_collateral_asset: str = "SUI"
    redemption_unwind_fee_bps: Decimal = _D("10")
    redemption_unwind_impact_bps: Decimal = _D("15")
    max_borrow_usd: Decimal = _D("500000")
    min_profit_usd: Decimal = _D("0.50")
    gas_spec: SuiGasSpec | None = None
    auction_context: SuiAuctionContext | None = None

    def __post_init__(self) -> None:
        oid = _strict_identifier(self.opportunity_id, "opportunity_id")
        dex = _resolve_dex_spec(self.dex_venue)
        pid = _strict_identifier(self.pool_id, "pool_id")
        px = _strict_positive_decimal(self.usdb_dex_price_usd, "usdb_dex_price_usd")
        liq = _strict_positive_decimal(self.dex_liquidity_usd, "dex_liquidity_usd")
        sui_px = _strict_positive_decimal(self.sui_price_usd, "sui_price_usd")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)
        mode = _strict_str(self.mode, "mode").lower()
        if mode not in (USDB_MODE_AUTO, USDB_MODE_PSM, USDB_MODE_REDEMPTION):
            raise SuiPtbValidationError("INVALID_USDB_MODE", f"Unsupported mode {mode!r}")

        dex_fee = (
            _strict_non_negative_decimal(self.dex_fee_bps, "dex_fee_bps")
            if self.dex_fee_bps is not None
            else dex.default_fee_bps
        )
        if dex_fee >= _BPS:
            raise SuiPtbValidationError("INVALID_DEX_FEE", "dex_fee_bps must be < 10000")
        k_imp = _strict_positive_decimal(self.impact_coeff, "impact_coeff")
        p_in = _strict_non_negative_decimal(self.psm_in_fee_bps, "psm_in_fee_bps")
        p_out = _strict_non_negative_decimal(self.psm_out_fee_bps, "psm_out_fee_bps")
        p_res = _strict_non_negative_decimal(self.psm_usdc_reserve_usd, "psm_usdc_reserve_usd")
        p_cap = _strict_non_negative_decimal(self.psm_mint_cap_usd, "psm_mint_cap_usd")
        r_fee = _strict_non_negative_decimal(self.redemption_fee_bps, "redemption_fee_bps")
        r_cap = _strict_non_negative_decimal(self.redeemable_cdp_usd, "redeemable_cdp_usd")
        r_col = _strict_identifier(self.redemption_collateral_asset, "redemption_collateral_asset")
        r_uf = _strict_non_negative_decimal(self.redemption_unwind_fee_bps, "redemption_unwind_fee_bps")
        r_ui = _strict_non_negative_decimal(self.redemption_unwind_impact_bps, "redemption_unwind_impact_bps")
        if max(p_in, p_out, r_fee + r_uf + r_ui) >= _BPS:
            raise SuiPtbValidationError("INVALID_BUCKET_FEE", "Bucket V2 fee sum must be < 10000 bps")
        max_b = _strict_positive_decimal(self.max_borrow_usd, "max_borrow_usd")
        min_p = _strict_non_negative_decimal(self.min_profit_usd, "min_profit_usd")

        g_spec = (
            self.gas_spec
            if isinstance(self.gas_spec, SuiGasSpec)
            else (SuiGasSpec.from_mapping(self.gas_spec) if isinstance(self.gas_spec, Mapping) else SuiGasSpec())
        )
        a_ctx = (
            self.auction_context
            if isinstance(self.auction_context, SuiAuctionContext)
            else (
                SuiAuctionContext.from_mapping(self.auction_context)
                if isinstance(self.auction_context, Mapping)
                else SuiAuctionContext()
            )
        )

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "dex_venue", dex.slug)
        object.__setattr__(self, "pool_id", pid)
        object.__setattr__(self, "usdb_dex_price_usd", px)
        object.__setattr__(self, "dex_liquidity_usd", liq)
        object.__setattr__(self, "sui_price_usd", sui_px)
        object.__setattr__(self, "timestamp_ms", ts)
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "dex_fee_bps", dex_fee)
        object.__setattr__(self, "impact_coeff", k_imp)
        object.__setattr__(self, "psm_in_fee_bps", p_in)
        object.__setattr__(self, "psm_out_fee_bps", p_out)
        object.__setattr__(self, "psm_usdc_reserve_usd", p_res)
        object.__setattr__(self, "psm_mint_cap_usd", p_cap)
        object.__setattr__(self, "redemption_fee_bps", r_fee)
        object.__setattr__(self, "redeemable_cdp_usd", r_cap)
        object.__setattr__(self, "redemption_collateral_asset", r_col)
        object.__setattr__(self, "redemption_unwind_fee_bps", r_uf)
        object.__setattr__(self, "redemption_unwind_impact_bps", r_ui)
        object.__setattr__(self, "max_borrow_usd", max_b)
        object.__setattr__(self, "min_profit_usd", min_p)
        object.__setattr__(self, "gas_spec", g_spec)
        object.__setattr__(self, "auction_context", a_ctx)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> BucketUsdbArbOpportunity:
        _assert_three_plane_clean(raw, "bucket_usdb_opportunity")
        required = (
            "opportunity_id",
            "dex_venue",
            "pool_id",
            "usdb_dex_price_usd",
            "dex_liquidity_usd",
            "sui_price_usd",
            "timestamp_ms",
        )
        missing = [k for k in required if k not in raw]
        if missing:
            raise SuiPtbValidationError(
                "MISSING_USDB_FIELDS",
                f"Bucket V2 USDB opportunity missing field(s): {', '.join(missing)}",
            )
        return cls(
            opportunity_id=raw["opportunity_id"],
            dex_venue=raw["dex_venue"],
            pool_id=raw["pool_id"],
            usdb_dex_price_usd=raw["usdb_dex_price_usd"],
            dex_liquidity_usd=raw["dex_liquidity_usd"],
            sui_price_usd=raw["sui_price_usd"],
            timestamp_ms=raw["timestamp_ms"],
            mode=raw.get("mode", USDB_MODE_AUTO),
            dex_fee_bps=raw.get("dex_fee_bps"),
            impact_coeff=raw.get("impact_coeff", _ONE),
            psm_in_fee_bps=raw.get("psm_in_fee_bps", _D("5")),
            psm_out_fee_bps=raw.get("psm_out_fee_bps", _D("10")),
            psm_usdc_reserve_usd=raw.get("psm_usdc_reserve_usd", _D("1500000")),
            psm_mint_cap_usd=raw.get("psm_mint_cap_usd", _D("1500000")),
            redemption_fee_bps=raw.get("redemption_fee_bps", _D("50")),
            redeemable_cdp_usd=raw.get("redeemable_cdp_usd", _D("2000000")),
            redemption_collateral_asset=raw.get("redemption_collateral_asset", "SUI"),
            redemption_unwind_fee_bps=raw.get("redemption_unwind_fee_bps", _D("10")),
            redemption_unwind_impact_bps=raw.get("redemption_unwind_impact_bps", _D("15")),
            max_borrow_usd=raw.get("max_borrow_usd", _D("500000")),
            min_profit_usd=raw.get("min_profit_usd", _D("0.50")),
            gas_spec=raw.get("gas_spec"),
            auction_context=raw.get("auction_context"),
        )


def _skip_usdb_result(opp: BucketUsdbArbOpportunity, direction: str, reason_code: str) -> dict[str, Any]:
    return {
        "opportunity_id": opp.opportunity_id,
        "strategy_kind": "bucket_v2_usdb_arb",
        "protocol": "bucket_v2",
        "protocol_name": "Bucket V2",
        "dex_venue": opp.dex_venue,
        "pool_id": opp.pool_id,
        "direction": direction,
        "selected_mechanism": None,
        "action": ACTION_SKIP,
        "executable": False,
        "reason_code": reason_code,
        "contracts_deployed": CONTRACTS_DEPLOYED_REQUIRED,
        "flash_provider": None,
        "used_flash_fallback": False,
        "execution_channel": None,
        "optimal_borrow_usd": _ZERO,
        "gross_profit_usd": _ZERO,
        "dex_fee_usd": _ZERO,
        "price_impact_usd": _ZERO,
        "bucket_protocol_fee_usd": _ZERO,
        "flash_loan_fee_usd": _ZERO,
        "total_fees_usd": _ZERO,
        "gas_usd": _ZERO,
        "shio_bid_usd": _ZERO,
        "net_profit_usd": _ZERO,
        "expected_net_ev_usd": _ZERO,
        "win_probability": _ZERO,
        "ptb_plan": None,
    }


def plan_bucket_v2_usdb_arb(
    opportunity: BucketUsdbArbOpportunity | Mapping[str, Any],
    *,
    now_ms: int,
    flash_pools: Sequence[SuiFlashPoolQuote | Mapping[str, Any]] | None = None,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
) -> dict[str, Any]:
    """Plan Bucket V2 USDB Peg-Stability-Module (PSM) or CDP Redemption arbitrage PTB.

    - Below peg (``usdb_dex_price_usd < 1.00``): compares ``PSM Redeem (USDB -> USDC)`` vs
      ``CDP Redemption (USDB -> collateral -> USDC)`` and selects the higher-EV route.
    - Above peg (``usdb_dex_price_usd > 1.00``): ``PSM Mint (USDC -> USDB) -> sell USDB on DEX``.
    - Exact concave optimal size solver and exact additive PnL conservation.
    """
    opp = (
        opportunity
        if isinstance(opportunity, BucketUsdbArbOpportunity)
        else BucketUsdbArbOpportunity.from_mapping(opportunity)
    )
    dex_spec = SUI_DEX_SPECS[opp.dex_venue]
    fresh_ok, _age_ms, fresh_code = _validate_freshness(opp.timestamp_ms, now_ms, max_age_ms)

    if opp.usdb_dex_price_usd < _ONE:
        direction = "USDB_DISCOUNT_BUY_REDEEM"
    elif opp.usdb_dex_price_usd > _ONE:
        direction = "USDB_PREMIUM_MINT_SELL"
    else:
        direction = DIR_NO_ARB_PARITY

    if not fresh_ok:
        return _skip_usdb_result(opp, direction, fresh_code)
    if direction == DIR_NO_ARB_PARITY:
        return _skip_usdb_result(opp, direction, "NO_SPREAD_AT_PARITY")

    pools = (
        _default_sui_flash_pools()
        if flash_pools is None
        else tuple(
            p if isinstance(p, SuiFlashPoolQuote) else SuiFlashPoolQuote.from_mapping(p)
            for p in flash_pools
        )
    )
    usdc_flash_pools = [p for p in pools if p.asset == "USDC" and p.is_active and p.available_amount > _ZERO]
    if not usdc_flash_pools:
        return _skip_usdb_result(opp, direction, "INSUFFICIENT_FLASH_LOAN_LIQUIDITY")

    assert opp.gas_spec is not None and opp.auction_context is not None

    # Candidate Bucket V2 mechanisms: (mechanism_name, protocol_fee_bps, extra_unwind_bps, capacity_usd)
    mechanisms: list[tuple[str, Decimal, Decimal, Decimal]] = []
    if direction == "USDB_DISCOUNT_BUY_REDEEM":
        if opp.mode in (USDB_MODE_AUTO, USDB_MODE_PSM) and opp.psm_usdc_reserve_usd > _ZERO:
            mechanisms.append(("bucket_v2_psm_redeem", opp.psm_out_fee_bps, _ZERO, opp.psm_usdc_reserve_usd))
        if opp.mode in (USDB_MODE_AUTO, USDB_MODE_REDEMPTION) and opp.redeemable_cdp_usd > _ZERO:
            mechanisms.append((
                "bucket_v2_cdp_redemption",
                opp.redemption_fee_bps,
                opp.redemption_unwind_fee_bps + opp.redemption_unwind_impact_bps,
                opp.redeemable_cdp_usd,
            ))
    else:
        if opp.mode == USDB_MODE_REDEMPTION:
            return _skip_usdb_result(opp, direction, "REDEMPTION_REQUIRES_USDB_DISCOUNT")
        if opp.psm_mint_cap_usd > _ZERO:
            mechanisms.append(("bucket_v2_psm_mint", opp.psm_in_fee_bps, _ZERO, opp.psm_mint_cap_usd))

    if not mechanisms:
        return _skip_usdb_result(opp, direction, "INSUFFICIENT_BUCKET_CAPACITY")

    best_eval: dict[str, Any] | None = None
    best_rank: tuple[Decimal, int, str] | None = None
    any_positive_edge = False

    with localcontext(_CTX):
        f_dex = opp.dex_fee_bps / _BPS  # type: ignore[operator]
        g = (
            (_ONE / opp.usdb_dex_price_usd) - _ONE
            if direction == "USDB_DISCOUNT_BUY_REDEEM"
            else opp.usdb_dex_price_usd - _ONE
        )

        for mech_name, proto_fee_bps, extra_bps, cap_usd in mechanisms:
            f_proto = proto_fee_bps / _BPS
            f_extra = extra_bps / _BPS
            for fp in usdc_flash_pools:
                f_flash = fp.fee_bps / _BPS
                if direction == "USDB_DISCOUNT_BUY_REDEEM":
                    e_rate = g - f_dex * (_ONE + g) - (f_proto + f_extra) * (_ONE - f_dex) * (_ONE + g) - f_flash
                    c_quad = (opp.impact_coeff * (_ONE + g)) / opp.dex_liquidity_usd
                else:
                    e_rate = g - f_proto * (_ONE + g) - f_dex * (_ONE - f_proto) * (_ONE + g) - f_flash
                    c_quad = (opp.impact_coeff * (_ONE - f_proto) * (_ONE + g)) / opp.dex_liquidity_usd

                if e_rate <= _ZERO:
                    continue
                any_positive_edge = True

                q_unc = e_rate / (_TWO * c_quad)
                q_opt = _q(min(q_unc, opp.max_borrow_usd, cap_usd, fp.available_amount))
                if q_opt <= _ZERO:
                    continue

                gross_usd = _q(g * q_opt)
                if direction == "USDB_DISCOUNT_BUY_REDEEM":
                    dex_fee_usd = _q((f_dex * (_ONE + g) + f_extra * (_ONE - f_dex) * (_ONE + g)) * q_opt)
                    proto_fee_usd = _q(f_proto * (_ONE - f_dex) * (_ONE + g) * q_opt)
                else:
                    proto_fee_usd = _q(f_proto * (_ONE + g) * q_opt)
                    dex_fee_usd = _q(f_dex * (_ONE - f_proto) * (_ONE + g) * q_opt)

                impact_usd = _q(c_quad * q_opt * q_opt)
                flash_fee_usd = _q(f_flash * q_opt)
                total_fees_usd = dex_fee_usd + impact_usd + proto_fee_usd + flash_fee_usd
                pre_gas_surplus = gross_usd - total_fees_usd

                auction_res = optimize_shio_vs_pga_bid(
                    pre_gas_surplus_usd=pre_gas_surplus,
                    base_gas_spec=opp.gas_spec,
                    sui_price_usd=opp.sui_price_usd,
                    auction=opp.auction_context,
                    min_profit_usd=opp.min_profit_usd,
                )
                if not auction_res["viable"]:
                    continue
                gas_usd = auction_res["effective_gas_usd"]
                shio_bid_usd = auction_res["shio_bid_usd"]
                net_usd = gross_usd - total_fees_usd - gas_usd - shio_bid_usd
                if net_usd < opp.min_profit_usd:
                    continue

                is_non_db = 0 if fp.provider == FLASH_DEEPBOOK_V3 else 1
                rank = (-auction_res["expected_net_ev_usd"], is_non_db, mech_name)
                if best_rank is None or rank < best_rank:
                    best_rank = rank
                    best_eval = {
                        "mech_name": mech_name,
                        "fp": fp,
                        "q_opt": q_opt,
                        "gross_usd": gross_usd,
                        "dex_fee_usd": dex_fee_usd,
                        "impact_usd": impact_usd,
                        "proto_fee_usd": proto_fee_usd,
                        "flash_fee_usd": flash_fee_usd,
                        "total_fees_usd": total_fees_usd,
                        "gas_usd": gas_usd,
                        "shio_bid_usd": shio_bid_usd,
                        "net_usd": net_usd,
                        "auction_res": auction_res,
                    }

    if not any_positive_edge:
        return _skip_usdb_result(opp, direction, "INSIDE_FEE_BAND")
    if best_eval is None:
        return _skip_usdb_result(opp, direction, "BELOW_MIN_PROFIT")

    fp = best_eval["fp"]
    mech_name = best_eval["mech_name"]
    auction_res = best_eval["auction_res"]

    if mech_name == "bucket_v2_psm_redeem":
        middle_cmds = [
            PtbCommandSpec(
                kind="MoveCall",
                package=dex_spec.package_tag,
                module=dex_spec.module,
                function=dex_spec.swap_fn,
                type_arguments=("coin::USDC", "coin::USDB"),
                arguments=(f"SharedObject({opp.pool_id})", "Result(coin_flash_borrowed)"),
                produces_handles=("coin_usdb",),
                consumes_handles=("coin_flash_borrowed",),
                shared_objects=(opp.pool_id,),
                label="buy_discounted_usdb_on_dex",
            ),
            PtbCommandSpec(
                kind="MoveCall",
                package="pkg::bucket_v2",
                module="psm",
                function="charge_out_usdc",
                type_arguments=("coin::USDB", "coin::USDC"),
                arguments=("SharedObject(bucket_v2_psm_usdc)", "Result(coin_usdb)"),
                produces_handles=("working_proceeds_coin",),
                consumes_handles=("coin_usdb",),
                shared_objects=("bucket_v2_psm_usdc",),
                label="bucket_v2_psm_redeem_usdb_to_usdc",
            ),
        ]
    elif mech_name == "bucket_v2_cdp_redemption":
        middle_cmds = [
            PtbCommandSpec(
                kind="MoveCall",
                package=dex_spec.package_tag,
                module=dex_spec.module,
                function=dex_spec.swap_fn,
                type_arguments=("coin::USDC", "coin::USDB"),
                arguments=(f"SharedObject({opp.pool_id})", "Result(coin_flash_borrowed)"),
                produces_handles=("coin_usdb",),
                consumes_handles=("coin_flash_borrowed",),
                shared_objects=(opp.pool_id,),
                label="buy_discounted_usdb_for_cdp_redemption",
            ),
            PtbCommandSpec(
                kind="MoveCall",
                package="pkg::bucket_v2",
                module="cdp_vault",
                function="redeem_usdb_for_collateral",
                type_arguments=("coin::USDB", f"coin::{opp.redemption_collateral_asset}"),
                arguments=("SharedObject(bucket_v2_protocol)", "Result(coin_usdb)"),
                produces_handles=("coin_redeemed_collateral",),
                consumes_handles=("coin_usdb",),
                shared_objects=("bucket_v2_protocol",),
                label="bucket_v2_cdp_redemption",
            ),
            PtbCommandSpec(
                kind="MoveCall",
                package=dex_spec.package_tag,
                module=dex_spec.module,
                function=dex_spec.swap_fn,
                type_arguments=(f"coin::{opp.redemption_collateral_asset}", "coin::USDC"),
                arguments=(f"SharedObject({opp.dex_venue}_{opp.redemption_collateral_asset.lower()}_usdc)", "Result(coin_redeemed_collateral)"),
                produces_handles=("working_proceeds_coin",),
                consumes_handles=("coin_redeemed_collateral",),
                shared_objects=(f"{opp.dex_venue}_{opp.redemption_collateral_asset.lower()}_usdc",),
                label="unwind_redeemed_collateral_to_usdc",
            ),
        ]
    else:  # bucket_v2_psm_mint
        middle_cmds = [
            PtbCommandSpec(
                kind="MoveCall",
                package="pkg::bucket_v2",
                module="psm",
                function="charge_in_usdc",
                type_arguments=("coin::USDC", "coin::USDB"),
                arguments=("SharedObject(bucket_v2_psm_usdc)", "Result(coin_flash_borrowed)"),
                produces_handles=("coin_usdb",),
                consumes_handles=("coin_flash_borrowed",),
                shared_objects=("bucket_v2_psm_usdc",),
                label="bucket_v2_psm_mint_usdb_from_usdc",
            ),
            PtbCommandSpec(
                kind="MoveCall",
                package=dex_spec.package_tag,
                module=dex_spec.module,
                function=dex_spec.swap_fn,
                type_arguments=("coin::USDB", "coin::USDC"),
                arguments=(f"SharedObject({opp.pool_id})", "Result(coin_usdb)"),
                produces_handles=("working_proceeds_coin",),
                consumes_handles=("coin_usdb",),
                shared_objects=(opp.pool_id,),
                label="sell_premium_usdb_on_dex",
            ),
        ]

    eff_gas_final = SuiGasSpec(
        computation_units=opp.gas_spec.computation_units,
        reference_gas_price_mist=opp.gas_spec.reference_gas_price_mist,
        priority_gas_price_mist=(
            opp.gas_spec.priority_gas_price_mist + auction_res["pga_priority_gas_price_mist"]
        ),
        storage_cost_mist=opp.gas_spec.storage_cost_mist,
        storage_rebate_mist=opp.gas_spec.storage_rebate_mist,
        non_refundable_storage_fee_mist=opp.gas_spec.non_refundable_storage_fee_mist,
        gas_budget_multiplier=opp.gas_spec.gas_budget_multiplier,
    )
    ptb_plan = build_sui_ptb_plan(
        plan_id=f"ptb_{opp.opportunity_id}",
        strategy_kind="bucket_v2_usdb_arb",
        middle_commands=middle_cmds,
        flash_provider=fp.provider,
        flash_asset="USDC",
        flash_amount=best_eval["q_opt"],
        flash_fee_amount=best_eval["flash_fee_usd"],
        flash_pool_id=fp.pool_id,
        flash_side=fp.side,
        profit_asset="USDC",
        min_profit_amount=opp.min_profit_usd,
        shio_bid_sui=auction_res["shio_bid_sui"],
        gas_spec=eff_gas_final,
        sui_price_usd=opp.sui_price_usd,
    )

    return {
        "opportunity_id": opp.opportunity_id,
        "strategy_kind": "bucket_v2_usdb_arb",
        "protocol": "bucket_v2",
        "protocol_name": "Bucket V2",
        "dex_venue": opp.dex_venue,
        "pool_id": opp.pool_id,
        "direction": direction,
        "selected_mechanism": mech_name,
        "action": ACTION_EXECUTE_PTB,
        "executable": True,
        "reason_code": "OK",
        "contracts_deployed": CONTRACTS_DEPLOYED_REQUIRED,
        "flash_provider": fp.provider,
        "flash_pool_id": fp.pool_id,
        "flash_fee_bps": fp.fee_bps,
        "used_flash_fallback": fp.provider != FLASH_DEEPBOOK_V3,
        "execution_channel": auction_res["selected_channel"],
        "optimal_borrow_usd": best_eval["q_opt"],
        "gross_profit_usd": best_eval["gross_usd"],
        "dex_fee_usd": best_eval["dex_fee_usd"],
        "price_impact_usd": best_eval["impact_usd"],
        "bucket_protocol_fee_usd": best_eval["proto_fee_usd"],
        "flash_loan_fee_usd": best_eval["flash_fee_usd"],
        "total_fees_usd": best_eval["total_fees_usd"],
        "gas_usd": best_eval["gas_usd"],
        "shio_bid_usd": best_eval["shio_bid_usd"],
        "net_profit_usd": best_eval["net_usd"],
        "expected_net_ev_usd": auction_res["expected_net_ev_usd"],
        "win_probability": auction_res["win_probability"],
        "auction_analysis": auction_res,
        "ptb_plan": ptb_plan,
    }


# ---------------------------------------------------------------------------
# Component 6: Full Suite Evaluator, Tamper-Evident Verifier & Causality Proof
# ---------------------------------------------------------------------------


def evaluate_sui_ptb_suite(
    snapshot: Mapping[str, Any],
    now_ms: int,
    *,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
) -> dict[str, Any]:
    """Evaluate a complete Sui zero-contract PTB snapshot (LST arb + 5-protocol liqs + Bucket USDB).

    Guarantees:
      - Exact 60-digit Decimal additive PnL conservation across every executable plan
        and suite summary: ``gross - fees - gas - shio_bid == net``.
      - Fail-closed behavior on stale/future snapshots, NaN/Inf/negative values, or
        three-plane isolation violations.
      - Tamper-evident ``plan_sha256`` verified in constant time by ``verify_sui_ptb_report``.
      - Zero Move contracts deployed (``contracts_deployed_required == 0``).
    """
    if not isinstance(snapshot, Mapping):
        raise SuiPtbValidationError("INVALID_SNAPSHOT", "snapshot must be a Mapping")
    _assert_three_plane_clean(snapshot, "snapshot")
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    age_cap = _strict_int(max_age_ms, "max_age_ms", 0)

    fail_closed_reasons: list[str] = []

    # Validate snapshot-level timestamp & SUI reference price
    snap_ts_raw = snapshot.get("snapshot_ts_ms", now)
    try:
        fresh_ok, _snap_age, fresh_code = _validate_freshness(snap_ts_raw, now, age_cap)
        if not fresh_ok:
            fail_closed_reasons.append(f"SNAPSHOT_{fresh_code}")
    except SuiPtbValidationError as exc:
        fail_closed_reasons.append(f"SNAPSHOT_TS_{exc.reason_code}")

    try:
        sui_px = _strict_positive_decimal(snapshot.get("sui_price_usd", _D("3.50")), "sui_price_usd")
    except SuiPtbValidationError as exc:
        fail_closed_reasons.append(f"SNAPSHOT_SUI_PRICE_{exc.reason_code}")
        sui_px = _ZERO

    # Parse shared flash pools & DEX unwind pools (fail closed on malformed pools)
    parsed_flash_pools: list[SuiFlashPoolQuote] = []
    rejected_items: list[dict[str, Any]] = []
    raw_flash = snapshot.get("flash_pools")
    if raw_flash is None:
        parsed_flash_pools = list(_default_sui_flash_pools())
    else:
        for idx, item in enumerate(raw_flash):
            try:
                parsed_flash_pools.append(
                    item if isinstance(item, SuiFlashPoolQuote) else SuiFlashPoolQuote.from_mapping(item)
                )
            except SuiPtbValidationError as exc:
                rejected_items.append({
                    "category": "flash_pool",
                    "item_id": f"flash_pool_{idx}",
                    "reason_code": exc.reason_code,
                    "detail": scrub_telemetry_str(exc.detail),
                })

    parsed_dex_pools: list[SuiDexPoolEdge] = []
    for idx, item in enumerate(snapshot.get("dex_pools", ())):
        try:
            parsed_dex_pools.append(
                item if isinstance(item, SuiDexPoolEdge) else SuiDexPoolEdge.from_mapping(item)
            )
        except SuiPtbValidationError as exc:
            rejected_items.append({
                "category": "dex_pool",
                "item_id": f"dex_pool_{idx}",
                "reason_code": exc.reason_code,
                "detail": scrub_telemetry_str(exc.detail),
            })

    lst_results: list[dict[str, Any]] = []
    liq_results: list[dict[str, Any]] = []
    usdb_results: list[dict[str, Any]] = []

    if not fail_closed_reasons:
        for idx, raw_lst in enumerate(snapshot.get("lst_opportunities", ())):
            try:
                if isinstance(raw_lst, Mapping) and "sui_price_usd" not in raw_lst:
                    raw_lst = {**raw_lst, "sui_price_usd": sui_px}
                res = plan_sui_lst_instant_arb(
                    raw_lst,
                    now_ms=now,
                    flash_pools=parsed_flash_pools,
                    max_age_ms=age_cap,
                )
                lst_results.append(res)
            except SuiPtbValidationError as exc:
                oid = raw_lst.get("opportunity_id", f"lst_{idx}") if isinstance(raw_lst, Mapping) else f"lst_{idx}"
                rejected_items.append({
                    "category": "lst_opportunity",
                    "item_id": scrub_telemetry_str(str(oid)),
                    "reason_code": exc.reason_code,
                    "detail": scrub_telemetry_str(exc.detail),
                })

        for idx, raw_liq in enumerate(snapshot.get("liquidation_opportunities", ())):
            try:
                if isinstance(raw_liq, Mapping) and "sui_price_usd" not in raw_liq:
                    raw_liq = {**raw_liq, "sui_price_usd": sui_px}
                res = plan_sui_liquidation_ptb(
                    raw_liq,
                    now_ms=now,
                    dex_pools=parsed_dex_pools,
                    flash_pools=parsed_flash_pools,
                    max_age_ms=age_cap,
                )
                liq_results.append(res)
            except SuiPtbValidationError as exc:
                oid = raw_liq.get("opportunity_id", f"liq_{idx}") if isinstance(raw_liq, Mapping) else f"liq_{idx}"
                rejected_items.append({
                    "category": "liquidation_opportunity",
                    "item_id": scrub_telemetry_str(str(oid)),
                    "reason_code": exc.reason_code,
                    "detail": scrub_telemetry_str(exc.detail),
                })

        for idx, raw_usdb in enumerate(snapshot.get("bucket_usdb_opportunities", ())):
            try:
                if isinstance(raw_usdb, Mapping) and "sui_price_usd" not in raw_usdb:
                    raw_usdb = {**raw_usdb, "sui_price_usd": sui_px}
                res = plan_bucket_v2_usdb_arb(
                    raw_usdb,
                    now_ms=now,
                    flash_pools=parsed_flash_pools,
                    max_age_ms=age_cap,
                )
                usdb_results.append(res)
            except SuiPtbValidationError as exc:
                oid = raw_usdb.get("opportunity_id", f"usdb_{idx}") if isinstance(raw_usdb, Mapping) else f"usdb_{idx}"
                rejected_items.append({
                    "category": "bucket_usdb_opportunity",
                    "item_id": scrub_telemetry_str(str(oid)),
                    "reason_code": exc.reason_code,
                    "detail": scrub_telemetry_str(exc.detail),
                })

    # Deterministic ranking: executable first, highest expected net EV, then opportunity_id
    def _rank_key(r: Mapping[str, Any]) -> tuple[int, Decimal, str]:
        return (0 if r["executable"] else 1, -r["expected_net_ev_usd"], str(r["opportunity_id"]))

    lst_results.sort(key=_rank_key)
    liq_results.sort(key=_rank_key)
    usdb_results.sort(key=_rank_key)
    rejected_items.sort(key=lambda x: (x["category"], x["item_id"], x["reason_code"]))

    all_plans = [*lst_results, *liq_results, *usdb_results]
    executable_plans = [p for p in all_plans if p["executable"]]

    # Exact additive PnL conservation across all executable plans
    total_gross = _ZERO
    total_fees = _ZERO
    total_gas = _ZERO
    total_shio_bid = _ZERO
    total_net = _ZERO
    total_ev = _ZERO
    deepbook_zero_fee_count = 0
    fallback_flash_count = 0
    shio_channel_count = 0
    pga_channel_count = 0
    max_ptb_commands_used = 0
    all_hot_potato_valid = True

    with localcontext(_CTX):
        for p in executable_plans:
            g_usd = p["gross_profit_usd"]
            f_usd = p["total_fees_usd"]
            gas_u = p["gas_usd"]
            shio_u = p["shio_bid_usd"]
            n_usd = p["net_profit_usd"]
            # Hard internal conservation assertion
            if g_usd - f_usd - gas_u - shio_u != n_usd:
                raise SuiPtbValidationError(
                    "PNL_CONSERVATION_VIOLATION",
                    f"Plan {p['opportunity_id']} violates gross - fees - gas - shio_bid == net",
                )
            total_gross += g_usd
            total_fees += f_usd
            total_gas += gas_u
            total_shio_bid += shio_u
            total_net += n_usd
            total_ev += p["expected_net_ev_usd"]

            if p.get("flash_provider") == FLASH_DEEPBOOK_V3:
                deepbook_zero_fee_count += 1
            elif p.get("used_flash_fallback"):
                fallback_flash_count += 1

            if p.get("execution_channel") == CHANNEL_SHIO_SIP19:
                shio_channel_count += 1
            elif p.get("execution_channel") == CHANNEL_SHARED_OBJECT_PGA:
                pga_channel_count += 1

            ptb = p.get("ptb_plan")
            if isinstance(ptb, Mapping):
                max_ptb_commands_used = max(max_ptb_commands_used, int(ptb["command_count"]))
                if not ptb["hot_potato_verification"]["valid"]:
                    all_hot_potato_valid = False

    if fail_closed_reasons:
        status = "FAIL_CLOSED"
    elif rejected_items:
        status = "DEGRADED"
    else:
        status = "OK"

    protocols_covered = sorted({r["protocol"] for r in liq_results} | ({r["protocol"] for r in usdb_results}))
    lsts_covered = sorted({r["lst_symbol"] for r in lst_results})

    body = _to_jsonable({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "contracts_deployed_required": CONTRACTS_DEPLOYED_REQUIRED,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "evaluated_at_ms": now,
        "status": status,
        "sui_price_usd": sui_px,
        "fail_closed_reasons": sorted(set(fail_closed_reasons)),
        "summary": {
            "total_opportunities_evaluated": len(all_plans),
            "executable_count": len(executable_plans),
            "skipped_count": len(all_plans) - len(executable_plans),
            "rejected_count": len(rejected_items),
            "lst_executable_count": sum(1 for r in lst_results if r["executable"]),
            "liquidation_executable_count": sum(1 for r in liq_results if r["executable"]),
            "bucket_usdb_executable_count": sum(1 for r in usdb_results if r["executable"]),
            "deepbook_zero_fee_plans": deepbook_zero_fee_count,
            "fallback_flash_plans": fallback_flash_count,
            "shio_sip19_channel_plans": shio_channel_count,
            "shared_object_pga_channel_plans": pga_channel_count,
            "max_ptb_commands_used": max_ptb_commands_used,
            "ptb_command_limit": SUI_PTB_MAX_COMMANDS,
            "all_hot_potato_invariants_valid": all_hot_potato_valid,
            "protocols_covered": protocols_covered,
            "lsts_covered": lsts_covered,
            "total_gross_profit_usd": total_gross,
            "total_fees_usd": total_fees,
            "total_gas_usd": total_gas,
            "total_shio_bid_usd": total_shio_bid,
            "total_net_profit_usd": total_net,
            "total_expected_net_ev_usd": total_ev,
            "pnl_conservation_exact": (total_gross - total_fees - total_gas - total_shio_bid == total_net),
        },
        "lst_plans": lst_results,
        "liquidation_plans": liq_results,
        "bucket_usdb_plans": usdb_results,
        "rejected_items": rejected_items,
    })
    plan_sha256 = _sha256_canonical(body)
    return {**body, "plan_sha256": plan_sha256}


def verify_sui_ptb_report(report: Mapping[str, Any]) -> bool:
    """Verify tamper-evident ``plan_sha256``, zero-contract Lane A flags, PnL conservation & PTB invariants."""
    if not isinstance(report, Mapping):
        return False
    if report.get("schema") != SCHEMA:
        return False
    if report.get("paper_shadow_only") is not True or report.get("live_order_capable") is not False:
        return False
    if report.get("contracts_deployed_required") != 0:
        return False
    if report.get("execution_mode") != EXECUTION_MODE or report.get("three_plane_isolated") is not True:
        return False

    given = report.get("plan_sha256")
    if not isinstance(given, str) or not _SHA256_RE.match(given):
        return False

    body = {k: v for k, v in report.items() if k != "plan_sha256"}
    try:
        expected = _sha256_canonical(body)
    except (SuiPtbValidationError, ValueError, TypeError):
        return False
    if not hmac.compare_digest(expected, given.lower()):
        return False

    # Verify exact summary PnL conservation after JSON deserialization
    summary = report.get("summary")
    if not isinstance(summary, Mapping):
        return False
    try:
        with localcontext(_CTX):
            g = _strict_decimal(summary["total_gross_profit_usd"], "total_gross_profit_usd")
            f = _strict_decimal(summary["total_fees_usd"], "total_fees_usd")
            gas = _strict_decimal(summary["total_gas_usd"], "total_gas_usd")
            bid = _strict_decimal(summary["total_shio_bid_usd"], "total_shio_bid_usd")
            net = _strict_decimal(summary["total_net_profit_usd"], "total_net_profit_usd")
            if g - f - gas - bid != net:
                return False
    except (KeyError, SuiPtbValidationError, InvalidOperation):
        return False

    # Verify every executable plan's PnL conservation, zero contracts, and hot-potato proof
    for bucket_key in ("lst_plans", "liquidation_plans", "bucket_usdb_plans"):
        plans = report.get(bucket_key, ())
        if not isinstance(plans, Sequence):
            return False
        for plan in plans:
            if not isinstance(plan, Mapping) or not plan.get("executable"):
                continue
            if plan.get("contracts_deployed") != 0:
                return False
            ptb = plan.get("ptb_plan")
            if not isinstance(ptb, Mapping):
                return False
            if int(ptb.get("command_count", 0)) > SUI_PTB_MAX_COMMANDS:
                return False
            hp = ptb.get("hot_potato_verification")
            if not isinstance(hp, Mapping) or hp.get("valid") is not True:
                return False
            try:
                with localcontext(_CTX):
                    pg = _strict_decimal(plan["gross_profit_usd"], "gross_profit_usd")
                    pf = _strict_decimal(plan["total_fees_usd"], "total_fees_usd")
                    pgas = _strict_decimal(plan["gas_usd"], "gas_usd")
                    pbid = _strict_decimal(plan["shio_bid_usd"], "shio_bid_usd")
                    pnet = _strict_decimal(plan["net_profit_usd"], "net_profit_usd")
                    if pg - pf - pgas - pbid != pnet:
                        return False
            except (KeyError, SuiPtbValidationError, InvalidOperation):
                return False

    return True


def causal_suite_digest_series(
    timeline_frames: Sequence[Mapping[str, Any]],
    *,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
) -> list[int]:
    """Compute strictly causal chained digests over time-ordered Sui PTB snapshots.

    Step ``t`` depends strictly on frames ``[0..t]`` (cumulative prior net profit and
    prior executable plan count come strictly from ``[0..t-1]`` before frame ``t``).
    """
    digests: list[int] = []
    prev_digest = "0" * 64
    prior_cum_net_usd = _ZERO
    prior_exec_count = 0
    invalid_sentinel = int(_sha256_canonical({"schema": SCHEMA, "invalid_frame": True}), 16)

    for frame in timeline_frames:
        if not isinstance(frame, Mapping) or "now_ms" not in frame or "snapshot" not in frame:
            digests.append(invalid_sentinel)
            continue
        try:
            report = evaluate_sui_ptb_suite(frame["snapshot"], frame["now_ms"], max_age_ms=max_age_ms)
        except (SuiPtbValidationError, ThreePlaneIsolationError, ValueError, TypeError, KeyError):
            digests.append(invalid_sentinel)
            continue

        frame_payload = {
            "schema": SCHEMA,
            "previous_digest": prev_digest,
            "plan_sha256": report["plan_sha256"],
            "prior_cum_net_usd": prior_cum_net_usd,
            "prior_exec_count": prior_exec_count,
            "frame_net_usd": report["summary"]["total_net_profit_usd"],
            "frame_exec_count": report["summary"]["executable_count"],
        }
        prev_digest = _sha256_canonical(frame_payload)
        digests.append(int(prev_digest, 16))

        # Strictly causal update AFTER step t is finalized
        with localcontext(_CTX):
            prior_cum_net_usd += _D(str(report["summary"]["total_net_profit_usd"]))
        prior_exec_count += int(report["summary"]["executable_count"])

    return digests


def _mutate_timeline_frame(frame: object, rng: random.Random, *, negate: bool) -> object:
    if not isinstance(frame, Mapping):
        return frame
    out = deepcopy(dict(frame))
    snap = out.get("snapshot")
    if isinstance(snap, dict):
        if negate:
            snap["sui_price_usd"] = f"-{snap.get('sui_price_usd', '3.50')}"
        else:
            factor = _D("0.82") if rng.random() < 0.5 else _D("1.18")
            try:
                with localcontext(_CTX):
                    px = _strict_decimal(snap.get("sui_price_usd", _D("3.50")), "sui_price_usd")
                    snap["sui_price_usd"] = _fmt_decimal(px * factor)
            except SuiPtbValidationError:
                pass
            lsts = snap.get("lst_opportunities")
            if isinstance(lsts, list):
                for item in lsts:
                    if isinstance(item, dict) and "dex_spot_sui_per_lst" in item:
                        try:
                            with localcontext(_CTX):
                                sp = _strict_decimal(item["dex_spot_sui_per_lst"], "dex_spot_sui_per_lst")
                                item["dex_spot_sui_per_lst"] = _fmt_decimal(sp * _D("0.992"))
                        except SuiPtbValidationError:
                            pass
    return out


def _encode_causal_prefix(fn: Callable[[Sequence], Sequence], rows: list[Any], prefix_len: int) -> list[bytes]:
    out = fn(deepcopy(rows))
    if len(out) != len(rows):
        raise SuiPtbValidationError("INVALID_CAUSAL_OUTPUT", "causal function must return 1 value per frame")
    encoded: list[bytes] = []
    for idx, val in enumerate(out[:prefix_len]):
        if isinstance(val, Decimal) and val.is_finite():
            encoded.append(b"d" + _fmt_decimal(val).encode("ascii"))
        elif isinstance(val, Integral) and not isinstance(val, bool):
            encoded.append(b"i" + str(int(val)).encode("ascii"))
        elif isinstance(val, str):
            encoded.append(b"s" + val.encode("utf-8"))
        else:
            raise SuiPtbValidationError(
                "INVALID_CAUSAL_VALUE",
                f"Unsupported causal output type at index {idx}: {type(val).__name__}",
            )
    return encoded


def _prefix_sha256(encoded_prefix: list[bytes]) -> str:
    h = hashlib.sha256()
    for item in encoded_prefix:
        h.update(len(item).to_bytes(4, "big"))
        h.update(item)
    return h.hexdigest()


def prove_causality(
    timeline_frames: Sequence[Mapping[str, Any]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
    fn: Callable[[Sequence], Sequence] | None = None,
) -> dict[str, Any]:
    """Prove bit-for-bit ``prefix_sha256`` causal invariance across 5 counterfactual suffix mutations.

    Holds prefix ``[0, cut)`` fixed and mutates suffix ``[cut, n)`` using all 5 counterfactuals:
    ``truncate``, ``shuffle``, ``reverse``, ``negate``, and ``perturb``.
    Any future leakage reports ``passed = False`` and the exact first ``offending_index``.
    """
    rows = list(build_offline_sample_timeline() if timeline_frames is None else timeline_frames)
    if len(rows) < 2:
        raise SuiPtbValidationError("INSUFFICIENT_TIMELINE", "prove_causality requires at least 2 frames")
    seed_i = _strict_int(seed, "seed", 0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c, "cut", 1, len(rows) - 1) for c in cuts})
    )
    if not boundaries:
        raise SuiPtbValidationError("EMPTY_CUTS", "Provide at least one cut strictly inside (0, len)")

    signal_fn: Callable[[Sequence], Sequence] = (
        fn if fn is not None else (lambda seq: causal_suite_digest_series(seq, max_age_ms=max_age_ms))
    )

    baseline = _encode_causal_prefix(signal_fn, rows, len(rows))
    rng = random.Random(seed_i)
    prefix_hashes: dict[int, str] = {}
    perturbation_names = ("truncate", "shuffle", "reverse", "negate", "perturb")

    for cut in boundaries:
        prefix = rows[:cut]
        suffix = rows[cut:]
        shuffled = suffix.copy()
        rng.shuffle(shuffled)
        variants = {
            "truncate": [],
            "shuffle": shuffled,
            "reverse": suffix[::-1],
            "negate": [_mutate_timeline_frame(r, rng, negate=True) for r in suffix],
            "perturb": [_mutate_timeline_frame(r, rng, negate=False) for r in shuffled],
        }
        expected = baseline[:cut]
        prefix_hashes[cut] = _prefix_sha256(expected)
        for pname in perturbation_names:
            observed = _encode_causal_prefix(signal_fn, prefix + variants[pname], cut)
            if observed != expected:
                offending = next(
                    i for i, (before, after) in enumerate(zip(expected, observed)) if before != after
                )
                return {
                    "passed": False,
                    "prefix_sha256": prefix_hashes,
                    "cut": cut,
                    "perturbation": pname,
                    "offending_index": offending,
                    "actual_sha256": _prefix_sha256(observed),
                    "cuts_checked": len(prefix_hashes),
                    "perturbations_checked": perturbation_names,
                }

    return {
        "passed": True,
        "prefix_sha256": prefix_hashes,
        "offending_index": None,
        "cuts_checked": len(prefix_hashes),
        "perturbations_checked": perturbation_names,
    }


# ---------------------------------------------------------------------------
# Deterministic offline sample fixtures (zero network)
# ---------------------------------------------------------------------------


def build_offline_sample_snapshot(now_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    """Build a complete deterministic Sui zero-contract PTB snapshot covering all verticals."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    fresh_ts = max(0, now - 600)

    return {
        "snapshot_ts_ms": fresh_ts,
        "sui_price_usd": _D("3.60"),
        "flash_pools": [
            {
                "provider": FLASH_DEEPBOOK_V3,
                "pool_id": "deepbook_v3_sui_usdc",
                "asset": "SUI",
                "available_amount": _D("1200000"),
                "fee_bps": _D("0"),
                "side": "base",
            },
            {
                "provider": FLASH_DEEPBOOK_V3,
                "pool_id": "deepbook_v3_sui_usdc",
                "asset": "USDC",
                "available_amount": _D("3500000"),
                "fee_bps": _D("0"),
                "side": "quote",
            },
            {
                "provider": FLASH_DEEPBOOK_V3,
                "pool_id": "deepbook_v3_usdb_usdc",
                "asset": "USDB",
                "available_amount": _D("850000"),
                "fee_bps": _D("0"),
                "side": "base",
            },
            {
                "provider": FLASH_NAVI,
                "pool_id": "navi_usdc_reserve",
                "asset": "USDC",
                "available_amount": _D("5000000"),
                "fee_bps": NAVI_FLASH_FEE_BPS,
                "side": "base",
            },
            {
                "provider": FLASH_SCALLOP,
                "pool_id": "scallop_sui_market",
                "asset": "SUI",
                "available_amount": _D("2500000"),
                "fee_bps": SCALLOP_FLASH_FEE_BPS,
                "side": "base",
            },
        ],
        "dex_pools": [
            {
                "pool_id": "cetus_sui_usdc_5bp",
                "dex_venue": "cetus",
                "asset_a": "SUI",
                "asset_b": "USDC",
                "liquidity_usd": _D("14000000"),
                "fee_bps": _D("5"),
            },
            {
                "pool_id": "deepbook_v3_sui_usdc_clob",
                "dex_venue": "deepbook_v3",
                "asset_a": "SUI",
                "asset_b": "USDC",
                "liquidity_usd": _D("18000000"),
                "fee_bps": _D("5"),
            },
            {
                "pool_id": "bluefin_wbtc_sui_10bp",
                "dex_venue": "bluefin",
                "asset_a": "wBTC",
                "asset_b": "SUI",
                "liquidity_usd": _D("6500000"),
                "fee_bps": _D("10"),
            },
            {
                "pool_id": "cetus_weth_sui_10bp",
                "dex_venue": "cetus",
                "asset_a": "wETH",
                "asset_b": "SUI",
                "liquidity_usd": _D("5800000"),
                "fee_bps": _D("10"),
            },
            {
                "pool_id": "aftermath_deep_weth_15bp",
                "dex_venue": "aftermath",
                "asset_a": "DEEP",
                "asset_b": "wETH",
                "liquidity_usd": _D("3200000"),
                "fee_bps": _D("15"),
            },
            {
                "pool_id": "cetus_usdb_usdc_5bp",
                "dex_venue": "cetus",
                "asset_a": "USDB",
                "asset_b": "USDC",
                "liquidity_usd": _D("4800000"),
                "fee_bps": _D("5"),
            },
            {
                "pool_id": "turbos_ssui_sui_5bp",
                "dex_venue": "turbos",
                "asset_a": "sSUI",
                "asset_b": "SUI",
                "liquidity_usd": _D("9000000"),
                "fee_bps": _D("5"),
            },
        ],
        "lst_opportunities": [
            # 1. SpringSui sSUI Discount leg on Cetus CLMM (buy discounted sSUI -> instant unstake -> SUI)
            {
                "opportunity_id": "lst_ssui_cetus_discount",
                "lst_symbol": "sSUI",
                "dex_venue": "cetus",
                "pool_id": "cetus_ssui_sui_5bp",
                "fair_nav_sui_per_lst": _D("1.0480"),
                "dex_spot_sui_per_lst": _D("1.0435"),
                "dex_liquidity_sui": _D("1800000"),
                "dex_fee_bps": _D("5"),
                "unstake_fee_bps": _D("1"),
                "instant_unstake_buffer_sui": _D("400000"),
                "timestamp_ms": fresh_ts,
                "auction_context": {"competitor_count": 2, "shio_available": True},
            },
            # 2. Haedal haSUI Premium leg on Bluefin Spot (mint haSUI at NAV -> sell premium haSUI)
            {
                "opportunity_id": "lst_hasui_bluefin_premium",
                "lst_symbol": "haSUI",
                "dex_venue": "bluefin",
                "pool_id": "bluefin_hasui_sui_5bp",
                "fair_nav_sui_per_lst": _D("1.0620"),
                "dex_spot_sui_per_lst": _D("1.0672"),
                "dex_liquidity_sui": _D("1250000"),
                "dex_fee_bps": _D("5"),
                "mint_fee_bps": _D("0"),
                "timestamp_ms": fresh_ts,
                "auction_context": {"competitor_count": 1, "shio_available": True},
            },
            # 3. AlphaFi stSUI Discount leg on Turbos (0.01% instant-unstake fee, uncontested -> PGA)
            {
                "opportunity_id": "lst_stsui_turbos_discount",
                "lst_symbol": "stSUI",
                "dex_venue": "turbos",
                "pool_id": "turbos_stsui_sui_5bp",
                "fair_nav_sui_per_lst": _D("1.0310"),
                "dex_spot_sui_per_lst": _D("1.0278"),
                "dex_liquidity_sui": _D("950000"),
                "dex_fee_bps": _D("5"),
                "unstake_fee_bps": _D("1"),
                "timestamp_ms": fresh_ts,
                "auction_context": {"competitor_count": 0, "shio_available": True, "shio_min_bid_usd": _D("0.10")},
            },
            # 4. Inside-fee-band skip check on DeepBook V3
            {
                "opportunity_id": "lst_ssui_deepbook_inside_band",
                "lst_symbol": "sSUI",
                "dex_venue": "deepbook_v3",
                "pool_id": "deepbook_v3_ssui_sui",
                "fair_nav_sui_per_lst": _D("1.0480"),
                "dex_spot_sui_per_lst": _D("1.0478"),
                "dex_liquidity_sui": _D("1500000"),
                "dex_fee_bps": _D("5"),
                "unstake_fee_bps": _D("1"),
                "timestamp_ms": fresh_ts,
            },
        ],
        "liquidation_opportunities": [
            # 1. Current ($64.2M borr) — 1-hop SUI -> USDC unwind
            {
                "opportunity_id": "liq_current_sui_usdc_01",
                "protocol": "current",
                "collateral_asset": "SUI",
                "debt_asset": "USDC",
                "debt_asset_price_usd": _D("1.00"),
                "health_factor": _D("0.96"),
                "collateral_value_usd": _D("88000"),
                "debt_value_usd": _D("72000"),
                "timestamp_ms": fresh_ts,
            },
            # 2. Suilend ($59.7M borr, 20% close factor, 5% bonus) — 2-hop wBTC -> SUI -> USDC
            {
                "opportunity_id": "liq_suilend_wbtc_usdc_02",
                "protocol": "suilend",
                "collateral_asset": "wBTC",
                "debt_asset": "USDC",
                "debt_asset_price_usd": _D("1.00"),
                "health_factor": _D("0.97"),
                "collateral_value_usd": _D("145000"),
                "debt_value_usd": _D("120000"),
                "timestamp_ms": fresh_ts,
            },
            # 3. NAVI ($45.6M borr, 35% close factor, 30% treasury bonus split) — 3-hop DEEP -> wETH -> SUI -> USDC
            {
                "opportunity_id": "liq_navi_deep_usdc_03",
                "protocol": "navi",
                "collateral_asset": "DEEP",
                "debt_asset": "USDC",
                "debt_asset_price_usd": _D("1.00"),
                "health_factor": _D("0.96"),
                "collateral_value_usd": _D("64000"),
                "debt_value_usd": _D("52000"),
                "timestamp_ms": fresh_ts,
            },
            # 4. Fluid Sui ($10M borr, multi-tick batch liquidation)
            {
                "opportunity_id": "liq_fluid_sui_tick_batch_04",
                "protocol": "fluid_sui",
                "collateral_asset": "SUI",
                "debt_asset": "USDC",
                "debt_asset_price_usd": _D("1.00"),
                "health_factor": _D("0.94"),
                "collateral_value_usd": _D("55000"),
                "debt_value_usd": _D("46000"),
                "ticks": [
                    {
                        "tick_id": "tick_-120",
                        "health_factor": _D("0.94"),
                        "collateral_value_usd": _D("22000"),
                        "debt_value_usd": _D("18500"),
                        "positions_in_tick": 4,
                    },
                    {
                        "tick_id": "tick_-125",
                        "health_factor": _D("0.97"),
                        "collateral_value_usd": _D("19000"),
                        "debt_value_usd": _D("15500"),
                        "positions_in_tick": 3,
                    },
                    {
                        "tick_id": "tick_-130_safe",
                        "health_factor": _D("1.08"),
                        "collateral_value_usd": _D("14000"),
                        "debt_value_usd": _D("12000"),
                        "positions_in_tick": 2,
                    },
                ],
                "timestamp_ms": fresh_ts,
            },
            # 5. Bucket V2 ($24.5M CDP, direct liquidation -> 2-hop SUI -> USDC -> USDB unwind)
            {
                "opportunity_id": "liq_bucket_v2_direct_05",
                "protocol": "bucket_v2",
                "collateral_asset": "SUI",
                "debt_asset": "USDB",
                "debt_asset_price_usd": _D("1.00"),
                "health_factor": _D("0.93"),
                "collateral_value_usd": _D("42000"),
                "debt_value_usd": _D("35000"),
                "bucket_mode": BUCKET_MODE_DIRECT,
                "timestamp_ms": fresh_ts,
            },
            # 6. Bucket V2 Stability Pool keeper trigger (zero flash loan needed)
            {
                "opportunity_id": "liq_bucket_v2_sp_06",
                "protocol": "bucket_v2",
                "collateral_asset": "SUI",
                "debt_asset": "USDB",
                "debt_asset_price_usd": _D("1.00"),
                "health_factor": _D("0.95"),
                "collateral_value_usd": _D("30000"),
                "debt_value_usd": _D("25000"),
                "bucket_mode": BUCKET_MODE_STABILITY_POOL,
                "stability_pool_usdb": _D("500000"),
                "sp_gas_compensation_usd": _D("8.00"),
                "sp_keeper_bonus_bps": _D("50"),
                "timestamp_ms": fresh_ts,
            },
        ],
        "bucket_usdb_opportunities": [
            {
                "opportunity_id": "usdb_psm_discount_arb_01",
                "dex_venue": "cetus",
                "pool_id": "cetus_usdb_usdc_5bp",
                "usdb_dex_price_usd": _D("0.9945"),
                "dex_liquidity_usd": _D("4800000"),
                "dex_fee_bps": _D("5"),
                "psm_out_fee_bps": _D("10"),
                "psm_usdc_reserve_usd": _D("1200000"),
                "timestamp_ms": fresh_ts,
            },
            {
                "opportunity_id": "usdb_psm_premium_arb_02",
                "dex_venue": "cetus",
                "pool_id": "cetus_usdb_usdc_5bp",
                "usdb_dex_price_usd": _D("1.0042"),
                "dex_liquidity_usd": _D("4800000"),
                "dex_fee_bps": _D("5"),
                "psm_in_fee_bps": _D("5"),
                "psm_mint_cap_usd": _D("1200000"),
                "timestamp_ms": fresh_ts,
            },
        ],
    }


def build_offline_sample_timeline(base_now_ms: int = SAMPLE_NOW_MS) -> list[dict[str, Any]]:
    """Build 6 deterministic time-ordered Sui PTB frames for causal prefix_sha256 proofs."""
    base = _strict_int(base_now_ms, "base_now_ms", 0, _MAX_EPOCH_MS)
    step_ms = 5_000
    sui_prices = (_D("3.60"), _D("3.52"), _D("3.41"), _D("3.18"), _D("2.95"), _D("3.30"))
    frames: list[dict[str, Any]] = []
    for idx, sui_px in enumerate(sui_prices):
        t_ms = base + idx * step_ms
        snap = build_offline_sample_snapshot(t_ms)
        snap["sui_price_usd"] = sui_px
        frames.append({"now_ms": t_ms, "snapshot": snap})
    return frames


# ---------------------------------------------------------------------------
# Atomic JSON writer & host-path-free CLI
# ---------------------------------------------------------------------------


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _canonical_bytes(payload) + b"\n"
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            temporary = Path(fh.name)
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.sui_ptb_zero_contract_engine",
        description="Offline Sui Zero-Contract PTB Flash-Loan Arbitrage & Liquidation Engine (Lane A).",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run built-in deterministic Sui PTB sample (zero network, zero contracts).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination JSON file written atomically (host-path-free, address-masked).",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=SAMPLE_NOW_MS,
        help="Explicit UTC epoch millisecond clock (no wall-clock reads).",
    )
    args = parser.parse_args(argv)

    try:
        snapshot = build_offline_sample_snapshot(now_ms=args.now_ms)
        report = evaluate_sui_ptb_suite(snapshot, now_ms=args.now_ms)
        if not verify_sui_ptb_report(report):
            raise SuiPtbValidationError("SELF_VERIFY_FAILED", "Generated Sui PTB report failed verification")
    except (SuiPtbValidationError, ThreePlaneIsolationError, ValueError, InvalidOperation) as exc:
        parser.error(str(exc))

    _write_json_atomic(args.out, report)
    print(
        _canonical_bytes({
            "out_file": args.out.name,
            "schema": report["schema"],
            "contracts_deployed_required": report["contracts_deployed_required"],
            "plan_sha256": report["plan_sha256"],
            "summary": report["summary"],
        }).decode("ascii")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
