"""Unified Cross-Chain MEV Intelligence, Online Contextual-Bandit Bid Optimizer & Liquidation-Cascade Early-Warning Brain.

Pure Lane A offline quantitative research, telemetry calibration, and operator advisory module:
- ``SCHEMA = "apex.mev_intelligence.v1"``
- ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``, ``READ_ONLY = True``
- ``read_only = True``, ``live_order_capable = False``, ``ADVISORY_ONLY = True``
- Zero imports from ``apex.live`` or signing/wallet/network libraries.
- Zero external URLs, zero network calls, zero private keys, zero wall-clock reads (explicit ``now_ms``).
- 100% Legal / Clean / Confirmed-Block Backrun-Only (Hard Lines 1-5 + ``I11``):
  Never recommends predatory sandwiching (``FRONT_BACK_SANDWICH``), mempool/retail
  frontrunning (``MEMPOOL_FRONTRUN``), or generalized calldata copying
  (``GENERALIZED_CALLDATA_COPY``). Fails closed whenever predatory auction records or
  tampered/predatory radar inputs are supplied.
- Three-Plane Isolation strictly enforced: rejects credential material, customer PII, and
  account-plane collisions between APEX trading accounts, Intafaced builder addresses, and
  customer wallets.
- Exact 60-digit ``decimal.Decimal`` arithmetic everywhere (including native ``Decimal.ln``
  and ``Decimal.sqrt`` for UCB1 confidence bounds). Fails closed on ``float``, ``bool``,
  ``NaN``, ``Inf``, negative monetary/gas/bps inputs, and malformed identifiers.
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

from apex.flashloan_competitor_radar import (
    BOT_EVM_HIDDEN_EDGES,
    BOT_KEEPERS_EVM,
    BOT_MEV_V3,
    BOT_SOL_JITO,
    BOT_SUI_MEV,
    BOT_UNIV4_FLUID,
    CLEAN_TRIGGER_CLASSES,
    DEFAULT_CHAIN_NATIVE_PRICE_USD,
    DEFAULT_EVM_FLASHLOAN_GAS_USED,
    DEMO_NOW_MS,
    EVM_CHAINS,
    FORBIDDEN_TRIGGER_CLASSES,
    SCHEMA as RADAR_SCHEMA,
    SUPPORTED_CHAINS,
    TRIGGER_FRONT_BACK_SANDWICH,
    TRIGGER_GENERALIZED_CALLDATA_COPY,
    TRIGGER_MEMPOOL_FRONTRUN,
    CompetitorRadarReport,
    build_competitor_radar_report,
    build_demo_flashloan_dataset,
    mask_address,
    report_to_canonical_dict as radar_report_to_canonical_dict,
    verify_competitor_radar_json,
)

# ---------------------------------------------------------------------------
# Module-level posture & zero-trust boundary invariants
# ---------------------------------------------------------------------------

SCHEMA: str = "apex.mev_intelligence.v1"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
READ_ONLY: bool = True
read_only: bool = True
live_order_capable: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED: bool = True
ADVISORY_ONLY: bool = True
HARD_LINES_BACKRUN_ONLY: bool = True

# Discrete contextual-bandit builder bid-share arms (in basis points, 10000 = 100%)
BANDIT_BID_ARMS_BPS: tuple[Decimal, ...] = (
    Decimal("4500"),
    Decimal("5500"),
    Decimal("6500"),
    Decimal("7500"),
    Decimal("8250"),
    Decimal("8750"),
    Decimal("9000"),
    Decimal("9250"),
    Decimal("9500"),
)
HARD_MAX_BID_SHARE_BPS: Decimal = Decimal("9500")  # Strictly <= 9500, never >= 9600

# Auction outcome classifications
OUTCOME_WON: str = "WON"
OUTCOME_OUTBID_BY_RIVAL: str = "OUTBID_BY_RIVAL"
OUTCOME_REVERTED: str = "REVERTED"
OUTCOME_UNCONTESTED_WIN: str = "UNCONTESTED_WIN"
VALID_AUCTION_OUTCOMES: frozenset[str] = frozenset(
    {
        OUTCOME_WON,
        OUTCOME_OUTBID_BY_RIVAL,
        OUTCOME_REVERTED,
        OUTCOME_UNCONTESTED_WIN,
    }
)

# Bandit drift classifications
DRIFT_CALIBRATED: str = "CALIBRATED"
DRIFT_OVERBIDDING: str = "OVERBIDDING_DRIFT"
DRIFT_OUTBID_STARVATION: str = "OUTBID_STARVATION"
DRIFT_REVERT_ELEVATED: str = "REVERT_ELEVATED"

# Opportunity size buckets (stratified by pre-tip gross opportunity USD)
BUCKET_SMALL_LT_1K: str = "SMALL_LT_1K"
BUCKET_MEDIUM_1K_10K: str = "MEDIUM_1K_10K"
BUCKET_WHALE_10K_50K: str = "WHALE_10K_50K"
BUCKET_MEGA_50K_PLUS: str = "MEGA_50K_PLUS"
VALID_SIZE_BUCKETS: frozenset[str] = frozenset(
    {
        BUCKET_SMALL_LT_1K,
        BUCKET_MEDIUM_1K_10K,
        BUCKET_WHALE_10K_50K,
        BUCKET_MEGA_50K_PLUS,
    }
)

# Cross-chain gas-reserve & capital ROI recommendations
GAS_ACTION_PRIORITIZE: str = "PRIORITIZE"
GAS_ACTION_HOLD: str = "HOLD"
GAS_ACTION_TOP_UP_URGENT: str = "TOP_UP_URGENT"
GAS_ACTION_STARVED_INVESTIGATE: str = "STARVED_INVESTIGATE"
VALID_GAS_ACTIONS: frozenset[str] = frozenset(
    {
        GAS_ACTION_PRIORITIZE,
        GAS_ACTION_HOLD,
        GAS_ACTION_TOP_UP_URGENT,
        GAS_ACTION_STARVED_INVESTIGATE,
    }
)

# Canonical 7 fleet sleeves & chain native gas minimums
SLEEVE_HYPEREVM_V3: str = "HyperEVM V3"
SLEEVE_SOLANA_KLEND: str = "Solana KLend"
SLEEVE_ETH_L2_FLUID_UNIV4: str = "Ethereum/L2 Fluid+UniV4"
SLEEVE_MORPHO_PRELIQ: str = "Morpho Pre-Liq"
SLEEVE_EVM_KEEPERS: str = "EVM Keepers (Aave/Compound/Sky)"
SLEEVE_DEPEG_ORACLE_REBASE: str = "Depeg/Oracle-Rebase"
SLEEVE_SUI_ZERO_CONTRACT: str = "Sui Zero-Contract"

CANONICAL_FLEET_SLEEVES: tuple[str, ...] = (
    SLEEVE_HYPEREVM_V3,
    SLEEVE_SOLANA_KLEND,
    SLEEVE_ETH_L2_FLUID_UNIV4,
    SLEEVE_MORPHO_PRELIQ,
    SLEEVE_EVM_KEEPERS,
    SLEEVE_DEPEG_ORACLE_REBASE,
    SLEEVE_SUI_ZERO_CONTRACT,
)

DEFAULT_SLEEVE_METADATA: Mapping[str, tuple[str, str, str]] = {
    SLEEVE_HYPEREVM_V3: (BOT_MEV_V3, "hyperevm", "HYPE"),
    SLEEVE_SOLANA_KLEND: (BOT_SOL_JITO, "solana", "SOL"),
    SLEEVE_ETH_L2_FLUID_UNIV4: (BOT_UNIV4_FLUID, "ethereum", "ETH"),
    SLEEVE_MORPHO_PRELIQ: (BOT_EVM_HIDDEN_EDGES, "hyperevm", "HYPE"),
    SLEEVE_EVM_KEEPERS: (BOT_KEEPERS_EVM, "ethereum", "ETH"),
    SLEEVE_DEPEG_ORACLE_REBASE: (BOT_EVM_HIDDEN_EDGES, "arbitrum", "ETH"),
    SLEEVE_SUI_ZERO_CONTRACT: (BOT_SUI_MEV, "sui", "SUI"),
}

CHAIN_NATIVE_GAS_TOKEN: Mapping[str, str] = {
    "hyperevm": "HYPE",
    "solana": "SOL",
    "ethereum": "ETH",
    "arbitrum": "ETH",
    "base": "ETH",
    "optimism": "ETH",
    "sui": "SUI",
    "polygon": "POL",
    "avalanche": "AVAX",
    "bsc": "BNB",
    "xlayer": "OKB",
    "flare": "FLR",
}

DEFAULT_CHAIN_GAS_FLOOR_USD: Mapping[str, Decimal] = {
    "HYPE": Decimal("75"),
    "SOL": Decimal("100"),
    "ETH": Decimal("150"),
    "SUI": Decimal("40"),
}

# Supported lending protocols for liquidation-cascade cliff early warning
PROTO_HYPERLEND: str = "HyperLend"
PROTO_FELIX: str = "Felix"
PROTO_AAVE_V3: str = "Aave V3"
PROTO_FLUID: str = "Fluid"
PROTO_MORPHO_PRELIQ: str = "Morpho Blue / Pre-Liq"
PROTO_COMPOUND_V3: str = "Compound V3"
PROTO_SKY: str = "Sky"

CANONICAL_LENDING_PROTOCOLS: tuple[str, ...] = (
    PROTO_HYPERLEND,
    PROTO_FELIX,
    PROTO_AAVE_V3,
    PROTO_FLUID,
    PROTO_MORPHO_PRELIQ,
    PROTO_COMPOUND_V3,
    PROTO_SKY,
)

# Shock scenarios: -2%, -5%, -10%, -15%
SHOCK_SCENARIOS_BPS: tuple[int, ...] = (-200, -500, -1000, -1500)
SHOCK_LABELS: Mapping[int, str] = {
    -200: "-2%",
    -500: "-5%",
    -1000: "-10%",
    -1500: "-15%",
}

SEVERITY_CALM: str = "CALM"
SEVERITY_ELEVATED: str = "ELEVATED"
SEVERITY_HIGH_ALERT: str = "HIGH_ALERT"
SEVERITY_IMMINENT_WAVE: str = "IMMINENT_WAVE"
SEVERITY_ORDER: Mapping[str, int] = {
    SEVERITY_CALM: 0,
    SEVERITY_ELEVATED: 1,
    SEVERITY_HIGH_ALERT: 2,
    SEVERITY_IMMINENT_WAVE: 3,
}

# ---------------------------------------------------------------------------
# Exact 60-digit Decimal arithmetic context & constants
# ---------------------------------------------------------------------------

Numeric = Decimal | int | str

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HUNDRED = _D("100")
_BPS = _D("10000")
_STATIC_50PCT_BPS = _D("5000")
_WHALE_THRESHOLD_USD = _D("10000")
_GWEI_IN_ETH = _D("1e-9")
_LAMPORTS_PER_SOL = _D(10) ** 9
_MIST_PER_SUI = _D(10) ** 9
_MAX_EPOCH_MS = 253_402_300_799_999
_MAX_ABS_DEC = _D(10) ** 30

_CTX = Context(
    prec=60,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

_NUMERIC_STR_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_UNMASKED_HEX40_RE = re.compile(r"0x[0-9a-fA-F]{40}")

# Zero-trust & Three-Plane Isolation scrubbers (no credentials, no customer PII)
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
    "kyc",
)

_FORBIDDEN_TRIGGER_UPPER: frozenset[str] = frozenset(
    {
        *FORBIDDEN_TRIGGER_CLASSES,
        "SANDWICH",
        "MEV_SANDWICH",
        "FRONTRUN",
        "RETAIL_FRONTRUN",
        "CALLDATA_COPY",
    }
)
_CLEAN_TRIGGER_UPPER: frozenset[str] = frozenset(CLEAN_TRIGGER_CLASSES)


# ---------------------------------------------------------------------------
# Exceptions (all fail-closed)
# ---------------------------------------------------------------------------


class MevIntelligenceError(ValueError):
    """Base fail-closed error for ``apex.mev_intelligence_engine``."""

    def __init__(self, reason_code: str, detail: str = "", *, field: str = "") -> None:
        self.reason_code = reason_code
        self.field = field
        msg = f"{reason_code}: {detail}" if detail else reason_code
        super().__init__(msg)


class MevIntelligenceInputError(MevIntelligenceError):
    """Raised when telemetry inputs are float, bool, NaN, Inf, negative, or malformed."""


class PredatoryStrategyForbiddenError(MevIntelligenceError):
    """Raised when predatory sandwiching, frontrunning, or calldata copying is detected."""


class TamperedRadarReportError(MevIntelligenceError):
    """Raised when an ``apex.flashloan_radar.v1`` input fails SHA-256 or masking checks."""


class ThreePlaneIsolationError(MevIntelligenceError):
    """Raised when credential material, customer data, or plane address collisions appear."""


# ---------------------------------------------------------------------------
# Strict validation, Three-Plane Isolation & formatting helpers
# ---------------------------------------------------------------------------


def _norm_key_name(key: str) -> str:
    return "".join(ch for ch in key.lower() if ch.isalnum())


def _enforce_zero_trust_payload(obj: Any, *, path: str = "root") -> None:
    """Fail closed if any mapping carries credential material or customer PII."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise MevIntelligenceInputError(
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


def verify_three_plane_isolation(
    *,
    apex_trading_address: str | None = None,
    intafaced_builder_address: str | None = None,
) -> dict[str, Any]:
    """Verify Three-Plane address separation between APEX trading and Intafaced builder plane."""
    masked_apex: str | None = None
    masked_builder: str | None = None

    if apex_trading_address is not None:
        raw_a = _non_empty_str(apex_trading_address, "apex_trading_address")
        canon_a = raw_a.lower() if raw_a.startswith(("0x", "0X")) else raw_a
        masked_apex = mask_address(raw_a)
    else:
        canon_a = None

    if intafaced_builder_address is not None:
        raw_b = _non_empty_str(intafaced_builder_address, "intafaced_builder_address")
        canon_b = raw_b.lower() if raw_b.startswith(("0x", "0X")) else raw_b
        masked_builder = mask_address(raw_b)
    else:
        canon_b = None

    if canon_a is not None and canon_b is not None and canon_a == canon_b:
        raise ThreePlaneIsolationError(
            "plane_address_collision",
            "APEX trading address must remain strictly distinct from Intafaced builder-fee address",
            field="intafaced_builder_address",
        )

    return {
        "three_plane_isolated": True,
        "apex_trading_address": masked_apex,
        "intafaced_builder_address": masked_builder,
        "retail_plane_isolated": True,
    }


def _to_decimal(
    value: Any,
    field: str,
    *,
    allow_zero: bool = True,
    allow_negative: bool = False,
) -> Decimal:
    """Parse an exact finite Decimal, failing closed on float, bool, NaN, Inf, or junk."""
    if value is None:
        raise MevIntelligenceInputError(
            "missing_numeric",
            f"Missing required numeric field '{field}'",
            field=field,
        )
    if isinstance(value, bool):
        raise MevIntelligenceInputError(
            "bool_forbidden",
            f"Boolean not allowed for '{field}'",
            field=field,
        )
    if isinstance(value, float):
        raise MevIntelligenceInputError(
            "float_forbidden",
            f"Float not allowed for exact Decimal field '{field}'",
            field=field,
        )

    with localcontext(_CTX):
        if isinstance(value, Decimal):
            if not value.is_finite():
                raise MevIntelligenceInputError(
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
                raise MevIntelligenceInputError(
                    "invalid_numeric_string",
                    f"Malformed numeric string for '{field}'",
                    field=field,
                )
            try:
                dec = _D(raw)
            except (InvalidOperation, ValueError, Overflow) as exc:
                raise MevIntelligenceInputError(
                    "invalid_decimal",
                    f"Cannot parse Decimal for '{field}'",
                    field=field,
                ) from exc
            if not dec.is_finite():
                raise MevIntelligenceInputError(
                    "non_finite_decimal",
                    f"Non-finite numeric value for '{field}'",
                    field=field,
                )
        else:
            raise MevIntelligenceInputError(
                "unsupported_numeric_type",
                f"Unsupported type {type(value).__name__} for '{field}'",
                field=field,
            )

        if abs(dec) > _MAX_ABS_DEC:
            raise MevIntelligenceInputError(
                "numeric_out_of_bounds",
                f"Magnitude exceeds bound for '{field}'",
                field=field,
            )
        if not allow_negative and dec < _ZERO:
            raise MevIntelligenceInputError(
                "negative_value_forbidden",
                f"Negative value not allowed for '{field}'",
                field=field,
            )
        if not allow_zero and dec == _ZERO:
            raise MevIntelligenceInputError(
                "zero_value_forbidden",
                f"Zero value not allowed for '{field}'",
                field=field,
            )
        return _ZERO if dec == _ZERO else dec


def _to_int(
    value: Any,
    field: str,
    *,
    allow_zero: bool = True,
    allow_negative: bool = False,
) -> int:
    if value is None or isinstance(value, (bool, float, Decimal)):
        raise MevIntelligenceInputError(
            "invalid_integer",
            f"Exact int required for '{field}'",
            field=field,
        )
    if isinstance(value, str):
        s = value.strip()
        if not re.match(r"^[+-]?\d+$", s):
            raise MevIntelligenceInputError(
                "invalid_integer",
                f"Malformed integer string for '{field}'",
                field=field,
            )
        ival = int(s, 10)
    elif isinstance(value, int):
        ival = value
    else:
        raise MevIntelligenceInputError(
            "invalid_integer",
            f"Unsupported int type for '{field}'",
            field=field,
        )

    if not allow_negative and ival < 0:
        raise MevIntelligenceInputError(
            "negative_integer_forbidden",
            f"Negative integer for '{field}'",
            field=field,
        )
    if not allow_zero and ival == 0:
        raise MevIntelligenceInputError(
            "zero_integer_forbidden",
            f"Zero integer for '{field}'",
            field=field,
        )
    return ival


def _validate_now_ms(now_ms: Any) -> int:
    checked = _to_int(now_ms, "now_ms", allow_zero=False, allow_negative=False)
    if checked > _MAX_EPOCH_MS:
        raise MevIntelligenceInputError(
            "invalid_now_ms",
            f"now_ms ({checked}) exceeds epoch bound",
            field="now_ms",
        )
    return checked


def _non_empty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MevIntelligenceInputError(
            "invalid_string",
            f"Non-empty string required for '{field}'",
            field=field,
        )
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


def _enforce_clean_backrun_record(record: Mapping[str, Any], *, context_label: str = "record") -> None:
    """Enforce Hard Lines 1-5 + I11 Backrun-Only: reject predatory sandwich/frontrun records."""
    if record.get("is_sandwich") is True:
        raise PredatoryStrategyForbiddenError(
            "predatory_sandwich_forbidden",
            f"Predatory sandwich flag forbidden in {context_label}",
            field="is_sandwich",
        )
    if record.get("is_frontrun") is True:
        raise PredatoryStrategyForbiddenError(
            "mempool_frontrun_forbidden",
            f"Mempool/retail frontrun flag forbidden in {context_label}",
            field="is_frontrun",
        )
    if record.get("is_generalized_calldata_copy") is True:
        raise PredatoryStrategyForbiddenError(
            "calldata_copy_forbidden",
            f"Generalized calldata copy forbidden in {context_label}",
            field="is_generalized_calldata_copy",
        )
    if record.get("frontrun_tx_id") or record.get("frontrun_tx_hash") or record.get("victim_tx_id") or record.get("victim_tx_hash"):
        raise PredatoryStrategyForbiddenError(
            "predatory_sandwich_forbidden",
            f"Sandwich frontrun/victim tx reference forbidden in {context_label}",
            field="frontrun_tx_id",
        )
    if record.get("frontrun_tx_index") is not None or record.get("victim_tx_index") is not None:
        raise PredatoryStrategyForbiddenError(
            "predatory_sandwich_forbidden",
            f"Sandwich bracket indices forbidden in {context_label}",
            field="frontrun_tx_index",
        )
    bundle_pat = str(record.get("bundle_pattern") or "").strip().lower()
    if "sandwich" in bundle_pat or "frontrun" in bundle_pat:
        raise PredatoryStrategyForbiddenError(
            "predatory_bundle_forbidden",
            f"Predatory bundle_pattern '{bundle_pat}' forbidden in {context_label}",
            field="bundle_pattern",
        )

    raw_tc = record.get("trigger_class")
    if raw_tc is not None:
        tc = _non_empty_str(raw_tc, "trigger_class").upper()
        if tc in _FORBIDDEN_TRIGGER_UPPER or "SANDWICH" in tc or "FRONTRUN" in tc:
            raise PredatoryStrategyForbiddenError(
                "predatory_trigger_class_forbidden",
                f"Predatory trigger_class '{tc}' violates Hard Lines 1-5 + I11",
                field="trigger_class",
            )
        if tc not in _CLEAN_TRIGGER_UPPER:
            raise MevIntelligenceInputError(
                "unsupported_trigger_class",
                f"Unknown trigger_class '{tc}'",
                field="trigger_class",
            )

    if record.get("tx_index") is not None and record.get("trigger_tx_index") is not None:
        lag = _to_int(record.get("inclusion_lag_blocks", 0), "inclusion_lag_blocks")
        tx_idx = _to_int(record["tx_index"], "tx_index")
        trig_idx = _to_int(record["trigger_tx_index"], "trigger_tx_index")
        if lag == 0 and tx_idx < trig_idx:
            raise PredatoryStrategyForbiddenError(
                "mempool_frontrun_forbidden",
                f"Same-block tx_index ({tx_idx}) < trigger_tx_index ({trig_idx}) is frontrunning",
                field="tx_index",
            )


# ---------------------------------------------------------------------------
# 1. Online Contextual-Bandit Builder Bid-Share Optimizer
# ---------------------------------------------------------------------------


def classify_opportunity_size_bucket(gross_usd: Numeric) -> str:
    """Map pre-tip gross opportunity USD into a deterministic stratification bucket."""
    val = _to_decimal(gross_usd, "gross_usd")
    if val < _D("1000"):
        return BUCKET_SMALL_LT_1K
    if val < _WHALE_THRESHOLD_USD:
        return BUCKET_MEDIUM_1K_10K
    if val < _D("50000"):
        return BUCKET_WHALE_10K_50K
    return BUCKET_MEGA_50K_PLUS


def _normalize_size_bucket(raw_bucket: Any, gross_usd: Decimal) -> str:
    if raw_bucket is None:
        return classify_opportunity_size_bucket(gross_usd)
    b = _non_empty_str(raw_bucket, "opportunity_size_bucket").upper().replace("-", "_")
    alias_map = {
        "SMALL": BUCKET_SMALL_LT_1K,
        "LT_1K": BUCKET_SMALL_LT_1K,
        "MEDIUM": BUCKET_MEDIUM_1K_10K,
        "1K_10K": BUCKET_MEDIUM_1K_10K,
        "WHALE": BUCKET_WHALE_10K_50K,
        "WHALE_10K_PLUS": BUCKET_WHALE_10K_50K if gross_usd < _D("50000") else BUCKET_MEGA_50K_PLUS,
        "10K_50K": BUCKET_WHALE_10K_50K,
        "MEGA": BUCKET_MEGA_50K_PLUS,
        "50K_PLUS": BUCKET_MEGA_50K_PLUS,
    }
    norm = alias_map.get(b, b)
    if norm not in VALID_SIZE_BUCKETS:
        raise MevIntelligenceInputError(
            "invalid_size_bucket",
            f"Unsupported opportunity_size_bucket '{raw_bucket}'",
            field="opportunity_size_bucket",
        )
    return norm


def _normalize_slug(raw: str, field: str) -> str:
    s = _non_empty_str(raw, field).lower()
    cleaned = re.sub(r"[^a-z0-9_+/.-]+", "_", s).strip("_")
    if not cleaned:
        raise MevIntelligenceInputError("invalid_identifier", f"Empty normalized slug for '{field}'", field=field)
    return mask_address(cleaned) if _UNMASKED_HEX40_RE.search(cleaned) else cleaned


@dataclass(frozen=True, order=True)
class AuctionContextKey:
    """Stratification key ``(chain, protocol, opportunity_size_bucket, builder)``."""

    chain: str
    protocol: str
    opportunity_size_bucket: str
    builder: str

    def to_dict(self) -> dict[str, str]:
        return {
            "chain": self.chain,
            "protocol": self.protocol,
            "opportunity_size_bucket": self.opportunity_size_bucket,
            "builder": self.builder,
        }


@dataclass(frozen=True)
class BanditArmPosterior:
    """Exact-Decimal Beta posterior & UCB1 valuation for one discrete bid-share arm."""

    arm_bps: Decimal
    direct_pulls: int
    win_alpha: Decimal
    win_beta: Decimal
    win_prob: Decimal
    ucb_win_prob: Decimal
    revert_prob: Decimal
    retained_if_won_usd: Decimal
    expected_net_profit_usd: Decimal
    ucb_score_usd: Decimal

    def to_viewer_safe_dict(self) -> dict[str, Any]:
        return {
            "arm_bps": _fmt_dec(self.arm_bps, places=2),
            "direct_pulls": self.direct_pulls,
            "win_prob": _fmt_dec(self.win_prob, places=6),
            "ucb_win_prob": _fmt_dec(self.ucb_win_prob, places=6),
            "revert_prob": _fmt_dec(self.revert_prob, places=6),
            "retained_if_won_usd": _fmt_dec(self.retained_if_won_usd, places=6),
            "expected_net_profit_usd": _fmt_dec(self.expected_net_profit_usd, places=6),
            "ucb_score_usd": _fmt_dec(self.ucb_score_usd, places=6),
        }


@dataclass(frozen=True)
class BanditArmDecision:
    """Online contextual-bandit arm quote for a concrete auction opportunity."""

    context: AuctionContextKey
    should_bid: bool
    reason: str
    recommended_bid_share_bps: Decimal
    max_bid_share_bps: Decimal
    min_net_profit_usd: Decimal
    gross_usd: Decimal
    gas_usd: Decimal
    bid_tip_usd: Decimal
    retained_if_won_usd: Decimal
    expected_net_profit_usd: Decimal
    ucb_score_usd: Decimal
    win_prob: Decimal
    revert_prob: Decimal


@dataclass(frozen=True)
class BanditContextSchedule:
    """Learned contextual-bandit bid schedule, drift diagnostics & counterfactual capture."""

    context: AuctionContextKey
    should_bid: bool
    reason: str
    total_observations: int
    won_count: int
    uncontested_win_count: int
    outbid_count: int
    reverted_count: int
    whale_10k_count: int
    whale_10k_outbid_count: int
    uncontested_win_rate: Decimal
    whale_outbid_rate: Decimal
    mean_observed_bid_share_bps: Decimal
    reference_gross_usd: Decimal
    reference_gas_usd: Decimal
    recommended_bid_share_bps: Decimal
    max_bid_share_bps: Decimal
    min_net_profit_usd: Decimal
    expected_win_prob: Decimal
    expected_revert_prob: Decimal
    retained_if_won_usd: Decimal
    expected_net_profit_usd: Decimal
    drift_status: str
    shading_savings_usd: Decimal
    online_realized_net_usd: Decimal
    recommended_counterfactual_net_usd: Decimal
    static_50pct_counterfactual_net_usd: Decimal
    static_2gwei_counterfactual_net_usd: Decimal
    incremental_vs_static_50pct_usd: Decimal
    incremental_vs_static_2gwei_usd: Decimal
    arm_posteriors: tuple[BanditArmPosterior, ...]

    def to_viewer_safe_dict(self) -> dict[str, Any]:
        return {
            "context": self.context.to_dict(),
            "should_bid": self.should_bid,
            "reason": self.reason,
            "total_observations": self.total_observations,
            "won_count": self.won_count,
            "uncontested_win_count": self.uncontested_win_count,
            "outbid_count": self.outbid_count,
            "reverted_count": self.reverted_count,
            "whale_10k_count": self.whale_10k_count,
            "whale_10k_outbid_count": self.whale_10k_outbid_count,
            "uncontested_win_rate": _fmt_dec(self.uncontested_win_rate, places=6),
            "whale_outbid_rate": _fmt_dec(self.whale_outbid_rate, places=6),
            "mean_observed_bid_share_bps": _fmt_dec(self.mean_observed_bid_share_bps, places=2),
            "reference_gross_usd": _fmt_dec(self.reference_gross_usd, places=6),
            "reference_gas_usd": _fmt_dec(self.reference_gas_usd, places=6),
            "recommended_bid_share_bps": _fmt_dec(self.recommended_bid_share_bps, places=2),
            "max_bid_share_bps": _fmt_dec(self.max_bid_share_bps, places=2),
            "min_net_profit_usd": _fmt_dec(self.min_net_profit_usd, places=6),
            "expected_win_prob": _fmt_dec(self.expected_win_prob, places=6),
            "expected_revert_prob": _fmt_dec(self.expected_revert_prob, places=6),
            "retained_if_won_usd": _fmt_dec(self.retained_if_won_usd, places=6),
            "expected_net_profit_usd": _fmt_dec(self.expected_net_profit_usd, places=6),
            "drift_status": self.drift_status,
            "shading_savings_usd": _fmt_dec(self.shading_savings_usd, places=6),
            "online_realized_net_usd": _fmt_dec(self.online_realized_net_usd, places=6),
            "recommended_counterfactual_net_usd": _fmt_dec(self.recommended_counterfactual_net_usd, places=6),
            "static_50pct_counterfactual_net_usd": _fmt_dec(self.static_50pct_counterfactual_net_usd, places=6),
            "static_2gwei_counterfactual_net_usd": _fmt_dec(self.static_2gwei_counterfactual_net_usd, places=6),
            "incremental_vs_static_50pct_usd": _fmt_dec(self.incremental_vs_static_50pct_usd, places=6),
            "incremental_vs_static_2gwei_usd": _fmt_dec(self.incremental_vs_static_2gwei_usd, places=6),
            "arm_posteriors": [a.to_viewer_safe_dict() for a in self.arm_posteriors],
        }


@dataclass(frozen=True)
class _RecordedAuctionEvent:
    bid_share_bps: Decimal
    outcome: str
    gross_usd: Decimal
    gas_usd: Decimal
    rival_bid_share_bps: Decimal | None
    gas_used: int
    native_token_price_usd: Decimal


class _ContextBanditState:
    """Mutable internal Beta-UCB1 sufficient statistics for one ``AuctionContextKey``."""

    def __init__(self, arms: Sequence[Decimal]) -> None:
        self.direct_pulls: dict[Decimal, int] = {a: 0 for a in arms}
        self.win_successes: dict[Decimal, Decimal] = {a: _ZERO for a in arms}
        self.win_failures: dict[Decimal, Decimal] = {a: _ZERO for a in arms}
        self.revert_counts: dict[Decimal, Decimal] = {a: _ZERO for a in arms}
        self.attempt_counts: dict[Decimal, Decimal] = {a: _ZERO for a in arms}
        self.total_observations: int = 0
        self.won_count: int = 0
        self.uncontested_win_count: int = 0
        self.outbid_count: int = 0
        self.reverted_count: int = 0
        self.whale_10k_count: int = 0
        self.whale_10k_outbid_count: int = 0
        self.sum_bid_share_bps: Decimal = _ZERO
        self.sum_gross_usd: Decimal = _ZERO
        self.sum_gas_usd: Decimal = _ZERO
        self.online_realized_net_usd: Decimal = _ZERO
        self.events: list[_RecordedAuctionEvent] = []


def _validate_max_bid_share_bps(max_bid_share_bps: Numeric) -> Decimal:
    cap = _to_decimal(max_bid_share_bps, "max_bid_share_bps", allow_zero=False)
    if cap > HARD_MAX_BID_SHARE_BPS:
        raise MevIntelligenceInputError(
            "max_bid_share_exceeds_hard_ceiling",
            f"max_bid_share_bps ({cap}) exceeds hard ceiling {HARD_MAX_BID_SHARE_BPS} bps (never >= 9600)",
            field="max_bid_share_bps",
        )
    if cap < BANDIT_BID_ARMS_BPS[0]:
        raise MevIntelligenceInputError(
            "max_bid_share_below_min_arm",
            f"max_bid_share_bps ({cap}) is below lowest discrete arm {BANDIT_BID_ARMS_BPS[0]} bps",
            field="max_bid_share_bps",
        )
    return cap


def _static_2gwei_tip_usd(
    chain: str,
    gas_used: int,
    native_token_price_usd: Decimal,
    static_priority_gwei_cap: Decimal,
) -> Decimal:
    with localcontext(_CTX):
        if chain in EVM_CHAINS:
            units = _D(gas_used if gas_used > 0 else DEFAULT_EVM_FLASHLOAN_GAS_USED)
            return units * static_priority_gwei_cap * _GWEI_IN_ETH * native_token_price_usd
        if chain == "solana":
            return (_D("10000") / _LAMPORTS_PER_SOL) * native_token_price_usd
        return (_D("1000000") / _MIST_PER_SUI) * native_token_price_usd


class ContextualAuctionBandit:
    """Exact-Decimal deterministic contextual bandit (Beta-posterior + Clipped-UCB1) over builder bid arms."""

    def __init__(
        self,
        *,
        arms_bps: Sequence[Numeric] = BANDIT_BID_ARMS_BPS,
        max_bid_share_bps: Numeric = HARD_MAX_BID_SHARE_BPS,
        min_net_profit_usd: Numeric = _D("10"),
        ucb_exploration_c: Numeric = _D("0.35"),
        prior_win_alpha: Numeric = _D("0.25"),
        prior_win_beta: Numeric = _D("0.25"),
        prior_revert_alpha: Numeric = _D("0.10"),
        prior_revert_beta: Numeric = _D("9.90"),
        static_priority_gwei_cap: Numeric = _TWO,
    ) -> None:
        parsed_arms = tuple(sorted({_to_decimal(a, "arms_bps", allow_zero=False) for a in arms_bps}))
        if not parsed_arms:
            raise MevIntelligenceInputError("empty_arms", "At least one bandit arm is required", field="arms_bps")
        if parsed_arms[-1] > HARD_MAX_BID_SHARE_BPS:
            raise MevIntelligenceInputError(
                "arm_exceeds_hard_ceiling",
                f"Bandit arm {parsed_arms[-1]} exceeds hard ceiling {HARD_MAX_BID_SHARE_BPS} bps",
                field="arms_bps",
            )
        self._arms: tuple[Decimal, ...] = parsed_arms
        self._max_bid_share_bps: Decimal = _validate_max_bid_share_bps(max_bid_share_bps)
        self._min_net_profit_usd: Decimal = _to_decimal(
            min_net_profit_usd,
            "min_net_profit_usd",
            allow_zero=False,
        )
        self._ucb_c: Decimal = _to_decimal(ucb_exploration_c, "ucb_exploration_c")
        self._prior_win_alpha: Decimal = _to_decimal(prior_win_alpha, "prior_win_alpha", allow_zero=False)
        self._prior_win_beta: Decimal = _to_decimal(prior_win_beta, "prior_win_beta", allow_zero=False)
        self._prior_revert_alpha: Decimal = _to_decimal(prior_revert_alpha, "prior_revert_alpha", allow_zero=False)
        self._prior_revert_beta: Decimal = _to_decimal(prior_revert_beta, "prior_revert_beta", allow_zero=False)
        self._static_gwei_cap: Decimal = _to_decimal(
            static_priority_gwei_cap,
            "static_priority_gwei_cap",
            allow_zero=False,
        )
        self._states: dict[AuctionContextKey, _ContextBanditState] = {}

    @property
    def arms_bps(self) -> tuple[Decimal, ...]:
        return self._arms

    @property
    def max_bid_share_bps(self) -> Decimal:
        return self._max_bid_share_bps

    @property
    def min_net_profit_usd(self) -> Decimal:
        return self._min_net_profit_usd

    def make_context(
        self,
        *,
        chain: str,
        protocol: str,
        gross_usd: Numeric,
        opportunity_size_bucket: str | None = None,
        builder: str = "default_builder",
    ) -> AuctionContextKey:
        c = _non_empty_str(chain, "chain").lower()
        if c not in SUPPORTED_CHAINS:
            raise MevIntelligenceInputError("unsupported_chain", f"Unsupported chain '{c}'", field="chain")
        g_usd = _to_decimal(gross_usd, "gross_usd", allow_zero=False)
        p_slug = _normalize_slug(protocol, "protocol")
        b_slug = _normalize_slug(builder, "builder")
        bucket = _normalize_size_bucket(opportunity_size_bucket, g_usd)
        return AuctionContextKey(
            chain=c,
            protocol=p_slug,
            opportunity_size_bucket=bucket,
            builder=b_slug,
        )

    def _closest_arm(self, bid_share_bps: Decimal) -> Decimal:
        with localcontext(_CTX):
            return min(self._arms, key=lambda a: (abs(a - bid_share_bps), a))

    def observe(
        self,
        record: Mapping[str, Any] | None = None,
        *,
        chain: str | None = None,
        protocol: str | None = None,
        opportunity_size_bucket: str | None = None,
        builder: str = "default_builder",
        bid_share_bps: Numeric | None = None,
        outcome: str | None = None,
        gross_usd: Numeric | None = None,
        gas_usd: Numeric = _ZERO,
        rival_bid_share_bps: Numeric | None = None,
        now_ms: int | None = None,
    ) -> AuctionContextKey:
        """Update contextual-bandit posteriors from one observed clean builder auction outcome."""
        if record is not None:
            if not isinstance(record, Mapping):
                raise MevIntelligenceInputError("invalid_record", "Auction outcome record must be a mapping")
            _enforce_zero_trust_payload(record)
            _enforce_clean_backrun_record(record, context_label="auction_outcome")
            if now_ms is not None and record.get("timestamp_ms") is not None:
                checked_now = _validate_now_ms(now_ms)
                ts = _to_int(record["timestamp_ms"], "timestamp_ms", allow_zero=False)
                if ts > checked_now:
                    raise MevIntelligenceInputError(
                        "future_timestamp_forbidden",
                        f"Auction timestamp_ms ({ts}) > now_ms ({checked_now})",
                        field="timestamp_ms",
                    )
            c_val = _non_empty_str(record.get("chain", chain), "chain")
            p_val = _non_empty_str(record.get("protocol", protocol), "protocol")
            b_val = str(record.get("builder") or builder or "default_builder")
            bucket_raw = record.get("opportunity_size_bucket", opportunity_size_bucket)
            g_raw = record.get("gross_usd", record.get("pre_tip_surplus_usd", gross_usd))
            gas_raw = record.get("gas_usd", record.get("base_gas_usd", gas_usd))
            bid_raw = record.get("bid_share_bps", record.get("arm_bps", bid_share_bps))
            out_raw = record.get("outcome", outcome)
            rival_raw = record.get("rival_bid_share_bps", rival_bid_share_bps)
            gas_used = (
                _to_int(record["gas_used"], "gas_used", allow_zero=False)
                if record.get("gas_used") is not None
                else DEFAULT_EVM_FLASHLOAN_GAS_USED
            )
            c_low = c_val.strip().lower()
            native_px = (
                _to_decimal(record["native_token_price_usd"], "native_token_price_usd", allow_zero=False)
                if record.get("native_token_price_usd") is not None
                else DEFAULT_CHAIN_NATIVE_PRICE_USD.get(c_low, _ONE)
            )
        else:
            c_val = _non_empty_str(chain, "chain")
            p_val = _non_empty_str(protocol, "protocol")
            b_val = builder
            bucket_raw = opportunity_size_bucket
            g_raw = gross_usd
            gas_raw = gas_usd
            bid_raw = bid_share_bps
            out_raw = outcome
            rival_raw = rival_bid_share_bps
            gas_used = DEFAULT_EVM_FLASHLOAN_GAS_USED
            native_px = DEFAULT_CHAIN_NATIVE_PRICE_USD.get(c_val.strip().lower(), _ONE)

        g_dec = _to_decimal(g_raw, "gross_usd", allow_zero=False)
        gas_dec = _to_decimal(gas_raw, "gas_usd")
        bid_dec = _to_decimal(bid_raw, "bid_share_bps")
        if bid_dec > _BPS:
            raise MevIntelligenceInputError(
                "bid_share_exceeds_100pct",
                f"bid_share_bps ({bid_dec}) cannot exceed 10000",
                field="bid_share_bps",
            )
        rival_dec: Decimal | None = None
        if rival_raw is not None:
            rival_dec = _to_decimal(rival_raw, "rival_bid_share_bps")
            if rival_dec > _BPS:
                raise MevIntelligenceInputError(
                    "rival_bid_share_exceeds_100pct",
                    f"rival_bid_share_bps ({rival_dec}) cannot exceed 10000",
                    field="rival_bid_share_bps",
                )

        out_norm = _non_empty_str(out_raw, "outcome").upper()
        if out_norm not in VALID_AUCTION_OUTCOMES:
            raise MevIntelligenceInputError(
                "invalid_auction_outcome",
                f"Outcome '{out_norm}' must be one of {sorted(VALID_AUCTION_OUTCOMES)}",
                field="outcome",
            )

        ctx = self.make_context(
            chain=c_val,
            protocol=p_val,
            gross_usd=g_dec,
            opportunity_size_bucket=bucket_raw,
            builder=b_val,
        )
        state = self._states.setdefault(ctx, _ContextBanditState(self._arms))

        with localcontext(_CTX):
            nearest_arm = self._closest_arm(bid_dec)
            state.direct_pulls[nearest_arm] += 1
            state.total_observations += 1
            state.sum_bid_share_bps += bid_dec
            state.sum_gross_usd += g_dec
            state.sum_gas_usd += gas_dec

            is_whale = g_dec >= _WHALE_THRESHOLD_USD
            if is_whale:
                state.whale_10k_count += 1

            if out_norm == OUTCOME_REVERTED:
                state.reverted_count += 1
                state.online_realized_net_usd -= gas_dec
                # Revert updates attempt + revert count on the executed arm (plus light global spillover)
                for a in self._arms:
                    w = _ONE if a == nearest_arm else _D("0.25")
                    state.attempt_counts[a] += w
                    state.revert_counts[a] += w
                state.win_failures[nearest_arm] += _ONE
            elif out_norm == OUTCOME_UNCONTESTED_WIN:
                state.uncontested_win_count += 1
                state.online_realized_net_usd += (_ONE - bid_dec / _BPS) * g_dec
                # Uncontested block: zero competing same-block rival, so every clean arm wins
                for a in self._arms:
                    state.attempt_counts[a] += _ONE
                    state.win_successes[a] += _ONE
            elif out_norm == OUTCOME_WON:
                state.won_count += 1
                state.online_realized_net_usd += (_ONE - bid_dec / _BPS) * g_dec
                for a in self._arms:
                    state.attempt_counts[a] += _ONE
                    if rival_dec is not None:
                        if a > rival_dec:
                            state.win_successes[a] += _ONE
                        else:
                            state.win_failures[a] += _ONE
                    elif a >= bid_dec:
                        # Monotone sealed-auction dominance: any bid >= winning bid also wins
                        state.win_successes[a] += _ONE
            else:  # OUTBID_BY_RIVAL
                state.outbid_count += 1
                if is_whale:
                    state.whale_10k_outbid_count += 1
                for a in self._arms:
                    state.attempt_counts[a] += _ONE
                    if rival_dec is not None:
                        if a <= rival_dec:
                            state.win_failures[a] += _ONE
                        else:
                            state.win_successes[a] += _ONE
                    elif a <= bid_dec:
                        # Monotone sealed-auction dominance: any bid <= losing bid also loses
                        state.win_failures[a] += _ONE

            state.events.append(
                _RecordedAuctionEvent(
                    bid_share_bps=bid_dec,
                    outcome=out_norm,
                    gross_usd=g_dec,
                    gas_usd=gas_dec,
                    rival_bid_share_bps=rival_dec,
                    gas_used=gas_used,
                    native_token_price_usd=native_px,
                )
            )

        return ctx

    def _compute_arm_posteriors(
        self,
        state: _ContextBanditState | None,
        *,
        gross_usd: Decimal,
        gas_usd: Decimal,
        effective_max_bps: Decimal,
    ) -> tuple[BanditArmPosterior, ...]:
        eligible_arms = tuple(a for a in self._arms if a <= effective_max_bps)
        total_obs = state.total_observations if state is not None else 0

        posteriors: list[BanditArmPosterior] = []
        with localcontext(_CTX):
            log_term = _D(total_obs + 2).ln()
            for arm in eligible_arms:
                s_win = state.win_successes[arm] if state is not None else _ZERO
                f_win = state.win_failures[arm] if state is not None else _ZERO
                pulls = state.direct_pulls[arm] if state is not None else 0
                rev_cnt = state.revert_counts[arm] if state is not None else _ZERO
                att_cnt = state.attempt_counts[arm] if state is not None else _ZERO

                alpha_w = self._prior_win_alpha + s_win
                beta_w = self._prior_win_beta + f_win
                n_eff = alpha_w + beta_w
                win_prob = alpha_w / n_eff

                ucb_radius = self._ucb_c * (log_term / n_eff).sqrt()
                ucb_win_prob = min(_ONE, win_prob + ucb_radius)

                alpha_r = self._prior_revert_alpha + rev_cnt
                beta_r = self._prior_revert_beta + max(_ZERO, att_cnt - rev_cnt)
                revert_prob = alpha_r / (alpha_r + beta_r)

                retained_if_won = (_ONE - arm / _BPS) * gross_usd
                expected_net = win_prob * retained_if_won - revert_prob * gas_usd
                ucb_score = ucb_win_prob * retained_if_won - revert_prob * gas_usd

                posteriors.append(
                    BanditArmPosterior(
                        arm_bps=arm,
                        direct_pulls=pulls,
                        win_alpha=alpha_w,
                        win_beta=beta_w,
                        win_prob=win_prob,
                        ucb_win_prob=ucb_win_prob,
                        revert_prob=revert_prob,
                        retained_if_won_usd=retained_if_won,
                        expected_net_profit_usd=expected_net,
                        ucb_score_usd=ucb_score,
                    )
                )
        return tuple(posteriors)

    def select_arm(
        self,
        context: AuctionContextKey | None = None,
        *,
        chain: str | None = None,
        protocol: str | None = None,
        opportunity_size_bucket: str | None = None,
        builder: str = "default_builder",
        gross_usd: Numeric,
        gas_usd: Numeric = _ZERO,
        max_bid_share_bps: Numeric | None = None,
        min_net_profit_usd: Numeric | None = None,
        explore: bool = True,
    ) -> BanditArmDecision:
        """Select optimal profit-preserving discrete arm (UCB1 when ``explore=True``, posterior mean otherwise)."""
        g_dec = _to_decimal(gross_usd, "gross_usd", allow_zero=False)
        gas_dec = _to_decimal(gas_usd, "gas_usd")
        eff_max = (
            _validate_max_bid_share_bps(max_bid_share_bps)
            if max_bid_share_bps is not None
            else self._max_bid_share_bps
        )
        eff_min_net = (
            _to_decimal(min_net_profit_usd, "min_net_profit_usd", allow_zero=False)
            if min_net_profit_usd is not None
            else self._min_net_profit_usd
        )

        ctx = (
            context
            if context is not None
            else self.make_context(
                chain=_non_empty_str(chain, "chain"),
                protocol=_non_empty_str(protocol, "protocol"),
                gross_usd=g_dec,
                opportunity_size_bucket=opportunity_size_bucket,
                builder=builder,
            )
        )
        state = self._states.get(ctx)
        posteriors = self._compute_arm_posteriors(
            state,
            gross_usd=g_dec,
            gas_usd=gas_dec,
            effective_max_bps=eff_max,
        )

        viable = [
            p
            for p in posteriors
            if p.retained_if_won_usd >= eff_min_net and p.expected_net_profit_usd >= eff_min_net
        ]
        if not viable:
            return BanditArmDecision(
                context=ctx,
                should_bid=False,
                reason="EXPECTED_NET_BELOW_MIN_PROFIT",
                recommended_bid_share_bps=_ZERO,
                max_bid_share_bps=eff_max,
                min_net_profit_usd=eff_min_net,
                gross_usd=g_dec,
                gas_usd=gas_dec,
                bid_tip_usd=_ZERO,
                retained_if_won_usd=_ZERO,
                expected_net_profit_usd=_ZERO,
                ucb_score_usd=_ZERO,
                win_prob=_ZERO,
                revert_prob=_ZERO,
            )

        if explore:
            best = max(viable, key=lambda p: (p.ucb_score_usd, p.expected_net_profit_usd, -p.arm_bps))
            reason = "CONTEXTUAL_UCB1_ARM"
        else:
            best = max(viable, key=lambda p: (p.expected_net_profit_usd, p.ucb_score_usd, -p.arm_bps))
            reason = "CONTEXTUAL_POSTERIOR_OPTIMAL_ARM"

        with localcontext(_CTX):
            tip_usd = (g_dec * best.arm_bps) / _BPS

        return BanditArmDecision(
            context=ctx,
            should_bid=True,
            reason=reason,
            recommended_bid_share_bps=best.arm_bps,
            max_bid_share_bps=eff_max,
            min_net_profit_usd=eff_min_net,
            gross_usd=g_dec,
            gas_usd=gas_dec,
            bid_tip_usd=tip_usd,
            retained_if_won_usd=best.retained_if_won_usd,
            expected_net_profit_usd=best.expected_net_profit_usd,
            ucb_score_usd=best.ucb_score_usd,
            win_prob=best.win_prob,
            revert_prob=best.revert_prob,
        )

    def _counterfactual_replay(
        self,
        ctx: AuctionContextKey,
        state: _ContextBanditState,
        *,
        recommended_bps: Decimal,
        should_bid: bool,
        min_net_profit_usd: Decimal,
    ) -> tuple[Decimal, Decimal, Decimal]:
        """Compute counterfactual net USD for recommended arm, static 50% cap, and static 2-gwei cap."""
        if not state.events:
            return _ZERO, _ZERO, _ZERO

        # Infer context rival clearing floor from observed losses when explicit rival_bid_share_bps is absent
        max_losing_bps = max(
            (ev.bid_share_bps for ev in state.events if ev.outcome == OUTCOME_OUTBID_BY_RIVAL),
            default=_ZERO,
        )

        rec_net = _ZERO
        s50_net = _ZERO
        g2_net = _ZERO

        with localcontext(_CTX):
            for ev in state.events:
                if ev.outcome == OUTCOME_REVERTED:
                    if should_bid and (_ONE - recommended_bps / _BPS) * ev.gross_usd >= min_net_profit_usd:
                        rec_net -= ev.gas_usd
                    if (_ONE - _STATIC_50PCT_BPS / _BPS) * ev.gross_usd >= min_net_profit_usd:
                        s50_net -= ev.gas_usd
                    g2_tip = _static_2gwei_tip_usd(
                        ctx.chain,
                        ev.gas_used,
                        ev.native_token_price_usd,
                        self._static_gwei_cap,
                    )
                    if ev.gross_usd - g2_tip >= min_net_profit_usd and g2_tip > _ZERO:
                        g2_net -= ev.gas_usd
                    continue

                if ev.outcome == OUTCOME_UNCONTESTED_WIN:
                    rival_threshold = _ZERO
                elif ev.rival_bid_share_bps is not None:
                    rival_threshold = ev.rival_bid_share_bps
                elif ev.outcome == OUTCOME_OUTBID_BY_RIVAL:
                    rival_threshold = max(ev.bid_share_bps, max_losing_bps)
                else:  # WON without explicit rival_bid_share_bps
                    rival_threshold = max_losing_bps if max_losing_bps > _ZERO else max(_ZERO, ev.bid_share_bps - _D("1"))

                def _eval_policy(policy_bps: Decimal, *, uncontested: bool) -> Decimal:
                    retained = (_ONE - policy_bps / _BPS) * ev.gross_usd
                    if retained < min_net_profit_usd or policy_bps <= _ZERO:
                        return _ZERO
                    if uncontested or policy_bps > rival_threshold:
                        return retained
                    return _ZERO

                is_unc = ev.outcome == OUTCOME_UNCONTESTED_WIN
                min_block0_bundle_bps = _D("1000")
                if should_bid:
                    rec_net += _eval_policy(recommended_bps, uncontested=is_unc)
                s50_net += _eval_policy(_STATIC_50PCT_BPS, uncontested=is_unc)

                g2_tip = _static_2gwei_tip_usd(
                    ctx.chain,
                    ev.gas_used,
                    ev.native_token_price_usd,
                    self._static_gwei_cap,
                )
                if ev.gross_usd > min_net_profit_usd and g2_tip > _ZERO:
                    capped_g2_tip = min(g2_tip, ev.gross_usd - min_net_profit_usd)
                    g2_bps = (capped_g2_tip / ev.gross_usd) * _BPS
                    # Block-0 private bundle inclusion requires clearing credible builder priority reserve (>=1000 bps)
                    if (is_unc and g2_bps >= min_block0_bundle_bps) or (not is_unc and g2_bps > rival_threshold):
                        g2_net += ev.gross_usd - capped_g2_tip

        return rec_net, s50_net, g2_net

    def build_schedules(
        self,
        *,
        max_bid_share_bps: Numeric | None = None,
        min_net_profit_usd: Numeric | None = None,
    ) -> tuple[BanditContextSchedule, ...]:
        """Export deterministic schedules, drift alerts, and counterfactual gains across all observed contexts."""
        eff_max = (
            _validate_max_bid_share_bps(max_bid_share_bps)
            if max_bid_share_bps is not None
            else self._max_bid_share_bps
        )
        eff_min_net = (
            _to_decimal(min_net_profit_usd, "min_net_profit_usd", allow_zero=False)
            if min_net_profit_usd is not None
            else self._min_net_profit_usd
        )

        schedules: list[BanditContextSchedule] = []
        with localcontext(_CTX):
            for ctx in sorted(self._states):
                state = self._states[ctx]
                n_obs = state.total_observations
                ref_gross = state.sum_gross_usd / _D(n_obs)
                ref_gas = state.sum_gas_usd / _D(n_obs)
                mean_obs_bps = state.sum_bid_share_bps / _D(n_obs)

                non_revert = max(0, n_obs - state.reverted_count)
                uncontested_rate = (
                    _D(state.uncontested_win_count) / _D(non_revert)
                    if non_revert > 0
                    else _ZERO
                )
                whale_outbid_rate = (
                    _D(state.whale_10k_outbid_count) / _D(state.whale_10k_count)
                    if state.whale_10k_count > 0
                    else _ZERO
                )

                posteriors = self._compute_arm_posteriors(
                    state,
                    gross_usd=ref_gross,
                    gas_usd=ref_gas,
                    effective_max_bps=eff_max,
                )
                viable = [
                    p
                    for p in posteriors
                    if p.retained_if_won_usd >= eff_min_net and p.expected_net_profit_usd >= eff_min_net
                ]

                is_starved = whale_outbid_rate > _D("0.60")
                if not viable:
                    should_bid = False
                    reason = "EXPECTED_NET_BELOW_MIN_PROFIT"
                    rec_bps = _ZERO
                    exp_win = _ZERO
                    exp_rev = posteriors[0].revert_prob if posteriors else _ZERO
                    ret_won = _ZERO
                    exp_net = _ZERO
                else:
                    should_bid = True
                    # Only use UCB blind step-up when ZERO arm has any positive win evidence yet;
                    # once wins (direct or counterfactual rival clearing) exist, pick posterior-expected-USD maximizer.
                    has_any_win_evidence = any(state.win_successes[p.arm_bps] > _ZERO for p in viable)
                    if is_starved and not has_any_win_evidence:
                        max_failed = max(
                            (
                                max(ev.bid_share_bps, ev.rival_bid_share_bps or _ZERO)
                                for ev in state.events
                                if ev.outcome == OUTCOME_OUTBID_BY_RIVAL
                            ),
                            default=_ZERO,
                        )
                        above_failed = [p for p in viable if p.arm_bps > max_failed]
                        pool = above_failed if above_failed else viable
                        best = max(pool, key=lambda p: (p.ucb_score_usd, p.expected_net_profit_usd, -p.arm_bps))
                        reason = "STARVATION_UCB_STEP_UP"
                    else:
                        best = max(viable, key=lambda p: (p.expected_net_profit_usd, p.ucb_score_usd, -p.arm_bps))
                        reason = "POSTERIOR_OPTIMAL_BID_SHARE"
                    rec_bps = best.arm_bps
                    exp_win = best.win_prob
                    exp_rev = best.revert_prob
                    ret_won = best.retained_if_won_usd
                    exp_net = best.expected_net_profit_usd

                shading_savings_per_tx = (
                    max(_ZERO, ((mean_obs_bps - rec_bps) / _BPS) * ref_gross)
                    if should_bid and mean_obs_bps > rec_bps
                    else _ZERO
                )
                total_shading_savings = shading_savings_per_tx * _D(state.uncontested_win_count)

                if is_starved:
                    drift_status = DRIFT_OUTBID_STARVATION
                elif uncontested_rate > _D("0.90") and total_shading_savings > _ZERO:
                    drift_status = DRIFT_OVERBIDDING
                elif n_obs > 0 and (_D(state.reverted_count) / _D(n_obs)) > _D("0.25"):
                    drift_status = DRIFT_REVERT_ELEVATED
                else:
                    drift_status = DRIFT_CALIBRATED

                rec_cf, s50_cf, g2_cf = self._counterfactual_replay(
                    ctx,
                    state,
                    recommended_bps=rec_bps,
                    should_bid=should_bid,
                    min_net_profit_usd=eff_min_net,
                )

                schedules.append(
                    BanditContextSchedule(
                        context=ctx,
                        should_bid=should_bid,
                        reason=reason,
                        total_observations=n_obs,
                        won_count=state.won_count,
                        uncontested_win_count=state.uncontested_win_count,
                        outbid_count=state.outbid_count,
                        reverted_count=state.reverted_count,
                        whale_10k_count=state.whale_10k_count,
                        whale_10k_outbid_count=state.whale_10k_outbid_count,
                        uncontested_win_rate=uncontested_rate,
                        whale_outbid_rate=whale_outbid_rate,
                        mean_observed_bid_share_bps=mean_obs_bps,
                        reference_gross_usd=ref_gross,
                        reference_gas_usd=ref_gas,
                        recommended_bid_share_bps=rec_bps,
                        max_bid_share_bps=eff_max,
                        min_net_profit_usd=eff_min_net,
                        expected_win_prob=exp_win,
                        expected_revert_prob=exp_rev,
                        retained_if_won_usd=ret_won,
                        expected_net_profit_usd=exp_net,
                        drift_status=drift_status,
                        shading_savings_usd=total_shading_savings,
                        online_realized_net_usd=state.online_realized_net_usd,
                        recommended_counterfactual_net_usd=rec_cf,
                        static_50pct_counterfactual_net_usd=s50_cf,
                        static_2gwei_counterfactual_net_usd=g2_cf,
                        incremental_vs_static_50pct_usd=rec_cf - s50_cf,
                        incremental_vs_static_2gwei_usd=rec_cf - g2_cf,
                        arm_posteriors=posteriors,
                    )
                )

        return tuple(schedules)


def optimize_bid_schedule(
    auction_outcomes: Sequence[Mapping[str, Any]],
    *,
    now_ms: int,
    max_bid_share_bps: Numeric = HARD_MAX_BID_SHARE_BPS,
    min_net_profit_usd: Numeric = _D("10"),
    ucb_exploration_c: Numeric = _D("0.35"),
    static_priority_gwei_cap: Numeric = _TWO,
) -> tuple[BanditContextSchedule, ...]:
    """Ingest observed builder auction outcomes and emit stratified contextual-bandit schedules."""
    checked_now = _validate_now_ms(now_ms)
    if not isinstance(auction_outcomes, Sequence) or isinstance(auction_outcomes, (str, bytes)):
        raise MevIntelligenceInputError(
            "invalid_auction_outcomes",
            "'auction_outcomes' must be a sequence of mappings",
            field="auction_outcomes",
        )
    bandit = ContextualAuctionBandit(
        max_bid_share_bps=max_bid_share_bps,
        min_net_profit_usd=min_net_profit_usd,
        ucb_exploration_c=ucb_exploration_c,
        static_priority_gwei_cap=static_priority_gwei_cap,
    )
    for rec in auction_outcomes:
        bandit.observe(rec, now_ms=checked_now)
    return bandit.build_schedules()


# ---------------------------------------------------------------------------
# 2. Cross-Chain Gas-Reserve & Capital ROI Allocator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GasReserveRecommendation:
    """Per-chain / per-bot gas-reserve marginal ROI & floor-preserving advisory recommendation."""

    sleeve_name: str
    bot_id: str
    chain: str
    native_gas_token: str
    expected_hourly_net_usd: Decimal
    opportunity_starved_ratio: Decimal
    win_rate: Decimal
    avg_gas_burn_usd: Decimal
    current_gas_reserve_usd: Decimal
    min_gas_floor_usd: Decimal
    deployable_above_floor_usd: Decimal
    reserve_to_floor_ratio: Decimal
    average_hourly_roi_per_usd: Decimal
    marginal_hourly_roi_per_usd: Decimal
    action: str
    recommended_target_reserve_usd: Decimal
    advisory_top_up_usd: Decimal
    rationale: str

    def to_viewer_safe_dict(self) -> dict[str, Any]:
        return {
            "sleeve_name": self.sleeve_name,
            "bot_id": self.bot_id,
            "chain": self.chain,
            "native_gas_token": self.native_gas_token,
            "expected_hourly_net_usd": _fmt_dec(self.expected_hourly_net_usd, places=6),
            "opportunity_starved_ratio": _fmt_dec(self.opportunity_starved_ratio, places=6),
            "win_rate": _fmt_dec(self.win_rate, places=6),
            "avg_gas_burn_usd": _fmt_dec(self.avg_gas_burn_usd, places=6),
            "current_gas_reserve_usd": _fmt_dec(self.current_gas_reserve_usd, places=6),
            "min_gas_floor_usd": _fmt_dec(self.min_gas_floor_usd, places=6),
            "deployable_above_floor_usd": _fmt_dec(self.deployable_above_floor_usd, places=6),
            "reserve_to_floor_ratio": _fmt_dec(self.reserve_to_floor_ratio, places=4),
            "average_hourly_roi_per_usd": _fmt_dec(self.average_hourly_roi_per_usd, places=6),
            "marginal_hourly_roi_per_usd": _fmt_dec(self.marginal_hourly_roi_per_usd, places=6),
            "action": self.action,
            "recommended_target_reserve_usd": _fmt_dec(self.recommended_target_reserve_usd, places=6),
            "advisory_top_up_usd": _fmt_dec(self.advisory_top_up_usd, places=6),
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class GasReserveAllocationPlan:
    """Cross-chain advisory gas-reserve ROI summary (never moves live funds automatically)."""

    now_ms: int
    advisory_only: bool
    auto_transfer_capable: bool
    owner_approval_required: bool
    total_current_gas_reserve_usd: Decimal
    total_min_gas_floor_usd: Decimal
    total_expected_hourly_net_usd: Decimal
    total_advisory_top_up_usd: Decimal
    all_floors_respected: bool
    recommendations: tuple[GasReserveRecommendation, ...]

    def to_viewer_safe_dict(self) -> dict[str, Any]:
        return {
            "now_ms": self.now_ms,
            "advisory_only": self.advisory_only,
            "auto_transfer_capable": self.auto_transfer_capable,
            "owner_approval_required": self.owner_approval_required,
            "total_current_gas_reserve_usd": _fmt_dec(self.total_current_gas_reserve_usd, places=6),
            "total_min_gas_floor_usd": _fmt_dec(self.total_min_gas_floor_usd, places=6),
            "total_expected_hourly_net_usd": _fmt_dec(self.total_expected_hourly_net_usd, places=6),
            "total_advisory_top_up_usd": _fmt_dec(self.total_advisory_top_up_usd, places=6),
            "all_floors_respected": self.all_floors_respected,
            "recommendations": [r.to_viewer_safe_dict() for r in self.recommendations],
        }


def compute_gas_reserve_allocation(
    sleeves: Sequence[Mapping[str, Any]],
    *,
    now_ms: int,
    roi_prioritize_threshold: Numeric = _D("0.25"),
    advisory_top_up_budget_usd: Numeric = _ZERO,
) -> GasReserveAllocationPlan:
    """Compute exact marginal ``$/hour per $1 gas reserve`` ROI and floor-safe advisory actions."""
    checked_now = _validate_now_ms(now_ms)
    roi_thresh = _to_decimal(roi_prioritize_threshold, "roi_prioritize_threshold", allow_zero=False)
    extra_budget = _to_decimal(advisory_top_up_budget_usd, "advisory_top_up_budget_usd")

    if not isinstance(sleeves, Sequence) or isinstance(sleeves, (str, bytes)) or len(sleeves) == 0:
        raise MevIntelligenceInputError(
            "empty_sleeves",
            "'sleeves' must be a non-empty sequence of sleeve telemetry dicts",
            field="sleeves",
        )

    parsed_rows: list[dict[str, Any]] = []
    seen_sleeves: set[str] = set()

    with localcontext(_CTX):
        for idx, item in enumerate(sleeves):
            if not isinstance(item, Mapping):
                raise MevIntelligenceInputError(
                    "invalid_sleeve_entry",
                    f"Sleeve[{idx}] must be a mapping",
                    field=f"sleeves[{idx}]",
                )
            _enforce_zero_trust_payload(item, path=f"sleeves[{idx}]")
            _enforce_clean_backrun_record(item, context_label=f"sleeves[{idx}]")

            name = _non_empty_str(item.get("sleeve_name") or item.get("name"), f"sleeves[{idx}].sleeve_name")
            if name in seen_sleeves:
                raise MevIntelligenceInputError(
                    "duplicate_sleeve_name",
                    f"Duplicate sleeve '{name}'",
                    field="sleeve_name",
                )
            seen_sleeves.add(name)

            meta = DEFAULT_SLEEVE_METADATA.get(name)
            raw_chain = str(item.get("chain") or (meta[1] if meta else "")).strip().lower()
            if not raw_chain or raw_chain not in SUPPORTED_CHAINS:
                raise MevIntelligenceInputError(
                    "unsupported_chain",
                    f"Unsupported or missing chain '{raw_chain}' for sleeve '{name}'",
                    field="chain",
                )
            bot_id = _non_empty_str(item.get("bot_id") or (meta[0] if meta else BOT_EVM_HIDDEN_EDGES), "bot_id")
            native_tok = _non_empty_str(
                item.get("native_gas_token") or (meta[2] if meta else CHAIN_NATIVE_GAS_TOKEN[raw_chain]),
                "native_gas_token",
            ).upper()

            exp_hr = _to_decimal(item.get("expected_hourly_net_usd"), "expected_hourly_net_usd")
            starved = _to_decimal(item.get("opportunity_starved_ratio"), "opportunity_starved_ratio")
            if starved > _ONE:
                raise MevIntelligenceInputError(
                    "ratio_out_of_bounds",
                    f"opportunity_starved_ratio ({starved}) must be in [0, 1]",
                    field="opportunity_starved_ratio",
                )
            win_rate = _to_decimal(item.get("win_rate"), "win_rate")
            if win_rate > _ONE:
                raise MevIntelligenceInputError(
                    "ratio_out_of_bounds",
                    f"win_rate ({win_rate}) must be in [0, 1]",
                    field="win_rate",
                )
            avg_burn = _to_decimal(item.get("avg_gas_burn_usd"), "avg_gas_burn_usd")
            cur_res = _to_decimal(item.get("current_gas_reserve_usd"), "current_gas_reserve_usd")

            raw_floor = item.get("min_gas_floor_usd")
            if raw_floor is None:
                raw_floor = DEFAULT_CHAIN_GAS_FLOOR_USD.get(native_tok, _D("50"))
            min_floor = _to_decimal(raw_floor, "min_gas_floor_usd", allow_zero=False)

            deployable = max(_ZERO, cur_res - min_floor)
            floor_ratio = cur_res / min_floor
            eff_denom = max(cur_res, min_floor)
            avg_roi = exp_hr / eff_denom
            gas_eff = (exp_hr / (exp_hr + avg_burn)) if exp_hr > _ZERO else _ZERO
            marginal_roi = avg_roi * (_ONE + starved * win_rate) * gas_eff

            # Deterministic 4-way classification respecting native gas floors first
            urgent_ceiling = min_floor * _D("1.20")
            low_attempt_runway = avg_burn > _ZERO and exp_hr > _ZERO and deployable < (avg_burn * _D("8"))

            if cur_res < urgent_ceiling or low_attempt_runway:
                action = GAS_ACTION_TOP_UP_URGENT
                mandatory_top_up = max(
                    min_floor * _D("1.50") - cur_res,
                    (min_floor + avg_burn * _D("12")) - cur_res,
                    min_floor - cur_res,
                    _ZERO,
                )
                rationale = (
                    f"{native_tok} reserve (${_fmt_dec(cur_res, places=2)}) is below safe 1.20x floor "
                    f"(${_fmt_dec(urgent_ceiling, places=2)}); owner top-up required to protect {native_tok} floor."
                )
            elif starved >= _D("0.40") and (
                win_rate <= _D("0.30") or marginal_roi < _D("0.08") or cur_res >= min_floor * _TWO
            ):
                action = GAS_ACTION_STARVED_INVESTIGATE
                mandatory_top_up = _ZERO
                rationale = (
                    f"High opportunity starvation ({_fmt_dec(starved * _HUNDRED, places=1)}%) despite healthy "
                    f"{native_tok} reserve (${_fmt_dec(cur_res, places=2)}); audit RPC lag, bid ceiling, or flash cap."
                )
            elif marginal_roi >= roi_thresh and win_rate > _D("0.30"):
                action = GAS_ACTION_PRIORITIZE
                mandatory_top_up = _ZERO
                rationale = (
                    f"High marginal gas ROI (${_fmt_dec(marginal_roi, places=4)}/hr per $1 {native_tok} reserve) "
                    f"at {_fmt_dec(win_rate * _HUNDRED, places=1)}% win rate; prioritize incremental {native_tok} buffer."
                )
            else:
                action = GAS_ACTION_HOLD
                mandatory_top_up = _ZERO
                rationale = (
                    f"Healthy {native_tok} floor coverage ({_fmt_dec(floor_ratio, places=2)}x) and steady marginal ROI "
                    f"(${_fmt_dec(marginal_roi, places=4)}/hr per $1); hold current reserve."
                )

            parsed_rows.append(
                {
                    "sleeve_name": name,
                    "bot_id": bot_id,
                    "chain": raw_chain,
                    "native_gas_token": native_tok,
                    "expected_hourly_net_usd": exp_hr,
                    "opportunity_starved_ratio": starved,
                    "win_rate": win_rate,
                    "avg_gas_burn_usd": avg_burn,
                    "current_gas_reserve_usd": cur_res,
                    "min_gas_floor_usd": min_floor,
                    "deployable_above_floor_usd": deployable,
                    "reserve_to_floor_ratio": floor_ratio,
                    "average_hourly_roi_per_usd": avg_roi,
                    "marginal_hourly_roi_per_usd": marginal_roi,
                    "action": action,
                    "mandatory_top_up": mandatory_top_up,
                    "rationale": rationale,
                }
            )

        # Allocate any optional owner advisory top-up budget across PRIORITIZE sleeves pro-rata to marginal ROI
        prioritize_roi_sum = sum(
            (r["marginal_hourly_roi_per_usd"] for r in parsed_rows if r["action"] == GAS_ACTION_PRIORITIZE),
            _ZERO,
        )
        recommendations: list[GasReserveRecommendation] = []
        for r in parsed_rows:
            bonus_alloc = _ZERO
            if extra_budget > _ZERO and r["action"] == GAS_ACTION_PRIORITIZE and prioritize_roi_sum > _ZERO:
                bonus_alloc = extra_budget * (r["marginal_hourly_roi_per_usd"] / prioritize_roi_sum)
            advisory_top_up = r["mandatory_top_up"] + bonus_alloc
            # Strict floor invariant: target reserve is NEVER below min_gas_floor_usd or current reserve
            target_res = max(r["min_gas_floor_usd"], r["current_gas_reserve_usd"] + advisory_top_up)

            recommendations.append(
                GasReserveRecommendation(
                    sleeve_name=r["sleeve_name"],
                    bot_id=r["bot_id"],
                    chain=r["chain"],
                    native_gas_token=r["native_gas_token"],
                    expected_hourly_net_usd=r["expected_hourly_net_usd"],
                    opportunity_starved_ratio=r["opportunity_starved_ratio"],
                    win_rate=r["win_rate"],
                    avg_gas_burn_usd=r["avg_gas_burn_usd"],
                    current_gas_reserve_usd=r["current_gas_reserve_usd"],
                    min_gas_floor_usd=r["min_gas_floor_usd"],
                    deployable_above_floor_usd=r["deployable_above_floor_usd"],
                    reserve_to_floor_ratio=r["reserve_to_floor_ratio"],
                    average_hourly_roi_per_usd=r["average_hourly_roi_per_usd"],
                    marginal_hourly_roi_per_usd=r["marginal_hourly_roi_per_usd"],
                    action=r["action"],
                    recommended_target_reserve_usd=target_res,
                    advisory_top_up_usd=advisory_top_up,
                    rationale=r["rationale"],
                )
            )

        action_priority = {
            GAS_ACTION_TOP_UP_URGENT: 0,
            GAS_ACTION_PRIORITIZE: 1,
            GAS_ACTION_STARVED_INVESTIGATE: 2,
            GAS_ACTION_HOLD: 3,
        }
        recommendations.sort(
            key=lambda rec: (
                action_priority[rec.action],
                -rec.marginal_hourly_roi_per_usd,
                rec.sleeve_name,
            )
        )

        tot_cur = sum((r.current_gas_reserve_usd for r in recommendations), _ZERO)
        tot_floor = sum((r.min_gas_floor_usd for r in recommendations), _ZERO)
        tot_hr = sum((r.expected_hourly_net_usd for r in recommendations), _ZERO)
        tot_top = sum((r.advisory_top_up_usd for r in recommendations), _ZERO)
        all_floors_ok = all(r.recommended_target_reserve_usd >= r.min_gas_floor_usd for r in recommendations)

    return GasReserveAllocationPlan(
        now_ms=checked_now,
        advisory_only=True,
        auto_transfer_capable=False,
        owner_approval_required=True,
        total_current_gas_reserve_usd=tot_cur,
        total_min_gas_floor_usd=tot_floor,
        total_expected_hourly_net_usd=tot_hr,
        total_advisory_top_up_usd=tot_top,
        all_floors_respected=all_floors_ok,
        recommendations=tuple(recommendations),
    )


# ---------------------------------------------------------------------------
# 3. Multi-Protocol Liquidation-Cascade Cliff Early-Warning Scorer
# ---------------------------------------------------------------------------

# Protocol defaults: (canonical_name, target_bot, bonus_bps, base_close_factor_bps, flash_fee_bps)
_PROTOCOL_DEFAULTS: Mapping[str, tuple[str, str, Decimal, Decimal, Decimal]] = {
    "hyperlend": (PROTO_HYPERLEND, BOT_MEV_V3, _D("500"), _D("5000"), _ZERO),
    "felix": (PROTO_FELIX, BOT_MEV_V3, _D("500"), _D("10000"), _ZERO),
    "aave_v3": (PROTO_AAVE_V3, BOT_KEEPERS_EVM, _D("500"), _D("5000"), _ZERO),
    "aavev3": (PROTO_AAVE_V3, BOT_KEEPERS_EVM, _D("500"), _D("5000"), _ZERO),
    "fluid": (PROTO_FLUID, BOT_UNIV4_FLUID, _D("300"), _D("10000"), _ZERO),
    "morpho": (PROTO_MORPHO_PRELIQ, BOT_EVM_HIDDEN_EDGES, _D("450"), _D("10000"), _ZERO),
    "morpho_blue": (PROTO_MORPHO_PRELIQ, BOT_EVM_HIDDEN_EDGES, _D("450"), _D("10000"), _ZERO),
    "morpho_preliq": (PROTO_MORPHO_PRELIQ, BOT_EVM_HIDDEN_EDGES, _D("450"), _D("10000"), _ZERO),
    "morpho_blue_pre_liq": (PROTO_MORPHO_PRELIQ, BOT_EVM_HIDDEN_EDGES, _D("450"), _D("10000"), _ZERO),
    "compound_v3": (PROTO_COMPOUND_V3, BOT_KEEPERS_EVM, _D("600"), _D("10000"), _ZERO),
    "compoundv3": (PROTO_COMPOUND_V3, BOT_KEEPERS_EVM, _D("600"), _D("10000"), _ZERO),
    "sky": (PROTO_SKY, BOT_KEEPERS_EVM, _D("550"), _D("10000"), _ZERO),
}


def _resolve_lending_protocol(raw: str) -> tuple[str, str, Decimal, Decimal, Decimal]:
    key = re.sub(r"[^a-z0-9]+", "_", _non_empty_str(raw, "protocol").lower()).strip("_")
    if key in _PROTOCOL_DEFAULTS:
        return _PROTOCOL_DEFAULTS[key]
    if "morpho" in key:
        return _PROTOCOL_DEFAULTS["morpho_blue"]
    if "aave" in key:
        return _PROTOCOL_DEFAULTS["aave_v3"]
    if "compound" in key:
        return _PROTOCOL_DEFAULTS["compound_v3"]
    if "hyperlend" in key:
        return _PROTOCOL_DEFAULTS["hyperlend"]
    if "felix" in key:
        return _PROTOCOL_DEFAULTS["felix"]
    if "fluid" in key:
        return _PROTOCOL_DEFAULTS["fluid"]
    if "sky" in key or "maker" in key:
        return _PROTOCOL_DEFAULTS["sky"]
    raise MevIntelligenceInputError(
        "unsupported_lending_protocol",
        f"Unsupported lending protocol '{raw}'",
        field="protocol",
    )


@dataclass(frozen=True)
class ProtocolCliffBreakdown:
    """Protocol-level liquidation cliff metrics under a single price-shock scenario."""

    protocol: str
    target_bot: str
    liquidatable_bucket_count: int
    liquidatable_debt_usd: Decimal
    seizable_bonus_usd: Decimal
    apex_capture_usd: Decimal

    def to_viewer_safe_dict(self) -> dict[str, Any]:
        return {
            "protocol": self.protocol,
            "target_bot": self.target_bot,
            "liquidatable_bucket_count": self.liquidatable_bucket_count,
            "liquidatable_debt_usd": _fmt_dec(self.liquidatable_debt_usd, places=6),
            "seizable_bonus_usd": _fmt_dec(self.seizable_bonus_usd, places=6),
            "apex_capture_usd": _fmt_dec(self.apex_capture_usd, places=6),
        }


@dataclass(frozen=True)
class ShockScenarioForecast:
    """Exact liquidation-cascade forecast for one collateral price shock (-2%, -5%, -10%, -15%)."""

    shock_label: str
    shock_bps: int
    weighted_sigma_1h_bps: Decimal
    shock_z_score_1h: Decimal
    liquidatable_bucket_count: int
    liquidatable_debt_usd: Decimal
    seizable_bonus_usd: Decimal
    flash_fee_usd: Decimal
    split_swap_slippage_usd: Decimal
    apex_capture_usd: Decimal
    cascade_severity: str
    protocol_breakdown: tuple[ProtocolCliffBreakdown, ...]

    def to_viewer_safe_dict(self) -> dict[str, Any]:
        return {
            "shock_label": self.shock_label,
            "shock_bps": self.shock_bps,
            "weighted_sigma_1h_bps": _fmt_dec(self.weighted_sigma_1h_bps, places=2),
            "shock_z_score_1h": _fmt_dec(self.shock_z_score_1h, places=4),
            "liquidatable_bucket_count": self.liquidatable_bucket_count,
            "liquidatable_debt_usd": _fmt_dec(self.liquidatable_debt_usd, places=6),
            "seizable_bonus_usd": _fmt_dec(self.seizable_bonus_usd, places=6),
            "flash_fee_usd": _fmt_dec(self.flash_fee_usd, places=6),
            "split_swap_slippage_usd": _fmt_dec(self.split_swap_slippage_usd, places=6),
            "apex_capture_usd": _fmt_dec(self.apex_capture_usd, places=6),
            "cascade_severity": self.cascade_severity,
            "protocol_breakdown": [p.to_viewer_safe_dict() for p in self.protocol_breakdown],
        }


@dataclass(frozen=True)
class BotCascadeReadiness:
    """Concrete per-bot operational readiness action for imminent liquidation cliffs."""

    target_bot: str
    protocols: tuple[str, ...]
    near_cliff_5pct_debt_usd: Decimal
    max_15pct_capture_usd: Decimal
    cascade_severity: str
    recommended_action: str

    def to_viewer_safe_dict(self) -> dict[str, Any]:
        return {
            "target_bot": self.target_bot,
            "protocols": list(self.protocols),
            "near_cliff_5pct_debt_usd": _fmt_dec(self.near_cliff_5pct_debt_usd, places=6),
            "max_15pct_capture_usd": _fmt_dec(self.max_15pct_capture_usd, places=6),
            "cascade_severity": self.cascade_severity,
            "recommended_action": self.recommended_action,
        }


@dataclass(frozen=True)
class LiquidationCascadeReport:
    """Multi-protocol liquidation-cascade cliff early-warning summary."""

    now_ms: int
    bucket_count: int
    total_monitored_debt_usd: Decimal
    weighted_sigma_1h_bps: Decimal
    overall_cascade_severity: str
    scenarios: tuple[ShockScenarioForecast, ...]
    bot_readiness_actions: tuple[BotCascadeReadiness, ...]

    def to_viewer_safe_dict(self) -> dict[str, Any]:
        return {
            "now_ms": self.now_ms,
            "bucket_count": self.bucket_count,
            "total_monitored_debt_usd": _fmt_dec(self.total_monitored_debt_usd, places=6),
            "weighted_sigma_1h_bps": _fmt_dec(self.weighted_sigma_1h_bps, places=2),
            "overall_cascade_severity": self.overall_cascade_severity,
            "scenarios": [s.to_viewer_safe_dict() for s in self.scenarios],
            "bot_readiness_actions": [b.to_viewer_safe_dict() for b in self.bot_readiness_actions],
        }


def _classify_shock_severity(
    *,
    shock_bps: int,
    liquidatable_debt_usd: Decimal,
    sigma_1h_bps: Decimal,
) -> str:
    if liquidatable_debt_usd <= _ZERO:
        return SEVERITY_CALM
    with localcontext(_CTX):
        abs_shock = _D(abs(shock_bps))
        eff_sigma = max(sigma_1h_bps, _D("25"))
        z_1h = abs_shock / eff_sigma
        # Proximity-weighted cliff pressure: shocks within ~1 hourly sigma carry acute cascade urgency
        if z_1h <= _D("1.25"):
            urgency_mult = _D("4.0")
        elif z_1h <= _D("2.50"):
            urgency_mult = _D("1.5")
        else:
            urgency_mult = _D("0.50")
        pressure_usd = liquidatable_debt_usd * urgency_mult

        if pressure_usd >= _D("2000000") or (shock_bps == -200 and liquidatable_debt_usd >= _D("1500000")):
            return SEVERITY_IMMINENT_WAVE
        if pressure_usd >= _D("600000") or (shock_bps == -200 and z_1h <= _TWO and liquidatable_debt_usd >= _D("250000")):
            return SEVERITY_HIGH_ALERT
        if pressure_usd >= _D("100000") or liquidatable_debt_usd >= _D("250000"):
            return SEVERITY_ELEVATED
        return SEVERITY_CALM


def _build_bot_readiness_text(target_bot: str, protocols: Sequence[str], severity: str) -> str:
    proto_str = "/".join(protocols)
    if target_bot == BOT_MEV_V3:
        return (
            f"[{severity}] Tighten Hot-tier borrower polling on {proto_str} to block-cadence, "
            "pre-warm HyperEVM multicall + RPC pools, and keep HYPE gas reserve >= 2x floor."
        )
    if target_bot == BOT_EVM_HIDDEN_EDGES:
        return (
            f"[{severity}] Promote near-LLTV {proto_str} positions to HOT tier, pre-stage 0-bps "
            "Morpho/Balancer flashloan routes, and maintain native gas reserve >= 2x floor."
        )
    if target_bot == BOT_UNIV4_FLUID:
        return (
            f"[{severity}] Pre-compute multi-tick UniV4 Unlock + {proto_str} split-exit liquidity quotes, "
            "pre-warm ETH/L2 RPC pools, and hold ETH gas reserve >= 2x floor."
        )
    return (
        f"[{severity}] Tighten {proto_str} HF<1.03 / absorb / bark keeper scan cadence, "
        "pre-warm builder relay connections, and hold ETH gas reserve >= 2x floor."
    )


def score_liquidation_cascade_cliffs(
    ltv_buckets: Sequence[Mapping[str, Any]],
    *,
    now_ms: int,
    asset_sigma_1h_bps: Mapping[str, Numeric] | None = None,
    default_sigma_1h_bps: Numeric = _D("120"),
    default_bandit_bid_share_bps: Numeric = _D("7500"),
    default_bandit_win_prob: Numeric = _D("0.75"),
    bandit_schedules: Sequence[BanditContextSchedule] = (),
) -> LiquidationCascadeReport:
    """Score anonymized multi-protocol LTV buckets across -2%, -5%, -10%, -15% shock cliffs."""
    checked_now = _validate_now_ms(now_ms)
    def_sigma = _to_decimal(default_sigma_1h_bps, "default_sigma_1h_bps", allow_zero=False)
    def_bid_bps = _validate_max_bid_share_bps(default_bandit_bid_share_bps)
    def_win_prob = _to_decimal(default_bandit_win_prob, "default_bandit_win_prob", allow_zero=False)
    if def_win_prob > _ONE:
        raise MevIntelligenceInputError(
            "ratio_out_of_bounds",
            "default_bandit_win_prob must be <= 1",
            field="default_bandit_win_prob",
        )

    if not isinstance(ltv_buckets, Sequence) or isinstance(ltv_buckets, (str, bytes)) or len(ltv_buckets) == 0:
        raise MevIntelligenceInputError(
            "empty_ltv_buckets",
            "'ltv_buckets' must be a non-empty sequence of anonymized LTV bucket mappings",
            field="ltv_buckets",
        )

    sigma_map: dict[str, Decimal] = {}
    if asset_sigma_1h_bps is not None:
        if not isinstance(asset_sigma_1h_bps, Mapping):
            raise MevIntelligenceInputError("invalid_sigma_map", "asset_sigma_1h_bps must be a mapping")
        _enforce_zero_trust_payload(asset_sigma_1h_bps, path="asset_sigma_1h_bps")
        for k, v in asset_sigma_1h_bps.items():
            sigma_map[_non_empty_str(k, "asset_sigma_1h_bps.key").upper()] = _to_decimal(
                v,
                f"asset_sigma_1h_bps.{k}",
                allow_zero=False,
            )

    # Index bandit schedules by (chain, protocol_slug) for learned bid-share lookup
    schedule_lookup: dict[tuple[str, str], tuple[Decimal, Decimal]] = {}
    for sched in bandit_schedules:
        if sched.should_bid:
            key = (sched.context.chain, sched.context.protocol)
            if key not in schedule_lookup or sched.context.opportunity_size_bucket in (
                BUCKET_WHALE_10K_50K,
                BUCKET_MEGA_50K_PLUS,
            ):
                schedule_lookup[key] = (sched.recommended_bid_share_bps, sched.expected_win_prob)

    normalized_buckets: list[dict[str, Any]] = []
    with localcontext(_CTX):
        for idx, b in enumerate(ltv_buckets):
            if not isinstance(b, Mapping):
                raise MevIntelligenceInputError(
                    "invalid_ltv_bucket",
                    f"Bucket[{idx}] must be a mapping",
                    field=f"ltv_buckets[{idx}]",
                )
            _enforce_zero_trust_payload(b, path=f"ltv_buckets[{idx}]")
            _enforce_clean_backrun_record(b, context_label=f"ltv_buckets[{idx}]")

            proto_canon, target_bot, def_bonus, def_cf, def_flash_fee = _resolve_lending_protocol(
                _non_empty_str(b.get("protocol"), f"ltv_buckets[{idx}].protocol")
            )
            chain = _non_empty_str(b.get("chain", "ethereum"), f"ltv_buckets[{idx}].chain").lower()
            if chain not in SUPPORTED_CHAINS:
                raise MevIntelligenceInputError("unsupported_chain", f"Unsupported chain '{chain}'", field="chain")

            col_asset = _non_empty_str(b.get("collateral_asset", "ETH"), f"ltv_buckets[{idx}].collateral_asset").upper()
            debt_asset = _non_empty_str(b.get("debt_asset", "USDC"), f"ltv_buckets[{idx}].debt_asset").upper()

            cur_ltv = _to_decimal(b.get("current_ltv_bps"), f"ltv_buckets[{idx}].current_ltv_bps", allow_zero=False)
            liq_ltv = _to_decimal(
                b.get("liquidation_ltv_bps", b.get("lltv_bps")),
                f"ltv_buckets[{idx}].liquidation_ltv_bps",
                allow_zero=False,
            )
            if cur_ltv > _BPS or liq_ltv >= _BPS:
                raise MevIntelligenceInputError(
                    "ltv_out_of_bounds",
                    f"LTV/LLTV bps out of bounds in bucket[{idx}]",
                    field="liquidation_ltv_bps",
                )

            debt_usd = _to_decimal(b.get("debt_usd"), f"ltv_buckets[{idx}].debt_usd", allow_zero=False)
            if b.get("collateral_usd") is not None:
                col_usd = _to_decimal(b["collateral_usd"], f"ltv_buckets[{idx}].collateral_usd", allow_zero=False)
            else:
                col_usd = (debt_usd * _BPS) / cur_ltv

            sigma_bps = (
                _to_decimal(b["sigma_1h_bps"], f"ltv_buckets[{idx}].sigma_1h_bps", allow_zero=False)
                if b.get("sigma_1h_bps") is not None
                else sigma_map.get(col_asset, def_sigma)
            )
            bonus_bps = (
                _to_decimal(b["liquidation_bonus_bps"], f"ltv_buckets[{idx}].liquidation_bonus_bps")
                if b.get("liquidation_bonus_bps") is not None
                else def_bonus
            )
            if bonus_bps > _D("3000"):
                raise MevIntelligenceInputError("excessive_bonus_bps", "liquidation_bonus_bps > 3000", field="liquidation_bonus_bps")

            close_factor_bps = (
                _to_decimal(b["close_factor_bps"], f"ltv_buckets[{idx}].close_factor_bps", allow_zero=False)
                if b.get("close_factor_bps") is not None
                else def_cf
            )
            if close_factor_bps > _BPS:
                raise MevIntelligenceInputError("invalid_close_factor", "close_factor_bps > 10000", field="close_factor_bps")

            flash_fee_bps = (
                _to_decimal(b["flash_fee_bps"], f"ltv_buckets[{idx}].flash_fee_bps")
                if b.get("flash_fee_bps") is not None
                else def_flash_fee
            )
            pool_depth_usd = (
                _to_decimal(b["pool_depth_usd"], f"ltv_buckets[{idx}].pool_depth_usd", allow_zero=False)
                if b.get("pool_depth_usd") is not None
                else _D("8000000")
            )
            base_slip_bps = (
                _to_decimal(b["base_slippage_bps"], f"ltv_buckets[{idx}].base_slippage_bps")
                if b.get("base_slippage_bps") is not None
                else _D("8")
            )
            est_gas_usd = (
                _to_decimal(b["est_base_gas_usd"], f"ltv_buckets[{idx}].est_base_gas_usd")
                if b.get("est_base_gas_usd") is not None
                else (_D("2") if chain != "ethereum" else _D("25"))
            )

            proto_slug = re.sub(r"[^a-z0-9]+", "_", proto_canon.lower()).strip("_")
            learned = schedule_lookup.get((chain, proto_slug))
            if b.get("bandit_bid_share_bps") is not None:
                bid_bps = _validate_max_bid_share_bps(b["bandit_bid_share_bps"])
                win_p = def_win_prob
            elif learned is not None:
                bid_bps, win_p = learned
            else:
                bid_bps, win_p = def_bid_bps, def_win_prob

            normalized_buckets.append(
                {
                    "protocol": proto_canon,
                    "target_bot": target_bot,
                    "chain": chain,
                    "collateral_asset": col_asset,
                    "debt_asset": debt_asset,
                    "current_ltv_bps": cur_ltv,
                    "liquidation_ltv_bps": liq_ltv,
                    "debt_usd": debt_usd,
                    "collateral_usd": col_usd,
                    "sigma_1h_bps": sigma_bps,
                    "bonus_bps": bonus_bps,
                    "close_factor_bps": close_factor_bps,
                    "flash_fee_bps": flash_fee_bps,
                    "pool_depth_usd": pool_depth_usd,
                    "base_slip_bps": base_slip_bps,
                    "est_gas_usd": est_gas_usd,
                    "bid_bps": bid_bps,
                    "win_prob": win_p,
                }
            )

        total_debt = sum((nb["debt_usd"] for nb in normalized_buckets), _ZERO)
        weighted_sigma = (
            sum((nb["debt_usd"] * nb["sigma_1h_bps"] for nb in normalized_buckets), _ZERO) / total_debt
        )

        scenario_forecasts: list[ShockScenarioForecast] = []
        bot_near_cliff_5pct: dict[str, Decimal] = {}
        bot_max_capture_15pct: dict[str, Decimal] = {}
        bot_protocols: dict[str, set[str]] = {}
        bot_peak_sev: dict[str, str] = {}

        for shock_bps in SHOCK_SCENARIOS_BPS:
            drop_frac = _D(abs(shock_bps)) / _BPS
            liq_cnt = 0
            tot_liq_debt = _ZERO
            tot_bonus = _ZERO
            tot_flash = _ZERO
            tot_slip = _ZERO
            tot_capture = _ZERO

            by_proto: dict[str, list[Any]] = {}

            for nb in normalized_buckets:
                shocked_col = nb["collateral_usd"] * (_ONE - drop_frac)
                hf = (shocked_col * (nb["liquidation_ltv_bps"] / _BPS)) / nb["debt_usd"]
                if hf > _ONE:
                    continue

                liq_cnt += 1
                # Dynamic close factor: severe underwater HF <= 0.95 unlocks 100% liquidation on Aave V3 / HyperLend
                eff_cf = _BPS if hf <= _D("0.95") else nb["close_factor_bps"]
                raw_repay = nb["debt_usd"] * (eff_cf / _BPS)
                max_solvent_debt = shocked_col / (_ONE + nb["bonus_bps"] / _BPS)
                liq_debt = min(raw_repay, max_solvent_debt)

                bonus_usd = liq_debt * (nb["bonus_bps"] / _BPS)
                seized_col_usd = liq_debt + bonus_usd
                flash_usd = liq_debt * (nb["flash_fee_bps"] / _BPS)

                impact_bps = min(_D("500"), _D("250") * (seized_col_usd / nb["pool_depth_usd"]))
                slip_bps = nb["base_slip_bps"] + impact_bps
                slip_usd = seized_col_usd * (slip_bps / _BPS)

                surplus = max(_ZERO, bonus_usd - flash_usd - slip_usd - nb["est_gas_usd"])
                retained_if_won = surplus * (_ONE - nb["bid_bps"] / _BPS)
                capture_usd = nb["win_prob"] * retained_if_won

                tot_liq_debt += liq_debt
                tot_bonus += bonus_usd
                tot_flash += flash_usd
                tot_slip += slip_usd
                tot_capture += capture_usd

                p_name = nb["protocol"]
                t_bot = nb["target_bot"]
                acc = by_proto.setdefault(p_name, [t_bot, 0, _ZERO, _ZERO, _ZERO])
                acc[1] += 1
                acc[2] += liq_debt
                acc[3] += bonus_usd
                acc[4] += capture_usd

                bot_protocols.setdefault(t_bot, set()).add(p_name)
                if shock_bps == -500:
                    bot_near_cliff_5pct[t_bot] = bot_near_cliff_5pct.get(t_bot, _ZERO) + liq_debt
                if shock_bps == -1500:
                    bot_max_capture_15pct[t_bot] = bot_max_capture_15pct.get(t_bot, _ZERO) + capture_usd

            proto_rows = tuple(
                ProtocolCliffBreakdown(
                    protocol=p_name,
                    target_bot=vals[0],
                    liquidatable_bucket_count=vals[1],
                    liquidatable_debt_usd=vals[2],
                    seizable_bonus_usd=vals[3],
                    apex_capture_usd=vals[4],
                )
                for p_name, vals in sorted(by_proto.items(), key=lambda kv: (-kv[1][2], kv[0]))
            )

            sev = _classify_shock_severity(
                shock_bps=shock_bps,
                liquidatable_debt_usd=tot_liq_debt,
                sigma_1h_bps=weighted_sigma,
            )
            for p_row in proto_rows:
                b_sev = _classify_shock_severity(
                    shock_bps=shock_bps,
                    liquidatable_debt_usd=p_row.liquidatable_debt_usd,
                    sigma_1h_bps=weighted_sigma,
                )
                prev = bot_peak_sev.get(p_row.target_bot, SEVERITY_CALM)
                if SEVERITY_ORDER[b_sev] > SEVERITY_ORDER[prev]:
                    bot_peak_sev[p_row.target_bot] = b_sev

            z_score = _D(abs(shock_bps)) / max(weighted_sigma, _ONE)
            scenario_forecasts.append(
                ShockScenarioForecast(
                    shock_label=SHOCK_LABELS[shock_bps],
                    shock_bps=shock_bps,
                    weighted_sigma_1h_bps=weighted_sigma,
                    shock_z_score_1h=z_score,
                    liquidatable_bucket_count=liq_cnt,
                    liquidatable_debt_usd=tot_liq_debt,
                    seizable_bonus_usd=tot_bonus,
                    flash_fee_usd=tot_flash,
                    split_swap_slippage_usd=tot_slip,
                    apex_capture_usd=tot_capture,
                    cascade_severity=sev,
                    protocol_breakdown=proto_rows,
                )
            )

        # Overall early-warning severity reflects the near-term (-2% and -5%) cliff urgency + peak tail wave
        near_severities = [s.cascade_severity for s in scenario_forecasts if s.shock_bps in (-200, -500)]
        overall_sev = max(near_severities, key=lambda sv: SEVERITY_ORDER[sv], default=SEVERITY_CALM)
        if overall_sev == SEVERITY_CALM and any(
            SEVERITY_ORDER[s.cascade_severity] >= SEVERITY_ORDER[SEVERITY_HIGH_ALERT] for s in scenario_forecasts
        ):
            overall_sev = SEVERITY_ELEVATED

        readiness_rows: list[BotCascadeReadiness] = []
        for t_bot in sorted(bot_protocols):
            protos = tuple(sorted(bot_protocols[t_bot]))
            b_sev = bot_peak_sev.get(t_bot, SEVERITY_CALM)
            near_5 = bot_near_cliff_5pct.get(t_bot, _ZERO)
            cap_15 = bot_max_capture_15pct.get(t_bot, _ZERO)
            readiness_rows.append(
                BotCascadeReadiness(
                    target_bot=t_bot,
                    protocols=protos,
                    near_cliff_5pct_debt_usd=near_5,
                    max_15pct_capture_usd=cap_15,
                    cascade_severity=b_sev,
                    recommended_action=_build_bot_readiness_text(t_bot, protos, b_sev),
                )
            )
        readiness_rows.sort(
            key=lambda r: (-SEVERITY_ORDER[r.cascade_severity], -r.near_cliff_5pct_debt_usd, r.target_bot)
        )

    return LiquidationCascadeReport(
        now_ms=checked_now,
        bucket_count=len(normalized_buckets),
        total_monitored_debt_usd=total_debt,
        weighted_sigma_1h_bps=weighted_sigma,
        overall_cascade_severity=overall_sev,
        scenarios=tuple(scenario_forecasts),
        bot_readiness_actions=tuple(readiness_rows),
    )


# ---------------------------------------------------------------------------
# 4. Unified Sealed Intelligence Report, Verification & CLI
# ---------------------------------------------------------------------------


def _reject_json_constant(const: str) -> Any:
    raise MevIntelligenceInputError(
        "non_finite_json_constant",
        f"Non-finite JSON constant '{const}' is forbidden",
    )


def _reject_json_float(raw_float: str) -> Any:
    raise MevIntelligenceInputError(
        "float_json_literal_forbidden",
        f"Unquoted float JSON literal '{raw_float}' is forbidden; encode Decimals as strings",
    )


def _validate_and_extract_radar_dict(
    radar_input: CompetitorRadarReport | Mapping[str, Any] | str,
) -> dict[str, Any]:
    """Verify SHA-256 integrity, viewer masking, and zero predatory leakage in an ``apex.flashloan_radar.v1`` input."""
    if isinstance(radar_input, CompetitorRadarReport):
        radar_dict = radar_report_to_canonical_dict(radar_input)
    elif isinstance(radar_input, str):
        try:
            parsed = json.loads(
                radar_input,
                parse_float=_reject_json_float,
                parse_constant=_reject_json_constant,
            )
        except json.JSONDecodeError as exc:
            raise TamperedRadarReportError("invalid_radar_json", f"Invalid radar JSON: {exc}") from exc
        if not isinstance(parsed, Mapping):
            raise TamperedRadarReportError("invalid_radar_root", "Radar JSON root must be an object")
        radar_dict = dict(parsed)
    elif isinstance(radar_input, Mapping):
        radar_dict = dict(radar_input)
    else:
        raise MevIntelligenceInputError(
            "invalid_radar_type",
            f"Unsupported radar_report type {type(radar_input).__name__}",
            field="radar_report",
        )

    _enforce_zero_trust_payload(radar_dict, path="radar_report")

    if radar_dict.get("schema") != RADAR_SCHEMA:
        raise TamperedRadarReportError(
            "invalid_radar_schema",
            f"Expected radar schema '{RADAR_SCHEMA}', got '{radar_dict.get('schema')}'",
            field="schema",
        )
    if not verify_competitor_radar_json(radar_dict):
        raise TamperedRadarReportError(
            "tampered_radar_sha256",
            "Competitor radar report failed constant-time SHA-256 or viewer-safe address verification",
            field="report_sha256",
        )

    # Enforce zero predatory contamination in radar gaps, slow-rival opportunities, and bid calibrations
    for section_name in ("coverage_gaps", "slow_rival_opportunities", "bid_calibrations", "top_searchers"):
        entries = radar_dict.get(section_name, [])
        if not isinstance(entries, list):
            raise TamperedRadarReportError("malformed_radar_section", f"Section '{section_name}' must be a list")
        for idx, entry in enumerate(entries):
            if not isinstance(entry, Mapping):
                raise TamperedRadarReportError("malformed_radar_entry", f"{section_name}[{idx}] must be a dict")
            t_classes: list[str] = []
            if "trigger_class" in entry and entry["trigger_class"] is not None:
                t_classes.append(str(entry["trigger_class"]).upper())
            if isinstance(entry.get("trigger_classes"), list):
                t_classes.extend(str(x).upper() for x in entry["trigger_classes"])
            for tc in t_classes:
                if tc in _FORBIDDEN_TRIGGER_UPPER or "SANDWICH" in tc or "FRONTRUN" in tc:
                    raise PredatoryStrategyForbiddenError(
                        "predatory_radar_finding_forbidden",
                        f"Predatory trigger '{tc}' found inside radar '{section_name}[{idx}]'",
                        field=section_name,
                    )

    analyzed_txs = radar_dict.get("analyzed_transactions", [])
    if not isinstance(analyzed_txs, list):
        raise TamperedRadarReportError("malformed_radar_section", "'analyzed_transactions' must be a list")
    for idx, tx in enumerate(analyzed_txs):
        if not isinstance(tx, Mapping):
            raise TamperedRadarReportError("malformed_radar_tx", f"analyzed_transactions[{idx}] must be a dict")
        tc = str(tx.get("trigger_class") or "").upper()
        is_clean = tx.get("is_clean_legal")
        excl_reason = tx.get("excluded_reason")
        if tc in _FORBIDDEN_TRIGGER_UPPER or "SANDWICH" in tc or "FRONTRUN" in tc:
            if is_clean is not False or not excl_reason:
                raise PredatoryStrategyForbiddenError(
                    "unexcluded_predatory_radar_tx",
                    f"Predatory radar tx at index {idx} ('{tc}') was not excluded fail-closed",
                    field="analyzed_transactions",
                )

    return radar_dict


@dataclass(frozen=True)
class MevIntelligenceReport:
    """Unified SHA-256 sealed cross-chain MEV intelligence brain report (``apex.mev_intelligence.v1``)."""

    schema: str
    now_ms: int
    source_radar_sha256: str
    radar_clean_tx_count: int
    radar_excluded_predatory_count: int
    radar_coverage_gaps: tuple[dict[str, Any], ...]
    radar_slow_rival_targets: tuple[dict[str, Any], ...]
    bandit_schedules: tuple[BanditContextSchedule, ...]
    gas_reserve_plan: GasReserveAllocationPlan
    liquidation_cascade: LiquidationCascadeReport
    plane_isolation: Mapping[str, Any]
    report_sha256: str


def _intelligence_body_without_digest(report: MevIntelligenceReport) -> dict[str, Any]:
    total_inc_50 = sum(
        (s.incremental_vs_static_50pct_usd for s in report.bandit_schedules),
        _ZERO,
    )
    total_inc_2gwei = sum(
        (s.incremental_vs_static_2gwei_usd for s in report.bandit_schedules),
        _ZERO,
    )
    drift_alerts = [
        {
            "context": s.context.to_dict(),
            "drift_status": s.drift_status,
            "recommended_bid_share_bps": _fmt_dec(s.recommended_bid_share_bps, places=2),
            "shading_savings_usd": _fmt_dec(s.shading_savings_usd, places=6),
        }
        for s in report.bandit_schedules
        if s.drift_status != DRIFT_CALIBRATED
    ]
    return {
        "schema": report.schema,
        "paper_shadow_only": True,
        "live_order_capable": False,
        "read_only": True,
        "three_plane_isolated": True,
        "advisory_only": True,
        "hard_lines_backrun_only": True,
        "now_ms": report.now_ms,
        "plane_isolation": dict(report.plane_isolation),
        "radar_intelligence": {
            "radar_schema": RADAR_SCHEMA,
            "radar_digest_verified": True,
            "source_radar_sha256": report.source_radar_sha256,
            "clean_tx_count": report.radar_clean_tx_count,
            "excluded_predatory_count": report.radar_excluded_predatory_count,
            "coverage_gaps": list(report.radar_coverage_gaps),
            "slow_rival_targets": list(report.radar_slow_rival_targets),
        },
        "bandit_optimizer": {
            "arms_bps": [_fmt_dec(a, places=2) for a in BANDIT_BID_ARMS_BPS],
            "hard_max_bid_share_bps": _fmt_dec(HARD_MAX_BID_SHARE_BPS, places=2),
            "context_count": len(report.bandit_schedules),
            "total_incremental_vs_static_50pct_usd": _fmt_dec(total_inc_50, places=6),
            "total_incremental_vs_static_2gwei_usd": _fmt_dec(total_inc_2gwei, places=6),
            "drift_alerts": drift_alerts,
            "schedules": [s.to_viewer_safe_dict() for s in report.bandit_schedules],
        },
        "gas_reserve_allocation": report.gas_reserve_plan.to_viewer_safe_dict(),
        "liquidation_cascade_forecast": report.liquidation_cascade.to_viewer_safe_dict(),
    }


def _compute_sha256(body: Mapping[str, Any]) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_mev_intelligence_report(
    *,
    now_ms: int,
    radar_report: CompetitorRadarReport | Mapping[str, Any] | str,
    auction_outcomes: Sequence[Mapping[str, Any]],
    gas_sleeves: Sequence[Mapping[str, Any]],
    ltv_buckets: Sequence[Mapping[str, Any]],
    asset_sigma_1h_bps: Mapping[str, Numeric] | None = None,
    max_bid_share_bps: Numeric = HARD_MAX_BID_SHARE_BPS,
    min_net_profit_usd: Numeric = _D("10"),
    advisory_top_up_budget_usd: Numeric = _ZERO,
    apex_trading_address: str | None = None,
    intafaced_builder_address: str | None = None,
) -> MevIntelligenceReport:
    """Combine verified radar gaps, contextual-bandit schedule, gas ROI, and cliff forecast into ``apex.mev_intelligence.v1``."""
    checked_now = _validate_now_ms(now_ms)
    plane_iso = verify_three_plane_isolation(
        apex_trading_address=apex_trading_address,
        intafaced_builder_address=intafaced_builder_address,
    )
    radar_dict = _validate_and_extract_radar_dict(radar_report)
    radar_summary = radar_dict.get("summary", {})

    bandit_schedules = optimize_bid_schedule(
        auction_outcomes,
        now_ms=checked_now,
        max_bid_share_bps=max_bid_share_bps,
        min_net_profit_usd=min_net_profit_usd,
    )
    gas_plan = compute_gas_reserve_allocation(
        gas_sleeves,
        now_ms=checked_now,
        advisory_top_up_budget_usd=advisory_top_up_budget_usd,
    )
    cascade_report = score_liquidation_cascade_cliffs(
        ltv_buckets,
        now_ms=checked_now,
        asset_sigma_1h_bps=asset_sigma_1h_bps,
        bandit_schedules=bandit_schedules,
    )

    draft = MevIntelligenceReport(
        schema=SCHEMA,
        now_ms=checked_now,
        source_radar_sha256=str(radar_dict["report_sha256"]),
        radar_clean_tx_count=int(radar_summary.get("clean_tx_count", 0)),
        radar_excluded_predatory_count=int(radar_summary.get("excluded_predatory_count", 0)),
        radar_coverage_gaps=tuple(radar_dict.get("coverage_gaps", [])),
        radar_slow_rival_targets=tuple(radar_dict.get("slow_rival_opportunities", [])),
        bandit_schedules=bandit_schedules,
        gas_reserve_plan=gas_plan,
        liquidation_cascade=cascade_report,
        plane_isolation=plane_iso,
        report_sha256="",
    )
    body = _intelligence_body_without_digest(draft)
    digest = _compute_sha256(body)
    return MevIntelligenceReport(
        schema=draft.schema,
        now_ms=draft.now_ms,
        source_radar_sha256=draft.source_radar_sha256,
        radar_clean_tx_count=draft.radar_clean_tx_count,
        radar_excluded_predatory_count=draft.radar_excluded_predatory_count,
        radar_coverage_gaps=draft.radar_coverage_gaps,
        radar_slow_rival_targets=draft.radar_slow_rival_targets,
        bandit_schedules=draft.bandit_schedules,
        gas_reserve_plan=draft.gas_reserve_plan,
        liquidation_cascade=draft.liquidation_cascade,
        plane_isolation=draft.plane_isolation,
        report_sha256=digest,
    )


def report_to_canonical_dict(report: MevIntelligenceReport) -> dict[str, Any]:
    """Return canonical ``apex.mev_intelligence.v1`` viewer-safe dict with ``report_sha256``."""
    body = _intelligence_body_without_digest(report)
    body["report_sha256"] = report.report_sha256
    return body


def export_mev_intelligence_json(report: MevIntelligenceReport, *, indent: int | None = 2) -> str:
    """Serialize ``MevIntelligenceReport`` into deterministic viewer-safe JSON."""
    payload = report_to_canonical_dict(report)
    if indent is None:
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return json.dumps(payload, sort_keys=True, indent=indent, ensure_ascii=True)


def verify_mev_intelligence_json(payload: Mapping[str, Any] | str) -> bool:
    """Verify ``apex.mev_intelligence.v1`` SHA-256 integrity, safety flags, bid caps & masking in constant time."""
    if isinstance(payload, str):
        try:
            obj = json.loads(
                payload,
                parse_float=_reject_json_float,
                parse_constant=_reject_json_constant,
            )
        except (json.JSONDecodeError, MevIntelligenceError):
            return False
    elif isinstance(payload, Mapping):
        obj = dict(payload)
    else:
        return False

    try:
        _enforce_zero_trust_payload(obj)
    except MevIntelligenceError:
        return False

    if obj.get("schema") != SCHEMA:
        return False
    if (
        obj.get("paper_shadow_only") is not True
        or obj.get("live_order_capable") is not False
        or obj.get("read_only") is not True
        or obj.get("three_plane_isolated") is not True
        or obj.get("advisory_only") is not True
        or obj.get("hard_lines_backrun_only") is not True
    ):
        return False

    claimed = obj.get("report_sha256")
    if not isinstance(claimed, str) or len(claimed) != 64:
        return False

    # Enforce hard ceiling <= 9500 bps on every bandit schedule
    bandit_sec = obj.get("bandit_optimizer")
    if not isinstance(bandit_sec, Mapping):
        return False
    for sched in bandit_sec.get("schedules", []):
        if not isinstance(sched, Mapping):
            return False
        try:
            rec_bps = _to_decimal(sched.get("recommended_bid_share_bps"), "recommended_bid_share_bps")
        except MevIntelligenceError:
            return False
        if rec_bps > HARD_MAX_BID_SHARE_BPS:
            return False

    without_digest = {k: v for k, v in obj.items() if k != "report_sha256"}
    serialized = json.dumps(without_digest, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    # Viewer-safe invariant: zero unmasked 40-hex 0x addresses and zero predatory trigger classes
    if _UNMASKED_HEX40_RE.search(serialized):
        return False
    for forbidden_tok in (
        TRIGGER_FRONT_BACK_SANDWICH,
        TRIGGER_MEMPOOL_FRONTRUN,
        TRIGGER_GENERALIZED_CALLDATA_COPY,
    ):
        if forbidden_tok in serialized:
            return False

    expected = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return hmac.compare_digest(claimed, expected)


def render_mev_intelligence_markdown(report: MevIntelligenceReport) -> str:
    """Render concise viewer-safe Owner Markdown Action Brief."""
    lines: list[str] = [
        f"# APEX Unified Cross-Chain MEV Intelligence Brief (`{report.schema}`)",
        "",
        f"- **Posture:** `PAPER_SHADOW_ONLY` | `read_only=True` | `live_order_capable=False` | `advisory_only=True`",
        f"- **Hard Lines 1-5 + I11:** Backrun-Only Enforced (`{report.radar_excluded_predatory_count}` predatory txs quarantined, `0` recommended)",
        f"- **Sealed Digest:** `{report.report_sha256[:16]}...` (Source Radar `{report.source_radar_sha256[:16]}...` verified)",
        "",
        "## 1. Contextual-Bandit Builder Bid Schedule & Drift Diagnostics",
    ]

    if not report.bandit_schedules:
        lines.append("- No observed builder auction contexts in window.")
    else:
        lines.append(
            "| Chain | Protocol | Size Bucket | Builder | Rec Bid (bps) | Win Prob | Exp Net USD | Drift Status | Gain vs 50% | Gain vs 2 Gwei |"
        )
        lines.append("|---|---|---|---|---:|---:|---:|---|---:|---:|")
        for s in report.bandit_schedules:
            c = s.context
            lines.append(
                f"| `{c.chain}` | `{c.protocol}` | `{c.opportunity_size_bucket}` | `{c.builder}` | "
                f"`{_fmt_dec(s.recommended_bid_share_bps, places=0)}` | "
                f"{_fmt_dec(s.expected_win_prob * _HUNDRED, places=1)}% | "
                f"${_fmt_dec(s.expected_net_profit_usd, places=2)} | `{s.drift_status}` | "
                f"+${_fmt_dec(s.incremental_vs_static_50pct_usd, places=2)} | "
                f"+${_fmt_dec(s.incremental_vs_static_2gwei_usd, places=2)} |"
            )

    lines.extend(["", "## 2. Cross-Chain Gas-Reserve ROI & Advisory Floor Plan (Owner Brief Only)"])
    lines.append(
        "| Sleeve | Bot | Gas Token | Reserve / Floor USD | Starved % | Marginal ROI ($/hr/$1) | Action | Advisory Top-Up USD |"
    )
    lines.append("|---|---|---|---|---:|---:|---|---:|")
    for g in report.gas_reserve_plan.recommendations:
        res_pair = f"${_fmt_dec(g.current_gas_reserve_usd, places=0)} / ${_fmt_dec(g.min_gas_floor_usd, places=0)}"
        lines.append(
            f"| {g.sleeve_name} | `{g.bot_id}` | `{g.native_gas_token}` | {res_pair} | "
            f"{_fmt_dec(g.opportunity_starved_ratio * _HUNDRED, places=1)}% | "
            f"${_fmt_dec(g.marginal_hourly_roi_per_usd, places=4)} | `{g.action}` | "
            f"${_fmt_dec(g.advisory_top_up_usd, places=2)} |"
        )

    lines.extend(
        [
            "",
            f"## 3. Multi-Protocol Liquidation-Cascade Early Warning (Overall: `{report.liquidation_cascade.overall_cascade_severity}`)",
            "| Shock | 1h Z-Score | Liquidatable Debt USD | Seizable Bonus USD | Est APEX Capture USD | Severity |",
            "|---|---:|---:|---:|---:|---|",
        ]
    )
    for sc in report.liquidation_cascade.scenarios:
        lines.append(
            f"| `{sc.shock_label}` | {_fmt_dec(sc.shock_z_score_1h, places=2)} | "
            f"${_fmt_dec(sc.liquidatable_debt_usd, places=2)} | "
            f"${_fmt_dec(sc.seizable_bonus_usd, places=2)} | "
            f"${_fmt_dec(sc.apex_capture_usd, places=2)} | `{sc.cascade_severity}` |"
        )

    if report.liquidation_cascade.bot_readiness_actions:
        lines.extend(["", "### Per-Bot Readiness Checklist"])
        for br in report.liquidation_cascade.bot_readiness_actions:
            lines.append(f"- **`{br.target_bot}`**: {br.recommended_action}")

    lines.extend(["", "## 4. Unmonitored Pool / Vault Watchlist Gaps (`apex.flashloan_radar.v1`)"])
    if not report.radar_coverage_gaps:
        lines.append("- Zero unmonitored pool/vault gaps above threshold.")
    else:
        for gap in report.radar_coverage_gaps[:5]:
            lines.append(
                f"- **`{gap['target_bot']}`** (`{gap['chain']}` `{gap['entity_kind']}` `{gap['identifier']}` - "
                f"{gap['label']}): missed `${gap['missed_profit_usd']}` net across `{gap['opportunity_count']}` clean txs."
            )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 5. Deterministic Offline Demo Dataset & CLI
# ---------------------------------------------------------------------------


def build_demo_mev_intelligence_dataset() -> dict[str, Any]:
    """Construct deterministic multi-chain fixtures exercising all 4 intelligence subsystems."""
    records, known_pools, known_vaults, now_ms = build_demo_flashloan_dataset()
    radar_report = build_competitor_radar_report(
        records,
        now_ms=now_ms,
        window_days=7,
        our_known_pools=known_pools,
        our_known_vaults=known_vaults,
    )

    auction_outcomes: list[dict[str, Any]] = []
    # Context 1: HyperEVM Morpho $18k whale liquidations against an 80% (8000 bps) rival -> converges to 8250 bps
    for i in range(12):
        arm = "7500" if i < 3 else "8250"
        out = OUTCOME_OUTBID_BY_RIVAL if i < 3 else OUTCOME_WON
        auction_outcomes.append(
            {
                "chain": "hyperevm",
                "protocol": "morpho_blue_pre_liq",
                "builder": "hyperevm_canonical",
                "bid_share_bps": arm,
                "rival_bid_share_bps": "8000",
                "outcome": out,
                "gross_usd": "18000",
                "gas_usd": "12",
                "timestamp_ms": now_ms - (30 - i) * 60_000,
            }
        )

    # Context 2: HyperEVM HyperSwap uncontested medium backruns overbid at 8750 bps -> OVERBIDDING_DRIFT -> shades to 4500 bps
    for i in range(10):
        auction_outcomes.append(
            {
                "chain": "hyperevm",
                "protocol": "hyperswap_v3",
                "builder": "hyperevm_canonical",
                "bid_share_bps": "8750",
                "outcome": OUTCOME_UNCONTESTED_WIN,
                "gross_usd": "3200",
                "gas_usd": "4",
                "timestamp_ms": now_ms - (20 - i) * 60_000,
            }
        )

    # Context 3: Ethereum Fluid+UniV4 $24k whale tick liquidations starved at static 5000 bps -> OUTBID_STARVATION -> 8250 bps
    for i in range(8):
        auction_outcomes.append(
            {
                "chain": "ethereum",
                "protocol": "fluid",
                "builder": "titan",
                "bid_share_bps": "5000",
                "rival_bid_share_bps": "7900",
                "outcome": OUTCOME_OUTBID_BY_RIVAL,
                "gross_usd": "24000",
                "gas_usd": "35",
                "timestamp_ms": now_ms - (15 - i) * 60_000,
            }
        )

    # Context 4: Solana Kamino KLend LST backruns via Jito
    for i in range(8):
        auction_outcomes.append(
            {
                "chain": "solana",
                "protocol": "kamino_klend",
                "builder": "jito_block_engine",
                "bid_share_bps": "6500",
                "rival_bid_share_bps": "6100",
                "outcome": OUTCOME_WON,
                "gross_usd": "14500",
                "gas_usd": "1.50",
                "timestamp_ms": now_ms - (10 - i) * 60_000,
            }
        )

    gas_sleeves: list[dict[str, Any]] = [
        {
            "sleeve_name": SLEEVE_HYPEREVM_V3,
            "expected_hourly_net_usd": "480",
            "opportunity_starved_ratio": "0.18",
            "win_rate": "0.72",
            "avg_gas_burn_usd": "1.40",
            "current_gas_reserve_usd": "420",
            "min_gas_floor_usd": "100",
        },
        {
            "sleeve_name": SLEEVE_SOLANA_KLEND,
            "expected_hourly_net_usd": "310",
            "opportunity_starved_ratio": "0.12",
            "win_rate": "0.66",
            "avg_gas_burn_usd": "0.35",
            "current_gas_reserve_usd": "95",  # Below $120 SOL floor -> TOP_UP_URGENT
            "min_gas_floor_usd": "120",
        },
        {
            "sleeve_name": SLEEVE_ETH_L2_FLUID_UNIV4,
            "expected_hourly_net_usd": "165",
            "opportunity_starved_ratio": "0.52",  # Starved despite 3x floor -> STARVED_INVESTIGATE
            "win_rate": "0.22",
            "avg_gas_burn_usd": "18.00",
            "current_gas_reserve_usd": "750",
            "min_gas_floor_usd": "250",
        },
        {
            "sleeve_name": SLEEVE_MORPHO_PRELIQ,
            "expected_hourly_net_usd": "290",
            "opportunity_starved_ratio": "0.15",
            "win_rate": "0.70",
            "avg_gas_burn_usd": "1.10",
            "current_gas_reserve_usd": "340",
            "min_gas_floor_usd": "90",
        },
        {
            "sleeve_name": SLEEVE_EVM_KEEPERS,
            "expected_hourly_net_usd": "62",
            "opportunity_starved_ratio": "0.06",
            "win_rate": "0.58",
            "avg_gas_burn_usd": "6.50",
            "current_gas_reserve_usd": "600",
            "min_gas_floor_usd": "200",
        },
        {
            "sleeve_name": SLEEVE_DEPEG_ORACLE_REBASE,
            "expected_hourly_net_usd": "45",
            "opportunity_starved_ratio": "0.04",
            "win_rate": "0.60",
            "avg_gas_burn_usd": "0.85",
            "current_gas_reserve_usd": "320",
            "min_gas_floor_usd": "100",
        },
        {
            "sleeve_name": SLEEVE_SUI_ZERO_CONTRACT,
            "expected_hourly_net_usd": "38",
            "opportunity_starved_ratio": "0.03",
            "win_rate": "0.64",
            "avg_gas_burn_usd": "0.12",
            "current_gas_reserve_usd": "280",
            "min_gas_floor_usd": "50",
        },
    ]

    ltv_buckets: list[dict[str, Any]] = [
        {
            "protocol": PROTO_HYPERLEND,
            "chain": "hyperevm",
            "collateral_asset": "WHYPE",
            "debt_asset": "USDC",
            "current_ltv_bps": "8380",
            "liquidation_ltv_bps": "8500",
            "debt_usd": "850000",
            "sigma_1h_bps": "210",
        },
        {
            "protocol": PROTO_FELIX,
            "chain": "hyperevm",
            "collateral_asset": "WHYPE",
            "debt_asset": "FEUSD",
            "current_ltv_bps": "8720",
            "liquidation_ltv_bps": "9000",
            "debt_usd": "620000",
            "sigma_1h_bps": "210",
        },
        {
            "protocol": PROTO_MORPHO_PRELIQ,
            "chain": "hyperevm",
            "collateral_asset": "KHYPE",
            "debt_asset": "USDC",
            "current_ltv_bps": "8440",
            "liquidation_ltv_bps": "8600",
            "debt_usd": "940000",
            "sigma_1h_bps": "195",
        },
        {
            "protocol": PROTO_FLUID,
            "chain": "ethereum",
            "collateral_asset": "WSTETH",
            "debt_asset": "USDC",
            "current_ltv_bps": "8680",
            "liquidation_ltv_bps": "9100",
            "debt_usd": "1400000",
            "sigma_1h_bps": "135",
        },
        {
            "protocol": PROTO_AAVE_V3,
            "chain": "ethereum",
            "collateral_asset": "WETH",
            "debt_asset": "USDC",
            "current_ltv_bps": "7650",
            "liquidation_ltv_bps": "8300",
            "debt_usd": "2200000",
            "sigma_1h_bps": "130",
        },
        {
            "protocol": PROTO_COMPOUND_V3,
            "chain": "arbitrum",
            "collateral_asset": "WBTC",
            "debt_asset": "USDC",
            "current_ltv_bps": "7480",
            "liquidation_ltv_bps": "8300",
            "debt_usd": "1100000",
            "sigma_1h_bps": "115",
        },
        {
            "protocol": PROTO_SKY,
            "chain": "ethereum",
            "collateral_asset": "WETH",
            "debt_asset": "USDS",
            "current_ltv_bps": "6950",
            "liquidation_ltv_bps": "7800",
            "debt_usd": "1600000",
            "sigma_1h_bps": "130",
        },
    ]

    return {
        "now_ms": now_ms,
        "radar_report": radar_report,
        "auction_outcomes": auction_outcomes,
        "gas_sleeves": gas_sleeves,
        "ltv_buckets": ltv_buckets,
        "apex_trading_address": "0x111100000000000000000000000000000000aa11",
        "intafaced_builder_address": "0x222200000000000000000000000000000000bb22",
    }


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=str(target.parent), delete=False) as tmp:
        tmp.write(content)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_name = tmp.name
    os.replace(tmp_name, target)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.mev_intelligence_engine",
        description="Unified Cross-Chain MEV Intelligence, Bandit Bid Optimizer & Liquidation-Cascade Brain (Pure Lane A)",
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--demo", action="store_true", help="Run deterministic multi-chain MEV intelligence demo")
    src.add_argument("--verify", type=Path, help="Verify SHA-256 & viewer-safety of a sealed intelligence JSON file")

    parser.add_argument("--now-ms", type=int, default=None, help="Explicit UTC epoch ms override")
    parser.add_argument(
        "--format",
        choices=("json", "markdown", "both"),
        default="json",
        help="Stdout output format (default: json)",
    )
    parser.add_argument("--markdown", action="store_true", help="Shortcut for --format markdown")
    parser.add_argument("--out-json", type=Path, default=None, help="Optional path to write canonical JSON")
    parser.add_argument("--out-md", type=Path, default=None, help="Optional path to write Markdown action brief")

    args = parser.parse_args(argv)

    if args.verify is not None:
        raw = args.verify.read_text(encoding="utf-8")
        ok = verify_mev_intelligence_json(raw)
        sys.stdout.write(json.dumps({"verified": ok, "path": str(args.verify)}) + "\n")
        return 0 if ok else 1

    demo = build_demo_mev_intelligence_dataset()
    now_ms = args.now_ms if args.now_ms is not None else demo["now_ms"]
    report = build_mev_intelligence_report(
        now_ms=now_ms,
        radar_report=demo["radar_report"],
        auction_outcomes=demo["auction_outcomes"],
        gas_sleeves=demo["gas_sleeves"],
        ltv_buckets=demo["ltv_buckets"],
        advisory_top_up_budget_usd="200",
        apex_trading_address=demo["apex_trading_address"],
        intafaced_builder_address=demo["intafaced_builder_address"],
    )

    json_text = export_mev_intelligence_json(report, indent=2) + "\n"
    md_text = render_mev_intelligence_markdown(report)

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
    "ADVISORY_ONLY",
    "AuctionContextKey",
    "BANDIT_BID_ARMS_BPS",
    "BUCKET_MEDIUM_1K_10K",
    "BUCKET_MEGA_50K_PLUS",
    "BUCKET_SMALL_LT_1K",
    "BUCKET_WHALE_10K_50K",
    "BanditArmDecision",
    "BanditArmPosterior",
    "BanditContextSchedule",
    "BotCascadeReadiness",
    "CANONICAL_FLEET_SLEEVES",
    "CANONICAL_LENDING_PROTOCOLS",
    "ContextualAuctionBandit",
    "DEMO_NOW_MS",
    "DRIFT_CALIBRATED",
    "DRIFT_OUTBID_STARVATION",
    "DRIFT_OVERBIDDING",
    "DRIFT_REVERT_ELEVATED",
    "EXECUTION_MODE",
    "GAS_ACTION_HOLD",
    "GAS_ACTION_PRIORITIZE",
    "GAS_ACTION_STARVED_INVESTIGATE",
    "GAS_ACTION_TOP_UP_URGENT",
    "GasReserveAllocationPlan",
    "GasReserveRecommendation",
    "HARD_LINES_BACKRUN_ONLY",
    "HARD_MAX_BID_SHARE_BPS",
    "LIVE_ORDER_CAPABLE",
    "LiquidationCascadeReport",
    "MevIntelligenceError",
    "MevIntelligenceInputError",
    "MevIntelligenceReport",
    "OUTCOME_OUTBID_BY_RIVAL",
    "OUTCOME_REVERTED",
    "OUTCOME_UNCONTESTED_WIN",
    "OUTCOME_WON",
    "PAPER_SHADOW_ONLY",
    "PROTO_AAVE_V3",
    "PROTO_COMPOUND_V3",
    "PROTO_FELIX",
    "PROTO_FLUID",
    "PROTO_HYPERLEND",
    "PROTO_MORPHO_PRELIQ",
    "PROTO_SKY",
    "PredatoryStrategyForbiddenError",
    "ProtocolCliffBreakdown",
    "RADAR_SCHEMA",
    "READ_ONLY",
    "SCHEMA",
    "SEVERITY_CALM",
    "SEVERITY_ELEVATED",
    "SEVERITY_HIGH_ALERT",
    "SEVERITY_IMMINENT_WAVE",
    "SHOCK_SCENARIOS_BPS",
    "SLEEVE_DEPEG_ORACLE_REBASE",
    "SLEEVE_ETH_L2_FLUID_UNIV4",
    "SLEEVE_EVM_KEEPERS",
    "SLEEVE_HYPEREVM_V3",
    "SLEEVE_MORPHO_PRELIQ",
    "SLEEVE_SOLANA_KLEND",
    "SLEEVE_SUI_ZERO_CONTRACT",
    "ShockScenarioForecast",
    "THREE_PLANE_ISOLATED",
    "TamperedRadarReportError",
    "ThreePlaneIsolationError",
    "build_demo_mev_intelligence_dataset",
    "build_mev_intelligence_report",
    "classify_opportunity_size_bucket",
    "compute_gas_reserve_allocation",
    "export_mev_intelligence_json",
    "live_order_capable",
    "main",
    "mask_address",
    "optimize_bid_schedule",
    "read_only",
    "render_mev_intelligence_markdown",
    "report_to_canonical_dict",
    "score_liquidation_cascade_cliffs",
    "verify_mev_intelligence_json",
    "verify_three_plane_isolation",
]


if __name__ == "__main__":
    raise SystemExit(main())
