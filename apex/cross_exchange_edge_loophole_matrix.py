"""Wave 32-B: 15-Venue Global Exchange Reference Matrix & 12 Legal Cross-Exchange
Structural Edges, Gaps & Loopholes Engine + Setup Blueprint (Pure Lane A).

Expands APEX's multi-exchange intelligence beyond Hyperliquid into a unified,
exact-``Decimal``, strictly legal/clean (Hard Line 1 compliant) cross-exchange
reference registry, net-of-cost structural loophole scanner, prioritized 3-phase
exchange & co-location setup blueprint, and viewer-safe SHA-256-sealed snapshot
(``schema = "apex.cross_exchange_edge_matrix.v1"``) ready for Control Center ``v21.12.0``.

Hard Constitutional & Zero-Trust Invariants
-------------------------------------------
- ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
  ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``. ZERO ``apex.live`` imports, ZERO network I/O,
  ZERO wall-clock reads (explicit UTC ``now_ms``), ZERO order submission, ZERO key/signing
  imports or credential handling.
- **Hard Line 1 (Non-Negotiable):** ZERO spoofing, ZERO wash trading, ZERO self-matching,
  ZERO oracle manipulation, ZERO bundled rug launches, ZERO non-public/leaked feeds.
- **Permanent Protocol & Account Hard-Blocks:**
  - ``HARD_BLOCKED_VENUES = frozenset({"drift", "drift_v2",
    "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"})`` — Drift is permanently blocked across
    all registries, Solana DeFi routes, flash-loan providers, and yield rails.
  - ``MT5_LIVE_FORBIDDEN = True`` — IC Markets MT5 is DEMO-ONLY (owner decision 2026-11-28);
    any live/real MT5 attempt fails closed unconditionally.
- **Empirical Ground-Truth Discipline:**
  - H7 Funding-Cap Snapback is **ALO Maker-Only** (honoring W28-C ablation showing daily
    taker H7 bled ``-2.89`` Sharpe and ``714 bp`` in 4-leg taker+slippage drag).
  - R1+R2+R3 Box-to-Carry financing enforces **European-only** options, **> 200 bp/yr**
    net spread gate, ``<= 50%`` equity borrow cap, and box-stress ``>= 100 bp`` deleverage gate.
  - Kamino (``klend``) explicit ``0 bp`` flash fee without a decoded on-chain reserve is
    refused fail-closed (``KAMINO_ZERO_FLASH_FEE_UNVERIFIED``); ``0 bp`` stays strictly
    reserved for verified MarginFi V2 (Solana) and Morpho Blue (EVM/HyperEVM).
  - HyperEVM ``0x0000...0800`` Precompile + ``0x3333...3333`` CoreWriter arbitrage gates on
    exact volatility-scaled async delay-option drift buffer and small-block gas cap.
  - ``xyz:`` Weekend Fade stays **unfiltered** (honoring W28-C Study 2 finding).
- **Exact ``decimal.Decimal`` Arithmetic (50-digit context):** Raw Python ``float``,
  ``bool``, ``None``, ``NaN``, ``sNaN``, ``Inf``, ``-Inf``, negative costs, stale quotes,
  and future timestamps fail closed defensively.
- **Viewer-Safe Canonical JSON:** Zero floats, zero secrets/API keys/credentials, zero
  URLs, zero raw ``0x`` 40-hex wallet addresses, sealed with deterministic
  ``snapshot_sha256`` verified via ``hmac.compare_digest``.

CLI:
  python -m apex.cross_exchange_edge_loophole_matrix --json
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import re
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
from types import MappingProxyType
from typing import Any

# ---------------------------------------------------------------------------
# Module-level constitutional safety & schema constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.cross_exchange_edge_matrix.v1"
CONTROL_CENTER_TARGET_VERSION: str = "21.12.0"

LEGAL_HARD_LINE_1_COMPLIANT: bool = True
MT5_DEMO_ONLY: bool = True
MT5_LIVE_FORBIDDEN: bool = True

DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
HARD_BLOCKED_VENUES: frozenset[str] = frozenset({
    "drift",
    "drift_v2",
    DRIFT_PROGRAM_ID,
})
_BLOCKED_DRIFT_TOKENS: frozenset[str] = frozenset({
    "drift",
    "driftv2",
    "driftprotocol",
    "driftperps",
    DRIFT_PROGRAM_ID.lower(),
})
_MASKED_DRIFT_PROGRAM_MARKER: str = "dRif...33UH"

FORBIDDEN_MANIPULATION_TAGS: frozenset[str] = frozenset({
    "spoofing",
    "layering",
    "wash_trading",
    "wash_volume",
    "self_match",
    "oracle_manipulation",
    "price_pushing",
    "mango_attack",
    "bundled_rug_launch",
    "coordinated_pump_dump",
    "frontrun_sandwich",
    "sandwich_attack",
    "insider_leak",
    "mnpi",
    "non_public_leak",
})

VALID_VENUE_STATUSES: frozenset[str] = frozenset({
    "LIVE_PUBLIC_READY",
    "DEMO_READY",
    "ZERO_CAP_WALLET_ONLY",
    "ACCOUNT_SETUP_NEEDED",
})

DEFAULT_ACTIVE_STATUSES: frozenset[str] = frozenset({
    "LIVE_PUBLIC_READY",
    "DEMO_READY",
    "ZERO_CAP_WALLET_ONLY",
})

VALID_CAPITAL_TIERS: frozenset[str] = frozenset({
    "ZERO_CAP_FLASH",
    "STACKED_COLLATERAL",
    "CROSS_MARGIN",
    "DIRECTIONAL",
})

VALID_VERDICTS: frozenset[str] = frozenset({
    "ACTIONABLE_SHADOW",
    "WAIT_FOR_SETUP",
    "BELOW_COST_HURDLE",
    "VETOED",
})

# Exact Decimal constants (50-digit working context)
_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_THREE = _D("3")
_FOUR = _D("4")
_HUNDRED = _D("100")
_BPS = _D("10000")
_SECONDS_PER_YEAR = _D("31536000")   # 365 * 86400
_MINUTES_PER_YEAR = _D("525600")     # 365 * 24 * 60
_HOURS_PER_YEAR = _D("8760")         # 365 * 24
_Q4 = _D("0.0001")
_Q2 = _D("0.01")
_MAX_ABS = _D("1e18")
_MAX_EPOCH_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
SAMPLE_NOW_MS: int = 1_796_000_000_000  # 2026-11-30T00:53:20Z

_CTX = Context(
    prec=50,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

# Venue & protocol ground-truth constants (docs/GROUND_TRUTH.md & W27-W30 specs)
HL_PERP_MAKER_BP: Decimal = _D("1.5")
HL_PERP_TAKER_BP: Decimal = _D("4.5")
HL_SPOT_MAKER_BP: Decimal = _D("4.0")
HL_SPOT_TAKER_BP: Decimal = _D("7.0")
HL_HIP3_GROWTH_MAKER_BP: Decimal = _D("0.3")
HL_HIP3_GROWTH_TAKER_BP: Decimal = _D("0.9")
HL_HIP3_STANDARD_MAKER_BP: Decimal = _D("3.0")
HL_HIP3_STANDARD_TAKER_BP: Decimal = _D("9.0")
HL_FUNDING_CAP_HOURLY_BPS: Decimal = _D("50.0")     # +/- 0.50%/h measured 2026-11-26
HL_CAP_PIN_THRESHOLD_BPS: Decimal = _D("45.0")      # 90% of 50 bp/h cap
H7_MIN_RESIDUAL_PREMIUM_BPS: Decimal = _D("25.0")   # 25 bp minimum snapback dislocation
H7_DEFAULT_CAPTURE_FRAC: Decimal = _D("0.60")       # Conservative 60% convergence capture

R2_MIN_NET_SPREAD_BPS: Decimal = _D("200.0")        # Strictly > 200 bp/yr net financing gate
R3_MAX_BORROW_TO_EQUITY: Decimal = _D("0.50")       # Hard <= 50% borrowed / sleeve equity
BOX_STRESS_THRESHOLD_BPS: Decimal = _D("100.0")     # >= 100 bp over T-bill -> deleverage
DERIBIT_OFFSHORE_EQUITY_CAP: Decimal = _D("0.25")   # <= 25% offshore equity cap
DERIBIT_OPT_UNDERLYING_FEE_BP: Decimal = _D("3.0")  # 3 bp of underlying
DERIBIT_OPT_PREMIUM_CAP_FRAC: Decimal = _D("0.125") # capped at 12.5% of option premium

KAMINO_ASSUMED_FLASH_FEE_BP: Decimal = _D("1.0")
KAMINO_SF_SCALE: int = 1 << 60
KAMINO_DISABLED_SF: int = (1 << 64) - 1
MARGINFI_V2_VERIFIED_FLASH_FEE_BP: Decimal = _D("0")
MORPHO_BLUE_FLASH_FEE_BP: Decimal = _D("0")
HYPERLEND_FLASH_FEE_BP: Decimal = _D("4.0")
AAVE_V3_FLASH_FEE_BP: Decimal = _D("5.0")
SUI_PTB_FLASH_FEE_BP: Decimal = _D("3.0")

HYPEREVM_PRECOMPILE_MARKER: str = "0x0000...0800"
HYPEREVM_COREWRITER_MARKER: str = "0x3333...3333"
HYPEREVM_SMALL_BLOCK_SAFE_GAS: int = 2_700_000
MAX_COREWRITER_DELAY_MS: int = 10_000
MAX_CANCEL_PRIORITY_RTT_MS: Decimal = _D("40")

MT5_DEMO_SERVER_RE = re.compile(
    r"^IC ?Markets(?:SC|EU|AU|Global)?[ -]Demo[0-9]*$",
    re.ASCII | re.IGNORECASE,
)

# Viewer-safe scrubbing & detection regexes (aligned with apex/intel_aggregator.py & security_audit.py)
_URL_RE = re.compile(r"(?:https?|wss?)://", re.IGNORECASE)
_EVM_ADDRESS_RE = re.compile(r"(?<![0-9A-Za-z])0[xX][0-9a-fA-F]{40}(?![0-9A-Za-z])")
_HEX64_RE = re.compile(r"(?<![0-9A-Za-z])(?:0[xX])?[0-9a-fA-F]{64}(?![0-9A-Za-z])")
_SECRET_VALUE_RE = re.compile(
    r"(?:sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|"
    r"AKIA[0-9A-Z]{16}|Bearer\s+[A-Za-z0-9._~+/=-]{12,}|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)",
    re.IGNORECASE,
)
_FORBIDDEN_KEY_NAMES: frozenset[str] = frozenset({
    "apikey", "apisecret", "secretkey", "privatekey", "privkey", "signingkey",
    "walletkey", "mevkey", "secret", "secrets", "password", "passphrase",
    "seed", "seedphrase", "mnemonic", "token", "credentials", "accesstoken",
    "refreshtoken", "bearertoken", "authorization", "sessiontoken",
    "customerfunds", "clientfunds", "customerorder", "clientorder",
    "mainnetarmed", "rawaddress", "walletaddress",
})
_FORBIDDEN_KEY_SUFFIX_RE = re.compile(
    r"(?:privatekeys?|apisecrets?|apikeys?|apitokens?|accesstokens?|seedphrases?|secretkey)$"
)
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

# Canonical 12 Edge IDs
EDGE_HL_1H_VS_CEX_8H = "HL_1H_VS_CEX_8H_FUNDING_SCHEDULE_MISMATCH"
EDGE_MAKER_H7_SNAPBACK = "MAKER_ONLY_FUNDING_CAP_SNAPBACK"
EDGE_HL_CANCEL_PRIORITY_LEAD_LAG = "HL_CANCEL_PRIORITY_VS_BINANCE_LEAD_LAG"
EDGE_HIP3_GROWTH_SPOT_2X = "HIP3_GROWTH_MODE_AND_SPOT_2X_FEE_TIER_FARM"
EDGE_SPX_DERIBIT_BOX_CARRY = "SPX_DERIBIT_BOX_TO_CARRY_FINANCING_SPREAD"
EDGE_DERIBIT_GAMMA_PIN_VRP = "DERIBIT_FRIDAY_GAMMA_PIN_AND_WING_VRP_VS_HL_PERP"
EDGE_HL_XYZ_OVERNIGHT_WEEKEND = "HL_XYZ_24_7_OVERNIGHT_WEEKEND_VS_CLOSED_US_CASH"
EDGE_UPBIT_KIMCHI_LISTING_POP = "UPBIT_KIMCHI_AND_CEX_LISTING_POP_BRIDGE"
EDGE_CEX_SPOT_DELIST_VS_HL = "CEX_SPOT_DELIST_FORCED_SELL_VS_HL_PERP"
EDGE_HYPEREVM_COREWRITER_ARB = "HYPEREVM_COREWRITER_DELAY_BUFFERED_ARB"
EDGE_CROSS_CHAIN_BRIDGE_GAP = "CROSS_CHAIN_BRIDGE_CONGESTION_INVENTORY_GAP"
EDGE_GROUND_TRUTH_PRED_UNLOCK = "GROUND_TRUTH_PUBLIC_FEED_VS_PREDICTION_AND_UNLOCK_PERP"

EDGE_IDS: tuple[str, ...] = (
    EDGE_HL_1H_VS_CEX_8H,
    EDGE_MAKER_H7_SNAPBACK,
    EDGE_HL_CANCEL_PRIORITY_LEAD_LAG,
    EDGE_HIP3_GROWTH_SPOT_2X,
    EDGE_SPX_DERIBIT_BOX_CARRY,
    EDGE_DERIBIT_GAMMA_PIN_VRP,
    EDGE_HL_XYZ_OVERNIGHT_WEEKEND,
    EDGE_UPBIT_KIMCHI_LISTING_POP,
    EDGE_CEX_SPOT_DELIST_VS_HL,
    EDGE_HYPEREVM_COREWRITER_ARB,
    EDGE_CROSS_CHAIN_BRIDGE_GAP,
    EDGE_GROUND_TRUTH_PRED_UNLOCK,
)


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class EdgeMatrixValidationError(ValueError):
    """Fail-closed validation error carrying a deterministic machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class HardBlockedVenueError(EdgeMatrixValidationError):
    """Raised unconditionally whenever a permanently blocked venue (e.g. Drift) is referenced."""

    def __init__(self, value: str, context: str = "cross_exchange_matrix") -> None:
        super().__init__(
            "HARD_BLOCKED_VENUE_DRIFT",
            f"Permanently hard-blocked venue rejected in {context}: {value!r}",
        )


class MT5LiveBlockedError(PermissionError):
    """Raised unconditionally whenever live/real IC Markets MT5 execution is attempted."""

    def __init__(self, message: str) -> None:
        self.code = "MT5_LIVE_FORBIDDEN"
        self.message = message
        super().__init__(f"[MT5_LIVE_FORBIDDEN] {message}")


class HardLine1ViolationError(EdgeMatrixValidationError):
    """Raised whenever any illegal/deceptive tactic or non-public leak violates Hard Line 1."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code, message)


class ViewerSafetyViolationError(EdgeMatrixValidationError):
    """Raised when a serialized snapshot violates zero-secret/zero-URL/zero-raw-wallet rules."""

    def __init__(self, violations: Sequence[str]) -> None:
        super().__init__(
            "VIEWER_SAFETY_VIOLATION",
            f"Snapshot failed viewer-safety verification: {', '.join(violations[:10])}",
        )


# ---------------------------------------------------------------------------
# Strict validation, Decimal math & safety guards
# ---------------------------------------------------------------------------


def _tokenize_ident(raw: str) -> tuple[str, ...]:
    tokens: list[str] = []
    buf: list[str] = []
    for ch in raw.lower():
        if ch.isalnum():
            buf.append(ch)
        elif buf:
            tokens.append("".join(buf))
            buf.clear()
    if buf:
        tokens.append("".join(buf))
    return tuple(tokens)


def is_hard_blocked_venue(value: Any) -> bool:
    """Return True if ``value`` references permanently blocked Drift / Drift V2 / program ID."""
    if not isinstance(value, str):
        return False
    norm = value.strip()
    if not norm:
        return False
    low = norm.lower()
    if norm in HARD_BLOCKED_VENUES or low in _BLOCKED_DRIFT_TOKENS:
        return True
    if DRIFT_PROGRAM_ID.lower() in low:
        return True
    tokens = _tokenize_ident(low)
    return any(tok in _BLOCKED_DRIFT_TOKENS for tok in tokens)


def assert_venue_allowed(*values: Any, context: str = "cross_exchange_matrix") -> None:
    """Fail closed with ``HardBlockedVenueError`` if any identifier references a hard-blocked venue."""
    for val in values:
        if isinstance(val, (list, tuple, set, frozenset)):
            for item in val:
                assert_venue_allowed(item, context=context)
        elif is_hard_blocked_venue(val):
            raise HardBlockedVenueError(str(val), context=context)


def assert_mt5_demo_only(account_mode: Any, *, server_name: str | None = None) -> None:
    """Enforce owner directive: IC Markets MT5 is strictly DEMO-ONLY; LIVE MT5 is hard-blocked."""
    if not isinstance(account_mode, str) or not account_mode.strip():
        raise MT5LiveBlockedError("MT5 account_mode must explicitly be 'DEMO'; empty/missing rejected.")
    norm = account_mode.strip().upper()
    if norm != "DEMO":
        raise MT5LiveBlockedError(
            f"IC Markets MT5 live/non-demo mode {account_mode!r} is permanently forbidden (MT5_LIVE_FORBIDDEN=True)."
        )
    if server_name is not None:
        if not isinstance(server_name, str) or not MT5_DEMO_SERVER_RE.match(server_name.strip()):
            raise MT5LiveBlockedError(
                f"IC Markets MT5 server {server_name!r} is not a verified IC Markets Demo server."
            )


def assert_legal_hard_line_1(
    *,
    tactic_tags: Iterable[str] = (),
    source_visibility: str = "PUBLIC_OFFICIAL",
    is_publicly_verifiable: bool = True,
    no_wash_self_match: bool = True,
    genuine_economic_flow: bool = True,
    context: str = "cross_exchange_matrix",
) -> None:
    """Enforce Hard Line 1: zero spoofing, wash trading, oracle pushing, or non-public leaks."""
    for tag in tactic_tags:
        if not isinstance(tag, str):
            raise HardLine1ViolationError("INVALID_TACTIC_TAG", f"Non-string tactic tag in {context}")
        norm = tag.strip().lower().replace("-", "_").replace(" ", "_")
        if norm in FORBIDDEN_MANIPULATION_TAGS or any(
            bad in norm for bad in ("spoof", "wash", "oracle_manip", "price_push", "sandwich", "insider", "mnpi")
        ):
            raise HardLine1ViolationError(
                "HARD_LINE_1_FORBIDDEN_TACTIC",
                f"Forbidden manipulation/deception tactic {tag!r} rejected in {context}",
            )
    if type(no_wash_self_match) is not bool or not no_wash_self_match:
        raise HardLine1ViolationError(
            "HARD_LINE_1_WASH_SELF_MATCH",
            f"Self-matched / wash trading is permanently forbidden in {context}",
        )
    if type(genuine_economic_flow) is not bool or not genuine_economic_flow:
        raise HardLine1ViolationError(
            "HARD_LINE_1_FAKE_VOLUME_FARMING",
            f"Non-economic artificial volume farming is permanently forbidden in {context}",
        )
    if not isinstance(source_visibility, str) or source_visibility.strip().upper() != "PUBLIC_OFFICIAL":
        raise HardLine1ViolationError(
            "HARD_LINE_1_NON_PUBLIC_SOURCE",
            f"Source visibility {source_visibility!r} rejected; only PUBLIC_OFFICIAL data is allowed in {context}",
        )
    if type(is_publicly_verifiable) is not bool or not is_publicly_verifiable:
        raise HardLine1ViolationError(
            "HARD_LINE_1_UNVERIFIABLE_SOURCE",
            f"Signal source must be publicly verifiable in {context}",
        )


def _require_decimal(
    value: Any,
    name: str,
    *,
    allow_negative: bool = False,
    allow_zero: bool = True,
    min_val: Decimal | None = None,
    max_val: Decimal | None = None,
) -> Decimal:
    """Strictly parse exact Decimal/int/str; fail closed on float, bool, None, NaN, sNaN, Inf."""
    if isinstance(value, bool):
        raise EdgeMatrixValidationError("BOOL_NOT_ALLOWED", f"{name} must not be bool")
    if isinstance(value, float):
        raise EdgeMatrixValidationError("FLOAT_INPUT_FORBIDDEN", f"{name} must be Decimal/int/str, not float")
    if not isinstance(value, (Decimal, int, str)):
        raise EdgeMatrixValidationError("INVALID_DECIMAL_TYPE", f"{name} has unsupported type {type(value).__name__}")
    if isinstance(value, str):
        raw: Any = value.strip()
        if not raw:
            raise EdgeMatrixValidationError("EMPTY_DECIMAL_STRING", f"{name} cannot be empty string")
    else:
        raw = value
    try:
        num = raw if isinstance(raw, Decimal) else Decimal(raw)
    except (InvalidOperation, ValueError):
        raise EdgeMatrixValidationError("INVALID_DECIMAL", f"{name} cannot be parsed as Decimal") from None
    if not num.is_finite():
        raise EdgeMatrixValidationError("NON_FINITE_NUMBER", f"{name} must be finite (NaN/Inf rejected)")
    if abs(num) > _MAX_ABS:
        raise EdgeMatrixValidationError("MAGNITUDE_EXCEEDED", f"{name} exceeds safety magnitude cap")
    if num != _ZERO and num.as_tuple().exponent < -36:
        raise EdgeMatrixValidationError("PRECISION_UNDERFLOW", f"{name} exponent below fixed-point floor")
    if not allow_negative and num < _ZERO:
        raise EdgeMatrixValidationError("NEGATIVE_VALUE", f"{name} must be non-negative")
    if not allow_zero and num == _ZERO:
        raise EdgeMatrixValidationError("ZERO_NOT_ALLOWED", f"{name} must be non-zero")
    if min_val is not None and num < min_val:
        raise EdgeMatrixValidationError("BELOW_MINIMUM", f"{name}={num} must be >= {min_val}")
    if max_val is not None and num > max_val:
        raise EdgeMatrixValidationError("ABOVE_MAXIMUM", f"{name}={num} must be <= {max_val}")
    return _ZERO if num == _ZERO else num


def _require_int(
    value: Any,
    name: str,
    *,
    min_val: int = 0,
    max_val: int = _MAX_EPOCH_MS,
) -> int:
    if type(value) is not int:
        raise EdgeMatrixValidationError("INVALID_INT", f"{name} must be exact int (got {type(value).__name__})")
    if value < min_val or value > max_val:
        raise EdgeMatrixValidationError("INT_OUT_OF_RANGE", f"{name}={value} outside [{min_val}, {max_val}]")
    return value


def _require_bool(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise EdgeMatrixValidationError("INVALID_BOOL", f"{name} must be exact bool (got {type(value).__name__})")
    return value


def _require_str(value: Any, name: str, *, max_len: int = 160) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EdgeMatrixValidationError("INVALID_STRING", f"{name} must be a non-empty string")
    clean = value.strip()
    if len(clean) > max_len or _CONTROL_CHAR_RE.search(clean):
        raise EdgeMatrixValidationError("UNSAFE_STRING", f"{name} contains control characters or exceeds {max_len} chars")
    return clean


def _check_freshness(quote_ts_ms: Any, now_ms: int, max_age_ms: int, label: str = "quote_ts_ms") -> int:
    ts = _require_int(quote_ts_ms, label, min_val=1, max_val=_MAX_EPOCH_MS)
    if ts > now_ms:
        raise EdgeMatrixValidationError("FUTURE_TIMESTAMP", f"{label}={ts} is ahead of now_ms={now_ms}")
    if now_ms - ts > max_age_ms:
        raise EdgeMatrixValidationError(
            "STALE_TELEMETRY",
            f"{label} age {now_ms - ts}ms exceeds max_quote_age_ms={max_age_ms}ms",
        )
    return ts


def _q4(val: Decimal) -> Decimal:
    with localcontext(_CTX):
        res = val.quantize(_Q4, rounding=ROUND_HALF_EVEN)
        return _ZERO if res == _ZERO else res


def _q2(val: Decimal) -> Decimal:
    with localcontext(_CTX):
        res = val.quantize(_Q2, rounding=ROUND_HALF_EVEN)
        return _ZERO if res == _ZERO else res


def _dec_str(val: Decimal, places: int = 4) -> str:
    quant = _Q2 if places == 2 else _Q4
    with localcontext(_CTX):
        res = val.quantize(quant, rounding=ROUND_HALF_EVEN)
        if res == _ZERO:
            res = _ZERO
        return format(res, "f")


def _normalize_key_token(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _is_forbidden_key(key: str) -> bool:
    norm = _normalize_key_token(key)
    return norm in _FORBIDDEN_KEY_NAMES or bool(_FORBIDDEN_KEY_SUFFIX_RE.search(norm))


def _reject_forbidden_input_keys(obj: Any, path: str = "$") -> None:
    """Fail closed if caller passes secret/credential/customer-order keys into quotes."""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if not isinstance(k, str) or _is_forbidden_key(k):
                raise EdgeMatrixValidationError(
                    "FORBIDDEN_INPUT_KEY",
                    f"Forbidden key rejected at {path}",
                )
            _reject_forbidden_input_keys(v, f"{path}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _reject_forbidden_input_keys(item, f"{path}[{idx}]")


def find_viewer_safety_violations(payload: Any, path: str = "$") -> list[str]:
    """Audit serialized payload for floats, secrets, URLs, raw 0x wallets, or forbidden keys."""
    violations: list[str] = []
    if isinstance(payload, float):
        violations.append(f"FLOAT_FORBIDDEN:{path}")
    elif isinstance(payload, str):
        if _URL_RE.search(payload):
            violations.append(f"RAW_URL:{path}")
        if _EVM_ADDRESS_RE.search(payload):
            violations.append(f"RAW_EVM_ADDRESS:{path}")
        if _SECRET_VALUE_RE.search(payload):
            violations.append(f"SECRET_LITERAL:{path}")
        if DRIFT_PROGRAM_ID in payload:
            violations.append(f"RAW_SOLANA_ADDRESS:{path}")
        if not path.endswith(".snapshot_sha256") and _HEX64_RE.search(payload):
            violations.append(f"UNLABELED_HEX64:{path}")
    elif isinstance(payload, Mapping):
        for k, v in payload.items():
            key_str = str(k)
            if _is_forbidden_key(key_str) or _EVM_ADDRESS_RE.search(key_str):
                violations.append(f"FORBIDDEN_KEY:{path}.{key_str}")
            violations.extend(find_viewer_safety_violations(v, f"{path}.{key_str}"))
    elif isinstance(payload, (list, tuple)):
        for idx, item in enumerate(payload):
            violations.extend(find_viewer_safety_violations(item, f"{path}[{idx}]"))
    elif payload is not None and not isinstance(payload, (bool, int)):
        violations.append(f"UNSUPPORTED_JSON_TYPE:{path}:{type(payload).__name__}")
    return violations


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("utf-8")


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_json_bytes(obj)).hexdigest()


def verify_snapshot_integrity(snapshot: Mapping[str, Any]) -> bool:
    """Verify viewer-safety and constant-time SHA-256 seal on a matrix snapshot."""
    if not isinstance(snapshot, Mapping):
        return False
    digest = snapshot.get("snapshot_sha256")
    if not isinstance(digest, str) or len(digest) != 64:
        return False
    if find_viewer_safety_violations(snapshot):
        return False
    unsigned = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    expected = _sha256_canonical(unsigned)
    return hmac.compare_digest(digest, expected)


def validate_kamino_flash_fee(
    provider: str,
    flash_fee_bps: Decimal | int | str | None,
    *,
    kamino_reserve_decoded: bool = False,
    kamino_flash_loan_fee_sf: int | None = None,
    verified_marginfi_v2: bool = False,
) -> Decimal:
    """Resolve and validate flash-loan fee bps across Solana/EVM/Sui lenders.

    Rules (matching W27 PR11 ``sol_jito_bot/lst_clmm_scanner.mjs`` & ``solana_atomic_arb.py``):
      - Drift is permanently rejected via ``HardBlockedVenueError``.
      - Explicit ``0 bp`` on Kamino (``kamino`` / ``klend``) without a decoded on-chain reserve
        is rejected with ``KAMINO_ZERO_FLASH_FEE_UNVERIFIED``.
      - ``0 bp`` on Solana is reserved strictly for verified ``marginfi_v2`` (or an on-chain
        decoded Kamino reserve with ``flash_loan_fee_sf == 0``).
      - ``0 bp`` on EVM/HyperEVM is permitted for ``morpho_blue``.
      - Omitting ``flash_fee_bps`` on Kamino defaults to conservative ``1.0 bp`` (never ``0``).
    """
    prov = _require_str(provider, "flash_provider").lower()
    assert_venue_allowed(prov, context="validate_kamino_flash_fee")
    _require_bool(kamino_reserve_decoded, "kamino_reserve_decoded")
    _require_bool(verified_marginfi_v2, "verified_marginfi_v2")

    if prov in ("kamino", "klend", "kamino_lend"):
        if kamino_flash_loan_fee_sf is not None:
            sf = _require_int(kamino_flash_loan_fee_sf, "kamino_flash_loan_fee_sf", min_val=0, max_val=KAMINO_DISABLED_SF)
            if sf == KAMINO_DISABLED_SF:
                raise EdgeMatrixValidationError(
                    "KAMINO_FLASH_LOAN_DISABLED",
                    "Kamino reserve flash_loan_fee_sf == u64::MAX (flash loans disabled)",
                )
            if sf > KAMINO_SF_SCALE:
                raise EdgeMatrixValidationError(
                    "KAMINO_INVALID_SF",
                    "Kamino flash_loan_fee_sf exceeds 100% scale (2^60)",
                )
            with localcontext(_CTX):
                decoded_bp = _q4((Decimal(sf) / Decimal(KAMINO_SF_SCALE)) * _BPS)
            if flash_fee_bps is not None:
                supplied = _require_decimal(flash_fee_bps, "flash_fee_bps", allow_negative=False)
                if supplied < decoded_bp:
                    raise EdgeMatrixValidationError(
                        "KAMINO_FLASH_FEE_UNDERSTATED",
                        f"Supplied flash_fee_bps={supplied} is below decoded reserve fee {decoded_bp} bp",
                    )
                return _q4(supplied)
            return decoded_bp
        if flash_fee_bps is None:
            return KAMINO_ASSUMED_FLASH_FEE_BP
        fee = _require_decimal(flash_fee_bps, "flash_fee_bps", allow_negative=False)
        if fee == _ZERO and not kamino_reserve_decoded:
            raise EdgeMatrixValidationError(
                "KAMINO_ZERO_FLASH_FEE_UNVERIFIED",
                "Explicit 0 bp flash fee on Kamino refused without decoded on-chain reserve; 0 bp is reserved for verified MarginFi V2.",
            )
        return _q4(fee)

    if prov in ("marginfi_v2", "marginfi"):
        if flash_fee_bps is None:
            if not verified_marginfi_v2:
                raise EdgeMatrixValidationError(
                    "MARGINFI_V2_UNVERIFIED",
                    "0 bp flash fee requires verified_marginfi_v2=True",
                )
            return MARGINFI_V2_VERIFIED_FLASH_FEE_BP
        fee = _require_decimal(flash_fee_bps, "flash_fee_bps", allow_negative=False)
        if fee == _ZERO and not verified_marginfi_v2:
            raise EdgeMatrixValidationError(
                "MARGINFI_V2_UNVERIFIED",
                "0 bp MarginFi V2 flash fee requires verified_marginfi_v2=True",
            )
        return _q4(fee)

    if prov in ("morpho", "morpho_blue"):
        return _q4(_require_decimal(flash_fee_bps, "flash_fee_bps")) if flash_fee_bps is not None else MORPHO_BLUE_FLASH_FEE_BP
    if prov == "hyperlend":
        return _q4(_require_decimal(flash_fee_bps, "flash_fee_bps")) if flash_fee_bps is not None else HYPERLEND_FLASH_FEE_BP
    if prov in ("aave_v3", "aave"):
        return _q4(_require_decimal(flash_fee_bps, "flash_fee_bps")) if flash_fee_bps is not None else AAVE_V3_FLASH_FEE_BP
    if prov in ("sui_ptb", "sui_ptb_navi", "navi", "scallop"):
        return _q4(_require_decimal(flash_fee_bps, "flash_fee_bps")) if flash_fee_bps is not None else SUI_PTB_FLASH_FEE_BP
    if prov == "none":
        return _ZERO if flash_fee_bps is None else _q4(_require_decimal(flash_fee_bps, "flash_fee_bps"))
    raise EdgeMatrixValidationError("UNKNOWN_FLASH_PROVIDER", f"Unsupported flash_provider {provider!r}")


# ---------------------------------------------------------------------------
# 15-Venue Institutional Reference Matrix
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VenueReferenceSpec:
    """Structured institutional specification for one venue in the 15-venue global matrix."""

    rank_index: int
    venue_id: str
    display_name: str
    venue_category: str
    asset_classes: tuple[str, ...]
    maker_fee_bps: Decimal
    taker_fee_bps: Decimal
    best_rebate_tier_bps: Decimal
    fee_schedule_summary: str
    funding_interval_hours: int | None
    funding_cap_rules: str
    margin_capability: str
    portfolio_margin_supported: bool
    unique_structural_edge: str
    colocation_region: str
    setup_prerequisites: tuple[str, ...]
    status: str
    setup_phase: int
    blocked_protocols: tuple[str, ...] = ()
    unlocked_edge_ids: tuple[str, ...] = ()
    live_order_capable: bool = False
    hard_line_1_compliant: bool = True

    def __post_init__(self) -> None:
        assert_venue_allowed(self.venue_id, self.display_name, context="VenueReferenceSpec")
        if self.status not in VALID_VENUE_STATUSES:
            raise EdgeMatrixValidationError("INVALID_VENUE_STATUS", f"Unknown status {self.status!r}")
        if self.live_order_capable is not False:
            raise EdgeMatrixValidationError("LIVE_ORDER_CAPABLE_FORBIDDEN", "Lane A matrix must remain live_order_capable=False")
        if self.hard_line_1_compliant is not True:
            raise HardLine1ViolationError("HARD_LINE_1_REQUIRED", "Every registered venue must be Hard Line 1 compliant")
        if self.venue_id == "icmarkets_mt5_demo" and self.status != "DEMO_READY":
            raise MT5LiveBlockedError("IC Markets MT5 venue must remain strictly DEMO_READY")

    def to_viewer_dict(self) -> dict[str, Any]:
        return {
            "rank_index": self.rank_index,
            "venue_id": self.venue_id,
            "display_name": self.display_name,
            "venue_category": self.venue_category,
            "asset_classes": list(self.asset_classes),
            "maker_fee_bps": _dec_str(self.maker_fee_bps, 4),
            "taker_fee_bps": _dec_str(self.taker_fee_bps, 4),
            "best_rebate_tier_bps": _dec_str(self.best_rebate_tier_bps, 4),
            "fee_schedule_summary": self.fee_schedule_summary,
            "funding_interval_hours": self.funding_interval_hours,
            "funding_cap_rules": self.funding_cap_rules,
            "margin_capability": self.margin_capability,
            "portfolio_margin_supported": self.portfolio_margin_supported,
            "unique_structural_edge": self.unique_structural_edge,
            "colocation_region": self.colocation_region,
            "setup_prerequisites": list(self.setup_prerequisites),
            "status": self.status,
            "setup_phase": self.setup_phase,
            "blocked_protocols": list(self.blocked_protocols),
            "unlocked_edge_ids": list(self.unlocked_edge_ids),
            "live_order_capable": False,
            "hard_line_1_compliant": True,
        }


_VENUE_SPECS_ORDERED: tuple[VenueReferenceSpec, ...] = (
    VenueReferenceSpec(
        rank_index=1,
        venue_id="hyperliquid",
        display_name="Hyperliquid (HyperCore + HIP-3)",
        venue_category="CRYPTO_PERP_DEX",
        asset_classes=("crypto_perps", "spot", "hip3_xyz_stock_perps", "hip3_commodities_fx"),
        maker_fee_bps=_D("1.5"),
        taker_fee_bps=_D("4.5"),
        best_rebate_tier_bps=_D("-0.3"),
        fee_schedule_summary=(
            "Perp base 1.5/4.5 bp; Spot 4.0/7.0 bp with 2x fee-tier volume multiplier; "
            "HIP-3 Growth Mode 90% discount (0.3/0.9 bp vs 3.0/9.0 bp standard); top maker rebate -0.3 bp"
        ),
        funding_interval_hours=1,
        funding_cap_rules=(
            "1h continuous-averaged funding; native cap +/-0.50%/h (50 bp/h, measured binding 2026-11-26), "
            "interest floor 0.00125%/h (10.95%/yr); emergency exit guard at 0.40%/h"
        ),
        margin_capability="UNIFIED_ACCOUNT_CROSS_MARGIN",
        portfolio_margin_supported=False,
        unique_structural_edge=(
            "Absolute same-block Cancel-Priority (cancels execute ahead of takers), 1h continuous funding, "
            "HIP-3 Growth Mode 90% fee cut, Spot 2x fee-tier climb to negative rebates, 24/7 xyz: stock perps"
        ),
        colocation_region="Tokyo",
        setup_prerequisites=(
            "Tokyo low-RTT VPS (<15ms to HL validators)",
            "API wallet (withdrawals disabled; mainnet stays disarmed until explicit owner go)",
            "Unified account mode enabled for xyz: builder perps",
        ),
        status="LIVE_PUBLIC_READY",
        setup_phase=1,
        unlocked_edge_ids=(
            EDGE_HL_1H_VS_CEX_8H,
            EDGE_MAKER_H7_SNAPBACK,
            EDGE_HL_CANCEL_PRIORITY_LEAD_LAG,
            EDGE_HIP3_GROWTH_SPOT_2X,
            EDGE_SPX_DERIBIT_BOX_CARRY,
            EDGE_DERIBIT_GAMMA_PIN_VRP,
            EDGE_HL_XYZ_OVERNIGHT_WEEKEND,
            EDGE_UPBIT_KIMCHI_LISTING_POP,
            EDGE_CEX_SPOT_DELIST_VS_HL,
            EDGE_HYPEREVM_COREWRITER_ARB,
            EDGE_CROSS_CHAIN_BRIDGE_GAP,
            EDGE_GROUND_TRUTH_PRED_UNLOCK,
        ),
    ),
    VenueReferenceSpec(
        rank_index=2,
        venue_id="binance",
        display_name="Binance (USD-M Perps + Spot + Portfolio Margin)",
        venue_category="CRYPTO_CEX",
        asset_classes=("usdm_perps", "spot", "delivery_futures", "options"),
        maker_fee_bps=_D("2.0"),
        taker_fee_bps=_D("5.0"),
        best_rebate_tier_bps=_D("-0.5"),
        fee_schedule_summary=(
            "USD-M base 2.0/5.0 bp (BNB 10% discount); VIP9 / MM program rebates down to -0.5 bp maker"
        ),
        funding_interval_hours=8,
        funding_cap_rules=(
            "Default 8h at 00:00/08:00/16:00 UTC; dynamic shift to 4h or 1h after hitting funding cap/floor; "
            "must query per-symbol fundingInfo interval"
        ),
        margin_capability="PORTFOLIO_MARGIN_CROSS_ASSET",
        portfolio_margin_supported=True,
        unique_structural_edge=(
            "Global crypto price-discovery leader (C243 lead-lag), deepest USD-M liquidity, "
            "Portfolio Margin cross-collateral, high-impact listing pops (M8) & spot delist catalysts (H10)"
        ),
        colocation_region="Tokyo",
        setup_prerequisites=(
            "Owner-opened Binance Portfolio Margin / USD-M sub-account",
            "Trade-only API key with withdrawals OFF and Tokyo VPS static IP allowlist",
        ),
        status="LIVE_PUBLIC_READY",
        setup_phase=1,
        unlocked_edge_ids=(
            EDGE_HL_1H_VS_CEX_8H,
            EDGE_MAKER_H7_SNAPBACK,
            EDGE_HL_CANCEL_PRIORITY_LEAD_LAG,
            EDGE_SPX_DERIBIT_BOX_CARRY,
            EDGE_UPBIT_KIMCHI_LISTING_POP,
            EDGE_CEX_SPOT_DELIST_VS_HL,
            EDGE_GROUND_TRUTH_PRED_UNLOCK,
        ),
    ),
    VenueReferenceSpec(
        rank_index=3,
        venue_id="bybit",
        display_name="Bybit (UTA Unified Trading Account)",
        venue_category="CRYPTO_CEX",
        asset_classes=("linear_perps", "spot", "usdc_options", "inverse_perps"),
        maker_fee_bps=_D("2.0"),
        taker_fee_bps=_D("5.5"),
        best_rebate_tier_bps=_D("-0.5"),
        fee_schedule_summary=(
            "Perp base 2.0/5.5 bp; Pro/MM tiers reach negative maker rebates (-0.5 bp)"
        ),
        funding_interval_hours=8,
        funding_cap_rules=(
            "Default 8h discrete settlement with shorter 4h/2h/1h overrides on high-vol symbols; "
            "extreme cap divergences vs HL (measured -2.00%/h vs HL -0.50%/h)"
        ),
        margin_capability="UTA_UNIFIED_TRADING_ACCOUNT",
        portfolio_margin_supported=True,
        unique_structural_edge=(
            "Unified cross-collateral across perps/spot/options, frequent funding schedule & cap "
            "mismatches vs Hyperliquid (H5/H6/H7)"
        ),
        colocation_region="Singapore/Tokyo",
        setup_prerequisites=(
            "Owner-opened Bybit Unified Trading Account (UTA) sub-account",
            "Trade-only API key, withdrawals OFF, IP allowlist; server-side funding recorder",
        ),
        status="ACCOUNT_SETUP_NEEDED",
        setup_phase=1,
        unlocked_edge_ids=(
            EDGE_HL_1H_VS_CEX_8H,
            EDGE_MAKER_H7_SNAPBACK,
            EDGE_CEX_SPOT_DELIST_VS_HL,
        ),
    ),
    VenueReferenceSpec(
        rank_index=4,
        venue_id="okx",
        display_name="OKX (Portfolio Margin + Perps + Options)",
        venue_category="CRYPTO_CEX",
        asset_classes=("linear_perps", "spot", "coin_options", "delivery_futures"),
        maker_fee_bps=_D("2.0"),
        taker_fee_bps=_D("5.0"),
        best_rebate_tier_bps=_D("-0.5"),
        fee_schedule_summary=(
            "Swap base 2.0/5.0 bp (sized in contract ctVal); VIP/MM maker rebates up to -0.5 bp"
        ),
        funding_interval_hours=8,
        funding_cap_rules=(
            "Default 8h discrete settlement with symbol-specific interval overrides & per-tier caps; "
            "confirm ctVal & settlement interval per instrument"
        ),
        margin_capability="PORTFOLIO_MARGIN_CROSS_ASSET",
        portfolio_margin_supported=True,
        unique_structural_edge=(
            "Cross-asset Portfolio Margin risk offset across perps/spot/options; 8h funding & cap "
            "dislocations vs HL (OKX is blocked from this PC; only after counsel confirms eligibility, and a server is never a way past the block)"
        ),
        colocation_region="Hong Kong/Tokyo",
        setup_prerequisites=(
            "Owner-opened OKX Portfolio Margin sub-account",
            "Counsel's written answer that the owner/entity may use OKX (a Tokyo/HK server is for latency only, never to reach a blocked venue)",
            "Trade-only API key, withdrawals OFF, static IP allowlist (prevents 14d expiry)",
        ),
        status="ACCOUNT_SETUP_NEEDED",
        setup_phase=1,
        unlocked_edge_ids=(
            EDGE_HL_1H_VS_CEX_8H,
            EDGE_MAKER_H7_SNAPBACK,
            EDGE_CEX_SPOT_DELIST_VS_HL,
        ),
    ),
    VenueReferenceSpec(
        rank_index=5,
        venue_id="coinbase",
        display_name="Coinbase Advanced / International",
        venue_category="CRYPTO_CEX",
        asset_classes=("usd_spot", "usdc_spot", "intl_perps"),
        maker_fee_bps=_D("0.0"),
        taker_fee_bps=_D("4.0"),
        best_rebate_tier_bps=_D("-0.3"),
        fee_schedule_summary=(
            "Coinbase International perp base 0.0/4.0 bp (Advanced spot tiered from 40/60 bp down to 0/5 bp)"
        ),
        funding_interval_hours=1,
        funding_cap_rules=(
            "Coinbase International perps settle 1h; Advanced USD spot carries zero funding and "
            "serves as institutional US ETF flow benchmark (Coinbase Premium)"
        ),
        margin_capability="CROSS_COLLATERAL_INTL_PERP",
        portfolio_margin_supported=True,
        unique_structural_edge=(
            "Institutional US ETF spot flow indicator (Coinbase Premium) and regulatory-clean "
            "US spot listing pops (M8)"
        ),
        colocation_region="US-East",
        setup_prerequisites=(
            "Owner-opened Coinbase Advanced / eligible International entity account",
            "Read/trade-only ECDSA API key, withdrawals OFF, IP allowlist",
        ),
        status="ACCOUNT_SETUP_NEEDED",
        setup_phase=3,
        unlocked_edge_ids=(
            EDGE_UPBIT_KIMCHI_LISTING_POP,
            EDGE_CEX_SPOT_DELIST_VS_HL,
        ),
    ),
    VenueReferenceSpec(
        rank_index=6,
        venue_id="upbit",
        display_name="Upbit (KRW Spot)",
        venue_category="CRYPTO_SPOT_FIAT",
        asset_classes=("krw_spot", "btc_spot", "usdt_spot"),
        maker_fee_bps=_D("5.0"),
        taker_fee_bps=_D("5.0"),
        best_rebate_tier_bps=_D("0.0"),
        fee_schedule_summary=(
            "KRW spot market flat 5.0 bp maker / 5.0 bp taker; zero negative rebate tier"
        ),
        funding_interval_hours=None,
        funding_cap_rules=(
            "Spot-only venue (no perp funding); KRW capital-control friction creates structural "
            "Kimchi Premium spreads during Korean retail cycles"
        ),
        margin_capability="SPOT_FULLY_FUNDED_KRW",
        portfolio_margin_supported=False,
        unique_structural_edge=(
            "Kimchi Premium mania gauge & arbitrage signal (H13) plus strongest global spot "
            "listing pops (M8) captured legally via public listing announcements"
        ),
        colocation_region="Seoul/Tokyo",
        setup_prerequisites=(
            "Public KRW quote & official listing announcement feed (immediately readable)",
            "Korean residency / eligible entity review before any direct KRW trading account (flag once)",
        ),
        status="ACCOUNT_SETUP_NEEDED",
        setup_phase=3,
        unlocked_edge_ids=(
            EDGE_UPBIT_KIMCHI_LISTING_POP,
        ),
    ),
    VenueReferenceSpec(
        rank_index=7,
        venue_id="deribit",
        display_name="Deribit",
        venue_category="CRYPTO_OPTIONS",
        asset_classes=("european_crypto_options", "linear_usdc_options", "crypto_perps", "dated_futures"),
        maker_fee_bps=_D("1.5"),
        taker_fee_bps=_D("3.5"),
        best_rebate_tier_bps=_D("-0.5"),
        fee_schedule_summary=(
            "Verified perp base 1.5/3.5 bp (Audit V09); European options 3.0 bp of underlying "
            "capped at 12.5% of option premium"
        ),
        funding_interval_hours=8,
        funding_cap_rules=(
            "Perp funding accrues continuously per second against 8h reference rate (08:00 UTC daily settle); "
            "options expire weekly/monthly/quarterly at 08:00 UTC Fridays"
        ),
        margin_capability="PORTFOLIO_MARGIN_OPTIONS_PERPS",
        portfolio_margin_supported=True,
        unique_structural_edge=(
            "90%+ global crypto options depth, Friday 08:00 UTC dealer gamma pins (H12), "
            "linear USDC Crypto Box Spreads (R1/R2), and Wing-Hedged VRP harvesting (vol_premium)"
        ),
        colocation_region="Amsterdam/London",
        setup_prerequisites=(
            "Owner-opened Deribit sub-account with Portfolio Margin enabled",
            "Trade-only API key, withdrawals OFF, IP allowlist; offshore equity cap <= 25%",
        ),
        status="ACCOUNT_SETUP_NEEDED",
        setup_phase=2,
        unlocked_edge_ids=(
            EDGE_SPX_DERIBIT_BOX_CARRY,
            EDGE_DERIBIT_GAMMA_PIN_VRP,
        ),
    ),
    VenueReferenceSpec(
        rank_index=8,
        venue_id="ibkr",
        display_name="Interactive Brokers (IBKR)",
        venue_category="TRADFI_PRIME_OPTIONS",
        asset_classes=("spx_european_options", "us_equities", "us_treasuries_sgov", "fx", "futures"),
        maker_fee_bps=_D("0.2"),
        taker_fee_bps=_D("0.5"),
        best_rebate_tier_bps=_D("-0.1"),
        fee_schedule_summary=(
            "SPX index options ~$0.65-$1.30/contract (~0.2-0.5 bp effective on wide SPX box strikes); "
            "OCC-cleared European cash-settled SPX options; T-Bill/SGOV treasury access"
        ),
        funding_interval_hours=None,
        funding_cap_rules=(
            "No crypto funding; European SPX Box Spreads lock fixed implied USD rate at "
            "T-bill + 10-55 bp (NY Fed avg 35 bp); American options strictly forbidden"
        ),
        margin_capability="PORTFOLIO_MARGIN_EUROPEAN_BOX",
        portfolio_margin_supported=True,
        unique_structural_edge=(
            "OCC-cleared European SPX Box Spreads (T-bill + 10-55 bp cheapest USD financing R1/R2/R3), "
            "SGOV T-Bill collateral rail, and authoritative US cash equity close/open prints for S1"
        ),
        colocation_region="NY/NJ",
        setup_prerequisites=(
            "Owner-opened IBKR account with Portfolio Margin + Level 4 SPX European options approval",
            "Read-only market data feed + strict European-only option validation rule",
        ),
        status="ACCOUNT_SETUP_NEEDED",
        setup_phase=2,
        unlocked_edge_ids=(
            EDGE_SPX_DERIBIT_BOX_CARRY,
            EDGE_HL_XYZ_OVERNIGHT_WEEKEND,
        ),
    ),
    VenueReferenceSpec(
        rank_index=9,
        venue_id="icmarkets_mt5_demo",
        display_name="IC Markets MT5 (Demo Only - Live Hard-Blocked!)",
        venue_category="TRADFI_CFD_DEMO",
        asset_classes=("fx_cfds_demo", "index_cfds_demo", "metals_cfds_demo", "energy_cfds_demo"),
        maker_fee_bps=_D("0.32"),
        taker_fee_bps=_D("0.32"),
        best_rebate_tier_bps=_D("0.0"),
        fee_schedule_summary=(
            "Raw Spread Demo: $3.50/lot/side (~0.32 bp/side on EURUSD at 1.10) + raw spread + daily swap; "
            "LIVE MT5 PERMANENTLY HARD-BLOCKED"
        ),
        funding_interval_hours=None,
        funding_cap_rules=(
            "Overnight CFD swap rolled at 17:00 New York (22:00 UTC winter / 21:00 UTC summer); "
            "Wednesday triple-swap (3 nights) creates cfd_triple_swap opportunity; Sat/Sun skipped"
        ),
        margin_capability="DEMO_ISOLATED_CFD_ONLY",
        portfolio_margin_supported=False,
        unique_structural_edge=(
            "Demo-only TradFi forward record for S1/S2 overnight/session desk, V1 ROC-reset "
            "indices/metals/FX, and Wednesday cfd_triple_swap; live MT5 hard-blocked by owner rule"
        ),
        colocation_region="London/NY",
        setup_prerequisites=(
            "IC Markets Demo server account verified against DEMO pattern (never live credentials)",
            "Owner approval required separately before any future live MT5 consideration",
        ),
        status="DEMO_READY",
        setup_phase=3,
        blocked_protocols=("icmarkets_mt5_live",),
        unlocked_edge_ids=(
            EDGE_HL_XYZ_OVERNIGHT_WEEKEND,
        ),
    ),
    VenueReferenceSpec(
        rank_index=10,
        venue_id="polymarket_kalshi",
        display_name="Polymarket & Kalshi",
        venue_category="PREDICTION_MARKETS",
        asset_classes=("weather_outcome_buckets", "macro_event_contracts", "public_binary_markets"),
        maker_fee_bps=_D("0.0"),
        taker_fee_bps=_D("10.0"),
        best_rebate_tier_bps=_D("0.0"),
        fee_schedule_summary=(
            "Polymarket CLOB 0 bp base maker/taker on standard markets (check market-specific taker fees); "
            "Kalshi schedule-based per-contract fee (~5-20 bp effective on mid-price cents)"
        ),
        funding_interval_hours=None,
        funding_cap_rules=(
            "Fully collateralized $0/$1 binary expiry settlement (zero funding, zero leverage liquidation); "
            "Polymarket enforces 5s heartbeat dead-man cancel"
        ),
        margin_capability="FULLY_COLLATERALIZED_OUTCOME",
        portfolio_margin_supported=False,
        unique_structural_edge=(
            "I2 Weather Markets pricing lag vs free NOAA GFS/NBM & ECMWF ensembles plus H16 Slow "
            "Prediction Markets reacting slower than official public data feeds & macro entropy"
        ),
        colocation_region="US/EU",
        setup_prerequisites=(
            "Dedicated capped Polygon hot wallet for Polymarket (strictly respecting geoblocks; flag once)",
            "Entity-eligible Kalshi RSA-PSS API credentials (eligibility check; flag once)",
            "Free NOAA/ECMWF ensemble & official public station feed archiver",
        ),
        status="ACCOUNT_SETUP_NEEDED",
        setup_phase=2,
        unlocked_edge_ids=(
            EDGE_GROUND_TRUTH_PRED_UNLOCK,
        ),
    ),
    VenueReferenceSpec(
        rank_index=11,
        venue_id="solana_defi_jito",
        display_name="Solana DeFi / Jito BAM",
        venue_category="SOLANA_DEFI",
        asset_classes=("solana_clmm_dlmm_amm", "jito_bam_atomic_bundles", "sol_lending_liquidations", "lst_pegs"),
        maker_fee_bps=_D("1.0"),
        taker_fee_bps=_D("5.0"),
        best_rebate_tier_bps=_D("0.0"),
        fee_schedule_summary=(
            "Pool fees 1-30 bp (Raydium/Orca/Meteora DLMM/PumpSwap) + Jito BAM tip; "
            "MarginFi V2 0 bp verified flash loan; Kamino klend ceiling reserve fee (0 bp unverified refused)"
        ),
        funding_interval_hours=None,
        funding_cap_rules=(
            "Atomic single-slot execution (200ms slots, 20ms Jito BAM auctions); zero overnight funding; "
            "DRIFT PERMANENTLY HARD-BLOCKED across all pools, routes & flash lenders"
        ),
        margin_capability="ZERO_CAP_ATOMIC_FLASH_LOAN",
        portfolio_margin_supported=False,
        unique_structural_edge=(
            "200ms slots + 20ms Jito BAM auctions enabling zero-capital atomic Raydium/Orca/Meteora/PumpSwap "
            "backrun arbs, Kamino/MarginFi V2 liquidations, and H15 cross-chain congestion capture"
        ),
        colocation_region="Frankfurt/Amsterdam/NY",
        setup_prerequisites=(
            "Frankfurt/Amsterdam/NY VPS (NOT Tokyo) close to Solana leaders & Jito block engine",
            "Helius LaserStream / Yellowstone gRPC stream + gas-only capped SOL hot wallet",
            "Permanent Drift blocklist active on every scanner and route builder",
        ),
        status="ZERO_CAP_WALLET_ONLY",
        setup_phase=1,
        blocked_protocols=("drift", "drift_v2", _MASKED_DRIFT_PROGRAM_MARKER),
        unlocked_edge_ids=(
            EDGE_CROSS_CHAIN_BRIDGE_GAP,
        ),
    ),
    VenueReferenceSpec(
        rank_index=12,
        venue_id="ethereum_l2_evm",
        display_name="Ethereum / Arbitrum / Base EVM",
        venue_category="EVM_DEFI",
        asset_classes=("univ3_v4_clmm", "fluid_curve_pools", "evm_lending_liquidations", "intent_solvers"),
        maker_fee_bps=_D("1.0"),
        taker_fee_bps=_D("5.0"),
        best_rebate_tier_bps=_D("0.0"),
        fee_schedule_summary=(
            "UniV3/V4/Fluid/Curve pool fees 1-30 bp; Morpho Blue & Balancer 0 bp flash loans; "
            "Aave V3 5 bp flash loans; Euler V2 EVC batching; CoW/UniswapX/MEV-Share clean backruns"
        ),
        funding_interval_hours=None,
        funding_cap_rules=(
            "Atomic single-tx flash execution on Ethereum/Arbitrum/Base; clean post-swap backruns "
            "and protocol liquidations only (ZERO frontrunning or sandwiching)"
        ),
        margin_capability="ZERO_CAP_ATOMIC_FLASH_LOAN",
        portfolio_margin_supported=False,
        unique_structural_edge=(
            "Zero-capital atomic flash-loan backruns & liquidations across UniV3/V4, Fluid, Curve, "
            "Aave V3, Morpho Blue, Euler V2 EVC, CoW Protocol, UniswapX, and MEV-Share"
        ),
        colocation_region="Frankfurt/US-East",
        setup_prerequisites=(
            "Frankfurt/US-East EVM RPC node access + gas-only wallet per chain (ETH/Arb/Base)",
            "Zero-frontrun MEV-Share / private orderflow backrun relay configuration",
        ),
        status="ZERO_CAP_WALLET_ONLY",
        setup_phase=3,
        unlocked_edge_ids=(
            EDGE_CROSS_CHAIN_BRIDGE_GAP,
        ),
    ),
    VenueReferenceSpec(
        rank_index=13,
        venue_id="hyperevm",
        display_name="HyperEVM (0x0000...0800 Precompile + 0x3333...3333 CoreWriter)",
        venue_category="HYPEREVM_BRIDGE",
        asset_classes=("hyperevm_v3_algebra_amm", "woofi_pmm", "core_precompile_reads", "corewriter_bridge"),
        maker_fee_bps=_D("5.0"),
        taker_fee_bps=_D("5.0"),
        best_rebate_tier_bps=_D("0.0"),
        fee_schedule_summary=(
            "HyperEVM DEX pools 5-30 bp (ProjectX/HyperSwap/Nest/Ramses/Kitten/Hybra/Upheaval/WOOFi); "
            "Morpho Blue 0 bp & HyperLend 4 bp flash loans; small-block safe gas <= 2,700,000"
        ),
        funding_interval_hours=None,
        funding_cap_rules=(
            "Synchronous L1 state reads via 0x0000...0800 Precompile; asynchronous HyperEVM->HyperCore "
            "writes via 0x3333...3333 CoreWriter requiring volatility-scaled delay-option drift buffer"
        ),
        margin_capability="ZERO_CAP_ATOMIC_FLASH_LOAN",
        portfolio_margin_supported=False,
        unique_structural_edge=(
            "Native L1 EVM<->HyperCore state bridge pairing atomic 0x0000...0800 precompile reads "
            "with delay-buffered 0x3333...3333 CoreWriter execution & 0 bp Morpho Blue flash loans"
        ),
        colocation_region="Tokyo",
        setup_prerequisites=(
            "Tokyo VPS co-located with Hyperliquid validators",
            "Gas-only HYPE wallet + sealed MEV contract review before any live broadcast",
        ),
        status="ZERO_CAP_WALLET_ONLY",
        setup_phase=1,
        unlocked_edge_ids=(
            EDGE_HYPEREVM_COREWRITER_ARB,
            EDGE_CROSS_CHAIN_BRIDGE_GAP,
        ),
    ),
    VenueReferenceSpec(
        rank_index=14,
        venue_id="sui_defi",
        display_name="Sui DeFi",
        venue_category="SUI_DEFI",
        asset_classes=("sui_clmm_dex", "deepbook_v3_clob", "sui_ptb_atomic_arbs", "sui_lending_liquidations"),
        maker_fee_bps=_D("1.0"),
        taker_fee_bps=_D("5.0"),
        best_rebate_tier_bps=_D("0.0"),
        fee_schedule_summary=(
            "Cetus/Turbos/DeepBook V3 pool/CLOB fees 1-25 bp; zero-contract Programmable Transaction "
            "Blocks (PTBs) compose atomic Navi/Scallop flash loans (~3 bp) + swaps in 1 tx"
        ),
        funding_interval_hours=None,
        funding_cap_rules=(
            "Sub-second Mysticeti finality; zero custom smart contract deployment required via "
            "native Sui PTB hot-potato flash-loan composition"
        ),
        margin_capability="ZERO_CAP_ATOMIC_FLASH_LOAN",
        portfolio_margin_supported=False,
        unique_structural_edge=(
            "Zero-contract PTB atomic composability chaining Cetus, Turbos, DeepBook V3, Navi, and "
            "Scallop arbs & liquidations with sub-second finality"
        ),
        colocation_region="Singapore/Tokyo",
        setup_prerequisites=(
            "Singapore/Tokyo RPC endpoint + gas-only SUI hot wallet",
            "Dry-run PTB simulation gate enabled before any live signing",
        ),
        status="ZERO_CAP_WALLET_ONLY",
        setup_phase=3,
        unlocked_edge_ids=(
            EDGE_CROSS_CHAIN_BRIDGE_GAP,
        ),
    ),
    VenueReferenceSpec(
        rank_index=15,
        venue_id="collateral_yield_rails",
        display_name="Collateral / Yield Rails",
        venue_category="COLLATERAL_YIELD",
        asset_classes=("tbills_sgov", "yield_stablecoins_susde", "lsts_wsteth_jitosol", "lending_yield_stack"),
        maker_fee_bps=_D("0.5"),
        taker_fee_bps=_D("1.5"),
        best_rebate_tier_bps=_D("0.0"),
        fee_schedule_summary=(
            "SGOV ETF ~9 bp/yr expense ratio; sUSDe/wstETH/JitoSOL native staking/funding accrual; "
            "HyperLend/Morpho/Kamino lending yield stacking (0-4 bp mint/swap friction)"
        ),
        funding_interval_hours=None,
        funding_cap_rules=(
            "Continuous T-Bill / staking / lending yield accrual backing margin sleeves so idle "
            "collateral never sits at 0%; DRIFT PERMANENTLY HARD-BLOCKED"
        ),
        margin_capability="STACKED_YIELD_COLLATERAL",
        portfolio_margin_supported=True,
        unique_structural_edge=(
            "Yield-bearing collateral stacking (SGOV T-Bills, sUSDe, wstETH, JitoSOL, HyperLend, "
            "Morpho Blue, Kamino) eliminating idle cash drag across carry & box-financing sleeves"
        ),
        colocation_region="Global",
        setup_prerequisites=(
            "IBKR account for SGOV T-Bill base collateral",
            "Venue collateral whitelist verification (sUSDe/wstETH/JitoSOL/Morpho/HyperLend/Kamino only)",
            "Permanent Drift exclusion verified across all yield routers",
        ),
        status="ACCOUNT_SETUP_NEEDED",
        setup_phase=3,
        blocked_protocols=("drift", "drift_v2", _MASKED_DRIFT_PROGRAM_MARKER),
        unlocked_edge_ids=(
            EDGE_SPX_DERIBIT_BOX_CARRY,
        ),
    ),
)

VENUE_IDS: tuple[str, ...] = tuple(v.venue_id for v in _VENUE_SPECS_ORDERED)
EXCHANGE_REFERENCE_MATRIX: Mapping[str, VenueReferenceSpec] = MappingProxyType(
    {v.venue_id: v for v in _VENUE_SPECS_ORDERED}
)

assert len(EXCHANGE_REFERENCE_MATRIX) == 15, "EXCHANGE_REFERENCE_MATRIX must contain exactly 15 venues"
assert all(not is_hard_blocked_venue(k) for k in EXCHANGE_REFERENCE_MATRIX), "Blocked venue entered registry"


def get_venue_spec(venue_id: str) -> VenueReferenceSpec:
    """Lookup one venue from the 15-venue registry; rejects Drift and unknown IDs fail-closed."""
    clean = _require_str(venue_id, "venue_id").lower()
    assert_venue_allowed(clean, context="get_venue_spec")
    if clean in ("icmarkets_mt5_live", "mt5_live", "icmarkets_live"):
        raise MT5LiveBlockedError(f"Live MT5 venue {venue_id!r} is permanently forbidden.")
    spec = EXCHANGE_REFERENCE_MATRIX.get(clean)
    if spec is None:
        raise EdgeMatrixValidationError("UNKNOWN_VENUE", f"Unknown venue_id {venue_id!r}")
    return spec


# ---------------------------------------------------------------------------
# 12 Legal Cross-Exchange Structural Edges, Gaps & Loopholes Engine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EdgeOpportunityEvaluation:
    """Deterministic exact-Decimal evaluation of one cross-exchange structural loophole."""

    edge_id: str
    edge_code: str
    title: str
    venue_pair: tuple[str, ...]
    gross_edge_bps: Decimal
    all_in_cost_bps: Decimal
    net_edge_bps: Decimal
    annualized_net_bps: Decimal
    cost_breakdown_bps: Mapping[str, Decimal]
    horizon_basis: str
    capital_efficiency_tier: str
    required_setup_venues: tuple[str, ...]
    legal_hard_line_1_verified: bool
    verdict: str
    veto_reasons: tuple[str, ...]
    breakeven_formula: str
    as_of_ms: int
    notes: str = ""

    def __post_init__(self) -> None:
        if self.edge_id not in EDGE_IDS:
            raise EdgeMatrixValidationError("UNKNOWN_EDGE_ID", f"Unregistered edge_id {self.edge_id!r}")
        if self.capital_efficiency_tier not in VALID_CAPITAL_TIERS:
            raise EdgeMatrixValidationError("INVALID_CAPITAL_TIER", f"Invalid tier {self.capital_efficiency_tier!r}")
        if self.verdict not in VALID_VERDICTS:
            raise EdgeMatrixValidationError("INVALID_VERDICT", f"Invalid verdict {self.verdict!r}")
        if self.legal_hard_line_1_verified is not True:
            raise HardLine1ViolationError("HARD_LINE_1_REQUIRED", "Every emitted evaluation must verify Hard Line 1")
        assert_venue_allowed(self.venue_pair, context=f"EdgeOpportunityEvaluation:{self.edge_id}")

    def to_viewer_dict(self) -> dict[str, Any]:
        return {
            "edge_id": self.edge_id,
            "edge_code": self.edge_code,
            "title": self.title,
            "venue_pair": list(self.venue_pair),
            "gross_edge_bps": _dec_str(self.gross_edge_bps, 4),
            "all_in_cost_bps": _dec_str(self.all_in_cost_bps, 4),
            "net_edge_bps": _dec_str(self.net_edge_bps, 4),
            "annualized_net_bps": _dec_str(self.annualized_net_bps, 2),
            "cost_breakdown_bps": {k: _dec_str(v, 4) for k, v in sorted(self.cost_breakdown_bps.items())},
            "horizon_basis": self.horizon_basis,
            "capital_efficiency_tier": self.capital_efficiency_tier,
            "required_setup_venues": list(self.required_setup_venues),
            "legal_hard_line_1_verified": True,
            "verdict": self.verdict,
            "veto_reasons": list(self.veto_reasons),
            "breakeven_formula": self.breakeven_formula,
            "as_of_ms": self.as_of_ms,
            "notes": self.notes,
        }


def _hl_fee_tier_maker_bps(effective_14d_vol_usd: Decimal) -> Decimal:
    """Monotonic Hyperliquid 14d rolling fee-tier maker schedule (Spot counts 2x)."""
    if effective_14d_vol_usd >= _D("2000000000"):
        return _D("-0.3")
    if effective_14d_vol_usd >= _D("1000000000"):
        return _D("-0.2")
    if effective_14d_vol_usd >= _D("500000000"):
        return _D("0.0")
    if effective_14d_vol_usd >= _D("100000000"):
        return _D("0.4")
    if effective_14d_vol_usd >= _D("25000000"):
        return _D("0.8")
    if effective_14d_vol_usd >= _D("5000000"):
        return _D("1.2")
    return HL_PERP_MAKER_BP


def derive_hedged_spot_legs(
    spot_leg_ledger: Iterable[Mapping[str, Any]] | None,
    registered_hedged_legs: Iterable[str],
) -> dict[str, Any]:
    """Hyperliquid SPOT volume per REGISTERED hedged leg, read from ledger fill rows (W62 A6).

    Each row: {"leg_id": str, "venue": "hyperliquid", "market_type": "spot", "notional_usd": >= 0, "net_pnl_usd": signed, the leg's
    own P&L net of fees and EXCLUDING any fee-tier credit}. Rows on other venues / market types are ignored; spot volume whose leg
    is not in the registry is reported as unregistered and never counted. Returns {"legs": {leg_id: (volume, pnl)},
    "unregistered_spot_usd": Decimal}."""
    registry = set()
    for leg in registered_hedged_legs or ():
        registry.add(_require_str(leg, "registered_hedged_legs[]"))
    legs: dict[str, tuple[Decimal, Decimal]] = {}
    unregistered = _ZERO
    for i, row in enumerate(spot_leg_ledger or ()):
        if not isinstance(row, Mapping):
            raise EdgeMatrixValidationError("INVALID_LEDGER_ROW", f"spot_leg_ledger[{i}] must be a mapping")
        if str(row.get("venue", "")).strip().lower() != "hyperliquid" or str(row.get("market_type", "")).strip().lower() != "spot":
            continue
        leg_id = _require_str(row.get("leg_id"), f"spot_leg_ledger[{i}].leg_id")
        vol = _require_decimal(row.get("notional_usd"), f"spot_leg_ledger[{i}].notional_usd", allow_negative=False)
        pnl = _require_decimal(row.get("net_pnl_usd"), f"spot_leg_ledger[{i}].net_pnl_usd", allow_negative=True)
        with localcontext(_CTX):
            if leg_id not in registry:
                unregistered += vol
                continue
            v0, p0 = legs.get(leg_id, (_ZERO, _ZERO))
            legs[leg_id] = (v0 + vol, p0 + pnl)
    return {"legs": legs, "unregistered_spot_usd": unregistered}


def ledger_verified_spot_volume(perp_14d_volume_usd: Decimal, legs: Mapping[str, tuple[Decimal, Decimal]]) -> dict[str, Any]:
    """Spot volume that may earn the 2x fee-tier credit: registered hedged legs only, minus every leg whose share of the fee-tier
    credit exceeds its own net P&L (that leg exists for the credit: volume farming, hard line 1). The credit is the perp maker
    saving tier_gain x perp volume, attributed to each leg by its share (2 x leg volume) of the effective 14d volume; refusing a
    leg can drop the tier, so this repeats until no leg is refused."""
    counted = dict(legs)
    refused: list[str] = []
    with localcontext(_CTX):
        while True:
            spot = sum((v for v, _ in counted.values()), _ZERO)
            effective = perp_14d_volume_usd + _TWO * spot
            gain_bp = max(_ZERO, HL_PERP_MAKER_BP - _hl_fee_tier_maker_bps(effective))
            credit_usd = gain_bp * perp_14d_volume_usd / _BPS
            bad = sorted(
                leg for leg, (vol, pnl) in counted.items()
                if effective > _ZERO and credit_usd * _TWO * vol / effective > pnl
            )
            if not bad:
                return {"spot_usd": spot, "fee_tier_credit_usd": credit_usd, "counted_legs": tuple(sorted(counted)),
                        "refused_legs": tuple(refused)}
            for leg in bad:
                counted.pop(leg)
                refused.append(leg)


def _xyz_slippage_bp(tier: str) -> Decimal:
    norm = tier.strip().upper()
    if norm == "TOP_10":
        return _D("1.0")
    if norm == "RANK_11_30":
        return _D("3.0")
    if norm == "LONG_TAIL":
        return _D("8.0")
    raise EdgeMatrixValidationError("INVALID_SLIPPAGE_TIER", f"Unsupported xyz slippage_tier {tier!r}")


class CrossExchangeLoopholeScanner:
    """Exact-Decimal evaluator for all 12 legal cross-exchange structural edges & loopholes."""

    def __init__(
        self,
        *,
        now_ms: int = SAMPLE_NOW_MS,
        max_quote_age_ms: int = 300_000,
        active_venues: Iterable[str] | None = None,
    ) -> None:
        self.now_ms = _require_int(now_ms, "now_ms", min_val=1, max_val=_MAX_EPOCH_MS)
        self.max_quote_age_ms = _require_int(max_quote_age_ms, "max_quote_age_ms", min_val=1_000, max_val=86_400_000)
        if active_venues is None:
            self.active_venues: frozenset[str] = frozenset(
                vid for vid, spec in EXCHANGE_REFERENCE_MATRIX.items() if spec.status in DEFAULT_ACTIVE_STATUSES
            )
        else:
            validated: set[str] = set()
            for vid in active_venues:
                spec = get_venue_spec(vid)
                validated.add(spec.venue_id)
            self.active_venues = frozenset(validated)

    def _required_setup(self, venues: Sequence[str]) -> tuple[str, ...]:
        seen: list[str] = []
        for vid in venues:
            spec = get_venue_spec(vid)
            if spec.venue_id not in self.active_venues and spec.venue_id not in seen:
                seen.append(spec.venue_id)
        return tuple(seen)

    def _decide_verdict(
        self,
        *,
        net_edge_bps: Decimal,
        min_hurdle_bps: Decimal,
        strict_gt: bool = True,
        veto_reasons: Sequence[str],
        required_setup_venues: Sequence[str],
    ) -> str:
        if veto_reasons:
            return "VETOED"
        passes_hurdle = (net_edge_bps > min_hurdle_bps) if strict_gt else (net_edge_bps >= min_hurdle_bps)
        if not passes_hurdle:
            return "BELOW_COST_HURDLE"
        if required_setup_venues:
            return "WAIT_FOR_SETUP"
        return "ACTIONABLE_SHADOW"

    def _finalize_costs(self, breakdown: Mapping[str, Decimal]) -> tuple[Decimal, Mapping[str, Decimal]]:
        with localcontext(_CTX):
            quantized = {k: _q4(v) for k, v in breakdown.items()}
            total = _q4(sum(quantized.values(), _ZERO))
        return total, MappingProxyType(quantized)

    # 1. HL 1h vs CEX 8h Funding Schedule Mismatch (H5 + H6)
    def evaluate_hl_1h_vs_cex_8h_funding_mismatch(
        self,
        *,
        cex_venue: str = "binance",
        hl_hourly_rate_bps: Decimal | int | str,
        cex_settlement_rate_bps: Decimal | int | str,
        cex_interval_hours: int = 8,
        cex_settlements_crossed: int = 1,
        hl_hours_exposed: int = 1,
        hl_maker: bool = True,
        cex_maker: bool = True,
        slippage_bps_per_leg: Decimal | int | str = _D("1.0"),
        basis_haircut_bps: Decimal | int | str = _D("2.0"),
        settlement_drift_bps: Decimal | int | str = _D("0"),
        cycles_per_year: Decimal | int | str = _D("180"),
        min_net_bps: Decimal | int | str = _D("5.0"),
        tactic_tags: Iterable[str] = (),
        quote_ts_ms: int | None = None,
    ) -> EdgeOpportunityEvaluation:
        assert_legal_hard_line_1(tactic_tags=tactic_tags, context=EDGE_HL_1H_VS_CEX_8H)
        cex_spec = get_venue_spec(cex_venue)
        if cex_spec.venue_id not in ("binance", "bybit", "okx"):
            raise EdgeMatrixValidationError("INVALID_CEX_VENUE", f"cex_venue must be binance/bybit/okx, got {cex_venue!r}")
        ts = _check_freshness(self.now_ms if quote_ts_ms is None else quote_ts_ms, self.now_ms, self.max_quote_age_ms)
        interval_h = _require_int(cex_interval_hours, "cex_interval_hours", min_val=1, max_val=8)
        if interval_h not in (1, 4, 8):
            raise EdgeMatrixValidationError("INVALID_FUNDING_INTERVAL", f"cex_interval_hours must be 1, 4, or 8, got {interval_h}")
        crossed = _require_int(cex_settlements_crossed, "cex_settlements_crossed", min_val=1, max_val=24)
        hl_hrs = _require_int(hl_hours_exposed, "hl_hours_exposed", min_val=0, max_val=168)
        use_hl_maker = _require_bool(hl_maker, "hl_maker")
        use_cex_maker = _require_bool(cex_maker, "cex_maker")

        hl_rate = _require_decimal(hl_hourly_rate_bps, "hl_hourly_rate_bps", allow_negative=True)
        cex_rate = _require_decimal(cex_settlement_rate_bps, "cex_settlement_rate_bps", allow_negative=True)
        slip_leg = _require_decimal(slippage_bps_per_leg, "slippage_bps_per_leg", allow_negative=False)
        basis_cut = _require_decimal(basis_haircut_bps, "basis_haircut_bps", allow_negative=False)
        drift = _require_decimal(settlement_drift_bps, "settlement_drift_bps", allow_negative=True)
        cycles = _require_decimal(cycles_per_year, "cycles_per_year", allow_negative=False, allow_zero=False)
        hurdle = _require_decimal(min_net_bps, "min_net_bps", allow_negative=False)

        hl_spec = EXCHANGE_REFERENCE_MATRIX["hyperliquid"]
        vetoes: list[str] = []
        if hl_hrs == 0:
            vetoes.append("UNHEDGED_LEG_EXPOSURE")

        with localcontext(_CTX):
            funding_mismatch = abs(cex_rate * Decimal(crossed) - hl_rate * Decimal(hl_hrs))
            gross = _q4(funding_mismatch + drift)
            hl_fee_rt = _TWO * (hl_spec.maker_fee_bps if use_hl_maker else hl_spec.taker_fee_bps)
            cex_fee_rt = _TWO * (cex_spec.maker_fee_bps if use_cex_maker else cex_spec.taker_fee_bps)
            slip_total = _FOUR * slip_leg
            all_in, breakdown = self._finalize_costs({
                "hl_fee_rt_bps": hl_fee_rt,
                "cex_fee_rt_bps": cex_fee_rt,
                "slippage_4leg_bps": slip_total,
                "basis_haircut_bps": basis_cut,
            })
            net = _q4(gross - all_in)
            ann_net = _q2(net * cycles) if not vetoes else _ZERO

        venues = ("hyperliquid", cex_spec.venue_id)
        req_setup = self._required_setup(venues)
        verdict = self._decide_verdict(
            net_edge_bps=net,
            min_hurdle_bps=hurdle,
            veto_reasons=vetoes,
            required_setup_venues=req_setup,
        )
        return EdgeOpportunityEvaluation(
            edge_id=EDGE_HL_1H_VS_CEX_8H,
            edge_code="H5+H6",
            title="HL 1h Continuous vs CEX 8h/4h Discrete Funding Schedule Mismatch",
            venue_pair=venues,
            gross_edge_bps=gross,
            all_in_cost_bps=all_in,
            net_edge_bps=net,
            annualized_net_bps=ann_net,
            cost_breakdown_bps=breakdown,
            horizon_basis="PER_SETTLEMENT_BPS",
            capital_efficiency_tier="CROSS_MARGIN",
            required_setup_venues=req_setup,
            legal_hard_line_1_verified=True,
            verdict=verdict,
            veto_reasons=tuple(vetoes),
            breakeven_formula="|F_cex * N_settle - F_hl_1h * H_hl| + drift_h5 > 2*(f_hl + f_cex) + 4*slip + basis_haircut",
            as_of_ms=ts,
            notes=f"cex_interval={interval_h}h; hl_maker={use_hl_maker}; cex_maker={use_cex_maker}",
        )

    # 2. Maker-Only Funding Cap Snapback (H7 - ALO Maker Only per W28-C ablation!)
    def evaluate_maker_only_funding_cap_snapback(
        self,
        *,
        cex_venue: str = "binance",
        execution_mode: str = "ALO_MAKER",
        is_maker_only: bool = True,
        hl_last_hourly_funding_bps: Decimal | int | str,
        hl_prev_hourly_funding_bps: Decimal | int | str,
        residual_premium_bps: Decimal | int | str,
        convergence_capture_frac: Decimal | int | str = H7_DEFAULT_CAPTURE_FRAC,
        expected_funding_carry_bps: Decimal | int | str = _D("4.0"),
        hl_maker_fee_bps: Decimal | int | str = HL_PERP_MAKER_BP,
        cex_maker_fee_bps: Decimal | int | str = _D("2.0"),
        adverse_selection_bps: Decimal | int | str = _D("3.0"),
        reprice_latency_bps: Decimal | int | str = _D("1.0"),
        events_per_year: Decimal | int | str = _D("60"),
        min_net_bps: Decimal | int | str = _D("5.0"),
        tactic_tags: Iterable[str] = (),
        quote_ts_ms: int | None = None,
    ) -> EdgeOpportunityEvaluation:
        assert_legal_hard_line_1(tactic_tags=tactic_tags, context=EDGE_MAKER_H7_SNAPBACK)
        cex_spec = get_venue_spec(cex_venue)
        if cex_spec.venue_id not in ("binance", "bybit", "okx"):
            raise EdgeMatrixValidationError("INVALID_CEX_VENUE", f"cex_venue must be binance/bybit/okx, got {cex_venue!r}")
        ts = _check_freshness(self.now_ms if quote_ts_ms is None else quote_ts_ms, self.now_ms, self.max_quote_age_ms)
        mode_norm = _require_str(execution_mode, "execution_mode").upper()
        maker_flag = _require_bool(is_maker_only, "is_maker_only")

        last_f = _require_decimal(hl_last_hourly_funding_bps, "hl_last_hourly_funding_bps", allow_negative=True)
        prev_f = _require_decimal(hl_prev_hourly_funding_bps, "hl_prev_hourly_funding_bps", allow_negative=True)
        prem = _require_decimal(residual_premium_bps, "residual_premium_bps", allow_negative=True)
        cap_frac = _require_decimal(convergence_capture_frac, "convergence_capture_frac", min_val=_ZERO, max_val=_ONE)
        carry = _require_decimal(expected_funding_carry_bps, "expected_funding_carry_bps", allow_negative=True)
        hl_mf = _require_decimal(hl_maker_fee_bps, "hl_maker_fee_bps", allow_negative=True, min_val=_D("-5.0"))
        cex_mf = _require_decimal(cex_maker_fee_bps, "cex_maker_fee_bps", allow_negative=True, min_val=_D("-5.0"))
        adv_bps = _require_decimal(adverse_selection_bps, "adverse_selection_bps", allow_negative=False)
        reprice_bps = _require_decimal(reprice_latency_bps, "reprice_latency_bps", allow_negative=False)
        events_yr = _require_decimal(events_per_year, "events_per_year", allow_negative=False, allow_zero=False)
        hurdle = _require_decimal(min_net_bps, "min_net_bps", allow_negative=False)

        vetoes: list[str] = []
        # W28-C empirical ablation lock: daily taker H7 bled -2.89 Sharpe; ALO maker-only mandatory!
        if mode_norm != "ALO_MAKER" or not maker_flag:
            vetoes.append("H7_TAKER_FORBIDDEN_W28C_ABLATION")
        # Cap-pin accelerating guard (>= 90% of HL 50 bp/h cap and non-declining)
        if abs(last_f) >= HL_CAP_PIN_THRESHOLD_BPS and abs(last_f) >= abs(prev_f):
            vetoes.append("H7_WAIT_FOR_CAP_RELEASE")
        if abs(prem) < H7_MIN_RESIDUAL_PREMIUM_BPS:
            vetoes.append("H7_INSUFFICIENT_DISLOCATION")

        with localcontext(_CTX):
            # If taker mode was supplied, price true 4-leg taker cost transparently even while vetoed
            is_taker = (mode_norm != "ALO_MAKER" or not maker_flag)
            hl_fee_side = HL_PERP_TAKER_BP if is_taker else hl_mf
            cex_fee_side = cex_spec.taker_fee_bps if is_taker else cex_mf
            hl_rebate = _TWO * max(_ZERO, -hl_fee_side)
            cex_rebate = _TWO * max(_ZERO, -cex_fee_side)
            hl_fee_cost = _TWO * max(_ZERO, hl_fee_side)
            cex_fee_cost = _TWO * max(_ZERO, cex_fee_side)
            extra_taker_slip = _D("12.0") if is_taker else _ZERO

            gross = _q4(abs(prem) * cap_frac + carry + hl_rebate + cex_rebate)
            all_in, breakdown = self._finalize_costs({
                "hl_fee_rt_bps": hl_fee_cost,
                "cex_fee_rt_bps": cex_fee_cost,
                "adverse_selection_bps": adv_bps + extra_taker_slip,
                "reprice_latency_bps": reprice_bps,
            })
            net = _q4(gross - all_in)
            ann_net = _q2(net * events_yr) if not vetoes else _ZERO

        venues = ("hyperliquid", cex_spec.venue_id)
        req_setup = self._required_setup(venues)
        verdict = self._decide_verdict(
            net_edge_bps=net,
            min_hurdle_bps=hurdle,
            veto_reasons=vetoes,
            required_setup_venues=req_setup,
        )
        return EdgeOpportunityEvaluation(
            edge_id=EDGE_MAKER_H7_SNAPBACK,
            edge_code="H7_ALO_MAKER",
            title="ALO Maker-Only Funding-Cap Snapback (W28-C Taker Bleed Guarded)",
            venue_pair=venues,
            gross_edge_bps=gross,
            all_in_cost_bps=all_in,
            net_edge_bps=net,
            annualized_net_bps=ann_net,
            cost_breakdown_bps=breakdown,
            horizon_basis="PER_TRADE_BPS",
            capital_efficiency_tier="CROSS_MARGIN",
            required_setup_venues=req_setup,
            legal_hard_line_1_verified=True,
            verdict=verdict,
            veto_reasons=tuple(vetoes),
            breakeven_formula=(
                "ALO_MAKER only & |F_last|<45bp/h releasing & |prem|>=25bp: "
                "0.60*|prem| + carry > 2*(f_hl_maker + f_cex_maker) + adverse + reprice"
            ),
            as_of_ms=ts,
            notes="Honors W28-C ablation (-2.89 solo taker Sharpe): taker execution permanently vetoed",
        )

    # 3. HL Cancel-Priority vs Binance Lead-Lag (C243 + H3)
    def evaluate_hl_cancel_priority_vs_binance_lead_lag(
        self,
        *,
        quoted_half_spread_bps: Decimal | int | str,
        lead_lag_alpha_bps: Decimal | int | str,
        hl_maker_fee_bps: Decimal | int | str = HL_PERP_MAKER_BP,
        raw_toxic_adverse_bps: Decimal | int | str = _D("5.5"),
        cancel_priority_shield_frac: Decimal | int | str = _D("0.75"),
        tokyo_rtt_ms: Decimal | int | str = _D("8.0"),
        inventory_hedge_cost_bps: Decimal | int | str = _D("1.0"),
        is_two_sided_post_only: bool = True,
        no_wash_self_match: bool = True,
        annual_turnover_turns: Decimal | int | str = _D("400"),
        min_net_bps: Decimal | int | str = _D("0.5"),
        tactic_tags: Iterable[str] = (),
        quote_ts_ms: int | None = None,
    ) -> EdgeOpportunityEvaluation:
        assert_legal_hard_line_1(
            tactic_tags=tactic_tags,
            no_wash_self_match=no_wash_self_match,
            context=EDGE_HL_CANCEL_PRIORITY_LEAD_LAG,
        )
        ts = _check_freshness(self.now_ms if quote_ts_ms is None else quote_ts_ms, self.now_ms, self.max_quote_age_ms)
        post_only = _require_bool(is_two_sided_post_only, "is_two_sided_post_only")

        half_spd = _require_decimal(quoted_half_spread_bps, "quoted_half_spread_bps", allow_negative=False)
        lead_alpha = _require_decimal(lead_lag_alpha_bps, "lead_lag_alpha_bps", allow_negative=False)
        hl_mf = _require_decimal(hl_maker_fee_bps, "hl_maker_fee_bps", allow_negative=True, min_val=_D("-5.0"))
        toxic = _require_decimal(raw_toxic_adverse_bps, "raw_toxic_adverse_bps", allow_negative=False)
        shield = _require_decimal(cancel_priority_shield_frac, "cancel_priority_shield_frac", min_val=_ZERO, max_val=_D("0.90"))
        rtt = _require_decimal(tokyo_rtt_ms, "tokyo_rtt_ms", allow_negative=False, allow_zero=False)
        inv_cost = _require_decimal(inventory_hedge_cost_bps, "inventory_hedge_cost_bps", allow_negative=False)
        turns = _require_decimal(annual_turnover_turns, "annual_turnover_turns", allow_negative=False, allow_zero=False)
        hurdle = _require_decimal(min_net_bps, "min_net_bps", allow_negative=False)

        vetoes: list[str] = []
        if not post_only:
            vetoes.append("H3_MUST_BE_TWO_SIDED_POST_ONLY")
        if rtt > MAX_CANCEL_PRIORITY_RTT_MS:
            vetoes.append("LATENCY_EXCEEDS_CANCEL_PRIORITY_WINDOW")

        with localcontext(_CTX):
            effective_shield = _ZERO if rtt > MAX_CANCEL_PRIORITY_RTT_MS else shield
            residual_adverse = toxic * (_ONE - effective_shield)
            rebate_income = max(_ZERO, -hl_mf)
            fee_cost = max(_ZERO, hl_mf)
            gross = _q4(half_spd + lead_alpha + rebate_income)
            all_in, breakdown = self._finalize_costs({
                "hl_maker_fee_bps": fee_cost,
                "residual_toxic_adverse_bps": residual_adverse,
                "inventory_hedge_cost_bps": inv_cost,
            })
            net = _q4(gross - all_in)
            ann_net = _q2(net * turns) if not vetoes else _ZERO

        venues = ("hyperliquid", "binance")
        req_setup = self._required_setup(venues)
        verdict = self._decide_verdict(
            net_edge_bps=net,
            min_hurdle_bps=hurdle,
            veto_reasons=vetoes,
            required_setup_venues=req_setup,
        )
        return EdgeOpportunityEvaluation(
            edge_id=EDGE_HL_CANCEL_PRIORITY_LEAD_LAG,
            edge_code="C243+H3",
            title="HL Same-Block Cancel-Priority Maker vs Binance Lead-Lag",
            venue_pair=venues,
            gross_edge_bps=gross,
            all_in_cost_bps=all_in,
            net_edge_bps=net,
            annualized_net_bps=ann_net,
            cost_breakdown_bps=breakdown,
            horizon_basis="PER_TRADE_BPS",
            capital_efficiency_tier="CROSS_MARGIN",
            required_setup_venues=req_setup,
            legal_hard_line_1_verified=True,
            verdict=verdict,
            veto_reasons=tuple(vetoes),
            breakeven_formula=(
                "RTT<=40ms (Tokyo): half_spread + lead_lag + rebate > "
                "max(0, f_maker) + toxic*(1 - cancel_shield) + inv_hedge"
            ),
            as_of_ms=ts,
            notes=f"tokyo_rtt_ms={_dec_str(rtt, 2)}; genuine two-sided ALO quoting (no wash/self-match)",
        )

    # 4. HIP-3 Growth Mode (90% Discount) + Spot 2x Fee-Tier Farm
    def evaluate_hip3_growth_mode_and_spot_2x_fee_tier(
        self,
        *,
        hip3_growth_mode_enabled: bool = True,
        use_maker_on_hip3: bool = True,
        perp_14d_volume_usd: Decimal | int | str = _D("40000000"),
        spot_14d_volume_usd: Decimal | int | str = _D("250000000"),
        spot_basis_amortized_cost_bps: Decimal | int | str = _D("0.40"),
        annual_turnover_turns: Decimal | int | str = _D("240"),
        genuine_economic_flow: bool = True,
        min_net_bps: Decimal | int | str = _D("0.5"),
        tactic_tags: Iterable[str] = (),
        quote_ts_ms: int | None = None,
        spot_leg_ledger: Iterable[Mapping[str, Any]] | None = None,
        registered_hedged_legs: Iterable[str] = (),
    ) -> EdgeOpportunityEvaluation:
        """genuine_economic_flow=False still raises, but True is no longer trusted (W62 A6): the spot volume that earns the 2x
        fee-tier credit is min(spot_14d_volume_usd, ledger-verified spot volume of registered hedged legs whose own net P&L
        covers their share of the credit). With no ledger, spot volume counts zero."""
        assert_legal_hard_line_1(
            tactic_tags=tactic_tags,
            genuine_economic_flow=genuine_economic_flow,
            context=EDGE_HIP3_GROWTH_SPOT_2X,
        )
        ts = _check_freshness(self.now_ms if quote_ts_ms is None else quote_ts_ms, self.now_ms, self.max_quote_age_ms)
        growth_on = _require_bool(hip3_growth_mode_enabled, "hip3_growth_mode_enabled")
        use_maker = _require_bool(use_maker_on_hip3, "use_maker_on_hip3")

        perp_vol = _require_decimal(perp_14d_volume_usd, "perp_14d_volume_usd", allow_negative=False)
        spot_vol = _require_decimal(spot_14d_volume_usd, "spot_14d_volume_usd", allow_negative=False)
        spot_cost = _require_decimal(spot_basis_amortized_cost_bps, "spot_basis_amortized_cost_bps", allow_negative=False)
        turns = _require_decimal(annual_turnover_turns, "annual_turnover_turns", allow_negative=False, allow_zero=False)
        hurdle = _require_decimal(min_net_bps, "min_net_bps", allow_negative=False)
        ledger = derive_hedged_spot_legs(spot_leg_ledger, registered_hedged_legs)
        verified = ledger_verified_spot_volume(perp_vol, ledger["legs"])
        declared_spot_vol = spot_vol
        spot_vol = min(declared_spot_vol, verified["spot_usd"])

        with localcontext(_CTX):
            effective_vol = perp_vol + _TWO * spot_vol
            target_maker_bp = _hl_fee_tier_maker_bps(effective_vol)
            tier_gain_bp = HL_PERP_MAKER_BP - target_maker_bp
            if use_maker:
                hip3_eff_fee = HL_HIP3_GROWTH_MAKER_BP if growth_on else HL_HIP3_STANDARD_MAKER_BP
                hip3_saving = (HL_HIP3_STANDARD_MAKER_BP - HL_HIP3_GROWTH_MAKER_BP) if growth_on else _ZERO
            else:
                hip3_eff_fee = HL_HIP3_GROWTH_TAKER_BP if growth_on else HL_HIP3_STANDARD_TAKER_BP
                hip3_saving = (HL_HIP3_STANDARD_TAKER_BP - HL_HIP3_GROWTH_TAKER_BP) if growth_on else _ZERO

            gross = _q4(hip3_saving + tier_gain_bp)
            all_in, breakdown = self._finalize_costs({
                "hip3_effective_fee_bps": hip3_eff_fee,
                "spot_basis_amortized_cost_bps": spot_cost,
            })
            net = _q4(gross - all_in)
            ann_net = _q2(net * turns)

        venues = ("hyperliquid",)
        req_setup = self._required_setup(venues)
        verdict = self._decide_verdict(
            net_edge_bps=net,
            min_hurdle_bps=hurdle,
            veto_reasons=(),
            required_setup_venues=req_setup,
        )
        return EdgeOpportunityEvaluation(
            edge_id=EDGE_HIP3_GROWTH_SPOT_2X,
            edge_code="HIP3_GROWTH+SPOT_2X",
            title="HIP-3 Growth Mode (90% Discount) & Spot 2x Fee-Tier Multiplier",
            venue_pair=venues,
            gross_edge_bps=gross,
            all_in_cost_bps=all_in,
            net_edge_bps=net,
            annualized_net_bps=ann_net,
            cost_breakdown_bps=breakdown,
            horizon_basis="PER_TRADE_BPS",
            capital_efficiency_tier="STACKED_COLLATERAL",
            required_setup_venues=req_setup,
            legal_hard_line_1_verified=True,
            verdict=verdict,
            veto_reasons=(),
            breakeven_formula=(
                "hip3_90pct_discount + (base_1.5bp - tier_maker(V_perp + 2*V_spot)) > "
                "hip3_effective_fee + genuine_spot_hedge_cost"
            ),
            as_of_ms=ts,
            notes=(
                f"effective_14d_vol_usd={_dec_str(effective_vol, 2)}; "
                f"target_maker_bps={_dec_str(target_maker_bp, 4)}; growth_mode={growth_on}; "
                f"declared_spot_usd={_dec_str(declared_spot_vol, 2)}; "
                f"ledger_verified_spot_usd={_dec_str(verified['spot_usd'], 2)}; "
                f"unregistered_spot_usd={_dec_str(ledger['unregistered_spot_usd'], 2)}; "
                f"refused_legs={','.join(verified['refused_legs']) or 'none'}"
            ),
        )

    # 5. SPX / Deribit Box Spread to Carry Financing Spread (R1 + R2 + R3 > 200 bp net gate!)
    def evaluate_spx_deribit_box_to_carry_financing(
        self,
        *,
        box_venue: str = "ibkr",
        deploy_venue: str = "hyperliquid",
        exercise_style: str = "EUROPEAN",
        box_implied_rate_bps: Decimal | int | str,
        tbill_benchmark_bps: Decimal | int | str = _D("430.0"),
        target_carry_yield_bps: Decimal | int | str,
        box_4leg_crossing_bps: Decimal | int | str = _D("25.0"),
        option_commission_bps: Decimal | int | str = _D("10.0"),
        collateral_haircut_bps: Decimal | int | str = _D("40.0"),
        borrowed_to_equity_ratio: Decimal | int | str = _D("0.40"),
        offshore_equity_frac: Decimal | int | str = _D("0.15"),
        tactic_tags: Iterable[str] = (),
        quote_ts_ms: int | None = None,
    ) -> EdgeOpportunityEvaluation:
        assert_legal_hard_line_1(tactic_tags=tactic_tags, context=EDGE_SPX_DERIBIT_BOX_CARRY)
        b_spec = get_venue_spec(box_venue)
        d_spec = get_venue_spec(deploy_venue)
        if b_spec.venue_id not in ("ibkr", "deribit"):
            raise EdgeMatrixValidationError("INVALID_BOX_VENUE", f"box_venue must be ibkr or deribit, got {box_venue!r}")
        ts = _check_freshness(self.now_ms if quote_ts_ms is None else quote_ts_ms, self.now_ms, self.max_quote_age_ms)
        style = _require_str(exercise_style, "exercise_style").upper()

        box_rate = _require_decimal(box_implied_rate_bps, "box_implied_rate_bps", allow_negative=False)
        tbill = _require_decimal(tbill_benchmark_bps, "tbill_benchmark_bps", allow_negative=False)
        carry_y = _require_decimal(target_carry_yield_bps, "target_carry_yield_bps", allow_negative=True)
        cross_bps = _require_decimal(box_4leg_crossing_bps, "box_4leg_crossing_bps", allow_negative=False)
        comm_bps = _require_decimal(option_commission_bps, "option_commission_bps", allow_negative=False)
        haircut = _require_decimal(collateral_haircut_bps, "collateral_haircut_bps", allow_negative=False)
        lev = _require_decimal(borrowed_to_equity_ratio, "borrowed_to_equity_ratio", allow_negative=False)
        offshore = _require_decimal(offshore_equity_frac, "offshore_equity_frac", allow_negative=False)

        with localcontext(_CTX):
            box_stress_bp = _q4(box_rate - tbill)
            gross = _q4(carry_y - box_rate)
            all_in, breakdown = self._finalize_costs({
                "box_4leg_crossing_bps": cross_bps,
                "option_commission_bps": comm_bps,
                "collateral_haircut_bps": haircut,
            })
            net = _q4(gross - all_in)

        vetoes: list[str] = []
        if style != "EUROPEAN":
            vetoes.append("AMERICAN_OPTION_ASSIGNMENT_RISK")
        if box_stress_bp >= BOX_STRESS_THRESHOLD_BPS:
            vetoes.append("BOX_STRESS_DELEVERAGE_ACTIVE")
        if lev > R3_MAX_BORROW_TO_EQUITY:
            vetoes.append("R3_BORROW_EXCEEDS_50PCT_EQUITY_CAP")
        if b_spec.venue_id == "deribit" and offshore > DERIBIT_OFFSHORE_EQUITY_CAP:
            vetoes.append("DERIBIT_OFFSHORE_EQUITY_CAP_EXCEEDED")
        if net <= R2_MIN_NET_SPREAD_BPS:
            vetoes.append("R2_NET_SPREAD_AT_OR_BELOW_200BP_GATE")

        venues = (b_spec.venue_id, d_spec.venue_id)
        req_setup = self._required_setup(venues)
        verdict = self._decide_verdict(
            net_edge_bps=net,
            min_hurdle_bps=R2_MIN_NET_SPREAD_BPS,
            strict_gt=True,
            veto_reasons=vetoes,
            required_setup_venues=req_setup,
        )
        return EdgeOpportunityEvaluation(
            edge_id=EDGE_SPX_DERIBIT_BOX_CARRY,
            edge_code="R1+R2+R3",
            title="European SPX / Deribit Box-Spread to Carry Financing Spread (>200 bp Gate)",
            venue_pair=venues,
            gross_edge_bps=gross,
            all_in_cost_bps=all_in,
            net_edge_bps=net,
            annualized_net_bps=_q2(net) if not vetoes else _ZERO,
            cost_breakdown_bps=breakdown,
            horizon_basis="ANNUALIZED_BPS",
            capital_efficiency_tier="STACKED_COLLATERAL",
            required_setup_venues=req_setup,
            legal_hard_line_1_verified=True,
            verdict=verdict,
            veto_reasons=tuple(vetoes),
            breakeven_formula=(
                "EUROPEAN only & box_stress<100bp & borrow<=50% eq: "
                "(carry_apr - box_apr) - (4leg_cross + comm + haircut) > 200 bp/yr"
            ),
            as_of_ms=ts,
            notes=f"box_stress_over_tbill_bps={_dec_str(box_stress_bp, 2)}; borrow_ratio={_dec_str(lev, 4)}",
        )

    # 6. Deribit Friday 08:00 UTC Gamma Pin & Wing-Hedged VRP vs HL Perp (H12 + vol_premium)
    def evaluate_deribit_friday_gamma_pin_and_wing_vrp(
        self,
        *,
        vrp_spread_bps: Decimal | int | str,
        gamma_pin_pull_bps: Decimal | int | str,
        option_premium_bps: Decimal | int | str = _D("80.0"),
        wing_hedge_cost_bps: Decimal | int | str = _D("14.0"),
        hl_perp_hedge_fee_bps: Decimal | int | str = _D("3.0"),
        slippage_bps: Decimal | int | str = _D("3.0"),
        wing_hedge_attached: bool = True,
        btc_above_ma200: bool = True,
        box_stress_bps: Decimal | int | str = _D("35.0"),
        hours_to_friday_0800_utc: int = 12,
        expiries_per_year: Decimal | int | str = _D("52"),
        min_net_bps: Decimal | int | str = _D("5.0"),
        tactic_tags: Iterable[str] = (),
        quote_ts_ms: int | None = None,
    ) -> EdgeOpportunityEvaluation:
        assert_legal_hard_line_1(tactic_tags=tactic_tags, context=EDGE_DERIBIT_GAMMA_PIN_VRP)
        ts = _check_freshness(self.now_ms if quote_ts_ms is None else quote_ts_ms, self.now_ms, self.max_quote_age_ms)
        wing_ok = _require_bool(wing_hedge_attached, "wing_hedge_attached")
        trend_ok = _require_bool(btc_above_ma200, "btc_above_ma200")
        hrs_exp = _require_int(hours_to_friday_0800_utc, "hours_to_friday_0800_utc", min_val=1, max_val=168)

        vrp = _require_decimal(vrp_spread_bps, "vrp_spread_bps", allow_negative=True)
        pin_pull = _require_decimal(gamma_pin_pull_bps, "gamma_pin_pull_bps", allow_negative=False)
        opt_prem = _require_decimal(option_premium_bps, "option_premium_bps", allow_negative=False, allow_zero=False)
        wing_cost = _require_decimal(wing_hedge_cost_bps, "wing_hedge_cost_bps", allow_negative=False)
        hl_hedge = _require_decimal(hl_perp_hedge_fee_bps, "hl_perp_hedge_fee_bps", allow_negative=False)
        slip = _require_decimal(slippage_bps, "slippage_bps", allow_negative=False)
        stress = _require_decimal(box_stress_bps, "box_stress_bps", allow_negative=False)
        exp_yr = _require_decimal(expiries_per_year, "expiries_per_year", allow_negative=False, allow_zero=False)
        hurdle = _require_decimal(min_net_bps, "min_net_bps", allow_negative=False)

        vetoes: list[str] = []
        if not wing_ok:
            vetoes.append("UNHEDGED_SHORT_VOL_FORBIDDEN")
        if not trend_ok or stress >= BOX_STRESS_THRESHOLD_BPS:
            vetoes.append("VOL_REGIME_GATE_BLOCKED")

        with localcontext(_CTX):
            # Verified Deribit option fee schedule: min(3.0 bp of underlying, 12.5% of option premium)
            deribit_opt_fee = min(DERIBIT_OPT_UNDERLYING_FEE_BP, opt_prem * DERIBIT_OPT_PREMIUM_CAP_FRAC)
            gross = _q4(vrp + pin_pull)
            all_in, breakdown = self._finalize_costs({
                "wing_hedge_cost_bps": wing_cost,
                "deribit_option_fee_bps": deribit_opt_fee,
                "hl_perp_hedge_fee_bps": hl_hedge,
                "slippage_bps": slip,
            })
            net = _q4(gross - all_in)
            ann_net = _q2(net * exp_yr) if not vetoes else _ZERO

        venues = ("deribit", "hyperliquid")
        req_setup = self._required_setup(venues)
        verdict = self._decide_verdict(
            net_edge_bps=net,
            min_hurdle_bps=hurdle,
            veto_reasons=vetoes,
            required_setup_venues=req_setup,
        )
        return EdgeOpportunityEvaluation(
            edge_id=EDGE_DERIBIT_GAMMA_PIN_VRP,
            edge_code="H12+VOL_PREMIUM",
            title="Deribit Friday 08:00 UTC Gamma Pin & Wing-Hedged VRP vs HL Perp",
            venue_pair=venues,
            gross_edge_bps=gross,
            all_in_cost_bps=all_in,
            net_edge_bps=net,
            annualized_net_bps=ann_net,
            cost_breakdown_bps=breakdown,
            horizon_basis="PER_EXPIRY_BPS",
            capital_efficiency_tier="CROSS_MARGIN",
            required_setup_venues=req_setup,
            legal_hard_line_1_verified=True,
            verdict=verdict,
            veto_reasons=tuple(vetoes),
            breakeven_formula=(
                "wing_hedge=True & BTC>=MA200 & box_stress<100bp: "
                "vrp_bps + gamma_pin_bps > wing_cost + min(3bp, 12.5%*prem) + hl_hedge + slip"
            ),
            as_of_ms=ts,
            notes=f"hours_to_friday_0800_utc={hrs_exp}; wing_hedge_attached={wing_ok}",
        )

    # 7. HL xyz: 24/7 Overnight & Unfiltered Weekend Fade vs Closed US Cash (S1 + weekend_fade)
    def evaluate_hl_xyz_24_7_overnight_weekend(
        self,
        *,
        strategy_mode: str = "WEEKEND_FADE_UNFILTERED",
        weekend_move_bps: Decimal | int | str = _D("180.0"),
        expected_reversion_frac: Decimal | int | str = _D("0.35"),
        overnight_drift_bps: Decimal | int | str = _D("18.0"),
        growth_mode_enabled: bool = True,
        use_maker: bool = False,
        slippage_tier: str = "TOP_10",
        funding_cost_bps: Decimal | int | str = _D("1.2"),
        mt5_account_mode: str | None = None,
        mt5_server_name: str | None = None,
        events_per_year: Decimal | int | str = _D("46"),
        min_net_bps: Decimal | int | str = _D("5.0"),
        tactic_tags: Iterable[str] = (),
        quote_ts_ms: int | None = None,
    ) -> EdgeOpportunityEvaluation:
        assert_legal_hard_line_1(tactic_tags=tactic_tags, context=EDGE_HL_XYZ_OVERNIGHT_WEEKEND)
        if mt5_account_mode is not None:
            assert_mt5_demo_only(mt5_account_mode, server_name=mt5_server_name)
        ts = _check_freshness(self.now_ms if quote_ts_ms is None else quote_ts_ms, self.now_ms, self.max_quote_age_ms)
        mode = _require_str(strategy_mode, "strategy_mode").upper()
        if mode not in ("WEEKEND_FADE_UNFILTERED", "S1_OVERNIGHT_TUG_OF_WAR"):
            raise EdgeMatrixValidationError("INVALID_XYZ_STRATEGY_MODE", f"Unsupported strategy_mode {strategy_mode!r}")
        growth_on = _require_bool(growth_mode_enabled, "growth_mode_enabled")
        maker_flag = _require_bool(use_maker, "use_maker")

        wk_move = _require_decimal(weekend_move_bps, "weekend_move_bps", allow_negative=True)
        rev_frac = _require_decimal(expected_reversion_frac, "expected_reversion_frac", min_val=_ZERO, max_val=_ONE)
        on_drift = _require_decimal(overnight_drift_bps, "overnight_drift_bps", allow_negative=True)
        funding = _require_decimal(funding_cost_bps, "funding_cost_bps", allow_negative=True)
        slip_bp = _xyz_slippage_bp(slippage_tier)
        events_yr = _require_decimal(events_per_year, "events_per_year", allow_negative=False, allow_zero=False)
        hurdle = _require_decimal(min_net_bps, "min_net_bps", allow_negative=False)

        vetoes: list[str] = []
        if mode == "WEEKEND_FADE_UNFILTERED" and abs(wk_move) < _HUNDRED:
            vetoes.append("WEEKEND_MOVE_BELOW_100BP_ENTRY_THRESHOLD")

        with localcontext(_CTX):
            if growth_on:
                fee_side = HL_HIP3_GROWTH_MAKER_BP if maker_flag else HL_HIP3_GROWTH_TAKER_BP
            else:
                fee_side = HL_HIP3_STANDARD_MAKER_BP if maker_flag else HL_HIP3_STANDARD_TAKER_BP
            slip_mult = _THREE if mode == "WEEKEND_FADE_UNFILTERED" else _TWO
            base_gross = (abs(wk_move) * rev_frac) if mode == "WEEKEND_FADE_UNFILTERED" else on_drift
            funding_earned = max(_ZERO, -funding)
            funding_paid = max(_ZERO, funding)
            gross = _q4(base_gross + funding_earned)
            all_in, breakdown = self._finalize_costs({
                "xyz_fee_rt_bps": _TWO * fee_side,
                "xyz_slippage_total_bps": slip_mult * slip_bp,
                "xyz_funding_paid_bps": funding_paid,
            })
            net = _q4(gross - all_in)
            ann_net = _q2(net * events_yr) if not vetoes else _ZERO

        venues: tuple[str, ...] = ("hyperliquid",) if mt5_account_mode is None else ("hyperliquid", "icmarkets_mt5_demo")
        req_setup = self._required_setup(venues)
        verdict = self._decide_verdict(
            net_edge_bps=net,
            min_hurdle_bps=hurdle,
            veto_reasons=vetoes,
            required_setup_venues=req_setup,
        )
        return EdgeOpportunityEvaluation(
            edge_id=EDGE_HL_XYZ_OVERNIGHT_WEEKEND,
            edge_code="S1+WEEKEND_FADE",
            title="HL xyz: 24/7 Overnight & Unfiltered Weekend Fade vs Closed US Cash",
            venue_pair=venues,
            gross_edge_bps=gross,
            all_in_cost_bps=all_in,
            net_edge_bps=net,
            annualized_net_bps=ann_net,
            cost_breakdown_bps=breakdown,
            horizon_basis="PER_WEEKEND_BPS" if mode == "WEEKEND_FADE_UNFILTERED" else "PER_TRADE_BPS",
            capital_efficiency_tier="DIRECTIONAL",
            required_setup_venues=req_setup,
            legal_hard_line_1_verified=True,
            verdict=verdict,
            veto_reasons=tuple(vetoes),
            breakeven_formula=(
                "Unfiltered weekend_fade (W28-C) / S1 overnight: "
                "reversion_or_drift > 2*fee_xyz + (3x_wknd|2x_on)*slip + funding"
            ),
            as_of_ms=ts,
            notes=f"mode={mode}; growth_mode={growth_on}; slippage_tier={slippage_tier.upper()}",
        )

    # 8. Upbit Kimchi Premium & CEX Listing Pop Bridge (H13 + M8)
    def evaluate_upbit_kimchi_and_cex_listing_pop(
        self,
        *,
        catalyst_mode: str = "M8_LISTING_POP",
        listing_venue: str = "upbit",
        hedge_venue: str = "hyperliquid",
        gross_dislocation_bps: Decimal | int | str,
        reaction_delay_ms: int = 2_500,
        max_reaction_delay_ms: int = 15_000,
        latency_decay_bps_per_sec: Decimal | int | str = _D("8.0"),
        fx_krw_conversion_bps: Decimal | int | str = _D("12.0"),
        slippage_bps: Decimal | int | str = _D("15.0"),
        events_per_year: Decimal | int | str = _D("24"),
        min_net_bps: Decimal | int | str = _D("15.0"),
        source_visibility: str = "PUBLIC_OFFICIAL",
        is_publicly_verifiable: bool = True,
        tactic_tags: Iterable[str] = (),
        quote_ts_ms: int | None = None,
    ) -> EdgeOpportunityEvaluation:
        assert_legal_hard_line_1(
            tactic_tags=tactic_tags,
            source_visibility=source_visibility,
            is_publicly_verifiable=is_publicly_verifiable,
            context=EDGE_UPBIT_KIMCHI_LISTING_POP,
        )
        l_spec = get_venue_spec(listing_venue)
        h_spec = get_venue_spec(hedge_venue)
        if l_spec.venue_id not in ("upbit", "binance", "coinbase"):
            raise EdgeMatrixValidationError("INVALID_LISTING_VENUE", f"listing_venue must be upbit/binance/coinbase, got {listing_venue!r}")
        ts = _check_freshness(self.now_ms if quote_ts_ms is None else quote_ts_ms, self.now_ms, self.max_quote_age_ms)
        mode = _require_str(catalyst_mode, "catalyst_mode").upper()
        if mode not in ("M8_LISTING_POP", "H13_KIMCHI_PREMIUM"):
            raise EdgeMatrixValidationError("INVALID_CATALYST_MODE", f"Unsupported catalyst_mode {catalyst_mode!r}")

        delay_ms = _require_int(reaction_delay_ms, "reaction_delay_ms", min_val=0, max_val=300_000)
        max_delay_ms = _require_int(max_reaction_delay_ms, "max_reaction_delay_ms", min_val=100, max_val=300_000)
        gross_dis = _require_decimal(gross_dislocation_bps, "gross_dislocation_bps", allow_negative=False)
        decay_sec = _require_decimal(latency_decay_bps_per_sec, "latency_decay_bps_per_sec", allow_negative=False)
        fx_cost = _require_decimal(fx_krw_conversion_bps, "fx_krw_conversion_bps", allow_negative=False)
        slip = _require_decimal(slippage_bps, "slippage_bps", allow_negative=False)
        events_yr = _require_decimal(events_per_year, "events_per_year", allow_negative=False, allow_zero=False)
        hurdle = _require_decimal(min_net_bps, "min_net_bps", allow_negative=False)

        vetoes: list[str] = []
        if mode == "M8_LISTING_POP" and delay_ms > max_delay_ms:
            vetoes.append("LISTING_REACTION_TOO_SLOW")

        with localcontext(_CTX):
            delay_decay = decay_sec * (Decimal(delay_ms) / _D("1000")) if mode == "M8_LISTING_POP" else _ZERO
            exec_fees = _TWO * h_spec.taker_fee_bps if mode == "M8_LISTING_POP" else (l_spec.taker_fee_bps + h_spec.taker_fee_bps)
            fx_applied = fx_cost if (l_spec.venue_id == "upbit" and mode == "H13_KIMCHI_PREMIUM") else _ZERO
            gross = _q4(gross_dis)
            all_in, breakdown = self._finalize_costs({
                "trading_fees_bps": exec_fees,
                "slippage_bps": slip,
                "reaction_latency_decay_bps": delay_decay,
                "fx_krw_conversion_bps": fx_applied,
            })
            net = _q4(gross - all_in)
            ann_net = _q2(net * events_yr) if not vetoes else _ZERO

        venues = (l_spec.venue_id, h_spec.venue_id)
        req_setup = self._required_setup(venues)
        tier = "CROSS_MARGIN" if mode == "H13_KIMCHI_PREMIUM" else "DIRECTIONAL"
        verdict = self._decide_verdict(
            net_edge_bps=net,
            min_hurdle_bps=hurdle,
            veto_reasons=vetoes,
            required_setup_venues=req_setup,
        )
        return EdgeOpportunityEvaluation(
            edge_id=EDGE_UPBIT_KIMCHI_LISTING_POP,
            edge_code="H13+M8",
            title="Upbit KRW Kimchi Premium & Official CEX Listing Pop Bridge",
            venue_pair=venues,
            gross_edge_bps=gross,
            all_in_cost_bps=all_in,
            net_edge_bps=net,
            annualized_net_bps=ann_net,
            cost_breakdown_bps=breakdown,
            horizon_basis="PER_TRADE_BPS",
            capital_efficiency_tier=tier,
            required_setup_venues=req_setup,
            legal_hard_line_1_verified=True,
            verdict=verdict,
            veto_reasons=tuple(vetoes),
            breakeven_formula=(
                "PUBLIC_OFFICIAL announcement only: gross_pop_or_kimchi > fees + slip + latency_decay + fx_krw"
            ),
            as_of_ms=ts,
            notes=f"mode={mode}; reaction_delay_ms={delay_ms}",
        )

    # 9. CEX Spot Delist Forced-Sell vs Active HL Perp (H10)
    def evaluate_cex_spot_delist_vs_hl_perp(
        self,
        *,
        delisting_cex: str = "binance",
        delist_market_type: str = "SPOT",
        hl_perp_still_active: bool = True,
        expected_forced_sell_drop_bps: Decimal | int | str,
        hl_short_funding_rate_bps_hr: Decimal | int | str = _D("-4.0"),
        hold_hours: int = 24,
        slippage_bps: Decimal | int | str = _D("12.0"),
        squeeze_stop_buffer_bps: Decimal | int | str = _D("20.0"),
        events_per_year: Decimal | int | str = _D("18"),
        min_net_bps: Decimal | int | str = _D("15.0"),
        source_visibility: str = "PUBLIC_OFFICIAL",
        is_publicly_verifiable: bool = True,
        tactic_tags: Iterable[str] = (),
        quote_ts_ms: int | None = None,
    ) -> EdgeOpportunityEvaluation:
        assert_legal_hard_line_1(
            tactic_tags=tactic_tags,
            source_visibility=source_visibility,
            is_publicly_verifiable=is_publicly_verifiable,
            context=EDGE_CEX_SPOT_DELIST_VS_HL,
        )
        cex_spec = get_venue_spec(delisting_cex)
        if cex_spec.venue_id not in ("binance", "okx", "bybit", "coinbase"):
            raise EdgeMatrixValidationError("INVALID_DELIST_CEX", f"delisting_cex must be binance/okx/bybit/coinbase, got {delisting_cex!r}")
        ts = _check_freshness(self.now_ms if quote_ts_ms is None else quote_ts_ms, self.now_ms, self.max_quote_age_ms)
        mkt_type = _require_str(delist_market_type, "delist_market_type").upper()
        perp_active = _require_bool(hl_perp_still_active, "hl_perp_still_active")
        hrs = _require_int(hold_hours, "hold_hours", min_val=1, max_val=336)

        drop_bps = _require_decimal(expected_forced_sell_drop_bps, "expected_forced_sell_drop_bps", allow_negative=False)
        fund_hr = _require_decimal(hl_short_funding_rate_bps_hr, "hl_short_funding_rate_bps_hr", allow_negative=True)
        slip = _require_decimal(slippage_bps, "slippage_bps", allow_negative=False)
        sq_buf = _require_decimal(squeeze_stop_buffer_bps, "squeeze_stop_buffer_bps", allow_negative=False)
        events_yr = _require_decimal(events_per_year, "events_per_year", allow_negative=False, allow_zero=False)
        hurdle = _require_decimal(min_net_bps, "min_net_bps", allow_negative=False)

        vetoes: list[str] = []
        if mkt_type != "SPOT":
            vetoes.append("H10_FUTURES_DELIST_CLOSED_HL_EDGE_140")
        if not perp_active:
            vetoes.append("HL_PERP_NOT_ACTIVE")
        # Negative funding < -25 bp/h indicates crowded short-squeeze danger (O4 self-defence)
        if fund_hr <= _D("-25.0"):
            vetoes.append("H10_CROWDED_SHORT_SQUEEZE_RISK")

        with localcontext(_CTX):
            # When funding is negative, shorts pay |fund_hr| * hrs; when positive, shorts earn fund_hr * hrs
            short_funding_paid = max(_ZERO, -fund_hr) * Decimal(hrs)
            short_funding_earned = max(_ZERO, fund_hr) * Decimal(hrs)
            gross = _q4(drop_bps + short_funding_earned)
            all_in, breakdown = self._finalize_costs({
                "hl_perp_fee_rt_bps": _TWO * HL_PERP_TAKER_BP,
                "slippage_bps": slip,
                "short_funding_drag_bps": short_funding_paid,
                "squeeze_stop_buffer_bps": sq_buf,
            })
            net = _q4(gross - all_in)
            ann_net = _q2(net * events_yr) if not vetoes else _ZERO

        venues = (cex_spec.venue_id, "hyperliquid")
        req_setup = self._required_setup(venues)
        verdict = self._decide_verdict(
            net_edge_bps=net,
            min_hurdle_bps=hurdle,
            veto_reasons=vetoes,
            required_setup_venues=req_setup,
        )
        return EdgeOpportunityEvaluation(
            edge_id=EDGE_CEX_SPOT_DELIST_VS_HL,
            edge_code="H10",
            title="CEX Spot-Delist Forced Selling vs Active HL Perp Short",
            venue_pair=venues,
            gross_edge_bps=gross,
            all_in_cost_bps=all_in,
            net_edge_bps=net,
            annualized_net_bps=ann_net,
            cost_breakdown_bps=breakdown,
            horizon_basis="PER_TRADE_BPS",
            capital_efficiency_tier="DIRECTIONAL",
            required_setup_venues=req_setup,
            legal_hard_line_1_verified=True,
            verdict=verdict,
            veto_reasons=tuple(vetoes),
            breakeven_formula=(
                "SPOT delist only (never futures HL_EDGE 140) & funding>-25bp/h: "
                "forced_sell_drop > 2*4.5bp + slip + short_funding_drag + squeeze_buffer"
            ),
            as_of_ms=ts,
            notes=f"delist_market_type={mkt_type}; hold_hours={hrs}",
        )

    # 10. HyperEVM Precompile (0x0000...0800) + CoreWriter (0x3333...3333) Delay-Buffered Arb
    def evaluate_hyperevm_corewriter_delay_buffered_arb(
        self,
        *,
        gross_spread_bps: Decimal | int | str,
        evm_amm_fee_bps: Decimal | int | str = _D("5.0"),
        hl_core_fee_bps: Decimal | int | str = HL_PERP_TAKER_BP,
        l2_walk_slippage_bps: Decimal | int | str = _D("2.0"),
        flash_provider: str = "morpho_blue",
        flash_fee_bps: Decimal | int | str | None = None,
        gas_cost_bps: Decimal | int | str = _D("0.5"),
        tx_gas_units: int = 420_000,
        corewriter_delay_ms: int = 2_000,
        ann_vol_frac: Decimal | int | str = _D("0.85"),
        z_adverse: Decimal | int | str = _D("1.645"),
        events_per_year: Decimal | int | str = _D("365"),
        min_net_bps: Decimal | int | str = _D("3.0"),
        tactic_tags: Iterable[str] = (),
        quote_ts_ms: int | None = None,
    ) -> EdgeOpportunityEvaluation:
        assert_legal_hard_line_1(tactic_tags=tactic_tags, context=EDGE_HYPEREVM_COREWRITER_ARB)
        ts = _check_freshness(self.now_ms if quote_ts_ms is None else quote_ts_ms, self.now_ms, self.max_quote_age_ms)
        gas_units = _require_int(tx_gas_units, "tx_gas_units", min_val=21_000, max_val=30_000_000)
        delay_ms = _require_int(corewriter_delay_ms, "corewriter_delay_ms", min_val=0, max_val=120_000)

        gross_spd = _require_decimal(gross_spread_bps, "gross_spread_bps", allow_negative=False)
        amm_fee = _require_decimal(evm_amm_fee_bps, "evm_amm_fee_bps", allow_negative=False)
        core_fee = _require_decimal(hl_core_fee_bps, "hl_core_fee_bps", allow_negative=False)
        l2_slip = _require_decimal(l2_walk_slippage_bps, "l2_walk_slippage_bps", allow_negative=False)
        gas_bp = _require_decimal(gas_cost_bps, "gas_cost_bps", allow_negative=False)
        vol = _require_decimal(ann_vol_frac, "ann_vol_frac", allow_negative=False)
        z_adv = _require_decimal(z_adverse, "z_adverse", allow_negative=False)
        events_yr = _require_decimal(events_per_year, "events_per_year", allow_negative=False, allow_zero=False)
        hurdle = _require_decimal(min_net_bps, "min_net_bps", allow_negative=False)

        resolved_flash_bp = validate_kamino_flash_fee(flash_provider, flash_fee_bps)

        with localcontext(_CTX):
            delay_s = Decimal(delay_ms) / _D("1000")
            # Exact volatility-scaled CoreWriter async delay-option adverse drift buffer in bps
            delay_buffer_bp = (
                z_adv * vol * (delay_s / _SECONDS_PER_YEAR).sqrt() * _BPS
                if (delay_ms > 0 and vol > _ZERO and z_adv > _ZERO)
                else _ZERO
            )
            gross = _q4(gross_spd)
            all_in, breakdown = self._finalize_costs({
                "evm_amm_fee_bps": amm_fee,
                "hl_core_fee_bps": core_fee,
                "l2_walk_slippage_bps": l2_slip,
                "flash_loan_fee_bps": resolved_flash_bp,
                "gas_cost_bps": gas_bp,
                "corewriter_delay_buffer_bps": delay_buffer_bp,
            })
            net = _q4(gross - all_in)

        vetoes: list[str] = []
        if delay_ms > MAX_COREWRITER_DELAY_MS:
            vetoes.append("COREWRITER_DELAY_EXCEEDS_CAP")
        if gas_units > HYPEREVM_SMALL_BLOCK_SAFE_GAS:
            vetoes.append("HYPEREVM_SMALL_BLOCK_GAS_EXCEEDED")
        if gross <= breakdown["corewriter_delay_buffer_bps"]:
            vetoes.append("COREWRITER_DELAY_BUFFER_EXCEEDS_GROSS_SPREAD")

        venues = ("hyperevm", "hyperliquid")
        req_setup = self._required_setup(venues)
        tier = "ZERO_CAP_FLASH" if flash_provider.strip().lower() != "none" else "CROSS_MARGIN"
        verdict = self._decide_verdict(
            net_edge_bps=net,
            min_hurdle_bps=hurdle,
            veto_reasons=vetoes,
            required_setup_venues=req_setup,
        )
        return EdgeOpportunityEvaluation(
            edge_id=EDGE_HYPEREVM_COREWRITER_ARB,
            edge_code="HYPEREVM_COREWRITER",
            title=f"HyperEVM {HYPEREVM_PRECOMPILE_MARKER} Precompile + {HYPEREVM_COREWRITER_MARKER} CoreWriter Delay-Buffered Arb",
            venue_pair=venues,
            gross_edge_bps=gross,
            all_in_cost_bps=all_in,
            net_edge_bps=net,
            annualized_net_bps=_q2(net * events_yr) if not vetoes else _ZERO,
            cost_breakdown_bps=breakdown,
            horizon_basis="PER_TRADE_BPS",
            capital_efficiency_tier=tier,
            required_setup_venues=req_setup,
            legal_hard_line_1_verified=True,
            verdict=verdict,
            veto_reasons=tuple(vetoes),
            breakeven_formula=(
                "gas<=2.7M & delay<=10s: gross_spread > amm + core + l2_slip + flash + gas + "
                "z*sigma*sqrt(delay_s/31536000)*10000"
            ),
            as_of_ms=ts,
            notes=(
                f"corewriter_delay_ms={delay_ms}; delay_buffer_bps={_dec_str(breakdown['corewriter_delay_buffer_bps'], 4)}; "
                f"flash_provider={flash_provider.lower()}"
            ),
        )

    # 11. Cross-Chain Bridge Congestion Inventory Gap (H15 - Solana/Base/Arb/HL/Sui)
    def evaluate_cross_chain_bridge_congestion_gap(
        self,
        *,
        chain_a_venue: str = "solana_defi_jito",
        chain_b_venue: str = "hyperevm",
        gross_gap_bps: Decimal | int | str,
        chain_a_fee_bps: Decimal | int | str = _D("5.0"),
        chain_b_fee_bps: Decimal | int | str = _D("5.0"),
        slippage_bps: Decimal | int | str = _D("6.0"),
        bridge_rebalance_fee_bps: Decimal | int | str = _D("4.0"),
        gas_and_jito_tip_bps: Decimal | int | str = _D("2.0"),
        bridge_delay_minutes: int = 15,
        annual_capital_cost_bps: Decimal | int | str = _D("500.0"),
        bridge_paused: bool = False,
        flash_provider: str = "marginfi_v2",
        flash_fee_bps: Decimal | int | str | None = None,
        kamino_reserve_decoded: bool = False,
        kamino_flash_loan_fee_sf: int | None = None,
        verified_marginfi_v2: bool = True,
        events_per_year: Decimal | int | str = _D("120"),
        min_net_bps: Decimal | int | str = _D("5.0"),
        tactic_tags: Iterable[str] = (),
        quote_ts_ms: int | None = None,
    ) -> EdgeOpportunityEvaluation:
        assert_legal_hard_line_1(tactic_tags=tactic_tags, context=EDGE_CROSS_CHAIN_BRIDGE_GAP)
        assert_venue_allowed(chain_a_venue, chain_b_venue, flash_provider, context=EDGE_CROSS_CHAIN_BRIDGE_GAP)
        spec_a = get_venue_spec(chain_a_venue)
        spec_b = get_venue_spec(chain_b_venue)
        ts = _check_freshness(self.now_ms if quote_ts_ms is None else quote_ts_ms, self.now_ms, self.max_quote_age_ms)
        paused = _require_bool(bridge_paused, "bridge_paused")
        delay_min = _require_int(bridge_delay_minutes, "bridge_delay_minutes", min_val=0, max_val=10_080)

        gap = _require_decimal(gross_gap_bps, "gross_gap_bps", allow_negative=False)
        fee_a = _require_decimal(chain_a_fee_bps, "chain_a_fee_bps", allow_negative=False)
        fee_b = _require_decimal(chain_b_fee_bps, "chain_b_fee_bps", allow_negative=False)
        slip = _require_decimal(slippage_bps, "slippage_bps", allow_negative=False)
        bridge_fee = _require_decimal(bridge_rebalance_fee_bps, "bridge_rebalance_fee_bps", allow_negative=False)
        gas_tip = _require_decimal(gas_and_jito_tip_bps, "gas_and_jito_tip_bps", allow_negative=False)
        cap_cost = _require_decimal(annual_capital_cost_bps, "annual_capital_cost_bps", allow_negative=False)
        events_yr = _require_decimal(events_per_year, "events_per_year", allow_negative=False, allow_zero=False)
        hurdle = _require_decimal(min_net_bps, "min_net_bps", allow_negative=False)

        vetoes: list[str] = []
        if paused:
            vetoes.append("BRIDGE_PAUSED_FAIL_CLOSED")

        resolved_flash_bp = _ZERO
        try:
            resolved_flash_bp = validate_kamino_flash_fee(
                flash_provider,
                flash_fee_bps,
                kamino_reserve_decoded=kamino_reserve_decoded,
                kamino_flash_loan_fee_sf=kamino_flash_loan_fee_sf,
                verified_marginfi_v2=verified_marginfi_v2,
            )
        except EdgeMatrixValidationError as exc:
            if exc.code in (
                "KAMINO_ZERO_FLASH_FEE_UNVERIFIED",
                "KAMINO_FLASH_LOAN_DISABLED",
                "KAMINO_FLASH_FEE_UNDERSTATED",
                "MARGINFI_V2_UNVERIFIED",
            ):
                vetoes.append(exc.code)
                resolved_flash_bp = KAMINO_ASSUMED_FLASH_FEE_BP
            else:
                raise

        with localcontext(_CTX):
            rebalance_carry = cap_cost * (Decimal(delay_min) / _MINUTES_PER_YEAR)
            gross = _q4(gap)
            all_in, breakdown = self._finalize_costs({
                "chain_a_fee_bps": fee_a,
                "chain_b_fee_bps": fee_b,
                "slippage_bps": slip,
                "flash_loan_fee_bps": resolved_flash_bp,
                "bridge_rebalance_fee_bps": bridge_fee,
                "gas_and_jito_tip_bps": gas_tip,
                "dual_inventory_carry_bps": rebalance_carry,
            })
            net = _q4(gross - all_in)
            ann_net = _q2(net * events_yr) if not vetoes else _ZERO

        venues = (spec_a.venue_id, spec_b.venue_id)
        req_setup = self._required_setup(venues)
        tier = "ZERO_CAP_FLASH" if flash_provider.strip().lower() != "none" else "STACKED_COLLATERAL"
        verdict = self._decide_verdict(
            net_edge_bps=net,
            min_hurdle_bps=hurdle,
            veto_reasons=vetoes,
            required_setup_venues=req_setup,
        )
        return EdgeOpportunityEvaluation(
            edge_id=EDGE_CROSS_CHAIN_BRIDGE_GAP,
            edge_code="H15",
            title="Cross-Chain Bridge-Congestion Dual-Inventory Gap (Solana/EVM/HyperEVM/Sui)",
            venue_pair=venues,
            gross_edge_bps=gross,
            all_in_cost_bps=all_in,
            net_edge_bps=net,
            annualized_net_bps=ann_net,
            cost_breakdown_bps=breakdown,
            horizon_basis="PER_TRADE_BPS",
            capital_efficiency_tier=tier,
            required_setup_venues=req_setup,
            legal_hard_line_1_verified=True,
            verdict=verdict,
            veto_reasons=tuple(vetoes),
            breakeven_formula=(
                "bridge_active & Drift blocked & Kamino 0bp unverified refused: "
                "gap > fee_a + fee_b + slip + flash + bridge + gas_tip + cap_carry"
            ),
            as_of_ms=ts,
            notes=f"flash_provider={flash_provider.lower()}; bridge_delay_min={delay_min}",
        )

    # 12. Ground-Truth Public Feed vs Prediction Markets & Unlock Perps (I2 + H16 + G2/M10)
    def evaluate_ground_truth_public_feed_vs_prediction_and_unlock(
        self,
        *,
        sub_edge: str = "I2_WEATHER_ENSEMBLE",
        model_prob: Decimal | int | str = _D("0.64"),
        market_ask_prob: Decimal | int | str = _D("0.52"),
        expected_unlock_drop_bps: Decimal | int | str = _D("120.0"),
        venue_fee_bps: Decimal | int | str = _D("10.0"),
        slippage_bps: Decimal | int | str = _D("15.0"),
        calibration_or_stop_haircut_bps: Decimal | int | str = _D("80.0"),
        capital_lock_or_funding_bps: Decimal | int | str = _D("15.0"),
        events_per_year: Decimal | int | str = _D("90"),
        min_net_bps: Decimal | int | str = _D("50.0"),
        source_visibility: str = "PUBLIC_OFFICIAL",
        is_publicly_verifiable: bool = True,
        tactic_tags: Iterable[str] = (),
        quote_ts_ms: int | None = None,
    ) -> EdgeOpportunityEvaluation:
        assert_legal_hard_line_1(
            tactic_tags=tactic_tags,
            source_visibility=source_visibility,
            is_publicly_verifiable=is_publicly_verifiable,
            context=EDGE_GROUND_TRUTH_PRED_UNLOCK,
        )
        ts = _check_freshness(self.now_ms if quote_ts_ms is None else quote_ts_ms, self.now_ms, self.max_quote_age_ms)
        sub = _require_str(sub_edge, "sub_edge").upper()
        if sub not in ("I2_WEATHER_ENSEMBLE", "H16_PUBLIC_PREDICTION", "G2_M10_UNLOCK_SHORT"):
            raise EdgeMatrixValidationError("INVALID_SUB_EDGE", f"Unsupported sub_edge {sub_edge!r}")

        fee = _require_decimal(venue_fee_bps, "venue_fee_bps", allow_negative=False)
        slip = _require_decimal(slippage_bps, "slippage_bps", allow_negative=False)
        haircut = _require_decimal(calibration_or_stop_haircut_bps, "calibration_or_stop_haircut_bps", allow_negative=False)
        lock_cost = _require_decimal(capital_lock_or_funding_bps, "capital_lock_or_funding_bps", allow_negative=False)
        events_yr = _require_decimal(events_per_year, "events_per_year", allow_negative=False, allow_zero=False)
        hurdle = _require_decimal(min_net_bps, "min_net_bps", allow_negative=False)

        with localcontext(_CTX):
            if sub in ("I2_WEATHER_ENSEMBLE", "H16_PUBLIC_PREDICTION"):
                p_mod = _require_decimal(model_prob, "model_prob", min_val=_D("0.0001"), max_val=_D("0.9999"))
                p_ask = _require_decimal(market_ask_prob, "market_ask_prob", min_val=_D("0.0001"), max_val=_D("0.9999"))
                gross = _q4((p_mod - p_ask) * _BPS)
                venues: tuple[str, ...] = ("polymarket_kalshi",)
                formula = (
                    "PUBLIC_OFFICIAL NOAA/ECMWF/official feed only: "
                    "(p_model - ask_prob)*10000 > fee + slip + calibration_haircut + capital_lock"
                )
            else:
                drop = _require_decimal(expected_unlock_drop_bps, "expected_unlock_drop_bps", allow_negative=False)
                gross = _q4(drop)
                venues = ("hyperliquid", "binance")
                formula = (
                    "PUBLIC_OFFICIAL on-chain unlock inflow to CEX: "
                    "expected_unlock_drop > 2*hl_fee + slip + stop_haircut + funding_drag"
                )
            all_in, breakdown = self._finalize_costs({
                "venue_fee_bps": fee,
                "slippage_bps": slip,
                "calibration_or_stop_haircut_bps": haircut,
                "capital_lock_or_funding_bps": lock_cost,
            })
            net = _q4(gross - all_in)
            # Conservative position-sized portfolio contribution (5% per binary/unlock event)
            ann_net = _q2(net * events_yr * _D("0.05"))

        req_setup = self._required_setup(venues)
        verdict = self._decide_verdict(
            net_edge_bps=net,
            min_hurdle_bps=hurdle,
            veto_reasons=(),
            required_setup_venues=req_setup,
        )
        return EdgeOpportunityEvaluation(
            edge_id=EDGE_GROUND_TRUTH_PRED_UNLOCK,
            edge_code="I2+H16+G2/M10",
            title="Ground-Truth Public Feed vs Prediction Markets & On-Chain Unlock Perps",
            venue_pair=venues,
            gross_edge_bps=gross,
            all_in_cost_bps=all_in,
            net_edge_bps=net,
            annualized_net_bps=ann_net,
            cost_breakdown_bps=breakdown,
            horizon_basis="PER_TRADE_BPS",
            capital_efficiency_tier="DIRECTIONAL",
            required_setup_venues=req_setup,
            legal_hard_line_1_verified=True,
            verdict=verdict,
            veto_reasons=(),
            breakeven_formula=formula,
            as_of_ms=ts,
            notes=f"sub_edge={sub}; source_visibility=PUBLIC_OFFICIAL",
        )

    def evaluate_edge(self, edge_id: str, quote: Mapping[str, Any]) -> EdgeOpportunityEvaluation:
        """Dispatch one quote mapping to its exact structural loophole evaluator."""
        if not isinstance(quote, Mapping):
            raise EdgeMatrixValidationError("INVALID_QUOTE_MAPPING", f"Quote for {edge_id!r} must be a mapping")
        _reject_forbidden_input_keys(quote, path=f"$.{edge_id}")
        eid = _require_str(edge_id, "edge_id")
        dispatch = {
            EDGE_HL_1H_VS_CEX_8H: self.evaluate_hl_1h_vs_cex_8h_funding_mismatch,
            EDGE_MAKER_H7_SNAPBACK: self.evaluate_maker_only_funding_cap_snapback,
            EDGE_HL_CANCEL_PRIORITY_LEAD_LAG: self.evaluate_hl_cancel_priority_vs_binance_lead_lag,
            EDGE_HIP3_GROWTH_SPOT_2X: self.evaluate_hip3_growth_mode_and_spot_2x_fee_tier,
            EDGE_SPX_DERIBIT_BOX_CARRY: self.evaluate_spx_deribit_box_to_carry_financing,
            EDGE_DERIBIT_GAMMA_PIN_VRP: self.evaluate_deribit_friday_gamma_pin_and_wing_vrp,
            EDGE_HL_XYZ_OVERNIGHT_WEEKEND: self.evaluate_hl_xyz_24_7_overnight_weekend,
            EDGE_UPBIT_KIMCHI_LISTING_POP: self.evaluate_upbit_kimchi_and_cex_listing_pop,
            EDGE_CEX_SPOT_DELIST_VS_HL: self.evaluate_cex_spot_delist_vs_hl_perp,
            EDGE_HYPEREVM_COREWRITER_ARB: self.evaluate_hyperevm_corewriter_delay_buffered_arb,
            EDGE_CROSS_CHAIN_BRIDGE_GAP: self.evaluate_cross_chain_bridge_congestion_gap,
            EDGE_GROUND_TRUTH_PRED_UNLOCK: self.evaluate_ground_truth_public_feed_vs_prediction_and_unlock,
        }
        fn = dispatch.get(eid)
        if fn is None:
            raise EdgeMatrixValidationError("UNKNOWN_EDGE_ID", f"Unregistered edge_id {edge_id!r}")
        try:
            return fn(**dict(quote))
        except TypeError as exc:
            raise EdgeMatrixValidationError("UNEXPECTED_QUOTE_FIELD", f"{eid}: {exc}") from None

    def scan_all(
        self,
        market_quotes: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> tuple[EdgeOpportunityEvaluation, ...]:
        """Evaluate all 12 cross-exchange structural edges deterministically."""
        defaults = build_default_reference_quotes(self.now_ms)
        if market_quotes is None:
            merged = defaults
        else:
            if not isinstance(market_quotes, Mapping):
                raise EdgeMatrixValidationError("INVALID_MARKET_QUOTES", "market_quotes must be a mapping or None")
            _reject_forbidden_input_keys(market_quotes, path="$.market_quotes")
            unknown = sorted(set(market_quotes.keys()) - set(EDGE_IDS))
            if unknown:
                raise EdgeMatrixValidationError("UNKNOWN_EDGE_ID", f"Unknown edge_id(s): {', '.join(unknown)}")
            merged = {}
            for eid in EDGE_IDS:
                if eid in market_quotes:
                    override = market_quotes[eid]
                    if not isinstance(override, Mapping):
                        raise EdgeMatrixValidationError("INVALID_QUOTE_MAPPING", f"Quote for {eid} must be mapping")
                    combined = dict(defaults[eid])
                    combined.update(override)
                    merged[eid] = combined
                else:
                    merged[eid] = defaults[eid]
        return tuple(self.evaluate_edge(eid, merged[eid]) for eid in EDGE_IDS)


# ---------------------------------------------------------------------------
# Deterministic offline reference quote pack (zero wall-clock / zero network)
# ---------------------------------------------------------------------------


def build_default_reference_quotes(now_ms: int = SAMPLE_NOW_MS) -> dict[str, dict[str, Any]]:
    """Build deterministic exact-Decimal reference quotes for all 12 structural edges."""
    ts = _require_int(now_ms, "now_ms", min_val=10_000, max_val=_MAX_EPOCH_MS) - 5_000
    return {
        EDGE_HL_1H_VS_CEX_8H: {
            "cex_venue": "bybit",
            "hl_hourly_rate_bps": _D("2.5"),
            "cex_settlement_rate_bps": _D("22.0"),
            "cex_interval_hours": 8,
            "cex_settlements_crossed": 1,
            "hl_hours_exposed": 1,
            "hl_maker": True,
            "cex_maker": True,
            "slippage_bps_per_leg": _D("1.0"),
            "basis_haircut_bps": _D("2.0"),
            "settlement_drift_bps": _D("3.0"),
            "cycles_per_year": _D("180"),
            "quote_ts_ms": ts,
        },
        EDGE_MAKER_H7_SNAPBACK: {
            "cex_venue": "binance",
            "execution_mode": "ALO_MAKER",
            "is_maker_only": True,
            "hl_last_hourly_funding_bps": _D("32.0"),
            "hl_prev_hourly_funding_bps": _D("48.0"),
            "residual_premium_bps": _D("55.0"),
            "convergence_capture_frac": _D("0.60"),
            "expected_funding_carry_bps": _D("6.0"),
            "hl_maker_fee_bps": _D("1.5"),
            "cex_maker_fee_bps": _D("2.0"),
            "adverse_selection_bps": _D("3.0"),
            "reprice_latency_bps": _D("1.0"),
            "events_per_year": _D("45"),
            "quote_ts_ms": ts,
        },
        EDGE_HL_CANCEL_PRIORITY_LEAD_LAG: {
            "quoted_half_spread_bps": _D("4.5"),
            "lead_lag_alpha_bps": _D("3.2"),
            "hl_maker_fee_bps": _D("1.5"),
            "raw_toxic_adverse_bps": _D("5.6"),
            "cancel_priority_shield_frac": _D("0.75"),
            "tokyo_rtt_ms": _D("8.0"),
            "inventory_hedge_cost_bps": _D("1.0"),
            "is_two_sided_post_only": True,
            "no_wash_self_match": True,
            "annual_turnover_turns": _D("450"),
            "quote_ts_ms": ts,
        },
        EDGE_HIP3_GROWTH_SPOT_2X: {
            "hip3_growth_mode_enabled": True,
            "use_maker_on_hip3": True,
            "perp_14d_volume_usd": _D("50000000"),
            "spot_14d_volume_usd": _D("250000000"),
            "spot_basis_amortized_cost_bps": _D("0.40"),
            "annual_turnover_turns": _D("240"),
            "genuine_economic_flow": True,
            "quote_ts_ms": ts,
            # W62 A6: the 2x spot credit counts only ledger-verified registered hedged legs (sample fills, offline fixture)
            "registered_hedged_legs": ("hype_basis_1", "hype_basis_2"),
            "spot_leg_ledger": (
                {"leg_id": "hype_basis_1", "venue": "hyperliquid", "market_type": "spot", "notional_usd": _D("125000000"),
                 "net_pnl_usd": _D("12000")},
                {"leg_id": "hype_basis_2", "venue": "hyperliquid", "market_type": "spot", "notional_usd": _D("125000000"),
                 "net_pnl_usd": _D("12000")},
            ),
        },
        EDGE_SPX_DERIBIT_BOX_CARRY: {
            "box_venue": "ibkr",
            "deploy_venue": "hyperliquid",
            "exercise_style": "EUROPEAN",
            "box_implied_rate_bps": _D("465.0"),
            "tbill_benchmark_bps": _D("430.0"),
            "target_carry_yield_bps": _D("1450.0"),
            "box_4leg_crossing_bps": _D("25.0"),
            "option_commission_bps": _D("10.0"),
            "collateral_haircut_bps": _D("40.0"),
            "borrowed_to_equity_ratio": _D("0.45"),
            "offshore_equity_frac": _D("0.10"),
            "quote_ts_ms": ts,
        },
        EDGE_DERIBIT_GAMMA_PIN_VRP: {
            "vrp_spread_bps": _D("34.0"),
            "gamma_pin_pull_bps": _D("14.0"),
            "option_premium_bps": _D("80.0"),
            "wing_hedge_cost_bps": _D("14.0"),
            "hl_perp_hedge_fee_bps": _D("3.0"),
            "slippage_bps": _D("3.0"),
            "wing_hedge_attached": True,
            "btc_above_ma200": True,
            "box_stress_bps": _D("35.0"),
            "hours_to_friday_0800_utc": 12,
            "expiries_per_year": _D("52"),
            "quote_ts_ms": ts,
        },
        EDGE_HL_XYZ_OVERNIGHT_WEEKEND: {
            "strategy_mode": "WEEKEND_FADE_UNFILTERED",
            "weekend_move_bps": _D("180.0"),
            "expected_reversion_frac": _D("0.35"),
            "growth_mode_enabled": True,
            "use_maker": False,
            "slippage_tier": "TOP_10",
            "funding_cost_bps": _D("1.2"),
            "events_per_year": _D("46"),
            "quote_ts_ms": ts,
        },
        EDGE_UPBIT_KIMCHI_LISTING_POP: {
            "catalyst_mode": "M8_LISTING_POP",
            "listing_venue": "upbit",
            "hedge_venue": "hyperliquid",
            "gross_dislocation_bps": _D("140.0"),
            "reaction_delay_ms": 2_500,
            "max_reaction_delay_ms": 15_000,
            "latency_decay_bps_per_sec": _D("8.0"),
            "fx_krw_conversion_bps": _D("12.0"),
            "slippage_bps": _D("18.0"),
            "events_per_year": _D("24"),
            "source_visibility": "PUBLIC_OFFICIAL",
            "is_publicly_verifiable": True,
            "quote_ts_ms": ts,
        },
        EDGE_CEX_SPOT_DELIST_VS_HL: {
            "delisting_cex": "binance",
            "delist_market_type": "SPOT",
            "hl_perp_still_active": True,
            "expected_forced_sell_drop_bps": _D("145.0"),
            "hl_short_funding_rate_bps_hr": _D("-2.0"),
            "hold_hours": 18,
            "slippage_bps": _D("12.0"),
            "squeeze_stop_buffer_bps": _D("20.0"),
            "events_per_year": _D("18"),
            "source_visibility": "PUBLIC_OFFICIAL",
            "is_publicly_verifiable": True,
            "quote_ts_ms": ts,
        },
        EDGE_HYPEREVM_COREWRITER_ARB: {
            "gross_spread_bps": _D("28.0"),
            "evm_amm_fee_bps": _D("5.0"),
            "hl_core_fee_bps": _D("4.5"),
            "l2_walk_slippage_bps": _D("2.0"),
            "flash_provider": "morpho_blue",
            "gas_cost_bps": _D("0.5"),
            "tx_gas_units": 420_000,
            "corewriter_delay_ms": 2_000,
            "ann_vol_frac": _D("0.85"),
            "z_adverse": _D("1.645"),
            "events_per_year": _D("250"),
            "quote_ts_ms": ts,
        },
        EDGE_CROSS_CHAIN_BRIDGE_GAP: {
            "chain_a_venue": "solana_defi_jito",
            "chain_b_venue": "hyperevm",
            "gross_gap_bps": _D("36.0"),
            "chain_a_fee_bps": _D("5.0"),
            "chain_b_fee_bps": _D("5.0"),
            "slippage_bps": _D("6.0"),
            "bridge_rebalance_fee_bps": _D("4.0"),
            "gas_and_jito_tip_bps": _D("2.0"),
            "bridge_delay_minutes": 15,
            "annual_capital_cost_bps": _D("500.0"),
            "bridge_paused": False,
            "flash_provider": "marginfi_v2",
            "verified_marginfi_v2": True,
            "events_per_year": _D("120"),
            "quote_ts_ms": ts,
        },
        EDGE_GROUND_TRUTH_PRED_UNLOCK: {
            "sub_edge": "I2_WEATHER_ENSEMBLE",
            "model_prob": _D("0.58"),
            "market_ask_prob": _D("0.52"),
            "venue_fee_bps": _D("10.0"),
            "slippage_bps": _D("15.0"),
            "calibration_or_stop_haircut_bps": _D("80.0"),
            "capital_lock_or_funding_bps": _D("15.0"),
            "events_per_year": _D("90"),
            "source_visibility": "PUBLIC_OFFICIAL",
            "is_publicly_verifiable": True,
            "quote_ts_ms": ts,
        },
    }


# ---------------------------------------------------------------------------
# Prioritized 3-Phase Exchange Setup & Co-Location Blueprint
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SetupBlueprintAction:
    """Single prioritized setup action unlocking specific venues and cumulative net bps/yr."""

    action_id: str
    phase: int
    phase_label: str
    roi_rank: int
    title: str
    colocation_region: str
    venues_unlocked: tuple[str, ...]
    edge_ids_unlocked: tuple[str, ...]
    cumulative_net_bps_yr: Decimal
    setup_effort_hours: int
    net_bps_yr_per_effort_hour: Decimal
    account_and_api_steps: tuple[str, ...]
    risk_flag_once: str
    owner_approval_required: bool = True

    def to_viewer_dict(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "phase": self.phase,
            "phase_label": self.phase_label,
            "roi_rank": self.roi_rank,
            "title": self.title,
            "colocation_region": self.colocation_region,
            "venues_unlocked": list(self.venues_unlocked),
            "edge_ids_unlocked": list(self.edge_ids_unlocked),
            "cumulative_net_bps_yr": _dec_str(self.cumulative_net_bps_yr, 2),
            "setup_effort_hours": self.setup_effort_hours,
            "net_bps_yr_per_effort_hour": _dec_str(self.net_bps_yr_per_effort_hour, 2),
            "account_and_api_steps": list(self.account_and_api_steps),
            "risk_flag_once": self.risk_flag_once,
            "owner_approval_required": self.owner_approval_required,
        }


@dataclass(frozen=True)
class ExchangeSetupBlueprint:
    """Complete 3-phase prioritized exchange & VPS co-location rollout blueprint."""

    as_of_ms: int
    phases: Mapping[int, Mapping[str, Any]]
    ranked_actions: tuple[SetupBlueprintAction, ...]
    total_unlockable_net_bps_yr: Decimal

    def to_viewer_dict(self) -> dict[str, Any]:
        return {
            "as_of_ms": self.as_of_ms,
            "total_unlockable_net_bps_yr": _dec_str(self.total_unlockable_net_bps_yr, 2),
            "phases": {
                f"phase_{p}": {
                    "phase": p,
                    "label": info["label"],
                    "phase_net_bps_yr": _dec_str(info["phase_net_bps_yr"], 2),
                    "actions": [a.to_viewer_dict() for a in info["actions"]],
                }
                for p, info in sorted(self.phases.items())
            },
            "ranked_actions": [a.to_viewer_dict() for a in self.ranked_actions],
        }


_PHASE_LABELS: Mapping[int, str] = MappingProxyType({
    1: "Phase 1: Immediate Tokyo HL + Binance/Bybit/OKX + Solana Frankfurt VPS",
    2: "Phase 2: Deribit + IBKR Box + Polymarket",
    3: "Phase 3: Upbit/Coinbase + IC Markets MT5 Demo + Sui/EVM Expansion",
})

_SETUP_ACTION_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "action_id": "P1_TOKYO_HL_HYPEREVM_VPS",
        "phase": 1,
        "title": "Tokyo Co-Location VPS for Hyperliquid + HyperEVM Precompile/CoreWriter",
        "colocation_region": "Tokyo",
        "venues_unlocked": ("hyperliquid", "hyperevm"),
        "edge_ids_unlocked": (
            EDGE_HL_CANCEL_PRIORITY_LEAD_LAG,
            EDGE_HIP3_GROWTH_SPOT_2X,
            EDGE_HL_XYZ_OVERNIGHT_WEEKEND,
            EDGE_HYPEREVM_COREWRITER_ARB,
        ),
        "setup_effort_hours": 4,
        "account_and_api_steps": (
            "Provision dedicated Tokyo VPS (<15ms RTT to HL & Binance Tokyo)",
            "Verify HL Unified Account mode for xyz: builder markets; keep mainnet disarmed until owner go",
            "Attach dedicated gas-only HyperEVM wallet; keep CoreWriter sealed behind delay-buffer gate",
        ),
        "risk_flag_once": "Mainnet arming & key custody remain owner-only (Hard Line 2); CoreWriter carries async settlement drift.",
    },
    {
        "action_id": "P1_CEX_TRIAD_BINANCE_BYBIT_OKX",
        "phase": 1,
        "title": "Binance Portfolio Margin + Bybit UTA + OKX Portfolio Margin Sub-Accounts",
        "colocation_region": "Tokyo/Singapore/Hong Kong",
        "venues_unlocked": ("binance", "bybit", "okx"),
        "edge_ids_unlocked": (
            EDGE_HL_1H_VS_CEX_8H,
            EDGE_MAKER_H7_SNAPBACK,
            EDGE_CEX_SPOT_DELIST_VS_HL,
        ),
        "setup_effort_hours": 6,
        "account_and_api_steps": (
            "Open trade-only API keys (withdrawals OFF, static Tokyo VPS IP allowlist) on Binance PM, Bybit UTA, OKX PM",
            "Run OKX/Bybit public fundingInfo & settlement recorders only once counsel confirms eligibility (never via a server as a way past the PC's block)",
            "Enforce ALO-maker-only execution on H7 snapback (W28-C taker bleed guard)",
        ),
        "risk_flag_once": "Offshore CEX custody & regional KYC rules apply; cap per-venue equity and disable all API withdrawals.",
    },
    {
        "action_id": "P1_SOLANA_FRANKFURT_JITO_VPS",
        "phase": 1,
        "title": "Solana Frankfurt/Amsterdam VPS + Helius LaserStream gRPC + Jito BAM",
        "colocation_region": "Frankfurt/Amsterdam/NY",
        "venues_unlocked": ("solana_defi_jito",),
        "edge_ids_unlocked": (
            EDGE_CROSS_CHAIN_BRIDGE_GAP,
        ),
        "setup_effort_hours": 5,
        "account_and_api_steps": (
            "Provision Frankfurt/Amsterdam VPS (NOT Tokyo) with Helius LaserStream Yellowstone gRPC",
            "Fund dedicated capped SOL gas-only hot wallet; verify MarginFi V2 0 bp & Kamino reserve ceiling fees",
            "Keep DRIFT permanently hard-blocked across all pool discovery, route search, and flash modules",
        ),
        "risk_flag_once": "Hot Solana keypair carries custody risk; cap wallet balance tightly and never touch Drift.",
    },
    {
        "action_id": "P2_IBKR_EUROPEAN_SPX_BOX",
        "phase": 2,
        "title": "Interactive Brokers (IBKR) Portfolio Margin + European SPX Box Financing",
        "colocation_region": "NY/NJ",
        "venues_unlocked": ("ibkr",),
        "edge_ids_unlocked": (
            EDGE_SPX_DERIBIT_BOX_CARRY,
        ),
        "setup_effort_hours": 8,
        "account_and_api_steps": (
            "Approve IBKR Portfolio Margin + Level 4 European SPX index options (American options hard-blocked)",
            "Enable SGOV T-Bill collateral + R1 hourly rate recorder before activating any R2/R3 financing (>200 bp gate)",
            "Cap total borrowed financing <= 50% of proven sleeve equity with auto-cut when box stress >= 100 bp",
        ),
        "risk_flag_once": "Margin call risk if collateral drops; strictly European SPX cash-settled options only.",
    },
    {
        "action_id": "P2_DERIBIT_OPTIONS_GAMMA_VRP",
        "phase": 2,
        "title": "Deribit Portfolio Margin Sub-Account (Friday Gamma Pins, Wing VRP & Crypto Box)",
        "colocation_region": "Amsterdam/London",
        "venues_unlocked": ("deribit",),
        "edge_ids_unlocked": (
            EDGE_DERIBIT_GAMMA_PIN_VRP,
            EDGE_SPX_DERIBIT_BOX_CARRY,
        ),
        "setup_effort_hours": 5,
        "account_and_api_steps": (
            "Open Deribit sub-account with Portfolio Margin, trade-only API key, withdrawals OFF, IP allowlist",
            "Enforce mandatory long OTM wing hedge + BTC-MA200/box-stress regime gate on all VRP shorts",
            "Cap total offshore Deribit allocation <= 25% of firm equity",
        ),
        "risk_flag_once": "Deribit is offshore and not OCC-cleared; enforce <=25% equity cap and mandatory tail wing hedges.",
    },
    {
        "action_id": "P2_POLYMARKET_KALSHI_WEATHER",
        "phase": 2,
        "title": "Polymarket & Kalshi Public Weather/Prediction Desk (NOAA/ECMWF Ensemble Feeds)",
        "colocation_region": "US/EU",
        "venues_unlocked": ("polymarket_kalshi",),
        "edge_ids_unlocked": (
            EDGE_GROUND_TRUTH_PRED_UNLOCK,
        ),
        "setup_effort_hours": 6,
        "account_and_api_steps": (
            "Provision dedicated capped Polygon hot wallet for Polymarket (5s heartbeat dead-man enabled)",
            "Confirm entity/jurisdiction eligibility for Kalshi RSA-PSS API; never bypass geoblocks",
            "Run free NOAA GFS/NBM + ECMWF open ensemble & official public station archivers",
        ),
        "risk_flag_once": "Jurisdiction/geoblock eligibility rules apply (Kalshi US entity / Polymarket regional limits); PUBLIC_OFFICIAL data only.",
    },
    {
        "action_id": "P3_UPBIT_COINBASE_CATALYST_BRIDGE",
        "phase": 3,
        "title": "Upbit KRW Public/Eligibility Feed + Coinbase Advanced/International API",
        "colocation_region": "Seoul/US-East",
        "venues_unlocked": ("upbit", "coinbase"),
        "edge_ids_unlocked": (
            EDGE_UPBIT_KIMCHI_LISTING_POP,
        ),
        "setup_effort_hours": 6,
        "account_and_api_steps": (
            "Connect public Upbit KRW quote & official announcement watchers (zero residency needed for HL perp leg)",
            "Open Coinbase Advanced / eligible International read+trade ECDSA API with withdrawals OFF",
            "Log Coinbase Premium & Kimchi Premium gauges continuously for sentiment & M8 shadow fills",
        ),
        "risk_flag_once": "Direct Upbit KRW spot trading requires Korean residency/KYC; M8 HL-perp leg trades public announcements only.",
    },
    {
        "action_id": "P3_ICMARKETS_MT5_DEMO_DESKS",
        "phase": 3,
        "title": "IC Markets MT5 Demo-Only Terminal (S1/S2 Sessions, V1 ROC-Reset & Triple-Swap)",
        "colocation_region": "London/NY",
        "venues_unlocked": ("icmarkets_mt5_demo",),
        "edge_ids_unlocked": (
            EDGE_HL_XYZ_OVERNIGHT_WEEKEND,
        ),
        "setup_effort_hours": 3,
        "account_and_api_steps": (
            "Attach verified IC Markets Demo server ONLY (MT5_LIVE_FORBIDDEN=True enforced in code)",
            "Record forward paper/demo fills for V1 ROC-reset, S1/S2 TradFi sessions, and Wednesday cfd_triple_swap",
        ),
        "risk_flag_once": "Live MT5 stays permanently read-only/hard-blocked unless owner grants separate explicit approval.",
    },
    {
        "action_id": "P3_EVM_SUI_YIELD_STACKING",
        "phase": 3,
        "title": "Ethereum/Arbitrum/Base EVM + Sui PTB Expansion & Yield-Collateral Stacking",
        "colocation_region": "Frankfurt/Singapore/Global",
        "venues_unlocked": ("ethereum_l2_evm", "sui_defi", "collateral_yield_rails"),
        "edge_ids_unlocked": (
            EDGE_CROSS_CHAIN_BRIDGE_GAP,
            EDGE_SPX_DERIBIT_BOX_CARRY,
        ),
        "setup_effort_hours": 8,
        "account_and_api_steps": (
            "Deploy gas-only wallets on Eth/Arb/Base & Sui for zero-contract PTB & Morpho/Euler/MEV-Share backruns",
            "Activate SGOV, sUSDe, wstETH, JitoSOL, HyperLend/Morpho/Kamino yield-bearing collateral stacking",
            "Enforce permanent Drift hard-block across all yield routers and lending adapters",
        ),
        "risk_flag_once": "Smart-contract & LST depeg risk; size behind verified redemption paths and keep Drift permanently blocked.",
    },
)


def build_exchange_setup_blueprint(
    evaluations: Sequence[EdgeOpportunityEvaluation] | None = None,
    *,
    now_ms: int = SAMPLE_NOW_MS,
) -> ExchangeSetupBlueprint:
    """Rank setup actions by cumulative annualized net bps/yr unlocked across Phases 1-3."""
    ts = _require_int(now_ms, "now_ms", min_val=1, max_val=_MAX_EPOCH_MS)
    if evaluations is None:
        scanner = CrossExchangeLoopholeScanner(now_ms=ts)
        evals = scanner.scan_all()
    else:
        evals = tuple(evaluations)

    eval_map = {e.edge_id: e for e in evals}
    preliminary: list[dict[str, Any]] = []
    with localcontext(_CTX):
        for tmpl in _SETUP_ACTION_TEMPLATES:
            edge_ids: tuple[str, ...] = tmpl["edge_ids_unlocked"]
            cum_bps = _ZERO
            for eid in edge_ids:
                ev = eval_map.get(eid)
                if ev is not None and ev.verdict != "VETOED" and ev.annualized_net_bps > _ZERO:
                    cum_bps += ev.annualized_net_bps
            cum_bps = _q2(cum_bps)
            effort = int(tmpl["setup_effort_hours"])
            bps_per_hr = _q2(cum_bps / Decimal(effort))
            preliminary.append({
                **tmpl,
                "cumulative_net_bps_yr": cum_bps,
                "net_bps_yr_per_effort_hour": bps_per_hr,
            })

    # Global ROI rank: highest cumulative_net_bps_yr, tie-break by bps/effort-hr, earlier phase, action_id
    ordered = sorted(
        preliminary,
        key=lambda row: (
            -row["cumulative_net_bps_yr"],
            -row["net_bps_yr_per_effort_hour"],
            row["phase"],
            row["action_id"],
        ),
    )
    ranked_actions: list[SetupBlueprintAction] = []
    for idx, row in enumerate(ordered, start=1):
        ranked_actions.append(
            SetupBlueprintAction(
                action_id=row["action_id"],
                phase=row["phase"],
                phase_label=_PHASE_LABELS[row["phase"]],
                roi_rank=idx,
                title=row["title"],
                colocation_region=row["colocation_region"],
                venues_unlocked=row["venues_unlocked"],
                edge_ids_unlocked=row["edge_ids_unlocked"],
                cumulative_net_bps_yr=row["cumulative_net_bps_yr"],
                setup_effort_hours=row["setup_effort_hours"],
                net_bps_yr_per_effort_hour=row["net_bps_yr_per_effort_hour"],
                account_and_api_steps=row["account_and_api_steps"],
                risk_flag_once=row["risk_flag_once"],
                owner_approval_required=True,
            )
        )

    # Group by phase (1, 2, 3), sorted inside each phase by cumulative_net_bps_yr desc
    phases: dict[int, Mapping[str, Any]] = {}
    with localcontext(_CTX):
        for p in (1, 2, 3):
            p_actions = tuple(
                sorted(
                    (a for a in ranked_actions if a.phase == p),
                    key=lambda a: (-a.cumulative_net_bps_yr, a.roi_rank),
                )
            )
            # Deduplicate edge_ids within a phase so shared edges aren't double-counted in phase totals
            phase_edges = {eid for a in p_actions for eid in a.edge_ids_unlocked}
            phase_total = _q2(
                sum(
                    (
                        eval_map[eid].annualized_net_bps
                        for eid in phase_edges
                        if eid in eval_map and eval_map[eid].verdict != "VETOED" and eval_map[eid].annualized_net_bps > _ZERO
                    ),
                    _ZERO,
                )
            )
            phases[p] = MappingProxyType({
                "label": _PHASE_LABELS[p],
                "phase_net_bps_yr": phase_total,
                "actions": p_actions,
            })

        total_unlockable = _q2(
            sum(
                (e.annualized_net_bps for e in evals if e.verdict != "VETOED" and e.annualized_net_bps > _ZERO),
                _ZERO,
            )
        )

    return ExchangeSetupBlueprint(
        as_of_ms=ts,
        phases=MappingProxyType(phases),
        ranked_actions=tuple(ranked_actions),
        total_unlockable_net_bps_yr=total_unlockable,
    )


# ---------------------------------------------------------------------------
# Viewer-Safe Canonical Snapshot Builder (Control Center v21.12.0 ready)
# ---------------------------------------------------------------------------


def build_cross_exchange_edge_matrix_snapshot(
    market_quotes: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    now_ms: int = SAMPLE_NOW_MS,
    active_venues: Iterable[str] | None = None,
    max_quote_age_ms: int = 300_000,
) -> dict[str, Any]:
    """Build SHA-256-sealed, viewer-safe canonical JSON snapshot ``apex.cross_exchange_edge_matrix.v1``."""
    scanner = CrossExchangeLoopholeScanner(
        now_ms=now_ms,
        max_quote_age_ms=max_quote_age_ms,
        active_venues=active_venues,
    )
    evaluations = scanner.scan_all(market_quotes=market_quotes)
    blueprint = build_exchange_setup_blueprint(evaluations, now_ms=scanner.now_ms)

    verdict_counts = {v: 0 for v in sorted(VALID_VERDICTS)}
    tier_counts = {t: 0 for t in sorted(VALID_CAPITAL_TIERS)}
    for ev in evaluations:
        verdict_counts[ev.verdict] += 1
        tier_counts[ev.capital_efficiency_tier] += 1

    status_counts = {s: 0 for s in sorted(VALID_VENUE_STATUSES)}
    for spec in _VENUE_SPECS_ORDERED:
        status_counts[spec.status] += 1

    with localcontext(_CTX):
        actionable_ann_bps = _q2(
            sum((e.annualized_net_bps for e in evaluations if e.verdict == "ACTIONABLE_SHADOW"), _ZERO)
        )
        wait_setup_ann_bps = _q2(
            sum((e.annualized_net_bps for e in evaluations if e.verdict == "WAIT_FOR_SETUP"), _ZERO)
        )

    best_edge = max(
        evaluations,
        key=lambda e: (e.verdict != "VETOED", e.annualized_net_bps, e.net_edge_bps),
    )
    top_phase1 = blueprint.phases[1]["actions"][0]

    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "control_center_target_version": CONTROL_CENTER_TARGET_VERSION,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "legal_hard_line_1_verified": LEGAL_HARD_LINE_1_COMPLIANT,
        "mt5_live_forbidden": MT5_LIVE_FORBIDDEN,
        "drift_permanently_blocked": True,
        "hard_blocked_venues": ["drift", "drift_v2", _MASKED_DRIFT_PROGRAM_MARKER],
        "now_ms": scanner.now_ms,
        "venue_count": len(_VENUE_SPECS_ORDERED),
        "edge_count": len(evaluations),
        "active_venues": sorted(scanner.active_venues),
        "summary": {
            "verdict_counts": verdict_counts,
            "venue_status_counts": status_counts,
            "capital_efficiency_tier_counts": tier_counts,
            "actionable_shadow_ann_net_bps": _dec_str(actionable_ann_bps, 2),
            "wait_for_setup_ann_net_bps": _dec_str(wait_setup_ann_bps, 2),
            "total_unlockable_ann_net_bps": _dec_str(blueprint.total_unlockable_net_bps_yr, 2),
            "top_edge_id": best_edge.edge_id,
            "top_edge_ann_net_bps": _dec_str(best_edge.annualized_net_bps, 2),
            "top_phase1_action_id": top_phase1.action_id,
            "top_phase1_action_net_bps_yr": _dec_str(top_phase1.cumulative_net_bps_yr, 2),
        },
        "venues": [spec.to_viewer_dict() for spec in _VENUE_SPECS_ORDERED],
        "edges": [ev.to_viewer_dict() for ev in evaluations],
        "setup_blueprint": blueprint.to_viewer_dict(),
        "viewer_safe": True,
    }

    digest = _sha256_canonical(payload)
    payload["snapshot_sha256"] = digest

    violations = find_viewer_safety_violations(payload)
    if violations:
        raise ViewerSafetyViolationError(violations)
    # Verify strict RFC-8259 serialization (allow_nan=False)
    _canonical_json_bytes(payload)
    return payload


# ---------------------------------------------------------------------------
# Causal prefix_sha256 invariance proof over multi-step quote series
# ---------------------------------------------------------------------------


def prove_causality_prefix_sha256(
    frames: Sequence[tuple[int, Mapping[str, Mapping[str, Any]]]],
    *,
    cutoff_index: int,
    mutated_future_frames: Sequence[tuple[int, Mapping[str, Mapping[str, Any]]]],
    active_venues: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Prove strictly causal snapshot evaluation: future quote changes never alter prefix hashes."""
    if len(frames) < 2:
        raise EdgeMatrixValidationError("TOO_FEW_FRAMES", "Causality proof requires >= 2 chronological frames")
    cut = _require_int(cutoff_index, "cutoff_index", min_val=0, max_val=len(frames) - 2)
    if len(mutated_future_frames) != len(frames):
        raise EdgeMatrixValidationError("FRAME_LENGTH_MISMATCH", "mutated_future_frames must match frames length")

    def _run_series(series: Sequence[tuple[int, Mapping[str, Mapping[str, Any]]]]) -> list[str]:
        hashes: list[str] = []
        prev_ms = -1
        for ts_ms, quotes in series:
            ts = _require_int(ts_ms, "frame_now_ms", min_val=1, max_val=_MAX_EPOCH_MS)
            if ts <= prev_ms:
                raise EdgeMatrixValidationError("NON_MONOTONIC_FRAMES", "Frames must be strictly increasing in now_ms")
            prev_ms = ts
            snap = build_cross_exchange_edge_matrix_snapshot(quotes, now_ms=ts, active_venues=active_venues)
            hashes.append(snap["snapshot_sha256"])
        return hashes

    base_hashes = _run_series(frames)
    mut_hashes = _run_series(mutated_future_frames)

    prefix_base = _sha256_canonical(base_hashes[: cut + 1])
    prefix_mut = _sha256_canonical(mut_hashes[: cut + 1])
    full_base = _sha256_canonical(base_hashes)
    full_mut = _sha256_canonical(mut_hashes)

    prefix_identical = hmac.compare_digest(prefix_base, prefix_mut)
    full_changed = not hmac.compare_digest(full_base, full_mut)
    return {
        "causal_invariant_holds": prefix_identical and full_changed,
        "prefix_identical": prefix_identical,
        "full_changed": full_changed,
        "cutoff_index": cut,
        "prefix_sha256": prefix_base,
        "full_base_sha256": full_base,
        "full_mutated_sha256": full_mut,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.cross_exchange_edge_loophole_matrix",
        description="APEX Wave 32-B 15-Venue Reference Matrix & 12 Cross-Exchange Structural Loopholes (Paper/Shadow Only)",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit canonical viewer-safe JSON snapshot")
    parser.add_argument("--now-ms", type=int, default=SAMPLE_NOW_MS, help="Explicit UTC epoch ms for deterministic snapshot")
    args = parser.parse_args(argv)

    snap = build_cross_exchange_edge_matrix_snapshot(now_ms=args.now_ms)
    if args.as_json:
        print(json.dumps(snap, indent=2, sort_keys=True, allow_nan=False))
    else:
        s = snap["summary"]
        print(f"APEX Cross-Exchange Edge & Loophole Matrix ({snap['schema']}) | CC v{snap['control_center_target_version']}")
        print(f"  Venues: {snap['venue_count']} | Edges: {snap['edge_count']} | Hard Line 1: PASS | Drift: BLOCKED | MT5 Live: BLOCKED")
        print(f"  Verdicts: {s['verdict_counts']}")
        print(f"  Actionable Shadow: {s['actionable_shadow_ann_net_bps']} bp/yr | Wait-for-Setup: {s['wait_for_setup_ann_net_bps']} bp/yr")
        print(f"  Top Edge: {s['top_edge_id']} ({s['top_edge_ann_net_bps']} bp/yr)")
        print(f"  Top Phase-1 Action: {s['top_phase1_action_id']} ({s['top_phase1_action_net_bps_yr']} bp/yr)")
        print(f"  snapshot_sha256: {snap['snapshot_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
