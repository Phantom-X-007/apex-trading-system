"""Next-Gen 2026 Microstructure Zero-Capital Flash Engine (Wave 15-B, Lane A).

Paper/shadow research & simulation engine only (``PAPER_SHADOW_ONLY = True``,
``LIVE_ORDER_CAPABLE = False``). This module never imports ``apex.live``, never
touches private keys or signing libraries, never performs network I/O, and
never reads wall-clock time.

Purpose
-------
Models three next-generation zero-capital DeFi microstructure extraction engines
targeted for APEX's Phase-2 ``ApexAtomicFlashExecutorV3`` roadmap (strictly
offline simulation here; zero edits to ``contracts/`` or sealed v2):

1. **Uniswap V4 Singleton ``PoolManager.unlock()`` Zero-Fee Flash-Accounting
   Multi-Hop Arbitrage** (``evaluate_univ4_singleton_arb``):
   - Models EIP-1153 transient-storage (``TSTORE``/``TLOAD``) delta netting inside
     ``unlockCallback``: zero intermediate ERC-20 ``transfer``/``transferFrom``
     calls, exact ``0 bp`` flash accounting, single ``PoolManager.take()`` profit
     sweep to cold treasury, and ~45%-55% gas reduction vs Uniswap V3 multi-hop.
   - Composes exact constant-product AMM hops via Möbius (linear-fractional)
     reduction:
     ``y_k(Q) = (A * Q) / (1 + B * Q)``
     giving the exact 60-digit analytical global optimum:
     ``Q* = (sqrt(A) - 1) / B`` (when ``A > 1``), clamped to flash capacity.
   - Explicitly models **dynamic-fee hook lag** (``beforeSwap`` override fees +
     ``afterSwap`` return-delta fees vs static-fee neighbor pools) across Robinhood
     Chain (``$187M/d``), Polygon (``$20M/d``), Monad (``$12M/d``), X Layer
     (``$6M/d``), Base, and Ethereum.
   - Enforces exact ``currencyDelta == 0`` conservation on every intermediate
     token and ``profit_delta >= min_profit`` on the settlement currency.

2. **Fluid Protocol (Instadapp) Tick-Based Batch Liquidation & Smart-Collateral /
   Smart-Debt Engine** (``evaluate_fluid_tick_liquidation``):
   - Models Fluid's unique **branch/tick liquidation absorption**, liquidating
     all underwater borrower positions across ticks in a single gas-efficient
     ``VaultT1.liquidate()`` call rather than per-user Aave/Morpho loops, across
     Arbitrum (``$97M`` borr), Plasma (``$17M``), Sui (``$10M``), and Ethereum.
   - Computes exact absorbable debt (capped against bad-debt collateral shortfall,
     flash capacity, and shallow-DEX unwind share), optimal absorbable size under
     hyperbolic DEX unwind slippage, Smart-Collateral / Smart-Debt internal fee
     rebates, and exact single-user vs tick-batch gas efficiency
     (``gas_per_usd_liquidated`` and efficiency multiple).

3. **Aave V4 Hub-and-Spoke Dynamic Reverse-Dutch Liquidation Engine**
   (``evaluate_aave_v4_spoke_liquidation``):
   - Models Aave V4 across Arc (``$93.8M``), Avalanche (``$17.9M``), and Ethereum
     (``$526M``):
     * Variable **Target Health Factor (THF)** determining exact ``debt_to_cover``
       to restore Health Factor from ``HF < 1`` to ``THF``:
       ``x_THF = D * (THF - HF) / (THF - (1 + bonus(HF)) * LT)``
       (with exact collateral-exhaustion and dust-clearance caps).
     * **Dynamic Reverse-Dutch Liquidation Bonus** scaling monotonically as
       Health Factor drops below ``1.0``:
       ``bonus(HF) = min(max_bonus, base_bonus + slope * max(0, 1 - HF))``
     * Finds the exact optimal execution Health Factor and timestamp where
       expected net profit beats rival SVR / searcher bids.

4. **Unified Evaluator, Phase-2 v3 Contract Spec Summary, Causality Proof & CLI**:
   - ``evaluate_nextgen_microstructure`` combines all 3 engines with exact
     60-digit additive PnL conservation (``sum(gross) - sum(cost) == sum(net)``),
     seals canonical ``report_sha256`` verified in constant time by
     ``verify_nextgen_report``, embeds the disarmed Phase-2 v3 contract spec
     summary, and runs ``prove_causality`` (``prefix_sha256`` invariance over 5
     counterfactual suffix mutations).
   - Atomic, host-path-free CLI:
     ``python -m apex.univ4_and_fluid_flash_engine --offline-sample --out state/univ4_fluid_flash_engine.json``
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
SCHEMA = "apex.univ4_and_fluid_flash_engine.v1"

ACTION_EXECUTE = "EXECUTE"
ACTION_SKIP = "SKIP"
ACTION_WAIT_REVERSE_DUTCH = "WAIT_REVERSE_DUTCH"

ENGINE_UNIV4 = "univ4_singleton_arb"
ENGINE_FLUID = "fluid_tick_liquidation"
ENGINE_AAVE_V4 = "aave_v4_spoke_liquidation"
ALL_ENGINES: tuple[str, ...] = (
    ENGINE_UNIV4,
    ENGINE_FLUID,
    ENGINE_AAVE_V4,
)

FLUID_VAULT_STANDARD = "standard"
FLUID_VAULT_SMART_COL = "smart_collateral"
FLUID_VAULT_SMART_DEBT = "smart_debt"
FLUID_VAULT_SMART_BOTH = "smart_col_smart_debt"
VALID_FLUID_VAULT_TYPES: frozenset[str] = frozenset({
    FLUID_VAULT_STANDARD,
    FLUID_VAULT_SMART_COL,
    FLUID_VAULT_SMART_DEBT,
    FLUID_VAULT_SMART_BOTH,
})

SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z
_MAX_EPOCH_MS = 253_402_300_799_999

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_HUNDRED = _D("100")
_THOUSAND = _D("1000")
_BPS = _D("10000")
_GWEI_PER_ETH = _D("1000000000")
_MS_PER_SECOND = _D("1000")
_DAYS_PER_MONTH = _D("30")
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

# Verified 2026-11-27 venue metadata catalogs (pure offline reference tables)
UNIV4_VENUE_CATALOG: Mapping[str, Mapping[str, Any]] = {
    "robinhood_chain": {
        "chain": "robinhood_chain",
        "daily_univ4_volume_usd": _D("187000000"),
        "tvl_usd": _D("986000000"),
        "priority_multiplier": _D("1.35"),
        "phase2_v3_required": True,
    },
    "polygon": {
        "chain": "polygon",
        "daily_univ4_volume_usd": _D("20000000"),
        "tvl_usd": _D("596500000"),
        "priority_multiplier": _D("1.15"),
        "phase2_v3_required": True,
    },
    "monad": {
        "chain": "monad",
        "daily_univ4_volume_usd": _D("12000000"),
        "tvl_usd": _D("690000000"),
        "priority_multiplier": _D("1.30"),
        "phase2_v3_required": True,
    },
    "x_layer": {
        "chain": "x_layer",
        "daily_univ4_volume_usd": _D("6000000"),
        "tvl_usd": _D("256700000"),
        "priority_multiplier": _D("1.20"),
        "phase2_v3_required": True,
    },
    "base": {
        "chain": "base",
        "daily_univ4_volume_usd": _D("45000000"),
        "tvl_usd": _D("3100000000"),
        "priority_multiplier": _D("0.90"),
        "phase2_v3_required": True,
    },
    "ethereum": {
        "chain": "ethereum",
        "daily_univ4_volume_usd": _D("260000000"),
        "tvl_usd": _D("52000000000"),
        "priority_multiplier": _D("0.75"),
        "phase2_v3_required": True,
    },
}

FLUID_VENUE_CATALOG: Mapping[str, Mapping[str, Any]] = {
    "arbitrum": {
        "chain": "arbitrum",
        "borrow_book_usd": _D("97000000"),
        "priority_multiplier": _D("1.35"),
        "execution_rail": "evm_v3_adapter",
    },
    "plasma": {
        "chain": "plasma",
        "borrow_book_usd": _D("17000000"),
        "priority_multiplier": _D("1.20"),
        "execution_rail": "evm_v3_adapter",
    },
    "sui": {
        "chain": "sui",
        "borrow_book_usd": _D("10000000"),
        "priority_multiplier": _D("1.25"),
        "execution_rail": "sui_native_ptb",
    },
    "ethereum": {
        "chain": "ethereum",
        "borrow_book_usd": _D("350000000"),
        "priority_multiplier": _D("0.90"),
        "execution_rail": "evm_v3_adapter",
    },
}

AAVE_V4_VENUE_CATALOG: Mapping[str, Mapping[str, Any]] = {
    "arc": {
        "chain": "arc",
        "hub_liquidity_usd": _D("93800000"),
        "priority_multiplier": _D("1.30"),
        "svr_active": False,
    },
    "avalanche": {
        "chain": "avalanche",
        "hub_liquidity_usd": _D("17900000"),
        "priority_multiplier": _D("1.25"),
        "svr_active": False,
    },
    "ethereum": {
        "chain": "ethereum",
        "hub_liquidity_usd": _D("526000000"),
        "priority_multiplier": _D("0.85"),
        "svr_active": True,
    },
}

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,96}$")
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

__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "THREE_PLANE_ISOLATED",
    "SCHEMA",
    "ACTION_EXECUTE",
    "ACTION_SKIP",
    "ACTION_WAIT_REVERSE_DUTCH",
    "ENGINE_UNIV4",
    "ENGINE_FLUID",
    "ENGINE_AAVE_V4",
    "ALL_ENGINES",
    "FLUID_VAULT_STANDARD",
    "FLUID_VAULT_SMART_COL",
    "FLUID_VAULT_SMART_DEBT",
    "FLUID_VAULT_SMART_BOTH",
    "VALID_FLUID_VAULT_TYPES",
    "SAMPLE_NOW_MS",
    "UNIV4_VENUE_CATALOG",
    "FLUID_VENUE_CATALOG",
    "AAVE_V4_VENUE_CATALOG",
    "ThreePlaneIsolationError",
    "UniV4Hop",
    "UniV4SingletonConfig",
    "UniV4SingletonOpportunity",
    "UniV4HopDelta",
    "UniV4SingletonResult",
    "FluidLiquidatableTick",
    "FluidTickConfig",
    "FluidTickLiquidationOpportunity",
    "FluidTickLiquidationResult",
    "AaveV4SpokeConfig",
    "AaveV4SpokePosition",
    "AaveV4DutchPoint",
    "AaveV4SpokeLiquidationResult",
    "NextGenMicrostructureConfig",
    "NextGenMicrostructureSnapshot",
    "redact_sensitive_str",
    "compute_aave_v4_reverse_dutch_bonus",
    "compute_aave_v4_thf_debt_to_cover",
    "phase2_v3_contract_spec_summary",
    "evaluate_univ4_singleton_arb",
    "evaluate_fluid_tick_liquidation",
    "evaluate_aave_v4_spoke_liquidation",
    "evaluate_nextgen_microstructure",
    "verify_nextgen_report",
    "sample_nextgen_snapshot",
    "sample_causal_nextgen_events",
    "causal_nextgen_series",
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


def _strict_share(value: object, name: str, *, allow_zero: bool = True, allow_one: bool = True) -> Decimal:
    d = _strict_decimal(value, name)
    if allow_zero:
        if d < _ZERO:
            raise ValueError(f"{name} must be >= 0, got {d}")
    else:
        if d <= _ZERO:
            raise ValueError(f"{name} must be > 0, got {d}")
    if allow_one:
        if d > _ONE:
            raise ValueError(f"{name} must be <= 1, got {d}")
    else:
        if d >= _ONE:
            raise ValueError(f"{name} must be < 1, got {d}")
    return d


def _strict_bps(value: object, name: str, *, strict_lt_100pct: bool = False) -> Decimal:
    d = _strict_nonneg_decimal(value, name)
    if strict_lt_100pct:
        if d >= _BPS:
            raise ValueError(f"{name} must be < 10000 bps, got {d}")
    elif d > _BPS:
        raise ValueError(f"{name} must be <= 10000 bps, got {d}")
    return d


def _strict_int(value: object, name: str, minimum: int | None = 0, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise ValueError(f"{name} must be an integer")
    ival = int(value)
    if minimum is not None and ival < minimum:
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


def _gas_usd_from_units(
    gas_units: int,
    gas_price_gwei: Decimal,
    priority_tip_gwei: Decimal,
    native_token_price_usd: Decimal,
    l1_data_fee_usd: Decimal,
) -> Decimal:
    with localcontext(_CTX):
        exec_gas_native = (_D(gas_units) * (gas_price_gwei + priority_tip_gwei)) / _GWEI_PER_ETH
        return exec_gas_native * native_token_price_usd + l1_data_fee_usd


# ---------------------------------------------------------------------------
# Engine 1: Uniswap V4 Singleton unlock() Zero-Fee Flash-Accounting Arb
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class UniV4Hop:
    """Single hop inside a Uniswap V4 ``PoolManager.unlock()`` cyclic route.

    When ``is_dynamic_fee_hook`` is True, ``before_swap_fee_bps`` acts as the
    dynamic LP fee override returned by ``Hooks.beforeSwap()`` and
    ``after_swap_fee_bps`` models any ``afterSwap`` return-delta fee. Comparing
    against ``neighbor_static_fee_bps`` measures dynamic-fee hook lag.
    """

    hop_id: str
    pool_id: str
    token_in: str
    token_out: str
    spot_price_out_per_in: Decimal
    pool_liquidity_in_units: Decimal
    base_lp_fee_bps: Decimal = _D("5")
    is_dynamic_fee_hook: bool = False
    before_swap_fee_bps: Decimal | None = None
    after_swap_fee_bps: Decimal = _ZERO
    neighbor_static_fee_bps: Decimal | None = None
    hook_lag_blocks: int = 0
    before_swap_gas_overhead: int = 0
    after_swap_gas_overhead: int = 0
    impact_coefficient: Decimal = _ONE

    def __post_init__(self) -> None:
        hop_id = _strict_identifier(self.hop_id, "hop_id")
        pool_id = _strict_identifier(self.pool_id, "pool_id")
        token_in = _strict_identifier(self.token_in, "token_in")
        token_out = _strict_identifier(self.token_out, "token_out")
        if token_in == token_out:
            raise ValueError(f"hop {hop_id!r} token_in and token_out must differ")
        spot = _strict_pos_decimal(self.spot_price_out_per_in, "spot_price_out_per_in")
        liq = _strict_pos_decimal(self.pool_liquidity_in_units, "pool_liquidity_in_units")
        base_fee = _strict_bps(self.base_lp_fee_bps, "base_lp_fee_bps", strict_lt_100pct=True)
        is_dyn = _strict_bool(self.is_dynamic_fee_hook, "is_dynamic_fee_hook")
        after_fee = _strict_bps(self.after_swap_fee_bps, "after_swap_fee_bps", strict_lt_100pct=True)
        if is_dyn:
            if self.before_swap_fee_bps is None:
                raise ValueError(f"hop {hop_id!r} requires before_swap_fee_bps when is_dynamic_fee_hook=True")
            before_fee: Decimal | None = _strict_bps(
                self.before_swap_fee_bps,
                "before_swap_fee_bps",
                strict_lt_100pct=True,
            )
            eff_fee = before_fee + after_fee
        else:
            if self.before_swap_fee_bps is not None:
                before_fee = _strict_bps(self.before_swap_fee_bps, "before_swap_fee_bps", strict_lt_100pct=True)
                if before_fee != _ZERO:
                    raise ValueError(
                        f"hop {hop_id!r} has non-zero before_swap_fee_bps without is_dynamic_fee_hook=True"
                    )
            else:
                before_fee = None
            eff_fee = base_fee + after_fee
        if eff_fee >= _BPS:
            raise ValueError(f"hop {hop_id!r} total effective fee bps must be < 10000, got {eff_fee}")

        neighbor_fee = (
            None
            if self.neighbor_static_fee_bps is None
            else _strict_bps(self.neighbor_static_fee_bps, "neighbor_static_fee_bps", strict_lt_100pct=True)
        )
        lag_blocks = _strict_int(self.hook_lag_blocks, "hook_lag_blocks", 0, 10_000)
        bs_gas = _strict_int(self.before_swap_gas_overhead, "before_swap_gas_overhead", 0, 2_000_000)
        as_gas = _strict_int(self.after_swap_gas_overhead, "after_swap_gas_overhead", 0, 2_000_000)
        k_imp = _strict_pos_decimal(self.impact_coefficient, "impact_coefficient")

        object.__setattr__(self, "hop_id", hop_id)
        object.__setattr__(self, "pool_id", pool_id)
        object.__setattr__(self, "token_in", token_in)
        object.__setattr__(self, "token_out", token_out)
        object.__setattr__(self, "spot_price_out_per_in", spot)
        object.__setattr__(self, "pool_liquidity_in_units", liq)
        object.__setattr__(self, "base_lp_fee_bps", base_fee)
        object.__setattr__(self, "is_dynamic_fee_hook", is_dyn)
        object.__setattr__(self, "before_swap_fee_bps", before_fee)
        object.__setattr__(self, "after_swap_fee_bps", after_fee)
        object.__setattr__(self, "neighbor_static_fee_bps", neighbor_fee)
        object.__setattr__(self, "hook_lag_blocks", lag_blocks)
        object.__setattr__(self, "before_swap_gas_overhead", bs_gas)
        object.__setattr__(self, "after_swap_gas_overhead", as_gas)
        object.__setattr__(self, "impact_coefficient", k_imp)

    @property
    def effective_fee_bps(self) -> Decimal:
        with localcontext(_CTX):
            lp = self.before_swap_fee_bps if self.is_dynamic_fee_hook and self.before_swap_fee_bps is not None else self.base_lp_fee_bps
            return lp + self.after_swap_fee_bps

    @property
    def hook_fee_lag_bps(self) -> Decimal:
        if self.neighbor_static_fee_bps is None:
            return _ZERO
        with localcontext(_CTX):
            return self.neighbor_static_fee_bps - self.effective_fee_bps


@dataclass(frozen=True)
class UniV4SingletonConfig:
    """Gas model & execution thresholds for Uniswap V4 Singleton unlock() arbitrage."""

    min_net_profit_usd: Decimal = _D("1.50")
    min_profit_delta_token: Decimal = _D("0.000001")
    max_telemetry_age_ms: int = 15_000
    # Realistic EVM opcode gas model:
    # V4: tx base + unlock() TSTORE lock + per-hop warm singleton swap (TSTORE/TLOAD delta) + single take()
    # V3: tx base + per-hop cold pool swap + per-intermediate ERC-20 transfer + flash-swap repay transfer
    tx_base_gas_units: int = 28_000
    v4_unlock_overhead_gas: int = 22_000
    v4_per_hop_swap_gas: int = 48_000
    v4_transient_delta_op_gas: int = 200  # 2x EIP-1153 TSTORE/TLOAD per hop
    v4_single_take_gas: int = 28_000
    v3_per_hop_swap_gas: int = 115_000
    v3_per_intermediate_erc20_transfer_gas: int = 45_000
    v3_flash_repay_transfer_gas: int = 32_000

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_net_profit_usd", _strict_pos_decimal(self.min_net_profit_usd, "min_net_profit_usd"))
        object.__setattr__(
            self,
            "min_profit_delta_token",
            _strict_nonneg_decimal(self.min_profit_delta_token, "min_profit_delta_token"),
        )
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        object.__setattr__(self, "tx_base_gas_units", _strict_int(self.tx_base_gas_units, "tx_base_gas_units", 21_000))
        object.__setattr__(self, "v4_unlock_overhead_gas", _strict_int(self.v4_unlock_overhead_gas, "v4_unlock_overhead_gas", 1))
        object.__setattr__(self, "v4_per_hop_swap_gas", _strict_int(self.v4_per_hop_swap_gas, "v4_per_hop_swap_gas", 1))
        object.__setattr__(
            self,
            "v4_transient_delta_op_gas",
            _strict_int(self.v4_transient_delta_op_gas, "v4_transient_delta_op_gas", 0),
        )
        object.__setattr__(self, "v4_single_take_gas", _strict_int(self.v4_single_take_gas, "v4_single_take_gas", 1))
        object.__setattr__(self, "v3_per_hop_swap_gas", _strict_int(self.v3_per_hop_swap_gas, "v3_per_hop_swap_gas", 1))
        object.__setattr__(
            self,
            "v3_per_intermediate_erc20_transfer_gas",
            _strict_int(self.v3_per_intermediate_erc20_transfer_gas, "v3_per_intermediate_erc20_transfer_gas", 0),
        )
        object.__setattr__(
            self,
            "v3_flash_repay_transfer_gas",
            _strict_int(self.v3_flash_repay_transfer_gas, "v3_flash_repay_transfer_gas", 0),
        )


@dataclass(frozen=True)
class UniV4SingletonOpportunity:
    """Multi-hop cyclic arbitrage route executed via ``PoolManager.unlock()``."""

    opportunity_id: str
    chain: str
    settlement_token: str
    settlement_token_price_usd: Decimal
    hops: tuple[UniV4Hop, ...]
    max_flash_amount_token: Decimal
    gas_price_gwei: Decimal
    native_token_price_usd: Decimal
    priority_tip_gwei: Decimal = _ZERO
    l1_data_fee_usd: Decimal = _ZERO
    mev_priority_bribe_usd: Decimal = _ZERO
    fixed_input_amount_token: Decimal | None = None
    min_profit_token: Decimal | None = None
    capture_probability: Decimal = _D("0.72")
    expected_daily_triggers: Decimal = _D("12")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        oid = _strict_identifier(self.opportunity_id, "opportunity_id")
        chain = _strict_identifier(self.chain, "chain").lower()
        stoken = _strict_identifier(self.settlement_token, "settlement_token")
        sprice = _strict_pos_decimal(self.settlement_token_price_usd, "settlement_token_price_usd")
        hops = tuple(_coerce_univ4_hop(h) for h in self.hops)
        if len(hops) < 2:
            raise ValueError("UniV4 singleton cycle requires at least 2 hops")
        seen_hop_ids: set[str] = set()
        for h in hops:
            if h.hop_id in seen_hop_ids:
                raise ValueError(f"duplicate hop_id in route: {h.hop_id!r}")
            seen_hop_ids.add(h.hop_id)
        if hops[0].token_in != stoken:
            raise ValueError(
                f"first hop token_in ({hops[0].token_in!r}) must equal settlement_token ({stoken!r})"
            )
        if hops[-1].token_out != stoken:
            raise ValueError(
                f"last hop token_out ({hops[-1].token_out!r}) must equal settlement_token ({stoken!r})"
            )
        for idx in range(len(hops) - 1):
            if hops[idx].token_out != hops[idx + 1].token_in:
                raise ValueError(
                    f"non-contiguous hop chain at index {idx}: "
                    f"{hops[idx].token_out!r} != {hops[idx + 1].token_in!r}"
                )

        max_fl = _strict_nonneg_decimal(self.max_flash_amount_token, "max_flash_amount_token")
        gas_gwei = _strict_nonneg_decimal(self.gas_price_gwei, "gas_price_gwei")
        tip_gwei = _strict_nonneg_decimal(self.priority_tip_gwei, "priority_tip_gwei")
        native_px = _strict_pos_decimal(self.native_token_price_usd, "native_token_price_usd")
        l1_fee = _strict_nonneg_decimal(self.l1_data_fee_usd, "l1_data_fee_usd")
        bribe = _strict_nonneg_decimal(self.mev_priority_bribe_usd, "mev_priority_bribe_usd")
        fixed_in = (
            None
            if self.fixed_input_amount_token is None
            else _strict_nonneg_decimal(self.fixed_input_amount_token, "fixed_input_amount_token")
        )
        min_pt = (
            None
            if self.min_profit_token is None
            else _strict_nonneg_decimal(self.min_profit_token, "min_profit_token")
        )
        cap_p = _strict_share(self.capture_probability, "capture_probability")
        daily_tr = _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "settlement_token", stoken)
        object.__setattr__(self, "settlement_token_price_usd", sprice)
        object.__setattr__(self, "hops", hops)
        object.__setattr__(self, "max_flash_amount_token", max_fl)
        object.__setattr__(self, "gas_price_gwei", gas_gwei)
        object.__setattr__(self, "priority_tip_gwei", tip_gwei)
        object.__setattr__(self, "native_token_price_usd", native_px)
        object.__setattr__(self, "l1_data_fee_usd", l1_fee)
        object.__setattr__(self, "mev_priority_bribe_usd", bribe)
        object.__setattr__(self, "fixed_input_amount_token", fixed_in)
        object.__setattr__(self, "min_profit_token", min_pt)
        object.__setattr__(self, "capture_probability", cap_p)
        object.__setattr__(self, "expected_daily_triggers", daily_tr)
        object.__setattr__(self, "timestamp_ms", ts)


@dataclass(frozen=True)
class UniV4HopDelta:
    """Exact per-hop transient-storage execution record inside ``unlockCallback``."""

    hop_id: str
    pool_id: str
    token_in: str
    token_out: str
    amount_in: Decimal
    amount_out: Decimal
    effective_fee_bps: Decimal
    is_dynamic_fee_hook: bool
    hook_fee_lag_bps: Decimal
    hook_lag_blocks: int
    transient_delta_in: Decimal
    transient_delta_out: Decimal


@dataclass(frozen=True)
class UniV4SingletonResult:
    """Exact evaluation output for a Uniswap V4 Singleton flash-accounting route."""

    engine: str
    opportunity_id: str
    chain: str
    settlement_token: str
    hop_count: int
    executable: bool
    action: str
    skip_reason: str | None
    zero_collateral_required: bool
    flash_accounting_fee_bps: Decimal
    intermediate_erc20_transfers: int
    settlement_take_transfers: int
    intermediate_deltas_zero: bool
    post_take_nonzero_delta_count: int
    net_currency_deltas: dict[str, Decimal]
    hop_deltas: tuple[UniV4HopDelta, ...]
    cyclic_spot_multiplier: Decimal
    cyclic_post_fee_multiplier: Decimal
    dynamic_fee_hook_hops: int
    total_hook_fee_lag_bps: Decimal
    max_hook_lag_blocks: int
    unconstrained_optimal_input_token: Decimal
    optimal_input_token: Decimal
    optimal_input_usd: Decimal
    final_output_token: Decimal
    profit_delta_token: Decimal
    min_profit_token_required: Decimal
    v4_total_gas_units: int
    v3_equivalent_gas_units: int
    gas_saved_units: int
    gas_savings_pct: Decimal
    v4_gas_cost_usd: Decimal
    v3_equivalent_gas_cost_usd: Decimal
    gas_savings_usd: Decimal
    v4_unlock_exclusivity_edge: bool
    gross_profit_usd: Decimal
    flash_accounting_fee_usd: Decimal
    mev_priority_bribe_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    v3_equivalent_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    expected_net_profit_usd: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None


def _coerce_univ4_hop(raw: UniV4Hop | Mapping[str, Any]) -> UniV4Hop:
    if isinstance(raw, UniV4Hop):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        allowed = set(UniV4Hop.__dataclass_fields__.keys())
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown UniV4Hop keys: {sorted(unknown)}")
        return UniV4Hop(**raw)
    raise ValueError(f"unsupported UniV4Hop type: {type(raw).__name__}")


def _coerce_univ4_opp(raw: UniV4SingletonOpportunity | Mapping[str, Any]) -> UniV4SingletonOpportunity:
    if isinstance(raw, UniV4SingletonOpportunity):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        allowed = set(UniV4SingletonOpportunity.__dataclass_fields__.keys())
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown UniV4SingletonOpportunity keys: {sorted(unknown)}")
        return UniV4SingletonOpportunity(**raw)
    raise ValueError(f"unsupported UniV4SingletonOpportunity type: {type(raw).__name__}")


def evaluate_univ4_singleton_arb(
    opportunity: UniV4SingletonOpportunity | Mapping[str, Any],
    *,
    config: UniV4SingletonConfig | None = None,
    now_ms: int | None = None,
) -> UniV4SingletonResult:
    """Evaluate a Uniswap V4 ``PoolManager.unlock()`` zero-fee flash-accounting arb route."""
    opp = _coerce_univ4_opp(opportunity)
    cfg = config if config is not None else UniV4SingletonConfig()
    if not isinstance(cfg, UniV4SingletonConfig):
        raise ValueError("config must be a UniV4SingletonConfig instance")

    age_ms, freshness_err = _check_telemetry_freshness(opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms)
    hop_count = len(opp.hops)
    min_profit_tok = opp.min_profit_token if opp.min_profit_token is not None else cfg.min_profit_delta_token

    with localcontext(_CTX):
        # 1. Exact Möbius composition of k constant-product hops: y_k(Q) = (A * Q) / (1 + B * Q)
        spot_mult = _ONE
        A = _ONE
        B = _ZERO
        dyn_hops = 0
        total_lag_bps = _ZERO
        max_lag_blocks = 0
        total_hook_gas = 0

        for h in opp.hops:
            spot_mult *= h.spot_price_out_per_in
            fee_frac = h.effective_fee_bps / _BPS
            one_minus_f = _ONE - fee_frac
            a_i = one_minus_f * h.spot_price_out_per_in
            b_i = (h.impact_coefficient * one_minus_f) / h.pool_liquidity_in_units
            B = B + b_i * A
            A = A * a_i
            if h.is_dynamic_fee_hook:
                dyn_hops += 1
            total_lag_bps += h.hook_fee_lag_bps
            if h.hook_lag_blocks > max_lag_blocks:
                max_lag_blocks = h.hook_lag_blocks
            total_hook_gas += h.before_swap_gas_overhead + h.after_swap_gas_overhead

        # Global optimum Q_unc* = (sqrt(A) - 1) / B when A > 1
        if A > _ONE and B > _ZERO:
            q_unc = (A.sqrt() - _ONE) / B
        else:
            q_unc = _ZERO

        if opp.fixed_input_amount_token is not None:
            q_opt = min(opp.fixed_input_amount_token, opp.max_flash_amount_token)
        else:
            q_opt = min(q_unc, opp.max_flash_amount_token)
        if q_opt < _ZERO:
            q_opt = _ZERO

        # 2. Hop-by-hop EIP-1153 transient storage (TSTORE/TLOAD) delta simulation
        deltas: dict[str, Decimal] = {}
        hop_records: list[UniV4HopDelta] = []
        cur_amt = q_opt

        for h in opp.hops:
            fee_frac = h.effective_fee_bps / _BPS
            eff_in = cur_amt * (_ONE - fee_frac)
            if cur_amt > _ZERO:
                denom = _ONE + (h.impact_coefficient * eff_in) / h.pool_liquidity_in_units
                out_amt = (eff_in * h.spot_price_out_per_in) / denom
            else:
                out_amt = _ZERO

            deltas[h.token_in] = deltas.get(h.token_in, _ZERO) - cur_amt
            deltas[h.token_out] = deltas.get(h.token_out, _ZERO) + out_amt

            hop_records.append(
                UniV4HopDelta(
                    hop_id=h.hop_id,
                    pool_id=h.pool_id,
                    token_in=h.token_in,
                    token_out=h.token_out,
                    amount_in=cur_amt,
                    amount_out=out_amt,
                    effective_fee_bps=h.effective_fee_bps,
                    is_dynamic_fee_hook=h.is_dynamic_fee_hook,
                    hook_fee_lag_bps=h.hook_fee_lag_bps,
                    hook_lag_blocks=h.hook_lag_blocks,
                    transient_delta_in=-cur_amt,
                    transient_delta_out=out_amt,
                )
            )
            cur_amt = out_amt

        final_out = cur_amt
        profit_delta_token = deltas.get(opp.settlement_token, _ZERO)

        # Verify exact currencyDelta == 0 on EVERY non-settlement intermediate token!
        intermediate_deltas_zero = all(
            val == _ZERO for tok, val in deltas.items() if tok != opp.settlement_token
        )
        # After single PoolManager.take(settlement_token, treasury, profit_delta_token):
        # if profit_delta_token >= 0 and intermediate_deltas_zero, NonzeroDeltaCount == 0!
        post_take_nonzero = sum(
            1 for tok, val in deltas.items() if tok != opp.settlement_token and val != _ZERO
        )
        if profit_delta_token < _ZERO:
            post_take_nonzero += 1

        # 3. Exact EVM gas accounting: UniV4 Singleton vs UniV3 per-pool multi-hop
        v4_gas_units = (
            cfg.tx_base_gas_units
            + cfg.v4_unlock_overhead_gas
            + hop_count * (cfg.v4_per_hop_swap_gas + cfg.v4_transient_delta_op_gas)
            + total_hook_gas
            + cfg.v4_single_take_gas
        )
        v3_gas_units = (
            cfg.tx_base_gas_units
            + hop_count * cfg.v3_per_hop_swap_gas
            + max(0, hop_count - 1) * cfg.v3_per_intermediate_erc20_transfer_gas
            + cfg.v3_flash_repay_transfer_gas
        )
        gas_saved_units = v3_gas_units - v4_gas_units
        gas_savings_pct = (_D(gas_saved_units) / _D(v3_gas_units)) * _HUNDRED

        v4_gas_usd = _quant_usd(
            _gas_usd_from_units(
                v4_gas_units,
                opp.gas_price_gwei,
                opp.priority_tip_gwei,
                opp.native_token_price_usd,
                opp.l1_data_fee_usd,
            )
        )
        v3_gas_usd = _quant_usd(
            _gas_usd_from_units(
                v3_gas_units,
                opp.gas_price_gwei,
                opp.priority_tip_gwei,
                opp.native_token_price_usd,
                opp.l1_data_fee_usd,
            )
        )
        gas_savings_usd = _quant_usd(v3_gas_usd - v4_gas_usd)

        # 4. Exact additive PnL conservation (0 bp flash accounting fee!)
        opt_in_usd = _quant_usd(q_opt * opp.settlement_token_price_usd)
        gross_usd = _quant_usd(profit_delta_token * opp.settlement_token_price_usd) if profit_delta_token > _ZERO else _ZERO
        flash_fee_usd = _ZERO
        bribe_usd = _quant_usd(opp.mev_priority_bribe_usd)
        total_cost_usd = _quant_usd(v4_gas_usd + flash_fee_usd + bribe_usd)
        raw_net_usd = _quant_usd(gross_usd - total_cost_usd)

        v3_total_cost_usd = _quant_usd(v3_gas_usd + bribe_usd)
        v3_net_usd = _quant_usd(gross_usd - v3_total_cost_usd)

        # 5. Execution gating (fail closed on freshness, conservation, min_profit, net hurdle)
        skip_reason: str | None = freshness_err
        if skip_reason is None and not intermediate_deltas_zero:
            skip_reason = "INTERMEDIATE_DELTA_CONSERVATION_FAILED"
        if skip_reason is None and q_opt <= _ZERO:
            skip_reason = "NO_POSITIVE_CYCLIC_EDGE"
        if skip_reason is None and profit_delta_token < min_profit_tok:
            skip_reason = "BELOW_MIN_PROFIT_DELTA_TOKEN"
        if skip_reason is None and raw_net_usd < cfg.min_net_profit_usd:
            skip_reason = "BELOW_MIN_NET_PROFIT_USD"

        executable = skip_reason is None
        v4_exclusivity = executable and (v3_net_usd < cfg.min_net_profit_usd)

        exec_gross = gross_usd if executable else _ZERO
        exec_cost = total_cost_usd if executable else _ZERO
        exec_net = _quant_usd(exec_gross - exec_cost) if executable else _ZERO
        exp_net = _quant_usd(exec_net * opp.capture_probability) if executable else _ZERO
        daily_ev = _quant_usd(exp_net * opp.expected_daily_triggers) if executable else _ZERO

        venue_meta = UNIV4_VENUE_CATALOG.get(opp.chain)
        chain_mult = venue_meta["priority_multiplier"] if venue_meta is not None else _ONE
        hook_boost = _D("1.10") if (dyn_hops > 0 and total_lag_bps > _ZERO) else _ONE
        priority_score = _quant_usd(daily_ev * chain_mult * hook_boost) if executable else _ZERO

    return UniV4SingletonResult(
        engine=ENGINE_UNIV4,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        settlement_token=opp.settlement_token,
        hop_count=hop_count,
        executable=executable,
        action=ACTION_EXECUTE if executable else ACTION_SKIP,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        flash_accounting_fee_bps=_ZERO,
        intermediate_erc20_transfers=0,
        settlement_take_transfers=1 if executable else 0,
        intermediate_deltas_zero=intermediate_deltas_zero,
        post_take_nonzero_delta_count=post_take_nonzero,
        net_currency_deltas=deltas,
        hop_deltas=tuple(hop_records),
        cyclic_spot_multiplier=spot_mult,
        cyclic_post_fee_multiplier=A,
        dynamic_fee_hook_hops=dyn_hops,
        total_hook_fee_lag_bps=total_lag_bps,
        max_hook_lag_blocks=max_lag_blocks,
        unconstrained_optimal_input_token=q_unc,
        optimal_input_token=q_opt,
        optimal_input_usd=opt_in_usd,
        final_output_token=final_out,
        profit_delta_token=profit_delta_token,
        min_profit_token_required=min_profit_tok,
        v4_total_gas_units=v4_gas_units,
        v3_equivalent_gas_units=v3_gas_units,
        gas_saved_units=gas_saved_units,
        gas_savings_pct=gas_savings_pct,
        v4_gas_cost_usd=v4_gas_usd,
        v3_equivalent_gas_cost_usd=v3_gas_usd,
        gas_savings_usd=gas_savings_usd,
        v4_unlock_exclusivity_edge=v4_exclusivity,
        gross_profit_usd=gross_usd,
        flash_accounting_fee_usd=flash_fee_usd,
        mev_priority_bribe_usd=bribe_usd,
        total_cost_usd=total_cost_usd,
        raw_net_profit_usd=raw_net_usd,
        v3_equivalent_net_profit_usd=v3_net_usd,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        expected_net_profit_usd=exp_net,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


# ---------------------------------------------------------------------------
# Engine 2: Fluid Protocol Tick-Based Batch Liquidation & Smart Col/Debt
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FluidLiquidatableTick:
    """Single discrete debt/collateral ratio tick inside a Fluid Vault branch."""

    tick_id: int
    branch_id: int
    position_count: int
    tick_debt_usd: Decimal
    tick_collateral_usd: Decimal
    tick_ratio_ltv: Decimal

    def __post_init__(self) -> None:
        tid = _strict_int(self.tick_id, "tick_id", -887_272, 887_272)
        bid = _strict_int(self.branch_id, "branch_id", 0, 1_000_000)
        pcount = _strict_int(self.position_count, "position_count", 1, 1_000_000)
        debt = _strict_pos_decimal(self.tick_debt_usd, "tick_debt_usd")
        col = _strict_pos_decimal(self.tick_collateral_usd, "tick_collateral_usd")
        ltv = _strict_pos_decimal(self.tick_ratio_ltv, "tick_ratio_ltv")
        object.__setattr__(self, "tick_id", tid)
        object.__setattr__(self, "branch_id", bid)
        object.__setattr__(self, "position_count", pcount)
        object.__setattr__(self, "tick_debt_usd", debt)
        object.__setattr__(self, "tick_collateral_usd", col)
        object.__setattr__(self, "tick_ratio_ltv", ltv)


@dataclass(frozen=True)
class FluidTickConfig:
    """Configuration for Fluid tick-batch liquidation & gas-efficiency modeling."""

    min_net_profit_usd: Decimal = _D("5.00")
    max_telemetry_age_ms: int = 20_000
    batch_base_gas_units: int = 165_000
    per_tick_gas_units: int = 18_000
    single_user_equivalent_gas_units: int = 240_000
    max_unwind_share_of_dex: Decimal = _D("0.25")

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_net_profit_usd", _strict_pos_decimal(self.min_net_profit_usd, "min_net_profit_usd"))
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        object.__setattr__(self, "batch_base_gas_units", _strict_int(self.batch_base_gas_units, "batch_base_gas_units", 21_000))
        object.__setattr__(self, "per_tick_gas_units", _strict_int(self.per_tick_gas_units, "per_tick_gas_units", 0))
        object.__setattr__(
            self,
            "single_user_equivalent_gas_units",
            _strict_int(self.single_user_equivalent_gas_units, "single_user_equivalent_gas_units", 21_000),
        )
        object.__setattr__(
            self,
            "max_unwind_share_of_dex",
            _strict_share(self.max_unwind_share_of_dex, "max_unwind_share_of_dex", allow_zero=False, allow_one=True),
        )


@dataclass(frozen=True)
class FluidTickLiquidationOpportunity:
    """Fluid Protocol vault branch with one or more tick-grouped borrower positions."""

    opportunity_id: str
    chain: str
    vault_id: str
    vault_type: str
    collateral_symbol: str
    debt_symbol: str
    liquidation_threshold_ltv: Decimal
    liquidation_penalty_bps: Decimal
    branch_ticks: tuple[FluidLiquidatableTick, ...]
    dex_unwind_liquidity_usd: Decimal
    max_flash_loan_usd: Decimal
    gas_price_gwei: Decimal
    native_token_price_usd: Decimal
    priority_tip_gwei: Decimal = _ZERO
    l1_data_fee_usd: Decimal = _ZERO
    dex_swap_fee_bps: Decimal = _D("5")
    smart_liquidity_fee_rebate_bps: Decimal = _ZERO
    flash_loan_fee_bps: Decimal = _ZERO
    impact_coefficient: Decimal = _ONE
    max_unwind_share_of_dex: Decimal | None = None
    capture_probability: Decimal = _D("0.72")
    expected_daily_triggers: Decimal = _D("2.5")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        oid = _strict_identifier(self.opportunity_id, "opportunity_id")
        chain = _strict_identifier(self.chain, "chain").lower()
        vid = _strict_identifier(self.vault_id, "vault_id")
        vtype = _strict_identifier(self.vault_type, "vault_type").lower()
        if vtype not in VALID_FLUID_VAULT_TYPES:
            raise ValueError(f"vault_type must be one of {sorted(VALID_FLUID_VAULT_TYPES)}, got {vtype!r}")
        csym = _strict_identifier(self.collateral_symbol, "collateral_symbol")
        dsym = _strict_identifier(self.debt_symbol, "debt_symbol")
        lt = _strict_share(self.liquidation_threshold_ltv, "liquidation_threshold_ltv", allow_zero=False, allow_one=False)
        pen_bps = _strict_bps(self.liquidation_penalty_bps, "liquidation_penalty_bps", strict_lt_100pct=True)
        if pen_bps <= _ZERO:
            raise ValueError("liquidation_penalty_bps must be strictly positive")

        ticks = tuple(_coerce_fluid_tick(t) for t in self.branch_ticks)
        if not ticks:
            raise ValueError("branch_ticks must contain at least 1 tick")
        seen_ticks: set[tuple[int, int]] = set()
        for t in ticks:
            key = (t.branch_id, t.tick_id)
            if key in seen_ticks:
                raise ValueError(f"duplicate (branch_id, tick_id) in branch_ticks: {key}")
            seen_ticks.add(key)

        dex_liq = _strict_pos_decimal(self.dex_unwind_liquidity_usd, "dex_unwind_liquidity_usd")
        max_fl = _strict_nonneg_decimal(self.max_flash_loan_usd, "max_flash_loan_usd")
        gas_gwei = _strict_nonneg_decimal(self.gas_price_gwei, "gas_price_gwei")
        tip_gwei = _strict_nonneg_decimal(self.priority_tip_gwei, "priority_tip_gwei")
        native_px = _strict_pos_decimal(self.native_token_price_usd, "native_token_price_usd")
        l1_fee = _strict_nonneg_decimal(self.l1_data_fee_usd, "l1_data_fee_usd")
        dex_fee = _strict_bps(self.dex_swap_fee_bps, "dex_swap_fee_bps", strict_lt_100pct=True)
        rebate = _strict_bps(self.smart_liquidity_fee_rebate_bps, "smart_liquidity_fee_rebate_bps", strict_lt_100pct=True)
        if vtype == FLUID_VAULT_STANDARD and rebate > _ZERO:
            raise ValueError("standard Fluid vault cannot claim non-zero smart_liquidity_fee_rebate_bps")
        if rebate > dex_fee:
            raise ValueError("smart_liquidity_fee_rebate_bps cannot exceed dex_swap_fee_bps")
        fl_fee = _strict_bps(self.flash_loan_fee_bps, "flash_loan_fee_bps", strict_lt_100pct=True)
        k_imp = _strict_pos_decimal(self.impact_coefficient, "impact_coefficient")
        unwind_cap = (
            None
            if self.max_unwind_share_of_dex is None
            else _strict_share(
                self.max_unwind_share_of_dex,
                "max_unwind_share_of_dex",
                allow_zero=False,
                allow_one=True,
            )
        )
        cap_p = _strict_share(self.capture_probability, "capture_probability")
        daily_tr = _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "vault_id", vid)
        object.__setattr__(self, "vault_type", vtype)
        object.__setattr__(self, "collateral_symbol", csym)
        object.__setattr__(self, "debt_symbol", dsym)
        object.__setattr__(self, "liquidation_threshold_ltv", lt)
        object.__setattr__(self, "liquidation_penalty_bps", pen_bps)
        object.__setattr__(self, "branch_ticks", ticks)
        object.__setattr__(self, "dex_unwind_liquidity_usd", dex_liq)
        object.__setattr__(self, "max_flash_loan_usd", max_fl)
        object.__setattr__(self, "gas_price_gwei", gas_gwei)
        object.__setattr__(self, "priority_tip_gwei", tip_gwei)
        object.__setattr__(self, "native_token_price_usd", native_px)
        object.__setattr__(self, "l1_data_fee_usd", l1_fee)
        object.__setattr__(self, "dex_swap_fee_bps", dex_fee)
        object.__setattr__(self, "smart_liquidity_fee_rebate_bps", rebate)
        object.__setattr__(self, "flash_loan_fee_bps", fl_fee)
        object.__setattr__(self, "impact_coefficient", k_imp)
        object.__setattr__(self, "max_unwind_share_of_dex", unwind_cap)
        object.__setattr__(self, "capture_probability", cap_p)
        object.__setattr__(self, "expected_daily_triggers", daily_tr)
        object.__setattr__(self, "timestamp_ms", ts)


@dataclass(frozen=True)
class FluidTickLiquidationResult:
    """Exact tick-batch absorption & gas-efficiency output for Fluid Protocol."""

    engine: str
    opportunity_id: str
    chain: str
    vault_id: str
    vault_type: str
    collateral_symbol: str
    debt_symbol: str
    executable: bool
    action: str
    skip_reason: str | None
    zero_collateral_required: bool
    total_branch_ticks: int
    underwater_ticks_count: int
    underwater_positions_count: int
    absorbed_ticks_count: int
    absorbed_positions_count: int
    total_underwater_debt_usd: Decimal
    bad_debt_capped_usd: Decimal
    max_absorbable_branch_debt_usd: Decimal
    shallow_dex_debt_cap_usd: Decimal
    unconstrained_optimal_debt_usd: Decimal
    optimal_absorbed_debt_usd: Decimal
    seized_collateral_usd: Decimal
    binding_constraint: str
    effective_dex_fee_bps: Decimal
    liquidation_penalty_bps: Decimal
    batch_gas_units: int
    single_user_loop_gas_units: int
    gas_efficiency_multiple: Decimal
    gas_savings_pct: Decimal
    batch_gas_cost_usd: Decimal
    single_user_loop_gas_cost_usd: Decimal
    batch_gas_units_per_usd_liquidated: Decimal
    single_user_gas_units_per_usd_liquidated: Decimal
    batch_gas_usd_per_usd_liquidated: Decimal
    single_user_gas_usd_per_usd_liquidated: Decimal
    gross_liquidation_bonus_usd: Decimal
    dex_swap_fee_usd: Decimal
    dex_slippage_usd: Decimal
    flash_loan_fee_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    single_user_loop_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    expected_net_profit_usd: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None


def _coerce_fluid_tick(raw: FluidLiquidatableTick | Mapping[str, Any]) -> FluidLiquidatableTick:
    if isinstance(raw, FluidLiquidatableTick):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        allowed = set(FluidLiquidatableTick.__dataclass_fields__.keys())
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown FluidLiquidatableTick keys: {sorted(unknown)}")
        return FluidLiquidatableTick(**raw)
    raise ValueError(f"unsupported FluidLiquidatableTick type: {type(raw).__name__}")


def _coerce_fluid_opp(
    raw: FluidTickLiquidationOpportunity | Mapping[str, Any],
) -> FluidTickLiquidationOpportunity:
    if isinstance(raw, FluidTickLiquidationOpportunity):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        allowed = set(FluidTickLiquidationOpportunity.__dataclass_fields__.keys())
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown FluidTickLiquidationOpportunity keys: {sorted(unknown)}")
        return FluidTickLiquidationOpportunity(**raw)
    raise ValueError(f"unsupported FluidTickLiquidationOpportunity type: {type(raw).__name__}")


def evaluate_fluid_tick_liquidation(
    opportunity: FluidTickLiquidationOpportunity | Mapping[str, Any],
    *,
    config: FluidTickConfig | None = None,
    now_ms: int | None = None,
) -> FluidTickLiquidationResult:
    """Evaluate Fluid tick/branch batch liquidation vs per-user loop efficiency."""
    opp = _coerce_fluid_opp(opportunity)
    cfg = config if config is not None else FluidTickConfig()
    if not isinstance(cfg, FluidTickConfig):
        raise ValueError("config must be a FluidTickConfig instance")

    age_ms, freshness_err = _check_telemetry_freshness(opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms)
    unwind_share_cap = (
        opp.max_unwind_share_of_dex
        if opp.max_unwind_share_of_dex is not None
        else cfg.max_unwind_share_of_dex
    )

    with localcontext(_CTX):
        b = opp.liquidation_penalty_bps / _BPS
        one_plus_b = _ONE + b
        eff_dex_fee_bps = opp.dex_swap_fee_bps - opp.smart_liquidity_fee_rebate_bps
        f_dex = eff_dex_fee_bps / _BPS
        f_flash = opp.flash_loan_fee_bps / _BPS

        # Sort underwater ticks from highest LTV downward (Fluid branch absorption order)
        underwater = sorted(
            (t for t in opp.branch_ticks if t.tick_ratio_ltv >= opp.liquidation_threshold_ltv),
            key=lambda t: (-t.tick_ratio_ltv, t.branch_id, t.tick_id),
        )
        underwater_ticks_count = len(underwater)
        underwater_positions_count = sum(t.position_count for t in underwater)

        total_underwater_debt = _ZERO
        max_branch_absorbable = _ZERO
        bad_debt_capped = _ZERO
        tick_absorbable_list: list[tuple[FluidLiquidatableTick, Decimal]] = []

        for t in underwater:
            total_underwater_debt += t.tick_debt_usd
            col_supported_debt = t.tick_collateral_usd / one_plus_b
            absorbable_t = min(t.tick_debt_usd, col_supported_debt)
            bad_debt_capped += max(_ZERO, t.tick_debt_usd - absorbable_t)
            max_branch_absorbable += absorbable_t
            tick_absorbable_list.append((t, absorbable_t))

        shallow_dex_debt_cap = (unwind_share_cap * opp.dex_unwind_liquidity_usd) / one_plus_b

        # Exact concave optimum under hyperbolic DEX unwind impact:
        # U(Q) = (alpha * Q) / (1 + beta * Q), pre-gas Pi(Q) = U(Q) - gamma * Q
        alpha = one_plus_b * (_ONE - f_dex)
        beta = (opp.impact_coefficient * alpha) / opp.dex_unwind_liquidity_usd
        gamma = _ONE + f_flash

        if alpha > gamma and beta > _ZERO:
            q_unc = ((alpha / gamma).sqrt() - _ONE) / beta
        else:
            q_unc = _ZERO

        hard_cap = min(max_branch_absorbable, opp.max_flash_loan_usd, shallow_dex_debt_cap)
        q_opt = min(q_unc, hard_cap)
        if q_opt < _ZERO:
            q_opt = _ZERO

        # Identify binding constraint cleanly
        if underwater_ticks_count == 0 or max_branch_absorbable <= _ZERO:
            binding = "no_underwater_ticks"
        elif q_unc <= _ZERO:
            binding = "negative_marginal_edge"
        elif q_opt == q_unc and q_unc < hard_cap:
            binding = "shallow_dex_optimal_slippage"
        elif hard_cap == shallow_dex_debt_cap and shallow_dex_debt_cap <= max_branch_absorbable and shallow_dex_debt_cap <= opp.max_flash_loan_usd:
            binding = "shallow_dex_share_cap"
        elif hard_cap == opp.max_flash_loan_usd and opp.max_flash_loan_usd < max_branch_absorbable:
            binding = "flash_loan_cap"
        else:
            binding = "branch_absorbable_debt"

        # Determine exact ticks & positions absorbed in branch order
        absorbed_ticks = 0
        absorbed_positions = 0
        remaining = q_opt
        for t, abs_debt in tick_absorbable_list:
            if remaining <= _ZERO:
                break
            if abs_debt <= _ZERO:
                continue
            absorbed_ticks += 1
            if remaining >= abs_debt:
                absorbed_positions += t.position_count
                remaining -= abs_debt
            else:
                frac_pos = (remaining / abs_debt) * _D(t.position_count)
                est_pos = int(frac_pos.to_integral_value(rounding=ROUND_CEILING))
                absorbed_positions += max(1, min(t.position_count, est_pos))
                remaining = _ZERO

        # Gas model: single Fluid tick-batch liquidate() vs per-user Aave/Morpho loop
        if absorbed_ticks > 0:
            batch_gas_units = cfg.batch_base_gas_units + (absorbed_ticks - 1) * cfg.per_tick_gas_units
            single_loop_gas_units = absorbed_positions * cfg.single_user_equivalent_gas_units
            gas_eff_mult = _D(single_loop_gas_units) / _D(batch_gas_units)
            gas_sav_pct = ((_D(single_loop_gas_units - batch_gas_units)) / _D(single_loop_gas_units)) * _HUNDRED
            batch_gas_usd = _quant_usd(
                _gas_usd_from_units(
                    batch_gas_units,
                    opp.gas_price_gwei,
                    opp.priority_tip_gwei,
                    opp.native_token_price_usd,
                    opp.l1_data_fee_usd,
                )
            )
            single_loop_gas_usd = _quant_usd(
                _gas_usd_from_units(
                    single_loop_gas_units,
                    opp.gas_price_gwei,
                    opp.priority_tip_gwei,
                    opp.native_token_price_usd,
                    opp.l1_data_fee_usd * _D(absorbed_positions),
                )
            )
        else:
            batch_gas_units = 0
            single_loop_gas_units = 0
            gas_eff_mult = _ZERO
            gas_sav_pct = _ZERO
            batch_gas_usd = _ZERO
            single_loop_gas_usd = _ZERO

        if q_opt > _ZERO:
            batch_gas_units_per_usd = _D(batch_gas_units) / q_opt
            single_gas_units_per_usd = _D(single_loop_gas_units) / q_opt
            batch_gas_usd_per_usd = batch_gas_usd / q_opt
            single_gas_usd_per_usd = single_loop_gas_usd / q_opt
        else:
            batch_gas_units_per_usd = _ZERO
            single_gas_units_per_usd = _ZERO
            batch_gas_usd_per_usd = _ZERO
            single_gas_usd_per_usd = _ZERO

        # Exact additive PnL conservation
        seized_col = one_plus_b * q_opt
        gross_bonus_usd = _quant_usd(b * q_opt)
        dex_fee_usd = _quant_usd(seized_col * f_dex)
        post_fee_col = seized_col * (_ONE - f_dex)
        unwind_out = (
            post_fee_col / (_ONE + (opp.impact_coefficient * post_fee_col) / opp.dex_unwind_liquidity_usd)
            if post_fee_col > _ZERO
            else _ZERO
        )
        dex_slip_usd = _quant_usd(max(_ZERO, post_fee_col - unwind_out))
        flash_fee_usd = _quant_usd(f_flash * q_opt)

        total_cost_usd = _quant_usd(dex_fee_usd + dex_slip_usd + flash_fee_usd + batch_gas_usd)
        raw_net_usd = _quant_usd(gross_bonus_usd - total_cost_usd)

        single_loop_total_cost = _quant_usd(dex_fee_usd + dex_slip_usd + flash_fee_usd + single_loop_gas_usd)
        single_loop_net_usd = _quant_usd(gross_bonus_usd - single_loop_total_cost)

        skip_reason: str | None = freshness_err
        if skip_reason is None and underwater_ticks_count == 0:
            skip_reason = "NO_UNDERWATER_TICKS"
        if skip_reason is None and q_opt <= _ZERO:
            skip_reason = "NO_ABSORBABLE_PROFITABLE_DEBT"
        if skip_reason is None and raw_net_usd < cfg.min_net_profit_usd:
            skip_reason = "BELOW_MIN_NET_PROFIT_USD"

        executable = skip_reason is None
        exec_gross = gross_bonus_usd if executable else _ZERO
        exec_cost = total_cost_usd if executable else _ZERO
        exec_net = _quant_usd(exec_gross - exec_cost) if executable else _ZERO
        exp_net = _quant_usd(exec_net * opp.capture_probability) if executable else _ZERO
        daily_ev = _quant_usd(exp_net * opp.expected_daily_triggers) if executable else _ZERO

        venue_meta = FLUID_VENUE_CATALOG.get(opp.chain)
        chain_mult = venue_meta["priority_multiplier"] if venue_meta is not None else _ONE
        smart_boost = _D("1.08") if opp.vault_type != FLUID_VAULT_STANDARD else _ONE
        priority_score = _quant_usd(daily_ev * chain_mult * smart_boost) if executable else _ZERO

    return FluidTickLiquidationResult(
        engine=ENGINE_FLUID,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        vault_id=opp.vault_id,
        vault_type=opp.vault_type,
        collateral_symbol=opp.collateral_symbol,
        debt_symbol=opp.debt_symbol,
        executable=executable,
        action=ACTION_EXECUTE if executable else ACTION_SKIP,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        total_branch_ticks=len(opp.branch_ticks),
        underwater_ticks_count=underwater_ticks_count,
        underwater_positions_count=underwater_positions_count,
        absorbed_ticks_count=absorbed_ticks,
        absorbed_positions_count=absorbed_positions,
        total_underwater_debt_usd=_quant_usd(total_underwater_debt),
        bad_debt_capped_usd=_quant_usd(bad_debt_capped),
        max_absorbable_branch_debt_usd=_quant_usd(max_branch_absorbable),
        shallow_dex_debt_cap_usd=_quant_usd(shallow_dex_debt_cap),
        unconstrained_optimal_debt_usd=_quant_usd(q_unc),
        optimal_absorbed_debt_usd=_quant_usd(q_opt),
        seized_collateral_usd=_quant_usd(seized_col),
        binding_constraint=binding,
        effective_dex_fee_bps=eff_dex_fee_bps,
        liquidation_penalty_bps=opp.liquidation_penalty_bps,
        batch_gas_units=batch_gas_units,
        single_user_loop_gas_units=single_loop_gas_units,
        gas_efficiency_multiple=gas_eff_mult,
        gas_savings_pct=gas_sav_pct,
        batch_gas_cost_usd=batch_gas_usd,
        single_user_loop_gas_cost_usd=single_loop_gas_usd,
        batch_gas_units_per_usd_liquidated=batch_gas_units_per_usd,
        single_user_gas_units_per_usd_liquidated=single_gas_units_per_usd,
        batch_gas_usd_per_usd_liquidated=batch_gas_usd_per_usd,
        single_user_gas_usd_per_usd_liquidated=single_gas_usd_per_usd,
        gross_liquidation_bonus_usd=gross_bonus_usd,
        dex_swap_fee_usd=dex_fee_usd,
        dex_slippage_usd=dex_slip_usd,
        flash_loan_fee_usd=flash_fee_usd,
        total_cost_usd=total_cost_usd,
        raw_net_profit_usd=raw_net_usd,
        single_user_loop_net_profit_usd=single_loop_net_usd,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        expected_net_profit_usd=exp_net,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


# ---------------------------------------------------------------------------
# Engine 3: Aave V4 Hub-and-Spoke Dynamic Reverse-Dutch Liquidation Engine
# ---------------------------------------------------------------------------


def compute_aave_v4_reverse_dutch_bonus(
    health_factor: Decimal,
    *,
    base_bonus_bps: Decimal,
    max_bonus_bps: Decimal,
    bonus_slope_per_hf_unit: Decimal,
) -> Decimal:
    """Compute exact Aave V4 dynamic reverse-Dutch liquidation bonus (decimal fraction).

    Formula:
        ``bonus(HF) = min(max_bonus, base_bonus + slope * max(0, 1 - HF))``

    Strictly monotonic non-decreasing as ``HF`` drops below ``1.0``, clamped at
    ``max_bonus``. Returns ``0`` if ``HF >= 1.0``.
    """
    hf = _strict_pos_decimal(health_factor, "health_factor")
    base_bps = _strict_bps(base_bonus_bps, "base_bonus_bps", strict_lt_100pct=True)
    max_bps = _strict_bps(max_bonus_bps, "max_bonus_bps", strict_lt_100pct=True)
    if max_bps < base_bps:
        raise ValueError("max_bonus_bps must be >= base_bonus_bps")
    slope = _strict_nonneg_decimal(bonus_slope_per_hf_unit, "bonus_slope_per_hf_unit")

    if hf >= _ONE:
        return _ZERO
    with localcontext(_CTX):
        base_f = base_bps / _BPS
        max_f = max_bps / _BPS
        raw = base_f + slope * (_ONE - hf)
        return min(max_f, raw)


def compute_aave_v4_thf_debt_to_cover(
    collateral_usd: Decimal,
    debt_usd: Decimal,
    liquidation_threshold: Decimal,
    target_health_factor: Decimal,
    liquidation_bonus: Decimal,
    *,
    dust_debt_threshold_usd: Decimal = _ZERO,
    hub_available_flash_usd: Decimal | None = None,
) -> tuple[Decimal, Decimal, bool, str]:
    """Compute exact Aave V4 variable Target Health Factor (THF) ``debt_to_cover``.

    Restores ``HF' = ((C - x * (1 + B)) * LT) / (D - x) = THF`` via:
        ``x_THF = D * (THF - HF) / (THF - (1 + B) * LT)``

    Returns ``(debt_to_cover, post_liquidation_hf, dust_full_close, cap_reason)``.
    If ``HF >= 1.0``, returns ``(0, HF, False, "health_factor_safe")``.
    """
    col = _strict_pos_decimal(collateral_usd, "collateral_usd")
    debt = _strict_pos_decimal(debt_usd, "debt_usd")
    lt = _strict_share(liquidation_threshold, "liquidation_threshold", allow_zero=False, allow_one=False)
    thf = _strict_pos_decimal(target_health_factor, "target_health_factor")
    if thf <= _ONE:
        raise ValueError("target_health_factor must be strictly > 1.0")
    bonus = _strict_nonneg_decimal(liquidation_bonus, "liquidation_bonus")
    if bonus >= _ONE:
        raise ValueError("liquidation_bonus must be < 1.0")
    dust = _strict_nonneg_decimal(dust_debt_threshold_usd, "dust_debt_threshold_usd")
    hub_cap = (
        None
        if hub_available_flash_usd is None
        else _strict_nonneg_decimal(hub_available_flash_usd, "hub_available_flash_usd")
    )

    with localcontext(_CTX):
        hf = (col * lt) / debt
        if hf >= _ONE:
            return _ZERO, hf, False, "health_factor_safe"

        one_plus_b = _ONE + bonus
        max_col_debt = col / one_plus_b
        full_close_cap = min(debt, max_col_debt)
        denom = thf - one_plus_b * lt

        dust_full_close = False
        cap_reason = "exact_thf_target"

        if denom <= _ZERO:
            x = full_close_cap
            cap_reason = "full_close_denominator_nonpositive"
        else:
            x_thf = debt * (thf - hf) / denom
            if x_thf >= full_close_cap:
                x = full_close_cap
                cap_reason = "full_close_collateral_or_debt_cap"
            else:
                remaining_debt = debt - x_thf
                if dust > _ZERO and remaining_debt < dust:
                    x = full_close_cap
                    dust_full_close = True
                    cap_reason = "dust_threshold_full_close"
                else:
                    x = x_thf

        if hub_cap is not None and x > hub_cap:
            x = hub_cap
            cap_reason = "hub_liquidity_cap"
            dust_full_close = False

        rem_debt = debt - x
        rem_col = max(_ZERO, col - x * one_plus_b)
        if rem_debt <= _ZERO:
            post_hf = _D("999999")
        else:
            post_hf = (rem_col * lt) / rem_debt

        return x, post_hf, dust_full_close, cap_reason


@dataclass(frozen=True)
class AaveV4SpokeConfig:
    """Configuration for Aave V4 Hub-and-Spoke reverse-Dutch liquidation evaluator."""

    min_net_profit_usd: Decimal = _D("5.00")
    max_telemetry_age_ms: int = 20_000
    min_eval_hf: Decimal = _D("0.80")
    dutch_grid_step_hf: Decimal = _D("0.005")
    rival_hazard_sensitivity: Decimal = _D("0.04")
    allow_wait_for_higher_ev: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_net_profit_usd", _strict_pos_decimal(self.min_net_profit_usd, "min_net_profit_usd"))
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        min_hf = _strict_share(self.min_eval_hf, "min_eval_hf", allow_zero=False, allow_one=False)
        step_hf = _strict_share(self.dutch_grid_step_hf, "dutch_grid_step_hf", allow_zero=False, allow_one=False)
        if step_hf > _D("0.1"):
            raise ValueError("dutch_grid_step_hf must be <= 0.1")
        sens = _strict_nonneg_decimal(self.rival_hazard_sensitivity, "rival_hazard_sensitivity")
        wait_flag = _strict_bool(self.allow_wait_for_higher_ev, "allow_wait_for_higher_ev")
        object.__setattr__(self, "min_eval_hf", min_hf)
        object.__setattr__(self, "dutch_grid_step_hf", step_hf)
        object.__setattr__(self, "rival_hazard_sensitivity", sens)
        object.__setattr__(self, "allow_wait_for_higher_ev", wait_flag)


@dataclass(frozen=True)
class AaveV4SpokePosition:
    """Aave V4 Spoke borrower position connected to a unified Liquidity Hub."""

    opportunity_id: str
    chain: str
    hub_id: str
    spoke_id: str
    collateral_symbol: str
    debt_symbol: str
    collateral_usd: Decimal
    debt_usd: Decimal
    liquidation_threshold: Decimal
    target_health_factor: Decimal
    base_bonus_bps: Decimal
    max_bonus_bps: Decimal
    bonus_slope_per_hf_unit: Decimal
    hub_available_flash_usd: Decimal
    dex_unwind_liquidity_usd: Decimal
    gas_cost_usd: Decimal
    dust_debt_threshold_usd: Decimal = _D("500")
    hub_flash_fee_bps: Decimal = _ZERO
    dex_swap_fee_bps: Decimal = _D("5")
    impact_coefficient: Decimal = _ONE
    svr_auction_tax_share: Decimal = _ZERO
    rival_fixed_bid_usd: Decimal = _ZERO
    rival_gas_cost_usd: Decimal = _D("1.00")
    rival_unwind_extra_bps: Decimal = _D("5")
    rival_trigger_profit_usd: Decimal = _D("25.00")
    collateral_price_drift_bps_per_sec: Decimal = _D("5.0")
    capture_probability: Decimal = _D("0.75")
    expected_daily_triggers: Decimal = _D("2.0")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        oid = _strict_identifier(self.opportunity_id, "opportunity_id")
        chain = _strict_identifier(self.chain, "chain").lower()
        hub_id = _strict_identifier(self.hub_id, "hub_id")
        spoke_id = _strict_identifier(self.spoke_id, "spoke_id")
        csym = _strict_identifier(self.collateral_symbol, "collateral_symbol")
        dsym = _strict_identifier(self.debt_symbol, "debt_symbol")
        col = _strict_pos_decimal(self.collateral_usd, "collateral_usd")
        debt = _strict_pos_decimal(self.debt_usd, "debt_usd")
        lt = _strict_share(self.liquidation_threshold, "liquidation_threshold", allow_zero=False, allow_one=False)
        thf = _strict_pos_decimal(self.target_health_factor, "target_health_factor")
        if thf <= _ONE:
            raise ValueError("target_health_factor must be strictly > 1.0")
        base_b = _strict_bps(self.base_bonus_bps, "base_bonus_bps", strict_lt_100pct=True)
        max_b = _strict_bps(self.max_bonus_bps, "max_bonus_bps", strict_lt_100pct=True)
        if max_b < base_b:
            raise ValueError("max_bonus_bps must be >= base_bonus_bps")
        slope = _strict_nonneg_decimal(self.bonus_slope_per_hf_unit, "bonus_slope_per_hf_unit")
        hub_fl = _strict_nonneg_decimal(self.hub_available_flash_usd, "hub_available_flash_usd")
        dex_liq = _strict_pos_decimal(self.dex_unwind_liquidity_usd, "dex_unwind_liquidity_usd")
        gas = _strict_nonneg_decimal(self.gas_cost_usd, "gas_cost_usd")
        dust = _strict_nonneg_decimal(self.dust_debt_threshold_usd, "dust_debt_threshold_usd")
        hfee = _strict_bps(self.hub_flash_fee_bps, "hub_flash_fee_bps", strict_lt_100pct=True)
        dfee = _strict_bps(self.dex_swap_fee_bps, "dex_swap_fee_bps", strict_lt_100pct=True)
        k_imp = _strict_pos_decimal(self.impact_coefficient, "impact_coefficient")
        svr_share = _strict_share(self.svr_auction_tax_share, "svr_auction_tax_share", allow_zero=True, allow_one=False)
        rival_fixed = _strict_nonneg_decimal(self.rival_fixed_bid_usd, "rival_fixed_bid_usd")
        rival_gas = _strict_nonneg_decimal(self.rival_gas_cost_usd, "rival_gas_cost_usd")
        rival_extra = _strict_bps(self.rival_unwind_extra_bps, "rival_unwind_extra_bps", strict_lt_100pct=True)
        rival_trig = _strict_nonneg_decimal(self.rival_trigger_profit_usd, "rival_trigger_profit_usd")
        drift = _strict_nonneg_decimal(self.collateral_price_drift_bps_per_sec, "collateral_price_drift_bps_per_sec")
        cap_p = _strict_share(self.capture_probability, "capture_probability")
        daily_tr = _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "hub_id", hub_id)
        object.__setattr__(self, "spoke_id", spoke_id)
        object.__setattr__(self, "collateral_symbol", csym)
        object.__setattr__(self, "debt_symbol", dsym)
        object.__setattr__(self, "collateral_usd", col)
        object.__setattr__(self, "debt_usd", debt)
        object.__setattr__(self, "liquidation_threshold", lt)
        object.__setattr__(self, "target_health_factor", thf)
        object.__setattr__(self, "base_bonus_bps", base_b)
        object.__setattr__(self, "max_bonus_bps", max_b)
        object.__setattr__(self, "bonus_slope_per_hf_unit", slope)
        object.__setattr__(self, "hub_available_flash_usd", hub_fl)
        object.__setattr__(self, "dex_unwind_liquidity_usd", dex_liq)
        object.__setattr__(self, "gas_cost_usd", gas)
        object.__setattr__(self, "dust_debt_threshold_usd", dust)
        object.__setattr__(self, "hub_flash_fee_bps", hfee)
        object.__setattr__(self, "dex_swap_fee_bps", dfee)
        object.__setattr__(self, "impact_coefficient", k_imp)
        object.__setattr__(self, "svr_auction_tax_share", svr_share)
        object.__setattr__(self, "rival_fixed_bid_usd", rival_fixed)
        object.__setattr__(self, "rival_gas_cost_usd", rival_gas)
        object.__setattr__(self, "rival_unwind_extra_bps", rival_extra)
        object.__setattr__(self, "rival_trigger_profit_usd", rival_trig)
        object.__setattr__(self, "collateral_price_drift_bps_per_sec", drift)
        object.__setattr__(self, "capture_probability", cap_p)
        object.__setattr__(self, "expected_daily_triggers", daily_tr)
        object.__setattr__(self, "timestamp_ms", ts)


@dataclass(frozen=True)
class AaveV4DutchPoint:
    """Single point on the Aave V4 dynamic reverse-Dutch liquidation curve."""

    health_factor: Decimal
    bonus_bps: Decimal
    debt_to_cover_usd: Decimal
    self_net_profit_usd: Decimal
    rival_svr_bid_usd: Decimal
    net_after_rival_usd: Decimal
    win_probability: Decimal
    expected_net_profit_usd: Decimal


@dataclass(frozen=True)
class AaveV4SpokeLiquidationResult:
    """Exact Aave V4 Hub-and-Spoke THF & reverse-Dutch liquidation evaluation."""

    engine: str
    opportunity_id: str
    chain: str
    hub_id: str
    spoke_id: str
    collateral_symbol: str
    debt_symbol: str
    executable: bool
    action: str
    skip_reason: str | None
    zero_collateral_required: bool
    current_health_factor: Decimal
    target_health_factor: Decimal
    current_bonus_bps: Decimal
    current_debt_to_cover_usd: Decimal
    current_seized_collateral_usd: Decimal
    post_liquidation_health_factor: Decimal
    dust_full_close_triggered: bool
    thf_cap_reason: str
    gross_liquidation_bonus_usd: Decimal
    dex_swap_fee_usd: Decimal
    dex_slippage_usd: Decimal
    hub_flash_fee_usd: Decimal
    gas_cost_usd: Decimal
    rival_svr_bid_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    current_win_probability: Decimal
    current_expected_net_usd: Decimal
    optimal_execution_hf: Decimal | None
    optimal_bonus_bps: Decimal | None
    optimal_debt_to_cover_usd: Decimal | None
    optimal_net_after_rival_usd: Decimal | None
    optimal_expected_net_usd: Decimal | None
    optimal_wait_seconds: Decimal | None
    optimal_execution_timestamp_ms: int | None
    reverse_dutch_bonus_monotonic: bool
    reverse_dutch_curve: tuple[AaveV4DutchPoint, ...]
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    expected_net_profit_usd: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None


def _coerce_aave_v4_pos(raw: AaveV4SpokePosition | Mapping[str, Any]) -> AaveV4SpokePosition:
    if isinstance(raw, AaveV4SpokePosition):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        allowed = set(AaveV4SpokePosition.__dataclass_fields__.keys())
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown AaveV4SpokePosition keys: {sorted(unknown)}")
        return AaveV4SpokePosition(**raw)
    raise ValueError(f"unsupported AaveV4SpokePosition type: {type(raw).__name__}")


def _eval_aave_v4_at_hf(
    pos: AaveV4SpokePosition,
    cfg: AaveV4SpokeConfig,
    hf_eval: Decimal,
) -> dict[str, Any]:
    """Evaluate exact Aave V4 economics at a candidate Health Factor ``hf_eval``."""
    with localcontext(_CTX):
        col_at_hf = (hf_eval * pos.debt_usd) / pos.liquidation_threshold
        bonus = compute_aave_v4_reverse_dutch_bonus(
            hf_eval,
            base_bonus_bps=pos.base_bonus_bps,
            max_bonus_bps=pos.max_bonus_bps,
            bonus_slope_per_hf_unit=pos.bonus_slope_per_hf_unit,
        )
        debt_to_cover, post_hf, dust_close, cap_reason = compute_aave_v4_thf_debt_to_cover(
            col_at_hf,
            pos.debt_usd,
            pos.liquidation_threshold,
            pos.target_health_factor,
            bonus,
            dust_debt_threshold_usd=pos.dust_debt_threshold_usd,
            hub_available_flash_usd=pos.hub_available_flash_usd,
        )

        f_dex = pos.dex_swap_fee_bps / _BPS
        f_hub = pos.hub_flash_fee_bps / _BPS
        seized_col = debt_to_cover * (_ONE + bonus)

        gross_bonus_usd = _quant_usd(bonus * debt_to_cover)
        dex_fee_usd = _quant_usd(seized_col * f_dex)
        post_fee_col = seized_col * (_ONE - f_dex)
        unwind_out = (
            post_fee_col / (_ONE + (pos.impact_coefficient * post_fee_col) / pos.dex_unwind_liquidity_usd)
            if post_fee_col > _ZERO
            else _ZERO
        )
        dex_slip_usd = _quant_usd(max(_ZERO, post_fee_col - unwind_out))
        hub_fee_usd = _quant_usd(f_hub * debt_to_cover)
        gas_usd = _quant_usd(pos.gas_cost_usd)

        pre_rival_cost = _quant_usd(dex_fee_usd + dex_slip_usd + hub_fee_usd + gas_usd)
        self_net = _quant_usd(gross_bonus_usd - pre_rival_cost)

        # Rival SVR / searcher economics & competitive bid
        rival_extra_usd = seized_col * (pos.rival_unwind_extra_bps / _BPS)
        rival_pre_bid_net = (
            gross_bonus_usd
            - dex_fee_usd
            - dex_slip_usd
            - hub_fee_usd
            - pos.rival_gas_cost_usd
            - rival_extra_usd
        )
        rival_svr_bid = _quant_usd(
            max(_ZERO, pos.svr_auction_tax_share * max(_ZERO, rival_pre_bid_net) + pos.rival_fixed_bid_usd)
        )
        total_cost = _quant_usd(pre_rival_cost + rival_svr_bid)
        net_after_rival = _quant_usd(gross_bonus_usd - total_cost)

        # Rational rival-sniping survival probability (pure Decimal, zero floats)
        rival_excess = max(_ZERO, rival_pre_bid_net - pos.rival_trigger_profit_usd)
        win_prob = pos.capture_probability / (_ONE + cfg.rival_hazard_sensitivity * rival_excess)
        exp_net = _quant_usd(max(_ZERO, net_after_rival) * win_prob) if net_after_rival > _ZERO else _ZERO

        return {
            "hf": hf_eval,
            "bonus": bonus,
            "bonus_bps": bonus * _BPS,
            "debt_to_cover": _quant_usd(debt_to_cover),
            "seized_col": _quant_usd(seized_col),
            "post_hf": post_hf,
            "dust_close": dust_close,
            "cap_reason": cap_reason,
            "gross_bonus_usd": gross_bonus_usd,
            "dex_fee_usd": dex_fee_usd,
            "dex_slip_usd": dex_slip_usd,
            "hub_fee_usd": hub_fee_usd,
            "gas_usd": gas_usd,
            "rival_svr_bid": rival_svr_bid,
            "total_cost": total_cost,
            "self_net": self_net,
            "net_after_rival": net_after_rival,
            "win_prob": win_prob,
            "exp_net": exp_net,
        }


def evaluate_aave_v4_spoke_liquidation(
    position: AaveV4SpokePosition | Mapping[str, Any],
    *,
    config: AaveV4SpokeConfig | None = None,
    now_ms: int | None = None,
) -> AaveV4SpokeLiquidationResult:
    """Evaluate Aave V4 Hub-and-Spoke THF & dynamic reverse-Dutch liquidation."""
    pos = _coerce_aave_v4_pos(position)
    cfg = config if config is not None else AaveV4SpokeConfig()
    if not isinstance(cfg, AaveV4SpokeConfig):
        raise ValueError("config must be an AaveV4SpokeConfig instance")

    age_ms, freshness_err = _check_telemetry_freshness(pos.timestamp_ms, now_ms, cfg.max_telemetry_age_ms)
    clock_ms = pos.timestamp_ms if now_ms is None else _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)

    with localcontext(_CTX):
        current_hf = (pos.collateral_usd * pos.liquidation_threshold) / pos.debt_usd
        cur = _eval_aave_v4_at_hf(pos, cfg, current_hf)

        # Build strictly descending candidate HF grid for the reverse-Dutch schedule
        upper_hf = min(current_hf, _D("0.999"))
        lower_hf = min(cfg.min_eval_hf, upper_hf)
        candidate_hfs: set[Decimal] = set()
        if current_hf < _ONE:
            candidate_hfs.add(current_hf)
        # Include exact max-bonus saturation HF if within [lower_hf, upper_hf]
        if pos.bonus_slope_per_hf_unit > _ZERO:
            sat_hf = _ONE - ((pos.max_bonus_bps - pos.base_bonus_bps) / _BPS) / pos.bonus_slope_per_hf_unit
            if lower_hf <= sat_hf <= upper_hf:
                candidate_hfs.add(sat_hf)

        cursor = upper_hf
        max_steps = 200
        step_i = 0
        while cursor >= lower_hf and step_i < max_steps:
            candidate_hfs.add(cursor)
            cursor -= cfg.dutch_grid_step_hf
            step_i += 1
        candidate_hfs.add(lower_hf)

        sorted_hfs = sorted((h for h in candidate_hfs if _ZERO < h < _ONE), reverse=True)
        curve_points: list[AaveV4DutchPoint] = []
        best_pt: AaveV4DutchPoint | None = None

        for h in sorted_hfs:
            ev = _eval_aave_v4_at_hf(pos, cfg, h)
            pt = AaveV4DutchPoint(
                health_factor=h,
                bonus_bps=ev["bonus_bps"],
                debt_to_cover_usd=ev["debt_to_cover"],
                self_net_profit_usd=ev["self_net"],
                rival_svr_bid_usd=ev["rival_svr_bid"],
                net_after_rival_usd=ev["net_after_rival"],
                win_probability=ev["win_prob"],
                expected_net_profit_usd=ev["exp_net"],
            )
            curve_points.append(pt)
            if pt.net_after_rival_usd >= cfg.min_net_profit_usd:
                if best_pt is None or (
                    pt.expected_net_profit_usd > best_pt.expected_net_profit_usd
                    or (
                        pt.expected_net_profit_usd == best_pt.expected_net_profit_usd
                        and pt.health_factor > best_pt.health_factor
                    )
                ):
                    best_pt = pt

        # Verify strict monotonicity: as HF decreases along sorted_hfs, bonus_bps is non-decreasing
        monotonic = all(
            curve_points[i + 1].bonus_bps >= curve_points[i].bonus_bps
            for i in range(len(curve_points) - 1)
        )

        # Compute optimal execution timing from current_hf to best_pt.health_factor
        opt_hf: Decimal | None = None
        opt_bonus_bps: Decimal | None = None
        opt_debt: Decimal | None = None
        opt_net: Decimal | None = None
        opt_ev: Decimal | None = None
        opt_wait_s: Decimal | None = None
        opt_ts_ms: int | None = None

        if best_pt is not None:
            opt_hf = best_pt.health_factor
            opt_bonus_bps = best_pt.bonus_bps
            opt_debt = best_pt.debt_to_cover_usd
            opt_net = best_pt.net_after_rival_usd
            opt_ev = best_pt.expected_net_profit_usd
            if current_hf < _ONE and opt_hf >= current_hf:
                opt_wait_s = _ZERO
                opt_ts_ms = clock_ms
            elif pos.collateral_price_drift_bps_per_sec > _ZERO and current_hf > opt_hf:
                drop_frac = (current_hf - opt_hf) / current_hf
                opt_wait_s = (drop_frac * _BPS) / pos.collateral_price_drift_bps_per_sec
                delta_ms = int((opt_wait_s * _MS_PER_SECOND).to_integral_value(rounding=ROUND_CEILING))
                opt_ts_ms = min(_MAX_EPOCH_MS, clock_ms + delta_ms)

        # Execution gating
        skip_reason: str | None = freshness_err
        action = ACTION_SKIP
        if skip_reason is None:
            if current_hf >= _ONE:
                skip_reason = "HEALTH_FACTOR_SAFE"
                action = ACTION_WAIT_REVERSE_DUTCH if best_pt is not None else ACTION_SKIP
            elif cur["debt_to_cover"] <= _ZERO:
                skip_reason = "ZERO_DEBT_TO_COVER"
            elif cur["net_after_rival"] < cfg.min_net_profit_usd:
                skip_reason = "WAIT_REVERSE_DUTCH_BONUS" if best_pt is not None else "BELOW_MIN_NET_PROFIT_USD"
                action = ACTION_WAIT_REVERSE_DUTCH if best_pt is not None else ACTION_SKIP
            elif (
                cfg.allow_wait_for_higher_ev
                and best_pt is not None
                and best_pt.health_factor < current_hf
                and best_pt.expected_net_profit_usd > cur["exp_net"]
            ):
                skip_reason = "WAIT_HIGHER_REVERSE_DUTCH_EV"
                action = ACTION_WAIT_REVERSE_DUTCH
            else:
                action = ACTION_EXECUTE

        executable = action == ACTION_EXECUTE
        exec_gross = cur["gross_bonus_usd"] if executable else _ZERO
        exec_cost = cur["total_cost"] if executable else _ZERO
        exec_net = _quant_usd(exec_gross - exec_cost) if executable else _ZERO
        exp_net = cur["exp_net"] if executable else _ZERO
        daily_ev = _quant_usd(exp_net * pos.expected_daily_triggers) if executable else _ZERO

        venue_meta = AAVE_V4_VENUE_CATALOG.get(pos.chain)
        chain_mult = venue_meta["priority_multiplier"] if venue_meta is not None else _ONE
        non_svr_boost = _D("1.12") if pos.svr_auction_tax_share == _ZERO else _ONE
        priority_score = _quant_usd(daily_ev * chain_mult * non_svr_boost) if executable else _ZERO

    return AaveV4SpokeLiquidationResult(
        engine=ENGINE_AAVE_V4,
        opportunity_id=pos.opportunity_id,
        chain=pos.chain,
        hub_id=pos.hub_id,
        spoke_id=pos.spoke_id,
        collateral_symbol=pos.collateral_symbol,
        debt_symbol=pos.debt_symbol,
        executable=executable,
        action=action,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        current_health_factor=current_hf,
        target_health_factor=pos.target_health_factor,
        current_bonus_bps=cur["bonus_bps"],
        current_debt_to_cover_usd=cur["debt_to_cover"],
        current_seized_collateral_usd=cur["seized_col"],
        post_liquidation_health_factor=cur["post_hf"],
        dust_full_close_triggered=cur["dust_close"],
        thf_cap_reason=cur["cap_reason"],
        gross_liquidation_bonus_usd=cur["gross_bonus_usd"],
        dex_swap_fee_usd=cur["dex_fee_usd"],
        dex_slippage_usd=cur["dex_slip_usd"],
        hub_flash_fee_usd=cur["hub_fee_usd"],
        gas_cost_usd=cur["gas_usd"],
        rival_svr_bid_usd=cur["rival_svr_bid"],
        total_cost_usd=cur["total_cost"],
        raw_net_profit_usd=cur["net_after_rival"],
        current_win_probability=cur["win_prob"],
        current_expected_net_usd=cur["exp_net"],
        optimal_execution_hf=opt_hf,
        optimal_bonus_bps=opt_bonus_bps,
        optimal_debt_to_cover_usd=opt_debt,
        optimal_net_after_rival_usd=opt_net,
        optimal_expected_net_usd=opt_ev,
        optimal_wait_seconds=opt_wait_s,
        optimal_execution_timestamp_ms=opt_ts_ms,
        reverse_dutch_bonus_monotonic=monotonic,
        reverse_dutch_curve=tuple(curve_points),
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        expected_net_profit_usd=exp_net,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


# ---------------------------------------------------------------------------
# Phase-2 v3 Contract Spec Summary, Unified Aggregator & Tamper Verification
# ---------------------------------------------------------------------------


def phase2_v3_contract_spec_summary() -> dict[str, Any]:
    """Return the disarmed Phase-2 ``ApexAtomicFlashExecutorV3`` architecture spec summary.

    Pure Lane A planning metadata; zero Solidity files are created or modified here.
    """
    return {
        "target_contract": "ApexAtomicFlashExecutorV3",
        "sealed_v2_untouched": True,
        "governance_lane_required": "lane-b",
        "deployment_armed": False,
        "mev_live_armed": False,
        "external_audit_required": True,
        "owner_signoff_required": True,
        "preserves_v2_invariants": ["I1_min_profit", "I2_zero_balance_drop", "I3_strict_callback_hash", "I4_bounded_pay", "I5_contiguous_path"],
        "custody_model": "four_wallet_separation_cold_treasury_sweep",
        "modules": [
            {
                "module_id": "univ4_singleton_unlock_adapter",
                "entrypoint": "executeUniV4FlashArb",
                "callback": "unlockCallback(bytes)",
                "flash_accounting_fee_bps": "0",
                "gas_mechanism": "EIP-1153 TSTORE/TLOAD transient currencyDelta netting; single take() sweep",
                "target_venues": ["robinhood_chain", "polygon", "monad", "x_layer", "base", "ethereum"],
                "invariants": [
                    "msg.sender == whitelisted PoolManager",
                    "all intermediate token currencyDelta == 0",
                    "settlement currencyDelta >= minProfit > 0",
                    "NonzeroDeltaCount == 0 before unlock() returns",
                ],
            },
            {
                "module_id": "fluid_tick_batch_liquidation_adapter",
                "entrypoint": "executeFluidTickLiquidation",
                "callback": "liquidityCallback(address,uint256,bytes)",
                "flash_accounting_fee_bps": "0",
                "gas_mechanism": "Single VaultT1.liquidate() branch/tick absorption + Fluid DEX smart unwind",
                "target_venues": ["arbitrum", "plasma", "ethereum"],
                "non_evm_companion": "sui_native_ptb_zero_contract",
                "invariants": [
                    "colPerUnitDebt floor enforced on-chain",
                    "repaid debt + minProfit verified before cold treasury sweep",
                    "zero idle token balance retained",
                ],
            },
            {
                "module_id": "aave_v4_hub_spoke_dutch_adapter",
                "entrypoint": "executeAaveV4SpokeLiquidation",
                "callback": "onHubFlashAccounting(bytes)",
                "flash_accounting_fee_bps": "0",
                "gas_mechanism": "Unified Liquidity Hub flash accounting + variable THF exact debtToCover + reverse-Dutch bonus check",
                "target_venues": ["arc", "avalanche", "ethereum"],
                "svr_solver_hook": "optional bounded SVR/Atlas bid cap (never exceeds net profit - minProfit)",
                "invariants": [
                    "verify post-liquidation reserve delta >= minProfit",
                    "cap OEV/SVR bid strictly below realized liquidation surplus",
                    "revert atomically on stale oracle or compressed reverse-Dutch bonus",
                ],
            },
        ],
    }


@dataclass(frozen=True)
class NextGenMicrostructureConfig:
    """Unified configuration for the 3-engine Next-Gen 2026 Flash Engine."""

    univ4: UniV4SingletonConfig = UniV4SingletonConfig()
    fluid: FluidTickConfig = FluidTickConfig()
    aave_v4: AaveV4SpokeConfig = AaveV4SpokeConfig()

    def __post_init__(self) -> None:
        if not isinstance(self.univ4, UniV4SingletonConfig):
            raise ValueError("univ4 must be a UniV4SingletonConfig instance")
        if not isinstance(self.fluid, FluidTickConfig):
            raise ValueError("fluid must be a FluidTickConfig instance")
        if not isinstance(self.aave_v4, AaveV4SpokeConfig):
            raise ValueError("aave_v4 must be an AaveV4SpokeConfig instance")


@dataclass(frozen=True)
class NextGenMicrostructureSnapshot:
    """Point-in-time snapshot across UniV4, Fluid, and Aave V4 opportunities."""

    univ4_opportunities: tuple[UniV4SingletonOpportunity, ...] = ()
    fluid_opportunities: tuple[FluidTickLiquidationOpportunity, ...] = ()
    aave_v4_positions: tuple[AaveV4SpokePosition, ...] = ()

    def __post_init__(self) -> None:
        u4 = tuple(_coerce_univ4_opp(x) for x in self.univ4_opportunities)
        fl = tuple(_coerce_fluid_opp(x) for x in self.fluid_opportunities)
        av = tuple(_coerce_aave_v4_pos(x) for x in self.aave_v4_positions)
        object.__setattr__(self, "univ4_opportunities", u4)
        object.__setattr__(self, "fluid_opportunities", fl)
        object.__setattr__(self, "aave_v4_positions", av)


def _coerce_snapshot(
    raw: NextGenMicrostructureSnapshot | Mapping[str, Any],
) -> NextGenMicrostructureSnapshot:
    if isinstance(raw, NextGenMicrostructureSnapshot):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        allowed = {"univ4_opportunities", "fluid_opportunities", "aave_v4_positions"}
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown snapshot keys: {sorted(unknown)}")
        return NextGenMicrostructureSnapshot(
            univ4_opportunities=tuple(raw.get("univ4_opportunities", ())),
            fluid_opportunities=tuple(raw.get("fluid_opportunities", ())),
            aave_v4_positions=tuple(raw.get("aave_v4_positions", ())),
        )
    raise ValueError(f"unsupported snapshot type: {type(raw).__name__}")


def _engine_summary(
    engine_id: str,
    results: Sequence[UniV4SingletonResult | FluidTickLiquidationResult | AaveV4SpokeLiquidationResult],
    total_daily_ev: Decimal,
) -> dict[str, Any]:
    with localcontext(_CTX):
        evaluated = len(results)
        exec_items = [r for r in results if r.executable]
        exec_count = len(exec_items)
        skip_count = evaluated - exec_count
        exec_gross = _quant_usd(sum((r.executable_gross_usd for r in exec_items), _ZERO))
        exec_cost = _quant_usd(sum((r.executable_cost_usd for r in exec_items), _ZERO))
        exec_net = _quant_usd(sum((r.executable_net_profit_usd for r in exec_items), _ZERO))
        conservation_err = _quant_usd((exec_gross - exec_cost) - exec_net)
        exp_net = _quant_usd(sum((r.expected_net_profit_usd for r in exec_items), _ZERO))
        daily_ev = _quant_usd(sum((r.daily_expected_net_usd for r in exec_items), _ZERO))
        ev_share = (daily_ev / total_daily_ev) if total_daily_ev > _ZERO else _ZERO
    return {
        "engine": engine_id,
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
        "projected_30d_net_usd": _quant_usd(daily_ev * _DAYS_PER_MONTH),
        "daily_ev_share": ev_share,
    }


def evaluate_nextgen_microstructure(
    snapshot: NextGenMicrostructureSnapshot | Mapping[str, Any],
    now_ms: int = SAMPLE_NOW_MS,
    *,
    config: NextGenMicrostructureConfig | None = None,
    historical_events: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate all 3 Next-Gen 2026 Flash Engines with exact additive PnL conservation."""
    snap = _coerce_snapshot(snapshot)
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    cfg = config if config is not None else NextGenMicrostructureConfig()
    if not isinstance(cfg, NextGenMicrostructureConfig):
        raise ValueError("config must be a NextGenMicrostructureConfig instance")

    u4_res = tuple(evaluate_univ4_singleton_arb(o, config=cfg.univ4, now_ms=now) for o in snap.univ4_opportunities)
    fl_res = tuple(evaluate_fluid_tick_liquidation(o, config=cfg.fluid, now_ms=now) for o in snap.fluid_opportunities)
    av_res = tuple(evaluate_aave_v4_spoke_liquidation(p, config=cfg.aave_v4, now_ms=now) for p in snap.aave_v4_positions)

    by_engine: dict[str, tuple[Any, ...]] = {
        ENGINE_UNIV4: u4_res,
        ENGINE_FLUID: fl_res,
        ENGINE_AAVE_V4: av_res,
    }

    with localcontext(_CTX):
        all_results: list[Any] = [*u4_res, *fl_res, *av_res]
        exec_results = [r for r in all_results if r.executable]

        total_exec_gross = _quant_usd(sum((r.executable_gross_usd for r in exec_results), _ZERO))
        total_exec_cost = _quant_usd(sum((r.executable_cost_usd for r in exec_results), _ZERO))
        total_exec_net = _quant_usd(sum((r.executable_net_profit_usd for r in exec_results), _ZERO))
        pnl_conservation_err = _quant_usd((total_exec_gross - total_exec_cost) - total_exec_net)
        pnl_conserved = pnl_conservation_err == _ZERO

        total_exp_net = _quant_usd(sum((r.expected_net_profit_usd for r in exec_results), _ZERO))
        total_daily_ev = _quant_usd(sum((r.daily_expected_net_usd for r in exec_results), _ZERO))
        projected_30d = _quant_usd(total_daily_ev * _DAYS_PER_MONTH)

        # Microstructure gas-efficiency telemetry across executable UniV4 & Fluid wins
        univ4_gas_saved_units = sum((r.gas_saved_units for r in u4_res if r.executable), 0)
        univ4_gas_saved_usd = _quant_usd(sum((r.gas_savings_usd for r in u4_res if r.executable), _ZERO))
        fluid_gas_saved_units = sum(
            (r.single_user_loop_gas_units - r.batch_gas_units for r in fl_res if r.executable),
            0,
        )
        fluid_gas_saved_usd = _quant_usd(
            sum((r.single_user_loop_gas_cost_usd - r.batch_gas_cost_usd for r in fl_res if r.executable), _ZERO)
        )

        engine_breakdown = {
            eid: _engine_summary(eid, eres, total_daily_ev)
            for eid, eres in by_engine.items()
        }
        active_engines = sum(1 for v in engine_breakdown.values() if v["executable_count"] > 0)
        hhi = sum(
            (v["daily_ev_share"] * v["daily_ev_share"] for v in engine_breakdown.values()),
            _ZERO,
        )

        ranked_exec = sorted(
            exec_results,
            key=lambda r: (-r.priority_score, -r.expected_net_profit_usd, r.engine, r.opportunity_id),
        )
        ranked_queue = [
            {
                "rank": idx + 1,
                "engine": r.engine,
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
            "active_engines_count": active_engines,
            "zero_collateral_verified": all(r.zero_collateral_required for r in all_results),
            "univ4_intermediate_deltas_all_zero": all(r.intermediate_deltas_zero for r in u4_res),
            "aave_v4_dutch_curves_all_monotonic": all(r.reverse_dutch_bonus_monotonic for r in av_res),
            "total_executable_gross_usd": total_exec_gross,
            "total_executable_cost_usd": total_exec_cost,
            "total_executable_net_usd": total_exec_net,
            "pnl_conservation_error_usd": pnl_conservation_err,
            "pnl_conserved": pnl_conserved,
            "total_expected_net_usd": total_exp_net,
            "total_daily_expected_net_usd": total_daily_ev,
            "projected_30d_net_usd": projected_30d,
            "diversification_hhi": hhi,
            "univ4_gas_saved_units": univ4_gas_saved_units,
            "univ4_gas_saved_usd": univ4_gas_saved_usd,
            "fluid_batch_gas_saved_units": fluid_gas_saved_units,
            "fluid_batch_gas_saved_usd": fluid_gas_saved_usd,
            "causality_passed": causality["passed"] if causality is not None else None,
        },
        "engine_breakdown": engine_breakdown,
        "ranked_opportunities": ranked_queue,
        "results": {
            ENGINE_UNIV4: u4_res,
            ENGINE_FLUID: fl_res,
            ENGINE_AAVE_V4: av_res,
        },
        "phase2_v3_contract_spec": phase2_v3_contract_spec_summary(),
        "causality_proof": causality,
    })
    report_sha256 = _sha256_canonical(body)
    return {**body, "report_sha256": report_sha256}


def verify_nextgen_report(report: Mapping[str, Any]) -> bool:
    """Verify tamper-evident ``report_sha256``, paper-only flags, and PnL conservation."""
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

    spec = report.get("phase2_v3_contract_spec")
    if not isinstance(spec, Mapping) or spec.get("deployment_armed") is not False or spec.get("mev_live_armed") is not False:
        return False

    try:
        gross = _strict_decimal(summary.get("total_executable_gross_usd"), "total_executable_gross_usd")
        cost = _strict_decimal(summary.get("total_executable_cost_usd"), "total_executable_cost_usd")
        net = _strict_decimal(summary.get("total_executable_net_usd"), "total_executable_net_usd")
        with localcontext(_CTX):
            if (gross - cost) != net:
                return False

        breakdown = report.get("engine_breakdown")
        if not isinstance(breakdown, Mapping):
            return False
        sum_g = _ZERO
        sum_c = _ZERO
        sum_n = _ZERO
        for eid in ALL_ENGINES:
            eb = breakdown.get(eid)
            if not isinstance(eb, Mapping):
                return False
            eg = _strict_decimal(eb.get("executable_gross_usd"), "eg")
            ec = _strict_decimal(eb.get("executable_cost_usd"), "ec")
            en = _strict_decimal(eb.get("executable_net_usd"), "en")
            with localcontext(_CTX):
                if (eg - ec) != en:
                    return False
                sum_g += eg
                sum_c += ec
                sum_n += en
        if sum_g != gross or sum_c != cost or sum_n != net:
            return False
    except ValueError:
        return False

    body = {k: v for k, v in report.items() if k != "report_sha256"}
    try:
        expected = _sha256_canonical(body)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(expected, given)


# ---------------------------------------------------------------------------
# Deterministic offline samples & strict causal replay proof (prefix_sha256)
# ---------------------------------------------------------------------------


def sample_nextgen_snapshot(now_ms: int = SAMPLE_NOW_MS) -> NextGenMicrostructureSnapshot:
    """Deterministic offline sample spanning UniV4, Fluid, and Aave V4 2026 venues."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)

    univ4_opps = (
        # 1. Robinhood Chain ($187M/d UniV4) 3-hop dynamic-fee hook lag arb (~52% gas savings vs V3)
        UniV4SingletonOpportunity(
            opportunity_id="univ4-rh-weth-usdc-wbtc-hooklag",
            chain="robinhood_chain",
            settlement_token="USDC",
            settlement_token_price_usd=_D("1.00"),
            hops=(
                UniV4Hop(
                    hop_id="rh-h1",
                    pool_id="v4-rh-usdc-weth-dynhook",
                    token_in="USDC",
                    token_out="WETH",
                    spot_price_out_per_in=_D("0.0003150"),  # ~1/3174.60 (lagged dynamic hook)
                    pool_liquidity_in_units=_D("8500000"),
                    base_lp_fee_bps=_D("30"),
                    is_dynamic_fee_hook=True,
                    before_swap_fee_bps=_D("4"),  # dynamic hook lagging during vol jump!
                    after_swap_fee_bps=_D("1"),
                    neighbor_static_fee_bps=_D("30"),  # +25 bps hook fee lag advantage
                    hook_lag_blocks=4,
                    before_swap_gas_overhead=12_000,
                    after_swap_gas_overhead=4_000,
                ),
                UniV4Hop(
                    hop_id="rh-h2",
                    pool_id="v4-rh-weth-wbtc-static",
                    token_in="WETH",
                    token_out="WBTC",
                    spot_price_out_per_in=_D("0.03380"),
                    pool_liquidity_in_units=_D("2200"),
                    base_lp_fee_bps=_D("5"),
                ),
                UniV4Hop(
                    hop_id="rh-h3",
                    pool_id="v4-rh-wbtc-usdc-static",
                    token_in="WBTC",
                    token_out="USDC",
                    spot_price_out_per_in=_D("94800"),  # 0.0003150 * 0.03380 * 94800 = 1.0093356
                    pool_liquidity_in_units=_D("85"),
                    base_lp_fee_bps=_D("5"),
                ),
            ),
            max_flash_amount_token=_D("500000"),
            gas_price_gwei=_D("0.08"),
            priority_tip_gwei=_D("0.01"),
            native_token_price_usd=_D("3200.00"),
            l1_data_fee_usd=_D("0.004"),
            capture_probability=_D("0.74"),
            expected_daily_triggers=_D("18"),
            timestamp_ms=now - 1_200,
        ),
        # 2. Monad ($12M/d UniV4) 2-hop dynamic-fee hook lag arb
        UniV4SingletonOpportunity(
            opportunity_id="univ4-monad-usdc-mon-hooklag",
            chain="monad",
            settlement_token="USDC",
            settlement_token_price_usd=_D("1.00"),
            hops=(
                UniV4Hop(
                    hop_id="mon-h1",
                    pool_id="v4-monad-usdc-mon-dyn",
                    token_in="USDC",
                    token_out="WMON",
                    spot_price_out_per_in=_D("0.4040"),
                    pool_liquidity_in_units=_D("3200000"),
                    base_lp_fee_bps=_D("25"),
                    is_dynamic_fee_hook=True,
                    before_swap_fee_bps=_D("5"),
                    after_swap_fee_bps=_ZERO,
                    neighbor_static_fee_bps=_D("25"),
                    hook_lag_blocks=3,
                    before_swap_gas_overhead=10_000,
                ),
                UniV4Hop(
                    hop_id="mon-h2",
                    pool_id="v4-monad-mon-usdc-static",
                    token_in="WMON",
                    token_out="USDC",
                    spot_price_out_per_in=_D("2.4950"),  # 0.4040 * 2.4950 = 1.00798
                    pool_liquidity_in_units=_D("1400000"),
                    base_lp_fee_bps=_D("5"),
                ),
            ),
            max_flash_amount_token=_D("250000"),
            gas_price_gwei=_D("2.0"),
            priority_tip_gwei=_D("0.5"),
            native_token_price_usd=_D("2.50"),
            capture_probability=_D("0.70"),
            expected_daily_triggers=_D("14"),
            timestamp_ms=now - 900,
        ),
        # 3. Polygon ($20M/d UniV4) 3-hop singleton arb
        UniV4SingletonOpportunity(
            opportunity_id="univ4-polygon-usdc-pol-weth",
            chain="polygon",
            settlement_token="USDC",
            settlement_token_price_usd=_D("1.00"),
            hops=(
                UniV4Hop(
                    hop_id="pol-h1",
                    pool_id="v4-pol-usdc-wpol-dyn",
                    token_in="USDC",
                    token_out="WPOL",
                    spot_price_out_per_in=_D("1.6800"),
                    pool_liquidity_in_units=_D("2800000"),
                    base_lp_fee_bps=_D("30"),
                    is_dynamic_fee_hook=True,
                    before_swap_fee_bps=_D("6"),
                    neighbor_static_fee_bps=_D("30"),
                    hook_lag_blocks=2,
                    before_swap_gas_overhead=11_000,
                ),
                UniV4Hop(
                    hop_id="pol-h2",
                    pool_id="v4-pol-wpol-weth",
                    token_in="WPOL",
                    token_out="WETH",
                    spot_price_out_per_in=_D("0.0001870"),
                    pool_liquidity_in_units=_D("4000000"),
                    base_lp_fee_bps=_D("5"),
                ),
                UniV4Hop(
                    hop_id="pol-h3",
                    pool_id="v4-pol-weth-usdc",
                    token_in="WETH",
                    token_out="USDC",
                    spot_price_out_per_in=_D("3205.00"),  # 1.68 * 0.000187 * 3205 = 1.0068828
                    pool_liquidity_in_units=_D("1500"),
                    base_lp_fee_bps=_D("5"),
                ),
            ),
            max_flash_amount_token=_D("200000"),
            gas_price_gwei=_D("35.0"),
            priority_tip_gwei=_D("5.0"),
            native_token_price_usd=_D("0.60"),
            capture_probability=_D("0.66"),
            expected_daily_triggers=_D("10"),
            timestamp_ms=now - 1_500,
        ),
        # 4. X Layer ($6M/d UniV4) 2-hop zero-edge route -> skipped cleanly!
        UniV4SingletonOpportunity(
            opportunity_id="univ4-xlayer-usdc-okb-noedge",
            chain="x_layer",
            settlement_token="USDC",
            settlement_token_price_usd=_D("1.00"),
            hops=(
                UniV4Hop(
                    hop_id="xl-h1",
                    pool_id="v4-xl-usdc-wokb",
                    token_in="USDC",
                    token_out="WOKB",
                    spot_price_out_per_in=_D("0.0200"),
                    pool_liquidity_in_units=_D("900000"),
                    base_lp_fee_bps=_D("15"),
                ),
                UniV4Hop(
                    hop_id="xl-h2",
                    pool_id="v4-xl-wokb-usdc",
                    token_in="WOKB",
                    token_out="USDC",
                    spot_price_out_per_in=_D("50.02"),  # 1.0004 < fees (30 bps)
                    pool_liquidity_in_units=_D("18000"),
                    base_lp_fee_bps=_D("15"),
                ),
            ),
            max_flash_amount_token=_D("100000"),
            gas_price_gwei=_D("0.05"),
            native_token_price_usd=_D("50.00"),
            capture_probability=_D("0.70"),
            expected_daily_triggers=_D("8"),
            timestamp_ms=now - 800,
        ),
    )

    fluid_opps = (
        # 1. Arbitrum ($97M borr) Fluid Smart-Collateral tick-batch liquidation (14 borrowers across 3 ticks!)
        FluidTickLiquidationOpportunity(
            opportunity_id="fluid-arb-wsteth-usdc-branch07",
            chain="arbitrum",
            vault_id="fluid-vault-arb-wsteth-usdc-smartcol",
            vault_type=FLUID_VAULT_SMART_COL,
            collateral_symbol="wstETH",
            debt_symbol="USDC",
            liquidation_threshold_ltv=_D("0.85"),
            liquidation_penalty_bps=_D("300"),  # 3% bonus
            branch_ticks=(
                FluidLiquidatableTick(101, 7, 6, _D("42000"), _D("46800"), _D("0.8974")),
                FluidLiquidatableTick(102, 7, 5, _D("35000"), _D("39800"), _D("0.8794")),
                FluidLiquidatableTick(103, 7, 3, _D("24000"), _D("27800"), _D("0.8633")),
                # Healthy tick below threshold -> ignored!
                FluidLiquidatableTick(104, 7, 4, _D("30000"), _D("39000"), _D("0.7692")),
            ),
            dex_unwind_liquidity_usd=_D("8000000"),
            max_flash_loan_usd=_D("500000"),
            gas_price_gwei=_D("0.02"),
            priority_tip_gwei=_D("0.005"),
            native_token_price_usd=_D("3200.00"),
            l1_data_fee_usd=_D("0.015"),
            dex_swap_fee_bps=_D("5"),
            smart_liquidity_fee_rebate_bps=_D("3"),  # Fluid smart-collateral internal DEX rebate
            flash_loan_fee_bps=_ZERO,
            capture_probability=_D("0.76"),
            expected_daily_triggers=_D("3.0"),
            timestamp_ms=now - 1_100,
        ),
        # 2. Plasma ($17M borr) Fluid Smart-Collateral/Smart-Debt tick-batch liquidation
        FluidTickLiquidationOpportunity(
            opportunity_id="fluid-plasma-susde-usdt-branch02",
            chain="plasma",
            vault_id="fluid-vault-plasma-susde-usdt",
            vault_type=FLUID_VAULT_SMART_BOTH,
            collateral_symbol="sUSDe",
            debt_symbol="USDT",
            liquidation_threshold_ltv=_D("0.92"),
            liquidation_penalty_bps=_D("180"),
            branch_ticks=(
                FluidLiquidatableTick(201, 2, 8, _D("55000"), _D("58500"), _D("0.9402")),
                FluidLiquidatableTick(202, 2, 4, _D("28000"), _D("30100"), _D("0.9302")),
            ),
            dex_unwind_liquidity_usd=_D("4500000"),
            max_flash_loan_usd=_D("400000"),
            gas_price_gwei=_D("0.001"),
            native_token_price_usd=_D("1.00"),
            dex_swap_fee_bps=_D("4"),
            smart_liquidity_fee_rebate_bps=_D("2"),
            flash_loan_fee_bps=_ZERO,
            capture_probability=_D("0.72"),
            expected_daily_triggers=_D("1.5"),
            timestamp_ms=now - 1_300,
        ),
        # 3. Sui ($10M borr) Fluid tick-batch via DeepBook 0% PTB
        FluidTickLiquidationOpportunity(
            opportunity_id="fluid-sui-sui-usdc-branch01",
            chain="sui",
            vault_id="fluid-vault-sui-usdc",
            vault_type=FLUID_VAULT_STANDARD,
            collateral_symbol="SUI",
            debt_symbol="USDC",
            liquidation_threshold_ltv=_D("0.80"),
            liquidation_penalty_bps=_D("350"),
            branch_ticks=(
                FluidLiquidatableTick(301, 1, 5, _D("18000"), _D("21200"), _D("0.8491")),
                FluidLiquidatableTick(302, 1, 4, _D("14000"), _D("17100"), _D("0.8187")),
            ),
            dex_unwind_liquidity_usd=_D("2500000"),
            max_flash_loan_usd=_D("300000"),
            gas_price_gwei=_D("0.01"),
            native_token_price_usd=_D("3.80"),
            dex_swap_fee_bps=_D("6"),
            flash_loan_fee_bps=_ZERO,
            capture_probability=_D("0.74"),
            expected_daily_triggers=_D("2.0"),
            timestamp_ms=now - 1_000,
        ),
    )

    aave_v4_positions = (
        # 1. Arc ($93.8M Hub/Spoke, non-SVR) cirBTC spoke position underwater -> exact THF & reverse-Dutch EXECUTE
        AaveV4SpokePosition(
            opportunity_id="aavev4-arc-cirbtc-usdc-01",
            chain="arc",
            hub_id="aave-v4-hub-arc-core",
            spoke_id="spoke-arc-cirbtc",
            collateral_symbol="cirBTC",
            debt_symbol="USDC",
            collateral_usd=_D("146000"),
            debt_usd=_D("125000"),
            liquidation_threshold=_D("0.82"),  # HF = 146000*0.82/125000 = 0.95776
            target_health_factor=_D("1.05"),
            base_bonus_bps=_D("150"),
            max_bonus_bps=_D("900"),
            bonus_slope_per_hf_unit=_D("0.60"),  # bonus = 1.5% + 0.60*(1-0.95776) = 4.0344%
            hub_available_flash_usd=_D("2000000"),
            dex_unwind_liquidity_usd=_D("12000000"),
            gas_cost_usd=_D("0.15"),
            hub_flash_fee_bps=_ZERO,
            dex_swap_fee_bps=_D("5"),
            svr_auction_tax_share=_ZERO,  # non-SVR venue!
            rival_fixed_bid_usd=_ZERO,
            rival_gas_cost_usd=_D("0.20"),
            rival_trigger_profit_usd=_D("40"),
            collateral_price_drift_bps_per_sec=_D("4.0"),
            capture_probability=_D("0.78"),
            expected_daily_triggers=_D("2.5"),
            timestamp_ms=now - 1_000,
        ),
        # 2. Avalanche ($17.9M Hub/Spoke, pure PGA non-SVR) WAVAX spoke underwater -> EXECUTE
        AaveV4SpokePosition(
            opportunity_id="aavev4-avax-wavax-usdc-02",
            chain="avalanche",
            hub_id="aave-v4-hub-avax-core",
            spoke_id="spoke-avax-wavax",
            collateral_symbol="WAVAX",
            debt_symbol="USDC",
            collateral_usd=_D("62000"),
            debt_usd=_D("52000"),
            liquidation_threshold=_D("0.80"),  # HF = 0.953846...
            target_health_factor=_D("1.06"),
            base_bonus_bps=_D("200"),
            max_bonus_bps=_D("1000"),
            bonus_slope_per_hf_unit=_D("0.75"),
            hub_available_flash_usd=_D("1000000"),
            dex_unwind_liquidity_usd=_D("6500000"),
            gas_cost_usd=_D("0.04"),
            hub_flash_fee_bps=_ZERO,
            dex_swap_fee_bps=_D("6"),
            svr_auction_tax_share=_ZERO,
            rival_fixed_bid_usd=_ZERO,
            rival_gas_cost_usd=_D("0.05"),
            rival_trigger_profit_usd=_D("25"),
            collateral_price_drift_bps_per_sec=_D("5.0"),
            capture_probability=_D("0.76"),
            expected_daily_triggers=_D("2.0"),
            timestamp_ms=now - 900,
        ),
        # 3. Ethereum ($526M Hub, SVR active) healthy position approaching HF 1.0 -> WAIT_REVERSE_DUTCH
        AaveV4SpokePosition(
            opportunity_id="aavev4-eth-wsteth-usdc-watch",
            chain="ethereum",
            hub_id="aave-v4-hub-eth-main",
            spoke_id="spoke-eth-wsteth",
            collateral_symbol="wstETH",
            debt_symbol="USDC",
            collateral_usd=_D("400000"),
            debt_usd=_D("320000"),
            liquidation_threshold=_D("0.83"),  # HF = 1.0375 > 1.0 -> safe now, watch reverse-Dutch
            target_health_factor=_D("1.05"),
            base_bonus_bps=_D("100"),
            max_bonus_bps=_D("800"),
            bonus_slope_per_hf_unit=_D("0.50"),
            hub_available_flash_usd=_D("10000000"),
            dex_unwind_liquidity_usd=_D("50000000"),
            gas_cost_usd=_D("18.00"),
            hub_flash_fee_bps=_ZERO,
            dex_swap_fee_bps=_D("4"),
            svr_auction_tax_share=_D("0.80"),
            rival_fixed_bid_usd=_D("15.00"),
            rival_gas_cost_usd=_D("18.00"),
            rival_trigger_profit_usd=_D("80.00"),
            collateral_price_drift_bps_per_sec=_D("3.0"),
            capture_probability=_D("0.45"),
            expected_daily_triggers=_D("1.0"),
            timestamp_ms=now - 1_200,
        ),
    )

    return NextGenMicrostructureSnapshot(
        univ4_opportunities=univ4_opps,
        fluid_opportunities=fluid_opps,
        aave_v4_positions=aave_v4_positions,
    )


def sample_causal_nextgen_events(now_ms: int = SAMPLE_NOW_MS) -> list[dict[str, Any]]:
    """Build a deterministic 8-frame UTC-ordered event series for causality proofs."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    step_ms = 60_000
    n_frames = 8
    start_ms = max(0, now - (n_frames - 1) * step_ms)
    events: list[dict[str, Any]] = []

    hook_fees = (_D("3"), _D("5"), _D("4"), _D("6"), _D("3"), _D("5"), _D("4"), _D("7"))
    col_values = (
        _D("146000"), _D("144500"), _D("147200"), _D("143000"),
        _D("145800"), _D("142000"), _D("146500"), _D("144000"),
    )
    obs_captures = (
        _D("0.74"), _D("0.71"), _D("0.79"), _D("0.68"),
        _D("0.75"), _D("0.80"), _D("0.72"), _D("0.77"),
    )

    for idx in range(n_frames):
        frame_now = start_ms + idx * step_ms
        events.append({
            "frame_id": f"ng-frame-{idx + 1:02d}",
            "now_ms": frame_now,
            "observed_capture_rate": obs_captures[idx],
            "snapshot": {
                "univ4_opportunities": [
                    {
                        "opportunity_id": f"univ4-rh-f{idx + 1}",
                        "chain": "robinhood_chain",
                        "settlement_token": "USDC",
                        "settlement_token_price_usd": _D("1.00"),
                        "hops": [
                            {
                                "hop_id": f"h1-f{idx + 1}",
                                "pool_id": "v4-rh-usdc-weth-dyn",
                                "token_in": "USDC",
                                "token_out": "WETH",
                                "spot_price_out_per_in": _D("0.0003150"),
                                "pool_liquidity_in_units": _D("8000000"),
                                "base_lp_fee_bps": _D("30"),
                                "is_dynamic_fee_hook": True,
                                "before_swap_fee_bps": hook_fees[idx],
                                "neighbor_static_fee_bps": _D("30"),
                                "hook_lag_blocks": 3,
                                "before_swap_gas_overhead": 12_000,
                            },
                            {
                                "hop_id": f"h2-f{idx + 1}",
                                "pool_id": "v4-rh-weth-usdc-static",
                                "token_in": "WETH",
                                "token_out": "USDC",
                                "spot_price_out_per_in": _D("3200.00"),
                                "pool_liquidity_in_units": _D("2500"),
                                "base_lp_fee_bps": _D("5"),
                            },
                        ],
                        "max_flash_amount_token": _D("300000"),
                        "gas_price_gwei": _D("0.08"),
                        "native_token_price_usd": _D("3200.00"),
                        "timestamp_ms": frame_now - 1_000,
                    }
                ],
                "fluid_opportunities": [
                    {
                        "opportunity_id": f"fluid-arb-f{idx + 1}",
                        "chain": "arbitrum",
                        "vault_id": "fluid-arb-wsteth",
                        "vault_type": FLUID_VAULT_SMART_COL,
                        "collateral_symbol": "wstETH",
                        "debt_symbol": "USDC",
                        "liquidation_threshold_ltv": _D("0.85"),
                        "liquidation_penalty_bps": _D("300"),
                        "branch_ticks": [
                            {
                                "tick_id": 100 + idx,
                                "branch_id": 1,
                                "position_count": 5 + (idx % 4),
                                "tick_debt_usd": _D("38000") + _D(idx * 2500),
                                "tick_collateral_usd": _D("43500") + _D(idx * 2700),
                                "tick_ratio_ltv": _D("0.88"),
                            }
                        ],
                        "dex_unwind_liquidity_usd": _D("6000000"),
                        "max_flash_loan_usd": _D("400000"),
                        "gas_price_gwei": _D("0.02"),
                        "native_token_price_usd": _D("3200.00"),
                        "smart_liquidity_fee_rebate_bps": _D("2"),
                        "timestamp_ms": frame_now - 1_000,
                    }
                ],
                "aave_v4_positions": [
                    {
                        "opportunity_id": f"aavev4-arc-f{idx + 1}",
                        "chain": "arc",
                        "hub_id": "hub-arc-core",
                        "spoke_id": "spoke-arc-cirbtc",
                        "collateral_symbol": "cirBTC",
                        "debt_symbol": "USDC",
                        "collateral_usd": col_values[idx],
                        "debt_usd": _D("125000"),
                        "liquidation_threshold": _D("0.82"),
                        "target_health_factor": _D("1.05"),
                        "base_bonus_bps": _D("150"),
                        "max_bonus_bps": _D("900"),
                        "bonus_slope_per_hf_unit": _D("0.60"),
                        "hub_available_flash_usd": _D("1500000"),
                        "dex_unwind_liquidity_usd": _D("10000000"),
                        "gas_cost_usd": _D("0.15"),
                        "timestamp_ms": frame_now - 1_000,
                    }
                ],
            },
        })
    return events


def causal_nextgen_series(
    events: Sequence[Mapping[str, Any]],
    *,
    config: NextGenMicrostructureConfig | None = None,
) -> list[int]:
    """Evaluate a next-gen event series strictly causally and emit chained 256-bit digests.

    At step ``t``, the empirical capture multiplier is computed ONLY from past
    observations ``[0..t-1]`` — never from step ``t`` or any future index ``> t``.
    Malformed or negated suffix frames fail closed to a deterministic sentinel
    digest without mutating prior prefix state.
    """
    cfg = config if config is not None else NextGenMicrostructureConfig()
    if not isinstance(cfg, NextGenMicrostructureConfig):
        raise ValueError("config must be a NextGenMicrostructureConfig instance")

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
            report = evaluate_nextgen_microstructure(raw_snap, now_ms=frame_now, config=cfg)
        except (ValueError, KeyError, TypeError):
            digests.append(invalid_sentinel)
            continue

        with localcontext(_CTX):
            causal_capture_scale = (
                sum(past_captures, _ZERO) / _D(len(past_captures))
                if past_captures
                else _D("0.75")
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
    config: NextGenMicrostructureConfig | None = None,
    fn: Callable[[Sequence], Sequence] | None = None,
) -> dict[str, Any]:
    """Prove ``prefix_sha256`` causal invariance across 5 counterfactual suffix mutations.

    Holds prefix ``[0, cut)`` fixed and mutates suffix ``[cut, n)`` via
    ``truncate``, ``shuffle``, ``reverse``, ``negate``, and ``perturb``.
    """
    rows = list(sample_causal_nextgen_events() if events is None else events)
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
        fn if fn is not None else (lambda seq: causal_nextgen_series(seq, config=config))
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
    """Atomic, host-path-free CLI for the Next-Gen 2026 Microstructure Flash Engine."""
    parser = argparse.ArgumentParser(
        prog="python -m apex.univ4_and_fluid_flash_engine",
        description="Offline Next-Gen 2026 Microstructure Zero-Capital Flash Engine (Lane A, paper/shadow only).",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run built-in deterministic UniV4 + Fluid + Aave V4 sample (zero network).",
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
        snapshot = sample_nextgen_snapshot(args.now_ms)
        events = sample_causal_nextgen_events(args.now_ms)
        report = evaluate_nextgen_microstructure(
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
        # Host-path-free stdout summary (emit only file basename, never host directories).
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
