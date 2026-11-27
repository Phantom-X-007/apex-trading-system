"""Offline Drop-In EVM Multi-Chain Opportunity & Liquidation Scanner (Wave 14-A).

Pure Lane A research and shadow-telemetry scanner (``PAPER_SHADOW_ONLY = True``,
``LIVE_ORDER_CAPABLE = False``) targeting APEX's top 4 zero-Solidity-edit EVM
expansion chains on the identical sealed ``ApexAtomicFlashExecutor.sol`` v2 bytecode
(``SEALED_BYTECODE_SHA256 = 776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642``):

1. **Avalanche C-Chain (43114):** Aave V3 ($115.5M volatile AVAX/BTC.b/WETH.e borrows,
   5 bp flash, 4.5%-10% liquidation bonus, Chainlink SVR governance watch flag) +
   cross-DEX public PGA arb across UniV3 (``STEP_V3_POOL``), Pharaoh V3/DLMM & LFJ
   (``STEP_ROUTER_CALL``), 1.05s blocks, ~$0.0227/tx gas.
2. **X Layer (196, OKX):** All 5 sealed Paths A-E — Morpho Blue (0 bp flash loan +
   Path E ``onMorphoLiquidate`` callback) + Aave V3 ($74.3M open public liquidations,
   no SVR) + UniV3 <-> Kaliber/PotatoSwap arb, ~$0.0008/tx gas.
3. **Flare (14):** Enshrined FTSOv2 protocol oracle (0% OEV leakage) + Morpho Blue
   ($17.3M volatile FXRP/WFLR debt) + SparkDEX Algebra (``STEP_ALGEBRA_POOL``) <->
   Enosys V3 (``STEP_V3_POOL``) direct-callback 0-bp flash arb, ~$0.0012/tx gas.
4. **Plasma (9745):** Enforces ``PASSIVE_LIQ_WATCHDOG`` mode — rejects DEX arb waste
   ($4.7M/d shallow DEX) and tracks strictly $425M Aave V3 sUSDe/USDe/WETH stress-day
   liquidation convexity (5.5%-8.5% bonus) with exact shallow-DEX ``debt_to_cover``
   slippage capping.

Zero-Trust & Purity Guarantees
------------------------------
- ZERO imports from ``apex.live`` or wallet/signing/network libraries.
- ZERO network calls, ZERO wall-clock reads (explicit ``now_ms`` required), ZERO private
  keys, ZERO transaction signing or broadcasting.
- Exact 60-digit ``decimal.Decimal`` arithmetic inside an isolated context trapping
  ``InvalidOperation``, ``DivisionByZero``, and ``Overflow``.
- Fail closed on NaN, sNaN, Inf, bool, stale/future timestamps, non-positive prices,
  zero/negative liquidity, Permit2-only routers, bytecode seal mismatch, or Chainlink
  SVR activation override.
- Host-path-free, address-masked canonical JSON output with tamper-evident
  ``report_sha256`` (verified in constant time by ``verify_dropin_scan``) and
  bit-for-bit ``prefix_sha256`` causality proof (``prove_causality``).

Usage
-----
    python -m apex.avalanche_xlayer_scanner --offline-sample --out state/avalanche_xlayer_scanner.json
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import math
import os
import random
import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass
from decimal import (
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
# Module-level Lane A boundary & sealed-bytecode constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED = True
SCHEMA = "apex.avalanche_xlayer_scanner.v1"

SEALED_BYTECODE_SHA256 = "776128b76448c32277cc9bb3704d949f493cef7c18bbe875264e0c2ee2875642"
SEALED_SOURCE_SHA256 = "83718c4da2b6530e0a7f1d04522e84f5c161d619242812c637e98c3f99fb2e79"

# Exact step & flash constants mirrored from contracts/ApexAtomicFlashExecutor.sol
STEP_V3_POOL = 1
STEP_ALGEBRA_POOL = 2
STEP_ROUTER_CALL = 3
VALID_STEP_KINDS: frozenset[int] = frozenset({STEP_V3_POOL, STEP_ALGEBRA_POOL, STEP_ROUTER_CALL})
DIRECT_POOL_STEP_KINDS: frozenset[int] = frozenset({STEP_V3_POOL, STEP_ALGEBRA_POOL})

FLASH_MORPHO = 1
FLASH_AAVE = 2

PATH_A_MORPHO_FLASH_ARB = "PATH_A_MORPHO_FLASH_ARB"
PATH_B_AAVE_FLASH_ARB = "PATH_B_AAVE_FLASH_ARB"
PATH_C_AAVE_LIQUIDATION = "PATH_C_AAVE_LIQUIDATION"
PATH_D_V3_FLASH_ARB = "PATH_D_V3_FLASH_ARB"
PATH_E_MORPHO_LIQUIDATION = "PATH_E_MORPHO_LIQUIDATION"

ALL_SEALED_PATHS: tuple[str, ...] = (
    PATH_A_MORPHO_FLASH_ARB,
    PATH_B_AAVE_FLASH_ARB,
    PATH_C_AAVE_LIQUIDATION,
    PATH_D_V3_FLASH_ARB,
    PATH_E_MORPHO_LIQUIDATION,
)

# Top 4 zero-Solidity-edit expansion chains
CHAIN_AVALANCHE = 43114
CHAIN_XLAYER = 196
CHAIN_FLARE = 14
CHAIN_PLASMA = 9745

SUPPORTED_CHAIN_IDS: tuple[int, ...] = (
    CHAIN_AVALANCHE,
    CHAIN_XLAYER,
    CHAIN_FLARE,
    CHAIN_PLASMA,
)

MODE_ACTIVE_FULL = "ACTIVE_ARB_AND_LIQ"
MODE_PASSIVE_LIQ_WATCHDOG = "PASSIVE_LIQ_WATCHDOG"
MODE_PGA_ARB_ROTATED = "PGA_ARB_ROTATED_SVR_ACTIVE"

PROTOCOL_AAVE_V3 = "aave_v3"
PROTOCOL_MORPHO_BLUE = "morpho_blue"
VALID_LENDING_PROTOCOLS: frozenset[str] = frozenset({PROTOCOL_AAVE_V3, PROTOCOL_MORPHO_BLUE})

# Exact 60-digit Decimal arithmetic context
_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HUNDRED = _D("100")
_BPS = _D("10000")
_JSON_QUANTUM = _D("1e-18")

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

MORPHO_LIQUIDATION_CURSOR = _D("0.3")
MORPHO_MAX_LIF = _D("1.15")

DEFAULT_STRESS_SHOCKS_PCT: tuple[Decimal, ...] = (
    _D("-5"),
    _D("-10"),
    _D("-15"),
    _D("-20"),
    _D("-25"),
)

SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z
_MAX_EPOCH_MS = 253_402_300_799_999

# Strict input & output sanitization regexes
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,96}$")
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
    "signingkey", "solverkey", "token", "walletkey", "walletprivatekey",
    "customerid", "customer", "customers", "customeremail", "customerwallet",
    "customerorders", "email", "emailaddress", "phone", "phonenumber",
    "fullname", "firstname", "lastname", "ssn", "taxid", "passport", "kyc", "pii",
})
_FORBIDDEN_PREFIXES: tuple[str, ...] = ("customer",)

__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "THREE_PLANE_ISOLATED",
    "SCHEMA",
    "SEALED_BYTECODE_SHA256",
    "SEALED_SOURCE_SHA256",
    "STEP_V3_POOL",
    "STEP_ALGEBRA_POOL",
    "STEP_ROUTER_CALL",
    "FLASH_MORPHO",
    "FLASH_AAVE",
    "PATH_A_MORPHO_FLASH_ARB",
    "PATH_B_AAVE_FLASH_ARB",
    "PATH_C_AAVE_LIQUIDATION",
    "PATH_D_V3_FLASH_ARB",
    "PATH_E_MORPHO_LIQUIDATION",
    "ALL_SEALED_PATHS",
    "CHAIN_AVALANCHE",
    "CHAIN_XLAYER",
    "CHAIN_FLARE",
    "CHAIN_PLASMA",
    "SUPPORTED_CHAIN_IDS",
    "MODE_ACTIVE_FULL",
    "MODE_PASSIVE_LIQ_WATCHDOG",
    "MODE_PGA_ARB_ROTATED",
    "PROTOCOL_AAVE_V3",
    "PROTOCOL_MORPHO_BLUE",
    "DEFAULT_STRESS_SHOCKS_PCT",
    "SAMPLE_NOW_MS",
    "ThreePlaneIsolationError",
    "ScannerValidationError",
    "ChainProfile",
    "AVALANCHE_PROFILE",
    "XLAYER_PROFILE",
    "FLARE_PROFILE",
    "PLASMA_PROFILE",
    "DROPIN_CHAIN_PROFILES",
    "CHAIN_SLUG_TO_ID",
    "DropInScannerConfig",
    "DexPoolQuote",
    "LendingPosition",
    "scrub_telemetry_str",
    "resolve_chain_profile",
    "morpho_liquidation_bonus_bps",
    "select_arb_execution_path",
    "select_liquidation_execution_path",
    "evaluate_dex_arb_opportunity",
    "evaluate_liquidation_position",
    "project_stress_cliffs",
    "check_svr_rotation",
    "scan_dropin_chains",
    "verify_dropin_scan",
    "causal_scan_digest_series",
    "prove_causality",
    "build_offline_sample_snapshots",
    "build_offline_sample_timeline",
    "main",
]


class ThreePlaneIsolationError(ValueError):
    """Input contained forbidden private-key, credential, or customer PII keys."""


class ScannerValidationError(ValueError):
    """Fail-closed validation error for non-finite, malformed, or out-of-range inputs."""


# ---------------------------------------------------------------------------
# Strict fail-closed validation, redaction & canonical JSON helpers
# ---------------------------------------------------------------------------


def _strict_decimal(value: object, name: str) -> Decimal:
    """Parse exact finite Decimal; fail closed on bool, None, NaN, sNaN, and +/-Inf."""
    if isinstance(value, bool) or value is None:
        raise ScannerValidationError(f"{name} must be a finite numeric value, got {type(value).__name__}")
    if isinstance(value, Decimal):
        out = value
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ScannerValidationError(f"{name} must be finite (NaN/Inf rejected)")
        with localcontext(_CTX):
            out = Decimal(str(value))
    elif isinstance(value, Integral):
        out = Decimal(int(value))
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ScannerValidationError(f"{name} must not be empty")
        try:
            with localcontext(_CTX):
                out = Decimal(raw)
        except InvalidOperation as exc:
            raise ScannerValidationError(f"{name} must be a finite numeric value") from exc
    else:
        raise ScannerValidationError(f"{name} must be a finite numeric value, got {type(value).__name__}")
    if not out.is_finite():
        raise ScannerValidationError(f"{name} must be finite (NaN/Inf rejected)")
    return out


def _strict_positive_decimal(value: object, name: str) -> Decimal:
    d = _strict_decimal(value, name)
    if d <= _ZERO:
        raise ScannerValidationError(f"{name} must be strictly positive, got {d}")
    return d


def _strict_nonneg_decimal(value: object, name: str) -> Decimal:
    d = _strict_decimal(value, name)
    if d < _ZERO:
        raise ScannerValidationError(f"{name} must be non-negative, got {d}")
    return d


def _strict_share(value: object, name: str) -> Decimal:
    d = _strict_decimal(value, name)
    if d < _ZERO or d > _ONE:
        raise ScannerValidationError(f"{name} must lie in [0, 1], got {d}")
    return d


def _strict_int(value: object, name: str, minimum: int = 0, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise ScannerValidationError(f"{name} must be an integer")
    ival = int(value)
    if ival < minimum:
        raise ScannerValidationError(f"{name} must be >= {minimum}")
    if maximum is not None and ival > maximum:
        raise ScannerValidationError(f"{name} must be <= {maximum}")
    return ival


def _strict_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ScannerValidationError(f"{name} must be a bool")
    return value


def _strict_identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_RE.match(value):
        raise ScannerValidationError(f"{name} must match [A-Za-z0-9_.:/-]{{1,96}}")
    return value


def _normalize_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _check_forbidden_keys(obj: object) -> None:
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                nk = _normalize_key(k)
                if nk in _FORBIDDEN_KEYS or any(nk.startswith(p) for p in _FORBIDDEN_PREFIXES):
                    raise ThreePlaneIsolationError(f"forbidden key rejected: {k!r}")
            _check_forbidden_keys(v)
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            _check_forbidden_keys(item)


def _scrub_url_match(match: re.Match[str]) -> str:
    raw = match.group(0)
    tail = ""
    while raw and raw[-1] in _TRAILING_URL_PUNCT:
        tail = raw[-1] + tail
        raw = raw[:-1]
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return f"[REDACTED_URL]{tail}"
    scheme = (parsed.scheme or "").lower()
    host = parsed.hostname or ""
    if not scheme or not host:
        return f"[REDACTED_URL]{tail}"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{scheme}://{host}/***{tail}"


def scrub_telemetry_str(value: str) -> str:
    """Scrub host paths, 0x40 addresses (masked 0x1234...abcd), 0x64 hex literals, URLs, and tokens."""
    if not isinstance(value, str):
        raise TypeError(f"scrub_telemetry_str expects str, got {type(value).__name__}")
    out = _PEM_RE.sub("[REDACTED_PEM]", value)
    out = _URL_RE.sub(_scrub_url_match, out)
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _API_TOKEN_RE.sub("[REDACTED_TOKEN]", out)
    out = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", out)
    out = _HEX64_RE.sub("0x[REDACTED_HEX64]", out)
    out = _HEX40_RE.sub(lambda m: f"0x{m.group(1)}...{m.group(2)}", out)
    out = _WIN_PATH_RE.sub("<HOST_PATH>", out)
    out = _UNC_PATH_RE.sub("<HOST_PATH>", out)
    out = _POSIX_HOST_PATH_RE.sub("<HOST_PATH>", out)
    out = _TILDE_PATH_RE.sub("<HOST_PATH>", out)
    return out


def _format_decimal(value: Decimal) -> str:
    if not value.is_finite():
        raise ScannerValidationError("cannot serialize non-finite Decimal")
    with localcontext(_JSON_CTX):
        q = value.quantize(_JSON_QUANTUM, rounding=ROUND_HALF_EVEN)
        normalized = q.normalize()
        if normalized == _ZERO:
            return "0"
        text = format(normalized, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text


def _json_value(obj: object) -> Any:
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, Decimal):
        return _format_decimal(obj)
    if isinstance(obj, str):
        return scrub_telemetry_str(obj)
    if isinstance(obj, Mapping):
        _check_forbidden_keys(obj)
        return {str(k): _json_value(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_json_value(x) for x in obj]
    if hasattr(obj, "__dataclass_fields__"):
        return _json_value(asdict(obj))
    raise TypeError(f"unsupported canonical JSON type: {type(obj).__name__}")


def _canonical_bytes(payload: object) -> bytes:
    cleaned = _json_value(payload)
    return json.dumps(cleaned, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _sha256_canonical(payload: object) -> str:
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


# ---------------------------------------------------------------------------
# Per-chain zero-Solidity-edit profiles (sealed ApexAtomicFlashExecutor.sol v2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChainProfile:
    """Verified drop-in EVM venue configuration matching sealed v2 Paths A-E."""

    chain_id: int
    chain_slug: str
    display_name: str
    tvl_usd: Decimal
    dex_daily_volume_usd: Decimal
    aave_v3_borrow_usd: Decimal
    morpho_borrow_usd: Decimal
    block_time_s: Decimal
    avg_tx_gas_usd: Decimal
    aave_flash_fee_bps: Decimal | None
    morpho_flash_fee_bps: Decimal | None
    liq_bonus_bps_min: Decimal
    liq_bonus_bps_max: Decimal
    supported_paths: tuple[str, ...]
    supported_step_kinds: tuple[int, ...]
    dex_venues: tuple[tuple[str, int], ...]
    operating_mode: str
    oracle_architecture: str
    oev_leakage_share: Decimal
    svr_watch_enabled: bool
    svr_active_default: bool
    svr_capture_share_if_active: Decimal
    pga_public_auction: bool
    default_arb_win_prob: Decimal
    default_liq_win_prob: Decimal
    default_pga_bid_share: Decimal
    shallow_dex_max_impact_fraction: Decimal
    expected_daily_mean_low_usd: Decimal
    expected_daily_mean_high_usd: Decimal
    crash_day_spike_low_usd: Decimal
    crash_day_spike_high_usd: Decimal
    monthly_infra_low_usd: Decimal
    monthly_infra_high_usd: Decimal
    sealed_bytecode_sha256: str = SEALED_BYTECODE_SHA256

    @property
    def has_morpho_zero_bp_flash(self) -> bool:
        return self.morpho_flash_fee_bps == _ZERO and (
            PATH_A_MORPHO_FLASH_ARB in self.supported_paths
            or PATH_E_MORPHO_LIQUIDATION in self.supported_paths
        )

    @property
    def has_aave_v3(self) -> bool:
        return self.aave_v3_borrow_usd > _ZERO and PATH_C_AAVE_LIQUIDATION in self.supported_paths

    @property
    def is_passive_liq_watchdog(self) -> bool:
        return self.operating_mode == MODE_PASSIVE_LIQ_WATCHDOG

    @property
    def is_enshrined_zero_oev(self) -> bool:
        return self.oracle_architecture == "ENSHRINED_FTSOV2_ZERO_OEV" and self.oev_leakage_share == _ZERO

    @property
    def monthly_infra_mid_usd(self) -> Decimal:
        with localcontext(_CTX):
            return (self.monthly_infra_low_usd + self.monthly_infra_high_usd) / _TWO


AVALANCHE_PROFILE = ChainProfile(
    chain_id=CHAIN_AVALANCHE,
    chain_slug="avalanche",
    display_name="Avalanche C-Chain (43114)",
    tvl_usd=_D("435400000"),
    dex_daily_volume_usd=_D("71200000"),
    aave_v3_borrow_usd=_D("115500000"),
    morpho_borrow_usd=_D("0"),
    block_time_s=_D("1.05"),
    avg_tx_gas_usd=_D("0.0227"),
    aave_flash_fee_bps=_D("5"),
    morpho_flash_fee_bps=None,
    liq_bonus_bps_min=_D("450"),
    liq_bonus_bps_max=_D("1000"),
    supported_paths=(
        PATH_B_AAVE_FLASH_ARB,
        PATH_C_AAVE_LIQUIDATION,
        PATH_D_V3_FLASH_ARB,
    ),
    supported_step_kinds=(STEP_V3_POOL, STEP_ALGEBRA_POOL, STEP_ROUTER_CALL),
    dex_venues=(
        ("univ3", STEP_V3_POOL),
        ("pharaoh_v3", STEP_V3_POOL),
        ("pharaoh_dlmm", STEP_ROUTER_CALL),
        ("lfj", STEP_ROUTER_CALL),
    ),
    operating_mode=MODE_ACTIVE_FULL,
    oracle_architecture="CHAINLINK_PUSH_PUBLIC_PGA",
    oev_leakage_share=_D("0"),
    svr_watch_enabled=True,
    svr_active_default=False,
    svr_capture_share_if_active=_D("0.85"),
    pga_public_auction=True,
    default_arb_win_prob=_D("0.42"),
    default_liq_win_prob=_D("0.38"),
    default_pga_bid_share=_D("0.25"),
    shallow_dex_max_impact_fraction=_D("0.25"),
    expected_daily_mean_low_usd=_D("65"),
    expected_daily_mean_high_usd=_D("155"),
    crash_day_spike_low_usd=_D("1200"),
    crash_day_spike_high_usd=_D("6000"),
    monthly_infra_low_usd=_D("120"),
    monthly_infra_high_usd=_D("220"),
)

XLAYER_PROFILE = ChainProfile(
    chain_id=CHAIN_XLAYER,
    chain_slug="xlayer",
    display_name="X Layer (196, OKX)",
    tvl_usd=_D("256700000"),
    dex_daily_volume_usd=_D("38900000"),
    aave_v3_borrow_usd=_D("74300000"),
    morpho_borrow_usd=_D("15300000"),
    block_time_s=_D("1.00"),
    avg_tx_gas_usd=_D("0.0008"),
    aave_flash_fee_bps=_D("5"),
    morpho_flash_fee_bps=_D("0"),
    liq_bonus_bps_min=_D("450"),
    liq_bonus_bps_max=_D("1000"),
    supported_paths=ALL_SEALED_PATHS,
    supported_step_kinds=(STEP_V3_POOL, STEP_ALGEBRA_POOL, STEP_ROUTER_CALL),
    dex_venues=(
        ("univ3", STEP_V3_POOL),
        ("kaliber", STEP_V3_POOL),
        ("potatoswap", STEP_ROUTER_CALL),
    ),
    operating_mode=MODE_ACTIVE_FULL,
    oracle_architecture="PUBLIC_ORACLE_NO_SVR",
    oev_leakage_share=_D("0"),
    svr_watch_enabled=False,
    svr_active_default=False,
    svr_capture_share_if_active=_D("0.85"),
    pga_public_auction=True,
    default_arb_win_prob=_D("0.48"),
    default_liq_win_prob=_D("0.45"),
    default_pga_bid_share=_D("0.20"),
    shallow_dex_max_impact_fraction=_D("0.25"),
    expected_daily_mean_low_usd=_D("45"),
    expected_daily_mean_high_usd=_D("120"),
    crash_day_spike_low_usd=_D("600"),
    crash_day_spike_high_usd=_D("3500"),
    monthly_infra_low_usd=_D("100"),
    monthly_infra_high_usd=_D("180"),
)

FLARE_PROFILE = ChainProfile(
    chain_id=CHAIN_FLARE,
    chain_slug="flare",
    display_name="Flare (14)",
    tvl_usd=_D("130000000"),
    dex_daily_volume_usd=_D("18500000"),
    aave_v3_borrow_usd=_D("0"),
    morpho_borrow_usd=_D("17300000"),
    block_time_s=_D("1.80"),
    avg_tx_gas_usd=_D("0.0012"),
    aave_flash_fee_bps=None,
    morpho_flash_fee_bps=_D("0"),
    liq_bonus_bps_min=_D("300"),
    liq_bonus_bps_max=_D("1500"),
    supported_paths=(
        PATH_A_MORPHO_FLASH_ARB,
        PATH_D_V3_FLASH_ARB,
        PATH_E_MORPHO_LIQUIDATION,
    ),
    supported_step_kinds=(STEP_V3_POOL, STEP_ALGEBRA_POOL),
    dex_venues=(
        ("sparkdex_algebra", STEP_ALGEBRA_POOL),
        ("enosys_v3", STEP_V3_POOL),
    ),
    operating_mode=MODE_ACTIVE_FULL,
    oracle_architecture="ENSHRINED_FTSOV2_ZERO_OEV",
    oev_leakage_share=_D("0"),
    svr_watch_enabled=False,
    svr_active_default=False,
    svr_capture_share_if_active=_D("0"),
    pga_public_auction=True,
    default_arb_win_prob=_D("0.55"),
    default_liq_win_prob=_D("0.55"),
    default_pga_bid_share=_D("0.15"),
    shallow_dex_max_impact_fraction=_D("0.25"),
    expected_daily_mean_low_usd=_D("20"),
    expected_daily_mean_high_usd=_D("55"),
    crash_day_spike_low_usd=_D("300"),
    crash_day_spike_high_usd=_D("1500"),
    monthly_infra_low_usd=_D("60"),
    monthly_infra_high_usd=_D("100"),
)

PLASMA_PROFILE = ChainProfile(
    chain_id=CHAIN_PLASMA,
    chain_slug="plasma",
    display_name="Plasma (9745)",
    tvl_usd=_D("385800000"),
    dex_daily_volume_usd=_D("4700000"),
    aave_v3_borrow_usd=_D("425000000"),
    morpho_borrow_usd=_D("0"),
    block_time_s=_D("1.00"),
    avg_tx_gas_usd=_D("0.0001"),
    aave_flash_fee_bps=_D("5"),
    morpho_flash_fee_bps=None,
    liq_bonus_bps_min=_D("550"),
    liq_bonus_bps_max=_D("850"),
    supported_paths=(PATH_C_AAVE_LIQUIDATION,),
    supported_step_kinds=(STEP_V3_POOL, STEP_ROUTER_CALL),
    dex_venues=(("plasma_shallow_v3", STEP_V3_POOL),),
    operating_mode=MODE_PASSIVE_LIQ_WATCHDOG,
    oracle_architecture="AAVE_V3_NO_SVR_PASSIVE_WATCHDOG",
    oev_leakage_share=_D("0"),
    svr_watch_enabled=False,
    svr_active_default=False,
    svr_capture_share_if_active=_D("0.85"),
    pga_public_auction=True,
    default_arb_win_prob=_D("0"),
    default_liq_win_prob=_D("0.50"),
    default_pga_bid_share=_D("0.15"),
    shallow_dex_max_impact_fraction=_D("0.15"),
    expected_daily_mean_low_usd=_D("0"),
    expected_daily_mean_high_usd=_D("5"),
    crash_day_spike_low_usd=_D("1500"),
    crash_day_spike_high_usd=_D("12000"),
    monthly_infra_low_usd=_D("50"),
    monthly_infra_high_usd=_D("90"),
)

DROPIN_CHAIN_PROFILES: Mapping[int, ChainProfile] = {
    CHAIN_AVALANCHE: AVALANCHE_PROFILE,
    CHAIN_XLAYER: XLAYER_PROFILE,
    CHAIN_FLARE: FLARE_PROFILE,
    CHAIN_PLASMA: PLASMA_PROFILE,
}

CHAIN_SLUG_TO_ID: Mapping[str, int] = {
    "avalanche": CHAIN_AVALANCHE,
    "avax": CHAIN_AVALANCHE,
    "43114": CHAIN_AVALANCHE,
    "xlayer": CHAIN_XLAYER,
    "x_layer": CHAIN_XLAYER,
    "x-layer": CHAIN_XLAYER,
    "196": CHAIN_XLAYER,
    "flare": CHAIN_FLARE,
    "flr": CHAIN_FLARE,
    "14": CHAIN_FLARE,
    "plasma": CHAIN_PLASMA,
    "9745": CHAIN_PLASMA,
}


def resolve_chain_profile(chain: int | str) -> ChainProfile:
    """Resolve a chain ID or canonical slug into its immutable ``ChainProfile``."""
    if isinstance(chain, bool):
        raise ScannerValidationError("chain identifier must not be bool")
    if isinstance(chain, Integral):
        cid = int(chain)
        if cid in DROPIN_CHAIN_PROFILES:
            return DROPIN_CHAIN_PROFILES[cid]
        raise ScannerValidationError(f"unsupported drop-in chain_id: {cid}")
    if isinstance(chain, str):
        key = chain.strip().lower()
        if key in CHAIN_SLUG_TO_ID:
            return DROPIN_CHAIN_PROFILES[CHAIN_SLUG_TO_ID[key]]
        raise ScannerValidationError(f"unsupported drop-in chain slug: {chain!r}")
    raise ScannerValidationError(f"chain must be int or str, got {type(chain).__name__}")


# ---------------------------------------------------------------------------
# Scanner configuration & input records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DropInScannerConfig:
    """Guardrails and simulation assumptions for the multi-chain drop-in scanner."""

    max_telemetry_age_ms: int = 15_000
    min_arb_net_profit_usd: Decimal = _D("0.50")
    min_liq_net_profit_usd: Decimal = _D("1.00")
    max_arb_notional_usd: Decimal = _D("250000")
    max_single_liq_repay_usd: Decimal = _D("500000")
    max_arb_pool_utilization: Decimal = _D("0.20")
    max_liq_slippage_bps: Decimal = _D("250")
    full_close_hf_threshold: Decimal = _D("0.95")
    arb_daily_opportunity_multiplier: Decimal = _D("12")
    liq_daily_opportunity_multiplier: Decimal = _D("1")
    pga_arb_reallocation_uplift_share: Decimal = _D("0.20")
    stress_shocks_pct: tuple[Decimal, ...] = DEFAULT_STRESS_SHOCKS_PCT
    svr_activation_override: bool = False
    expected_bytecode_sha256: str = SEALED_BYTECODE_SHA256

    def __post_init__(self) -> None:
        max_age = _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0)
        min_arb = _strict_positive_decimal(self.min_arb_net_profit_usd, "min_arb_net_profit_usd")
        min_liq = _strict_positive_decimal(self.min_liq_net_profit_usd, "min_liq_net_profit_usd")
        max_arb_notional = _strict_positive_decimal(self.max_arb_notional_usd, "max_arb_notional_usd")
        max_liq_repay = _strict_positive_decimal(self.max_single_liq_repay_usd, "max_single_liq_repay_usd")
        max_arb_util = _strict_share(self.max_arb_pool_utilization, "max_arb_pool_utilization")
        if max_arb_util <= _ZERO:
            raise ScannerValidationError("max_arb_pool_utilization must be > 0")
        max_liq_slip = _strict_positive_decimal(self.max_liq_slippage_bps, "max_liq_slippage_bps")
        if max_liq_slip >= _BPS:
            raise ScannerValidationError("max_liq_slippage_bps must be < 10000")
        hf_thresh = _strict_share(self.full_close_hf_threshold, "full_close_hf_threshold")
        arb_mult = _strict_nonneg_decimal(self.arb_daily_opportunity_multiplier, "arb_daily_opportunity_multiplier")
        liq_mult = _strict_nonneg_decimal(self.liq_daily_opportunity_multiplier, "liq_daily_opportunity_multiplier")
        uplift = _strict_share(self.pga_arb_reallocation_uplift_share, "pga_arb_reallocation_uplift_share")
        svr_ov = _strict_bool(self.svr_activation_override, "svr_activation_override")
        if not isinstance(self.expected_bytecode_sha256, str) or not _SHA256_RE.match(self.expected_bytecode_sha256):
            raise ScannerValidationError("expected_bytecode_sha256 must be a 64-hex SHA-256 digest")

        if not isinstance(self.stress_shocks_pct, Sequence) or isinstance(self.stress_shocks_pct, (str, bytes)):
            raise ScannerValidationError("stress_shocks_pct must be a sequence of negative percentages")
        parsed_shocks: list[Decimal] = []
        for idx, s in enumerate(self.stress_shocks_pct):
            sd = _strict_decimal(s, f"stress_shocks_pct[{idx}]")
            if sd >= _ZERO or sd <= -_HUNDRED:
                raise ScannerValidationError(f"stress_shocks_pct[{idx}] must lie in (-100, 0), got {sd}")
            parsed_shocks.append(sd)
        if not parsed_shocks:
            raise ScannerValidationError("stress_shocks_pct must be non-empty")
        shocks_sorted = tuple(sorted(set(parsed_shocks), reverse=True))

        object.__setattr__(self, "max_telemetry_age_ms", max_age)
        object.__setattr__(self, "min_arb_net_profit_usd", min_arb)
        object.__setattr__(self, "min_liq_net_profit_usd", min_liq)
        object.__setattr__(self, "max_arb_notional_usd", max_arb_notional)
        object.__setattr__(self, "max_single_liq_repay_usd", max_liq_repay)
        object.__setattr__(self, "max_arb_pool_utilization", max_arb_util)
        object.__setattr__(self, "max_liq_slippage_bps", max_liq_slip)
        object.__setattr__(self, "full_close_hf_threshold", hf_thresh)
        object.__setattr__(self, "arb_daily_opportunity_multiplier", arb_mult)
        object.__setattr__(self, "liq_daily_opportunity_multiplier", liq_mult)
        object.__setattr__(self, "pga_arb_reallocation_uplift_share", uplift)
        object.__setattr__(self, "stress_shocks_pct", shocks_sorted)
        object.__setattr__(self, "svr_activation_override", svr_ov)
        object.__setattr__(self, "expected_bytecode_sha256", self.expected_bytecode_sha256.lower())


@dataclass(frozen=True)
class DexPoolQuote:
    """Single DEX pool quote on a drop-in EVM chain."""

    pool_id: str
    dex_name: str
    pair: str
    base_asset: str
    quote_asset: str
    mid_price: Decimal
    fee_bps: Decimal
    liquidity_usd: Decimal
    step_kind: int
    ts_ms: int
    is_permit2_only: bool = False

    def __post_init__(self) -> None:
        pid = _strict_identifier(self.pool_id, "pool_id")
        dex = _strict_identifier(self.dex_name, "dex_name")
        pair = _strict_identifier(self.pair, "pair")
        base = _strict_identifier(self.base_asset, "base_asset")
        quote = _strict_identifier(self.quote_asset, "quote_asset")
        px = _strict_positive_decimal(self.mid_price, "mid_price")
        fee = _strict_nonneg_decimal(self.fee_bps, "fee_bps")
        if fee >= _D("5000"):
            raise ScannerValidationError(f"fee_bps must lie in [0, 5000), got {fee}")
        liq = _strict_positive_decimal(self.liquidity_usd, "liquidity_usd")
        sk = _strict_int(self.step_kind, "step_kind", STEP_V3_POOL, STEP_ROUTER_CALL)
        if sk not in VALID_STEP_KINDS:
            raise ScannerValidationError(f"invalid step_kind: {sk}")
        ts = _strict_int(self.ts_ms, "ts_ms", 0, _MAX_EPOCH_MS)
        p2 = _strict_bool(self.is_permit2_only, "is_permit2_only")

        object.__setattr__(self, "pool_id", pid)
        object.__setattr__(self, "dex_name", dex)
        object.__setattr__(self, "pair", pair)
        object.__setattr__(self, "base_asset", base)
        object.__setattr__(self, "quote_asset", quote)
        object.__setattr__(self, "mid_price", px)
        object.__setattr__(self, "fee_bps", fee)
        object.__setattr__(self, "liquidity_usd", liq)
        object.__setattr__(self, "step_kind", sk)
        object.__setattr__(self, "ts_ms", ts)
        object.__setattr__(self, "is_permit2_only", p2)


@dataclass(frozen=True)
class LendingPosition:
    """Public lending borrow position on Aave V3 or Morpho Blue."""

    position_id: str
    protocol: str
    collateral_asset: str
    debt_asset: str
    collateral_qty: Decimal
    debt_usd: Decimal
    lltv: Decimal
    dex_exit_liquidity_usd: Decimal
    ts_ms: int
    liquidation_bonus_bps: Decimal | None = None
    close_factor: Decimal = _D("0.50")
    dex_exit_fee_bps: Decimal = _D("30")
    is_emode_correlated: bool = False

    def __post_init__(self) -> None:
        pid = _strict_identifier(self.position_id, "position_id")
        proto = _strict_identifier(self.protocol, "protocol").lower()
        if proto not in VALID_LENDING_PROTOCOLS:
            raise ScannerValidationError(f"unsupported protocol: {proto!r}")
        col_asset = _strict_identifier(self.collateral_asset, "collateral_asset")
        debt_asset = _strict_identifier(self.debt_asset, "debt_asset")
        qty = _strict_positive_decimal(self.collateral_qty, "collateral_qty")
        debt = _strict_positive_decimal(self.debt_usd, "debt_usd")
        lltv = _strict_decimal(self.lltv, "lltv")
        if lltv <= _ZERO or lltv > _ONE:
            raise ScannerValidationError(f"lltv must lie in (0, 1], got {lltv}")
        exit_liq = _strict_positive_decimal(self.dex_exit_liquidity_usd, "dex_exit_liquidity_usd")
        ts = _strict_int(self.ts_ms, "ts_ms", 0, _MAX_EPOCH_MS)
        if self.liquidation_bonus_bps is None:
            if proto == PROTOCOL_MORPHO_BLUE:
                bonus = morpho_liquidation_bonus_bps(lltv)
            else:
                raise ScannerValidationError("liquidation_bonus_bps is required for aave_v3 positions")
        else:
            bonus = _strict_nonneg_decimal(self.liquidation_bonus_bps, "liquidation_bonus_bps")
            if bonus >= _BPS:
                raise ScannerValidationError(f"liquidation_bonus_bps must be < 10000, got {bonus}")
        cf = _strict_decimal(self.close_factor, "close_factor")
        if cf <= _ZERO or cf > _ONE:
            raise ScannerValidationError(f"close_factor must lie in (0, 1], got {cf}")
        exit_fee = _strict_nonneg_decimal(self.dex_exit_fee_bps, "dex_exit_fee_bps")
        if exit_fee >= _D("5000"):
            raise ScannerValidationError(f"dex_exit_fee_bps must lie in [0, 5000), got {exit_fee}")
        emode = _strict_bool(self.is_emode_correlated, "is_emode_correlated")

        object.__setattr__(self, "position_id", pid)
        object.__setattr__(self, "protocol", proto)
        object.__setattr__(self, "collateral_asset", col_asset)
        object.__setattr__(self, "debt_asset", debt_asset)
        object.__setattr__(self, "collateral_qty", qty)
        object.__setattr__(self, "debt_usd", debt)
        object.__setattr__(self, "lltv", lltv)
        object.__setattr__(self, "dex_exit_liquidity_usd", exit_liq)
        object.__setattr__(self, "ts_ms", ts)
        object.__setattr__(self, "liquidation_bonus_bps", bonus)
        object.__setattr__(self, "close_factor", cf)
        object.__setattr__(self, "dex_exit_fee_bps", exit_fee)
        object.__setattr__(self, "is_emode_correlated", emode)


# ---------------------------------------------------------------------------
# Protocol math & zero-Solidity-edit path selectors
# ---------------------------------------------------------------------------


def morpho_liquidation_bonus_bps(lltv: object) -> Decimal:
    """Exact Morpho Blue LIF bonus in bps: (min(1.15, 1 / (0.3 * lltv + 0.7)) - 1) * 10000."""
    val = _strict_decimal(lltv, "lltv")
    if val <= _ZERO or val > _ONE:
        raise ScannerValidationError(f"lltv must lie in (0, 1], got {val}")
    with localcontext(_CTX):
        denom = MORPHO_LIQUIDATION_CURSOR * val + (_ONE - MORPHO_LIQUIDATION_CURSOR)
        lif = min(MORPHO_MAX_LIF, _ONE / denom)
        return (lif - _ONE) * _BPS


def select_arb_execution_path(
    profile: ChainProfile,
    buy_pool: DexPoolQuote,
    sell_pool: DexPoolQuote,
    *,
    flash_preference: str = "auto",
) -> dict[str, Any]:
    """Select the cheapest zero-Solidity-edit sealed v2 execution path for a 2-leg DEX arb.

    Priority (when ``flash_preference == "auto"``):
      1. Fail closed on ``PASSIVE_LIQ_WATCHDOG`` (Plasma 9745) or Permit2-only routers.
      2. If both legs are direct pools (``STEP_V3_POOL`` / ``STEP_ALGEBRA_POOL``) and
         ``PATH_D_V3_FLASH_ARB`` is supported: direct exact-output flash swap (0 bp).
      3. If at least one leg is ``STEP_ROUTER_CALL``:
         - Prefer ``PATH_A_MORPHO_FLASH_ARB`` (0 bp) when Morpho Blue is live (X Layer).
         - Else if the other leg is a direct V3/Algebra pool and ``PATH_D_V3_FLASH_ARB``
           is supported (e.g. Avalanche UniV3 <-> LFJ/Pharaoh DLMM): ``PATH_D_V3_FLASH_ARB`` (0 bp).
         - Else fall back to ``PATH_B_AAVE_FLASH_ARB`` (Aave V3 5 bp premium).
    """
    if profile.is_passive_liq_watchdog:
        return {
            "supported": False,
            "path": None,
            "flash_kind": None,
            "flash_fee_bps": None,
            "reason": "passive_liq_watchdog_arb_disabled",
        }
    if buy_pool.is_permit2_only or sell_pool.is_permit2_only:
        return {
            "supported": False,
            "path": None,
            "flash_kind": None,
            "flash_fee_bps": None,
            "reason": "permit2_router_unsupported_v2",
        }
    if (
        buy_pool.step_kind not in profile.supported_step_kinds
        or sell_pool.step_kind not in profile.supported_step_kinds
    ):
        return {
            "supported": False,
            "path": None,
            "flash_kind": None,
            "flash_fee_bps": None,
            "reason": "unsupported_step_kind_on_chain",
        }

    pref = flash_preference.strip().lower()
    if pref not in {"auto", "morpho", "aave", "v3_direct"}:
        raise ScannerValidationError(f"invalid flash_preference: {flash_preference!r}")

    both_direct = buy_pool.step_kind in DIRECT_POOL_STEP_KINDS and sell_pool.step_kind in DIRECT_POOL_STEP_KINDS
    any_direct = buy_pool.step_kind in DIRECT_POOL_STEP_KINDS or sell_pool.step_kind in DIRECT_POOL_STEP_KINDS

    if pref == "morpho":
        if PATH_A_MORPHO_FLASH_ARB in profile.supported_paths and profile.morpho_flash_fee_bps is not None:
            return {
                "supported": True,
                "path": PATH_A_MORPHO_FLASH_ARB,
                "flash_kind": FLASH_MORPHO,
                "flash_fee_bps": profile.morpho_flash_fee_bps,
                "reason": "morpho_0bp_flash_selected",
            }
        return {
            "supported": False,
            "path": None,
            "flash_kind": None,
            "flash_fee_bps": None,
            "reason": "morpho_flash_unavailable_on_chain",
        }

    if pref == "aave":
        if PATH_B_AAVE_FLASH_ARB in profile.supported_paths and profile.aave_flash_fee_bps is not None:
            return {
                "supported": True,
                "path": PATH_B_AAVE_FLASH_ARB,
                "flash_kind": FLASH_AAVE,
                "flash_fee_bps": profile.aave_flash_fee_bps,
                "reason": "aave_flash_selected",
            }
        return {
            "supported": False,
            "path": None,
            "flash_kind": None,
            "flash_fee_bps": None,
            "reason": "aave_flash_unavailable_on_chain",
        }

    if pref == "v3_direct":
        if any_direct and PATH_D_V3_FLASH_ARB in profile.supported_paths:
            return {
                "supported": True,
                "path": PATH_D_V3_FLASH_ARB,
                "flash_kind": None,
                "flash_fee_bps": _ZERO,
                "reason": "v3_algebra_direct_callback_0bp",
            }
        return {
            "supported": False,
            "path": None,
            "flash_kind": None,
            "flash_fee_bps": None,
            "reason": "v3_direct_flash_unavailable",
        }

    # Auto selection: minimize external flash premium while respecting step kinds
    if both_direct and PATH_D_V3_FLASH_ARB in profile.supported_paths:
        return {
            "supported": True,
            "path": PATH_D_V3_FLASH_ARB,
            "flash_kind": None,
            "flash_fee_bps": _ZERO,
            "reason": "v3_algebra_direct_callback_0bp",
        }
    if PATH_A_MORPHO_FLASH_ARB in profile.supported_paths and profile.morpho_flash_fee_bps == _ZERO:
        return {
            "supported": True,
            "path": PATH_A_MORPHO_FLASH_ARB,
            "flash_kind": FLASH_MORPHO,
            "flash_fee_bps": _ZERO,
            "reason": "morpho_0bp_flash_selected",
        }
    if any_direct and PATH_D_V3_FLASH_ARB in profile.supported_paths:
        return {
            "supported": True,
            "path": PATH_D_V3_FLASH_ARB,
            "flash_kind": None,
            "flash_fee_bps": _ZERO,
            "reason": "v3_direct_flash_plus_router_step",
        }
    if PATH_B_AAVE_FLASH_ARB in profile.supported_paths and profile.aave_flash_fee_bps is not None:
        return {
            "supported": True,
            "path": PATH_B_AAVE_FLASH_ARB,
            "flash_kind": FLASH_AAVE,
            "flash_fee_bps": profile.aave_flash_fee_bps,
            "reason": "aave_v3_flash_fallback_5bp",
        }
    return {
        "supported": False,
        "path": None,
        "flash_kind": None,
        "flash_fee_bps": None,
        "reason": "no_supported_arb_path",
    }


def select_liquidation_execution_path(
    profile: ChainProfile,
    protocol: str,
    *,
    debt_to_cover_usd: Decimal = _ZERO,
    morpho_flash_liquidity_usd: Decimal | None = None,
) -> dict[str, Any]:
    """Select the optimal zero-Solidity-edit sealed v2 liquidation path (Path C or Path E).

    - Morpho Blue positions always use ``PATH_E_MORPHO_LIQUIDATION`` (0 bp direct callback).
    - Aave V3 positions use ``PATH_C_AAVE_LIQUIDATION`` funded by ``FLASH_MORPHO`` (0 bp)
      whenever Morpho Blue is available on the chain with sufficient liquidity (e.g. X Layer),
      else ``FLASH_AAVE`` (e.g. 5 bp on Avalanche / Plasma).
    """
    proto = protocol.strip().lower()
    if proto not in VALID_LENDING_PROTOCOLS:
        raise ScannerValidationError(f"unsupported protocol: {protocol!r}")
    debt_req = _strict_nonneg_decimal(debt_to_cover_usd, "debt_to_cover_usd")
    morpho_liq = (
        None
        if morpho_flash_liquidity_usd is None
        else _strict_nonneg_decimal(morpho_flash_liquidity_usd, "morpho_flash_liquidity_usd")
    )

    if proto == PROTOCOL_MORPHO_BLUE:
        if PATH_E_MORPHO_LIQUIDATION in profile.supported_paths:
            return {
                "supported": True,
                "path": PATH_E_MORPHO_LIQUIDATION,
                "flash_kind": None,
                "flash_fee_bps": _ZERO,
                "reason": "morpho_direct_callback_0bp",
            }
        return {
            "supported": False,
            "path": None,
            "flash_kind": None,
            "flash_fee_bps": None,
            "reason": "morpho_blue_unavailable_on_chain",
        }

    # Aave V3 liquidation -> Path C
    if PATH_C_AAVE_LIQUIDATION not in profile.supported_paths:
        return {
            "supported": False,
            "path": None,
            "flash_kind": None,
            "flash_fee_bps": None,
            "reason": "aave_v3_unavailable_on_chain",
        }

    if profile.morpho_flash_fee_bps == _ZERO:
        available = profile.morpho_borrow_usd if morpho_liq is None else morpho_liq
        if available > _ZERO and debt_req <= available:
            return {
                "supported": True,
                "path": PATH_C_AAVE_LIQUIDATION,
                "flash_kind": FLASH_MORPHO,
                "flash_fee_bps": _ZERO,
                "reason": "aave_liq_funded_by_morpho_0bp",
            }

    if profile.aave_flash_fee_bps is not None:
        return {
            "supported": True,
            "path": PATH_C_AAVE_LIQUIDATION,
            "flash_kind": FLASH_AAVE,
            "flash_fee_bps": profile.aave_flash_fee_bps,
            "reason": "aave_liq_funded_by_aave_flash",
        }

    return {
        "supported": False,
        "path": None,
        "flash_kind": None,
        "flash_fee_bps": None,
        "reason": "no_flash_lender_available",
    }


# ---------------------------------------------------------------------------
# Component 1: Cross-DEX Arbitrage Evaluator
# ---------------------------------------------------------------------------


def evaluate_dex_arb_opportunity(
    profile: ChainProfile,
    buy_pool: DexPoolQuote,
    sell_pool: DexPoolQuote,
    *,
    now_ms: int,
    config: DropInScannerConfig | None = None,
    gas_usd_override: Decimal | None = None,
    flash_preference: str = "auto",
    arb_win_prob: Decimal | None = None,
) -> dict[str, Any]:
    """Evaluate exact closed-form optimal 2-leg atomic cross-DEX arb in 60-digit Decimal."""
    cfg = DropInScannerConfig() if config is None else config
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    if buy_pool.pair != sell_pool.pair:
        raise ScannerValidationError(f"pair mismatch: {buy_pool.pair!r} vs {sell_pool.pair!r}")

    arb_id = f"{profile.chain_slug}:{buy_pool.pair}:{buy_pool.pool_id}->{sell_pool.pool_id}"
    gas_usd = (
        profile.avg_tx_gas_usd
        if gas_usd_override is None
        else _strict_nonneg_decimal(gas_usd_override, "gas_usd_override")
    )
    win_p = profile.default_arb_win_prob if arb_win_prob is None else _strict_share(arb_win_prob, "arb_win_prob")

    def _reject_row(reason: str, path_info: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {
            "arb_id": arb_id,
            "chain_id": profile.chain_id,
            "pair": buy_pool.pair,
            "buy_pool_id": buy_pool.pool_id,
            "buy_dex": buy_pool.dex_name,
            "buy_step_kind": buy_pool.step_kind,
            "sell_pool_id": sell_pool.pool_id,
            "sell_dex": sell_pool.dex_name,
            "sell_step_kind": sell_pool.step_kind,
            "execution_path": None if path_info is None else path_info.get("path"),
            "flash_kind": None if path_info is None else path_info.get("flash_kind"),
            "flash_fee_bps": None if path_info is None else path_info.get("flash_fee_bps"),
            "gross_spread_bps": _ZERO,
            "total_fee_bps": _ZERO,
            "optimal_notional_usd": _ZERO,
            "gross_spread_usd": _ZERO,
            "dex_fees_usd": _ZERO,
            "flash_fee_usd": _ZERO,
            "slippage_usd": _ZERO,
            "slippage_bps": _ZERO,
            "gas_usd": gas_usd,
            "pga_tip_usd": _ZERO,
            "net_profit_usd": _ZERO,
            "win_prob": win_p,
            "expected_ev_usd": _ZERO,
            "viable": False,
            "skip_reason": reason,
        }

    # Hard watchdog gate first (Plasma 9745 rejects all DEX arb waste)
    path_info = select_arb_execution_path(profile, buy_pool, sell_pool, flash_preference=flash_preference)
    if not path_info["supported"]:
        return _reject_row(str(path_info["reason"]), path_info)

    # Strict freshness / clock-skew fail-closed gate
    for label, pool in (("buy", buy_pool), ("sell", sell_pool)):
        age = now - pool.ts_ms
        if age < 0:
            return _reject_row(f"{label}_pool_future_timestamp", path_info)
        if age > cfg.max_telemetry_age_ms:
            return _reject_row(f"{label}_pool_stale_quote", path_info)

    if sell_pool.mid_price <= buy_pool.mid_price:
        return _reject_row("no_positive_price_spread", path_info)

    with localcontext(_CTX):
        flash_fee_bps: Decimal = path_info["flash_fee_bps"]
        gross_spread_frac = (sell_pool.mid_price - buy_pool.mid_price) / buy_pool.mid_price
        gross_spread_bps = gross_spread_frac * _BPS
        dex_fee_bps_sum = buy_pool.fee_bps + sell_pool.fee_bps
        total_fee_bps = dex_fee_bps_sum + flash_fee_bps
        net_edge_frac = gross_spread_frac - (total_fee_bps / _BPS)

        if net_edge_frac <= _ZERO:
            row = _reject_row("spread_below_fees", path_info)
            row["gross_spread_bps"] = gross_spread_bps
            row["total_fee_bps"] = total_fee_bps
            return row

        # Quadratic depth impact: impact_frac(Q) = Q * k_imp
        k_imp = (_ONE / buy_pool.liquidity_usd + _ONE / sell_pool.liquidity_usd) / _TWO
        q_star = net_edge_frac / (_TWO * k_imp)
        min_pool_liq = min(buy_pool.liquidity_usd, sell_pool.liquidity_usd)
        q_cap = min(cfg.max_arb_notional_usd, min_pool_liq * cfg.max_arb_pool_utilization)
        notional = min(q_star, q_cap)

        gross_spread_usd = notional * gross_spread_frac
        dex_fees_usd = notional * (dex_fee_bps_sum / _BPS)
        flash_fee_usd = notional * (flash_fee_bps / _BPS)
        slippage_usd = k_imp * notional * notional
        slippage_bps = (k_imp * notional) * _BPS

        pre_tip_net = gross_spread_usd - dex_fees_usd - flash_fee_usd - slippage_usd - gas_usd
        pga_tip_usd = pre_tip_net * profile.default_pga_bid_share if pre_tip_net > _ZERO else _ZERO
        net_profit_usd = pre_tip_net - pga_tip_usd

        # Failed atomic revert burns ~60% of successful tx gas on public PGA chains
        revert_gas_usd = gas_usd * _D("0.60")
        expected_ev_usd = win_p * net_profit_usd - (_ONE - win_p) * revert_gas_usd

        skip_reason: str | None = None
        if net_profit_usd < cfg.min_arb_net_profit_usd:
            skip_reason = "net_profit_below_floor"
        elif expected_ev_usd <= _ZERO:
            skip_reason = "non_positive_expected_ev"

        return {
            "arb_id": arb_id,
            "chain_id": profile.chain_id,
            "pair": buy_pool.pair,
            "buy_pool_id": buy_pool.pool_id,
            "buy_dex": buy_pool.dex_name,
            "buy_step_kind": buy_pool.step_kind,
            "sell_pool_id": sell_pool.pool_id,
            "sell_dex": sell_pool.dex_name,
            "sell_step_kind": sell_pool.step_kind,
            "execution_path": path_info["path"],
            "flash_kind": path_info["flash_kind"],
            "flash_fee_bps": flash_fee_bps,
            "path_reason": path_info["reason"],
            "gross_spread_bps": gross_spread_bps,
            "total_fee_bps": total_fee_bps,
            "optimal_notional_usd": notional,
            "gross_spread_usd": gross_spread_usd,
            "dex_fees_usd": dex_fees_usd,
            "flash_fee_usd": flash_fee_usd,
            "slippage_usd": slippage_usd,
            "slippage_bps": slippage_bps,
            "gas_usd": gas_usd,
            "pga_tip_usd": pga_tip_usd,
            "net_profit_usd": net_profit_usd,
            "win_prob": win_p,
            "expected_ev_usd": expected_ev_usd,
            "viable": skip_reason is None,
            "skip_reason": skip_reason,
        }


# ---------------------------------------------------------------------------
# Component 2: Lending Liquidation Evaluator (with Shallow-DEX Capping)
# ---------------------------------------------------------------------------


def evaluate_liquidation_position(
    profile: ChainProfile,
    position: LendingPosition,
    collateral_price_usd: Decimal,
    *,
    now_ms: int,
    config: DropInScannerConfig | None = None,
    shock_pct: Decimal = _ZERO,
    svr_active: bool = False,
    morpho_flash_liquidity_usd: Decimal | None = None,
    gas_usd_override: Decimal | None = None,
) -> dict[str, Any]:
    """Evaluate a single lending position with exact cross-multiplied HF & shallow-DEX capping."""
    cfg = DropInScannerConfig() if config is None else config
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    px = _strict_positive_decimal(collateral_price_usd, "collateral_price_usd")
    shock = _strict_decimal(shock_pct, "shock_pct")
    if shock <= -_HUNDRED or shock >= _HUNDRED:
        raise ScannerValidationError(f"shock_pct must lie in (-100, 100), got {shock}")
    svr_flag = _strict_bool(svr_active, "svr_active")
    gas_usd = (
        profile.avg_tx_gas_usd
        if gas_usd_override is None
        else _strict_nonneg_decimal(gas_usd_override, "gas_usd_override")
    )

    age = now - position.ts_ms
    if age < 0:
        return _rejected_liq_row(profile, position, px, shock, gas_usd, "position_future_timestamp")
    if age > cfg.max_telemetry_age_ms:
        return _rejected_liq_row(profile, position, px, shock, gas_usd, "position_stale_telemetry")

    with localcontext(_CTX):
        shocked_px = px * (_ONE + shock / _HUNDRED)
        collateral_usd = position.collateral_qty * shocked_px
        # Strict exact cross-multiplication: HF < 1 iff collateral_usd * lltv < debt_usd
        hf_num = collateral_usd * position.lltv
        health_factor = hf_num / position.debt_usd
        liquidatable = hf_num < position.debt_usd
        liq_price_usd = position.debt_usd / (position.collateral_qty * position.lltv)

        # Aave V3 full close factor (100%) below HF threshold
        effective_cf = position.close_factor
        if position.protocol == PROTOCOL_AAVE_V3 and hf_num < cfg.full_close_hf_threshold * position.debt_usd:
            effective_cf = _ONE

        bonus_bps = position.liquidation_bonus_bps
        assert bonus_bps is not None
        bonus_frac = bonus_bps / _BPS
        one_plus_bonus = _ONE + bonus_frac

        raw_debt_to_cover = min(
            position.debt_usd * effective_cf,
            collateral_usd / one_plus_bonus,
            cfg.max_single_liq_repay_usd,
        )

        # Select sealed v2 execution path first to know exact flash fee (0 bp Morpho vs 5 bp Aave)
        path_info = select_liquidation_execution_path(
            profile,
            position.protocol,
            debt_to_cover_usd=raw_debt_to_cover,
            morpho_flash_liquidity_usd=morpho_flash_liquidity_usd,
        )
        if not path_info["supported"]:
            return _rejected_liq_row(profile, position, shocked_px, shock, gas_usd, str(path_info["reason"]))

        flash_fee_bps: Decimal = path_info["flash_fee_bps"]
        flash_fee_frac = flash_fee_bps / _BPS
        exit_fee_frac = position.dex_exit_fee_bps / _BPS

        # Shallow-DEX debt_to_cover slippage & depth capping
        unit_margin = bonus_frac - flash_fee_frac - one_plus_bonus * exit_fee_frac
        k_exit = (one_plus_bonus * one_plus_bonus) / (_TWO * position.dex_exit_liquidity_usd)

        d_depth_cap = (position.dex_exit_liquidity_usd * profile.shallow_dex_max_impact_fraction) / one_plus_bonus
        d_slip_cap = (
            _TWO * position.dex_exit_liquidity_usd * (cfg.max_liq_slippage_bps / _BPS)
        ) / one_plus_bonus
        d_opt_cap = (unit_margin / (_TWO * k_exit)) if unit_margin > _ZERO else _ZERO

        debt_to_cover = min(raw_debt_to_cover, d_depth_cap, d_slip_cap, d_opt_cap)
        capped_by_shallow_dex = debt_to_cover < raw_debt_to_cover
        debt_cap_reason: str | None = None
        if capped_by_shallow_dex:
            if debt_to_cover == d_opt_cap and d_opt_cap < min(d_depth_cap, d_slip_cap):
                debt_cap_reason = "optimal_impact_cap"
            elif debt_to_cover == d_depth_cap and d_depth_cap <= d_slip_cap:
                debt_cap_reason = "shallow_dex_depth_cap"
            else:
                debt_cap_reason = "slippage_bps_cap"

        seized_collateral_usd = debt_to_cover * one_plus_bonus
        gross_bonus_usd = debt_to_cover * bonus_frac
        flash_fee_usd = debt_to_cover * flash_fee_frac
        dex_exit_fee_usd = seized_collateral_usd * exit_fee_frac
        dex_slippage_usd = k_exit * debt_to_cover * debt_to_cover
        dex_slippage_bps = (
            (seized_collateral_usd / (_TWO * position.dex_exit_liquidity_usd)) * _BPS
            if debt_to_cover > _ZERO
            else _ZERO
        )

        # Fail closed on Chainlink SVR activation or explicit SVR override for Aave V3 oracle-triggered liqs
        svr_blocked = (svr_flag or cfg.svr_activation_override) and position.protocol == PROTOCOL_AAVE_V3
        oev_leakage_share = (
            profile.svr_capture_share_if_active
            if svr_blocked
            else (_ZERO if profile.is_enshrined_zero_oev else profile.oev_leakage_share)
        )

        pre_tip_net = gross_bonus_usd - flash_fee_usd - dex_exit_fee_usd - dex_slippage_usd - gas_usd
        pga_tip_usd = pre_tip_net * profile.default_pga_bid_share if pre_tip_net > _ZERO else _ZERO
        net_profit_usd = pre_tip_net - pga_tip_usd
        revert_gas_usd = gas_usd * _D("0.60")
        raw_expected_ev = (
            profile.default_liq_win_prob * net_profit_usd
            - (_ONE - profile.default_liq_win_prob) * revert_gas_usd
        )

        svr_captured_oev_usd = _ZERO
        if svr_blocked:
            svr_captured_oev_usd = max(_ZERO, raw_expected_ev) * oev_leakage_share
            expected_ev_usd = _ZERO
            skip_reason: str | None = "svr_active_aave_v3_fail_closed"
        elif not liquidatable:
            expected_ev_usd = _ZERO
            skip_reason = "not_liquidatable_hf_gte_1"
        elif debt_to_cover <= _ZERO:
            expected_ev_usd = _ZERO
            skip_reason = "zero_profitable_debt_after_dex_cap"
        elif net_profit_usd < cfg.min_liq_net_profit_usd:
            expected_ev_usd = _ZERO
            skip_reason = "net_profit_below_floor"
        elif raw_expected_ev <= _ZERO:
            expected_ev_usd = _ZERO
            skip_reason = "non_positive_expected_ev"
        else:
            expected_ev_usd = raw_expected_ev * (_ONE - oev_leakage_share)
            skip_reason = None

        return {
            "position_id": position.position_id,
            "chain_id": profile.chain_id,
            "protocol": position.protocol,
            "collateral_asset": position.collateral_asset,
            "debt_asset": position.debt_asset,
            "is_emode_correlated": position.is_emode_correlated,
            "shock_pct": shock,
            "collateral_price_usd": shocked_px,
            "collateral_usd": collateral_usd,
            "debt_usd": position.debt_usd,
            "lltv": position.lltv,
            "health_factor": health_factor,
            "liq_price_usd": liq_price_usd,
            "liquidatable": liquidatable,
            "effective_close_factor": effective_cf,
            "execution_path": path_info["path"],
            "flash_kind": path_info["flash_kind"],
            "flash_fee_bps": flash_fee_bps,
            "path_reason": path_info["reason"],
            "liquidation_bonus_bps": bonus_bps,
            "uncapped_debt_to_cover_usd": raw_debt_to_cover,
            "debt_to_cover_usd": debt_to_cover,
            "capped_by_shallow_dex": capped_by_shallow_dex,
            "debt_cap_reason": debt_cap_reason,
            "dex_exit_liquidity_usd": position.dex_exit_liquidity_usd,
            "seized_collateral_usd": seized_collateral_usd,
            "gross_bonus_usd": gross_bonus_usd,
            "flash_fee_usd": flash_fee_usd,
            "dex_exit_fee_usd": dex_exit_fee_usd,
            "dex_slippage_usd": dex_slippage_usd,
            "dex_slippage_bps": dex_slippage_bps,
            "gas_usd": gas_usd,
            "pga_tip_usd": pga_tip_usd,
            "net_profit_usd": net_profit_usd,
            "oev_leakage_share": oev_leakage_share,
            "svr_blocked": svr_blocked,
            "svr_captured_oev_usd": svr_captured_oev_usd,
            "expected_ev_usd": expected_ev_usd,
            "viable": skip_reason is None,
            "skip_reason": skip_reason,
        }


def _rejected_liq_row(
    profile: ChainProfile,
    position: LendingPosition,
    px: Decimal,
    shock: Decimal,
    gas_usd: Decimal,
    reason: str,
) -> dict[str, Any]:
    return {
        "position_id": position.position_id,
        "chain_id": profile.chain_id,
        "protocol": position.protocol,
        "collateral_asset": position.collateral_asset,
        "debt_asset": position.debt_asset,
        "is_emode_correlated": position.is_emode_correlated,
        "shock_pct": shock,
        "collateral_price_usd": px,
        "collateral_usd": _ZERO,
        "debt_usd": position.debt_usd,
        "lltv": position.lltv,
        "health_factor": None,
        "liq_price_usd": None,
        "liquidatable": False,
        "effective_close_factor": position.close_factor,
        "execution_path": None,
        "flash_kind": None,
        "flash_fee_bps": None,
        "path_reason": reason,
        "liquidation_bonus_bps": position.liquidation_bonus_bps,
        "uncapped_debt_to_cover_usd": _ZERO,
        "debt_to_cover_usd": _ZERO,
        "capped_by_shallow_dex": False,
        "debt_cap_reason": None,
        "dex_exit_liquidity_usd": position.dex_exit_liquidity_usd,
        "seized_collateral_usd": _ZERO,
        "gross_bonus_usd": _ZERO,
        "flash_fee_usd": _ZERO,
        "dex_exit_fee_usd": _ZERO,
        "dex_slippage_usd": _ZERO,
        "dex_slippage_bps": _ZERO,
        "gas_usd": gas_usd,
        "pga_tip_usd": _ZERO,
        "net_profit_usd": _ZERO,
        "oev_leakage_share": profile.oev_leakage_share,
        "svr_blocked": False,
        "svr_captured_oev_usd": _ZERO,
        "expected_ev_usd": _ZERO,
        "viable": False,
        "skip_reason": reason,
    }


# ---------------------------------------------------------------------------
# Component 3: Stress-Cliff Projections (-5%..-25%)
# ---------------------------------------------------------------------------


def project_stress_cliffs(
    profile: ChainProfile,
    positions: Sequence[LendingPosition],
    prices_usd: Mapping[str, Decimal],
    *,
    now_ms: int,
    config: DropInScannerConfig | None = None,
    svr_active: bool = False,
    morpho_flash_liquidity_usd: Decimal | None = None,
    gas_usd_override: Decimal | None = None,
) -> list[dict[str, Any]]:
    """Project liquidation counts, debt-at-risk, shallow-DEX caps, and net EV across -5%..-25% shocks."""
    cfg = DropInScannerConfig() if config is None else config
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)

    # Track baseline (0% shock) liquidatable set so newly_liquidatable_count is exact at -5%
    previously_liquidatable: set[str] = set()
    for pos in positions:
        px = prices_usd.get(pos.collateral_asset)
        if px is None:
            continue
        base_eval = evaluate_liquidation_position(
            profile,
            pos,
            px,
            now_ms=now,
            config=cfg,
            shock_pct=_ZERO,
            svr_active=svr_active,
            morpho_flash_liquidity_usd=morpho_flash_liquidity_usd,
            gas_usd_override=gas_usd_override,
        )
        if base_eval["liquidatable"]:
            previously_liquidatable.add(pos.position_id)

    ladder: list[dict[str, Any]] = []
    for shock in cfg.stress_shocks_pct:
        cum_count = 0
        new_count = 0
        shallow_capped_count = 0
        debt_at_risk = _ZERO
        uncapped_debt = _ZERO
        capped_debt = _ZERO
        gross_bonus = _ZERO
        net_ev = _ZERO
        svr_blocked_ev = _ZERO
        current_set: set[str] = set()

        for pos in positions:
            px = prices_usd.get(pos.collateral_asset)
            if px is None:
                continue
            ev = evaluate_liquidation_position(
                profile,
                pos,
                px,
                now_ms=now,
                config=cfg,
                shock_pct=shock,
                svr_active=svr_active,
                morpho_flash_liquidity_usd=morpho_flash_liquidity_usd,
                gas_usd_override=gas_usd_override,
            )
            if not ev["liquidatable"]:
                continue
            current_set.add(pos.position_id)
            with localcontext(_CTX):
                cum_count += 1
                if pos.position_id not in previously_liquidatable:
                    new_count += 1
                if ev["capped_by_shallow_dex"]:
                    shallow_capped_count += 1
                debt_at_risk += pos.debt_usd
                uncapped_debt += ev["uncapped_debt_to_cover_usd"]
                capped_debt += ev["debt_to_cover_usd"]
                gross_bonus += ev["gross_bonus_usd"]
                if ev["viable"]:
                    net_ev += ev["expected_ev_usd"]
                svr_blocked_ev += ev["svr_captured_oev_usd"]

        ladder.append({
            "shock_pct": shock,
            "cumulative_liquidatable_count": cum_count,
            "newly_liquidatable_count": new_count,
            "shallow_dex_capped_count": shallow_capped_count,
            "debt_at_risk_usd": debt_at_risk,
            "uncapped_debt_to_cover_usd": uncapped_debt,
            "capped_debt_to_cover_usd": capped_debt,
            "gross_bonus_usd": gross_bonus,
            "projected_net_ev_usd": net_ev,
            "svr_blocked_ev_usd": svr_blocked_ev,
        })
        previously_liquidatable |= current_set

    return ladder


# ---------------------------------------------------------------------------
# Component 4: Dynamic SVR-Flip Rotation Guard
# ---------------------------------------------------------------------------


def check_svr_rotation(
    *,
    chain_id: int | str = CHAIN_AVALANCHE,
    svr_active: bool,
    baseline_aave_liq_daily_ev_usd: object,
    baseline_dex_arb_daily_ev_usd: object,
    svr_capture_share: object | None = None,
    pga_arb_reallocation_uplift_share: object = _D("0.20"),
    monthly_infra_usd: object | None = None,
) -> dict[str, Any]:
    """Model Chainlink SVR activation on Aave V3 and automatically rotate emphasis to PGA cross-DEX arb.

    When ``svr_active=True`` on Avalanche (43114) or any Aave V3 venue:
      - Fails closed on public v2 Aave V3 oracle-triggered liquidations (sets weight = 0,
        executable Aave V3 liq EV = 0, and flags ``v3_svr_solver_required = True``).
      - Reallocates RPC/polling capacity toward pure public PGA cross-DEX arbitrage
        (UniV3, Pharaoh V3/DLMM, LFJ) with explicit ``pga_arb_reallocation_uplift_share``.
      - Computes exact 60-digit ``ev_delta_usd``, ``ev_delta_pct``, ``svr_captured_oev_usd``,
        and 14-day self-funding keep/pause status.
    """
    profile = resolve_chain_profile(chain_id)
    active = _strict_bool(svr_active, "svr_active")
    base_liq = _strict_nonneg_decimal(baseline_aave_liq_daily_ev_usd, "baseline_aave_liq_daily_ev_usd")
    base_arb = _strict_nonneg_decimal(baseline_dex_arb_daily_ev_usd, "baseline_dex_arb_daily_ev_usd")
    capture = (
        profile.svr_capture_share_if_active
        if svr_capture_share is None
        else _strict_share(svr_capture_share, "svr_capture_share")
    )
    uplift = _strict_share(pga_arb_reallocation_uplift_share, "pga_arb_reallocation_uplift_share")
    infra = (
        profile.monthly_infra_mid_usd
        if monthly_infra_usd is None
        else _strict_positive_decimal(monthly_infra_usd, "monthly_infra_usd")
    )

    with localcontext(_CTX):
        base_total = base_liq + base_arb
        base_liq_weight = (base_liq / base_total) if base_total > _ZERO else _ZERO
        base_arb_weight = (base_arb / base_total) if base_total > _ZERO else _ZERO

        warnings: list[str] = []
        if profile.is_enshrined_zero_oev and active:
            warnings.append("flare_uses_enshrined_ftsov2_not_chainlink_svr")

        if not active:
            mode = profile.operating_mode
            aave_enabled = profile.has_aave_v3
            arb_enabled = not profile.is_passive_liq_watchdog
            post_liq = base_liq
            post_arb = base_arb if arb_enabled else _ZERO
            post_total = post_liq + post_arb
            ev_delta_usd = post_total - base_total
            ev_delta_pct = (ev_delta_usd / base_total * _HUNDRED) if base_total > _ZERO else _ZERO
            svr_captured = _ZERO
            residual_liq = base_liq
            rec_liq_w = base_liq_weight
            rec_arb_w = base_arb_weight if arb_enabled else _ZERO
            if profile.is_passive_liq_watchdog:
                rec_focus = "PASSIVE_AAVE_V3_STRESS_WATCHDOG_ONLY"
            elif profile.is_enshrined_zero_oev:
                rec_focus = "ENSHRINED_FTSOV2_ZERO_OEV_MORPHO_AND_DIRECT_V3_ARB"
            else:
                rec_focus = "BALANCED_AAVE_V3_LIQ_AND_PGA_ARB"
            v3_needed = False
        else:
            # SVR flipped ON -> fail closed on Aave V3 oracle-triggered liqs, rotate to pure PGA DEX arb
            aave_enabled = False
            arb_enabled = not profile.is_passive_liq_watchdog
            mode = MODE_PASSIVE_LIQ_WATCHDOG if profile.is_passive_liq_watchdog else MODE_PGA_ARB_ROTATED
            svr_captured = base_liq * capture
            residual_liq = base_liq * (_ONE - capture)
            post_liq = _ZERO
            post_arb = (base_arb * (_ONE + uplift)) if arb_enabled else _ZERO
            post_total = post_liq + post_arb
            ev_delta_usd = post_total - base_total
            ev_delta_pct = (ev_delta_usd / base_total * _HUNDRED) if base_total > _ZERO else _ZERO
            rec_liq_w = _ZERO
            rec_arb_w = _ONE if arb_enabled else _ZERO
            rec_focus = (
                "PAUSE_WATCHDOG_UNTIL_V3_SVR_SOLVER"
                if profile.is_passive_liq_watchdog
                else "ROTATE_TO_PURE_PUBLIC_PGA_CROSS_DEX_ARB"
            )
            v3_needed = profile.has_aave_v3
            if profile.has_aave_v3:
                warnings.append("chainlink_svr_active_aave_v3_public_liqs_disabled")

        # 14-day self-funding keep/pause discipline: 14 * post_daily_ev >= 2 * monthly_infra
        rolling_14d_ev = post_total * _D("14")
        keep_threshold_14d = infra * _TWO
        if profile.is_passive_liq_watchdog:
            infra_roi_status = "EXEMPT_CRASH_CONVEXITY_OPTION"
        elif rolling_14d_ev >= keep_threshold_14d:
            infra_roi_status = "KEEP_PGA_ARB_ONLY" if active else "KEEP_ACTIVE"
        else:
            infra_roi_status = "REVIEW_PAUSE_14D_RULE"

        return {
            "chain_id": profile.chain_id,
            "chain_slug": profile.chain_slug,
            "oracle_architecture": profile.oracle_architecture,
            "ftso_v2_zero_oev_verified": profile.is_enshrined_zero_oev,
            "svr_watch_enabled": profile.svr_watch_enabled,
            "svr_active": active,
            "rotation_triggered": active,
            "operating_mode": mode,
            "aave_liq_enabled": aave_enabled,
            "dex_arb_enabled": arb_enabled,
            "svr_capture_share": capture,
            "pga_arb_reallocation_uplift_share": uplift,
            "baseline_aave_liq_daily_ev_usd": base_liq,
            "baseline_dex_arb_daily_ev_usd": base_arb,
            "baseline_total_daily_ev_usd": base_total,
            "baseline_aave_liq_weight": base_liq_weight,
            "baseline_dex_arb_weight": base_arb_weight,
            "post_svr_aave_liq_daily_ev_usd": post_liq,
            "theoretical_residual_aave_liq_ev_usd": residual_liq,
            "svr_captured_aave_ev_usd": svr_captured,
            "post_svr_dex_arb_daily_ev_usd": post_arb,
            "post_svr_total_daily_ev_usd": post_total,
            "ev_delta_usd": ev_delta_usd,
            "ev_delta_pct": ev_delta_pct,
            "recommended_aave_liq_weight": rec_liq_w,
            "recommended_dex_arb_weight": rec_arb_w,
            "recommended_focus": rec_focus,
            "v3_svr_solver_required": v3_needed,
            "monthly_infra_usd": infra,
            "rolling_14d_projected_ev_usd": rolling_14d_ev,
            "infra_keep_threshold_14d_usd": keep_threshold_14d,
            "infra_roi_status": infra_roi_status,
            "warnings": warnings,
        }


# ---------------------------------------------------------------------------
# Component 5: Multi-Chain Aggregator & Tamper-Evident Verifier
# ---------------------------------------------------------------------------


def _coerce_pool(raw: object) -> DexPoolQuote:
    if isinstance(raw, DexPoolQuote):
        return raw
    if not isinstance(raw, Mapping):
        raise ScannerValidationError("pool quote must be DexPoolQuote or Mapping")
    _check_forbidden_keys(raw)
    return DexPoolQuote(
        pool_id=raw["pool_id"],
        dex_name=raw["dex_name"],
        pair=raw["pair"],
        base_asset=raw["base_asset"],
        quote_asset=raw["quote_asset"],
        mid_price=raw["mid_price"],
        fee_bps=raw["fee_bps"],
        liquidity_usd=raw["liquidity_usd"],
        step_kind=raw["step_kind"],
        ts_ms=raw["ts_ms"],
        is_permit2_only=raw.get("is_permit2_only", False),
    )


def _coerce_position(raw: object) -> LendingPosition:
    if isinstance(raw, LendingPosition):
        return raw
    if not isinstance(raw, Mapping):
        raise ScannerValidationError("lending position must be LendingPosition or Mapping")
    _check_forbidden_keys(raw)
    return LendingPosition(
        position_id=raw["position_id"],
        protocol=raw["protocol"],
        collateral_asset=raw["collateral_asset"],
        debt_asset=raw["debt_asset"],
        collateral_qty=raw["collateral_qty"],
        debt_usd=raw["debt_usd"],
        lltv=raw["lltv"],
        dex_exit_liquidity_usd=raw["dex_exit_liquidity_usd"],
        ts_ms=raw["ts_ms"],
        liquidation_bonus_bps=raw.get("liquidation_bonus_bps"),
        close_factor=raw.get("close_factor", _D("0.50")),
        dex_exit_fee_bps=raw.get("dex_exit_fee_bps", _D("30")),
        is_emode_correlated=raw.get("is_emode_correlated", False),
    )


def _normalize_snapshots_input(
    chain_snapshots: Mapping[int | str, Mapping[str, Any]] | Sequence[Mapping[str, Any]],
) -> list[tuple[ChainProfile, Mapping[str, Any]]]:
    _check_forbidden_keys(chain_snapshots)
    resolved: dict[int, tuple[ChainProfile, Mapping[str, Any]]] = {}

    if isinstance(chain_snapshots, Mapping):
        for key, snap in chain_snapshots.items():
            if not isinstance(snap, Mapping):
                raise ScannerValidationError(f"chain snapshot for {key!r} must be a Mapping")
            profile = resolve_chain_profile(key)
            if "chain_id" in snap:
                inner_profile = resolve_chain_profile(snap["chain_id"])
                if inner_profile.chain_id != profile.chain_id:
                    raise ScannerValidationError(
                        f"chain_id mismatch: key={profile.chain_id} vs payload={inner_profile.chain_id}"
                    )
            if profile.chain_id in resolved:
                raise ScannerValidationError(f"duplicate chain snapshot for chain_id {profile.chain_id}")
            resolved[profile.chain_id] = (profile, snap)
    elif isinstance(chain_snapshots, Sequence) and not isinstance(chain_snapshots, (str, bytes)):
        for idx, snap in enumerate(chain_snapshots):
            if not isinstance(snap, Mapping):
                raise ScannerValidationError(f"chain_snapshots[{idx}] must be a Mapping")
            raw_cid = snap.get("chain_id", snap.get("chain"))
            if raw_cid is None:
                raise ScannerValidationError(f"chain_snapshots[{idx}] missing chain_id/chain")
            profile = resolve_chain_profile(raw_cid)
            if profile.chain_id in resolved:
                raise ScannerValidationError(f"duplicate chain snapshot for chain_id {profile.chain_id}")
            resolved[profile.chain_id] = (profile, snap)
    else:
        raise ScannerValidationError("chain_snapshots must be a Mapping or Sequence of Mappings")

    if not resolved:
        raise ScannerValidationError("chain_snapshots must contain at least one chain")

    # Deterministic canonical chain order: SUPPORTED_CHAIN_IDS order
    order_index = {cid: i for i, cid in enumerate(SUPPORTED_CHAIN_IDS)}
    return [resolved[cid] for cid in sorted(resolved, key=lambda c: order_index[c])]


def _scan_single_chain(
    profile: ChainProfile,
    snap: Mapping[str, Any],
    *,
    now_ms: int,
    cfg: DropInScannerConfig,
) -> dict[str, Any]:
    fail_closed_reasons: list[str] = []

    # 1. Bytecode seal verification (fail closed if tampered)
    given_bytecode = snap.get("bytecode_sha256", SEALED_BYTECODE_SHA256)
    bytecode_ok = (
        isinstance(given_bytecode, str)
        and bool(_SHA256_RE.match(given_bytecode))
        and hmac.compare_digest(given_bytecode.lower(), cfg.expected_bytecode_sha256)
    )
    if not bytecode_ok:
        fail_closed_reasons.append("bytecode_seal_mismatch")

    # 2. Snapshot timestamp check (optional explicit snapshot_ts_ms)
    if "snapshot_ts_ms" in snap and snap["snapshot_ts_ms"] is not None:
        try:
            snap_ts = _strict_int(snap["snapshot_ts_ms"], "snapshot_ts_ms", 0, _MAX_EPOCH_MS)
            snap_age = now_ms - snap_ts
            if snap_age < 0:
                fail_closed_reasons.append("snapshot_future_timestamp")
            elif snap_age > cfg.max_telemetry_age_ms:
                fail_closed_reasons.append("snapshot_stale")
        except ScannerValidationError:
            fail_closed_reasons.append("malformed_snapshot_timestamp")

    # 3. Gas override validation
    gas_usd_override: Decimal | None = None
    if "gas_usd" in snap and snap["gas_usd"] is not None:
        try:
            gas_usd_override = _strict_nonneg_decimal(snap["gas_usd"], "gas_usd")
        except ScannerValidationError:
            fail_closed_reasons.append("invalid_gas_usd")

    # 4. SVR flag & override validation
    raw_svr = snap.get("svr_active", profile.svr_active_default)
    try:
        svr_active_flag = _strict_bool(raw_svr, "svr_active")
    except ScannerValidationError:
        svr_active_flag = True  # Fail closed on malformed SVR flag!
        fail_closed_reasons.append("malformed_svr_flag_fail_closed")
    effective_svr_active = svr_active_flag or cfg.svr_activation_override

    # 5. Morpho flash liquidity (optional override for X Layer / Flare)
    morpho_flash_liq: Decimal | None = None
    if "morpho_flash_liquidity_usd" in snap and snap["morpho_flash_liquidity_usd"] is not None:
        try:
            morpho_flash_liq = _strict_nonneg_decimal(snap["morpho_flash_liquidity_usd"], "morpho_flash_liquidity_usd")
        except ScannerValidationError:
            fail_closed_reasons.append("invalid_morpho_flash_liquidity")

    # 6. Validate oracle prices map (fail closed per invalid asset)
    raw_prices = snap.get("prices_usd") or {}
    if not isinstance(raw_prices, Mapping):
        fail_closed_reasons.append("malformed_prices_map")
        raw_prices = {}
    valid_prices: dict[str, Decimal] = {}
    rejected_prices: list[dict[str, Any]] = []
    for asset_key, raw_px in sorted(raw_prices.items(), key=lambda kv: str(kv[0])):
        try:
            asset = _strict_identifier(asset_key, "asset")
            px = _strict_positive_decimal(raw_px, f"prices_usd[{asset}]")
            valid_prices[asset] = px
        except ScannerValidationError as exc:
            rejected_prices.append({"asset": str(asset_key), "reason": str(exc)})

    # 7. Parse & evaluate DEX pools (strict fail-closed per invalid pool)
    raw_pools = snap.get("dex_pools") or []
    if not isinstance(raw_pools, Sequence) or isinstance(raw_pools, (str, bytes)):
        fail_closed_reasons.append("malformed_dex_pools")
        raw_pools = []

    parsed_pools: list[DexPoolQuote] = []
    rejected_pools: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_pools):
        try:
            parsed_pools.append(_coerce_pool(item))
        except ThreePlaneIsolationError:
            raise
        except (ScannerValidationError, KeyError, TypeError) as exc:
            pid = item.get("pool_id", f"idx_{idx}") if isinstance(item, Mapping) else f"idx_{idx}"
            rejected_pools.append({"pool_id": str(pid), "reason": str(exc)})

    # Group pools deterministically by pair & evaluate all ordered (buy, sell) pairs
    pools_by_pair: dict[str, list[DexPoolQuote]] = {}
    for pool in parsed_pools:
        pools_by_pair.setdefault(pool.pair, []).append(pool)

    ranked_arbs: list[dict[str, Any]] = []
    rejected_arbs: list[dict[str, Any]] = []
    plasma_arb_waste_skipped = 0

    if not fail_closed_reasons:
        for pair in sorted(pools_by_pair):
            group = sorted(pools_by_pair[pair], key=lambda p: p.pool_id)
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    p1, p2 = group[i], group[j]
                    # Orient low -> high price (tie breaks by pool_id)
                    if p1.mid_price <= p2.mid_price:
                        buy_p, sell_p = p1, p2
                    else:
                        buy_p, sell_p = p2, p1
                    res = evaluate_dex_arb_opportunity(
                        profile,
                        buy_p,
                        sell_p,
                        now_ms=now_ms,
                        config=cfg,
                        gas_usd_override=gas_usd_override,
                    )
                    if res["viable"]:
                        ranked_arbs.append(res)
                    else:
                        if res["skip_reason"] == "passive_liq_watchdog_arb_disabled":
                            plasma_arb_waste_skipped += 1
                        rejected_arbs.append(res)
    else:
        for pair in sorted(pools_by_pair):
            group = sorted(pools_by_pair[pair], key=lambda p: p.pool_id)
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    p1, p2 = group[i], group[j]
                    rejected_arbs.append({
                        "arb_id": f"{profile.chain_slug}:{pair}:{p1.pool_id}->{p2.pool_id}",
                        "chain_id": profile.chain_id,
                        "pair": pair,
                        "viable": False,
                        "expected_ev_usd": _ZERO,
                        "skip_reason": f"chain_fail_closed:{fail_closed_reasons[0]}",
                    })

    ranked_arbs.sort(key=lambda r: (-r["expected_ev_usd"], r["arb_id"]))
    rejected_arbs.sort(key=lambda r: (r["arb_id"], str(r.get("skip_reason"))))

    # 8. Parse & evaluate Lending Positions
    raw_positions = snap.get("lending_positions") or []
    if not isinstance(raw_positions, Sequence) or isinstance(raw_positions, (str, bytes)):
        fail_closed_reasons.append("malformed_lending_positions")
        raw_positions = []

    parsed_positions: list[LendingPosition] = []
    rejected_positions: list[dict[str, Any]] = []
    seen_pos_ids: set[str] = set()
    for idx, item in enumerate(raw_positions):
        try:
            pos = _coerce_position(item)
        except ThreePlaneIsolationError:
            raise
        except (ScannerValidationError, KeyError, TypeError) as exc:
            pid = item.get("position_id", f"idx_{idx}") if isinstance(item, Mapping) else f"idx_{idx}"
            rejected_positions.append({"position_id": str(pid), "reason": str(exc)})
            continue
        if pos.position_id in seen_pos_ids:
            rejected_positions.append({"position_id": pos.position_id, "reason": "duplicate_position_id"})
            continue
        seen_pos_ids.add(pos.position_id)
        parsed_positions.append(pos)

    parsed_positions.sort(key=lambda p: p.position_id)

    ranked_liqs: list[dict[str, Any]] = []
    baseline_aave_liq_snapshot_ev = _ZERO
    non_aave_liq_snapshot_ev = _ZERO
    priced_positions: list[LendingPosition] = []

    for pos in parsed_positions:
        px = valid_prices.get(pos.collateral_asset)
        if px is None:
            rejected_positions.append({
                "position_id": pos.position_id,
                "reason": "missing_or_invalid_collateral_price",
            })
            continue
        priced_positions.append(pos)
        if fail_closed_reasons:
            ranked_liqs.append(
                _rejected_liq_row(
                    profile,
                    pos,
                    px,
                    _ZERO,
                    gas_usd_override or profile.avg_tx_gas_usd,
                    f"chain_fail_closed:{fail_closed_reasons[0]}",
                )
            )
            continue

        # Compute baseline (pre-SVR) EV for Aave V3 positions so SVR rotation delta is exact
        if pos.protocol == PROTOCOL_AAVE_V3:
            base_ev = evaluate_liquidation_position(
                profile,
                pos,
                px,
                now_ms=now_ms,
                config=DropInScannerConfig(
                    max_telemetry_age_ms=cfg.max_telemetry_age_ms,
                    min_arb_net_profit_usd=cfg.min_arb_net_profit_usd,
                    min_liq_net_profit_usd=cfg.min_liq_net_profit_usd,
                    max_arb_notional_usd=cfg.max_arb_notional_usd,
                    max_single_liq_repay_usd=cfg.max_single_liq_repay_usd,
                    max_arb_pool_utilization=cfg.max_arb_pool_utilization,
                    max_liq_slippage_bps=cfg.max_liq_slippage_bps,
                    full_close_hf_threshold=cfg.full_close_hf_threshold,
                    arb_daily_opportunity_multiplier=cfg.arb_daily_opportunity_multiplier,
                    liq_daily_opportunity_multiplier=cfg.liq_daily_opportunity_multiplier,
                    pga_arb_reallocation_uplift_share=cfg.pga_arb_reallocation_uplift_share,
                    stress_shocks_pct=cfg.stress_shocks_pct,
                    svr_activation_override=False,
                    expected_bytecode_sha256=cfg.expected_bytecode_sha256,
                ),
                shock_pct=_ZERO,
                svr_active=False,
                morpho_flash_liquidity_usd=morpho_flash_liq,
                gas_usd_override=gas_usd_override,
            )
            if base_ev["viable"]:
                with localcontext(_CTX):
                    baseline_aave_liq_snapshot_ev += base_ev["expected_ev_usd"]

        ev = evaluate_liquidation_position(
            profile,
            pos,
            px,
            now_ms=now_ms,
            config=cfg,
            shock_pct=_ZERO,
            svr_active=effective_svr_active,
            morpho_flash_liquidity_usd=morpho_flash_liq,
            gas_usd_override=gas_usd_override,
        )
        if ev["viable"] and pos.protocol != PROTOCOL_AAVE_V3:
            with localcontext(_CTX):
                non_aave_liq_snapshot_ev += ev["expected_ev_usd"]
        ranked_liqs.append(ev)

    ranked_liqs.sort(key=lambda r: (-r["expected_ev_usd"], r["position_id"]))
    rejected_positions.sort(key=lambda r: (r["position_id"], r["reason"]))

    # 9. Stress-cliff ladder (-5%..-25%)
    stress_cliffs = (
        project_stress_cliffs(
            profile,
            priced_positions,
            valid_prices,
            now_ms=now_ms,
            config=cfg,
            svr_active=effective_svr_active,
            morpho_flash_liquidity_usd=morpho_flash_liq,
            gas_usd_override=gas_usd_override,
        )
        if not fail_closed_reasons
        else []
    )

    # 10. Daily EV roll-up & Dynamic SVR-Flip Rotation Guard
    with localcontext(_CTX):
        snapshot_arb_ev = sum((r["expected_ev_usd"] for r in ranked_arbs), _ZERO)
        snapshot_liq_ev = sum((r["expected_ev_usd"] for r in ranked_liqs if r["viable"]), _ZERO)
        baseline_daily_arb_ev = snapshot_arb_ev * cfg.arb_daily_opportunity_multiplier
        baseline_daily_aave_liq_ev = baseline_aave_liq_snapshot_ev * cfg.liq_daily_opportunity_multiplier
        non_aave_daily_liq_ev = non_aave_liq_snapshot_ev * cfg.liq_daily_opportunity_multiplier

        svr_rotation = check_svr_rotation(
            chain_id=profile.chain_id,
            svr_active=effective_svr_active if profile.has_aave_v3 else False,
            baseline_aave_liq_daily_ev_usd=baseline_daily_aave_liq_ev,
            baseline_dex_arb_daily_ev_usd=baseline_daily_arb_ev,
            pga_arb_reallocation_uplift_share=cfg.pga_arb_reallocation_uplift_share,
        )

        effective_daily_arb_ev = svr_rotation["post_svr_dex_arb_daily_ev_usd"]
        effective_daily_liq_ev = svr_rotation["post_svr_aave_liq_daily_ev_usd"] + non_aave_daily_liq_ev
        combined_daily_ev = _ZERO if fail_closed_reasons else (effective_daily_arb_ev + effective_daily_liq_ev)

        cliff_20 = next((c for c in stress_cliffs if c["shock_pct"] == _D("-20")), None)
        cliff_20_bonus = cliff_20["gross_bonus_usd"] if cliff_20 is not None else _ZERO
        cliff_20_net_ev = cliff_20["projected_net_ev_usd"] if cliff_20 is not None else _ZERO

    if fail_closed_reasons:
        status = "FAIL_CLOSED"
    elif profile.is_passive_liq_watchdog:
        status = "PASSIVE_WATCHDOG"
    elif svr_rotation["rotation_triggered"]:
        status = "SVR_ROTATED"
    elif rejected_prices or rejected_pools or rejected_positions:
        status = "DEGRADED"
    else:
        status = "OK"

    return {
        "chain_id": profile.chain_id,
        "chain_slug": profile.chain_slug,
        "display_name": profile.display_name,
        "status": status,
        "operating_mode": svr_rotation["operating_mode"],
        "oracle_architecture": profile.oracle_architecture,
        "oev_leakage_share": (
            profile.svr_capture_share_if_active
            if (effective_svr_active and profile.has_aave_v3)
            else profile.oev_leakage_share
        ),
        "ftso_v2_zero_oev_verified": profile.is_enshrined_zero_oev,
        "zero_solidity_edit": True,
        "bytecode_seal_verified": bytecode_ok,
        "supported_paths": list(profile.supported_paths),
        "supported_step_kinds": list(profile.supported_step_kinds),
        "block_time_s": profile.block_time_s,
        "avg_tx_gas_usd": gas_usd_override if gas_usd_override is not None else profile.avg_tx_gas_usd,
        "aave_v3_borrow_usd": profile.aave_v3_borrow_usd,
        "morpho_borrow_usd": profile.morpho_borrow_usd,
        "dex_daily_volume_usd": profile.dex_daily_volume_usd,
        "fail_closed_reasons": sorted(set(fail_closed_reasons)),
        "svr_rotation": svr_rotation,
        "ranked_arbs": ranked_arbs,
        "rejected_arbs": rejected_arbs,
        "dex_arb_skipped_waste_count": plasma_arb_waste_skipped,
        "liquidations": ranked_liqs,
        "rejected_prices": rejected_prices,
        "rejected_pools": rejected_pools,
        "rejected_positions": rejected_positions,
        "stress_cliffs": stress_cliffs,
        "daily_ev_summary": {
            "snapshot_arb_ev_usd": snapshot_arb_ev,
            "snapshot_liquidation_ev_usd": snapshot_liq_ev,
            "active_dex_arb_daily_ev_usd": effective_daily_arb_ev if not fail_closed_reasons else _ZERO,
            "active_liquidation_daily_ev_usd": effective_daily_liq_ev if not fail_closed_reasons else _ZERO,
            "combined_daily_ev_usd": combined_daily_ev,
            "svr_ev_delta_usd": svr_rotation["ev_delta_usd"],
            "stress_20pct_gross_bonus_usd": cliff_20_bonus,
            "stress_20pct_projected_net_ev_usd": cliff_20_net_ev,
            "monthly_infra_mid_usd": profile.monthly_infra_mid_usd,
        },
    }


def scan_dropin_chains(
    chain_snapshots: Mapping[int | str, Mapping[str, Any]] | Sequence[Mapping[str, Any]],
    now_ms: int,
    *,
    config: DropInScannerConfig | None = None,
) -> dict[str, Any]:
    """Run the deterministic multi-chain zero-Solidity-edit drop-in scanner and seal ``report_sha256``."""
    cfg = DropInScannerConfig() if config is None else config
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    items = _normalize_snapshots_input(chain_snapshots)

    chains_out: dict[str, dict[str, Any]] = {}
    combined_daily_ev = _ZERO
    combined_arb_ev = _ZERO
    combined_liq_ev = _ZERO
    combined_stress_20_bonus = _ZERO
    combined_stress_20_net_ev = _ZERO
    total_infra_mid = _ZERO
    total_viable_arbs = 0
    total_viable_liqs = 0
    total_plasma_waste = 0
    active_count = 0
    watchdog_count = 0
    svr_rotated_count = 0
    fail_closed_count = 0

    for profile, snap in items:
        res = _scan_single_chain(profile, snap, now_ms=now, cfg=cfg)
        chains_out[profile.chain_slug] = res
        ev_sum = res["daily_ev_summary"]
        with localcontext(_CTX):
            combined_daily_ev += ev_sum["combined_daily_ev_usd"]
            combined_arb_ev += ev_sum["active_dex_arb_daily_ev_usd"]
            combined_liq_ev += ev_sum["active_liquidation_daily_ev_usd"]
            combined_stress_20_bonus += ev_sum["stress_20pct_gross_bonus_usd"]
            combined_stress_20_net_ev += ev_sum["stress_20pct_projected_net_ev_usd"]
            total_infra_mid += ev_sum["monthly_infra_mid_usd"]
        total_viable_arbs += len(res["ranked_arbs"])
        total_viable_liqs += sum(1 for row in res["liquidations"] if row["viable"])
        total_plasma_waste += res["dex_arb_skipped_waste_count"]

        st = res["status"]
        if st == "FAIL_CLOSED":
            fail_closed_count += 1
        elif st == "PASSIVE_WATCHDOG":
            watchdog_count += 1
        elif st == "SVR_ROTATED":
            svr_rotated_count += 1
        else:
            active_count += 1

    body = _json_value({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "sealed_bytecode_sha256": SEALED_BYTECODE_SHA256,
        "sealed_source_sha256": SEALED_SOURCE_SHA256,
        "evaluated_at_ms": now,
        "scanner_config": cfg,
        "summary": {
            "chains_scanned": len(chains_out),
            "chains_active": active_count,
            "chains_passive_watchdog": watchdog_count,
            "chains_svr_rotated": svr_rotated_count,
            "chains_fail_closed": fail_closed_count,
            "all_chains_zero_solidity_edit": True,
            "total_viable_arbs": total_viable_arbs,
            "total_viable_liquidations": total_viable_liqs,
            "total_skipped_plasma_arb_waste": total_plasma_waste,
            "combined_dex_arb_daily_ev_usd": combined_arb_ev,
            "combined_liquidation_daily_ev_usd": combined_liq_ev,
            "combined_daily_ev_usd": combined_daily_ev,
            "combined_stress_20pct_gross_bonus_usd": combined_stress_20_bonus,
            "combined_stress_20pct_projected_net_ev_usd": combined_stress_20_net_ev,
            "total_monthly_infra_mid_usd": total_infra_mid,
        },
        "chains": chains_out,
    })
    report_sha256 = _sha256_canonical(body)
    return {**body, "report_sha256": report_sha256}


def verify_dropin_scan(report: Mapping[str, Any]) -> bool:
    """Verify tamper-evident ``report_sha256``, paper-only boundary flags, and sealed bytecode hash."""
    if not isinstance(report, Mapping):
        return False
    if report.get("schema") != SCHEMA:
        return False
    if report.get("paper_shadow_only") is not True or report.get("live_order_capable") is not False:
        return False
    if report.get("execution_mode") != EXECUTION_MODE:
        return False
    if report.get("three_plane_isolated") is not True:
        return False
    if report.get("sealed_bytecode_sha256") != SEALED_BYTECODE_SHA256:
        return False
    given = report.get("report_sha256")
    if not isinstance(given, str) or not _SHA256_RE.match(given):
        return False
    body = {k: v for k, v in report.items() if k != "report_sha256"}
    try:
        expected = _sha256_canonical(body)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(expected, given.lower())


# ---------------------------------------------------------------------------
# Component 6: Causal Replay & prefix_sha256 Invariance Proof
# ---------------------------------------------------------------------------


def causal_scan_digest_series(
    timeline_frames: Sequence[Mapping[str, Any]],
    *,
    config: DropInScannerConfig | None = None,
) -> list[int]:
    """Compute strictly causal chained frame digests over time-ordered multi-chain snapshots.

    Step ``t`` depends ONLY on frames ``[0..t]`` (running cumulative EV & prior SVR-seen
    count come strictly from ``[0..t-1]`` before frame ``t`` is folded in).
    """
    cfg = DropInScannerConfig() if config is None else config
    digests: list[int] = []
    chain_digest = "0" * 64
    cum_daily_ev = _ZERO
    prior_svr_rotations = 0
    invalid_sentinel = int(_sha256_canonical({"schema": SCHEMA, "invalid_frame": True}), 16)

    for frame in timeline_frames:
        if not isinstance(frame, Mapping) or "now_ms" not in frame or "chains" not in frame:
            digests.append(invalid_sentinel)
            continue
        try:
            report = scan_dropin_chains(frame["chains"], frame["now_ms"], config=cfg)
        except (ScannerValidationError, ThreePlaneIsolationError, ValueError, TypeError, KeyError):
            digests.append(invalid_sentinel)
            continue

        frame_payload = {
            "schema": SCHEMA,
            "previous_digest": chain_digest,
            "report_sha256": report["report_sha256"],
            "prior_cum_daily_ev_usd": cum_daily_ev,
            "prior_svr_rotations": prior_svr_rotations,
            "frame_combined_daily_ev_usd": report["summary"]["combined_daily_ev_usd"],
            "frame_svr_rotated": report["summary"]["chains_svr_rotated"],
        }
        chain_digest = _sha256_canonical(frame_payload)
        digests.append(int(chain_digest, 16))

        # Strictly causal update AFTER step t digest is finalized
        with localcontext(_CTX):
            cum_daily_ev += _D(str(report["summary"]["combined_daily_ev_usd"]))
        prior_svr_rotations += int(report["summary"]["chains_svr_rotated"])

    return digests


def _mutate_frame(frame: object, rng: random.Random, *, negate: bool) -> object:
    if not isinstance(frame, Mapping):
        return frame
    out = deepcopy(dict(frame))
    chains = out.get("chains")
    if isinstance(chains, Mapping):
        for snap in chains.values():
            if not isinstance(snap, dict):
                continue
            if negate:
                snap["svr_active"] = True
                if isinstance(snap.get("prices_usd"), dict):
                    snap["prices_usd"] = {k: f"-{v}" for k, v in snap["prices_usd"].items()}
            else:
                snap["svr_active"] = not bool(snap.get("svr_active", False))
                if isinstance(snap.get("prices_usd"), dict):
                    factor = _D("0.75") if rng.random() < 0.5 else _D("1.15")
                    new_px = {}
                    for k, v in snap["prices_usd"].items():
                        try:
                            with localcontext(_CTX):
                                new_px[k] = _format_decimal(_strict_decimal(v, k) * factor)
                        except ScannerValidationError:
                            new_px[k] = v
                    snap["prices_usd"] = new_px
    return out


def _encode_prefix(fn: Callable[[Sequence], Sequence], rows: list, prefix_len: int) -> list[bytes]:
    out = fn(deepcopy(rows))
    if len(out) != len(rows):
        raise ScannerValidationError("causal signal function must return one value per timeline frame")
    encoded: list[bytes] = []
    for idx, val in enumerate(out[:prefix_len]):
        if isinstance(val, Decimal) and val.is_finite():
            encoded.append(b"d" + _format_decimal(val).encode("ascii"))
        elif isinstance(val, Integral) and not isinstance(val, bool):
            encoded.append(b"i" + str(int(val)).encode("ascii"))
        elif isinstance(val, str):
            encoded.append(b"s" + val.encode("utf-8"))
        else:
            raise ScannerValidationError(f"invalid causal output type at index {idx}: {type(val).__name__}")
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
    config: DropInScannerConfig | None = None,
    fn: Callable[[Sequence], Sequence] | None = None,
) -> dict[str, Any]:
    """Prove bit-for-bit ``prefix_sha256`` causal invariance across time-ordered multi-chain snapshots.

    Holds prefix ``[0, cut)`` fixed and applies 5 counterfactual suffix mutations
    (``truncate``, ``shuffle``, ``reverse``, ``negate``, ``perturb``) on ``[cut, n)``.
    Any future leakage immediately reports ``passed = False`` and the first ``offending_index``.
    """
    rows = list(build_offline_sample_timeline() if timeline_frames is None else timeline_frames)
    if len(rows) < 2:
        raise ScannerValidationError("prove_causality requires at least 2 timeline frames")
    seed_i = _strict_int(seed, "seed", 0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c, "cut", 1, len(rows) - 1) for c in cuts})
    )
    if not boundaries:
        raise ScannerValidationError("provide at least one cut strictly between 0 and len(timeline_frames)")

    signal_fn: Callable[[Sequence], Sequence] = (
        fn if fn is not None else (lambda seq: causal_scan_digest_series(seq, config=config))
    )

    baseline = _encode_prefix(signal_fn, rows, len(rows))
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
            "negate": [_mutate_frame(r, rng, negate=True) for r in suffix],
            "perturb": [_mutate_frame(r, rng, negate=False) for r in shuffled],
        }
        expected = baseline[:cut]
        prefix_hashes[cut] = _prefix_sha256(expected)
        for pname in perturbation_names:
            observed = _encode_prefix(signal_fn, prefix + variants[pname], cut)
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


def build_offline_sample_snapshots(
    now_ms: int = SAMPLE_NOW_MS,
    *,
    avalanche_svr_active: bool = False,
) -> dict[int, dict[str, Any]]:
    """Build deterministic multi-chain snapshots for all 4 zero-Solidity-edit chains."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    svr_avax = _strict_bool(avalanche_svr_active, "avalanche_svr_active")
    fresh_ts = max(0, now - 800)

    return {
        CHAIN_AVALANCHE: {
            "chain_id": CHAIN_AVALANCHE,
            "snapshot_ts_ms": fresh_ts,
            "bytecode_sha256": SEALED_BYTECODE_SHA256,
            "svr_active": svr_avax,
            "gas_usd": _D("0.0227"),
            "prices_usd": {
                "AVAX": _D("36.50"),
                "BTC.b": _D("96000.00"),
                "WETH.e": _D("3400.00"),
            },
            "dex_pools": [
                {
                    "pool_id": "avax_univ3_avax_usdc_5bp",
                    "dex_name": "univ3",
                    "pair": "AVAX/USDC",
                    "base_asset": "AVAX",
                    "quote_asset": "USDC",
                    "mid_price": _D("36.42"),
                    "fee_bps": _D("5"),
                    "liquidity_usd": _D("2400000"),
                    "step_kind": STEP_V3_POOL,
                    "ts_ms": fresh_ts,
                },
                {
                    "pool_id": "avax_pharaoh_dlmm_avax_usdc_10bp",
                    "dex_name": "pharaoh_dlmm",
                    "pair": "AVAX/USDC",
                    "base_asset": "AVAX",
                    "quote_asset": "USDC",
                    "mid_price": _D("36.68"),
                    "fee_bps": _D("10"),
                    "liquidity_usd": _D("1850000"),
                    "step_kind": STEP_ROUTER_CALL,
                    "ts_ms": fresh_ts,
                },
                {
                    "pool_id": "avax_lfj_btcb_usdc_15bp",
                    "dex_name": "lfj",
                    "pair": "BTC.b/USDC",
                    "base_asset": "BTC.b",
                    "quote_asset": "USDC",
                    "mid_price": _D("95820.00"),
                    "fee_bps": _D("15"),
                    "liquidity_usd": _D("3100000"),
                    "step_kind": STEP_ROUTER_CALL,
                    "ts_ms": fresh_ts,
                },
                {
                    "pool_id": "avax_pharaoh_dlmm_btcb_usdc_10bp",
                    "dex_name": "pharaoh_dlmm",
                    "pair": "BTC.b/USDC",
                    "base_asset": "BTC.b",
                    "quote_asset": "USDC",
                    "mid_price": _D("96350.00"),
                    "fee_bps": _D("10"),
                    "liquidity_usd": _D("2600000"),
                    "step_kind": STEP_ROUTER_CALL,
                    "ts_ms": fresh_ts,
                },
            ],
            "lending_positions": [
                {
                    "position_id": "avax_aave_pos_01",
                    "protocol": PROTOCOL_AAVE_V3,
                    "collateral_asset": "AVAX",
                    "debt_asset": "USDC",
                    "collateral_qty": _D("1200"),
                    "debt_usd": _D("34000"),
                    "lltv": _D("0.75"),
                    "liquidation_bonus_bps": _D("1000"),
                    "close_factor": _D("0.50"),
                    "dex_exit_liquidity_usd": _D("2400000"),
                    "dex_exit_fee_bps": _D("15"),
                    "ts_ms": fresh_ts,
                },
                {
                    "position_id": "avax_aave_pos_02_cliff_10",
                    "protocol": PROTOCOL_AAVE_V3,
                    "collateral_asset": "BTC.b",
                    "debt_asset": "USDC",
                    "collateral_qty": _D("1.80"),
                    "debt_usd": _D("122000"),
                    "lltv": _D("0.78"),
                    "liquidation_bonus_bps": _D("650"),
                    "close_factor": _D("0.50"),
                    "dex_exit_liquidity_usd": _D("3100000"),
                    "dex_exit_fee_bps": _D("15"),
                    "ts_ms": fresh_ts,
                },
                {
                    "position_id": "avax_aave_pos_03_cliff_20",
                    "protocol": PROTOCOL_AAVE_V3,
                    "collateral_asset": "WETH.e",
                    "debt_asset": "USDC",
                    "collateral_qty": _D("55"),
                    "debt_usd": _D("130000"),
                    "lltv": _D("0.825"),
                    "liquidation_bonus_bps": _D("500"),
                    "close_factor": _D("0.50"),
                    "dex_exit_liquidity_usd": _D("2800000"),
                    "dex_exit_fee_bps": _D("15"),
                    "ts_ms": fresh_ts,
                },
            ],
        },
        CHAIN_XLAYER: {
            "chain_id": CHAIN_XLAYER,
            "snapshot_ts_ms": fresh_ts,
            "bytecode_sha256": SEALED_BYTECODE_SHA256,
            "svr_active": False,
            "gas_usd": _D("0.0008"),
            "morpho_flash_liquidity_usd": _D("15300000"),
            "prices_usd": {
                "OKB": _D("54.00"),
                "WETH": _D("3400.00"),
            },
            "dex_pools": [
                {
                    "pool_id": "xlayer_univ3_okb_usdt_5bp",
                    "dex_name": "univ3",
                    "pair": "OKB/USDT",
                    "base_asset": "OKB",
                    "quote_asset": "USDT",
                    "mid_price": _D("53.88"),
                    "fee_bps": _D("5"),
                    "liquidity_usd": _D("1900000"),
                    "step_kind": STEP_V3_POOL,
                    "ts_ms": fresh_ts,
                },
                {
                    "pool_id": "xlayer_potatoswap_okb_usdt_10bp",
                    "dex_name": "potatoswap",
                    "pair": "OKB/USDT",
                    "base_asset": "OKB",
                    "quote_asset": "USDT",
                    "mid_price": _D("54.24"),
                    "fee_bps": _D("10"),
                    "liquidity_usd": _D("1250000"),
                    "step_kind": STEP_ROUTER_CALL,
                    "ts_ms": fresh_ts,
                },
                {
                    "pool_id": "xlayer_univ3_weth_usdt_5bp",
                    "dex_name": "univ3",
                    "pair": "WETH/USDT",
                    "base_asset": "WETH",
                    "quote_asset": "USDT",
                    "mid_price": _D("3394.00"),
                    "fee_bps": _D("5"),
                    "liquidity_usd": _D("2200000"),
                    "step_kind": STEP_V3_POOL,
                    "ts_ms": fresh_ts,
                },
                {
                    "pool_id": "xlayer_kaliber_weth_usdt_10bp",
                    "dex_name": "kaliber",
                    "pair": "WETH/USDT",
                    "base_asset": "WETH",
                    "quote_asset": "USDT",
                    "mid_price": _D("3412.00"),
                    "fee_bps": _D("10"),
                    "liquidity_usd": _D("1500000"),
                    "step_kind": STEP_V3_POOL,
                    "ts_ms": fresh_ts,
                },
            ],
            "lending_positions": [
                {
                    "position_id": "xlayer_aave_pos_01",
                    "protocol": PROTOCOL_AAVE_V3,
                    "collateral_asset": "OKB",
                    "debt_asset": "USDT",
                    "collateral_qty": _D("520"),
                    "debt_usd": _D("22500"),
                    "lltv": _D("0.78"),
                    "liquidation_bonus_bps": _D("750"),
                    "close_factor": _D("0.50"),
                    "dex_exit_liquidity_usd": _D("1900000"),
                    "dex_exit_fee_bps": _D("15"),
                    "ts_ms": fresh_ts,
                },
                {
                    "position_id": "xlayer_morpho_pos_01",
                    "protocol": PROTOCOL_MORPHO_BLUE,
                    "collateral_asset": "WETH",
                    "debt_asset": "USDT",
                    "collateral_qty": _D("7.00"),
                    "debt_usd": _D("21000"),
                    "lltv": _D("0.86"),
                    "close_factor": _D("1.00"),
                    "dex_exit_liquidity_usd": _D("2200000"),
                    "dex_exit_fee_bps": _D("15"),
                    "ts_ms": fresh_ts,
                },
                {
                    "position_id": "xlayer_aave_pos_02_cliff_15",
                    "protocol": PROTOCOL_AAVE_V3,
                    "collateral_asset": "WETH",
                    "debt_asset": "USDT",
                    "collateral_qty": _D("25"),
                    "debt_usd": _D("62000"),
                    "lltv": _D("0.825"),
                    "liquidation_bonus_bps": _D("550"),
                    "close_factor": _D("0.50"),
                    "dex_exit_liquidity_usd": _D("2200000"),
                    "dex_exit_fee_bps": _D("15"),
                    "ts_ms": fresh_ts,
                },
            ],
        },
        CHAIN_FLARE: {
            "chain_id": CHAIN_FLARE,
            "snapshot_ts_ms": fresh_ts,
            "bytecode_sha256": SEALED_BYTECODE_SHA256,
            "svr_active": False,
            "gas_usd": _D("0.0012"),
            "morpho_flash_liquidity_usd": _D("17300000"),
            "prices_usd": {
                "FXRP": _D("2.45"),
                "WFLR": _D("0.032"),
            },
            "dex_pools": [
                {
                    "pool_id": "flare_sparkdex_algebra_fxrp_usdt_10bp",
                    "dex_name": "sparkdex_algebra",
                    "pair": "FXRP/USDT0",
                    "base_asset": "FXRP",
                    "quote_asset": "USDT0",
                    "mid_price": _D("2.441"),
                    "fee_bps": _D("10"),
                    "liquidity_usd": _D("950000"),
                    "step_kind": STEP_ALGEBRA_POOL,
                    "ts_ms": fresh_ts,
                },
                {
                    "pool_id": "flare_enosys_v3_fxrp_usdt_10bp",
                    "dex_name": "enosys_v3",
                    "pair": "FXRP/USDT0",
                    "base_asset": "FXRP",
                    "quote_asset": "USDT0",
                    "mid_price": _D("2.463"),
                    "fee_bps": _D("10"),
                    "liquidity_usd": _D("820000"),
                    "step_kind": STEP_V3_POOL,
                    "ts_ms": fresh_ts,
                },
            ],
            "lending_positions": [
                {
                    "position_id": "flare_morpho_fxrp_01",
                    "protocol": PROTOCOL_MORPHO_BLUE,
                    "collateral_asset": "FXRP",
                    "debt_asset": "USDT0",
                    "collateral_qty": _D("9000"),
                    "debt_usd": _D("17600"),
                    "lltv": _D("0.77"),
                    "close_factor": _D("1.00"),
                    "dex_exit_liquidity_usd": _D("950000"),
                    "dex_exit_fee_bps": _D("20"),
                    "ts_ms": fresh_ts,
                },
                {
                    "position_id": "flare_morpho_wflr_02_cliff_15",
                    "protocol": PROTOCOL_MORPHO_BLUE,
                    "collateral_asset": "WFLR",
                    "debt_asset": "USDT0",
                    "collateral_qty": _D("1200000"),
                    "debt_usd": _D("26000"),
                    "lltv": _D("0.77"),
                    "close_factor": _D("1.00"),
                    "dex_exit_liquidity_usd": _D("650000"),
                    "dex_exit_fee_bps": _D("20"),
                    "ts_ms": fresh_ts,
                },
            ],
        },
        CHAIN_PLASMA: {
            "chain_id": CHAIN_PLASMA,
            "snapshot_ts_ms": fresh_ts,
            "bytecode_sha256": SEALED_BYTECODE_SHA256,
            "svr_active": False,
            "gas_usd": _D("0.0001"),
            "prices_usd": {
                "sUSDe": _D("1.14"),
                "USDe": _D("1.00"),
                "WETH": _D("3400.00"),
            },
            # Intentionally present shallow DEX pools to verify PASSIVE_LIQ_WATCHDOG rejects arb waste
            "dex_pools": [
                {
                    "pool_id": "plasma_shallow_v3_a_susde_usde",
                    "dex_name": "plasma_shallow_v3",
                    "pair": "sUSDe/USDe",
                    "base_asset": "sUSDe",
                    "quote_asset": "USDe",
                    "mid_price": _D("1.135"),
                    "fee_bps": _D("5"),
                    "liquidity_usd": _D("220000"),
                    "step_kind": STEP_V3_POOL,
                    "ts_ms": fresh_ts,
                },
                {
                    "pool_id": "plasma_shallow_v3_b_susde_usde",
                    "dex_name": "plasma_shallow_v3",
                    "pair": "sUSDe/USDe",
                    "base_asset": "sUSDe",
                    "quote_asset": "USDe",
                    "mid_price": _D("1.152"),
                    "fee_bps": _D("5"),
                    "liquidity_usd": _D("180000"),
                    "step_kind": STEP_V3_POOL,
                    "ts_ms": fresh_ts,
                },
            ],
            # Huge $425M-class Aave V3 sUSDe/USDe/WETH stress-day positions over shallow DEX depth
            "lending_positions": [
                {
                    "position_id": "plasma_aave_susde_emode_01",
                    "protocol": PROTOCOL_AAVE_V3,
                    "collateral_asset": "sUSDe",
                    "debt_asset": "USDe",
                    "collateral_qty": _D("450000"),
                    "debt_usd": _D("455000"),
                    "lltv": _D("0.92"),
                    "liquidation_bonus_bps": _D("550"),
                    "close_factor": _D("0.50"),
                    "dex_exit_liquidity_usd": _D("220000"),
                    "dex_exit_fee_bps": _D("20"),
                    "is_emode_correlated": True,
                    "ts_ms": fresh_ts,
                },
                {
                    "position_id": "plasma_aave_weth_stress_02",
                    "protocol": PROTOCOL_AAVE_V3,
                    "collateral_asset": "WETH",
                    "debt_asset": "USDe",
                    "collateral_qty": _D("120"),
                    "debt_usd": _D("315000"),
                    "lltv": _D("0.825"),
                    "liquidation_bonus_bps": _D("850"),
                    "close_factor": _D("0.50"),
                    "dex_exit_liquidity_usd": _D("180000"),
                    "dex_exit_fee_bps": _D("25"),
                    "is_emode_correlated": False,
                    "ts_ms": fresh_ts,
                },
                {
                    "position_id": "plasma_aave_usde_stress_03_cliff_15",
                    "protocol": PROTOCOL_AAVE_V3,
                    "collateral_asset": "sUSDe",
                    "debt_asset": "USDe",
                    "collateral_qty": _D("700000"),
                    "debt_usd": _D("640000"),
                    "lltv": _D("0.90"),
                    "liquidation_bonus_bps": _D("650"),
                    "close_factor": _D("0.50"),
                    "dex_exit_liquidity_usd": _D("250000"),
                    "dex_exit_fee_bps": _D("20"),
                    "is_emode_correlated": True,
                    "ts_ms": fresh_ts,
                },
            ],
        },
    }


def build_offline_sample_timeline(base_now_ms: int = SAMPLE_NOW_MS) -> list[dict[str, Any]]:
    """Build 6 deterministic time-ordered multi-chain frames for causal prefix_sha256 proofs."""
    base = _strict_int(base_now_ms, "base_now_ms", 0, _MAX_EPOCH_MS)
    step_ms = 5_000
    frames: list[dict[str, Any]] = []

    regimes: tuple[tuple[Decimal, bool], ...] = (
        (_D("1.00"), False),
        (_D("0.98"), False),
        (_D("0.95"), False),
        (_D("0.90"), True),   # Avalanche SVR governance flip during stress!
        (_D("0.84"), True),   # Deep stress cliff + SVR rotated to PGA arb
        (_D("0.96"), False),  # Recovery
    )

    for idx, (px_mult, svr_flag) in enumerate(regimes):
        t_ms = base + idx * step_ms
        snaps = build_offline_sample_snapshots(t_ms, avalanche_svr_active=svr_flag)
        for snap in snaps.values():
            with localcontext(_CTX):
                snap["prices_usd"] = {k: v * px_mult for k, v in snap["prices_usd"].items()}
        frames.append({"now_ms": t_ms, "chains": snaps})
    return frames


# ---------------------------------------------------------------------------
# Atomic JSON writer & CLI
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
        prog="python -m apex.avalanche_xlayer_scanner",
        description="Offline Drop-In EVM Multi-Chain Opportunity & Liquidation Scanner (43114/196/14/9745).",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run built-in deterministic 4-chain drop-in sample (zero network).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination JSON path written atomically (host-path-free, address-masked).",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=SAMPLE_NOW_MS,
        help="Explicit UTC epoch millisecond clock (no wall-clock reads).",
    )
    parser.add_argument(
        "--avalanche-svr-active",
        action="store_true",
        default=False,
        help="Simulate Chainlink SVR activation on Avalanche Aave V3 (rotates to pure PGA DEX arb).",
    )
    args = parser.parse_args(argv)

    try:
        snaps = build_offline_sample_snapshots(
            now_ms=args.now_ms,
            avalanche_svr_active=args.avalanche_svr_active,
        )
        report = scan_dropin_chains(snaps, now_ms=args.now_ms)
    except (ScannerValidationError, ThreePlaneIsolationError, ValueError, InvalidOperation) as exc:
        parser.error(str(exc))

    _write_json_atomic(args.out, report)
    print(
        _canonical_bytes({
            "out_file": args.out.name,
            "schema": report["schema"],
            "report_sha256": report["report_sha256"],
            "summary": report["summary"],
        }).decode("ascii")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
