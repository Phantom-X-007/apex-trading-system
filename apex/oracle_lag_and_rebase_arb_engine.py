"""Offline Deterministic State-Transition, ERC-4626 Rebase Jump, LST Buffer & CDP/Comet Arb Engine (Wave 15-C, Lane A).

Paper/shadow research & simulation engine only (`PAPER_SHADOW_ONLY = True`,
`LIVE_ORDER_CAPABLE = False`). This module never imports `apex.live`, never
touches private keys or signing libraries, never performs network I/O, and
never reads wall-clock time.

Purpose
-------
Models four $0-collateral, deterministic on-chain state-transition extractors
where protocol accounting updates (vault exchange-rate jumps, oracle ticks,
instant-redemption float refills, peg redemptions, and Comet collateral
absorptions) create mathematically exact arbitrage windows:

1. **ERC-4626 Exchange-Rate Step & Rebase Single-Block Jump Arb**
   (``evaluate_erc4626_rebase_arb``):
   - Models scheduled/discrete vault ``convertToAssets(1e18)`` jumps (e.g.
     ``stETH`` daily 12:00 UTC oracle rebase, ``sUSDS`` / ``sGHO`` /
     ``syrupUSDC`` / ``kHYPE`` / ``stHYPE`` yield-drip steps) versus lagging
     concentrated-liquidity DEX pool ``sqrtPriceX96``.
   - Solves exact concave optimal $0-collateral flash swap (0 bp Morpho /
     Balancer / UniV4) capturing the 1-5 block repricing window after DEX fee,
     vault fee, quadratic price impact, and gas.

2. **Pendle PT Linear-Discount / TWAP Oracle-Lag Pre-Liquidation Queue Detector**
   (``evaluate_pt_oracle_lag_queue``, ``evaluate_pt_oracle_lag_position``):
   - Compares live Pendle PT AMM spot implied yield ``P_spot = (1 + y)^(-tau)``
     against lending-protocol linear-discount or rolling-TWAP oracle prices to
     detect upcoming predictable liquidation cliffs **before** the oracle tick
     lands.
   - Sizes exact flash-liquidation + live PT/SY AMM unwind profitability (rejecting
     toxic oracle-lag liquidations where the spot unwind haircut exceeds the
     liquidation bonus) and ranks positions into a deterministic lead-time queue.

3. **LST Deposit-Pool & Instant-Redemption Buffer Window Arb**
   (``evaluate_lst_buffer_arb``):
   - Models instant mint/redeem buffers (RocketPool ``rETH`` deposit pool,
     ``beHYPE`` / ``stHYPE`` Overseer instant float, Sui instant-unstake
     reserves) and strictly caps flash trade size to
     ``<= min(available_buffer, optimal_amm_size)`` (and exact buffer outflow
     ``<= available_buffer``) so zero excess reverts occur.

4. **Stablecoin PSM / PegKeeper / CDP Redemption Loop & Compound V3
   ``absorb() + buyCollateral()`` Arb**
   (``evaluate_peg_and_compound_absorption``, ``evaluate_cdp_redemption_loop``,
   ``evaluate_compound_v3_absorption``):
   - Models Liquity V2 / Felix CDP atomic redemption loops
     (``feUSD`` / ``BOLD`` / ``USDB`` below ``1 - redemption_fee - dex_costs``):
     ``flash borrow USDC -> buy discounted stable -> redeem lowest-rate troves
     -> sell collateral -> repay`` with exact telescoping PnL conservation.
   - Models Compound V3 (``Comet``) permissionless ``absorb()`` +
     ``buyCollateral()`` across Base, Arbitrum, Polygon, Optimism, Mantle, and
     Ethereum using exact ``storeFrontPriceFactor * (1 - liquidationFactor)``
     storefront discount and DEX unwind impact/gas cutoffs.

5. **Unified Aggregator, Tamper-Evident Sealing, Causality Proof & CLI**:
   - ``evaluate_state_transition_suite`` aggregates all 4 verticals with exact
     60-digit Decimal PnL conservation (``sum(gross) - sum(cost) == sum(net)``)
     and seals ``report_sha256`` verified in constant time by
     ``verify_state_transition_report``.
   - ``prove_causality`` verifies ``prefix_sha256`` invariance under all 5
     counterfactual suffix mutations (truncate, shuffle, reverse, negate,
     perturb).
   - Atomic, host-path-free CLI:
     ``python -m apex.oracle_lag_and_rebase_arb_engine --offline-sample --out state/oracle_lag_rebase_arb.json``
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


# ---------------------------------------------------------------------------
# Module-level lane & safety boundaries
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED = True
SCHEMA = "apex.oracle_lag_and_rebase_arb_engine.v1"

ACTION_EXECUTE = "EXECUTE"
ACTION_SKIP = "SKIP"

VERTICAL_ERC4626_REBASE = "erc4626_rebase_arb"
VERTICAL_PT_ORACLE_LAG = "pt_oracle_lag_queue"
VERTICAL_LST_BUFFER = "lst_buffer_arb"
VERTICAL_PEG_AND_COMPOUND = "peg_and_compound_absorption"
ALL_VERTICALS: tuple[str, ...] = (
    VERTICAL_ERC4626_REBASE,
    VERTICAL_PT_ORACLE_LAG,
    VERTICAL_LST_BUFFER,
    VERTICAL_PEG_AND_COMPOUND,
)

ERC4626_DIR_BUY_POOL_REDEEM = "BUY_POOL_REDEEM_VAULT"
ERC4626_DIR_DEPOSIT_SELL_POOL = "DEPOSIT_VAULT_SELL_POOL"
ERC4626_DIR_FLAT = "NO_DISLOCATION"

PT_ORACLE_MODE_TWAP = "twap"
PT_ORACLE_MODE_LINEAR_DISCOUNT = "linear_discount"

PT_CLIFF_CURRENTLY_LIQUIDATABLE = "CURRENTLY_LIQUIDATABLE"
PT_CLIFF_PRE_LIQUIDATION = "PRE_LIQUIDATION_CLIFF"
PT_CLIFF_HEALTHY = "HEALTHY_NO_CLIFF"

LST_DIR_AUTO = "auto"
LST_DIR_INSTANT_REDEEM = "instant_redeem"
LST_DIR_INSTANT_MINT = "instant_mint"
LST_DIR_FLAT = "flat"

SUBSTRATEGY_CDP_REDEMPTION = "cdp_redemption_loop"
SUBSTRATEGY_COMPOUND_V3 = "compound_v3_absorption"

SAMPLE_NOW_MS = 1_795_737_600_000  # 2026-11-27T00:00:00Z
_MAX_EPOCH_MS = 253_402_300_799_999
_MS_PER_YEAR = Decimal("31536000000")  # 365 * 86_400_000 ms

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_TEN = _D("10")
_BPS = _D("10000")
_WAD = _D("1000000000000000000")  # 1e18
_Q96 = _D(1 << 96)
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

CHAIN_PRIORITY_MULTIPLIERS: Mapping[str, Decimal] = {
    "hyperevm": _D("1.35"),
    "base": _D("1.30"),
    "arbitrum": _D("1.25"),
    "sui": _D("1.25"),
    "optimism": _D("1.20"),
    "polygon": _D("1.15"),
    "mantle": _D("1.15"),
    "ethereum": _D("0.85"),
}

COMPOUND_V3_SUPPORTED_CHAINS: frozenset[str] = frozenset({
    "base",
    "arbitrum",
    "polygon",
    "optimism",
    "mantle",
    "ethereum",
})

__all__ = [
    "PAPER_SHADOW_ONLY",
    "LIVE_ORDER_CAPABLE",
    "EXECUTION_MODE",
    "THREE_PLANE_ISOLATED",
    "SCHEMA",
    "ACTION_EXECUTE",
    "ACTION_SKIP",
    "VERTICAL_ERC4626_REBASE",
    "VERTICAL_PT_ORACLE_LAG",
    "VERTICAL_LST_BUFFER",
    "VERTICAL_PEG_AND_COMPOUND",
    "ALL_VERTICALS",
    "ERC4626_DIR_BUY_POOL_REDEEM",
    "ERC4626_DIR_DEPOSIT_SELL_POOL",
    "ERC4626_DIR_FLAT",
    "PT_ORACLE_MODE_TWAP",
    "PT_ORACLE_MODE_LINEAR_DISCOUNT",
    "PT_CLIFF_CURRENTLY_LIQUIDATABLE",
    "PT_CLIFF_PRE_LIQUIDATION",
    "PT_CLIFF_HEALTHY",
    "LST_DIR_AUTO",
    "LST_DIR_INSTANT_REDEEM",
    "LST_DIR_INSTANT_MINT",
    "LST_DIR_FLAT",
    "SUBSTRATEGY_CDP_REDEMPTION",
    "SUBSTRATEGY_COMPOUND_V3",
    "SAMPLE_NOW_MS",
    "CHAIN_PRIORITY_MULTIPLIERS",
    "COMPOUND_V3_SUPPORTED_CHAINS",
    "ThreePlaneIsolationError",
    "Erc4626RebaseConfig",
    "Erc4626RebaseOpportunity",
    "Erc4626RebaseResult",
    "PtOracleLagConfig",
    "PtOracleLagPosition",
    "PtOracleLagResult",
    "PtOracleLagQueueResult",
    "LstBufferConfig",
    "LstBufferOpportunity",
    "LstBufferResult",
    "RedeemableTrove",
    "TroveRedemptionSlice",
    "PegAndCompoundConfig",
    "CdpRedemptionOpportunity",
    "CompoundV3AbsorptionOpportunity",
    "PegAndCompoundResult",
    "StateTransitionSuiteConfig",
    "StateTransitionSnapshot",
    "redact_sensitive_str",
    "pool_rate_from_sqrt_price_x96",
    "sqrt_price_x96_from_rate",
    "evaluate_erc4626_rebase_arb",
    "evaluate_pt_oracle_lag_position",
    "evaluate_pt_oracle_lag_queue",
    "evaluate_lst_buffer_arb",
    "evaluate_cdp_redemption_loop",
    "evaluate_compound_v3_absorption",
    "evaluate_peg_and_compound_absorption",
    "evaluate_state_transition_suite",
    "verify_state_transition_report",
    "sample_state_transition_snapshot",
    "sample_causal_state_transition_events",
    "causal_state_transition_series",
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


def _strict_share(value: object, name: str, *, strict_pos: bool = False, strict_lt_one: bool = False) -> Decimal:
    d = _strict_decimal(value, name)
    if strict_pos:
        if d <= _ZERO:
            raise ValueError(f"{name} must be > 0, got {d}")
    elif d < _ZERO:
        raise ValueError(f"{name} must be >= 0, got {d}")
    if strict_lt_one:
        if d >= _ONE:
            raise ValueError(f"{name} must be < 1, got {d}")
    elif d > _ONE:
        raise ValueError(f"{name} must be <= 1, got {d}")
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
# Uniswap V3/V4 sqrtPriceX96 exact Q64.96 conversion helpers
# ---------------------------------------------------------------------------


def pool_rate_from_sqrt_price_x96(
    sqrt_price_x96: int | Decimal,
    *,
    token0_decimals: int = 18,
    token1_decimals: int = 18,
    vault_is_token0: bool = True,
) -> Decimal:
    """Compute exact asset-per-vault-share DEX pool exchange rate from ``sqrtPriceX96``."""
    sp = _strict_pos_decimal(sqrt_price_x96, "pool_sqrt_price_x96")
    dec0 = _strict_int(token0_decimals, "token0_decimals", 0, 36)
    dec1 = _strict_int(token1_decimals, "token1_decimals", 0, 36)
    is_t0 = _strict_bool(vault_is_token0, "vault_is_token0")
    with localcontext(_CTX):
        ratio = sp / _Q96
        scale = _TEN ** (dec0 - dec1)
        raw_t1_per_t0 = (ratio * ratio) * scale
        if raw_t1_per_t0 <= _ZERO:
            raise ValueError("decoded pool rate must be strictly positive")
        return raw_t1_per_t0 if is_t0 else (_ONE / raw_t1_per_t0)


def sqrt_price_x96_from_rate(
    asset_per_share_rate: Decimal | str | int | float,
    *,
    token0_decimals: int = 18,
    token1_decimals: int = 18,
    vault_is_token0: bool = True,
) -> int:
    """Encode an asset-per-vault-share exchange rate into exact integer Q64.96 ``sqrtPriceX96``."""
    rate = _strict_pos_decimal(asset_per_share_rate, "asset_per_share_rate")
    dec0 = _strict_int(token0_decimals, "token0_decimals", 0, 36)
    dec1 = _strict_int(token1_decimals, "token1_decimals", 0, 36)
    is_t0 = _strict_bool(vault_is_token0, "vault_is_token0")
    with localcontext(_CTX):
        raw_t1_per_t0 = rate if is_t0 else (_ONE / rate)
        unscaled = raw_t1_per_t0 * (_TEN ** (dec1 - dec0))
        sp = (unscaled.sqrt() * _Q96).to_integral_value(rounding=ROUND_HALF_EVEN)
        ival = int(sp)
        if ival <= 0:
            raise ValueError("encoded sqrtPriceX96 must be strictly positive")
        return ival


# ---------------------------------------------------------------------------
# Vertical 1: ERC-4626 Exchange-Rate Step & Rebase Single-Block Jump Arb
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Erc4626RebaseConfig:
    """Configuration & risk hurdles for ERC-4626 yield-drip / rebase jump arb."""

    min_net_profit_usd: Decimal = _D("2.00")
    min_net_margin_bps: Decimal = _D("1.0")
    max_telemetry_age_ms: int = 30_000
    max_repricing_window_blocks: int = 5

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_net_profit_usd", _strict_pos_decimal(self.min_net_profit_usd, "min_net_profit_usd"))
        object.__setattr__(self, "min_net_margin_bps", _strict_nonneg_decimal(self.min_net_margin_bps, "min_net_margin_bps"))
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        object.__setattr__(
            self,
            "max_repricing_window_blocks",
            _strict_int(self.max_repricing_window_blocks, "max_repricing_window_blocks", 1, 50),
        )


@dataclass(frozen=True)
class Erc4626RebaseOpportunity:
    """Discrete ERC-4626 ``convertToAssets(1e18)`` / rebase jump vs lagging DEX ``sqrtPriceX96``."""

    opportunity_id: str
    chain: str
    vault_protocol: str
    vault_symbol: str
    asset_symbol: str
    asset_price_usd: Decimal
    prev_convert_to_assets_1e18: int | Decimal
    new_convert_to_assets_1e18: int | Decimal
    pool_sqrt_price_x96: int | Decimal
    dex_pool_liquidity_usd: Decimal
    vault_instant_capacity_usd: Decimal
    max_flash_loan_usd: Decimal
    gas_cost_usd: Decimal
    vault_is_token0: bool = True
    token0_decimals: int = 18
    token1_decimals: int = 18
    blocks_since_rebase: int = 0
    repricing_window_blocks: int = 5
    flash_loan_source: str = "morpho_zero_bp"
    flash_loan_fee_bps: Decimal = _ZERO
    dex_fee_bps: Decimal = _D("1")
    vault_fee_bps: Decimal = _ZERO
    impact_coefficient: Decimal = _ONE
    capture_probability: Decimal = _D("0.75")
    expected_daily_triggers: Decimal = _D("1")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        oid = _strict_identifier(self.opportunity_id, "opportunity_id")
        chain = _strict_identifier(self.chain, "chain").lower()
        proto = _strict_identifier(self.vault_protocol, "vault_protocol").lower()
        vsym = _strict_identifier(self.vault_symbol, "vault_symbol")
        asym = _strict_identifier(self.asset_symbol, "asset_symbol")
        fl_src = _strict_identifier(self.flash_loan_source, "flash_loan_source").lower()

        px = _strict_pos_decimal(self.asset_price_usd, "asset_price_usd")
        prev_cta = _strict_pos_decimal(self.prev_convert_to_assets_1e18, "prev_convert_to_assets_1e18")
        new_cta = _strict_pos_decimal(self.new_convert_to_assets_1e18, "new_convert_to_assets_1e18")
        sp_x96 = _strict_pos_decimal(self.pool_sqrt_price_x96, "pool_sqrt_price_x96")
        dex_liq = _strict_pos_decimal(self.dex_pool_liquidity_usd, "dex_pool_liquidity_usd")
        vault_cap = _strict_nonneg_decimal(self.vault_instant_capacity_usd, "vault_instant_capacity_usd")
        max_fl = _strict_nonneg_decimal(self.max_flash_loan_usd, "max_flash_loan_usd")
        gas = _strict_nonneg_decimal(self.gas_cost_usd, "gas_cost_usd")
        is_t0 = _strict_bool(self.vault_is_token0, "vault_is_token0")
        dec0 = _strict_int(self.token0_decimals, "token0_decimals", 0, 36)
        dec1 = _strict_int(self.token1_decimals, "token1_decimals", 0, 36)
        blocks_since = _strict_int(self.blocks_since_rebase, "blocks_since_rebase", 0, 10_000)
        window_blocks = _strict_int(self.repricing_window_blocks, "repricing_window_blocks", 1, 50)
        fl_bps = _strict_bps(self.flash_loan_fee_bps, "flash_loan_fee_bps", strict_lt_100pct=True)
        dex_bps = _strict_bps(self.dex_fee_bps, "dex_fee_bps", strict_lt_100pct=True)
        vault_bps = _strict_bps(self.vault_fee_bps, "vault_fee_bps", strict_lt_100pct=True)
        k_imp = _strict_pos_decimal(self.impact_coefficient, "impact_coefficient")
        cap_p = _strict_share(self.capture_probability, "capture_probability")
        triggers = _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "vault_protocol", proto)
        object.__setattr__(self, "vault_symbol", vsym)
        object.__setattr__(self, "asset_symbol", asym)
        object.__setattr__(self, "asset_price_usd", px)
        object.__setattr__(self, "prev_convert_to_assets_1e18", prev_cta)
        object.__setattr__(self, "new_convert_to_assets_1e18", new_cta)
        object.__setattr__(self, "pool_sqrt_price_x96", sp_x96)
        object.__setattr__(self, "dex_pool_liquidity_usd", dex_liq)
        object.__setattr__(self, "vault_instant_capacity_usd", vault_cap)
        object.__setattr__(self, "max_flash_loan_usd", max_fl)
        object.__setattr__(self, "gas_cost_usd", gas)
        object.__setattr__(self, "vault_is_token0", is_t0)
        object.__setattr__(self, "token0_decimals", dec0)
        object.__setattr__(self, "token1_decimals", dec1)
        object.__setattr__(self, "blocks_since_rebase", blocks_since)
        object.__setattr__(self, "repricing_window_blocks", window_blocks)
        object.__setattr__(self, "flash_loan_source", fl_src)
        object.__setattr__(self, "flash_loan_fee_bps", fl_bps)
        object.__setattr__(self, "dex_fee_bps", dex_bps)
        object.__setattr__(self, "vault_fee_bps", vault_bps)
        object.__setattr__(self, "impact_coefficient", k_imp)
        object.__setattr__(self, "capture_probability", cap_p)
        object.__setattr__(self, "expected_daily_triggers", triggers)
        object.__setattr__(self, "timestamp_ms", ts)


@dataclass(frozen=True)
class Erc4626RebaseResult:
    """Exact Decimal evaluation output for an ERC-4626 rebase / yield-drip jump arb."""

    vertical: str
    opportunity_id: str
    chain: str
    vault_protocol: str
    vault_symbol: str
    asset_symbol: str
    direction: str
    action: str
    executable: bool
    skip_reason: str | None
    zero_collateral_required: bool
    flash_loan_source: str
    prev_exchange_rate: Decimal
    new_exchange_rate: Decimal
    pool_exchange_rate: Decimal
    rebase_step_bps: Decimal
    gross_spread_bps: Decimal
    total_fee_bps: Decimal
    net_linear_edge_bps: Decimal
    blocks_since_rebase: int
    effective_repricing_window_blocks: int
    unconstrained_optimal_size_usd: Decimal
    optimal_flash_loan_usd: Decimal
    optimal_flash_loan_assets: Decimal
    gross_profit_usd: Decimal
    flash_loan_fee_usd: Decimal
    dex_fee_usd: Decimal
    vault_fee_usd: Decimal
    price_impact_usd: Decimal
    gas_cost_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    net_margin_bps: Decimal
    capture_probability: Decimal
    expected_net_profit_usd: Decimal
    expected_daily_triggers: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None


def _coerce_erc4626(raw: Erc4626RebaseOpportunity | Mapping[str, Any]) -> Erc4626RebaseOpportunity:
    if isinstance(raw, Erc4626RebaseOpportunity):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        return Erc4626RebaseOpportunity(**raw)
    raise ValueError(f"unsupported ERC-4626 opportunity type: {type(raw).__name__}")


def evaluate_erc4626_rebase_arb(
    opportunity: Erc4626RebaseOpportunity | Mapping[str, Any],
    *,
    config: Erc4626RebaseConfig | None = None,
    now_ms: int | None = None,
) -> Erc4626RebaseResult:
    """Evaluate ERC-4626 ``convertToAssets(1e18)`` / rebase single-block jump vs lagging DEX ``sqrtPriceX96``."""
    opp = _coerce_erc4626(opportunity)
    cfg = config if config is not None else Erc4626RebaseConfig()
    if not isinstance(cfg, Erc4626RebaseConfig):
        raise ValueError("config must be an Erc4626RebaseConfig instance")

    age_ms, freshness_skip = _check_telemetry_freshness(opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms)
    eff_window = min(opp.repricing_window_blocks, cfg.max_repricing_window_blocks)

    with localcontext(_CTX):
        prev_rate = opp.prev_convert_to_assets_1e18 / _WAD
        new_rate = opp.new_convert_to_assets_1e18 / _WAD
        pool_rate = pool_rate_from_sqrt_price_x96(
            opp.pool_sqrt_price_x96,
            token0_decimals=opp.token0_decimals,
            token1_decimals=opp.token1_decimals,
            vault_is_token0=opp.vault_is_token0,
        )
        rebase_step_bps = ((new_rate - prev_rate) / prev_rate) * _BPS

        if new_rate > pool_rate:
            direction = ERC4626_DIR_BUY_POOL_REDEEM
            gross_frac = (new_rate - pool_rate) / pool_rate
        elif new_rate < pool_rate:
            direction = ERC4626_DIR_DEPOSIT_SELL_POOL
            gross_frac = (pool_rate - new_rate) / new_rate
        else:
            direction = ERC4626_DIR_FLAT
            gross_frac = _ZERO

        gross_spread_bps = gross_frac * _BPS
        total_fee_bps = opp.flash_loan_fee_bps + opp.dex_fee_bps + opp.vault_fee_bps
        total_fee_frac = total_fee_bps / _BPS
        net_linear_edge_frac = gross_frac - total_fee_frac
        net_linear_edge_bps = net_linear_edge_frac * _BPS

        skip_reason: str | None = freshness_skip
        unconstrained_q = _ZERO
        optimal_q = _ZERO
        optimal_assets = _ZERO
        gross_profit = _ZERO
        fl_fee = _ZERO
        dex_fee = _ZERO
        vault_fee = _ZERO
        impact_usd = _ZERO
        gas_usd = _ZERO
        total_cost = _ZERO
        raw_net = _ZERO
        net_margin_bps = _ZERO

        if skip_reason is None:
            if opp.blocks_since_rebase > eff_window:
                skip_reason = "REPRICING_WINDOW_EXPIRED"
            elif direction == ERC4626_DIR_FLAT:
                skip_reason = "NO_RATE_DISLOCATION"
            elif net_linear_edge_frac <= _ZERO:
                skip_reason = "INSIDE_NO_ARB_FEE_BAND"
            elif opp.vault_instant_capacity_usd <= _ZERO:
                skip_reason = "ZERO_VAULT_CAPACITY"
            elif opp.max_flash_loan_usd <= _ZERO:
                skip_reason = "ZERO_FLASH_LOAN_CAPACITY"
            else:
                # Exact concave optimum: Pi(Q) = e*Q - (k_imp / D_dex) * Q^2 - G_gas
                unconstrained_q = (net_linear_edge_frac * opp.dex_pool_liquidity_usd) / (_TWO * opp.impact_coefficient)
                optimal_q = min(unconstrained_q, opp.vault_instant_capacity_usd, opp.max_flash_loan_usd)
                optimal_assets = optimal_q / opp.asset_price_usd

                gross_profit = _quant_usd(optimal_q * gross_frac)
                fl_fee = _quant_usd(optimal_q * (opp.flash_loan_fee_bps / _BPS))
                dex_fee = _quant_usd(optimal_q * (opp.dex_fee_bps / _BPS))
                vault_fee = _quant_usd(optimal_q * (opp.vault_fee_bps / _BPS))
                impact_usd = _quant_usd(
                    (opp.impact_coefficient / opp.dex_pool_liquidity_usd) * optimal_q * optimal_q
                )
                gas_usd = _quant_usd(opp.gas_cost_usd)
                total_cost = fl_fee + dex_fee + vault_fee + impact_usd + gas_usd
                raw_net = gross_profit - total_cost
                net_margin_bps = (raw_net / optimal_q) * _BPS if optimal_q > _ZERO else _ZERO

                if raw_net <= _ZERO:
                    skip_reason = "NON_POSITIVE_NET_PROFIT"
                elif raw_net < cfg.min_net_profit_usd:
                    skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
                elif net_margin_bps < cfg.min_net_margin_bps:
                    skip_reason = "BELOW_MIN_NET_MARGIN_HURDLE"

        executable = skip_reason is None
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = exec_net * opp.capture_probability
        daily_ev = exp_net * opp.expected_daily_triggers

        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(opp.chain, _ONE)
        window_freshness_mult = (
            _D(eff_window - opp.blocks_since_rebase + 1) / _D(eff_window + 1)
            if opp.blocks_since_rebase <= eff_window
            else _ZERO
        )
        priority_score = (exp_net * chain_mult * window_freshness_mult) if executable else _ZERO

    return Erc4626RebaseResult(
        vertical=VERTICAL_ERC4626_REBASE,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        vault_protocol=opp.vault_protocol,
        vault_symbol=opp.vault_symbol,
        asset_symbol=opp.asset_symbol,
        direction=direction,
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        flash_loan_source=opp.flash_loan_source,
        prev_exchange_rate=prev_rate,
        new_exchange_rate=new_rate,
        pool_exchange_rate=pool_rate,
        rebase_step_bps=rebase_step_bps,
        gross_spread_bps=gross_spread_bps,
        total_fee_bps=total_fee_bps,
        net_linear_edge_bps=net_linear_edge_bps,
        blocks_since_rebase=opp.blocks_since_rebase,
        effective_repricing_window_blocks=eff_window,
        unconstrained_optimal_size_usd=unconstrained_q,
        optimal_flash_loan_usd=optimal_q if executable else _ZERO,
        optimal_flash_loan_assets=optimal_assets if executable else _ZERO,
        gross_profit_usd=gross_profit,
        flash_loan_fee_usd=fl_fee,
        dex_fee_usd=dex_fee,
        vault_fee_usd=vault_fee,
        price_impact_usd=impact_usd,
        gas_cost_usd=gas_usd,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        net_margin_bps=net_margin_bps,
        capture_probability=opp.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=opp.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


# ---------------------------------------------------------------------------
# Vertical 2: Pendle PT Linear-Discount / TWAP Oracle-Lag Pre-Liq Queue
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PtOracleLagConfig:
    """Configuration & lead-time limits for Pendle PT oracle-lag pre-liquidation detection."""

    min_net_profit_usd: Decimal = _D("5.00")
    min_net_margin_bps: Decimal = _D("5.0")
    max_lead_time_seconds: int = 3_600
    max_telemetry_age_ms: int = 30_000
    immediate_priority_multiplier: Decimal = _D("1.35")
    pre_liq_priority_multiplier: Decimal = _D("1.10")

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_net_profit_usd", _strict_pos_decimal(self.min_net_profit_usd, "min_net_profit_usd"))
        object.__setattr__(self, "min_net_margin_bps", _strict_nonneg_decimal(self.min_net_margin_bps, "min_net_margin_bps"))
        object.__setattr__(self, "max_lead_time_seconds", _strict_int(self.max_lead_time_seconds, "max_lead_time_seconds", 0))
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        object.__setattr__(
            self,
            "immediate_priority_multiplier",
            _strict_pos_decimal(self.immediate_priority_multiplier, "immediate_priority_multiplier"),
        )
        object.__setattr__(
            self,
            "pre_liq_priority_multiplier",
            _strict_pos_decimal(self.pre_liq_priority_multiplier, "pre_liq_priority_multiplier"),
        )


@dataclass(frozen=True)
class PtOracleLagPosition:
    """Lending position backed by Pendle PT collateral with a lagging linear-discount or TWAP oracle."""

    position_id: str
    chain: str
    lending_protocol: str
    market_id: str
    pt_symbol: str
    underlying_symbol: str
    underlying_price_usd: Decimal
    collateral_pt_amount: Decimal
    debt_usd: Decimal
    lltv: Decimal
    liquidation_bonus_bps: Decimal
    spot_implied_apy: Decimal
    maturity_ms: int
    oracle_mode: str  # "twap" or "linear_discount"
    pt_amm_liquidity_usd: Decimal
    max_flash_loan_usd: Decimal
    gas_cost_usd: Decimal
    current_oracle_pt_price_in_underlying: Decimal | None = None
    oracle_base_discount_rate: Decimal = _D("0.10")
    projected_oracle_pt_price_in_underlying: Decimal | None = None
    twap_window_seconds: int = 1_800
    oracle_tick_interval_seconds: int = 0
    seconds_until_next_tick: int = 0
    close_factor: Decimal = _ONE
    flash_loan_source: str = "morpho_zero_bp"
    flash_loan_fee_bps: Decimal = _ZERO
    pt_amm_fee_bps: Decimal = _D("10")
    sy_unwrap_fee_bps: Decimal = _D("2")
    impact_coefficient: Decimal = _ONE
    capture_probability: Decimal = _D("0.70")
    expected_daily_triggers: Decimal = _D("1")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        pid = _strict_identifier(self.position_id, "position_id")
        chain = _strict_identifier(self.chain, "chain").lower()
        proto = _strict_identifier(self.lending_protocol, "lending_protocol").lower()
        mkt = _strict_identifier(self.market_id, "market_id")
        pt_sym = _strict_identifier(self.pt_symbol, "pt_symbol")
        und_sym = _strict_identifier(self.underlying_symbol, "underlying_symbol")
        fl_src = _strict_identifier(self.flash_loan_source, "flash_loan_source").lower()

        mode = _strict_identifier(self.oracle_mode, "oracle_mode").lower()
        if mode not in {PT_ORACLE_MODE_TWAP, PT_ORACLE_MODE_LINEAR_DISCOUNT}:
            raise ValueError(f"oracle_mode must be '{PT_ORACLE_MODE_TWAP}' or '{PT_ORACLE_MODE_LINEAR_DISCOUNT}'")

        und_px = _strict_pos_decimal(self.underlying_price_usd, "underlying_price_usd")
        coll_pt = _strict_pos_decimal(self.collateral_pt_amount, "collateral_pt_amount")
        debt = _strict_pos_decimal(self.debt_usd, "debt_usd")
        lltv = _strict_share(self.lltv, "lltv", strict_pos=True, strict_lt_one=True)
        liq_bps = _strict_bps(self.liquidation_bonus_bps, "liquidation_bonus_bps", strict_lt_100pct=True)
        spot_apy = _strict_nonneg_decimal(self.spot_implied_apy, "spot_implied_apy")
        mat_ms = _strict_int(self.maturity_ms, "maturity_ms", 0, _MAX_EPOCH_MS)
        amm_liq = _strict_pos_decimal(self.pt_amm_liquidity_usd, "pt_amm_liquidity_usd")
        max_fl = _strict_nonneg_decimal(self.max_flash_loan_usd, "max_flash_loan_usd")
        gas = _strict_nonneg_decimal(self.gas_cost_usd, "gas_cost_usd")

        cur_oracle = (
            None
            if self.current_oracle_pt_price_in_underlying is None
            else _strict_pos_decimal(self.current_oracle_pt_price_in_underlying, "current_oracle_pt_price_in_underlying")
        )
        base_disc = _strict_nonneg_decimal(self.oracle_base_discount_rate, "oracle_base_discount_rate")
        proj_oracle = (
            None
            if self.projected_oracle_pt_price_in_underlying is None
            else _strict_pos_decimal(
                self.projected_oracle_pt_price_in_underlying,
                "projected_oracle_pt_price_in_underlying",
            )
        )
        twap_win = _strict_int(self.twap_window_seconds, "twap_window_seconds", 0, 86_400 * 7)
        tick_int = _strict_int(self.oracle_tick_interval_seconds, "oracle_tick_interval_seconds", 0, 86_400)
        next_tick = _strict_int(self.seconds_until_next_tick, "seconds_until_next_tick", 0, 86_400 * 7)

        if mode == PT_ORACLE_MODE_TWAP:
            if cur_oracle is None:
                raise ValueError("current_oracle_pt_price_in_underlying is required in 'twap' oracle_mode")
            if twap_win <= 0:
                raise ValueError("twap_window_seconds must be > 0 in 'twap' oracle_mode")

        cf = _strict_share(self.close_factor, "close_factor", strict_pos=True)
        fl_bps = _strict_bps(self.flash_loan_fee_bps, "flash_loan_fee_bps", strict_lt_100pct=True)
        amm_bps = _strict_bps(self.pt_amm_fee_bps, "pt_amm_fee_bps", strict_lt_100pct=True)
        sy_bps = _strict_bps(self.sy_unwrap_fee_bps, "sy_unwrap_fee_bps", strict_lt_100pct=True)
        k_imp = _strict_pos_decimal(self.impact_coefficient, "impact_coefficient")
        cap_p = _strict_share(self.capture_probability, "capture_probability")
        triggers = _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        object.__setattr__(self, "position_id", pid)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "lending_protocol", proto)
        object.__setattr__(self, "market_id", mkt)
        object.__setattr__(self, "pt_symbol", pt_sym)
        object.__setattr__(self, "underlying_symbol", und_sym)
        object.__setattr__(self, "underlying_price_usd", und_px)
        object.__setattr__(self, "collateral_pt_amount", coll_pt)
        object.__setattr__(self, "debt_usd", debt)
        object.__setattr__(self, "lltv", lltv)
        object.__setattr__(self, "liquidation_bonus_bps", liq_bps)
        object.__setattr__(self, "spot_implied_apy", spot_apy)
        object.__setattr__(self, "maturity_ms", mat_ms)
        object.__setattr__(self, "oracle_mode", mode)
        object.__setattr__(self, "pt_amm_liquidity_usd", amm_liq)
        object.__setattr__(self, "max_flash_loan_usd", max_fl)
        object.__setattr__(self, "gas_cost_usd", gas)
        object.__setattr__(self, "current_oracle_pt_price_in_underlying", cur_oracle)
        object.__setattr__(self, "oracle_base_discount_rate", base_disc)
        object.__setattr__(self, "projected_oracle_pt_price_in_underlying", proj_oracle)
        object.__setattr__(self, "twap_window_seconds", twap_win)
        object.__setattr__(self, "oracle_tick_interval_seconds", tick_int)
        object.__setattr__(self, "seconds_until_next_tick", next_tick)
        object.__setattr__(self, "close_factor", cf)
        object.__setattr__(self, "flash_loan_source", fl_src)
        object.__setattr__(self, "flash_loan_fee_bps", fl_bps)
        object.__setattr__(self, "pt_amm_fee_bps", amm_bps)
        object.__setattr__(self, "sy_unwrap_fee_bps", sy_bps)
        object.__setattr__(self, "impact_coefficient", k_imp)
        object.__setattr__(self, "capture_probability", cap_p)
        object.__setattr__(self, "expected_daily_triggers", triggers)
        object.__setattr__(self, "timestamp_ms", ts)


@dataclass(frozen=True)
class PtOracleLagResult:
    """Exact Decimal pre-liquidation cliff detection & PT/SY unwind profitability output."""

    vertical: str
    opportunity_id: str
    position_id: str
    chain: str
    lending_protocol: str
    market_id: str
    pt_symbol: str
    underlying_symbol: str
    oracle_mode: str
    cliff_state: str
    queue_rank: int | None
    action: str
    executable: bool
    skip_reason: str | None
    zero_collateral_required: bool
    flash_loan_source: str
    time_to_maturity_years: Decimal
    spot_implied_apy: Decimal
    spot_pt_price_in_underlying: Decimal
    current_oracle_pt_price_in_underlying: Decimal
    execution_oracle_pt_price_in_underlying: Decimal
    liquidation_trigger_pt_price_in_underlying: Decimal
    oracle_lag_bps: Decimal
    current_health_factor: Decimal
    spot_health_factor: Decimal
    lead_time_seconds: Decimal | None
    repay_debt_usd: Decimal
    seized_pt_amount: Decimal
    unwind_gross_proceeds_usd: Decimal
    gross_profit_usd: Decimal
    flash_loan_fee_usd: Decimal
    pt_sy_amm_fee_usd: Decimal
    sy_unwrap_fee_usd: Decimal
    price_impact_usd: Decimal
    gas_cost_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    net_margin_bps: Decimal
    capture_probability: Decimal
    expected_net_profit_usd: Decimal
    expected_daily_triggers: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None


@dataclass(frozen=True)
class PtOracleLagQueueResult:
    """Ordered Pendle PT pre-liquidation queue across all evaluated borrower positions."""

    vertical: str
    evaluated_count: int
    currently_liquidatable_count: int
    pre_liquidation_cliff_count: int
    executable_count: int
    skipped_count: int
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_usd: Decimal
    pnl_conservation_error_usd: Decimal
    pnl_conserved: bool
    positions: tuple[PtOracleLagResult, ...]
    imminent_queue: tuple[PtOracleLagResult, ...]


def _coerce_pt_position(raw: PtOracleLagPosition | Mapping[str, Any]) -> PtOracleLagPosition:
    if isinstance(raw, PtOracleLagPosition):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        return PtOracleLagPosition(**raw)
    raise ValueError(f"unsupported Pendle PT position type: {type(raw).__name__}")


def evaluate_pt_oracle_lag_position(
    position: PtOracleLagPosition | Mapping[str, Any],
    *,
    config: PtOracleLagConfig | None = None,
    now_ms: int | None = None,
) -> PtOracleLagResult:
    """Evaluate a single Pendle PT lending position for oracle-lag liquidation cliff & PT/SY unwind PnL."""
    pos = _coerce_pt_position(position)
    cfg = config if config is not None else PtOracleLagConfig()
    if not isinstance(cfg, PtOracleLagConfig):
        raise ValueError("config must be a PtOracleLagConfig instance")

    age_ms, freshness_skip = _check_telemetry_freshness(pos.timestamp_ms, now_ms, cfg.max_telemetry_age_ms)
    eval_clock_ms = pos.timestamp_ms if now_ms is None else _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)

    with localcontext(_CTX):
        remaining_ms = max(0, pos.maturity_ms - eval_clock_ms)
        tau_years = _D(remaining_ms) / _MS_PER_YEAR

        # Exact Pendle PT spot price in underlying: (1 + spot_implied_apy)^(-tau)
        spot_pt_px = _ONE if tau_years == _ZERO else (_ONE + pos.spot_implied_apy) ** (-tau_years)

        # Current lending oracle PT price in underlying
        if pos.oracle_mode == PT_ORACLE_MODE_LINEAR_DISCOUNT:
            if pos.current_oracle_pt_price_in_underlying is not None:
                cur_oracle_px = pos.current_oracle_pt_price_in_underlying
            else:
                cur_oracle_px = max(_ZERO, _ONE - pos.oracle_base_discount_rate * tau_years)
        else:
            assert pos.current_oracle_pt_price_in_underlying is not None
            cur_oracle_px = pos.current_oracle_pt_price_in_underlying

        oracle_lag_bps = ((cur_oracle_px - spot_pt_px) / spot_pt_px) * _BPS if spot_pt_px > _ZERO else _ZERO
        denom = pos.collateral_pt_amount * pos.underlying_price_usd * pos.lltv
        liq_trigger_px = pos.debt_usd / denom
        current_hf = (denom * cur_oracle_px) / pos.debt_usd if cur_oracle_px > _ZERO else _ZERO
        spot_hf = (denom * spot_pt_px) / pos.debt_usd

        cliff_state = PT_CLIFF_HEALTHY
        lead_time_sec: Decimal | None = None
        exec_oracle_px = cur_oracle_px
        skip_reason: str | None = freshness_skip

        if cur_oracle_px <= _ZERO:
            skip_reason = skip_reason or "INVALID_ZERO_ORACLE_PRICE"
        elif current_hf < _ONE:
            cliff_state = PT_CLIFF_CURRENTLY_LIQUIDATABLE
            lead_time_sec = _ZERO
            exec_oracle_px = cur_oracle_px
        elif spot_hf < _ONE and cur_oracle_px > spot_pt_px:
            cliff_state = PT_CLIFF_PRE_LIQUIDATION
            if pos.oracle_mode == PT_ORACLE_MODE_TWAP:
                twap_w = _D(pos.twap_window_seconds)
                raw_cross = twap_w * (cur_oracle_px - liq_trigger_px) / (cur_oracle_px - spot_pt_px)
                next_t = _D(pos.seconds_until_next_tick)
                if pos.oracle_tick_interval_seconds > 0:
                    if raw_cross <= next_t:
                        lead_time_sec = next_t
                    else:
                        step_d = _D(pos.oracle_tick_interval_seconds)
                        extra_steps = ((raw_cross - next_t) / step_d).to_integral_value(rounding=ROUND_CEILING)
                        lead_time_sec = next_t + extra_steps * step_d
                else:
                    lead_time_sec = max(next_t, raw_cross)
                frac = min(_ONE, lead_time_sec / twap_w)
                exec_oracle_px = max(spot_pt_px, cur_oracle_px - frac * (cur_oracle_px - spot_pt_px))
            else:
                lead_time_sec = _D(pos.seconds_until_next_tick)
                if pos.projected_oracle_pt_price_in_underlying is not None:
                    exec_oracle_px = pos.projected_oracle_pt_price_in_underlying
                else:
                    exec_oracle_px = spot_pt_px
                # Ensure projected tick actually triggers liquidation!
                projected_hf = (denom * exec_oracle_px) / pos.debt_usd
                if projected_hf >= _ONE:
                    cliff_state = PT_CLIFF_HEALTHY
                    lead_time_sec = None
                    if skip_reason is None:
                        skip_reason = "PROJECTED_TICK_STILL_HEALTHY"

        repay_usd = _ZERO
        seized_pt = _ZERO
        unwind_gross = _ZERO
        gross_profit = _ZERO
        fl_fee = _ZERO
        amm_fee = _ZERO
        sy_fee = _ZERO
        impact_usd = _ZERO
        gas_usd = _ZERO
        total_cost = _ZERO
        raw_net = _ZERO
        net_margin_bps = _ZERO

        if skip_reason is None:
            if cliff_state == PT_CLIFF_HEALTHY:
                skip_reason = "POSITION_HEALTHY_AT_SPOT"
            elif (
                cliff_state == PT_CLIFF_PRE_LIQUIDATION
                and lead_time_sec is not None
                and lead_time_sec > _D(cfg.max_lead_time_seconds)
            ):
                skip_reason = "CLIFF_BEYOND_LEAD_TIME_HORIZON"
            elif pos.max_flash_loan_usd <= _ZERO:
                skip_reason = "ZERO_FLASH_LOAN_CAPACITY"
            else:
                liq_bonus = pos.liquidation_bonus_bps / _BPS
                max_repay_close = pos.debt_usd * pos.close_factor
                max_repay_coll = (
                    pos.collateral_pt_amount * exec_oracle_px * pos.underlying_price_usd
                ) / (_ONE + liq_bonus)
                repay_usd = min(max_repay_close, max_repay_coll, pos.max_flash_loan_usd)
                seized_pt = (repay_usd * (_ONE + liq_bonus)) / (exec_oracle_px * pos.underlying_price_usd)
                unwind_gross = seized_pt * spot_pt_px * pos.underlying_price_usd

                if unwind_gross <= repay_usd:
                    skip_reason = "UNWIND_HAIRCUT_EXCEEDS_BONUS"
                else:
                    gross_profit = _quant_usd(unwind_gross - repay_usd)
                    fl_fee = _quant_usd(repay_usd * (pos.flash_loan_fee_bps / _BPS))
                    amm_fee = _quant_usd(unwind_gross * (pos.pt_amm_fee_bps / _BPS))
                    sy_fee = _quant_usd(unwind_gross * (pos.sy_unwrap_fee_bps / _BPS))
                    impact_usd = _quant_usd(
                        (pos.impact_coefficient / pos.pt_amm_liquidity_usd) * unwind_gross * unwind_gross
                    )
                    gas_usd = _quant_usd(pos.gas_cost_usd)
                    total_cost = fl_fee + amm_fee + sy_fee + impact_usd + gas_usd
                    raw_net = gross_profit - total_cost
                    net_margin_bps = (raw_net / repay_usd) * _BPS if repay_usd > _ZERO else _ZERO

                    if raw_net <= _ZERO:
                        skip_reason = "NON_POSITIVE_NET_PROFIT"
                    elif raw_net < cfg.min_net_profit_usd:
                        skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
                    elif net_margin_bps < cfg.min_net_margin_bps:
                        skip_reason = "BELOW_MIN_NET_MARGIN_HURDLE"

        executable = skip_reason is None
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = exec_net * pos.capture_probability
        daily_ev = exp_net * pos.expected_daily_triggers

        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(pos.chain, _ONE)
        if not executable:
            priority_score = _ZERO
        elif cliff_state == PT_CLIFF_CURRENTLY_LIQUIDATABLE:
            priority_score = exp_net * chain_mult * cfg.immediate_priority_multiplier
        else:
            horizon = _D(max(1, cfg.max_lead_time_seconds))
            imminence = max(_D("0.10"), _ONE - ((lead_time_sec or _ZERO) / horizon))
            priority_score = exp_net * chain_mult * cfg.pre_liq_priority_multiplier * imminence

    return PtOracleLagResult(
        vertical=VERTICAL_PT_ORACLE_LAG,
        opportunity_id=pos.position_id,
        position_id=pos.position_id,
        chain=pos.chain,
        lending_protocol=pos.lending_protocol,
        market_id=pos.market_id,
        pt_symbol=pos.pt_symbol,
        underlying_symbol=pos.underlying_symbol,
        oracle_mode=pos.oracle_mode,
        cliff_state=cliff_state,
        queue_rank=None,
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        flash_loan_source=pos.flash_loan_source,
        time_to_maturity_years=tau_years,
        spot_implied_apy=pos.spot_implied_apy,
        spot_pt_price_in_underlying=spot_pt_px,
        current_oracle_pt_price_in_underlying=cur_oracle_px,
        execution_oracle_pt_price_in_underlying=exec_oracle_px,
        liquidation_trigger_pt_price_in_underlying=liq_trigger_px,
        oracle_lag_bps=oracle_lag_bps,
        current_health_factor=current_hf,
        spot_health_factor=spot_hf,
        lead_time_seconds=lead_time_sec,
        repay_debt_usd=repay_usd if executable else _ZERO,
        seized_pt_amount=seized_pt if executable else _ZERO,
        unwind_gross_proceeds_usd=unwind_gross if executable else _ZERO,
        gross_profit_usd=gross_profit,
        flash_loan_fee_usd=fl_fee,
        pt_sy_amm_fee_usd=amm_fee,
        sy_unwrap_fee_usd=sy_fee,
        price_impact_usd=impact_usd,
        gas_cost_usd=gas_usd,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        net_margin_bps=net_margin_bps,
        capture_probability=pos.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=pos.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


def evaluate_pt_oracle_lag_queue(
    positions: PtOracleLagPosition | Mapping[str, Any] | Sequence[PtOracleLagPosition | Mapping[str, Any]],
    *,
    config: PtOracleLagConfig | None = None,
    now_ms: int | None = None,
) -> PtOracleLagQueueResult:
    """Detect and order Pendle PT linear-discount / TWAP oracle-lag pre-liquidation cliffs."""
    if isinstance(positions, (str, bytes)):
        raise ValueError("positions must be a position or sequence of positions, not str/bytes")
    if isinstance(positions, (PtOracleLagPosition, Mapping)):
        items: Sequence[PtOracleLagPosition | Mapping[str, Any]] = (positions,)
    elif isinstance(positions, Sequence):
        items = positions
    else:
        raise ValueError(f"unsupported positions container type: {type(positions).__name__}")

    cfg = config if config is not None else PtOracleLagConfig()
    if not isinstance(cfg, PtOracleLagConfig):
        raise ValueError("config must be a PtOracleLagConfig instance")

    evaluated = [evaluate_pt_oracle_lag_position(item, config=cfg, now_ms=now_ms) for item in items]

    def _exec_key(r: PtOracleLagResult) -> tuple[Decimal, Decimal, Decimal, str]:
        lt = r.lead_time_seconds if r.lead_time_seconds is not None else _D("1e18")
        return (lt, -r.priority_score, -r.raw_net_profit_usd, r.position_id)

    def _skip_key(r: PtOracleLagResult) -> tuple[int, Decimal, str]:
        state_ord = {
            PT_CLIFF_CURRENTLY_LIQUIDATABLE: 0,
            PT_CLIFF_PRE_LIQUIDATION: 1,
            PT_CLIFF_HEALTHY: 2,
        }.get(r.cliff_state, 3)
        lt = r.lead_time_seconds if r.lead_time_seconds is not None else _D("1e18")
        return (state_ord, lt, r.position_id)

    exec_sorted = sorted((r for r in evaluated if r.executable), key=_exec_key)
    skip_sorted = sorted((r for r in evaluated if not r.executable), key=_skip_key)

    ranked_exec = tuple(
        PtOracleLagResult(**{**asdict(r), "queue_rank": idx + 1})
        for idx, r in enumerate(exec_sorted)
    )
    all_ordered = (*ranked_exec, *skip_sorted)

    with localcontext(_CTX):
        exec_gross = sum((r.executable_gross_usd for r in ranked_exec), _ZERO)
        exec_cost = sum((r.executable_cost_usd for r in ranked_exec), _ZERO)
        exec_net = sum((r.executable_net_profit_usd for r in ranked_exec), _ZERO)
        cons_err = (exec_gross - exec_cost) - exec_net

    cur_liq_cnt = sum(1 for r in all_ordered if r.cliff_state == PT_CLIFF_CURRENTLY_LIQUIDATABLE)
    pre_liq_cnt = sum(1 for r in all_ordered if r.cliff_state == PT_CLIFF_PRE_LIQUIDATION)

    return PtOracleLagQueueResult(
        vertical=VERTICAL_PT_ORACLE_LAG,
        evaluated_count=len(all_ordered),
        currently_liquidatable_count=cur_liq_cnt,
        pre_liquidation_cliff_count=pre_liq_cnt,
        executable_count=len(ranked_exec),
        skipped_count=len(skip_sorted),
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_usd=exec_net,
        pnl_conservation_error_usd=cons_err,
        pnl_conserved=(cons_err == _ZERO),
        positions=all_ordered,
        imminent_queue=ranked_exec,
    )


# ---------------------------------------------------------------------------
# Vertical 3: LST Deposit-Pool & Instant-Redemption Buffer Window Arb
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LstBufferConfig:
    """Configuration & risk hurdles for LST deposit-pool / instant-redemption buffer arb."""

    min_net_profit_usd: Decimal = _D("2.00")
    min_net_margin_bps: Decimal = _D("2.0")
    max_telemetry_age_ms: int = 30_000

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_net_profit_usd", _strict_pos_decimal(self.min_net_profit_usd, "min_net_profit_usd"))
        object.__setattr__(self, "min_net_margin_bps", _strict_nonneg_decimal(self.min_net_margin_bps, "min_net_margin_bps"))
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))


@dataclass(frozen=True)
class LstBufferOpportunity:
    """LST instant mint/redeem buffer arb (RocketPool rETH, beHYPE/stHYPE Overseer, Sui instant-unstake)."""

    opportunity_id: str
    chain: str
    protocol: str
    lst_symbol: str
    underlying_symbol: str
    underlying_price_usd: Decimal
    protocol_exchange_rate: Decimal
    amm_spot_rate: Decimal
    available_buffer_underlying: Decimal
    amm_liquidity_usd: Decimal
    max_flash_loan_usd: Decimal
    gas_cost_usd: Decimal
    buffer_direction: str = LST_DIR_AUTO
    buffer_safety_haircut_bps: Decimal = _ZERO
    flash_loan_source: str = "morpho_zero_bp"
    flash_loan_fee_bps: Decimal = _ZERO
    amm_fee_bps: Decimal = _D("4")
    protocol_buffer_fee_bps: Decimal = _D("5")
    impact_coefficient: Decimal = _ONE
    buffer_paused: bool = False
    capture_probability: Decimal = _D("0.75")
    expected_daily_triggers: Decimal = _D("3")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        oid = _strict_identifier(self.opportunity_id, "opportunity_id")
        chain = _strict_identifier(self.chain, "chain").lower()
        proto = _strict_identifier(self.protocol, "protocol").lower()
        lst_sym = _strict_identifier(self.lst_symbol, "lst_symbol")
        und_sym = _strict_identifier(self.underlying_symbol, "underlying_symbol")
        fl_src = _strict_identifier(self.flash_loan_source, "flash_loan_source").lower()

        bdir = _strict_identifier(self.buffer_direction, "buffer_direction").lower()
        if bdir not in {LST_DIR_AUTO, LST_DIR_INSTANT_REDEEM, LST_DIR_INSTANT_MINT}:
            raise ValueError(
                f"buffer_direction must be '{LST_DIR_AUTO}', '{LST_DIR_INSTANT_REDEEM}', or '{LST_DIR_INSTANT_MINT}'"
            )

        und_px = _strict_pos_decimal(self.underlying_price_usd, "underlying_price_usd")
        proto_rate = _strict_pos_decimal(self.protocol_exchange_rate, "protocol_exchange_rate")
        amm_rate = _strict_pos_decimal(self.amm_spot_rate, "amm_spot_rate")
        avail_buf = _strict_nonneg_decimal(self.available_buffer_underlying, "available_buffer_underlying")
        amm_liq = _strict_pos_decimal(self.amm_liquidity_usd, "amm_liquidity_usd")
        max_fl = _strict_nonneg_decimal(self.max_flash_loan_usd, "max_flash_loan_usd")
        gas = _strict_nonneg_decimal(self.gas_cost_usd, "gas_cost_usd")
        haircut_bps = _strict_bps(self.buffer_safety_haircut_bps, "buffer_safety_haircut_bps", strict_lt_100pct=True)
        fl_bps = _strict_bps(self.flash_loan_fee_bps, "flash_loan_fee_bps", strict_lt_100pct=True)
        amm_bps = _strict_bps(self.amm_fee_bps, "amm_fee_bps", strict_lt_100pct=True)
        p_bps = _strict_bps(self.protocol_buffer_fee_bps, "protocol_buffer_fee_bps", strict_lt_100pct=True)
        k_imp = _strict_pos_decimal(self.impact_coefficient, "impact_coefficient")
        paused = _strict_bool(self.buffer_paused, "buffer_paused")
        cap_p = _strict_share(self.capture_probability, "capture_probability")
        triggers = _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "protocol", proto)
        object.__setattr__(self, "lst_symbol", lst_sym)
        object.__setattr__(self, "underlying_symbol", und_sym)
        object.__setattr__(self, "underlying_price_usd", und_px)
        object.__setattr__(self, "protocol_exchange_rate", proto_rate)
        object.__setattr__(self, "amm_spot_rate", amm_rate)
        object.__setattr__(self, "available_buffer_underlying", avail_buf)
        object.__setattr__(self, "amm_liquidity_usd", amm_liq)
        object.__setattr__(self, "max_flash_loan_usd", max_fl)
        object.__setattr__(self, "gas_cost_usd", gas)
        object.__setattr__(self, "buffer_direction", bdir)
        object.__setattr__(self, "buffer_safety_haircut_bps", haircut_bps)
        object.__setattr__(self, "flash_loan_source", fl_src)
        object.__setattr__(self, "flash_loan_fee_bps", fl_bps)
        object.__setattr__(self, "amm_fee_bps", amm_bps)
        object.__setattr__(self, "protocol_buffer_fee_bps", p_bps)
        object.__setattr__(self, "impact_coefficient", k_imp)
        object.__setattr__(self, "buffer_paused", paused)
        object.__setattr__(self, "capture_probability", cap_p)
        object.__setattr__(self, "expected_daily_triggers", triggers)
        object.__setattr__(self, "timestamp_ms", ts)


@dataclass(frozen=True)
class LstBufferResult:
    """Exact Decimal evaluation output for an LST deposit-pool / instant-redemption buffer arb."""

    vertical: str
    opportunity_id: str
    chain: str
    protocol: str
    lst_symbol: str
    underlying_symbol: str
    direction: str
    action: str
    executable: bool
    skip_reason: str | None
    zero_collateral_required: bool
    zero_excess_revert_guaranteed: bool
    buffer_capped: bool
    flash_loan_source: str
    protocol_exchange_rate: Decimal
    amm_spot_rate: Decimal
    gross_spread_bps: Decimal
    total_fee_bps: Decimal
    net_linear_edge_bps: Decimal
    available_buffer_underlying: Decimal
    available_buffer_usd: Decimal
    usable_buffer_usd: Decimal
    effective_buffer_input_cap_usd: Decimal
    optimal_amm_size_usd: Decimal
    optimal_flash_trade_usd: Decimal
    optimal_flash_trade_underlying: Decimal
    buffer_consumed_usd: Decimal
    buffer_utilization_ratio: Decimal
    gross_profit_usd: Decimal
    flash_loan_fee_usd: Decimal
    amm_fee_usd: Decimal
    protocol_buffer_fee_usd: Decimal
    price_impact_usd: Decimal
    gas_cost_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    net_margin_bps: Decimal
    capture_probability: Decimal
    expected_net_profit_usd: Decimal
    expected_daily_triggers: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None


def _coerce_lst_buffer(raw: LstBufferOpportunity | Mapping[str, Any]) -> LstBufferOpportunity:
    if isinstance(raw, LstBufferOpportunity):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        return LstBufferOpportunity(**raw)
    raise ValueError(f"unsupported LST buffer opportunity type: {type(raw).__name__}")


def evaluate_lst_buffer_arb(
    opportunity: LstBufferOpportunity | Mapping[str, Any],
    *,
    config: LstBufferConfig | None = None,
    now_ms: int | None = None,
) -> LstBufferResult:
    """Evaluate LST instant mint/redeem buffer arb capped strictly to ``<= min(available_buffer, optimal_amm_size)``."""
    opp = _coerce_lst_buffer(opportunity)
    cfg = config if config is not None else LstBufferConfig()
    if not isinstance(cfg, LstBufferConfig):
        raise ValueError("config must be an LstBufferConfig instance")

    age_ms, freshness_skip = _check_telemetry_freshness(opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms)

    with localcontext(_CTX):
        avail_buf_usd = opp.available_buffer_underlying * opp.underlying_price_usd
        usable_buf_usd = avail_buf_usd * (_ONE - opp.buffer_safety_haircut_bps / _BPS)

        if opp.buffer_direction == LST_DIR_AUTO:
            if opp.amm_spot_rate < opp.protocol_exchange_rate:
                direction = LST_DIR_INSTANT_REDEEM
            elif opp.amm_spot_rate > opp.protocol_exchange_rate:
                direction = LST_DIR_INSTANT_MINT
            else:
                direction = LST_DIR_FLAT
        else:
            direction = opp.buffer_direction

        direction_mismatch = False
        if direction == LST_DIR_INSTANT_REDEEM:
            if opp.amm_spot_rate >= opp.protocol_exchange_rate:
                gross_frac = _ZERO
                direction_mismatch = True
            else:
                gross_frac = (opp.protocol_exchange_rate - opp.amm_spot_rate) / opp.amm_spot_rate
        elif direction == LST_DIR_INSTANT_MINT:
            if opp.amm_spot_rate <= opp.protocol_exchange_rate:
                gross_frac = _ZERO
                direction_mismatch = True
            else:
                gross_frac = (opp.amm_spot_rate - opp.protocol_exchange_rate) / opp.protocol_exchange_rate
        else:
            gross_frac = _ZERO

        gross_spread_bps = gross_frac * _BPS
        total_fee_bps = opp.flash_loan_fee_bps + opp.amm_fee_bps + opp.protocol_buffer_fee_bps
        total_fee_frac = total_fee_bps / _BPS
        net_linear_edge_frac = gross_frac - total_fee_frac
        net_linear_edge_bps = net_linear_edge_frac * _BPS

        # Zero-excess-revert buffer cap (wei-floored via ROUND_FLOOR so repeating decimals
        # never overshoot available_buffer_usd by even 1 wei / 1 ULP on-chain):
        # - For instant_redeem, spending Q USD on discounted LST draws Q * (proto_rate / amm_rate)
        #   gross USD out of the buffer, so Q <= floor_wei(usable_buf_usd * amm_rate / proto_rate).
        # - For instant_mint, depositing Q USD consumes Q USD of deposit pool headroom.
        if direction == LST_DIR_INSTANT_REDEEM and not direction_mismatch:
            raw_cap = (usable_buf_usd * opp.amm_spot_rate) / opp.protocol_exchange_rate
            eff_buf_input_cap_usd = max(_ZERO, raw_cap.quantize(_JSON_QUANTUM, rounding=ROUND_FLOOR))
        else:
            eff_buf_input_cap_usd = max(_ZERO, usable_buf_usd.quantize(_JSON_QUANTUM, rounding=ROUND_FLOOR))

        skip_reason: str | None = freshness_skip
        optimal_amm_size_usd = _ZERO
        optimal_trade_usd = _ZERO
        optimal_trade_und = _ZERO
        buffer_consumed_usd = _ZERO
        buffer_capped = False
        gross_profit = _ZERO
        fl_fee = _ZERO
        amm_fee = _ZERO
        proto_fee = _ZERO
        impact_usd = _ZERO
        gas_usd = _ZERO
        total_cost = _ZERO
        raw_net = _ZERO
        net_margin_bps = _ZERO

        if skip_reason is None:
            if opp.buffer_paused:
                skip_reason = "BUFFER_PAUSED"
            elif opp.available_buffer_underlying <= _ZERO:
                skip_reason = "ZERO_AVAILABLE_BUFFER"
            elif direction == LST_DIR_FLAT:
                skip_reason = "NO_RATE_DISLOCATION"
            elif direction_mismatch:
                skip_reason = "DIRECTION_MISMATCH_NO_EDGE"
            elif net_linear_edge_frac <= _ZERO:
                skip_reason = "INSIDE_NO_ARB_FEE_BAND"
            elif opp.max_flash_loan_usd <= _ZERO:
                skip_reason = "ZERO_FLASH_LOAN_CAPACITY"
            else:
                optimal_amm_size_usd = (net_linear_edge_frac * opp.amm_liquidity_usd) / (_TWO * opp.impact_coefficient)
                optimal_trade_usd = min(optimal_amm_size_usd, eff_buf_input_cap_usd, opp.max_flash_loan_usd)
                buffer_capped = optimal_trade_usd == eff_buf_input_cap_usd and eff_buf_input_cap_usd < optimal_amm_size_usd

                if direction == LST_DIR_INSTANT_REDEEM:
                    buffer_consumed_usd = (optimal_trade_usd * opp.protocol_exchange_rate) / opp.amm_spot_rate
                    if buffer_consumed_usd > avail_buf_usd and optimal_trade_usd >= _JSON_QUANTUM:
                        optimal_trade_usd = max(_ZERO, optimal_trade_usd - _JSON_QUANTUM)
                        buffer_consumed_usd = (optimal_trade_usd * opp.protocol_exchange_rate) / opp.amm_spot_rate
                else:
                    buffer_consumed_usd = optimal_trade_usd
                optimal_trade_und = optimal_trade_usd / opp.underlying_price_usd

                gross_profit = _quant_usd(optimal_trade_usd * gross_frac)
                fl_fee = _quant_usd(optimal_trade_usd * (opp.flash_loan_fee_bps / _BPS))
                amm_fee = _quant_usd(optimal_trade_usd * (opp.amm_fee_bps / _BPS))
                proto_fee = _quant_usd(optimal_trade_usd * (opp.protocol_buffer_fee_bps / _BPS))
                impact_usd = _quant_usd(
                    (opp.impact_coefficient / opp.amm_liquidity_usd) * optimal_trade_usd * optimal_trade_usd
                )
                gas_usd = _quant_usd(opp.gas_cost_usd)
                total_cost = fl_fee + amm_fee + proto_fee + impact_usd + gas_usd
                raw_net = gross_profit - total_cost
                net_margin_bps = (raw_net / optimal_trade_usd) * _BPS if optimal_trade_usd > _ZERO else _ZERO

                if raw_net <= _ZERO:
                    skip_reason = "NON_POSITIVE_NET_PROFIT"
                elif raw_net < cfg.min_net_profit_usd:
                    skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
                elif net_margin_bps < cfg.min_net_margin_bps:
                    skip_reason = "BELOW_MIN_NET_MARGIN_HURDLE"

        executable = skip_reason is None
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        final_trade_usd = optimal_trade_usd if executable else _ZERO
        final_trade_und = optimal_trade_und if executable else _ZERO
        final_buf_consumed = buffer_consumed_usd if executable else _ZERO
        buf_util = (final_buf_consumed / avail_buf_usd) if (executable and avail_buf_usd > _ZERO) else _ZERO
        zero_revert_ok = (final_trade_usd <= avail_buf_usd) and (final_buf_consumed <= avail_buf_usd)

        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = exec_net * opp.capture_probability
        daily_ev = exp_net * opp.expected_daily_triggers

        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(opp.chain, _ONE)
        priority_score = (exp_net * chain_mult) if executable else _ZERO

    return LstBufferResult(
        vertical=VERTICAL_LST_BUFFER,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        protocol=opp.protocol,
        lst_symbol=opp.lst_symbol,
        underlying_symbol=opp.underlying_symbol,
        direction=direction,
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        zero_excess_revert_guaranteed=zero_revert_ok,
        buffer_capped=buffer_capped if executable else False,
        flash_loan_source=opp.flash_loan_source,
        protocol_exchange_rate=opp.protocol_exchange_rate,
        amm_spot_rate=opp.amm_spot_rate,
        gross_spread_bps=gross_spread_bps,
        total_fee_bps=total_fee_bps,
        net_linear_edge_bps=net_linear_edge_bps,
        available_buffer_underlying=opp.available_buffer_underlying,
        available_buffer_usd=avail_buf_usd,
        usable_buffer_usd=usable_buf_usd,
        effective_buffer_input_cap_usd=eff_buf_input_cap_usd,
        optimal_amm_size_usd=optimal_amm_size_usd,
        optimal_flash_trade_usd=final_trade_usd,
        optimal_flash_trade_underlying=final_trade_und,
        buffer_consumed_usd=final_buf_consumed,
        buffer_utilization_ratio=buf_util,
        gross_profit_usd=gross_profit,
        flash_loan_fee_usd=fl_fee,
        amm_fee_usd=amm_fee,
        protocol_buffer_fee_usd=proto_fee,
        price_impact_usd=impact_usd,
        gas_cost_usd=gas_usd,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        net_margin_bps=net_margin_bps,
        capture_probability=opp.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=opp.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


# ---------------------------------------------------------------------------
# Vertical 4: Stablecoin PSM / CDP Redemption Loop & Compound V3 Absorption
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RedeemableTrove:
    """Single CDP trove eligible for lowest-interest-rate atomic redemption."""

    trove_id: str
    annual_interest_rate_bps: Decimal
    redeemable_debt_usd: Decimal

    def __post_init__(self) -> None:
        tid = _strict_identifier(self.trove_id, "trove_id")
        rate = _strict_nonneg_decimal(self.annual_interest_rate_bps, "annual_interest_rate_bps")
        debt = _strict_nonneg_decimal(self.redeemable_debt_usd, "redeemable_debt_usd")
        object.__setattr__(self, "trove_id", tid)
        object.__setattr__(self, "annual_interest_rate_bps", rate)
        object.__setattr__(self, "redeemable_debt_usd", debt)


@dataclass(frozen=True)
class TroveRedemptionSlice:
    """Deterministic redemption allocation against a single lowest-rate CDP trove."""

    trove_id: str
    annual_interest_rate_bps: Decimal
    redeemed_debt_usd: Decimal


@dataclass(frozen=True)
class PegAndCompoundConfig:
    """Configuration & risk hurdles for CDP redemption loops and Compound V3 Comet absorption."""

    min_net_profit_usd: Decimal = _D("3.00")
    min_net_margin_bps: Decimal = _D("2.0")
    max_telemetry_age_ms: int = 30_000
    compound_v3_priority_multiplier: Decimal = _D("1.15")
    cdp_redemption_priority_multiplier: Decimal = _D("1.10")

    def __post_init__(self) -> None:
        object.__setattr__(self, "min_net_profit_usd", _strict_pos_decimal(self.min_net_profit_usd, "min_net_profit_usd"))
        object.__setattr__(self, "min_net_margin_bps", _strict_nonneg_decimal(self.min_net_margin_bps, "min_net_margin_bps"))
        object.__setattr__(self, "max_telemetry_age_ms", _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", 0))
        object.__setattr__(
            self,
            "compound_v3_priority_multiplier",
            _strict_pos_decimal(self.compound_v3_priority_multiplier, "compound_v3_priority_multiplier"),
        )
        object.__setattr__(
            self,
            "cdp_redemption_priority_multiplier",
            _strict_pos_decimal(self.cdp_redemption_priority_multiplier, "cdp_redemption_priority_multiplier"),
        )


def _coerce_trove(raw: RedeemableTrove | Mapping[str, Any]) -> RedeemableTrove:
    if isinstance(raw, RedeemableTrove):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        return RedeemableTrove(**raw)
    raise ValueError(f"unsupported trove type: {type(raw).__name__}")


@dataclass(frozen=True)
class CdpRedemptionOpportunity:
    """Atomic CDP redemption loop (feUSD / BOLD / USDB / PSM) against lowest-rate troves."""

    opportunity_id: str
    chain: str
    protocol: str
    stablecoin_symbol: str
    collateral_symbol: str
    stablecoin_price_usd: Decimal
    stable_dex_liquidity_usd: Decimal
    collateral_dex_liquidity_usd: Decimal
    max_flash_loan_usd: Decimal
    gas_cost_usd: Decimal
    peg_price_usd: Decimal = _ONE
    base_rate_bps: Decimal = _D("50")
    redemption_fee_floor_bps: Decimal = _D("50")
    redemption_fee_cap_bps: Decimal = _D("10000")
    lowest_rate_troves: tuple[RedeemableTrove, ...] = ()
    redeemable_trove_debt_usd: Decimal | None = None
    stable_dex_fee_bps: Decimal = _D("1")
    collateral_dex_fee_bps: Decimal = _D("5")
    flash_loan_source: str = "morpho_zero_bp"
    flash_loan_fee_bps: Decimal = _ZERO
    impact_coefficient: Decimal = _ONE
    redemptions_paused: bool = False
    capture_probability: Decimal = _D("0.75")
    expected_daily_triggers: Decimal = _D("2")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        oid = _strict_identifier(self.opportunity_id, "opportunity_id")
        chain = _strict_identifier(self.chain, "chain").lower()
        proto = _strict_identifier(self.protocol, "protocol").lower()
        stbl = _strict_identifier(self.stablecoin_symbol, "stablecoin_symbol")
        coll = _strict_identifier(self.collateral_symbol, "collateral_symbol")
        fl_src = _strict_identifier(self.flash_loan_source, "flash_loan_source").lower()

        stbl_px = _strict_pos_decimal(self.stablecoin_price_usd, "stablecoin_price_usd")
        peg_px = _strict_pos_decimal(self.peg_price_usd, "peg_price_usd")
        stbl_liq = _strict_pos_decimal(self.stable_dex_liquidity_usd, "stable_dex_liquidity_usd")
        coll_liq = _strict_pos_decimal(self.collateral_dex_liquidity_usd, "collateral_dex_liquidity_usd")
        max_fl = _strict_nonneg_decimal(self.max_flash_loan_usd, "max_flash_loan_usd")
        gas = _strict_nonneg_decimal(self.gas_cost_usd, "gas_cost_usd")

        base_bps = _strict_bps(self.base_rate_bps, "base_rate_bps", strict_lt_100pct=True)
        floor_bps = _strict_bps(self.redemption_fee_floor_bps, "redemption_fee_floor_bps", strict_lt_100pct=True)
        cap_bps = _strict_bps(self.redemption_fee_cap_bps, "redemption_fee_cap_bps", strict_lt_100pct=False)
        if cap_bps < floor_bps:
            raise ValueError("redemption_fee_cap_bps must be >= redemption_fee_floor_bps")

        if isinstance(self.lowest_rate_troves, (str, bytes)):
            raise ValueError("lowest_rate_troves must be a sequence of RedeemableTrove")
        troves = tuple(_coerce_trove(t) for t in self.lowest_rate_troves)
        red_debt = (
            None
            if self.redeemable_trove_debt_usd is None
            else _strict_nonneg_decimal(self.redeemable_trove_debt_usd, "redeemable_trove_debt_usd")
        )
        if not troves and red_debt is None:
            raise ValueError("provide either lowest_rate_troves or redeemable_trove_debt_usd")

        stbl_fee = _strict_bps(self.stable_dex_fee_bps, "stable_dex_fee_bps", strict_lt_100pct=True)
        coll_fee = _strict_bps(self.collateral_dex_fee_bps, "collateral_dex_fee_bps", strict_lt_100pct=True)
        fl_fee = _strict_bps(self.flash_loan_fee_bps, "flash_loan_fee_bps", strict_lt_100pct=True)
        k_imp = _strict_pos_decimal(self.impact_coefficient, "impact_coefficient")
        paused = _strict_bool(self.redemptions_paused, "redemptions_paused")
        cap_p = _strict_share(self.capture_probability, "capture_probability")
        triggers = _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "protocol", proto)
        object.__setattr__(self, "stablecoin_symbol", stbl)
        object.__setattr__(self, "collateral_symbol", coll)
        object.__setattr__(self, "stablecoin_price_usd", stbl_px)
        object.__setattr__(self, "peg_price_usd", peg_px)
        object.__setattr__(self, "stable_dex_liquidity_usd", stbl_liq)
        object.__setattr__(self, "collateral_dex_liquidity_usd", coll_liq)
        object.__setattr__(self, "max_flash_loan_usd", max_fl)
        object.__setattr__(self, "gas_cost_usd", gas)
        object.__setattr__(self, "base_rate_bps", base_bps)
        object.__setattr__(self, "redemption_fee_floor_bps", floor_bps)
        object.__setattr__(self, "redemption_fee_cap_bps", cap_bps)
        object.__setattr__(self, "lowest_rate_troves", troves)
        object.__setattr__(self, "redeemable_trove_debt_usd", red_debt)
        object.__setattr__(self, "stable_dex_fee_bps", stbl_fee)
        object.__setattr__(self, "collateral_dex_fee_bps", coll_fee)
        object.__setattr__(self, "flash_loan_source", fl_src)
        object.__setattr__(self, "flash_loan_fee_bps", fl_fee)
        object.__setattr__(self, "impact_coefficient", k_imp)
        object.__setattr__(self, "redemptions_paused", paused)
        object.__setattr__(self, "capture_probability", cap_p)
        object.__setattr__(self, "expected_daily_triggers", triggers)
        object.__setattr__(self, "timestamp_ms", ts)


@dataclass(frozen=True)
class CompoundV3AbsorptionOpportunity:
    """Compound V3 (``Comet``) permissionless ``absorb() + buyCollateral()`` zero-capital arb."""

    opportunity_id: str
    chain: str
    comet_market: str
    base_symbol: str
    collateral_symbol: str
    oracle_price_usd: Decimal
    store_front_price_factor: Decimal
    liquidation_factor: Decimal
    existing_collateral_reserves_usd: Decimal
    absorbable_collateral_usd: Decimal
    base_reserves_usd: Decimal
    target_reserves_usd: Decimal
    dex_liquidity_usd: Decimal
    max_flash_loan_usd: Decimal
    buy_and_unwind_gas_cost_usd: Decimal
    absorb_gas_cost_usd: Decimal = _ZERO
    dex_spot_price_usd: Decimal | None = None
    needs_absorb: bool = True
    borrower_underwater: bool = True
    flash_loan_source: str = "morpho_zero_bp"
    flash_loan_fee_bps: Decimal = _ZERO
    dex_fee_bps: Decimal = _D("5")
    impact_coefficient: Decimal = _ONE
    capture_probability: Decimal = _D("0.70")
    expected_daily_triggers: Decimal = _D("2")
    timestamp_ms: int = SAMPLE_NOW_MS

    def __post_init__(self) -> None:
        oid = _strict_identifier(self.opportunity_id, "opportunity_id")
        chain = _strict_identifier(self.chain, "chain").lower()
        if chain not in COMPOUND_V3_SUPPORTED_CHAINS:
            raise ValueError(f"chain {chain!r} not in Compound V3 supported chains {sorted(COMPOUND_V3_SUPPORTED_CHAINS)}")
        mkt = _strict_identifier(self.comet_market, "comet_market")
        bsym = _strict_identifier(self.base_symbol, "base_symbol")
        csym = _strict_identifier(self.collateral_symbol, "collateral_symbol")
        fl_src = _strict_identifier(self.flash_loan_source, "flash_loan_source").lower()

        o_px = _strict_pos_decimal(self.oracle_price_usd, "oracle_price_usd")
        d_px = o_px if self.dex_spot_price_usd is None else _strict_pos_decimal(self.dex_spot_price_usd, "dex_spot_price_usd")
        sfpf = _strict_share(self.store_front_price_factor, "store_front_price_factor", strict_pos=True)
        liq_f = _strict_share(self.liquidation_factor, "liquidation_factor", strict_pos=True, strict_lt_one=True)
        ex_res = _strict_nonneg_decimal(self.existing_collateral_reserves_usd, "existing_collateral_reserves_usd")
        abs_coll = _strict_nonneg_decimal(self.absorbable_collateral_usd, "absorbable_collateral_usd")
        base_res = _strict_decimal(self.base_reserves_usd, "base_reserves_usd")  # Comet baseReserves can be negative!
        tgt_res = _strict_pos_decimal(self.target_reserves_usd, "target_reserves_usd")
        dex_liq = _strict_pos_decimal(self.dex_liquidity_usd, "dex_liquidity_usd")
        max_fl = _strict_nonneg_decimal(self.max_flash_loan_usd, "max_flash_loan_usd")
        buy_gas = _strict_nonneg_decimal(self.buy_and_unwind_gas_cost_usd, "buy_and_unwind_gas_cost_usd")
        abs_gas = _strict_nonneg_decimal(self.absorb_gas_cost_usd, "absorb_gas_cost_usd")
        needs_abs = _strict_bool(self.needs_absorb, "needs_absorb")
        underwater = _strict_bool(self.borrower_underwater, "borrower_underwater")
        fl_bps = _strict_bps(self.flash_loan_fee_bps, "flash_loan_fee_bps", strict_lt_100pct=True)
        dex_bps = _strict_bps(self.dex_fee_bps, "dex_fee_bps", strict_lt_100pct=True)
        k_imp = _strict_pos_decimal(self.impact_coefficient, "impact_coefficient")
        cap_p = _strict_share(self.capture_probability, "capture_probability")
        triggers = _strict_nonneg_decimal(self.expected_daily_triggers, "expected_daily_triggers")
        ts = _strict_int(self.timestamp_ms, "timestamp_ms", 0, _MAX_EPOCH_MS)

        object.__setattr__(self, "opportunity_id", oid)
        object.__setattr__(self, "chain", chain)
        object.__setattr__(self, "comet_market", mkt)
        object.__setattr__(self, "base_symbol", bsym)
        object.__setattr__(self, "collateral_symbol", csym)
        object.__setattr__(self, "oracle_price_usd", o_px)
        object.__setattr__(self, "dex_spot_price_usd", d_px)
        object.__setattr__(self, "store_front_price_factor", sfpf)
        object.__setattr__(self, "liquidation_factor", liq_f)
        object.__setattr__(self, "existing_collateral_reserves_usd", ex_res)
        object.__setattr__(self, "absorbable_collateral_usd", abs_coll)
        object.__setattr__(self, "base_reserves_usd", base_res)
        object.__setattr__(self, "target_reserves_usd", tgt_res)
        object.__setattr__(self, "dex_liquidity_usd", dex_liq)
        object.__setattr__(self, "max_flash_loan_usd", max_fl)
        object.__setattr__(self, "buy_and_unwind_gas_cost_usd", buy_gas)
        object.__setattr__(self, "absorb_gas_cost_usd", abs_gas)
        object.__setattr__(self, "needs_absorb", needs_abs)
        object.__setattr__(self, "borrower_underwater", underwater)
        object.__setattr__(self, "flash_loan_source", fl_src)
        object.__setattr__(self, "flash_loan_fee_bps", fl_bps)
        object.__setattr__(self, "dex_fee_bps", dex_bps)
        object.__setattr__(self, "impact_coefficient", k_imp)
        object.__setattr__(self, "capture_probability", cap_p)
        object.__setattr__(self, "expected_daily_triggers", triggers)
        object.__setattr__(self, "timestamp_ms", ts)


@dataclass(frozen=True)
class PegAndCompoundResult:
    """Unified exact Decimal evaluation output for CDP redemption loops and Compound V3 absorption."""

    vertical: str
    sub_strategy: str
    opportunity_id: str
    chain: str
    protocol: str
    base_or_stable_symbol: str
    collateral_symbol: str
    action: str
    executable: bool
    skip_reason: str | None
    zero_collateral_required: bool
    flash_loan_source: str
    effective_discount_or_peg_bps: Decimal
    breakeven_price_usd: Decimal | None
    applied_redemption_fee_bps: Decimal
    effective_storefront_discount_bps: Decimal
    net_linear_edge_bps: Decimal
    unconstrained_optimal_size_usd: Decimal
    optimal_flash_loan_usd: Decimal
    redeemed_or_bought_collateral_usd: Decimal
    troves_targeted: tuple[TroveRedemptionSlice, ...]
    gross_profit_usd: Decimal
    flash_loan_fee_usd: Decimal
    protocol_or_redemption_fee_usd: Decimal
    dex_fee_usd: Decimal
    price_impact_usd: Decimal
    gas_cost_usd: Decimal
    total_cost_usd: Decimal
    raw_net_profit_usd: Decimal
    executable_gross_usd: Decimal
    executable_cost_usd: Decimal
    executable_net_profit_usd: Decimal
    net_margin_bps: Decimal
    capture_probability: Decimal
    expected_net_profit_usd: Decimal
    expected_daily_triggers: Decimal
    daily_expected_net_usd: Decimal
    priority_score: Decimal
    telemetry_age_ms: int | None


def _coerce_cdp(raw: CdpRedemptionOpportunity | Mapping[str, Any]) -> CdpRedemptionOpportunity:
    if isinstance(raw, CdpRedemptionOpportunity):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        filtered = {k: v for k, v in raw.items() if k not in {"sub_strategy", "mode"}}
        return CdpRedemptionOpportunity(**filtered)
    raise ValueError(f"unsupported CDP redemption opportunity type: {type(raw).__name__}")


def _coerce_compound_v3(raw: CompoundV3AbsorptionOpportunity | Mapping[str, Any]) -> CompoundV3AbsorptionOpportunity:
    if isinstance(raw, CompoundV3AbsorptionOpportunity):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        filtered = {k: v for k, v in raw.items() if k not in {"sub_strategy", "mode"}}
        return CompoundV3AbsorptionOpportunity(**filtered)
    raise ValueError(f"unsupported Compound V3 absorption opportunity type: {type(raw).__name__}")


def evaluate_cdp_redemption_loop(
    opportunity: CdpRedemptionOpportunity | Mapping[str, Any],
    *,
    config: PegAndCompoundConfig | None = None,
    now_ms: int | None = None,
) -> PegAndCompoundResult:
    """Evaluate atomic CDP redemption loop (feUSD / BOLD / USDB / PSM) targeting lowest-rate troves."""
    opp = _coerce_cdp(opportunity)
    cfg = config if config is not None else PegAndCompoundConfig()
    if not isinstance(cfg, PegAndCompoundConfig):
        raise ValueError("config must be a PegAndCompoundConfig instance")

    age_ms, freshness_skip = _check_telemetry_freshness(opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms)

    with localcontext(_CTX):
        eff_red_bps = min(opp.redemption_fee_cap_bps, max(opp.redemption_fee_floor_bps, opp.base_rate_bps))
        f_red = eff_red_bps / _BPS
        f_stbl = opp.stable_dex_fee_bps / _BPS
        f_coll = opp.collateral_dex_fee_bps / _BPS
        f_fl = opp.flash_loan_fee_bps / _BPS

        p_s = opp.stablecoin_price_usd / opp.peg_price_usd
        peg_discount_bps = ((_ONE - p_s) * _BPS) if p_s < _ONE else _ZERO
        breakeven_px = opp.peg_price_usd * ((_ONE - f_stbl) * (_ONE - f_red) * (_ONE - f_coll)) / (_ONE + f_fl)

        linear_return_mult = ((_ONE - f_stbl) * (_ONE - f_red) * (_ONE - f_coll)) / p_s
        net_linear_edge_frac = linear_return_mult - _ONE - f_fl
        net_linear_edge_bps = net_linear_edge_frac * _BPS

        ordered_troves = tuple(
            sorted(opp.lowest_rate_troves, key=lambda t: (t.annual_interest_rate_bps, t.trove_id))
        )
        total_redeemable_debt = (
            sum((t.redeemable_debt_usd for t in ordered_troves), _ZERO)
            if ordered_troves
            else (opp.redeemable_trove_debt_usd or _ZERO)
        )

        skip_reason: str | None = freshness_skip
        unconstrained_q = _ZERO
        optimal_q = _ZERO
        redeemed_coll_usd = _ZERO
        targeted_slices: list[TroveRedemptionSlice] = []
        gross_profit = _ZERO
        fl_fee = _ZERO
        red_fee_usd = _ZERO
        dex_fee_usd = _ZERO
        impact_usd = _ZERO
        gas_usd = _ZERO
        total_cost = _ZERO
        raw_net = _ZERO
        net_margin_bps = _ZERO

        if skip_reason is None:
            if opp.redemptions_paused:
                skip_reason = "REDEMPTIONS_PAUSED"
            elif opp.stablecoin_price_usd >= opp.peg_price_usd:
                skip_reason = "STABLECOIN_NOT_BELOW_PEG"
            elif net_linear_edge_frac <= _ZERO:
                skip_reason = "PRICE_ABOVE_REDEMPTION_BREAKEVEN"
            elif total_redeemable_debt <= _ZERO:
                skip_reason = "ZERO_REDEEMABLE_DEBT"
            elif opp.max_flash_loan_usd <= _ZERO:
                skip_reason = "ZERO_FLASH_LOAN_CAPACITY"
            else:
                k_eff = opp.impact_coefficient * (
                    (_ONE / opp.stable_dex_liquidity_usd) + (_ONE / opp.collateral_dex_liquidity_usd)
                )
                unconstrained_q = net_linear_edge_frac / (_TWO * k_eff)
                # Cap input USDC so acquired face value F1 = (Q / p_s) * (1 - f_stbl) <= total_redeemable_debt
                max_q_by_troves = (total_redeemable_debt * p_s) / (_ONE - f_stbl)
                optimal_q = min(unconstrained_q, max_q_by_troves, opp.max_flash_loan_usd)

                # Exact telescoping fee decomposition:
                # F_gross = Q / p_s
                # gross_profit = F_gross - Q
                # fee_stbl = F_gross * f_stbl       -> F1 = F_gross - fee_stbl
                # fee_red  = F1 * f_red             -> F2 = F1 - fee_red
                # fee_coll = F2 * f_coll            -> F3 = F2 - fee_coll
                # fee_fl   = Q * f_fl
                # net = F3 - Q - fee_fl - impact - gas == gross_profit - total_cost (EXACT!)
                f_gross = optimal_q / p_s
                fee_stbl_raw = f_gross * f_stbl
                f1_redeem_face = f_gross - fee_stbl_raw
                fee_red_raw = f1_redeem_face * f_red
                f2_coll = f1_redeem_face - fee_red_raw
                fee_coll_raw = f2_coll * f_coll

                gross_profit = _quant_usd(f_gross - optimal_q)
                fl_fee = _quant_usd(optimal_q * f_fl)
                red_fee_usd = _quant_usd(fee_red_raw)
                dex_fee_usd = _quant_usd(fee_stbl_raw) + _quant_usd(fee_coll_raw)
                impact_usd = _quant_usd(k_eff * optimal_q * optimal_q)
                gas_usd = _quant_usd(opp.gas_cost_usd)
                total_cost = fl_fee + red_fee_usd + dex_fee_usd + impact_usd + gas_usd
                raw_net = gross_profit - total_cost
                redeemed_coll_usd = _quant_usd(f2_coll)
                net_margin_bps = (raw_net / optimal_q) * _BPS if optimal_q > _ZERO else _ZERO

                if raw_net <= _ZERO:
                    skip_reason = "NON_POSITIVE_NET_PROFIT"
                elif raw_net < cfg.min_net_profit_usd:
                    skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
                elif net_margin_bps < cfg.min_net_margin_bps:
                    skip_reason = "BELOW_MIN_NET_MARGIN_HURDLE"
                else:
                    rem_face = f1_redeem_face
                    for trove in ordered_troves:
                        if rem_face <= _ZERO:
                            break
                        if trove.redeemable_debt_usd <= _ZERO:
                            continue
                        take = min(rem_face, trove.redeemable_debt_usd)
                        targeted_slices.append(
                            TroveRedemptionSlice(
                                trove_id=trove.trove_id,
                                annual_interest_rate_bps=trove.annual_interest_rate_bps,
                                redeemed_debt_usd=_quant_usd(take),
                            )
                        )
                        rem_face -= take

        executable = skip_reason is None
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = exec_net * opp.capture_probability
        daily_ev = exp_net * opp.expected_daily_triggers

        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(opp.chain, _ONE)
        priority_score = (exp_net * chain_mult * cfg.cdp_redemption_priority_multiplier) if executable else _ZERO

    return PegAndCompoundResult(
        vertical=VERTICAL_PEG_AND_COMPOUND,
        sub_strategy=SUBSTRATEGY_CDP_REDEMPTION,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        protocol=opp.protocol,
        base_or_stable_symbol=opp.stablecoin_symbol,
        collateral_symbol=opp.collateral_symbol,
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        flash_loan_source=opp.flash_loan_source,
        effective_discount_or_peg_bps=peg_discount_bps,
        breakeven_price_usd=breakeven_px,
        applied_redemption_fee_bps=eff_red_bps,
        effective_storefront_discount_bps=_ZERO,
        net_linear_edge_bps=net_linear_edge_bps,
        unconstrained_optimal_size_usd=unconstrained_q,
        optimal_flash_loan_usd=optimal_q if executable else _ZERO,
        redeemed_or_bought_collateral_usd=redeemed_coll_usd if executable else _ZERO,
        troves_targeted=tuple(targeted_slices) if executable else (),
        gross_profit_usd=gross_profit,
        flash_loan_fee_usd=fl_fee,
        protocol_or_redemption_fee_usd=red_fee_usd,
        dex_fee_usd=dex_fee_usd,
        price_impact_usd=impact_usd,
        gas_cost_usd=gas_usd,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        net_margin_bps=net_margin_bps,
        capture_probability=opp.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=opp.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


def evaluate_compound_v3_absorption(
    opportunity: CompoundV3AbsorptionOpportunity | Mapping[str, Any],
    *,
    config: PegAndCompoundConfig | None = None,
    now_ms: int | None = None,
) -> PegAndCompoundResult:
    """Evaluate Compound V3 (``Comet``) permissionless ``absorb() + buyCollateral()`` zero-capital arb."""
    opp = _coerce_compound_v3(opportunity)
    cfg = config if config is not None else PegAndCompoundConfig()
    if not isinstance(cfg, PegAndCompoundConfig):
        raise ValueError("config must be a PegAndCompoundConfig instance")

    age_ms, freshness_skip = _check_telemetry_freshness(opp.timestamp_ms, now_ms, cfg.max_telemetry_age_ms)

    with localcontext(_CTX):
        assert opp.dex_spot_price_usd is not None
        # Exact Compound V3 Comet storefront discount: storeFrontPriceFactor * (1 - liquidationFactor)
        d_eff = opp.store_front_price_factor * (_ONE - opp.liquidation_factor)
        d_eff_bps = d_eff * _BPS
        storefront_price_usd = opp.oracle_price_usd * (_ONE - d_eff)

        # Buying collateral at storefront_price_usd and unwinding at dex_spot_price_usd
        unwind_mult = opp.dex_spot_price_usd / storefront_price_usd
        gross_frac = unwind_mult - _ONE
        f_dex = opp.dex_fee_bps / _BPS
        f_fl = opp.flash_loan_fee_bps / _BPS

        net_linear_edge_frac = gross_frac - (unwind_mult * f_dex) - f_fl
        net_linear_edge_bps = net_linear_edge_frac * _BPS

        will_absorb = opp.needs_absorb and opp.borrower_underwater and opp.absorbable_collateral_usd > _ZERO
        avail_coll_usd = opp.existing_collateral_reserves_usd + (
            opp.absorbable_collateral_usd if will_absorb else _ZERO
        )
        max_buyable_base_usd = avail_coll_usd * (_ONE - d_eff)
        reserves_below_target = opp.base_reserves_usd < opp.target_reserves_usd
        combined_gas_usd = opp.buy_and_unwind_gas_cost_usd + (opp.absorb_gas_cost_usd if will_absorb else _ZERO)

        skip_reason: str | None = freshness_skip
        unconstrained_q = _ZERO
        optimal_q = _ZERO
        bought_coll_usd = _ZERO
        gross_profit = _ZERO
        fl_fee = _ZERO
        dex_fee = _ZERO
        impact_usd = _ZERO
        gas_usd = _ZERO
        total_cost = _ZERO
        raw_net = _ZERO
        net_margin_bps = _ZERO

        if skip_reason is None:
            if not reserves_below_target:
                skip_reason = "COMET_RESERVES_AT_OR_ABOVE_TARGET"
            elif avail_coll_usd <= _ZERO:
                skip_reason = "NO_ABSORBABLE_OR_RESERVE_COLLATERAL"
            elif gross_frac <= _ZERO:
                skip_reason = "STOREFRONT_DISCOUNT_BELOW_ORACLE_LAG"
            elif net_linear_edge_frac <= _ZERO:
                skip_reason = "INSIDE_NO_ARB_FEE_BAND"
            elif opp.max_flash_loan_usd <= _ZERO:
                skip_reason = "ZERO_FLASH_LOAN_CAPACITY"
            else:
                # Concave DEX impact on unwound value (Q * unwind_mult):
                # Pi(Q) = e*Q - (k_imp * unwind_mult^2 / D_dex) * Q^2 - G_gas
                quad_coeff = (opp.impact_coefficient * unwind_mult * unwind_mult) / opp.dex_liquidity_usd
                unconstrained_q = net_linear_edge_frac / (_TWO * quad_coeff)
                optimal_q = min(unconstrained_q, max_buyable_base_usd, opp.max_flash_loan_usd)
                unwound_val_usd = optimal_q * unwind_mult
                bought_coll_usd = _quant_usd(optimal_q / (_ONE - d_eff))

                gross_profit = _quant_usd(optimal_q * gross_frac)
                fl_fee = _quant_usd(optimal_q * f_fl)
                dex_fee = _quant_usd(unwound_val_usd * f_dex)
                impact_usd = _quant_usd(quad_coeff * optimal_q * optimal_q)
                gas_usd = _quant_usd(combined_gas_usd)
                total_cost = fl_fee + dex_fee + impact_usd + gas_usd
                raw_net = gross_profit - total_cost
                net_margin_bps = (raw_net / optimal_q) * _BPS if optimal_q > _ZERO else _ZERO

                if raw_net <= _ZERO:
                    skip_reason = "NON_POSITIVE_NET_PROFIT"
                elif raw_net < cfg.min_net_profit_usd:
                    skip_reason = "BELOW_MIN_NET_PROFIT_HURDLE"
                elif net_margin_bps < cfg.min_net_margin_bps:
                    skip_reason = "BELOW_MIN_NET_MARGIN_HURDLE"

        executable = skip_reason is None
        action = ACTION_EXECUTE if executable else ACTION_SKIP
        exec_gross = gross_profit if executable else _ZERO
        exec_cost = total_cost if executable else _ZERO
        exec_net = raw_net if executable else _ZERO
        exp_net = exec_net * opp.capture_probability
        daily_ev = exp_net * opp.expected_daily_triggers

        chain_mult = CHAIN_PRIORITY_MULTIPLIERS.get(opp.chain, _ONE)
        priority_score = (exp_net * chain_mult * cfg.compound_v3_priority_multiplier) if executable else _ZERO

    return PegAndCompoundResult(
        vertical=VERTICAL_PEG_AND_COMPOUND,
        sub_strategy=SUBSTRATEGY_COMPOUND_V3,
        opportunity_id=opp.opportunity_id,
        chain=opp.chain,
        protocol=opp.comet_market,
        base_or_stable_symbol=opp.base_symbol,
        collateral_symbol=opp.collateral_symbol,
        action=action,
        executable=executable,
        skip_reason=skip_reason,
        zero_collateral_required=True,
        flash_loan_source=opp.flash_loan_source,
        effective_discount_or_peg_bps=gross_frac * _BPS if gross_frac > _ZERO else _ZERO,
        breakeven_price_usd=storefront_price_usd,
        applied_redemption_fee_bps=_ZERO,
        effective_storefront_discount_bps=d_eff_bps,
        net_linear_edge_bps=net_linear_edge_bps,
        unconstrained_optimal_size_usd=unconstrained_q,
        optimal_flash_loan_usd=optimal_q if executable else _ZERO,
        redeemed_or_bought_collateral_usd=bought_coll_usd if executable else _ZERO,
        troves_targeted=(),
        gross_profit_usd=gross_profit,
        flash_loan_fee_usd=fl_fee,
        protocol_or_redemption_fee_usd=_ZERO,
        dex_fee_usd=dex_fee,
        price_impact_usd=impact_usd,
        gas_cost_usd=gas_usd,
        total_cost_usd=total_cost,
        raw_net_profit_usd=raw_net,
        executable_gross_usd=exec_gross,
        executable_cost_usd=exec_cost,
        executable_net_profit_usd=exec_net,
        net_margin_bps=net_margin_bps,
        capture_probability=opp.capture_probability,
        expected_net_profit_usd=exp_net,
        expected_daily_triggers=opp.expected_daily_triggers,
        daily_expected_net_usd=daily_ev,
        priority_score=priority_score,
        telemetry_age_ms=age_ms,
    )


def evaluate_peg_and_compound_absorption(
    opportunity: CdpRedemptionOpportunity | CompoundV3AbsorptionOpportunity | Mapping[str, Any],
    *,
    config: PegAndCompoundConfig | None = None,
    now_ms: int | None = None,
) -> PegAndCompoundResult:
    """Unified dispatcher for CDP redemption loops and Compound V3 ``absorb()+buyCollateral()`` arb."""
    if isinstance(opportunity, CdpRedemptionOpportunity):
        return evaluate_cdp_redemption_loop(opportunity, config=config, now_ms=now_ms)
    if isinstance(opportunity, CompoundV3AbsorptionOpportunity):
        return evaluate_compound_v3_absorption(opportunity, config=config, now_ms=now_ms)
    if isinstance(opportunity, Mapping):
        _check_forbidden_keys(opportunity)
        sub = str(opportunity.get("sub_strategy") or opportunity.get("mode") or "").strip().lower()
        if sub == SUBSTRATEGY_CDP_REDEMPTION or (
            not sub and ("stablecoin_price_usd" in opportunity or "stablecoin_symbol" in opportunity)
        ):
            return evaluate_cdp_redemption_loop(opportunity, config=config, now_ms=now_ms)
        if sub == SUBSTRATEGY_COMPOUND_V3 or (
            not sub and ("store_front_price_factor" in opportunity or "comet_market" in opportunity)
        ):
            return evaluate_compound_v3_absorption(opportunity, config=config, now_ms=now_ms)
        raise ValueError("mapping must specify CDP redemption or Compound V3 absorption fields")
    raise ValueError(f"unsupported peg/compound opportunity type: {type(opportunity).__name__}")


# ---------------------------------------------------------------------------
# Unified Aggregator, Tamper Verification, Causality Proof & CLI
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StateTransitionSuiteConfig:
    """Bundled configuration across all 4 deterministic state-transition extractors."""

    erc4626_rebase: Erc4626RebaseConfig = Erc4626RebaseConfig()
    pt_oracle_lag: PtOracleLagConfig = PtOracleLagConfig()
    lst_buffer: LstBufferConfig = LstBufferConfig()
    peg_and_compound: PegAndCompoundConfig = PegAndCompoundConfig()

    def __post_init__(self) -> None:
        if not isinstance(self.erc4626_rebase, Erc4626RebaseConfig):
            raise ValueError("erc4626_rebase must be an Erc4626RebaseConfig instance")
        if not isinstance(self.pt_oracle_lag, PtOracleLagConfig):
            raise ValueError("pt_oracle_lag must be a PtOracleLagConfig instance")
        if not isinstance(self.lst_buffer, LstBufferConfig):
            raise ValueError("lst_buffer must be an LstBufferConfig instance")
        if not isinstance(self.peg_and_compound, PegAndCompoundConfig):
            raise ValueError("peg_and_compound must be a PegAndCompoundConfig instance")


@dataclass(frozen=True)
class StateTransitionSnapshot:
    """Point-in-time market snapshot across all 4 zero-capital state-transition verticals."""

    erc4626_opportunities: tuple[Erc4626RebaseOpportunity, ...] = ()
    pt_oracle_lag_positions: tuple[PtOracleLagPosition, ...] = ()
    lst_buffer_opportunities: tuple[LstBufferOpportunity, ...] = ()
    cdp_redemption_opportunities: tuple[CdpRedemptionOpportunity, ...] = ()
    compound_v3_opportunities: tuple[CompoundV3AbsorptionOpportunity, ...] = ()

    def __post_init__(self) -> None:
        erc = tuple(_coerce_erc4626(x) for x in self.erc4626_opportunities)
        pts = tuple(_coerce_pt_position(x) for x in self.pt_oracle_lag_positions)
        lsts = tuple(_coerce_lst_buffer(x) for x in self.lst_buffer_opportunities)
        cdps = tuple(_coerce_cdp(x) for x in self.cdp_redemption_opportunities)
        comets = tuple(_coerce_compound_v3(x) for x in self.compound_v3_opportunities)
        object.__setattr__(self, "erc4626_opportunities", erc)
        object.__setattr__(self, "pt_oracle_lag_positions", pts)
        object.__setattr__(self, "lst_buffer_opportunities", lsts)
        object.__setattr__(self, "cdp_redemption_opportunities", cdps)
        object.__setattr__(self, "compound_v3_opportunities", comets)


def _coerce_snapshot(raw: StateTransitionSnapshot | Mapping[str, Any]) -> StateTransitionSnapshot:
    if isinstance(raw, StateTransitionSnapshot):
        return raw
    if isinstance(raw, Mapping):
        _check_forbidden_keys(raw)
        allowed = {
            "erc4626_opportunities",
            "pt_oracle_lag_positions",
            "lst_buffer_opportunities",
            "cdp_redemption_opportunities",
            "compound_v3_opportunities",
        }
        unknown = set(raw.keys()) - allowed
        if unknown:
            raise ValueError(f"unknown snapshot keys: {sorted(unknown)}")
        return StateTransitionSnapshot(
            erc4626_opportunities=tuple(raw.get("erc4626_opportunities", ())),
            pt_oracle_lag_positions=tuple(raw.get("pt_oracle_lag_positions", ())),
            lst_buffer_opportunities=tuple(raw.get("lst_buffer_opportunities", ())),
            cdp_redemption_opportunities=tuple(raw.get("cdp_redemption_opportunities", ())),
            compound_v3_opportunities=tuple(raw.get("compound_v3_opportunities", ())),
        )
    raise ValueError(f"unsupported snapshot type: {type(raw).__name__}")


def _vertical_summary(
    vertical_id: str,
    results: Sequence[Erc4626RebaseResult | PtOracleLagResult | LstBufferResult | PegAndCompoundResult],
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


def evaluate_state_transition_suite(
    snapshot: StateTransitionSnapshot | Mapping[str, Any],
    now_ms: int = SAMPLE_NOW_MS,
    *,
    config: StateTransitionSuiteConfig | None = None,
    historical_events: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate all 4 zero-capital state-transition extractors with exact PnL conservation & SHA-256 seal."""
    snap = _coerce_snapshot(snapshot)
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    cfg = config if config is not None else StateTransitionSuiteConfig()
    if not isinstance(cfg, StateTransitionSuiteConfig):
        raise ValueError("config must be a StateTransitionSuiteConfig instance")

    erc_res = tuple(
        evaluate_erc4626_rebase_arb(o, config=cfg.erc4626_rebase, now_ms=now)
        for o in snap.erc4626_opportunities
    )
    pt_queue = evaluate_pt_oracle_lag_queue(
        snap.pt_oracle_lag_positions,
        config=cfg.pt_oracle_lag,
        now_ms=now,
    )
    lst_res = tuple(
        evaluate_lst_buffer_arb(o, config=cfg.lst_buffer, now_ms=now)
        for o in snap.lst_buffer_opportunities
    )
    peg_res = tuple(
        [
            *(evaluate_peg_and_compound_absorption(o, config=cfg.peg_and_compound, now_ms=now) for o in snap.cdp_redemption_opportunities),
            *(evaluate_peg_and_compound_absorption(o, config=cfg.peg_and_compound, now_ms=now) for o in snap.compound_v3_opportunities),
        ]
    )

    by_vertical: dict[str, tuple[Any, ...]] = {
        VERTICAL_ERC4626_REBASE: erc_res,
        VERTICAL_PT_ORACLE_LAG: pt_queue.positions,
        VERTICAL_LST_BUFFER: lst_res,
        VERTICAL_PEG_AND_COMPOUND: peg_res,
    }

    with localcontext(_CTX):
        all_results: list[Any] = [*erc_res, *pt_queue.positions, *lst_res, *peg_res]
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
            "zero_excess_revert_verified": all(r.zero_excess_revert_guaranteed for r in lst_res),
            "total_executable_gross_usd": total_exec_gross,
            "total_executable_cost_usd": total_exec_cost,
            "total_executable_net_usd": total_exec_net,
            "pnl_conservation_error_usd": pnl_conservation_err,
            "pnl_conserved": pnl_conserved,
            "total_expected_net_usd": total_exp_net,
            "total_daily_expected_net_usd": total_daily_ev,
            "projected_30d_net_usd": projected_30d,
            "diversification_hhi": hhi,
            "causality_passed": causality["passed"] if causality is not None else None,
        },
        "vertical_breakdown": vertical_breakdown,
        "ranked_opportunities": ranked_queue,
        "results": {
            VERTICAL_ERC4626_REBASE: erc_res,
            VERTICAL_PT_ORACLE_LAG: pt_queue,
            VERTICAL_LST_BUFFER: lst_res,
            VERTICAL_PEG_AND_COMPOUND: peg_res,
        },
        "causality_proof": causality,
    })
    report_sha256 = _sha256_canonical(body)
    return {**body, "report_sha256": report_sha256}


def verify_state_transition_report(report: Mapping[str, Any]) -> bool:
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
        gross = _strict_decimal(summary.get("total_executable_gross_usd"), "total_executable_gross_usd")
        cost = _strict_decimal(summary.get("total_executable_cost_usd"), "total_executable_cost_usd")
        net = _strict_decimal(summary.get("total_executable_net_usd"), "total_executable_net_usd")
        with localcontext(_CTX):
            if (gross - cost) != net:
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


def sample_state_transition_snapshot(now_ms: int = SAMPLE_NOW_MS) -> StateTransitionSnapshot:
    """Deterministic offline sample covering all 4 zero-capital state-transition extractors."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)

    erc_opps = (
        # 1. Lido wstETH daily 12:00 UTC oracle rebase step (+14 bps jump vs lagging UniV4 pool)
        Erc4626RebaseOpportunity(
            opportunity_id="erc4626-eth-wsteth-daily-rebase",
            chain="ethereum",
            vault_protocol="lido_wsteth",
            vault_symbol="wstETH",
            asset_symbol="WETH",
            asset_price_usd=_D("3200.00"),
            prev_convert_to_assets_1e18=1_184_000_000_000_000_000,
            new_convert_to_assets_1e18=1_185_657_600_000_000_000,  # +14 bps step
            pool_sqrt_price_x96=sqrt_price_x96_from_rate(_D("1.1840")),
            dex_pool_liquidity_usd=_D("85000000.00"),
            vault_instant_capacity_usd=_D("1500000.00"),
            max_flash_loan_usd=_D("2000000.00"),
            gas_cost_usd=_D("12.00"),
            blocks_since_rebase=1,
            repricing_window_blocks=5,
            flash_loan_source="morpho_zero_bp",
            flash_loan_fee_bps=_ZERO,
            dex_fee_bps=_D("1"),
            vault_fee_bps=_ZERO,
            capture_probability=_D("0.72"),
            expected_daily_triggers=_D("1"),
            timestamp_ms=now - 1_200,
        ),
        # 2. Sky sUSDS yield-drip step on Base (+18 bps vs lagging pool, low gas)
        Erc4626RebaseOpportunity(
            opportunity_id="erc4626-base-susds-drip",
            chain="base",
            vault_protocol="sky_susds",
            vault_symbol="sUSDS",
            asset_symbol="USDS",
            asset_price_usd=_D("1.00"),
            prev_convert_to_assets_1e18=1_062_000_000_000_000_000,
            new_convert_to_assets_1e18=1_063_911_600_000_000_000,  # +18 bps
            pool_sqrt_price_x96=sqrt_price_x96_from_rate(_D("1.0620")),
            dex_pool_liquidity_usd=_D("18000000.00"),
            vault_instant_capacity_usd=_D("400000.00"),
            max_flash_loan_usd=_D("1000000.00"),
            gas_cost_usd=_D("0.12"),
            blocks_since_rebase=0,
            repricing_window_blocks=5,
            flash_loan_source="balancer_zero_bp",
            flash_loan_fee_bps=_ZERO,
            dex_fee_bps=_D("1"),
            vault_fee_bps=_ZERO,
            capture_probability=_D("0.80"),
            expected_daily_triggers=_D("2"),
            timestamp_ms=now - 900,
        ),
        # 3. HyperEVM kHYPE discrete staking yield update (+22 bps vs lagging UniV3 pool)
        Erc4626RebaseOpportunity(
            opportunity_id="erc4626-hyperevm-khype-step",
            chain="hyperevm",
            vault_protocol="kinetiq_khype",
            vault_symbol="kHYPE",
            asset_symbol="WHYPE",
            asset_price_usd=_D("28.50"),
            prev_convert_to_assets_1e18=1_045_000_000_000_000_000,
            new_convert_to_assets_1e18=1_047_299_000_000_000_000,  # +22 bps
            pool_sqrt_price_x96=sqrt_price_x96_from_rate(_D("1.0450")),
            dex_pool_liquidity_usd=_D("12000000.00"),
            vault_instant_capacity_usd=_D("250000.00"),
            max_flash_loan_usd=_D("500000.00"),
            gas_cost_usd=_D("0.02"),
            blocks_since_rebase=1,
            repricing_window_blocks=5,
            flash_loan_source="univ4_zero_bp",
            flash_loan_fee_bps=_ZERO,
            dex_fee_bps=_D("5"),
            vault_fee_bps=_ZERO,
            capture_probability=_D("0.82"),
            expected_daily_triggers=_D("3"),
            timestamp_ms=now - 600,
        ),
        # 4. Tiny syrupUSDC micro-drip inside 5bp DEX fee band -> skipped cleanly!
        Erc4626RebaseOpportunity(
            opportunity_id="erc4626-arb-syrupusdc-noarb",
            chain="arbitrum",
            vault_protocol="maple_syrupusdc",
            vault_symbol="syrupUSDC",
            asset_symbol="USDC",
            asset_price_usd=_D("1.00"),
            prev_convert_to_assets_1e18=1_090_000_000_000_000_000,
            new_convert_to_assets_1e18=1_090_218_000_000_000_000,  # +2 bps < 5 bps DEX fee
            pool_sqrt_price_x96=sqrt_price_x96_from_rate(_D("1.0900")),
            dex_pool_liquidity_usd=_D("10000000.00"),
            vault_instant_capacity_usd=_D("200000.00"),
            max_flash_loan_usd=_D("500000.00"),
            gas_cost_usd=_D("0.15"),
            blocks_since_rebase=0,
            dex_fee_bps=_D("5"),
            timestamp_ms=now - 700,
        ),
    )

    pt_positions = (
        # 1. Imminent Morpho PT-sUSDe TWAP pre-liquidation cliff (spot yield spiked to 30%, TWAP lagging!)
        PtOracleLagPosition(
            position_id="pt-arb-susde-twap-cliff-01",
            chain="arbitrum",
            lending_protocol="morpho_blue",
            market_id="PT-sUSDe-25DEC2026/USDC",
            pt_symbol="PT-sUSDe",
            underlying_symbol="USDe",
            underlying_price_usd=_D("1.00"),
            collateral_pt_amount=_D("100000.00"),
            debt_usd=_D("83200.00"),
            lltv=_D("0.915"),
            liquidation_bonus_bps=_D("450"),
            spot_implied_apy=_D("0.32"),
            maturity_ms=now + 146 * 86_400_000,  # 0.40 yr -> spot PT ~= 0.8949
            oracle_mode=PT_ORACLE_MODE_TWAP,
            current_oracle_pt_price_in_underlying=_D("0.9320"),
            twap_window_seconds=1_800,
            oracle_tick_interval_seconds=0,
            seconds_until_next_tick=0,
            pt_amm_liquidity_usd=_D("25000000.00"),
            max_flash_loan_usd=_D("500000.00"),
            gas_cost_usd=_D("0.40"),
            capture_probability=_D("0.74"),
            expected_daily_triggers=_D("1"),
            timestamp_ms=now - 1_000,
        ),
        # 2. Already liquidatable PT-eETH position on Arbitrum (current HF < 1.00)
        PtOracleLagPosition(
            position_id="pt-arb-eeth-immediate-02",
            chain="arbitrum",
            lending_protocol="euler_v2",
            market_id="PT-eETH-25DEC2026/WETH",
            pt_symbol="PT-eETH",
            underlying_symbol="WETH",
            underlying_price_usd=_D("3200.00"),
            collateral_pt_amount=_D("20.0"),
            debt_usd=_D("52500.00"),
            lltv=_D("0.90"),
            liquidation_bonus_bps=_D("500"),
            spot_implied_apy=_D("0.18"),
            maturity_ms=now + 182 * 86_400_000,
            oracle_mode=PT_ORACLE_MODE_TWAP,
            current_oracle_pt_price_in_underlying=_D("0.9080"),
            twap_window_seconds=1_800,
            pt_amm_liquidity_usd=_D("18000000.00"),
            max_flash_loan_usd=_D("300000.00"),
            gas_cost_usd=_D("0.35"),
            capture_probability=_D("0.78"),
            expected_daily_triggers=_D("1"),
            timestamp_ms=now - 800,
        ),
        # 3. Linear-discount oracle PT-kHYPE pre-liquidation cliff on HyperEVM (tick in 180s)
        PtOracleLagPosition(
            position_id="pt-hyperevm-khype-linear-03",
            chain="hyperevm",
            lending_protocol="hyperlend",
            market_id="PT-kHYPE-25MAR2027/WHYPE",
            pt_symbol="PT-kHYPE",
            underlying_symbol="WHYPE",
            underlying_price_usd=_D("28.50"),
            collateral_pt_amount=_D("2500.0"),
            debt_usd=_D("57500.00"),
            lltv=_D("0.88"),
            liquidation_bonus_bps=_D("500"),
            spot_implied_apy=_D("0.28"),
            maturity_ms=now + 182 * 86_400_000,
            oracle_mode=PT_ORACLE_MODE_LINEAR_DISCOUNT,
            oracle_base_discount_rate=_D("0.10"),
            seconds_until_next_tick=180,
            pt_amm_liquidity_usd=_D("12000000.00"),
            max_flash_loan_usd=_D("300000.00"),
            gas_cost_usd=_D("0.05"),
            capture_probability=_D("0.72"),
            expected_daily_triggers=_D("1"),
            timestamp_ms=now - 700,
        ),
        # 4. Healthy PT position with plenty of buffer -> skipped cleanly!
        PtOracleLagPosition(
            position_id="pt-base-usde-healthy-04",
            chain="base",
            lending_protocol="morpho_blue",
            market_id="PT-USDe-25DEC2026/USDC",
            pt_symbol="PT-USDe",
            underlying_symbol="USDe",
            underlying_price_usd=_D("1.00"),
            collateral_pt_amount=_D("50000.00"),
            debt_usd=_D("25000.00"),
            lltv=_D("0.90"),
            liquidation_bonus_bps=_D("400"),
            spot_implied_apy=_D("0.15"),
            maturity_ms=now + 120 * 86_400_000,
            oracle_mode=PT_ORACLE_MODE_TWAP,
            current_oracle_pt_price_in_underlying=_D("0.9600"),
            twap_window_seconds=1_800,
            pt_amm_liquidity_usd=_D("10000000.00"),
            max_flash_loan_usd=_D("200000.00"),
            gas_cost_usd=_D("0.20"),
            timestamp_ms=now - 500,
        ),
    )

    lst_opps = (
        # 1. RocketPool rETH deposit pool instant-redeem buffer arb (buffer-capped for zero reverts!)
        LstBufferOpportunity(
            opportunity_id="lst-eth-reth-deposit-pool",
            chain="ethereum",
            protocol="rocketpool_reth",
            lst_symbol="rETH",
            underlying_symbol="ETH",
            underlying_price_usd=_D("3200.00"),
            protocol_exchange_rate=_D("1.1240"),
            amm_spot_rate=_D("1.1180"),  # ~53.7 bps discount on AMM
            available_buffer_underlying=_D("45.0"),  # $144k instant deposit-pool float
            amm_liquidity_usd=_D("65000000.00"),
            max_flash_loan_usd=_D("1000000.00"),
            gas_cost_usd=_D("11.00"),
            buffer_direction=LST_DIR_INSTANT_REDEEM,
            flash_loan_source="balancer_zero_bp",
            flash_loan_fee_bps=_ZERO,
            amm_fee_bps=_D("4"),
            protocol_buffer_fee_bps=_D("5"),
            capture_probability=_D("0.75"),
            expected_daily_triggers=_D("2"),
            timestamp_ms=now - 1_100,
        ),
        # 2. HyperEVM beHYPE Overseer instant unstake float arb
        LstBufferOpportunity(
            opportunity_id="lst-hyperevm-behype-overseer",
            chain="hyperevm",
            protocol="behype_overseer",
            lst_symbol="beHYPE",
            underlying_symbol="HYPE",
            underlying_price_usd=_D("28.50"),
            protocol_exchange_rate=_D("1.0380"),
            amm_spot_rate=_D("1.0315"),  # ~63 bps discount
            available_buffer_underlying=_D("1800.0"),  # $51.3k instant float
            amm_liquidity_usd=_D("14000000.00"),
            max_flash_loan_usd=_D("500000.00"),
            gas_cost_usd=_D("0.03"),
            buffer_direction=LST_DIR_INSTANT_REDEEM,
            flash_loan_source="morpho_zero_bp",
            flash_loan_fee_bps=_ZERO,
            amm_fee_bps=_D("5"),
            protocol_buffer_fee_bps=_D("5"),
            capture_probability=_D("0.82"),
            expected_daily_triggers=_D("3"),
            timestamp_ms=now - 900,
        ),
        # 3. Sui afSUI instant-unstake reserve buffer arb
        LstBufferOpportunity(
            opportunity_id="lst-sui-afsui-instant-reserve",
            chain="sui",
            protocol="sui_afsui_instant",
            lst_symbol="afSUI",
            underlying_symbol="SUI",
            underlying_price_usd=_D("3.80"),
            protocol_exchange_rate=_D("1.0520"),
            amm_spot_rate=_D("1.0460"),  # ~57.4 bps discount
            available_buffer_underlying=_D("12000.0"),  # $45.6k instant reserve
            amm_liquidity_usd=_D("9000000.00"),
            max_flash_loan_usd=_D("400000.00"),
            gas_cost_usd=_D("0.01"),
            buffer_direction=LST_DIR_INSTANT_REDEEM,
            flash_loan_source="sui_ptb_zero_bp",
            flash_loan_fee_bps=_ZERO,
            amm_fee_bps=_D("5"),
            protocol_buffer_fee_bps=_D("5"),
            capture_probability=_D("0.80"),
            expected_daily_triggers=_D("4"),
            timestamp_ms=now - 800,
        ),
        # 4. Empty stHYPE Overseer buffer -> fail-closed skip!
        LstBufferOpportunity(
            opportunity_id="lst-hyperevm-sthype-empty-buf",
            chain="hyperevm",
            protocol="sthype_overseer",
            lst_symbol="stHYPE",
            underlying_symbol="HYPE",
            underlying_price_usd=_D("28.50"),
            protocol_exchange_rate=_D("1.0410"),
            amm_spot_rate=_D("1.0320"),
            available_buffer_underlying=_ZERO,
            amm_liquidity_usd=_D("10000000.00"),
            max_flash_loan_usd=_D("300000.00"),
            gas_cost_usd=_D("0.03"),
            timestamp_ms=now - 600,
        ),
    )

    cdp_opps = (
        # 1. Felix feUSD discounted below $0.994 -> atomic redemption against lowest-rate troves!
        CdpRedemptionOpportunity(
            opportunity_id="cdp-hyperevm-feusd-redeem",
            chain="hyperevm",
            protocol="felix_feusd",
            stablecoin_symbol="feUSD",
            collateral_symbol="WHYPE",
            stablecoin_price_usd=_D("0.9905"),
            stable_dex_liquidity_usd=_D("12000000.00"),
            collateral_dex_liquidity_usd=_D("25000000.00"),
            max_flash_loan_usd=_D("500000.00"),
            gas_cost_usd=_D("0.05"),
            base_rate_bps=_D("50"),
            redemption_fee_floor_bps=_D("50"),
            lowest_rate_troves=(
                RedeemableTrove("felix-trove-low-1", _D("350"), _D("22000.00")),
                RedeemableTrove("felix-trove-mid-2", _D("425"), _D("45000.00")),
                RedeemableTrove("felix-trove-hi-3", _D("600"), _D("90000.00")),
            ),
            stable_dex_fee_bps=_D("1"),
            collateral_dex_fee_bps=_D("5"),
            flash_loan_source="morpho_zero_bp",
            flash_loan_fee_bps=_ZERO,
            capture_probability=_D("0.78"),
            expected_daily_triggers=_D("2"),
            timestamp_ms=now - 1_000,
        ),
        # 2. Liquity V2 BOLD at $0.9990 (above $0.9944 breakeven) -> skipped cleanly!
        CdpRedemptionOpportunity(
            opportunity_id="cdp-eth-bold-near-peg-skip",
            chain="ethereum",
            protocol="liquity_v2_bold",
            stablecoin_symbol="BOLD",
            collateral_symbol="WETH",
            stablecoin_price_usd=_D("0.9990"),
            stable_dex_liquidity_usd=_D("30000000.00"),
            collateral_dex_liquidity_usd=_D("80000000.00"),
            max_flash_loan_usd=_D("1000000.00"),
            gas_cost_usd=_D("10.00"),
            base_rate_bps=_D("50"),
            redemption_fee_floor_bps=_D("50"),
            redeemable_trove_debt_usd=_D("250000.00"),
            timestamp_ms=now - 900,
        ),
    )

    comet_opps = (
        # 1. Compound V3 Base WETH absorb() + buyCollateral() at 3.5% storefront discount
        CompoundV3AbsorptionOpportunity(
            opportunity_id="comet-base-weth-absorb-buy",
            chain="base",
            comet_market="cUSDCv3-base",
            base_symbol="USDC",
            collateral_symbol="WETH",
            oracle_price_usd=_D("3200.00"),
            dex_spot_price_usd=_D("3198.00"),
            store_front_price_factor=_D("0.50"),
            liquidation_factor=_D("0.93"),  # 3.5% effective storefront discount!
            existing_collateral_reserves_usd=_D("12000.00"),
            absorbable_collateral_usd=_D("28000.00"),
            base_reserves_usd=_D("450000.00"),
            target_reserves_usd=_D("2000000.00"),
            dex_liquidity_usd=_D("40000000.00"),
            max_flash_loan_usd=_D("500000.00"),
            buy_and_unwind_gas_cost_usd=_D("0.18"),
            absorb_gas_cost_usd=_D("0.08"),
            needs_absorb=True,
            borrower_underwater=True,
            flash_loan_source="morpho_zero_bp",
            flash_loan_fee_bps=_ZERO,
            dex_fee_bps=_D("5"),
            capture_probability=_D("0.75"),
            expected_daily_triggers=_D("2"),
            timestamp_ms=now - 850,
        ),
        # 2. Compound V3 Arbitrum WBTC buyCollateral() from existing reserves
        CompoundV3AbsorptionOpportunity(
            opportunity_id="comet-arb-wbtc-buy-reserves",
            chain="arbitrum",
            comet_market="cUSDCv3-arbitrum",
            base_symbol="USDC",
            collateral_symbol="WBTC",
            oracle_price_usd=_D("95000.00"),
            dex_spot_price_usd=_D("94950.00"),
            store_front_price_factor=_D("0.50"),
            liquidation_factor=_D("0.90"),  # 5.0% effective storefront discount!
            existing_collateral_reserves_usd=_D("32000.00"),
            absorbable_collateral_usd=_ZERO,
            base_reserves_usd=_D("300000.00"),
            target_reserves_usd=_D("1500000.00"),
            dex_liquidity_usd=_D("30000000.00"),
            max_flash_loan_usd=_D("500000.00"),
            buy_and_unwind_gas_cost_usd=_D("0.22"),
            needs_absorb=False,
            borrower_underwater=False,
            flash_loan_source="balancer_zero_bp",
            flash_loan_fee_bps=_ZERO,
            dex_fee_bps=_D("5"),
            capture_probability=_D("0.72"),
            expected_daily_triggers=_D("1.5"),
            timestamp_ms=now - 750,
        ),
    )

    return StateTransitionSnapshot(
        erc4626_opportunities=erc_opps,
        pt_oracle_lag_positions=pt_positions,
        lst_buffer_opportunities=lst_opps,
        cdp_redemption_opportunities=cdp_opps,
        compound_v3_opportunities=comet_opps,
    )


def sample_causal_state_transition_events(now_ms: int = SAMPLE_NOW_MS) -> list[dict[str, Any]]:
    """Build a deterministic 8-frame UTC-ordered state-transition event series for causality proofs."""
    now = _strict_int(now_ms, "now_ms", 0, _MAX_EPOCH_MS)
    step_ms = 60_000
    n_frames = 8
    start_ms = max(0, now - (n_frames - 1) * step_ms)
    events: list[dict[str, Any]] = []

    step_bps_seq = (_D("14"), _D("21"), _D("16"), _D("25"), _D("12"), _D("19"), _D("28"), _D("15"))
    obs_captures = (_D("0.78"), _D("0.74"), _D("0.81"), _D("0.69"), _D("0.76"), _D("0.83"), _D("0.72"), _D("0.79"))

    for idx in range(n_frames):
        frame_now = start_ms + idx * step_ms
        prev_cta = _D("1062000000000000000")
        jump_mult = _ONE + (step_bps_seq[idx] / _BPS)
        with localcontext(_CTX):
            new_cta = (prev_cta * jump_mult).to_integral_value(rounding=ROUND_HALF_EVEN)
        stbl_px = _D("0.9905") if idx % 2 == 0 else _D("0.9912")
        events.append({
            "frame_id": f"st-frame-{idx + 1:02d}",
            "now_ms": frame_now,
            "observed_capture_rate": obs_captures[idx],
            "snapshot": {
                "erc4626_opportunities": [
                    {
                        "opportunity_id": f"erc-f{idx + 1}",
                        "chain": "base",
                        "vault_protocol": "sky_susds",
                        "vault_symbol": "sUSDS",
                        "asset_symbol": "USDS",
                        "asset_price_usd": _D("1.00"),
                        "prev_convert_to_assets_1e18": prev_cta,
                        "new_convert_to_assets_1e18": new_cta,
                        "pool_sqrt_price_x96": sqrt_price_x96_from_rate(_D("1.0620")),
                        "dex_pool_liquidity_usd": _D("18000000.00"),
                        "vault_instant_capacity_usd": _D("350000.00"),
                        "max_flash_loan_usd": _D("1000000.00"),
                        "gas_cost_usd": _D("0.12"),
                        "blocks_since_rebase": idx % 3,
                        "timestamp_ms": frame_now - 900,
                    }
                ],
                "pt_oracle_lag_positions": [
                    {
                        "position_id": f"pt-f{idx + 1}",
                        "chain": "arbitrum",
                        "lending_protocol": "morpho_blue",
                        "market_id": "PT-sUSDe-25DEC2026/USDC",
                        "pt_symbol": "PT-sUSDe",
                        "underlying_symbol": "USDe",
                        "underlying_price_usd": _D("1.00"),
                        "collateral_pt_amount": _D("80000.00"),
                        "debt_usd": _D("66500.00"),
                        "lltv": _D("0.915"),
                        "liquidation_bonus_bps": _D("450"),
                        "spot_implied_apy": _D("0.30") + _D("0.01") * _D(idx % 3),
                        "maturity_ms": frame_now + 146 * 86_400_000,
                        "oracle_mode": PT_ORACLE_MODE_TWAP,
                        "current_oracle_pt_price_in_underlying": _D("0.9300"),
                        "twap_window_seconds": 1_800,
                        "pt_amm_liquidity_usd": _D("20000000.00"),
                        "max_flash_loan_usd": _D("400000.00"),
                        "gas_cost_usd": _D("0.35"),
                        "timestamp_ms": frame_now - 800,
                    }
                ],
                "lst_buffer_opportunities": [
                    {
                        "opportunity_id": f"lst-f{idx + 1}",
                        "chain": "hyperevm",
                        "protocol": "behype_overseer",
                        "lst_symbol": "beHYPE",
                        "underlying_symbol": "HYPE",
                        "underlying_price_usd": _D("28.50"),
                        "protocol_exchange_rate": _D("1.0380"),
                        "amm_spot_rate": _D("1.0315") + _D("0.0004") * _D(idx % 3),
                        "available_buffer_underlying": _D("1500.0") + _D("100.0") * _D(idx % 4),
                        "amm_liquidity_usd": _D("12000000.00"),
                        "max_flash_loan_usd": _D("500000.00"),
                        "gas_cost_usd": _D("0.03"),
                        "timestamp_ms": frame_now - 700,
                    }
                ],
                "cdp_redemption_opportunities": [
                    {
                        "opportunity_id": f"cdp-f{idx + 1}",
                        "chain": "hyperevm",
                        "protocol": "felix_feusd",
                        "stablecoin_symbol": "feUSD",
                        "collateral_symbol": "WHYPE",
                        "stablecoin_price_usd": stbl_px,
                        "stable_dex_liquidity_usd": _D("12000000.00"),
                        "collateral_dex_liquidity_usd": _D("25000000.00"),
                        "max_flash_loan_usd": _D("500000.00"),
                        "gas_cost_usd": _D("0.05"),
                        "redeemable_trove_debt_usd": _D("80000.00"),
                        "timestamp_ms": frame_now - 600,
                    }
                ],
                "compound_v3_opportunities": [
                    {
                        "opportunity_id": f"comet-f{idx + 1}",
                        "chain": "base",
                        "comet_market": "cUSDCv3-base",
                        "base_symbol": "USDC",
                        "collateral_symbol": "WETH",
                        "oracle_price_usd": _D("3200.00"),
                        "store_front_price_factor": _D("0.50"),
                        "liquidation_factor": _D("0.93"),
                        "existing_collateral_reserves_usd": _D("15000.00"),
                        "absorbable_collateral_usd": _D("12000.00"),
                        "base_reserves_usd": _D("400000.00"),
                        "target_reserves_usd": _D("2000000.00"),
                        "dex_liquidity_usd": _D("35000000.00"),
                        "max_flash_loan_usd": _D("400000.00"),
                        "buy_and_unwind_gas_cost_usd": _D("0.18"),
                        "absorb_gas_cost_usd": _D("0.08"),
                        "timestamp_ms": frame_now - 500,
                    }
                ],
            },
        })
    return events


def causal_state_transition_series(
    events: Sequence[Mapping[str, Any]],
    *,
    config: StateTransitionSuiteConfig | None = None,
) -> list[int]:
    """Evaluate a state-transition event series strictly causally and emit chained 256-bit digests.

    At step ``t``, empirical capture calibration is computed ONLY from past frames
    ``[0..t-1]`` — never from step ``t`` or any future index ``> t``. Malformed or
    negated suffix frames fail closed to a deterministic sentinel digest without
    mutating prior prefix state.
    """
    cfg = config if config is not None else StateTransitionSuiteConfig()
    if not isinstance(cfg, StateTransitionSuiteConfig):
        raise ValueError("config must be a StateTransitionSuiteConfig instance")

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
            report = evaluate_state_transition_suite(raw_snap, now_ms=frame_now, config=cfg)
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

        # Strictly causal update AFTER step t's output has been hashed and emitted.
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
    config: StateTransitionSuiteConfig | None = None,
    fn: Callable[[Sequence], Sequence] | None = None,
) -> dict[str, Any]:
    """Prove ``prefix_sha256`` causal invariance across 5 counterfactual suffix mutations.

    Holds prefix ``[0, cut)`` fixed and mutates suffix ``[cut, n)`` via
    ``truncate``, ``shuffle``, ``reverse``, ``negate``, and ``perturb``.
    """
    rows = list(sample_causal_state_transition_events() if events is None else events)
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
        fn if fn is not None else (lambda seq: causal_state_transition_series(seq, config=config))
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
    """Atomic, host-path-free CLI for the State-Transition, Rebase & Oracle-Lag Arb Engine."""
    parser = argparse.ArgumentParser(
        prog="python -m apex.oracle_lag_and_rebase_arb_engine",
        description="Offline State-Transition, ERC-4626 Rebase, LST Buffer & CDP/Comet Arb Engine (Lane A).",
    )
    parser.add_argument(
        "--offline-sample",
        action="store_true",
        required=True,
        help="Run built-in deterministic 4-vertical state-transition sample (zero network).",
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
        snapshot = sample_state_transition_snapshot(args.now_ms)
        events = sample_causal_state_transition_events(args.now_ms)
        report = evaluate_state_transition_suite(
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
