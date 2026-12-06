"""Confirmed-Block On-Chain Flashloan Competitor Radar, Pool/Vault Gap Finder & Rival Bid-Share Calibrator.

Pure Lane A offline research, telemetry, and competitor calibration module:
- ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, ``READ_ONLY = True``
- ``read_only = True``, ``live_order_capable = False``
- Zero imports from ``apex.live`` or signing/wallet libraries.
- Zero network calls, zero private keys, zero wall-clock reads (explicit ``now_ms``).
- 100% Legal / Clean / Confirmed-Block Only (Hard Lines 1-5 + ``I11`` Backrun-Only):
  Analyzes strictly historical confirmed block receipts, traces, and event logs.
  Zero mempool frontrunning, zero sandwiching, zero generalized calldata copying.
  Predatory sandwich patterns (``FRONT_BACK_SANDWICH``) are explicitly flagged with
  ``excluded_reason = "PREDATORY_SANDWICH_FORBIDDEN"`` and strictly excluded from all
  leaderboards, pool/vault gap lists, speed-alpha summaries, and bid calibrations.
- Exact 60-digit ``decimal.Decimal`` arithmetic everywhere for USD, gas, flashloan fees,
  tips, profits, and basis-point calculations. Fails closed on ``float``, ``bool``,
  ``NaN``, ``Inf``, negative monetary/gas inputs, inconsistent timestamps/blocks, and
  secret/customer-PII fields (Three-Plane Isolation).
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import (
    ROUND_CEILING,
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
from typing import Any

# ---------------------------------------------------------------------------
# Module-level safety & boundary invariants
# ---------------------------------------------------------------------------

SCHEMA: str = "apex.flashloan_radar.v1"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
READ_ONLY: bool = True
read_only: bool = True
live_order_capable: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED: bool = True

# Clean, legal confirmed-block atomic opportunity classes (Hard Lines 1-5 + I11)
TRIGGER_ORACLE_PUSH_LIQ: str = "ORACLE_PUSH_LIQ"
TRIGGER_WHALE_SWAP_BACKRUN: str = "WHALE_SWAP_BACKRUN"
TRIGGER_CROSS_DEX_MULTIHOP: str = "CROSS_DEX_MULTIHOP"
TRIGGER_DEPEG_PSM_CURVE: str = "DEPEG_PSM_CURVE"
TRIGGER_FLUID_TICK_LIQ: str = "FLUID_TICK_LIQ"
TRIGGER_MORPHO_PRELIQ: str = "MORPHO_PRELIQ"
TRIGGER_COMPOUND_ABSORB_BUY: str = "COMPOUND_ABSORB_BUY"
TRIGGER_SKY_DUTCH_SNIPE: str = "SKY_DUTCH_SNIPE"
TRIGGER_SOL_KLEND_LST_ARB: str = "SOL_KLEND_LST_ARB"
TRIGGER_SUI_HOT_POTATO_ARB: str = "SUI_HOT_POTATO_ARB"

CLEAN_TRIGGER_CLASSES: tuple[str, ...] = (
    TRIGGER_ORACLE_PUSH_LIQ,
    TRIGGER_WHALE_SWAP_BACKRUN,
    TRIGGER_CROSS_DEX_MULTIHOP,
    TRIGGER_DEPEG_PSM_CURVE,
    TRIGGER_FLUID_TICK_LIQ,
    TRIGGER_MORPHO_PRELIQ,
    TRIGGER_COMPOUND_ABSORB_BUY,
    TRIGGER_SKY_DUTCH_SNIPE,
    TRIGGER_SOL_KLEND_LST_ARB,
    TRIGGER_SUI_HOT_POTATO_ARB,
)
_CLEAN_TRIGGER_SET: frozenset[str] = frozenset(CLEAN_TRIGGER_CLASSES)

# Forbidden predatory / abusive classes (never recommended, never added to gaps)
TRIGGER_FRONT_BACK_SANDWICH: str = "FRONT_BACK_SANDWICH"
TRIGGER_MEMPOOL_FRONTRUN: str = "MEMPOOL_FRONTRUN"
TRIGGER_GENERALIZED_CALLDATA_COPY: str = "GENERALIZED_CALLDATA_COPY"

FORBIDDEN_TRIGGER_CLASSES: tuple[str, ...] = (
    TRIGGER_FRONT_BACK_SANDWICH,
    TRIGGER_MEMPOOL_FRONTRUN,
    TRIGGER_GENERALIZED_CALLDATA_COPY,
)

PREDATORY_SANDWICH_EXCLUDED_REASON: str = "PREDATORY_SANDWICH_FORBIDDEN"
MEMPOOL_FRONTRUN_EXCLUDED_REASON: str = "MEMPOOL_FRONTRUN_FORBIDDEN"
CALLDATA_COPY_EXCLUDED_REASON: str = "GENERALIZED_CALLDATA_COPY_FORBIDDEN"

# Target Stage-1 / Fleet bot watchlist destinations
BOT_MEV_V3: str = "mev_bot/v3"
BOT_UNIV4_FLUID: str = "univ4_fluid_bot"
BOT_EVM_HIDDEN_EDGES: str = "evm_hidden_edges_bot"
BOT_KEEPERS_EVM: str = "keepers_evm"
BOT_SOL_JITO: str = "sol_jito_bot"
BOT_SUI_MEV: str = "sui_mev_bot"

TARGET_BOTS: tuple[str, ...] = (
    BOT_MEV_V3,
    BOT_UNIV4_FLUID,
    BOT_EVM_HIDDEN_EDGES,
    BOT_KEEPERS_EVM,
    BOT_SOL_JITO,
    BOT_SUI_MEV,
)

SUPPORTED_CHAINS: frozenset[str] = frozenset(
    {
        "hyperevm",
        "ethereum",
        "arbitrum",
        "base",
        "optimism",
        "polygon",
        "avalanche",
        "bsc",
        "xlayer",
        "flare",
        "solana",
        "sui",
    }
)

EVM_CHAINS: frozenset[str] = frozenset(
    {
        "hyperevm",
        "ethereum",
        "arbitrum",
        "base",
        "optimism",
        "polygon",
        "avalanche",
        "bsc",
        "xlayer",
        "flare",
    }
)

DEFAULT_FLASH_PROVIDER_FEE_BPS: Mapping[str, Decimal] = {
    "aave_v3": Decimal("5"),
    "balancer_vault": Decimal("0"),
    "balancer_v2": Decimal("0"),
    "morpho": Decimal("0"),
    "morpho_blue": Decimal("0"),
    "univ4_unlock": Decimal("0"),
    "univ4": Decimal("0"),
    "fluid": Decimal("0"),
    "hyperlend": Decimal("4"),
    "maker_dss_flash": Decimal("0"),
    "sky_flash": Decimal("0"),
    "kamino_klend": Decimal("0.1"),
    "solend": Decimal("3"),
    "marginfi": Decimal("0"),
    "deepbook_v3": Decimal("0"),
    "cetus_flash": Decimal("0"),
    "scallop_flash": Decimal("1"),
    "navi_flash": Decimal("0"),
}

DEFAULT_CHAIN_NATIVE_PRICE_USD: Mapping[str, Decimal] = {
    "ethereum": Decimal("3200"),
    "arbitrum": Decimal("3200"),
    "base": Decimal("3200"),
    "optimism": Decimal("3200"),
    "hyperevm": Decimal("35"),
    "polygon": Decimal("0.60"),
    "avalanche": Decimal("38"),
    "bsc": Decimal("620"),
    "xlayer": Decimal("50"),
    "flare": Decimal("0.025"),
    "solana": Decimal("195"),
    "sui": Decimal("3.40"),
}

DEFAULT_EVM_FLASHLOAN_GAS_USED: int = 350_000
DEMO_NOW_MS: int = 1_796_515_200_000  # 2026-12-06T00:00:00Z

# ---------------------------------------------------------------------------
# Exact Decimal arithmetic context & constants
# ---------------------------------------------------------------------------

Numeric = Decimal | int | str

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HUNDRED = _D("100")
_BPS = _D("10000")
_STATIC_50PCT_BPS = _D("5000")
_WEI_PER_ETH = _D(10) ** 18
_GWEI_IN_ETH = _D("1e-9")
_LAMPORTS_PER_SOL = _D(10) ** 9
_MIST_PER_SUI = _D(10) ** 9
_DAY_MS = 86_400_000
_MAX_EPOCH_MS = 253_402_300_799_999
_MAX_ABS_DEC = _D(10) ** 30
_USD_QUANT = _D("0.000001")
_BPS_QUANT = _D("0.01")

_CTX = Context(
    prec=60,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

_NUMERIC_STR_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_RAW_HEX_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{10,}")
_BASE58_ADDR_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{28,96}$")

# Three-plane isolation & zero-trust key scrubbers (no credential/customer PII allowed)
_FORBIDDEN_KEY_NORMS: frozenset[str] = frozenset(
    {
        "apikey",
        "apisecret",
        "accesstoken",
        "accesskey",
        "authorization",
        "authtoken",
        "bearertoken",
        "clientsecret",
        "credential",
        "credentials",
        "passphrase",
        "password",
        "refreshtoken",
        "solverkey",
        "email",
        "emailaddress",
        "phone",
        "phonenumber",
        "fullname",
        "firstname",
        "lastname",
        "dateofbirth",
        "dob",
        "ssn",
        "taxid",
        "passport",
        "passportnumber",
        "nationalid",
        "homeaddress",
        "ipaddress",
        "kyc",
        "kycdata",
    }
)
_FORBIDDEN_KEY_SUBSTRINGS: tuple[str, ...] = (
    "private",
    "secret",
    "mnemonic",
    "seedphrase",
    "customer",
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class FlashloanRadarError(ValueError):
    """Base fail-closed error for the Flashloan Competitor Radar."""

    def __init__(self, reason_code: str, detail: str = "", *, field: str = "") -> None:
        self.reason_code = reason_code
        self.field = field
        msg = f"{reason_code}: {detail}" if detail else reason_code
        super().__init__(msg)


class FlashloanRadarInputError(FlashloanRadarError):
    """Raised when telemetry/receipt inputs are NaN, Inf, float, negative, or corrupt."""


class ThreePlaneIsolationError(FlashloanRadarError):
    """Raised when an input carries credential material or customer PII."""


# ---------------------------------------------------------------------------
# Strict validation, formatting & address-masking helpers
# ---------------------------------------------------------------------------


def _norm_key_name(key: str) -> str:
    return "".join(ch for ch in key.lower() if ch.isalnum())


def _enforce_zero_trust_payload(obj: Any, *, path: str = "root") -> None:
    """Fail closed if any mapping carries secret, credential, or customer-PII fields."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise FlashloanRadarInputError(
                    "invalid_mapping_key",
                    f"Non-string mapping key at {path}",
                    field=path,
                )
            nk = _norm_key_name(k)
            if nk in _FORBIDDEN_KEY_NORMS or any(sub in nk for sub in _FORBIDDEN_KEY_SUBSTRINGS):
                raise ThreePlaneIsolationError(
                    "forbidden_field",
                    f"Forbidden credential or customer field '{k}' at {path}",
                    field=k,
                )
            _enforce_zero_trust_payload(v, path=f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _enforce_zero_trust_payload(item, path=f"{path}[{idx}]")


def _to_decimal(
    value: Any,
    field: str,
    *,
    allow_zero: bool = True,
    allow_negative: bool = False,
) -> Decimal:
    """Parse an exact finite Decimal, failing closed on float, bool, NaN, Inf, or junk."""
    if value is None:
        raise FlashloanRadarInputError("missing_numeric", f"Missing required numeric field '{field}'", field=field)
    if isinstance(value, bool):
        raise FlashloanRadarInputError("bool_forbidden", f"Boolean not allowed for '{field}'", field=field)
    if isinstance(value, float):
        raise FlashloanRadarInputError("float_forbidden", f"Float not allowed for money/bps field '{field}'", field=field)

    with localcontext(_CTX):
        if isinstance(value, Decimal):
            if not value.is_finite():
                raise FlashloanRadarInputError(
                    "non_finite_decimal",
                    f"Non-finite Decimal in '{field}'",
                    field=field,
                )
            dec = +value
        elif isinstance(value, int):
            dec = _D(value)
        elif isinstance(value, str):
            raw = value.strip()
            if not raw or not _NUMERIC_STR_RE.match(raw):
                raise FlashloanRadarInputError(
                    "invalid_numeric_string",
                    f"Malformed numeric string for '{field}'",
                    field=field,
                )
            try:
                dec = _D(raw)
            except (InvalidOperation, ValueError, Overflow) as exc:
                raise FlashloanRadarInputError(
                    "invalid_decimal",
                    f"Cannot parse Decimal for '{field}'",
                    field=field,
                ) from exc
            if not dec.is_finite():
                raise FlashloanRadarInputError(
                    "non_finite_decimal",
                    f"Non-finite numeric value for '{field}'",
                    field=field,
                )
        else:
            raise FlashloanRadarInputError(
                "unsupported_numeric_type",
                f"Unsupported type {type(value).__name__} for '{field}'",
                field=field,
            )

        if abs(dec) > _MAX_ABS_DEC:
            raise FlashloanRadarInputError(
                "numeric_out_of_bounds",
                f"Magnitude exceeds bound for '{field}'",
                field=field,
            )
        if not allow_negative and dec < _ZERO:
            raise FlashloanRadarInputError(
                "negative_value_forbidden",
                f"Negative value not allowed for '{field}'",
                field=field,
            )
        if not allow_zero and dec == _ZERO:
            raise FlashloanRadarInputError(
                "zero_value_forbidden",
                f"Zero value not allowed for '{field}'",
                field=field,
            )
        return _ZERO if dec == _ZERO else dec


def _to_int(value: Any, field: str, *, allow_zero: bool = True, allow_negative: bool = False) -> int:
    if value is None or isinstance(value, (bool, float, Decimal)):
        raise FlashloanRadarInputError("invalid_integer", f"Exact int required for '{field}'", field=field)
    if isinstance(value, str):
        s = value.strip()
        if not re.match(r"^[+-]?\d+$", s):
            raise FlashloanRadarInputError("invalid_integer", f"Malformed integer string for '{field}'", field=field)
        ival = int(s, 10)
    elif isinstance(value, int):
        ival = value
    else:
        raise FlashloanRadarInputError("invalid_integer", f"Unsupported int type for '{field}'", field=field)

    if not allow_negative and ival < 0:
        raise FlashloanRadarInputError("negative_integer_forbidden", f"Negative integer for '{field}'", field=field)
    if not allow_zero and ival == 0:
        raise FlashloanRadarInputError("zero_integer_forbidden", f"Zero integer for '{field}'", field=field)
    return ival


def _non_empty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FlashloanRadarInputError("invalid_string", f"Non-empty string required for '{field}'", field=field)
    return value.strip()


def _fmt_dec(val: Decimal, *, places: int | None = None) -> str:
    """Format a finite Decimal into a deterministic non-scientific decimal string."""
    with localcontext(_CTX):
        v = _ZERO if val == _ZERO else +val
        if places is not None:
            q = _D(10) ** (-places)
            vq = v.quantize(q, rounding=ROUND_HALF_EVEN)
            if vq == _ZERO:
                vq = _ZERO
            return f"{vq:f}"
        vq = v.quantize(_D("1e-12"), rounding=ROUND_HALF_EVEN)
        if vq == _ZERO:
            return "0"
        s = f"{vq:f}"
        if "." in s:
            s = s.rstrip("0").rstrip(".")
        return s or "0"


def _canonical_entity_id(raw: str, *, chain: str = "") -> str:
    """Normalize an on-chain address, Move type, or Solana pubkey for exact matching."""
    s = raw.strip()
    if not s:
        raise FlashloanRadarInputError("empty_identifier", "Empty address or entity identifier")
    if s.startswith(("0x", "0X")):
        if "::" in s:
            pkg, rest = s.split("::", 1)
            return f"0x{pkg[2:].lower()}::{rest}"
        return "0x" + s[2:].lower()
    if chain in EVM_CHAINS and re.fullmatch(r"[0-9a-fA-F]{40}", s):
        return "0x" + s.lower()
    return s


def _fingerprint_12(canonical_id: str) -> str:
    return hashlib.sha256(canonical_id.encode("utf-8")).hexdigest()[:12]


def mask_address(address: str) -> str:
    """Mask on-chain wallet, pool, vault, or tx identifiers into viewer-safe ``0x1234...abcd`` form.

    - EVM / Sui hex identifiers (``0x...`` with >= 10 hex chars): ``0x1234...abcd``
      (preserving ``::module::Type`` suffix on Sui Move identifiers when present).
    - Solana Base58 pubkeys (32-48 Base58 chars): ``Ab12...Xy89``.
    - Embedded raw ``0x`` hex spans inside composite labels are scrubbed in place.
    """
    if not isinstance(address, str):
        raise FlashloanRadarInputError("invalid_address", "Address must be a string")
    s = address.strip()
    if not s:
        raise FlashloanRadarInputError("invalid_address", "Address must not be empty")

    if s.startswith(("0x", "0X")):
        if "::" in s:
            pkg, rest = s.split("::", 1)
            hex_body = pkg[2:].lower()
            if len(hex_body) >= 10 and all(c in "0123456789abcdef" for c in hex_body):
                return f"0x{hex_body[:4]}...{hex_body[-4:]}::{rest}"
            return f"0x{hex_body}::{rest}"
        hex_body = s[2:].lower()
        if len(hex_body) >= 10 and all(c in "0123456789abcdef" for c in hex_body):
            return f"0x{hex_body[:4]}...{hex_body[-4:]}"

    if _BASE58_ADDR_RE.match(s):
        return f"{s[:4]}...{s[-4:]}"

    def _sub_hex(match: re.Match[str]) -> str:
        tok = match.group(0)
        body = tok[2:].lower()
        return f"0x{body[:4]}...{body[-4:]}"

    return _RAW_HEX_ADDR_RE.sub(_sub_hex, s)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AnalyzedFlashloanTx:
    """Exact-Decimal classification and PnL decomposition of a confirmed flashloan tx."""

    tx_id: str
    tx_id_masked: str
    chain: str
    block_number: int
    tx_index: int
    timestamp_ms: int
    searcher_wallet: str
    wallet_fingerprint: str
    flash_providers: tuple[str, ...]
    gross_profit_usd: Decimal
    flash_fee_usd: Decimal
    base_gas_usd: Decimal
    builder_tip_usd: Decimal
    pre_tip_surplus_usd: Decimal
    net_profit_usd: Decimal
    observed_bid_share_bps: Decimal
    trigger_class: str
    is_clean_legal: bool
    excluded_reason: str | None
    inclusion_lag_blocks: int
    venues_touched: tuple[str, ...]
    pools_touched: tuple[str, ...]
    vaults_touched: tuple[str, ...]
    tokens_touched: tuple[str, ...]
    pool_labels: Mapping[str, str]
    vault_labels: Mapping[str, str]
    gas_used: int
    native_token_price_usd: Decimal

    @property
    def searcher_wallet_masked(self) -> str:
        return self.searcher_wallet

    def to_viewer_safe_dict(self) -> dict[str, Any]:
        return {
            "tx_id": self.tx_id_masked,
            "chain": self.chain,
            "block_number": self.block_number,
            "tx_index": self.tx_index,
            "timestamp_ms": self.timestamp_ms,
            "searcher_wallet": self.searcher_wallet,
            "wallet_fingerprint": self.wallet_fingerprint,
            "flash_providers": list(self.flash_providers),
            "gross_profit_usd": _fmt_dec(self.gross_profit_usd, places=6),
            "flash_fee_usd": _fmt_dec(self.flash_fee_usd, places=6),
            "base_gas_usd": _fmt_dec(self.base_gas_usd, places=6),
            "builder_tip_usd": _fmt_dec(self.builder_tip_usd, places=6),
            "pre_tip_surplus_usd": _fmt_dec(self.pre_tip_surplus_usd, places=6),
            "net_profit_usd": _fmt_dec(self.net_profit_usd, places=6),
            "observed_bid_share_bps": _fmt_dec(self.observed_bid_share_bps, places=2),
            "trigger_class": self.trigger_class,
            "is_clean_legal": self.is_clean_legal,
            "excluded_reason": self.excluded_reason,
            "inclusion_lag_blocks": self.inclusion_lag_blocks,
            "venues_touched": list(self.venues_touched),
            "pools_touched": [mask_address(p) for p in self.pools_touched],
            "vaults_touched": [mask_address(v) for v in self.vaults_touched],
            "tokens_touched": list(self.tokens_touched),
        }


@dataclass(frozen=True)
class RivalSearcherSummary:
    """Aggregated clean-MEV performance profile for a single rival searcher wallet."""

    searcher_wallet: str
    wallet_fingerprint: str
    clean_tx_count: int
    whale_trade_count_10k_plus: int
    total_gross_profit_usd: Decimal
    total_net_profit_usd: Decimal
    max_single_trade_usd: Decimal
    median_bid_share_bps: Decimal
    p90_bid_share_bps: Decimal
    mean_inclusion_lag_blocks: Decimal
    slow_tx_count: int
    top_venues: tuple[str, ...]
    trigger_classes: tuple[str, ...]
    chains: tuple[str, ...]

    def to_viewer_safe_dict(self) -> dict[str, Any]:
        return {
            "searcher_wallet": self.searcher_wallet,
            "wallet_fingerprint": self.wallet_fingerprint,
            "clean_tx_count": self.clean_tx_count,
            "whale_trade_count_10k_plus": self.whale_trade_count_10k_plus,
            "total_gross_profit_usd": _fmt_dec(self.total_gross_profit_usd, places=6),
            "total_net_profit_usd": _fmt_dec(self.total_net_profit_usd, places=6),
            "max_single_trade_usd": _fmt_dec(self.max_single_trade_usd, places=6),
            "median_bid_share_bps": _fmt_dec(self.median_bid_share_bps, places=2),
            "p90_bid_share_bps": _fmt_dec(self.p90_bid_share_bps, places=2),
            "mean_inclusion_lag_blocks": _fmt_dec(self.mean_inclusion_lag_blocks, places=4),
            "slow_tx_count": self.slow_tx_count,
            "top_venues": list(self.top_venues),
            "trigger_classes": list(self.trigger_classes),
            "chains": list(self.chains),
        }


@dataclass(frozen=True)
class CoverageGap:
    """Unmonitored high-value pool or vault where rivals extracted clean atomic profit."""

    entity_kind: str  # "pool" | "vault"
    identifier: str
    identifier_masked: str
    identifier_fingerprint: str
    label: str
    chain: str
    venue: str
    target_bot: str
    trigger_classes: tuple[str, ...]
    opportunity_count: int
    slow_rival_count: int
    missed_profit_usd: Decimal
    missed_surplus_usd: Decimal
    missed_gross_profit_usd: Decimal
    max_single_opportunity_usd: Decimal

    def to_viewer_safe_dict(self) -> dict[str, Any]:
        return {
            "entity_kind": self.entity_kind,
            "identifier": self.identifier_masked,
            "identifier_fingerprint": self.identifier_fingerprint,
            "label": self.label,
            "chain": self.chain,
            "venue": self.venue,
            "target_bot": self.target_bot,
            "trigger_classes": list(self.trigger_classes),
            "opportunity_count": self.opportunity_count,
            "slow_rival_count": self.slow_rival_count,
            "missed_profit_usd": _fmt_dec(self.missed_profit_usd, places=6),
            "missed_surplus_usd": _fmt_dec(self.missed_surplus_usd, places=6),
            "missed_gross_profit_usd": _fmt_dec(self.missed_gross_profit_usd, places=6),
            "max_single_opportunity_usd": _fmt_dec(self.max_single_opportunity_usd, places=6),
        }


@dataclass(frozen=True)
class SlowRivalOpportunity:
    """Clean confirmed flashloan trade with ``inclusion_lag_blocks >= 1`` (beatable on speed)."""

    tx_id_masked: str
    chain: str
    trigger_class: str
    target_bot: str
    searcher_wallet: str
    inclusion_lag_blocks: int
    net_profit_usd: Decimal
    pre_tip_surplus_usd: Decimal
    observed_bid_share_bps: Decimal
    venues_touched: tuple[str, ...]
    pools_touched: tuple[str, ...]
    vaults_touched: tuple[str, ...]

    def to_viewer_safe_dict(self) -> dict[str, Any]:
        return {
            "tx_id": self.tx_id_masked,
            "chain": self.chain,
            "trigger_class": self.trigger_class,
            "target_bot": self.target_bot,
            "searcher_wallet": self.searcher_wallet,
            "inclusion_lag_blocks": self.inclusion_lag_blocks,
            "net_profit_usd": _fmt_dec(self.net_profit_usd, places=6),
            "pre_tip_surplus_usd": _fmt_dec(self.pre_tip_surplus_usd, places=6),
            "observed_bid_share_bps": _fmt_dec(self.observed_bid_share_bps, places=2),
            "venues_touched": list(self.venues_touched),
            "pools_touched": [mask_address(p) for p in self.pools_touched],
            "vaults_touched": [mask_address(v) for v in self.vaults_touched],
        }


@dataclass(frozen=True)
class CompetitiveBidProfile:
    """Calibrated Nash / empirical profit-share bidding profile per ``(chain, trigger_class)``."""

    chain: str
    trigger_class: str
    target_bot: str
    sample_count: int
    same_block_rival_wallets: int
    p50_bid_share_bps: Decimal
    p75_bid_share_bps: Decimal
    p90_bid_share_bps: Decimal
    bayes_nash_share_bps: Decimal
    recommended_bid_share_bps: Decimal
    max_bid_share_bps: Decimal
    min_net_profit_usd: Decimal
    recommended_capture_count: int
    recommended_counterfactual_net_usd: Decimal
    static_50pct_capture_count: int
    static_50pct_counterfactual_net_usd: Decimal
    static_2gwei_capture_count: int
    static_2gwei_counterfactual_net_usd: Decimal
    gain_vs_static_50pct_usd: Decimal
    gain_vs_static_2gwei_usd: Decimal

    def to_viewer_safe_dict(self) -> dict[str, Any]:
        return {
            "chain": self.chain,
            "trigger_class": self.trigger_class,
            "target_bot": self.target_bot,
            "sample_count": self.sample_count,
            "same_block_rival_wallets": self.same_block_rival_wallets,
            "p50_bid_share_bps": _fmt_dec(self.p50_bid_share_bps, places=2),
            "p75_bid_share_bps": _fmt_dec(self.p75_bid_share_bps, places=2),
            "p90_bid_share_bps": _fmt_dec(self.p90_bid_share_bps, places=2),
            "bayes_nash_share_bps": _fmt_dec(self.bayes_nash_share_bps, places=2),
            "recommended_bid_share_bps": _fmt_dec(self.recommended_bid_share_bps, places=2),
            "max_bid_share_bps": _fmt_dec(self.max_bid_share_bps, places=2),
            "min_net_profit_usd": _fmt_dec(self.min_net_profit_usd, places=6),
            "recommended_capture_count": self.recommended_capture_count,
            "recommended_counterfactual_net_usd": _fmt_dec(self.recommended_counterfactual_net_usd, places=6),
            "static_50pct_capture_count": self.static_50pct_capture_count,
            "static_50pct_counterfactual_net_usd": _fmt_dec(self.static_50pct_counterfactual_net_usd, places=6),
            "static_2gwei_capture_count": self.static_2gwei_capture_count,
            "static_2gwei_counterfactual_net_usd": _fmt_dec(self.static_2gwei_counterfactual_net_usd, places=6),
            "gain_vs_static_50pct_usd": _fmt_dec(self.gain_vs_static_50pct_usd, places=6),
            "gain_vs_static_2gwei_usd": _fmt_dec(self.gain_vs_static_2gwei_usd, places=6),
        }


@dataclass(frozen=True)
class BidExecutionQuote:
    """Profit-preserving bid quote produced from a ``CompetitiveBidProfile``."""

    should_bid: bool
    reason: str
    pre_tip_surplus_usd: Decimal
    bid_usd: Decimal
    net_profit_if_won_usd: Decimal
    effective_bid_share_bps: Decimal


@dataclass(frozen=True)
class CompetitorRadarReport:
    """Full confirmed-block flashloan competitor intelligence & gap report."""

    schema: str
    now_ms: int
    window_days: int
    window_start_ms: int
    min_opportunity_usd: Decimal
    max_bid_share_bps: Decimal
    min_net_profit_usd: Decimal
    total_records_evaluated: int
    in_window_count: int
    out_of_window_count: int
    clean_tx_count: int
    excluded_predatory_count: int
    excluded_sandwich_count: int
    clean_total_gross_usd: Decimal
    clean_total_surplus_usd: Decimal
    clean_total_net_profit_usd: Decimal
    top_searchers: tuple[RivalSearcherSummary, ...]
    coverage_gaps: tuple[CoverageGap, ...]
    slow_rival_opportunities: tuple[SlowRivalOpportunity, ...]
    bid_calibrations: tuple[CompetitiveBidProfile, ...]
    analyzed_transactions: tuple[AnalyzedFlashloanTx, ...]
    report_sha256: str


# ---------------------------------------------------------------------------
# Target Bot Router
# ---------------------------------------------------------------------------


def recommend_target_bot(
    chain: str,
    trigger_class: str,
    venues_touched: Sequence[str] = (),
    pools_touched: Sequence[str] = (),
    vaults_touched: Sequence[str] = (),
) -> str:
    """Map a clean pool/vault/opportunity onto the exact APEX fleet bot watchlist."""
    c = chain.strip().lower()
    tc = trigger_class.strip().upper()
    venue_blob = " ".join(v.lower() for v in (*venues_touched, *pools_touched, *vaults_touched))

    if c == "solana" or tc == TRIGGER_SOL_KLEND_LST_ARB:
        return BOT_SOL_JITO
    if c == "sui" or tc == TRIGGER_SUI_HOT_POTATO_ARB:
        return BOT_SUI_MEV
    if tc == TRIGGER_FLUID_TICK_LIQ or "univ4" in venue_blob or "fluid" in venue_blob:
        return BOT_UNIV4_FLUID
    if c == "hyperevm":
        if tc in (TRIGGER_COMPOUND_ABSORB_BUY, TRIGGER_SKY_DUTCH_SNIPE):
            return BOT_KEEPERS_EVM
        return BOT_MEV_V3
    if tc in (TRIGGER_COMPOUND_ABSORB_BUY, TRIGGER_SKY_DUTCH_SNIPE, TRIGGER_ORACLE_PUSH_LIQ):
        return BOT_KEEPERS_EVM
    if tc in (TRIGGER_DEPEG_PSM_CURVE, TRIGGER_MORPHO_PRELIQ):
        return BOT_EVM_HIDDEN_EDGES
    return BOT_EVM_HIDDEN_EDGES


# ---------------------------------------------------------------------------
# 1. Confirmed Flashloan Transaction Classifier & Profit Extractor
# ---------------------------------------------------------------------------


def _parse_token_prices(record: Mapping[str, Any]) -> dict[str, Decimal]:
    raw_prices = record.get("token_prices_usd")
    if raw_prices is None:
        return {}
    if not isinstance(raw_prices, Mapping):
        raise FlashloanRadarInputError("invalid_token_prices", "'token_prices_usd' must be a mapping", field="token_prices_usd")
    out: dict[str, Decimal] = {}
    for sym, price in raw_prices.items():
        key = _non_empty_str(sym, "token_prices_usd.key").upper()
        out[key] = _to_decimal(price, f"token_prices_usd.{key}", allow_zero=False, allow_negative=False)
    return out


def _normalize_flash_provider_name(raw_name: str) -> str:
    low = raw_name.strip().lower().replace("-", "_").replace(" ", "_")
    if "aave" in low:
        return "aave_v3"
    if "balancer" in low:
        return "balancer_vault"
    if "morpho" in low:
        return "morpho"
    if "univ4" in low or "uniswap_v4" in low or low == "unlock":
        return "univ4_unlock"
    if "fluid" in low:
        return "fluid"
    if "hyperlend" in low:
        return "hyperlend"
    if "kamino" in low or "klend" in low:
        return "kamino_klend"
    if "deepbook" in low:
        return "deepbook_v3"
    if "cetus" in low:
        return "cetus_flash"
    if "scallop" in low:
        return "scallop_flash"
    if "navi" in low:
        return "navi_flash"
    if "sky" in low or "dss" in low or "maker" in low:
        return "maker_dss_flash"
    return low or "unknown_flash_provider"


def _extract_logs_accounting(
    record: Mapping[str, Any],
    *,
    chain: str,
    executor_set: frozenset[str],
    token_prices: Mapping[str, Decimal],
) -> tuple[
    list[str],
    Decimal | None,
    Decimal | None,
    list[str],
    list[str],
    list[str],
    list[str],
    set[str],
]:
    """Extract flashloan fees, ERC-20 net deltas, and touched entities from confirmed logs."""
    raw_logs = record.get("logs")
    if raw_logs is None:
        return [], None, None, [], [], [], [], set()
    if not isinstance(raw_logs, Sequence) or isinstance(raw_logs, (str, bytes)):
        raise FlashloanRadarInputError("invalid_logs", "'logs' must be a sequence of event dicts", field="logs")

    providers: list[str] = []
    venues: list[str] = []
    pools: list[str] = []
    vaults: list[str] = []
    tokens: list[str] = []
    event_tags: set[str] = set()

    flash_fee_accum = _ZERO
    has_flash_event = False
    erc20_net_by_token: dict[str, Decimal] = {}
    has_transfer_event = False

    with localcontext(_CTX):
        for idx, entry in enumerate(raw_logs):
            if not isinstance(entry, Mapping):
                raise FlashloanRadarInputError("invalid_log_entry", f"Log[{idx}] must be a mapping", field=f"logs[{idx}]")
            ev_raw = _non_empty_str(entry.get("event") or entry.get("event_name") or "Log", f"logs[{idx}].event")
            ev_low = ev_raw.lower().replace("-", "_").replace(" ", "_")
            event_tags.add(ev_low)

            if entry.get("venue"):
                venues.append(_non_empty_str(entry["venue"], f"logs[{idx}].venue"))
            if entry.get("pool"):
                pools.append(_canonical_entity_id(_non_empty_str(entry["pool"], f"logs[{idx}].pool"), chain=chain))
            if entry.get("vault"):
                vaults.append(_canonical_entity_id(_non_empty_str(entry["vault"], f"logs[{idx}].vault"), chain=chain))
            if entry.get("token"):
                tokens.append(_non_empty_str(entry["token"], f"logs[{idx}].token").upper())

            is_flash = (
                "flashloan" in ev_low
                or "flash_loan" in ev_low
                or ev_low in ("univ4_unlock", "univ4unlock", "unlock")
            )
            if is_flash:
                has_flash_event = True
                prov_hint = str(entry.get("provider") or entry.get("protocol") or ev_raw)
                prov = _normalize_flash_provider_name(prov_hint)
                providers.append(prov)
                if "fee_usd" in entry and entry["fee_usd"] is not None:
                    flash_fee_accum += _to_decimal(entry["fee_usd"], f"logs[{idx}].fee_usd")
                elif "fee_amount" in entry and entry["fee_amount"] is not None:
                    tok = _non_empty_str(entry.get("token"), f"logs[{idx}].token").upper()
                    if tok not in token_prices:
                        raise FlashloanRadarInputError(
                            "missing_token_price",
                            f"Missing USD price for flashloan token '{tok}'",
                            field="token_prices_usd",
                        )
                    fee_amt = _to_decimal(entry["fee_amount"], f"logs[{idx}].fee_amount")
                    flash_fee_accum += fee_amt * token_prices[tok]
                elif "principal_usd" in entry and entry["principal_usd"] is not None:
                    p_usd = _to_decimal(entry["principal_usd"], f"logs[{idx}].principal_usd")
                    fee_bps = (
                        _to_decimal(entry["fee_bps"], f"logs[{idx}].fee_bps")
                        if entry.get("fee_bps") is not None
                        else DEFAULT_FLASH_PROVIDER_FEE_BPS.get(prov, _ZERO)
                    )
                    flash_fee_accum += (p_usd * fee_bps) / _BPS
                elif "amount" in entry and entry.get("token") is not None:
                    tok = _non_empty_str(entry["token"], f"logs[{idx}].token").upper()
                    if tok in token_prices:
                        amt = _to_decimal(entry["amount"], f"logs[{idx}].amount")
                        fee_bps = (
                            _to_decimal(entry["fee_bps"], f"logs[{idx}].fee_bps")
                            if entry.get("fee_bps") is not None
                            else DEFAULT_FLASH_PROVIDER_FEE_BPS.get(prov, _ZERO)
                        )
                        flash_fee_accum += (amt * token_prices[tok] * fee_bps) / _BPS

            if ev_low in ("transfer", "erc20_transfer", "erc_20_transfer"):
                has_transfer_event = True
                tok = _non_empty_str(entry.get("token"), f"logs[{idx}].token").upper()
                tokens.append(tok)
                frm = _canonical_entity_id(_non_empty_str(entry.get("from"), f"logs[{idx}].from"), chain=chain)
                to = _canonical_entity_id(_non_empty_str(entry.get("to"), f"logs[{idx}].to"), chain=chain)
                if "amount" in entry and entry["amount"] is not None:
                    amt = _to_decimal(entry["amount"], f"logs[{idx}].amount")
                elif "raw_amount" in entry and entry["raw_amount"] is not None:
                    decs = _to_int(entry.get("decimals", 18), f"logs[{idx}].decimals")
                    if decs > 36:
                        raise FlashloanRadarInputError("invalid_decimals", f"Excessive decimals {decs}", field="decimals")
                    raw_amt = _to_decimal(entry["raw_amount"], f"logs[{idx}].raw_amount")
                    amt = raw_amt / (_D(10) ** decs)
                else:
                    raise FlashloanRadarInputError(
                        "missing_transfer_amount",
                        f"Transfer log[{idx}] requires 'amount' or 'raw_amount'",
                        field=f"logs[{idx}].amount",
                    )

                frm_in = frm in executor_set
                to_in = to in executor_set
                if to_in and not frm_in:
                    erc20_net_by_token[tok] = erc20_net_by_token.get(tok, _ZERO) + amt
                elif frm_in and not to_in:
                    erc20_net_by_token[tok] = erc20_net_by_token.get(tok, _ZERO) - amt

        net_erc20_usd: Decimal | None = None
        if has_transfer_event:
            total_delta = _ZERO
            for tok, delta_amt in erc20_net_by_token.items():
                if delta_amt == _ZERO:
                    continue
                if tok not in token_prices:
                    raise FlashloanRadarInputError(
                        "missing_token_price",
                        f"Missing USD price for Transfer token '{tok}'",
                        field="token_prices_usd",
                    )
                total_delta += delta_amt * token_prices[tok]
            net_erc20_usd = total_delta

    return (
        providers,
        flash_fee_accum if has_flash_event else None,
        net_erc20_usd,
        venues,
        pools,
        vaults,
        tokens,
        event_tags,
    )


def _classify_trigger_and_legality(
    record: Mapping[str, Any],
    *,
    chain: str,
    tx_index: int,
    inclusion_lag_blocks: int,
    event_tags: set[str],
    venues_touched: Sequence[str],
) -> tuple[str, bool, str | None]:
    """Classify confirmed transaction into a clean trigger class or predatory exclusion."""
    raw_tc = str(record.get("trigger_class") or "").strip().upper()
    bundle_pattern = str(record.get("bundle_pattern") or "").strip().lower()

    is_sandwich_flag = record.get("is_sandwich") is True
    has_sandwich_pair = bool(record.get("frontrun_tx_id") or record.get("frontrun_tx_hash")) and bool(
        record.get("victim_tx_id") or record.get("victim_tx_hash")
    )
    victim_idx_raw = record.get("victim_tx_index")
    frontrun_idx_raw = record.get("frontrun_tx_index")
    has_bracket_indices = False
    if victim_idx_raw is not None and frontrun_idx_raw is not None:
        v_idx = _to_int(victim_idx_raw, "victim_tx_index")
        f_idx = _to_int(frontrun_idx_raw, "frontrun_tx_index")
        if f_idx < v_idx < tx_index:
            has_bracket_indices = True

    if (
        raw_tc in (TRIGGER_FRONT_BACK_SANDWICH, "SANDWICH", "MEV_SANDWICH")
        or "sandwich" in bundle_pattern
        or is_sandwich_flag
        or has_sandwich_pair
        or has_bracket_indices
    ):
        return TRIGGER_FRONT_BACK_SANDWICH, False, PREDATORY_SANDWICH_EXCLUDED_REASON

    if record.get("is_generalized_calldata_copy") is True or raw_tc == TRIGGER_GENERALIZED_CALLDATA_COPY:
        return TRIGGER_GENERALIZED_CALLDATA_COPY, False, CALLDATA_COPY_EXCLUDED_REASON

    trigger_tx_idx_raw = record.get("trigger_tx_index")
    if inclusion_lag_blocks == 0 and trigger_tx_idx_raw is not None:
        trig_idx = _to_int(trigger_tx_idx_raw, "trigger_tx_index")
        if tx_index < trig_idx:
            return TRIGGER_MEMPOOL_FRONTRUN, False, MEMPOOL_FRONTRUN_EXCLUDED_REASON

    if record.get("is_frontrun") is True or raw_tc in (TRIGGER_MEMPOOL_FRONTRUN, "FRONTRUN"):
        return TRIGGER_MEMPOOL_FRONTRUN, False, MEMPOOL_FRONTRUN_EXCLUDED_REASON

    if raw_tc:
        if raw_tc not in _CLEAN_TRIGGER_SET:
            raise FlashloanRadarInputError(
                "unsupported_trigger_class",
                f"Unknown or unsupported trigger_class '{raw_tc}'",
                field="trigger_class",
            )
        return raw_tc, True, None

    venue_low = " ".join(v.lower() for v in venues_touched)
    if chain == "solana":
        return TRIGGER_SOL_KLEND_LST_ARB, True, None
    if chain == "sui":
        return TRIGGER_SUI_HOT_POTATO_ARB, True, None
    if any("fluid" in t for t in event_tags) or ("fluid" in venue_low and any("liq" in t for t in event_tags)):
        return TRIGGER_FLUID_TICK_LIQ, True, None
    if any("preliq" in t or "pre_liquidate" in t for t in event_tags):
        return TRIGGER_MORPHO_PRELIQ, True, None
    if any("absorb" in t or "buy_collateral" in t or "buycollateral" in t for t in event_tags):
        return TRIGGER_COMPOUND_ABSORB_BUY, True, None
    if any("bark" in t or "clipper" in t or "spotter" in t for t in event_tags):
        return TRIGGER_SKY_DUTCH_SNIPE, True, None
    if any("answer_updated" in t or "answerupdated" in t or "oracle" in t or "price_updated" in t for t in event_tags) and any(
        "liq" in t for t in event_tags
    ):
        return TRIGGER_ORACLE_PUSH_LIQ, True, None
    if "psm" in venue_low or "curve" in venue_low or any("psm" in t or "token_exchange" in t for t in event_tags):
        return TRIGGER_DEPEG_PSM_CURVE, True, None
    if record.get("trigger_tx_id") or record.get("trigger_tx_hash") or record.get("trigger_block_number") is not None:
        return TRIGGER_WHALE_SWAP_BACKRUN, True, None
    return TRIGGER_CROSS_DEX_MULTIHOP, True, None


def _dedup_preserve(items: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for x in items:
        s = x.strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return tuple(out)


def analyze_confirmed_flashloan_tx(record: Mapping[str, Any]) -> AnalyzedFlashloanTx:
    """Classify a confirmed block flashloan transaction and compute exact Decimal PnL & bid share.

    Supports EVM receipts/logs (Aave V3, Balancer Vault, Morpho, UniV4 Unlock, ERC-20 Transfers,
    ``gasUsed * effectiveGasPrice`` + coinbase/builder tip), Solana confirmed Jito flashloan
    bundles, and Sui confirmed PTB hot-potato flashloan transactions.
    """
    if not isinstance(record, Mapping):
        raise FlashloanRadarInputError("invalid_record", "Transaction record must be a mapping")
    _enforce_zero_trust_payload(record)

    chain = _non_empty_str(record.get("chain"), "chain").lower()
    if chain not in SUPPORTED_CHAINS:
        raise FlashloanRadarInputError("unsupported_chain", f"Unsupported chain '{chain}'", field="chain")

    tx_id = _non_empty_str(record.get("tx_id") or record.get("tx_hash") or record.get("signature") or record.get("digest"), "tx_id")
    block_number = _to_int(record.get("block_number", record.get("slot", record.get("checkpoint"))), "block_number")
    tx_index = _to_int(record.get("tx_index", 0), "tx_index")
    timestamp_ms = _to_int(record.get("timestamp_ms"), "timestamp_ms", allow_zero=False)
    if timestamp_ms > _MAX_EPOCH_MS:
        raise FlashloanRadarInputError("invalid_timestamp_ms", "timestamp_ms exceeds epoch bound", field="timestamp_ms")

    raw_wallet = _non_empty_str(record.get("searcher_wallet") or record.get("sender") or record.get("signer_address"), "searcher_wallet")
    canon_wallet = _canonical_entity_id(raw_wallet, chain=chain)
    wallet_fp = _fingerprint_12(canon_wallet)
    masked_wallet = mask_address(canon_wallet)

    exec_addrs = {canon_wallet}
    if record.get("executor_contract"):
        exec_addrs.add(_canonical_entity_id(_non_empty_str(record["executor_contract"], "executor_contract"), chain=chain))

    # Inclusion lag blocks validation
    trig_block_raw = record.get("trigger_block_number")
    explicit_lag_raw = record.get("inclusion_lag_blocks")
    if trig_block_raw is not None:
        trig_block = _to_int(trig_block_raw, "trigger_block_number")
        if block_number < trig_block:
            raise FlashloanRadarInputError(
                "corrupt_block_order",
                f"block_number ({block_number}) < trigger_block_number ({trig_block})",
                field="trigger_block_number",
            )
        computed_lag = block_number - trig_block
        if explicit_lag_raw is not None:
            explicit_lag = _to_int(explicit_lag_raw, "inclusion_lag_blocks")
            if explicit_lag != computed_lag:
                raise FlashloanRadarInputError(
                    "inconsistent_inclusion_lag",
                    f"inclusion_lag_blocks ({explicit_lag}) != block_number - trigger_block_number ({computed_lag})",
                    field="inclusion_lag_blocks",
                )
        inclusion_lag_blocks = computed_lag
    elif explicit_lag_raw is not None:
        inclusion_lag_blocks = _to_int(explicit_lag_raw, "inclusion_lag_blocks")
    else:
        inclusion_lag_blocks = 0

    token_prices = _parse_token_prices(record)
    native_price_usd = (
        _to_decimal(record["native_token_price_usd"], "native_token_price_usd", allow_zero=False)
        if record.get("native_token_price_usd") is not None
        else DEFAULT_CHAIN_NATIVE_PRICE_USD[chain]
    )

    (
        log_providers,
        log_flash_fee_usd,
        log_net_erc20_usd,
        log_venues,
        log_pools,
        log_vaults,
        log_tokens,
        event_tags,
    ) = _extract_logs_accounting(
        record,
        chain=chain,
        executor_set=frozenset(exec_addrs),
        token_prices=token_prices,
    )

    # Flashloan providers (EVM / Solana instruction / Sui package)
    raw_providers: list[str] = list(log_providers)
    if record.get("flash_providers"):
        fp_seq = record["flash_providers"]
        if not isinstance(fp_seq, Sequence) or isinstance(fp_seq, (str, bytes)):
            raise FlashloanRadarInputError("invalid_flash_providers", "'flash_providers' must be a sequence")
        raw_providers.extend(_normalize_flash_provider_name(_non_empty_str(p, "flash_provider")) for p in fp_seq)
    for single_key in ("flash_provider", "flashloan_instruction", "flashloan_package"):
        if record.get(single_key):
            raw_providers.append(_normalize_flash_provider_name(_non_empty_str(record[single_key], single_key)))
    flash_providers = _dedup_preserve(raw_providers) or ("unknown_flash_provider",)

    with localcontext(_CTX):
        # Flash fee USD
        if record.get("flash_fee_usd") is not None:
            flash_fee_usd = _to_decimal(record["flash_fee_usd"], "flash_fee_usd")
        elif log_flash_fee_usd is not None:
            flash_fee_usd = log_flash_fee_usd
        elif record.get("flash_principal_usd") is not None:
            principal_usd = _to_decimal(record["flash_principal_usd"], "flash_principal_usd")
            fee_bps = (
                _to_decimal(record["flash_fee_bps"], "flash_fee_bps")
                if record.get("flash_fee_bps") is not None
                else DEFAULT_FLASH_PROVIDER_FEE_BPS.get(flash_providers[0], _ZERO)
            )
            flash_fee_usd = (principal_usd * fee_bps) / _BPS
        else:
            flash_fee_usd = _ZERO

        # Gross profit USD (from explicit field, realized net token delta + flash_fee, or ERC-20 Transfer logs)
        explicit_gross = (
            _to_decimal(record["gross_profit_usd"], "gross_profit_usd")
            if record.get("gross_profit_usd") is not None
            else None
        )
        delta_after_flash_fee = (
            _to_decimal(record["net_balance_delta_usd"], "net_balance_delta_usd")
            if record.get("net_balance_delta_usd") is not None
            else log_net_erc20_usd
        )

        if explicit_gross is not None and delta_after_flash_fee is not None:
            implied_gross = delta_after_flash_fee + flash_fee_usd
            if abs(explicit_gross - implied_gross) > _D("0.01"):
                raise FlashloanRadarInputError(
                    "inconsistent_profit_accounting",
                    "gross_profit_usd disagrees with net_balance_delta_usd + flash_fee_usd",
                    field="gross_profit_usd",
                )
            gross_profit_usd = explicit_gross
        elif explicit_gross is not None:
            gross_profit_usd = explicit_gross
        elif delta_after_flash_fee is not None:
            gross_profit_usd = delta_after_flash_fee + flash_fee_usd
            if gross_profit_usd < _ZERO:
                raise FlashloanRadarInputError(
                    "negative_gross_profit",
                    "Derived gross_profit_usd is negative",
                    field="gross_profit_usd",
                )
        else:
            raise FlashloanRadarInputError(
                "missing_profit_telemetry",
                "Provide 'gross_profit_usd', 'net_balance_delta_usd', or ERC-20 'Transfer' logs",
                field="gross_profit_usd",
            )

        # Gas & builder/validator tip accounting across EVM, Solana (Jito), and Sui (MIST/Shio)
        gas_used = (
            _to_int(record["gas_used"], "gas_used", allow_zero=False)
            if record.get("gas_used") is not None
            else (DEFAULT_EVM_FLASHLOAN_GAS_USED if chain in EVM_CHAINS else 0)
        )

        if record.get("base_gas_usd") is not None:
            base_gas_usd = _to_decimal(record["base_gas_usd"], "base_gas_usd")
        elif chain in EVM_CHAINS and record.get("effective_gas_price_wei") is not None:
            eff_wei = _to_decimal(record["effective_gas_price_wei"], "effective_gas_price_wei")
            if record.get("base_fee_per_gas_wei") is not None:
                base_wei = _to_decimal(record["base_fee_per_gas_wei"], "base_fee_per_gas_wei")
                if eff_wei < base_wei:
                    raise FlashloanRadarInputError(
                        "corrupt_gas_prices",
                        "effective_gas_price_wei < base_fee_per_gas_wei",
                        field="effective_gas_price_wei",
                    )
                base_gas_usd = (_D(gas_used) * base_wei / _WEI_PER_ETH) * native_price_usd
            else:
                base_gas_usd = (_D(gas_used) * eff_wei / _WEI_PER_ETH) * native_price_usd
        elif chain == "solana" and record.get("base_fee_lamports") is not None:
            lamports = _to_decimal(record["base_fee_lamports"], "base_fee_lamports")
            base_gas_usd = (lamports / _LAMPORTS_PER_SOL) * native_price_usd
        elif chain == "sui" and record.get("gas_used_mist") is not None:
            mist = _to_decimal(record["gas_used_mist"], "gas_used_mist")
            base_gas_usd = (mist / _MIST_PER_SUI) * native_price_usd
        else:
            raise FlashloanRadarInputError(
                "missing_base_gas",
                "Provide 'base_gas_usd' or chain native gas receipt fields",
                field="base_gas_usd",
            )

        if record.get("builder_tip_usd") is not None:
            builder_tip_usd = _to_decimal(record["builder_tip_usd"], "builder_tip_usd")
        else:
            tip_accum = _ZERO
            if chain in EVM_CHAINS:
                if record.get("effective_gas_price_wei") is not None and record.get("base_fee_per_gas_wei") is not None:
                    eff_wei = _to_decimal(record["effective_gas_price_wei"], "effective_gas_price_wei")
                    base_wei = _to_decimal(record["base_fee_per_gas_wei"], "base_fee_per_gas_wei")
                    tip_accum += (_D(gas_used) * (eff_wei - base_wei) / _WEI_PER_ETH) * native_price_usd
                if record.get("coinbase_tip_wei") is not None:
                    cb_wei = _to_decimal(record["coinbase_tip_wei"], "coinbase_tip_wei")
                    tip_accum += (cb_wei / _WEI_PER_ETH) * native_price_usd
                if record.get("coinbase_tip_usd") is not None:
                    tip_accum += _to_decimal(record["coinbase_tip_usd"], "coinbase_tip_usd")
            elif chain == "solana" and record.get("jito_tip_lamports") is not None:
                jito_lamports = _to_decimal(record["jito_tip_lamports"], "jito_tip_lamports")
                tip_accum += (jito_lamports / _LAMPORTS_PER_SOL) * native_price_usd
            elif chain == "sui" and record.get("sui_tip_mist") is not None:
                sui_mist = _to_decimal(record["sui_tip_mist"], "sui_tip_mist")
                tip_accum += (sui_mist / _MIST_PER_SUI) * native_price_usd
            builder_tip_usd = tip_accum

        pre_tip_surplus_usd = gross_profit_usd - flash_fee_usd - base_gas_usd
        net_profit_usd = pre_tip_surplus_usd - builder_tip_usd

        if pre_tip_surplus_usd > _ZERO:
            observed_bid_share_bps = (builder_tip_usd / pre_tip_surplus_usd) * _BPS
        elif builder_tip_usd == _ZERO:
            observed_bid_share_bps = _ZERO
        else:
            observed_bid_share_bps = _BPS

    # Touched venues, pools, vaults, tokens + human-readable labels
    def _str_list(field_name: str, *, canonical_addr: bool = False, upper: bool = False) -> list[str]:
        raw_seq = record.get(field_name)
        if raw_seq is None:
            return []
        if not isinstance(raw_seq, Sequence) or isinstance(raw_seq, (str, bytes)):
            raise FlashloanRadarInputError("invalid_sequence", f"'{field_name}' must be a sequence", field=field_name)
        res: list[str] = []
        for idx, item in enumerate(raw_seq):
            val = _non_empty_str(item, f"{field_name}[{idx}]")
            if canonical_addr:
                val = _canonical_entity_id(val, chain=chain)
            elif upper:
                val = val.upper()
            res.append(val)
        return res

    venues_touched = _dedup_preserve([*_str_list("venues_touched"), *log_venues])
    pools_touched = _dedup_preserve([*_str_list("pools_touched", canonical_addr=True), *log_pools])
    vaults_touched = _dedup_preserve([*_str_list("vaults_touched", canonical_addr=True), *log_vaults])
    tokens_touched = _dedup_preserve([*_str_list("tokens_touched", upper=True), *log_tokens])

    pool_labels: dict[str, str] = {}
    if isinstance(record.get("pool_labels"), Mapping):
        for k, v in record["pool_labels"].items():
            pool_labels[_canonical_entity_id(_non_empty_str(k, "pool_labels.key"), chain=chain)] = _non_empty_str(
                v, "pool_labels.val"
            )
    vault_labels: dict[str, str] = {}
    if isinstance(record.get("vault_labels"), Mapping):
        for k, v in record["vault_labels"].items():
            vault_labels[_canonical_entity_id(_non_empty_str(k, "vault_labels.key"), chain=chain)] = _non_empty_str(
                v, "vault_labels.val"
            )

    trigger_class, is_clean_legal, excluded_reason = _classify_trigger_and_legality(
        record,
        chain=chain,
        tx_index=tx_index,
        inclusion_lag_blocks=inclusion_lag_blocks,
        event_tags=event_tags,
        venues_touched=venues_touched,
    )

    return AnalyzedFlashloanTx(
        tx_id=tx_id,
        tx_id_masked=mask_address(tx_id),
        chain=chain,
        block_number=block_number,
        tx_index=tx_index,
        timestamp_ms=timestamp_ms,
        searcher_wallet=masked_wallet,
        wallet_fingerprint=wallet_fp,
        flash_providers=flash_providers,
        gross_profit_usd=gross_profit_usd,
        flash_fee_usd=flash_fee_usd,
        base_gas_usd=base_gas_usd,
        builder_tip_usd=builder_tip_usd,
        pre_tip_surplus_usd=pre_tip_surplus_usd,
        net_profit_usd=net_profit_usd,
        observed_bid_share_bps=observed_bid_share_bps,
        trigger_class=trigger_class,
        is_clean_legal=is_clean_legal,
        excluded_reason=excluded_reason,
        inclusion_lag_blocks=inclusion_lag_blocks,
        venues_touched=venues_touched,
        pools_touched=pools_touched,
        vaults_touched=vaults_touched,
        tokens_touched=tokens_touched,
        pool_labels=pool_labels,
        vault_labels=vault_labels,
        gas_used=gas_used,
        native_token_price_usd=native_price_usd,
    )


# ---------------------------------------------------------------------------
# 2. Quantiles & Competitive Bid-Share Calibrator
# ---------------------------------------------------------------------------


def _exact_quantile(sorted_vals: Sequence[Decimal], q: Decimal) -> Decimal:
    """Exact linear-interpolated quantile over an ascending sequence of Decimals."""
    n = len(sorted_vals)
    if n == 0:
        return _ZERO
    if n == 1:
        return sorted_vals[0]
    with localcontext(_CTX):
        pos = q * _D(n - 1)
        idx = int(pos.to_integral_value(rounding=ROUND_DOWN))
        frac = pos - _D(idx)
        nxt = min(idx + 1, n - 1)
        return sorted_vals[idx] + frac * (sorted_vals[nxt] - sorted_vals[idx])


def compute_calibrated_bid_usd(
    pre_tip_surplus_usd: Numeric,
    profile: CompetitiveBidProfile,
) -> BidExecutionQuote:
    """Compute an exact profit-preserving builder tip from a ``CompetitiveBidProfile``.

    Strictly enforces both ``effective_bid_share_bps <= profile.max_bid_share_bps`` AND
    ``net_profit_if_won_usd >= profile.min_net_profit_usd > 0``.
    """
    surplus = _to_decimal(pre_tip_surplus_usd, "pre_tip_surplus_usd")
    with localcontext(_CTX):
        if surplus <= profile.min_net_profit_usd:
            return BidExecutionQuote(
                should_bid=False,
                reason="SURPLUS_BELOW_MIN_NET_PROFIT",
                pre_tip_surplus_usd=surplus,
                bid_usd=_ZERO,
                net_profit_if_won_usd=_ZERO,
                effective_bid_share_bps=_ZERO,
            )
        max_affordable_bid = surplus - profile.min_net_profit_usd
        capped_share_bps = min(profile.recommended_bid_share_bps, profile.max_bid_share_bps)
        desired_bid = (surplus * capped_share_bps) / _BPS
        bid_usd = min(desired_bid, max_affordable_bid)
        net_if_won = surplus - bid_usd
        eff_bps = (bid_usd / surplus) * _BPS
        return BidExecutionQuote(
            should_bid=True,
            reason="CALIBRATED_PROFIT_SHARE_BID",
            pre_tip_surplus_usd=surplus,
            bid_usd=bid_usd,
            net_profit_if_won_usd=net_if_won,
            effective_bid_share_bps=eff_bps,
        )


def _static_2gwei_tip_usd(tx: AnalyzedFlashloanTx, static_priority_gwei_cap: Decimal) -> Decimal:
    with localcontext(_CTX):
        if tx.chain in EVM_CHAINS:
            gas_units = _D(tx.gas_used if tx.gas_used > 0 else DEFAULT_EVM_FLASHLOAN_GAS_USED)
            return gas_units * static_priority_gwei_cap * _GWEI_IN_ETH * tx.native_token_price_usd
        if tx.chain == "solana":
            # Static low lamport cap twin (10,000 lamports)
            return (_D("10000") / _LAMPORTS_PER_SOL) * tx.native_token_price_usd
        return (_D("1000000") / _MIST_PER_SUI) * tx.native_token_price_usd


def _simulate_share_policy(
    txs: Sequence[AnalyzedFlashloanTx],
    *,
    share_bps: Decimal,
    max_bid_share_bps: Decimal,
    min_net_profit_usd: Decimal,
    outbid_cushion_bps: Decimal,
) -> tuple[int, Decimal]:
    """Counterfactual replay for a profit-share policy bounded by ``min_net_profit_usd > 0``."""
    wins = 0
    net_captured = _ZERO
    capped_bps = min(share_bps, max_bid_share_bps)
    with localcontext(_CTX):
        for tx in txs:
            surplus = tx.pre_tip_surplus_usd
            if surplus <= min_net_profit_usd:
                continue
            max_affordable = surplus - min_net_profit_usd
            our_tip = min((surplus * capped_bps) / _BPS, max_affordable)
            our_eff_bps = (our_tip / surplus) * _BPS
            # Same-block rival requires strict outbid; lagged rival (>=1 block) is beaten in block 0
            # once we post a credible block-0 priority share (>= min(1000 bps, max_bid_share_bps)) or beat their tip.
            if tx.inclusion_lag_blocks >= 1:
                won = our_eff_bps >= min(_D("1000"), max_bid_share_bps) or our_tip > tx.builder_tip_usd
            else:
                won = our_eff_bps >= (tx.observed_bid_share_bps + outbid_cushion_bps)
            if won:
                wins += 1
                net_captured += surplus - our_tip
    return wins, net_captured


def _simulate_static_2gwei_policy(
    txs: Sequence[AnalyzedFlashloanTx],
    *,
    static_priority_gwei_cap: Decimal,
    min_net_profit_usd: Decimal,
    outbid_cushion_bps: Decimal,
) -> tuple[int, Decimal]:
    """Counterfactual replay for a legacy static 2-gwei priority cap."""
    wins = 0
    net_captured = _ZERO
    with localcontext(_CTX):
        for tx in txs:
            surplus = tx.pre_tip_surplus_usd
            if surplus <= min_net_profit_usd:
                continue
            our_tip = min(_static_2gwei_tip_usd(tx, static_priority_gwei_cap), surplus - min_net_profit_usd)
            our_eff_bps = (our_tip / surplus) * _BPS
            required_bps = tx.observed_bid_share_bps + (
                _ZERO if tx.inclusion_lag_blocks >= 1 else outbid_cushion_bps
            )
            if our_eff_bps >= required_bps and our_tip > _ZERO:
                wins += 1
                net_captured += surplus - our_tip
    return wins, net_captured


def calibrate_competitive_bid_profile(
    transactions: Sequence[AnalyzedFlashloanTx | Mapping[str, Any]],
    *,
    max_bid_share_bps: Numeric = _D("9000"),
    min_net_profit_usd: Numeric = _D("10"),
    outbid_cushion_bps: Numeric = _D("25"),
    static_priority_gwei_cap: Numeric = _D("2"),
) -> tuple[CompetitiveBidProfile, ...]:
    """Calibrate deterministic Nash/profit-share bid bands per ``(chain, trigger_class)``.

    - Strictly excludes predatory/non-clean transactions (e.g., ``FRONT_BACK_SANDWICH``).
    - Bounds ``recommended_bid_share_bps <= max_bid_share_bps`` (default ``9000`` = 90%).
    - Enforces ``min_net_profit_usd > 0`` on every counterfactual bid.
    - Reports exact counterfactual capture gains vs static 50% and static 2-gwei caps.
    """
    max_bps = _to_decimal(max_bid_share_bps, "max_bid_share_bps", allow_zero=False)
    if max_bps > _BPS:
        raise FlashloanRadarInputError(
            "max_bid_share_exceeds_100pct",
            "max_bid_share_bps cannot exceed 10000",
            field="max_bid_share_bps",
        )
    min_net = _to_decimal(min_net_profit_usd, "min_net_profit_usd", allow_zero=False)
    cushion_bps = _to_decimal(outbid_cushion_bps, "outbid_cushion_bps")
    gwei_cap = _to_decimal(static_priority_gwei_cap, "static_priority_gwei_cap", allow_zero=False)

    analyzed = [
        tx if isinstance(tx, AnalyzedFlashloanTx) else analyze_confirmed_flashloan_tx(tx)
        for tx in transactions
    ]

    buckets: dict[tuple[str, str], list[AnalyzedFlashloanTx]] = {}
    for tx in analyzed:
        if not tx.is_clean_legal:
            continue
        if tx.pre_tip_surplus_usd <= _ZERO or tx.net_profit_usd < _ZERO or tx.observed_bid_share_bps > _BPS:
            continue
        buckets.setdefault((tx.chain, tx.trigger_class), []).append(tx)

    profiles: list[CompetitiveBidProfile] = []
    with localcontext(_CTX):
        for (chain, trigger_class) in sorted(buckets):
            group = buckets[(chain, trigger_class)]
            shares_sorted = sorted(tx.observed_bid_share_bps for tx in group)
            p50 = _exact_quantile(shares_sorted, _D("0.50"))
            p75 = _exact_quantile(shares_sorted, _D("0.75"))
            p90 = _exact_quantile(shares_sorted, _D("0.90"))

            same_block_wallets = {tx.wallet_fingerprint for tx in group if tx.inclusion_lag_blocks == 0}
            k_rivals = len(same_block_wallets)
            if k_rivals == 0:
                # All rivals were >=1 block late: speed wins in block 0 at modest priority floor
                bayes_nash_bps = min(_D("1500"), max_bps)
            else:
                # Symmetric IPV first-price equilibrium share K / (K + 1)
                bayes_nash_bps = min((_D(k_rivals) / _D(k_rivals + 1)) * _BPS, max_bps)

            # Candidate knots: grid + quantiles + exact minimal outbid knots + Bayes-Nash anchor
            candidates: set[Decimal] = {
                min(_D(step), max_bps) for step in range(500, 9501, 250) if _D(step) <= max_bps
            }
            candidates.add(max_bps)
            candidates.add(bayes_nash_bps.quantize(_BPS_QUANT, rounding=ROUND_HALF_EVEN))
            for q_val in (p50, p75, p90):
                candidates.add(min((q_val + cushion_bps).quantize(_BPS_QUANT, rounding=ROUND_CEILING), max_bps))
            for tx in group:
                knot = min((tx.observed_bid_share_bps + cushion_bps).quantize(_BPS_QUANT, rounding=ROUND_CEILING), max_bps)
                if knot > _ZERO:
                    candidates.add(knot)

            best_share = min(max(p75 + cushion_bps, bayes_nash_bps), max_bps)
            best_wins = -1
            best_net = _D("-1")

            # Deterministic evaluation sorted ascending so ties pick the lowest (highest-margin) bid share
            for cand in sorted(c for c in candidates if _ZERO < c <= max_bps):
                wins, net_usd = _simulate_share_policy(
                    group,
                    share_bps=cand,
                    max_bid_share_bps=max_bps,
                    min_net_profit_usd=min_net,
                    outbid_cushion_bps=cushion_bps,
                )
                if net_usd > best_net:
                    best_net = net_usd
                    best_wins = wins
                    best_share = cand

            # Blend single-sample buckets smoothly with p75/Bayes-Nash floor while preserving max net profit
            if len(group) == 1 and k_rivals >= 1:
                anchor = min(max(best_share, min(p75 + cushion_bps, max_bps)), max_bps)
                anchor_wins, anchor_net = _simulate_share_policy(
                    group,
                    share_bps=anchor,
                    max_bid_share_bps=max_bps,
                    min_net_profit_usd=min_net,
                    outbid_cushion_bps=cushion_bps,
                )
                if anchor_net >= best_net:
                    best_share = anchor
                    best_wins = anchor_wins
                    best_net = anchor_net

            s50_wins, s50_net = _simulate_share_policy(
                group,
                share_bps=min(_STATIC_50PCT_BPS, max_bps),
                max_bid_share_bps=max_bps,
                min_net_profit_usd=min_net,
                outbid_cushion_bps=cushion_bps,
            )
            gwei_wins, gwei_net = _simulate_static_2gwei_policy(
                group,
                static_priority_gwei_cap=gwei_cap,
                min_net_profit_usd=min_net,
                outbid_cushion_bps=cushion_bps,
            )

            all_venues = _dedup_preserve(v for tx in group for v in tx.venues_touched)
            all_pools = _dedup_preserve(p for tx in group for p in tx.pools_touched)
            all_vaults = _dedup_preserve(v for tx in group for v in tx.vaults_touched)
            bot = recommend_target_bot(chain, trigger_class, all_venues, all_pools, all_vaults)

            profiles.append(
                CompetitiveBidProfile(
                    chain=chain,
                    trigger_class=trigger_class,
                    target_bot=bot,
                    sample_count=len(group),
                    same_block_rival_wallets=k_rivals,
                    p50_bid_share_bps=p50,
                    p75_bid_share_bps=p75,
                    p90_bid_share_bps=p90,
                    bayes_nash_share_bps=bayes_nash_bps,
                    recommended_bid_share_bps=best_share,
                    max_bid_share_bps=max_bps,
                    min_net_profit_usd=min_net,
                    recommended_capture_count=max(best_wins, 0),
                    recommended_counterfactual_net_usd=max(best_net, _ZERO),
                    static_50pct_capture_count=s50_wins,
                    static_50pct_counterfactual_net_usd=s50_net,
                    static_2gwei_capture_count=gwei_wins,
                    static_2gwei_counterfactual_net_usd=gwei_net,
                    gain_vs_static_50pct_usd=max(best_net, _ZERO) - s50_net,
                    gain_vs_static_2gwei_usd=max(best_net, _ZERO) - gwei_net,
                )
            )

    return tuple(profiles)


# ---------------------------------------------------------------------------
# 3. Rival Searcher Leaderboard & Alpha Gap Finder
# ---------------------------------------------------------------------------


def _compute_report_sha256(payload_without_digest: Mapping[str, Any]) -> str:
    canonical_bytes = json.dumps(
        payload_without_digest,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(canonical_bytes).hexdigest()


def build_competitor_radar_report(
    transactions: Sequence[Mapping[str, Any] | AnalyzedFlashloanTx],
    *,
    now_ms: int,
    window_days: int = 7,
    our_known_pools: Iterable[str] = (),
    our_known_vaults: Iterable[str] = (),
    min_opportunity_usd: Numeric = _D("1000"),
    max_bid_share_bps: Numeric = _D("9000"),
    min_net_profit_usd: Numeric = _D("10"),
    outbid_cushion_bps: Numeric = _D("25"),
    static_priority_gwei_cap: Numeric = _D("2"),
) -> CompetitorRadarReport:
    """Aggregate confirmed flashloan txs into rival leaderboards, watchlist gaps, and bid profiles."""
    checked_now_ms = _to_int(now_ms, "now_ms", allow_zero=False)
    if checked_now_ms > _MAX_EPOCH_MS:
        raise FlashloanRadarInputError("invalid_now_ms", "now_ms exceeds epoch bound", field="now_ms")
    checked_days = _to_int(window_days, "window_days", allow_zero=False)
    min_opp_usd = _to_decimal(min_opportunity_usd, "min_opportunity_usd")
    max_bps = _to_decimal(max_bid_share_bps, "max_bid_share_bps", allow_zero=False)
    min_net = _to_decimal(min_net_profit_usd, "min_net_profit_usd", allow_zero=False)

    known_pool_set = {_canonical_entity_id(_non_empty_str(p, "our_known_pools")) for p in our_known_pools}
    known_vault_set = {_canonical_entity_id(_non_empty_str(v, "our_known_vaults")) for v in our_known_vaults}

    window_start_ms = max(0, checked_now_ms - checked_days * _DAY_MS)

    analyzed_all: list[AnalyzedFlashloanTx] = []
    for item in transactions:
        tx = item if isinstance(item, AnalyzedFlashloanTx) else analyze_confirmed_flashloan_tx(item)
        if tx.timestamp_ms > checked_now_ms:
            raise FlashloanRadarInputError(
                "future_timestamp_forbidden",
                f"Transaction {tx.tx_id_masked} timestamp_ms ({tx.timestamp_ms}) > now_ms ({checked_now_ms})",
                field="timestamp_ms",
            )
        analyzed_all.append(tx)

    in_window = [tx for tx in analyzed_all if tx.timestamp_ms >= window_start_ms]
    out_of_window_count = len(analyzed_all) - len(in_window)

    clean_txs = [tx for tx in in_window if tx.is_clean_legal]
    excluded_txs = [tx for tx in in_window if not tx.is_clean_legal]
    sandwich_count = sum(1 for tx in excluded_txs if tx.trigger_class == TRIGGER_FRONT_BACK_SANDWICH)

    with localcontext(_CTX):
        clean_total_gross = sum((tx.gross_profit_usd for tx in clean_txs), _ZERO)
        clean_total_surplus = sum((max(tx.pre_tip_surplus_usd, _ZERO) for tx in clean_txs), _ZERO)
        clean_total_net = sum((tx.net_profit_usd for tx in clean_txs), _ZERO)

        # --- Top Searcher Wallets (clean MEV only) ---
        by_wallet: dict[str, list[AnalyzedFlashloanTx]] = {}
        for tx in clean_txs:
            by_wallet.setdefault(tx.wallet_fingerprint, []).append(tx)

        searcher_rows: list[RivalSearcherSummary] = []
        for fp, w_txs in by_wallet.items():
            w_gross = sum((t.gross_profit_usd for t in w_txs), _ZERO)
            w_net = sum((t.net_profit_usd for t in w_txs), _ZERO)
            w_max = max((t.net_profit_usd for t in w_txs), default=_ZERO)
            whale_cnt = sum(1 for t in w_txs if t.net_profit_usd >= _D("10000") or t.pre_tip_surplus_usd >= _D("10000"))
            valid_shares = sorted(
                min(max(t.observed_bid_share_bps, _ZERO), _BPS) for t in w_txs if t.pre_tip_surplus_usd > _ZERO
            )
            med_bps = _exact_quantile(valid_shares, _D("0.50"))
            p90_bps = _exact_quantile(valid_shares, _D("0.90"))
            mean_lag = _D(sum(t.inclusion_lag_blocks for t in w_txs)) / _D(len(w_txs))
            slow_cnt = sum(1 for t in w_txs if t.inclusion_lag_blocks >= 1)

            venue_profits: dict[str, Decimal] = {}
            for t in w_txs:
                for v in t.venues_touched:
                    venue_profits[v] = venue_profits.get(v, _ZERO) + max(t.net_profit_usd, _ZERO)
            top_venues = tuple(
                v for v, _ in sorted(venue_profits.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
            )
            trig_classes = tuple(sorted({t.trigger_class for t in w_txs}))
            chains_used = tuple(sorted({t.chain for t in w_txs}))

            searcher_rows.append(
                RivalSearcherSummary(
                    searcher_wallet=w_txs[0].searcher_wallet,
                    wallet_fingerprint=fp,
                    clean_tx_count=len(w_txs),
                    whale_trade_count_10k_plus=whale_cnt,
                    total_gross_profit_usd=w_gross,
                    total_net_profit_usd=w_net,
                    max_single_trade_usd=w_max,
                    median_bid_share_bps=med_bps,
                    p90_bid_share_bps=p90_bps,
                    mean_inclusion_lag_blocks=mean_lag,
                    slow_tx_count=slow_cnt,
                    top_venues=top_venues,
                    trigger_classes=trig_classes,
                    chains=chains_used,
                )
            )

        searcher_rows.sort(
            key=lambda s: (-s.total_net_profit_usd, -s.max_single_trade_usd, s.wallet_fingerprint)
        )

        # --- Missing Pool / Vault Coverage Gap Finder (clean MEV only) ---
        gap_buckets: dict[tuple[str, str], list[AnalyzedFlashloanTx]] = {}
        gap_labels: dict[tuple[str, str], str] = {}
        for tx in clean_txs:
            if tx.net_profit_usd <= _ZERO and tx.pre_tip_surplus_usd <= _ZERO:
                continue
            for p in tx.pools_touched:
                if p not in known_pool_set:
                    gap_buckets.setdefault(("pool", p), []).append(tx)
                    if p in tx.pool_labels and ("pool", p) not in gap_labels:
                        gap_labels[("pool", p)] = tx.pool_labels[p]
            for v in tx.vaults_touched:
                if v not in known_vault_set:
                    gap_buckets.setdefault(("vault", v), []).append(tx)
                    if v in tx.vault_labels and ("vault", v) not in gap_labels:
                        gap_labels[("vault", v)] = tx.vault_labels[v]

        gap_rows: list[CoverageGap] = []
        for (kind, ident), g_txs in gap_buckets.items():
            missed_net = sum((max(t.net_profit_usd, _ZERO) for t in g_txs), _ZERO)
            missed_surplus = sum((max(t.pre_tip_surplus_usd, _ZERO) for t in g_txs), _ZERO)
            missed_gross = sum((t.gross_profit_usd for t in g_txs), _ZERO)
            max_single = max((max(t.net_profit_usd, _ZERO) for t in g_txs), default=_ZERO)
            if missed_net < min_opp_usd and missed_surplus < min_opp_usd:
                continue
            chain0 = g_txs[0].chain
            venues_all = _dedup_preserve(v for t in g_txs for v in t.venues_touched)
            venue0 = venues_all[0] if venues_all else chain0
            trigs = tuple(sorted({t.trigger_class for t in g_txs}))
            bot = recommend_target_bot(
                chain0,
                trigs[0],
                venues_all,
                (ident,) if kind == "pool" else (),
                (ident,) if kind == "vault" else (),
            )
            slow_cnt = sum(1 for t in g_txs if t.inclusion_lag_blocks >= 1)
            label = gap_labels.get((kind, ident)) or f"{venue0}:{mask_address(ident)}"
            gap_rows.append(
                CoverageGap(
                    entity_kind=kind,
                    identifier=ident,
                    identifier_masked=mask_address(ident),
                    identifier_fingerprint=_fingerprint_12(ident),
                    label=label,
                    chain=chain0,
                    venue=venue0,
                    target_bot=bot,
                    trigger_classes=trigs,
                    opportunity_count=len(g_txs),
                    slow_rival_count=slow_cnt,
                    missed_profit_usd=missed_net,
                    missed_surplus_usd=missed_surplus,
                    missed_gross_profit_usd=missed_gross,
                    max_single_opportunity_usd=max_single,
                )
            )

        gap_rows.sort(
            key=lambda g: (-g.missed_profit_usd, -g.missed_surplus_usd, g.entity_kind, g.identifier_fingerprint)
        )

        # --- Slow Rival Speed-Alpha Opportunities (lag >= 1 block, clean only) ---
        slow_rows: list[SlowRivalOpportunity] = []
        for tx in clean_txs:
            if tx.inclusion_lag_blocks >= 1 and tx.pre_tip_surplus_usd > _ZERO:
                bot = recommend_target_bot(
                    tx.chain,
                    tx.trigger_class,
                    tx.venues_touched,
                    tx.pools_touched,
                    tx.vaults_touched,
                )
                slow_rows.append(
                    SlowRivalOpportunity(
                        tx_id_masked=tx.tx_id_masked,
                        chain=tx.chain,
                        trigger_class=tx.trigger_class,
                        target_bot=bot,
                        searcher_wallet=tx.searcher_wallet,
                        inclusion_lag_blocks=tx.inclusion_lag_blocks,
                        net_profit_usd=tx.net_profit_usd,
                        pre_tip_surplus_usd=tx.pre_tip_surplus_usd,
                        observed_bid_share_bps=tx.observed_bid_share_bps,
                        venues_touched=tx.venues_touched,
                        pools_touched=tx.pools_touched,
                        vaults_touched=tx.vaults_touched,
                    )
                )
        slow_rows.sort(
            key=lambda r: (-r.pre_tip_surplus_usd, -r.inclusion_lag_blocks, r.tx_id_masked)
        )

        # --- Competitive Bid-Share Profiles ---
        calibrations = calibrate_competitive_bid_profile(
            clean_txs,
            max_bid_share_bps=max_bps,
            min_net_profit_usd=min_net,
            outbid_cushion_bps=outbid_cushion_bps,
            static_priority_gwei_cap=static_priority_gwei_cap,
        )

    draft = CompetitorRadarReport(
        schema=SCHEMA,
        now_ms=checked_now_ms,
        window_days=checked_days,
        window_start_ms=window_start_ms,
        min_opportunity_usd=min_opp_usd,
        max_bid_share_bps=max_bps,
        min_net_profit_usd=min_net,
        total_records_evaluated=len(analyzed_all),
        in_window_count=len(in_window),
        out_of_window_count=out_of_window_count,
        clean_tx_count=len(clean_txs),
        excluded_predatory_count=len(excluded_txs),
        excluded_sandwich_count=sandwich_count,
        clean_total_gross_usd=clean_total_gross,
        clean_total_surplus_usd=clean_total_surplus,
        clean_total_net_profit_usd=clean_total_net,
        top_searchers=tuple(searcher_rows),
        coverage_gaps=tuple(gap_rows),
        slow_rival_opportunities=tuple(slow_rows),
        bid_calibrations=calibrations,
        analyzed_transactions=tuple(in_window),
        report_sha256="",
    )
    body = _report_body_without_digest(draft)
    digest = _compute_report_sha256(body)
    return CompetitorRadarReport(
        schema=draft.schema,
        now_ms=draft.now_ms,
        window_days=draft.window_days,
        window_start_ms=draft.window_start_ms,
        min_opportunity_usd=draft.min_opportunity_usd,
        max_bid_share_bps=draft.max_bid_share_bps,
        min_net_profit_usd=draft.min_net_profit_usd,
        total_records_evaluated=draft.total_records_evaluated,
        in_window_count=draft.in_window_count,
        out_of_window_count=draft.out_of_window_count,
        clean_tx_count=draft.clean_tx_count,
        excluded_predatory_count=draft.excluded_predatory_count,
        excluded_sandwich_count=draft.excluded_sandwich_count,
        clean_total_gross_usd=draft.clean_total_gross_usd,
        clean_total_surplus_usd=draft.clean_total_surplus_usd,
        clean_total_net_profit_usd=draft.clean_total_net_profit_usd,
        top_searchers=draft.top_searchers,
        coverage_gaps=draft.coverage_gaps,
        slow_rival_opportunities=draft.slow_rival_opportunities,
        bid_calibrations=draft.bid_calibrations,
        analyzed_transactions=draft.analyzed_transactions,
        report_sha256=digest,
    )


# ---------------------------------------------------------------------------
# 4. Deterministic Viewer-Safe JSON & Concise Operator Markdown Export
# ---------------------------------------------------------------------------


def _report_body_without_digest(report: CompetitorRadarReport) -> dict[str, Any]:
    return {
        "schema": report.schema,
        "read_only": True,
        "live_order_capable": False,
        "paper_shadow_only": True,
        "three_plane_isolated": True,
        "now_ms": report.now_ms,
        "window_days": report.window_days,
        "window_start_ms": report.window_start_ms,
        "config": {
            "min_opportunity_usd": _fmt_dec(report.min_opportunity_usd, places=6),
            "max_bid_share_bps": _fmt_dec(report.max_bid_share_bps, places=2),
            "min_net_profit_usd": _fmt_dec(report.min_net_profit_usd, places=6),
        },
        "summary": {
            "total_records_evaluated": report.total_records_evaluated,
            "in_window_count": report.in_window_count,
            "out_of_window_count": report.out_of_window_count,
            "clean_tx_count": report.clean_tx_count,
            "excluded_predatory_count": report.excluded_predatory_count,
            "excluded_sandwich_count": report.excluded_sandwich_count,
            "clean_total_gross_usd": _fmt_dec(report.clean_total_gross_usd, places=6),
            "clean_total_surplus_usd": _fmt_dec(report.clean_total_surplus_usd, places=6),
            "clean_total_net_profit_usd": _fmt_dec(report.clean_total_net_profit_usd, places=6),
        },
        "top_searchers": [s.to_viewer_safe_dict() for s in report.top_searchers],
        "coverage_gaps": [g.to_viewer_safe_dict() for g in report.coverage_gaps],
        "slow_rival_opportunities": [r.to_viewer_safe_dict() for r in report.slow_rival_opportunities],
        "bid_calibrations": [b.to_viewer_safe_dict() for b in report.bid_calibrations],
        "analyzed_transactions": [t.to_viewer_safe_dict() for t in report.analyzed_transactions],
    }


def report_to_canonical_dict(report: CompetitorRadarReport) -> dict[str, Any]:
    """Return canonical ``apex.flashloan_radar.v1`` viewer-safe dict with ``report_sha256``."""
    body = _report_body_without_digest(report)
    body["report_sha256"] = report.report_sha256
    return body


def export_competitor_radar_json(report: CompetitorRadarReport, *, indent: int | None = 2) -> str:
    """Serialize ``CompetitorRadarReport`` into canonical viewer-safe JSON."""
    payload = report_to_canonical_dict(report)
    if indent is None:
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return json.dumps(payload, sort_keys=True, indent=indent, ensure_ascii=True)


def verify_competitor_radar_json(payload: Mapping[str, Any] | str) -> bool:
    """Verify SHA-256 integrity and viewer-safe address masking in constant time."""
    if isinstance(payload, str):
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            return False
    elif isinstance(payload, Mapping):
        obj = dict(payload)
    else:
        return False

    if obj.get("schema") != SCHEMA:
        return False
    if obj.get("live_order_capable") is not False or obj.get("read_only") is not True:
        return False
    claimed = obj.get("report_sha256")
    if not isinstance(claimed, str) or len(claimed) != 64:
        return False

    without_digest = {k: v for k, v in obj.items() if k != "report_sha256"}
    serialized = json.dumps(without_digest, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    # Viewer-safe invariant: no unmasked 40-hex or 64-hex 0x addresses in JSON payload
    if re.search(r"0x[0-9a-fA-F]{40}", serialized):
        return False
    expected = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return hmac.compare_digest(claimed, expected)


def render_competitor_radar_markdown(
    report: CompetitorRadarReport,
    *,
    viewer_safe: bool = False,
) -> str:
    """Render concise Markdown action brief for operator review or viewer-safe display."""
    lines: list[str] = [
        f"# APEX Flashloan Competitor Radar Brief (`{report.schema}`)",
        "",
        f"- **Posture:** `PAPER_SHADOW_ONLY` | `read_only=True` | `live_order_capable=False` | Digest `{report.report_sha256[:16]}...`",
        f"- **Window:** `{report.window_days}d` (`{report.clean_tx_count}` clean txs, "
        f"`{report.excluded_predatory_count}` predatory excluded incl. `{report.excluded_sandwich_count}` sandwiches)",
        f"- **Clean Rival Profit Extracted:** `${_fmt_dec(report.clean_total_net_profit_usd, places=2)}` net "
        f"(`${_fmt_dec(report.clean_total_surplus_usd, places=2)}` pre-tip surplus)",
        "",
        "## 1. Top Legal $10k+ Whale Opportunities & Missing Pool/Vault Watchlist Gaps",
    ]

    if not report.coverage_gaps:
        lines.append("- No unmonitored pools or vaults above threshold.")
    else:
        lines.append("| Rank | Kind | Chain | Target Bot | Label | Pool / Vault Address | Missed Net USD | Max Single USD |")
        lines.append("|---:|---|---|---|---|---|---:|---:|")
        for idx, gap in enumerate(report.coverage_gaps, start=1):
            addr_disp = gap.identifier_masked if viewer_safe else gap.identifier
            lines.append(
                f"| {idx} | `{gap.entity_kind}` | `{gap.chain}` | `{gap.target_bot}` | {gap.label} | "
                f"`{addr_disp}` | ${_fmt_dec(gap.missed_profit_usd, places=2)} | "
                f"${_fmt_dec(gap.max_single_opportunity_usd, places=2)} |"
            )

    lines.extend(["", "## 2. Top Clean Rival Searcher Wallets (Viewer-Safe Masked)"])
    if not report.top_searchers:
        lines.append("- No clean rival wallets in window.")
    else:
        lines.append("| Wallet | Clean Txs | $10k+ Txs | Net Profit USD | Max Trade USD | Median Bid (bps) | P90 Bid (bps) | Mean Lag (blks) |")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|")
        for s in report.top_searchers:
            lines.append(
                f"| `{s.searcher_wallet}` | {s.clean_tx_count} | {s.whale_trade_count_10k_plus} | "
                f"${_fmt_dec(s.total_net_profit_usd, places=2)} | ${_fmt_dec(s.max_single_trade_usd, places=2)} | "
                f"{_fmt_dec(s.median_bid_share_bps, places=1)} | {_fmt_dec(s.p90_bid_share_bps, places=1)} | "
                f"{_fmt_dec(s.mean_inclusion_lag_blocks, places=2)} |"
            )

    lines.extend(["", "## 3. Slow Rivals (`lag >= 1 block`) Beatable on Pure Block-0 Speed"])
    if not report.slow_rival_opportunities:
        lines.append("- Zero lagged rival trades observed in window.")
    else:
        lines.append("| Chain | Trigger Class | Target Bot | Rival Wallet | Lag (blks) | Pre-Tip Surplus USD | Rival Bid (bps) |")
        lines.append("|---|---|---|---|---:|---:|---:|")
        for r in report.slow_rival_opportunities:
            lines.append(
                f"| `{r.chain}` | `{r.trigger_class}` | `{r.target_bot}` | `{r.searcher_wallet}` | "
                f"{r.inclusion_lag_blocks} | ${_fmt_dec(r.pre_tip_surplus_usd, places=2)} | "
                f"{_fmt_dec(r.observed_bid_share_bps, places=1)} |"
            )

    lines.extend(["", "## 4. Optimal Calibrated Bid-Share Bands vs Static Caps"])
    if not report.bid_calibrations:
        lines.append("- Insufficient clean winning trades for calibration.")
    else:
        lines.append("| Chain | Trigger Class | Bot | P50 / P75 / P90 (bps) | Rec Bid (bps) | Gain vs 50% Cap | Gain vs 2 Gwei Cap |")
        lines.append("|---|---|---|---|---:|---:|---:|")
        for b in report.bid_calibrations:
            q_band = (
                f"{_fmt_dec(b.p50_bid_share_bps, places=0)} / "
                f"{_fmt_dec(b.p75_bid_share_bps, places=0)} / "
                f"{_fmt_dec(b.p90_bid_share_bps, places=0)}"
            )
            lines.append(
                f"| `{b.chain}` | `{b.trigger_class}` | `{b.target_bot}` | `{q_band}` | "
                f"`{_fmt_dec(b.recommended_bid_share_bps, places=0)}` | "
                f"+${_fmt_dec(b.gain_vs_static_50pct_usd, places=2)} | "
                f"+${_fmt_dec(b.gain_vs_static_2gwei_usd, places=2)} |"
            )

    return "\n".join(lines) + "\n"


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=str(target.parent), delete=False) as tmp:
        tmp.write(content)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_name = tmp.name
    os.replace(tmp_name, target)


# ---------------------------------------------------------------------------
# 5. Deterministic Offline Demo Dataset & CLI
# ---------------------------------------------------------------------------


def build_demo_flashloan_dataset() -> tuple[list[dict[str, Any]], set[str], set[str], int]:
    """Build deterministic multi-chain confirmed flashloan fixtures (zero network calls)."""
    now_ms = DEMO_NOW_MS
    known_pools = {
        "0x1111111111111111111111111111111111111101",  # Monitored HyperSwap WHYPE/USDC
    }
    known_vaults = {
        "0x68e37de8d93d3496ae143f2e900490f6280c57cd",  # Monitored HyperEVM Morpho singleton
    }

    fixtures: list[dict[str, Any]] = [
        # 1. HyperEVM $18,600 clean same-block ORACLE_PUSH_LIQ on unmonitored Morpho kHYPE/USDC vault
        {
            "tx_id": "0xaa01000000000000000000000000000000000101",
            "chain": "hyperevm",
            "block_number": 8_420_100,
            "trigger_block_number": 8_420_100,
            "tx_index": 4,
            "trigger_tx_index": 1,
            "timestamp_ms": now_ms - 3_600_000,
            "searcher_wallet": "0x99a10000000000000000000000000000000077b1",
            "executor_contract": "0x99a10000000000000000000000000000000077c2",
            "native_token_price_usd": "35",
            "gas_used": 420_000,
            "base_fee_per_gas_wei": "1000000000",
            "effective_gas_price_wei": "430000000000",
            "token_prices_usd": {"USDC": "1"},
            "trigger_class": TRIGGER_ORACLE_PUSH_LIQ,
            "venues_touched": ["MorphoBlue", "HyperSwapV3"],
            "pools_touched": ["0x2222222222222222222222222222222222222202"],
            "vaults_touched": ["0x3333333333333333333333333333333333333303"],
            "pool_labels": {"0x2222222222222222222222222222222222222202": "HyperSwap kHYPE/USDC 5bps"},
            "vault_labels": {"0x3333333333333333333333333333333333333303": "Morpho kHYPE/USDC LLTV-86"},
            "logs": [
                {"event": "MorphoFlashLoan", "provider": "morpho_blue", "token": "USDC", "amount": "450000", "fee_amount": "0"},
                {
                    "event": "Transfer",
                    "token": "USDC",
                    "from": "0x2222222222222222222222222222222222222202",
                    "to": "0x99a10000000000000000000000000000000077c2",
                    "amount": "24915.0147",
                },
            ],
        },
        # 2. Ethereum $22,400 FLUID_TICK_LIQ + UniV4 Unlock (contested 68% rival builder bid)
        {
            "tx_id": "0xbb02000000000000000000000000000000000202",
            "chain": "ethereum",
            "block_number": 21_450_500,
            "trigger_block_number": 21_450_500,
            "tx_index": 2,
            "trigger_tx_index": 0,
            "timestamp_ms": now_ms - 7_200_000,
            "searcher_wallet": "0x88b20000000000000000000000000000000044d4",
            "flash_providers": ["univ4_unlock"],
            "gross_profit_usd": "70050",
            "flash_fee_usd": "0",
            "gas_used": 480_000,
            "native_token_price_usd": "3200",
            "base_gas_usd": "50",
            "builder_tip_usd": "47600",
            "trigger_class": TRIGGER_FLUID_TICK_LIQ,
            "venues_touched": ["FluidDex", "UniV4"],
            "pools_touched": ["0x4444444444444444444444444444444444444404"],
            "vaults_touched": ["0x5555555555555555555555555555555555555505"],
            "tokens_touched": ["WSTETH", "USDC"],
            "pool_labels": {"0x4444444444444444444444444444444444444404": "UniV4 wstETH/USDC 5bps"},
            "vault_labels": {"0x5555555555555555555555555555555555555505": "Fluid wstETH/USDC Vault T2"},
        },
        # 3. HyperEVM $15,200 WHALE_SWAP_BACKRUN by a SLOW rival (lag = 2 blocks!)
        {
            "tx_id": "0xcc03000000000000000000000000000000000303",
            "chain": "hyperevm",
            "block_number": 8_421_012,
            "trigger_block_number": 8_421_010,
            "tx_index": 1,
            "timestamp_ms": now_ms - 10_800_000,
            "searcher_wallet": "0x77c30000000000000000000000000000000033e3",
            "flash_providers": ["balancer_vault"],
            "gross_profit_usd": "18020",
            "flash_fee_usd": "0",
            "gas_used": 310_000,
            "native_token_price_usd": "35",
            "base_gas_usd": "20",
            "builder_tip_usd": "2800",
            "trigger_class": TRIGGER_WHALE_SWAP_BACKRUN,
            "venues_touched": ["ProjectXV3", "HyperSwapV3"],
            "pools_touched": [
                "0x1111111111111111111111111111111111111101",
                "0x6666666666666666666666666666666666666606",
            ],
            "tokens_touched": ["WHYPE", "USDC"],
            "pool_labels": {"0x6666666666666666666666666666666666666606": "ProjectX WHYPE/USDT0 30bps"},
        },
        # 4. Solana $18,400 Kamino Flashloan LST Arb across unmonitored Orca Whirlpool
        {
            "tx_id": "5xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin",
            "chain": "solana",
            "block_number": 312_900_440,
            "trigger_block_number": 312_900_440,
            "tx_index": 3,
            "trigger_tx_index": 1,
            "timestamp_ms": now_ms - 14_400_000,
            "searcher_wallet": "JitoSrchr7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZ",
            "flashloan_instruction": "kamino_klend",
            "net_balance_delta_usd": "30670",
            "flash_fee_usd": "30",
            "native_token_price_usd": "200",
            "base_fee_lamports": 250_000,
            "jito_tip_lamports": 61_339_750_000,
            "trigger_class": TRIGGER_SOL_KLEND_LST_ARB,
            "venues_touched": ["KaminoLend", "OrcaWhirlpool", "MeteoraDLMM"],
            "pools_touched": ["WhirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc"],
            "tokens_touched": ["SOL", "JITOSOL"],
            "pool_labels": {"WhirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc": "Orca Whirlpool SOL/jitoSOL 4bps"},
        },
        # 5. Sui $14,100 PTB Hot-Potato Arb (lag = 1 checkpoint slow rival)
        {
            "tx_id": "0xdd05000000000000000000000000000000000505",
            "chain": "sui",
            "block_number": 98_120_005,
            "trigger_block_number": 98_120_004,
            "tx_index": 2,
            "timestamp_ms": now_ms - 18_000_000,
            "searcher_wallet": "0x55d50000000000000000000000000000000099f9",
            "flashloan_package": "deepbook_v3",
            "net_balance_delta_usd": "16505",
            "flash_fee_usd": "0",
            "native_token_price_usd": "3.40",
            "base_gas_usd": "5",
            "builder_tip_usd": "2400",
            "trigger_class": TRIGGER_SUI_HOT_POTATO_ARB,
            "venues_touched": ["DeepBookV3", "CetusCLMM"],
            "pools_touched": ["0x1eabed720000000000000000000000000000ce75::pool::SUI_USDC"],
            "tokens_touched": ["SUI", "USDC"],
            "pool_labels": {"0x1eabed720000000000000000000000000000ce75::pool::SUI_USDC": "Cetus SUI/USDC 25bps"},
        },
        # 6. Ethereum $19,500 SKY_DUTCH_SNIPE on unmonitored Clipper vault (keepers_evm, 64% rival bid)
        {
            "tx_id": "0xd106000000000000000000000000000000000601",
            "chain": "ethereum",
            "block_number": 21_450_710,
            "trigger_block_number": 21_450_710,
            "tx_index": 2,
            "trigger_tx_index": 1,
            "timestamp_ms": now_ms - 19_800_000,
            "searcher_wallet": "0x88b20000000000000000000000000000000044d4",
            "flash_providers": ["maker_dss_flash"],
            "gross_profit_usd": "54220",
            "flash_fee_usd": "0",
            "gas_used": 410_000,
            "native_token_price_usd": "3200",
            "base_gas_usd": "53.333333",
            "builder_tip_usd": "34666.666667",
            "trigger_class": TRIGGER_SKY_DUTCH_SNIPE,
            "venues_touched": ["SkyClipper", "UniV3"],
            "vaults_touched": ["0x7777777777777777777777777777777777777707"],
            "tokens_touched": ["USDS", "WETH"],
            "vault_labels": {"0x7777777777777777777777777777777777777707": "Sky Clipper ETH-A Bark Vault"},
        },
        # 7. Arbitrum $12,600 DEPEG_PSM_CURVE atomic arb (evm_hidden_edges_bot, 58% rival bid)
        {
            "tx_id": "0xd207000000000000000000000000000000000702",
            "chain": "arbitrum",
            "block_number": 284_110_220,
            "trigger_block_number": 284_110_220,
            "tx_index": 3,
            "trigger_tx_index": 1,
            "timestamp_ms": now_ms - 20_400_000,
            "searcher_wallet": "0x66e40000000000000000000000000000000022a2",
            "flash_providers": ["balancer_vault"],
            "gross_profit_usd": "30002",
            "flash_fee_usd": "0",
            "gas_used": 380_000,
            "native_token_price_usd": "3200",
            "base_gas_usd": "2",
            "builder_tip_usd": "17400",
            "trigger_class": TRIGGER_DEPEG_PSM_CURVE,
            "venues_touched": ["CurveStableSwapNG", "SkyPSM"],
            "pools_touched": ["0x8888888888888888888888888888888888888808"],
            "tokens_touched": ["USDC", "USDS", "USDT"],
            "pool_labels": {"0x8888888888888888888888888888888888888808": "Curve USDS/USDC/USDT NG Pool"},
        },
        # 8. Excluded Predatory Sandwich ($42,000) - MUST NEVER enter recommendations or gaps
        {
            "tx_id": "0xee06000000000000000000000000000000000606",
            "chain": "ethereum",
            "block_number": 21_450_900,
            "tx_index": 5,
            "frontrun_tx_index": 3,
            "victim_tx_index": 4,
            "timestamp_ms": now_ms - 21_600_000,
            "searcher_wallet": "0xbad000000000000000000000000000000000dead",
            "flash_providers": ["aave_v3"],
            "gross_profit_usd": "60250",
            "flash_fee_usd": "200",
            "base_gas_usd": "50",
            "builder_tip_usd": "18000",
            "trigger_class": TRIGGER_FRONT_BACK_SANDWICH,
            "venues_touched": ["UniV3"],
            "pools_touched": ["0xdead00000000000000000000000000000000beef"],
            "tokens_touched": ["WETH", "PEPE"],
            "pool_labels": {"0xdead00000000000000000000000000000000beef": "Predatory Sandwich Pool"},
        },
    ]
    return fixtures, known_pools, known_vaults, now_ms


def _reject_json_constant(const: str) -> Any:
    raise FlashloanRadarInputError(
        "non_finite_json_constant",
        f"Non-finite JSON constant '{const}' is forbidden",
    )


def _load_input_records(path: Path) -> list[dict[str, Any]]:
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return []
    if raw.startswith("["):
        parsed = json.loads(raw, parse_float=Decimal, parse_constant=_reject_json_constant)
        if not isinstance(parsed, list):
            raise FlashloanRadarInputError("invalid_input_json", "Expected JSON array of tx records")
        return parsed
    out: list[dict[str, Any]] = []
    for lineno, line in enumerate(raw.splitlines(), start=1):
        s = line.strip()
        if not s:
            continue
        obj = json.loads(s, parse_float=Decimal, parse_constant=_reject_json_constant)
        if not isinstance(obj, dict):
            raise FlashloanRadarInputError("invalid_jsonl_line", f"Line {lineno} is not a JSON object")
        out.append(obj)
    return out


def _parse_id_list(raw: str | None) -> set[str]:
    if not raw:
        return set()
    p = Path(raw)
    if p.is_file():
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise FlashloanRadarInputError("invalid_watchlist_file", "Watchlist JSON must be a list of strings")
        return {str(x).strip() for x in data if str(x).strip()}
    return {tok.strip() for tok in raw.split(",") if tok.strip()}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.flashloan_competitor_radar",
        description="Offline Confirmed-Block Flashloan Competitor Radar & Rival Bid-Share Calibrator (Pure Lane A)",
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--demo", action="store_true", help="Run offline deterministic multi-chain demo dataset")
    src.add_argument("--input", type=Path, help="Path to offline confirmed flashloan .jsonl or .json file")

    parser.add_argument("--now-ms", type=int, default=None, help="Explicit UTC epoch ms (defaults to fixture max)")
    parser.add_argument("--window-days", type=int, default=7, help="Aggregation lookback window in days")
    parser.add_argument("--known-pools", default=None, help="Comma-separated or JSON file of monitored pools")
    parser.add_argument("--known-vaults", default=None, help="Comma-separated or JSON file of monitored vaults")
    parser.add_argument("--min-opportunity-usd", default="1000", help="Minimum missed profit USD for gap ranking")
    parser.add_argument("--max-bid-share-bps", default="9000", help="Hard cap on recommended bid share bps")
    parser.add_argument("--min-net-profit-usd", default="10", help="Minimum guaranteed net profit USD per bid")
    parser.add_argument(
        "--format",
        choices=("json", "markdown", "both"),
        default="json",
        help="Stdout output format (default: json)",
    )
    parser.add_argument("--markdown", action="store_true", help="Shortcut for --format markdown")
    parser.add_argument("--viewer-safe-md", action="store_true", help="Mask pool/vault addresses in Markdown too")
    parser.add_argument("--out-json", type=Path, default=None, help="Optional path to write canonical JSON")
    parser.add_argument("--out-md", type=Path, default=None, help="Optional path to write Markdown action brief")

    args = parser.parse_args(argv)

    if args.demo:
        records, known_pools, known_vaults, default_now_ms = build_demo_flashloan_dataset()
        if args.known_pools is not None:
            known_pools = _parse_id_list(args.known_pools)
        if args.known_vaults is not None:
            known_vaults = _parse_id_list(args.known_vaults)
        now_ms = args.now_ms if args.now_ms is not None else default_now_ms
    else:
        records = _load_input_records(args.input)
        known_pools = _parse_id_list(args.known_pools)
        known_vaults = _parse_id_list(args.known_vaults)
        if args.now_ms is not None:
            now_ms = args.now_ms
        elif records:
            now_ms = max(_to_int(r.get("timestamp_ms"), "timestamp_ms", allow_zero=False) for r in records)
        else:
            now_ms = DEMO_NOW_MS

    report = build_competitor_radar_report(
        records,
        now_ms=now_ms,
        window_days=args.window_days,
        our_known_pools=known_pools,
        our_known_vaults=known_vaults,
        min_opportunity_usd=args.min_opportunity_usd,
        max_bid_share_bps=args.max_bid_share_bps,
        min_net_profit_usd=args.min_net_profit_usd,
    )

    json_text = export_competitor_radar_json(report, indent=2) + "\n"
    md_text = render_competitor_radar_markdown(report, viewer_safe=args.viewer_safe_md)

    if args.out_json is not None:
        _atomic_write_text(args.out_json, json_text)
    if args.out_md is not None:
        _atomic_write_text(args.out_md, md_text)

    fmt = "markdown" if args.markdown else args.format
    if fmt == "json":
        sys.stdout.write(json_text)
    elif fmt == "markdown":
        sys.stdout.write(md_text)
    else:
        sys.stdout.write(json_text)
        sys.stdout.write("\n")
        sys.stdout.write(md_text)

    return 0


__all__ = [
    "AnalyzedFlashloanTx",
    "BOT_EVM_HIDDEN_EDGES",
    "BOT_KEEPERS_EVM",
    "BOT_MEV_V3",
    "BOT_SOL_JITO",
    "BOT_SUI_MEV",
    "BOT_UNIV4_FLUID",
    "BidExecutionQuote",
    "CLEAN_TRIGGER_CLASSES",
    "CompetitiveBidProfile",
    "CompetitorRadarReport",
    "CoverageGap",
    "DEMO_NOW_MS",
    "EXECUTION_MODE",
    "FORBIDDEN_TRIGGER_CLASSES",
    "FlashloanRadarError",
    "FlashloanRadarInputError",
    "LIVE_ORDER_CAPABLE",
    "PAPER_SHADOW_ONLY",
    "PREDATORY_SANDWICH_EXCLUDED_REASON",
    "READ_ONLY",
    "RivalSearcherSummary",
    "SCHEMA",
    "SlowRivalOpportunity",
    "TARGET_BOTS",
    "THREE_PLANE_ISOLATED",
    "TRIGGER_COMPOUND_ABSORB_BUY",
    "TRIGGER_CROSS_DEX_MULTIHOP",
    "TRIGGER_DEPEG_PSM_CURVE",
    "TRIGGER_FLUID_TICK_LIQ",
    "TRIGGER_FRONT_BACK_SANDWICH",
    "TRIGGER_GENERALIZED_CALLDATA_COPY",
    "TRIGGER_MEMPOOL_FRONTRUN",
    "TRIGGER_MORPHO_PRELIQ",
    "TRIGGER_ORACLE_PUSH_LIQ",
    "TRIGGER_SKY_DUTCH_SNIPE",
    "TRIGGER_SOL_KLEND_LST_ARB",
    "TRIGGER_SUI_HOT_POTATO_ARB",
    "TRIGGER_WHALE_SWAP_BACKRUN",
    "ThreePlaneIsolationError",
    "analyze_confirmed_flashloan_tx",
    "build_competitor_radar_report",
    "build_demo_flashloan_dataset",
    "calibrate_competitive_bid_profile",
    "compute_calibrated_bid_usd",
    "export_competitor_radar_json",
    "live_order_capable",
    "main",
    "mask_address",
    "read_only",
    "recommend_target_bot",
    "render_competitor_radar_markdown",
    "report_to_canonical_dict",
    "verify_competitor_radar_json",
]


if __name__ == "__main__":
    raise SystemExit(main())
