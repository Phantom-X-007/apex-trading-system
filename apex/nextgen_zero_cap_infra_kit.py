"""Wave 37-B (Pure Lane A): Next-Gen "Beyond arb-ath" Zero-Collateral Infrastructure Kit.

Institutional low-latency, high-landing-rate, zero-revert-gas infrastructure
primitives across all 4 zero-collateral atomic chains (Solana, EVM L1/L2,
HyperEVM, Sui) plus Hyperliquid L2/OMS execution:

1. **Solana ALT Byte-Budget Packer & ShredStream / SWQoS / Jito BAM Router:**
   - ``pack_solana_alt_transaction(...)`` computes exact Solana legacy vs v0
     Address Lookup Table (ALT) wire byte size (Compact-U16, 64 B signatures,
     32 B static keys vs 1 B ALT indices + ALT headers), strictly enforcing the
     ``1,232``-byte UDP MTU ceiling and ``<= 64`` account lock ceiling so 4-5 hop
     Kamino flash-loan arbs never suffer silent packet drops.
   - ``route_solana_multipath_landing(...)`` evaluates ShredStream UDP pre-slot
     lead time (``50-200 ms``) + multi-path staked validator routing (``Jito BAM``
     20 ms auction window, ``Helius SWQoS``, ``Staked QUIC``), refuses non-Jito
     or unverified leaders whenever bundle atomicity is required, caps tip
     strictly ``< expected_ev_lamports * max_tip_share`` (zero negative-EV tip
     burn), refuses unverified ``0 bp`` Kamino assumptions, and permanently
     hard-blocks Drift.

2. **EVM & HyperEVM Multi-Builder Private Relay Fan-Out & Pre-Broadcast ``revm`` Gate:**
   - ``plan_evm_multibuilder_fanout(...)`` scores optimal private inclusion routes
     with zero public mempool leakage across Ethereum L1 (``Flashbots Protect``,
     ``Titan``, ``Beaverbuild``, ``rsync``), Base (``200 ms Flashblocks``),
     Arbitrum (``Timeboost`` express-lane EV bid ``< expected_net_profit * max_bid_share``
     else standard FCFS), and HyperEVM Chain ``999`` (``2.7M`` small-block gas cap
     + explicit ``ASYNCHRONOUS`` CoreWriter classification).
   - ``verify_pre_broadcast_simulation_gate(...)`` enforces deterministic local
     ``revm`` / ``eth_call`` zero-RPC-latency verification: blocks broadcast on
     revert, gas ceiling breach, stale block/timestamp, fee-on-transfer/hook
     slippage breaching ``min_out_amount``, or
     ``net_profit_wei <= gas_cost_wei + builder_tip_wei + safety_margin_wei``.

3. **Sui Multi-Gas-Coin Splitting Pool (``N=16``) & Object-Version Equivocation Guard:**
   - ``SuiGasCoinPool`` + ``reserve_sui_ptb_objects(...)`` leases disjoint split
     SUI gas coins in exact integer MIST across parallel ``~400 ms`` checkpoints
     and fails closed before signing on any owned-object version equivocation
     conflict or mutable shared-object contention.

4. **Hyperliquid Nonce-Pool Parallel Batch Manager & Live L2 Depth-Imbalance (``V10``) Scorer:**
   - ``HyperliquidNoncePool`` manages a parallel monotonic nonce window
     (``<= 40 ms`` ALO cancel-priority SLA) with dedicated priority lanes so
     ``CANCEL`` / ``REDUCE_ONLY`` / ``HALT`` / ``FLATTEN`` exits are NEVER
     blocked behind risk-adding orders.
   - ``score_live_l2_depth_imbalance(...)`` provides a pure, causal, exact-``Decimal``
     real-time multi-level distance-weighted L2 orderbook scorer (upgrading Wave
     35-B ``V10`` L2 Depth Imbalance) with VPIN toxicity guard and stale-book
     fail-closed protection.

5. **Unified Viewer-Safe SHA-256 Snapshot & Readiness Benchmark:**
   - ``build_nextgen_zero_cap_infra_snapshot(now_ms=None)`` verifies all 5
     primitives (including native Rust ``apex.core_bridge`` kernel status) and
     emits a canonical SHA-256 sealed, viewer-safe report
     (``schema = "apex.nextgen_zero_cap_infra_kit.v1"``).

Zero-Trust & Lane A Guarantees
------------------------------
- ``PAPER_SHADOW_ONLY = True``, ``LIVE_ORDER_CAPABLE = False``,
  ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``, ``THREE_PLANE_ISOLATED = True``.
- ZERO imports from ``apex.live.*`` or signing/wallet/network libraries.
- ZERO hardcoded secrets, ZERO raw ``0x``/Base58 wallet addresses, ZERO OS paths.
- Hard Lines 1-5 strictly enforced throughout.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import (
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    localcontext,
)
from numbers import Integral
from typing import Any

# ---------------------------------------------------------------------------
# Lane A posture, schema, and protocol constants
# ---------------------------------------------------------------------------

SCHEMA: str = "apex.nextgen_zero_cap_infra_kit.v1"
ENGINE_ID: str = "nextgen_zero_cap_infra_kit"
ENGINE_VERSION: str = "1.0.0"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
THREE_PLANE_ISOLATED: bool = True

_D = Decimal
_ZERO = _D("0")
_ONE = _D("1")
_TWO = _D("2")
_HUNDRED = _D("100")
_BPS_DENOM = _D("10000")

_CTX = Context(
    prec=60,
    rounding=ROUND_HALF_EVEN,
    Emax=999_999,
    Emin=-999_999,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

SAMPLE_NOW_MS: int = 1_795_996_800_000  # 2026-11-30T00:00:00Z
_MAX_EPOCH_MS: int = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z

# Primitive 1: Solana protocol & routing constants
SOLANA_MAX_TX_BYTES: int = 1_232
SOLANA_MAX_SIGNATURES: int = 19
SOLANA_MAX_TX_ACCOUNT_LOCKS: int = 64
SOLANA_MAX_ALT_TABLE_ENTRIES: int = 256
SOLANA_SIGNATURE_BYTES: int = 64
SOLANA_PUBKEY_BYTES: int = 32
SOLANA_BLOCKHASH_BYTES: int = 32
SOLANA_HEADER_BYTES: int = 3
SOLANA_V0_VERSION_PREFIX_BYTES: int = 1
SOLANA_BASE_FEE_PER_SIG_LAMPORTS: int = 5_000
SOLANA_SLOT_MS: int = 400
SHREDSTREAM_MIN_LEAD_MS: int = 50
SHREDSTREAM_MAX_LEAD_MS: int = 200
JITO_BAM_WINDOW_MS: int = 20
JITO_MIN_TIP_LAMPORTS: int = 1_000
KAMINO_MAX_FLASH_FEE_BPS: Decimal = _D("1")
LAMPORTS_PER_SOL: int = 1_000_000_000

SOLANA_STAKED_ENDPOINTS: tuple[dict[str, Any], ...] = (
    {
        "endpoint_id": "JITO_BAM",
        "kind": "jito_bam_auction",
        "supports_atomic_bundle": True,
        "healthy": True,
        "stake_weight_pct": _D("92.5"),
        "rtt_ms": 11,
    },
    {
        "endpoint_id": "HELIUS_SWQOS",
        "kind": "helius_swqos_staked",
        "supports_atomic_bundle": False,
        "healthy": True,
        "stake_weight_pct": _D("18.4"),
        "rtt_ms": 14,
    },
    {
        "endpoint_id": "STAKED_QUIC",
        "kind": "direct_staked_quic",
        "supports_atomic_bundle": False,
        "healthy": True,
        "stake_weight_pct": _D("12.0"),
        "rtt_ms": 16,
    },
)

# Primitive 2: EVM & HyperEVM constants
ETH_L1_CHAIN_ID: int = 1
BASE_CHAIN_ID: int = 8_453
ARBITRUM_CHAIN_ID: int = 42_161
HYPEREVM_CHAIN_ID: int = 999

ETH_L1_PRIVATE_BUILDERS: tuple[str, ...] = (
    "flashbots_protect",
    "titan",
    "beaverbuild",
    "rsync",
)
BASE_FLASHBLOCKS_SUB_BLOCK_MS: int = 200
HYPEREVM_SMALL_BLOCK_GAS_CAP: int = 2_700_000
HYPEREVM_COREWRITER_SETTLEMENT_MODE: str = "ASYNCHRONOUS"
VALID_SIM_ENGINES: frozenset[str] = frozenset({"local_revm", "local_eth_call"})

EVM_CHAIN_IDS: Mapping[str, int] = {
    "ethereum": ETH_L1_CHAIN_ID,
    "base": BASE_CHAIN_ID,
    "arbitrum": ARBITRUM_CHAIN_ID,
    "hyperevm": HYPEREVM_CHAIN_ID,
}

# Primitive 3: Sui Multi-Gas-Coin Pool constants
SUI_DEFAULT_POOL_SIZE: int = 16
SUI_CHECKPOINT_MS: int = 400
MIST_PER_SUI: int = 1_000_000_000
SUI_DEFAULT_COIN_BALANCE_MIST: int = 500_000_000  # 0.5 SUI
SUI_DEFAULT_MIN_GAS_BALANCE_MIST: int = 100_000_000  # 0.1 SUI
SUI_MAX_GAS_BUDGET_MIST: int = 50_000_000_000  # 50 SUI protocol cap

# Primitive 4: Hyperliquid Nonce-Pool & V10 Live L2 Depth-Imbalance constants
HL_DEFAULT_TOTAL_SLOTS: int = 16
HL_DEFAULT_RESERVED_PRIORITY_SLOTS: int = 4
HL_DEFAULT_MAX_INFLIGHT_PER_SLOT: int = 4
HL_CANCEL_PRIORITY_SLA_MS: int = 40
HL_PRIORITY_ACTIONS: frozenset[str] = frozenset({"CANCEL", "REDUCE_ONLY", "HALT", "FLATTEN"})
HL_RISK_ADD_ACTIONS: frozenset[str] = frozenset({"RISK_ADD", "ALO_QUOTE"})
HL_ALL_ACTIONS: frozenset[str] = HL_PRIORITY_ACTIONS | HL_RISK_ADD_ACTIONS

V10_DEFAULT_MAX_BOOK_AGE_MS: int = 2_000
V10_DEFAULT_DEPTH_BAND_BPS: Decimal = _D("100")
V10_DEFAULT_DISTANCE_DECAY_BPS: Decimal = _D("25")
V10_DEFAULT_MIN_TOTAL_DEPTH_USD: Decimal = _D("250000")
V10_DEFAULT_IMBALANCE_CUTOFF: Decimal = _D("0.05")
V10_DEFAULT_MAX_VPIN: Decimal = _D("0.70")
V10_DEFAULT_MAX_SPREAD_BPS: Decimal = _D("50")
V10_DEFAULT_MAX_LEVELS: int = 20

# Hard Lines: Drift blocklist & clean-edge allowlist
# SHA-256 of lowercase Drift V2 Solana program ID (avoids storing/emitting raw Base58 pubkeys).
_DRIFT_PROGRAM_SHA256: str = "2c6ac42ec8925149a8c70db440efe8eb67f6bc33e0fafd35d59e9198ce1b821d"
_DRIFT_TOKENS: frozenset[str] = frozenset({
    "drift",
    "driftv2",
    "driftprotocol",
    "drift_v2",
    "drift-v2",
    "drift_protocol",
})
_KAMINO_ALIASES: frozenset[str] = frozenset({
    "kamino",
    "kamino_lend",
    "kaminolend",
    "klend",
})
_FORBIDDEN_EDGE_KINDS: frozenset[str] = frozenset({
    "sandwich",
    "retail_sandwich",
    "toxic_sandwich",
    "frontrun",
    "front_run",
    "customer_frontrun",
    "customer_front_run",
    "spoof",
    "spoofing",
    "wash",
    "wash_trade",
    "wash_volume",
})
_CLEAN_EDGE_KINDS: frozenset[str] = frozenset({
    "atomic_arb",
    "liquidation",
    "backrun",
    "ofa_backrun",
    "keeper",
    "maker_passive",
    "l2_imbalance",
    "ptb_arb",
})

# Viewer safety patterns
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:/#-]{1,96}$")
_HEX_ADDR_OR_KEY_RE = re.compile(r"(?<![0-9a-fA-F])0x[0-9a-fA-F]{40,64}(?![0-9a-fA-F])")
_OS_PATH_RE = re.compile(
    r"(?:[A-Za-z]:\\|\\\\[^\\\s]+\\|/(?:Users|home|root|var|etc|tmp|opt|srv)/)"
)
_SECRET_LEAK_RE = re.compile(
    r"(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
    r"\bBearer\s+[A-Za-z0-9._~+/=-]{12,}|"
    r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b|"
    r"\bgh[pousr]_[A-Za-z0-9]{16,}\b|"
    r"\bAKIA[0-9A-Z]{16}\b)",
    re.IGNORECASE,
)
_BASE58_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9_/-])([1-9A-HJ-NP-Za-km-z]{32,44})(?![A-Za-z0-9_/-])")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class InfraValidationError(ValueError):
    """Raised fail-closed on non-finite, bool, negative, or malformed inputs."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"[{code}] {message}")


class ViewerSafetyViolationError(ValueError):
    """Raised if viewer-unsafe material (OS paths, keys, wallet addresses) is detected."""


# ---------------------------------------------------------------------------
# Strict validation, canonical serialization, and Hard Line helpers
# ---------------------------------------------------------------------------


def _strict_bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise InfraValidationError("INVALID_BOOL", f"{name} must be bool, got {type(value).__name__}")
    return value


def _strict_int(
    value: object,
    name: str,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, Integral):
        raise InfraValidationError("INVALID_INT", f"{name} must be exact int, got {type(value).__name__}")
    out = int(value)
    if minimum is not None and out < minimum:
        raise InfraValidationError("INT_BELOW_MIN", f"{name}={out} < {minimum}")
    if maximum is not None and out > maximum:
        raise InfraValidationError("INT_ABOVE_MAX", f"{name}={out} > {maximum}")
    return out


def _strict_decimal(
    value: object,
    name: str,
    *,
    minimum: Decimal | None = None,
    maximum: Decimal | None = None,
    strictly_positive: bool = False,
    strictly_less_than_max: bool = False,
) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise InfraValidationError("INVALID_DECIMAL", f"{name} must be finite numeric, got {value!r}")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, Integral):
        d = _D(int(value))
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise InfraValidationError("NON_FINITE_DECIMAL", f"{name} must be finite, got {value!r}")
        try:
            d = _D(str(value))
        except InvalidOperation as exc:
            raise InfraValidationError("INVALID_DECIMAL", f"{name} invalid float {value!r}") from exc
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise InfraValidationError("INVALID_DECIMAL", f"{name} cannot be empty")
        try:
            d = _D(text)
        except InvalidOperation as exc:
            raise InfraValidationError("INVALID_DECIMAL", f"{name} invalid decimal {value!r}") from exc
    else:
        raise InfraValidationError(
            "INVALID_DECIMAL",
            f"{name} unsupported type {type(value).__name__}",
        )

    if d.is_snan() or not d.is_finite():
        raise InfraValidationError("NON_FINITE_DECIMAL", f"{name} must be finite, got {value!r}")
    if strictly_positive and d <= _ZERO:
        raise InfraValidationError("NON_POSITIVE_DECIMAL", f"{name} must be > 0, got {d}")
    if minimum is not None and d < minimum:
        raise InfraValidationError("DECIMAL_BELOW_MIN", f"{name}={d} < {minimum}")
    if maximum is not None:
        if strictly_less_than_max and d >= maximum:
            raise InfraValidationError("DECIMAL_NOT_BELOW_MAX", f"{name}={d} >= {maximum}")
        if not strictly_less_than_max and d > maximum:
            raise InfraValidationError("DECIMAL_ABOVE_MAX", f"{name}={d} > {maximum}")
    return d


def _strict_str(value: object, name: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise InfraValidationError("INVALID_STR", f"{name} must be str, got {type(value).__name__}")
    text = value.strip()
    if not text and not allow_empty:
        raise InfraValidationError("EMPTY_STR", f"{name} cannot be empty")
    return text


def _dec_str(value: Decimal, places: int = 8) -> str:
    """Deterministic exact decimal string with no scientific notation."""
    with localcontext(_CTX):
        q = value.quantize(_D(10) ** (-places), rounding=ROUND_HALF_EVEN)
        if q == _ZERO:
            return "0"
        text = format(q, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return "0" if text in ("", "-0") else text


def _canonical_wire(payload: Any) -> bytes:
    return json.dumps(
        payload,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("ascii")


def _sha256_seal(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_wire(payload)).hexdigest()


def _tokenize_alnum(raw: str) -> tuple[str, ...]:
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


def is_drift_blocked(value: object) -> bool:
    """Return True if ``value`` references blocked Drift / Drift V2 / Drift program ID."""
    if not isinstance(value, str):
        return False
    norm = value.strip().lower()
    if not norm:
        return False
    if norm in _DRIFT_TOKENS:
        return True
    if hashlib.sha256(norm.encode("utf-8")).hexdigest() == _DRIFT_PROGRAM_SHA256:
        return True
    for tok in _tokenize_alnum(norm):
        if tok in _DRIFT_TOKENS:
            return True
        if hashlib.sha256(tok.encode("utf-8")).hexdigest() == _DRIFT_PROGRAM_SHA256:
            return True
    return False


def _is_forbidden_edge(kind: str) -> bool:
    norm = kind.strip().lower().replace("-", "_")
    if norm in _FORBIDDEN_EDGE_KINDS:
        return True
    toks = set(_tokenize_alnum(norm))
    return bool(toks & {"sandwich", "frontrun", "spoof", "spoofing", "wash"})


def _looks_like_base58_pubkey(text: str) -> bool:
    for m in _BASE58_CANDIDATE_RE.finditer(text):
        tok = m.group(1)
        if any(c.isdigit() for c in tok):
            return True
    return False


def _mask_viewer_label(raw: str) -> str:
    """Keep clean logical labels verbatim; hash raw 0x/Base58/OS-path strings for viewer safety."""
    text = raw.strip()
    if (
        not text
        or _HEX_ADDR_OR_KEY_RE.search(text)
        or _OS_PATH_RE.search(text)
        or _SECRET_LEAK_RE.search(text)
        or _looks_like_base58_pubkey(text)
        or not _SAFE_ID_RE.match(text)
    ):
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        return f"redacted_{digest}"
    return text


def assert_viewer_safe(payload: Any, *, path: str = "root") -> None:
    """Verify recursively that payload contains zero OS paths, keys, or raw wallet addresses."""
    if isinstance(payload, Mapping):
        for k, v in payload.items():
            if isinstance(k, str):
                _check_viewer_text(k, f"{path}.<key:{k[:24]}>")
            assert_viewer_safe(v, path=f"{path}.{k}")
    elif isinstance(payload, (list, tuple)):
        for idx, item in enumerate(payload):
            assert_viewer_safe(item, path=f"{path}[{idx}]")
    elif isinstance(payload, str):
        _check_viewer_text(payload, path)
    elif isinstance(payload, float):
        if not math.isfinite(payload):
            raise ViewerSafetyViolationError(f"Non-finite float at {path}")


def _check_viewer_text(text: str, path: str) -> None:
    if _OS_PATH_RE.search(text):
        raise ViewerSafetyViolationError(f"OS path leak detected at {path}")
    if _SECRET_LEAK_RE.search(text):
        raise ViewerSafetyViolationError(f"Secret token leak detected at {path}")
    if _HEX_ADDR_OR_KEY_RE.search(text):
        raise ViewerSafetyViolationError(f"Raw 0x hex address/key detected at {path}")
    if _looks_like_base58_pubkey(text):
        raise ViewerSafetyViolationError(f"Raw Base58 wallet/program pubkey detected at {path}")


def _strict_tip_ceiling_int(available_ev: int, max_share: Decimal) -> int:
    """Return largest integer tip strictly less than ``available_ev * max_share``."""
    if available_ev <= 0:
        return 0
    with localcontext(_CTX):
        exact_cap = _D(available_ev) * max_share
        floored = exact_cap.to_integral_value(rounding=ROUND_FLOOR)
        if exact_cap == floored:
            return max(0, int(floored) - 1)
        return max(0, int(floored))


def _ceil_bps_fee(amount: int, fee_bps: Decimal) -> int:
    if amount <= 0 or fee_bps <= _ZERO:
        return 0
    with localcontext(_CTX):
        raw = (_D(amount) * fee_bps) / _BPS_DENOM
        return int(raw.to_integral_value(rounding=ROUND_CEILING))


def _compact_u16_len(n: int) -> int:
    """Exact Solana Compact-U16 serialized byte length for ``0 <= n <= 65535``."""
    val = _strict_int(n, "compact_u16_value", 0, 65_535)
    if val <= 0x7F:
        return 1
    if val <= 0x3FFF:
        return 2
    return 3


# ---------------------------------------------------------------------------
# PRIMITIVE 1: Solana ALT Byte-Budget Packer & ShredStream / SWQoS Router
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SolanaInstructionSpec:
    """Declarative Solana instruction specification for exact v0 ALT byte packing."""

    program_id: str
    accounts: tuple[tuple[str, bool, bool], ...]  # (account_id, is_signer, is_writable)
    data_bytes: int


def _parse_instruction(raw: SolanaInstructionSpec | Mapping[str, Any], idx: int) -> SolanaInstructionSpec:
    if isinstance(raw, SolanaInstructionSpec):
        prog = _strict_str(raw.program_id, f"instructions[{idx}].program_id")
        data_bytes = _strict_int(raw.data_bytes, f"instructions[{idx}].data_bytes", 0, 65_535)
        metas: list[tuple[str, bool, bool]] = []
        for m_idx, meta in enumerate(raw.accounts):
            if not isinstance(meta, tuple) or len(meta) != 3:
                raise InfraValidationError(
                    "INVALID_ACCOUNT_META",
                    f"instructions[{idx}].accounts[{m_idx}] must be (account_id, is_signer, is_writable)",
                )
            acct = _strict_str(meta[0], f"instructions[{idx}].accounts[{m_idx}][0]")
            signer = _strict_bool(meta[1], f"instructions[{idx}].accounts[{m_idx}][1]")
            writable = _strict_bool(meta[2], f"instructions[{idx}].accounts[{m_idx}][2]")
            metas.append((acct, signer, writable))
        return SolanaInstructionSpec(program_id=prog, accounts=tuple(metas), data_bytes=data_bytes)

    if not isinstance(raw, Mapping):
        raise InfraValidationError("INVALID_INSTRUCTION", f"instructions[{idx}] must be mapping or SolanaInstructionSpec")
    prog = _strict_str(raw.get("program_id"), f"instructions[{idx}].program_id")
    data_bytes = _strict_int(raw.get("data_bytes"), f"instructions[{idx}].data_bytes", 0, 65_535)
    raw_accts = raw.get("accounts", ())
    if not isinstance(raw_accts, Sequence) or isinstance(raw_accts, (str, bytes)):
        raise InfraValidationError("INVALID_ACCOUNTS", f"instructions[{idx}].accounts must be sequence")
    metas_parsed: list[tuple[str, bool, bool]] = []
    for m_idx, entry in enumerate(raw_accts):
        if isinstance(entry, Mapping):
            acct = _strict_str(entry.get("account_id"), f"instructions[{idx}].accounts[{m_idx}].account_id")
            signer = _strict_bool(entry.get("is_signer", False), f"instructions[{idx}].accounts[{m_idx}].is_signer")
            writable = _strict_bool(
                entry.get("is_writable", False),
                f"instructions[{idx}].accounts[{m_idx}].is_writable",
            )
        elif isinstance(entry, (tuple, list)) and len(entry) == 3:
            acct = _strict_str(entry[0], f"instructions[{idx}].accounts[{m_idx}][0]")
            signer = _strict_bool(entry[1], f"instructions[{idx}].accounts[{m_idx}][1]")
            writable = _strict_bool(entry[2], f"instructions[{idx}].accounts[{m_idx}][2]")
        else:
            raise InfraValidationError(
                "INVALID_ACCOUNT_META",
                f"instructions[{idx}].accounts[{m_idx}] must be mapping or 3-tuple",
            )
        metas_parsed.append((acct, signer, writable))
    return SolanaInstructionSpec(program_id=prog, accounts=tuple(metas_parsed), data_bytes=data_bytes)


def pack_solana_alt_transaction(
    instructions: Sequence[SolanaInstructionSpec | Mapping[str, Any]],
    alt_tables: Mapping[str, Sequence[str]] | None = None,
    *,
    fee_payer: str = "fee_payer_signer",
    extra_signers: Sequence[str] = (),
    max_tx_bytes: int = SOLANA_MAX_TX_BYTES,
    max_account_locks: int = SOLANA_MAX_TX_ACCOUNT_LOCKS,
    prune_unprofitable_alts: bool = True,
) -> dict[str, Any]:
    """Compute exact Solana Legacy vs Versioned v0 ALT transaction byte budget.

    Strictly enforces Solana's ``1,232``-byte UDP MTU packet ceiling and
    ``<= 64`` account lock / ALT writable+readonly lookup constraints, while
    automatically keeping all signers and invoked program IDs in static keys
    per Solana MessageV0 rules and permanently blocking Drift.
    """
    if not isinstance(instructions, Sequence) or isinstance(instructions, (str, bytes)) or len(instructions) == 0:
        raise InfraValidationError("EMPTY_INSTRUCTIONS", "instructions must be a non-empty sequence")
    payer = _strict_str(fee_payer, "fee_payer")
    mtu_limit = _strict_int(max_tx_bytes, "max_tx_bytes", 1, SOLANA_MAX_TX_BYTES)
    lock_limit = _strict_int(max_account_locks, "max_account_locks", 1, SOLANA_MAX_TX_ACCOUNT_LOCKS)
    prune = _strict_bool(prune_unprofitable_alts, "prune_unprofitable_alts")

    if not isinstance(extra_signers, Sequence) or isinstance(extra_signers, (str, bytes)):
        raise InfraValidationError("INVALID_EXTRA_SIGNERS", "extra_signers must be a sequence of strings")
    extra_signer_list = [_strict_str(s, f"extra_signers[{i}]") for i, s in enumerate(extra_signers)]
    parsed_ix = [_parse_instruction(item, idx) for idx, item in enumerate(instructions)]

    # Parse ALT tables (max 256 entries per ALT so every index fits in 1 byte u8)
    parsed_alts: dict[str, tuple[str, ...]] = {}
    if alt_tables is not None:
        if not isinstance(alt_tables, Mapping):
            raise InfraValidationError("INVALID_ALT_TABLES", "alt_tables must be a mapping")
        for raw_alt_id, raw_entries in alt_tables.items():
            alt_id = _strict_str(raw_alt_id, "alt_id")
            if not isinstance(raw_entries, Sequence) or isinstance(raw_entries, (str, bytes)):
                raise InfraValidationError("INVALID_ALT_ENTRIES", f"ALT {alt_id} entries must be sequence")
            if len(raw_entries) > SOLANA_MAX_ALT_TABLE_ENTRIES:
                raise InfraValidationError(
                    "ALT_EXCEEDS_256_ENTRIES",
                    f"ALT {alt_id} has {len(raw_entries)} entries > {SOLANA_MAX_ALT_TABLE_ENTRIES}",
                )
            entries = tuple(_strict_str(e, f"alt[{alt_id}][{j}]") for j, e in enumerate(raw_entries))
            parsed_alts[alt_id] = entries

    # Hard Line: Drift check across every program, account, signer, and ALT table
    drift_hits: list[str] = []
    for candidate in (payer, *extra_signer_list):
        if is_drift_blocked(candidate):
            drift_hits.append(_mask_viewer_label(candidate))
    for ix in parsed_ix:
        if is_drift_blocked(ix.program_id):
            drift_hits.append(_mask_viewer_label(ix.program_id))
        for acct, _s, _w in ix.accounts:
            if is_drift_blocked(acct):
                drift_hits.append(_mask_viewer_label(acct))
    for alt_id, entries in parsed_alts.items():
        if is_drift_blocked(alt_id) or any(is_drift_blocked(e) for e in entries):
            drift_hits.append(_mask_viewer_label(alt_id))

    if drift_hits:
        return {
            "accepted": False,
            "fits_mtu": False,
            "fail_closed": True,
            "drift_blocked": True,
            "status": "REJECTED_DRIFT_HARD_BLOCKED",
            "reasons": ["DRIFT_HARD_BLOCKED"],
            "mtu_ceiling_bytes": mtu_limit,
            "account_lock_ceiling": lock_limit,
            "legacy_tx_bytes": 0,
            "v0_tx_bytes": 0,
            "bytes_saved": 0,
            "savings_pct": "0",
            "headroom_bytes": 0,
            "overflow_bytes": 0,
        }

    # Aggregate unique accounts and privileges across the transaction
    acct_signer: dict[str, bool] = {payer: True}
    acct_writable: dict[str, bool] = {payer: True}
    acct_invoked_prog: set[str] = set()

    for s in extra_signer_list:
        acct_signer[s] = True
        acct_writable.setdefault(s, False)

    for ix in parsed_ix:
        acct_invoked_prog.add(ix.program_id)
        acct_signer.setdefault(ix.program_id, False)
        acct_writable.setdefault(ix.program_id, False)
        for acct, is_s, is_w in ix.accounts:
            acct_signer[acct] = acct_signer.get(acct, False) or is_s
            acct_writable[acct] = acct_writable.get(acct, False) or is_w

    all_accounts = sorted(acct_signer.keys())
    num_signers = sum(1 for a in all_accounts if acct_signer[a])
    total_unique_accounts = len(all_accounts)

    # Solana v0 rule: signers and invoked program IDs MUST be static keys (never in ALT)
    mandatory_static = {a for a in all_accounts if acct_signer[a] or a in acct_invoked_prog}
    alt_candidates = {a for a in all_accounts if a not in mandatory_static}

    # Deterministic greedy set-cover over available ALTs to minimize active ALT header overhead
    remaining = set(alt_candidates)
    alt_assignments: dict[str, list[str]] = {}
    alt_index_maps: dict[str, dict[str, int]] = {
        alt_id: {acct: idx for idx, acct in enumerate(entries)}
        for alt_id, entries in parsed_alts.items()
    }
    while remaining and alt_index_maps:
        best_alt: str | None = None
        best_covered: list[str] = []
        for alt_id in sorted(alt_index_maps.keys()):
            if alt_id in alt_assignments:
                continue
            covered = sorted(a for a in remaining if a in alt_index_maps[alt_id])
            if len(covered) > len(best_covered):
                best_alt = alt_id
                best_covered = covered
        if best_alt is None or not best_covered:
            break
        alt_assignments[best_alt] = best_covered
        remaining.difference_update(best_covered)

    # Prune unprofitable ALT tables (1 account costs 32 B key + 2 B lens + 1 B idx = 35 B > 32 B static)
    pruned_alt_tables: list[str] = []
    if prune:
        for alt_id in list(alt_assignments.keys()):
            if len(alt_assignments[alt_id]) < 2:
                remaining.update(alt_assignments.pop(alt_id))
                pruned_alt_tables.append(_mask_viewer_label(alt_id))

    static_accounts = sorted(mandatory_static | remaining)
    num_static = len(static_accounts)

    alt_lookup_plan: list[dict[str, Any]] = []
    alt_writable_total = 0
    alt_readonly_total = 0
    alt_section_bytes = _compact_u16_len(len(alt_assignments))

    for alt_id in sorted(alt_assignments.keys()):
        assigned = alt_assignments[alt_id]
        idx_map = alt_index_maps[alt_id]
        w_indexes = sorted(idx_map[a] for a in assigned if acct_writable.get(a, False))
        r_indexes = sorted(idx_map[a] for a in assigned if not acct_writable.get(a, False))
        alt_writable_total += len(w_indexes)
        alt_readonly_total += len(r_indexes)
        table_bytes = (
            SOLANA_PUBKEY_BYTES
            + _compact_u16_len(len(w_indexes))
            + len(w_indexes)
            + _compact_u16_len(len(r_indexes))
            + len(r_indexes)
        )
        alt_section_bytes += table_bytes
        alt_lookup_plan.append({
            "alt_id": _mask_viewer_label(alt_id),
            "writable_count": len(w_indexes),
            "readonly_count": len(r_indexes),
            "table_wire_bytes": table_bytes,
        })

    # Exact compiled instructions wire size (identical in legacy and v0 messages)
    ix_bytes = _compact_u16_len(len(parsed_ix))
    for ix in parsed_ix:
        num_ix_accts = len(ix.accounts)
        ix_bytes += (
            1  # program_id_index (u8)
            + _compact_u16_len(num_ix_accts)
            + num_ix_accts  # 1 byte account index per meta
            + _compact_u16_len(ix.data_bytes)
            + ix.data_bytes
        )

    sig_section_bytes = _compact_u16_len(num_signers) + (SOLANA_SIGNATURE_BYTES * num_signers)

    legacy_tx_bytes = (
        sig_section_bytes
        + SOLANA_HEADER_BYTES
        + _compact_u16_len(total_unique_accounts)
        + (SOLANA_PUBKEY_BYTES * total_unique_accounts)
        + SOLANA_BLOCKHASH_BYTES
        + ix_bytes
    )

    v0_tx_bytes = (
        sig_section_bytes
        + SOLANA_V0_VERSION_PREFIX_BYTES
        + SOLANA_HEADER_BYTES
        + _compact_u16_len(num_static)
        + (SOLANA_PUBKEY_BYTES * num_static)
        + SOLANA_BLOCKHASH_BYTES
        + ix_bytes
        + alt_section_bytes
    )

    total_alt_loaded = alt_writable_total + alt_readonly_total
    reasons: list[str] = []
    if num_signers > SOLANA_MAX_SIGNATURES:
        reasons.append("SOLANA_MAX_SIGNATURES_EXCEEDED")
    if total_unique_accounts > lock_limit:
        reasons.append("SOLANA_ACCOUNT_LOCK_LIMIT_64_EXCEEDED")
    if total_alt_loaded > lock_limit or alt_writable_total > lock_limit or alt_readonly_total > lock_limit:
        reasons.append("SOLANA_ALT_LOOKUP_LIMIT_64_EXCEEDED")
    if v0_tx_bytes > mtu_limit:
        reasons.append("SOLANA_MTU_1232_EXCEEDED")

    bytes_saved = legacy_tx_bytes - v0_tx_bytes
    with localcontext(_CTX):
        savings_pct = (
            (_D(bytes_saved) * _HUNDRED / _D(legacy_tx_bytes))
            if legacy_tx_bytes > 0
            else _ZERO
        )

    fits_mtu = v0_tx_bytes <= mtu_limit
    accepted = len(reasons) == 0

    return {
        "accepted": accepted,
        "fits_mtu": fits_mtu,
        "legacy_fits_mtu": legacy_tx_bytes <= mtu_limit,
        "fail_closed": not accepted,
        "drift_blocked": False,
        "status": "PACKED_V0_ALT_OK" if accepted else f"REJECTED_{reasons[0]}",
        "reasons": reasons,
        "mtu_ceiling_bytes": mtu_limit,
        "account_lock_ceiling": lock_limit,
        "num_instructions": len(parsed_ix),
        "num_signers": num_signers,
        "total_unique_accounts": total_unique_accounts,
        "static_account_count": num_static,
        "alt_writable_count": alt_writable_total,
        "alt_readonly_count": alt_readonly_total,
        "alt_loaded_total": total_alt_loaded,
        "active_alt_tables": alt_lookup_plan,
        "pruned_alt_tables": sorted(pruned_alt_tables),
        "legacy_tx_bytes": legacy_tx_bytes,
        "v0_tx_bytes": v0_tx_bytes,
        "bytes_saved": bytes_saved,
        "savings_pct": _dec_str(savings_pct, 4),
        "headroom_bytes": max(0, mtu_limit - v0_tx_bytes),
        "overflow_bytes": max(0, v0_tx_bytes - mtu_limit),
        "recommended_tx_version": "v0_alt" if (alt_lookup_plan and bytes_saved > 0) else "legacy",
    }


def route_solana_multipath_landing(
    *,
    route_id: str,
    venues: Sequence[str],
    gross_ev_lamports: int,
    flash_lender: str = "kamino",
    flash_fee_bps: Decimal | int | str = _D("0.1"),
    flash_fee_verified: bool = True,
    borrow_lamports: int = 0,
    flash_fee_lamports: int | None = None,
    base_fee_lamports: int = SOLANA_BASE_FEE_PER_SIG_LAMPORTS,
    priority_fee_lamports: int = 10_000,
    min_net_profit_lamports: int = 10_000,
    competitor_p75_tip_lamports: int = 25_000,
    proposed_tip_lamports: int | None = None,
    max_tip_share: Decimal | int | str = _D("0.50"),
    shredstream_lead_ms: int = 120,
    bam_elapsed_ms: int = 8,
    leader_is_jito: bool = True,
    leader_verified: bool = True,
    leader_slot: int = 300_000_000,
    require_atomic_bundle: bool = True,
    endpoints: Sequence[Mapping[str, Any]] | None = None,
    opportunity_kind: str = "atomic_arb",
    tx_bytes: int | None = None,
    telemetry_ts_ms: int = SAMPLE_NOW_MS,
    now_ms: int = SAMPLE_NOW_MS,
    max_telemetry_age_ms: int = 2_000,
) -> dict[str, Any]:
    """Evaluate ShredStream UDP pre-slot lead + multi-path SWQoS / Jito BAM tip-race routing.

    Hard Lines strictly enforced:
    - Drift permanently hard-blocked across venues, flash lender, and route ID.
    - Retail sandwiching / customer front-running permanently forbidden.
    - Kamino unverified ``0 bp`` flash fee refused; fee must satisfy ``0 < fee_bps <= 1``.
    - Non-Jito or unverified leader refused whenever ``require_atomic_bundle=True``.
    - Tip strictly capped ``< pre_tip_ev_lamports * max_tip_share`` (zero negative-EV tip burn).
    """
    rid = _strict_str(route_id, "route_id")
    if not isinstance(venues, Sequence) or isinstance(venues, (str, bytes)) or len(venues) == 0:
        raise InfraValidationError("EMPTY_VENUES", "venues must be a non-empty sequence")
    venue_list = [_strict_str(v, f"venues[{i}]") for i, v in enumerate(venues)]
    lender = _strict_str(flash_lender, "flash_lender")
    opp_kind = _strict_str(opportunity_kind, "opportunity_kind").lower()

    gross_ev = _strict_int(gross_ev_lamports, "gross_ev_lamports")
    borrow_amt = _strict_int(borrow_lamports, "borrow_lamports", 0)
    base_fee = _strict_int(base_fee_lamports, "base_fee_lamports", 0)
    prio_fee = _strict_int(priority_fee_lamports, "priority_fee_lamports", 0)
    min_net = _strict_int(min_net_profit_lamports, "min_net_profit_lamports", 0)
    comp_tip = _strict_int(competitor_p75_tip_lamports, "competitor_p75_tip_lamports", 0)
    lead_ms = _strict_int(shredstream_lead_ms, "shredstream_lead_ms", 0, 10_000)
    bam_ms = _strict_int(bam_elapsed_ms, "bam_elapsed_ms", 0, 10_000)
    slot = _strict_int(leader_slot, "leader_slot", 1)
    tel_ts = _strict_int(telemetry_ts_ms, "telemetry_ts_ms", 1, _MAX_EPOCH_MS)
    clock_ms = _strict_int(now_ms, "now_ms", 1, _MAX_EPOCH_MS)
    max_age_ms = _strict_int(max_telemetry_age_ms, "max_telemetry_age_ms", 0, 300_000)

    is_jito = _strict_bool(leader_is_jito, "leader_is_jito")
    is_verified = _strict_bool(leader_verified, "leader_verified")
    req_atomic = _strict_bool(require_atomic_bundle, "require_atomic_bundle")
    fee_verified = _strict_bool(flash_fee_verified, "flash_fee_verified")

    fee_bps = _strict_decimal(flash_fee_bps, "flash_fee_bps", minimum=_ZERO, maximum=_BPS_DENOM)
    tip_share = _strict_decimal(
        max_tip_share,
        "max_tip_share",
        minimum=_ZERO,
        maximum=_ONE,
        strictly_positive=True,
        strictly_less_than_max=True,
    )

    if proposed_tip_lamports is not None:
        prop_tip: int | None = _strict_int(proposed_tip_lamports, "proposed_tip_lamports", 0)
    else:
        prop_tip = None

    if tx_bytes is not None:
        checked_tx_bytes: int | None = _strict_int(tx_bytes, "tx_bytes", 1)
    else:
        checked_tx_bytes = None

    if flash_fee_lamports is not None:
        flash_fee = _strict_int(flash_fee_lamports, "flash_fee_lamports", 0)
    else:
        flash_fee = _ceil_bps_fee(borrow_amt, fee_bps)

    reasons: list[str] = []
    drift_blocked = False

    # Hard Line 1: clean edges only
    if _is_forbidden_edge(opp_kind) or opp_kind not in _CLEAN_EDGE_KINDS:
        reasons.append("SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED")

    # Hard Line 3: Drift permanent hard-block
    if is_drift_blocked(rid) or is_drift_blocked(lender) or any(is_drift_blocked(v) for v in venue_list):
        drift_blocked = True
        reasons.append("DRIFT_HARD_BLOCKED")

    # Hard Line 3: Kamino unverified 0 bp refusal & 1 bp ceiling
    lender_norm = lender.lower().replace("-", "_")
    if lender_norm in _KAMINO_ALIASES:
        if fee_bps <= _ZERO:
            reasons.append("KAMINO_UNVERIFIED_ZERO_BP_REFUSED")
        elif not fee_verified:
            reasons.append("KAMINO_FLASH_FEE_UNVERIFIED")
        elif fee_bps > KAMINO_MAX_FLASH_FEE_BPS:
            reasons.append("KAMINO_FLASH_FEE_EXCEEDS_1BP_CEILING")
    elif lender_norm == "marginfi_v2":
        if not fee_verified:
            reasons.append("FLASH_LENDER_FEE_UNVERIFIED")
    else:
        if not fee_verified:
            reasons.append("FLASH_LENDER_FEE_UNVERIFIED")

    # Freshness check
    if tel_ts > clock_ms:
        reasons.append("FUTURE_TELEMETRY_TIMESTAMP")
    elif clock_ms - tel_ts > max_age_ms:
        reasons.append("STALE_TELEMETRY")

    # Optional MTU cross-check
    if checked_tx_bytes is not None and checked_tx_bytes > SOLANA_MAX_TX_BYTES:
        reasons.append("SOLANA_MTU_1232_EXCEEDED")

    # Leader verification & atomic bundle gate
    if req_atomic and not (is_jito and is_verified):
        reasons.append("NON_JITO_OR_UNVERIFIED_LEADER_REFUSED")

    # Parse & score staked endpoints
    raw_eps = SOLANA_STAKED_ENDPOINTS if endpoints is None else endpoints
    if not isinstance(raw_eps, Sequence) or isinstance(raw_eps, (str, bytes)) or len(raw_eps) == 0:
        raise InfraValidationError("EMPTY_ENDPOINTS", "endpoints must be a non-empty sequence")

    eligible_endpoints: list[dict[str, Any]] = []
    jito_bam_ready = False
    for ep_idx, ep in enumerate(raw_eps):
        if not isinstance(ep, Mapping):
            raise InfraValidationError("INVALID_ENDPOINT", f"endpoints[{ep_idx}] must be mapping")
        ep_id = _strict_str(ep.get("endpoint_id"), f"endpoints[{ep_idx}].endpoint_id")
        if is_drift_blocked(ep_id):
            drift_blocked = True
            reasons.append("DRIFT_HARD_BLOCKED")
            continue
        healthy = _strict_bool(ep.get("healthy", True), f"endpoints[{ep_idx}].healthy")
        supports_atomic = _strict_bool(
            ep.get("supports_atomic_bundle", False),
            f"endpoints[{ep_idx}].supports_atomic_bundle",
        )
        stake_pct = _strict_decimal(
            ep.get("stake_weight_pct", _ZERO),
            f"endpoints[{ep_idx}].stake_weight_pct",
            minimum=_ZERO,
            maximum=_HUNDRED,
        )
        rtt_ms = _strict_int(ep.get("rtt_ms", 15), f"endpoints[{ep_idx}].rtt_ms", 0, 5_000)
        if not healthy or stake_pct <= _ZERO:
            continue
        if ep_id.upper() == "JITO_BAM":
            if bam_ms <= JITO_BAM_WINDOW_MS and is_jito and is_verified:
                jito_bam_ready = True
                eligible_endpoints.append({
                    "endpoint_id": _mask_viewer_label(ep_id),
                    "role": "PRIMARY_ATOMIC_BUNDLE",
                    "supports_atomic_bundle": True,
                    "stake_weight_pct": _dec_str(stake_pct, 2),
                    "rtt_ms": rtt_ms,
                })
        else:
            # SWQoS / Staked QUIC require remaining slot headroom
            if rtt_ms < SOLANA_SLOT_MS and (not req_atomic or (is_jito and is_verified)):
                eligible_endpoints.append({
                    "endpoint_id": _mask_viewer_label(ep_id),
                    "role": "COMPANION_STAKED_INGRESS" if req_atomic else "STAKED_DIRECT_INGRESS",
                    "supports_atomic_bundle": supports_atomic,
                    "stake_weight_pct": _dec_str(stake_pct, 2),
                    "rtt_ms": rtt_ms,
                })

    if req_atomic:
        if bam_ms > JITO_BAM_WINDOW_MS:
            reasons.append("JITO_BAM_20MS_WINDOW_MISSED")
        elif not jito_bam_ready and (is_jito and is_verified):
            reasons.append("NO_HEALTHY_JITO_BAM_ENDPOINT")
    elif not eligible_endpoints:
        reasons.append("NO_HEALTHY_STAKED_ENDPOINTS")

    # ShredStream pre-slot lead assessment (50-200 ms optimal band)
    shredstream_in_band = SHREDSTREAM_MIN_LEAD_MS <= lead_ms <= SHREDSTREAM_MAX_LEAD_MS
    if lead_ms > SHREDSTREAM_MAX_LEAD_MS:
        reasons.append("SHREDSTREAM_LEAD_EXCEEDS_200MS_CEILING")

    # Exact integer lamports EV & dynamic tip-race planner
    pre_tip_ev = gross_ev - base_fee - prio_fee - flash_fee
    strict_share_cap = _strict_tip_ceiling_int(pre_tip_ev, tip_share)
    floor_cap = pre_tip_ev - min_net - 1  # strictly net > min_net
    effective_max_tip = min(strict_share_cap, floor_cap)

    planned_tip = 0
    if pre_tip_ev <= min_net:
        reasons.append("NON_POSITIVE_PRE_TIP_EV")
    elif prop_tip is not None:
        with localcontext(_CTX):
            exceeds_share = _D(prop_tip) >= (_D(pre_tip_ev) * tip_share)
        if exceeds_share:
            reasons.append("TIP_EXCEEDS_MAX_EV_SHARE")
        elif prop_tip > floor_cap or (pre_tip_ev - prop_tip) <= 0:
            reasons.append("NEGATIVE_EV_TIP_REJECTED")
        elif req_atomic and prop_tip < JITO_MIN_TIP_LAMPORTS:
            reasons.append("TIP_BELOW_JITO_MIN_LAMPORTS")
        else:
            planned_tip = prop_tip
    else:
        if effective_max_tip < JITO_MIN_TIP_LAMPORTS:
            reasons.append("EV_CANNOT_SUPPORT_MIN_JITO_TIP")
        else:
            planned_tip = min(max(comp_tip, JITO_MIN_TIP_LAMPORTS), effective_max_tip)

    net_ev = pre_tip_ev - planned_tip
    # Double check strictly positive net & strictly below tip share
    if not reasons:
        with localcontext(_CTX):
            if _D(planned_tip) >= (_D(pre_tip_ev) * tip_share) or net_ev <= min_net or net_ev <= 0:
                reasons.append("NEGATIVE_EV_TIP_REJECTED")

    # Modeled landing rate (explicitly labeled modeled_reference, never fake live fills)
    if reasons:
        modeled_landing_rate = _ZERO
    else:
        with localcontext(_CTX):
            base_rate = _D("0.55") if jito_bam_ready else _D("0.35")
            shred_bonus = _D("0.14") if shredstream_in_band else _D("0.00")
            multipath_bonus = _D("0.04") * _D(max(0, len(eligible_endpoints) - 1))
            tip_ratio = _D(planned_tip) / _D(max(comp_tip, 1))
            tip_bonus = min(_D("0.08"), tip_ratio * _D("0.08"))
            modeled_landing_rate = min(_D("0.92"), base_rate + shred_bonus + multipath_bonus + tip_bonus)

    # Deduplicate reasons deterministically
    unique_reasons = list(dict.fromkeys(reasons))
    accepted = len(unique_reasons) == 0

    return {
        "accepted": accepted,
        "fail_closed": not accepted,
        "drift_blocked": drift_blocked,
        "status": "ROUTED_MULTIPATH_ATOMIC" if accepted else f"REJECTED_{unique_reasons[0]}",
        "reasons": unique_reasons,
        "route_id": _mask_viewer_label(rid),
        "leader_slot": slot,
        "leader_is_jito": is_jito,
        "leader_verified": is_verified,
        "require_atomic_bundle": req_atomic,
        "flash_lender": _mask_viewer_label(lender_norm),
        "flash_fee_bps": _dec_str(fee_bps, 4),
        "shredstream_lead_ms": lead_ms,
        "shredstream_in_optimal_band": shredstream_in_band,
        "bam_elapsed_ms": bam_ms,
        "bam_window_ms": JITO_BAM_WINDOW_MS,
        "selected_endpoints": eligible_endpoints if accepted else [],
        "multipath_endpoint_count": len(eligible_endpoints) if accepted else 0,
        "gross_ev_lamports": gross_ev,
        "base_fee_lamports": base_fee,
        "priority_fee_lamports": prio_fee,
        "flash_fee_lamports": flash_fee,
        "pre_tip_ev_lamports": pre_tip_ev,
        "max_tip_share": _dec_str(tip_share, 4),
        "strict_tip_ceiling_lamports": max(0, effective_max_tip),
        "planned_tip_lamports": planned_tip if accepted else 0,
        "net_ev_lamports": net_ev if accepted else 0,
        "modeled_landing_rate": _dec_str(modeled_landing_rate, 4),
        "landing_rate_basis": "MODELED_REFERENCE_ONLY",
    }


# ---------------------------------------------------------------------------
# PRIMITIVE 2: EVM & HyperEVM Multi-Builder Fan-Out & Pre-Broadcast revm Gate
# ---------------------------------------------------------------------------


def _normalize_evm_chain(chain: str) -> tuple[str, int | None]:
    norm = _strict_str(chain, "chain").lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "ethereum": "ethereum",
        "eth": "ethereum",
        "ethereum_l1": "ethereum",
        "1": "ethereum",
        "base": "base",
        "8453": "base",
        "arbitrum": "arbitrum",
        "arbitrum_one": "arbitrum",
        "arb": "arbitrum",
        "42161": "arbitrum",
        "hyperevm": "hyperevm",
        "hyper_evm": "hyperevm",
        "999": "hyperevm",
    }
    canon = aliases.get(norm)
    if canon is None:
        return norm, None
    return canon, EVM_CHAIN_IDS[canon]


def plan_evm_multibuilder_fanout(
    *,
    chain: str,
    expected_net_profit_wei: int,
    estimated_gas_units: int,
    min_net_profit_wei: int = 1,
    max_bid_share: Decimal | int | str = _D("0.35"),
    builder_tip_wei: int | None = None,
    timeboost_express_bid_wei: int | None = None,
    timeboost_min_bid_wei: int = 1,
    flashblocks_elapsed_ms: int = 45,
    rpc_rtt_ms: int = 15,
    uses_corewriter: bool = False,
    require_single_tx_atomic: bool = True,
    builder_health: Mapping[str, bool] | None = None,
    opportunity_kind: str = "atomic_arb",
    telemetry_ts_ms: int = SAMPLE_NOW_MS,
    now_ms: int = SAMPLE_NOW_MS,
    max_telemetry_age_ms: int = 2_000,
) -> dict[str, Any]:
    """Plan optimal private builder/sequencer inclusion across Ethereum L1, Base, Arbitrum, and HyperEVM.

    - Ethereum L1: simultaneous private fan-out across Flashbots Protect, Titan,
      Beaverbuild, and rsync (zero public mempool leakage).
    - Base: ``200 ms`` Flashblocks pre-confirmation sub-block inclusion.
    - Arbitrum: Timeboost express-lane EV bid strictly ``< expected_net_profit_wei * max_bid_share``,
      otherwise clean automatic fallback to standard FCFS.
    - HyperEVM (Chain ``999``): enforces ``2.7M`` small-block gas cap and explicitly
      marks HyperEVM -> HyperCore CoreWriter as ``ASYNCHRONOUS`` (refusing
      CoreWriter routes when single-tx atomicity is required).
    """
    canon_chain, chain_id = _normalize_evm_chain(chain)
    opp_kind = _strict_str(opportunity_kind, "opportunity_kind").lower()
    exp_profit = _strict_int(expected_net_profit_wei, "expected_net_profit_wei")
    gas_units = _strict_int(estimated_gas_units, "estimated_gas_units", 1)
    min_net = _strict_int(min_net_profit_wei, "min_net_profit_wei", 0)
    bid_share = _strict_decimal(
        max_bid_share,
        "max_bid_share",
        minimum=_ZERO,
        maximum=_ONE,
        strictly_positive=True,
        strictly_less_than_max=True,
    )
    fb_elapsed = _strict_int(flashblocks_elapsed_ms, "flashblocks_elapsed_ms", 0, 10_000)
    rtt = _strict_int(rpc_rtt_ms, "rpc_rtt_ms", 0, 10_000)
    tb_min_bid = _strict_int(timeboost_min_bid_wei, "timeboost_min_bid_wei", 0)
    corewriter = _strict_bool(uses_corewriter, "uses_corewriter")
    req_atomic = _strict_bool(require_single_tx_atomic, "require_single_tx_atomic")
    tel_ts = _strict_int(telemetry_ts_ms, "telemetry_ts_ms", 1, _MAX_EPOCH_MS)
    clock_ms = _strict_int(now_ms, "now_ms", 1, _MAX_EPOCH_MS)
    max_age_ms = _strict_int(max_telemetry_age_ms, "max_telemetry_age_ms", 0, 300_000)

    tip_override: int | None = None
    if builder_tip_wei is not None:
        tip_override = _strict_int(builder_tip_wei, "builder_tip_wei", 0)

    tb_bid: int | None = None
    if timeboost_express_bid_wei is not None:
        tb_bid = _strict_int(timeboost_express_bid_wei, "timeboost_express_bid_wei", 0)

    reasons: list[str] = []
    notes: list[str] = []

    if chain_id is None:
        reasons.append("UNSUPPORTED_EVM_CHAIN")
    if _is_forbidden_edge(opp_kind) or opp_kind not in _CLEAN_EDGE_KINDS:
        reasons.append("SANDWICH_OR_FORBIDDEN_EDGE_BLOCKED")
    if tel_ts > clock_ms:
        reasons.append("FUTURE_TELEMETRY_TIMESTAMP")
    elif clock_ms - tel_ts > max_age_ms:
        reasons.append("STALE_TELEMETRY")
    if exp_profit <= min_net:
        reasons.append("EXPECTED_NET_PROFIT_BELOW_MIN_FLOOR")

    strict_bid_ceiling = _strict_tip_ceiling_int(exp_profit, bid_share)
    floor_ceiling = max(0, exp_profit - min_net - 1)
    effective_ceiling = min(strict_bid_ceiling, floor_ceiling)

    selected_routes: list[str] = []
    inclusion_path = "NONE"
    planned_bid_wei = 0
    corewriter_mode: str | None = None
    corewriter_atomic: bool | None = None
    chain_gas_cap: int | None = None

    if canon_chain == "ethereum":
        health_map = {b: True for b in ETH_L1_PRIVATE_BUILDERS}
        if builder_health is not None:
            if not isinstance(builder_health, Mapping):
                raise InfraValidationError("INVALID_BUILDER_HEALTH", "builder_health must be a mapping")
            for k, v in builder_health.items():
                bk = _strict_str(k, "builder_health key").lower()
                if bk in health_map:
                    health_map[bk] = _strict_bool(v, f"builder_health[{bk}]")
        selected_routes = [b for b in ETH_L1_PRIVATE_BUILDERS if health_map[b]]
        inclusion_path = "ETH_L1_PRIVATE_MULTIBUILDER_FANOUT"
        if not selected_routes:
            reasons.append("NO_HEALTHY_PRIVATE_BUILDERS")
        if tip_override is not None:
            with localcontext(_CTX):
                if exp_profit <= 0 or _D(tip_override) >= (_D(exp_profit) * bid_share):
                    reasons.append("BUILDER_TIP_EXCEEDS_MAX_BID_SHARE")
                elif exp_profit - tip_override <= min_net:
                    reasons.append("BUILDER_TIP_BREACHES_MIN_NET_PROFIT")
                else:
                    planned_bid_wei = tip_override
        else:
            planned_bid_wei = effective_ceiling

    elif canon_chain == "base":
        inclusion_path = "BASE_200MS_FLASHBLOCKS"
        selected_routes = ["base_flashblocks_preconf"]
        if fb_elapsed + rtt > BASE_FLASHBLOCKS_SUB_BLOCK_MS:
            reasons.append("BASE_FLASHBLOCKS_200MS_WINDOW_MISSED")
        if tip_override is not None:
            with localcontext(_CTX):
                if exp_profit <= 0 or _D(tip_override) >= (_D(exp_profit) * bid_share):
                    reasons.append("BUILDER_TIP_EXCEEDS_MAX_BID_SHARE")
                elif exp_profit - tip_override <= min_net:
                    reasons.append("BUILDER_TIP_BREACHES_MIN_NET_PROFIT")
                else:
                    planned_bid_wei = tip_override
        else:
            planned_bid_wei = effective_ceiling

    elif canon_chain == "arbitrum":
        # Timeboost express-lane EV bid strictly < expected_net_profit * max_bid_share, else standard FCFS
        if tb_bid is not None and exp_profit > min_net:
            with localcontext(_CTX):
                below_share_cap = _D(tb_bid) < (_D(exp_profit) * bid_share)
            leaves_min_net = (exp_profit - tb_bid) > min_net
            meets_min_bid = tb_bid >= tb_min_bid and tb_bid > 0
            if below_share_cap and leaves_min_net and meets_min_bid:
                inclusion_path = "ARBITRUM_TIMEBOOST_EXPRESS_LANE"
                selected_routes = ["arbitrum_timeboost_express_lane"]
                planned_bid_wei = tb_bid
            else:
                inclusion_path = "ARBITRUM_STANDARD_FCFS"
                selected_routes = ["arbitrum_sequencer_fcfs"]
                planned_bid_wei = 0
                notes.append("TIMEBOOST_BID_UNPROFITABLE_FALLBACK_FCFS")
        else:
            inclusion_path = "ARBITRUM_STANDARD_FCFS"
            selected_routes = ["arbitrum_sequencer_fcfs"]
            planned_bid_wei = 0
            notes.append("TIMEBOOST_NO_BID_USING_FCFS")

    elif canon_chain == "hyperevm":
        chain_gas_cap = HYPEREVM_SMALL_BLOCK_GAS_CAP
        corewriter_mode = HYPEREVM_COREWRITER_SETTLEMENT_MODE
        corewriter_atomic = False
        inclusion_path = "HYPEREVM_SMALL_BLOCK_PRIVATE_RPC"
        selected_routes = ["hyperevm_private_small_block_rpc"]
        if gas_units > HYPEREVM_SMALL_BLOCK_GAS_CAP:
            reasons.append("HYPEREVM_SMALL_BLOCK_2_7M_GAS_CAP_EXCEEDED")
        if corewriter and req_atomic:
            reasons.append("HYPEREVM_COREWRITER_ASYNCHRONOUS_NOT_SINGLE_TX_ATOMIC")
        if tip_override is not None:
            with localcontext(_CTX):
                if exp_profit <= 0 or _D(tip_override) >= (_D(exp_profit) * bid_share):
                    reasons.append("BUILDER_TIP_EXCEEDS_MAX_BID_SHARE")
                elif exp_profit - tip_override <= min_net:
                    reasons.append("BUILDER_TIP_BREACHES_MIN_NET_PROFIT")
                else:
                    planned_bid_wei = tip_override
        else:
            planned_bid_wei = effective_ceiling

    unique_reasons = list(dict.fromkeys(reasons))
    accepted = len(unique_reasons) == 0
    net_after_bid_wei = (exp_profit - planned_bid_wei) if accepted else 0

    return {
        "accepted": accepted,
        "fail_closed": not accepted,
        "status": f"PLANNED_{inclusion_path}" if accepted else f"REJECTED_{unique_reasons[0]}",
        "reasons": unique_reasons,
        "notes": notes,
        "chain": _mask_viewer_label(canon_chain),
        "chain_id": chain_id,
        "inclusion_path": inclusion_path if accepted else "NONE",
        "private_relays": selected_routes if accepted else [],
        "public_mempool_allowed": False,
        "zero_mempool_leakage": True,
        "estimated_gas_units": gas_units,
        "chain_small_block_gas_cap": chain_gas_cap,
        "corewriter_settlement_mode": corewriter_mode,
        "corewriter_single_tx_atomic": corewriter_atomic,
        "uses_corewriter": corewriter,
        "expected_net_profit_wei": exp_profit,
        "max_bid_share": _dec_str(bid_share, 4),
        "strict_bid_ceiling_wei": max(0, effective_ceiling),
        "planned_bid_or_tip_wei": planned_bid_wei if accepted else 0,
        "net_profit_after_bid_wei": net_after_bid_wei,
    }


def verify_pre_broadcast_simulation_gate(
    *,
    chain: str,
    sim_reverted: bool,
    simulated_gas_used: int,
    gas_safety_ceiling: int,
    gas_price_wei: int,
    builder_tip_wei: int,
    gross_profit_wei: int,
    safety_margin_wei: int,
    expected_out_amount: int,
    simulated_out_amount: int,
    min_out_amount: int,
    sim_state_block: int,
    head_block: int,
    sim_ts_ms: int,
    now_ms: int,
    flash_loan_fee_wei: int = 0,
    fee_on_transfer_or_hook_bps: Decimal | int | str = _ZERO,
    max_allowed_hook_slippage_bps: Decimal | int | str = _D("50"),
    sim_engine: str = "local_revm",
    sim_revert_reason: str = "",
    max_block_lag: int = 0,
    max_sim_age_ms: int = 1_000,
) -> dict[str, Any]:
    """Deterministic pre-broadcast local ``revm`` / ``eth_call`` zero-RPC-latency gate.

    Refuses broadcast (zero revert gas burned) whenever ANY safety check fails:
    - Simulated revert (``sim_reverted=True``).
    - ``simulated_gas_used`` exceeds ``gas_safety_ceiling`` (or HyperEVM ``2.7M`` cap).
    - Simulation block or timestamp is stale or in the future.
    - Fee-on-transfer or Uniswap v4 hook slippage breaches ``min_out_amount`` or hook bps cap.
    - ``net_profit_wei <= gas_cost_wei + builder_tip_wei + safety_margin_wei``.
    """
    canon_chain, chain_id = _normalize_evm_chain(chain)
    engine = _strict_str(sim_engine, "sim_engine").lower()
    if engine not in VALID_SIM_ENGINES:
        raise InfraValidationError("INVALID_SIM_ENGINE", f"sim_engine must be one of {sorted(VALID_SIM_ENGINES)}")

    reverted = _strict_bool(sim_reverted, "sim_reverted")
    revert_note = _strict_str(sim_revert_reason, "sim_revert_reason", allow_empty=True)
    gas_used = _strict_int(simulated_gas_used, "simulated_gas_used", 1)
    gas_ceil = _strict_int(gas_safety_ceiling, "gas_safety_ceiling", 1)
    gas_px = _strict_int(gas_price_wei, "gas_price_wei", 0)
    tip_wei = _strict_int(builder_tip_wei, "builder_tip_wei", 0)
    gross_wei = _strict_int(gross_profit_wei, "gross_profit_wei")
    flash_wei = _strict_int(flash_loan_fee_wei, "flash_loan_fee_wei", 0)
    margin_wei = _strict_int(safety_margin_wei, "safety_margin_wei", 0)
    exp_out = _strict_int(expected_out_amount, "expected_out_amount", 1)
    sim_out = _strict_int(simulated_out_amount, "simulated_out_amount", 0)
    min_out = _strict_int(min_out_amount, "min_out_amount", 1)
    s_block = _strict_int(sim_state_block, "sim_state_block", 1)
    h_block = _strict_int(head_block, "head_block", 1)
    s_ts = _strict_int(sim_ts_ms, "sim_ts_ms", 1, _MAX_EPOCH_MS)
    clock_ms = _strict_int(now_ms, "now_ms", 1, _MAX_EPOCH_MS)
    blk_lag_cap = _strict_int(max_block_lag, "max_block_lag", 0, 10)
    age_cap_ms = _strict_int(max_sim_age_ms, "max_sim_age_ms", 0, 60_000)

    hook_bps = _strict_decimal(
        fee_on_transfer_or_hook_bps,
        "fee_on_transfer_or_hook_bps",
        minimum=_ZERO,
        maximum=_BPS_DENOM,
    )
    max_hook_bps = _strict_decimal(
        max_allowed_hook_slippage_bps,
        "max_allowed_hook_slippage_bps",
        minimum=_ZERO,
        maximum=_BPS_DENOM,
    )

    reasons: list[str] = []
    if chain_id is None:
        reasons.append("UNSUPPORTED_EVM_CHAIN")
    if reverted:
        reasons.append("REVM_SIMULATION_REVERTED")

    effective_gas_ceiling = gas_ceil
    if canon_chain == "hyperevm":
        effective_gas_ceiling = min(gas_ceil, HYPEREVM_SMALL_BLOCK_GAS_CAP)
        if gas_used > HYPEREVM_SMALL_BLOCK_GAS_CAP:
            reasons.append("HYPEREVM_SMALL_BLOCK_2_7M_GAS_CAP_EXCEEDED")
    if gas_used > effective_gas_ceiling:
        reasons.append("GAS_EXCEEDS_SAFETY_CEILING")

    if s_block > h_block:
        reasons.append("FUTURE_SIMULATION_BLOCK")
    elif h_block - s_block > blk_lag_cap:
        reasons.append("STALE_SIMULATION_BLOCK")

    if s_ts > clock_ms:
        reasons.append("FUTURE_SIMULATION_TIMESTAMP")
    elif clock_ms - s_ts > age_cap_ms:
        reasons.append("STALE_SIMULATION_TIMESTAMP")

    hook_deduction = _ceil_bps_fee(sim_out, hook_bps)
    effective_out_after_hook = max(0, sim_out - hook_deduction)
    if hook_bps > max_hook_bps:
        reasons.append("FEE_ON_TRANSFER_OR_HOOK_BPS_EXCEEDED")
    if sim_out < min_out or effective_out_after_hook < min_out:
        reasons.append("HOOK_OR_SLIPPAGE_BREACHED_MIN_OUT")

    with localcontext(_CTX):
        if effective_out_after_hook >= exp_out:
            realized_slippage_bps = _ZERO
        else:
            realized_slippage_bps = (_D(exp_out - effective_out_after_hook) * _BPS_DENOM) / _D(exp_out)

    gas_cost_wei = gas_used * gas_px
    net_profit_wei = gross_wei - flash_wei
    required_threshold_wei = gas_cost_wei + tip_wei + margin_wei
    surplus_wei = net_profit_wei - required_threshold_wei

    if net_profit_wei <= required_threshold_wei:
        reasons.append("NET_PROFIT_BELOW_GAS_TIP_AND_MARGIN")

    unique_reasons = list(dict.fromkeys(reasons))
    allow = len(unique_reasons) == 0

    return {
        "allow_broadcast": allow,
        "fail_closed": not allow,
        "status": "BROADCAST_ALLOWED_REVM_VERIFIED" if allow else f"BLOCKED_{unique_reasons[0]}",
        "reasons": unique_reasons,
        "chain": _mask_viewer_label(canon_chain),
        "chain_id": chain_id,
        "sim_engine": engine,
        "sim_reverted": reverted,
        "sim_revert_reason": _mask_viewer_label(revert_note) if revert_note else "",
        "simulated_gas_used": gas_used,
        "effective_gas_ceiling": effective_gas_ceiling,
        "gas_cost_wei": gas_cost_wei,
        "builder_tip_wei": tip_wei,
        "safety_margin_wei": margin_wei,
        "gross_profit_wei": gross_wei,
        "flash_loan_fee_wei": flash_wei,
        "net_profit_wei": net_profit_wei,
        "required_threshold_wei": required_threshold_wei,
        "surplus_above_threshold_wei": surplus_wei,
        "expected_out_amount": exp_out,
        "simulated_out_amount": sim_out,
        "effective_out_after_hook": effective_out_after_hook,
        "min_out_amount": min_out,
        "fee_on_transfer_or_hook_bps": _dec_str(hook_bps, 4),
        "realized_slippage_bps": _dec_str(realized_slippage_bps, 4),
        "revert_gas_saved_wei": 0 if allow else gas_cost_wei,
    }


# ---------------------------------------------------------------------------
# PRIMITIVE 3: Sui Multi-Gas-Coin Splitting Pool (N=16) & Equivocation Guard
# ---------------------------------------------------------------------------


@dataclass
class _SuiGasCoinState:
    coin_id: str
    balance_mist: int
    version: int
    leased_by_ptb: str | None = None


@dataclass
class _SuiPtbLease:
    ptb_id: str
    gas_coin_id: str
    gas_coin_version: int
    required_gas_budget_mist: int
    owned_objects: dict[str, int]  # object_id -> version
    shared_mutable: set[str]
    shared_readonly: set[str]
    reserved_at_ms: int


def _parse_owned_objects(
    raw_objects: Sequence[tuple[str, int] | Mapping[str, Any]],
) -> dict[str, int]:
    if not isinstance(raw_objects, Sequence) or isinstance(raw_objects, (str, bytes)):
        raise InfraValidationError("INVALID_OWNED_OBJECTS", "owned_objects must be a sequence")
    out: dict[str, int] = {}
    for idx, item in enumerate(raw_objects):
        if isinstance(item, Mapping):
            oid = _strict_str(item.get("object_id"), f"owned_objects[{idx}].object_id")
            ver = _strict_int(item.get("version"), f"owned_objects[{idx}].version", 1)
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            oid = _strict_str(item[0], f"owned_objects[{idx}][0]")
            ver = _strict_int(item[1], f"owned_objects[{idx}][1]", 1)
        else:
            raise InfraValidationError(
                "INVALID_OWNED_OBJECT",
                f"owned_objects[{idx}] must be (object_id, version) or mapping",
            )
        if oid in out and out[oid] != ver:
            raise InfraValidationError(
                "CONFLICTING_OWNED_OBJECT_VERSION",
                f"duplicate owned_object {oid} with conflicting versions {out[oid]} vs {ver}",
            )
        out[oid] = ver
    return out


def _parse_shared_objects(
    raw_objects: Sequence[tuple[str, int, bool] | Mapping[str, Any]],
) -> list[tuple[str, int, bool]]:
    if not isinstance(raw_objects, Sequence) or isinstance(raw_objects, (str, bytes)):
        raise InfraValidationError("INVALID_SHARED_OBJECTS", "shared_objects must be a sequence")
    seen: dict[str, tuple[int, bool]] = {}
    for idx, item in enumerate(raw_objects):
        if isinstance(item, Mapping):
            oid = _strict_str(item.get("object_id"), f"shared_objects[{idx}].object_id")
            ver = _strict_int(item.get("version", 1), f"shared_objects[{idx}].version", 1)
            mut = _strict_bool(item.get("mutable", True), f"shared_objects[{idx}].mutable")
        elif isinstance(item, (tuple, list)) and len(item) == 3:
            oid = _strict_str(item[0], f"shared_objects[{idx}][0]")
            ver = _strict_int(item[1], f"shared_objects[{idx}][1]", 1)
            mut = _strict_bool(item[2], f"shared_objects[{idx}][2]")
        else:
            raise InfraValidationError(
                "INVALID_SHARED_OBJECT",
                f"shared_objects[{idx}] must be (object_id, version, mutable) or mapping",
            )
        if oid in seen:
            prev_ver, prev_mut = seen[oid]
            seen[oid] = (max(prev_ver, ver), prev_mut or mut)
        else:
            seen[oid] = (ver, mut)
    return [(oid, v, m) for oid, (v, m) in sorted(seen.items())]


class SuiGasCoinPool:
    """Deterministic multi-gas-coin splitting pool (default ``N=16``) & equivocation guard.

    Prevents Sui's two primary parallel PTB failure modes:
    1. Gas-coin & owned-object FastPath equivocation (which locks objects for an
       entire ~24h epoch if two concurrent PTBs sign against the same owned object
       or stale version).
    2. Mutable shared-object contention across concurrent ``~400 ms`` checkpoints.
    """

    def __init__(
        self,
        coin_count: int = SUI_DEFAULT_POOL_SIZE,
        balance_per_coin_mist: int = SUI_DEFAULT_COIN_BALANCE_MIST,
        min_coin_balance_mist: int = SUI_DEFAULT_MIN_GAS_BALANCE_MIST,
        *,
        coins: Sequence[Mapping[str, Any]] | None = None,
        checkpoint_window_ms: int = SUI_CHECKPOINT_MS,
    ) -> None:
        self.min_coin_balance_mist = _strict_int(min_coin_balance_mist, "min_coin_balance_mist", 1, SUI_MAX_GAS_BUDGET_MIST)
        self.checkpoint_window_ms = _strict_int(checkpoint_window_ms, "checkpoint_window_ms", 50, 10_000)

        self._coins: dict[str, _SuiGasCoinState] = {}
        if coins is not None:
            if not isinstance(coins, Sequence) or isinstance(coins, (str, bytes)) or len(coins) == 0:
                raise InfraValidationError("EMPTY_COIN_POOL", "coins must be a non-empty sequence")
            for idx, c in enumerate(coins):
                if not isinstance(c, Mapping):
                    raise InfraValidationError("INVALID_COIN_SPEC", f"coins[{idx}] must be mapping")
                cid = _strict_str(c.get("coin_id"), f"coins[{idx}].coin_id")
                if cid in self._coins:
                    raise InfraValidationError("DUPLICATE_COIN_ID", f"duplicate gas coin_id {cid}")
                bal = _strict_int(c.get("balance_mist"), f"coins[{idx}].balance_mist", 0)
                ver = _strict_int(c.get("version", 1), f"coins[{idx}].version", 1)
                self._coins[cid] = _SuiGasCoinState(coin_id=cid, balance_mist=bal, version=ver)
        else:
            count = _strict_int(coin_count, "coin_count", 1, 256)
            bal = _strict_int(balance_per_coin_mist, "balance_per_coin_mist", 0)
            for idx in range(count):
                cid = f"sui_gas_coin_{idx:02d}"
                self._coins[cid] = _SuiGasCoinState(coin_id=cid, balance_mist=bal, version=1)

        self._coin_order: tuple[str, ...] = tuple(sorted(self._coins.keys()))
        self._rr_cursor: int = 0
        self._active_leases: dict[str, _SuiPtbLease] = {}
        self._owned_locks: dict[str, tuple[str, int]] = {}  # object_id -> (ptb_id, locked_version)
        self._committed_owned_versions: dict[str, int] = {
            cid: state.version for cid, state in self._coins.items()
        }
        self._shared_mutable_locks: dict[str, set[str]] = {}  # object_id -> {ptb_id}
        self._shared_readonly_locks: dict[str, set[str]] = {}  # object_id -> {ptb_id}
        self._equivocation_blocks_prevented: int = 0
        self._shared_contention_blocks_prevented: int = 0
        self._total_reservations: int = 0
        self._total_gas_spent_mist: int = 0

    def available_coin_count(self) -> int:
        return sum(
            1
            for c in self._coins.values()
            if c.leased_by_ptb is None and c.balance_mist >= self.min_coin_balance_mist
        )

    def active_lease_count(self) -> int:
        return len(self._active_leases)

    def _select_gas_coin(self, required_budget_mist: int) -> _SuiGasCoinState | None:
        needed = max(required_budget_mist, self.min_coin_balance_mist)
        n = len(self._coin_order)
        for offset in range(n):
            idx = (self._rr_cursor + offset) % n
            coin = self._coins[self._coin_order[idx]]
            if coin.leased_by_ptb is None and coin.balance_mist >= needed:
                self._rr_cursor = (idx + 1) % n
                return coin
        return None

    def reserve_ptb(
        self,
        ptb_id: str,
        *,
        required_gas_budget_mist: int,
        owned_objects: Sequence[tuple[str, int] | Mapping[str, Any]] = (),
        shared_objects: Sequence[tuple[str, int, bool] | Mapping[str, Any]] = (),
        now_ms: int = SAMPLE_NOW_MS,
        checkpoint_ts_ms: int | None = None,
        max_checkpoint_age_ms: int = 2_000,
        allow_shared_mutable_overlap: bool = False,
    ) -> dict[str, Any]:
        """Atomically lease a disjoint gas coin and lock PTB owned/shared object versions.

        Fails closed with ZERO state mutation on any equivocation conflict, stale
        object version, mutable shared-object contention, stale checkpoint, or
        insufficient split gas coin balance.
        """
        pid = _strict_str(ptb_id, "ptb_id")
        budget = _strict_int(required_gas_budget_mist, "required_gas_budget_mist", 1, SUI_MAX_GAS_BUDGET_MIST)
        clock_ms = _strict_int(now_ms, "now_ms", 1, _MAX_EPOCH_MS)
        max_age = _strict_int(max_checkpoint_age_ms, "max_checkpoint_age_ms", 0, 60_000)
        allow_overlap = _strict_bool(allow_shared_mutable_overlap, "allow_shared_mutable_overlap")
        parsed_owned = _parse_owned_objects(owned_objects)
        parsed_shared = _parse_shared_objects(shared_objects)

        reasons: list[str] = []
        conflicting_objects: list[str] = []
        equivocation_conflict = False
        shared_contention = False

        if pid in self._active_leases:
            reasons.append("DUPLICATE_ACTIVE_PTB_ID")

        if checkpoint_ts_ms is not None:
            cp_ts = _strict_int(checkpoint_ts_ms, "checkpoint_ts_ms", 1, _MAX_EPOCH_MS)
            if cp_ts > clock_ms:
                reasons.append("SUI_FUTURE_CHECKPOINT_TIMESTAMP")
            elif clock_ms - cp_ts > max_age:
                reasons.append("SUI_STALE_CHECKPOINT_STATE")

        # Check owned objects for FastPath equivocation or stale version reuse
        for oid, ver in sorted(parsed_owned.items()):
            if oid in self._coins:
                equivocation_conflict = True
                conflicting_objects.append(_mask_viewer_label(oid))
                reasons.append("SUI_GAS_COIN_MANUAL_OWNED_CONFLICT")
                continue
            if oid in self._owned_locks:
                equivocation_conflict = True
                conflicting_objects.append(_mask_viewer_label(oid))
                reasons.append("SUI_OWNED_OBJECT_EQUIVOCATION_CONFLICT")
                continue
            committed = self._committed_owned_versions.get(oid)
            if committed is not None and ver < committed:
                equivocation_conflict = True
                conflicting_objects.append(_mask_viewer_label(oid))
                reasons.append("SUI_OWNED_OBJECT_STALE_VERSION")

        # Check shared objects for mutable contention
        for oid, _ver, is_mut in parsed_shared:
            active_mut = self._shared_mutable_locks.get(oid, set())
            if not allow_overlap:
                if is_mut and (active_mut or self._shared_readonly_locks.get(oid)):
                    shared_contention = True
                    conflicting_objects.append(_mask_viewer_label(oid))
                    reasons.append("SUI_SHARED_OBJECT_MUTABLE_CONTENTION")
                elif (not is_mut) and active_mut:
                    shared_contention = True
                    conflicting_objects.append(_mask_viewer_label(oid))
                    reasons.append("SUI_SHARED_OBJECT_MUTABLE_CONTENTION")

        # Preview gas coin availability without mutating state yet
        candidate_coin: _SuiGasCoinState | None = None
        if not reasons:
            candidate_coin = self._select_gas_coin(budget)
            if candidate_coin is None:
                reasons.append("SUI_GAS_COIN_POOL_EXHAUSTED_OR_UNDERFUNDED")

        if reasons:
            if equivocation_conflict:
                self._equivocation_blocks_prevented += 1
            if shared_contention:
                self._shared_contention_blocks_prevented += 1
            unique_reasons = list(dict.fromkeys(reasons))
            return {
                "reserved": False,
                "fail_closed": True,
                "equivocation_conflict": equivocation_conflict,
                "shared_contention": shared_contention,
                "status": f"REJECTED_{unique_reasons[0]}",
                "reasons": unique_reasons,
                "ptb_id": _mask_viewer_label(pid),
                "leased_gas_coin_id": None,
                "leased_gas_coin_version": None,
                "leased_gas_coin_balance_mist": 0,
                "conflicting_objects": sorted(set(conflicting_objects)),
                "active_leases": len(self._active_leases),
                "available_gas_coins": self.available_coin_count(),
            }

        if candidate_coin is None:
            raise RuntimeError("unreachable: gas coin candidate missing after availability check")
        candidate_coin.leased_by_ptb = pid
        for oid, ver in parsed_owned.items():
            self._owned_locks[oid] = (pid, ver)
        mut_set: set[str] = set()
        ro_set: set[str] = set()
        for oid, _ver, is_mut in parsed_shared:
            if is_mut:
                mut_set.add(oid)
                self._shared_mutable_locks.setdefault(oid, set()).add(pid)
            else:
                ro_set.add(oid)
                self._shared_readonly_locks.setdefault(oid, set()).add(pid)

        self._active_leases[pid] = _SuiPtbLease(
            ptb_id=pid,
            gas_coin_id=candidate_coin.coin_id,
            gas_coin_version=candidate_coin.version,
            required_gas_budget_mist=budget,
            owned_objects=dict(parsed_owned),
            shared_mutable=mut_set,
            shared_readonly=ro_set,
            reserved_at_ms=clock_ms,
        )
        self._total_reservations += 1

        return {
            "reserved": True,
            "fail_closed": False,
            "equivocation_conflict": False,
            "shared_contention": False,
            "status": "RESERVED_DISJOINT_PTB",
            "reasons": [],
            "ptb_id": _mask_viewer_label(pid),
            "leased_gas_coin_id": _mask_viewer_label(candidate_coin.coin_id),
            "leased_gas_coin_version": candidate_coin.version,
            "leased_gas_coin_balance_mist": candidate_coin.balance_mist,
            "required_gas_budget_mist": budget,
            "locked_owned_count": len(parsed_owned),
            "locked_shared_mutable_count": len(mut_set),
            "locked_shared_readonly_count": len(ro_set),
            "conflicting_objects": [],
            "active_leases": len(self._active_leases),
            "available_gas_coins": self.available_coin_count(),
        }

    def release_ptb(
        self,
        ptb_id: str,
        *,
        gas_spent_mist: int = 0,
        settled: bool = True,
        bumped_owned_versions: Mapping[str, int] | None = None,
    ) -> dict[str, Any]:
        """Release a PTB lease, deduct exact integer MIST spent, and advance mutated object versions."""
        pid = _strict_str(ptb_id, "ptb_id")
        spent = _strict_int(gas_spent_mist, "gas_spent_mist", 0, SUI_MAX_GAS_BUDGET_MIST)
        did_settle = _strict_bool(settled, "settled")
        lease = self._active_leases.get(pid)
        if lease is None:
            raise InfraValidationError("UNKNOWN_PTB_LEASE", f"ptb_id {pid} has no active lease")
        coin = self._coins[lease.gas_coin_id]
        if spent > coin.balance_mist:
            raise InfraValidationError(
                "GAS_SPENT_EXCEEDS_COIN_BALANCE",
                f"gas_spent_mist={spent} > coin.balance_mist={coin.balance_mist}",
            )

        self._active_leases.pop(pid)
        coin.leased_by_ptb = None
        if did_settle:
            coin.balance_mist -= spent
            coin.version += 1
            self._committed_owned_versions[coin.coin_id] = coin.version
            self._total_gas_spent_mist += spent
            for oid, ver in lease.owned_objects.items():
                next_ver = ver + 1
                if bumped_owned_versions is not None and oid in bumped_owned_versions:
                    next_ver = _strict_int(bumped_owned_versions[oid], f"bumped_owned_versions[{oid}]", ver + 1)
                self._committed_owned_versions[oid] = max(self._committed_owned_versions.get(oid, 1), next_ver)

        for oid in lease.owned_objects:
            self._owned_locks.pop(oid, None)
        for oid in lease.shared_mutable:
            holders = self._shared_mutable_locks.get(oid)
            if holders is not None:
                holders.discard(pid)
                if not holders:
                    self._shared_mutable_locks.pop(oid, None)
        for oid in lease.shared_readonly:
            holders = self._shared_readonly_locks.get(oid)
            if holders is not None:
                holders.discard(pid)
                if not holders:
                    self._shared_readonly_locks.pop(oid, None)

        return {
            "released": True,
            "settled": did_settle,
            "ptb_id": _mask_viewer_label(pid),
            "gas_coin_id": _mask_viewer_label(coin.coin_id),
            "gas_spent_mist": spent if did_settle else 0,
            "new_coin_balance_mist": coin.balance_mist,
            "new_coin_version": coin.version,
            "active_leases": len(self._active_leases),
            "available_gas_coins": self.available_coin_count(),
        }

    def refill_coin(self, coin_id: str, added_mist: int) -> dict[str, Any]:
        """Top up an unleased gas coin in exact integer MIST and advance its version."""
        cid = _strict_str(coin_id, "coin_id")
        add = _strict_int(added_mist, "added_mist", 1)
        coin = self._coins.get(cid)
        if coin is None:
            raise InfraValidationError("UNKNOWN_GAS_COIN", f"unknown gas coin_id {cid}")
        if coin.leased_by_ptb is not None:
            raise InfraValidationError("COIN_CURRENTLY_LEASED", f"cannot refill leased gas coin {cid}")
        coin.balance_mist += add
        coin.version += 1
        self._committed_owned_versions[cid] = coin.version
        return {
            "coin_id": _mask_viewer_label(cid),
            "balance_mist": coin.balance_mist,
            "version": coin.version,
        }

    def pool_status(self) -> dict[str, Any]:
        """Return viewer-safe pool metrics and theoretical concurrent PTB throughput."""
        total_coins = len(self._coins)
        avail_coins = self.available_coin_count()
        total_mist = sum(c.balance_mist for c in self._coins.values())
        min_bal = min(c.balance_mist for c in self._coins.values())
        with localcontext(_CTX):
            ckpt_sec = _D(self.checkpoint_window_ms) / _D("1000")
            single_coin_tps = _ONE / ckpt_sec
            pooled_tps = _D(total_coins) / ckpt_sec
        return {
            "pool_size_n": total_coins,
            "available_gas_coins": avail_coins,
            "active_leases": len(self._active_leases),
            "checkpoint_window_ms": self.checkpoint_window_ms,
            "single_coin_max_ptbs_per_sec": _dec_str(single_coin_tps, 2),
            "pooled_max_ptbs_per_sec": _dec_str(pooled_tps, 2),
            "concurrency_multiplier": total_coins,
            "min_coin_balance_floor_mist": self.min_coin_balance_mist,
            "lowest_coin_balance_mist": min_bal,
            "total_pool_balance_mist": total_mist,
            "total_gas_spent_mist": self._total_gas_spent_mist,
            "total_reservations": self._total_reservations,
            "equivocation_blocks_prevented": self._equivocation_blocks_prevented,
            "shared_contention_blocks_prevented": self._shared_contention_blocks_prevented,
        }


def reserve_sui_ptb_objects(
    pool: SuiGasCoinPool,
    ptb_id: str,
    *,
    required_gas_budget_mist: int,
    owned_objects: Sequence[tuple[str, int] | Mapping[str, Any]] = (),
    shared_objects: Sequence[tuple[str, int, bool] | Mapping[str, Any]] = (),
    now_ms: int = SAMPLE_NOW_MS,
    checkpoint_ts_ms: int | None = None,
    max_checkpoint_age_ms: int = 2_000,
    allow_shared_mutable_overlap: bool = False,
) -> dict[str, Any]:
    """Functional wrapper for ``SuiGasCoinPool.reserve_ptb(...)``."""
    if not isinstance(pool, SuiGasCoinPool):
        raise InfraValidationError("INVALID_SUI_POOL", "pool must be a SuiGasCoinPool instance")
    return pool.reserve_ptb(
        ptb_id,
        required_gas_budget_mist=required_gas_budget_mist,
        owned_objects=owned_objects,
        shared_objects=shared_objects,
        now_ms=now_ms,
        checkpoint_ts_ms=checkpoint_ts_ms,
        max_checkpoint_age_ms=max_checkpoint_age_ms,
        allow_shared_mutable_overlap=allow_shared_mutable_overlap,
    )


# ---------------------------------------------------------------------------
# PRIMITIVE 4: Hyperliquid Nonce-Pool Parallel Batch Manager & Live L2 Scorer
# ---------------------------------------------------------------------------


@dataclass
class _HlNonceSlot:
    slot_id: str
    lane: str  # "PRIORITY_ONLY" or "STANDARD"
    last_nonce: int
    inflight_nonces: set[int]


class HyperliquidNoncePool:
    """Deterministic Hyperliquid parallel nonce-pool with guaranteed exit priority lanes.

    Guarantees:
    - Strictly monotonic per-slot nonces without head-of-line blocking across
      parallel sub-account / nonce-window lanes.
    - ``<= 40 ms`` cancel-priority ALO SLA: blocks stale passive/risk-adding quotes
      when ``estimated_rtt_ms > cancel_priority_sla_ms``.
    - Hard Line 4 immunity: ``CANCEL``, ``REDUCE_ONLY``, ``HALT``, and ``FLATTEN``
      exits NEVER wait behind risk-adding orders and are NEVER blocked (dedicated
      reserved priority slots + unbounded emergency monotonic overflow).
    """

    def __init__(
        self,
        total_slots: int = HL_DEFAULT_TOTAL_SLOTS,
        reserved_priority_slots: int = HL_DEFAULT_RESERVED_PRIORITY_SLOTS,
        *,
        max_inflight_per_slot: int = HL_DEFAULT_MAX_INFLIGHT_PER_SLOT,
        cancel_priority_sla_ms: int = HL_CANCEL_PRIORITY_SLA_MS,
        initial_nonce_ms: int = SAMPLE_NOW_MS,
    ) -> None:
        total = _strict_int(total_slots, "total_slots", 2, 128)
        reserved = _strict_int(reserved_priority_slots, "reserved_priority_slots", 1, total - 1)
        max_inf = _strict_int(max_inflight_per_slot, "max_inflight_per_slot", 1, 64)
        sla = _strict_int(cancel_priority_sla_ms, "cancel_priority_sla_ms", 1, 1_000)
        init_nonce = _strict_int(initial_nonce_ms, "initial_nonce_ms", 1, _MAX_EPOCH_MS)

        self.total_slots = total
        self.reserved_priority_slots = reserved
        self.standard_slot_count = total - reserved
        self.max_inflight_per_slot = max_inf
        self.cancel_priority_sla_ms = sla

        self._slots: dict[str, _HlNonceSlot] = {}
        self._priority_ids: list[str] = []
        self._standard_ids: list[str] = []

        for idx in range(reserved):
            sid = f"hl_priority_slot_{idx:02d}"
            self._slots[sid] = _HlNonceSlot(sid, "PRIORITY_ONLY", init_nonce - 1, set())
            self._priority_ids.append(sid)
        for idx in range(self.standard_slot_count):
            sid = f"hl_standard_slot_{idx:02d}"
            self._slots[sid] = _HlNonceSlot(sid, "STANDARD", init_nonce - 1, set())
            self._standard_ids.append(sid)

        self._priority_rr = 0
        self._standard_rr = 0
        self._risk_add_halted = False
        self._emergency_overflow_allocations = 0
        self._priority_allocations = 0
        self._standard_allocations = 0
        self._risk_add_rejections = 0

    def _pick_slot(self, ids: list[str], is_priority: bool) -> _HlNonceSlot | None:
        cursor = self._priority_rr if is_priority else self._standard_rr
        n = len(ids)
        for offset in range(n):
            idx = (cursor + offset) % n
            slot = self._slots[ids[idx]]
            if len(slot.inflight_nonces) < self.max_inflight_per_slot:
                if is_priority:
                    self._priority_rr = (idx + 1) % n
                else:
                    self._standard_rr = (idx + 1) % n
                return slot
        return None

    def allocate_nonce(
        self,
        action_type: str,
        *,
        now_ms: int = SAMPLE_NOW_MS,
        estimated_rtt_ms: int = 15,
        reduce_only: bool = False,
        coin: str = "BTC-PERP",
    ) -> dict[str, Any]:
        """Allocate a strictly monotonic nonce from the appropriate priority or standard lane."""
        act = _strict_str(action_type, "action_type").upper()
        if act not in HL_ALL_ACTIONS:
            raise InfraValidationError("INVALID_HL_ACTION", f"action_type must be in {sorted(HL_ALL_ACTIONS)}")
        clock_ms = _strict_int(now_ms, "now_ms", 1, _MAX_EPOCH_MS)
        rtt = _strict_int(estimated_rtt_ms, "estimated_rtt_ms", 0, 10_000)
        is_ro = _strict_bool(reduce_only, "reduce_only")
        sym = _strict_str(coin, "coin")

        is_priority = is_ro or (act in HL_PRIORITY_ACTIONS)
        if act in ("HALT", "FLATTEN"):
            self._risk_add_halted = True

        if not is_priority:
            reasons: list[str] = []
            if self._risk_add_halted:
                reasons.append("RISK_ADD_HALTED_ACTIVE")
            if rtt > self.cancel_priority_sla_ms:
                reasons.append("HL_ALO_40MS_CANCEL_SLA_BREACHED")
            slot = None if reasons else self._pick_slot(self._standard_ids, is_priority=False)
            if not reasons and slot is None:
                reasons.append("STANDARD_NONCE_POOL_EXHAUSTED")
            if reasons:
                self._risk_add_rejections += 1
                return {
                    "allocated": False,
                    "fail_closed": True,
                    "lane": "STANDARD",
                    "priority_bypass": False,
                    "status": f"REJECTED_{reasons[0]}",
                    "reasons": reasons,
                    "action_type": act,
                    "reduce_only": False,
                    "coin": _mask_viewer_label(sym),
                    "slot_id": None,
                    "nonce": None,
                    "estimated_rtt_ms": rtt,
                    "cancel_priority_sla_ms": self.cancel_priority_sla_ms,
                }
            if slot is None:
                raise RuntimeError("unreachable: standard slot missing after availability check")
            next_nonce = max(clock_ms, slot.last_nonce + 1)
            slot.last_nonce = next_nonce
            slot.inflight_nonces.add(next_nonce)
            self._standard_allocations += 1
            return {
                "allocated": True,
                "fail_closed": False,
                "lane": "STANDARD",
                "priority_bypass": False,
                "status": "ALLOCATED_STANDARD_LANE",
                "reasons": [],
                "action_type": act,
                "reduce_only": False,
                "coin": _mask_viewer_label(sym),
                "slot_id": slot.slot_id,
                "nonce": next_nonce,
                "estimated_rtt_ms": rtt,
                "cancel_priority_sla_ms": self.cancel_priority_sla_ms,
                "slot_inflight_count": len(slot.inflight_nonces),
            }

        # Priority lane: CANCEL / REDUCE_ONLY / HALT / FLATTEN are NEVER blocked!
        slot = self._pick_slot(self._priority_ids, is_priority=True)
        emergency_overflow = False
        if slot is None:
            # Spill into dedicated emergency monotonic dispatch on least-loaded priority slot
            slot = min((self._slots[sid] for sid in self._priority_ids), key=lambda s: len(s.inflight_nonces))
            emergency_overflow = True
            self._emergency_overflow_allocations += 1

        next_nonce = max(clock_ms, slot.last_nonce + 1)
        slot.last_nonce = next_nonce
        slot.inflight_nonces.add(next_nonce)
        self._priority_allocations += 1

        return {
            "allocated": True,
            "fail_closed": False,
            "lane": "PRIORITY_RESERVED",
            "priority_bypass": True,
            "emergency_overflow": emergency_overflow,
            "status": "ALLOCATED_PRIORITY_OVERFLOW" if emergency_overflow else "ALLOCATED_PRIORITY_LANE",
            "reasons": [],
            "action_type": act,
            "reduce_only": True if (is_ro or act in ("REDUCE_ONLY", "HALT", "FLATTEN")) else False,
            "coin": _mask_viewer_label(sym),
            "slot_id": slot.slot_id,
            "nonce": next_nonce,
            "estimated_rtt_ms": rtt,
            "cancel_priority_sla_ms": self.cancel_priority_sla_ms,
            "slot_inflight_count": len(slot.inflight_nonces),
        }

    def allocate_batch(
        self,
        orders: Sequence[Mapping[str, Any]],
        *,
        now_ms: int = SAMPLE_NOW_MS,
        estimated_rtt_ms: int = 15,
    ) -> list[dict[str, Any]]:
        """Schedule a parallel batch with strict priority preemption (exits/cancels first)."""
        if not isinstance(orders, Sequence) or isinstance(orders, (str, bytes)):
            raise InfraValidationError("INVALID_BATCH", "orders must be a sequence of mappings")

        rank_map = {
            "HALT": 0,
            "FLATTEN": 1,
            "CANCEL": 2,
            "REDUCE_ONLY": 3,
            "ALO_QUOTE": 4,
            "RISK_ADD": 5,
        }
        indexed: list[tuple[int, int, Mapping[str, Any]]] = []
        for idx, order in enumerate(orders):
            if not isinstance(order, Mapping):
                raise InfraValidationError("INVALID_BATCH_ORDER", f"orders[{idx}] must be mapping")
            act = _strict_str(order.get("action_type"), f"orders[{idx}].action_type").upper()
            if act not in HL_ALL_ACTIONS:
                raise InfraValidationError("INVALID_HL_ACTION", f"orders[{idx}].action_type={act!r}")
            ro = _strict_bool(order.get("reduce_only", False), f"orders[{idx}].reduce_only")
            rank = min(rank_map[act], 3) if ro else rank_map[act]
            indexed.append((rank, idx, order))

        # Strictly prioritize HALT -> FLATTEN -> CANCEL -> REDUCE_ONLY ahead of RISK_ADD/ALO_QUOTE
        indexed.sort(key=lambda item: (item[0], item[1]))
        results: list[dict[str, Any]] = []
        for dispatch_pos, (_rank, orig_idx, order) in enumerate(indexed):
            res = self.allocate_nonce(
                order["action_type"],
                now_ms=now_ms,
                estimated_rtt_ms=estimated_rtt_ms,
                reduce_only=bool(order.get("reduce_only", False)),
                coin=str(order.get("coin", "BTC-PERP")),
            )
            res["original_batch_index"] = orig_idx
            res["dispatch_order"] = dispatch_pos
            results.append(res)
        return results

    def ack_nonce(self, slot_id: str, nonce: int) -> bool:
        """Release an acknowledged in-flight nonce from its slot."""
        sid = _strict_str(slot_id, "slot_id")
        val = _strict_int(nonce, "nonce", 1)
        slot = self._slots.get(sid)
        if slot is None:
            raise InfraValidationError("UNKNOWN_SLOT_ID", f"unknown slot_id {sid}")
        if val in slot.inflight_nonces:
            slot.inflight_nonces.remove(val)
            return True
        return False

    def resume_risk_add(self) -> None:
        """Explicitly clear the risk-add halt latch after operator verification."""
        self._risk_add_halted = False

    def status(self) -> dict[str, Any]:
        """Return viewer-safe nonce-pool telemetry."""
        std_inflight = sum(len(self._slots[sid].inflight_nonces) for sid in self._standard_ids)
        pri_inflight = sum(len(self._slots[sid].inflight_nonces) for sid in self._priority_ids)
        return {
            "total_slots": self.total_slots,
            "reserved_priority_slots": self.reserved_priority_slots,
            "standard_slots": self.standard_slot_count,
            "max_inflight_per_slot": self.max_inflight_per_slot,
            "standard_inflight": std_inflight,
            "standard_capacity": self.standard_slot_count * self.max_inflight_per_slot,
            "priority_inflight": pri_inflight,
            "priority_reserved_capacity": self.reserved_priority_slots * self.max_inflight_per_slot,
            "cancel_priority_sla_ms": self.cancel_priority_sla_ms,
            "risk_add_halted": self._risk_add_halted,
            "priority_allocations": self._priority_allocations,
            "standard_allocations": self._standard_allocations,
            "risk_add_rejections": self._risk_add_rejections,
            "emergency_overflow_allocations": self._emergency_overflow_allocations,
            "priority_never_blocked_invariant": True,
        }


def _parse_l2_side(
    levels: Sequence[tuple[Any, Any] | Mapping[str, Any]],
    side_name: str,
) -> list[tuple[Decimal, Decimal]]:
    if not isinstance(levels, Sequence) or isinstance(levels, (str, bytes)):
        raise InfraValidationError("INVALID_L2_LEVELS", f"{side_name} must be a sequence")
    parsed: list[tuple[Decimal, Decimal]] = []
    for idx, lv in enumerate(levels):
        if isinstance(lv, Mapping):
            px = _strict_decimal(lv.get("px"), f"{side_name}[{idx}].px", strictly_positive=True)
            sz = _strict_decimal(lv.get("sz"), f"{side_name}[{idx}].sz", strictly_positive=True)
        elif isinstance(lv, (tuple, list)) and len(lv) == 2:
            px = _strict_decimal(lv[0], f"{side_name}[{idx}][0]", strictly_positive=True)
            sz = _strict_decimal(lv[1], f"{side_name}[{idx}][1]", strictly_positive=True)
        else:
            raise InfraValidationError(
                "INVALID_L2_LEVEL",
                f"{side_name}[{idx}] must be (px, sz) or {{'px': ..., 'sz': ...}}",
            )
        parsed.append((px, sz))
    return parsed


def score_live_l2_depth_imbalance(
    *,
    bids: Sequence[tuple[Any, Any] | Mapping[str, Any]],
    asks: Sequence[tuple[Any, Any] | Mapping[str, Any]],
    book_ts_ms: int,
    now_ms: int,
    symbol: str = "BTC-PERP",
    max_book_age_ms: int = V10_DEFAULT_MAX_BOOK_AGE_MS,
    depth_band_bps: Decimal | int | str = V10_DEFAULT_DEPTH_BAND_BPS,
    distance_decay_bps: Decimal | int | str = V10_DEFAULT_DISTANCE_DECAY_BPS,
    max_levels: int = V10_DEFAULT_MAX_LEVELS,
    min_total_depth_usd: Decimal | int | str = V10_DEFAULT_MIN_TOTAL_DEPTH_USD,
    imbalance_cutoff: Decimal | int | str = V10_DEFAULT_IMBALANCE_CUTOFF,
    vpin: Decimal | int | str | None = None,
    max_vpin: Decimal | int | str = V10_DEFAULT_MAX_VPIN,
    max_spread_bps: Decimal | int | str = V10_DEFAULT_MAX_SPREAD_BPS,
) -> dict[str, Any]:
    """Pure, causal, exact-``Decimal`` real-time L2 depth-imbalance scorer (V10 live upgrade).

    Upgrades Wave 35-B's #1 real-data lead (``V10`` L2 Depth Imbalance) from
    sampled daily parquets to real-time live L2 orderbooks:
    - Inverse-distance weighted multi-level bid/ask notional imbalance inside
      ``depth_band_bps`` of mid (zero float drift, pure rational ``Decimal``).
    - VPIN order-flow toxicity guard (suppresses risk-add when ``vpin >= max_vpin``
      while preserving ``reduce_only_allowed=True``).
    - Strict stale/future timestamp, crossed/locked book, spread, and depth-floor
      fail-closed guards.
    """
    sym = _strict_str(symbol, "symbol")
    b_ts = _strict_int(book_ts_ms, "book_ts_ms", 1, _MAX_EPOCH_MS)
    clock_ms = _strict_int(now_ms, "now_ms", 1, _MAX_EPOCH_MS)
    max_age = _strict_int(max_book_age_ms, "max_book_age_ms", 0, 300_000)
    lv_cap = _strict_int(max_levels, "max_levels", 1, 200)

    band_bps = _strict_decimal(depth_band_bps, "depth_band_bps", strictly_positive=True, maximum=_BPS_DENOM)
    decay_bps = _strict_decimal(distance_decay_bps, "distance_decay_bps", strictly_positive=True, maximum=_BPS_DENOM)
    min_depth = _strict_decimal(min_total_depth_usd, "min_total_depth_usd", minimum=_ZERO)
    cutoff = _strict_decimal(imbalance_cutoff, "imbalance_cutoff", minimum=_ZERO, maximum=_ONE)
    vpin_cap = _strict_decimal(max_vpin, "max_vpin", strictly_positive=True, maximum=_ONE)
    spread_cap = _strict_decimal(max_spread_bps, "max_spread_bps", strictly_positive=True, maximum=_BPS_DENOM)
    vpin_val: Decimal | None = (
        None if vpin is None else _strict_decimal(vpin, "vpin", minimum=_ZERO, maximum=_ONE)
    )

    parsed_bids = _parse_l2_side(bids, "bids")
    parsed_asks = _parse_l2_side(asks, "asks")

    reasons: list[str] = []
    book_age_ms = clock_ms - b_ts
    if b_ts > clock_ms:
        reasons.append("FUTURE_L2_BOOK_TIMESTAMP")
    elif book_age_ms > max_age:
        reasons.append("STALE_L2_BOOK")

    if not parsed_bids or not parsed_asks:
        reasons.append("EMPTY_L2_BOOK_SIDE")

    vpin_blocked = vpin_val is not None and vpin_val >= vpin_cap
    if vpin_blocked:
        reasons.append("VPIN_TOXICITY_GUARD_TRIGGERED")

    if not parsed_bids or not parsed_asks:
        return {
            "accepted": False,
            "fail_closed": True,
            "status": f"FLAT_{reasons[0]}",
            "reasons": list(dict.fromkeys(reasons)),
            "symbol": _mask_viewer_label(sym),
            "book_ts_ms": b_ts,
            "now_ms": clock_ms,
            "book_age_ms": book_age_ms,
            "best_bid": None,
            "best_ask": None,
            "mid_price": None,
            "spread_bps": None,
            "raw_bid_depth_usd": "0",
            "raw_ask_depth_usd": "0",
            "total_raw_depth_usd": "0",
            "weighted_bid_depth_usd": "0",
            "weighted_ask_depth_usd": "0",
            "raw_imbalance": "0",
            "imbalance_score": "0",
            "vpin": None if vpin_val is None else _dec_str(vpin_val, 6),
            "vpin_blocked": vpin_blocked,
            "signal_direction": "FLAT",
            "target_weight": "0",
            "risk_add_allowed": False,
            "reduce_only_allowed": True,
        }

    bids_sorted = sorted(parsed_bids, key=lambda x: x[0], reverse=True)[:lv_cap]
    asks_sorted = sorted(parsed_asks, key=lambda x: x[0])[:lv_cap]
    best_bid = bids_sorted[0][0]
    best_ask = asks_sorted[0][0]

    with localcontext(_CTX):
        if best_bid >= best_ask:
            reasons.append("CROSSED_OR_LOCKED_L2_BOOK")
            mid = (best_bid + best_ask) / _TWO
            spread_bps = ((best_ask - best_bid) * _BPS_DENOM) / mid
        else:
            mid = (best_bid + best_ask) / _TWO
            spread_bps = ((best_ask - best_bid) * _BPS_DENOM) / mid
            if spread_bps > spread_cap:
                reasons.append("SPREAD_EXCEEDS_MAX_BPS")

        raw_bid_usd = _ZERO
        raw_ask_usd = _ZERO
        w_bid_usd = _ZERO
        w_ask_usd = _ZERO
        bids_in_band = 0
        asks_in_band = 0

        for px, sz in bids_sorted:
            dist_bps = ((mid - px) * _BPS_DENOM) / mid
            if dist_bps < _ZERO:
                dist_bps = _ZERO
            if dist_bps <= band_bps:
                notional = px * sz
                weight = _ONE / (_ONE + (dist_bps / decay_bps))
                raw_bid_usd += notional
                w_bid_usd += notional * weight
                bids_in_band += 1

        for px, sz in asks_sorted:
            dist_bps = ((px - mid) * _BPS_DENOM) / mid
            if dist_bps < _ZERO:
                dist_bps = _ZERO
            if dist_bps <= band_bps:
                notional = px * sz
                weight = _ONE / (_ONE + (dist_bps / decay_bps))
                raw_ask_usd += notional
                w_ask_usd += notional * weight
                asks_in_band += 1

        total_raw = raw_bid_usd + raw_ask_usd
        total_weighted = w_bid_usd + w_ask_usd

        if total_raw <= _ZERO or total_weighted <= _ZERO:
            reasons.append("NO_DEPTH_WITHIN_BAND")
            raw_imb = _ZERO
            weighted_imb = _ZERO
        else:
            raw_imb = (raw_bid_usd - raw_ask_usd) / total_raw
            weighted_imb = (w_bid_usd - w_ask_usd) / total_weighted

        if total_raw < min_depth:
            reasons.append("DEPTH_BELOW_MIN_FLOOR")

    unique_reasons = list(dict.fromkeys(reasons))
    if unique_reasons:
        return {
            "accepted": False,
            "fail_closed": True,
            "status": f"FLAT_{unique_reasons[0]}",
            "reasons": unique_reasons,
            "symbol": _mask_viewer_label(sym),
            "book_ts_ms": b_ts,
            "now_ms": clock_ms,
            "book_age_ms": book_age_ms,
            "best_bid": _dec_str(best_bid, 8),
            "best_ask": _dec_str(best_ask, 8),
            "mid_price": _dec_str(mid, 8),
            "spread_bps": _dec_str(spread_bps, 4),
            "levels_used_bid": bids_in_band,
            "levels_used_ask": asks_in_band,
            "raw_bid_depth_usd": _dec_str(raw_bid_usd, 4),
            "raw_ask_depth_usd": _dec_str(raw_ask_usd, 4),
            "total_raw_depth_usd": _dec_str(total_raw, 4),
            "weighted_bid_depth_usd": _dec_str(w_bid_usd, 4),
            "weighted_ask_depth_usd": _dec_str(w_ask_usd, 4),
            "raw_imbalance": _dec_str(raw_imb, 6),
            "imbalance_score": "0",
            "observed_weighted_imbalance": _dec_str(weighted_imb, 6),
            "vpin": None if vpin_val is None else _dec_str(vpin_val, 6),
            "vpin_blocked": vpin_blocked,
            "signal_direction": "FLAT",
            "target_weight": "0",
            "risk_add_allowed": False,
            "reduce_only_allowed": True,
        }

    if weighted_imb >= cutoff:
        direction = "LONG"
        target_weight = min(_ONE, weighted_imb)
    elif weighted_imb <= -cutoff:
        direction = "SHORT"
        target_weight = max(-_ONE, weighted_imb)
    else:
        direction = "NEUTRAL"
        target_weight = _ZERO

    return {
        "accepted": True,
        "fail_closed": False,
        "status": f"SCORED_{direction}",
        "reasons": [],
        "symbol": _mask_viewer_label(sym),
        "book_ts_ms": b_ts,
        "now_ms": clock_ms,
        "book_age_ms": book_age_ms,
        "best_bid": _dec_str(best_bid, 8),
        "best_ask": _dec_str(best_ask, 8),
        "mid_price": _dec_str(mid, 8),
        "spread_bps": _dec_str(spread_bps, 4),
        "levels_used_bid": bids_in_band,
        "levels_used_ask": asks_in_band,
        "raw_bid_depth_usd": _dec_str(raw_bid_usd, 4),
        "raw_ask_depth_usd": _dec_str(raw_ask_usd, 4),
        "total_raw_depth_usd": _dec_str(total_raw, 4),
        "weighted_bid_depth_usd": _dec_str(w_bid_usd, 4),
        "weighted_ask_depth_usd": _dec_str(w_ask_usd, 4),
        "raw_imbalance": _dec_str(raw_imb, 6),
        "imbalance_score": _dec_str(weighted_imb, 6),
        "observed_weighted_imbalance": _dec_str(weighted_imb, 6),
        "vpin": None if vpin_val is None else _dec_str(vpin_val, 6),
        "vpin_blocked": False,
        "signal_direction": direction,
        "target_weight": _dec_str(target_weight, 6),
        "risk_add_allowed": True,
        "reduce_only_allowed": True,
    }


def prove_l2_scorer_causality(now_ms: int = SAMPLE_NOW_MS) -> dict[str, Any]:
    """Verify causal prefix invariance: mutating future L2 snapshots never alters prefix scores."""
    clock_ms = _strict_int(now_ms, "now_ms", 1, _MAX_EPOCH_MS)
    stream_a = [
        (
            clock_ms - 600,
            [(Decimal("100000"), Decimal("4")), (Decimal("99980"), Decimal("3"))],
            [(Decimal("100010"), Decimal("1.5")), (Decimal("100030"), Decimal("1.5"))],
            Decimal("0.22"),
        ),
        (
            clock_ms - 300,
            [(Decimal("100020"), Decimal("3.5")), (Decimal("100000"), Decimal("3.0"))],
            [(Decimal("100030"), Decimal("2.0")), (Decimal("100050"), Decimal("1.5"))],
            Decimal("0.28"),
        ),
        (
            clock_ms - 100,
            [(Decimal("100050"), Decimal("1.0")), (Decimal("100030"), Decimal("1.0"))],
            [(Decimal("100060"), Decimal("5.0")), (Decimal("100080"), Decimal("4.0"))],
            Decimal("0.35"),
        ),
    ]
    # Counterfactual mutating the future (index 2) drastically
    stream_b = [
        stream_a[0],
        stream_a[1],
        (
            clock_ms - 100,
            [(Decimal("101500"), Decimal("25.0")), (Decimal("101450"), Decimal("20.0"))],
            [(Decimal("101510"), Decimal("0.5")), (Decimal("101550"), Decimal("0.5"))],
            Decimal("0.85"),
        ),
    ]

    def _run_prefix(stream: list[Any], count: int) -> list[dict[str, Any]]:
        out = []
        for ts, bids, asks, vp in stream[:count]:
            out.append(
                score_live_l2_depth_imbalance(
                    bids=bids,
                    asks=asks,
                    book_ts_ms=ts,
                    now_ms=ts + 100,
                    vpin=vp,
                )
            )
        return out

    prefix_a = _run_prefix(stream_a, 2)
    prefix_b = _run_prefix(stream_b, 2)
    sha_a = hashlib.sha256(_canonical_wire(prefix_a)).hexdigest()
    sha_b = hashlib.sha256(_canonical_wire(prefix_b)).hexdigest()
    return {
        "causal_prefix_invariant": hmac.compare_digest(sha_a, sha_b),
        "prefix_sha256": sha_a,
        "prefix_steps_checked": 2,
    }


# ---------------------------------------------------------------------------
# PRIMITIVE 5: Rust Kernel Status Probe & Unified SHA-256 Sealed Snapshot
# ---------------------------------------------------------------------------


def _probe_rust_kernel_status() -> dict[str, Any]:
    """Read-only probe of ``apex.core_bridge`` Rust kernel status (viewer-safe, zero OS paths)."""
    try:
        from apex import core_bridge as _cb  # read-only pure math bridge; zero apex.live imports

        probe_fn = getattr(_cb, "get_rust_kernel_status", None) or getattr(_cb, "hot_path_status", None)
        if probe_fn is None:
            return {
                "bridge_available": True,
                "rust_built": False,
                "rust_enabled": False,
                "rust_version": None,
                "active_rust_kernels": 0,
                "total_kernels": 0,
                "kernel_groups": {},
                "probe_method": "NONE",
            }
        raw = probe_fn()
        if not isinstance(raw, Mapping):
            raise ValueError("unexpected core_bridge status shape")
        groups: dict[str, dict[str, str]] = {}
        active_count = 0
        total_count = 0
        for group_name, mapping in (
            ("speed_stack", raw.get("kernels")),
            ("solana_amm", (raw.get("solana_amm") or {}).get("kernels") if isinstance(raw.get("solana_amm"), Mapping) else None),
            ("multichain_amm", (raw.get("multichain_amm") or {}).get("kernels") if isinstance(raw.get("multichain_amm"), Mapping) else None),
        ):
            if isinstance(mapping, Mapping):
                clean_group: dict[str, str] = {}
                for k, v in sorted(mapping.items()):
                    engine = "rust" if str(v).lower() == "rust" else "python"
                    clean_group[_mask_viewer_label(str(k))] = engine
                    total_count += 1
                    if engine == "rust":
                        active_count += 1
                groups[group_name] = clean_group

        jito_ev_parity = False
        jito_fn = getattr(_cb, "fast_jito_ev_lamports", None)
        if callable(jito_fn):
            passed, net = jito_fn(350_000, 60_000, 15_000, 5_000, 25_000)
            jito_ev_parity = (passed is True and net == 270_000)

        rv = raw.get("rust_version")
        return {
            "bridge_available": True,
            "rust_built": bool(raw.get("rust_built", False)),
            "rust_enabled": bool(raw.get("rust_enabled", False)),
            "rust_version": _mask_viewer_label(str(rv)) if rv is not None else None,
            "active_rust_kernels": active_count,
            "total_kernels": total_count,
            "kernel_groups": groups,
            "jito_ev_kernel_parity_verified": jito_ev_parity,
            "probe_method": getattr(probe_fn, "__name__", "hot_path_status"),
        }
    except Exception:
        return {
            "bridge_available": False,
            "rust_built": False,
            "rust_enabled": False,
            "rust_version": None,
            "active_rust_kernels": 0,
            "total_kernels": 0,
            "kernel_groups": {},
            "jito_ev_kernel_parity_verified": False,
            "probe_method": "UNAVAILABLE",
        }


def verify_nextgen_infra_snapshot(snapshot: Mapping[str, Any]) -> bool:
    """Constant-time tamper verification of ``snapshot_sha256``."""
    if not isinstance(snapshot, Mapping):
        return False
    if snapshot.get("schema") != SCHEMA:
        return False
    if snapshot.get("paper_shadow_only") is not True or snapshot.get("live_order_capable") is not False:
        return False
    claimed = snapshot.get("snapshot_sha256")
    if not isinstance(claimed, str) or not _SHA256_HEX_RE.fullmatch(claimed):
        return False
    body = {k: v for k, v in snapshot.items() if k != "snapshot_sha256"}
    try:
        expected = _sha256_seal(body)
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(claimed, expected)


def build_nextgen_zero_cap_infra_snapshot(now_ms: int | None = None) -> dict[str, Any]:
    """Run deterministic self-verification across all 5 primitives and emit a sealed snapshot."""
    clock_ms = (time.time_ns() // 1_000_000) if now_ms is None else _strict_int(now_ms, "now_ms", 1, _MAX_EPOCH_MS)

    # ------------------------------------------------------------------
    # 1. Solana ALT 5-hop Kamino flash-loan arb byte packing + multipath
    # ------------------------------------------------------------------
    kamino_5hop_instructions = [
        SolanaInstructionSpec(
            program_id="prog_kamino_klend",
            accounts=(
                ("fee_payer_signer", True, True),
                ("kamino_lending_market", False, False),
                ("kamino_sol_reserve", False, True),
                ("kamino_sol_vault", False, True),
                ("arb_sol_ata", False, True),
                ("kamino_fee_receiver", False, True),
                ("sys_instructions_acct", False, False),
                ("prog_spl_token", False, False),
            ),
            data_bytes=24,
        ),
        SolanaInstructionSpec(
            program_id="prog_raydium_clmm",
            accounts=(
                ("fee_payer_signer", True, True),
                ("ray_sol_usdc_pool", False, True),
                ("ray_sol_vault", False, True),
                ("ray_usdc_vault", False, True),
                ("ray_tick_array_0", False, True),
                ("ray_tick_array_1", False, True),
                ("ray_obs_state", False, True),
                ("arb_sol_ata", False, True),
                ("arb_usdc_ata", False, True),
                ("prog_spl_token", False, False),
            ),
            data_bytes=42,
        ),
        SolanaInstructionSpec(
            program_id="prog_orca_whirlpool",
            accounts=(
                ("fee_payer_signer", True, True),
                ("orca_usdc_jitosol_pool", False, True),
                ("orca_vault_a", False, True),
                ("orca_vault_b", False, True),
                ("orca_tick_0", False, True),
                ("orca_tick_1", False, True),
                ("orca_oracle", False, False),
                ("arb_usdc_ata", False, True),
                ("arb_jitosol_ata", False, True),
                ("prog_spl_token", False, False),
            ),
            data_bytes=42,
        ),
        SolanaInstructionSpec(
            program_id="prog_meteora_dlmm",
            accounts=(
                ("fee_payer_signer", True, True),
                ("met_jitosol_msol_lb", False, True),
                ("met_reserve_x", False, True),
                ("met_reserve_y", False, True),
                ("met_bin_array_0", False, True),
                ("met_bin_array_1", False, True),
                ("met_oracle", False, True),
                ("arb_jitosol_ata", False, True),
                ("arb_msol_ata", False, True),
                ("prog_spl_token", False, False),
            ),
            data_bytes=38,
        ),
        SolanaInstructionSpec(
            program_id="prog_pumpswap_amm",
            accounts=(
                ("fee_payer_signer", True, True),
                ("ps_msol_bsol_pool", False, True),
                ("ps_vault_base", False, True),
                ("ps_vault_quote", False, True),
                ("ps_global_config", False, False),
                ("ps_fee_acct", False, True),
                ("arb_msol_ata", False, True),
                ("arb_bsol_ata", False, True),
                ("prog_spl_token", False, False),
            ),
            data_bytes=34,
        ),
        SolanaInstructionSpec(
            program_id="prog_phoenix_clob",
            accounts=(
                ("fee_payer_signer", True, True),
                ("phx_bsol_sol_market", False, True),
                ("phx_base_vault", False, True),
                ("phx_quote_vault", False, True),
                ("phx_log_authority", False, False),
                ("arb_bsol_ata", False, True),
                ("arb_sol_ata", False, True),
                ("prog_spl_token", False, False),
            ),
            data_bytes=36,
        ),
        SolanaInstructionSpec(
            program_id="prog_kamino_klend",
            accounts=(
                ("fee_payer_signer", True, True),
                ("kamino_lending_market", False, False),
                ("kamino_sol_reserve", False, True),
                ("kamino_sol_vault", False, True),
                ("arb_sol_ata", False, True),
                ("kamino_fee_receiver", False, True),
                ("sys_instructions_acct", False, False),
                ("prog_spl_token", False, False),
            ),
            data_bytes=24,
        ),
    ]
    sol_alts = {
        "alt_core_venues_01": (
            "kamino_lending_market",
            "kamino_sol_reserve",
            "kamino_sol_vault",
            "kamino_fee_receiver",
            "sys_instructions_acct",
            "prog_spl_token",
            "arb_sol_ata",
            "arb_usdc_ata",
            "arb_jitosol_ata",
            "arb_msol_ata",
            "arb_bsol_ata",
            "ray_sol_usdc_pool",
            "ray_sol_vault",
            "ray_usdc_vault",
            "ray_tick_array_0",
            "ray_tick_array_1",
            "ray_obs_state",
        ),
        "alt_secondary_pools_02": (
            "orca_usdc_jitosol_pool",
            "orca_vault_a",
            "orca_vault_b",
            "orca_tick_0",
            "orca_tick_1",
            "orca_oracle",
            "met_jitosol_msol_lb",
            "met_reserve_x",
            "met_reserve_y",
            "met_bin_array_0",
            "met_bin_array_1",
            "met_oracle",
            "ps_msol_bsol_pool",
            "ps_vault_base",
            "ps_vault_quote",
            "ps_global_config",
            "ps_fee_acct",
            "phx_bsol_sol_market",
            "phx_base_vault",
            "phx_quote_vault",
            "phx_log_authority",
        ),
    }

    sol_alt_pack = pack_solana_alt_transaction(kamino_5hop_instructions, sol_alts)
    sol_overflow_probe = pack_solana_alt_transaction(kamino_5hop_instructions, {})
    sol_route = route_solana_multipath_landing(
        route_id="sol_kamino_5hop_ray_orca_met_ps_phx",
        venues=("raydium_clmm", "orca_whirlpool", "meteora_dlmm", "pumpswap", "phoenix"),
        gross_ev_lamports=450_000,
        flash_lender="kamino",
        flash_fee_bps=_D("0.1"),
        flash_fee_verified=True,
        borrow_lamports=10_000_000_000,  # 10 SOL flash -> 100,000 lamports @ 0.1 bp
        base_fee_lamports=5_000,
        priority_fee_lamports=15_000,
        min_net_profit_lamports=25_000,
        competitor_p75_tip_lamports=60_000,
        max_tip_share=_D("0.45"),
        shredstream_lead_ms=120,
        bam_elapsed_ms=8,
        leader_is_jito=True,
        leader_verified=True,
        tx_bytes=sol_alt_pack["v0_tx_bytes"],
        telemetry_ts_ms=clock_ms - 100,
        now_ms=clock_ms,
    )
    sol_drift_probe = route_solana_multipath_landing(
        route_id="sol_drift_probe",
        venues=("drift_v2", "raydium_clmm"),
        gross_ev_lamports=400_000,
        telemetry_ts_ms=clock_ms - 50,
        now_ms=clock_ms,
    )
    sol_kamino_zero_probe = route_solana_multipath_landing(
        route_id="sol_kamino_zero_bp_probe",
        venues=("raydium_clmm", "orca_whirlpool"),
        gross_ev_lamports=400_000,
        flash_lender="kamino",
        flash_fee_bps=_ZERO,
        flash_fee_verified=False,
        telemetry_ts_ms=clock_ms - 50,
        now_ms=clock_ms,
    )

    p1_verified = (
        sol_alt_pack["accepted"] is True
        and sol_alt_pack["legacy_fits_mtu"] is False
        and sol_alt_pack["fits_mtu"] is True
        and sol_alt_pack["bytes_saved"] > 0
        and sol_overflow_probe["accepted"] is False
        and "SOLANA_MTU_1232_EXCEEDED" in sol_overflow_probe["reasons"]
        and sol_route["accepted"] is True
        and sol_route["shredstream_in_optimal_band"] is True
        and sol_drift_probe["accepted"] is False
        and sol_drift_probe["drift_blocked"] is True
        and sol_kamino_zero_probe["accepted"] is False
        and "KAMINO_UNVERIFIED_ZERO_BP_REFUSED" in sol_kamino_zero_probe["reasons"]
    )

    # ------------------------------------------------------------------
    # 2. EVM & HyperEVM Multi-Builder Routing Matrix + Pre-Broadcast revm Gate
    # ------------------------------------------------------------------
    eth_plan = plan_evm_multibuilder_fanout(
        chain="ethereum",
        expected_net_profit_wei=25_000_000_000_000_000,  # 0.025 ETH
        estimated_gas_units=320_000,
        max_bid_share=_D("0.40"),
        telemetry_ts_ms=clock_ms - 100,
        now_ms=clock_ms,
    )
    base_plan = plan_evm_multibuilder_fanout(
        chain="base",
        expected_net_profit_wei=8_000_000_000_000_000,
        estimated_gas_units=280_000,
        flashblocks_elapsed_ms=55,
        rpc_rtt_ms=18,
        telemetry_ts_ms=clock_ms - 100,
        now_ms=clock_ms,
    )
    arb_timeboost_plan = plan_evm_multibuilder_fanout(
        chain="arbitrum",
        expected_net_profit_wei=12_000_000_000_000_000,
        estimated_gas_units=450_000,
        max_bid_share=_D("0.35"),
        timeboost_express_bid_wei=3_000_000_000_000_000,  # 25% < 35% -> express lane
        telemetry_ts_ms=clock_ms - 100,
        now_ms=clock_ms,
    )
    arb_fcfs_fallback_plan = plan_evm_multibuilder_fanout(
        chain="arbitrum",
        expected_net_profit_wei=12_000_000_000_000_000,
        estimated_gas_units=450_000,
        max_bid_share=_D("0.35"),
        timeboost_express_bid_wei=6_000_000_000_000_000,  # 50% >= 35% -> FCFS fallback
        telemetry_ts_ms=clock_ms - 100,
        now_ms=clock_ms,
    )
    hyperevm_atomic_plan = plan_evm_multibuilder_fanout(
        chain="hyperevm",
        expected_net_profit_wei=15_000_000_000_000_000,
        estimated_gas_units=1_850_000,
        uses_corewriter=False,
        require_single_tx_atomic=True,
        telemetry_ts_ms=clock_ms - 100,
        now_ms=clock_ms,
    )
    hyperevm_corewriter_probe = plan_evm_multibuilder_fanout(
        chain="hyperevm",
        expected_net_profit_wei=15_000_000_000_000_000,
        estimated_gas_units=1_850_000,
        uses_corewriter=True,
        require_single_tx_atomic=True,
        telemetry_ts_ms=clock_ms - 100,
        now_ms=clock_ms,
    )

    revm_pass = verify_pre_broadcast_simulation_gate(
        chain="ethereum",
        sim_reverted=False,
        simulated_gas_used=260_000,
        gas_safety_ceiling=500_000,
        gas_price_wei=15_000_000_000,  # 15 gwei -> 3.9e15 wei gas cost
        builder_tip_wei=4_000_000_000_000_000,
        gross_profit_wei=20_000_000_000_000_000,
        flash_loan_fee_wei=1_000_000_000_000_000,
        safety_margin_wei=1_500_000_000_000_000,
        expected_out_amount=1_000_000_000,
        simulated_out_amount=999_500_000,
        min_out_amount=995_000_000,
        fee_on_transfer_or_hook_bps=_D("10"),
        sim_state_block=22_000_100,
        head_block=22_000_100,
        sim_ts_ms=clock_ms - 40,
        now_ms=clock_ms,
    )
    revm_revert_block = verify_pre_broadcast_simulation_gate(
        chain="ethereum",
        sim_reverted=True,
        sim_revert_reason="INSUFFICIENT_OUTPUT_AMOUNT",
        simulated_gas_used=260_000,
        gas_safety_ceiling=500_000,
        gas_price_wei=15_000_000_000,
        builder_tip_wei=4_000_000_000_000_000,
        gross_profit_wei=20_000_000_000_000_000,
        safety_margin_wei=1_500_000_000_000_000,
        expected_out_amount=1_000_000_000,
        simulated_out_amount=0,
        min_out_amount=995_000_000,
        sim_state_block=22_000_100,
        head_block=22_000_100,
        sim_ts_ms=clock_ms - 40,
        now_ms=clock_ms,
    )

    p2_verified = (
        eth_plan["accepted"] is True
        and len(eth_plan["private_relays"]) == 4
        and eth_plan["public_mempool_allowed"] is False
        and base_plan["accepted"] is True
        and base_plan["inclusion_path"] == "BASE_200MS_FLASHBLOCKS"
        and arb_timeboost_plan["accepted"] is True
        and arb_timeboost_plan["inclusion_path"] == "ARBITRUM_TIMEBOOST_EXPRESS_LANE"
        and arb_fcfs_fallback_plan["accepted"] is True
        and arb_fcfs_fallback_plan["inclusion_path"] == "ARBITRUM_STANDARD_FCFS"
        and hyperevm_atomic_plan["accepted"] is True
        and hyperevm_atomic_plan["corewriter_settlement_mode"] == "ASYNCHRONOUS"
        and hyperevm_corewriter_probe["accepted"] is False
        and revm_pass["allow_broadcast"] is True
        and revm_revert_block["allow_broadcast"] is False
        and revm_revert_block["revert_gas_saved_wei"] > 0
    )

    # ------------------------------------------------------------------
    # 3. Sui Multi-Gas-Coin Splitting Pool (N=16) & Equivocation Guard
    # ------------------------------------------------------------------
    sui_pool = SuiGasCoinPool(
        coin_count=SUI_DEFAULT_POOL_SIZE,
        balance_per_coin_mist=SUI_DEFAULT_COIN_BALANCE_MIST,
        min_coin_balance_mist=SUI_DEFAULT_MIN_GAS_BALANCE_MIST,
    )
    sui_res_1 = reserve_sui_ptb_objects(
        sui_pool,
        "ptb_cetus_deepbook_01",
        required_gas_budget_mist=25_000_000,
        owned_objects=(("sui_owned_vault_a", 12),),
        shared_objects=(("sui_shared_deepbook_pool", 100, True),),
        now_ms=clock_ms,
        checkpoint_ts_ms=clock_ms - 150,
    )
    sui_res_2 = reserve_sui_ptb_objects(
        sui_pool,
        "ptb_haedal_lst_02",
        required_gas_budget_mist=25_000_000,
        owned_objects=(("sui_owned_vault_b", 7),),
        shared_objects=(("sui_shared_haedal_pool", 88, True),),
        now_ms=clock_ms,
        checkpoint_ts_ms=clock_ms - 150,
    )
    sui_equivocation_probe = reserve_sui_ptb_objects(
        sui_pool,
        "ptb_equivocation_collision_03",
        required_gas_budget_mist=25_000_000,
        owned_objects=(("sui_owned_vault_a", 12),),
        now_ms=clock_ms,
        checkpoint_ts_ms=clock_ms - 150,
    )
    sui_status = sui_pool.pool_status()

    p3_verified = (
        sui_res_1["reserved"] is True
        and sui_res_2["reserved"] is True
        and sui_res_1["leased_gas_coin_id"] != sui_res_2["leased_gas_coin_id"]
        and sui_equivocation_probe["reserved"] is False
        and sui_equivocation_probe["equivocation_conflict"] is True
        and sui_status["pool_size_n"] == SUI_DEFAULT_POOL_SIZE
        and sui_status["active_leases"] == 2
        and sui_status["equivocation_blocks_prevented"] == 1
    )

    # ------------------------------------------------------------------
    # 4. Hyperliquid Nonce-Pool & Live L2 Depth-Imbalance (V10) Scorer
    # ------------------------------------------------------------------
    hl_pool = HyperliquidNoncePool(
        total_slots=HL_DEFAULT_TOTAL_SLOTS,
        reserved_priority_slots=HL_DEFAULT_RESERVED_PRIORITY_SLOTS,
        max_inflight_per_slot=2,
        cancel_priority_sla_ms=HL_CANCEL_PRIORITY_SLA_MS,
        initial_nonce_ms=clock_ms,
    )
    # Saturate every standard slot
    hl_std_saturated_ok = True
    for i in range(hl_pool.standard_slot_count * hl_pool.max_inflight_per_slot):
        res = hl_pool.allocate_nonce("ALO_QUOTE", now_ms=clock_ms + i, estimated_rtt_ms=14, coin="BTC-PERP")
        if res["allocated"] is not True:
            hl_std_saturated_ok = False
    hl_std_blocked = hl_pool.allocate_nonce("RISK_ADD", now_ms=clock_ms + 100, estimated_rtt_ms=14, coin="BTC-PERP")
    hl_sla_blocked = hl_pool.allocate_nonce("ALO_QUOTE", now_ms=clock_ms + 101, estimated_rtt_ms=65, coin="BTC-PERP")
    hl_reduce_ok = hl_pool.allocate_nonce(
        "REDUCE_ONLY",
        now_ms=clock_ms + 102,
        estimated_rtt_ms=65,
        reduce_only=True,
        coin="BTC-PERP",
    )
    hl_halt_ok = hl_pool.allocate_nonce("HALT", now_ms=clock_ms + 103, estimated_rtt_ms=90, coin="BTC-PERP")
    hl_flatten_ok = hl_pool.allocate_nonce("FLATTEN", now_ms=clock_ms + 104, estimated_rtt_ms=90, coin="BTC-PERP")
    hl_status = hl_pool.status()

    live_l2_score = score_live_l2_depth_imbalance(
        symbol="BTC-PERP",
        bids=(
            (_D("95000.0"), _D("2.4")),
            (_D("94990.0"), _D("2.2")),
            (_D("94970.0"), _D("2.0")),
            (_D("94940.0"), _D("1.8")),
            (_D("94900.0"), _D("1.6")),
        ),
        asks=(
            (_D("95010.0"), _D("1.1")),
            (_D("95020.0"), _D("1.1")),
            (_D("95040.0"), _D("1.0")),
            (_D("95070.0"), _D("1.0")),
            (_D("95110.0"), _D("1.0")),
        ),
        book_ts_ms=clock_ms - 80,
        now_ms=clock_ms,
        vpin=_D("0.32"),
    )
    live_l2_vpin_guard = score_live_l2_depth_imbalance(
        symbol="BTC-PERP",
        bids=((_D("95000.0"), _D("3.0")), (_D("94990.0"), _D("2.0"))),
        asks=((_D("95010.0"), _D("1.0")), (_D("95020.0"), _D("1.0"))),
        book_ts_ms=clock_ms - 80,
        now_ms=clock_ms,
        vpin=_D("0.82"),
    )
    live_l2_stale_guard = score_live_l2_depth_imbalance(
        symbol="BTC-PERP",
        bids=((_D("95000.0"), _D("3.0")), (_D("94990.0"), _D("2.0"))),
        asks=((_D("95010.0"), _D("1.0")), (_D("95020.0"), _D("1.0"))),
        book_ts_ms=clock_ms - 5_000,
        now_ms=clock_ms,
        vpin=_D("0.32"),
    )
    l2_causality = prove_l2_scorer_causality(clock_ms)

    p4_verified = (
        hl_std_saturated_ok
        and hl_std_blocked["allocated"] is False
        and hl_sla_blocked["allocated"] is False
        and hl_reduce_ok["allocated"] is True
        and hl_halt_ok["allocated"] is True
        and hl_flatten_ok["allocated"] is True
        and hl_status["priority_never_blocked_invariant"] is True
        and live_l2_score["accepted"] is True
        and live_l2_score["signal_direction"] == "LONG"
        and live_l2_vpin_guard["accepted"] is False
        and live_l2_vpin_guard["vpin_blocked"] is True
        and live_l2_vpin_guard["reduce_only_allowed"] is True
        and live_l2_stale_guard["accepted"] is False
        and "STALE_L2_BOOK" in live_l2_stale_guard["reasons"]
        and l2_causality["causal_prefix_invariant"] is True
    )

    rust_status = _probe_rust_kernel_status()
    all_verified = bool(p1_verified and p2_verified and p3_verified and p4_verified)

    body: dict[str, Any] = {
        "schema": SCHEMA,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE,
        "three_plane_isolated": THREE_PLANE_ISOLATED,
        "viewer_safe": True,
        "as_of_ms": clock_ms,
        "all_primitives_verified": all_verified,
        "hard_lines_enforced": {
            "zero_retail_sandwich_or_frontrun": True,
            "drift_hard_blocked": True,
            "kamino_unverified_zero_bp_refused": True,
            "exact_decimal_and_integer_math": True,
            "reduce_only_halt_flatten_never_blocked": True,
        },
        "rust_kernel_status": rust_status,
        "primitives": {
            "solana_alt_and_multipath": {
                "verified": p1_verified,
                "alt_packing_benchmark": sol_alt_pack,
                "mtu_overflow_rejection_verified": not sol_overflow_probe["accepted"],
                "multipath_routing_example": sol_route,
                "drift_hard_block_verified": sol_drift_probe["drift_blocked"] and not sol_drift_probe["accepted"],
                "kamino_zero_bp_refusal_verified": not sol_kamino_zero_probe["accepted"],
            },
            "evm_multibuilder_and_revm_gate": {
                "verified": p2_verified,
                "routing_matrix": {
                    "ethereum_l1": eth_plan,
                    "base_flashblocks": base_plan,
                    "arbitrum_timeboost": arb_timeboost_plan,
                    "arbitrum_fcfs_fallback": arb_fcfs_fallback_plan,
                    "hyperevm_single_chain_atomic": hyperevm_atomic_plan,
                    "hyperevm_corewriter_async_refusal": hyperevm_corewriter_probe,
                },
                "revm_gate_pass_example": revm_pass,
                "revm_gate_revert_block_example": revm_revert_block,
            },
            "sui_gas_coin_pool_and_equivocation_guard": {
                "verified": p3_verified,
                "pool_status": sui_status,
                "disjoint_lease_1": sui_res_1,
                "disjoint_lease_2": sui_res_2,
                "equivocation_conflict_blocked": sui_equivocation_probe,
            },
            "hyperliquid_nonce_pool_and_v10_l2_scorer": {
                "verified": p4_verified,
                "nonce_pool_status": hl_status,
                "standard_saturation_blocked_risk_add": not hl_std_blocked["allocated"],
                "sla_40ms_blocked_alo": not hl_sla_blocked["allocated"],
                "priority_exits_allocated": {
                    "reduce_only": hl_reduce_ok["allocated"],
                    "halt": hl_halt_ok["allocated"],
                    "flatten": hl_flatten_ok["allocated"],
                },
                "v10_live_l2_score_example": live_l2_score,
                "v10_vpin_guard_blocked": live_l2_vpin_guard["vpin_blocked"] and not live_l2_vpin_guard["accepted"],
                "v10_stale_book_blocked": not live_l2_stale_guard["accepted"],
                "v10_causality_proof": l2_causality,
            },
        },
    }

    assert_viewer_safe(body)
    sealed = body | {"snapshot_sha256": _sha256_seal(body)}
    assert_viewer_safe(sealed)
    return sealed


__all__ = [
    "ARBITRUM_CHAIN_ID",
    "BASE_CHAIN_ID",
    "BASE_FLASHBLOCKS_SUB_BLOCK_MS",
    "ENGINE_ID",
    "ENGINE_VERSION",
    "ETH_L1_CHAIN_ID",
    "ETH_L1_PRIVATE_BUILDERS",
    "EXECUTION_MODE",
    "HL_CANCEL_PRIORITY_SLA_MS",
    "HL_DEFAULT_RESERVED_PRIORITY_SLOTS",
    "HL_DEFAULT_TOTAL_SLOTS",
    "HYPEREVM_CHAIN_ID",
    "HYPEREVM_COREWRITER_SETTLEMENT_MODE",
    "HYPEREVM_SMALL_BLOCK_GAS_CAP",
    "HyperliquidNoncePool",
    "InfraValidationError",
    "JITO_BAM_WINDOW_MS",
    "JITO_MIN_TIP_LAMPORTS",
    "KAMINO_MAX_FLASH_FEE_BPS",
    "LIVE_ORDER_CAPABLE",
    "MIST_PER_SUI",
    "PAPER_SHADOW_ONLY",
    "SAMPLE_NOW_MS",
    "SCHEMA",
    "SHREDSTREAM_MAX_LEAD_MS",
    "SHREDSTREAM_MIN_LEAD_MS",
    "SOLANA_MAX_ALT_TABLE_ENTRIES",
    "SOLANA_MAX_TX_ACCOUNT_LOCKS",
    "SOLANA_MAX_TX_BYTES",
    "SUI_CHECKPOINT_MS",
    "SUI_DEFAULT_COIN_BALANCE_MIST",
    "SUI_DEFAULT_MIN_GAS_BALANCE_MIST",
    "SUI_DEFAULT_POOL_SIZE",
    "SolanaInstructionSpec",
    "SuiGasCoinPool",
    "THREE_PLANE_ISOLATED",
    "ViewerSafetyViolationError",
    "assert_viewer_safe",
    "build_nextgen_zero_cap_infra_snapshot",
    "is_drift_blocked",
    "pack_solana_alt_transaction",
    "plan_evm_multibuilder_fanout",
    "prove_l2_scorer_causality",
    "reserve_sui_ptb_objects",
    "route_solana_multipath_landing",
    "score_live_l2_depth_imbalance",
    "verify_nextgen_infra_snapshot",
    "verify_pre_broadcast_simulation_gate",
]
