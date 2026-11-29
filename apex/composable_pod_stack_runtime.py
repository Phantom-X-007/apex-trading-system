"""Wave 32-A — Universal Autonomous Pod & Composable Multi-Stack Runtime.

Pure Lane A offline / paper-shadow runtime (`PAPER_SHADOW_ONLY = True`,
`LIVE_ORDER_CAPABLE = False`, `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`).

Enables EVERY APEX strategy, engine, desk, bot, mesh, and stack to run either:
  - **STANDALONE**: 100% self-contained autonomous pod with its own capital envelope,
    own drawdown/daily-loss/leverage/stale-data circuit breaker (`PodSelfManager`),
    isolated gross venue order tickets, and isolated attribution ledger.
  - **STACKED_FEDERATED**: Every participating pod STILL executes its own
    `PodSelfManager` and maintains clean per-pod standalone attribution, AND
    simultaneously submits its self-approved delta vector into the shared
    **Federated Crossing & Risk Layer**:
      1. Center Book peer-to-peer internal crossing at verifiable mid reference
         (`0 bp` external fee/spread on crossed volume, exact `Decimal` conservation);
      2. Shared Cross-Desk Veto Bus (O4 `APEX_SELF_DEFENCE_NO_HOLD`, R2 European box
         stress `>= 60 / 100 / 130 bp`, Drift hard-block, Kamino `0 bp` flash-fee
         refusal, C04 TWAP & C11 O2 cascade vetoes, MT5 live & American-option blocks);
      3. Shared collateral recycling, gross-vs-net leverage reduction, triangle-inequality
         diversification multiplier, and orthogonal factor neutralization;
      4. Net external residual order tickets grouped by optimal non-blocked venue.
  - **MIXED-MODE PARALLEL**: Arbitrary subsets of pods running in `STACKED_FEDERATED`
    alongside `STANDALONE`, `SHADOW_OBSERVE`, and `PAUSED` pods in the same cycle
    with mathematically proven capital conservation, quantity conservation, and
    strict isolation of `STANDALONE` pods.

Hard Constitutional & Zero-Trust Invariants
-------------------------------------------
- `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`, zero `apex.live.*` imports,
  zero network I/O, zero wall-clock reads (explicit UTC `now_ms`), zero keys/signing.
- Exact `decimal.Decimal` arithmetic (50-digit context trapping `InvalidOperation`,
  `DivisionByZero`, `Overflow`); raw Python `float`, `bool`, `NaN`, `sNaN`, `Inf`,
  stale/future telemetry, negative capital/prices, and duplicate pod IDs fail closed.
- Risk reductions (`reduce_only`, `HALT`, `FLATTEN`) are **NEVER** blocked — even
  under self-DD stop, daily loss breach, stale telemetry, leverage cap, or veto bus
  triggers.
- Strict viewer-safe canonical JSON output (`schema = "apex.composable_pod_stack.v1"`),
  secret/PII/path scrubbed, `0x` EVM addresses masked, SHA-256 tamper-evident sealed
  and verified in constant time via `hmac.compare_digest`.
- Mandatory causal lookahead-shuffling proof (`prove_causality_prefix_sha256`).

CLI:
  python -m apex.composable_pod_stack_runtime --preset FULL_10_DESK_MASTER_FUND --json
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import random
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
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
# Module-level constitutional safety & schema constants
# ---------------------------------------------------------------------------

PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
SCHEMA: str = "apex.composable_pod_stack.v1"
TARGET_UI_VERSION: str = "v21.12.0"
SPEC_DOC: str = "docs/pending/composable_pod_stack_runtime_spec.md"

SAMPLE_NOW_MS: int = 1_795_946_400_000  # 2026-11-29T10:00:00Z

# ---------------------------------------------------------------------------
# Exact Decimal arithmetic context & constants
# ---------------------------------------------------------------------------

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
_BPS = _D("10000")
_MAX_ABS = _D("1e18")
_MAX_EPOCH_MS: int = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_Q2 = _D("0.01")
_Q4 = _D("0.0001")
_Q6 = _D("0.000001")
_Q8 = _D("0.00000001")

# ---------------------------------------------------------------------------
# Modes, categories, states, presets & APEX domain policy constants
# ---------------------------------------------------------------------------

MODE_STANDALONE: str = "STANDALONE"
MODE_STACKED_FEDERATED: str = "STACKED_FEDERATED"
MODE_SHADOW_OBSERVE: str = "SHADOW_OBSERVE"
MODE_PAUSED: str = "PAUSED"
VALID_EXECUTION_MODES: frozenset[str] = frozenset({
    MODE_STANDALONE,
    MODE_STACKED_FEDERATED,
    MODE_SHADOW_OBSERVE,
    MODE_PAUSED,
})

VALID_POD_CATEGORIES: frozenset[str] = frozenset({
    "strategy",
    "desk",
    "bot",
    "mesh",
    "stack",
})

STATE_HEALTHY: str = "HEALTHY"
STATE_THROTTLED: str = "THROTTLED"
STATE_SELF_STOPPED_DD: str = "SELF_STOPPED_DD"
STATE_REDUCE_ONLY_EXIT: str = "REDUCE_ONLY_EXIT"
VALID_POD_STATES: frozenset[str] = frozenset({
    STATE_HEALTHY,
    STATE_THROTTLED,
    STATE_SELF_STOPPED_DD,
    STATE_REDUCE_ONLY_EXIT,
})

ACTION_NORMAL: str = "NORMAL"
ACTION_REDUCE_ONLY: str = "REDUCE_ONLY"
ACTION_HALT: str = "HALT"
ACTION_FLATTEN: str = "FLATTEN"
VALID_ACTION_MODES: frozenset[str] = frozenset({
    ACTION_NORMAL,
    ACTION_REDUCE_ONLY,
    ACTION_HALT,
    ACTION_FLATTEN,
})
_ACTION_SEVERITY: Mapping[str, int] = {
    ACTION_NORMAL: 0,
    ACTION_REDUCE_ONLY: 1,
    ACTION_HALT: 2,
    ACTION_FLATTEN: 3,
}

# Cross-desk veto & constitutional policy constants (aligned with APEX Master Strategy & Waves 19-30)
APEX_SELF_DEFENCE_NO_HOLD: str = "APEX_SELF_DEFENCE_NO_HOLD"
BOX_STRESS_ELEVATED_BP: Decimal = _D("60")
BOX_STRESS_THRESHOLD_BP: Decimal = _D("100")
BOX_STRESS_CRISIS_BP: Decimal = _D("130")
R3_AUTO_CUT_CARRY_SPREAD_MIN_PCT: Decimal = _D("2.00")

DRIFT_PROGRAM_ID: str = "dRiftyHA39MWEi3m9aunc5MzRF1JYuBsbn6VPcn33UH"
DRIFT_BLOCKED_TOKENS: frozenset[str] = frozenset({
    "drift",
    "drift_v2",
    "drift-v2",
    "drift_protocol",
    "driftprotocol",
    DRIFT_PROGRAM_ID.lower(),
})

KAMINO_MAIN_MARKET: str = "7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF"
KAMINO_U64_MAX: int = (1 << 64) - 1
KAMINO_ASSUMED_FLASH_FEE_BP: Decimal = _D("1")
KAMINO_IDENTIFIERS: frozenset[str] = frozenset({
    "kamino",
    "klend",
    "kamino_lend",
    "kamino_lending",
    "solana_kamino_reserve_fee",
    KAMINO_MAIN_MARKET.lower(),
})

VERIFIED_ZERO_BP_FLASH_LENDERS: frozenset[str] = frozenset({
    "marginfi_v2",
    "solana_marginfi_v2_0bp",
    "morpho",
    "morpho_blue",
    "balancer_v3",
    "dydx",
    "uniswap_v4_flash",
})

LARGE_LIQUID_SYMBOLS: frozenset[str] = frozenset({
    "BTC",
    "ETH",
    "SOL",
    "XRP",
    "DOGE",
    "BNB",
    "AVAX",
    "LINK",
    "ADA",
    "SUI",
    "HYPE",
})

# Realistic one-way external execution cost (taker fee + half-spread/slippage in bps; no mid fills)
# Tuple: (large_liquid_total_bp, other_symbol_total_bp, initial_margin_frac)
VENUE_COST_SCHEDULE_BP: Mapping[str, tuple[Decimal, Decimal, Decimal]] = {
    "hyperliquid": (_D("6.5"), _D("10.5"), _D("0.20")),
    "hyperliquid_xyz": (_D("3.9"), _D("6.9"), _D("0.20")),
    "binance": (_D("7.0"), _D("11.0"), _D("0.20")),
    "bybit": (_D("8.0"), _D("11.5"), _D("0.20")),
    "okx": (_D("7.5"), _D("11.0"), _D("0.20")),
    "deribit": (_D("6.0"), _D("9.0"), _D("0.25")),
    "ibkr": (_D("2.5"), _D("4.5"), _D("0.15")),
    "upbit": (_D("9.0"), _D("13.0"), _D("0.50")),
    "polymarket": (_D("25.0"), _D("35.0"), _D("1.00")),
    "kalshi": (_D("20.0"), _D("30.0"), _D("1.00")),
    "mt5_demo": (_D("4.0"), _D("7.0"), _D("0.10")),
    "solana_jito": (_D("12.0"), _D("20.0"), _D("0.00")),
    "solana_bam": (_D("11.0"), _D("19.0"), _D("0.00")),
    "hyperevm": (_D("8.0"), _D("14.0"), _D("0.00")),
    "evm_multichain": (_D("9.0"), _D("15.0"), _D("0.00")),
    "sui_ptb": (_D("7.0"), _D("12.0"), _D("0.00")),
    "ofa_solver": (_D("5.0"), _D("8.0"), _D("0.00")),
    "aave_morpho": (_D("4.0"), _D("6.0"), _D("0.25")),
    "defi_curve": (_D("6.0"), _D("10.0"), _D("0.50")),
}
DEFAULT_VENUE_COST_BP: tuple[Decimal, Decimal, Decimal] = (_D("10.0"), _D("15.0"), _D("0.25"))

FACTOR_PROXY_SYMBOL: Mapping[str, str] = {
    "BTC_BETA": "BTC",
    "ETH_BETA": "ETH",
    "SOL_BETA": "SOL",
    "SPX_BETA": "xyz:SPX",
    "USD_RATES": "xyz:SPX",
}

# Declarative stack preset identifiers
PRESET_SOLO_POD: str = "SOLO_POD"
PRESET_CARRY_FADE_CORE: str = "CARRY_FADE_CORE"
PRESET_FULL_10_DESK_MASTER_FUND: str = "FULL_10_DESK_MASTER_FUND"
PRESET_ZERO_CAP_MEV_ARB_STACK: str = "ZERO_CAP_MEV_ARB_STACK"
PRESET_CROSS_EXCHANGE_GAP_STACK: str = "CROSS_EXCHANGE_GAP_STACK"
PRESET_CUSTOM_SELECT: str = "CUSTOM_SELECT"

STACK_PRESETS: Mapping[str, Mapping[str, Any]] = {
    PRESET_SOLO_POD: {
        "preset_id": PRESET_SOLO_POD,
        "title": "Solo Autonomous Pod",
        "description": "Run any single APEX strategy, engine, desk, or bot independently in isolated STANDALONE mode.",
        "default_execution_mode": MODE_STANDALONE,
        "pod_ids": ("carry_sameday",),
        "default_total_equity_usd": "100000",
    },
    PRESET_CARRY_FADE_CORE: {
        "preset_id": PRESET_CARRY_FADE_CORE,
        "title": "Carry x Fade x Box Core Stack",
        "description": "carry_sameday + BN_CARRY 4x ATR Regime + unfiltered weekend_fade + R1 European box financing.",
        "default_execution_mode": MODE_STACKED_FEDERATED,
        "pod_ids": (
            "carry_sameday",
            "bn_carry_atr4x_regime",
            "weekend_fade_unfiltered",
            "r1_box_financing",
        ),
        "default_total_equity_usd": "400000",
    },
    PRESET_FULL_10_DESK_MASTER_FUND: {
        "preset_id": PRESET_FULL_10_DESK_MASTER_FUND,
        "title": "Full 10-Desk Master Fund Stack",
        "description": "All 10 APEX Master Strategy desks stacked with Center Book internal crossing, shared collateral recycling, and cross-desk veto bus.",
        "default_execution_mode": MODE_STACKED_FEDERATED,
        "pod_ids": (
            "desk_01_trend",
            "desk_02_carry",
            "desk_03_fade_shocks",
            "desk_04_meme",
            "desk_05_liq_oracle",
            "desk_06_rate",
            "desk_07_ground_truth",
            "desk_08_session",
            "desk_09_prediction_weather",
            "desk_10_flow_distress",
        ),
        "default_total_equity_usd": "1000000",
    },
    PRESET_ZERO_CAP_MEV_ARB_STACK: {
        "preset_id": PRESET_ZERO_CAP_MEV_ARB_STACK,
        "title": "Zero-Capital MEV, Liquidator & Clean OFA Stack",
        "description": "Solana Jito/BAM + HyperEVM/EVM/Sui atomic arbs & flash-liquidators + clean OFA solvers ($0 principal collateral, Drift hard-blocked, Kamino 0-bp refused).",
        "default_execution_mode": MODE_STACKED_FEDERATED,
        "pod_ids": (
            "sol_jito_bam_atomic",
            "hyperevm_hypercore_arb",
            "evm_multichain_liq_arb",
            "sui_ptb_atomic_arb",
            "clean_ofa_intent_solver",
        ),
        "default_total_equity_usd": "5000",
    },
    PRESET_CROSS_EXCHANGE_GAP_STACK: {
        "preset_id": PRESET_CROSS_EXCHANGE_GAP_STACK,
        "title": "Cross-Exchange Structural Gap Stack",
        "description": "HL + Binance + Bybit + OKX + Deribit + Upbit + IBKR + Polymarket funding, basis, options-pin, KRW premium, overnight, and prediction-lag gap pods.",
        "default_execution_mode": MODE_STACKED_FEDERATED,
        "pod_ids": (
            "gap_hl_bn_funding_h7",
            "gap_bybit_okx_perp_basis",
            "gap_deribit_expiry_box",
            "gap_upbit_korea_premium",
            "gap_ibkr_spx_box_overnight",
            "gap_polymarket_public_lag",
        ),
        "default_total_equity_usd": "600000",
    },
    PRESET_CUSTOM_SELECT: {
        "preset_id": PRESET_CUSTOM_SELECT,
        "title": "Custom Mixed-Mode Composable Stack",
        "description": "Select any arbitrary subset of pods with per-pod capital & mode mix (e.g. 3 STACKED_FEDERATED pods alongside 2 STANDALONE pods in parallel).",
        "default_execution_mode": MODE_STACKED_FEDERATED,
        "pod_ids": (
            "carry_sameday",
            "bn_carry_atr4x_regime",
            "weekend_fade_unfiltered",
            "desk_01_trend",
            "gap_polymarket_public_lag",
        ),
        "default_total_equity_usd": "500000",
    },
}

APEX_TEN_DESK_PROBES: tuple[tuple[str, str, str], ...] = (
    ("trend", "Trend Desk (V1 ROC-reset & bayes_band)", "apex/roc_reset.py"),
    ("carry", "Carry Desk (carry_sameday & BN_CARRY)", "apex/master_fund_compound_study.py"),
    ("fade", "Fade & Shocks Desk (weekend_fade & breakers)", "apex/fade_forward.py"),
    ("meme", "Meme Desk (Meme Shield & M1-M10)", "apex/meme_desk/sniper_engine.py"),
    ("liq_oracle", "Liquidation & Oracle Desk (O1-O4)", "apex/liq_desk/cascade_and_radar.py"),
    ("rate", "Rate Desk (R1-R3 European Box Map)", "apex/rates/usd_rate_map.py"),
    ("ground_truth", "Ground-Truth Desk (G1-G3 Thermal & Unlocks)", "apex/ground_truth/thermal_and_onchain.py"),
    ("session", "Session Desk (S1-S3 Overnight & Sessions)", "apex/sessions/session_desk.py"),
    ("prediction", "Prediction & Weather Desk (I2 Ensemble)", "apex/weather_markets.py"),
    ("flow", "Flow & Distress Desk (TWAP & Depeg)", "apex/flow_calendar_desk.py"),
)

APEX_STANDALONE_BOT_DIRS: tuple[str, ...] = (
    "mev_bot",
    "sui_mev_bot",
    "keepers_evm",
    "evm_hidden_edges_bot",
    "univ4_fluid_bot",
    "oracle_rebase_bot",
    "pga_gas_optimizer",
    "sol_jito_bot",
    "meme_jito_bot",
    "stablecoin_depeg_bot",
    "hypercore_evm_arb",
)

# Regex & viewer-safety patterns
_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,95}$")
_SAFE_TEXT_RE = re.compile(r"^[^\x00-\x1f\x7f]{0,240}$")
_ADDRESS_RE = re.compile(
    r"(?<![0-9A-Za-z])0[xX]([0-9a-fA-F]{4})[0-9a-fA-F]{32}([0-9a-fA-F]{4})(?![0-9A-Za-z])"
)
_LONG_HEX_RE = re.compile(r"0[xX][0-9a-fA-F]{41,}")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HOST_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|/(?:Users|home|root|etc|var)/)")
_SECRET_VALUE_RE = re.compile(
    r"(?:\bBearer\s+[A-Za-z0-9._~+/=-]{12,}|-----BEGIN [A-Z0-9 ]*KEY-----|"
    r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|\bgh[pousr]_[A-Za-z0-9]{16,}\b|"
    r"\bAKIA[0-9A-Z]{16}\b|https?://[^\s'\"`<>)]*(?:api[-_]?key|token|secret)=)",
    re.IGNORECASE,
)
_FORBIDDEN_KEY_TOKENS: tuple[str, ...] = (
    "privkey",
    "privatekey",
    "secret",
    "mnemonic",
    "seedphrase",
    "apikey",
    "password",
    "passphrase",
    "credential",
    "bearertoken",
    "accesstoken",
    "signingkey",
    "walletkey",
    "customerorder",
    "customerid",
    "cloid",
    "email",
    "phone",
    "passport",
    "ssn",
)
_EXCLUDED_DISCOVERY_NAMES: frozenset[str] = frozenset({
    "run.ps1",
    ".env",
    "token",
    "viewers.json",
    "remote.json",
    "mainnet.env",
    "testnet.env",
})
_PAPER_SUMMARY_FILENAMES: tuple[str, ...] = (
    "last_run.json",
    "latest.json",
    "status.json",
)


# ---------------------------------------------------------------------------
# Fail-closed exceptions
# ---------------------------------------------------------------------------


class PodStackValidationError(ValueError):
    """Fail-closed validation error carrying a deterministic machine code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"[{code}] {message}")


class PodSafetyRefusalError(PodStackValidationError):
    """Raised when a constitutional safety boundary is violated (Drift, Kamino 0-bp, MT5 live, privacy)."""


# ---------------------------------------------------------------------------
# Strict Decimal, integer, identifier & viewer-safety validation helpers
# ---------------------------------------------------------------------------


def _req_dec(
    value: Any,
    field_name: str,
    *,
    min_val: Decimal | None = None,
    max_val: Decimal | None = None,
    allow_zero: bool = True,
) -> Decimal:
    """Strictly parse Decimal (rejects raw float, bool, None, NaN, sNaN, Inf)."""
    if isinstance(value, bool) or isinstance(value, float) or value is None:
        raise PodStackValidationError(
            "INVALID_DECIMAL_TYPE",
            f"{field_name} must be exact Decimal/int/str, got {type(value).__name__}",
        )
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise PodStackValidationError("EMPTY_DECIMAL", f"{field_name} is empty")
        try:
            dec = Decimal(raw)
        except InvalidOperation as exc:
            raise PodStackValidationError("MALFORMED_DECIMAL", f"{field_name} is not a valid Decimal") from exc
    else:
        raise PodStackValidationError(
            "INVALID_DECIMAL_TYPE",
            f"{field_name} unsupported type {type(value).__name__}",
        )

    if not dec.is_finite():
        raise PodStackValidationError("NON_FINITE_DECIMAL", f"{field_name} must be finite")
    if abs(dec) > _MAX_ABS:
        raise PodStackValidationError("DECIMAL_MAGNITUDE_EXCEEDED", f"{field_name} exceeds bound {_MAX_ABS}")
    if not allow_zero and dec == _ZERO:
        raise PodStackValidationError("ZERO_NOT_ALLOWED", f"{field_name} must be non-zero")
    if min_val is not None and dec < min_val:
        raise PodStackValidationError("DECIMAL_BELOW_MIN", f"{field_name} ({dec}) < {min_val}")
    if max_val is not None and dec > max_val:
        raise PodStackValidationError("DECIMAL_ABOVE_MAX", f"{field_name} ({dec}) > {max_val}")
    return _ZERO if dec == _ZERO else dec


def _req_int(
    value: Any,
    field_name: str,
    *,
    min_val: int | None = None,
    max_val: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PodStackValidationError(
            "INVALID_INT_TYPE",
            f"{field_name} must be int, got {type(value).__name__}",
        )
    if min_val is not None and value < min_val:
        raise PodStackValidationError("INT_BELOW_MIN", f"{field_name} ({value}) < {min_val}")
    if max_val is not None and value > max_val:
        raise PodStackValidationError("INT_ABOVE_MAX", f"{field_name} ({value}) > {max_val}")
    return value


def _req_ident(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not _IDENT_RE.fullmatch(value.strip()):
        raise PodStackValidationError("INVALID_IDENTIFIER", f"{field_name} is not a valid safe identifier")
    return value.strip()


def _req_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not _SAFE_TEXT_RE.fullmatch(value):
        raise PodStackValidationError("INVALID_TEXT", f"{field_name} contains unsafe or oversized text")
    return value


def _q(val: Decimal, quant: Decimal = _Q4, rounding: str = ROUND_HALF_EVEN) -> Decimal:
    with localcontext(_CTX):
        out = val.quantize(quant, rounding=rounding)
        return _ZERO if out == _ZERO else out


def _dstr(val: Decimal, quant: Decimal | None = _Q4) -> str:
    v = _ZERO if val == _ZERO else val
    if quant is not None:
        v = _q(v, quant)
    s = format(v, "f")
    return "0" if s in ("-0", "-0.0", "-0.00", "-0.0000", "-0.000000", "-0.00000000") else s


def _exact_dstr(val: Decimal) -> str:
    v = _ZERO if val == _ZERO else val.normalize()
    s = format(v, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _norm_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


def _mask_evm_addresses(text: str) -> str:
    return _ADDRESS_RE.sub(r"0x\1...\2", text)


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _sha256_canonical(payload: Any) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def find_viewer_safety_violations(payload: Any, *, path: str = "$") -> list[str]:
    """Recursively audit a snapshot payload for forbidden keys, unmasked addresses, secrets, or host paths."""
    violations: list[str] = []
    if isinstance(payload, Mapping):
        for k, v in payload.items():
            ks = str(k)
            nk = _norm_key(ks)
            if any(tok in nk for tok in _FORBIDDEN_KEY_TOKENS):
                violations.append(f"FORBIDDEN_KEY:{path}.{ks}")
                continue
            violations.extend(find_viewer_safety_violations(v, path=f"{path}.{ks}"))
    elif isinstance(payload, (list, tuple)):
        for idx, item in enumerate(payload):
            violations.extend(find_viewer_safety_violations(item, path=f"{path}[{idx}]"))
    elif isinstance(payload, float):
        violations.append(f"RAW_FLOAT_DISALLOWED:{path}")
    elif isinstance(payload, str):
        if _LONG_HEX_RE.search(payload):
            violations.append(f"LONG_HEX_LITERAL:{path}")
        if _ADDRESS_RE.search(payload):
            violations.append(f"UNMASKED_EVM_ADDRESS:{path}")
        if _SECRET_VALUE_RE.search(payload):
            violations.append(f"SECRET_PATTERN:{path}")
        if _HOST_PATH_RE.search(payload):
            violations.append(f"HOST_PATH_LEAK:{path}")
    return violations


def sanitize_viewer_text(text: str) -> str:
    """Mask EVM addresses and fail closed on secret patterns or host path leaks."""
    if _LONG_HEX_RE.search(text) or _SECRET_VALUE_RE.search(text):
        raise PodSafetyRefusalError("VIEWER_SECRET_REFUSED", "Refusing secret/long-hex content in viewer output")
    if _HOST_PATH_RE.search(text):
        raise PodSafetyRefusalError("VIEWER_HOST_PATH_REFUSED", "Refusing host filesystem path in viewer output")
    return _mask_evm_addresses(text)


def _is_drift_identifier(raw: str | None) -> bool:
    if not raw:
        return False
    norm = raw.strip().lower()
    if norm in DRIFT_BLOCKED_TOKENS:
        return True
    parts = re.split(r"[^a-z0-9]+", norm)
    return "drift" in parts or "driftv2" in parts or DRIFT_PROGRAM_ID.lower() in norm


def _is_kamino_identifier(raw: str | None) -> bool:
    if not raw:
        return False
    norm = raw.strip().lower()
    if norm in KAMINO_IDENTIFIERS:
        return True
    parts = re.split(r"[^a-z0-9]+", norm)
    return "kamino" in parts or "klend" in parts or KAMINO_MAIN_MARKET.lower() in norm


def _venue_cost_bp(venue: str, symbol: str) -> Decimal:
    base_sym = symbol.split(":")[-1].upper()
    large_bp, other_bp, _ = VENUE_COST_SCHEDULE_BP.get(venue.lower(), DEFAULT_VENUE_COST_BP)
    return large_bp if base_sym in LARGE_LIQUID_SYMBOLS else other_bp


def _venue_margin_frac(venue: str) -> Decimal:
    _, _, margin_frac = VENUE_COST_SCHEDULE_BP.get(venue.lower(), DEFAULT_VENUE_COST_BP)
    return margin_frac


def _clamp_risk_reducing_only(current_pos: Decimal, desired_pos: Decimal) -> Decimal:
    """Return desired_pos clamped strictly to [0, current_pos] (or [current_pos, 0]).

    Guarantees risk additions and sign-flips across zero are blocked while every
    risk-reducing move toward zero (including full close to 0) passes untouched.
    """
    if current_pos == _ZERO:
        return _ZERO
    if current_pos > _ZERO:
        if desired_pos <= _ZERO:
            return _ZERO
        return min(desired_pos, current_pos)
    # current_pos < 0
    if desired_pos >= _ZERO:
        return _ZERO
    return max(desired_pos, current_pos)


def _is_purely_risk_reducing(current_pos: Decimal, target_pos: Decimal) -> bool:
    """True iff target_pos strictly reduces |current_pos| without flipping across zero."""
    if current_pos == _ZERO:
        return False
    if current_pos > _ZERO:
        return _ZERO <= target_pos < current_pos
    return current_pos < target_pos <= _ZERO


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AutonomousPodUnit:
    """Universal self-managing pod contract wrapping any APEX strategy, desk, bot, mesh, or stack."""

    pod_id: str
    category: str
    venues: tuple[str, ...]
    allocated_capital_usd: Decimal
    execution_mode: str = MODE_STACKED_FEDERATED
    max_drawdown_pct: Decimal = _D("10.0")
    daily_loss_limit_pct: Decimal = _D("3.0")
    alpha_half_life_sec: Decimal = _D("3600")
    desired_positions: Mapping[str, Decimal] = field(default_factory=dict)
    current_positions: Mapping[str, Decimal] = field(default_factory=dict)
    display_name: str = ""
    desk_id: str = ""
    max_leverage: Decimal = _D("2.0")
    equity_usd: Decimal | None = None
    peak_equity_usd: Decimal | None = None
    daily_pnl_usd: Decimal = _ZERO
    realized_pnl_usd: Decimal = _ZERO
    sharpe_estimate: Decimal = _ZERO
    max_dd_observed_pct: Decimal = _ZERO
    telemetry_ts_ms: int = SAMPLE_NOW_MS - 1_000
    max_telemetry_age_ms: int = 60_000
    action_mode: str = ACTION_NORMAL
    throttle_ratio: Decimal = _D("0.50")
    throttle_scale: Decimal = _D("0.50")
    zero_capital_atomic: bool = False
    atomic_notional_cap_usd: Decimal = _ZERO
    flash_lender: str | None = None
    flash_fee_bp: Decimal | None = None
    flash_loan_fee_sf: int | None = None
    option_exercise_style: str | None = None
    mt5_account_mode: str | None = None
    factor_exposures: Mapping[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class PodEvaluation:
    """Output of `PodSelfManager.evaluate_pod` for a single pod."""

    pod_id: str
    display_name: str
    category: str
    desk_id: str
    execution_mode: str
    effective_action_mode: str
    self_state: str
    allocated_capital_usd: Decimal
    equity_usd: Decimal
    peak_equity_usd: Decimal
    current_drawdown_pct: Decimal
    max_dd_observed_pct: Decimal
    daily_pnl_usd: Decimal
    daily_loss_pct: Decimal
    realized_pnl_usd: Decimal
    sharpe_estimate: Decimal
    alpha_half_life_sec: Decimal
    telemetry_age_ms: int
    stale_fail_closed: bool
    self_risk_scale: Decimal
    max_gross_notional_usd: Decimal
    current_positions: Mapping[str, Decimal]
    desired_positions: Mapping[str, Decimal]
    approved_targets: Mapping[str, Decimal]
    approved_deltas: Mapping[str, Decimal]
    reduce_only_symbols: frozenset[str]
    blocked_addition_symbols: frozenset[str]
    standalone_gross_turnover_usd: Decimal
    standalone_post_gross_usd: Decimal
    zero_capital_atomic: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class VetoBusInputs:
    """Shared cross-desk risk & compliance veto bus inputs."""

    o4_attacked_symbols: frozenset[str] = frozenset()
    r2_box_stress_bp: Decimal | None = _D("35")
    require_r2_box_stress: bool = False
    r2_carry_minus_box_pct: Decimal | None = _D("8.0")
    twap_working_symbols: frozenset[str] = frozenset()
    o2_cascade_symbols: frozenset[str] = frozenset()
    global_action_mode: str = ACTION_NORMAL
    veto_ts_ms: int | None = None
    max_veto_age_ms: int = 3_600_000
    max_net_factor_exposure_usd: Mapping[str, Decimal] = field(default_factory=dict)
    enable_factor_neutralization: bool = True
    apply_cross_desk_vetoes_to_standalone: bool = False


@dataclass(frozen=True)
class VetoEvent:
    """Single deterministic veto or constitutional refusal emitted by the Cross-Desk Veto Bus."""

    code: str
    severity: str
    pod_id: str | None
    symbol: str | None
    action_taken: str
    multiplier: Decimal
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "pod_id": self.pod_id,
            "symbol": self.symbol,
            "action_taken": self.action_taken,
            "multiplier": _dstr(self.multiplier, _Q4),
            "detail": sanitize_viewer_text(self.detail),
        }


@dataclass(frozen=True)
class InternalCrossFill:
    """Zero-external-fee Center Book peer-to-peer internal cross between two federated pods."""

    symbol: str
    buy_pod_id: str
    sell_pod_id: str
    notional_usd: Decimal
    quantity: Decimal
    mid_price_usd: Decimal
    buyer_cost_bp: Decimal
    seller_cost_bp: Decimal
    buyer_saved_usd: Decimal
    seller_saved_usd: Decimal
    total_saved_usd: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "buy_pod_id": self.buy_pod_id,
            "sell_pod_id": self.sell_pod_id,
            "notional_usd": _exact_dstr(self.notional_usd),
            "quantity": _dstr(self.quantity, _Q8),
            "mid_price_usd": _exact_dstr(self.mid_price_usd),
            "external_fee_bp": "0",
            "buyer_avoided_cost_bp": _dstr(self.buyer_cost_bp, _Q2),
            "seller_avoided_cost_bp": _dstr(self.seller_cost_bp, _Q2),
            "buyer_saved_usd": _dstr(self.buyer_saved_usd, _Q4),
            "seller_saved_usd": _dstr(self.seller_saved_usd, _Q4),
            "total_saved_usd": _dstr(self.total_saved_usd, _Q4),
        }


@dataclass(frozen=True)
class ExternalOrderTicket:
    """Paper-shadow external order ticket (either STANDALONE isolated or STACKED_FEDERATED net residual)."""

    ticket_id: str
    execution_scope: str
    venue: str
    symbol: str
    side: str
    notional_usd: Decimal
    signed_notional_usd: Decimal
    quantity: Decimal
    mid_price_usd: Decimal
    estimated_cost_bp: Decimal
    estimated_cost_usd: Decimal
    reduce_only: bool
    contributing_pod_ids: tuple[str, ...]
    pod_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "execution_scope": self.execution_scope,
            "venue": self.venue,
            "symbol": self.symbol,
            "side": self.side,
            "notional_usd": _exact_dstr(self.notional_usd),
            "signed_notional_usd": _exact_dstr(self.signed_notional_usd),
            "quantity": _dstr(self.quantity, _Q8),
            "mid_price_usd": _exact_dstr(self.mid_price_usd),
            "estimated_cost_bp": _dstr(self.estimated_cost_bp, _Q2),
            "estimated_cost_usd": _dstr(self.estimated_cost_usd, _Q4),
            "reduce_only": self.reduce_only,
            "contributing_pod_ids": list(self.contributing_pod_ids),
            "pod_id": self.pod_id,
        }


# ---------------------------------------------------------------------------
# Validation of AutonomousPodUnit
# ---------------------------------------------------------------------------


def validate_pod_unit(pod: AutonomousPodUnit) -> AutonomousPodUnit:
    """Strictly validate all fields of an `AutonomousPodUnit` (fail-closed)."""
    if not isinstance(pod, AutonomousPodUnit):
        raise PodStackValidationError("INVALID_POD_OBJECT", "pod must be AutonomousPodUnit")

    pod_id = _req_ident(pod.pod_id, "pod_id")
    display_name = sanitize_viewer_text(_req_text(pod.display_name or pod_id, "display_name"))
    category = str(pod.category).strip().lower()
    if category not in VALID_POD_CATEGORIES:
        raise PodStackValidationError("INVALID_POD_CATEGORY", f"Invalid category {pod.category!r}")

    if not pod.venues or not isinstance(pod.venues, (tuple, list)):
        raise PodStackValidationError("EMPTY_VENUES", f"pod {pod_id} requires at least one venue")
    clean_venues = tuple(_req_ident(v, f"{pod_id}.venue") for v in pod.venues)

    mode = str(pod.execution_mode).strip().upper()
    if mode not in VALID_EXECUTION_MODES:
        raise PodStackValidationError("INVALID_EXECUTION_MODE", f"Invalid execution_mode {pod.execution_mode!r}")

    action_mode = str(pod.action_mode).strip().upper()
    if action_mode not in VALID_ACTION_MODES:
        raise PodStackValidationError("INVALID_ACTION_MODE", f"Invalid action_mode {pod.action_mode!r}")

    alloc = _req_dec(pod.allocated_capital_usd, f"{pod_id}.allocated_capital_usd", min_val=_ZERO)
    max_dd = _req_dec(pod.max_drawdown_pct, f"{pod_id}.max_drawdown_pct", min_val=_D("0.01"), max_val=_HUNDRED)
    daily_lim = _req_dec(pod.daily_loss_limit_pct, f"{pod_id}.daily_loss_limit_pct", min_val=_D("0.01"), max_val=_HUNDRED)
    half_life = _req_dec(pod.alpha_half_life_sec, f"{pod_id}.alpha_half_life_sec", min_val=_D("0.001"))
    max_lev = _req_dec(pod.max_leverage, f"{pod_id}.max_leverage", min_val=_D("0.01"), max_val=_D("50"))
    daily_pnl = _req_dec(pod.daily_pnl_usd, f"{pod_id}.daily_pnl_usd")
    realized_pnl = _req_dec(pod.realized_pnl_usd, f"{pod_id}.realized_pnl_usd")
    sharpe = _req_dec(pod.sharpe_estimate, f"{pod_id}.sharpe_estimate", min_val=_D("-100"), max_val=_D("100"))
    max_dd_obs = _req_dec(pod.max_dd_observed_pct, f"{pod_id}.max_dd_observed_pct", min_val=_ZERO, max_val=_HUNDRED)
    throttle_ratio = _req_dec(pod.throttle_ratio, f"{pod_id}.throttle_ratio", min_val=_D("0.05"), max_val=_ONE)
    throttle_scale = _req_dec(pod.throttle_scale, f"{pod_id}.throttle_scale", min_val=_D("0.05"), max_val=_ONE)
    atomic_cap = _req_dec(pod.atomic_notional_cap_usd, f"{pod_id}.atomic_notional_cap_usd", min_val=_ZERO)

    eq = alloc if pod.equity_usd is None else _req_dec(pod.equity_usd, f"{pod_id}.equity_usd", min_val=_ZERO)
    peak_default = max(alloc, eq)
    peak = peak_default if pod.peak_equity_usd is None else _req_dec(pod.peak_equity_usd, f"{pod_id}.peak_equity_usd", min_val=_ZERO)
    if peak < eq:
        peak = eq

    ts_ms = _req_int(pod.telemetry_ts_ms, f"{pod_id}.telemetry_ts_ms", min_val=0, max_val=_MAX_EPOCH_MS)
    max_age = _req_int(pod.max_telemetry_age_ms, f"{pod_id}.max_telemetry_age_ms", min_val=1, max_val=86_400_000 * 30)

    if not isinstance(pod.zero_capital_atomic, bool):
        raise PodStackValidationError("INVALID_BOOL", f"{pod_id}.zero_capital_atomic must be bool")

    if not isinstance(pod.desired_positions, Mapping) or not isinstance(pod.current_positions, Mapping):
        raise PodStackValidationError("INVALID_POSITIONS_MAP", f"{pod_id} positions must be mappings")
    desired: dict[str, Decimal] = {}
    for sym, val in sorted(pod.desired_positions.items()):
        s_clean = _req_ident(sym, f"{pod_id}.desired_symbol")
        desired[s_clean] = _req_dec(val, f"{pod_id}.desired[{s_clean}]")
    current: dict[str, Decimal] = {}
    for sym, val in sorted(pod.current_positions.items()):
        s_clean = _req_ident(sym, f"{pod_id}.current_symbol")
        current[s_clean] = _req_dec(val, f"{pod_id}.current[{s_clean}]")

    if not isinstance(pod.factor_exposures, Mapping):
        raise PodStackValidationError("INVALID_FACTOR_MAP", f"{pod_id}.factor_exposures must be mapping")
    factors: dict[str, Decimal] = {}
    for f_name, f_val in sorted(pod.factor_exposures.items()):
        fn = _req_ident(f_name, f"{pod_id}.factor")
        factors[fn] = _req_dec(f_val, f"{pod_id}.factor[{fn}]", min_val=_D("-10"), max_val=_D("10"))

    desk_id = _req_ident(pod.desk_id, f"{pod_id}.desk_id") if pod.desk_id else ""
    flash_lender = _req_ident(pod.flash_lender, f"{pod_id}.flash_lender") if pod.flash_lender else None
    flash_fee_bp = (
        None
        if pod.flash_fee_bp is None
        else _req_dec(pod.flash_fee_bp, f"{pod_id}.flash_fee_bp", min_val=_ZERO, max_val=_D("5000"))
    )
    flash_sf = (
        None
        if pod.flash_loan_fee_sf is None
        else _req_int(pod.flash_loan_fee_sf, f"{pod_id}.flash_loan_fee_sf", min_val=0, max_val=KAMINO_U64_MAX)
    )
    opt_style = pod.option_exercise_style.strip().upper() if isinstance(pod.option_exercise_style, str) and pod.option_exercise_style.strip() else None
    mt5_mode = pod.mt5_account_mode.strip().upper() if isinstance(pod.mt5_account_mode, str) and pod.mt5_account_mode.strip() else None

    return AutonomousPodUnit(
        pod_id=pod_id,
        category=category,
        venues=clean_venues,
        allocated_capital_usd=alloc,
        execution_mode=mode,
        max_drawdown_pct=max_dd,
        daily_loss_limit_pct=daily_lim,
        alpha_half_life_sec=half_life,
        desired_positions=desired,
        current_positions=current,
        display_name=display_name,
        desk_id=desk_id,
        max_leverage=max_lev,
        equity_usd=eq,
        peak_equity_usd=peak,
        daily_pnl_usd=daily_pnl,
        realized_pnl_usd=realized_pnl,
        sharpe_estimate=sharpe,
        max_dd_observed_pct=max_dd_obs,
        telemetry_ts_ms=ts_ms,
        max_telemetry_age_ms=max_age,
        action_mode=action_mode,
        throttle_ratio=throttle_ratio,
        throttle_scale=throttle_scale,
        zero_capital_atomic=pod.zero_capital_atomic,
        atomic_notional_cap_usd=atomic_cap,
        flash_lender=flash_lender,
        flash_fee_bp=flash_fee_bp,
        flash_loan_fee_sf=flash_sf,
        option_exercise_style=opt_style,
        mt5_account_mode=mt5_mode,
        factor_exposures=factors,
    )


# ---------------------------------------------------------------------------
# 1. Self-Management Engine (PodSelfManager)
# ---------------------------------------------------------------------------


class PodSelfManager:
    """Autonomous per-pod risk, drawdown, daily-loss, leverage & telemetry governor.

    Runs identically whether a pod executes in `STANDALONE` or `STACKED_FEDERATED`
    mode, ensuring every pod protects its own capital envelope without external
    intervention while unconditionally preserving `reduce_only` / `HALT` / `FLATTEN`
    immunity.
    """

    @staticmethod
    def evaluate_pod(
        pod: AutonomousPodUnit,
        *,
        now_ms: int,
        global_action_mode: str = ACTION_NORMAL,
    ) -> PodEvaluation:
        p = validate_pod_unit(pod)
        now = _req_int(now_ms, "now_ms", min_val=0, max_val=_MAX_EPOCH_MS)
        g_action = str(global_action_mode).strip().upper()
        if g_action not in VALID_ACTION_MODES:
            raise PodStackValidationError("INVALID_GLOBAL_ACTION", f"Invalid global_action_mode {global_action_mode!r}")

        effective_action = (
            g_action if _ACTION_SEVERITY[g_action] >= _ACTION_SEVERITY[p.action_mode] else p.action_mode
        )

        with localcontext(_CTX):
            eq = p.equity_usd if p.equity_usd is not None else p.allocated_capital_usd
            peak = p.peak_equity_usd if p.peak_equity_usd is not None else max(p.allocated_capital_usd, eq)
            current_dd_pct = ((peak - eq) / peak * _HUNDRED) if peak > _ZERO and eq < peak else _ZERO
            observed_max_dd = max(p.max_dd_observed_pct, current_dd_pct)

            loss_denom = p.allocated_capital_usd if p.allocated_capital_usd > _ZERO else peak
            daily_loss_pct = ((-p.daily_pnl_usd) / loss_denom * _HUNDRED) if (p.daily_pnl_usd < _ZERO and loss_denom > _ZERO) else _ZERO

            telemetry_age_ms = now - p.telemetry_ts_ms
            telemetry_future = p.telemetry_ts_ms > now
            telemetry_stale = telemetry_future or (telemetry_age_ms > p.max_telemetry_age_ms)

            reasons: list[str] = []
            dd_breach = current_dd_pct >= p.max_drawdown_pct
            daily_breach = daily_loss_pct >= p.daily_loss_limit_pct
            dd_throttle = current_dd_pct >= (p.max_drawdown_pct * p.throttle_ratio)
            daily_throttle = daily_loss_pct >= (p.daily_loss_limit_pct * p.throttle_ratio)

            if dd_breach:
                reasons.append("POD_MAX_DRAWDOWN_BREACH")
            if daily_breach:
                reasons.append("POD_DAILY_LOSS_LIMIT_BREACH")
            if telemetry_future:
                reasons.append("FUTURE_TELEMETRY_FAIL_CLOSED")
            elif telemetry_stale:
                reasons.append("STALE_TELEMETRY_FAIL_CLOSED")

            # Determine canonical self-management state and risk-adding scale
            if effective_action in (ACTION_FLATTEN, ACTION_HALT, ACTION_REDUCE_ONLY):
                self_state = STATE_REDUCE_ONLY_EXIT
                self_risk_scale = _ZERO
                reasons.append(f"EFFECTIVE_{effective_action}_UNBLOCKED")
            elif dd_breach or daily_breach:
                self_state = STATE_SELF_STOPPED_DD
                self_risk_scale = _ZERO
            elif telemetry_stale:
                self_state = STATE_REDUCE_ONLY_EXIT
                self_risk_scale = _ZERO
            elif p.execution_mode in (MODE_PAUSED, MODE_SHADOW_OBSERVE):
                self_state = STATE_HEALTHY
                self_risk_scale = _ZERO
                reasons.append(f"MODE_{p.execution_mode}_NO_NEW_RISK")
            elif dd_throttle or daily_throttle:
                self_state = STATE_THROTTLED
                self_risk_scale = p.throttle_scale
                if dd_throttle:
                    reasons.append("POD_DRAWDOWN_SOFT_THROTTLE")
                if daily_throttle:
                    reasons.append("POD_DAILY_LOSS_SOFT_THROTTLE")
            else:
                self_state = STATE_HEALTHY
                self_risk_scale = _ONE

            all_symbols = sorted(set(p.current_positions.keys()) | set(p.desired_positions.keys()))
            prelim_targets: dict[str, Decimal] = {}
            reduce_only_syms: set[str] = set()
            blocked_add_syms: set[str] = set()

            for sym in all_symbols:
                cur = p.current_positions.get(sym, _ZERO)
                des = p.desired_positions.get(sym, _ZERO)

                if effective_action == ACTION_FLATTEN:
                    tgt = _ZERO
                    if cur != _ZERO:
                        reduce_only_syms.add(sym)
                elif self_risk_scale == _ZERO:
                    # Hard-stopped, HALT, REDUCE_ONLY, stale telemetry, PAUSED, or SHADOW_OBSERVE:
                    # NEVER block risk reductions; block all risk additions & zero-crossings.
                    tgt = _clamp_risk_reducing_only(cur, des)
                    if _is_purely_risk_reducing(cur, tgt):
                        reduce_only_syms.add(sym)
                    if tgt != des:
                        blocked_add_syms.add(sym)
                elif self_risk_scale < _ONE:
                    # Soft throttle (strictly continuous & monotonic in des):
                    # Preserve holds and 100% of risk reductions; scale only risk-adding increments.
                    if _is_purely_risk_reducing(cur, des) or des == cur:
                        tgt = des
                        if _is_purely_risk_reducing(cur, tgt):
                            reduce_only_syms.add(sym)
                    elif cur != _ZERO and ((cur > _ZERO and des > cur) or (cur < _ZERO and des < cur)):
                        tgt = cur + _q((des - cur) * self_risk_scale, _Q4, rounding=ROUND_DOWN)
                    else:
                        # Opening from 0 or flipping across 0: close to 0 is 100% preserved, new risk scaled.
                        tgt = _q(des * self_risk_scale, _Q4, rounding=ROUND_DOWN)
                        if _is_purely_risk_reducing(cur, tgt):
                            reduce_only_syms.add(sym)
                else:
                    tgt = des
                    if _is_purely_risk_reducing(cur, tgt):
                        reduce_only_syms.add(sym)

                prelim_targets[sym] = tgt

            # Leverage / notional envelope enforcement (NEVER blocks or shrinks purely reduce-only moves!)
            max_gross = (
                p.atomic_notional_cap_usd
                if p.zero_capital_atomic
                else (p.allocated_capital_usd * p.max_leverage)
            )

            # Separate risk-reducing legs (immune) from risk-adding / holding legs
            fixed_gross = _ZERO
            adding_syms: list[str] = []
            adding_gross = _ZERO
            for sym in all_symbols:
                cur = p.current_positions.get(sym, _ZERO)
                tgt = prelim_targets[sym]
                if _is_purely_risk_reducing(cur, tgt) or tgt == cur:
                    fixed_gross += abs(tgt)
                else:
                    adding_syms.append(sym)
                    adding_gross += abs(tgt)

            approved_targets = dict(prelim_targets)
            if adding_syms and (fixed_gross + adding_gross) > max_gross:
                reasons.append("POD_LEVERAGE_CAP_SCALED")
                headroom = max(_ZERO, max_gross - fixed_gross)
                if headroom == _ZERO:
                    for sym in adding_syms:
                        cur = p.current_positions.get(sym, _ZERO)
                        approved_targets[sym] = _clamp_risk_reducing_only(cur, approved_targets[sym])
                        blocked_add_syms.add(sym)
                else:
                    scale = headroom / adding_gross
                    for sym in adding_syms:
                        cur = p.current_positions.get(sym, _ZERO)
                        raw_scaled = approved_targets[sym] * scale
                        # Round down toward zero so capped gross NEVER exceeds max_gross
                        approved_targets[sym] = _q(raw_scaled, _Q4, rounding=ROUND_DOWN)
                        if approved_targets[sym] != prelim_targets[sym]:
                            blocked_add_syms.add(sym)
                        if _is_purely_risk_reducing(cur, approved_targets[sym]):
                            reduce_only_syms.add(sym)

            approved_deltas: dict[str, Decimal] = {}
            gross_turnover = _ZERO
            post_gross = _ZERO
            for sym in all_symbols:
                cur = p.current_positions.get(sym, _ZERO)
                tgt = approved_targets[sym]
                delta = tgt - cur
                post_gross += abs(tgt)
                if delta != _ZERO:
                    approved_deltas[sym] = delta
                    gross_turnover += abs(delta)
                    if _is_purely_risk_reducing(cur, tgt):
                        reduce_only_syms.add(sym)

        return PodEvaluation(
            pod_id=p.pod_id,
            display_name=p.display_name,
            category=p.category,
            desk_id=p.desk_id,
            execution_mode=p.execution_mode,
            effective_action_mode=effective_action,
            self_state=self_state,
            allocated_capital_usd=p.allocated_capital_usd,
            equity_usd=eq,
            peak_equity_usd=peak,
            current_drawdown_pct=current_dd_pct,
            max_dd_observed_pct=observed_max_dd,
            daily_pnl_usd=p.daily_pnl_usd,
            daily_loss_pct=daily_loss_pct,
            realized_pnl_usd=p.realized_pnl_usd,
            sharpe_estimate=p.sharpe_estimate,
            alpha_half_life_sec=p.alpha_half_life_sec,
            telemetry_age_ms=telemetry_age_ms,
            stale_fail_closed=telemetry_stale,
            self_risk_scale=self_risk_scale,
            max_gross_notional_usd=max_gross,
            current_positions=dict(p.current_positions),
            desired_positions=dict(p.desired_positions),
            approved_targets=approved_targets,
            approved_deltas=approved_deltas,
            reduce_only_symbols=frozenset(reduce_only_syms),
            blocked_addition_symbols=frozenset(blocked_add_syms),
            standalone_gross_turnover_usd=gross_turnover,
            standalone_post_gross_usd=post_gross,
            zero_capital_atomic=p.zero_capital_atomic,
            reasons=tuple(dict.fromkeys(reasons)),
        )


# ---------------------------------------------------------------------------
# 2. Shared Cross-Desk Veto Bus (CrossDeskVetoBus)
# ---------------------------------------------------------------------------


class CrossDeskVetoBus:
    """Shared cross-desk risk & constitutional compliance veto bus.

    Enforces:
      - Drift protocol hard-block (`DRIFT_PROTOCOL_HARD_BLOCKED`)
      - Kamino 0-bp flash-fee refusal (`KAMINO_ZERO_FLASH_FEE_UNVERIFIED` / `KAMINO_FLASH_LOAN_DISABLED`)
      - MT5 live execution block (`LIVE_MT5_FORBIDDEN`)
      - American box-spread option refusal (`AMERICAN_OPTION_ASSIGNMENT_RISK`)
      - O4 manipulation radar self-defence (`O4_APEX_SELF_DEFENCE_NO_HOLD`)
      - R2 European box-spread stress scaling (`60 bp -> 0.75x`, `100 bp -> 0.50x`, `130 bp -> 0.25x`)
      - R3 carry-minus-box auto-cut (`< 2.00%/yr`)
      - Coupling C04 (working TWAP fade veto) & C11 (O2 liquidation cascade fade veto)

    Invariant: Risk-reducing deltas (`reduce_only`, `HALT`, `FLATTEN`) are NEVER blocked.
    """

    @staticmethod
    def check_protocol_refusals(pod: AutonomousPodUnit) -> tuple[VetoEvent, ...]:
        """Inspect intrinsic constitutional protocol rules for a single pod."""
        events: list[VetoEvent] = []

        # 1. Drift hard-block ($285M exploit exclusion)
        drift_hits = [v for v in pod.venues if _is_drift_identifier(v)]
        if _is_drift_identifier(pod.flash_lender):
            drift_hits.append(str(pod.flash_lender))
        if drift_hits:
            events.append(
                VetoEvent(
                    code="DRIFT_PROTOCOL_HARD_BLOCKED",
                    severity="CRITICAL",
                    pod_id=pod.pod_id,
                    symbol=None,
                    action_taken="BLOCK_ALL_RISK_ADDITIONS_REDUCE_ONLY_PERMITTED",
                    multiplier=_ZERO,
                    detail=f"Drift protocol hard-blocked ({', '.join(drift_hits)}); only reduce_only exits permitted.",
                )
            )

        # 2. Kamino 0-bp flash-fee refusal (Wave 27 PR1/PR11)
        if _is_kamino_identifier(pod.flash_lender):
            if pod.flash_loan_fee_sf is not None and pod.flash_loan_fee_sf == KAMINO_U64_MAX:
                events.append(
                    VetoEvent(
                        code="KAMINO_FLASH_LOAN_DISABLED",
                        severity="CRITICAL",
                        pod_id=pod.pod_id,
                        symbol=None,
                        action_taken="BLOCK_ALL_RISK_ADDITIONS_REDUCE_ONLY_PERMITTED",
                        multiplier=_ZERO,
                        detail="Kamino reserve flashLoanFeeSf == u64::MAX (flash loans disabled).",
                    )
                )
            elif pod.flash_fee_bp is None or pod.flash_fee_bp <= _ZERO:
                events.append(
                    VetoEvent(
                        code="KAMINO_ZERO_FLASH_FEE_UNVERIFIED",
                        severity="CRITICAL",
                        pod_id=pod.pod_id,
                        symbol=None,
                        action_taken="BLOCK_ALL_RISK_ADDITIONS_REDUCE_ONLY_PERMITTED",
                        multiplier=_ZERO,
                        detail="Kamino (klend) is never a 0-bp flash lender; 0 bp is reserved for verified MarginFi V2 / Morpho / Balancer V3.",
                    )
                )

        # 3. MT5 live account hard-block
        if pod.mt5_account_mode in ("LIVE", "REAL"):
            events.append(
                VetoEvent(
                    code="LIVE_MT5_FORBIDDEN",
                    severity="CRITICAL",
                    pod_id=pod.pod_id,
                    symbol=None,
                    action_taken="BLOCK_ALL_RISK_ADDITIONS_REDUCE_ONLY_PERMITTED",
                    multiplier=_ZERO,
                    detail="MT5 is strictly DEMO-only by owner directive; live MT5 execution refused.",
                )
            )

        # 4. American box-spread option refusal
        if pod.option_exercise_style is not None and pod.option_exercise_style != "EUROPEAN":
            events.append(
                VetoEvent(
                    code="AMERICAN_OPTION_ASSIGNMENT_RISK",
                    severity="CRITICAL",
                    pod_id=pod.pod_id,
                    symbol=None,
                    action_taken="BLOCK_ALL_RISK_ADDITIONS_REDUCE_ONLY_PERMITTED",
                    multiplier=_ZERO,
                    detail=f"Non-European exercise style {pod.option_exercise_style!r} refused for box financing.",
                )
            )

        return tuple(events)

    @classmethod
    def assert_protocol_safety(cls, pod: AutonomousPodUnit) -> None:
        """Fail-closed helper raising `PodSafetyRefusalError` on any constitutional protocol refusal."""
        p = validate_pod_unit(pod)
        refusals = cls.check_protocol_refusals(p)
        if refusals:
            first = refusals[0]
            raise PodSafetyRefusalError(first.code, first.detail)

    @staticmethod
    def compute_r2_box_stress_multiplier(
        r2_box_stress_bp: Decimal | None,
        *,
        require_r2_box_stress: bool = False,
        stale: bool = False,
    ) -> tuple[Decimal, str]:
        """Map R2 European box-spread stress (bps over T-bill) to exact leverage multiplier."""
        if stale:
            return _D("0.50"), "R2_BOX_STRESS_STALE_FAIL_CLOSED"
        if r2_box_stress_bp is None:
            if require_r2_box_stress:
                return _D("0.50"), "R2_BOX_STRESS_MISSING_FAIL_CLOSED"
            return _ONE, "CALM"
        bp = _req_dec(r2_box_stress_bp, "r2_box_stress_bp", min_val=_D("-500"), max_val=_D("10000"))
        if bp >= BOX_STRESS_CRISIS_BP:
            return _D("0.25"), "R2_BOX_STRESS_CRISIS_130BP"
        if bp >= BOX_STRESS_THRESHOLD_BP:
            return _D("0.50"), "R2_BOX_STRESS_CUT_100BP"
        if bp >= BOX_STRESS_ELEVATED_BP:
            return _D("0.75"), "R2_BOX_STRESS_ELEVATED_60BP"
        return _ONE, "CALM"

    @classmethod
    def apply_vetoes(
        cls,
        evaluations: Sequence[PodEvaluation],
        pods_by_id: Mapping[str, AutonomousPodUnit],
        veto_inputs: VetoBusInputs,
        *,
        now_ms: int,
    ) -> tuple[dict[str, dict[str, Decimal]], dict[str, dict[str, bool]], list[VetoEvent], dict[str, Any]]:
        """Apply constitutional refusals universally and cross-desk vetoes to federated pods."""
        now = _req_int(now_ms, "now_ms", min_val=0, max_val=_MAX_EPOCH_MS)
        veto_stale = False
        if veto_inputs.veto_ts_ms is not None:
            vts = _req_int(veto_inputs.veto_ts_ms, "veto_ts_ms", min_val=0, max_val=_MAX_EPOCH_MS)
            max_age = _req_int(veto_inputs.max_veto_age_ms, "max_veto_age_ms", min_val=1)
            veto_stale = (vts > now) or ((now - vts) > max_age)

        r2_mult, r2_regime = cls.compute_r2_box_stress_multiplier(
            veto_inputs.r2_box_stress_bp,
            require_r2_box_stress=veto_inputs.require_r2_box_stress,
            stale=veto_stale,
        )
        r3_auto_cut = (
            veto_inputs.r2_carry_minus_box_pct is not None
            and _req_dec(veto_inputs.r2_carry_minus_box_pct, "r2_carry_minus_box_pct") < R3_AUTO_CUT_CARRY_SPREAD_MIN_PCT
        ) or r2_mult <= _D("0.50")

        o4_syms = frozenset(_req_ident(s, "o4_attacked_symbol") for s in veto_inputs.o4_attacked_symbols)
        twap_syms = frozenset(_req_ident(s, "twap_working_symbol") for s in veto_inputs.twap_working_symbols)
        o2_syms = frozenset(_req_ident(s, "o2_cascade_symbol") for s in veto_inputs.o2_cascade_symbols)

        all_events: list[VetoEvent] = []
        if r2_mult < _ONE:
            all_events.append(
                VetoEvent(
                    code=r2_regime,
                    severity="HIGH" if r2_mult <= _D("0.50") else "WARN",
                    pod_id=None,
                    symbol=None,
                    action_taken=f"SCALE_FEDERATED_RISK_ADDITIONS_{_dstr(r2_mult, _Q2)}X",
                    multiplier=r2_mult,
                    detail=f"R2 box-spread stress gate active ({r2_regime}); risk reductions unblocked.",
                )
            )
        if r3_auto_cut:
            all_events.append(
                VetoEvent(
                    code="R3_BOX_BORROW_AUTO_CUT",
                    severity="WARN",
                    pod_id=None,
                    symbol=None,
                    action_taken="ZERO_NEW_BOX_FINANCING",
                    multiplier=_ZERO,
                    detail="Carry-minus-box spread < 2.00%/yr or R2 stress >= 100 bp; new box borrow auto-cut.",
                )
            )

        vetoed_deltas: dict[str, dict[str, Decimal]] = {}
        vetoed_reduce_only: dict[str, dict[str, bool]] = {}

        with localcontext(_CTX):
            for ev in evaluations:
                pod = pods_by_id[ev.pod_id]
                proto_refusals = cls.check_protocol_refusals(pod)
                all_events.extend(proto_refusals)
                hard_protocol_blocked = bool(proto_refusals)

                is_federated_bus_member = (
                    ev.execution_mode == MODE_STACKED_FEDERATED
                    or veto_inputs.apply_cross_desk_vetoes_to_standalone
                )
                is_fade_pod = ev.desk_id == "fade" or "fade" in ev.pod_id.lower()
                is_box_financing_pod = "box_financing" in ev.pod_id.lower() or ev.desk_id == "rate"

                pod_deltas: dict[str, Decimal] = {}
                pod_ro: dict[str, bool] = {}

                all_syms = sorted(
                    set(ev.approved_deltas.keys())
                    | set(ev.current_positions.keys())
                    | (set(o4_syms) if is_federated_bus_member else set())
                )

                for sym in all_syms:
                    cur = ev.current_positions.get(sym, _ZERO)
                    raw_delta = ev.approved_deltas.get(sym, _ZERO)
                    proposed_tgt = cur + raw_delta
                    is_ro = _is_purely_risk_reducing(cur, proposed_tgt)

                    # 1. Intrinsic constitutional protocol refusal (Drift / Kamino 0-bp / MT5 Live / American option)
                    if hard_protocol_blocked and not is_ro:
                        clamped_tgt = _clamp_risk_reducing_only(cur, proposed_tgt)
                        raw_delta = clamped_tgt - cur
                        proposed_tgt = clamped_tgt
                        is_ro = _is_purely_risk_reducing(cur, proposed_tgt)

                    # 2. Shared Cross-Desk Veto Bus (applies to STACKED_FEDERATED pods)
                    if is_federated_bus_member:
                        # 2a. O4 Manipulation Radar -> APEX_SELF_DEFENCE_NO_HOLD (flatten existing, block additions)
                        if sym in o4_syms and (cur != _ZERO or raw_delta != _ZERO):
                            all_events.append(
                                VetoEvent(
                                    code=f"O4_{APEX_SELF_DEFENCE_NO_HOLD}",
                                    severity="CRITICAL",
                                    pod_id=ev.pod_id,
                                    symbol=sym,
                                    action_taken="FORCE_FLATTEN_NO_HOLD",
                                    multiplier=_ZERO,
                                    detail=f"O4 Mango/JELLY manipulation radar active on {sym}; no-hold self-defence exit.",
                                )
                            )
                            proposed_tgt = _ZERO
                            raw_delta = -cur
                            is_ro = cur != _ZERO

                        # 2b. Coupling C04 TWAP x Fade veto & C11 O2 Cascade x Fade veto
                        elif is_fade_pod and sym in twap_syms and raw_delta != _ZERO and not is_ro:
                            all_events.append(
                                VetoEvent(
                                    code="C04_TWAP_X_FADE_VETO",
                                    severity="WARN",
                                    pod_id=ev.pod_id,
                                    symbol=sym,
                                    action_taken="BLOCK_FADE_INTO_WORKING_TWAP",
                                    multiplier=_ZERO,
                                    detail=f"Blocked risk-adding fade on {sym} against working HL TWAP.",
                                )
                            )
                            proposed_tgt = _clamp_risk_reducing_only(cur, proposed_tgt)
                            raw_delta = proposed_tgt - cur
                            is_ro = _is_purely_risk_reducing(cur, proposed_tgt)

                        elif is_fade_pod and sym in o2_syms and raw_delta != _ZERO and not is_ro:
                            all_events.append(
                                VetoEvent(
                                    code="C11_O2_CASCADE_VETO_X_FADE",
                                    severity="WARN",
                                    pod_id=ev.pod_id,
                                    symbol=sym,
                                    action_taken="BLOCK_FADE_INTO_LIQ_CASCADE",
                                    multiplier=_ZERO,
                                    detail=f"Blocked risk-adding fade on {sym} into dense liquidation cascade (C244).",
                                )
                            )
                            proposed_tgt = _clamp_risk_reducing_only(cur, proposed_tgt)
                            raw_delta = proposed_tgt - cur
                            is_ro = _is_purely_risk_reducing(cur, proposed_tgt)

                        # 2c. R3 Box financing auto-cut on rate-financing sleeves
                        elif is_box_financing_pod and r3_auto_cut and raw_delta != _ZERO and not is_ro:
                            proposed_tgt = _clamp_risk_reducing_only(cur, proposed_tgt)
                            raw_delta = proposed_tgt - cur
                            is_ro = _is_purely_risk_reducing(cur, proposed_tgt)

                        # 2d. R2 Box-Spread Stress smooth scaling on risk additions (NEVER scales reduce_only!)
                        elif r2_mult < _ONE and raw_delta != _ZERO and not is_ro:
                            if cur != _ZERO and ((cur > _ZERO and proposed_tgt < _ZERO) or (cur < _ZERO and proposed_tgt > _ZERO)):
                                # Flipping through zero: preserve 100% of risk-reducing leg to 0, scale only new opposite-side risk
                                new_tgt = _q(proposed_tgt * r2_mult, _Q4, rounding=ROUND_DOWN)
                                raw_delta = new_tgt - cur
                                proposed_tgt = new_tgt
                            else:
                                scaled_delta = _q(raw_delta * r2_mult, _Q4, rounding=ROUND_DOWN)
                                proposed_tgt = cur + scaled_delta
                                raw_delta = scaled_delta
                            is_ro = _is_purely_risk_reducing(cur, proposed_tgt)

                    if raw_delta != _ZERO:
                        pod_deltas[sym] = raw_delta
                        pod_ro[sym] = is_ro

                vetoed_deltas[ev.pod_id] = pod_deltas
                vetoed_reduce_only[ev.pod_id] = pod_ro

        bus_summary = {
            "r2_box_stress_bp": None if veto_inputs.r2_box_stress_bp is None else _dstr(veto_inputs.r2_box_stress_bp, _Q2),
            "r2_box_stress_regime": r2_regime,
            "r2_box_stress_multiplier": _dstr(r2_mult, _Q4),
            "r3_box_borrow_auto_cut": r3_auto_cut,
            "o4_attacked_symbols": sorted(o4_syms),
            "twap_working_symbols": sorted(twap_syms),
            "o2_cascade_symbols": sorted(o2_syms),
            "veto_telemetry_stale": veto_stale,
            "drift_hard_block_enforced": True,
            "kamino_zero_bp_refusal_enforced": True,
            "total_veto_events": len(all_events),
        }
        return vetoed_deltas, vetoed_reduce_only, all_events, bus_summary


# ---------------------------------------------------------------------------
# 3. Declarative Pod Catalog & Preset Factory
# ---------------------------------------------------------------------------


DEFAULT_MID_PRICES_USD: Mapping[str, Decimal] = {
    "BTC": _D("95000"),
    "ETH": _D("3200"),
    "SOL": _D("200"),
    "HYPE": _D("25"),
    "SUI": _D("4"),
    "JitoSOL": _D("230"),
    "USDC": _D("1"),
    "xyz:NVDA": _D("140"),
    "xyz:SPX": _D("6000"),
    "xyz:GOLD": _D("2650"),
    "POLY:CPI_UP": _D("0.50"),
    "POLY:TEMP_HIGH": _D("0.40"),
}


def _build_default_pod_catalog(now_ms: int = SAMPLE_NOW_MS) -> dict[str, AutonomousPodUnit]:
    """Build the canonical catalog of APEX strategies, desks, bots, and gap pods."""
    ts = now_ms - 5_000
    pods: list[AutonomousPodUnit] = [
        # --- Core Carry / Fade / Box sleeves (Preset 1 & 2 & 6) ---
        AutonomousPodUnit(
            pod_id="carry_sameday",
            display_name="Carry Same-Day (HL predictedFundings)",
            category="strategy",
            desk_id="carry",
            venues=("hyperliquid", "binance"),
            allocated_capital_usd=_D("120000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("10.0"),
            daily_loss_limit_pct=_D("3.0"),
            alpha_half_life_sec=_D("28800"),
            desired_positions={"BTC": _D("45000"), "ETH": _D("-30000"), "SOL": _D("25000"), "HYPE": _D("20000")},
            current_positions={"BTC": _D("20000"), "ETH": _D("-15000"), "SOL": _D("10000"), "HYPE": _D("10000")},
            sharpe_estimate=_D("1.34"),
            telemetry_ts_ms=ts,
            factor_exposures={"BTC_BETA": _D("0.15"), "ETH_BETA": _D("-0.10")},
        ),
        AutonomousPodUnit(
            pod_id="bn_carry_atr4x_regime",
            display_name="BN_CARRY 4x ATR(20) + Regime Throttle",
            category="strategy",
            desk_id="carry",
            venues=("hyperliquid", "binance"),
            allocated_capital_usd=_D("120000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("12.0"),
            daily_loss_limit_pct=_D("3.5"),
            alpha_half_life_sec=_D("43200"),
            desired_positions={"BTC": _D("-35000"), "ETH": _D("40000"), "SOL": _D("-15000"), "HYPE": _D("10000")},
            current_positions={"BTC": _D("-10000"), "ETH": _D("15000"), "SOL": _D("-5000"), "HYPE": _D("5000")},
            sharpe_estimate=_D("1.52"),
            telemetry_ts_ms=ts,
            factor_exposures={"BTC_BETA": _D("-0.10"), "ETH_BETA": _D("0.12")},
        ),
        AutonomousPodUnit(
            pod_id="weekend_fade_unfiltered",
            display_name="Unfiltered Weekend Fade (HL xyz:)",
            category="strategy",
            desk_id="fade",
            venues=("hyperliquid_xyz", "hyperliquid"),
            allocated_capital_usd=_D("80000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("10.0"),
            daily_loss_limit_pct=_D("3.0"),
            alpha_half_life_sec=_D("7200"),
            desired_positions={"xyz:NVDA": _D("-24000"), "xyz:SPX": _D("20000"), "BTC": _D("-12000")},
            current_positions={"xyz:NVDA": _D("-6000"), "xyz:SPX": _D("8000"), "BTC": _ZERO},
            sharpe_estimate=_D("2.77"),
            telemetry_ts_ms=ts,
            factor_exposures={"SPX_BETA": _D("0.10"), "BTC_BETA": _D("-0.08")},
        ),
        AutonomousPodUnit(
            pod_id="r1_box_financing",
            display_name="R1 European Box Financing Overlay (SPX/Deribit)",
            category="desk",
            desk_id="rate",
            venues=("ibkr", "deribit", "aave_morpho"),
            allocated_capital_usd=_D("80000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("5.0"),
            daily_loss_limit_pct=_D("1.5"),
            alpha_half_life_sec=_D("86400"),
            desired_positions={"xyz:SPX": _D("-14000"), "ETH": _D("-10000"), "USDC": _D("24000")},
            current_positions={"xyz:SPX": _D("-4000"), "ETH": _ZERO, "USDC": _D("12000")},
            option_exercise_style="EUROPEAN",
            sharpe_estimate=_D("1.80"),
            telemetry_ts_ms=ts,
            factor_exposures={"USD_RATES": _D("-0.15")},
        ),
        # --- Full 10-Desk Master Fund (Preset 3) ---
        AutonomousPodUnit(
            pod_id="desk_01_trend",
            display_name="Desk 01: Trend (V1 ROC-Reset & bayes_band)",
            category="desk",
            desk_id="trend",
            venues=("binance", "hyperliquid", "mt5_demo"),
            allocated_capital_usd=_D("120000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("15.0"),
            daily_loss_limit_pct=_D("4.0"),
            alpha_half_life_sec=_D("86400"),
            desired_positions={"BTC": _D("55000"), "ETH": _D("30000"), "xyz:GOLD": _D("25000")},
            current_positions={"BTC": _D("25000"), "ETH": _D("10000"), "xyz:GOLD": _D("10000")},
            mt5_account_mode="DEMO",
            sharpe_estimate=_D("1.15"),
            telemetry_ts_ms=ts,
            factor_exposures={"BTC_BETA": _D("0.35"), "ETH_BETA": _D("0.20")},
        ),
        AutonomousPodUnit(
            pod_id="desk_02_carry",
            display_name="Desk 02: Carry (carry_sameday & BN_CARRY)",
            category="desk",
            desk_id="carry",
            venues=("hyperliquid", "binance", "bybit", "okx"),
            allocated_capital_usd=_D("160000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("10.0"),
            daily_loss_limit_pct=_D("3.0"),
            alpha_half_life_sec=_D("28800"),
            desired_positions={"BTC": _D("-40000"), "ETH": _D("-25000"), "SOL": _D("45000"), "HYPE": _D("35000")},
            current_positions={"BTC": _D("-15000"), "ETH": _D("-5000"), "SOL": _D("20000"), "HYPE": _D("15000")},
            sharpe_estimate=_D("1.48"),
            telemetry_ts_ms=ts,
            factor_exposures={"BTC_BETA": _D("-0.20"), "SOL_BETA": _D("0.25")},
        ),
        AutonomousPodUnit(
            pod_id="desk_03_fade_shocks",
            display_name="Desk 03: Fade & Shocks (weekend_fade & Breakers)",
            category="desk",
            desk_id="fade",
            venues=("hyperliquid_xyz", "hyperliquid"),
            allocated_capital_usd=_D("100000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("10.0"),
            daily_loss_limit_pct=_D("3.0"),
            alpha_half_life_sec=_D("3600"),
            desired_positions={"xyz:NVDA": _D("-30000"), "xyz:SPX": _D("22000"), "BTC": _D("-18000")},
            current_positions={"xyz:NVDA": _D("-8000"), "xyz:SPX": _D("6000"), "BTC": _ZERO},
            sharpe_estimate=_D("2.10"),
            telemetry_ts_ms=ts,
            factor_exposures={"SPX_BETA": _D("0.15"), "BTC_BETA": _D("-0.12")},
        ),
        AutonomousPodUnit(
            pod_id="desk_04_meme",
            display_name="Desk 04: Meme (Meme Shield & M1-M10 Rot Shorts)",
            category="desk",
            desk_id="meme",
            venues=("solana_jito", "hyperliquid"),
            allocated_capital_usd=_D("60000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("15.0"),
            daily_loss_limit_pct=_D("5.0"),
            alpha_half_life_sec=_D("300"),
            desired_positions={"SOL": _D("-22000"), "HYPE": _D("-14000")},
            current_positions={"SOL": _D("-6000"), "HYPE": _D("-4000")},
            sharpe_estimate=_D("1.65"),
            telemetry_ts_ms=ts,
            factor_exposures={"SOL_BETA": _D("-0.20")},
        ),
        AutonomousPodUnit(
            pod_id="desk_05_liq_oracle",
            display_name="Desk 05: Liquidation & Oracle (O1-O4, Drift Excluded)",
            category="desk",
            desk_id="liq_oracle",
            venues=("hyperliquid", "solana_jito", "aave_morpho"),
            allocated_capital_usd=_D("90000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("8.0"),
            daily_loss_limit_pct=_D("2.5"),
            alpha_half_life_sec=_D("120"),
            desired_positions={"ETH": _D("18000"), "SOL": _D("16000"), "BTC": _D("12000")},
            current_positions={"ETH": _D("4000"), "SOL": _D("4000"), "BTC": _ZERO},
            flash_lender="solana_marginfi_v2_0bp",
            flash_fee_bp=_ZERO,
            sharpe_estimate=_D("1.90"),
            telemetry_ts_ms=ts,
            factor_exposures={"ETH_BETA": _D("0.10"), "SOL_BETA": _D("0.10")},
        ),
        AutonomousPodUnit(
            pod_id="desk_06_rate",
            display_name="Desk 06: Rate (R1-R3 European SPX/Deribit Box)",
            category="desk",
            desk_id="rate",
            venues=("ibkr", "deribit", "aave_morpho"),
            allocated_capital_usd=_D("110000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("5.0"),
            daily_loss_limit_pct=_D("1.5"),
            alpha_half_life_sec=_D("86400"),
            desired_positions={"xyz:SPX": _D("-18000"), "USDC": _D("40000")},
            current_positions={"xyz:SPX": _D("-5000"), "USDC": _D("20000")},
            option_exercise_style="EUROPEAN",
            sharpe_estimate=_D("1.75"),
            telemetry_ts_ms=ts,
            factor_exposures={"USD_RATES": _D("-0.12")},
        ),
        AutonomousPodUnit(
            pod_id="desk_07_ground_truth",
            display_name="Desk 07: Ground-Truth (G1-G3 Thermal & Unlocks)",
            category="desk",
            desk_id="ground_truth",
            venues=("hyperliquid_xyz", "hyperliquid", "mt5_demo"),
            allocated_capital_usd=_D("90000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("12.0"),
            daily_loss_limit_pct=_D("3.5"),
            alpha_half_life_sec=_D("43200"),
            desired_positions={"xyz:NVDA": _D("22000"), "SUI": _D("-18000"), "SOL": _D("-14000")},
            current_positions={"xyz:NVDA": _D("6000"), "SUI": _D("-4000"), "SOL": _ZERO},
            mt5_account_mode="DEMO",
            sharpe_estimate=_D("1.30"),
            telemetry_ts_ms=ts,
            factor_exposures={"SPX_BETA": _D("0.12"), "SOL_BETA": _D("-0.10")},
        ),
        AutonomousPodUnit(
            pod_id="desk_08_session",
            display_name="Desk 08: Session (S1-S3 Overnight & Crypto Drift)",
            category="desk",
            desk_id="session",
            venues=("hyperliquid_xyz", "binance", "mt5_demo"),
            allocated_capital_usd=_D("100000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("10.0"),
            daily_loss_limit_pct=_D("3.0"),
            alpha_half_life_sec=_D("14400"),
            desired_positions={"xyz:NVDA": _D("16000"), "xyz:GOLD": _D("-15000"), "BTC": _D("15000")},
            current_positions={"xyz:NVDA": _D("4000"), "xyz:GOLD": _D("-5000"), "BTC": _D("5000")},
            mt5_account_mode="DEMO",
            sharpe_estimate=_D("1.22"),
            telemetry_ts_ms=ts,
            factor_exposures={"BTC_BETA": _D("0.10")},
        ),
        AutonomousPodUnit(
            pod_id="desk_09_prediction_weather",
            display_name="Desk 09: Prediction & Weather Ensemble (I2)",
            category="desk",
            desk_id="prediction",
            venues=("polymarket", "kalshi"),
            allocated_capital_usd=_D("70000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("8.0"),
            daily_loss_limit_pct=_D("2.5"),
            alpha_half_life_sec=_D("21600"),
            desired_positions={"POLY:CPI_UP": _D("12000"), "POLY:TEMP_HIGH": _D("10000")},
            current_positions={"POLY:CPI_UP": _D("4000"), "POLY:TEMP_HIGH": _D("2000")},
            sharpe_estimate=_D("1.60"),
            telemetry_ts_ms=ts,
            factor_exposures={},
        ),
        AutonomousPodUnit(
            pod_id="desk_10_flow_distress",
            display_name="Desk 10: Flow & Distress (TWAP-Follow & Depeg)",
            category="desk",
            desk_id="flow",
            venues=("hyperliquid", "defi_curve"),
            allocated_capital_usd=_D("100000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("9.0"),
            daily_loss_limit_pct=_D("2.5"),
            alpha_half_life_sec=_D("1800"),
            desired_positions={"BTC": _D("-20000"), "ETH": _D("-14000"), "USDC": _D("15000")},
            current_positions={"BTC": _D("-4000"), "ETH": _D("-2000"), "USDC": _D("5000")},
            sharpe_estimate=_D("1.40"),
            telemetry_ts_ms=ts,
            factor_exposures={"BTC_BETA": _D("-0.12"), "ETH_BETA": _D("-0.08")},
        ),
        # --- Zero-Cap MEV & Atomic Arb Stack (Preset 4) ---
        AutonomousPodUnit(
            pod_id="sol_jito_bam_atomic",
            display_name="Solana Jito/BAM Atomic Arb & LST Unstake",
            category="bot",
            desk_id="liq_oracle",
            venues=("solana_jito", "solana_bam"),
            allocated_capital_usd=_ZERO,
            zero_capital_atomic=True,
            atomic_notional_cap_usd=_D("50000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("5.0"),
            daily_loss_limit_pct=_D("2.0"),
            alpha_half_life_sec=_D("1"),
            desired_positions={"SOL": _D("15000"), "JitoSOL": _D("-15000")},
            current_positions={},
            flash_lender="solana_kamino_reserve_fee",
            flash_fee_bp=_D("1"),  # Explicit non-zero Kamino reserve fee (never 0 bp!)
            sharpe_estimate=_D("2.80"),
            telemetry_ts_ms=ts,
        ),
        AutonomousPodUnit(
            pod_id="hyperevm_hypercore_arb",
            display_name="HyperEVM / HyperCore Precompile Atomic Arb",
            category="bot",
            desk_id="liq_oracle",
            venues=("hyperevm", "hyperliquid"),
            allocated_capital_usd=_ZERO,
            zero_capital_atomic=True,
            atomic_notional_cap_usd=_D("40000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("5.0"),
            daily_loss_limit_pct=_D("2.0"),
            alpha_half_life_sec=_D("2"),
            desired_positions={"HYPE": _D("12000"), "ETH": _D("-8000")},
            current_positions={},
            flash_lender="morpho_blue",
            flash_fee_bp=_ZERO,
            sharpe_estimate=_D("2.45"),
            telemetry_ts_ms=ts,
        ),
        AutonomousPodUnit(
            pod_id="evm_multichain_liq_arb",
            display_name="EVM Multi-Chain Liquidator & UniV4/Fluid Arb",
            category="bot",
            desk_id="liq_oracle",
            venues=("evm_multichain", "aave_morpho"),
            allocated_capital_usd=_ZERO,
            zero_capital_atomic=True,
            atomic_notional_cap_usd=_D("60000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("5.0"),
            daily_loss_limit_pct=_D("2.0"),
            alpha_half_life_sec=_D("3"),
            desired_positions={"ETH": _D("10000"), "BTC": _D("-6000")},
            current_positions={},
            flash_lender="balancer_v3",
            flash_fee_bp=_ZERO,
            sharpe_estimate=_D("2.30"),
            telemetry_ts_ms=ts,
        ),
        AutonomousPodUnit(
            pod_id="sui_ptb_atomic_arb",
            display_name="Sui Zero-Contract PTB DeepBook/Suilend Arb",
            category="bot",
            desk_id="liq_oracle",
            venues=("sui_ptb",),
            allocated_capital_usd=_ZERO,
            zero_capital_atomic=True,
            atomic_notional_cap_usd=_D("30000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("5.0"),
            daily_loss_limit_pct=_D("2.0"),
            alpha_half_life_sec=_D("2"),
            desired_positions={"SUI": _D("9000"), "USDC": _D("-9000")},
            current_positions={},
            flash_lender="solana_marginfi_v2_0bp",
            flash_fee_bp=_ZERO,
            sharpe_estimate=_D("2.10"),
            telemetry_ts_ms=ts,
        ),
        AutonomousPodUnit(
            pod_id="clean_ofa_intent_solver",
            display_name="Clean OFA / RFQ Backrun Intent Solver",
            category="bot",
            desk_id="flow",
            venues=("ofa_solver", "evm_multichain", "solana_bam"),
            allocated_capital_usd=_ZERO,
            zero_capital_atomic=True,
            atomic_notional_cap_usd=_D("45000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("5.0"),
            daily_loss_limit_pct=_D("2.0"),
            alpha_half_life_sec=_D("1.5"),
            desired_positions={"SOL": _D("-11000"), "HYPE": _D("-7000"), "BTC": _D("6000")},
            current_positions={},
            flash_lender="uniswap_v4_flash",
            flash_fee_bp=_ZERO,
            sharpe_estimate=_D("2.60"),
            telemetry_ts_ms=ts,
        ),
        # --- Cross-Exchange Structural Gap Stack (Preset 5) ---
        AutonomousPodUnit(
            pod_id="gap_hl_bn_funding_h7",
            display_name="HL x Binance H7 Funding-Cap Convergence",
            category="strategy",
            desk_id="carry",
            venues=("hyperliquid", "binance"),
            allocated_capital_usd=_D("120000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("8.0"),
            daily_loss_limit_pct=_D("2.5"),
            alpha_half_life_sec=_D("14400"),
            desired_positions={"BTC": _D("35000"), "SOL": _D("-25000")},
            current_positions={"BTC": _D("10000"), "SOL": _D("-5000")},
            sharpe_estimate=_D("1.68"),
            telemetry_ts_ms=ts,
        ),
        AutonomousPodUnit(
            pod_id="gap_bybit_okx_perp_basis",
            display_name="Bybit x OKX Schedule-Mismatch Basis (H6)",
            category="strategy",
            desk_id="carry",
            venues=("bybit", "okx", "hyperliquid"),
            allocated_capital_usd=_D("110000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("8.0"),
            daily_loss_limit_pct=_D("2.5"),
            alpha_half_life_sec=_D("14400"),
            desired_positions={"BTC": _D("-25000"), "ETH": _D("30000")},
            current_positions={"BTC": _D("-5000"), "ETH": _D("10000")},
            sharpe_estimate=_D("1.44"),
            telemetry_ts_ms=ts,
        ),
        AutonomousPodUnit(
            pod_id="gap_deribit_expiry_box",
            display_name="Deribit Friday Expiry Pin (H12) & USDC Box",
            category="strategy",
            desk_id="rate",
            venues=("deribit", "hyperliquid"),
            allocated_capital_usd=_D("100000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("7.0"),
            daily_loss_limit_pct=_D("2.0"),
            alpha_half_life_sec=_D("21600"),
            desired_positions={"ETH": _D("-22000"), "BTC": _D("18000")},
            current_positions={"ETH": _D("-6000"), "BTC": _D("4000")},
            option_exercise_style="EUROPEAN",
            sharpe_estimate=_D("1.55"),
            telemetry_ts_ms=ts,
        ),
        AutonomousPodUnit(
            pod_id="gap_upbit_korea_premium",
            display_name="Upbit KRW Premium & Listing Gap (H13/M8)",
            category="strategy",
            desk_id="flow",
            venues=("upbit", "binance", "hyperliquid"),
            allocated_capital_usd=_D("90000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("10.0"),
            daily_loss_limit_pct=_D("3.0"),
            alpha_half_life_sec=_D("3600"),
            desired_positions={"SOL": _D("20000"), "SUI": _D("14000")},
            current_positions={"SOL": _D("5000"), "SUI": _D("4000")},
            sharpe_estimate=_D("1.72"),
            telemetry_ts_ms=ts,
        ),
        AutonomousPodUnit(
            pod_id="gap_ibkr_spx_box_overnight",
            display_name="IBKR SPX European Box x HL xyz: Overnight (S1/R1)",
            category="strategy",
            desk_id="session",
            venues=("ibkr", "hyperliquid_xyz"),
            allocated_capital_usd=_D("100000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("7.0"),
            daily_loss_limit_pct=_D("2.0"),
            alpha_half_life_sec=_D("28800"),
            desired_positions={"xyz:SPX": _D("28000"), "xyz:NVDA": _D("-14000")},
            current_positions={"xyz:SPX": _D("8000"), "xyz:NVDA": _D("-4000")},
            option_exercise_style="EUROPEAN",
            sharpe_estimate=_D("1.50"),
            telemetry_ts_ms=ts,
        ),
        AutonomousPodUnit(
            pod_id="gap_polymarket_public_lag",
            display_name="Polymarket Public-Feed Repricing Gap (H16)",
            category="strategy",
            desk_id="prediction",
            venues=("polymarket", "hyperliquid"),
            allocated_capital_usd=_D("80000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("9.0"),
            daily_loss_limit_pct=_D("2.5"),
            alpha_half_life_sec=_D("900"),
            desired_positions={"POLY:CPI_UP": _D("16000"), "BTC": _D("-10000")},
            current_positions={"POLY:CPI_UP": _D("4000"), "BTC": _ZERO},
            sharpe_estimate=_D("1.85"),
            telemetry_ts_ms=ts,
        ),
    ]
    return {p.pod_id: p for p in pods}


# ---------------------------------------------------------------------------
# 4. Composable Stack Engine (ComposableStackOrchestrator)
# ---------------------------------------------------------------------------


class ComposableStackOrchestrator:
    """Composable multi-pod stack runtime supporting STANDALONE, STACKED_FEDERATED, and Mixed-Mode execution."""

    @staticmethod
    def build_preset_pods(
        preset: str,
        *,
        now_ms: int = SAMPLE_NOW_MS,
        solo_pod_id: str | None = None,
        custom_pod_specs: Sequence[Mapping[str, Any]] | None = None,
    ) -> tuple[list[AutonomousPodUnit], dict[str, Decimal], Decimal]:
        """Instantiate declarative pods, mid prices, and default equity envelope for any of the 6 presets."""
        preset_key = str(preset).strip().upper()
        if preset_key not in STACK_PRESETS:
            raise PodStackValidationError(
                "UNKNOWN_STACK_PRESET",
                f"Unknown preset {preset!r}; valid: {sorted(STACK_PRESETS.keys())}",
            )

        catalog = _build_default_pod_catalog(now_ms=now_ms)
        spec = STACK_PRESETS[preset_key]
        mid_prices = dict(DEFAULT_MID_PRICES_USD)

        if preset_key == PRESET_SOLO_POD:
            chosen_id = _req_ident(solo_pod_id, "solo_pod_id") if solo_pod_id else spec["pod_ids"][0]
            if chosen_id not in catalog:
                raise PodStackValidationError("UNKNOWN_POD_ID", f"Pod {chosen_id!r} not in catalog")
            pod = replace(catalog[chosen_id], execution_mode=MODE_STANDALONE)
            total_eq = max(pod.allocated_capital_usd, _D(spec["default_total_equity_usd"]))
            return [pod], mid_prices, total_eq

        if preset_key == PRESET_CUSTOM_SELECT:
            if custom_pod_specs is not None:
                if not custom_pod_specs:
                    raise PodStackValidationError("EMPTY_CUSTOM_SELECT", "custom_pod_specs must be non-empty")
                selected: list[AutonomousPodUnit] = []
                for idx, entry in enumerate(custom_pod_specs):
                    if not isinstance(entry, Mapping):
                        raise PodStackValidationError("INVALID_CUSTOM_SPEC", f"custom_pod_specs[{idx}] must be mapping")
                    pid = _req_ident(entry.get("pod_id"), f"custom_pod_specs[{idx}].pod_id")
                    if pid in catalog:
                        base = catalog[pid]
                        overrides: dict[str, Any] = {}
                        if "execution_mode" in entry:
                            overrides["execution_mode"] = str(entry["execution_mode"]).strip().upper()
                        if "allocated_capital_usd" in entry:
                            overrides["allocated_capital_usd"] = _req_dec(
                                entry["allocated_capital_usd"],
                                f"custom_pod_specs[{idx}].allocated_capital_usd",
                                min_val=_ZERO,
                            )
                        if "desired_positions" in entry and isinstance(entry["desired_positions"], Mapping):
                            overrides["desired_positions"] = {
                                _req_ident(k, "sym"): _req_dec(v, f"desired[{k}]")
                                for k, v in entry["desired_positions"].items()
                            }
                        if "current_positions" in entry and isinstance(entry["current_positions"], Mapping):
                            overrides["current_positions"] = {
                                _req_ident(k, "sym"): _req_dec(v, f"current[{k}]")
                                for k, v in entry["current_positions"].items()
                            }
                        if "venues" in entry:
                            overrides["venues"] = tuple(_req_ident(v, "venue") for v in entry["venues"])
                        if "flash_lender" in entry:
                            overrides["flash_lender"] = entry["flash_lender"]
                        if "flash_fee_bp" in entry:
                            overrides["flash_fee_bp"] = (
                                None
                                if entry["flash_fee_bp"] is None
                                else _req_dec(entry["flash_fee_bp"], "flash_fee_bp", min_val=_ZERO)
                            )
                        selected.append(validate_pod_unit(replace(base, **overrides)))
                    else:
                        # Fully user-defined custom pod
                        selected.append(
                            validate_pod_unit(
                                AutonomousPodUnit(
                                    pod_id=pid,
                                    display_name=str(entry.get("display_name") or pid),
                                    category=str(entry.get("category") or "strategy"),
                                    desk_id=str(entry.get("desk_id") or ""),
                                    venues=tuple(entry.get("venues") or ("hyperliquid",)),
                                    allocated_capital_usd=_req_dec(
                                        entry.get("allocated_capital_usd", _D("50000")),
                                        "allocated_capital_usd",
                                        min_val=_ZERO,
                                    ),
                                    execution_mode=str(entry.get("execution_mode") or MODE_STACKED_FEDERATED),
                                    max_drawdown_pct=_req_dec(entry.get("max_drawdown_pct", _D("10.0")), "max_drawdown_pct"),
                                    daily_loss_limit_pct=_req_dec(entry.get("daily_loss_limit_pct", _D("3.0")), "daily_loss_limit_pct"),
                                    alpha_half_life_sec=_req_dec(entry.get("alpha_half_life_sec", _D("3600")), "alpha_half_life_sec"),
                                    desired_positions={
                                        _req_ident(k, "sym"): _req_dec(v, f"desired[{k}]")
                                        for k, v in (entry.get("desired_positions") or {}).items()
                                    },
                                    current_positions={
                                        _req_ident(k, "sym"): _req_dec(v, f"current[{k}]")
                                        for k, v in (entry.get("current_positions") or {}).items()
                                    },
                                    telemetry_ts_ms=now_ms - 5_000,
                                    flash_lender=entry.get("flash_lender"),
                                    flash_fee_bp=(
                                        None
                                        if entry.get("flash_fee_bp") is None
                                        else _req_dec(entry.get("flash_fee_bp"), "flash_fee_bp", min_val=_ZERO)
                                    ),
                                )
                            )
                        )
                alloc_sum = sum((p.allocated_capital_usd for p in selected), _ZERO)
                total_eq = max(alloc_sum, _D("10000"))
                return selected, mid_prices, total_eq

            # Default CUSTOM_SELECT demonstrates 3 STACKED_FEDERATED + 2 STANDALONE in parallel!
            default_modes = {
                "carry_sameday": MODE_STACKED_FEDERATED,
                "bn_carry_atr4x_regime": MODE_STACKED_FEDERATED,
                "weekend_fade_unfiltered": MODE_STACKED_FEDERATED,
                "desk_01_trend": MODE_STANDALONE,
                "gap_polymarket_public_lag": MODE_STANDALONE,
            }
            selected = [
                replace(catalog[pid], execution_mode=default_modes[pid])
                for pid in spec["pod_ids"]
            ]
            alloc_sum = sum((p.allocated_capital_usd for p in selected), _ZERO)
            return selected, mid_prices, max(alloc_sum, _D(spec["default_total_equity_usd"]))

        pods = [replace(catalog[pid], execution_mode=spec["default_execution_mode"]) for pid in spec["pod_ids"]]
        alloc_sum = sum((p.allocated_capital_usd for p in pods), _ZERO)
        total_eq = max(alloc_sum, _D(spec["default_total_equity_usd"]))
        return pods, mid_prices, total_eq

    @staticmethod
    def _select_best_venue(venues: Sequence[str], symbol: str) -> str:
        """Choose lowest all-in one-way cost non-blocked venue deterministically."""
        allowed = [v for v in venues if not _is_drift_identifier(v)]
        if not allowed:
            # Only reachable for emergency reduce_only unwind on a pod whose sole venue was Drift
            return str(venues[0])
        return min(allowed, key=lambda v: (_venue_cost_bp(v, symbol), v))

    @classmethod
    def run_cycle(
        cls,
        pods: Sequence[AutonomousPodUnit],
        *,
        mid_prices_usd: Mapping[str, Decimal],
        total_equity_usd: Decimal,
        now_ms: int,
        veto_inputs: VetoBusInputs | None = None,
        preset_name: str = PRESET_CUSTOM_SELECT,
    ) -> dict[str, Any]:
        """Execute one deterministic composable cycle across STANDALONE, STACKED_FEDERATED, SHADOW, and PAUSED pods."""
        if not pods:
            raise PodStackValidationError("EMPTY_POD_LIST", "At least one pod is required")

        now = _req_int(now_ms, "now_ms", min_val=0, max_val=_MAX_EPOCH_MS)
        tot_eq = _req_dec(total_equity_usd, "total_equity_usd", min_val=_ZERO)
        v_in = VetoBusInputs() if veto_inputs is None else veto_inputs
        if not isinstance(mid_prices_usd, Mapping):
            raise PodStackValidationError("INVALID_MID_PRICES", "mid_prices_usd must be a mapping")

        validated_mids: dict[str, Decimal] = {}
        for sym, px in mid_prices_usd.items():
            s_clean = _req_ident(sym, "mid_price_symbol")
            validated_mids[s_clean] = _req_dec(px, f"mid_prices_usd[{s_clean}]", min_val=_D("0.00000001"))

        validated_pods: list[AutonomousPodUnit] = []
        pods_by_id: dict[str, AutonomousPodUnit] = {}
        for raw_pod in pods:
            p = validate_pod_unit(raw_pod)
            if p.pod_id in pods_by_id:
                raise PodStackValidationError("DUPLICATE_POD_ID", f"Duplicate pod_id {p.pod_id!r}")
            validated_pods.append(p)
            pods_by_id[p.pod_id] = p

        # 1. Exact Capital Conservation Audit
        total_allocated = sum((p.allocated_capital_usd for p in validated_pods), _ZERO)
        if total_allocated > tot_eq:
            raise PodStackValidationError(
                "CAPITAL_CONSERVATION_VIOLATION",
                f"sum(allocated_capital_usd)={total_allocated} exceeds total_equity_usd={tot_eq}",
            )
        unallocated_reserve = tot_eq - total_allocated

        # 2. Universal Per-Pod Self-Management (PodSelfManager runs on EVERY pod!)
        evaluations = [
            PodSelfManager.evaluate_pod(p, now_ms=now, global_action_mode=v_in.global_action_mode)
            for p in validated_pods
        ]
        evals_by_id = {ev.pod_id: ev for ev in evaluations}

        # 3. Constitutional Refusals + Shared Cross-Desk Veto Bus
        vetoed_deltas, vetoed_reduce_only, veto_events, veto_summary = CrossDeskVetoBus.apply_vetoes(
            evaluations,
            pods_by_id,
            v_in,
            now_ms=now,
        )

        # Ensure every traded symbol has a verifiable mid reference price (fail-closed)
        all_active_symbols: set[str] = set()
        for pid, dmap in vetoed_deltas.items():
            for sym, dval in dmap.items():
                if dval != _ZERO:
                    all_active_symbols.add(sym)
        for sym in sorted(all_active_symbols):
            if sym not in validated_mids:
                raise PodStackValidationError(
                    "MISSING_VERIFIABLE_MID_PRICE",
                    f"Verifiable mid_price_usd missing for traded symbol {sym!r}",
                )

        # 4. Partition Pods by Mode
        standalone_ids = sorted(p.pod_id for p in validated_pods if p.execution_mode == MODE_STANDALONE)
        federated_ids = sorted(p.pod_id for p in validated_pods if p.execution_mode == MODE_STACKED_FEDERATED)
        shadow_ids = sorted(p.pod_id for p in validated_pods if p.execution_mode == MODE_SHADOW_OBSERVE)
        paused_ids = sorted(p.pod_id for p in validated_pods if p.execution_mode == MODE_PAUSED)

        # 5. Isolated Execution for STANDALONE (plus emergency reduce_only exits for SHADOW/PAUSED if any)
        standalone_tickets_by_pod: dict[str, list[ExternalOrderTicket]] = {}
        pod_crossed_signed: dict[str, dict[str, Decimal]] = {p.pod_id: {} for p in validated_pods}
        pod_external_signed: dict[str, dict[str, Decimal]] = {p.pod_id: {} for p in validated_pods}
        pod_standalone_cost: dict[str, Decimal] = {p.pod_id: _ZERO for p in validated_pods}
        pod_federated_cost: dict[str, Decimal] = {p.pod_id: _ZERO for p in validated_pods}
        pod_crossing_saved: dict[str, Decimal] = {p.pod_id: _ZERO for p in validated_pods}
        pod_routing_saved: dict[str, Decimal] = {p.pod_id: _ZERO for p in validated_pods}

        with localcontext(_CTX):
            for pid in standalone_ids + shadow_ids + paused_ids:
                pod = pods_by_id[pid]
                dmap = vetoed_deltas[pid]
                ro_map = vetoed_reduce_only[pid]
                tickets: list[ExternalOrderTicket] = []
                for sym, delta in sorted(dmap.items()):
                    if delta == _ZERO:
                        continue
                    mid_px = validated_mids[sym]
                    venue = cls._select_best_venue(pod.venues, sym)
                    cost_bp = _venue_cost_bp(venue, sym)
                    abs_notional = abs(delta)
                    cost_usd = abs_notional * cost_bp / _BPS
                    qty = abs_notional / mid_px
                    side = "BUY" if delta > _ZERO else "SELL"
                    ro = bool(ro_map.get(sym, False))
                    scope = "STANDALONE_ISOLATED" if pod.execution_mode == MODE_STANDALONE else f"{pod.execution_mode}_REDUCE_ONLY"
                    tid = f"SA-{pid}-{venue}-{sym}-{side}"
                    tickets.append(
                        ExternalOrderTicket(
                            ticket_id=tid,
                            execution_scope=scope,
                            venue=venue,
                            symbol=sym,
                            side=side,
                            notional_usd=abs_notional,
                            signed_notional_usd=delta,
                            quantity=qty,
                            mid_price_usd=mid_px,
                            estimated_cost_bp=cost_bp,
                            estimated_cost_usd=cost_usd,
                            reduce_only=ro,
                            contributing_pod_ids=(pid,),
                            pod_id=pid,
                        )
                    )
                    pod_external_signed[pid][sym] = delta
                    pod_standalone_cost[pid] += cost_usd
                    pod_federated_cost[pid] += cost_usd
                standalone_tickets_by_pod[pid] = tickets

            # 6. Center Book Peer-to-Peer Internal Crossing for STACKED_FEDERATED Pods
            fed_symbols = sorted({
                sym
                for pid in federated_ids
                for sym, dval in vetoed_deltas[pid].items()
                if dval != _ZERO
            })

            internal_cross_fills: list[InternalCrossFill] = []
            federated_external_tickets: list[ExternalOrderTicket] = []
            symbol_conservation_audit: dict[str, dict[str, Any]] = {}

            fed_gross_turnover_usd = _ZERO
            fed_crossed_one_side_usd = _ZERO
            fed_crossed_gross_usd = _ZERO
            fed_abs_net_external_usd = _ZERO
            fed_standalone_cost_usd = _ZERO
            fed_external_cost_usd = _ZERO
            fed_crossing_saved_usd = _ZERO
            fed_routing_saved_usd = _ZERO

            for sym in fed_symbols:
                mid_px = validated_mids[sym]
                # Collect buyers and sellers ordered deterministically by (alpha_half_life_sec ASC, pod_id ASC)
                buys: list[list[Any]] = []
                sells: list[list[Any]] = []
                sym_pod_deltas: dict[str, Decimal] = {}
                sym_pod_venues: dict[str, str] = {}
                sym_pod_cost_bp: dict[str, Decimal] = {}

                for pid in federated_ids:
                    dval = vetoed_deltas[pid].get(sym, _ZERO)
                    if dval == _ZERO:
                        continue
                    pod = pods_by_id[pid]
                    v_own = cls._select_best_venue(pod.venues, sym)
                    c_bp = _venue_cost_bp(v_own, sym)
                    sym_pod_deltas[pid] = dval
                    sym_pod_venues[pid] = v_own
                    sym_pod_cost_bp[pid] = c_bp
                    pod_standalone_cost[pid] += abs(dval) * c_bp / _BPS
                    fed_standalone_cost_usd += abs(dval) * c_bp / _BPS
                    item = [pod.alpha_half_life_sec, pid, abs(dval)]
                    if dval > _ZERO:
                        buys.append(item)
                    else:
                        sells.append(item)

                buys.sort(key=lambda x: (x[0], x[1]))
                sells.sort(key=lambda x: (x[0], x[1]))

                sym_gross_buy = sum((b[2] for b in buys), _ZERO)
                sym_gross_sell = sum((s[2] for s in sells), _ZERO)
                sym_gross_turnover = sym_gross_buy + sym_gross_sell
                sym_signed_sum = sym_gross_buy - sym_gross_sell

                # Exact FIFO matching (pure addition/subtraction -> zero rounding drift!)
                bi = 0
                si = 0
                sym_crossed_one_side = _ZERO
                while bi < len(buys) and si < len(sells):
                    b_pid = buys[bi][1]
                    b_rem: Decimal = buys[bi][2]
                    s_pid = sells[si][1]
                    s_rem: Decimal = sells[si][2]
                    matched = min(b_rem, s_rem)
                    if matched > _ZERO:
                        b_bp = sym_pod_cost_bp[b_pid]
                        s_bp = sym_pod_cost_bp[s_pid]
                        b_saved = matched * b_bp / _BPS
                        s_saved = matched * s_bp / _BPS
                        tot_saved = b_saved + s_saved
                        internal_cross_fills.append(
                            InternalCrossFill(
                                symbol=sym,
                                buy_pod_id=b_pid,
                                sell_pod_id=s_pid,
                                notional_usd=matched,
                                quantity=matched / mid_px,
                                mid_price_usd=mid_px,
                                buyer_cost_bp=b_bp,
                                seller_cost_bp=s_bp,
                                buyer_saved_usd=b_saved,
                                seller_saved_usd=s_saved,
                                total_saved_usd=tot_saved,
                            )
                        )
                        pod_crossed_signed[b_pid][sym] = pod_crossed_signed[b_pid].get(sym, _ZERO) + matched
                        pod_crossed_signed[s_pid][sym] = pod_crossed_signed[s_pid].get(sym, _ZERO) - matched
                        pod_crossing_saved[b_pid] += b_saved
                        pod_crossing_saved[s_pid] += s_saved
                        fed_crossing_saved_usd += tot_saved
                        sym_crossed_one_side += matched

                    buys[bi][2] = b_rem - matched
                    sells[si][2] = s_rem - matched
                    if buys[bi][2] == _ZERO:
                        bi += 1
                    if sells[si][2] == _ZERO:
                        si += 1

                # Residual external deltas per pod (exact remainder!)
                residual_pods: list[tuple[str, Decimal]] = []
                for b in buys:
                    if b[2] > _ZERO:
                        pod_external_signed[b[1]][sym] = b[2]
                        residual_pods.append((b[1], b[2]))
                for s in sells:
                    if s[2] > _ZERO:
                        pod_external_signed[s[1]][sym] = -s[2]
                        residual_pods.append((s[1], -s[2]))

                net_external_signed = sum((r[1] for r in residual_pods), _ZERO)
                sym_crossed_gross = sym_crossed_one_side * _TWO

                # Strict symbol-level conservation assertions (exact Decimal equality!)
                sum_crossed_signed = sum((pod_crossed_signed[pid].get(sym, _ZERO) for pid in sym_pod_deltas), _ZERO)
                per_pod_ok = all(
                    (pod_crossed_signed[pid].get(sym, _ZERO) + pod_external_signed[pid].get(sym, _ZERO)) == sym_pod_deltas[pid]
                    for pid in sym_pod_deltas
                )
                if sum_crossed_signed != _ZERO or net_external_signed != sym_signed_sum or (sym_crossed_gross + abs(net_external_signed)) != sym_gross_turnover or not per_pod_ok:
                    raise PodStackValidationError(
                        "QUANTITY_CONSERVATION_VIOLATION",
                        f"Internal crossing conservation failed on {sym}",
                    )

                fed_gross_turnover_usd += sym_gross_turnover
                fed_crossed_one_side_usd += sym_crossed_one_side
                fed_crossed_gross_usd += sym_crossed_gross
                fed_abs_net_external_usd += abs(net_external_signed)

                # Emit single net external residual ticket on optimal non-blocked venue
                if net_external_signed != _ZERO:
                    candidate_venues: list[str] = []
                    for r_pid, _ in residual_pods:
                        for v in pods_by_id[r_pid].venues:
                            if not _is_drift_identifier(v) and v not in candidate_venues:
                                candidate_venues.append(v)
                    if not candidate_venues:
                        # Only possible for emergency reduce_only exit
                        candidate_venues = list(pods_by_id[residual_pods[0][0]].venues)
                    opt_venue = cls._select_best_venue(candidate_venues, sym)
                    opt_cost_bp = _venue_cost_bp(opt_venue, sym)
                    all_ro = all(bool(vetoed_reduce_only[r_pid].get(sym, False)) for r_pid, _ in residual_pods)
                    abs_ext = abs(net_external_signed)
                    ext_cost_usd = abs_ext * opt_cost_bp / _BPS
                    side = "BUY" if net_external_signed > _ZERO else "SELL"
                    contrib_ids = tuple(sorted(r_pid for r_pid, _ in residual_pods))
                    tid = f"FED-{opt_venue}-{sym}-{side}"
                    federated_external_tickets.append(
                        ExternalOrderTicket(
                            ticket_id=tid,
                            execution_scope="STACKED_FEDERATED_NET_RESIDUAL",
                            venue=opt_venue,
                            symbol=sym,
                            side=side,
                            notional_usd=abs_ext,
                            signed_notional_usd=net_external_signed,
                            quantity=abs_ext / mid_px,
                            mid_price_usd=mid_px,
                            estimated_cost_bp=opt_cost_bp,
                            estimated_cost_usd=ext_cost_usd,
                            reduce_only=all_ro,
                            contributing_pod_ids=contrib_ids,
                            pod_id=None,
                        )
                    )
                    fed_external_cost_usd += ext_cost_usd
                    for r_pid, r_signed in residual_pods:
                        r_abs = abs(r_signed)
                        r_ext_cost = r_abs * opt_cost_bp / _BPS
                        r_route_save = r_abs * (sym_pod_cost_bp[r_pid] - opt_cost_bp) / _BPS
                        pod_federated_cost[r_pid] += r_ext_cost
                        pod_routing_saved[r_pid] += r_route_save
                        fed_routing_saved_usd += r_route_save

                symbol_conservation_audit[sym] = {
                    "mid_price_usd": _exact_dstr(mid_px),
                    "gross_buy_usd": _exact_dstr(sym_gross_buy),
                    "gross_sell_usd": _exact_dstr(sym_gross_sell),
                    "gross_turnover_usd": _exact_dstr(sym_gross_turnover),
                    "internal_crossed_one_side_usd": _exact_dstr(sym_crossed_one_side),
                    "internal_crossed_gross_usd": _exact_dstr(sym_crossed_gross),
                    "net_external_signed_usd": _exact_dstr(net_external_signed),
                    "abs_net_external_usd": _exact_dstr(abs(net_external_signed)),
                    "signed_sum_of_pod_deltas_usd": _exact_dstr(sym_signed_sum),
                    "internal_crossed_zero_sum_ok": sum_crossed_signed == _ZERO,
                    "per_pod_conservation_ok": per_pod_ok,
                    "gross_turnover_conservation_ok": (sym_crossed_gross + abs(net_external_signed)) == sym_gross_turnover,
                    "quantity_conservation_ok": (
                        abs(((sym_crossed_gross / mid_px) + (abs(net_external_signed) / mid_px)) - (sym_gross_turnover / mid_px))
                        <= _D("1e-35")
                    ),
                }

            # Verify exact federated cost conservation
            fed_total_cost_saved_usd = fed_crossing_saved_usd + fed_routing_saved_usd
            cost_conservation_diff = abs(
                (fed_standalone_cost_usd - fed_external_cost_usd) - fed_total_cost_saved_usd
            )
            if cost_conservation_diff > _D("1e-35"):
                raise PodStackValidationError(
                    "COST_CONSERVATION_VIOLATION",
                    f"Fee/spread savings mismatch: diff={cost_conservation_diff}",
                )

            # 7. Group Federated Net Residual Tickets by Optimal Target Venue
            external_tickets_by_venue: dict[str, list[dict[str, Any]]] = {}
            for t in sorted(federated_external_tickets, key=lambda x: (x.venue, x.symbol, x.ticket_id)):
                external_tickets_by_venue.setdefault(t.venue, []).append(t.to_dict())

            # 8. Post-Trade Portfolio Exposure, Leverage, Collateral Recycling, Diversification & Factor Neutralization
            fed_capital_usd = sum((pods_by_id[pid].allocated_capital_usd for pid in federated_ids), _ZERO)
            fed_post_by_pod: dict[str, dict[str, Decimal]] = {}
            fed_net_symbol_pos: dict[str, Decimal] = {}
            fed_gross_post_usd = _ZERO
            standalone_margin_req_usd = _ZERO

            for pid in federated_ids:
                pod = pods_by_id[pid]
                ev = evals_by_id[pid]
                dmap = vetoed_deltas[pid]
                syms = set(ev.current_positions.keys()) | set(dmap.keys())
                p_post: dict[str, Decimal] = {}
                p_gross = _ZERO
                for sym in syms:
                    pos = ev.current_positions.get(sym, _ZERO) + dmap.get(sym, _ZERO)
                    if pos != _ZERO:
                        p_post[sym] = pos
                        p_gross += abs(pos)
                        fed_net_symbol_pos[sym] = fed_net_symbol_pos.get(sym, _ZERO) + pos
                        v_own = cls._select_best_venue(pod.venues, sym)
                        standalone_margin_req_usd += abs(pos) * _venue_margin_frac(v_own)
                fed_post_by_pod[pid] = p_post
                fed_gross_post_usd += p_gross

            fed_net_post_usd = sum((abs(v) for v in fed_net_symbol_pos.values()), _ZERO)
            fed_signed_net_dollar_usd = sum(fed_net_symbol_pos.values(), _ZERO)

            # Federated margin required on netted exposures (using optimal venue margin per symbol)
            fed_margin_req_usd = _ZERO
            for sym, net_pos in fed_net_symbol_pos.items():
                if net_pos == _ZERO:
                    continue
                holder_venues = [
                    v
                    for pid in federated_ids
                    if fed_post_by_pod[pid].get(sym, _ZERO) != _ZERO
                    for v in pods_by_id[pid].venues
                    if not _is_drift_identifier(v)
                ]
                opt_v = cls._select_best_venue(holder_venues, sym) if holder_venues else "hyperliquid"
                fed_margin_req_usd += abs(net_pos) * _venue_margin_frac(opt_v)

            collateral_recycled_usd = max(_ZERO, standalone_margin_req_usd - fed_margin_req_usd)
            collateral_recycling_ratio = (
                (collateral_recycled_usd / standalone_margin_req_usd)
                if standalone_margin_req_usd > _ZERO
                else _ZERO
            )

            # Gross vs Net Leverage (using federated capital or total equity if zero-cap stack)
            lev_denom = fed_capital_usd if fed_capital_usd > _ZERO else tot_eq
            gross_leverage = (fed_gross_post_usd / lev_denom) if lev_denom > _ZERO else _ZERO
            net_leverage = (fed_net_post_usd / lev_denom) if lev_denom > _ZERO else _ZERO
            leverage_reduction_pct = (
                ((fed_gross_post_usd - fed_net_post_usd) / fed_gross_post_usd * _HUNDRED)
                if fed_gross_post_usd > _ZERO
                else _ZERO
            )
            crossing_efficiency_ratio = (
                (fed_crossed_gross_usd / fed_gross_turnover_usd)
                if fed_gross_turnover_usd > _ZERO
                else _ZERO
            )

            # Exact Choueifaty-Coignard Diversification Multiplier: sum_i ||w_i||_2 / ||sum_i w_i||_2 >= 1
            sum_pod_l2 = _ZERO
            for pid in federated_ids:
                sq_sum = sum((v * v for v in fed_post_by_pod[pid].values()), _ZERO)
                if sq_sum > _ZERO:
                    sum_pod_l2 += _CTX.sqrt(sq_sum)
            net_sq_sum = sum((v * v for v in fed_net_symbol_pos.values()), _ZERO)
            net_l2 = _CTX.sqrt(net_sq_sum) if net_sq_sum > _ZERO else _ZERO
            if sum_pod_l2 == _ZERO:
                diversification_multiplier = _ONE
            elif net_l2 == _ZERO:
                diversification_multiplier = _D("10.0000")
            else:
                diversification_multiplier = min(_D("10.0000"), max(_ONE, sum_pod_l2 / net_l2))

            # Orthogonal Factor Exposure Aggregation & Neutralization Layer
            net_factor_exposures: dict[str, Decimal] = {}
            for pid in federated_ids:
                pod = pods_by_id[pid]
                p_gross = sum((abs(v) for v in fed_post_by_pod[pid].values()), _ZERO)
                for f_name, beta in pod.factor_exposures.items():
                    net_factor_exposures[f_name] = net_factor_exposures.get(f_name, _ZERO) + (p_gross * beta)

            factor_neutralization_hedges: list[dict[str, Any]] = []
            post_neutralization_factors: dict[str, Decimal] = dict(net_factor_exposures)
            if v_in.enable_factor_neutralization and v_in.max_net_factor_exposure_usd:
                for f_name, raw_cap in sorted(v_in.max_net_factor_exposure_usd.items()):
                    cap = _req_dec(raw_cap, f"max_net_factor_exposure_usd[{f_name}]", min_val=_ZERO)
                    exp = net_factor_exposures.get(f_name, _ZERO)
                    if abs(exp) > cap:
                        excess = exp - cap if exp > _ZERO else exp + cap
                        hedge_signed = -excess
                        proxy_sym = FACTOR_PROXY_SYMBOL.get(f_name, "BTC")
                        factor_neutralization_hedges.append({
                            "factor": f_name,
                            "proxy_symbol": proxy_sym,
                            "pre_exposure_usd": _dstr(exp, _Q4),
                            "cap_usd": _dstr(cap, _Q4),
                            "hedge_signed_notional_usd": _dstr(hedge_signed, _Q4),
                            "side": "BUY" if hedge_signed > _ZERO else "SELL",
                            "post_exposure_usd": _dstr(exp + hedge_signed, _Q4),
                        })
                        post_neutralization_factors[f_name] = exp + hedge_signed

            # 9. Build Clean Per-Pod Standalone + Federated Attribution Ledger
            pod_ledgers: list[dict[str, Any]] = []
            health_counts: dict[str, int] = {
                STATE_HEALTHY: 0,
                STATE_THROTTLED: 0,
                STATE_SELF_STOPPED_DD: 0,
                STATE_REDUCE_ONLY_EXIT: 0,
            }
            for p in validated_pods:
                ev = evals_by_id[p.pod_id]
                health_counts[ev.self_state] += 1
                dmap = vetoed_deltas[p.pod_id]
                post_positions: dict[str, str] = {}
                for sym in sorted(set(ev.current_positions.keys()) | set(dmap.keys())):
                    pos_val = ev.current_positions.get(sym, _ZERO) + dmap.get(sym, _ZERO)
                    if pos_val != _ZERO:
                        post_positions[sym] = _exact_dstr(pos_val)

                c_signed = pod_crossed_signed[p.pod_id]
                e_signed = pod_external_signed[p.pod_id]
                p_crossed_abs = sum((abs(v) for v in c_signed.values()), _ZERO)
                p_external_abs = sum((abs(v) for v in e_signed.values()), _ZERO)
                p_approved_abs = sum((abs(v) for v in dmap.values()), _ZERO)
                p_vetoes = [ve.code for ve in veto_events if ve.pod_id == p.pod_id]

                ledger_core = {
                    "pod_id": p.pod_id,
                    "display_name": p.display_name,
                    "category": p.category,
                    "desk_id": p.desk_id,
                    "execution_mode": p.execution_mode,
                    "venues": list(p.venues),
                    "zero_capital_atomic": p.zero_capital_atomic,
                    "self_state": ev.self_state,
                    "effective_action_mode": ev.effective_action_mode,
                    "stale_fail_closed": ev.stale_fail_closed,
                    "self_risk_scale": _dstr(ev.self_risk_scale, _Q4),
                    "allocated_capital_usd": _exact_dstr(ev.allocated_capital_usd),
                    "equity_usd": _exact_dstr(ev.equity_usd),
                    "peak_equity_usd": _exact_dstr(ev.peak_equity_usd),
                    "current_drawdown_pct": _dstr(ev.current_drawdown_pct, _Q4),
                    "max_dd_observed_pct": _dstr(ev.max_dd_observed_pct, _Q4),
                    "daily_pnl_usd": _exact_dstr(ev.daily_pnl_usd),
                    "daily_loss_pct": _dstr(ev.daily_loss_pct, _Q4),
                    "realized_pnl_usd": _exact_dstr(ev.realized_pnl_usd),
                    "sharpe_estimate": _dstr(ev.sharpe_estimate, _Q4),
                    "alpha_half_life_sec": _exact_dstr(ev.alpha_half_life_sec),
                    "approved_gross_delta_usd": _exact_dstr(p_approved_abs),
                    "internal_crossed_usd": _exact_dstr(p_crossed_abs),
                    "external_residual_usd": _exact_dstr(p_external_abs),
                    "per_pod_quantity_conservation_ok": (p_crossed_abs + p_external_abs) == p_approved_abs,
                    "standalone_estimated_cost_usd": _dstr(pod_standalone_cost[p.pod_id], _Q4),
                    "actual_external_cost_usd": _dstr(pod_federated_cost[p.pod_id], _Q4),
                    "crossing_fee_spread_saved_usd": _dstr(pod_crossing_saved[p.pod_id], _Q4),
                    "routing_fee_spread_saved_usd": _dstr(pod_routing_saved[p.pod_id], _Q4),
                    "total_cost_saved_usd": _dstr(pod_crossing_saved[p.pod_id] + pod_routing_saved[p.pod_id], _Q4),
                    "post_positions_usd": post_positions,
                    "reduce_only_symbols": sorted(sym for sym, is_ro in vetoed_reduce_only[p.pod_id].items() if is_ro),
                    "self_manager_reasons": list(ev.reasons),
                    "veto_codes": sorted(set(p_vetoes)),
                }
                ledger_core["isolation_digest_sha256"] = _sha256_canonical({
                    "ledger": ledger_core,
                    "standalone_tickets": [t.to_dict() for t in standalone_tickets_by_pod.get(p.pod_id, [])],
                })
                pod_ledgers.append(ledger_core)

        standalone_tickets_payload = {
            pid: [t.to_dict() for t in tickets]
            for pid, tickets in sorted(standalone_tickets_by_pod.items())
        }

        return {
            "preset": preset_name,
            "now_ms": now,
            "capital_conservation": {
                "total_equity_usd": _exact_dstr(tot_eq),
                "total_allocated_usd": _exact_dstr(total_allocated),
                "unallocated_reserve_usd": _exact_dstr(unallocated_reserve),
                "conserved": (total_allocated <= tot_eq) and ((total_allocated + unallocated_reserve) == tot_eq),
            },
            "mode_partition": {
                "standalone_pod_ids": standalone_ids,
                "stacked_federated_pod_ids": federated_ids,
                "shadow_observe_pod_ids": shadow_ids,
                "paused_pod_ids": paused_ids,
            },
            "pod_health_summary": health_counts,
            "federated_layer": {
                "participating_pod_count": len(federated_ids),
                "gross_turnover_usd": _exact_dstr(fed_gross_turnover_usd),
                "internal_crossed_one_side_usd": _exact_dstr(fed_crossed_one_side_usd),
                "internal_crossed_gross_usd": _exact_dstr(fed_crossed_gross_usd),
                "abs_net_external_usd": _exact_dstr(fed_abs_net_external_usd),
                "crossing_efficiency_ratio": _dstr(crossing_efficiency_ratio, _Q6),
                "standalone_estimated_cost_usd": _dstr(fed_standalone_cost_usd, _Q4),
                "federated_external_cost_usd": _dstr(fed_external_cost_usd, _Q4),
                "crossing_fee_spread_saved_usd": _dstr(fed_crossing_saved_usd, _Q4),
                "routing_fee_spread_saved_usd": _dstr(fed_routing_saved_usd, _Q4),
                "fee_spread_saved_usd": _dstr(fed_total_cost_saved_usd, _Q4),
                "gross_post_exposure_usd": _exact_dstr(fed_gross_post_usd),
                "net_post_exposure_usd": _exact_dstr(fed_net_post_usd),
                "signed_net_dollar_exposure_usd": _exact_dstr(fed_signed_net_dollar_usd),
                "gross_leverage": _dstr(gross_leverage, _Q4),
                "net_leverage": _dstr(net_leverage, _Q4),
                "leverage_reduction_pct": _dstr(leverage_reduction_pct, _Q4),
                "standalone_margin_required_usd": _dstr(standalone_margin_req_usd, _Q4),
                "federated_margin_required_usd": _dstr(fed_margin_req_usd, _Q4),
                "collateral_recycled_usd": _dstr(collateral_recycled_usd, _Q4),
                "collateral_recycling_ratio": _dstr(collateral_recycling_ratio, _Q6),
                "diversification_multiplier": _dstr(diversification_multiplier, _Q4),
                "quantity_conservation_ok": (fed_crossed_gross_usd + fed_abs_net_external_usd) == fed_gross_turnover_usd,
                "cost_conservation_ok": cost_conservation_diff <= _D("1e-35"),
                "internal_cross_fills": [f.to_dict() for f in internal_cross_fills],
                "external_tickets_by_venue": external_tickets_by_venue,
                "symbol_conservation_audit": symbol_conservation_audit,
                "factor_neutralization": {
                    "pre_net_factor_exposures_usd": {
                        k: _dstr(v, _Q4) for k, v in sorted(net_factor_exposures.items())
                    },
                    "post_net_factor_exposures_usd": {
                        k: _dstr(v, _Q4) for k, v in sorted(post_neutralization_factors.items())
                    },
                    "neutralization_hedges": factor_neutralization_hedges,
                },
            },
            "standalone_layer": {
                "isolated_pod_count": len(standalone_ids),
                "tickets_by_pod": standalone_tickets_payload,
            },
            "veto_bus": {
                "summary": veto_summary,
                "events": [ve.to_dict() for ve in veto_events],
            },
            "pod_ledgers": pod_ledgers,
        }

    @classmethod
    def compare_standalone_vs_federated(
        cls,
        pods: Sequence[AutonomousPodUnit],
        *,
        mid_prices_usd: Mapping[str, Decimal],
        total_equity_usd: Decimal,
        now_ms: int,
        veto_inputs: VetoBusInputs | None = None,
        preset_name: str = PRESET_FULL_10_DESK_MASTER_FUND,
    ) -> dict[str, Any]:
        """Run exact apples-to-apples side-by-side comparison: ALL_STANDALONE vs ALL_STACKED_FEDERATED."""
        v_in = VetoBusInputs() if veto_inputs is None else veto_inputs
        standalone_pods = [
            replace(p, execution_mode=MODE_STANDALONE)
            if p.execution_mode in (MODE_STANDALONE, MODE_STACKED_FEDERATED)
            else p
            for p in pods
        ]
        federated_pods = [
            replace(p, execution_mode=MODE_STACKED_FEDERATED)
            if p.execution_mode in (MODE_STANDALONE, MODE_STACKED_FEDERATED)
            else p
            for p in pods
        ]

        # Apply identical veto policy in both comparison arms so cost/leverage deltas are strictly apples-to-apples
        v_standalone = replace(v_in, apply_cross_desk_vetoes_to_standalone=True)
        sa_run = cls.run_cycle(
            standalone_pods,
            mid_prices_usd=mid_prices_usd,
            total_equity_usd=total_equity_usd,
            now_ms=now_ms,
            veto_inputs=v_standalone,
            preset_name=f"{preset_name}__ALL_STANDALONE",
        )
        fed_run = cls.run_cycle(
            federated_pods,
            mid_prices_usd=mid_prices_usd,
            total_equity_usd=total_equity_usd,
            now_ms=now_ms,
            veto_inputs=v_in,
            preset_name=f"{preset_name}__ALL_STACKED_FEDERATED",
        )

        with localcontext(_CTX):
            fed_id_set = set(fed_run["mode_partition"]["stacked_federated_pod_ids"])
            sa_cost = sum(
                (_D(row["actual_external_cost_usd"]) for row in sa_run["pod_ledgers"] if row["pod_id"] in fed_id_set),
                _ZERO,
            )
            fed_layer = fed_run["federated_layer"]
            fed_cost = _D(fed_layer["federated_external_cost_usd"])
            fee_saved = _D(fed_layer["fee_spread_saved_usd"])
            fee_reduction_pct = (fee_saved / sa_cost * _HUNDRED) if sa_cost > _ZERO else _ZERO
            sa_gross_turnover = sum(
                (_D(row["approved_gross_delta_usd"]) for row in sa_run["pod_ledgers"] if row["pod_id"] in fed_id_set),
                _ZERO,
            )

        return {
            "preset": preset_name,
            "all_standalone": {
                "pod_count": len(standalone_pods),
                "gross_turnover_usd": _exact_dstr(sa_gross_turnover),
                "internal_crossed_gross_usd": "0",
                "external_cost_usd": _dstr(sa_cost, _Q4),
                "gross_leverage": fed_layer["gross_leverage"],
                "margin_required_usd": fed_layer["standalone_margin_required_usd"],
                "pod_health_summary": sa_run["pod_health_summary"],
            },
            "stacked_federated": {
                "pod_count": len(federated_pods),
                "gross_turnover_usd": fed_layer["gross_turnover_usd"],
                "internal_crossed_one_side_usd": fed_layer["internal_crossed_one_side_usd"],
                "internal_crossed_gross_usd": fed_layer["internal_crossed_gross_usd"],
                "abs_net_external_usd": fed_layer["abs_net_external_usd"],
                "crossing_efficiency_ratio": fed_layer["crossing_efficiency_ratio"],
                "external_cost_usd": _dstr(fed_cost, _Q4),
                "net_leverage": fed_layer["net_leverage"],
                "margin_required_usd": fed_layer["federated_margin_required_usd"],
                "diversification_multiplier": fed_layer["diversification_multiplier"],
                "pod_health_summary": fed_run["pod_health_summary"],
            },
            "delta_benefits": {
                "fee_spread_saved_usd": _dstr(fee_saved, _Q4),
                "crossing_fee_spread_saved_usd": fed_layer["crossing_fee_spread_saved_usd"],
                "routing_fee_spread_saved_usd": fed_layer["routing_fee_spread_saved_usd"],
                "fee_spread_reduction_pct": _dstr(fee_reduction_pct, _Q4),
                "net_leverage_reduction_pct": fed_layer["leverage_reduction_pct"],
                "collateral_recycled_usd": fed_layer["collateral_recycled_usd"],
                "collateral_recycling_ratio": fed_layer["collateral_recycling_ratio"],
                "diversification_multiplier": fed_layer["diversification_multiplier"],
            },
        }


# ---------------------------------------------------------------------------
# 5. Mixed-Mode Execution Proof
# ---------------------------------------------------------------------------


def run_mixed_mode_execution_proof(*, now_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    """Mechanically prove capital conservation, quantity conservation & Pod C strict isolation.

    Runs:
      - Pod A (`STACKED_FEDERATED`, wants +$40,000 BTC, -$12,000 ETH)
      - Pod B (`STACKED_FEDERATED`, wants -$25,000 BTC, +$18,000 ETH)
      - Pod C (`STANDALONE`, wants +$15,000 BTC, -$10,000 SOL)
    and compares Pod C's joint-run ledger & tickets bit-for-bit against running Pod C alone.
    """
    now = _req_int(now_ms, "now_ms", min_val=0, max_val=_MAX_EPOCH_MS)
    ts = now - 2_000
    mids = {
        "BTC": _D("100000"),
        "ETH": _D("2500"),
        "SOL": _D("200"),
    }

    pod_a = AutonomousPodUnit(
        pod_id="proof_pod_a_federated",
        display_name="Proof Pod A (Federated Carry)",
        category="strategy",
        desk_id="carry",
        venues=("hyperliquid", "binance"),
        allocated_capital_usd=_D("100000"),
        execution_mode=MODE_STACKED_FEDERATED,
        max_drawdown_pct=_D("10.0"),
        daily_loss_limit_pct=_D("3.0"),
        alpha_half_life_sec=_D("1800"),
        desired_positions={"BTC": _D("40000"), "ETH": _D("-12000")},
        current_positions={},
        telemetry_ts_ms=ts,
    )
    pod_b = AutonomousPodUnit(
        pod_id="proof_pod_b_federated",
        display_name="Proof Pod B (Federated Trend)",
        category="strategy",
        desk_id="trend",
        venues=("hyperliquid", "binance"),
        allocated_capital_usd=_D("100000"),
        execution_mode=MODE_STACKED_FEDERATED,
        max_drawdown_pct=_D("10.0"),
        daily_loss_limit_pct=_D("3.0"),
        alpha_half_life_sec=_D("3600"),
        desired_positions={"BTC": _D("-25000"), "ETH": _D("18000")},
        current_positions={},
        telemetry_ts_ms=ts,
    )
    pod_c = AutonomousPodUnit(
        pod_id="proof_pod_c_standalone",
        display_name="Proof Pod C (Standalone Isolated)",
        category="strategy",
        desk_id="session",
        venues=("hyperliquid",),
        allocated_capital_usd=_D("50000"),
        execution_mode=MODE_STANDALONE,
        max_drawdown_pct=_D("10.0"),
        daily_loss_limit_pct=_D("3.0"),
        alpha_half_life_sec=_D("7200"),
        desired_positions={"BTC": _D("15000"), "SOL": _D("-10000")},
        current_positions={},
        telemetry_ts_ms=ts,
    )

    total_eq = _D("300000")
    joint = ComposableStackOrchestrator.run_cycle(
        [pod_a, pod_b, pod_c],
        mid_prices_usd=mids,
        total_equity_usd=total_eq,
        now_ms=now,
        preset_name="MIXED_MODE_PROOF_JOINT",
    )
    solo_c = ComposableStackOrchestrator.run_cycle(
        [pod_c],
        mid_prices_usd=mids,
        total_equity_usd=pod_c.allocated_capital_usd,
        now_ms=now,
        preset_name="MIXED_MODE_PROOF_SOLO_C",
    )

    joint_ledgers = {row["pod_id"]: row for row in joint["pod_ledgers"]}
    solo_c_ledger = solo_c["pod_ledgers"][0]
    joint_c_ledger = joint_ledgers[pod_c.pod_id]

    fed = joint["federated_layer"]
    cap_ok = bool(joint["capital_conservation"]["conserved"])
    qty_ok = bool(fed["quantity_conservation_ok"]) and all(
        audit["quantity_conservation_ok"]
        and audit["gross_turnover_conservation_ok"]
        and audit["per_pod_conservation_ok"]
        and audit["internal_crossed_zero_sum_ok"]
        for audit in fed["symbol_conservation_audit"].values()
    )

    # Verify Pod C NEVER appears in any federated cross fill or federated residual ticket
    c_in_cross = any(
        f["buy_pod_id"] == pod_c.pod_id or f["sell_pod_id"] == pod_c.pod_id
        for f in fed["internal_cross_fills"]
    )
    c_in_fed_tickets = any(
        pod_c.pod_id in t["contributing_pod_ids"]
        for tlist in fed["external_tickets_by_venue"].values()
        for t in tlist
    )
    c_digest_identical = hmac.compare_digest(
        joint_c_ledger["isolation_digest_sha256"],
        solo_c_ledger["isolation_digest_sha256"],
    )
    c_zero_cross = _D(joint_c_ledger["internal_crossed_usd"]) == _ZERO
    pod_c_isolated_ok = (not c_in_cross) and (not c_in_fed_tickets) and c_digest_identical and c_zero_cross
    crossing_savings_positive = _D(fed["internal_crossed_gross_usd"]) > _ZERO and _D(fed["fee_spread_saved_usd"]) > _ZERO

    return {
        "now_ms": now,
        "total_equity_usd": _exact_dstr(total_eq),
        "total_allocated_usd": joint["capital_conservation"]["total_allocated_usd"],
        "unallocated_reserve_usd": joint["capital_conservation"]["unallocated_reserve_usd"],
        "federated_pods": [pod_a.pod_id, pod_b.pod_id],
        "standalone_pod": pod_c.pod_id,
        "federated_gross_turnover_usd": fed["gross_turnover_usd"],
        "federated_internal_crossed_gross_usd": fed["internal_crossed_gross_usd"],
        "federated_abs_net_external_usd": fed["abs_net_external_usd"],
        "federated_fee_spread_saved_usd": fed["fee_spread_saved_usd"],
        "pod_c_joint_isolation_digest_sha256": joint_c_ledger["isolation_digest_sha256"],
        "pod_c_solo_isolation_digest_sha256": solo_c_ledger["isolation_digest_sha256"],
        "capital_conservation_ok": cap_ok,
        "quantity_conservation_ok": qty_ok,
        "pod_c_strict_isolation_ok": pod_c_isolated_ok,
        "federated_crossing_savings_positive": crossing_savings_positive,
        "all_proofs_passed": cap_ok and qty_ok and pod_c_isolated_ok and crossing_savings_positive,
    }


# ---------------------------------------------------------------------------
# 6. Safe Read-Only Estate Discovery (Graceful Offline Fallback on CI)
# ---------------------------------------------------------------------------


def _safe_read_paper_book_summary(book_dir: Path, paper_root: Path) -> dict[str, Any] | None:
    """Safely inspect one `state/paper/<book>` directory without reading secrets or leaking paths."""
    if book_dir.is_symlink() or not book_dir.is_dir():
        return None
    try:
        resolved_root = paper_root.resolve()
        resolved_dir = book_dir.resolve()
        resolved_dir.relative_to(resolved_root)
    except (OSError, ValueError):
        return None

    book_id = book_dir.name
    if not _IDENT_RE.fullmatch(book_id):
        return None
    if book_id.lower() in _EXCLUDED_DISCOVERY_NAMES or "mainnet" in book_id.lower():
        return None

    summary_file: Path | None = None
    for fname in _PAPER_SUMMARY_FILENAMES:
        cand = book_dir / fname
        if cand.is_file() and not cand.is_symlink():
            try:
                cand.resolve().relative_to(resolved_dir)
                summary_file = cand
                break
            except (OSError, ValueError):
                continue

    status = "DIRECTORY_PRESENT_NO_SUMMARY"
    equity_str: str | None = None
    schema_tag: str | None = None
    if summary_file is not None:
        try:
            raw_bytes = summary_file.read_bytes()
            if len(raw_bytes) <= 512_000:
                doc = json.loads(raw_bytes.decode("utf-8"))
                if isinstance(doc, Mapping):
                    status = "ACTIVE_PAPER_SUMMARY"
                    raw_status = doc.get("status")
                    if isinstance(raw_status, str) and _IDENT_RE.fullmatch(raw_status.strip()):
                        status = raw_status.strip()
                    raw_schema = doc.get("schema") or doc.get("schema_version")
                    if isinstance(raw_schema, str) and _IDENT_RE.fullmatch(raw_schema.strip()):
                        schema_tag = raw_schema.strip()
                    raw_eq = doc.get("equity") or doc.get("equity_usd")
                    if isinstance(raw_eq, (int, str)) and not isinstance(raw_eq, bool):
                        try:
                            eq_dec = _req_dec(raw_eq, "paper_equity", min_val=_ZERO)
                            equity_str = _dstr(eq_dec, _Q2)
                        except PodStackValidationError:
                            equity_str = None
                    elif isinstance(raw_eq, float):
                        # Convert finite numeric JSON float from external paper book safely via string
                        if raw_eq == raw_eq and abs(raw_eq) < 1e15 and raw_eq >= 0.0:
                            try:
                                eq_dec = _req_dec(f"{raw_eq:.4f}", "paper_equity", min_val=_ZERO)
                                equity_str = _dstr(eq_dec, _Q2)
                            except PodStackValidationError:
                                equity_str = None
        except (OSError, ValueError, UnicodeDecodeError):
            status = "UNREADABLE_SUMMARY"

    return {
        "book_id": book_id,
        "status": status,
        "has_summary": summary_file is not None,
        "schema": schema_tag,
        "equity_usd": equity_str,
    }


def discover_apex_estate(
    repo_root: Path | str | None = None,
    state_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Read-only, secret-free discovery of APEX desks, standalone bots, and `state/paper/*` books.

    Gracefully falls back to offline catalog mode on CI or clean checkouts where
    `state/paper/` is absent. Never reads `state/mainnet/*`, `run.ps1`, `.env*`,
    `token*`, or leaks absolute host paths.
    """
    root = Path(__file__).resolve().parent.parent if repo_root is None else Path(repo_root)
    sdir = (root / "state") if state_dir is None else Path(state_dir)

    desks: list[dict[str, Any]] = []
    for desk_id, label, rel_probe in APEX_TEN_DESK_PROBES:
        present = (root / rel_probe).is_file()
        desks.append({
            "desk_id": desk_id,
            "label": label,
            "module_present": present,
        })

    bots: list[dict[str, Any]] = []
    for bot_dir in APEX_STANDALONE_BOT_DIRS:
        present = (root / bot_dir).is_dir()
        bots.append({
            "bot_id": bot_dir,
            "directory_present": present,
        })

    paper_books: list[dict[str, Any]] = []
    paper_root = sdir / "paper"
    paper_root_exists = False
    if paper_root.is_dir() and not paper_root.is_symlink():
        # Never touch anything named mainnet
        if "mainnet" not in [part.lower() for part in paper_root.parts]:
            paper_root_exists = True
            try:
                children = sorted(paper_root.iterdir(), key=lambda p: p.name)
            except OSError:
                children = []
            for child in children[:64]:
                item = _safe_read_paper_book_summary(child, paper_root)
                if item is not None:
                    paper_books.append(item)

    discovery_mode = "LIVE_PAPER_STATE_DISCOVERED" if paper_books else "OFFLINE_CATALOG_FALLBACK"
    return {
        "discovery_mode": discovery_mode,
        "desks_available_count": sum(1 for d in desks if d["module_present"]),
        "desks_total_count": len(desks),
        "desks": desks,
        "standalone_bots_available_count": sum(1 for b in bots if b["directory_present"]),
        "standalone_bots_total_count": len(bots),
        "standalone_bots": bots,
        "paper_state_present": paper_root_exists,
        "paper_books_discovered_count": len(paper_books),
        "paper_books": paper_books,
    }


# ---------------------------------------------------------------------------
# 7. Canonical Viewer-Safe SHA-256 Sealed Snapshot (Control Center v21.12.0)
# ---------------------------------------------------------------------------


def build_composable_pod_stack_snapshot(
    repo_root: Path | str | None = None,
    state_dir: Path | str | None = None,
    preset: str = PRESET_FULL_10_DESK_MASTER_FUND,
    *,
    now_ms: int = SAMPLE_NOW_MS,
    solo_pod_id: str | None = None,
    custom_pod_specs: Sequence[Mapping[str, Any]] | None = None,
    total_equity_usd: Decimal | None = None,
    veto_inputs: VetoBusInputs | None = None,
) -> dict[str, Any]:
    """Discover APEX estate, compare ALL_STANDALONE vs STACKED_FEDERATED, and emit sealed `apex.composable_pod_stack.v1`."""
    now = _req_int(now_ms, "now_ms", min_val=0, max_val=_MAX_EPOCH_MS)
    preset_key = str(preset).strip().upper()
    pods, mid_prices, default_eq = ComposableStackOrchestrator.build_preset_pods(
        preset_key,
        now_ms=now,
        solo_pod_id=solo_pod_id,
        custom_pod_specs=custom_pod_specs,
    )
    tot_eq = default_eq if total_equity_usd is None else _req_dec(total_equity_usd, "total_equity_usd", min_val=_ZERO)
    v_in = VetoBusInputs() if veto_inputs is None else veto_inputs

    estate = discover_apex_estate(repo_root=repo_root, state_dir=state_dir)
    active_cycle = ComposableStackOrchestrator.run_cycle(
        pods,
        mid_prices_usd=mid_prices,
        total_equity_usd=tot_eq,
        now_ms=now,
        veto_inputs=v_in,
        preset_name=preset_key,
    )
    comparison = ComposableStackOrchestrator.compare_standalone_vs_federated(
        pods,
        mid_prices_usd=mid_prices,
        total_equity_usd=tot_eq,
        now_ms=now,
        veto_inputs=v_in,
        preset_name=preset_key,
    )
    mixed_proof = run_mixed_mode_execution_proof(now_ms=now)

    presets_catalog = [
        {
            "preset_id": spec["preset_id"],
            "title": spec["title"],
            "description": spec["description"],
            "default_execution_mode": spec["default_execution_mode"],
            "pod_count": len(spec["pod_ids"]),
            "pod_ids": list(spec["pod_ids"]),
        }
        for spec in STACK_PRESETS.values()
    ]

    body: dict[str, Any] = {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "target_ui_version": TARGET_UI_VERSION,
        "spec_doc": SPEC_DOC,
        "now_ms": now,
        "selected_preset": preset_key,
        "available_presets": presets_catalog,
        "estate_discovery": estate,
        "active_cycle": active_cycle,
        "standalone_vs_federated_comparison": comparison,
        "mixed_mode_execution_proof": mixed_proof,
        "constitutional_guarantees": {
            "reduce_only_halt_flatten_never_blocked": True,
            "drift_protocol_hard_blocked": True,
            "kamino_zero_bp_refused": True,
            "mt5_live_blocked": True,
            "american_box_options_blocked": True,
            "exact_decimal_arithmetic": True,
            "zero_apex_live_imports": True,
        },
    }

    violations = find_viewer_safety_violations(body)
    if violations:
        raise PodSafetyRefusalError(
            "VIEWER_SAFETY_VIOLATION",
            f"Refusing to emit non-viewer-safe snapshot: {violations[:5]}",
        )

    digest = _sha256_canonical(body)
    snapshot = dict(body)
    snapshot["snapshot_sha256"] = digest
    return snapshot


def verify_composable_pod_stack_snapshot(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Verify viewer-safety and constant-time SHA-256 tamper-evident integrity of a snapshot."""
    if not isinstance(snapshot, Mapping):
        return {"ok": False, "reason": "NOT_A_MAPPING", "violations": ["NOT_A_MAPPING"]}

    claimed = snapshot.get("snapshot_sha256")
    if not isinstance(claimed, str) or not _SHA256_RE.fullmatch(claimed):
        return {"ok": False, "reason": "INVALID_OR_MISSING_SHA256", "violations": ["INVALID_OR_MISSING_SHA256"]}

    if snapshot.get("schema") != SCHEMA:
        return {"ok": False, "reason": "SCHEMA_MISMATCH", "violations": ["SCHEMA_MISMATCH"]}

    body = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    violations = find_viewer_safety_violations(body)
    if violations:
        return {"ok": False, "reason": "VIEWER_SAFETY_VIOLATION", "violations": violations}

    recomputed = _sha256_canonical(body)
    hash_ok = hmac.compare_digest(claimed, recomputed)
    return {
        "ok": hash_ok,
        "reason": "VERIFIED" if hash_ok else "SHA256_TAMPER_DETECTED",
        "claimed_sha256": claimed,
        "recomputed_sha256": recomputed,
        "violations": [],
    }


# ---------------------------------------------------------------------------
# 8. Strict Causal Lookahead-Shuffling Proof (prefix_sha256)
# ---------------------------------------------------------------------------


def build_offline_sample_timeline(start_now_ms: int = SAMPLE_NOW_MS, steps: int = 6) -> list[dict[str, Any]]:
    """Construct a deterministic multi-step timeline for strict causal `prefix_sha256` verification."""
    n = _req_int(steps, "steps", min_val=2, max_val=48)
    t0 = _req_int(start_now_ms, "start_now_ms", min_val=0, max_val=_MAX_EPOCH_MS)
    step_ms = 60_000
    frames: list[dict[str, Any]] = []
    stress_seq = (_D("30"), _D("45"), _D("75"), _D("105"), _D("135"), _D("50"))
    btc_deltas = (_D("25000"), _D("30000"), _D("20000"), _D("35000"), _D("15000"), _D("28000"))
    eth_deltas = (_D("-18000"), _D("-22000"), _D("-14000"), _D("-26000"), _D("-12000"), _D("-20000"))

    for idx in range(n):
        now = t0 + idx * step_ms
        stress = stress_seq[idx % len(stress_seq)]
        b_des = btc_deltas[idx % len(btc_deltas)]
        e_des = eth_deltas[idx % len(eth_deltas)]
        frames.append({
            "now_ms": now,
            "r2_box_stress_bp": stress,
            "o4_attacked_symbols": ("HYPE",) if idx == 3 else (),
            "pod_a_btc_desired": b_des,
            "pod_b_btc_desired": -(b_des * _D("0.60")),
            "pod_a_eth_desired": e_des,
            "pod_b_eth_desired": -(e_des * _D("0.75")),
            "pod_a_equity_usd": _D("100000") - _D(str(idx * 1500)),
        })
    return frames


def runtime_causal_digest_series(frames: Sequence[Mapping[str, Any]]) -> list[int]:
    """Run causal pod-stack evaluation strictly step-by-step with causal running peak equity."""
    digests: list[int] = []
    mids = {"BTC": _D("95000"), "ETH": _D("3200"), "HYPE": _D("25")}
    peak_a = _D("100000")
    prev_now: int | None = None

    for frame in frames:
        now = _req_int(frame["now_ms"], "frame.now_ms", min_val=0, max_val=_MAX_EPOCH_MS)
        if prev_now is not None and now <= prev_now:
            raise PodStackValidationError("NON_MONOTONIC_TIMELINE", "Timeline now_ms must be strictly increasing")
        prev_now = now

        eq_a = _req_dec(frame["pod_a_equity_usd"], "pod_a_equity_usd", min_val=_ZERO)
        if eq_a > peak_a:
            peak_a = eq_a

        pod_a = AutonomousPodUnit(
            pod_id="causal_pod_a",
            category="strategy",
            desk_id="carry",
            venues=("hyperliquid", "binance"),
            allocated_capital_usd=_D("100000"),
            equity_usd=eq_a,
            peak_equity_usd=peak_a,
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("10.0"),
            daily_loss_limit_pct=_D("3.0"),
            alpha_half_life_sec=_D("3600"),
            desired_positions={
                "BTC": _req_dec(frame["pod_a_btc_desired"], "pod_a_btc_desired"),
                "ETH": _req_dec(frame["pod_a_eth_desired"], "pod_a_eth_desired"),
            },
            telemetry_ts_ms=now - 1_000,
        )
        pod_b = AutonomousPodUnit(
            pod_id="causal_pod_b",
            category="strategy",
            desk_id="trend",
            venues=("hyperliquid", "binance"),
            allocated_capital_usd=_D("100000"),
            execution_mode=MODE_STACKED_FEDERATED,
            max_drawdown_pct=_D("10.0"),
            daily_loss_limit_pct=_D("3.0"),
            alpha_half_life_sec=_D("7200"),
            desired_positions={
                "BTC": _req_dec(frame["pod_b_btc_desired"], "pod_b_btc_desired"),
                "ETH": _req_dec(frame["pod_b_eth_desired"], "pod_b_eth_desired"),
            },
            telemetry_ts_ms=now - 1_000,
        )
        v_in = VetoBusInputs(
            r2_box_stress_bp=_req_dec(frame["r2_box_stress_bp"], "r2_box_stress_bp"),
            o4_attacked_symbols=frozenset(frame.get("o4_attacked_symbols", ())),
        )
        res = ComposableStackOrchestrator.run_cycle(
            [pod_a, pod_b],
            mid_prices_usd=mids,
            total_equity_usd=_D("250000"),
            now_ms=now,
            veto_inputs=v_in,
            preset_name="CAUSAL_TIMELINE",
        )
        digests.append(int(_sha256_canonical(res), 16))
    return digests


def _prefix_sha256(digests: Sequence[int]) -> str:
    h = hashlib.sha256()
    for val in digests:
        raw = f"{val:064x}".encode("ascii")
        h.update(len(raw).to_bytes(4, "big"))
        h.update(raw)
    return h.hexdigest()


def _mutate_future_frame(
    frame: Mapping[str, Any],
    new_now_ms: int,
    rng: random.Random,
    *,
    mutate: bool,
    negate: bool,
) -> dict[str, Any]:
    out = dict(frame)
    out["now_ms"] = new_now_ms
    if negate:
        out["pod_a_btc_desired"] = -_D(frame["pod_a_btc_desired"])
        out["pod_b_btc_desired"] = -_D(frame["pod_b_btc_desired"])
        out["pod_a_eth_desired"] = -_D(frame["pod_a_eth_desired"])
        out["pod_b_eth_desired"] = -_D(frame["pod_b_eth_desired"])
        out["r2_box_stress_bp"] = _D("140")
    elif mutate:
        bump = _D(str(rng.randint(1000, 9000)))
        out["pod_a_btc_desired"] = _D(frame["pod_a_btc_desired"]) + bump
        out["pod_b_btc_desired"] = _D(frame["pod_b_btc_desired"]) - bump
        out["r2_box_stress_bp"] = _D(frame["r2_box_stress_bp"]) + _D("25")
        out["pod_a_equity_usd"] = max(_D("50000"), _D(frame["pod_a_equity_usd"]) - _D("5000"))
    return out


def prove_causality_prefix_sha256(
    frames: Sequence[Mapping[str, Any]] | None = None,
    *,
    cuts: Sequence[int] | None = None,
    seed: int = 0,
    fn: Callable[[Sequence[Mapping[str, Any]]], Sequence[int]] | None = None,
) -> dict[str, Any]:
    """Prove bit-for-bit `prefix_sha256` causal invariance across 5 future-suffix counterfactuals."""
    rows = list(build_offline_sample_timeline() if frames is None else frames)
    if len(rows) < 2:
        raise PodStackValidationError("INSUFFICIENT_FRAMES", "prove_causality_prefix_sha256 requires >= 2 frames")
    seed_i = _req_int(seed, "seed", min_val=0)
    boundaries = (
        list(range(1, len(rows)))
        if cuts is None
        else sorted({_req_int(c_idx, "cut", min_val=1, max_val=len(rows) - 1) for c_idx in cuts})
    )
    if not boundaries:
        raise PodStackValidationError("INVALID_CUTS", "At least one cut in [1, n-1] is required")

    signal_fn = runtime_causal_digest_series if fn is None else fn
    baseline = list(signal_fn(rows))
    if len(baseline) != len(rows):
        raise PodStackValidationError("LENGTH_MISMATCH", "signal_fn output length must equal input length")

    rng = random.Random(seed_i)
    prefix_hashes: dict[int, str] = {}
    perturbation_names = ("truncate", "shuffle", "reverse", "negate", "perturb")

    for cut in boundaries:
        prefix = rows[:cut]
        suffix = rows[cut:]
        cut_ts = int(prefix[-1]["now_ms"])
        shuffled = suffix.copy()
        rng.shuffle(shuffled)

        def _build_suffix(seq: Sequence[Mapping[str, Any]], *, mutate: bool, negate: bool) -> list[dict[str, Any]]:
            return [
                _mutate_future_frame(fr, cut_ts + k * 60_000, rng, mutate=mutate, negate=negate)
                for k, fr in enumerate(seq, start=1)
            ]

        variants = {
            "truncate": [],
            "shuffle": _build_suffix(shuffled, mutate=False, negate=False),
            "reverse": _build_suffix(suffix[::-1], mutate=False, negate=False),
            "negate": _build_suffix(suffix, mutate=True, negate=True),
            "perturb": _build_suffix(shuffled, mutate=True, negate=False),
        }
        expected = baseline[:cut]
        prefix_hashes[cut] = _prefix_sha256(expected)
        for pname in perturbation_names:
            observed = list(signal_fn(prefix + variants[pname]))[:cut]
            if observed != expected:
                offending = next(i for i, (a, b) in enumerate(zip(expected, observed)) if a != b)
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
# CLI entrypoint
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="APEX Wave 32-A Universal Autonomous Pod & Composable Multi-Stack Runtime (Pure Lane A).",
    )
    parser.add_argument(
        "--preset",
        default=PRESET_FULL_10_DESK_MASTER_FUND,
        choices=sorted(STACK_PRESETS.keys()),
        help="Declarative stack preset to evaluate.",
    )
    parser.add_argument("--solo-pod-id", default=None, help="Pod ID when --preset SOLO_POD.")
    parser.add_argument("--json", action="store_true", help="Emit canonical JSON snapshot.")
    parser.add_argument("--verify-causality", action="store_true", help="Also run prefix_sha256 causality proof.")
    args = parser.parse_args(argv)

    snap = build_composable_pod_stack_snapshot(preset=args.preset, solo_pod_id=args.solo_pod_id)
    if args.verify_causality:
        snap = dict(snap)
        snap["causality_proof"] = prove_causality_prefix_sha256()

    if args.json:
        print(json.dumps(snap, sort_keys=True, indent=2, allow_nan=False))
    else:
        cmp_d = snap["standalone_vs_federated_comparison"]["delta_benefits"]
        print(
            f"[{snap['schema']}] preset={snap['selected_preset']} "
            f"fee_saved=${cmp_d['fee_spread_saved_usd']} "
            f"lev_reduction={cmp_d['net_leverage_reduction_pct']}% "
            f"collateral_recycled=${cmp_d['collateral_recycled_usd']} "
            f"sha256={snap['snapshot_sha256'][:16]}..."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
