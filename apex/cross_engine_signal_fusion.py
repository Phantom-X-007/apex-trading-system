"""Wave 28-A (Pure Lane A) — Cross-Engine Signal Fusion Brain & R1 Rate-Map Capital Router.

Unified offline / paper-shadow signal fusion brain and R1 capital router connecting
APEX's 10 desks, all 15 Master Strategy couplings (`docs/APEX_MASTER_STRATEGY.md`
Sections 8, 9, 10–14B), the R1 USD rate map, O2/O4 liquidation & manipulation radar,
G2 on-chain thermal camera, BTC-MA200 regime throttle, and S1–S3 session gates.

Hard Constitutional & Lane-A Invariants
---------------------------------------
- ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
  ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``, ``PROHIBITS_PRICE_PUSHING = True``.
- Zero ``apex.live`` imports, zero network I/O, zero wall-clock reads (explicit UTC
  epoch millisecond ``now_ms`` everywhere), zero signing/wallet/key access, zero live
  order submission.
- Exact ``decimal.Decimal`` arithmetic (50-digit context, ``ROUND_HALF_EVEN``); raw
  Python ``float``, ``bool`` (where numeric/int expected), ``NaN``, ``sNaN``, ``Inf``,
  ``-Inf``, missing critical telemetry, stale quotes, and future timestamps fail closed.
- **Risk reductions (``REDUCE_ONLY``, ``HALT``, ``FLATTEN``) are NEVER blocked** — even
  under simultaneous O4 attack, O2 cascade veto, R2 crisis stress, BTC bear regime,
  G2/M5 rot, Shield exit override, or protocol blocks.
- **Protocol & Venue Hard Guards:**
  - Drift protocol (``drift``, ``drift_v2``, ``drift_protocol``, program ID) is
    unconditionally hard-blocked across all risk-adding signals, O1 watches, and R1
    financing/lending routes (``DRIFT_PROTOCOL_HARD_BLOCKED``, ``drift_executed_count == 0``).
  - Kamino (``kamino`` / ``klend``) explicit ``0 bp`` (or unverified omitted) flash fee
    is strictly refused fail-closed (``KAMINO_ZERO_FLASH_FEE_UNVERIFIED``); ``0 bp``
    stays reserved for verified MarginFi V2 / Morpho Blue.
  - Box spreads require European-style options ONLY (non-European/American options
    fail closed with ``AMERICAN_OPTION_ASSIGNMENT_RISK``).
- **Viewer-Safe Canonical Snapshot (``schema = "apex.cross_engine_signal_fusion.v1"``):**
  Exact decimal strings and integers only, zero URLs, zero secret keys, zero raw ``0x``
  wallet addresses, verified with canonical SHA-256 digest via ``hmac.compare_digest``,
  ready for Control Center ``v21.12.0`` consumption.
- **Causal Lookahead Proof (``prove_signal_fusion_causality``):**
  Strict ``prefix_sha256`` invariance under future-suffix perturbation, catching any
  leaky lookahead evaluator as a negative control.

CLI:
  python -m apex.cross_engine_signal_fusion --offline-sample [--prove-causality] [--out PATH]
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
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
from typing import Any

# ---------------------------------------------------------------------------
# Module-level constitutional safety, lane & schema constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PROHIBITS_PRICE_PUSHING: bool = True
SCHEMA: str = "apex.cross_engine_signal_fusion.v1"

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HALF = _D("0.5")
_HUNDRED = _D("100")
_BPS_PER_UNIT = _D("10000")
_MAX_ABS = _D("1e18")
_MAX_EPOCH_MS: int = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_Q2 = _D("0.01")
_Q4 = _D("0.0001")
_Q6 = _D("0.000001")

SAMPLE_NOW_MS: int = 1_795_910_400_000  # 2026-11-29T00:00:00Z
DEFAULT_MAX_TELEMETRY_AGE_MS: int = 3_600_000  # 1 hour

# ---------------------------------------------------------------------------
# 10 Desks & 15 Couplings Taxonomy
# ---------------------------------------------------------------------------

TEN_DESKS: tuple[str, ...] = (
    "carry_basis",
    "trend_roc_reset",
    "weekend_fade",
    "rate_desk",
    "liq_oracle",
    "ground_truth",
    "session_desk",
    "meme_desk",
    "detective_desk",
    "options_vol_premium",
)

DESK_REGISTRY: Mapping[str, Mapping[str, str]] = {
    "carry_basis": {
        "label": "Carry & Basis Desk",
        "modules": "carry,carry_sameday,carry_glide_late,cross_venue",
        "risk_profile": "CARRY",
    },
    "trend_roc_reset": {
        "label": "Trend & V1 ROC-Reset Desk",
        "modules": "V1_roc_reset,bayes_band",
        "risk_profile": "DIRECTIONAL",
    },
    "weekend_fade": {
        "label": "Weekend Fade & Shocks Desk",
        "modules": "weekend_fade,fade_cross_only,buy_the_breakers",
        "risk_profile": "MEAN_REVERSION",
    },
    "rate_desk": {
        "label": "Rate Desk (R1-R3)",
        "modules": "R1_rate_map,R2_rate_arb,R3_sleeve_financing",
        "risk_profile": "FINANCING",
    },
    "liq_oracle": {
        "label": "Liquidation & Oracle Desk (O1-O4)",
        "modules": "O1_liquidator,O2_cascade_map,O3_oracle_lag,O4_manip_radar",
        "risk_profile": "EVENT_DEFENSE",
    },
    "ground_truth": {
        "label": "Ground-Truth Desk (G1-G3)",
        "modules": "G1_thermal,G2_onchain_thermal,G3_grid_permits",
        "risk_profile": "ALT_DATA",
    },
    "session_desk": {
        "label": "Session Desk (S1-S3)",
        "modules": "S1_xyz_overnight,S2_tug_of_war,S3_crypto_sessions",
        "risk_profile": "SESSION",
    },
    "meme_desk": {
        "label": "Meme Shield & Meme Desk (M1-M10)",
        "modules": "meme_shield,M1_M10",
        "risk_profile": "HIGH_BETA",
    },
    "detective_desk": {
        "label": "Detective File Desk (H1-H16)",
        "modules": "H1_wash_radar,H2_bundler,H5_H8_funding,H9_H16_flows",
        "risk_profile": "STRUCTURAL",
    },
    "options_vol_premium": {
        "label": "Options & Vol-Premium Desk",
        "modules": "vol_premium_catbond,options_hedger,wing_hedge",
        "risk_profile": "VOLATILITY",
    },
}

DEFAULT_DESK_WEIGHTS: Mapping[str, Decimal] = {
    "carry_basis": _D("0.18"),
    "trend_roc_reset": _D("0.14"),
    "weekend_fade": _D("0.10"),
    "rate_desk": _D("0.08"),
    "liq_oracle": _D("0.10"),
    "ground_truth": _D("0.10"),
    "session_desk": _D("0.08"),
    "meme_desk": _D("0.06"),
    "detective_desk": _D("0.08"),
    "options_vol_premium": _D("0.08"),
}

FIFTEEN_COUPLINGS: tuple[str, ...] = (
    "C01_SHIELD_X_PERPS",
    "C02_ROC_RESET_X_CARRY",
    "C03_WHALE_X_ROC_RESET",
    "C04_TWAP_X_FADE_VETO",
    "C05_WEATHER_X_ENERGY_XYZ",
    "C06_DISTRESS_X_CARRY",
    "C07_SHIELD_M1_M3_CONFLUENCE",
    "C08_M2_INVERSE_FACTORY_BLACKLIST",
    "C09_RATE_X_CARRY",
    "C10_BOX_STRESS_X_ALL",
    "C11_O2_CASCADE_VETO_X_FADE",
    "C12_G2_X_M5_HIGH_CONVICTION_SHORT",
    "C13_S3_X_ROC_RESET",
    "C14_O1_X_MEME_COLLAPSE_LIQ",
    "C15_G1_X_S1_THERMAL_OVERNIGHT",
)

VALID_DIRECTIONS: frozenset[str] = frozenset({"LONG", "SHORT", "FLAT"})
VALID_MOVE_DIRECTIONS: frozenset[str] = frozenset({"UP", "DOWN", "NONE"})
VALID_CLUSTER_SIDES: frozenset[str] = frozenset({"LONG_LIQ", "SHORT_LIQ", "NONE"})
VALID_TWAP_DIRECTIONS: frozenset[str] = frozenset({"BUY", "SELL"})
VALID_SESSIONS: frozenset[str] = frozenset({
    "ASIA",
    "EUROPE",
    "US_CASH",
    "US_CLOSE_FUNDING",
    "WEEKEND",
})
VALID_ACTION_INTENTS: frozenset[str] = frozenset({
    "OPEN_OR_ADD",
    "REDUCE_ONLY",
    "HALT",
    "FLATTEN",
})
RISK_REDUCTION_INTENTS: frozenset[str] = frozenset({
    "REDUCE_ONLY",
    "HALT",
    "FLATTEN",
})
VALID_RATE_CATEGORIES: frozenset[str] = frozenset({
    "SPX_BOX",
    "DERIBIT_BOX",
    "TBILL",
    "DEFI_LENDING",
    "PERP_CARRY",
})
BOX_RATE_CATEGORIES: frozenset[str] = frozenset({"SPX_BOX", "DERIBIT_BOX"})
ENERGY_XYZ_SYMBOLS: frozenset[str] = frozenset({
    "xyz:NG",
    "xyz:CL",
    "xyz:OIL",
    "xyz:WTI",
    "xyz:BRENT",
})

# ---------------------------------------------------------------------------
# Protocol Hard Guards (Drift hard-block & Kamino 0-bp flash-fee refusal)
# ---------------------------------------------------------------------------

DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
BLOCKED_DRIFT_IDENTIFIERS: frozenset[str] = frozenset({
    "drift",
    "drift_v2",
    "driftv2",
    "drift-v2",
    "drift_protocol",
    "driftprotocol",
    DRIFT_PROGRAM_ID.lower(),
})

KAMINO_IDENTIFIERS: frozenset[str] = frozenset({
    "kamino",
    "klend",
    "kamino_lend",
    "kaminolend",
    "kamino_finance",
    "kaminofinance",
})

VERIFIED_ZERO_BP_FLASH_VENUES: frozenset[str] = frozenset({
    "marginfi",
    "marginfi_v2",
    "marginfiv2",
    "morpho",
    "morpho_blue",
    "morphoblue",
})

# ---------------------------------------------------------------------------
# Economic, Risk & Coupling Thresholds (exact Decimal)
# ---------------------------------------------------------------------------

# R2 Box-Spread Stress & Financing Spread Gate
BOX_STRESS_ELEVATED_BP: Decimal = _D("60")
BOX_STRESS_DELEVERAGE_BP: Decimal = _D("100")
BOX_STRESS_CRISIS_BP: Decimal = _D("130")

BOX_MULT_NORMAL: Decimal = _D("1.00")
BOX_MULT_ELEVATED: Decimal = _D("0.75")
BOX_MULT_STRESS: Decimal = _D("0.50")
BOX_MULT_CRISIS: Decimal = _D("0.25")

R2_MIN_NET_SPREAD_BP: Decimal = _D("200")       # Strict > 200 bp (2.00%/yr) for financed carry
R3_MAX_BORROW_TO_EQUITY: Decimal = _D("0.50")   # Hard <= 50% of sleeve equity
R3_MAX_OFFSHORE_EQUITY_FRAC: Decimal = _D("0.25")

# O4 Manipulation Radar
O4_ATTACK_SCORE_THRESHOLD: Decimal = _D("70")
O4_COLLATERAL_CONC_THRESHOLD_PCT: Decimal = _D("60")

# O2 Liquidation-Cluster Veto on Fade (C11 / C244)
O2_MAX_CLUSTER_DISTANCE_PCT: Decimal = _D("2.50")
O2_MIN_CLUSTER_OI_FRAC: Decimal = _D("0.03")
O2_MIN_CLUSTER_USD: Decimal = _D("1000000")

# C04 Working TWAP Veto on Fade
C04_MIN_TWAP_NOTIONAL_USD: Decimal = _D("100000")

# G2 x M5 On-Chain Rot + Unlock Inflow High-Conviction Short (C12)
G2_M5_MIN_ROT_SCORE: Decimal = _D("60")
G2_M5_MIN_UNLOCK_INFLOW_USD: Decimal = _D("500000")
G2_M5_MIN_UNLOCK_MCAP_PCT: Decimal = _D("0.25")
G2_COLD_ROOF_FEE_DROP_PCT: Decimal = _D("-25")
C01_ROT_SHORT_SCORE: Decimal = _D("65")

# C03 Whale Confluence
C03_MIN_VETTED_WALLETS: int = 3
C03_MIN_NET_LONG_RATIO: Decimal = _D("0.20")
C03_MAX_STALE_WALLET_FRAC: Decimal = _D("0.50")

# C05 Weather x Energy
C05_EXTREME_TEMP_ANOMALY_C: Decimal = _D("5.0")
C05_MIN_AGREEMENT_FRAC: Decimal = _D("0.70")

# C06 Distress x Carry
C06_MAX_DEPEG_PRICE_USD: Decimal = _D("0.97")
C06_MAX_REDEMPTION_DAYS: Decimal = _D("14")
C06_MIN_FUNDING_ANN_PCT: Decimal = _D("20.0")

# S3 Session Drift & S1 Overnight
S3_MIN_ALIGNED_DRIFT_BP: Decimal = _D("2.0")
S3_MIN_ALIGNED_T_STAT: Decimal = _D("1.50")
S3_ADVERSE_DRIFT_BP: Decimal = _D("-2.0")
S3_ADVERSE_T_STAT: Decimal = _D("-1.50")
C15_MAX_OVERNIGHT_FUNDING_DRAG_BP: Decimal = _D("15.0")

# C14 Meme Collapse -> O1 Lending Watch
C14_COLLAPSE_DRAWDOWN_PCT: Decimal = _D("35")
C14_COLLAPSE_LIQ_DRAIN_PCT: Decimal = _D("40")
C14_WATCH_HEALTH_FACTOR: Decimal = _D("1.15")

# BTC-MA200 Regime Multipliers
BTC_MULT_BULL_CALM: Decimal = _D("1.00")
BTC_MULT_BULL_VOLATILE: Decimal = _D("0.85")
BTC_MULT_BULL_STALLING: Decimal = _D("0.70")
BTC_MULT_BEAR_CALM: Decimal = _D("0.50")
BTC_MULT_BEAR_VOLATILE: Decimal = _D("0.25")

# ---------------------------------------------------------------------------
# Strict Identifier, Viewer-Safety & Zero-Secret Regexes
# ---------------------------------------------------------------------------

_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,79}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_URL_RE = re.compile(r"(?:https?|wss?|ftp)://", re.IGNORECASE)
_RAW_EVM_ADDRESS_RE = re.compile(r"(?<![0-9A-Za-z])0[xX][0-9a-fA-F]{40}(?![0-9A-Za-z])")
_HEX64_RE = re.compile(r"0[xX][0-9a-fA-F]{64}")
_SECRET_VALUE_RE = re.compile(
    r"(?:\bBearer\s+[A-Za-z0-9._~+/=-]{12,}|-----BEGIN\s+[A-Z0-9 ]*KEY-----|"
    r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|"
    r"\bgh[pousr]_[A-Za-z0-9]{16,}\b|\bAKIA[0-9A-Z]{16}\b)"
)
_SOLANA_PUBKEY_RE = re.compile(r"(?<![A-Za-z0-9])[1-9A-HJ-NP-Za-km-z]{32,44}(?![A-Za-z0-9])")

_FORBIDDEN_KEY_PARTS: tuple[str, ...] = (
    "apikey",
    "apisecret",
    "accesstoken",
    "authorization",
    "bearertoken",
    "clientorder",
    "clientsecret",
    "cloid",
    "credential",
    "customerid",
    "customerorder",
    "email",
    "kyc",
    "mainnetarmed",
    "mnemonic",
    "passphrase",
    "passport",
    "password",
    "phone",
    "privkey",
    "privatekey",
    "secret",
    "secretkey",
    "seedphrase",
    "signingkey",
    "ssn",
    "walletkey",
)

_ALLOWED_SHA256_KEYS: frozenset[str] = frozenset({
    "snapshot_sha256",
    "prefix_sha256",
    "prefix_sha256_perturbed",
    "suffix_sha256",
    "suffix_sha256_perturbed",
    "proof_sha256",
    "content_sha256",
})

# ---------------------------------------------------------------------------
# Fail-Closed Exceptions
# ---------------------------------------------------------------------------


class SignalFusionError(ValueError):
    """Base fail-closed error carrying a deterministic machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class SignalFusionValidationError(SignalFusionError):
    """Raised on malformed, non-finite, float/bool, missing, or stale inputs."""


class CausalityViolationError(SignalFusionError):
    """Raised when future/lookahead data enters a causal evaluation."""


class DriftBlockedError(SignalFusionError):
    """Raised when strict Drift hard-block rejects a Drift venue/protocol."""


class KaminoZeroFeeError(SignalFusionError):
    """Raised when Kamino supplies an unverified 0 bp or omitted flash fee."""


class AmericanOptionRejectedError(SignalFusionError):
    """Raised when a non-European option enters European box-spread pricing."""


class ViewerSafetyError(SignalFusionError):
    """Raised if a snapshot fails zero-URL, zero-secret, or zero-raw-0x checks."""


# ---------------------------------------------------------------------------
# Strict Decimal, Int, Bool, Clock, Protocol & Canonical JSON Helpers
# ---------------------------------------------------------------------------


def _q2_down(val: Decimal) -> Decimal:
    with localcontext(_CTX):
        return val.quantize(_Q2, rounding=ROUND_DOWN)


def _q4(val: Decimal) -> Decimal:
    with localcontext(_CTX):
        return val.quantize(_Q4, rounding=ROUND_HALF_EVEN)


def _q6(val: Decimal) -> Decimal:
    with localcontext(_CTX):
        return val.quantize(_Q6, rounding=ROUND_HALF_EVEN)


def _dec_str(val: Decimal) -> str:
    with localcontext(_CTX):
        if val == _ZERO:
            return "0"
        norm = val.normalize()
        rendered = format(norm, "f")
        if "." in rendered:
            rendered = rendered.rstrip("0").rstrip(".")
        return "0" if rendered in ("", "-0") else rendered


def _strict_decimal(
    value: Any,
    field: str,
    *,
    allow_negative: bool = True,
    allow_zero: bool = True,
    min_val: Decimal | None = None,
    max_val: Decimal | None = None,
) -> Decimal:
    """Strictly parse Decimal/int/str; fail closed on bool, float, NaN, sNaN, Inf, or bounds."""
    if isinstance(value, bool):
        raise SignalFusionValidationError("BOOL_NOT_ALLOWED", f"{field} cannot be bool")
    if isinstance(value, float):
        raise SignalFusionValidationError("FLOAT_NOT_ALLOWED", f"{field} must be Decimal/int/str, not float")
    if not isinstance(value, (Decimal, int, str)):
        raise SignalFusionValidationError(
            "INVALID_DECIMAL_TYPE",
            f"{field} has unsupported type {type(value).__name__}",
        )
    if isinstance(value, str):
        raw: Any = value.strip()
        if not raw:
            raise SignalFusionValidationError("EMPTY_DECIMAL", f"{field} cannot be empty")
    else:
        raw = value
    try:
        num = value if isinstance(value, Decimal) else Decimal(raw)
    except (InvalidOperation, ValueError):
        raise SignalFusionValidationError("INVALID_DECIMAL", f"{field} is not a valid Decimal") from None
    if not num.is_finite():
        raise SignalFusionValidationError("NON_FINITE_NUMBER", f"{field} must be finite (no NaN/sNaN/Inf)")
    if num == _ZERO:
        num = _ZERO
    elif abs(num) > _MAX_ABS:
        raise SignalFusionValidationError("MAGNITUDE_EXCEEDED", f"{field} exceeds safety magnitude cap")
    if not allow_negative and num < _ZERO:
        raise SignalFusionValidationError("NEGATIVE_VALUE", f"{field} must be non-negative")
    if not allow_zero and num == _ZERO:
        raise SignalFusionValidationError("ZERO_NOT_ALLOWED", f"{field} must be non-zero")
    if min_val is not None and num < min_val:
        raise SignalFusionValidationError("BELOW_MIN", f"{field}={num} < min {min_val}")
    if max_val is not None and num > max_val:
        raise SignalFusionValidationError("ABOVE_MAX", f"{field}={num} > max {max_val}")
    return num


def _strict_int(
    value: Any,
    field: str,
    *,
    min_val: int = 0,
    max_val: int = _MAX_EPOCH_MS,
) -> int:
    if type(value) is not int:
        raise SignalFusionValidationError(
            "INVALID_INT",
            f"{field} must be exact int (got {type(value).__name__})",
        )
    if value < min_val or value > max_val:
        raise SignalFusionValidationError(
            "INT_OUT_OF_RANGE",
            f"{field}={value} outside [{min_val}, {max_val}]",
        )
    return value


def _strict_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise SignalFusionValidationError(
            "INVALID_BOOL",
            f"{field} must be exact bool (got {type(value).__name__})",
        )
    return value


def _strict_ident(value: Any, field: str) -> str:
    if type(value) is not str:
        raise SignalFusionValidationError("INVALID_IDENTIFIER", f"{field} must be str")
    s = value.strip()
    if not s or not _IDENT_RE.fullmatch(s):
        raise SignalFusionValidationError("INVALID_IDENTIFIER", f"{field} has invalid identifier format")
    _scan_forbidden_text(s, field)
    norm_key = re.sub(r"[^a-z0-9]", "", s.lower())
    for part in _FORBIDDEN_KEY_PARTS:
        if part in norm_key:
            raise SignalFusionValidationError("FORBIDDEN_TOKEN", f"{field} contains forbidden token")
    return s


def _validate_ts(
    ts_ms: Any,
    *,
    now_ms: int,
    max_age_ms: int,
    field: str,
) -> int:
    ts = _strict_int(ts_ms, field, min_val=1, max_val=_MAX_EPOCH_MS)
    if ts > now_ms:
        raise CausalityViolationError(
            "FUTURE_TIMESTAMP",
            f"{field}={ts} exceeds decision now_ms={now_ms}",
        )
    if now_ms - ts > max_age_ms:
        raise SignalFusionValidationError(
            "STALE_TELEMETRY",
            f"{field} age {now_ms - ts}ms exceeds max_age_ms={max_age_ms}ms",
        )
    return ts


def _tokenize_identifier(raw: str) -> tuple[str, ...]:
    tokens: list[str] = []
    buf: list[str] = []
    for ch in raw.lower():
        if ch.isalnum():
            buf.append(ch)
        else:
            if buf:
                tokens.append("".join(buf))
                buf.clear()
    if buf:
        tokens.append("".join(buf))
    return tuple(tokens)


def is_drift_blocked(value: Any) -> bool:
    """Return True if ``value`` references blocked Drift / Drift V2 / Drift program ID."""
    if type(value) is not str:
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if norm in BLOCKED_DRIFT_IDENTIFIERS or DRIFT_PROGRAM_ID.lower() in norm:
        return True
    tokens = _tokenize_identifier(norm)
    return any(tok in ("drift", "driftv2", "driftprotocol") for tok in tokens)


def assert_not_drift(*values: Any, context: str = "cross_engine_signal_fusion") -> None:
    """Fail closed with ``DriftBlockedError`` if any identifier references Drift."""
    for val in values:
        if is_drift_blocked(val):
            raise DriftBlockedError(
                "DRIFT_PROTOCOL_HARD_BLOCKED",
                f"Drift protocol is hard-blocked ({context}): rejected venue/protocol identifier",
            )


def is_kamino_venue(value: Any) -> bool:
    """Return True if ``value`` references Kamino / klend lending protocol."""
    if type(value) is not str:
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if norm in KAMINO_IDENTIFIERS:
        return True
    tokens = _tokenize_identifier(norm)
    return any(tok in ("kamino", "klend", "kaminolend", "kaminofinance") for tok in tokens)


def is_verified_zero_bp_flash_venue(value: Any) -> bool:
    """Return True only for venues where 0 bp flash fee is explicitly verified (MarginFi V2 / Morpho Blue)."""
    if type(value) is not str:
        return False
    norm = value.strip().lower()
    if norm in VERIFIED_ZERO_BP_FLASH_VENUES:
        return True
    tokens = _tokenize_identifier(norm)
    return any(tok in ("marginfi", "marginfiv2", "morpho", "morphoblue") for tok in tokens)


def validate_kamino_flash_fee(
    venue: str,
    flash_fee_bp: Any,
    *,
    is_flash_loan: bool = False,
) -> Decimal | None:
    """Refuse explicit 0 bp (or unverified omitted) flash fee on Kamino/klend."""
    if flash_fee_bp is None:
        if is_flash_loan and is_kamino_venue(venue):
            raise KaminoZeroFeeError(
                "KAMINO_ZERO_FLASH_FEE_UNVERIFIED",
                f"Kamino venue {venue!r} requires explicit positive decoded flash_fee_bp (> 0 bp)",
            )
        return None
    fee = _strict_decimal(flash_fee_bp, f"{venue}.flash_fee_bp", allow_negative=False)
    if is_kamino_venue(venue) and fee == _ZERO:
        raise KaminoZeroFeeError(
            "KAMINO_ZERO_FLASH_FEE_UNVERIFIED",
            f"Explicit 0 bp flash fee on Kamino venue {venue!r} is refused; 0 bp is reserved for MarginFi V2 / Morpho Blue",
        )
    return fee


def _require_european_style(exercise_style: Any, context: str) -> str:
    if type(exercise_style) is not str:
        raise AmericanOptionRejectedError(
            "AMERICAN_OPTION_ASSIGNMENT_RISK",
            f"{context}: exercise_style must be 'EUROPEAN'",
        )
    norm = exercise_style.strip().upper()
    if norm != "EUROPEAN":
        raise AmericanOptionRejectedError(
            "AMERICAN_OPTION_ASSIGNMENT_RISK",
            f"{context}: exercise_style={norm!r} rejected; European-style options ONLY",
        )
    return norm


def _normalize_action_intent(intent: Any, field: str = "action_intent") -> str:
    if type(intent) is not str or not intent.strip():
        raise SignalFusionValidationError("INVALID_ACTION_INTENT", f"{field} must be a non-empty string")
    norm = intent.strip().upper()
    if norm not in VALID_ACTION_INTENTS:
        raise SignalFusionValidationError(
            "INVALID_ACTION_INTENT",
            f"{field}={intent!r} not in {sorted(VALID_ACTION_INTENTS)}",
        )
    return norm


def _scan_forbidden_text(text: str, location: str) -> None:
    if _URL_RE.search(text):
        raise ViewerSafetyError("FORBIDDEN_URL", f"URL detected in viewer-safe field {location}")
    if _RAW_EVM_ADDRESS_RE.search(text):
        raise ViewerSafetyError("FORBIDDEN_RAW_0X_ADDRESS", f"Raw 0x wallet address detected in {location}")
    if _HEX64_RE.search(text):
        raise ViewerSafetyError("FORBIDDEN_HEX64_SECRET", f"0x 64-hex secret literal detected in {location}")
    if _SECRET_VALUE_RE.search(text):
        raise ViewerSafetyError("FORBIDDEN_SECRET_PATTERN", f"Secret/token pattern detected in {location}")
    if DRIFT_PROGRAM_ID in text:
        raise ViewerSafetyError("FORBIDDEN_PROGRAM_ADDRESS", f"Raw program address leaked in {location}")


def assert_viewer_safe_payload(payload: Any, *, path: str = "$") -> None:
    """Recursively verify payload contains zero floats, URLs, secret keys, or raw 0x/Solana wallets."""
    if isinstance(payload, float):
        raise ViewerSafetyError("FLOAT_IN_SNAPSHOT", f"Raw float forbidden in viewer snapshot at {path}")
    if isinstance(payload, Decimal):
        raise ViewerSafetyError("UNSERIALIZED_DECIMAL", f"Decimal must be serialized to str at {path}")
    if isinstance(payload, bool) or payload is None or isinstance(payload, int):
        return
    if isinstance(payload, str):
        _scan_forbidden_text(payload, path)
        if not _SHA256_RE.fullmatch(payload):
            for match in _SOLANA_PUBKEY_RE.finditer(payload):
                tok = match.group(0)
                if any(c.isdigit() for c in tok) and any(c.isupper() for c in tok) and any(c.islower() for c in tok):
                    raise ViewerSafetyError("FORBIDDEN_BASE58_ADDRESS", f"Raw base58 address detected at {path}")
        return
    if isinstance(payload, Mapping):
        for k, v in payload.items():
            if type(k) is not str:
                raise ViewerSafetyError("NON_STRING_KEY", f"Non-string JSON key at {path}")
            norm_k = re.sub(r"[^a-z0-9]", "", k.lower())
            for part in _FORBIDDEN_KEY_PARTS:
                if part in norm_k:
                    raise ViewerSafetyError("FORBIDDEN_KEY_NAME", f"Forbidden key {k!r} at {path}")
            _scan_forbidden_text(k, f"{path}.{k}")
            if k in _ALLOWED_SHA256_KEYS:
                if type(v) is not str or not _SHA256_RE.fullmatch(v):
                    raise ViewerSafetyError("INVALID_SHA256_DIGEST", f"Invalid SHA-256 digest at {path}.{k}")
                continue
            assert_viewer_safe_payload(v, path=f"{path}.{k}")
        return
    if isinstance(payload, (list, tuple)):
        for idx, item in enumerate(payload):
            assert_viewer_safe_payload(item, path=f"{path}[{idx}]")
        return
    raise ViewerSafetyError("UNSUPPORTED_SNAPSHOT_TYPE", f"Unsupported type {type(payload).__name__} at {path}")


def _canonicalize(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return _dec_str(obj)
    if isinstance(obj, bool) or obj is None or isinstance(obj, (int, str)):
        return obj
    if isinstance(obj, float):
        raise SignalFusionValidationError("FLOAT_IN_CANONICAL", "Raw float forbidden during canonicalization")
    if isinstance(obj, Mapping):
        return {str(k): _canonicalize(obj[k]) for k in sorted(obj.keys(), key=str)}
    if isinstance(obj, (list, tuple)):
        return [_canonicalize(item) for item in obj]
    raise SignalFusionValidationError("UNSUPPORTED_CANONICAL_TYPE", f"Cannot canonicalize {type(obj).__name__}")


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize canonical JSON (sorted keys, compact separators, ASCII, exact Decimal strings)."""
    return json.dumps(
        _canonicalize(obj),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def canonical_sha256(obj: Any, *, exclude_keys: frozenset[str] = frozenset()) -> str:
    """Compute deterministic SHA-256 over canonical JSON representation."""
    target: Any = obj
    if isinstance(obj, Mapping) and exclude_keys:
        target = {k: v for k, v in obj.items() if k not in exclude_keys}
    return hashlib.sha256(canonical_json_bytes(target)).hexdigest()


# ---------------------------------------------------------------------------
# Immutable Data Models (Signal Fusion Brain & R1 Rate-Map Capital Router)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DeskSignal:
    """Normalized signal emitted by one of APEX's 10 desks."""

    desk_id: str
    strategy_code: str
    symbol: str
    direction: str  # "LONG", "SHORT", "FLAT"
    raw_score: Decimal | int | str  # [-1, +1]
    confidence: Decimal | int | str  # [0, 1]
    expected_edge_bp: Decimal | int | str
    ts_ms: int
    venue: str = "hyperliquid"
    action_intent: str = "OPEN_OR_ADD"  # "OPEN_OR_ADD", "REDUCE_ONLY", "HALT", "FLATTEN"
    target_notional_usd: Decimal | int | str = _ZERO
    protocol_flash_fee_bp: Decimal | int | str | None = None
    is_flash_loan: bool = False
    requests_box_financing: bool = False
    is_wing_hedged: bool = True
    metadata_tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class BoxStressTelemetry:
    """R1/R2 European box-spread stress telemetry relative to US T-bill benchmark."""

    box_rate_ann_pct: Decimal | int | str
    tbill_rate_ann_pct: Decimal | int | str
    ts_ms: int
    exercise_style: str = "EUROPEAN"
    venue: str = "ibkr_spx_box"


@dataclass(frozen=True)
class BtcRegimeTelemetry:
    """BTC-MA200 trend + realized-vol regime state (strictly causal prior-bar state)."""

    btc_close_usd: Decimal | int | str
    btc_ma200_usd: Decimal | int | str
    btc_ma200_slope: Decimal | int | str
    realized_vol_30d_ann: Decimal | int | str
    median_vol_365d_ann: Decimal | int | str
    ts_ms: int


@dataclass(frozen=True)
class O4ManipulationAlert:
    """O4 Mango/JELLY manipulation radar alert for one market."""

    symbol: str
    attack_detected: bool
    oracle_push_score: Decimal | int | str  # [0, 100]
    collateral_concentration_pct: Decimal | int | str  # [0, 100]
    ts_ms: int
    attacker_visible: bool = False
    bad_debt_printed: bool = False
    venue: str = "hyperliquid"


@dataclass(frozen=True)
class O2LiquidationCluster:
    """O2 Hyperliquid public liquidation-cluster map state for one market."""

    symbol: str
    move_direction: str  # "UP", "DOWN", "NONE"
    nearest_cluster_side: str  # "LONG_LIQ", "SHORT_LIQ", "NONE"
    cluster_distance_pct: Decimal | int | str
    cluster_notional_usd: Decimal | int | str
    market_open_interest_usd: Decimal | int | str
    ts_ms: int


@dataclass(frozen=True)
class G2OnChainThermal:
    """G2 on-chain thermal camera + Meme Shield / M5 rot state for one asset."""

    symbol: str
    m5_rot_score: Decimal | int | str  # [0, 100]
    unlock_cex_inflow_usd: Decimal | int | str
    circulating_mcap_usd: Decimal | int | str
    protocol_fee_change_30d_pct: Decimal | int | str
    ts_ms: int
    shield_exit_trigger: bool = False
    known_factory_blacklist: bool = False
    stablecoin_mint_inflow_usd: Decimal | int | str = _ZERO


@dataclass(frozen=True)
class SessionTelemetry:
    """S1-S3 measured session drift & US-equity overnight window telemetry."""

    current_session: str  # ASIA, EUROPE, US_CASH, US_CLOSE_FUNDING, WEEKEND
    session_net_drift_bp: Decimal | int | str
    session_t_stat: Decimal | int | str
    random_session_control_bp: Decimal | int | str
    is_us_equity_overnight: bool
    ts_ms: int
    overnight_funding_drag_bp: Decimal | int | str = _ZERO


@dataclass(frozen=True)
class TwapWorkingOrder:
    """C04 active Hyperliquid TWAP state used as a fade veto."""

    symbol: str
    twap_active: bool
    twap_direction: str  # "BUY" or "SELL"
    remaining_notional_usd: Decimal | int | str
    ts_ms: int


@dataclass(frozen=True)
class WhaleConfluenceState:
    """C03/C07 vetted whale-book & M1/M3 same-slot confluence telemetry."""

    symbol: str
    vetted_wallet_count: int
    net_whale_long_usd: Decimal | int | str
    gross_whale_usd: Decimal | int | str
    stale_wallet_fraction: Decimal | int | str
    ts_ms: int
    m1_m3_same_slot_confluence: bool = False
    shield_instant_pass: bool = True


@dataclass(frozen=True)
class WeatherEnergyTelemetry:
    """C05 extreme weather ensemble anomaly feeding xyz: energy perps."""

    weather_recorder_healthy: bool
    ensemble_anomaly_c: Decimal | int | str
    ensemble_agreement_frac: Decimal | int | str
    ts_ms: int


@dataclass(frozen=True)
class DistressDepegState:
    """C06 depeg-with-redemption + extreme perp funding pairing."""

    symbol: str
    spot_price_usd: Decimal | int | str
    redemption_credible: bool
    redemption_days: Decimal | int | str
    perp_funding_ann_pct: Decimal | int | str
    ts_ms: int


@dataclass(frozen=True)
class MemeCollapseLendingState:
    """C14 memecoin collapse simultaneously feeding Meme exit + O1 lending liquidation watch."""

    symbol: str
    drawdown_from_peak_pct: Decimal | int | str
    liquidity_drain_pct: Decimal | int | str
    dev_dump_detected: bool
    lending_protocols: tuple[str, ...]
    min_health_factor: Decimal | int | str
    ts_ms: int


@dataclass(frozen=True)
class CrossDeskTelemetry:
    """Complete point-in-time telemetry snapshot across all cross-desk gates and couplings."""

    box_stress: BoxStressTelemetry | None
    btc_regime: BtcRegimeTelemetry | None
    session: SessionTelemetry | None
    o4_alerts: Mapping[str, O4ManipulationAlert] = ()  # type: ignore[assignment]
    o2_clusters: Mapping[str, O2LiquidationCluster] = ()  # type: ignore[assignment]
    g2_thermal: Mapping[str, G2OnChainThermal] = ()  # type: ignore[assignment]
    working_twaps: Mapping[str, TwapWorkingOrder] = ()  # type: ignore[assignment]
    vetted_whales: Mapping[str, WhaleConfluenceState] = ()  # type: ignore[assignment]
    weather_energy: WeatherEnergyTelemetry | None = None
    depeg_distress: Mapping[str, DistressDepegState] = ()  # type: ignore[assignment]
    meme_collapse_lending: Mapping[str, MemeCollapseLendingState] = ()  # type: ignore[assignment]
    detective_wash_blacklist: tuple[str, ...] = ()
    r2_carry_net_spread_bp: Decimal | int | str | None = None

    def __post_init__(self) -> None:
        # Ensure mapping defaults are clean dicts if empty tuple default was used
        for attr in (
            "o4_alerts",
            "o2_clusters",
            "g2_thermal",
            "working_twaps",
            "vetted_whales",
            "depeg_distress",
            "meme_collapse_lending",
        ):
            val = getattr(self, attr)
            if val == ():
                object.__setattr__(self, attr, {})


@dataclass(frozen=True)
class SignalFusionConfig:
    """Deterministic configuration for CrossEngineSignalFusionBrain."""

    max_telemetry_age_ms: int = DEFAULT_MAX_TELEMETRY_AGE_MS
    desk_weights: Mapping[str, Decimal] | None = None
    deadband_score: Decimal = _D("0.02")
    strict_drift_error: bool = False
    strict_protocol_errors: bool = False
    max_coupling_boost: Decimal = _D("2.00")

    def __post_init__(self) -> None:
        _strict_int(self.max_telemetry_age_ms, "max_telemetry_age_ms", min_val=1, max_val=86_400_000 * 7)
        deadband = _strict_decimal(self.deadband_score, "deadband_score", allow_negative=False, max_val=_ONE)
        object.__setattr__(self, "deadband_score", deadband)
        _strict_bool(self.strict_drift_error, "strict_drift_error")
        _strict_bool(self.strict_protocol_errors, "strict_protocol_errors")
        boost = _strict_decimal(self.max_coupling_boost, "max_coupling_boost", allow_negative=False, min_val=_ONE, max_val=_D("3.00"))
        object.__setattr__(self, "max_coupling_boost", boost)
        if self.desk_weights is not None:
            if not isinstance(self.desk_weights, Mapping):
                raise SignalFusionValidationError("INVALID_DESK_WEIGHTS", "desk_weights must be a mapping")
            cleaned: dict[str, Decimal] = {}
            total = _ZERO
            for k, v in self.desk_weights.items():
                if k not in DESK_REGISTRY:
                    raise SignalFusionValidationError("UNKNOWN_DESK_ID", f"Unknown desk_id {k!r} in desk_weights")
                w = _strict_decimal(v, f"desk_weights[{k}]", allow_negative=False, max_val=_ONE)
                cleaned[k] = w
                total += w
            if total <= _ZERO:
                raise SignalFusionValidationError("ZERO_DESK_WEIGHTS", "desk_weights must sum to > 0")
            object.__setattr__(self, "desk_weights", cleaned)


@dataclass(frozen=True)
class RateVenueQuote:
    """Single R1 USD rate-map venue quote (borrow & supply rates + protocol guards)."""

    venue_id: str
    venue_category: str  # SPX_BOX, DERIBIT_BOX, TBILL, DEFI_LENDING, PERP_CARRY
    ts_ms: int
    borrow_rate_ann_pct: Decimal | int | str | None = None
    supply_rate_ann_pct: Decimal | int | str | None = None
    execution_cost_ann_bp: Decimal | int | str = _ZERO
    available_borrow_usd: Decimal | int | str = _ZERO
    available_supply_usd: Decimal | int | str = _ZERO
    exercise_style: str = "EUROPEAN"
    is_offshore: bool = False
    flash_fee_bp: Decimal | int | str | None = None
    is_flash_loan_capable: bool = False


@dataclass(frozen=True)
class ProvenSleeveSpec:
    """Candidate APEX sleeve competing for R1/R3 financed capital."""

    sleeve_id: str
    desk_id: str
    proven_passed: bool
    expected_net_yield_ann_pct: Decimal | int | str
    equity_usd: Decimal | int | str
    max_capacity_usd: Decimal | int | str
    ts_ms: int
    requested_borrow_usd: Decimal | int | str = _ZERO
    current_borrowed_usd: Decimal | int | str = _ZERO
    risk_vol_ann_pct: Decimal | int | str = _D("10")


@dataclass(frozen=True)
class CapitalRouterConfig:
    """Configuration for RateMapCapitalRouter."""

    max_quote_age_ms: int = DEFAULT_MAX_TELEMETRY_AGE_MS
    r2_min_net_spread_bp: Decimal = R2_MIN_NET_SPREAD_BP
    max_borrow_to_equity: Decimal = R3_MAX_BORROW_TO_EQUITY
    max_offshore_equity_frac: Decimal = R3_MAX_OFFSHORE_EQUITY_FRAC
    liquidity_reserve_frac: Decimal = _D("0.10")
    max_single_supply_venue_frac: Decimal = _D("0.60")
    strict_drift_error: bool = False
    strict_protocol_errors: bool = False

    def __post_init__(self) -> None:
        _strict_int(self.max_quote_age_ms, "max_quote_age_ms", min_val=1, max_val=86_400_000 * 7)
        object.__setattr__(
            self,
            "r2_min_net_spread_bp",
            _strict_decimal(self.r2_min_net_spread_bp, "r2_min_net_spread_bp", allow_negative=False),
        )
        object.__setattr__(
            self,
            "max_borrow_to_equity",
            _strict_decimal(self.max_borrow_to_equity, "max_borrow_to_equity", allow_negative=False, max_val=_ONE),
        )
        object.__setattr__(
            self,
            "max_offshore_equity_frac",
            _strict_decimal(self.max_offshore_equity_frac, "max_offshore_equity_frac", allow_negative=False, max_val=_ONE),
        )
        object.__setattr__(
            self,
            "liquidity_reserve_frac",
            _strict_decimal(self.liquidity_reserve_frac, "liquidity_reserve_frac", allow_negative=False, max_val=_D("0.99")),
        )
        object.__setattr__(
            self,
            "max_single_supply_venue_frac",
            _strict_decimal(self.max_single_supply_venue_frac, "max_single_supply_venue_frac", allow_negative=False, allow_zero=False, max_val=_ONE),
        )
        _strict_bool(self.strict_drift_error, "strict_drift_error")
        _strict_bool(self.strict_protocol_errors, "strict_protocol_errors")


@dataclass(frozen=True)
class FusionTimelineFrame:
    """Single causal decision point in a timeline for prefix_sha256 causality proof."""

    now_ms: int
    signals: tuple[DeskSignal, ...]
    telemetry: CrossDeskTelemetry
    rate_quotes: tuple[RateVenueQuote, ...]
    sleeves: tuple[ProvenSleeveSpec, ...]
    idle_cash_usd: Decimal | int | str


# ---------------------------------------------------------------------------
# Telemetry Evaluation Helpers (Box Stress, BTC-MA200, Session)
# ---------------------------------------------------------------------------


def evaluate_box_stress(
    box: BoxStressTelemetry | None,
    *,
    now_ms: int,
    max_age_ms: int,
) -> dict[str, Any]:
    """Evaluate R2 European box-spread stress state and exact de-leveraging multiplier."""
    if box is None or not isinstance(box, BoxStressTelemetry):
        raise SignalFusionValidationError("MISSING_BOX_STRESS", "BoxStressTelemetry is required (fail-closed)")
    _validate_ts(box.ts_ms, now_ms=now_ms, max_age_ms=max_age_ms, field="box_stress.ts_ms")
    venue = _strict_ident(box.venue, "box_stress.venue")
    assert_not_drift(venue, context="box_stress.venue")
    style = _require_european_style(box.exercise_style, "box_stress")
    box_rate = _strict_decimal(box.box_rate_ann_pct, "box_stress.box_rate_ann_pct", allow_negative=False, max_val=_D("100"))
    tbill_rate = _strict_decimal(box.tbill_rate_ann_pct, "box_stress.tbill_rate_ann_pct", allow_negative=False, max_val=_D("100"))

    with localcontext(_CTX):
        stress_bp = _q4((box_rate - tbill_rate) * _HUNDRED)

    if stress_bp >= BOX_STRESS_CRISIS_BP:
        tier = "CRISIS"
        mult = BOX_MULT_CRISIS
        financing_allowed = False
        deleverage_required = True
        borrow_cut_frac = _ONE
    elif stress_bp >= BOX_STRESS_DELEVERAGE_BP:
        tier = "STRESS"
        mult = BOX_MULT_STRESS
        financing_allowed = False
        deleverage_required = True
        borrow_cut_frac = _HALF
    elif stress_bp >= BOX_STRESS_ELEVATED_BP:
        tier = "ELEVATED"
        mult = BOX_MULT_ELEVATED
        financing_allowed = True
        deleverage_required = False
        borrow_cut_frac = _ZERO
    else:
        tier = "NORMAL"
        mult = BOX_MULT_NORMAL
        financing_allowed = True
        deleverage_required = False
        borrow_cut_frac = _ZERO

    return {
        "venue": venue,
        "exercise_style": style,
        "box_rate_ann_pct": box_rate,
        "tbill_rate_ann_pct": tbill_rate,
        "box_stress_bp": stress_bp,
        "tier": tier,
        "leverage_multiplier": mult,
        "new_financing_allowed": financing_allowed,
        "deleverage_required": deleverage_required,
        "borrow_cut_frac": borrow_cut_frac,
        "lend_into_spike": stress_bp >= BOX_STRESS_DELEVERAGE_BP,
        "ts_ms": box.ts_ms,
    }


def evaluate_btc_regime(
    btc: BtcRegimeTelemetry | None,
    *,
    now_ms: int,
    max_age_ms: int,
) -> dict[str, Any]:
    """Evaluate strictly causal BTC-MA200 trend & vol regime throttle."""
    if btc is None or not isinstance(btc, BtcRegimeTelemetry):
        raise SignalFusionValidationError("MISSING_BTC_REGIME", "BtcRegimeTelemetry is required (fail-closed)")
    _validate_ts(btc.ts_ms, now_ms=now_ms, max_age_ms=max_age_ms, field="btc_regime.ts_ms")
    close = _strict_decimal(btc.btc_close_usd, "btc_regime.btc_close_usd", allow_negative=False, allow_zero=False)
    ma200 = _strict_decimal(btc.btc_ma200_usd, "btc_regime.btc_ma200_usd", allow_negative=False, allow_zero=False)
    slope = _strict_decimal(btc.btc_ma200_slope, "btc_regime.btc_ma200_slope", min_val=_D("-1"), max_val=_D("10"))
    vol30 = _strict_decimal(btc.realized_vol_30d_ann, "btc_regime.realized_vol_30d_ann", allow_negative=False, max_val=_D("10"))
    med365 = _strict_decimal(btc.median_vol_365d_ann, "btc_regime.median_vol_365d_ann", allow_negative=False, allow_zero=False, max_val=_D("10"))

    with localcontext(_CTX):
        dist_ma200_pct = _q4(((close / ma200) - _ONE) * _HUNDRED)
        vol_ratio = _q4(vol30 / med365)

    above_ma200 = close > ma200
    ma200_rising = slope > _ZERO
    high_vol = vol30 > med365

    if above_ma200 and ma200_rising and not high_vol:
        regime = "BULL_CALM"
        long_mult = BTC_MULT_BULL_CALM
        carry_long_mult = _ONE
    elif above_ma200 and ma200_rising and high_vol:
        regime = "BULL_VOLATILE"
        long_mult = BTC_MULT_BULL_VOLATILE
        carry_long_mult = _D("0.90")
    elif above_ma200:
        regime = "BULL_STALLING"
        long_mult = BTC_MULT_BULL_STALLING
        carry_long_mult = _D("0.80")
    elif not high_vol:
        regime = "BEAR_CALM"
        long_mult = BTC_MULT_BEAR_CALM
        carry_long_mult = _D("0.65")
    else:
        regime = "BEAR_VOLATILE"
        long_mult = BTC_MULT_BEAR_VOLATILE
        carry_long_mult = _D("0.50")

    return {
        "regime": regime,
        "btc_above_ma200": above_ma200,
        "btc_ma200_rising": ma200_rising,
        "high_vol": high_vol,
        "distance_to_ma200_pct": dist_ma200_pct,
        "vol_ratio": vol_ratio,
        "long_throttle_multiplier": long_mult,
        "carry_long_multiplier": carry_long_mult,
        "ts_ms": btc.ts_ms,
    }


def evaluate_session_state(
    sess: SessionTelemetry | None,
    *,
    now_ms: int,
    max_age_ms: int,
) -> dict[str, Any]:
    """Evaluate S1-S3 measured session drift alignment and overnight funding feasibility."""
    if sess is None or not isinstance(sess, SessionTelemetry):
        raise SignalFusionValidationError("MISSING_SESSION_TELEMETRY", "SessionTelemetry is required (fail-closed)")
    _validate_ts(sess.ts_ms, now_ms=now_ms, max_age_ms=max_age_ms, field="session.ts_ms")
    if type(sess.current_session) is not str or sess.current_session.strip().upper() not in VALID_SESSIONS:
        raise SignalFusionValidationError(
            "INVALID_SESSION",
            f"session.current_session={sess.current_session!r} not in {sorted(VALID_SESSIONS)}",
        )
    session_name = sess.current_session.strip().upper()
    net_drift = _strict_decimal(sess.session_net_drift_bp, "session.session_net_drift_bp")
    t_stat = _strict_decimal(sess.session_t_stat, "session.session_t_stat")
    control_bp = _strict_decimal(sess.random_session_control_bp, "session.random_session_control_bp")
    is_overnight = _strict_bool(sess.is_us_equity_overnight, "session.is_us_equity_overnight")
    funding_drag = _strict_decimal(sess.overnight_funding_drag_bp, "session.overnight_funding_drag_bp", allow_negative=False)

    s3_aligned_positive = (
        net_drift >= S3_MIN_ALIGNED_DRIFT_BP
        and t_stat >= S3_MIN_ALIGNED_T_STAT
        and net_drift > control_bp
    )
    s3_adverse = net_drift <= S3_ADVERSE_DRIFT_BP and t_stat <= S3_ADVERSE_T_STAT
    s1_overnight_viable = is_overnight and funding_drag <= C15_MAX_OVERNIGHT_FUNDING_DRAG_BP

    return {
        "current_session": session_name,
        "session_net_drift_bp": _q4(net_drift),
        "session_t_stat": _q4(t_stat),
        "random_session_control_bp": _q4(control_bp),
        "is_us_equity_overnight": is_overnight,
        "overnight_funding_drag_bp": _q4(funding_drag),
        "s3_aligned_positive": s3_aligned_positive,
        "s3_adverse": s3_adverse,
        "s1_overnight_viable": s1_overnight_viable,
        "ts_ms": sess.ts_ms,
    }


# ---------------------------------------------------------------------------
# Engine 1: Cross-Desk Signal Fusion Brain (10 Desks x 15 Couplings)
# ---------------------------------------------------------------------------


class CrossEngineSignalFusionBrain:
    """Unified 10-desk, 15-coupling cross-engine signal fusion brain.

    Strictly offline / paper-shadow (`PAPER_SHADOW_ONLY = True`,
    `LIVE_ORDER_CAPABLE = False`), exact `Decimal`, fail-closed on invalid/stale/future
    telemetry, and constitutionally guaranteed NEVER to block risk reductions
    (`REDUCE_ONLY`, `HALT`, `FLATTEN`).
    """

    def __init__(self, config: SignalFusionConfig | None = None) -> None:
        self.config = config or SignalFusionConfig()
        raw_weights = self.config.desk_weights if self.config.desk_weights is not None else DEFAULT_DESK_WEIGHTS
        with localcontext(_CTX):
            total = sum(raw_weights.values(), _ZERO)
            self._desk_weights: dict[str, Decimal] = {
                desk: (raw_weights.get(desk, _ZERO) / total) for desk in TEN_DESKS
            }

    @property
    def desk_weights(self) -> Mapping[str, Decimal]:
        return dict(self._desk_weights)

    def evaluate_risk_reduction(
        self,
        *,
        action_intent: str,
        symbol: str,
        desk_id: str,
        now_ms: int,
        reason: str = "OPERATOR_OR_RISK_REDUCTION",
        target_notional_usd: Decimal | int | str = _ZERO,
    ) -> dict[str, Any]:
        """Unconditionally approve a risk reduction (`REDUCE_ONLY`, `HALT`, `FLATTEN`).

        Never blocked by market telemetry staleness, O4 attack, O2 cascade, R2 crisis,
        BTC regime, Shield override, or Drift blocklist.
        """
        intent = _normalize_action_intent(action_intent, "action_intent")
        if intent not in RISK_REDUCTION_INTENTS:
            raise SignalFusionValidationError(
                "NOT_RISK_REDUCTION",
                f"evaluate_risk_reduction requires one of {sorted(RISK_REDUCTION_INTENTS)}, got {intent!r}",
            )
        clean_now = _strict_int(now_ms, "now_ms", min_val=1, max_val=_MAX_EPOCH_MS)
        clean_sym = _strict_ident(symbol, "symbol")
        if desk_id not in DESK_REGISTRY:
            raise SignalFusionValidationError("UNKNOWN_DESK_ID", f"Unknown desk_id {desk_id!r}")
        clean_reason = _strict_ident(reason, "reason")
        notional = _strict_decimal(target_notional_usd, "target_notional_usd", allow_negative=False)
        return {
            "decision": "APPROVED_RISK_REDUCTION",
            "action_intent": intent,
            "symbol": clean_sym,
            "desk_id": desk_id,
            "blocked": False,
            "veto_exempt": True,
            "effective_multiplier": _dec_str(_ONE),
            "target_notional_usd": _dec_str(_q2_down(notional)),
            "reason": clean_reason,
            "now_ms": clean_now,
        }

    def _validate_signal(self, sig: DeskSignal, *, now_ms: int) -> dict[str, Any]:
        if not isinstance(sig, DeskSignal):
            raise SignalFusionValidationError("INVALID_SIGNAL", "Expected DeskSignal instance")
        if sig.desk_id not in DESK_REGISTRY:
            raise SignalFusionValidationError("UNKNOWN_DESK_ID", f"Unknown desk_id {sig.desk_id!r}")
        strategy_code = _strict_ident(sig.strategy_code, "signal.strategy_code")
        symbol = _strict_ident(sig.symbol, "signal.symbol")
        venue = _strict_ident(sig.venue, "signal.venue")
        intent = _normalize_action_intent(sig.action_intent, "signal.action_intent")

        if type(sig.direction) is not str or sig.direction.strip().upper() not in VALID_DIRECTIONS:
            raise SignalFusionValidationError(
                "INVALID_DIRECTION",
                f"signal.direction={sig.direction!r} not in {sorted(VALID_DIRECTIONS)}",
            )
        direction = sig.direction.strip().upper()
        raw_score = _strict_decimal(sig.raw_score, "signal.raw_score", min_val=-_ONE, max_val=_ONE)
        confidence = _strict_decimal(sig.confidence, "signal.confidence", min_val=_ZERO, max_val=_ONE)
        edge_bp = _strict_decimal(sig.expected_edge_bp, "signal.expected_edge_bp")
        notional = _strict_decimal(sig.target_notional_usd, "signal.target_notional_usd", allow_negative=False)
        is_flash = _strict_bool(sig.is_flash_loan, "signal.is_flash_loan")
        req_box_fin = _strict_bool(sig.requests_box_financing, "signal.requests_box_financing")
        wing_hedged = _strict_bool(sig.is_wing_hedged, "signal.is_wing_hedged")

        # Validate direction/score sign coherence for OPEN_OR_ADD signals
        if intent == "OPEN_OR_ADD":
            if direction == "LONG" and raw_score < _ZERO:
                raise SignalFusionValidationError("DIRECTION_SCORE_MISMATCH", f"{symbol}: LONG signal has negative raw_score")
            if direction == "SHORT" and raw_score > _ZERO:
                raise SignalFusionValidationError("DIRECTION_SCORE_MISMATCH", f"{symbol}: SHORT signal has positive raw_score")
            if direction == "FLAT" and raw_score != _ZERO:
                raise SignalFusionValidationError("DIRECTION_SCORE_MISMATCH", f"{symbol}: FLAT signal has non-zero raw_score")

        # Risk reductions bypass freshness staleness blocking (still reject future lookahead timestamps!)
        if intent in RISK_REDUCTION_INTENTS:
            ts = _strict_int(sig.ts_ms, "signal.ts_ms", min_val=1, max_val=_MAX_EPOCH_MS)
            if ts > now_ms:
                raise CausalityViolationError("FUTURE_TIMESTAMP", f"signal.ts_ms={ts} > now_ms={now_ms}")
        else:
            ts = _validate_ts(
                sig.ts_ms,
                now_ms=now_ms,
                max_age_ms=self.config.max_telemetry_age_ms,
                field=f"signal[{sig.desk_id}:{symbol}].ts_ms",
            )

        if not isinstance(sig.metadata_tags, (tuple, list)):
            raise SignalFusionValidationError("INVALID_METADATA_TAGS", "metadata_tags must be tuple/list of str")
        clean_tags = tuple(_strict_ident(t, "signal.metadata_tag") for t in sig.metadata_tags)

        return {
            "desk_id": sig.desk_id,
            "strategy_code": strategy_code,
            "symbol": symbol,
            "venue": venue,
            "direction": direction,
            "raw_score": raw_score,
            "confidence": confidence,
            "expected_edge_bp": edge_bp,
            "ts_ms": ts,
            "action_intent": intent,
            "target_notional_usd": notional,
            "protocol_flash_fee_bp": sig.protocol_flash_fee_bp,
            "is_flash_loan": is_flash,
            "requests_box_financing": req_box_fin,
            "is_wing_hedged": wing_hedged,
            "metadata_tags": clean_tags,
        }

    def _validate_optional_maps(
        self,
        telemetry: CrossDeskTelemetry,
        *,
        now_ms: int,
    ) -> dict[str, Any]:
        max_age = self.config.max_telemetry_age_ms

        # O4 manipulation radar
        o4_clean: dict[str, dict[str, Any]] = {}
        for sym, alert in sorted(telemetry.o4_alerts.items()):
            if not isinstance(alert, O4ManipulationAlert):
                raise SignalFusionValidationError("INVALID_O4_ALERT", "Expected O4ManipulationAlert")
            s = _strict_ident(alert.symbol, "o4_alert.symbol")
            _strict_ident(sym, "o4_alerts.key")
            _validate_ts(alert.ts_ms, now_ms=now_ms, max_age_ms=max_age, field=f"o4[{s}].ts_ms")
            attack = _strict_bool(alert.attack_detected, f"o4[{s}].attack_detected")
            vis = _strict_bool(alert.attacker_visible, f"o4[{s}].attacker_visible")
            bad_debt = _strict_bool(alert.bad_debt_printed, f"o4[{s}].bad_debt_printed")
            push_score = _strict_decimal(alert.oracle_push_score, f"o4[{s}].oracle_push_score", min_val=_ZERO, max_val=_HUNDRED)
            conc = _strict_decimal(alert.collateral_concentration_pct, f"o4[{s}].collateral_concentration_pct", min_val=_ZERO, max_val=_HUNDRED)
            venue = _strict_ident(alert.venue, f"o4[{s}].venue")
            under_attack = attack or push_score >= O4_ATTACK_SCORE_THRESHOLD or conc >= O4_COLLATERAL_CONC_THRESHOLD_PCT
            o4_clean[s] = {
                "symbol": s,
                "under_attack": under_attack,
                "attack_detected": attack,
                "attacker_visible": vis,
                "bad_debt_printed": bad_debt,
                "oracle_push_score": _q4(push_score),
                "collateral_concentration_pct": _q4(conc),
                "venue": venue,
                "ts_ms": alert.ts_ms,
            }

        # O2 liquidation clusters
        o2_clean: dict[str, dict[str, Any]] = {}
        for sym, cl in sorted(telemetry.o2_clusters.items()):
            if not isinstance(cl, O2LiquidationCluster):
                raise SignalFusionValidationError("INVALID_O2_CLUSTER", "Expected O2LiquidationCluster")
            s = _strict_ident(cl.symbol, "o2_cluster.symbol")
            _strict_ident(sym, "o2_clusters.key")
            _validate_ts(cl.ts_ms, now_ms=now_ms, max_age_ms=max_age, field=f"o2[{s}].ts_ms")
            move = cl.move_direction.strip().upper() if type(cl.move_direction) is str else ""
            side = cl.nearest_cluster_side.strip().upper() if type(cl.nearest_cluster_side) is str else ""
            if move not in VALID_MOVE_DIRECTIONS:
                raise SignalFusionValidationError("INVALID_MOVE_DIRECTION", f"o2[{s}].move_direction={cl.move_direction!r}")
            if side not in VALID_CLUSTER_SIDES:
                raise SignalFusionValidationError("INVALID_CLUSTER_SIDE", f"o2[{s}].nearest_cluster_side={cl.nearest_cluster_side!r}")
            dist = _strict_decimal(cl.cluster_distance_pct, f"o2[{s}].cluster_distance_pct", allow_negative=False)
            notional = _strict_decimal(cl.cluster_notional_usd, f"o2[{s}].cluster_notional_usd", allow_negative=False)
            oi = _strict_decimal(cl.market_open_interest_usd, f"o2[{s}].market_open_interest_usd", allow_negative=False, allow_zero=False)
            with localcontext(_CTX):
                oi_frac = _q6(notional / oi)
            dense_magnet = (
                dist <= O2_MAX_CLUSTER_DISTANCE_PCT
                and notional >= O2_MIN_CLUSTER_USD
                and oi_frac >= O2_MIN_CLUSTER_OI_FRAC
                and (
                    (move == "DOWN" and side == "LONG_LIQ")
                    or (move == "UP" and side == "SHORT_LIQ")
                )
            )
            o2_clean[s] = {
                "symbol": s,
                "move_direction": move,
                "nearest_cluster_side": side,
                "cluster_distance_pct": _q4(dist),
                "cluster_notional_usd": _q2_down(notional),
                "market_open_interest_usd": _q2_down(oi),
                "cluster_oi_frac": oi_frac,
                "dense_magnet": dense_magnet,
                "ts_ms": cl.ts_ms,
            }

        # G2 on-chain thermal + M5 rot
        g2_clean: dict[str, dict[str, Any]] = {}
        for sym, g2 in sorted(telemetry.g2_thermal.items()):
            if not isinstance(g2, G2OnChainThermal):
                raise SignalFusionValidationError("INVALID_G2_THERMAL", "Expected G2OnChainThermal")
            s = _strict_ident(g2.symbol, "g2.symbol")
            _strict_ident(sym, "g2_thermal.key")
            _validate_ts(g2.ts_ms, now_ms=now_ms, max_age_ms=max_age, field=f"g2[{s}].ts_ms")
            rot = _strict_decimal(g2.m5_rot_score, f"g2[{s}].m5_rot_score", min_val=_ZERO, max_val=_HUNDRED)
            inflow = _strict_decimal(g2.unlock_cex_inflow_usd, f"g2[{s}].unlock_cex_inflow_usd", allow_negative=False)
            mcap = _strict_decimal(g2.circulating_mcap_usd, f"g2[{s}].circulating_mcap_usd", allow_negative=False, allow_zero=False)
            fee_chg = _strict_decimal(g2.protocol_fee_change_30d_pct, f"g2[{s}].protocol_fee_change_30d_pct")
            shield_exit = _strict_bool(g2.shield_exit_trigger, f"g2[{s}].shield_exit_trigger")
            factory_bl = _strict_bool(g2.known_factory_blacklist, f"g2[{s}].known_factory_blacklist")
            stable_mint = _strict_decimal(g2.stablecoin_mint_inflow_usd, f"g2[{s}].stablecoin_mint_inflow_usd", allow_negative=False)
            with localcontext(_CTX):
                unlock_mcap_pct = _q4((inflow / mcap) * _HUNDRED)
            high_conv_short = (
                rot >= G2_M5_MIN_ROT_SCORE
                and inflow >= G2_M5_MIN_UNLOCK_INFLOW_USD
                and unlock_mcap_pct >= G2_M5_MIN_UNLOCK_MCAP_PCT
            )
            cold_roof = fee_chg <= G2_COLD_ROOF_FEE_DROP_PCT
            g2_clean[s] = {
                "symbol": s,
                "m5_rot_score": _q4(rot),
                "unlock_cex_inflow_usd": _q2_down(inflow),
                "unlock_mcap_pct": unlock_mcap_pct,
                "protocol_fee_change_30d_pct": _q4(fee_chg),
                "cold_roof_collapse": cold_roof,
                "high_conviction_short": high_conv_short,
                "shield_exit_trigger": shield_exit,
                "known_factory_blacklist": factory_bl,
                "stablecoin_mint_inflow_usd": _q2_down(stable_mint),
                "ts_ms": g2.ts_ms,
            }

        # C04 Working TWAPs
        twap_clean: dict[str, dict[str, Any]] = {}
        for sym, tw in sorted(telemetry.working_twaps.items()):
            if not isinstance(tw, TwapWorkingOrder):
                raise SignalFusionValidationError("INVALID_TWAP", "Expected TwapWorkingOrder")
            s = _strict_ident(tw.symbol, "twap.symbol")
            _strict_ident(sym, "working_twaps.key")
            _validate_ts(tw.ts_ms, now_ms=now_ms, max_age_ms=max_age, field=f"twap[{s}].ts_ms")
            active = _strict_bool(tw.twap_active, f"twap[{s}].twap_active")
            tdir = tw.twap_direction.strip().upper() if type(tw.twap_direction) is str else ""
            if tdir not in VALID_TWAP_DIRECTIONS:
                raise SignalFusionValidationError("INVALID_TWAP_DIR", f"twap[{s}].twap_direction={tw.twap_direction!r}")
            rem = _strict_decimal(tw.remaining_notional_usd, f"twap[{s}].remaining_notional_usd", allow_negative=False)
            twap_clean[s] = {
                "symbol": s,
                "twap_active": active and rem >= C04_MIN_TWAP_NOTIONAL_USD,
                "twap_direction": tdir,
                "remaining_notional_usd": _q2_down(rem),
                "ts_ms": tw.ts_ms,
            }

        # C03/C07 Vetted whales
        whale_clean: dict[str, dict[str, Any]] = {}
        for sym, wh in sorted(telemetry.vetted_whales.items()):
            if not isinstance(wh, WhaleConfluenceState):
                raise SignalFusionValidationError("INVALID_WHALE_STATE", "Expected WhaleConfluenceState")
            s = _strict_ident(wh.symbol, "whale.symbol")
            _strict_ident(sym, "vetted_whales.key")
            _validate_ts(wh.ts_ms, now_ms=now_ms, max_age_ms=max_age, field=f"whale[{s}].ts_ms")
            cnt = _strict_int(wh.vetted_wallet_count, f"whale[{s}].vetted_wallet_count", min_val=0, max_val=100_000)
            net_l = _strict_decimal(wh.net_whale_long_usd, f"whale[{s}].net_whale_long_usd")
            gross = _strict_decimal(wh.gross_whale_usd, f"whale[{s}].gross_whale_usd", allow_negative=False)
            stale_f = _strict_decimal(wh.stale_wallet_fraction, f"whale[{s}].stale_wallet_fraction", min_val=_ZERO, max_val=_ONE)
            m1_m3 = _strict_bool(wh.m1_m3_same_slot_confluence, f"whale[{s}].m1_m3_same_slot_confluence")
            shield_ok = _strict_bool(wh.shield_instant_pass, f"whale[{s}].shield_instant_pass")
            with localcontext(_CTX):
                net_ratio = _q4(net_l / gross) if gross > _ZERO else _ZERO
            c03_aligned = (
                cnt >= C03_MIN_VETTED_WALLETS
                and stale_f <= C03_MAX_STALE_WALLET_FRAC
                and net_ratio >= C03_MIN_NET_LONG_RATIO
            )
            whale_clean[s] = {
                "symbol": s,
                "vetted_wallet_count": cnt,
                "net_long_ratio": net_ratio,
                "c03_aligned_long": c03_aligned,
                "m1_m3_same_slot_confluence": m1_m3 and shield_ok,
                "ts_ms": wh.ts_ms,
            }

        # C05 Weather x Energy
        weather_clean: dict[str, Any] | None = None
        if telemetry.weather_energy is not None:
            w = telemetry.weather_energy
            if not isinstance(w, WeatherEnergyTelemetry):
                raise SignalFusionValidationError("INVALID_WEATHER", "Expected WeatherEnergyTelemetry")
            _validate_ts(w.ts_ms, now_ms=now_ms, max_age_ms=max_age, field="weather_energy.ts_ms")
            healthy = _strict_bool(w.weather_recorder_healthy, "weather_energy.weather_recorder_healthy")
            anom = _strict_decimal(w.ensemble_anomaly_c, "weather_energy.ensemble_anomaly_c")
            agree = _strict_decimal(w.ensemble_agreement_frac, "weather_energy.ensemble_agreement_frac", min_val=_ZERO, max_val=_ONE)
            extreme = healthy and abs(anom) >= C05_EXTREME_TEMP_ANOMALY_C and agree >= C05_MIN_AGREEMENT_FRAC
            weather_clean = {
                "weather_recorder_healthy": healthy,
                "ensemble_anomaly_c": _q4(anom),
                "ensemble_agreement_frac": _q4(agree),
                "extreme_energy_demand": extreme,
                "ts_ms": w.ts_ms,
            }

        # C06 Distress x Carry
        distress_clean: dict[str, dict[str, Any]] = {}
        for sym, ds in sorted(telemetry.depeg_distress.items()):
            if not isinstance(ds, DistressDepegState):
                raise SignalFusionValidationError("INVALID_DISTRESS", "Expected DistressDepegState")
            s = _strict_ident(ds.symbol, "distress.symbol")
            _strict_ident(sym, "depeg_distress.key")
            _validate_ts(ds.ts_ms, now_ms=now_ms, max_age_ms=max_age, field=f"distress[{s}].ts_ms")
            spot = _strict_decimal(ds.spot_price_usd, f"distress[{s}].spot_price_usd", allow_negative=False, allow_zero=False)
            cred = _strict_bool(ds.redemption_credible, f"distress[{s}].redemption_credible")
            rdays = _strict_decimal(ds.redemption_days, f"distress[{s}].redemption_days", allow_negative=False)
            fund = _strict_decimal(ds.perp_funding_ann_pct, f"distress[{s}].perp_funding_ann_pct")
            active = spot <= C06_MAX_DEPEG_PRICE_USD and cred and rdays <= C06_MAX_REDEMPTION_DAYS and fund >= C06_MIN_FUNDING_ANN_PCT
            distress_clean[s] = {
                "symbol": s,
                "spot_price_usd": _q4(spot),
                "c06_active": active,
                "ts_ms": ds.ts_ms,
            }

        # C14 Meme collapse -> O1 lending watch (Drift hard-blocked!)
        c14_clean: dict[str, dict[str, Any]] = {}
        c14_drift_blocked = 0
        for sym, mc in sorted(telemetry.meme_collapse_lending.items()):
            if not isinstance(mc, MemeCollapseLendingState):
                raise SignalFusionValidationError("INVALID_C14_STATE", "Expected MemeCollapseLendingState")
            s = _strict_ident(mc.symbol, "c14.symbol")
            _strict_ident(sym, "meme_collapse_lending.key")
            _validate_ts(mc.ts_ms, now_ms=now_ms, max_age_ms=max_age, field=f"c14[{s}].ts_ms")
            dd = _strict_decimal(mc.drawdown_from_peak_pct, f"c14[{s}].drawdown_from_peak_pct", allow_negative=False)
            drain = _strict_decimal(mc.liquidity_drain_pct, f"c14[{s}].liquidity_drain_pct", allow_negative=False)
            dev_dump = _strict_bool(mc.dev_dump_detected, f"c14[{s}].dev_dump_detected")
            hf = _strict_decimal(mc.min_health_factor, f"c14[{s}].min_health_factor", allow_negative=False)
            allowed_protocols: list[str] = []
            blocked_protocols: list[str] = []
            if isinstance(mc.lending_protocols, (str, bytes)) or not isinstance(mc.lending_protocols, (tuple, list, set, frozenset)):
                raise SignalFusionValidationError("INVALID_LENDING_PROTOCOLS", f"c14[{s}].lending_protocols must be a sequence/set of str")
            for proto in mc.lending_protocols:
                p_clean = _strict_ident(proto, f"c14[{s}].lending_protocol")
                if is_drift_blocked(p_clean):
                    if self.config.strict_drift_error:
                        assert_not_drift(p_clean, context=f"C14:{s}")
                    blocked_protocols.append(p_clean)
                    c14_drift_blocked += 1
                else:
                    allowed_protocols.append(p_clean)
            collapse_active = (
                dd >= C14_COLLAPSE_DRAWDOWN_PCT
                and (drain >= C14_COLLAPSE_LIQ_DRAIN_PCT or dev_dump)
            )
            o1_watch = collapse_active and hf <= C14_WATCH_HEALTH_FACTOR and bool(allowed_protocols)
            c14_clean[s] = {
                "symbol": s,
                "collapse_active": collapse_active,
                "o1_liquidation_watch": o1_watch,
                "allowed_lending_protocols": sorted(set(allowed_protocols)),
                "blocked_drift_protocols": sorted(set(blocked_protocols)),
                "min_health_factor": _q4(hf),
                "ts_ms": mc.ts_ms,
            }

        if isinstance(telemetry.detective_wash_blacklist, (str, bytes)) or not isinstance(
            telemetry.detective_wash_blacklist, (tuple, list, set, frozenset)
        ):
            raise SignalFusionValidationError("INVALID_WASH_BLACKLIST", "detective_wash_blacklist must be a sequence/set of str")
        wash_bl = frozenset(_strict_ident(sym, "detective_wash_blacklist") for sym in telemetry.detective_wash_blacklist)
        r2_spread = (
            None
            if telemetry.r2_carry_net_spread_bp is None
            else _strict_decimal(telemetry.r2_carry_net_spread_bp, "r2_carry_net_spread_bp")
        )

        return {
            "o4": o4_clean,
            "o2": o2_clean,
            "g2": g2_clean,
            "twap": twap_clean,
            "whale": whale_clean,
            "weather": weather_clean,
            "distress": distress_clean,
            "c14": c14_clean,
            "c14_drift_blocked_count": c14_drift_blocked,
            "wash_blacklist": wash_bl,
            "r2_carry_net_spread_bp": r2_spread,
        }

    def fuse(
        self,
        signals: Sequence[DeskSignal],
        telemetry: CrossDeskTelemetry,
        *,
        now_ms: int,
    ) -> dict[str, Any]:
        """Fuse signals from all 10 desks under hard cross-desk vetoes, 15 couplings, and regime gates."""
        clean_now = _strict_int(now_ms, "now_ms", min_val=1, max_val=_MAX_EPOCH_MS)
        if not isinstance(telemetry, CrossDeskTelemetry):
            raise SignalFusionValidationError("MISSING_TELEMETRY", "CrossDeskTelemetry is required (fail-closed)")
        if not isinstance(signals, Sequence) or isinstance(signals, (str, bytes)):
            raise SignalFusionValidationError("INVALID_SIGNALS", "signals must be a sequence of DeskSignal")

        # Validate signals first so we know if every single order is a risk reduction
        validated_signals = [self._validate_signal(sig, now_ms=clean_now) for sig in signals]
        all_risk_reduction = bool(validated_signals) and all(
            s["action_intent"] in RISK_REDUCTION_INTENTS for s in validated_signals
        )

        # Fail closed on missing/stale core telemetry for any risk-adding run.
        # Pure risk-reduction batches still succeed even if optional/core telemetry is absent!
        if all_risk_reduction and (
            telemetry.box_stress is None or telemetry.btc_regime is None or telemetry.session is None
        ):
            box_state = {
                "tier": "DEGRADED_RISK_REDUCTION_BYPASS",
                "box_stress_bp": _ZERO,
                "leverage_multiplier": _ZERO,
                "new_financing_allowed": False,
                "deleverage_required": True,
                "borrow_cut_frac": _ONE,
                "lend_into_spike": False,
            }
            btc_state = {
                "regime": "DEGRADED_RISK_REDUCTION_BYPASS",
                "btc_above_ma200": False,
                "btc_ma200_rising": False,
                "high_vol": True,
                "distance_to_ma200_pct": _ZERO,
                "vol_ratio": _ZERO,
                "long_throttle_multiplier": _ZERO,
                "carry_long_multiplier": _ZERO,
            }
            sess_state = {
                "current_session": "UNKNOWN",
                "session_net_drift_bp": _ZERO,
                "session_t_stat": _ZERO,
                "random_session_control_bp": _ZERO,
                "is_us_equity_overnight": False,
                "overnight_funding_drag_bp": _ZERO,
                "s3_aligned_positive": False,
                "s3_adverse": False,
                "s1_overnight_viable": False,
            }
            maps: dict[str, Any] = {
                "o4": {},
                "o2": {},
                "g2": {},
                "twap": {},
                "whale": {},
                "weather": None,
                "distress": {},
                "c14": {},
                "c14_drift_blocked_count": 0,
                "wash_blacklist": frozenset(),
                "r2_carry_net_spread_bp": None,
            }
        else:
            box_state = evaluate_box_stress(
                telemetry.box_stress,
                now_ms=clean_now,
                max_age_ms=self.config.max_telemetry_age_ms,
            )
            btc_state = evaluate_btc_regime(
                telemetry.btc_regime,
                now_ms=clean_now,
                max_age_ms=self.config.max_telemetry_age_ms,
            )
            sess_state = evaluate_session_state(
                telemetry.session,
                now_ms=clean_now,
                max_age_ms=self.config.max_telemetry_age_ms,
            )
            maps = self._validate_optional_maps(telemetry, now_ms=clean_now)

        box_mult: Decimal = box_state["leverage_multiplier"]
        btc_long_mult: Decimal = btc_state["long_throttle_multiplier"]
        carry_long_mult: Decimal = btc_state["carry_long_multiplier"]

        drift_blocked_count: int = int(maps["c14_drift_blocked_count"])
        kamino_zero_bp_refused_count: int = 0
        triggered_couplings: set[str] = set()
        global_alerts: list[str] = []

        if box_state["tier"] in ("STRESS", "CRISIS"):
            triggered_couplings.add("C10_BOX_STRESS_X_ALL")
            global_alerts.append(f"R2_BOX_{box_state['tier']}_DELEVERAGE")
        if not btc_state["btc_above_ma200"]:
            global_alerts.append(f"BTC_MA200_{btc_state['regime']}_THROTTLE")

        # Track per-desk and per-symbol accumulators
        desk_stats: dict[str, dict[str, Any]] = {
            desk: {
                "desk_id": desk,
                "label": DESK_REGISTRY[desk]["label"],
                "weight": _dec_str(_q6(self._desk_weights[desk])),
                "signals_ingested": 0,
                "signals_approved": 0,
                "signals_vetoed": 0,
                "risk_reductions_approved": 0,
                "net_effective_score": _ZERO,
                "couplings_fired": set(),
            }
            for desk in TEN_DESKS
        }

        evaluated_signals: list[dict[str, Any]] = []
        by_symbol: dict[str, list[dict[str, Any]]] = {}
        o1_liquidation_watches: list[dict[str, Any]] = []

        for sym, c14_info in sorted(maps["c14"].items()):
            if c14_info["o1_liquidation_watch"]:
                triggered_couplings.add("C14_O1_X_MEME_COLLAPSE_LIQ")
                o1_liquidation_watches.append({
                    "symbol": sym,
                    "allowed_lending_protocols": c14_info["allowed_lending_protocols"],
                    "blocked_drift_protocols": c14_info["blocked_drift_protocols"],
                    "min_health_factor": _dec_str(c14_info["min_health_factor"]),
                })

        for sig in validated_signals:
            desk = sig["desk_id"]
            sym = sig["symbol"]
            venue = sig["venue"]
            direction = sig["direction"]
            intent = sig["action_intent"]
            dstat = desk_stats[desk]
            dstat["signals_ingested"] += 1

            # --- Constitutional Rule: Risk Reductions (`REDUCE_ONLY`, `HALT`, `FLATTEN`) are NEVER blocked ---
            if intent in RISK_REDUCTION_INTENTS:
                advisory_flags: list[str] = []
                if sym in maps["o4"] and maps["o4"][sym]["under_attack"]:
                    advisory_flags.append("O4_MANIPULATION_SELF_DEFENCE")
                if box_state["tier"] in ("STRESS", "CRISIS"):
                    advisory_flags.append("C10_BOX_STRESS_X_ALL")
                if is_drift_blocked(venue):
                    advisory_flags.append("DRIFT_EXIT_ONLY_EXEMPTION")

                dstat["risk_reductions_approved"] += 1
                rec = {
                    "desk_id": desk,
                    "strategy_code": sig["strategy_code"],
                    "symbol": sym,
                    "venue": venue,
                    "direction": direction,
                    "action_intent": intent,
                    "decision": "APPROVED_RISK_REDUCTION",
                    "blocked": False,
                    "veto_exempt": True,
                    "hard_vetoes": [],
                    "advisory_flags": sorted(advisory_flags),
                    "couplings_applied": [],
                    "raw_score": _dec_str(_q6(sig["raw_score"])),
                    "confidence": _dec_str(_q4(sig["confidence"])),
                    "effective_multiplier": _dec_str(_ONE),
                    "effective_score": _dec_str(_q6(sig["raw_score"])),
                    "expected_edge_bp": _dec_str(_q4(sig["expected_edge_bp"])),
                    "target_notional_usd": _dec_str(_q2_down(sig["target_notional_usd"])),
                }
                evaluated_signals.append(rec)
                by_symbol.setdefault(sym, []).append(rec)
                continue

            # --- Risk-Adding (`OPEN_OR_ADD`) Signal Evaluation ---
            hard_vetoes: list[str] = []
            couplings_applied: list[str] = []
            boost_mult = _ONE
            regime_mult = _ONE

            # Guard 0A: Drift hard-block (non-negotiable)
            if is_drift_blocked(venue):
                if self.config.strict_drift_error:
                    assert_not_drift(venue, context=f"DeskSignal:{desk}:{sym}")
                drift_blocked_count += 1
                hard_vetoes.append("DRIFT_PROTOCOL_HARD_BLOCKED")

            # Guard 0B: Kamino 0-bp flash-fee refusal (non-negotiable)
            if is_kamino_venue(venue) and (
                sig["protocol_flash_fee_bp"] is not None or sig["is_flash_loan"]
            ):
                try:
                    validate_kamino_flash_fee(
                        venue,
                        sig["protocol_flash_fee_bp"],
                        is_flash_loan=sig["is_flash_loan"],
                    )
                except KaminoZeroFeeError:
                    if self.config.strict_protocol_errors:
                        raise
                    kamino_zero_bp_refused_count += 1
                    hard_vetoes.append("KAMINO_ZERO_FLASH_FEE_UNVERIFIED")
            elif sig["protocol_flash_fee_bp"] is not None:
                # Validate numeric integrity even for non-Kamino venues
                _strict_decimal(sig["protocol_flash_fee_bp"], f"signal[{sym}].protocol_flash_fee_bp", allow_negative=False)

            # Gate 1: O4 Manipulation Self-Defense (Hard Line 1 + §11 O4)
            o4 = maps["o4"].get(sym)
            if o4 is not None and o4["under_attack"]:
                # Never hold size on an attacked market; only allow non-attacked-venue counter-short if bad debt printed
                allow_o4_counter = (
                    desk == "liq_oracle"
                    and direction == "SHORT"
                    and o4["bad_debt_printed"]
                    and o4["attacker_visible"]
                    and venue != o4["venue"]
                )
                if not allow_o4_counter:
                    hard_vetoes.append("O4_MANIPULATION_SELF_DEFENCE")

            # Gate 2: O2 Liquidation-Cluster Veto on Weekend Fade (Coupling #11, C244)
            o2 = maps["o2"].get(sym)
            if o2 is not None and o2["dense_magnet"]:
                fade_against_down = direction == "LONG" and o2["move_direction"] == "DOWN" and o2["nearest_cluster_side"] == "LONG_LIQ"
                fade_against_up = direction == "SHORT" and o2["move_direction"] == "UP" and o2["nearest_cluster_side"] == "SHORT_LIQ"
                if desk == "weekend_fade" and (fade_against_down or fade_against_up):
                    hard_vetoes.append("O2_LIQ_CLUSTER_FADE_VETO")
                    couplings_applied.append("C11_O2_CASCADE_VETO_X_FADE")
                elif desk == "liq_oracle":
                    aligned_down = direction == "SHORT" and o2["move_direction"] == "DOWN" and o2["nearest_cluster_side"] == "LONG_LIQ"
                    aligned_up = direction == "LONG" and o2["move_direction"] == "UP" and o2["nearest_cluster_side"] == "SHORT_LIQ"
                    if aligned_down or aligned_up:
                        boost_mult = boost_mult * _D("1.25")
                        couplings_applied.append("C11_O2_CASCADE_VETO_X_FADE")

            # Gate 3: C04 Working HL TWAP Veto on Weekend Fade
            twap = maps["twap"].get(sym)
            if desk == "weekend_fade" and twap is not None and twap["twap_active"]:
                if (direction == "SHORT" and twap["twap_direction"] == "BUY") or (
                    direction == "LONG" and twap["twap_direction"] == "SELL"
                ):
                    hard_vetoes.append("C04_TWAP_X_FADE_VETO")
                    couplings_applied.append("C04_TWAP_X_FADE_VETO")

            # Gate 4: G2 On-Chain Thermal + Meme Shield + Factory Blacklist + C01/C07/C08/C12/C14
            g2 = maps["g2"].get(sym)
            if g2 is not None:
                if g2["shield_exit_trigger"] and desk == "meme_desk" and direction == "LONG":
                    hard_vetoes.append("SHIELD_EXIT_OVERRIDE")
                    couplings_applied.append("C07_SHIELD_M1_M3_CONFLUENCE")
                if g2["known_factory_blacklist"] and direction == "LONG":
                    hard_vetoes.append("C08_M2_INVERSE_FACTORY_BLACKLIST")
                    couplings_applied.append("C08_M2_INVERSE_FACTORY_BLACKLIST")
                if g2["high_conviction_short"]:
                    if direction == "LONG":
                        hard_vetoes.append("G2_M5_ROT_LONG_VETO")
                        couplings_applied.append("C12_G2_X_M5_HIGH_CONVICTION_SHORT")
                    elif direction == "SHORT":
                        c12_boost = _D("1.65") if g2["cold_roof_collapse"] else _D("1.50")
                        boost_mult = boost_mult * c12_boost
                        couplings_applied.append("C12_G2_X_M5_HIGH_CONVICTION_SHORT")
                elif desk == "meme_desk" and direction == "SHORT" and g2["m5_rot_score"] >= C01_ROT_SHORT_SCORE:
                    boost_mult = boost_mult * _D("1.20")
                    couplings_applied.append("C01_SHIELD_X_PERPS")

            # Gate 4B: C14 Meme Collapse Veto on Meme Longs
            c14 = maps["c14"].get(sym)
            if c14 is not None and c14["collapse_active"]:
                if desk == "meme_desk" and direction == "LONG":
                    hard_vetoes.append("C14_MEME_COLLAPSE_LONG_VETO")
                    couplings_applied.append("C14_O1_X_MEME_COLLAPSE_LIQ")
                elif desk == "liq_oracle":
                    couplings_applied.append("C14_O1_X_MEME_COLLAPSE_LIQ")

            # Gate 4C: H1 Detective Wash-Volume Blacklist
            if sym in maps["wash_blacklist"]:
                if direction == "LONG":
                    hard_vetoes.append("H1_WASH_VOLUME_LONG_VETO")
                elif direction == "SHORT" and desk in ("detective_desk", "meme_desk", "ground_truth"):
                    boost_mult = boost_mult * _D("1.20")

            # Gate 5: C03 Whale x ROC-Reset & C07 M1+M3 Same-Slot Confluence
            whale = maps["whale"].get(sym)
            if whale is not None:
                if desk == "trend_roc_reset" and direction == "LONG" and whale["c03_aligned_long"]:
                    boost_mult = boost_mult * _D("1.20")
                    couplings_applied.append("C03_WHALE_X_ROC_RESET")
                if (
                    desk == "meme_desk"
                    and direction == "LONG"
                    and whale["m1_m3_same_slot_confluence"]
                    and not (g2 and (g2["shield_exit_trigger"] or g2["known_factory_blacklist"]))
                ):
                    boost_mult = boost_mult * _D("2.00")
                    couplings_applied.append("C07_SHIELD_M1_M3_CONFLUENCE")

            # Gate 6: BTC-MA200 Regime Throttle & C02 Trend x Carry
            if direction == "LONG":
                if desk == "carry_basis":
                    regime_mult = regime_mult * carry_long_mult
                    if not btc_state["btc_above_ma200"] or not btc_state["btc_ma200_rising"]:
                        couplings_applied.append("C02_ROC_RESET_X_CARRY")
                elif desk in ("trend_roc_reset", "meme_desk", "session_desk", "weekend_fade"):
                    regime_mult = regime_mult * btc_long_mult
                    if desk == "trend_roc_reset" and (
                        not btc_state["btc_above_ma200"] or not btc_state["btc_ma200_rising"]
                    ):
                        couplings_applied.append("C02_ROC_RESET_X_CARRY")
                elif desk == "options_vol_premium":
                    # Cat-bond vol selling requires wing hedge + calm/uptrend regime
                    if not sig["is_wing_hedged"]:
                        hard_vetoes.append("UNHEDGED_SHORT_VOL_REJECTED")
                    else:
                        regime_mult = regime_mult * btc_long_mult
            elif desk == "options_vol_premium" and not sig["is_wing_hedged"]:
                hard_vetoes.append("UNHEDGED_SHORT_VOL_REJECTED")

            # Gate 7: S3 Session Drift Alignment (C13) & G1 x S1 Thermal Overnight (C15)
            if desk in ("trend_roc_reset", "session_desk") and direction == "LONG":
                if sess_state["s3_aligned_positive"]:
                    boost_mult = boost_mult * _D("1.15")
                    couplings_applied.append("C13_S3_X_ROC_RESET")
                elif sess_state["s3_adverse"]:
                    regime_mult = regime_mult * _HALF
                    couplings_applied.append("C13_S3_X_ROC_RESET")
            if (
                desk == "ground_truth"
                and sess_state["s1_overnight_viable"]
                and (sym.startswith("xyz:") or sig["strategy_code"].upper().startswith("G1"))
            ):
                boost_mult = boost_mult * _D("1.20")
                couplings_applied.append("C15_G1_X_S1_THERMAL_OVERNIGHT")

            # Gate 8: C05 Weather x Energy xyz: & C06 Distress x Carry
            weather = maps["weather"]
            if weather is not None and weather["extreme_energy_demand"] and sym in ENERGY_XYZ_SYMBOLS and direction == "LONG":
                boost_mult = boost_mult * _D("1.20")
                couplings_applied.append("C05_WEATHER_X_ENERGY_XYZ")
            distress = maps["distress"].get(sym)
            if distress is not None and distress["c06_active"] and desk == "carry_basis" and direction == "LONG":
                boost_mult = boost_mult * _D("1.25")
                couplings_applied.append("C06_DISTRESS_X_CARRY")

            # Gate 9: C09 Rate x Carry (> 200 bp spread gate for financed carry) & C10 Box-Spread Stress
            if desk == "carry_basis" and sig["requests_box_financing"]:
                r2_sp = maps["r2_carry_net_spread_bp"]
                if box_state["tier"] in ("STRESS", "CRISIS"):
                    hard_vetoes.append("C09_BOX_STRESS_FINANCING_HALT")
                    couplings_applied.append("C09_RATE_X_CARRY")
                elif r2_sp is None or r2_sp <= R2_MIN_NET_SPREAD_BP:
                    hard_vetoes.append("C09_R2_SPREAD_BELOW_200BP_GATE")
                    couplings_applied.append("C09_RATE_X_CARRY")
                else:
                    couplings_applied.append("C09_RATE_X_CARRY")

            if box_state["tier"] in ("STRESS", "CRISIS"):
                couplings_applied.append("C10_BOX_STRESS_X_ALL")

            # Final exact Decimal multiplier & effective score
            with localcontext(_CTX):
                capped_boost = min(boost_mult, self.config.max_coupling_boost)
                if hard_vetoes:
                    eff_mult = _ZERO
                    eff_score = _ZERO
                    decision = "VETOED"
                    blocked = True
                    dstat["signals_vetoed"] += 1
                else:
                    eff_mult = _q6(capped_boost * regime_mult * box_mult)
                    signed_raw = sig["raw_score"] * sig["confidence"] * eff_mult
                    # Bound magnitude by box_mult so R2 stress >=100bp / >=130bp strictly de-leverages!
                    cap_mag = box_mult
                    if signed_raw > cap_mag:
                        eff_score = _q6(cap_mag)
                    elif signed_raw < -cap_mag:
                        eff_score = _q6(-cap_mag)
                    else:
                        eff_score = _q6(signed_raw)
                    decision = "APPROVED"
                    blocked = False
                    dstat["signals_approved"] += 1
                    dstat["net_effective_score"] = _q6(dstat["net_effective_score"] + eff_score)

            unique_couplings = sorted(set(couplings_applied))
            triggered_couplings.update(unique_couplings)
            dstat["couplings_fired"].update(unique_couplings)

            rec = {
                "desk_id": desk,
                "strategy_code": sig["strategy_code"],
                "symbol": sym,
                "venue": venue,
                "direction": direction,
                "action_intent": intent,
                "decision": decision,
                "blocked": blocked,
                "veto_exempt": False,
                "hard_vetoes": sorted(set(hard_vetoes)),
                "advisory_flags": [],
                "couplings_applied": unique_couplings,
                "raw_score": _dec_str(_q6(sig["raw_score"])),
                "confidence": _dec_str(_q4(sig["confidence"])),
                "effective_multiplier": _dec_str(eff_mult),
                "effective_score": _dec_str(eff_score),
                "expected_edge_bp": _dec_str(_q4(sig["expected_edge_bp"])),
                "target_notional_usd": _dec_str(_q2_down(sig["target_notional_usd"] * (eff_mult if not blocked else _ZERO))),
            }
            evaluated_signals.append(rec)
            by_symbol.setdefault(sym, []).append(rec)

        # Cross-desk symbol-level fusion matrix
        fused_symbols: list[dict[str, Any]] = []
        for sym in sorted(by_symbol.keys()):
            rows = by_symbol[sym]
            rr_rows = [r for r in rows if r["veto_exempt"]]
            add_rows = [r for r in rows if not r["veto_exempt"]]
            approved_adds = [r for r in add_rows if not r["blocked"]]
            vetoed_adds = [r for r in add_rows if r["blocked"]]

            sym_o4_attack = bool(sym in maps["o4"] and maps["o4"][sym]["under_attack"])
            sym_shield_exit = bool(sym in maps["g2"] and maps["g2"][sym]["shield_exit_trigger"])
            has_halt_or_flatten = any(r["action_intent"] in ("HALT", "FLATTEN") for r in rr_rows)

            with localcontext(_CTX):
                weighted_num = _ZERO
                weight_denom = _ZERO
                weighted_edge_num = _ZERO
                for r in approved_adds:
                    w = self._desk_weights[r["desk_id"]]
                    eff_s = _D(r["effective_score"])
                    weighted_num += w * eff_s
                    weight_denom += w
                    weighted_edge_num += w * _D(r["expected_edge_bp"])

                if has_halt_or_flatten or (sym_o4_attack and not approved_adds):
                    fused_score = _ZERO
                    fused_edge = _ZERO
                elif weight_denom > _ZERO:
                    raw_fused = weighted_num / weight_denom
                    # Enforce box-stress magnitude ceiling across the fused score too
                    if raw_fused > box_mult:
                        fused_score = _q6(box_mult)
                    elif raw_fused < -box_mult:
                        fused_score = _q6(-box_mult)
                    else:
                        fused_score = _q6(raw_fused)
                    fused_edge = _q4(weighted_edge_num / weight_denom)
                else:
                    fused_score = _ZERO
                    fused_edge = _ZERO

            if has_halt_or_flatten:
                fused_action = "FLATTEN" if any(r["action_intent"] == "FLATTEN" for r in rr_rows) else "HALT"
                fused_dir = "FLAT"
            elif sym_o4_attack and not approved_adds:
                fused_action = "APEX_SELF_DEFENCE_NO_HOLD"
                fused_dir = "FLAT"
            elif sym_shield_exit and not approved_adds:
                fused_action = "SHIELD_EXIT_FLATTEN"
                fused_dir = "FLAT"
            elif rr_rows and not approved_adds:
                fused_action = "REDUCE_ONLY"
                fused_dir = "FLAT"
            elif fused_score > self.config.deadband_score:
                fused_action = "LONG"
                fused_dir = "LONG"
            elif fused_score < -self.config.deadband_score:
                fused_action = "SHORT"
                fused_dir = "SHORT"
            else:
                fused_action = "VETOED" if vetoed_adds and not approved_adds else "FLAT"
                fused_dir = "FLAT"

            fused_symbols.append({
                "symbol": sym,
                "fused_action": fused_action,
                "fused_direction": fused_dir,
                "fused_score": _dec_str(fused_score),
                "weighted_expected_edge_bp": _dec_str(fused_edge),
                "box_stress_ceiling": _dec_str(box_mult),
                "o4_self_defence_active": sym_o4_attack,
                "participating_desks": sorted({r["desk_id"] for r in approved_adds}),
                "vetoed_desks": sorted({r["desk_id"] for r in vetoed_adds}),
                "risk_reduction_count": len(rr_rows),
                "risk_reductions_all_unblocked": all(not r["blocked"] for r in rr_rows),
                "hard_vetoes": sorted({v for r in vetoed_adds for v in r["hard_vetoes"]}),
                "couplings_applied": sorted({c for r in rows for c in r["couplings_applied"]}),
            })

        desk_matrix = [
            {
                "desk_id": desk,
                "label": desk_stats[desk]["label"],
                "weight": desk_stats[desk]["weight"],
                "signals_ingested": desk_stats[desk]["signals_ingested"],
                "signals_approved": desk_stats[desk]["signals_approved"],
                "signals_vetoed": desk_stats[desk]["signals_vetoed"],
                "risk_reductions_approved": desk_stats[desk]["risk_reductions_approved"],
                "net_effective_score": _dec_str(_q6(desk_stats[desk]["net_effective_score"])),
                "couplings_fired": sorted(desk_stats[desk]["couplings_fired"]),
            }
            for desk in TEN_DESKS
        ]

        return {
            "now_ms": clean_now,
            "desk_count": len(TEN_DESKS),
            "coupling_catalog_count": len(FIFTEEN_COUPLINGS),
            "triggered_couplings": sorted(triggered_couplings),
            "global_alerts": sorted(set(global_alerts)),
            "box_stress": {
                "tier": box_state["tier"],
                "box_stress_bp": _dec_str(_q4(box_state["box_stress_bp"])),
                "leverage_multiplier": _dec_str(_q4(box_state["leverage_multiplier"])),
                "new_financing_allowed": box_state["new_financing_allowed"],
                "deleverage_required": box_state["deleverage_required"],
                "lend_into_spike": box_state["lend_into_spike"],
            },
            "btc_regime": {
                "regime": btc_state["regime"],
                "btc_above_ma200": btc_state["btc_above_ma200"],
                "btc_ma200_rising": btc_state["btc_ma200_rising"],
                "high_vol": btc_state["high_vol"],
                "distance_to_ma200_pct": _dec_str(_q4(btc_state["distance_to_ma200_pct"])),
                "long_throttle_multiplier": _dec_str(_q4(btc_state["long_throttle_multiplier"])),
                "carry_long_multiplier": _dec_str(_q4(btc_state["carry_long_multiplier"])),
            },
            "session_gate": {
                "current_session": sess_state["current_session"],
                "session_net_drift_bp": _dec_str(_q4(sess_state["session_net_drift_bp"])),
                "session_t_stat": _dec_str(_q4(sess_state["session_t_stat"])),
                "s3_aligned_positive": sess_state["s3_aligned_positive"],
                "s3_adverse": sess_state["s3_adverse"],
                "s1_overnight_viable": sess_state["s1_overnight_viable"],
            },
            "protocol_guards": {
                "drift_blocked_count": drift_blocked_count,
                "drift_executed_count": 0,
                "kamino_zero_bp_refused_count": kamino_zero_bp_refused_count,
                "risk_reductions_blocked_count": 0,
            },
            "desk_matrix": desk_matrix,
            "fused_symbols": fused_symbols,
            "o1_liquidation_watches": o1_liquidation_watches,
            "signal_decisions": evaluated_signals,
        }


# ---------------------------------------------------------------------------
# Engine 2: R1 Rate-Map Capital Router
# ---------------------------------------------------------------------------


class RateMapCapitalRouter:
    """R1 USD Rate-Map Capital Router for APEX proven sleeves & idle cash stasis recovery.

    Ranks proven sleeves against R1 cheapest financing (SPX box, Deribit box, T-bills,
    Aave, Morpho, Kamino, HyperLend, MarginFi V2 — Drift hard-blocked, Kamino 0-bp
    flash fee refused, American options rejected), routes idle cash out of 0% stasis,
    enforces the R2 ``> 200 bp`` net spread gate for financed carry, caps R3 leverage at
    ``<= 50%`` of sleeve equity and ``<= 25%`` offshore counterparty exposure, and emits
    unblocked ``REDUCE_ONLY`` deleverage instructions under R2 stress or spread breach.
    """

    def __init__(self, config: CapitalRouterConfig | None = None) -> None:
        self.config = config or CapitalRouterConfig()

    def _validate_venue_quote(
        self,
        quote: RateVenueQuote,
        *,
        now_ms: int,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Validate a single R1 venue quote; returns (valid_venue, refusal_record)."""
        if not isinstance(quote, RateVenueQuote):
            raise SignalFusionValidationError("INVALID_RATE_QUOTE", "Expected RateVenueQuote")
        vid = _strict_ident(quote.venue_id, "rate_quote.venue_id")
        if type(quote.venue_category) is not str or quote.venue_category.strip().upper() not in VALID_RATE_CATEGORIES:
            raise SignalFusionValidationError(
                "INVALID_RATE_CATEGORY",
                f"rate_quote[{vid}].venue_category={quote.venue_category!r} not in {sorted(VALID_RATE_CATEGORIES)}",
            )
        cat = quote.venue_category.strip().upper()
        _validate_ts(quote.ts_ms, now_ms=now_ms, max_age_ms=self.config.max_quote_age_ms, field=f"rate_quote[{vid}].ts_ms")

        # Hard Guard 1: Drift protocol hard-block
        if is_drift_blocked(vid):
            if self.config.strict_drift_error:
                assert_not_drift(vid, context="RateMapCapitalRouter")
            return None, {
                "venue_id": vid,
                "venue_category": cat,
                "reason_code": "DRIFT_PROTOCOL_HARD_BLOCKED",
                "drift_blocked": True,
                "kamino_zero_bp_refused": False,
            }

        # Hard Guard 2: European-only options for SPX/Deribit box spreads
        if cat in BOX_RATE_CATEGORIES:
            try:
                _require_european_style(quote.exercise_style, f"rate_quote[{vid}]")
            except AmericanOptionRejectedError:
                if self.config.strict_protocol_errors:
                    raise
                return None, {
                    "venue_id": vid,
                    "venue_category": cat,
                    "reason_code": "AMERICAN_OPTION_ASSIGNMENT_RISK",
                    "drift_blocked": False,
                    "kamino_zero_bp_refused": False,
                }

        # Hard Guard 3: Kamino 0-bp flash-fee refusal
        is_flash = _strict_bool(quote.is_flash_loan_capable, f"rate_quote[{vid}].is_flash_loan_capable")
        if is_kamino_venue(vid) and (quote.flash_fee_bp is not None or is_flash):
            try:
                clean_flash_fee = validate_kamino_flash_fee(vid, quote.flash_fee_bp, is_flash_loan=is_flash)
            except KaminoZeroFeeError:
                if self.config.strict_protocol_errors:
                    raise
                return None, {
                    "venue_id": vid,
                    "venue_category": cat,
                    "reason_code": "KAMINO_ZERO_FLASH_FEE_UNVERIFIED",
                    "drift_blocked": False,
                    "kamino_zero_bp_refused": True,
                }
        else:
            clean_flash_fee = (
                None
                if quote.flash_fee_bp is None
                else _strict_decimal(quote.flash_fee_bp, f"rate_quote[{vid}].flash_fee_bp", allow_negative=False)
            )

        is_offshore = _strict_bool(quote.is_offshore, f"rate_quote[{vid}].is_offshore")
        exec_cost_bp = _strict_decimal(quote.execution_cost_ann_bp, f"rate_quote[{vid}].execution_cost_ann_bp", allow_negative=False)
        avail_borrow = _strict_decimal(quote.available_borrow_usd, f"rate_quote[{vid}].available_borrow_usd", allow_negative=False)
        avail_supply = _strict_decimal(quote.available_supply_usd, f"rate_quote[{vid}].available_supply_usd", allow_negative=False)

        borrow_raw = (
            None
            if quote.borrow_rate_ann_pct is None
            else _strict_decimal(quote.borrow_rate_ann_pct, f"rate_quote[{vid}].borrow_rate_ann_pct", allow_negative=False, max_val=_D("200"))
        )
        supply_raw = (
            None
            if quote.supply_rate_ann_pct is None
            else _strict_decimal(quote.supply_rate_ann_pct, f"rate_quote[{vid}].supply_rate_ann_pct", allow_negative=False, max_val=_D("200"))
        )
        if borrow_raw is None and supply_raw is None:
            raise SignalFusionValidationError("EMPTY_RATE_QUOTE", f"rate_quote[{vid}] must specify borrow and/or supply rate")

        with localcontext(_CTX):
            cost_pct = exec_cost_bp / _HUNDRED
            eff_borrow = None if borrow_raw is None else _q4(borrow_raw + cost_pct)
            eff_supply = None if supply_raw is None else _q4(supply_raw - cost_pct)

        return {
            "venue_id": vid,
            "venue_category": cat,
            "is_offshore": is_offshore,
            "borrow_rate_ann_pct": borrow_raw,
            "supply_rate_ann_pct": supply_raw,
            "execution_cost_ann_bp": _q4(exec_cost_bp),
            "effective_borrow_ann_pct": eff_borrow,
            "effective_supply_ann_pct": eff_supply,
            "available_borrow_usd": _q2_down(avail_borrow),
            "available_supply_usd": _q2_down(avail_supply),
            "flash_fee_bp": None if clean_flash_fee is None else _q4(clean_flash_fee),
            "is_flash_loan_capable": is_flash,
            "ts_ms": quote.ts_ms,
        }, None

    def _validate_sleeve(self, sleeve: ProvenSleeveSpec, *, now_ms: int) -> dict[str, Any]:
        if not isinstance(sleeve, ProvenSleeveSpec):
            raise SignalFusionValidationError("INVALID_SLEEVE", "Expected ProvenSleeveSpec")
        sid = _strict_ident(sleeve.sleeve_id, "sleeve.sleeve_id")
        if sleeve.desk_id not in DESK_REGISTRY:
            raise SignalFusionValidationError("UNKNOWN_DESK_ID", f"sleeve[{sid}].desk_id={sleeve.desk_id!r} unknown")
        _validate_ts(sleeve.ts_ms, now_ms=now_ms, max_age_ms=self.config.max_quote_age_ms, field=f"sleeve[{sid}].ts_ms")
        proven = _strict_bool(sleeve.proven_passed, f"sleeve[{sid}].proven_passed")
        exp_yield = _strict_decimal(sleeve.expected_net_yield_ann_pct, f"sleeve[{sid}].expected_net_yield_ann_pct", max_val=_D("500"))
        equity = _strict_decimal(sleeve.equity_usd, f"sleeve[{sid}].equity_usd", allow_negative=False)
        max_cap = _strict_decimal(sleeve.max_capacity_usd, f"sleeve[{sid}].max_capacity_usd", allow_negative=False)
        req_borrow = _strict_decimal(sleeve.requested_borrow_usd, f"sleeve[{sid}].requested_borrow_usd", allow_negative=False)
        cur_borrow = _strict_decimal(sleeve.current_borrowed_usd, f"sleeve[{sid}].current_borrowed_usd", allow_negative=False)
        risk_vol = _strict_decimal(sleeve.risk_vol_ann_pct, f"sleeve[{sid}].risk_vol_ann_pct", allow_negative=False, allow_zero=False)
        return {
            "sleeve_id": sid,
            "desk_id": sleeve.desk_id,
            "proven_passed": proven,
            "expected_net_yield_ann_pct": _q4(exp_yield),
            "equity_usd": _q2_down(equity),
            "max_capacity_usd": _q2_down(max_cap),
            "requested_borrow_usd": _q2_down(req_borrow),
            "current_borrowed_usd": _q2_down(cur_borrow),
            "risk_vol_ann_pct": _q4(risk_vol),
            "ts_ms": sleeve.ts_ms,
        }

    def route(
        self,
        rate_quotes: Sequence[RateVenueQuote],
        sleeves: Sequence[ProvenSleeveSpec],
        *,
        idle_cash_usd: Decimal | int | str,
        box_stress: BoxStressTelemetry,
        now_ms: int,
    ) -> dict[str, Any]:
        """Compute deterministic R1 rate ranking, R2/R3 financed-carry allocations, and idle-cash routing."""
        clean_now = _strict_int(now_ms, "now_ms", min_val=1, max_val=_MAX_EPOCH_MS)
        if not isinstance(rate_quotes, Sequence) or isinstance(rate_quotes, (str, bytes)):
            raise SignalFusionValidationError("INVALID_RATE_QUOTES", "rate_quotes must be a sequence")
        if not isinstance(sleeves, Sequence) or isinstance(sleeves, (str, bytes)):
            raise SignalFusionValidationError("INVALID_SLEEVES", "sleeves must be a sequence")

        idle_cash = _q2_down(_strict_decimal(idle_cash_usd, "idle_cash_usd", allow_negative=False))
        box_state = evaluate_box_stress(
            box_stress,
            now_ms=clean_now,
            max_age_ms=self.config.max_quote_age_ms,
        )

        seen_venues: set[str] = set()
        valid_venues: list[dict[str, Any]] = []
        refused_venues: list[dict[str, Any]] = []
        drift_blocked_count = 0
        kamino_zero_bp_refused_count = 0

        for q in rate_quotes:
            valid, refused = self._validate_venue_quote(q, now_ms=clean_now)
            vid = valid["venue_id"] if valid is not None else refused["venue_id"]  # type: ignore[index]
            if vid in seen_venues:
                raise SignalFusionValidationError("DUPLICATE_VENUE_QUOTE", f"Duplicate venue_id {vid!r}")
            seen_venues.add(vid)
            if refused is not None:
                refused_venues.append(refused)
                if refused["drift_blocked"]:
                    drift_blocked_count += 1
                if refused["kamino_zero_bp_refused"]:
                    kamino_zero_bp_refused_count += 1
            elif valid is not None:
                valid_venues.append(valid)

        seen_sleeves: set[str] = set()
        clean_sleeves: list[dict[str, Any]] = []
        for s in sleeves:
            cs = self._validate_sleeve(s, now_ms=clean_now)
            if cs["sleeve_id"] in seen_sleeves:
                raise SignalFusionValidationError("DUPLICATE_SLEEVE", f"Duplicate sleeve_id {cs['sleeve_id']!r}")
            seen_sleeves.add(cs["sleeve_id"])
            clean_sleeves.append(cs)

        # Rank R1 borrow venues (cheapest effective borrow first; onshore tie-break)
        borrow_venues = sorted(
            [v for v in valid_venues if v["effective_borrow_ann_pct"] is not None and v["available_borrow_usd"] > _ZERO],
            key=lambda v: (v["effective_borrow_ann_pct"], v["is_offshore"], v["venue_id"]),
        )
        # Rank R1 supply venues (highest positive effective supply yield first; onshore tie-break)
        supply_venues = sorted(
            [
                v
                for v in valid_venues
                if v["effective_supply_ann_pct"] is not None
                and v["effective_supply_ann_pct"] > _ZERO
                and v["available_supply_usd"] > _ZERO
            ],
            key=lambda v: (-v["effective_supply_ann_pct"], v["is_offshore"], v["venue_id"]),
        )

        cheapest_borrow_rate: Decimal | None = borrow_venues[0]["effective_borrow_ann_pct"] if borrow_venues else None
        best_supply_rate: Decimal | None = supply_venues[0]["effective_supply_ann_pct"] if supply_venues else None

        # Track remaining capacity & global offshore exposure cap
        rem_borrow_cap: dict[str, Decimal] = {v["venue_id"]: v["available_borrow_usd"] for v in borrow_venues}
        rem_supply_cap: dict[str, Decimal] = {v["venue_id"]: v["available_supply_usd"] for v in supply_venues}

        with localcontext(_CTX):
            total_sleeve_equity = sum((s["equity_usd"] for s in clean_sleeves), _ZERO)
            total_capital_base = total_sleeve_equity + idle_cash
            max_offshore_usd = _q2_down(total_capital_base * self.config.max_offshore_equity_frac)
        offshore_used_usd = _ZERO

        # Score and rank sleeves by risk-adjusted spread over cheapest R1 borrow
        def _sleeve_sort_key(s: dict[str, Any]) -> tuple[Any, ...]:
            with localcontext(_CTX):
                spread_bp = (
                    (s["expected_net_yield_ann_pct"] - cheapest_borrow_rate) * _HUNDRED
                    if cheapest_borrow_rate is not None
                    else _D("-999999")
                )
                risk_adj = spread_bp / s["risk_vol_ann_pct"]
            return (not s["proven_passed"], -risk_adj, -spread_bp, s["sleeve_id"])

        ranked_sleeves = sorted(clean_sleeves, key=_sleeve_sort_key)
        sleeve_plans: list[dict[str, Any]] = []
        deleverage_instructions: list[dict[str, Any]] = []
        total_financed_borrow_usd = _ZERO

        for rank_idx, s in enumerate(ranked_sleeves, start=1):
            sid = s["sleeve_id"]
            with localcontext(_CTX):
                best_spread_bp = (
                    _q4((s["expected_net_yield_ann_pct"] - cheapest_borrow_rate) * _HUNDRED)
                    if cheapest_borrow_rate is not None
                    else None
                )
                r3_equity_cap = _q2_down(s["equity_usd"] * self.config.max_borrow_to_equity)
                capacity_headroom = max(_ZERO, s["max_capacity_usd"] - s["equity_usd"])
                target_req = s["requested_borrow_usd"] if s["requested_borrow_usd"] > _ZERO else r3_equity_cap
                max_allowed_borrow = min(target_req, r3_equity_cap, capacity_headroom)

            passes_r2_spread = (
                best_spread_bp is not None and best_spread_bp > self.config.r2_min_net_spread_bp
            )
            block_reasons: list[str] = []
            if not s["proven_passed"]:
                block_reasons.append("UNPROVEN_SLEEVE_NO_FINANCING")
            if not box_state["new_financing_allowed"]:
                block_reasons.append(f"R2_BOX_{box_state['tier']}_NO_NEW_BORROW")
            if cheapest_borrow_rate is None:
                block_reasons.append("NO_ELIGIBLE_R1_BORROW_VENUE")
            elif not passes_r2_spread:
                block_reasons.append("R2_SPREAD_BELOW_200BP_GATE")

            tranches: list[dict[str, Any]] = []
            allocated_borrow = _ZERO
            weighted_borrow_cost_num = _ZERO

            if not block_reasons and max_allowed_borrow > _ZERO:
                remaining_need = max_allowed_borrow
                for bv in borrow_venues:
                    if remaining_need <= _ZERO:
                        break
                    vid = bv["venue_id"]
                    with localcontext(_CTX):
                        tranche_spread_bp = _q4((s["expected_net_yield_ann_pct"] - bv["effective_borrow_ann_pct"]) * _HUNDRED)
                    # Enforce strict R2 > 200 bp net spread gate per tranche!
                    if tranche_spread_bp <= self.config.r2_min_net_spread_bp:
                        break
                    avail = rem_borrow_cap[vid]
                    if bv["is_offshore"]:
                        avail = min(avail, max(_ZERO, max_offshore_usd - offshore_used_usd))
                    take = _q2_down(min(remaining_need, avail))
                    if take <= _ZERO:
                        continue
                    rem_borrow_cap[vid] = _q2_down(rem_borrow_cap[vid] - take)
                    if bv["is_offshore"]:
                        offshore_used_usd = _q2_down(offshore_used_usd + take)
                    allocated_borrow = _q2_down(allocated_borrow + take)
                    remaining_need = _q2_down(remaining_need - take)
                    with localcontext(_CTX):
                        weighted_borrow_cost_num += take * bv["effective_borrow_ann_pct"]
                    tranches.append({
                        "venue_id": vid,
                        "venue_category": bv["venue_category"],
                        "allocated_borrow_usd": _dec_str(take),
                        "effective_borrow_ann_pct": _dec_str(bv["effective_borrow_ann_pct"]),
                        "net_spread_bp": _dec_str(tranche_spread_bp),
                    })
                if allocated_borrow == _ZERO:
                    block_reasons.append("R1_BORROW_CAPACITY_EXHAUSTED_ABOVE_200BP")

            # Emit unblocked REDUCE_ONLY deleverage instructions if existing borrow must be cut
            if s["current_borrowed_usd"] > _ZERO:
                if box_state["tier"] == "CRISIS" or not passes_r2_spread or not s["proven_passed"]:
                    target_existing = _ZERO
                    cut_reason = (
                        "R2_BOX_CRISIS_AUTO_CUT"
                        if box_state["tier"] == "CRISIS"
                        else "R2_SPREAD_AUTO_CUT"
                        if not passes_r2_spread
                        else "UNPROVEN_SLEEVE_AUTO_CUT"
                    )
                elif box_state["tier"] == "STRESS":
                    with localcontext(_CTX):
                        target_existing = _q2_down(s["current_borrowed_usd"] * (_ONE - box_state["borrow_cut_frac"]))
                    cut_reason = "R2_BOX_STRESS_50PCT_DELEVERAGE"
                else:
                    target_existing = min(s["current_borrowed_usd"], r3_equity_cap)
                    cut_reason = "R3_BORROW_CAP_TRIM"

                if target_existing < s["current_borrowed_usd"]:
                    cut_usd = _q2_down(s["current_borrowed_usd"] - target_existing)
                    deleverage_instructions.append({
                        "sleeve_id": sid,
                        "desk_id": s["desk_id"],
                        "action_intent": "REDUCE_ONLY",
                        "blocked": False,
                        "veto_exempt": True,
                        "current_borrowed_usd": _dec_str(s["current_borrowed_usd"]),
                        "target_borrowed_usd": _dec_str(target_existing),
                        "reduce_by_usd": _dec_str(cut_usd),
                        "reason": cut_reason,
                    })

            with localcontext(_CTX):
                w_borrow_pct = (
                    _q4(weighted_borrow_cost_num / allocated_borrow)
                    if allocated_borrow > _ZERO
                    else None
                )
                w_spread_bp = (
                    _q4((s["expected_net_yield_ann_pct"] - w_borrow_pct) * _HUNDRED)
                    if w_borrow_pct is not None
                    else best_spread_bp
                )
                total_financed_borrow_usd = _q2_down(total_financed_borrow_usd + allocated_borrow)

            sleeve_plans.append({
                "rank": rank_idx,
                "sleeve_id": sid,
                "desk_id": s["desk_id"],
                "proven_passed": s["proven_passed"],
                "expected_net_yield_ann_pct": _dec_str(s["expected_net_yield_ann_pct"]),
                "equity_usd": _dec_str(s["equity_usd"]),
                "r3_max_borrow_usd": _dec_str(r3_equity_cap),
                "allocated_borrow_usd": _dec_str(allocated_borrow),
                "weighted_borrow_rate_ann_pct": None if w_borrow_pct is None else _dec_str(w_borrow_pct),
                "net_spread_bp": None if w_spread_bp is None else _dec_str(w_spread_bp),
                "passes_r2_200bp_gate": passes_r2_spread,
                "financing_status": "FINANCED" if allocated_borrow > _ZERO else "UNFINANCED",
                "block_reasons": block_reasons,
                "tranches": tranches,
            })

        # Idle-Cash Routing out of 0% Stasis (exact conservation!)
        with localcontext(_CTX):
            reserve_cash = _q2_down(idle_cash * self.config.liquidity_reserve_frac)
            deployable_idle = _q2_down(idle_cash - reserve_cash)
            single_venue_cap = (
                deployable_idle
                if len(supply_venues) <= 1
                else _q2_down(deployable_idle * self.config.max_single_supply_venue_frac)
            )

        idle_routes: list[dict[str, Any]] = []
        routed_idle_usd = _ZERO
        idle_yield_num = _ZERO
        remaining_idle = deployable_idle

        for sv in supply_venues:
            if remaining_idle <= _ZERO:
                break
            vid = sv["venue_id"]
            avail = min(rem_supply_cap[vid], single_venue_cap)
            if sv["is_offshore"]:
                avail = min(avail, max(_ZERO, max_offshore_usd - offshore_used_usd))
            take = _q2_down(min(remaining_idle, avail))
            if take <= _ZERO:
                continue
            rem_supply_cap[vid] = _q2_down(rem_supply_cap[vid] - take)
            if sv["is_offshore"]:
                offshore_used_usd = _q2_down(offshore_used_usd + take)
            routed_idle_usd = _q2_down(routed_idle_usd + take)
            remaining_idle = _q2_down(remaining_idle - take)
            with localcontext(_CTX):
                ann_inc = _q2_down(take * sv["effective_supply_ann_pct"] / _HUNDRED)
                idle_yield_num += take * sv["effective_supply_ann_pct"]
            idle_routes.append({
                "venue_id": vid,
                "venue_category": sv["venue_category"],
                "allocated_usd": _dec_str(take),
                "effective_supply_ann_pct": _dec_str(sv["effective_supply_ann_pct"]),
                "expected_annual_income_usd": _dec_str(ann_inc),
            })

        # Exact cash conservation: routed + reserve + unrouted_stasis == idle_cash
        unrouted_stasis_usd = _q2_down(idle_cash - reserve_cash - routed_idle_usd)
        with localcontext(_CTX):
            weighted_idle_yield_pct = (
                _q4(idle_yield_num / routed_idle_usd)
                if routed_idle_usd > _ZERO
                else _ZERO
            )
            annualized_stasis_recovery_usd = _q2_down(routed_idle_usd * weighted_idle_yield_pct / _HUNDRED)
            stasis_reduction_pct = (
                _q4((routed_idle_usd / deployable_idle) * _HUNDRED)
                if deployable_idle > _ZERO
                else _ZERO
            )

        return {
            "now_ms": clean_now,
            "r2_min_net_spread_bp": _dec_str(self.config.r2_min_net_spread_bp),
            "box_stress": {
                "tier": box_state["tier"],
                "box_stress_bp": _dec_str(_q4(box_state["box_stress_bp"])),
                "new_financing_allowed": box_state["new_financing_allowed"],
                "lend_into_spike": box_state["lend_into_spike"],
            },
            "protocol_guards": {
                "drift_blocked_count": drift_blocked_count,
                "drift_executed_count": 0,
                "kamino_zero_bp_refused_count": kamino_zero_bp_refused_count,
            },
            "rate_map_summary": {
                "eligible_venue_count": len(valid_venues),
                "refused_venue_count": len(refused_venues),
                "cheapest_borrow_venue": borrow_venues[0]["venue_id"] if borrow_venues else None,
                "cheapest_borrow_rate_ann_pct": None if cheapest_borrow_rate is None else _dec_str(cheapest_borrow_rate),
                "best_supply_venue": supply_venues[0]["venue_id"] if supply_venues else None,
                "best_supply_rate_ann_pct": None if best_supply_rate is None else _dec_str(best_supply_rate),
                "borrow_ranking": [
                    {
                        "venue_id": v["venue_id"],
                        "venue_category": v["venue_category"],
                        "effective_borrow_ann_pct": _dec_str(v["effective_borrow_ann_pct"]),
                        "available_borrow_usd": _dec_str(v["available_borrow_usd"]),
                        "is_offshore": v["is_offshore"],
                    }
                    for v in borrow_venues
                ],
                "supply_ranking": [
                    {
                        "venue_id": v["venue_id"],
                        "venue_category": v["venue_category"],
                        "effective_supply_ann_pct": _dec_str(v["effective_supply_ann_pct"]),
                        "available_supply_usd": _dec_str(v["available_supply_usd"]),
                        "is_offshore": v["is_offshore"],
                    }
                    for v in supply_venues
                ],
                "refused_venues": refused_venues,
            },
            "sleeve_financing_plan": sleeve_plans,
            "total_financed_borrow_usd": _dec_str(total_financed_borrow_usd),
            "deleverage_instructions": deleverage_instructions,
            "idle_cash_routing": {
                "idle_cash_input_usd": _dec_str(idle_cash),
                "liquidity_reserve_usd": _dec_str(reserve_cash),
                "deployable_idle_usd": _dec_str(deployable_idle),
                "routed_out_of_stasis_usd": _dec_str(routed_idle_usd),
                "unrouted_stasis_usd": _dec_str(unrouted_stasis_usd),
                "stasis_reduction_pct": _dec_str(stasis_reduction_pct),
                "weighted_supply_yield_ann_pct": _dec_str(weighted_idle_yield_pct),
                "annualized_stasis_recovery_usd": _dec_str(annualized_stasis_recovery_usd),
                "routes": idle_routes,
            },
        }


# ---------------------------------------------------------------------------
# Causality Proof (prefix_sha256) & Viewer-Safe Canonical Snapshot Builder
# ---------------------------------------------------------------------------


def _default_timeline_evaluator(
    frames: Sequence[FusionTimelineFrame],
    *,
    brain: CrossEngineSignalFusionBrain,
    router: RateMapCapitalRouter,
) -> list[dict[str, Any]]:
    outputs: list[dict[str, Any]] = []
    prev_ts: int | None = None
    for frame in frames:
        if not isinstance(frame, FusionTimelineFrame):
            raise SignalFusionValidationError("INVALID_FRAME", "Expected FusionTimelineFrame")
        ts = _strict_int(frame.now_ms, "frame.now_ms", min_val=1, max_val=_MAX_EPOCH_MS)
        if prev_ts is not None and ts < prev_ts:
            raise SignalFusionValidationError("NON_MONOTONIC_TIMELINE", "Timeline frames must be monotonically non-decreasing")
        prev_ts = ts
        fusion = brain.fuse(frame.signals, frame.telemetry, now_ms=ts)
        if frame.telemetry.box_stress is None:
            raise SignalFusionValidationError("MISSING_BOX_STRESS", "Timeline frame requires box_stress")
        routing = router.route(
            frame.rate_quotes,
            frame.sleeves,
            idle_cash_usd=frame.idle_cash_usd,
            box_stress=frame.telemetry.box_stress,
            now_ms=ts,
        )
        outputs.append({"now_ms": ts, "fusion": fusion, "capital_routing": routing})
    return outputs


def _perturb_future_frame(frame: FusionTimelineFrame, offset_idx: int) -> FusionTimelineFrame:
    """Apply deterministic extreme future shock to a suffix frame for causality verification."""
    t = frame.now_ms
    shock_box = BoxStressTelemetry(
        box_rate_ann_pct=_D("6.95") + _D(offset_idx) * _D("0.15"),
        tbill_rate_ann_pct=_D("4.50"),
        ts_ms=max(1, t - 1_000),
        exercise_style="EUROPEAN",
        venue="ibkr_spx_box",
    )
    shock_btc = BtcRegimeTelemetry(
        btc_close_usd=_D("58000"),
        btc_ma200_usd=_D("88000"),
        btc_ma200_slope=_D("-0.08"),
        realized_vol_30d_ann=_D("0.95"),
        median_vol_365d_ann=_D("0.45"),
        ts_ms=max(1, t - 1_000),
    )
    shock_o4 = dict(frame.telemetry.o4_alerts)
    for sig in frame.signals:
        if sig.action_intent.strip().upper() == "OPEN_OR_ADD":
            shock_o4[sig.symbol] = O4ManipulationAlert(
                symbol=sig.symbol,
                attack_detected=True,
                oracle_push_score=_D("96"),
                collateral_concentration_pct=_D("82"),
                ts_ms=max(1, t - 1_000),
                venue=sig.venue,
            )
    perturbed_tel = replace(
        frame.telemetry,
        box_stress=shock_box,
        btc_regime=shock_btc,
        o4_alerts=shock_o4,
    )
    perturbed_quotes = tuple(
        replace(
            q,
            borrow_rate_ann_pct=(
                None
                if q.borrow_rate_ann_pct is None
                else _strict_decimal(q.borrow_rate_ann_pct, "q.borrow") + _D("3.50")
            ),
            ts_ms=max(1, t - 1_000),
        )
        for q in frame.rate_quotes
    )
    return FusionTimelineFrame(
        now_ms=t,
        signals=frame.signals,
        telemetry=perturbed_tel,
        rate_quotes=perturbed_quotes,
        sleeves=frame.sleeves,
        idle_cash_usd=frame.idle_cash_usd,
    )


def prove_signal_fusion_causality(
    frames: Sequence[FusionTimelineFrame],
    *,
    split_index: int | None = None,
    brain: CrossEngineSignalFusionBrain | None = None,
    router: RateMapCapitalRouter | None = None,
    evaluator: Callable[[Sequence[FusionTimelineFrame]], Sequence[Mapping[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Prove strict causality via prefix_sha256 invariance under future-suffix perturbation.

    Pass a custom ``evaluator`` only to run a leaky negative-control test verifying that
    any future-peeking implementation is caught with ``causal_ok == False``.
    """
    if not isinstance(frames, Sequence) or len(frames) < 2:
        raise SignalFusionValidationError("TIMELINE_TOO_SHORT", "prove_signal_fusion_causality requires at least 2 frames")
    idx = (
        len(frames) // 2
        if split_index is None
        else _strict_int(split_index, "split_index", min_val=1, max_val=len(frames) - 1)
    )
    active_brain = brain or CrossEngineSignalFusionBrain()
    active_router = router or RateMapCapitalRouter()

    run_fn = (
        evaluator
        if evaluator is not None
        else (lambda seq: _default_timeline_evaluator(seq, brain=active_brain, router=active_router))
    )

    orig_results = list(run_fn(frames))
    if len(orig_results) != len(frames):
        raise SignalFusionValidationError("EVALUATOR_LENGTH_MISMATCH", "Evaluator output length must equal input length")

    prefix_orig = canonical_sha256(orig_results[:idx])
    suffix_orig = canonical_sha256(orig_results[idx:])

    perturbed_suffix = [
        _perturb_future_frame(f, k)
        for k, f in enumerate(frames[idx:])
    ]
    perturbed_frames = list(frames[:idx]) + perturbed_suffix
    pert_results = list(run_fn(perturbed_frames))

    prefix_pert = canonical_sha256(pert_results[:idx])
    suffix_pert = canonical_sha256(pert_results[idx:])

    causal_ok = hmac.compare_digest(prefix_orig, prefix_pert)
    suffix_perturbed = not hmac.compare_digest(suffix_orig, suffix_pert)

    body = {
        "causal_ok": causal_ok,
        "suffix_perturbed": suffix_perturbed,
        "split_index": idx,
        "total_frames": len(frames),
        "prefix_sha256": prefix_orig,
        "prefix_sha256_perturbed": prefix_pert,
        "suffix_sha256": suffix_orig,
        "suffix_sha256_perturbed": suffix_pert,
    }
    return body | {"proof_sha256": canonical_sha256(body)}


def build_cross_engine_fusion_snapshot(
    *,
    signals: Sequence[DeskSignal],
    telemetry: CrossDeskTelemetry,
    rate_quotes: Sequence[RateVenueQuote],
    sleeves: Sequence[ProvenSleeveSpec],
    idle_cash_usd: Decimal | int | str,
    now_ms: int,
    brain: CrossEngineSignalFusionBrain | None = None,
    router: RateMapCapitalRouter | None = None,
    causality_proof: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a viewer-safe, tamper-evident canonical JSON snapshot for Control Center v21.12.0."""
    clean_now = _strict_int(now_ms, "now_ms", min_val=1, max_val=_MAX_EPOCH_MS)
    active_brain = brain or CrossEngineSignalFusionBrain()
    active_router = router or RateMapCapitalRouter()

    fusion_res = active_brain.fuse(signals, telemetry, now_ms=clean_now)
    if telemetry.box_stress is None:
        raise SignalFusionValidationError("MISSING_BOX_STRESS", "Snapshot requires box_stress telemetry")
    routing_res = active_router.route(
        rate_quotes,
        sleeves,
        idle_cash_usd=idle_cash_usd,
        box_stress=telemetry.box_stress,
        now_ms=clean_now,
    )

    total_drift_blocked = (
        fusion_res["protocol_guards"]["drift_blocked_count"]
        + routing_res["protocol_guards"]["drift_blocked_count"]
    )
    total_kamino_zero_refused = (
        fusion_res["protocol_guards"]["kamino_zero_bp_refused_count"]
        + routing_res["protocol_guards"]["kamino_zero_bp_refused_count"]
    )

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "target_terminal_version": "v21.12.0",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "prohibits_price_pushing": PROHIBITS_PRICE_PUSHING,
        "viewer_safe": True,
        "now_ms": clean_now,
        "summary": {
            "desk_count": len(TEN_DESKS),
            "coupling_catalog_count": len(FIFTEEN_COUPLINGS),
            "triggered_coupling_count": len(fusion_res["triggered_couplings"]),
            "fused_symbol_count": len(fusion_res["fused_symbols"]),
            "box_stress_tier": fusion_res["box_stress"]["tier"],
            "box_stress_bp": fusion_res["box_stress"]["box_stress_bp"],
            "btc_regime": fusion_res["btc_regime"]["regime"],
            "current_session": fusion_res["session_gate"]["current_session"],
            "cheapest_borrow_venue": routing_res["rate_map_summary"]["cheapest_borrow_venue"],
            "cheapest_borrow_rate_ann_pct": routing_res["rate_map_summary"]["cheapest_borrow_rate_ann_pct"],
            "total_financed_borrow_usd": routing_res["total_financed_borrow_usd"],
            "routed_out_of_stasis_usd": routing_res["idle_cash_routing"]["routed_out_of_stasis_usd"],
            "annualized_stasis_recovery_usd": routing_res["idle_cash_routing"]["annualized_stasis_recovery_usd"],
            "drift_blocked_count": total_drift_blocked,
            "drift_executed_count": 0,
            "kamino_zero_bp_refused_count": total_kamino_zero_refused,
            "risk_reductions_blocked_count": 0,
        },
        "signal_fusion": fusion_res,
        "rate_map_capital_router": routing_res,
    }
    if causality_proof is not None:
        payload["causality_proof"] = _canonicalize(causality_proof)

    digest = canonical_sha256(payload)
    sealed = payload | {"snapshot_sha256": digest}
    assert_viewer_safe_payload(sealed)
    return sealed


def verify_cross_engine_fusion_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Verify schema, viewer safety, invariants, and constant-time SHA-256 integrity."""
    if not isinstance(snapshot, Mapping):
        return False
    if snapshot.get("schema") != SCHEMA:
        return False
    if snapshot.get("paper_shadow_only") is not True or snapshot.get("live_order_capable") is not False:
        return False
    claimed = snapshot.get("snapshot_sha256")
    if type(claimed) is not str or not _SHA256_RE.fullmatch(claimed):
        return False
    try:
        assert_viewer_safe_payload(snapshot)
        expected = canonical_sha256(snapshot, exclude_keys=frozenset({"snapshot_sha256"}))
    except SignalFusionError:
        return False
    return hmac.compare_digest(claimed, expected)


# ---------------------------------------------------------------------------
# Deterministic Offline Sample Fixtures & CLI
# ---------------------------------------------------------------------------


def build_offline_sample_bundle(now_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    """Construct a deterministic offline sample exercising all 10 desks, couplings, and R1 routing."""
    t = _strict_int(now_ms, "now_ms", min_val=100_000, max_val=_MAX_EPOCH_MS - 3_600_000)

    signals = (
        DeskSignal("carry_basis", "CARRY_SAMEDAY", "BTC", "LONG", _D("0.72"), _D("0.88"), _D("16.5"), t - 30_000, requests_box_financing=True, target_notional_usd=_D("50000")),
        DeskSignal("trend_roc_reset", "V1_ROC_RESET", "BTC", "LONG", _D("0.80"), _D("0.85"), _D("12.0"), t - 30_000, target_notional_usd=_D("40000")),
        DeskSignal("weekend_fade", "WEEKEND_FADE_STEP1", "ETH", "LONG", _D("0.65"), _D("0.78"), _D("18.0"), t - 15_000, target_notional_usd=_D("25000")),
        DeskSignal("rate_desk", "R2_BOX_ARB", "BTC", "LONG", _D("0.55"), _D("0.92"), _D("11.0"), t - 60_000, venue="ibkr_spx_box", target_notional_usd=_D("30000")),
        DeskSignal("liq_oracle", "O2_CASCADE_FOLLOW", "ETH", "SHORT", _D("-0.75"), _D("0.84"), _D("22.0"), t - 5_000, target_notional_usd=_D("20000")),
        DeskSignal("ground_truth", "G2_UNLOCK_ROT", "MEMEX", "SHORT", _D("-0.80"), _D("0.90"), _D("35.0"), t - 20_000, target_notional_usd=_D("15000")),
        DeskSignal("session_desk", "S3_SESSION_DRIFT", "BTC", "LONG", _D("0.60"), _D("0.80"), _D("6.5"), t - 10_000, target_notional_usd=_D("20000")),
        DeskSignal("meme_desk", "M5_SHORT_ROT", "MEMEX", "SHORT", _D("-0.75"), _D("0.86"), _D("40.0"), t - 10_000, target_notional_usd=_D("15000")),
        DeskSignal("detective_desk", "H7_FUNDING_CAP", "SOL", "LONG", _D("0.58"), _D("0.82"), _D("14.0"), t - 25_000, target_notional_usd=_D("20000")),
        DeskSignal("options_vol_premium", "CATBOND_WING_VRP", "BTC", "LONG", _D("0.50"), _D("0.85"), _D("14.6"), t - 45_000, venue="deribit", is_wing_hedged=True, target_notional_usd=_D("25000")),
        # Attacked market O4 test + unblocked FLATTEN risk reduction
        DeskSignal("meme_desk", "M4_GRAD_MOMENTUM", "JELLY", "LONG", _D("0.85"), _D("0.70"), _D("25.0"), t - 5_000, target_notional_usd=_D("10000")),
        DeskSignal("liq_oracle", "O4_EMERGENCY_EXIT", "JELLY", "FLAT", _ZERO, _ONE, _ZERO, t - 1_000, action_intent="FLATTEN", target_notional_usd=_D("10000")),
    )

    telemetry = CrossDeskTelemetry(
        box_stress=BoxStressTelemetry(
            box_rate_ann_pct=_D("4.85"),
            tbill_rate_ann_pct=_D("4.50"),
            ts_ms=t - 60_000,
        ),
        btc_regime=BtcRegimeTelemetry(
            btc_close_usd=_D("96000"),
            btc_ma200_usd=_D("78000"),
            btc_ma200_slope=_D("0.045"),
            realized_vol_30d_ann=_D("0.42"),
            median_vol_365d_ann=_D("0.52"),
            ts_ms=t - 60_000,
        ),
        session=SessionTelemetry(
            current_session="US_CLOSE_FUNDING",
            session_net_drift_bp=_D("6.5"),
            session_t_stat=_D("2.45"),
            random_session_control_bp=_D("1.1"),
            is_us_equity_overnight=True,
            overnight_funding_drag_bp=_D("3.0"),
            ts_ms=t - 60_000,
        ),
        o4_alerts={
            "JELLY": O4ManipulationAlert(
                symbol="JELLY",
                attack_detected=True,
                oracle_push_score=_D("92"),
                collateral_concentration_pct=_D("78"),
                attacker_visible=True,
                bad_debt_printed=False,
                ts_ms=t - 2_000,
            ),
        },
        o2_clusters={
            "ETH": O2LiquidationCluster(
                symbol="ETH",
                move_direction="DOWN",
                nearest_cluster_side="LONG_LIQ",
                cluster_distance_pct=_D("1.10"),
                cluster_notional_usd=_D("22000000"),
                market_open_interest_usd=_D("350000000"),
                ts_ms=t - 5_000,
            ),
        },
        g2_thermal={
            "MEMEX": G2OnChainThermal(
                symbol="MEMEX",
                m5_rot_score=_D("78"),
                unlock_cex_inflow_usd=_D("2400000"),
                circulating_mcap_usd=_D("180000000"),
                protocol_fee_change_30d_pct=_D("-48"),
                ts_ms=t - 20_000,
            ),
        },
        vetted_whales={
            "BTC": WhaleConfluenceState(
                symbol="BTC",
                vetted_wallet_count=10,
                net_whale_long_usd=_D("12000000"),
                gross_whale_usd=_D("20000000"),
                stale_wallet_fraction=_D("0.10"),
                ts_ms=t - 30_000,
            ),
        },
        r2_carry_net_spread_bp=_D("1165"),
    )

    rate_quotes = (
        RateVenueQuote("ibkr_spx_box", "SPX_BOX", t - 60_000, borrow_rate_ann_pct=_D("4.85"), supply_rate_ann_pct=_D("4.70"), execution_cost_ann_bp=_D("10"), available_borrow_usd=_D("250000"), available_supply_usd=_D("500000")),
        RateVenueQuote("deribit_box", "DERIBIT_BOX", t - 60_000, borrow_rate_ann_pct=_D("5.40"), supply_rate_ann_pct=_D("5.15"), execution_cost_ann_bp=_D("15"), available_borrow_usd=_D("150000"), available_supply_usd=_D("200000"), is_offshore=True),
        RateVenueQuote("us_tbill_3m", "TBILL", t - 60_000, borrow_rate_ann_pct=None, supply_rate_ann_pct=_D("4.50"), execution_cost_ann_bp=_D("2"), available_supply_usd=_D("1000000")),
        RateVenueQuote("aave_v3_usdc", "DEFI_LENDING", t - 60_000, borrow_rate_ann_pct=_D("6.10"), supply_rate_ann_pct=_D("5.20"), execution_cost_ann_bp=_D("5"), available_borrow_usd=_D("300000"), available_supply_usd=_D("400000")),
        RateVenueQuote("morpho_blue_usdc", "DEFI_LENDING", t - 60_000, borrow_rate_ann_pct=_D("5.95"), supply_rate_ann_pct=_D("5.45"), execution_cost_ann_bp=_D("5"), available_borrow_usd=_D("200000"), available_supply_usd=_D("300000"), flash_fee_bp=_ZERO, is_flash_loan_capable=True),
        RateVenueQuote("kamino_usdc", "DEFI_LENDING", t - 60_000, borrow_rate_ann_pct=_D("6.25"), supply_rate_ann_pct=_D("5.60"), execution_cost_ann_bp=_D("6"), available_borrow_usd=_D("150000"), available_supply_usd=_D("250000"), flash_fee_bp=_D("1"), is_flash_loan_capable=True),
        RateVenueQuote("hyperlend_usdc", "DEFI_LENDING", t - 60_000, borrow_rate_ann_pct=_D("6.40"), supply_rate_ann_pct=_D("5.35"), execution_cost_ann_bp=_D("5"), available_borrow_usd=_D("120000"), available_supply_usd=_D("200000")),
        # Hard-blocked Drift quote (must be refused even with unrealistically attractive rates!)
        RateVenueQuote("drift_v2", "DEFI_LENDING", t - 60_000, borrow_rate_ann_pct=_D("1.00"), supply_rate_ann_pct=_D("19.00"), execution_cost_ann_bp=_ZERO, available_borrow_usd=_D("500000"), available_supply_usd=_D("500000")),
    )

    sleeves = (
        ProvenSleeveSpec("carry_sameday", "carry_basis", True, _D("16.50"), _D("100000"), _D("200000"), t - 60_000, requested_borrow_usd=_D("50000"), risk_vol_ann_pct=_D("8.5")),
        ProvenSleeveSpec("weekend_fade", "weekend_fade", True, _D("14.20"), _D("60000"), _D("120000"), t - 60_000, requested_borrow_usd=_D("30000"), risk_vol_ann_pct=_D("10.0")),
        ProvenSleeveSpec("trend_roc_reset", "trend_roc_reset", False, _D("18.00"), _D("40000"), _D("80000"), t - 60_000, requested_borrow_usd=_D("20000"), risk_vol_ann_pct=_D("12.0")),
    )

    return {
        "now_ms": t,
        "signals": signals,
        "telemetry": telemetry,
        "rate_quotes": rate_quotes,
        "sleeves": sleeves,
        "idle_cash_usd": _D("200000"),
    }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    assert_viewer_safe_payload(payload)
    raw = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True).encode("utf-8") + b"\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="APEX Wave 28-A Cross-Engine Signal Fusion Brain & R1 Rate-Map Capital Router (offline)"
    )
    parser.add_argument("--offline-sample", action="store_true", help="Run deterministic 10-desk offline sample")
    parser.add_argument("--prove-causality", action="store_true", help="Run prefix_sha256 causality proof")
    parser.add_argument("--out", default=None, help="Optional path for atomic viewer-safe JSON snapshot")
    args = parser.parse_args(argv)

    t0 = SAMPLE_NOW_MS
    bundle = build_offline_sample_bundle(t0)
    causality: dict[str, Any] | None = None
    if args.prove_causality or args.offline_sample:
        frames = tuple(
            FusionTimelineFrame(
                now_ms=b["now_ms"],
                signals=b["signals"],
                telemetry=b["telemetry"],
                rate_quotes=b["rate_quotes"],
                sleeves=b["sleeves"],
                idle_cash_usd=b["idle_cash_usd"],
            )
            for b in (
                build_offline_sample_bundle(t0),
                build_offline_sample_bundle(t0 + 60_000),
                build_offline_sample_bundle(t0 + 120_000),
                build_offline_sample_bundle(t0 + 180_000),
            )
        )
        causality = prove_signal_fusion_causality(frames, split_index=2)

    snapshot = build_cross_engine_fusion_snapshot(
        signals=bundle["signals"],
        telemetry=bundle["telemetry"],
        rate_quotes=bundle["rate_quotes"],
        sleeves=bundle["sleeves"],
        idle_cash_usd=bundle["idle_cash_usd"],
        now_ms=t0,
        causality_proof=causality,
    )
    if args.out:
        _atomic_write_json(Path(args.out), snapshot)
    print(json.dumps(snapshot, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
