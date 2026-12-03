"""Offline Hidden Zero-Capital Gems Engine (Wave 16-A, Lane A).

Paper/shadow research & simulation engine only (`PAPER_SHADOW_ONLY = True`,
`LIVE_ORDER_CAPABLE = False`). This module never imports `apex.live`, never
touches private keys or signing libraries, never performs network I/O, and
never reads wall-clock time.

Purpose
-------
Implements R3's four newly discovered 2026 zero-capital structural extraction
mechanisms with exact 60-digit ``decimal.Decimal`` arithmetic and fail-closed
validation:

1. **Uniswap ``UNIfication`` ``TokenJar`` / ``Firepit.release()`` Long-Tail
   Basket Optimizer** (``optimize_firepit_release``):
   - Evaluates 15-60 ERC-20 fee balances in a ``TokenJar`` against the fixed
     UNI burn threshold (``~4,000 UNI`` ETH mainnet / ``~2,000 UNI`` L2),
     UNI spot buy slippage, and ``0 bp`` flash-loan financing.
   - Excludes fee-on-transfer and illiquid tokens unconditionally, and selects
     the exact optimal safe subset where ``token_net_unwind_usd > marginal_swap_gas_usd``.
   - Computes both ``naive_top4_net_usd`` and ``long_tail_basket_net_usd`` plus
     exact ``breakeven_earlier_pct``, proving how pricing the full safe basket
     hits positive breakeven **5-15% earlier** than naive top-4-token bots.

2. **Morpho Blue Opt-In ``PreLiquidation`` + ``AdaptiveCurveIRM`` Exact-Block
   Breach Predictor** (``evaluate_morpho_preliq_and_irm_cliff``):
   - Models opt-in ``PreLiquidation`` contracts (``preLltv < lltv``, linear
     ``preLCF`` / ``preLIF`` ramp toward hard ``LLTV``, zero-flash
     ``onPreLiquidate`` callback) firing strictly **before** standard
     ``HF < 1.0`` liquidators wake up.
   - Solves exact closed-form ``AdaptiveCurveIRM`` interest integrals (with
     ``U > 90%`` exponential rate acceleration toward ``MAX_RATE_AT_TARGET``)
     to predict exact integer blocks until ``preLltv`` and hard ``LLTV`` breach
     — zero guesswork, and directly quantifies the block pull-forward vs naive
     static-APR models.

3. **Euler V2 ``EVault`` 256-SubAccount Reverse-Dutch ``EVC.batch``
   Liquidator** (``evaluate_euler_evc_liquidation``):
   - Tracks Ethereum Vault Connector (EVC) virtual sub-accounts
     ``owner ^ sub_account_id`` for ``sub_account_id in 0..255``, highlighting
     non-zero sub-accounts invisible to naive ``sub_id = 0`` scanners.
   - Enforces ``liquidation_cool_off_s`` fail-closed before execution.
   - Computes Euler V2's exact reverse-Dutch discount
     ``discount = min(1 - HF, max_discount)`` (EVK ``discountFactor = HF``,
     floored at ``1 - maxLiquidationDiscount``) with ``0 bp`` native
     ``EVC.batch`` deferred-liquidity checks and exact breakeven ``HF``.
     Wave 58 fix: the former ``max_discount * (1 - HF)`` understated the
     discount by a factor of ``1 / max_discount`` (6.7x at a 15% cap).

4. **Curve ``PegKeeperV2.update()`` + Sky ``Dog.bark()`` / ``Clipper.redo()``
   + Algebra Integral Dynamic-Fee Decay** (``evaluate_keeper_and_algebra_decay``):
   - ``PegKeeperV2.update()``: ``$0`` flash loan, ``20%-50%`` ``caller_share``
     of peg-defense profit minus gas, with action-delay cooldown enforcement.
   - ``Sky Dog.bark()`` / ``Clipper.redo()``: ``$0`` flash loan, exact
     ``tip + chip * tab`` kick bounty minus gas (with ``HF < 1.0`` / ``needs_redo``
     and ``hole`` debt-ceiling checks).
   - **Algebra Integral Dynamic-Fee Decay** (``KittenSwap`` HyperEVM,
     ``SparkDEX V4`` Flare, ``Camelot V3`` Arbitrum): detects when live
     sliding/volatility fee ``live_fee_bp`` decays below the dislocation
     threshold against a static-fee neighbor (``HyperSwap`` / ``PRJX`` /
     ``UniV3`` / ``Enosys V3``), unlocking 1-3 block backruns invisible to
     static-fee bots.

5. **Unified Evaluator, Tamper-Evident Hashing, Causality Proof & CLI**:
   - ``evaluate_hidden_gems_suite(snapshot, now_ms)`` enforces exact additive
     PnL conservation (``sum(gross) - sum(cost) == sum(net)``) and seals
     ``report_sha256`` verified in constant time by ``verify_hidden_gems_report``.
   - ``prove_causality()`` proves ``prefix_sha256`` invariance over all 5
     counterfactual suffix mutations (``truncate``, ``shuffle``, ``reverse``,
     ``negate``, ``perturb``).
   - Atomic host-path-free CLI:
     ``python -m apex.firepit_preliq_evc_engine --offline-sample --out state/firepit_preliq_evc.json``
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
from numbers import Integral
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any


# ---------------------------------------------------------------------------
# Module-level lane & safety boundaries
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED = True
SCHEMA = "apex.firepit_preliq_evc_engine.v1"

ACTION_EXECUTE = "EXECUTE"
ACTION_SKIP = "SKIP"

VERTICAL_FIREPIT = "firepit_tokenjar_release"
VERTICAL_MORPHO_PRELIQ = "morpho_preliq_irm"
VERTICAL_EULER_EVC = "euler_evc_liquidation"
VERTICAL_KEEPER_ALGEBRA = "keeper_and_algebra_decay"
ALL_VERTICALS: tuple[str, ...] = (
    VERTICAL_FIREPIT,
    VERTICAL_MORPHO_PRELIQ,
    VERTICAL_EULER_EVC,
    VERTICAL_KEEPER_ALGEBRA,
)

KIND_PEG_KEEPER_V2 = "curve_peg_keeper_v2"
KIND_SKY_DOG_BARK = "sky_dog_bark"
KIND_SKY_CLIPPER_REDO = "sky_clipper_redo"
KIND_ALGEBRA_FEE_DECAY = "algebra_fee_decay"
ALL_KEEPER_ALGEBRA_KINDS: tuple[str, ...] = (
    KIND_PEG_KEEPER_V2,
    KIND_SKY_DOG_BARK,
    KIND_SKY_CLIPPER_REDO,
    KIND_ALGEBRA_FEE_DECAY,
)

MORPHO_ZONE_SAFE = "SAFE_BELOW_PRE_LLTV"
MORPHO_ZONE_PRELIQ_EXCLUSIVE = "PRELIQ_EXCLUSIVE_WINDOW"
MORPHO_ZONE_HARD_LLTV = "HARD_LLTV_STANDARD_LIQ_ZONE"

SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z
_MAX_EPOCH_MS = 253_402_300_799_999

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_HUNDRED = _D("100")
_BPS = _D("10000")
_MS_PER_SECOND = _D("1000")
_SECONDS_PER_HOUR = _D("3600")
_SECONDS_PER_YEAR = _D("31536000")  # 365 days (Morpho AdaptiveCurveIRM convention)
_DAYS_PER_MONTH = _D("30")
_JSON_QUANTUM = _D("1e-18")

# Canonical Morpho Blue AdaptiveCurveIRM constants
IRM_TARGET_UTILIZATION = _D("0.90")
IRM_CURVE_STEEPNESS = _D("4")
IRM_ADJUSTMENT_SPEED_PER_YEAR = _D("50")
IRM_MIN_RATE_AT_TARGET_APR = _D("0.001")  # 0.1% APR floor
IRM_MAX_RATE_AT_TARGET_APR = _D("2.00")   # 200% APR ceiling

# Canonical Uniswap UNIfication burn thresholds (reference defaults)
FIREPIT_ETH_DEFAULT_BURN_UNI = _D("4000")
FIREPIT_L2_DEFAULT_BURN_UNI = _D("2000")

# Canonical Curve PegKeeperV2 caller share bounds [20%, 50%]
PEG_KEEPER_MIN_CALLER_SHARE = _D("0.20")
PEG_KEEPER_MAX_CALLER_SHARE = _D("0.50")

# EVC sub-account bounds [0, 255]
EVC_MIN_SUB_ACCOUNT_ID = 0
EVC_MAX_SUB_ACCOUNT_ID = 255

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

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,96}$")
_EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_HEX64_RE = re.compile(r"(?<![0-9a-fA-F])0x[a-fA-F0-9]{64}(?![0-9a-fA-F])")
_ADDRESS_RE = re.compile(r"(?<![0-9a-fA-F])0x[a-fA-F0-9]{40}(?![0-9a-fA-F])")
_URL_RE = re.compile(r"(?i)\b(https?|wss?)://([^/\s'\"`<>)]+)([^\s'\"`<>)]*)")
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:\\[^\s'\"`<>|]+")
_POSIX_HOST_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])/(?:Users|home|root|tmp|var|etc|opt|mnt|Volumes|private)/[^\s'\"`<>|]+"
)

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

CHAIN_PRIORITY_MULTIPLIERS: Mapping[str, Decimal] = {
    "hyperevm": _D("1.35"),
    "flare": _D("1.30"),
    "arbitrum": _D("1.25"),
    "base": _D("1.25"),
    "unichain": _D("1.20"),
    "optimism": _D("1.15"),
    "avalanche": _D("1.20"),
    "xlayer": _D("1.20"),
    "ethereum": _D("1.00"),
}

__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "THREE_PLANE_ISOLATED",
    "SCHEMA",
    "ACTION_EXECUTE",
    "ACTION_SKIP",
    "VERTICAL_FIREPIT",
    "VERTICAL_MORPHO_PRELIQ",
    "VERTICAL_EULER_EVC",
    "VERTICAL_KEEPER_ALGEBRA",
    "ALL_VERTICALS",
    "KIND_PEG_KEEPER_V2",
    "KIND_SKY_DOG_BARK",
    "KIND_SKY_CLIPPER_REDO",
    "KIND_ALGEBRA_FEE_DECAY",
    "ALL_KEEPER_ALGEBRA_KINDS",
    "MORPHO_ZONE_SAFE",
    "MORPHO_ZONE_PRELIQ_EXCLUSIVE",
    "MORPHO_ZONE_HARD_LLTV",
    "SAMPLE_NOW_MS",
    "IRM_TARGET_UTILIZATION",
    "IRM_CURVE_STEEPNESS",
    "IRM_ADJUSTMENT_SPEED_PER_YEAR",
    "IRM_MIN_RATE_AT_TARGET_APR",
    "IRM_MAX_RATE_AT_TARGET_APR",
    "FIREPIT_ETH_DEFAULT_BURN_UNI",
    "FIREPIT_L2_DEFAULT_BURN_UNI",
    "PEG_KEEPER_MIN_CALLER_SHARE",
    "PEG_KEEPER_MAX_CALLER_SHARE",
    "EVC_MIN_SUB_ACCOUNT_ID",
    "EVC_MAX_SUB_ACCOUNT_ID",
    "CHAIN_PRIORITY_MULTIPLIERS",
    "ThreePlaneIsolationError",
    "FirepitConfig",
    "TokenJarBalance",
    "FirepitReleaseOpportunity",
    "FirepitTokenEvaluation",
    "FirepitReleaseResult",
    "MorphoPreLiqConfig",
    "MorphoPreLiqOpportunity",
    "MorphoPreLiqResult",
    "EulerEvcConfig",
    "EulerEvcLiquidationOpportunity",
    "EulerEvcLiquidationResult",
    "KeeperAlgebraConfig",
    "PegKeeperV2Opportunity",
    "SkyDogBarkOpportunity",
    "AlgebraFeeDecayOpportunity",
    "KeeperOrAlgebraResult",
    "HiddenGemsSuiteConfig",
    "HiddenGemsSnapshot",
    "redact_sensitive_str",
    "derive_evc_sub_account",
    "predict_adaptive_irm_breach_blocks",
    "optimize_firepit_release",
    "evaluate_morpho_preliq_and_irm_cliff",
    "evaluate_euler_evc_liquidation",
    "evaluate_peg_keeper_v2",
    "evaluate_sky_dog_bark",
    "evaluate_algebra_fee_decay",
    "evaluate_keeper_and_algebra_decay",
    "evaluate_hidden_gems_suite",
    "verify_hidden_gems_report",
    "sample_hidden_gems_snapshot",
    "sample_causal_hidden_gems_events",
    "causal_hidden_gems_series",
    "prove_causality",
    "main",
]


class ThreePlaneIsolationError(ValueError):
    """Input contained forbidden secret, signing, or customer PII keys."""


# ---------------------------------------------------------------------------
# Strict fail-closed validation, redaction & canonical serialization helpers
# ---------------------------------------------------------------------------


def _strict_decimal(value: object, name: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value, got {type(value).__name__}")
    if isinstance(value, Decimal):
        out = value
    elif isinstance(value, (int, float, str)):
        raw = str(value).strip()
        if not raw:
            raise ValueError(f"{name} must not be empty")
        try:
            with localcontext(_CTX):
                out = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError(f"{name} must be a finite numeric value") from exc
    else:
        raise ValueError(f"{name} must be a finite numeric value, got {type(value).__name__}")
    if not out.is_finite():
        raise ValueError(f"{name} must be finite (NaN/Inf rejected)")
    return out


def _strict_nonneg_decimal(value: object, name: str) -> Decimal:
    d = _strict_decimal(value, name)
    if d < _ZERO:
        raise ValueError(f"{name} must be non-negative, got {d}")
    return d


def _strict_pos_decimal(value: object, name: str) -> Decimal:
    d = _strict_decimal(value, name)
    if d <= _ZERO:
        raise ValueError(f"{name} must be strictly positive, got {d}")
    return d


def _strict_share(value: object, name: str) -> Decimal:
    d = _strict_decimal(value, name)
    if d < _ZERO or d > _ONE:
        raise ValueError(f"{name} must lie in [0, 1], got {d}")
    return d


def _strict_open_unit_decimal(value: object, name: str) -> Decimal:
    d = _strict_decimal(value, name)
    if d <= _ZERO or d >= _ONE:
        raise ValueError(f"{name} must lie strictly in (0, 1), got {d}")
    return d


def _strict_bps(value: object, name: str, *, strict_lt_100pct: bool = False) -> Decimal:
    d = _strict_nonneg_decimal(value, name)
    if strict_lt_100pct:
        if d >= _BPS:
            raise ValueError(f"{name} must be < 10000 bps, got {d}")
    elif d > _BPS:
        raise ValueError(f"{name} must be <= 10000 bps, got {d}")
    return d


def _strict_int(value: object, name: str, minimum: int = 0, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise ValueError(f"{name} must be an integer")
    ival = int(value)
    if ival < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    if maximum is not None and ival > maximum:
        raise ValueError(f"{name} must be <= {maximum}")
    return ival


def _strict_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool")
    return value


def _strict_identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_RE.match(value):
        raise ValueError(f"{name} must be a valid identifier [A-Za-z0-9_.:/-]{{1,96}}")
    return value


def _strict_evm_address(value: object, name: str) -> str:
    if not isinstance(value, str) or not _EVM_ADDRESS_RE.match(value):
        raise ValueError(f"{name} must be a 0x-prefixed 40-hex EVM address")
    return value.lower()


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


def redact_sensitive_str(text: str) -> str:
    """Scrub 0x addresses, 0x64 hashes/keys, URL tokens, and host paths deterministically."""
    if not isinstance(text, str):
        raise ValueError("text must be a str")

    def _mask(match: re.Match[str], tag: str) -> str:
        digest = hashlib.sha256(match.group(0).lower().encode("ascii")).hexdigest()[:16]
        return f"[{tag}]-{digest}"

    def _mask_url(match: re.Match[str]) -> str:
        scheme = match.group(1).lower()
        host = match.group(2).split("@")[-1]
        return f"{scheme}://{host}/***"

    out = _URL_RE.sub(_mask_url, text)
    out = _WIN_PATH_RE.sub("[host-path-redacted]", out)
    out = _POSIX_HOST_PATH_RE.sub("[host-path-redacted]", out)
    out = _HEX64_RE.sub(lambda m: _mask(m, "redacted64"), out)
    out = _ADDRESS_RE.sub(lambda m: _mask(m, "redacted"), out)
    return out


def _format_decimal(value: Decimal) -> str:
    if not value.is_finite():
        raise ValueError("cannot serialize non-finite Decimal")
    with localcontext(_JSON_CTX):
        q = value.quantize(_JSON_QUANTUM, rounding=ROUND_HALF_EVEN)
        normalized = q.normalize()
        if normalized == _ZERO:
            return "0"
        text = format(normalized, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text


def _quant_usd(value: Decimal) -> Decimal:
    """Quantize USD monetary amounts to 18-decimal wei-USD for exact additive conservation."""
    with localcontext(_CTX):
        q = value.quantize(_JSON_QUANTUM, rounding=ROUND_HALF_EVEN)
        return _ZERO if q == _ZERO else q


def _json_value(obj: object) -> Any:
    if obj is None or isinstance(obj, (bool, int)):
        return obj
    if isinstance(obj, Decimal):
        return _format_decimal(obj)
    if isinstance(obj, str):
        return redact_sensitive_str(obj)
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


def _check_telemetry_freshness(
    timestamp_ms: int,
    now_ms: int | None,
    max_age_ms: int,
) -> tuple[int | None, str | None]:
    """Return ``(age_ms, skip_reason)`` for fail-closed staleness / future-clock guards."""
    if now_ms is None:
        return None, None
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    if timestamp_ms > now:
        return timestamp_ms - now, "FUTURE_TELEMETRY"
    age = now - timestamp_ms
    if age > max_age_ms:
        return age, "STALE_TELEMETRY"
    return age, None


# ---------------------------------------------------------------------------
# Mechanism 1: Uniswap UNIfication TokenJar / Firepit.release() Optimizer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FirepitConfig:
    """Configuration & safety limits for Uniswap UNIfication Firepit.release()."""

    min_net_profit_usd: Decimal = _D("25.00")
    max_tokens_per_release: int = 64
    max_telemetry_age_ms: int = 30_000
    early_breakeven_priority_multiplier: Decimal = _D("1.35")

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_net_profit_usd", _strict_pos_decimal(self.min_net_profit_usd, "min_net_profit_usd"))
        object.__setattr__(self, "max_tokens_per_release", _strict_int(self.max_tokens_per_release, "max_tokens_per_release", 1, 256))
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        object.__setattr__(
            self,
            "early_breakeven_priority_multiplier",
            _strict_pos_decimal(self.early_breakeven_priority_multiplier, "early_breakeven_priority_multiplier"),
        )


@dataclass(frozen=True)
class TokenJarBalance:
    """Single ERC-20 fee balance sitting inside Uniswap's TokenJar contract."""

    token_id: str
    symbol: str
    spot_value_usd: Decimal
    dex_unwind_slippage_bps: Decimal
    marginal_swap_gas_usd: Decimal
    dex_swap_fee_bps: Decimal = _D("5")
    fee_on_transfer: bool = False
    illiquid: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "token_id", _strict_identifier(self.token_id, "token_id"))
        object.__setattr__(self, "symbol", _strict_identifier(self.symbol, "symbol"))
        object.__setattr__(self, "spot_value_usd", _strict_nonneg_decimal(self.spot_value_usd, "spot_value_usd"))
        slip = _strict_bps(self.dex_unwind_slippage_bps, "dex_unwind_slippage_bps", strict_lt_100pct=True)
        fee = _strict_bps(self.dex_swap_fee_bps, "dex_swap_fee_bps", strict_lt_100pct=True)
        with localcontext(_CTX):
            if slip + fee >= _BPS:
                raise ValueError("dex_unwind_slippage_bps + dex_swap_fee_bps must be < 10000 bps")
        object.__setattr__(self, "dex_unwind_slippage_bps", slip)
        object.__setattr__(self, "dex_swap_fee_bps", fee)
        object.__setattr__(
            self,
            "marginal_swap_gas_usd",
            _strict_nonneg_decimal(self.marginal_swap_gas_usd, "marginal_swap_gas_usd"),
        )
        object.__setattr__(self, "fee_on_transfer", _strict_bool(self.fee_on_transfer, "fee_on_transfer"))
        object.__setattr__(self, "illiquid", _strict_bool(self.illiquid, "illiquid"))


@dataclass(frozen=True)
class FirepitReleaseOpportunity:
    """Uniswap UNIfication TokenJar / Firepit.release() multi-token basket state."""

    opportunity_id: str
    chain: str
    token_jar_id: str
    threshold_uni: Decimal
    uni_spot_price_usd: Decimal
    uni_buy_slippage_bps: Decimal
    base_release_gas_usd: Decimal
    balances: tuple[TokenJarBalance, ...]
    flash_loan_fee_bps: Decimal = _ZERO
    jar_fee_accrual_usd_per_hour: Decimal | None = None
    capture_probability: Decimal = _D("0.85")
    expected_daily_triggers: Decimal = _D("1.2")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        object.__setattr__(self, "opportunity_id", _strict_identifier(self.opportunity_id, "opportunity_id"))
        object.__setattr__(self, "chain", _strict_identifier(self.chain.lower(), "chain"))
        object.__setattr__(self, "token_jar_id", _strict_identifier(self.token_jar_id, "token_jar_id"))
        object.__setattr__(self, "threshold_uni", _strict_pos_decimal(self.threshold_uni, "threshold_uni"))
        object.__setattr__(self, "uni_spot_price_usd", _strict_pos_decimal(self.uni_spot_price_usd, "uni_spot_price_usd"))
        object.__setattr__(
            self,
            "uni_buy_slippage_bps",
            _strict_bps(self.uni_buy_slippage_bps, "uni_buy_slippage_bps", strict_lt_100pct=True),
        )
        object.__setattr__(
            self,
            "base_release_gas_usd",
            _strict_nonneg_decimal(self.base_release_gas_usd, "base_release_gas_usd"),
        )
        object.__setattr__(
            self,
            "flash_loan_fee_bps",
            _strict_bps(self.flash_loan_fee_bps, "flash_loan_fee_bps", strict_lt_100pct=True),
        )
        if self.jar_fee_accrual_usd_per_hour is not None:
            object.__setattr__(
                self,
                "jar_fee_accrual_usd_per_hour",
                _strict_pos_decimal(self.jar_fee_accrual_usd_per_hour, "jar_fee_accrual_usd_per_hour"),
            )
        object.__setattr__(self, "capture_probability", _strict_share(self.capture_probability, "capture_probability"))
        object.__setattr__(
            self,
            "expected_daily_triggers",
            _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers"),
        )
        object.__setattr__(self, "timestamp_ms", _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS))

        if isinstance(self.balances, (str, bytes)) or not isinstance(self.balances, Sequence):
            raise ValueError("balances must be a non-empty sequence of TokenJarBalance")
        coerced = tuple(_coerce_token_balance(item) for item in self.balances)
        if not coerced:
            raise ValueError("balances must contain at least one TokenJarBalance")
        seen_ids: set[str] = set()
        for tok in coerced:
            if tok.token_id in seen_ids:
                raise ValueError(f"duplicate token_id in TokenJar balances: {tok.token_id!r}")
            seen_ids.add(tok.token_id)
        object.__setattr__(self, "balances", coerced)


@dataclass(frozen=True)
class FirepitTokenEvaluation:
    """Exact per-token unwind evaluation for Firepit.release() subset selection."""

    token_id: str
    symbol: str
    selected: bool
    exclusion_reason: str | None
    spot_value_usd: Decimal
    dex_swap_fee_usd: Decimal
    dex_slippage_usd: Decimal
    token_net_unwind_usd: Decimal
    marginal_swap_gas_usd: Decimal
    net_marginal_contribution_usd: Decimal


@dataclass(frozen=True)
class FirepitReleaseResult:
    """Complete result of Uniswap UNIfication Firepit.release() long-tail optimizer."""

    vertical: str
    opportunity_id: str
    chain: str
    token_jar_id: str
    action: str
    executable: bool
    skip_reason: str | None
    zero_collateral_required: bool
    zero_bp_flash_financing: bool
    total_jar_tokens: int
    selected_token_count: int
    excluded_fee_on_transfer_count: int
    excluded_illiquid_count: int
    excluded_dust_count: int
    excluded_cap_count: int
    selected_token_ids: tuple[str, ...]
    naive_top4_token_ids: tuple[str, ...]
    threshold_uni: Decimal
    uni_burn_spot_usd: Decimal
    uni_buy_slippage_usd: Decimal
    flash_loan_fee_usd: Decimal
    base_release_gas_usd: Decimal
    fixed_release_cost_usd: Decimal
    selected_gross_spot_usd: Decimal
    selected_unwind_cost_usd: Decimal
    selected_net_unwind_usd: Decimal
    selected_marginal_gas_usd: Decimal
    selected_net_contribution_usd: Decimal
    naive_top4_contribution_usd: Decimal
    naive_top4_net_usd: Decimal
    long_tail_basket_net_usd: Decimal
    long_tail_alpha_usd: Decimal
    breakeven_earlier_pct: Decimal
    beats_naive_top4_early_breakeven: bool
    early_trigger_lead_hours: Decimal | None
    gross_profit_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    capture_probability: Decimal
    expected_net_profit_usd: Decimal
    expected_daily_triggers: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None
    token_evaluations: tuple[FirepitTokenEvaluation, ...]


def _coerce_token_balance(raw: TokenJarBalance | Mapping[str, Any]) -> TokenJarBalance:
    if isinstance(raw, TokenJarBalance):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        allowed = set(TokenJarBalance.__dataclass_fields__.keys())
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown TokenJarBalance keys: {sorted(unknown)}")
        return TokenJarBalance(**dict(raw))
    raise ValueError(f"unsupported TokenJarBalance type: {type(raw).__name__}")


def _coerce_firepit(raw: FirepitReleaseOpportunity | Mapping[str, Any]) -> FirepitReleaseOpportunity:
    if isinstance(raw, FirepitReleaseOpportunity):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        allowed = set(FirepitReleaseOpportunity.__dataclass_fields__.keys())
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown FirepitReleaseOpportunity keys: {sorted(unknown)}")
        return FirepitReleaseOpportunity(**dict(raw))
    raise ValueError(f"unsupported FirepitReleaseOpportunity type: {type(raw).__name__}")


def optimize_firepit_release(
    opportunity: FirepitReleaseOpportunity | Mapping[str, Any],
    *,
    config: FirepitConfig | None = None,
    now_ms: int | None = None,
) -> FirepitReleaseResult:
    """Select the optimal safe ERC-20 subset for Uniswap ``Firepit.release()``.

    Excludes fee-on-transfer and illiquid tokens, includes safe tokens strictly
    where ``token_net_unwind_usd > marginal_swap_gas_usd``, and contrasts the
    full safe basket against a naive top-4-token bot to quantify early
    breakeven advantage.
    """
    opp = _coerce_firepit(opportunity)
    cfg = config if config is not None else FirepitConfig()
    if not isinstance(cfg, FirepitConfig):
        raise ValueError("config must be a FirepitConfig instance")

    age_ms, staleness_reason = _check_telemetry_freshness(
        opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms
    )

    with localcontext(_CTX):
        uni_burn_spot = _quant_usd(opp.threshold_uni * opp.uni_spot_price_usd)
        uni_buy_slippage = _quant_usd(uni_burn_spot * (opp.uni_buy_slippage_bps / _BPS))
        uni_total_acquire = uni_burn_spot + uni_buy_slippage
        flash_fee = _quant_usd(uni_total_acquire * (opp.flash_loan_fee_bps / _BPS))
        base_gas = _quant_usd(opp.base_release_gas_usd)
        fixed_release_cost = uni_total_acquire + flash_fee + base_gas

        pre_evals: list[dict[str, Any]] = []
        safe_profitable: list[dict[str, Any]] = []
        excl_fot = 0
        excl_illiquid = 0
        excl_dust = 0

        for tok in opp.balances:
            spot_q = _quant_usd(tok.spot_value_usd)
            fee_q = _quant_usd(spot_q * (tok.dex_swap_fee_bps / _BPS))
            slip_q = _quant_usd(spot_q * (tok.dex_unwind_slippage_bps / _BPS))
            net_unwind = spot_q - fee_q - slip_q
            marg_gas = _quant_usd(tok.marginal_swap_gas_usd)
            net_contrib = net_unwind - marg_gas

            excl_reason: str | None = None
            if tok.fee_on_transfer and tok.illiquid:
                excl_reason = "EXCLUDED_FEE_ON_TRANSFER_AND_ILLIQUID"
                excl_fot += 1
                excl_illiquid += 1
            elif tok.fee_on_transfer:
                excl_reason = "EXCLUDED_FEE_ON_TRANSFER"
                excl_fot += 1
            elif tok.illiquid:
                excl_reason = "EXCLUDED_ILLIQUID"
                excl_illiquid += 1
            elif net_unwind <= marg_gas:
                excl_reason = "EXCLUDED_DUST_BELOW_MARGINAL_GAS"
                excl_dust += 1

            entry = {
                "tok": tok,
                "spot_q": spot_q,
                "fee_q": fee_q,
                "slip_q": slip_q,
                "net_unwind": net_unwind,
                "marg_gas": marg_gas,
                "net_contrib": net_contrib,
                "excl_reason": excl_reason,
            }
            pre_evals.append(entry)
            if excl_reason is None:
                safe_profitable.append(entry)

        # Optimal subset under optional per-tx token cardinality cap
        ranked_profitable = sorted(
            safe_profitable,
            key=lambda e: (-e["net_contrib"], -e["spot_q"], e["tok"].token_id),
        )
        chosen_entries = ranked_profitable[: cfg.max_tokens_per_release]
        chosen_ids = {e["tok"].token_id for e in chosen_entries}
        excl_cap = max(0, len(ranked_profitable) - len(chosen_entries))

        token_evals: list[FirepitTokenEvaluation] = []
        for e in pre_evals:
            tid = e["tok"].token_id
            is_selected = tid in chosen_ids
            reason = e["excl_reason"]
            if not is_selected and reason is None:
                reason = "EXCLUDED_MAX_TOKENS_PER_RELEASE_CAP"
            token_evals.append(
                FirepitTokenEvaluation(
                    token_id=tid,
                    symbol=e["tok"].symbol,
                    selected=is_selected,
                    exclusion_reason=reason,
                    spot_value_usd=e["spot_q"],
                    dex_swap_fee_usd=e["fee_q"],
                    dex_slippage_usd=e["slip_q"],
                    token_net_unwind_usd=e["net_unwind"],
                    marginal_swap_gas_usd=e["marg_gas"],
                    net_marginal_contribution_usd=e["net_contrib"],
                )
            )

        selected_gross_spot = sum((e["spot_q"] for e in chosen_entries), _ZERO)
        selected_unwind_cost = sum((e["fee_q"] + e["slip_q"] for e in chosen_entries), _ZERO)
        selected_net_unwind = selected_gross_spot - selected_unwind_cost
        selected_marginal_gas = sum((e["marg_gas"] for e in chosen_entries), _ZERO)
        selected_net_contrib = selected_net_unwind - selected_marginal_gas

        # Exact additive PnL conservation:
        # gross_profit_usd = selected_gross_spot
        # total_cost_usd = fixed_release_cost + selected_unwind_cost + selected_marginal_gas
        # long_tail_basket_net_usd = gross_profit_usd - total_cost_usd
        #                          == selected_net_contrib - fixed_release_cost
        gross_profit = selected_gross_spot
        total_cost = fixed_release_cost + selected_unwind_cost + selected_marginal_gas
        long_tail_net = gross_profit - total_cost

        # Naive top-4 benchmark: picks only top 4 safe profitable tokens by spot value
        naive_top4_entries = sorted(
            safe_profitable,
            key=lambda e: (-e["spot_q"], e["tok"].token_id),
        )[:4]
        naive_top4_ids = tuple(e["tok"].token_id for e in naive_top4_entries)
        naive_top4_contrib = sum((e["net_contrib"] for e in naive_top4_entries), _ZERO)
        naive_top4_net = naive_top4_contrib - fixed_release_cost
        long_tail_alpha = long_tail_net - naive_top4_net

        # Early breakeven advantage:
        # Scale needed for naive top-4 = fixed_cost / naive_top4_contrib
        # Scale needed for full basket = fixed_cost / selected_net_contrib
        # Fractional reduction = (scale_top4 - scale_full) / scale_top4
        #                      = 1 - (naive_top4_contrib / selected_net_contrib)
        if selected_net_contrib > _ZERO and naive_top4_contrib > _ZERO:
            breakeven_earlier_pct = ((_ONE - (naive_top4_contrib / selected_net_contrib)) * _HUNDRED)
            if breakeven_earlier_pct < _ZERO:
                breakeven_earlier_pct = _ZERO
        elif selected_net_contrib > _ZERO and naive_top4_contrib == _ZERO:
            breakeven_earlier_pct = _HUNDRED
        else:
            breakeven_earlier_pct = _ZERO

        beats_early = (long_tail_net > _ZERO) and (naive_top4_net <= _ZERO)

        early_lead_hours: Decimal | None = None
        if opp.jar_fee_accrual_usd_per_hour is not None and long_tail_alpha > _ZERO:
            early_lead_hours = long_tail_alpha / opp.jar_fee_accrual_usd_per_hour

        skip_reason: str | None = staleness_reason
        if skip_reason is None:
            if not chosen_entries:
                skip_reason = "NO_SAFE_PROFITABLE_TOKENS_IN_JAR"
            elif long_tail_net <= _ZERO:
                skip_reason = "BASKET_BELOW_UNI_BURN_BREAKEVEN"
            elif long_tail_net < cfg.min_net_profit_usd:
                skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"

        executable = skip_reason is None
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = long_tail_net if executable else _ZERO
        exp_net = _quant_usd(exec_net * opp.capture_probability)
        daily_ev = _quant_usd(exp_net * opp.expected_daily_triggers)

        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(opp.chain, _ONE)
        early_mult = cfg.early_breakeven_priority_multiplier if beats_early else _ONE
        priority_score = (exp_net * chain_mult * early_mult) if executable else _ZERO

    return FirepitReleaseResult(
        vertical=VERTICAL_FIREPIT,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        token_jar_id=opp.token_jar_id,
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        zero_bp_flash_financing=(opp.flash_loan_fee_bps == _ZERO),
        total_jar_tokens=len(opp.balances),
        selected_token_count=len(chosen_entries),
        excluded_fee_on_transfer_count=excl_fot,
        excluded_illiquid_count=excl_illiquid,
        excluded_dust_count=excl_dust,
        excluded_cap_count=excl_cap,
        selected_token_ids=tuple(e["tok"].token_id for e in chosen_entries),
        naive_top4_token_ids=naive_top4_ids,
        threshold_uni=opp.threshold_uni,
        uni_burn_spot_usd=uni_burn_spot,
        uni_buy_slippage_usd=uni_buy_slippage,
        flash_loan_fee_usd=flash_fee,
        base_release_gas_usd=base_gas,
        fixed_release_cost_usd=fixed_release_cost,
        selected_gross_spot_usd=selected_gross_spot,
        selected_unwind_cost_usd=selected_unwind_cost,
        selected_net_unwind_usd=selected_net_unwind,
        selected_marginal_gas_usd=selected_marginal_gas,
        selected_net_contribution_usd=selected_net_contrib,
        naive_top4_contribution_usd=naive_top4_contrib,
        naive_top4_net_usd=naive_top4_net,
        long_tail_basket_net_usd=long_tail_net,
        long_tail_alpha_usd=long_tail_alpha,
        breakeven_earlier_pct=breakeven_earlier_pct,
        beats_naive_top4_early_breakeven=beats_early,
        early_trigger_lead_hours=early_lead_hours,
        gross_profit_usd=gross_profit,
        total_cost_usd=total_cost,
        raw_net_profit_usd=long_tail_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        capture_probability=opp.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=opp.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
        token_evaluations=tuple(token_evals),
    )


# ---------------------------------------------------------------------------
# Mechanism 2: Morpho Blue Opt-In PreLiquidation + AdaptiveCurveIRM Predictor
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MorphoPreLiqConfig:
    """Configuration for Morpho Blue PreLiquidation + AdaptiveCurveIRM engine."""

    min_net_profit_usd: Decimal = _D("5.00")
    max_telemetry_age_ms: int = 15_000
    target_utilization: Decimal = IRM_TARGET_UTILIZATION
    curve_steepness: Decimal = IRM_CURVE_STEEPNESS
    adjustment_speed_per_year: Decimal = IRM_ADJUSTMENT_SPEED_PER_YEAR
    min_rate_at_target_apr: Decimal = IRM_MIN_RATE_AT_TARGET_APR
    max_rate_at_target_apr: Decimal = IRM_MAX_RATE_AT_TARGET_APR
    exclusive_window_priority_multiplier: Decimal = _D("1.40")

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_net_profit_usd", _strict_pos_decimal(self.min_net_profit_usd, "min_net_profit_usd"))
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        object.__setattr__(self, "target_utilization", _strict_open_unit_decimal(self.target_utilization, "target_utilization"))
        steep = _strict_decimal(self.curve_steepness, "curve_steepness")
        if steep <= _ONE:
            raise ValueError("curve_steepness must be > 1")
        object.__setattr__(self, "curve_steepness", steep)
        object.__setattr__(
            self,
            "adjustment_speed_per_year",
            _strict_pos_decimal(self.adjustment_speed_per_year, "adjustment_speed_per_year"),
        )
        min_r = _strict_pos_decimal(self.min_rate_at_target_apr, "min_rate_at_target_apr")
        max_r = _strict_pos_decimal(self.max_rate_at_target_apr, "max_rate_at_target_apr")
        if min_r >= max_r:
            raise ValueError("min_rate_at_target_apr must be < max_rate_at_target_apr")
        object.__setattr__(self, "min_rate_at_target_apr", min_r)
        object.__setattr__(self, "max_rate_at_target_apr", max_r)
        object.__setattr__(
            self,
            "exclusive_window_priority_multiplier",
            _strict_pos_decimal(self.exclusive_window_priority_multiplier, "exclusive_window_priority_multiplier"),
        )


@dataclass(frozen=True)
class MorphoPreLiqOpportunity:
    """Morpho Blue borrower position with optional PreLiquidation + IRM state."""

    opportunity_id: str
    chain: str
    market_id: str
    borrower_id: str
    collateral_value_usd: Decimal
    debt_value_usd: Decimal
    lltv: Decimal
    pre_lltv: Decimal
    pre_lcf1: Decimal
    pre_lcf2: Decimal
    pre_lif1: Decimal
    pre_lif2: Decimal
    utilization: Decimal
    rate_at_target_apr: Decimal
    block_time_s: Decimal
    dex_swap_fee_bps: Decimal
    dex_slippage_bps: Decimal
    gas_cost_usd: Decimal
    opted_in_preliquidation: bool = True
    flash_loan_fee_bps: Decimal = _ZERO  # 0 bp via onPreLiquidate callback!
    capture_probability: Decimal = _D("0.88")
    expected_daily_triggers: Decimal = _D("2.5")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        object.__setattr__(self, "opportunity_id", _strict_identifier(self.opportunity_id, "opportunity_id"))
        object.__setattr__(self, "chain", _strict_identifier(self.chain.lower(), "chain"))
        object.__setattr__(self, "market_id", _strict_identifier(self.market_id, "market_id"))
        object.__setattr__(self, "borrower_id", _strict_identifier(self.borrower_id, "borrower_id"))
        object.__setattr__(self, "collateral_value_usd", _strict_pos_decimal(self.collateral_value_usd, "collateral_value_usd"))
        object.__setattr__(self, "debt_value_usd", _strict_pos_decimal(self.debt_value_usd, "debt_value_usd"))

        lltv = _strict_open_unit_decimal(self.lltv, "lltv")
        pre_lltv = _strict_open_unit_decimal(self.pre_lltv, "pre_lltv")
        if pre_lltv >= lltv:
            raise ValueError(f"pre_lltv ({pre_lltv}) must be strictly < lltv ({lltv})")
        object.__setattr__(self, "lltv", lltv)
        object.__setattr__(self, "pre_lltv", pre_lltv)

        lcf1 = _strict_share(self.pre_lcf1, "pre_lcf1")
        lcf2 = _strict_share(self.pre_lcf2, "pre_lcf2")
        if lcf1 <= _ZERO or lcf1 > lcf2:
            raise ValueError("pre_lcf1 and pre_lcf2 must satisfy 0 < pre_lcf1 <= pre_lcf2 <= 1")
        object.__setattr__(self, "pre_lcf1", lcf1)
        object.__setattr__(self, "pre_lcf2", lcf2)

        lif1 = _strict_decimal(self.pre_lif1, "pre_lif1")
        lif2 = _strict_decimal(self.pre_lif2, "pre_lif2")
        with localcontext(_CTX):
            max_allowed_lif = _ONE / pre_lltv
            if lif1 < _ONE or lif1 > lif2 or lif2 > max_allowed_lif:
                raise ValueError(
                    f"pre_lif1 and pre_lif2 must satisfy 1 <= pre_lif1 <= pre_lif2 <= 1/pre_lltv ({max_allowed_lif})"
                )
        object.__setattr__(self, "pre_lif1", lif1)
        object.__setattr__(self, "pre_lif2", lif2)

        object.__setattr__(self, "utilization", _strict_share(self.utilization, "utilization"))
        object.__setattr__(self, "rate_at_target_apr", _strict_pos_decimal(self.rate_at_target_apr, "rate_at_target_apr"))
        object.__setattr__(self, "block_time_s", _strict_pos_decimal(self.block_time_s, "block_time_s"))

        swap_bps = _strict_bps(self.dex_swap_fee_bps, "dex_swap_fee_bps", strict_lt_100pct=True)
        slip_bps = _strict_bps(self.dex_slippage_bps, "dex_slippage_bps", strict_lt_100pct=True)
        flash_bps = _strict_bps(self.flash_loan_fee_bps, "flash_loan_fee_bps", strict_lt_100pct=True)
        with localcontext(_CTX):
            if swap_bps + slip_bps + flash_bps >= _BPS:
                raise ValueError("dex_swap_fee_bps + dex_slippage_bps + flash_loan_fee_bps must be < 10000 bps")
        object.__setattr__(self, "dex_swap_fee_bps", swap_bps)
        object.__setattr__(self, "dex_slippage_bps", slip_bps)
        object.__setattr__(self, "flash_loan_fee_bps", flash_bps)

        object.__setattr__(self, "gas_cost_usd", _strict_nonneg_decimal(self.gas_cost_usd, "gas_cost_usd"))
        object.__setattr__(
            self,
            "opted_in_preliquidation",
            _strict_bool(self.opted_in_preliquidation, "opted_in_preliquidation"),
        )
        object.__setattr__(self, "capture_probability", _strict_share(self.capture_probability, "capture_probability"))
        object.__setattr__(
            self,
            "expected_daily_triggers",
            _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers"),
        )
        object.__setattr__(self, "timestamp_ms", _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS))


@dataclass(frozen=True)
class MorphoPreLiqResult:
    """Result of Morpho Blue PreLiquidation & AdaptiveCurveIRM breach evaluation."""

    vertical: str
    opportunity_id: str
    chain: str
    market_id: str
    borrower_id: str
    zone: str
    action: str
    executable: bool
    skip_reason: str | None
    zero_collateral_required: bool
    on_preliquidate_zero_flash: bool
    opted_in_preliquidation: bool
    fires_before_standard_hf_breach: bool
    standard_liquidatable: bool
    ltv: Decimal
    health_factor: Decimal
    pre_lltv: Decimal
    lltv: Decimal
    ramp_progress: Decimal
    effective_pre_lcf: Decimal
    effective_pre_lif: Decimal
    utilization: Decimal
    irm_accelerating: bool
    irm_curve_multiplier: Decimal
    instant_borrow_apr: Decimal
    blocks_until_pre_lltv: int
    seconds_until_pre_lltv: Decimal
    static_apr_blocks_until_pre_lltv: int
    irm_pull_forward_pre_lltv_blocks: int
    blocks_until_hard_lltv: int
    seconds_until_hard_lltv: Decimal
    static_apr_blocks_until_hard_lltv: int
    irm_pull_forward_hard_lltv_blocks: int
    repay_usd: Decimal
    seized_collateral_usd: Decimal
    gross_profit_usd: Decimal
    dex_swap_cost_usd: Decimal
    flash_loan_fee_usd: Decimal
    gas_cost_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    capture_probability: Decimal
    expected_net_profit_usd: Decimal
    expected_daily_triggers: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None


def _irm_err_and_curve(
    utilization: Decimal,
    target_utilization: Decimal,
    curve_steepness: Decimal,
) -> tuple[Decimal, Decimal]:
    """Compute Morpho AdaptiveCurveIRM normalized utilization error and curve multiplier."""
    with localcontext(_CTX):
        if utilization > target_utilization:
            err = (utilization - target_utilization) / (_ONE - target_utilization)
            curve = _ONE + (curve_steepness - _ONE) * err
        elif utilization < target_utilization:
            err = (utilization - target_utilization) / target_utilization
            curve = _ONE + (_ONE - (_ONE / curve_steepness)) * err
        else:
            err = _ZERO
            curve = _ONE
        return err, curve


def _adaptive_irm_integral(
    rate_at_target_0: Decimal,
    curve: Decimal,
    k_adj: Decimal,
    t_years: Decimal,
    min_rate_at_target: Decimal,
    max_rate_at_target: Decimal,
) -> Decimal:
    """Exact cumulative borrow-rate integral ``I(t) = int_0^t r(s) ds`` for Morpho AdaptiveCurveIRM."""
    with localcontext(_CTX):
        if t_years <= _ZERO:
            return _ZERO
        r_t0 = min(max(rate_at_target_0, min_rate_at_target), max_rate_at_target)
        r0 = curve * r_t0
        if k_adj == _ZERO:
            return r0 * t_years
        if k_adj > _ZERO:
            if r_t0 >= max_rate_at_target:
                return curve * max_rate_at_target * t_years
            t_sat = (max_rate_at_target / r_t0).ln() / k_adj
            if t_years <= t_sat:
                return (r0 / k_adj) * ((k_adj * t_years).exp() - _ONE)
            i_sat = (curve / k_adj) * (max_rate_at_target - r_t0)
            return i_sat + (curve * max_rate_at_target) * (t_years - t_sat)
        # k_adj < 0 (rate deceleration toward min_rate_at_target)
        if r_t0 <= min_rate_at_target:
            return curve * min_rate_at_target * t_years
        t_floor = (min_rate_at_target / r_t0).ln() / k_adj
        if t_years <= t_floor:
            return (r0 / k_adj) * ((k_adj * t_years).exp() - _ONE)
        i_floor = (curve / k_adj) * (min_rate_at_target - r_t0)
        return i_floor + (curve * min_rate_at_target) * (t_years - t_floor)


def predict_adaptive_irm_breach_blocks(
    current_ltv: Decimal,
    target_ltv: Decimal,
    utilization: Decimal,
    rate_at_target_apr: Decimal,
    block_time_s: Decimal,
    *,
    config: MorphoPreLiqConfig | None = None,
) -> dict[str, Any]:
    """Solve exact closed-form ``AdaptiveCurveIRM`` time & integer blocks to reach ``target_ltv``.

    Models debt growth ``D(t) = D(0) * exp(int_0^t r(s) ds)`` under Morpho's
    piecewise-exponential ``AdaptiveCurveIRM`` with utilization ``> 90%``
    rate acceleration, and contrasts it against a naive constant-APR model.
    """
    cfg = config if config is not None else MorphoPreLiqConfig()
    if not isinstance(cfg, MorphoPreLiqConfig):
        raise ValueError("config must be a MorphoPreLiqConfig instance")
    cur = _strict_pos_decimal(current_ltv, "current_ltv")
    tgt = _strict_pos_decimal(target_ltv, "target_ltv")
    util = _strict_share(utilization, "utilization")
    r_t_raw = _strict_pos_decimal(rate_at_target_apr, "rate_at_target_apr")
    bt = _strict_pos_decimal(block_time_s, "block_time_s")

    with localcontext(_CTX):
        err, curve = _irm_err_and_curve(util, cfg.target_utilization, cfg.curve_steepness)
        r_t0 = min(max(r_t_raw, cfg.min_rate_at_target_apr), cfg.max_rate_at_target_apr)
        r0 = curve * r_t0
        k_adj = cfg.adjustment_speed_per_year * err

        if cur >= tgt:
            return {
                "blocks": 0,
                "seconds": _ZERO,
                "static_blocks": 0,
                "static_seconds": _ZERO,
                "pull_forward_blocks": 0,
                "instant_borrow_apr": r0,
                "irm_curve_multiplier": curve,
                "irm_accelerating": util > cfg.target_utilization,
            }

        # Exact log-growth required: D(t) / D(0) = tgt / cur => I(t) = ln(tgt / cur)
        target_integral = (tgt / cur).ln()

        # Naive constant-APR time (ignoring AdaptiveCurveIRM drift)
        t_static_years = target_integral / r0
        sec_static = t_static_years * _SECONDS_PER_YEAR
        blocks_static = int((sec_static / bt).to_integral_value(rounding=ROUND_CEILING))

        # Exact closed-form inversion of AdaptiveCurveIRM integral I(t) = target_integral
        if k_adj == _ZERO:
            t_exact_years = t_static_years
        elif k_adj > _ZERO:
            if r_t0 >= cfg.max_rate_at_target_apr:
                t_exact_years = target_integral / (curve * cfg.max_rate_at_target_apr)
            else:
                i_sat = (curve / k_adj) * (cfg.max_rate_at_target_apr - r_t0)
                if target_integral <= i_sat:
                    t_exact_years = (_ONE + (target_integral * k_adj) / r0).ln() / k_adj
                else:
                    t_sat = (cfg.max_rate_at_target_apr / r_t0).ln() / k_adj
                    t_exact_years = t_sat + (target_integral - i_sat) / (curve * cfg.max_rate_at_target_apr)
        else:
            if r_t0 <= cfg.min_rate_at_target_apr:
                t_exact_years = target_integral / (curve * cfg.min_rate_at_target_apr)
            else:
                i_floor = (curve / k_adj) * (cfg.min_rate_at_target_apr - r_t0)
                if target_integral <= i_floor:
                    t_exact_years = (_ONE + (target_integral * k_adj) / r0).ln() / k_adj
                else:
                    t_floor = (cfg.min_rate_at_target_apr / r_t0).ln() / k_adj
                    t_exact_years = t_floor + (target_integral - i_floor) / (curve * cfg.min_rate_at_target_apr)

        sec_exact = t_exact_years * _SECONDS_PER_YEAR
        blocks_exact = int((sec_exact / bt).to_integral_value(rounding=ROUND_CEILING))

        return {
            "blocks": blocks_exact,
            "seconds": sec_exact,
            "static_blocks": blocks_static,
            "static_seconds": sec_static,
            "pull_forward_blocks": blocks_static - blocks_exact,
            "instant_borrow_apr": r0,
            "irm_curve_multiplier": curve,
            "irm_accelerating": util > cfg.target_utilization,
        }


def _coerce_morpho(raw: MorphoPreLiqOpportunity | Mapping[str, Any]) -> MorphoPreLiqOpportunity:
    if isinstance(raw, MorphoPreLiqOpportunity):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        allowed = set(MorphoPreLiqOpportunity.__dataclass_fields__.keys())
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown MorphoPreLiqOpportunity keys: {sorted(unknown)}")
        return MorphoPreLiqOpportunity(**dict(raw))
    raise ValueError(f"unsupported MorphoPreLiqOpportunity type: {type(raw).__name__}")


def evaluate_morpho_preliq_and_irm_cliff(
    opportunity: MorphoPreLiqOpportunity | Mapping[str, Any],
    *,
    config: MorphoPreLiqConfig | None = None,
    now_ms: int | None = None,
) -> MorphoPreLiqResult:
    """Evaluate Morpho Blue opt-in ``PreLiquidation`` + ``AdaptiveCurveIRM`` cliff timing."""
    opp = _coerce_morpho(opportunity)
    cfg = config if config is not None else MorphoPreLiqConfig()
    if not isinstance(cfg, MorphoPreLiqConfig):
        raise ValueError("config must be a MorphoPreLiqConfig instance")

    age_ms, staleness_reason = _check_telemetry_freshness(
        opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms
    )

    with localcontext(_CTX):
        ltv = opp.debt_value_usd / opp.collateral_value_usd
        hf = (opp.collateral_value_usd * opp.lltv) / opp.debt_value_usd

        pre_pred = predict_adaptive_irm_breach_blocks(
            ltv, opp.pre_lltv, opp.utilization, opp.rate_at_target_apr, opp.block_time_s, config=cfg
        )
        hard_pred = predict_adaptive_irm_breach_blocks(
            ltv, opp.lltv, opp.utilization, opp.rate_at_target_apr, opp.block_time_s, config=cfg
        )

        standard_liquidatable = ltv >= opp.lltv  # equivalently HF <= 1.0

        if ltv <= opp.pre_lltv:
            zone = MORPHO_ZONE_SAFE
            ramp_progress = _ZERO
            eff_lcf = _ZERO
            eff_lif = opp.pre_lif1
            repay_usd = _ZERO
            seized_usd = _ZERO
            gross_profit = _ZERO
            dex_cost = _ZERO
            flash_fee = _ZERO
            gas_usd = _ZERO
            total_cost = _ZERO
            raw_net = _ZERO
            skip_reason = staleness_reason or "BELOW_PRE_LLTV_NOT_YET_PRELIQUIDATABLE"
        elif ltv >= opp.lltv:
            zone = MORPHO_ZONE_HARD_LLTV
            ramp_progress = _ONE
            eff_lcf = opp.pre_lcf2
            eff_lif = opp.pre_lif2
            repay_usd = _ZERO
            seized_usd = _ZERO
            gross_profit = _ZERO
            dex_cost = _ZERO
            flash_fee = _ZERO
            gas_usd = _ZERO
            total_cost = _ZERO
            raw_net = _ZERO
            skip_reason = staleness_reason or "HARD_LLTV_BREACHED_STANDARD_LIQ_ZONE"
        else:
            # Strict PreLiquidation exclusive zone: pre_lltv < ltv < lltv => HF > 1.0!
            zone = MORPHO_ZONE_PRELIQ_EXCLUSIVE
            ramp_progress = (ltv - opp.pre_lltv) / (opp.lltv - opp.pre_lltv)
            eff_lcf = opp.pre_lcf1 + ramp_progress * (opp.pre_lcf2 - opp.pre_lcf1)
            eff_lif = opp.pre_lif1 + ramp_progress * (opp.pre_lif2 - opp.pre_lif1)

            desired_repay = opp.debt_value_usd * eff_lcf
            desired_seized = desired_repay * eff_lif
            if desired_seized > opp.collateral_value_usd:
                seized_usd = _quant_usd(opp.collateral_value_usd)
                repay_usd = _quant_usd(seized_usd / eff_lif)
            else:
                repay_usd = _quant_usd(desired_repay)
                seized_usd = _quant_usd(repay_usd * eff_lif)

            gross_profit = seized_usd - repay_usd
            dex_rate = (opp.dex_swap_fee_bps + opp.dex_slippage_bps) / _BPS
            dex_cost = _quant_usd(seized_usd * dex_rate)
            flash_fee = _quant_usd(repay_usd * (opp.flash_loan_fee_bps / _BPS))
            gas_usd = _quant_usd(opp.gas_cost_usd)
            total_cost = dex_cost + flash_fee + gas_usd
            raw_net = gross_profit - total_cost

            if staleness_reason is not None:
                skip_reason = staleness_reason
            elif not opp.opted_in_preliquidation:
                skip_reason = "BORROWER_NOT_OPTED_IN_PRELIQ"
            elif raw_net <= _ZERO:
                skip_reason = "PRELIQ_BONUS_BELOW_COSTS"
            elif raw_net < cfg.min_net_profit_usd:
                skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
            else:
                skip_reason = None

        executable = skip_reason is None
        fires_before_std = executable and (hf > _ONE) and (not standard_liquidatable)
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = _quant_usd(exec_net * opp.capture_probability)
        daily_ev = _quant_usd(exp_net * opp.expected_daily_triggers)

        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(opp.chain, _ONE)
        excl_mult = cfg.exclusive_window_priority_multiplier if fires_before_std else _ONE
        priority_score = (exp_net * chain_mult * excl_mult) if executable else _ZERO

    return MorphoPreLiqResult(
        vertical=VERTICAL_MORPHO_PRELIQ,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        market_id=opp.market_id,
        borrower_id=opp.borrower_id,
        zone=zone,
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        on_preliquidate_zero_flash=(opp.flash_loan_fee_bps == _ZERO),
        opted_in_preliquidation=opp.opted_in_preliquidation,
        fires_before_standard_hf_breach=fires_before_std,
        standard_liquidatable=standard_liquidatable,
        ltv=ltv,
        health_factor=hf,
        pre_lltv=opp.pre_lltv,
        lltv=opp.lltv,
        ramp_progress=ramp_progress,
        effective_pre_lcf=eff_lcf,
        effective_pre_lif=eff_lif,
        utilization=opp.utilization,
        irm_accelerating=bool(pre_pred["irm_accelerating"]),
        irm_curve_multiplier=pre_pred["irm_curve_multiplier"],
        instant_borrow_apr=pre_pred["instant_borrow_apr"],
        blocks_until_pre_lltv=int(pre_pred["blocks"]),
        seconds_until_pre_lltv=pre_pred["seconds"],
        static_apr_blocks_until_pre_lltv=int(pre_pred["static_blocks"]),
        irm_pull_forward_pre_lltv_blocks=int(pre_pred["pull_forward_blocks"]),
        blocks_until_hard_lltv=int(hard_pred["blocks"]),
        seconds_until_hard_lltv=hard_pred["seconds"],
        static_apr_blocks_until_hard_lltv=int(hard_pred["static_blocks"]),
        irm_pull_forward_hard_lltv_blocks=int(hard_pred["pull_forward_blocks"]),
        repay_usd=repay_usd,
        seized_collateral_usd=seized_usd,
        gross_profit_usd=gross_profit,
        dex_swap_cost_usd=dex_cost,
        flash_loan_fee_usd=flash_fee,
        gas_cost_usd=gas_usd,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        capture_probability=opp.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=opp.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


# ---------------------------------------------------------------------------
# Mechanism 3: Euler V2 EVault 256-SubAccount Reverse-Dutch EVC.batch Liquidator
# ---------------------------------------------------------------------------


def derive_evc_sub_account(owner_address: str, sub_account_id: int) -> str:
    """Compute exact Euler V2 EVC virtual sub-account ``owner ^ sub_account_id``."""
    owner = _strict_evm_address(owner_address, "owner_address")
    sub_id = _strict_int(sub_account_id, "sub_account_id", EVC_MIN_SUB_ACCOUNT_ID, EVC_MAX_SUB_ACCOUNT_ID)
    owner_int = int(owner, 16)
    sub_int = owner_int ^ sub_id
    return f"0x{sub_int:040x}"


@dataclass(frozen=True)
class EulerEvcConfig:
    """Configuration for Euler V2 EVault 256-SubAccount EVC.batch liquidations."""

    min_net_profit_usd: Decimal = _D("5.00")
    max_telemetry_age_ms: int = 15_000
    nonzero_subaccount_priority_multiplier: Decimal = _D("1.30")

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_net_profit_usd", _strict_pos_decimal(self.min_net_profit_usd, "min_net_profit_usd"))
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        object.__setattr__(
            self,
            "nonzero_subaccount_priority_multiplier",
            _strict_pos_decimal(self.nonzero_subaccount_priority_multiplier, "nonzero_subaccount_priority_multiplier"),
        )


@dataclass(frozen=True)
class EulerEvcLiquidationOpportunity:
    """Euler V2 EVault position on an EVC virtual sub-account (``sub_id in 0..255``)."""

    opportunity_id: str
    chain: str
    evault_id: str
    owner_address: str
    sub_account_id: int
    collateral_value_usd: Decimal
    debt_value_usd: Decimal
    liquidation_ltv: Decimal
    max_discount: Decimal
    liquidation_cool_off_s: Decimal
    last_status_check_ms: int
    dex_swap_fee_bps: Decimal
    dex_slippage_bps: Decimal
    gas_cost_usd: Decimal
    close_factor: Decimal = _ONE
    evc_batch_flash_fee_bps: Decimal = _ZERO  # 0 bp via EVC.batch deferred liquidity!
    capture_probability: Decimal = _D("0.82")
    expected_daily_triggers: Decimal = _D("2.0")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        object.__setattr__(self, "opportunity_id", _strict_identifier(self.opportunity_id, "opportunity_id"))
        object.__setattr__(self, "chain", _strict_identifier(self.chain.lower(), "chain"))
        object.__setattr__(self, "evault_id", _strict_identifier(self.evault_id, "evault_id"))
        object.__setattr__(self, "owner_address", _strict_evm_address(self.owner_address, "owner_address"))
        object.__setattr__(
            self,
            "sub_account_id",
            _strict_int(self.sub_account_id, "sub_account_id", EVC_MIN_SUB_ACCOUNT_ID, EVC_MAX_SUB_ACCOUNT_ID),
        )
        object.__setattr__(
            self,
            "collateral_value_usd",
            _strict_nonneg_decimal(self.collateral_value_usd, "collateral_value_usd"),
        )
        object.__setattr__(self, "debt_value_usd", _strict_pos_decimal(self.debt_value_usd, "debt_value_usd"))
        object.__setattr__(self, "liquidation_ltv", _strict_open_unit_decimal(self.liquidation_ltv, "liquidation_ltv"))
        object.__setattr__(self, "max_discount", _strict_open_unit_decimal(self.max_discount, "max_discount"))
        object.__setattr__(
            self,
            "liquidation_cool_off_s",
            _strict_nonneg_decimal(self.liquidation_cool_off_s, "liquidation_cool_off_s"),
        )
        object.__setattr__(
            self,
            "last_status_check_ms",
            _strict_int(self.last_status_check_ms, "last_status_check_ms", 0, _MAX_EPOCH_MS),
        )
        cf = _strict_share(self.close_factor, "close_factor")
        if cf <= _ZERO:
            raise ValueError("close_factor must be strictly positive in (0, 1]")
        object.__setattr__(self, "close_factor", cf)

        swap_bps = _strict_bps(self.dex_swap_fee_bps, "dex_swap_fee_bps", strict_lt_100pct=True)
        slip_bps = _strict_bps(self.dex_slippage_bps, "dex_slippage_bps", strict_lt_100pct=True)
        flash_bps = _strict_bps(self.evc_batch_flash_fee_bps, "evc_batch_flash_fee_bps", strict_lt_100pct=True)
        with localcontext(_CTX):
            if swap_bps + slip_bps + flash_bps >= _BPS:
                raise ValueError("dex_swap_fee_bps + dex_slippage_bps + evc_batch_flash_fee_bps must be < 10000 bps")
        object.__setattr__(self, "dex_swap_fee_bps", swap_bps)
        object.__setattr__(self, "dex_slippage_bps", slip_bps)
        object.__setattr__(self, "evc_batch_flash_fee_bps", flash_bps)

        object.__setattr__(self, "gas_cost_usd", _strict_nonneg_decimal(self.gas_cost_usd, "gas_cost_usd"))
        object.__setattr__(self, "capture_probability", _strict_share(self.capture_probability, "capture_probability"))
        object.__setattr__(
            self,
            "expected_daily_triggers",
            _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers"),
        )
        object.__setattr__(self, "timestamp_ms", _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS))


@dataclass(frozen=True)
class EulerEvcLiquidationResult:
    """Result of Euler V2 EVault 256-SubAccount reverse-Dutch EVC.batch evaluation."""

    vertical: str
    opportunity_id: str
    chain: str
    evault_id: str
    sub_account_id: int
    is_non_zero_sub_account: bool
    owner_prefix_sha256: str
    owner_masked: str
    virtual_sub_account_masked: str
    action: str
    executable: bool
    skip_reason: str | None
    zero_collateral_required: bool
    evc_batch_zero_bp_deferred_liquidity: bool
    health_factor: Decimal
    max_discount: Decimal
    reverse_dutch_discount: Decimal
    reverse_dutch_discount_bps: Decimal
    breakeven_health_factor: Decimal | None
    liquidation_cool_off_s: Decimal
    cool_off_elapsed_s: Decimal
    cool_off_remaining_s: Decimal
    cool_off_cleared: bool
    repay_usd: Decimal
    seized_collateral_usd: Decimal
    gross_profit_usd: Decimal
    dex_swap_cost_usd: Decimal
    evc_batch_flash_fee_usd: Decimal
    gas_cost_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    capture_probability: Decimal
    expected_net_profit_usd: Decimal
    expected_daily_triggers: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None


def _coerce_euler_evc(raw: EulerEvcLiquidationOpportunity | Mapping[str, Any]) -> EulerEvcLiquidationOpportunity:
    if isinstance(raw, EulerEvcLiquidationOpportunity):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        allowed = set(EulerEvcLiquidationOpportunity.__dataclass_fields__.keys())
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown EulerEvcLiquidationOpportunity keys: {sorted(unknown)}")
        return EulerEvcLiquidationOpportunity(**dict(raw))
    raise ValueError(f"unsupported EulerEvcLiquidationOpportunity type: {type(raw).__name__}")


def evaluate_euler_evc_liquidation(
    opportunity: EulerEvcLiquidationOpportunity | Mapping[str, Any],
    *,
    config: EulerEvcConfig | None = None,
    now_ms: int | None = None,
) -> EulerEvcLiquidationResult:
    """Evaluate Euler V2 EVault 256-sub-account reverse-Dutch ``EVC.batch`` liquidation."""
    opp = _coerce_euler_evc(opportunity)
    cfg = config if config is not None else EulerEvcConfig()
    if not isinstance(cfg, EulerEvcConfig):
        raise ValueError("config must be an EulerEvcConfig instance")

    eval_clock_ms = opp.timestamp_ms if now_ms is None else _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    age_ms, staleness_reason = _check_telemetry_freshness(
        opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms
    )

    virtual_sub_addr = derive_evc_sub_account(opp.owner_address, opp.sub_account_id)
    owner_prefix_int = int(opp.owner_address, 16) >> 8
    owner_prefix_sha256 = hashlib.sha256(f"{owner_prefix_int:038x}".encode("ascii")).hexdigest()[:16]
    owner_masked = redact_sensitive_str(opp.owner_address)
    virtual_sub_masked = redact_sensitive_str(virtual_sub_addr)
    is_non_zero = opp.sub_account_id != 0

    with localcontext(_CTX):
        hf = (opp.collateral_value_usd * opp.liquidation_ltv) / opp.debt_value_usd

        # Enforce liquidation_cool_off_s fail-closed
        cool_off_future = opp.last_status_check_ms > eval_clock_ms
        if cool_off_future:
            elapsed_s = _ZERO
            remaining_s = opp.liquidation_cool_off_s
            cool_off_cleared = False
        else:
            elapsed_ms = _D(eval_clock_ms - opp.last_status_check_ms)
            elapsed_s = elapsed_ms / _MS_PER_SECOND
            remaining_s = max(_ZERO, opp.liquidation_cool_off_s - elapsed_s)
            cool_off_cleared = elapsed_s >= opp.liquidation_cool_off_s

        # Euler V2 (EVK) exact reverse-Dutch discount: min(1 - HF, max_discount)
        if hf < _ONE:
            raw_discount = _ONE - hf
            discount = min(opp.max_discount, raw_discount)
        else:
            discount = _ZERO
        discount_bps = discount * _BPS

        # Estimate breakeven HF where discount clears DEX swap cost + fixed gas + min profit hurdle
        dex_rate = (opp.dex_swap_fee_bps + opp.dex_slippage_bps) / _BPS
        flash_rate = opp.evc_batch_flash_fee_bps / _BPS
        ref_seized = min(opp.collateral_value_usd, opp.debt_value_usd * opp.close_factor)
        if ref_seized > _ZERO:
            req_discount = dex_rate + flash_rate + (opp.gas_cost_usd + cfg.min_net_profit_usd) / ref_seized
            if req_discount <= opp.max_discount:
                # discount(HF) = 1 - HF  =>  breakeven HF = 1 - required discount
                breakeven_hf: Decimal | None = max(_ZERO, _ONE - req_discount)
            else:
                breakeven_hf = None
        else:
            breakeven_hf = None

        if hf >= _ONE or opp.collateral_value_usd == _ZERO:
            repay_usd = _ZERO
            seized_usd = _ZERO
            gross_profit = _ZERO
            dex_cost = _ZERO
            flash_fee = _ZERO
            gas_usd = _ZERO
            total_cost = _ZERO
            raw_net = _ZERO
            if staleness_reason is not None:
                skip_reason: str | None = staleness_reason
            elif cool_off_future:
                skip_reason = "FUTURE_STATUS_CHECK_TIMESTAMP"
            elif hf >= _ONE:
                skip_reason = "ACCOUNT_HEALTHY_HF_GE_1"
            else:
                skip_reason = "ZERO_COLLATERAL_BAD_DEBT"
        else:
            max_repay = opp.debt_value_usd * opp.close_factor
            desired_seized = max_repay / (_ONE - discount)
            if desired_seized > opp.collateral_value_usd:
                seized_usd = _quant_usd(opp.collateral_value_usd)
                repay_usd = _quant_usd(seized_usd * (_ONE - discount))
            else:
                seized_usd = _quant_usd(desired_seized)
                repay_usd = _quant_usd(seized_usd * (_ONE - discount))

            gross_profit = seized_usd - repay_usd
            dex_cost = _quant_usd(seized_usd * dex_rate)
            flash_fee = _quant_usd(repay_usd * flash_rate)
            gas_usd = _quant_usd(opp.gas_cost_usd)
            total_cost = dex_cost + flash_fee + gas_usd
            raw_net = gross_profit - total_cost

            if staleness_reason is not None:
                skip_reason = staleness_reason
            elif cool_off_future:
                skip_reason = "FUTURE_STATUS_CHECK_TIMESTAMP"
            elif not cool_off_cleared:
                skip_reason = "LIQUIDATION_COOL_OFF_ACTIVE"
            elif raw_net <= _ZERO:
                skip_reason = "REVERSE_DUTCH_DISCOUNT_BELOW_COSTS"
            elif raw_net < cfg.min_net_profit_usd:
                skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
            else:
                skip_reason = None

        executable = skip_reason is None
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = _quant_usd(exec_net * opp.capture_probability)
        daily_ev = _quant_usd(exp_net * opp.expected_daily_triggers)

        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(opp.chain, _ONE)
        sub_mult = cfg.nonzero_subaccount_priority_multiplier if is_non_zero else _ONE
        priority_score = (exp_net * chain_mult * sub_mult) if executable else _ZERO

    return EulerEvcLiquidationResult(
        vertical=VERTICAL_EULER_EVC,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        evault_id=opp.evault_id,
        sub_account_id=opp.sub_account_id,
        is_non_zero_sub_account=is_non_zero,
        owner_prefix_sha256=owner_prefix_sha256,
        owner_masked=owner_masked,
        virtual_sub_account_masked=virtual_sub_masked,
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        evc_batch_zero_bp_deferred_liquidity=(opp.evc_batch_flash_fee_bps == _ZERO),
        health_factor=hf,
        max_discount=opp.max_discount,
        reverse_dutch_discount=discount,
        reverse_dutch_discount_bps=discount_bps,
        breakeven_health_factor=breakeven_hf,
        liquidation_cool_off_s=opp.liquidation_cool_off_s,
        cool_off_elapsed_s=elapsed_s,
        cool_off_remaining_s=remaining_s,
        cool_off_cleared=cool_off_cleared,
        repay_usd=repay_usd,
        seized_collateral_usd=seized_usd,
        gross_profit_usd=gross_profit,
        dex_swap_cost_usd=dex_cost,
        evc_batch_flash_fee_usd=flash_fee,
        gas_cost_usd=gas_usd,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        capture_probability=opp.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=opp.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


# ---------------------------------------------------------------------------
# Mechanism 4: Curve PegKeeperV2 + Sky Dog.bark()/Clipper.redo() + Algebra Decay
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KeeperAlgebraConfig:
    """Configuration for PegKeeperV2, Sky Dog.bark()/Clipper.redo(), and Algebra decay."""

    min_peg_keeper_net_usd: Decimal = _D("2.00")
    min_sky_bounty_net_usd: Decimal = _D("5.00")
    min_algebra_net_usd: Decimal = _D("2.00")
    max_telemetry_age_ms: int = 30_000
    blindspot_priority_multiplier: Decimal = _D("1.30")

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "min_peg_keeper_net_usd",
            _strict_pos_decimal(self.min_peg_keeper_net_usd, "min_peg_keeper_net_usd"),
        )
        object.__setattr__(
            self,
            "min_sky_bounty_net_usd",
            _strict_pos_decimal(self.min_sky_bounty_net_usd, "min_sky_bounty_net_usd"),
        )
        object.__setattr__(
            self,
            "min_algebra_net_usd",
            _strict_pos_decimal(self.min_algebra_net_usd, "min_algebra_net_usd"),
        )
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        object.__setattr__(
            self,
            "blindspot_priority_multiplier",
            _strict_pos_decimal(self.blindspot_priority_multiplier, "blindspot_priority_multiplier"),
        )


@dataclass(frozen=True)
class PegKeeperV2Opportunity:
    """Curve ``PegKeeperV2.update()`` $0-flash-loan peg-defense keeper trigger."""

    opportunity_id: str
    chain: str
    pool_id: str
    peg_defense_profit_usd: Decimal
    caller_share: Decimal  # strictly in [0.20, 0.50] per PegKeeperV2 design
    gas_cost_usd: Decimal
    action_delay_s: Decimal = _D("900")
    last_update_ms: int = SAMPLE_NOW_MS - 1_200_000
    peg_price_usd: Decimal = _D("1.0025")
    capture_probability: Decimal = _D("0.75")
    expected_daily_triggers: Decimal = _D("4.0")
    timestamp_ms: int = SAMPLE_NOW_MS
    kind: str = KIND_PEG_KEEPER_V2

    def __post_init__(self) -> None:
        if self.kind != KIND_PEG_KEEPER_V2:
            raise ValueError(f"PegKeeperV2Opportunity.kind must be {KIND_PEG_KEEPER_V2!r}")
        object.__setattr__(self, "opportunity_id", _strict_identifier(self.opportunity_id, "opportunity_id"))
        object.__setattr__(self, "chain", _strict_identifier(self.chain.lower(), "chain"))
        object.__setattr__(self, "pool_id", _strict_identifier(self.pool_id, "pool_id"))
        object.__setattr__(
            self,
            "peg_defense_profit_usd",
            _strict_nonneg_decimal(self.peg_defense_profit_usd, "peg_defense_profit_usd"),
        )
        share = _strict_decimal(self.caller_share, "caller_share")
        if share < PEG_KEEPER_MIN_CALLER_SHARE or share > PEG_KEEPER_MAX_CALLER_SHARE:
            raise ValueError(
                f"PegKeeperV2 caller_share must lie in [{PEG_KEEPER_MIN_CALLER_SHARE}, {PEG_KEEPER_MAX_CALLER_SHARE}], got {share}"
            )
        object.__setattr__(self, "caller_share", share)
        object.__setattr__(self, "gas_cost_usd", _strict_nonneg_decimal(self.gas_cost_usd, "gas_cost_usd"))
        object.__setattr__(self, "action_delay_s", _strict_nonneg_decimal(self.action_delay_s, "action_delay_s"))
        object.__setattr__(self, "last_update_ms", _strict_int(self.last_update_ms, "last_update_ms", 0, _MAX_EPOCH_MS))
        object.__setattr__(self, "peg_price_usd", _strict_pos_decimal(self.peg_price_usd, "peg_price_usd"))
        object.__setattr__(self, "capture_probability", _strict_share(self.capture_probability, "capture_probability"))
        object.__setattr__(
            self,
            "expected_daily_triggers",
            _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers"),
        )
        object.__setattr__(self, "timestamp_ms", _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS))


@dataclass(frozen=True)
class SkyDogBarkOpportunity:
    """Sky (MakerDAO) ``Dog.bark()`` or ``Clipper.redo()`` $0-capital kick bounty."""

    opportunity_id: str
    chain: str
    ilk_id: str
    tip_usd: Decimal
    chip_rate: Decimal
    tab_usd: Decimal
    gas_cost_usd: Decimal
    kind: str = KIND_SKY_DOG_BARK
    health_factor: Decimal = _D("0.96")
    needs_redo: bool = False
    available_hole_usd: Decimal | None = None
    capture_probability: Decimal = _D("0.65")
    expected_daily_triggers: Decimal = _D("1.5")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        if self.kind not in (KIND_SKY_DOG_BARK, KIND_SKY_CLIPPER_REDO):
            raise ValueError(
                f"SkyDogBarkOpportunity.kind must be {KIND_SKY_DOG_BARK!r} or {KIND_SKY_CLIPPER_REDO!r}"
            )
        object.__setattr__(self, "opportunity_id", _strict_identifier(self.opportunity_id, "opportunity_id"))
        object.__setattr__(self, "chain", _strict_identifier(self.chain.lower(), "chain"))
        object.__setattr__(self, "ilk_id", _strict_identifier(self.ilk_id, "ilk_id"))
        object.__setattr__(self, "tip_usd", _strict_nonneg_decimal(self.tip_usd, "tip_usd"))
        object.__setattr__(self, "chip_rate", _strict_share(self.chip_rate, "chip_rate"))
        object.__setattr__(self, "tab_usd", _strict_pos_decimal(self.tab_usd, "tab_usd"))
        object.__setattr__(self, "gas_cost_usd", _strict_nonneg_decimal(self.gas_cost_usd, "gas_cost_usd"))
        object.__setattr__(self, "health_factor", _strict_nonneg_decimal(self.health_factor, "health_factor"))
        object.__setattr__(self, "needs_redo", _strict_bool(self.needs_redo, "needs_redo"))
        if self.available_hole_usd is not None:
            object.__setattr__(
                self,
                "available_hole_usd",
                _strict_nonneg_decimal(self.available_hole_usd, "available_hole_usd"),
            )
        object.__setattr__(self, "capture_probability", _strict_share(self.capture_probability, "capture_probability"))
        object.__setattr__(
            self,
            "expected_daily_triggers",
            _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers"),
        )
        object.__setattr__(self, "timestamp_ms", _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS))


@dataclass(frozen=True)
class AlgebraFeeDecayOpportunity:
    """Algebra Integral dynamic-fee decay backrun vs a static-fee neighbor pool."""

    opportunity_id: str
    chain: str
    algebra_venue: str      # e.g. "kittenswap", "sparkdex_v4", "camelot_v3"
    neighbor_venue: str     # e.g. "hyperswap", "prjx", "enosys_v3", "univ3"
    pair: str
    algebra_price_usd: Decimal
    neighbor_price_usd: Decimal
    live_fee_bp: Decimal
    peak_volatility_fee_bp: Decimal
    base_fee_bp: Decimal
    neighbor_static_fee_bp: Decimal
    static_bot_assumed_fee_bp: Decimal
    max_arb_size_usd: Decimal
    gas_cost_usd: Decimal
    slippage_bps: Decimal = _D("3")
    flash_loan_fee_bps: Decimal = _ZERO
    max_flash_loan_usd: Decimal = _D("500000")
    decay_window_blocks: int = 2
    capture_probability: Decimal = _D("0.80")
    expected_daily_triggers: Decimal = _D("12.0")
    timestamp_ms: int = SAMPLE_NOW_MS
    kind: str = KIND_ALGEBRA_FEE_DECAY

    def __post_init__(self) -> None:
        if self.kind != KIND_ALGEBRA_FEE_DECAY:
            raise ValueError(f"AlgebraFeeDecayOpportunity.kind must be {KIND_ALGEBRA_FEE_DECAY!r}")
        object.__setattr__(self, "opportunity_id", _strict_identifier(self.opportunity_id, "opportunity_id"))
        object.__setattr__(self, "chain", _strict_identifier(self.chain.lower(), "chain"))
        object.__setattr__(self, "algebra_venue", _strict_identifier(self.algebra_venue.lower(), "algebra_venue"))
        object.__setattr__(self, "neighbor_venue", _strict_identifier(self.neighbor_venue.lower(), "neighbor_venue"))
        object.__setattr__(self, "pair", _strict_identifier(self.pair, "pair"))
        object.__setattr__(self, "algebra_price_usd", _strict_pos_decimal(self.algebra_price_usd, "algebra_price_usd"))
        object.__setattr__(self, "neighbor_price_usd", _strict_pos_decimal(self.neighbor_price_usd, "neighbor_price_usd"))

        live_bp = _strict_bps(self.live_fee_bp, "live_fee_bp", strict_lt_100pct=True)
        peak_bp = _strict_bps(self.peak_volatility_fee_bp, "peak_volatility_fee_bp", strict_lt_100pct=True)
        base_bp = _strict_bps(self.base_fee_bp, "base_fee_bp", strict_lt_100pct=True)
        nbr_bp = _strict_bps(self.neighbor_static_fee_bp, "neighbor_static_fee_bp", strict_lt_100pct=True)
        static_bp = _strict_bps(self.static_bot_assumed_fee_bp, "static_bot_assumed_fee_bp", strict_lt_100pct=True)
        slip_bp = _strict_bps(self.slippage_bps, "slippage_bps", strict_lt_100pct=True)
        flash_bp = _strict_bps(self.flash_loan_fee_bps, "flash_loan_fee_bps", strict_lt_100pct=True)

        if base_bp > peak_bp:
            raise ValueError("base_fee_bp must be <= peak_volatility_fee_bp")
        if live_bp < base_bp or live_bp > peak_bp:
            raise ValueError(
                f"live_fee_bp ({live_bp}) must lie in [base_fee_bp={base_bp}, peak_volatility_fee_bp={peak_bp}]"
            )
        with localcontext(_CTX):
            if live_bp + nbr_bp + slip_bp + flash_bp >= _BPS:
                raise ValueError("total live fee + slippage + flash bps must be < 10000 bps")
            if static_bp + nbr_bp + slip_bp + flash_bp >= _BPS:
                raise ValueError("total static assumed fee + slippage + flash bps must be < 10000 bps")

        object.__setattr__(self, "live_fee_bp", live_bp)
        object.__setattr__(self, "peak_volatility_fee_bp", peak_bp)
        object.__setattr__(self, "base_fee_bp", base_bp)
        object.__setattr__(self, "neighbor_static_fee_bp", nbr_bp)
        object.__setattr__(self, "static_bot_assumed_fee_bp", static_bp)
        object.__setattr__(self, "slippage_bps", slip_bp)
        object.__setattr__(self, "flash_loan_fee_bps", flash_bp)
        object.__setattr__(self, "max_arb_size_usd", _strict_pos_decimal(self.max_arb_size_usd, "max_arb_size_usd"))
        object.__setattr__(self, "max_flash_loan_usd", _strict_pos_decimal(self.max_flash_loan_usd, "max_flash_loan_usd"))
        object.__setattr__(self, "gas_cost_usd", _strict_nonneg_decimal(self.gas_cost_usd, "gas_cost_usd"))
        object.__setattr__(self, "decay_window_blocks", _strict_int(self.decay_window_blocks, "decay_window_blocks", 1, 20))
        object.__setattr__(self, "capture_probability", _strict_share(self.capture_probability, "capture_probability"))
        object.__setattr__(
            self,
            "expected_daily_triggers",
            _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers"),
        )
        object.__setattr__(self, "timestamp_ms", _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS))


@dataclass(frozen=True)
class KeeperOrAlgebraResult:
    """Unified result for PegKeeperV2, Sky Dog.bark()/Clipper.redo(), and Algebra fee decay."""

    vertical: str
    kind: str
    opportunity_id: str
    chain: str
    venue_or_pool: str
    action: str
    executable: bool
    skip_reason: str | None
    zero_collateral_required: bool
    zero_flash_loan_required: bool
    gross_profit_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    capture_probability: Decimal
    expected_net_profit_usd: Decimal
    expected_daily_triggers: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None
    # Mechanism-specific transparent telemetry fields (None when not applicable)
    caller_share: Decimal | None = None
    cooldown_remaining_s: Decimal | None = None
    tip_usd: Decimal | None = None
    chip_bounty_usd: Decimal | None = None
    dislocation_bps: Decimal | None = None
    live_fee_bp: Decimal | None = None
    fee_decay_threshold_bp: Decimal | None = None
    static_bot_assumed_fee_bp: Decimal | None = None
    static_bot_net_usd: Decimal | None = None
    static_bot_misses_trade: bool = False
    decay_window_blocks: int | None = None
    arb_direction: str | None = None


def evaluate_peg_keeper_v2(
    opportunity: PegKeeperV2Opportunity | Mapping[str, Any],
    *,
    config: KeeperAlgebraConfig | None = None,
    now_ms: int | None = None,
) -> KeeperOrAlgebraResult:
    """Evaluate Curve ``PegKeeperV2.update()`` ($0 flash loan, 20-50% caller share)."""
    if isinstance(opportunity, PegKeeperV2Opportunity):
        opp = opportunity
    elif isinstance(opportunity, Mapping):
        _check_forbidden_keys(opportunity)
        allowed = set(PegKeeperV2Opportunity.__dataclass_fields__.keys())
        unknown = set(opportunity.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown PegKeeperV2Opportunity keys: {sorted(unknown)}")
        opp = PegKeeperV2Opportunity(**dict(opportunity))
    else:
        raise ValueError(f"unsupported PegKeeperV2Opportunity type: {type(opportunity).__name__}")

    cfg = config if config is not None else KeeperAlgebraConfig()
    if not isinstance(cfg, KeeperAlgebraConfig):
        raise ValueError("config must be a KeeperAlgebraConfig instance")

    eval_clock_ms = opp.timestamp_ms if now_ms is None else _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    age_ms, staleness_reason = _check_telemetry_freshness(
        opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms
    )

    with localcontext(_CTX):
        future_update = opp.last_update_ms > eval_clock_ms
        if future_update:
            remaining_s = opp.action_delay_s
            cooldown_ok = False
        else:
            elapsed_s = _D(eval_clock_ms - opp.last_update_ms) / _MS_PER_SECOND
            remaining_s = max(_ZERO, opp.action_delay_s - elapsed_s)
            cooldown_ok = elapsed_s >= opp.action_delay_s

        gross_profit = _quant_usd(opp.peg_defense_profit_usd * opp.caller_share)
        total_cost = _quant_usd(opp.gas_cost_usd)
        raw_net = gross_profit - total_cost

        if staleness_reason is not None:
            skip_reason: str | None = staleness_reason
        elif future_update:
            skip_reason = "FUTURE_LAST_UPDATE_TIMESTAMP"
        elif not cooldown_ok:
            skip_reason = "PEG_KEEPER_ACTION_DELAY_ACTIVE"
        elif opp.peg_defense_profit_usd == _ZERO:
            skip_reason = "NO_PEG_DEFENSE_PROFIT"
        elif raw_net <= _ZERO:
            skip_reason = "CALLER_SHARE_BELOW_GAS"
        elif raw_net < cfg.min_peg_keeper_net_usd:
            skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
        else:
            skip_reason = None

        executable = skip_reason is None
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = _quant_usd(exec_net * opp.capture_probability)
        daily_ev = _quant_usd(exp_net * opp.expected_daily_triggers)
        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(opp.chain, _ONE)
        priority_score = (exp_net * chain_mult) if executable else _ZERO

    return KeeperOrAlgebraResult(
        vertical=VERTICAL_KEEPER_ALGEBRA,
        kind=KIND_PEG_KEEPER_V2,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        venue_or_pool=opp.pool_id,
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        zero_flash_loan_required=True,
        gross_profit_usd=gross_profit,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        capture_probability=opp.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=opp.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
        caller_share=opp.caller_share,
        cooldown_remaining_s=remaining_s,
    )


def evaluate_sky_dog_bark(
    opportunity: SkyDogBarkOpportunity | Mapping[str, Any],
    *,
    config: KeeperAlgebraConfig | None = None,
    now_ms: int | None = None,
) -> KeeperOrAlgebraResult:
    """Evaluate Sky ``Dog.bark()`` / ``Clipper.redo()`` ($0 flash loan, ``tip + chip * tab``)."""
    if isinstance(opportunity, SkyDogBarkOpportunity):
        opp = opportunity
    elif isinstance(opportunity, Mapping):
        _check_forbidden_keys(opportunity)
        allowed = set(SkyDogBarkOpportunity.__dataclass_fields__.keys())
        unknown = set(opportunity.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown SkyDogBarkOpportunity keys: {sorted(unknown)}")
        opp = SkyDogBarkOpportunity(**dict(opportunity))
    else:
        raise ValueError(f"unsupported SkyDogBarkOpportunity type: {type(opportunity).__name__}")

    cfg = config if config is not None else KeeperAlgebraConfig()
    if not isinstance(cfg, KeeperAlgebraConfig):
        raise ValueError("config must be a KeeperAlgebraConfig instance")

    age_ms, staleness_reason = _check_telemetry_freshness(
        opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms
    )

    with localcontext(_CTX):
        tip_q = _quant_usd(opp.tip_usd)
        chip_q = _quant_usd(opp.chip_rate * opp.tab_usd)
        gross_profit = tip_q + chip_q
        total_cost = _quant_usd(opp.gas_cost_usd)
        raw_net = gross_profit - total_cost

        if staleness_reason is not None:
            skip_reason: str | None = staleness_reason
        elif opp.kind == KIND_SKY_DOG_BARK and opp.health_factor >= _ONE:
            skip_reason = "VAULT_HEALTHY_CANNOT_BARK"
        elif opp.kind == KIND_SKY_DOG_BARK and opp.available_hole_usd is not None and opp.tab_usd > opp.available_hole_usd:
            skip_reason = "DOG_HOLE_CAPACITY_EXCEEDED"
        elif opp.kind == KIND_SKY_CLIPPER_REDO and not opp.needs_redo:
            skip_reason = "AUCTION_NOT_ELIGIBLE_FOR_REDO"
        elif raw_net <= _ZERO:
            skip_reason = "KICK_BOUNTY_BELOW_GAS"
        elif raw_net < cfg.min_sky_bounty_net_usd:
            skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
        else:
            skip_reason = None

        executable = skip_reason is None
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = _quant_usd(exec_net * opp.capture_probability)
        daily_ev = _quant_usd(exp_net * opp.expected_daily_triggers)
        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(opp.chain, _ONE)
        priority_score = (exp_net * chain_mult) if executable else _ZERO

    return KeeperOrAlgebraResult(
        vertical=VERTICAL_KEEPER_ALGEBRA,
        kind=opp.kind,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        venue_or_pool=opp.ilk_id,
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        zero_flash_loan_required=True,
        gross_profit_usd=gross_profit,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        capture_probability=opp.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=opp.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
        tip_usd=tip_q,
        chip_bounty_usd=chip_q,
    )


def evaluate_algebra_fee_decay(
    opportunity: AlgebraFeeDecayOpportunity | Mapping[str, Any],
    *,
    config: KeeperAlgebraConfig | None = None,
    now_ms: int | None = None,
) -> KeeperOrAlgebraResult:
    """Evaluate Algebra Integral dynamic-fee decay backrun vs static-fee neighbor pool."""
    if isinstance(opportunity, AlgebraFeeDecayOpportunity):
        opp = opportunity
    elif isinstance(opportunity, Mapping):
        _check_forbidden_keys(opportunity)
        allowed = set(AlgebraFeeDecayOpportunity.__dataclass_fields__.keys())
        unknown = set(opportunity.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown AlgebraFeeDecayOpportunity keys: {sorted(unknown)}")
        opp = AlgebraFeeDecayOpportunity(**dict(opportunity))
    else:
        raise ValueError(f"unsupported AlgebraFeeDecayOpportunity type: {type(opportunity).__name__}")

    cfg = config if config is not None else KeeperAlgebraConfig()
    if not isinstance(cfg, KeeperAlgebraConfig):
        raise ValueError("config must be a KeeperAlgebraConfig instance")

    age_ms, staleness_reason = _check_telemetry_freshness(
        opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms
    )

    with localcontext(_CTX):
        if opp.algebra_price_usd < opp.neighbor_price_usd:
            direction = "BUY_ALGEBRA_SELL_NEIGHBOR"
            buy_px = opp.algebra_price_usd
            sell_px = opp.neighbor_price_usd
        elif opp.algebra_price_usd > opp.neighbor_price_usd:
            direction = "BUY_NEIGHBOR_SELL_ALGEBRA"
            buy_px = opp.neighbor_price_usd
            sell_px = opp.algebra_price_usd
        else:
            direction = "FLAT"
            buy_px = opp.algebra_price_usd
            sell_px = opp.neighbor_price_usd

        dislocation_bps = ((sell_px - buy_px) / buy_px) * _BPS
        non_alg_bps = opp.neighbor_static_fee_bp + opp.slippage_bps + opp.flash_loan_fee_bps
        fee_decay_threshold_bp = dislocation_bps - non_alg_bps

        trade_size = _quant_usd(min(opp.max_arb_size_usd, opp.max_flash_loan_usd))
        gross_profit = _quant_usd(trade_size * ((sell_px - buy_px) / buy_px))
        alg_fee_usd = _quant_usd(trade_size * (opp.live_fee_bp / _BPS))
        nbr_fee_usd = _quant_usd(trade_size * (opp.neighbor_static_fee_bp / _BPS))
        slip_usd = _quant_usd(trade_size * (opp.slippage_bps / _BPS))
        flash_usd = _quant_usd(trade_size * (opp.flash_loan_fee_bps / _BPS))
        gas_usd = _quant_usd(opp.gas_cost_usd)
        total_cost = alg_fee_usd + nbr_fee_usd + slip_usd + flash_usd + gas_usd
        raw_net = gross_profit - total_cost

        # Static-fee bot comparison: uses static_bot_assumed_fee_bp instead of live_fee_bp
        static_alg_fee_usd = _quant_usd(trade_size * (opp.static_bot_assumed_fee_bp / _BPS))
        static_total_cost = static_alg_fee_usd + nbr_fee_usd + slip_usd + flash_usd + gas_usd
        static_bot_net = gross_profit - static_total_cost

        if staleness_reason is not None:
            skip_reason: str | None = staleness_reason
        elif direction == "FLAT":
            skip_reason = "NO_PRICE_DISLOCATION"
        elif opp.live_fee_bp >= fee_decay_threshold_bp:
            skip_reason = "LIVE_FEE_ABOVE_DECAY_THRESHOLD"
        elif raw_net <= _ZERO:
            skip_reason = "EDGE_BELOW_GAS_AND_FEES"
        elif raw_net < cfg.min_algebra_net_usd:
            skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
        else:
            skip_reason = None

        executable = skip_reason is None
        static_misses = executable and (static_bot_net < cfg.min_algebra_net_usd)
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = _quant_usd(exec_net * opp.capture_probability)
        daily_ev = _quant_usd(exp_net * opp.expected_daily_triggers)

        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(opp.chain, _ONE)
        blindspot_mult = cfg.blindspot_priority_multiplier if static_misses else _ONE
        priority_score = (exp_net * chain_mult * blindspot_mult) if executable else _ZERO

    return KeeperOrAlgebraResult(
        vertical=VERTICAL_KEEPER_ALGEBRA,
        kind=KIND_ALGEBRA_FEE_DECAY,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        venue_or_pool=f"{opp.algebra_venue}:{opp.neighbor_venue}:{opp.pair}",
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        zero_flash_loan_required=False,
        gross_profit_usd=gross_profit,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        capture_probability=opp.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=opp.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
        dislocation_bps=dislocation_bps,
        live_fee_bp=opp.live_fee_bp,
        fee_decay_threshold_bp=fee_decay_threshold_bp,
        static_bot_assumed_fee_bp=opp.static_bot_assumed_fee_bp,
        static_bot_net_usd=static_bot_net,
        static_bot_misses_trade=static_misses,
        decay_window_blocks=opp.decay_window_blocks,
        arb_direction=direction,
    )


def _coerce_keeper_or_algebra(
    raw: PegKeeperV2Opportunity | SkyDogBarkOpportunity | AlgebraFeeDecayOpportunity | Mapping[str, Any],
) -> PegKeeperV2Opportunity | SkyDogBarkOpportunity | AlgebraFeeDecayOpportunity:
    if isinstance(raw, (PegKeeperV2Opportunity, SkyDogBarkOpportunity, AlgebraFeeDecayOpportunity)):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        kind = raw.get("kind")
        if kind == KIND_PEG_KEEPER_V2:
            allowed = set(PegKeeperV2Opportunity.__dataclass_fields__.keys())
            unknown = set(raw.keys()) - allowed
            if unknown:
                raise ValueError(f"unknown PegKeeperV2Opportunity keys: {sorted(unknown)}")
            return PegKeeperV2Opportunity(**dict(raw))
        if kind in (KIND_SKY_DOG_BARK, KIND_SKY_CLIPPER_REDO):
            allowed = set(SkyDogBarkOpportunity.__dataclass_fields__.keys())
            unknown = set(raw.keys()) - allowed
            if unknown:
                raise ValueError(f"unknown SkyDogBarkOpportunity keys: {sorted(unknown)}")
            return SkyDogBarkOpportunity(**dict(raw))
        if kind == KIND_ALGEBRA_FEE_DECAY:
            allowed = set(AlgebraFeeDecayOpportunity.__dataclass_fields__.keys())
            unknown = set(raw.keys()) - allowed
            if unknown:
                raise ValueError(f"unknown AlgebraFeeDecayOpportunity keys: {sorted(unknown)}")
            return AlgebraFeeDecayOpportunity(**dict(raw))
        raise ValueError(f"unsupported keeper/algebra kind: {kind!r}; expected one of {ALL_KEEPER_ALGEBRA_KINDS}")
    raise ValueError(f"unsupported keeper/algebra opportunity type: {type(raw).__name__}")


def evaluate_keeper_and_algebra_decay(
    opportunity: PegKeeperV2Opportunity | SkyDogBarkOpportunity | AlgebraFeeDecayOpportunity | Mapping[str, Any],
    *,
    config: KeeperAlgebraConfig | None = None,
    now_ms: int | None = None,
) -> KeeperOrAlgebraResult:
    """Unified dispatcher for Curve ``PegKeeperV2``, Sky ``Dog.bark()``/``Clipper.redo()``, and Algebra decay."""
    opp = _coerce_keeper_or_algebra(opportunity)
    if isinstance(opp, PegKeeperV2Opportunity):
        return evaluate_peg_keeper_v2(opp, config=config, now_ms=now_ms)
    if isinstance(opp, SkyDogBarkOpportunity):
        return evaluate_sky_dog_bark(opp, config=config, now_ms=now_ms)
    return evaluate_algebra_fee_decay(opp, config=config, now_ms=now_ms)


# ---------------------------------------------------------------------------
# Unified Evaluator, Tamper Verification, Causality Proof & CLI
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HiddenGemsSuiteConfig:
    """Bundled configuration for all 4 Hidden Zero-Capital Gems mechanisms."""

    firepit: FirepitConfig = FirepitConfig()
    morpho_preliq: MorphoPreLiqConfig = MorphoPreLiqConfig()
    euler_evc: EulerEvcConfig = EulerEvcConfig()
    keeper_algebra: KeeperAlgebraConfig = KeeperAlgebraConfig()

    def __post_init__(self) -> None:
        if not isinstance(self.firepit, FirepitConfig):
            raise ValueError("firepit must be a FirepitConfig instance")
        if not isinstance(self.morpho_preliq, MorphoPreLiqConfig):
            raise ValueError("morpho_preliq must be a MorphoPreLiqConfig instance")
        if not isinstance(self.euler_evc, EulerEvcConfig):
            raise ValueError("euler_evc must be an EulerEvcConfig instance")
        if not isinstance(self.keeper_algebra, KeeperAlgebraConfig):
            raise ValueError("keeper_algebra must be a KeeperAlgebraConfig instance")


@dataclass(frozen=True)
class HiddenGemsSnapshot:
    """Point-in-time snapshot across all 4 Hidden Zero-Capital Gems mechanisms."""

    firepit_opportunities: tuple[FirepitReleaseOpportunity, ...] = ()
    morpho_preliq_opportunities: tuple[MorphoPreLiqOpportunity, ...] = ()
    euler_evc_opportunities: tuple[EulerEvcLiquidationOpportunity, ...] = ()
    keeper_and_algebra_opportunities: tuple[
        PegKeeperV2Opportunity | SkyDogBarkOpportunity | AlgebraFeeDecayOpportunity, ...
    ] = ()

    def __post_init__(self) -> None:
        firepit = tuple(_coerce_firepit(x) for x in self.firepit_opportunities)
        morpho = tuple(_coerce_morpho(x) for x in self.morpho_preliq_opportunities)
        euler = tuple(_coerce_euler_evc(x) for x in self.euler_evc_opportunities)
        keeper_alg = tuple(_coerce_keeper_or_algebra(x) for x in self.keeper_and_algebra_opportunities)
        object.__setattr__(self, "firepit_opportunities", firepit)
        object.__setattr__(self, "morpho_preliq_opportunities", morpho)
        object.__setattr__(self, "euler_evc_opportunities", euler)
        object.__setattr__(self, "keeper_and_algebra_opportunities", keeper_alg)


def _coerce_snapshot(raw: HiddenGemsSnapshot | Mapping[str, Any]) -> HiddenGemsSnapshot:
    if isinstance(raw, HiddenGemsSnapshot):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        allowed = {
            "firepit_opportunities",
            "morpho_preliq_opportunities",
            "euler_evc_opportunities",
            "keeper_and_algebra_opportunities",
        }
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown snapshot keys: {sorted(unknown)}")
        return HiddenGemsSnapshot(
            firepit_opportunities=tuple(raw.get("firepit_opportunities", ())),
            morpho_preliq_opportunities=tuple(raw.get("morpho_preliq_opportunities", ())),
            euler_evc_opportunities=tuple(raw.get("euler_evc_opportunities", ())),
            keeper_and_algebra_opportunities=tuple(raw.get("keeper_and_algebra_opportunities", ())),
        )
    raise ValueError(f"unsupported snapshot type: {type(raw).__name__}")


def _vertical_summary(
    vertical_id: str,
    results: Sequence[FirepitReleaseResult | MorphoPreLiqResult | EulerEvcLiquidationResult | KeeperOrAlgebraResult],
    total_daily_ev: Decimal,
) -> dict[str, Any]:
    with localcontext(_CTX):
        evaluated = len(results)
        exec_items = [r for r in results if r.executable]
        exec_count = len(exec_items)
        skip_count = evaluated - exec_count
        exec_gross = sum((r.executable_gross_usd for r in exec_items), _ZERO)
        exec_cost = sum((r.executable_cost_usd for r in exec_items), _ZERO)
        exec_net = sum((r.executable_net_profit_usd for r in exec_items), _ZERO)
        exp_net = sum((r.expected_net_profit_usd for r in exec_items), _ZERO)
        daily_ev = sum((r.daily_expected_net_usd for r in exec_items), _ZERO)
        ev_share = (daily_ev / total_daily_ev) if total_daily_ev > _ZERO else _ZERO
        conservation_err = (exec_gross - exec_cost) - exec_net
    return {
        "vertical": vertical_id,
        "evaluated_count": evaluated,
        "executable_count": exec_count,
        "skipped_count": skip_count,
        "zero_collateral_verified": all(r.zero_collateral_required for r in results),
        "executable_gross_usd": exec_gross,
        "executable_cost_usd": exec_cost,
        "executable_net_usd": exec_net,
        "pnl_conservation_error_usd": conservation_err,
        "expected_net_usd": exp_net,
        "daily_expected_net_usd": daily_ev,
        "projected_30d_net_usd": daily_ev * _DAYS_PER_MONTH,
        "daily_ev_share": ev_share,
    }


def evaluate_hidden_gems_suite(
    snapshot: HiddenGemsSnapshot | Mapping[str, Any],
    now_ms: int = SAMPLE_NOW_MS,
    *,
    config: HiddenGemsSuiteConfig | None = None,
    historical_events: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate all 4 Hidden Zero-Capital Gems mechanisms with exact PnL conservation."""
    snap = _coerce_snapshot(snapshot)
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    cfg = config if config is not None else HiddenGemsSuiteConfig()
    if not isinstance(cfg, HiddenGemsSuiteConfig):
        raise ValueError("config must be a HiddenGemsSuiteConfig instance")

    firepit_res = tuple(
        optimize_firepit_release(o, config=cfg.firepit, now_ms=now)
        for o in snap.firepit_opportunities
    )
    morpho_res = tuple(
        evaluate_morpho_preliq_and_irm_cliff(o, config=cfg.morpho_preliq, now_ms=now)
        for o in snap.morpho_preliq_opportunities
    )
    euler_res = tuple(
        evaluate_euler_evc_liquidation(o, config=cfg.euler_evc, now_ms=now)
        for o in snap.euler_evc_opportunities
    )
    keeper_alg_res = tuple(
        evaluate_keeper_and_algebra_decay(o, config=cfg.keeper_algebra, now_ms=now)
        for o in snap.keeper_and_algebra_opportunities
    )

    by_vertical: dict[str, tuple[Any, ...]] = {
        VERTICAL_FIREPIT: firepit_res,
        VERTICAL_MORPHO_PRELIQ: morpho_res,
        VERTICAL_EULER_EVC: euler_res,
        VERTICAL_KEEPER_ALGEBRA: keeper_alg_res,
    }

    with localcontext(_CTX):
        all_results: list[Any] = [*firepit_res, *morpho_res, *euler_res, *keeper_alg_res]
        exec_results = [r for r in all_results if r.executable]

        total_exec_gross = sum((r.executable_gross_usd for r in exec_results), _ZERO)
        total_exec_cost = sum((r.executable_cost_usd for r in exec_results), _ZERO)
        total_exec_net = sum((r.executable_net_profit_usd for r in exec_results), _ZERO)
        pnl_conservation_err = (total_exec_gross - total_exec_cost) - total_exec_net
        pnl_conserved = pnl_conservation_err == _ZERO

        total_exp_net = sum((r.expected_net_profit_usd for r in exec_results), _ZERO)
        total_daily_ev = sum((r.daily_expected_net_usd for r in exec_results), _ZERO)
        projected_30d = total_daily_ev * _DAYS_PER_MONTH

        vertical_breakdown = {
            vid: _vertical_summary(vid, vres, total_daily_ev)
            for vid, vres in by_vertical.items()
        }

        active_verticals = sum(1 for v in vertical_breakdown.values() if v["executable_count"] > 0)
        hhi = sum(
            (v["daily_ev_share"] * v["daily_ev_share"] for v in vertical_breakdown.values()),
            _ZERO,
        )

        # Structural alpha telemetry across the 4 mechanisms
        firepit_early_wins = sum(1 for r in firepit_res if r.executable and r.beats_naive_top4_early_breakeven)
        firepit_total_alpha = sum((r.long_tail_alpha_usd for r in firepit_res if r.executable), _ZERO)
        morpho_preliq_wins = sum(1 for r in morpho_res if r.fires_before_standard_hf_breach)
        euler_nonzero_wins = sum(1 for r in euler_res if r.executable and r.is_non_zero_sub_account)
        algebra_blindspot_wins = sum(1 for r in keeper_alg_res if r.static_bot_misses_trade)

        ranked_exec = sorted(
            exec_results,
            key=lambda r: (-r.priority_score, -r.expected_net_profit_usd, r.vertical, r.opportunity_id),
        )
        ranked_queue = [
            {
                "rank": idx + 1,
                "vertical": r.vertical,
                "opportunity_id": r.opportunity_id,
                "chain": r.chain,
                "executable_net_profit_usd": r.executable_net_profit_usd,
                "expected_net_profit_usd": r.expected_net_profit_usd,
                "daily_expected_net_usd": r.daily_expected_net_usd,
                "priority_score": r.priority_score,
            }
            for idx, r in enumerate(ranked_exec)
        ]

    causality = (
        prove_causality(historical_events, config=cfg)
        if historical_events is not None
        else None
    )

    body = _json_value({
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "evaluated_at_ms": now,
        "summary": {
            "total_evaluated_count": len(all_results),
            "total_executable_count": len(exec_results),
            "total_skipped_count": len(all_results) - len(exec_results),
            "active_verticals_count": active_verticals,
            "zero_collateral_verified": all(r.zero_collateral_required for r in all_results),
            "total_executable_gross_usd": total_exec_gross,
            "total_executable_cost_usd": total_exec_cost,
            "total_executable_net_usd": total_exec_net,
            "pnl_conservation_error_usd": pnl_conservation_err,
            "pnl_conserved": pnl_conserved,
            "total_expected_net_usd": total_exp_net,
            "total_daily_expected_net_usd": total_daily_ev,
            "projected_30d_net_usd": projected_30d,
            "diversification_hhi": hhi,
            "firepit_early_breakeven_wins": firepit_early_wins,
            "firepit_total_long_tail_alpha_usd": firepit_total_alpha,
            "morpho_preliq_exclusive_wins": morpho_preliq_wins,
            "euler_nonzero_subaccount_wins": euler_nonzero_wins,
            "algebra_static_bot_blindspot_wins": algebra_blindspot_wins,
            "causality_passed": causality["passed"] if causality is not None else None,
        },
        "vertical_breakdown": vertical_breakdown,
        "ranked_opportunities": ranked_queue,
        "results": {
            VERTICAL_FIREPIT: firepit_res,
            VERTICAL_MORPHO_PRELIQ: morpho_res,
            VERTICAL_EULER_EVC: euler_res,
            VERTICAL_KEEPER_ALGEBRA: keeper_alg_res,
        },
        "causality_proof": causality,
    })
    report_sha256 = _sha256_canonical(body)
    return {**body, "report_sha256": report_sha256}


def verify_hidden_gems_report(report: Mapping[str, Any]) -> bool:
    """Verify tamper-evident ``report_sha256``, paper-only flags, and exact PnL conservation."""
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

    given = report.get("report_sha256")
    if not isinstance(given, str) or len(given) != 64:
        return False

    summary = report.get("summary")
    if not isinstance(summary, Mapping) or summary.get("pnl_conserved") is not True:
        return False
    if summary.get("pnl_conservation_error_usd") != "0":
        return False

    try:
        _check_forbidden_keys(report)
        with localcontext(_CTX):
            gross = _strict_nonneg_decimal(summary.get("total_executable_gross_usd"), "total_executable_gross_usd")
            cost = _strict_nonneg_decimal(summary.get("total_executable_cost_usd"), "total_executable_cost_usd")
            net = _strict_nonneg_decimal(summary.get("total_executable_net_usd"), "total_executable_net_usd")
            if gross - cost != net:
                return False

            vb = report.get("vertical_breakdown")
            if not isinstance(vb, Mapping) or set(vb.keys()) != set(ALL_VERTICALS):
                return False
            v_gross = _ZERO
            v_cost = _ZERO
            v_net = _ZERO
            for vid in ALL_VERTICALS:
                entry = vb.get(vid)
                if not isinstance(entry, Mapping):
                    return False
                eg = _strict_nonneg_decimal(entry.get("executable_gross_usd"), f"{vid}.gross")
                ec = _strict_nonneg_decimal(entry.get("executable_cost_usd"), f"{vid}.cost")
                en = _strict_nonneg_decimal(entry.get("executable_net_usd"), f"{vid}.net")
                if eg - ec != en or entry.get("pnl_conservation_error_usd") != "0":
                    return False
                v_gross += eg
                v_cost += ec
                v_net += en
            if v_gross != gross or v_cost != cost or v_net != net:
                return False

        body = {k: v for k, v in report.items() if k != "report_sha256"}
        expected = _sha256_canonical(body)
    except (ValueError, TypeError, InvalidOperation, ThreePlaneIsolationError):
        return False

    return hmac.compare_digest(expected, given)


# ---------------------------------------------------------------------------
# Deterministic Sample Snapshots & Causal Event Series
# ---------------------------------------------------------------------------


def _sample_eth_firepit_balances() -> tuple[TokenJarBalance, ...]:
    """24-token Ethereum mainnet TokenJar proving ~10% early breakeven vs naive top-4."""
    return (
        # Top 4 majors (~$29,012 net contrib < ~$30,150 fixed UNI burn cost => naive top-4 SKIPS!)
        TokenJarBalance("eth-weth", "WETH", _D("12400.00"), _D("4"), _D("6.50"), _D("5")),
        TokenJarBalance("eth-usdc", "USDC", _D("8600.00"), _D("1"), _D("4.00"), _D("1")),
        TokenJarBalance("eth-wbtc", "WBTC", _D("4900.00"), _D("6"), _D("7.50"), _D("5")),
        TokenJarBalance("eth-usdt", "USDT", _D("3150.00"), _D("2"), _D("5.00"), _D("1")),
        # 16 safe profitable long-tail tokens (~$3,450 incremental contrib => full basket EXECUTES ~10.6% earlier!)
        TokenJarBalance("eth-wsteth", "wstETH", _D("680.00"), _D("6"), _D("7.00"), _D("5")),
        TokenJarBalance("eth-cbbtc", "cbBTC", _D("540.00"), _D("8"), _D("7.00"), _D("5")),
        TokenJarBalance("eth-link", "LINK", _D("410.00"), _D("12"), _D("7.50"), _D("30")),
        TokenJarBalance("eth-aave", "AAVE", _D("350.00"), _D("14"), _D("7.50"), _D("30")),
        TokenJarBalance("eth-dai", "DAI", _D("290.00"), _D("2"), _D("6.00"), _D("1")),
        TokenJarBalance("eth-usde", "USDe", _D("260.00"), _D("4"), _D("6.50"), _D("5")),
        TokenJarBalance("eth-ldo", "LDO", _D("225.00"), _D("18"), _D("7.50"), _D("30")),
        TokenJarBalance("eth-reth", "rETH", _D("195.00"), _D("10"), _D("7.00"), _D("5")),
        TokenJarBalance("eth-pendle", "PENDLE", _D("165.00"), _D("22"), _D("8.00"), _D("30")),
        TokenJarBalance("eth-crv", "CRV", _D("145.00"), _D("20"), _D("8.00"), _D("30")),
        TokenJarBalance("eth-mkr", "MKR", _D("130.00"), _D("15"), _D("7.50"), _D("30")),
        TokenJarBalance("eth-ens", "ENS", _D("105.00"), _D("24"), _D("8.00"), _D("30")),
        TokenJarBalance("eth-snx", "SNX", _D("85.00"), _D("25"), _D("8.00"), _D("30")),
        TokenJarBalance("eth-comp", "COMP", _D("72.00"), _D("25"), _D("8.00"), _D("30")),
        TokenJarBalance("eth-fxs", "FXS", _D("58.00"), _D("28"), _D("8.50"), _D("30")),
        TokenJarBalance("eth-uni", "UNI", _D("48.00"), _D("10"), _D("6.50"), _D("30")),
        # 2 safe dust tokens (net unwind <= marginal gas => excluded as dust!)
        TokenJarBalance("eth-dust-1", "DUST1", _D("5.20"), _D("30"), _D("8.00"), _D("30")),
        TokenJarBalance("eth-dust-2", "DUST2", _D("2.80"), _D("40"), _D("7.50"), _D("30")),
        # 1 fee-on-transfer token (must be excluded even with large spot value!)
        TokenJarBalance("eth-fot-trap", "FOTX", _D("950.00"), _D("20"), _D("8.00"), _D("30"), fee_on_transfer=True),
        # 1 illiquid token (must be excluded even with large spot value!)
        TokenJarBalance("eth-illiquid-trap", "ILLIQ", _D("640.00"), _D("50"), _D("8.00"), _D("30"), illiquid=True),
    )


def _sample_l2_firepit_balances() -> tuple[TokenJarBalance, ...]:
    """18-token L2 (Unichain) TokenJar with ~2,000 UNI burn threshold and sub-cent marginal gas."""
    return (
        TokenJarBalance("l2-weth", "WETH", _D("6100.00"), _D("4"), _D("0.04"), _D("5")),
        TokenJarBalance("l2-usdc", "USDC", _D("4300.00"), _D("1"), _D("0.03"), _D("1")),
        TokenJarBalance("l2-cbbtc", "cbBTC", _D("2450.00"), _D("7"), _D("0.05"), _D("5")),
        TokenJarBalance("l2-usdt0", "USDT0", _D("1520.00"), _D("2"), _D("0.04"), _D("1")),
        # 11 safe profitable long-tail tokens (~$1,690 incremental => ~10.5% early breakeven!)
        TokenJarBalance("l2-wsteth", "wstETH", _D("380.00"), _D("6"), _D("0.05"), _D("5")),
        TokenJarBalance("l2-uni", "UNI", _D("290.00"), _D("8"), _D("0.05"), _D("30")),
        TokenJarBalance("l2-usde", "USDe", _D("230.00"), _D("5"), _D("0.05"), _D("5")),
        TokenJarBalance("l2-link", "LINK", _D("195.00"), _D("14"), _D("0.06"), _D("30")),
        TokenJarBalance("l2-aave", "AAVE", _D("165.00"), _D("15"), _D("0.06"), _D("30")),
        TokenJarBalance("l2-op", "OP", _D("135.00"), _D("18"), _D("0.06"), _D("30")),
        TokenJarBalance("l2-arb", "ARB", _D("110.00"), _D("18"), _D("0.06"), _D("30")),
        TokenJarBalance("l2-dai", "DAI", _D("90.00"), _D("3"), _D("0.04"), _D("1")),
        TokenJarBalance("l2-pendle", "PENDLE", _D("65.00"), _D("22"), _D("0.07"), _D("30")),
        TokenJarBalance("l2-aero", "AERO", _D("32.00"), _D("25"), _D("0.07"), _D("30")),
        TokenJarBalance("l2-degen", "DEGEN", _D("18.00"), _D("35"), _D("0.07"), _D("30")),
        # 1 dust + 1 fee-on-transfer + 1 illiquid
        TokenJarBalance("l2-dust", "L2DUST", _D("0.03"), _D("20"), _D("0.06"), _D("30")),
        TokenJarBalance("l2-fot", "L2FOT", _D("420.00"), _D("20"), _D("0.05"), _D("30"), fee_on_transfer=True),
        TokenJarBalance("l2-illiq", "L2ILLIQ", _D("310.00"), _D("40"), _D("0.05"), _D("30"), illiquid=True),
    )


def sample_hidden_gems_snapshot(now_ms: int = SAMPLE_NOW_MS) -> HiddenGemsSnapshot:
    """Build deterministic offline sample snapshot covering all 4 Hidden Zero-Capital Gems."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)

    firepit_opps = (
        FirepitReleaseOpportunity(
            opportunity_id="firepit-eth-tokenjar-01",
            chain="ethereum",
            token_jar_id="univ4-tokenjar-mainnet",
            threshold_uni=FIREPIT_ETH_DEFAULT_BURN_UNI,
            uni_spot_price_usd=_D("7.50"),
            uni_buy_slippage_bps=_D("35"),
            base_release_gas_usd=_D("45.00"),
            balances=_sample_eth_firepit_balances(),
            flash_loan_fee_bps=_ZERO,
            jar_fee_accrual_usd_per_hour=_D("1800.00"),
            capture_probability=_D("0.90"),
            expected_daily_triggers=_D("1.4"),
            timestamp_ms=now - 1_500,
        ),
        FirepitReleaseOpportunity(
            opportunity_id="firepit-unichain-tokenjar-02",
            chain="unichain",
            token_jar_id="univ4-tokenjar-unichain",
            threshold_uni=FIREPIT_L2_DEFAULT_BURN_UNI,
            uni_spot_price_usd=_D("7.50"),
            uni_buy_slippage_bps=_D("40"),
            base_release_gas_usd=_D("0.35"),
            balances=_sample_l2_firepit_balances(),
            flash_loan_fee_bps=_ZERO,
            jar_fee_accrual_usd_per_hour=_D("650.00"),
            capture_probability=_D("0.88"),
            expected_daily_triggers=_D("1.0"),
            timestamp_ms=now - 1_200,
        ),
    )

    morpho_opps = (
        # 1. Opt-in PreLiquidation firing strictly BEFORE standard HF < 1.0 liquidators wake up!
        MorphoPreLiqOpportunity(
            opportunity_id="morpho-preliq-wsteth-usdc-01",
            chain="ethereum",
            market_id="morpho-wsteth-usdc-86",
            borrower_id="vault-borrower-preliq-01",
            collateral_value_usd=_D("100000.00"),
            debt_value_usd=_D("84200.00"),  # LTV = 0.842 in (0.82, 0.86) => HF = 1.0214 > 1.0!
            lltv=_D("0.86"),
            pre_lltv=_D("0.82"),
            pre_lcf1=_D("0.25"),
            pre_lcf2=_D("0.85"),
            pre_lif1=_D("1.010"),
            pre_lif2=_D("1.035"),
            utilization=_D("0.945"),        # > 90% => AdaptiveCurveIRM accelerating!
            rate_at_target_apr=_D("0.09"),
            block_time_s=_D("12"),
            dex_swap_fee_bps=_D("5"),
            dex_slippage_bps=_D("12"),
            gas_cost_usd=_D("12.00"),
            opted_in_preliquidation=True,
            flash_loan_fee_bps=_ZERO,
            capture_probability=_D("0.90"),
            expected_daily_triggers=_D("2.5"),
            timestamp_ms=now - 1_000,
        ),
        # 2. Approaching preLltv under 96.5% utilization => AdaptiveCurveIRM exact block predictor
        MorphoPreLiqOpportunity(
            opportunity_id="morpho-preliq-watch-cbbtc-02",
            chain="base",
            market_id="morpho-cbbtc-usdc-86",
            borrower_id="vault-borrower-watch-02",
            collateral_value_usd=_D("200000.00"),
            debt_value_usd=_D("163200.00"),  # LTV = 0.816 < pre_lltv = 0.82 => SKIP + exact cliff ETA
            lltv=_D("0.86"),
            pre_lltv=_D("0.82"),
            pre_lcf1=_D("0.25"),
            pre_lcf2=_D("0.80"),
            pre_lif1=_D("1.010"),
            pre_lif2=_D("1.030"),
            utilization=_D("0.965"),
            rate_at_target_apr=_D("0.10"),
            block_time_s=_D("2"),
            dex_swap_fee_bps=_D("5"),
            dex_slippage_bps=_D("10"),
            gas_cost_usd=_D("0.18"),
            opted_in_preliquidation=True,
            flash_loan_fee_bps=_ZERO,
            capture_probability=_D("0.85"),
            expected_daily_triggers=_D("2.0"),
            timestamp_ms=now - 800,
        ),
        # 3. Already past hard LLTV => standard liquidation zone (not pre-liq exclusive)
        MorphoPreLiqOpportunity(
            opportunity_id="morpho-hard-lltv-03",
            chain="ethereum",
            market_id="morpho-weth-usdc-86",
            borrower_id="vault-borrower-hard-03",
            collateral_value_usd=_D("80000.00"),
            debt_value_usd=_D("70000.00"),  # LTV = 0.875 >= 0.86 => HF = 0.9829 < 1.0
            lltv=_D("0.86"),
            pre_lltv=_D("0.82"),
            pre_lcf1=_D("0.25"),
            pre_lcf2=_D("0.80"),
            pre_lif1=_D("1.010"),
            pre_lif2=_D("1.030"),
            utilization=_D("0.92"),
            rate_at_target_apr=_D("0.08"),
            block_time_s=_D("12"),
            dex_swap_fee_bps=_D("5"),
            dex_slippage_bps=_D("10"),
            gas_cost_usd=_D("10.00"),
            opted_in_preliquidation=True,
            flash_loan_fee_bps=_ZERO,
            capture_probability=_D("0.50"),
            expected_daily_triggers=_D("1.0"),
            timestamp_ms=now - 900,
        ),
    )

    euler_opps = (
        # 1. Executable non-zero EVC sub-account (sub_id=17) with cool-off cleared
        EulerEvcLiquidationOpportunity(
            opportunity_id="euler-evc-sub17-eth-01",
            chain="ethereum",
            evault_id="evault-wsteth-prime",
            owner_address="0x11112222333344445555666677778888999900a0",
            sub_account_id=17,
            collateral_value_usd=_D("45000.00"),
            debt_value_usd=_D("50000.00"),
            liquidation_ltv=_D("0.80"),  # HF = 36000 / 50000 = 0.72 => discount = 0.15 * 0.28 = 4.2%
            max_discount=_D("0.15"),
            liquidation_cool_off_s=_D("5"),
            last_status_check_ms=now - 12_000,
            dex_swap_fee_bps=_D("5"),
            dex_slippage_bps=_D("18"),
            gas_cost_usd=_D("14.00"),
            close_factor=_ONE,
            evc_batch_flash_fee_bps=_ZERO,
            capture_probability=_D("0.85"),
            expected_daily_triggers=_D("2.2"),
            timestamp_ms=now - 1_000,
        ),
        # 2. Non-zero sub-account (sub_id=255) blocked by active liquidation_cool_off_s
        EulerEvcLiquidationOpportunity(
            opportunity_id="euler-evc-sub255-cooloff-02",
            chain="base",
            evault_id="evault-cbbtc-base",
            owner_address="0x2222333344445555666677778888999900001100",
            sub_account_id=255,
            collateral_value_usd=_D("30000.00"),
            debt_value_usd=_D("32000.00"),
            liquidation_ltv=_D("0.82"),  # HF = 0.76875
            max_discount=_D("0.15"),
            liquidation_cool_off_s=_D("10"),
            last_status_check_ms=now - 2_000,  # Only 2s elapsed < 10s cool-off => SKIP!
            dex_swap_fee_bps=_D("5"),
            dex_slippage_bps=_D("12"),
            gas_cost_usd=_D("0.25"),
            close_factor=_ONE,
            evc_batch_flash_fee_bps=_ZERO,
            capture_probability=_D("0.80"),
            expected_daily_triggers=_D("1.5"),
            timestamp_ms=now - 500,
        ),
        # 3. Barely underwater sub-account (sub_id=0) where reverse-Dutch discount < DEX costs => SKIP
        EulerEvcLiquidationOpportunity(
            opportunity_id="euler-evc-sub0-early-dutch-03",
            chain="arbitrum",
            evault_id="evault-weth-arb",
            owner_address="0x3333444455556666777788889999000011112200",
            sub_account_id=0,
            collateral_value_usd=_D("25000.00"),
            debt_value_usd=_D("20160.00"),
            liquidation_ltv=_D("0.80"),  # HF = 20000/20160 = 0.99206 => discount = 11.9 bps < 20 bps DEX cost
            max_discount=_D("0.15"),
            liquidation_cool_off_s=_D("3"),
            last_status_check_ms=now - 20_000,
            dex_swap_fee_bps=_D("5"),
            dex_slippage_bps=_D("15"),
            gas_cost_usd=_D("0.40"),
            close_factor=_ONE,
            evc_batch_flash_fee_bps=_ZERO,
            capture_probability=_D("0.75"),
            expected_daily_triggers=_D("1.0"),
            timestamp_ms=now - 700,
        ),
    )

    keeper_alg_opps = (
        # 1. Curve PegKeeperV2.update() ($0 flash, 35% caller share)
        PegKeeperV2Opportunity(
            opportunity_id="curve-pegkeeper-crvusd-usdc-01",
            chain="ethereum",
            pool_id="crvusd-usdc-pegkeeper-v2",
            peg_defense_profit_usd=_D("160.00"),
            caller_share=_D("0.35"),  # 35% => $56.00 gross minus $6.50 gas = $49.50 net!
            gas_cost_usd=_D("6.50"),
            action_delay_s=_D("900"),
            last_update_ms=now - 1_200_000,
            peg_price_usd=_D("1.0032"),
            capture_probability=_D("0.75"),
            expected_daily_triggers=_D("4.0"),
            timestamp_ms=now - 1_000,
        ),
        # 2. Sky Dog.bark() ($0 flash, flat tip + chip * tab)
        SkyDogBarkOpportunity(
            opportunity_id="sky-dog-bark-eth-a-01",
            chain="ethereum",
            ilk_id="ETH-A",
            kind=KIND_SKY_DOG_BARK,
            tip_usd=_D("300.00"),
            chip_rate=_D("0.001"),
            tab_usd=_D("250000.00"),  # $300 + $250 = $550 gross minus $9.50 gas = $540.50 net!
            gas_cost_usd=_D("9.50"),
            health_factor=_D("0.95"),
            available_hole_usd=_D("5000000.00"),
            capture_probability=_D("0.65"),
            expected_daily_triggers=_D("1.2"),
            timestamp_ms=now - 1_100,
        ),
        # 3. Sky Clipper.redo() ($0 flash, stalled auction reset bounty)
        SkyDogBarkOpportunity(
            opportunity_id="sky-clipper-redo-wbtc-a-02",
            chain="ethereum",
            ilk_id="WBTC-A",
            kind=KIND_SKY_CLIPPER_REDO,
            tip_usd=_D("100.00"),
            chip_rate=_D("0.001"),
            tab_usd=_D("90000.00"),  # $100 + $90 = $190 gross minus $8.00 gas = $182.00 net!
            gas_cost_usd=_D("8.00"),
            needs_redo=True,
            capture_probability=_D("0.70"),
            expected_daily_triggers=_D("0.8"),
            timestamp_ms=now - 900,
        ),
        # 4. Algebra Integral dynamic-fee decay (KittenSwap HyperEVM vs HyperSwap static neighbor)
        #    Dislocation = 24 bps; live_fee_bp decayed to 8 bps (< 16 bps threshold) => EXECUTES!
        #    Static-fee bot assumes 30 bps => misses trade completely!
        AlgebraFeeDecayOpportunity(
            opportunity_id="algebra-decay-kittenswap-hyperevm-01",
            chain="hyperevm",
            algebra_venue="kittenswap",
            neighbor_venue="hyperswap",
            pair="HYPE/USDC",
            algebra_price_usd=_D("25.0000"),
            neighbor_price_usd=_D("25.0600"),  # +24 bps dislocation
            live_fee_bp=_D("8"),
            peak_volatility_fee_bp=_D("65"),
            base_fee_bp=_D("4"),
            neighbor_static_fee_bp=_D("5"),
            static_bot_assumed_fee_bp=_D("30"),
            max_arb_size_usd=_D("60000.00"),
            gas_cost_usd=_D("0.02"),
            slippage_bps=_D("3"),
            flash_loan_fee_bps=_ZERO,
            decay_window_blocks=2,
            capture_probability=_D("0.82"),
            expected_daily_triggers=_D("14.0"),
            timestamp_ms=now - 400,
        ),
        # 5. Algebra Integral dynamic-fee decay (SparkDEX V4 Flare vs Enosys V3 static neighbor)
        AlgebraFeeDecayOpportunity(
            opportunity_id="algebra-decay-sparkdex-flare-02",
            chain="flare",
            algebra_venue="sparkdex_v4",
            neighbor_venue="enosys_v3",
            pair="FXRP/WFLR",
            algebra_price_usd=_D("100.2800"),
            neighbor_price_usd=_D("100.0000"),  # +28 bps dislocation
            live_fee_bp=_D("9"),
            peak_volatility_fee_bp=_D("75"),
            base_fee_bp=_D("5"),
            neighbor_static_fee_bp=_D("5"),
            static_bot_assumed_fee_bp=_D("30"),
            max_arb_size_usd=_D("35000.00"),
            gas_cost_usd=_D("0.01"),
            slippage_bps=_D("4"),
            flash_loan_fee_bps=_ZERO,
            decay_window_blocks=3,
            capture_probability=_D("0.85"),
            expected_daily_triggers=_D("10.0"),
            timestamp_ms=now - 600,
        ),
        # 6. Pre-decay Algebra Integral pool (Camelot V3 Arbitrum) where live_fee_bp still too high => SKIP
        AlgebraFeeDecayOpportunity(
            opportunity_id="algebra-predecay-camelot-arb-03",
            chain="arbitrum",
            algebra_venue="camelot_v3",
            neighbor_venue="univ3",
            pair="ARB/WETH",
            algebra_price_usd=_D("1.0000"),
            neighbor_price_usd=_D("1.0022"),  # +22 bps dislocation
            live_fee_bp=_D("42"),             # still spiked at 42 bps > 14 bps threshold => SKIP!
            peak_volatility_fee_bp=_D("80"),
            base_fee_bp=_D("5"),
            neighbor_static_fee_bp=_D("5"),
            static_bot_assumed_fee_bp=_D("30"),
            max_arb_size_usd=_D("40000.00"),
            gas_cost_usd=_D("0.15"),
            slippage_bps=_D("3"),
            flash_loan_fee_bps=_ZERO,
            decay_window_blocks=2,
            capture_probability=_D("0.75"),
            expected_daily_triggers=_D("8.0"),
            timestamp_ms=now - 500,
        ),
    )

    return HiddenGemsSnapshot(
        firepit_opportunities=firepit_opps,
        morpho_preliq_opportunities=morpho_opps,
        euler_evc_opportunities=euler_opps,
        keeper_and_algebra_opportunities=keeper_alg_opps,
    )


def sample_causal_hidden_gems_events(now_ms: int = SAMPLE_NOW_MS) -> list[dict[str, Any]]:
    """Build a deterministic 8-frame UTC-ordered event series for ``prefix_sha256`` causality proofs."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    step_ms = 60_000
    n_frames = 8
    start_ms = max(0, now - (n_frames - 1) * step_ms)
    events: list[dict[str, Any]] = []

    live_fees = (_D("7"), _D("9"), _D("6"), _D("11"), _D("8"), _D("10"), _D("7"), _D("8"))
    obs_captures = (_D("0.84"), _D("0.79"), _D("0.88"), _D("0.81"), _D("0.86"), _D("0.77"), _D("0.85"), _D("0.83"))
    preliq_debts = (
        _D("83200"), _D("83500"), _D("83900"), _D("84200"),
        _D("84500"), _D("84800"), _D("85100"), _D("85300"),
    )

    for idx in range(n_frames):
        frame_now = start_ms + idx * step_ms
        events.append({
            "frame_id": f"w16a-frame-{idx + 1:02d}",
            "now_ms": frame_now,
            "observed_capture_rate": obs_captures[idx],
            "snapshot": {
                "firepit_opportunities": [
                    {
                        "opportunity_id": f"fp-f{idx + 1}",
                        "chain": "unichain",
                        "token_jar_id": "univ4-tokenjar-unichain",
                        "threshold_uni": _D("2000"),
                        "uni_spot_price_usd": _D("7.50"),
                        "uni_buy_slippage_bps": _D("35"),
                        "base_release_gas_usd": _D("0.30"),
                        "balances": [
                            {"token_id": "weth", "symbol": "WETH", "spot_value_usd": _D("6200") + _D(idx * 80), "dex_unwind_slippage_bps": _D("4"), "marginal_swap_gas_usd": _D("0.04")},
                            {"token_id": "usdc", "symbol": "USDC", "spot_value_usd": _D("4400"), "dex_unwind_slippage_bps": _D("1"), "marginal_swap_gas_usd": _D("0.03")},
                            {"token_id": "cbbtc", "symbol": "cbBTC", "spot_value_usd": _D("2400"), "dex_unwind_slippage_bps": _D("6"), "marginal_swap_gas_usd": _D("0.05")},
                            {"token_id": "usdt", "symbol": "USDT", "spot_value_usd": _D("1500"), "dex_unwind_slippage_bps": _D("2"), "marginal_swap_gas_usd": _D("0.04")},
                            {"token_id": "wsteth", "symbol": "wstETH", "spot_value_usd": _D("950") + _D(idx * 35), "dex_unwind_slippage_bps": _D("6"), "marginal_swap_gas_usd": _D("0.05")},
                            {"token_id": "link", "symbol": "LINK", "spot_value_usd": _D("750"), "dex_unwind_slippage_bps": _D("12"), "marginal_swap_gas_usd": _D("0.05")},
                        ],
                        "timestamp_ms": frame_now - 1_000,
                    }
                ],
                "morpho_preliq_opportunities": [
                    {
                        "opportunity_id": f"mp-f{idx + 1}",
                        "chain": "ethereum",
                        "market_id": "morpho-wsteth-usdc-86",
                        "borrower_id": "borrower-causal-01",
                        "collateral_value_usd": _D("100000"),
                        "debt_value_usd": preliq_debts[idx],
                        "lltv": _D("0.86"),
                        "pre_lltv": _D("0.82"),
                        "pre_lcf1": _D("0.25"),
                        "pre_lcf2": _D("0.85"),
                        "pre_lif1": _D("1.01"),
                        "pre_lif2": _D("1.035"),
                        "utilization": _D("0.94"),
                        "rate_at_target_apr": _D("0.09"),
                        "block_time_s": _D("12"),
                        "dex_swap_fee_bps": _D("5"),
                        "dex_slippage_bps": _D("10"),
                        "gas_cost_usd": _D("10"),
                        "timestamp_ms": frame_now - 800,
                    }
                ],
                "euler_evc_opportunities": [
                    {
                        "opportunity_id": f"eu-f{idx + 1}",
                        "chain": "base",
                        "evault_id": "evault-wsteth-base",
                        "owner_address": "0x11112222333344445555666677778888999900a0",
                        "sub_account_id": 1 + idx,
                        "collateral_value_usd": _D("40000"),
                        "debt_value_usd": _D("44000"),
                        "liquidation_ltv": _D("0.80"),
                        "max_discount": _D("0.15"),
                        "liquidation_cool_off_s": _D("5"),
                        "last_status_check_ms": frame_now - 15_000,
                        "dex_swap_fee_bps": _D("5"),
                        "dex_slippage_bps": _D("15"),
                        "gas_cost_usd": _D("0.30"),
                        "timestamp_ms": frame_now - 700,
                    }
                ],
                "keeper_and_algebra_opportunities": [
                    {
                        "kind": KIND_ALGEBRA_FEE_DECAY,
                        "opportunity_id": f"alg-f{idx + 1}",
                        "chain": "hyperevm",
                        "algebra_venue": "kittenswap",
                        "neighbor_venue": "hyperswap",
                        "pair": "HYPE/USDC",
                        "algebra_price_usd": _D("25.00"),
                        "neighbor_price_usd": _D("25.065"),
                        "live_fee_bp": live_fees[idx],
                        "peak_volatility_fee_bp": _D("65"),
                        "base_fee_bp": _D("4"),
                        "neighbor_static_fee_bp": _D("5"),
                        "static_bot_assumed_fee_bp": _D("30"),
                        "max_arb_size_usd": _D("50000"),
                        "gas_cost_usd": _D("0.02"),
                        "slippage_bps": _D("3"),
                        "timestamp_ms": frame_now - 400,
                    }
                ],
            },
        })
    return events


def causal_hidden_gems_series(
    events: Sequence[Mapping[str, Any]],
    *,
    config: HiddenGemsSuiteConfig | None = None,
) -> list[int]:
    """Evaluate a UTC-ordered event stream strictly causally and emit chained 256-bit digests.

    At step ``t``, empirical capture calibration depends strictly on prior frames
    ``[0..t-1]`` and never on step ``t`` or any future index ``> t``. Malformed
    or negated suffix frames fail closed to a deterministic sentinel digest
    without mutating prior prefix state.
    """
    cfg = config if config is not None else HiddenGemsSuiteConfig()
    if not isinstance(cfg, HiddenGemsSuiteConfig):
        raise ValueError("config must be a HiddenGemsSuiteConfig instance")

    invalid_sentinel = int(_sha256_canonical({"schema": SCHEMA, "status": "INVALID_CAUSAL_FRAME"}), 16)
    digests: list[int] = []
    chain = "0" * 64
    past_captures: list[Decimal] = []
    cum_exec_net = _ZERO
    cum_scaled_ev = _ZERO
    cum_exec_count = 0

    for item in events:
        try:
            if not isinstance(item, Mapping):
                raise ValueError("event frame must be a mapping")
            _check_forbidden_keys(item)
            frame_id = _strict_identifier(item.get("frame_id", "frame"), "frame_id")
            frame_now = _strict_int(item["now_ms"], "now_ms", 0, _MAX_EPOCH_MS)
            raw_snap = item["snapshot"]
            obs_cap_raw = item.get("observed_capture_rate")
            obs_cap = None if obs_cap_raw is None else _strict_share(obs_cap_raw, "observed_capture_rate")
            report = evaluate_hidden_gems_suite(raw_snap, now_ms=frame_now, config=cfg)
        except (ValueError, KeyError, TypeError):
            digests.append(invalid_sentinel)
            continue

        with localcontext(_CTX):
            causal_capture_scale = (
                sum(past_captures, _ZERO) / _D(len(past_captures))
                if past_captures
                else _D("0.80")
            )
            frame_exec_net = _D(report["summary"]["total_executable_net_usd"])
            frame_scaled_ev = frame_exec_net * causal_capture_scale
            cum_exec_net += frame_exec_net
            cum_scaled_ev += frame_scaled_ev
            cum_exec_count += int(report["summary"]["total_executable_count"])

        frame_payload = {
            "schema": SCHEMA,
            "previous_digest": chain,
            "frame_id": frame_id,
            "now_ms": frame_now,
            "prior_obs_count": len(past_captures),
            "causal_capture_scale": causal_capture_scale,
            "report_sha256": report["report_sha256"],
            "frame_exec_net_usd": frame_exec_net,
            "frame_scaled_ev_usd": frame_scaled_ev,
            "cum_exec_net_usd": cum_exec_net,
            "cum_scaled_ev_usd": cum_scaled_ev,
            "cum_exec_count": cum_exec_count,
        }
        chain = _sha256_canonical(frame_payload)
        digests.append(int(chain, 16))

        if obs_cap is not None:
            past_captures.append(obs_cap)

    return digests


def _perturb_event_value(value: object, rng: random.Random, *, negate: bool) -> object:
    if isinstance(value, Mapping):
        return {k: _perturb_event_value(v, rng, negate=negate) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(_perturb_event_value(x, rng, negate=negate) for x in value)
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        if negate:
            return value.copy_negate() if isinstance(value, Decimal) else -value
        return value * rng.randint(2, 7) + rng.randint(1, 13)
    return value


def _encode_signal_prefix(fn: Callable[[Sequence], Sequence], rows: list, prefix_len: int) -> list[bytes]:
    out = fn(deepcopy(rows))
    if len(out) != len(rows):
        raise ValueError("causal signal function must return one value per frame")
    encoded: list[bytes] = []
    for idx, val in enumerate(out[:prefix_len]):
        if isinstance(val, Decimal) and val.is_finite():
            encoded.append(b"d" + _format_decimal(val).encode("ascii"))
        elif isinstance(val, Integral) and not isinstance(val, bool):
            encoded.append(b"i" + str(int(val)).encode("ascii"))
        else:
            raise ValueError(f"invalid causal output at index {idx}: {type(val).__name__}")
    return encoded


def _prefix_sha256(encoded_prefix: list[bytes]) -> str:
    h = hashlib.sha256()
    for item in encoded_prefix:
        h.update(len(item).to_bytes(4, "big"))
        h.update(item)
    return h.hexdigest()


def prove_causality(
    events: Sequence[Mapping[str, Any]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    config: HiddenGemsSuiteConfig | None = None,
    fn: Callable[[Sequence], Sequence] | None = None,
) -> dict[str, Any]:
    """Prove ``prefix_sha256`` causal invariance across all 5 counterfactual suffix mutations.

    Holds prefix ``[0, cut)`` fixed and mutates suffix ``[cut, n)`` via
    ``truncate``, ``shuffle``, ``reverse``, ``negate``, and ``perturb``.
    """
    rows = list(sample_causal_hidden_gems_events() if events is None else events)
    if len(rows) < 2:
        raise ValueError("prove_causality requires at least 2 historical event frames")
    seed = _strict_int(seed, "seed", 0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_strict_int(c, "cut", 1, len(rows) - 1) for c in cuts})
    )
    if not boundaries:
        raise ValueError("provide at least one cut strictly between 0 and len(events)")

    signal_fn: Callable[[Sequence], Sequence] = (
        fn if fn is not None else (lambda seq: causal_hidden_gems_series(seq, config=config))
    )

    baseline = _encode_signal_prefix(signal_fn, rows, len(rows))
    rng = random.Random(seed)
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
            "negate": [_perturb_event_value(r, rng, negate=True) for r in suffix],
            "perturb": [_perturb_event_value(r, rng, negate=False) for r in shuffled],
        }
        expected = baseline[:cut]
        prefix_hashes[cut] = _prefix_sha256(expected)
        for pname in perturbation_names:
            observed = _encode_signal_prefix(signal_fn, prefix + variants[pname], cut)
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


def _write_report_atomic(path: Path, report: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _canonical_bytes(report) + b"\n"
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
    """Atomic, host-path-free CLI for the Hidden Zero-Capital Gems Engine."""
    parser = argparse.ArgumentParser(
        prog="python -m apex.firepit_preliq_evc_engine",
        description="Offline Hidden Zero-Capital Gems Engine (Wave 16-A, Lane A, paper/shadow only).",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run built-in deterministic 4-mechanism hidden gems sample (zero network).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        required=True,
        help="Destination JSON path written atomically (host paths omitted from output).",
    )
    parser.add_argument(
        "--now-ms",
        type=int,
        default=SAMPLE_NOW_MS,
        help="Explicit UTC epoch millisecond clock (no wall-clock reads).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="full_json",
        help="Emit the full verified report JSON to stdout.",
    )
    args = parser.parse_args(argv)

    try:
        snapshot = sample_hidden_gems_snapshot(args.now_ms)
        events = sample_causal_hidden_gems_events(args.now_ms)
        report = evaluate_hidden_gems_suite(
            snapshot,
            now_ms=args.now_ms,
            historical_events=events,
        )
    except (ValueError, InvalidOperation) as exc:
        parser.error(str(exc))

    _write_report_atomic(args.out, report)

    if args.full_json:
        print(_canonical_bytes(report).decode("ascii"))
    else:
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
