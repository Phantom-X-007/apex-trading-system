"""APEX Wave 16B Engine #2 (Archaeology Rank #6):
Runner Leader-Lease Fencing Boundary & Exact-Target-Book Capacity Acceptance Harness.

================================================================================
FORMAL MATHEMATICAL & PROTOCOL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §4, §6)
================================================================================

1. Why This Module Exists (Archaeology Rank #6 — `gpt-6.2-sol (high)`)
   Two operational and capacity failure modes must be sealed deterministically
   before any multi-region failover or capital scaling decision:

   (A) Signing-Boundary Leader-Lease Fencing Gate (`FencedExecutionBoundary`):
       `apex/ops_failover_manager.py` issues monotonic `fencing_token` values and
       TTL leases across primary (`pc-primary` / `tokyo-primary`) and standby
       (`tokyo-vps-standby` / `singapore-standby`) hosts. However, a lease store
       alone cannot prevent dual-writer split-brain duplicate orders during a
       network partition if a displaced zombie primary keeps firing orders with
       its cached lease. Every order submission MUST pass a strict signing/order
       boundary gate enforcing:
         1. Strictly monotonic `fencing_token` matching the active epoch
            (`order.fencing_token == active_lease.fencing_token > 0`).
         2. Unexpired lease (`lease_expiry_ms > now_ms`, and when configured,
            `now_ms < lease_expiry_ms - clock_skew_guard_ms`).
         3. Exact `runner_id == active_lease.leader_id` identity match.
         4. Monotonic boundary clock (`now_ms >= last_observed_now_ms` and
            `now_ms >= active_lease.issued_at_ms`).
         5. Pre-send idempotent `cloid` deduplication (`0x` + 32 lowercase hex).

       If a higher `fencing_token` has been granted to Standby OR the lease is
       expired/revoked -> 100% hard-reject every order (`FENCING_TOKEN_STALE` /
       `LEASE_EXPIRED` / `LEASE_REVOKED`, ZERO dual-writer split-brain orders)
       while appending tamper-evident hash-chained audit receipts.

       Emergency `HALT` / `FLATTEN` semantics (`docs/GROUND_TRUTH.md` §4):
         - When `HALT` is active, all risk-increasing opening orders are
           hard-rejected (`BOUNDARY_HALTED`).
         - Emergency `FLATTEN` / `REDUCE` orders (`is_reduction=True` or
           `intent in {"REDUCE", "FLATTEN", "EMERGENCY_FLATTEN"}`) from the
           ACTIVE FENCED LEADER remain strictly unblockable.
         - A displaced/zombie primary with a stale `fencing_token`, expired
           lease, or mismatched `runner_id` is STILL rejected even on flatten
           attempts, preventing split-brain double-flattens that flip books.

   (B) Exact-Target-Book Paired Entry + Emergency Crash-Flatten Capacity Harness
       (`evaluate_book_capacity_acceptance`):
       A single generic `$250k` baseline measured on `hl_core`'s one-sweep entry
       (bottlenecked at `$500k` by the thin HYPE hedge `@107` / `HYPE` and at
       `$1M` by `TRX > 1%` ADV per `docs/HL_EDGE.md:4786`) does NOT generalize
       across APEX's distinct target books:
         - `hl_core`       : carry perps + HYPE hedge (`@107` spot / `HYPE` perp)
         - `stack_core`    : 3x carry + `bayes_band`, NO HYPE hedge
         - `pilot_core`    : mainnet pilot envelope (5% per-coin cap, 2x gross, no hedge)
         - `apex_prime_v3` : Wave 10 1.0x institutional superstack on deep majors

       Each book is evaluated independently across the exact 9-tier AUM ladder:
         `$5k -> $25k -> $50k -> $200k -> $250k -> $500k -> $1M -> $5M -> $10M`
       with paired entry + emergency crash-flatten reduction execution costs.

2. State Transitions, Concurrency & Failure Modes (`docs/GROUND_TRUTH.md` §0.3)
   Lease state machine:
     `VACANT (token=0)` -> `ACTIVE (token=k)` -> `ACTIVE (token=k, renewed)`
     -> `REVOKED` or `EXPIRED (now_ms >= lease_expiry_ms)`
     -> `ACTIVE (token=k+1, new_leader)`

   Failure invariants (all fail closed):
     - Non-monotonic `grant_lease(fencing_token <= highest_seen_token)` -> `ValueError`.
     - Concurrent takeover while existing lease is `ACTIVE` and unexpired -> `ValueError`
       (`LEASE_HELD_BY_ACTIVE_LEADER`, strict mutual exclusion).
     - Stale token (`order.fencing_token <= 0` or `< highest_seen_token`) ->
       `REJECTED` (`FENCING_TOKEN_STALE`), highest-priority check.
     - Future/forged token (`order.fencing_token > highest_seen_token`) ->
       `REJECTED` (`FENCING_TOKEN_FUTURE`).
     - Revoked lease -> `REJECTED` (`LEASE_REVOKED`).
     - Wrong runner identity -> `REJECTED` (`RUNNER_ID_MISMATCH`).
     - Clock regression (`now_ms < last_observed_now_ms` or `< issued_at_ms`) ->
       `REJECTED` (`CLOCK_REGRESSION_DETECTED`); rejected orders NEVER advance
       `last_observed_now_ms` (blocks fast-clock DoS).
     - Expired lease (`now_ms >= lease_expiry_ms`) -> `REJECTED` (`LEASE_EXPIRED`).
     - Skew dead-band (`now_ms >= lease_expiry_ms - clock_skew_guard_ms`) ->
       `REJECTED` (`CLOCK_SKEW_GUARD_EXCEEDED`).
     - Duplicate `cloid` on an accepted send -> `REJECTED` (`DUPLICATE_CLOID_REJECTED`).
     - `NaN` / `±Inf` / `bool` on any numeric/timestamp parameter -> `ValueError`.
     - `live != False` on any entry point -> `PermissionError`.

3. Exact Capacity & Paired Slippage Formulas (Pure `decimal.Decimal`, `ROUND_HALF_UP`)
   Units & sign conventions:
     - `weight_i`: signed target fraction of AUM (`> 0` long, `< 0` short).
     - `notional_i = |weight_i| * AUM` (USD, `> 0` for active legs).
     - `depth_usd_i`: recorded 20-level one-sided L2 depth (USD, `> 0`).
     - `adv_usd_i`: 24-hour median dollar volume (USD, `> 0`).
     - `half_spread_bp_i`: executable half bid-ask spread (bps, strictly `> 0`;
       mid fills are forbidden per `docs/GROUND_TRUTH.md` §6).
     - `taker_fee_bp_i`: venue taker fee in bps (base Hyperliquid perp `4.5 bp`,
       spot `7.0 bp`, builder standard `9.0 bp`; `FEE_SCHEDULE_VERIFIED = False`
       per `apex/venue_profiles.py`).
     - `daily_vol_i`: trailing daily volatility fraction (`> 0`).

   For each active leg `i` at AUM `E`:
     u_entry_i   = notional_i / depth_usd_i
     p_adv_i     = notional_i / adv_usd_i
     crash_depth = depth_usd_i / 5
     u_crash_i   = notional_i / crash_depth = 5 * u_entry_i

   Normal entry slippage (bps, strictly increasing in notional_i, no mid fills):
     entry_slip_bp_i =
       half_spread_bp_i
       + DEPTH_WALK_SLOPE * half_spread_bp_i * u_entry_i
       + AC_IMPACT_COEFF * daily_vol_i * sqrt(p_adv_i) * 10_000
       + max(0, u_entry_i - 1) * ENTRY_DEPTH_OVERFLOW_BP

   Emergency crash-flatten reduction slippage (`3x` spread / `depth / 5`):
     crash_half_spread_bp_i = 3 * half_spread_bp_i
     reduction_slip_bp_i =
       crash_half_spread_bp_i
       + DEPTH_WALK_SLOPE * crash_half_spread_bp_i * u_crash_i
       + AC_IMPACT_COEFF * (2 * daily_vol_i) * sqrt(p_adv_i) * 10_000
       + max(0, u_crash_i - 1) * CRASH_DEPTH_OVERFLOW_BP

   Paired round-trip cost (bps of leg notional):
     entry_total_cost_bp_i     = entry_slip_bp_i + taker_fee_bp_i
     reduction_total_cost_bp_i = reduction_slip_bp_i + taker_fee_bp_i
     paired_slippage_bp_i      = entry_slip_bp_i + reduction_slip_bp_i
     paired_round_trip_cost_bp_i = entry_total_cost_bp_i + reduction_total_cost_bp_i
     paired_cost_usd_i         = notional_i * paired_round_trip_cost_bp_i / 10_000

   Book-level notional-weighted aggregates (over total gross notional G = sum notional_i):
     book_metric = sum(notional_i * leg_metric_i) / G

   Hard acceptance gates per AUM tier (matching `docs/HL_EDGE.md:4786` & `hl_capacity.py`):
     1. Zero missing market liquidity specs (`missing_market_leg_count == 0`).
     2. Depth breach count == 0 (`notional_i > max_depth_utilization * depth_usd_i`,
        default `1.00 * depth_usd_i` — 100% first-look depth ceiling).
     3. ADV breach count == 0 (`notional_i > max_adv_share * adv_usd_i`,
        default `0.01 * adv_usd_i` — 1% daily ADV cap).
     4. Paired round-trip cost <= `max_paired_cost_bp` (default `150.00 bp`, optional).

   `max_accepted_aum_usd` is the largest AUM on the ascending ladder before the
   first failed tier (`Decimal("0.00")` if even the smallest tier fails).

4. Constitutional Safety Posture
   - `EXECUTION_MODE = "PAPER_SHADOW_ONLY"`
   - `PAPER_SHADOW_ONLY = True`
   - `LIVE_ORDER_CAPABLE = False`
   - `FEE_SCHEDULE_VERIFIED = False`
   - Pure Python stdlib ONLY: zero network calls, zero disk I/O, zero ambient
     wall-clock reads, zero secrets/keys, strict RFC-8259 JSON (`allow_nan=False`).
   - Passing any `live != False` raises `PermissionError` immediately.
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, fields, is_dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
import hashlib
import json
import math
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union


# ---------------------------------------------------------------------------
# Constitutional Safety & Domain Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION: str = "APEX_WAVE16B_FENCING_CAPACITY_V1"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
live_order_capable: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
PROVENANCE_TIER: str = "PAPER_SHADOW_ONLY"

# Read-only reference mirror of apex/desk/execution.py:68
CCXT_QUIET: Mapping[str, bool] = {"builderFee": False, "refSet": True}

GENESIS_RECEIPT_HASH: str = "0" * 64

# Canonical 9-rung AUM capacity acceptance ladder ($5k -> $10M)
CANONICAL_AUM_LADDER: Tuple[Decimal, ...] = (
    Decimal("5000"),
    Decimal("25000"),
    Decimal("50000"),
    Decimal("200000"),
    Decimal("250000"),
    Decimal("500000"),
    Decimal("1000000"),
    Decimal("5000000"),
    Decimal("10000000"),
)

CANONICAL_BOOKS: Tuple[str, ...] = (
    "hl_core",
    "stack_core",
    "pilot_core",
    "apex_prime_v3",
)

# Execution & slippage model constants (exact Decimal)
_DEC_PREC: int = 28
_USD_Q: Decimal = Decimal("0.01")
_BP_Q: Decimal = Decimal("0.0001")
_RATIO_Q: Decimal = Decimal("0.000001")
_PCT_Q: Decimal = Decimal("0.01")

BP_PER_UNIT: Decimal = Decimal("10000")
DEFAULT_PERP_TAKER_FEE_BP: Decimal = Decimal("4.5")
DEFAULT_SPOT_TAKER_FEE_BP: Decimal = Decimal("7.0")
DEFAULT_BUILDER_TAKER_FEE_BP: Decimal = Decimal("9.0")
DEFAULT_DAILY_VOL: Decimal = Decimal("0.045")

MIN_ORDER_USD: Decimal = Decimal("10.00")
DEFAULT_MAX_ADV_SHARE: Decimal = Decimal("0.01")
DEFAULT_MAX_DEPTH_UTILIZATION: Decimal = Decimal("1.00")
DEFAULT_CRASH_SPREAD_MULT: Decimal = Decimal("3")
DEFAULT_CRASH_DEPTH_DIVISOR: Decimal = Decimal("5")
DEFAULT_MAX_PAIRED_COST_BP: Decimal = Decimal("150.00")

# Calibrated against recorded Hyperliquid 20-level tape (docs/HL_EDGE.md:4786-4800)
DEPTH_WALK_SLOPE: Decimal = Decimal("1.5")
AC_IMPACT_COEFF: Decimal = Decimal("0.10")
CRASH_VOL_MULT: Decimal = Decimal("2.0")
ENTRY_DEPTH_OVERFLOW_BP: Decimal = Decimal("15.0")
CRASH_DEPTH_OVERFLOW_BP: Decimal = Decimal("25.0")

VALID_SIDES: frozenset[str] = frozenset({"BUY", "SELL"})
VALID_INTENTS: frozenset[str] = frozenset({"OPEN", "REDUCE", "FLATTEN", "EMERGENCY_FLATTEN"})
REDUCTION_INTENTS: frozenset[str] = frozenset({"REDUCE", "FLATTEN", "EMERGENCY_FLATTEN"})

SUPPORTED_VENUES: frozenset[str] = frozenset(
    {
        "hyperliquid",
        "hyperliquid_builder_standard",
        "binance",
        "okx",
        "bybit",
        "deribit",
    }
)

_DELIMITED_SYMBOL_SUFFIXES: Tuple[str, ...] = (
    "-USDT-SWAP",
    "-USDC-SWAP",
    "-USD-SWAP",
    "-USDT-PERP",
    "-USDC-PERP",
    "-USD-PERP",
    "-PERPETUAL",
    "-PERP",
    "_PERPETUAL",
    "_PERP",
    "-USDT",
    "-USDC",
    "-USD",
    "_USDT",
    "_USDC",
    "_USD",
)

_QUOTE_CURRENCIES: frozenset[str] = frozenset({"USD", "USDC", "USDT"})
_CONCAT_QUOTE_VENUES: frozenset[str] = frozenset({"binance", "bybit"})
_CONCAT_QUOTE_SUFFIXES: Tuple[str, ...] = ("USDT", "USDC")

VALID_JOURNAL_STATUSES: frozenset[str] = frozenset(
    {
        "UNCERTAIN",
        "ACCEPTED",
        "RECONCILED_NOT_SENT",
        "RECONCILED_FILLED_OR_OPEN",
    }
)
VALID_RECONCILE_OUTCOMES: frozenset[str] = frozenset(
    {
        "CONFIRMED_ABSENT",
        "CONFIRMED_OPEN_OR_FILLED",
    }
)

NumericLike = Union[Decimal, int, float, str]


# ---------------------------------------------------------------------------
# Security Guards: Paper-Only Lock & Recursive Secret Rejection
# ---------------------------------------------------------------------------

_FORBIDDEN_EXACT_TOKENS: frozenset[str] = frozenset(
    {
        "secret",
        "seed",
        "mnemonic",
        "passphrase",
        "password",
        "keystore",
        "xprv",
        "wif",
        "nsec",
        "bearer",
    }
)

_FORBIDDEN_COMPACT_SUBSTRINGS: Tuple[str, ...] = (
    "privatekey",
    "privkey",
    "signingkey",
    "secretkey",
    "apisecret",
    "apikey",
    "accesstoken",
    "agentkey",
    "testnetkey",
    "secret",
    "mnemonic",
    "passphrase",
    "password",
    "seedphrase",
    "recoveryphrase",
    "walletseed",
    "masterseed",
    "hdseed",
    "masterkey",
    "rawkey",
    "keystore",
    "xprv",
)


def _guard_paper_only(live: bool = False) -> None:
    """Fail closed with PermissionError on any attempt to request live execution."""
    if live is not False:
        raise PermissionError(
            "Fencing & Capacity Harness is locked to EXECUTION_MODE='PAPER_SHADOW_ONLY' "
            "(LIVE_ORDER_CAPABLE=False); live order submission is strictly prohibited."
        )


def _is_forbidden_secret_key(key: Any) -> bool:
    raw = str(key).strip()
    if not raw:
        return False
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw)
    normalized = re.sub(r"[^a-z0-9]+", "_", camel_split.lower()).strip("_")
    if not normalized:
        return False
    tokens = set(normalized.split("_"))
    if tokens & _FORBIDDEN_EXACT_TOKENS:
        return True
    compact = normalized.replace("_", "")
    return any(sub in compact for sub in _FORBIDDEN_COMPACT_SUBSTRINGS)


def assert_no_secrets(payload: Any, *, _path: str = "$") -> None:
    """Recursively reject any structure carrying secret/key/seed field names.

    Raises ValueError naming ONLY the offending key path (never secret values).
    """
    active_ids: Set[int] = set()

    def _walk(obj: Any, path: str) -> None:
        if obj is None or isinstance(obj, (str, bytes, bytearray, int, float, bool, Decimal)):
            return
        obj_id = id(obj)
        if obj_id in active_ids:
            return
        active_ids.add(obj_id)
        try:
            if isinstance(obj, Mapping):
                for k, v in obj.items():
                    key_str = str(k)
                    child_path = f"{path}.{key_str}"
                    if _is_forbidden_secret_key(key_str):
                        raise ValueError(
                            f"Forbidden secret/key field rejected in fencing/capacity payload at {child_path}"
                        )
                    _walk(v, child_path)
            elif is_dataclass(obj) and not isinstance(obj, type):
                for f in fields(obj):
                    child_path = f"{path}.{f.name}"
                    if _is_forbidden_secret_key(f.name):
                        raise ValueError(
                            f"Forbidden secret/key field rejected in fencing/capacity payload at {child_path}"
                        )
                    _walk(getattr(obj, f.name), child_path)
            elif isinstance(obj, (list, tuple, set, frozenset)):
                for idx, item in enumerate(obj):
                    _walk(item, f"{path}[{idx}]")
        finally:
            active_ids.discard(obj_id)

    _walk(payload, _path)


# ---------------------------------------------------------------------------
# Strict Validation, Exact Decimal & RFC-8259 JSON Helpers
# ---------------------------------------------------------------------------


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value.strip()


def _require_int(value: Any, name: str, *, min_value: Optional[int] = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a strict non-bool int, got {type(value).__name__}: {value!r}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}, got {value}")
    return value


def _to_decimal(
    value: Any,
    name: str,
    *,
    allow_zero: bool = False,
    allow_negative: bool = False,
) -> Decimal:
    """Parse a finite numeric input into exact Decimal, rejecting bool/NaN/Inf."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value (bool/None forbidden), got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite (NaN/Inf forbidden), got {value!r}")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{name} must be a non-empty numeric string")
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid decimal number: {value!r}") from exc
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}: {value!r}")

    if dec.is_nan() or dec.is_infinite():
        raise ValueError(f"{name} must be finite (NaN/Inf forbidden), got {value!r}")
    if dec == 0:
        dec = Decimal("0")
    if not allow_negative and dec < 0:
        raise ValueError(f"{name} must be non-negative, got {dec}")
    if not allow_zero and dec == 0:
        raise ValueError(f"{name} must be strictly positive, got {dec}")
    return dec


def _q(val: Decimal, quantum: Decimal) -> Decimal:
    with localcontext() as ctx:
        ctx.prec = _DEC_PREC
        ctx.rounding = ROUND_HALF_UP
        out = val.quantize(quantum, rounding=ROUND_HALF_UP)
    return Decimal("0").quantize(quantum) if out == 0 else out


def _dec_to_json_float(val: Decimal) -> float:
    if val.is_nan() or val.is_infinite():
        raise ValueError(f"Non-finite Decimal cannot serialize to RFC-8259 JSON: {val!r}")
    num = float(val)
    if not math.isfinite(num):
        raise ValueError(f"Non-finite float conversion from Decimal: {val!r}")
    return 0.0 if num == 0.0 else num


def to_json_safe(obj: Any) -> Any:
    """Recursively normalize objects into strictly RFC-8259 JSON primitives."""
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        return _dec_to_json_float(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float forbidden in strict RFC-8259 JSON: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, str):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return to_json_safe(obj.to_dict())
    if is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: to_json_safe(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, Mapping):
        return {str(k): to_json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_safe(v) for v in obj]
    raise TypeError(f"Unsupported type for strict RFC-8259 JSON serialization: {type(obj).__name__}")


def to_strict_json(obj: Any, *, indent: Optional[int] = None) -> str:
    """Serialize to canonical RFC-8259 strict JSON (`allow_nan=False`)."""
    clean = to_json_safe(obj)
    assert_no_secrets(clean)
    if indent is None:
        return json.dumps(clean, allow_nan=False, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return json.dumps(clean, allow_nan=False, sort_keys=True, indent=indent, ensure_ascii=True)


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    encoded = to_strict_json(payload).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _strip_perp_suffixes(upper_sym: str, *, venue: str) -> str:
    s = upper_sym
    if s.startswith(("-", "_")) or s.endswith(("-", "_")):
        raise ValueError(f"INVALID_SYMBOL: malformed leading/trailing delimiter in symbol {upper_sym!r}")

    stripped_delim = False
    for suffix in _DELIMITED_SYMBOL_SUFFIXES:
        if s.endswith(suffix):
            if len(s) <= len(suffix):
                raise ValueError(f"INVALID_SYMBOL: bare suffix symbol {upper_sym!r}")
            s = s[: -len(suffix)]
            stripped_delim = True
            break

    if s.startswith(("-", "_")) or s.endswith(("-", "_")):
        raise ValueError(f"INVALID_SYMBOL: malformed delimiter in symbol {upper_sym!r}")

    # Reject repeated or stacked delimited suffixes (e.g. BTC-PERP-PERP, ETH-USD-USD, BTC-PERP-USD)
    for suffix in _DELIMITED_SYMBOL_SUFFIXES:
        if s.endswith(suffix) and len(s) > len(suffix):
            raise ValueError(
                f"INVALID_SYMBOL: repeated or stacked suffix in symbol {upper_sym!r}"
            )
    for bare_swap in ("-SWAP", "_SWAP"):
        if s.endswith(bare_swap):
            raise ValueError(
                f"INVALID_SYMBOL: repeated or malformed swap suffix in symbol {upper_sym!r}"
            )

    if venue in _CONCAT_QUOTE_VENUES:
        stripped_concat = False
        for suffix in _CONCAT_QUOTE_SUFFIXES:
            if s.endswith(suffix) and len(s) > len(suffix):
                if stripped_delim:
                    raise ValueError(
                        f"INVALID_SYMBOL: stacked quote and perp suffix in symbol {upper_sym!r}"
                    )
                s = s[: -len(suffix)]
                stripped_concat = True
                break
        if stripped_concat:
            for suffix in _CONCAT_QUOTE_SUFFIXES:
                if s.endswith(suffix) and len(s) > len(suffix):
                    raise ValueError(
                        f"INVALID_SYMBOL: repeated quote suffix in symbol {upper_sym!r}"
                    )
            for suffix in _DELIMITED_SYMBOL_SUFFIXES:
                if s.endswith(suffix) and len(s) > len(suffix):
                    raise ValueError(
                        f"INVALID_SYMBOL: stacked suffix in symbol {upper_sym!r}"
                    )
    return s


def _canonicalize_symbol_once(raw: str, *, norm_venue: str, orig_symbol: Any) -> str:
    if raw.startswith("@"):
        if norm_venue not in ("hyperliquid", "hyperliquid_builder_standard"):
            raise ValueError(
                f"INVALID_SYMBOL: spot index symbol {orig_symbol!r} is only valid on Hyperliquid venues"
            )
        rest = raw[1:]
        if not rest or any(ch in rest for ch in (":", "/", "-")):
            raise ValueError(f"INVALID_SYMBOL: malformed spot index symbol {orig_symbol!r}")
        return "@" + rest.upper()

    if ":" in raw and "/" not in raw:
        if norm_venue not in ("hyperliquid", "hyperliquid_builder_standard"):
            raise ValueError(
                f"INVALID_SYMBOL: builder-prefixed symbol {orig_symbol!r} is not supported on venue {norm_venue!r}"
            )
        prefix, asset = raw.split(":", 1)
        if not prefix or not asset or ":" in asset:
            raise ValueError(f"INVALID_SYMBOL: malformed builder symbol {orig_symbol!r}")
        base_canon = _strip_perp_suffixes(asset.upper(), venue=norm_venue)
        if not base_canon:
            raise ValueError(f"INVALID_SYMBOL: empty base asset in builder symbol {orig_symbol!r}")
        return f"{prefix.lower()}:{base_canon}"

    upper = raw.upper()
    if "/" in upper:
        if ":" in upper:
            pair, settle = upper.split(":", 1)
            if not settle or ":" in settle or "/" in settle:
                raise ValueError(f"INVALID_SYMBOL: malformed unified swap symbol {orig_symbol!r}")
        else:
            pair, settle = upper, None
        base, quote = pair.split("/", 1)
        if not base or not quote or "/" in quote:
            raise ValueError(f"INVALID_SYMBOL: malformed slash pair symbol {orig_symbol!r}")
        if quote in _QUOTE_CURRENCIES:
            if settle is not None and settle not in _QUOTE_CURRENCIES and settle != base:
                raise ValueError(
                    f"INVALID_SYMBOL: unsupported settlement {settle!r} in symbol {orig_symbol!r}"
                )
            base_clean = _strip_perp_suffixes(base, venue=norm_venue)
            if base_clean != base:
                raise ValueError(
                    f"INVALID_SYMBOL: stacked perp suffix in unified pair symbol {orig_symbol!r}"
                )
            return base_clean
        if settle is not None:
            raise ValueError(
                f"INVALID_SYMBOL: unsupported non-USD quoted swap symbol {orig_symbol!r}"
            )
        if ":" in base or ":" in quote:
            raise ValueError(
                f"INVALID_SYMBOL: malformed non-USD slash pair symbol {orig_symbol!r}"
            )
        base_clean = _strip_perp_suffixes(base, venue=norm_venue)
        quote_clean = _strip_perp_suffixes(quote, venue=norm_venue)
        if not base_clean or not quote_clean or base_clean != base or quote_clean != quote:
            raise ValueError(
                f"INVALID_SYMBOL: stacked or unsupported suffix in non-USD slash pair symbol {orig_symbol!r}"
            )
        return f"{base_clean}/{quote_clean}"

    canon = _strip_perp_suffixes(upper, venue=norm_venue)
    if not canon:
        raise ValueError(f"INVALID_SYMBOL: symbol {orig_symbol!r} canonicalized to empty string")
    return canon


def canonicalize_symbol(symbol: Any, *, venue: str = "hyperliquid") -> str:
    """Apply strict idempotent venue-supported symbol canonicalization before identity checks.

    - Preserves Hyperliquid spot index symbols (`@107`) and HIP-3 builder prefixes
      (`xyz:NVDA` with lowercase builder namespace + uppercase base asset).
    - Normalizes CCXT unified swaps (`BTC/USDC:USDC`, `BTC/USD:BTC`), delimited perp/swap
      suffixes (`BTC-PERP`, `BTC-USDT-SWAP`, `BTC-PERPETUAL`), and Binance/Bybit
      concatenated quote symbols (`BTCUSDT`, `BTCUSDC`) to canonical base identity.
    - Rejects repeated/stacked/malformed suffixes (`BTC-PERP-PERP`, `ETH-USD-USD`, etc.)
      and enforces strict idempotence (`canon(canon(s)) == canon(s)`).
    - Fails closed (`ValueError`) on unsupported venues, malformed symbols, or whitespace.
    """
    norm_venue = _require_non_empty_str(venue, "venue").lower()
    if norm_venue not in SUPPORTED_VENUES:
        raise ValueError(
            f"UNSUPPORTED_VENUE: {venue!r} not in supported venues {sorted(SUPPORTED_VENUES)}"
        )
    raw = _require_non_empty_str(symbol, "symbol")
    if any(ch.isspace() for ch in raw):
        raise ValueError(f"INVALID_SYMBOL: internal whitespace forbidden in symbol {symbol!r}")

    canon = _canonicalize_symbol_once(raw, norm_venue=norm_venue, orig_symbol=symbol)
    re_canon = _canonicalize_symbol_once(canon, norm_venue=norm_venue, orig_symbol=symbol)
    if re_canon != canon:
        raise ValueError(
            f"INVALID_SYMBOL: non-idempotent symbol {symbol!r} ({canon!r} -> {re_canon!r})"
        )
    return canon


def derive_logical_order_id(
    *,
    book_id: str,
    cycle_tag: str,
    symbol: str,
    side: str,
    notional_usd: Decimal,
    intent: str,
    leg_id: str = "",
    venue: str = "hyperliquid",
) -> str:
    """Derive a leader- and epoch-independent logical order identity (`0x` + 32 hex).

    Strictly decoupled from `runner_id` and `fencing_token` so leader failover
    and fencing-epoch increments always resolve to the exact same logical order ID.
    """
    norm_book = _require_non_empty_str(book_id, "book_id")
    norm_cycle = _require_non_empty_str(cycle_tag, "cycle_tag")
    norm_sym = canonicalize_symbol(symbol, venue=venue)
    norm_side = _require_non_empty_str(side, "side").upper()
    if norm_side not in VALID_SIDES:
        raise ValueError(f"side must be one of {sorted(VALID_SIDES)}, got {side!r}")
    norm_intent = _require_non_empty_str(intent, "intent").upper()
    if norm_intent not in VALID_INTENTS:
        raise ValueError(f"intent must be one of {sorted(VALID_INTENTS)}, got {intent!r}")
    if not isinstance(leg_id, str):
        raise ValueError(f"leg_id must be str, got {type(leg_id).__name__}")
    norm_leg = leg_id.strip()
    dec_notional = _q(_to_decimal(notional_usd, "notional_usd"), _USD_Q)
    material = f"{norm_book}|{norm_cycle}|{norm_leg}|{norm_sym}|{norm_side}|{dec_notional}|{norm_intent}"
    return "0x" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def derive_cloid(
    runner_id: str,
    fencing_token: int,
    symbol: str,
    side: str,
    notional_usd: Decimal,
    intent: str,
    cycle_tag: str,
    *,
    book_id: str = "default",
    leg_id: str = "",
    venue: str = "hyperliquid",
) -> str:
    """Derive a deterministic 34-char Hyperliquid-style cloid (`0x` + 32 hex).

    Decoupled from `runner_id` and `fencing_token`: bound strictly to the stable
    logical order identity so leader failover never mints a fresh cloid for an
    identical logical order.
    """
    _require_non_empty_str(runner_id, "runner_id")
    _require_int(fencing_token, "fencing_token")
    return derive_logical_order_id(
        book_id=book_id,
        cycle_tag=cycle_tag,
        symbol=symbol,
        side=side,
        notional_usd=notional_usd,
        intent=intent,
        leg_id=leg_id,
        venue=venue,
    )


# ---------------------------------------------------------------------------
# Component 1: Signing-Boundary Leader-Lease Fencing Gate
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FencedLease:
    """Immutable snapshot of a monotonic leader lease enforced at the signing boundary."""

    leader_id: str
    fencing_token: int
    issued_at_ms: int
    lease_expiry_ms: int
    clock_skew_guard_ms: int
    safe_until_ms: int
    status: str  # "ACTIVE" | "REVOKED"
    renewal_count: int = 0
    revoked_at_ms: Optional[int] = None
    reason: str = "LEASE_GRANTED"

    def __post_init__(self) -> None:
        _require_non_empty_str(self.leader_id, "leader_id")
        _require_int(self.fencing_token, "fencing_token", min_value=1)
        _require_int(self.issued_at_ms, "issued_at_ms", min_value=0)
        _require_int(self.lease_expiry_ms, "lease_expiry_ms", min_value=1)
        _require_int(self.clock_skew_guard_ms, "clock_skew_guard_ms", min_value=0)
        _require_int(self.safe_until_ms, "safe_until_ms", min_value=0)
        _require_int(self.renewal_count, "renewal_count", min_value=0)
        if self.lease_expiry_ms <= self.issued_at_ms + self.clock_skew_guard_ms:
            raise ValueError(
                f"lease_expiry_ms ({self.lease_expiry_ms}) must exceed "
                f"issued_at_ms + clock_skew_guard_ms ({self.issued_at_ms + self.clock_skew_guard_ms})"
            )
        if self.safe_until_ms != self.lease_expiry_ms - self.clock_skew_guard_ms:
            raise ValueError("safe_until_ms must equal lease_expiry_ms - clock_skew_guard_ms")
        if self.status not in ("ACTIVE", "REVOKED"):
            raise ValueError(f"Unsupported lease status: {self.status!r}")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "leader_id": self.leader_id,
            "fencing_token": self.fencing_token,
            "issued_at_ms": self.issued_at_ms,
            "lease_expiry_ms": self.lease_expiry_ms,
            "clock_skew_guard_ms": self.clock_skew_guard_ms,
            "safe_until_ms": self.safe_until_ms,
            "status": self.status,
            "renewal_count": self.renewal_count,
            "revoked_at_ms": self.revoked_at_ms,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class FencedOrderRequest:
    """Order submission request presented to the signing-boundary fencing gate."""

    runner_id: str
    fencing_token: int
    symbol: str
    side: str
    notional_usd: Decimal
    intent: str = "OPEN"
    is_reduction: bool = False
    cloid: Optional[str] = None
    cycle_tag: str = "paper-cycle"
    book_id: str = "default"
    leg_id: str = ""
    logical_order_id: Optional[str] = None
    venue: str = "hyperliquid"

    def __post_init__(self) -> None:
        norm_runner = _require_non_empty_str(self.runner_id, "runner_id")
        _require_int(self.fencing_token, "fencing_token")
        norm_venue = _require_non_empty_str(self.venue, "venue").lower()
        if norm_venue not in SUPPORTED_VENUES:
            raise ValueError(f"UNSUPPORTED_VENUE: {self.venue!r}")
        norm_symbol = canonicalize_symbol(self.symbol, venue=norm_venue)
        norm_side = _require_non_empty_str(self.side, "side").upper()
        if norm_side not in VALID_SIDES:
            raise ValueError(f"side must be one of {sorted(VALID_SIDES)}, got {self.side!r}")
        norm_intent = _require_non_empty_str(self.intent, "intent").upper()
        if norm_intent not in VALID_INTENTS:
            raise ValueError(f"intent must be one of {sorted(VALID_INTENTS)}, got {self.intent!r}")
        if not isinstance(self.is_reduction, bool):
            raise ValueError(f"is_reduction must be bool, got {type(self.is_reduction).__name__}")
        dec_notional = _q(_to_decimal(self.notional_usd, "notional_usd"), _USD_Q)
        norm_cycle = _require_non_empty_str(self.cycle_tag, "cycle_tag")
        norm_book = _require_non_empty_str(self.book_id, "book_id")
        if not isinstance(self.leg_id, str):
            raise ValueError(f"leg_id must be str, got {type(self.leg_id).__name__}")
        norm_leg = self.leg_id.strip()

        derived_logical_id = derive_logical_order_id(
            book_id=norm_book,
            cycle_tag=norm_cycle,
            symbol=norm_symbol,
            side=norm_side,
            notional_usd=dec_notional,
            intent=norm_intent,
            leg_id=norm_leg,
            venue=norm_venue,
        )
        if self.logical_order_id is not None:
            norm_logical_id = _require_non_empty_str(self.logical_order_id, "logical_order_id")
        else:
            norm_logical_id = derived_logical_id

        if self.cloid is not None:
            norm_cloid = _require_non_empty_str(self.cloid, "cloid")
        else:
            norm_cloid = derived_logical_id

        effective_reduction = self.is_reduction or (norm_intent in REDUCTION_INTENTS)

        object.__setattr__(self, "runner_id", norm_runner)
        object.__setattr__(self, "venue", norm_venue)
        object.__setattr__(self, "symbol", norm_symbol)
        object.__setattr__(self, "side", norm_side)
        object.__setattr__(self, "notional_usd", dec_notional)
        object.__setattr__(self, "intent", norm_intent)
        object.__setattr__(self, "is_reduction", effective_reduction)
        object.__setattr__(self, "cloid", norm_cloid)
        object.__setattr__(self, "cycle_tag", norm_cycle)
        object.__setattr__(self, "book_id", norm_book)
        object.__setattr__(self, "leg_id", norm_leg)
        object.__setattr__(self, "logical_order_id", norm_logical_id)

    @property
    def canonical_logical_order_id(self) -> str:
        """Authoritative leader-/epoch-independent logical intent key derived from canonical fields."""
        return derive_logical_order_id(
            book_id=self.book_id,
            cycle_tag=self.cycle_tag,
            symbol=canonicalize_symbol(self.symbol, venue=self.venue),
            side=self.side,
            notional_usd=self.notional_usd,
            intent=self.intent,
            leg_id=self.leg_id,
            venue=self.venue,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "runner_id": self.runner_id,
            "fencing_token": self.fencing_token,
            "venue": self.venue,
            "book_id": self.book_id,
            "leg_id": self.leg_id,
            "logical_order_id": self.logical_order_id,
            "symbol": self.symbol,
            "side": self.side,
            "notional_usd": _dec_to_json_float(self.notional_usd),
            "notional_usd_exact": str(self.notional_usd),
            "intent": self.intent,
            "is_reduction": self.is_reduction,
            "cloid": self.cloid,
            "cycle_tag": self.cycle_tag,
        }


@dataclass(frozen=True)
class LogicalIntentJournalEntry:
    """Replicated intent journal entry keyed by leader-/epoch-independent logical_order_id."""

    logical_order_id: str
    cloid: str
    book_id: str
    cycle_tag: str
    leg_id: str
    symbol: str
    side: str
    notional_usd: Decimal
    intent: str
    is_reduction: bool
    leader_id: str
    fencing_token: int
    status: str  # "UNCERTAIN" | "ACCEPTED" | "RECONCILED_NOT_SENT" | "RECONCILED_FILLED_OR_OPEN"
    recorded_at_ms: int
    updated_at_ms: int
    attempt_count: int = 1
    reconciliation_ref: Optional[str] = None
    reason: str = ""
    entry_sha256: str = GENESIS_RECEIPT_HASH

    def __post_init__(self) -> None:
        _require_non_empty_str(self.logical_order_id, "logical_order_id")
        _require_non_empty_str(self.cloid, "cloid")
        _require_non_empty_str(self.book_id, "book_id")
        _require_non_empty_str(self.cycle_tag, "cycle_tag")
        if not isinstance(self.leg_id, str):
            raise ValueError("leg_id must be str")
        _require_non_empty_str(self.symbol, "symbol")
        _require_non_empty_str(self.side, "side")
        dec_notional = _q(_to_decimal(self.notional_usd, "notional_usd"), _USD_Q)
        object.__setattr__(self, "notional_usd", dec_notional)
        _require_non_empty_str(self.intent, "intent")
        if not isinstance(self.is_reduction, bool):
            raise ValueError("is_reduction must be bool")
        _require_non_empty_str(self.leader_id, "leader_id")
        _require_int(self.fencing_token, "fencing_token", min_value=1)
        if self.status not in VALID_JOURNAL_STATUSES:
            raise ValueError(
                f"status must be one of {sorted(VALID_JOURNAL_STATUSES)}, got {self.status!r}"
            )
        _require_int(self.recorded_at_ms, "recorded_at_ms", min_value=0)
        _require_int(self.updated_at_ms, "updated_at_ms", min_value=0)
        _require_int(self.attempt_count, "attempt_count", min_value=1)
        if self.reconciliation_ref is not None:
            _require_non_empty_str(self.reconciliation_ref, "reconciliation_ref")
        digest = _sha256_canonical(self.body_for_hash())
        if self.entry_sha256 == GENESIS_RECEIPT_HASH:
            object.__setattr__(self, "entry_sha256", digest)
        elif self.entry_sha256 != digest:
            raise ValueError("LogicalIntentJournalEntry entry_sha256 integrity mismatch")

    def body_for_hash(self) -> Dict[str, Any]:
        return {
            "logical_order_id": self.logical_order_id,
            "cloid": self.cloid,
            "book_id": self.book_id,
            "cycle_tag": self.cycle_tag,
            "leg_id": self.leg_id,
            "symbol": self.symbol,
            "side": self.side,
            "notional_usd_exact": str(self.notional_usd),
            "intent": self.intent,
            "is_reduction": self.is_reduction,
            "leader_id": self.leader_id,
            "fencing_token": self.fencing_token,
            "status": self.status,
            "recorded_at_ms": self.recorded_at_ms,
            "updated_at_ms": self.updated_at_ms,
            "attempt_count": self.attempt_count,
            "reconciliation_ref": self.reconciliation_ref,
            "reason": self.reason,
        }

    def to_dict(self) -> Dict[str, Any]:
        out = self.body_for_hash()
        out["notional_usd"] = _dec_to_json_float(self.notional_usd)
        out["entry_sha256"] = self.entry_sha256
        return out


class SharedIntentJournal:
    """Replicated logical order intent journal carried across primary -> standby failover.

    Persists both ACCEPTED and UNCERTAIN logical order identities so a promoted standby
    at a higher fencing epoch deterministically deduplicates accepted orders and blocks
    unreconciled retries of uncertain orders.
    """

    def __init__(
        self,
        initial_entries: Optional[Sequence[LogicalIntentJournalEntry]] = None,
    ) -> None:
        self._entries: Dict[str, LogicalIntentJournalEntry] = {}
        self._cloid_index: Dict[str, str] = {}
        self._canonical_index: Dict[str, List[str]] = {}
        self._unindexed_quarantine_ids: Set[str] = set()
        if initial_entries is not None:
            for entry in initial_entries:
                self.upsert(entry)

    @staticmethod
    def _derive_candidate_canonical_ids(entry: LogicalIntentJournalEntry) -> Tuple[str, ...]:
        """Derive all valid canonical logical_order_ids across supported venues for an entry."""
        out: List[str] = []
        for venue_name in sorted(SUPPORTED_VENUES):
            try:
                canon_sym = canonicalize_symbol(entry.symbol, venue=venue_name)
                clid = derive_logical_order_id(
                    book_id=entry.book_id,
                    cycle_tag=entry.cycle_tag,
                    symbol=canon_sym,
                    side=entry.side,
                    notional_usd=entry.notional_usd,
                    intent=entry.intent,
                    leg_id=entry.leg_id,
                    venue=venue_name,
                )
            except ValueError:
                continue
            if clid not in out:
                out.append(clid)
        return tuple(out)

    def upsert(self, entry: LogicalIntentJournalEntry) -> LogicalIntentJournalEntry:
        if not isinstance(entry, LogicalIntentJournalEntry):
            raise TypeError(
                f"Expected LogicalIntentJournalEntry, got {type(entry).__name__}"
            )
        assert_no_secrets(entry)
        expected_hash = _sha256_canonical(entry.body_for_hash())
        if entry.entry_sha256 != expected_hash:
            raise ValueError("Refused tampered LogicalIntentJournalEntry")
        prev_owner = self._cloid_index.get(entry.cloid)
        if prev_owner is not None and prev_owner != entry.logical_order_id:
            raise ValueError(
                f"cloid {entry.cloid!r} already bound to logical_order_id {prev_owner!r}"
            )
        self._entries[entry.logical_order_id] = entry
        self._cloid_index[entry.cloid] = entry.logical_order_id

        canon_ids = self._derive_candidate_canonical_ids(entry)
        if not canon_ids:
            if entry.status in ("UNCERTAIN", "ACCEPTED"):
                self._unindexed_quarantine_ids.add(entry.logical_order_id)
            else:
                self._unindexed_quarantine_ids.discard(entry.logical_order_id)
        else:
            self._unindexed_quarantine_ids.discard(entry.logical_order_id)
            for clid in canon_ids:
                bucket = self._canonical_index.setdefault(clid, [])
                if entry.logical_order_id not in bucket:
                    bucket.append(entry.logical_order_id)
        return entry

    def get(self, logical_order_id: str) -> Optional[LogicalIntentJournalEntry]:
        return self._entries.get(_require_non_empty_str(logical_order_id, "logical_order_id"))

    def get_by_canonical(self, canonical_lid: str) -> Tuple[LogicalIntentJournalEntry, ...]:
        """Return every stored journal entry matching `canonical_lid` (including legacy IDs)."""
        key = _require_non_empty_str(canonical_lid, "canonical_lid")
        ids = self._canonical_index.get(key, ())
        out: List[LogicalIntentJournalEntry] = []
        seen: Set[str] = set()
        direct = self._entries.get(key)
        if direct is not None:
            out.append(direct)
            seen.add(key)
        for lid in ids:
            if lid not in seen and lid in self._entries:
                out.append(self._entries[lid])
                seen.add(lid)
        return tuple(out)

    def unresolved_quarantined_entries(self) -> Tuple[LogicalIntentJournalEntry, ...]:
        """Return imported entries with uncanonicalizable/ambiguous identities still active."""
        return tuple(
            self._entries[lid]
            for lid in sorted(self._unindexed_quarantine_ids)
            if lid in self._entries and self._entries[lid].status in ("UNCERTAIN", "ACCEPTED")
        )

    def get_by_cloid(self, cloid: str) -> Optional[LogicalIntentJournalEntry]:
        lid = self._cloid_index.get(_require_non_empty_str(cloid, "cloid"))
        return self._entries.get(lid) if lid is not None else None

    def entries(self) -> Tuple[LogicalIntentJournalEntry, ...]:
        return tuple(self._entries[k] for k in sorted(self._entries.keys()))

    def export_snapshot(self) -> Tuple[LogicalIntentJournalEntry, ...]:
        return self.entries()

    @classmethod
    def from_snapshot(
        cls, entries: Sequence[LogicalIntentJournalEntry]
    ) -> "SharedIntentJournal":
        return cls(initial_entries=entries)

    def __len__(self) -> int:
        return len(self._entries)


@dataclass(frozen=True)
class BoundaryAuditReceipt:
    """Tamper-evident hash-chained audit receipt for every boundary decision."""

    seq: int
    event_type: str
    accepted: bool
    status: str
    reason: str
    runner_id: str
    order_fencing_token: int
    active_fencing_token: int
    active_leader_id: Optional[str]
    now_ms: int
    lease_expiry_ms: Optional[int]
    cloid: str
    symbol: str
    side: str
    notional_usd: Decimal
    intent: str
    is_reduction: bool
    halted_at_decision: bool
    bypassed_halt_for_reduction: bool
    execution_mode: str
    live_order_capable: bool
    prev_receipt_sha256: str
    receipt_sha256: str
    logical_order_id: str = ""

    def body_for_hash(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "event_type": self.event_type,
            "accepted": self.accepted,
            "status": self.status,
            "reason": self.reason,
            "runner_id": self.runner_id,
            "order_fencing_token": self.order_fencing_token,
            "active_fencing_token": self.active_fencing_token,
            "active_leader_id": self.active_leader_id,
            "now_ms": self.now_ms,
            "lease_expiry_ms": self.lease_expiry_ms,
            "cloid": self.cloid,
            "logical_order_id": self.logical_order_id,
            "symbol": self.symbol,
            "side": self.side,
            "notional_usd_exact": str(self.notional_usd),
            "intent": self.intent,
            "is_reduction": self.is_reduction,
            "halted_at_decision": self.halted_at_decision,
            "bypassed_halt_for_reduction": self.bypassed_halt_for_reduction,
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
            "prev_receipt_sha256": self.prev_receipt_sha256,
        }

    def to_dict(self) -> Dict[str, Any]:
        payload = self.body_for_hash()
        payload["notional_usd"] = _dec_to_json_float(self.notional_usd)
        payload["receipt_sha256"] = self.receipt_sha256
        return payload


@dataclass(frozen=True)
class PartitionDrillReport:
    """Deterministic verification report from a primary/standby network partition drill."""

    primary_id: str
    standby_id: str
    primary_initial_token: int
    standby_promoted_token: int
    pre_partition_primary_accepted: int
    stale_leader_attempted_orders: int
    stale_leader_accepted_orders: int
    stale_leader_rejected_orders: int
    stale_leader_rejection_rate_pct: Decimal
    dual_writer_split_brain_orders: int
    standby_opening_accepted: int
    standby_halt_blocked_opening: int
    standby_emergency_flatten_accepted: int
    duplicate_cloid_rejected: int
    total_audit_receipts: int
    audit_chain_valid: bool
    audit_chain_status: str
    audit_chain_head_sha256: str
    rejection_reason_counts: Mapping[str, int]
    drill_passed: bool
    failover_duplicate_logical_order_rejected: int = 0
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    def to_dict(self) -> Dict[str, Any]:
        return {
            "primary_id": self.primary_id,
            "standby_id": self.standby_id,
            "primary_initial_token": self.primary_initial_token,
            "standby_promoted_token": self.standby_promoted_token,
            "pre_partition_primary_accepted": self.pre_partition_primary_accepted,
            "stale_leader_attempted_orders": self.stale_leader_attempted_orders,
            "stale_leader_accepted_orders": self.stale_leader_accepted_orders,
            "stale_leader_rejected_orders": self.stale_leader_rejected_orders,
            "stale_leader_rejection_rate_pct": _dec_to_json_float(self.stale_leader_rejection_rate_pct),
            "stale_leader_rejection_rate_pct_exact": str(self.stale_leader_rejection_rate_pct),
            "dual_writer_split_brain_orders": self.dual_writer_split_brain_orders,
            "standby_opening_accepted": self.standby_opening_accepted,
            "standby_halt_blocked_opening": self.standby_halt_blocked_opening,
            "standby_emergency_flatten_accepted": self.standby_emergency_flatten_accepted,
            "duplicate_cloid_rejected": self.duplicate_cloid_rejected,
            "failover_duplicate_logical_order_rejected": self.failover_duplicate_logical_order_rejected,
            "total_audit_receipts": self.total_audit_receipts,
            "audit_chain_valid": self.audit_chain_valid,
            "audit_chain_status": self.audit_chain_status,
            "audit_chain_head_sha256": self.audit_chain_head_sha256,
            "rejection_reason_counts": dict(sorted(self.rejection_reason_counts.items())),
            "drill_passed": self.drill_passed,
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
            "fee_schedule_verified": self.fee_schedule_verified,
        }


class FencedExecutionBoundary:
    """Signing-boundary monotonic leader-lease fencing gate (PAPER_SHADOW_ONLY).

    Enforces single-writer execution safety across network partitions:
      - Monotonic `fencing_token` (never decreases or reuses retired epochs).
      - Unexpired lease (`lease_expiry_ms > now_ms` plus optional clock-skew dead-band).
      - Exact `runner_id == active_lease.leader_id` match.
      - Leader- and epoch-independent logical order identity (`logical_order_id`)
        persisted in a replicated `SharedIntentJournal` across failover, rejecting
        duplicate logical orders and blocking unreconciled retries of uncertain intents.
      - Unblockable emergency `HALT` / `FLATTEN` reductions exclusively for the
        currently fenced active leader.
      - Tamper-evident SHA-256 hash-chained audit receipts for every decision.
    """

    def __init__(
        self,
        *,
        clock_skew_guard_ms: int = 0,
        intent_journal: Optional[Union[SharedIntentJournal, Sequence[LogicalIntentJournalEntry]]] = None,
        live: bool = False,
    ) -> None:
        _guard_paper_only(live)
        self._clock_skew_guard_ms: int = _require_int(clock_skew_guard_ms, "clock_skew_guard_ms", min_value=0)
        self._active_lease: Optional[FencedLease] = None
        self._highest_fencing_token: int = 0
        self._last_observed_now_ms: int = 0
        self._halted: bool = False
        if intent_journal is None:
            self._intent_journal: SharedIntentJournal = SharedIntentJournal()
        elif isinstance(intent_journal, SharedIntentJournal):
            self._intent_journal = intent_journal
        else:
            self._intent_journal = SharedIntentJournal(initial_entries=intent_journal)
        self._accepted_cloids: Set[str] = {
            e.cloid
            for e in self._intent_journal.entries()
            if e.status in ("ACCEPTED", "RECONCILED_FILLED_OR_OPEN")
        }
        self._receipts: List[BoundaryAuditReceipt] = []
        self._head_hash: str = GENESIS_RECEIPT_HASH

    @property
    def intent_journal(self) -> SharedIntentJournal:
        return self._intent_journal

    def export_intent_journal(self) -> Tuple[LogicalIntentJournalEntry, ...]:
        """Export an immutable tamper-evident snapshot of the shared logical intent journal."""
        return self._intent_journal.export_snapshot()

    @property
    def execution_mode(self) -> str:
        return EXECUTION_MODE

    @property
    def live_order_capable(self) -> bool:
        return LIVE_ORDER_CAPABLE

    @property
    def active_lease(self) -> Optional[FencedLease]:
        return self._active_lease

    @property
    def highest_fencing_token(self) -> int:
        return self._highest_fencing_token

    @property
    def last_observed_now_ms(self) -> int:
        return self._last_observed_now_ms

    @property
    def halted(self) -> bool:
        return self._halted

    @property
    def clock_skew_guard_ms(self) -> int:
        return self._clock_skew_guard_ms

    def audit_receipts(self) -> Tuple[BoundaryAuditReceipt, ...]:
        """Return an immutable snapshot of the hash-chained audit receipts."""
        return tuple(self._receipts)

    def _append_receipt(
        self,
        *,
        event_type: str,
        accepted: bool,
        status: str,
        reason: str,
        runner_id: str,
        order_fencing_token: int,
        now_ms: int,
        cloid: str,
        symbol: str,
        side: str,
        notional_usd: Decimal,
        intent: str,
        is_reduction: bool,
        bypassed_halt_for_reduction: bool = False,
        logical_order_id: str = "",
    ) -> BoundaryAuditReceipt:
        seq = len(self._receipts) + 1
        active_tok = self._highest_fencing_token
        active_leader = self._active_lease.leader_id if self._active_lease is not None else None
        lease_exp = self._active_lease.lease_expiry_ms if self._active_lease is not None else None
        dec_notional = _q(notional_usd, _USD_Q)

        draft = BoundaryAuditReceipt(
            seq=seq,
            event_type=event_type,
            accepted=accepted,
            status=status,
            reason=reason,
            runner_id=runner_id,
            order_fencing_token=order_fencing_token,
            active_fencing_token=active_tok,
            active_leader_id=active_leader,
            now_ms=now_ms,
            lease_expiry_ms=lease_exp,
            cloid=cloid,
            symbol=symbol,
            side=side,
            notional_usd=dec_notional,
            intent=intent,
            is_reduction=is_reduction,
            halted_at_decision=self._halted,
            bypassed_halt_for_reduction=bypassed_halt_for_reduction,
            execution_mode=EXECUTION_MODE,
            live_order_capable=LIVE_ORDER_CAPABLE,
            prev_receipt_sha256=self._head_hash,
            receipt_sha256=GENESIS_RECEIPT_HASH,
            logical_order_id=logical_order_id,
        )
        digest = _sha256_canonical(draft.body_for_hash())
        finalized = BoundaryAuditReceipt(
            seq=draft.seq,
            event_type=draft.event_type,
            accepted=draft.accepted,
            status=draft.status,
            reason=draft.reason,
            runner_id=draft.runner_id,
            order_fencing_token=draft.order_fencing_token,
            active_fencing_token=draft.active_fencing_token,
            active_leader_id=draft.active_leader_id,
            now_ms=draft.now_ms,
            lease_expiry_ms=draft.lease_expiry_ms,
            cloid=draft.cloid,
            symbol=draft.symbol,
            side=draft.side,
            notional_usd=draft.notional_usd,
            intent=draft.intent,
            is_reduction=draft.is_reduction,
            halted_at_decision=draft.halted_at_decision,
            bypassed_halt_for_reduction=draft.bypassed_halt_for_reduction,
            execution_mode=draft.execution_mode,
            live_order_capable=draft.live_order_capable,
            prev_receipt_sha256=draft.prev_receipt_sha256,
            receipt_sha256=digest,
            logical_order_id=draft.logical_order_id,
        )
        self._receipts.append(finalized)
        self._head_hash = digest
        return finalized

    def grant_lease(
        self,
        *,
        leader_id: str,
        fencing_token: int,
        issued_at_ms: int,
        lease_expiry_ms: int,
        reason: str = "LEASE_GRANTED",
        live: bool = False,
    ) -> FencedLease:
        """Install a new strictly-higher monotonic leader lease at the signing boundary.

        Enforces:
          - Strict token monotonicity (`fencing_token > highest_fencing_token`).
          - Monotonic boundary clock (`issued_at_ms >= last_observed_now_ms`).
          - Mutual exclusion: cannot displace an ACTIVE unexpired lease until it
            either expires (`issued_at_ms >= active.lease_expiry_ms`) or is revoked.
        """
        _guard_paper_only(live)
        norm_leader = _require_non_empty_str(leader_id, "leader_id")
        tok = _require_int(fencing_token, "fencing_token")
        issued = _require_int(issued_at_ms, "issued_at_ms", min_value=0)
        expiry = _require_int(lease_expiry_ms, "lease_expiry_ms", min_value=1)
        norm_reason = _require_non_empty_str(reason, "reason")

        if tok <= self._highest_fencing_token:
            raise ValueError(
                f"NON_MONOTONIC_FENCING_TOKEN: requested token {tok} must be strictly > "
                f"highest seen token {self._highest_fencing_token}"
            )
        if issued < self._last_observed_now_ms:
            raise ValueError(
                f"CLOCK_REGRESSION_DETECTED: issued_at_ms ({issued}) < "
                f"last_observed_now_ms ({self._last_observed_now_ms})"
            )
        if expiry <= issued + self._clock_skew_guard_ms:
            raise ValueError(
                f"INVALID_LEASE_WINDOW: lease_expiry_ms ({expiry}) must exceed "
                f"issued_at_ms + clock_skew_guard_ms ({issued + self._clock_skew_guard_ms})"
            )
        if (
            self._active_lease is not None
            and self._active_lease.status == "ACTIVE"
            and issued < self._active_lease.lease_expiry_ms
        ):
            raise ValueError(
                f"LEASE_HELD_BY_ACTIVE_LEADER: active leader {self._active_lease.leader_id!r} "
                f"(token={self._active_lease.fencing_token}) does not expire until "
                f"{self._active_lease.lease_expiry_ms} (> {issued})"
            )

        lease = FencedLease(
            leader_id=norm_leader,
            fencing_token=tok,
            issued_at_ms=issued,
            lease_expiry_ms=expiry,
            clock_skew_guard_ms=self._clock_skew_guard_ms,
            safe_until_ms=expiry - self._clock_skew_guard_ms,
            status="ACTIVE",
            renewal_count=0,
            revoked_at_ms=None,
            reason=norm_reason,
        )
        self._active_lease = lease
        self._highest_fencing_token = tok
        self._last_observed_now_ms = max(self._last_observed_now_ms, issued)

        self._append_receipt(
            event_type="LEASE_GRANT",
            accepted=True,
            status="LEASE_ACTIVE",
            reason=norm_reason,
            runner_id=norm_leader,
            order_fencing_token=tok,
            now_ms=issued,
            cloid=f"lease-grant-{tok}",
            symbol="CONTROL",
            side="NONE",
            notional_usd=Decimal("0.00"),
            intent="CONTROL",
            is_reduction=False,
        )
        return lease

    def renew_lease(
        self,
        *,
        leader_id: str,
        fencing_token: int,
        now_ms: int,
        new_expiry_ms: int,
        live: bool = False,
    ) -> FencedLease:
        """Extend the active leader's lease expiry while preserving its fencing token."""
        _guard_paper_only(live)
        norm_leader = _require_non_empty_str(leader_id, "leader_id")
        tok = _require_int(fencing_token, "fencing_token", min_value=1)
        now = _require_int(now_ms, "now_ms", min_value=0)
        new_exp = _require_int(new_expiry_ms, "new_expiry_ms", min_value=1)

        if now < self._last_observed_now_ms:
            raise ValueError(
                f"CLOCK_REGRESSION_DETECTED: now_ms ({now}) < last_observed_now_ms ({self._last_observed_now_ms})"
            )
        cur = self._active_lease
        if cur is None or cur.status != "ACTIVE":
            raise ValueError("NO_ACTIVE_LEASE: cannot renew without an ACTIVE lease")
        if tok != cur.fencing_token:
            raise ValueError(f"FENCING_TOKEN_STALE: cannot renew token {tok} while active is {cur.fencing_token}")
        if norm_leader != cur.leader_id:
            raise ValueError(f"RUNNER_ID_MISMATCH: {norm_leader!r} != active leader {cur.leader_id!r}")
        if now >= cur.lease_expiry_ms:
            raise ValueError(f"LEASE_EXPIRED: lease expired at {cur.lease_expiry_ms} <= {now}")
        if new_exp <= max(cur.lease_expiry_ms, now + self._clock_skew_guard_ms):
            raise ValueError("INVALID_LEASE_WINDOW: new_expiry_ms must strictly extend current lease_expiry_ms")

        renewed = FencedLease(
            leader_id=cur.leader_id,
            fencing_token=cur.fencing_token,
            issued_at_ms=cur.issued_at_ms,
            lease_expiry_ms=new_exp,
            clock_skew_guard_ms=self._clock_skew_guard_ms,
            safe_until_ms=new_exp - self._clock_skew_guard_ms,
            status="ACTIVE",
            renewal_count=cur.renewal_count + 1,
            revoked_at_ms=None,
            reason="LEASE_RENEWED",
        )
        self._active_lease = renewed
        self._last_observed_now_ms = max(self._last_observed_now_ms, now)

        self._append_receipt(
            event_type="LEASE_RENEW",
            accepted=True,
            status="LEASE_ACTIVE",
            reason="LEASE_RENEWED",
            runner_id=renewed.leader_id,
            order_fencing_token=renewed.fencing_token,
            now_ms=now,
            cloid=f"lease-renew-{renewed.fencing_token}-{renewed.renewal_count}",
            symbol="CONTROL",
            side="NONE",
            notional_usd=Decimal("0.00"),
            intent="CONTROL",
            is_reduction=False,
        )
        return renewed

    def revoke_lease(
        self,
        *,
        now_ms: int,
        reason: str = "LEASE_REVOKED",
        expected_token: Optional[int] = None,
        live: bool = False,
    ) -> FencedLease:
        """Explicitly revoke the active lease, retiring its fencing token permanently."""
        _guard_paper_only(live)
        now = _require_int(now_ms, "now_ms", min_value=0)
        norm_reason = _require_non_empty_str(reason, "reason")
        if now < self._last_observed_now_ms:
            raise ValueError(
                f"CLOCK_REGRESSION_DETECTED: now_ms ({now}) < last_observed_now_ms ({self._last_observed_now_ms})"
            )
        cur = self._active_lease
        if cur is None or cur.status != "ACTIVE":
            raise ValueError("NO_ACTIVE_LEASE: no ACTIVE lease to revoke")
        if expected_token is not None:
            exp_tok = _require_int(expected_token, "expected_token", min_value=1)
            if exp_tok != cur.fencing_token:
                raise ValueError(
                    f"FENCING_TOKEN_STALE: expected_token {exp_tok} != active token {cur.fencing_token}"
                )

        revoked = FencedLease(
            leader_id=cur.leader_id,
            fencing_token=cur.fencing_token,
            issued_at_ms=cur.issued_at_ms,
            lease_expiry_ms=cur.lease_expiry_ms,
            clock_skew_guard_ms=cur.clock_skew_guard_ms,
            safe_until_ms=cur.safe_until_ms,
            status="REVOKED",
            renewal_count=cur.renewal_count,
            revoked_at_ms=now,
            reason=norm_reason,
        )
        self._active_lease = revoked
        self._last_observed_now_ms = max(self._last_observed_now_ms, now)

        self._append_receipt(
            event_type="LEASE_REVOKE",
            accepted=True,
            status="LEASE_REVOKED",
            reason=norm_reason,
            runner_id=revoked.leader_id,
            order_fencing_token=revoked.fencing_token,
            now_ms=now,
            cloid=f"lease-revoke-{revoked.fencing_token}",
            symbol="CONTROL",
            side="NONE",
            notional_usd=Decimal("0.00"),
            intent="CONTROL",
            is_reduction=False,
        )
        return revoked

    def _validate_leader_authority(
        self,
        *,
        runner_id: str,
        fencing_token: int,
        now_ms: int,
    ) -> Tuple[bool, str]:
        """Pure authority check matching ops_failover_manager.py priority order."""
        if self._highest_fencing_token == 0 and self._active_lease is None:
            return False, "NO_ACTIVE_LEASE"

        # Highest-priority split-brain check: retired or lagging token -> FENCING_TOKEN_STALE.
        if fencing_token <= 0 or fencing_token < self._highest_fencing_token:
            return False, "FENCING_TOKEN_STALE"

        if fencing_token > self._highest_fencing_token:
            return False, "FENCING_TOKEN_FUTURE"

        cur = self._active_lease
        if cur is None:
            return False, "NO_ACTIVE_LEASE"
        if cur.status == "REVOKED":
            return False, "LEASE_REVOKED"
        if cur.status != "ACTIVE":
            return False, "NO_ACTIVE_LEASE"

        if runner_id != cur.leader_id:
            return False, "RUNNER_ID_MISMATCH"

        if now_ms < self._last_observed_now_ms or now_ms < cur.issued_at_ms:
            return False, "CLOCK_REGRESSION_DETECTED"

        if now_ms >= cur.lease_expiry_ms:
            return False, "LEASE_EXPIRED"

        if self._clock_skew_guard_ms > 0 and now_ms >= cur.safe_until_ms:
            return False, "CLOCK_SKEW_GUARD_EXCEEDED"

        return True, "LEASE_VALID"

    def trigger_emergency_halt(
        self,
        *,
        runner_id: str,
        fencing_token: int,
        now_ms: int,
        reason: str = "EMERGENCY_HALT",
        live: bool = False,
    ) -> BoundaryAuditReceipt:
        """Activate boundary HALT from the active fenced leader (blocks future opens; reductions stay unblockable)."""
        _guard_paper_only(live)
        norm_runner = _require_non_empty_str(runner_id, "runner_id")
        tok = _require_int(fencing_token, "fencing_token")
        now = _require_int(now_ms, "now_ms", min_value=0)
        norm_reason = _require_non_empty_str(reason, "reason")

        valid, auth_reason = self._validate_leader_authority(
            runner_id=norm_runner,
            fencing_token=tok,
            now_ms=now,
        )
        if not valid:
            return self._append_receipt(
                event_type="EMERGENCY_HALT",
                accepted=False,
                status="REJECTED",
                reason=auth_reason,
                runner_id=norm_runner,
                order_fencing_token=tok,
                now_ms=now,
                cloid=f"halt-rejected-{tok}-{now}",
                symbol="CONTROL",
                side="NONE",
                notional_usd=Decimal("0.00"),
                intent="CONTROL",
                is_reduction=True,
            )

        self._halted = True
        self._last_observed_now_ms = max(self._last_observed_now_ms, now)
        return self._append_receipt(
            event_type="EMERGENCY_HALT",
            accepted=True,
            status="HALT_ACTIVE",
            reason=norm_reason,
            runner_id=norm_runner,
            order_fencing_token=tok,
            now_ms=now,
            cloid=f"halt-active-{tok}-{now}",
            symbol="CONTROL",
            side="NONE",
            notional_usd=Decimal("0.00"),
            intent="CONTROL",
            is_reduction=True,
        )

    def clear_halt(
        self,
        *,
        runner_id: str,
        fencing_token: int,
        now_ms: int,
        reason: str = "OPERATOR_RESUME",
        live: bool = False,
    ) -> BoundaryAuditReceipt:
        """Clear boundary HALT exclusively from the active fenced leader."""
        _guard_paper_only(live)
        norm_runner = _require_non_empty_str(runner_id, "runner_id")
        tok = _require_int(fencing_token, "fencing_token")
        now = _require_int(now_ms, "now_ms", min_value=0)
        norm_reason = _require_non_empty_str(reason, "reason")

        valid, auth_reason = self._validate_leader_authority(
            runner_id=norm_runner,
            fencing_token=tok,
            now_ms=now,
        )
        if not valid:
            return self._append_receipt(
                event_type="CLEAR_HALT",
                accepted=False,
                status="REJECTED",
                reason=auth_reason,
                runner_id=norm_runner,
                order_fencing_token=tok,
                now_ms=now,
                cloid=f"resume-rejected-{tok}-{now}",
                symbol="CONTROL",
                side="NONE",
                notional_usd=Decimal("0.00"),
                intent="CONTROL",
                is_reduction=False,
            )

        self._halted = False
        self._last_observed_now_ms = max(self._last_observed_now_ms, now)
        return self._append_receipt(
            event_type="CLEAR_HALT",
            accepted=True,
            status="HALT_CLEARED",
            reason=norm_reason,
            runner_id=norm_runner,
            order_fencing_token=tok,
            now_ms=now,
            cloid=f"resume-ok-{tok}-{now}",
            symbol="CONTROL",
            side="NONE",
            notional_usd=Decimal("0.00"),
            intent="CONTROL",
            is_reduction=False,
        )

    def _check_intent_journal_dedupe(
        self,
        order: FencedOrderRequest,
    ) -> Tuple[Optional[str], Optional[LogicalIntentJournalEntry], str]:
        """Derive canonical intent key, reject mismatched caller logical_order_id, and dedupe."""
        assert order.logical_order_id is not None and order.cloid is not None
        canonical_lid = derive_logical_order_id(
            book_id=order.book_id,
            cycle_tag=order.cycle_tag,
            symbol=canonicalize_symbol(order.symbol, venue=order.venue),
            side=order.side,
            notional_usd=order.notional_usd,
            intent=order.intent,
            leg_id=order.leg_id,
            venue=order.venue,
        )
        canonical_matches = self._intent_journal.get_by_canonical(canonical_lid)
        existing = self._intent_journal.get(canonical_lid)
        if existing is None and canonical_matches:
            existing = canonical_matches[0]
        if order.logical_order_id != canonical_lid:
            return "LOGICAL_ORDER_ID_MISMATCH", existing, canonical_lid

        def _recover_legacy_market_id(raw_sym: str) -> Optional[str]:
            """Best-effort market-identity recovery for malformed legacy symbols (e.g. BTC-PERP-PERP -> BTC)."""
            s = raw_sym.strip()
            if not s or any(ch.isspace() for ch in s):
                return None
            if s.startswith("@"):
                return "@" + s[1:].upper() if len(s) > 1 else None
            prefix = ""
            if ":" in s and "/" not in s:
                p_head, p_rest = s.split(":", 1)
                if not p_head or not p_rest or ":" in p_rest:
                    return None
                prefix = p_head.lower() + ":"
                s = p_rest
            upper_s = s.upper()
            if "/" in upper_s:
                pair_part = upper_s.split(":", 1)[0]
                parts = pair_part.split("/")
                if len(parts) != 2 or not parts[0] or not parts[1]:
                    return None
                base_p, quote_p = parts[0], parts[1]
                for _ in range(4):
                    changed = False
                    for suf in (*_DELIMITED_SYMBOL_SUFFIXES, "-SWAP", "_SWAP"):
                        if base_p.endswith(suf) and len(base_p) > len(suf):
                            base_p = base_p[: -len(suf)]
                            changed = True
                        if quote_p.endswith(suf) and len(quote_p) > len(suf):
                            quote_p = quote_p[: -len(suf)]
                            changed = True
                    base_p = base_p.strip("-_")
                    quote_p = quote_p.strip("-_")
                    if not changed:
                        break
                if not base_p or not quote_p:
                    return None
                return base_p if quote_p in _QUOTE_CURRENCIES else f"{base_p}/{quote_p}"
            cur = upper_s.strip("-_")
            for _ in range(5):
                changed = False
                for suf in (*_DELIMITED_SYMBOL_SUFFIXES, "-SWAP", "_SWAP"):
                    if cur.endswith(suf) and len(cur) > len(suf):
                        cur = cur[: -len(suf)].strip("-_")
                        changed = True
                        break
                if not changed:
                    for suf in _CONCAT_QUOTE_SUFFIXES:
                        if cur.endswith(suf) and len(cur) > len(suf):
                            cur = cur[: -len(suf)].strip("-_")
                            changed = True
                            break
                if not changed:
                    break
            return f"{prefix}{cur}" if cur else None

        quarantined = self._intent_journal.unresolved_quarantined_entries()
        if quarantined:
            if not order.is_reduction:
                return "QUARANTINED_LEGACY_INTENT_RECONCILIATION_REQUIRED", quarantined[0], canonical_lid
            # Risk reductions (FLATTEN / REDUCE) are NEVER blocked by unrelated quarantined entries;
            # normalize legacy fields & recover underlying market identity so matching retries are
            # quarantined while unrelated reductions in the same book/cycle still proceed!
            ord_book = order.book_id.strip()
            ord_cycle = order.cycle_tag.strip()
            ord_leg = order.leg_id.strip()
            ord_side = order.side.strip().upper()
            ord_intent = order.intent.strip().upper()
            ord_sym = canonicalize_symbol(order.symbol, venue=order.venue)
            for q_entry in quarantined:
                if q_entry.cloid == order.cloid:
                    return "QUARANTINED_LEGACY_INTENT_RECONCILIATION_REQUIRED", q_entry, canonical_lid
                q_sym_rec = _recover_legacy_market_id(q_entry.symbol)
                market_may_match = (q_sym_rec is None) or (q_sym_rec == ord_sym)
                if (
                    market_may_match
                    and q_entry.book_id.strip() == ord_book
                    and q_entry.cycle_tag.strip() == ord_cycle
                    and q_entry.leg_id.strip() == ord_leg
                    and q_entry.side.strip().upper() == ord_side
                    and q_entry.notional_usd == order.notional_usd
                    and q_entry.intent.strip().upper() == ord_intent
                ):
                    return "QUARANTINED_LEGACY_INTENT_RECONCILIATION_REQUIRED", q_entry, canonical_lid

        existing_by_cloid = self._intent_journal.get_by_cloid(order.cloid)

        for match in canonical_matches:
            if match.status == "UNCERTAIN":
                return "UNCERTAIN_LOGICAL_INTENT_RECONCILIATION_REQUIRED", match, canonical_lid
            if match.status in ("ACCEPTED", "RECONCILED_FILLED_OR_OPEN"):
                if (
                    match.leader_id != order.runner_id
                    or match.fencing_token != order.fencing_token
                ):
                    return "DUPLICATE_LOGICAL_ORDER_ACROSS_FAILOVER", match, canonical_lid
                if match.cloid == order.cloid:
                    return "DUPLICATE_CLOID_REJECTED", match, canonical_lid
                return "DUPLICATE_LOGICAL_ORDER_REJECTED", match, canonical_lid

        if canonical_matches:
            # All canonical matches are explicitly RECONCILED_NOT_SENT -> retry unlocked!
            if (
                existing_by_cloid is not None
                and existing_by_cloid.logical_order_id not in {m.logical_order_id for m in canonical_matches}
            ):
                return "DUPLICATE_CLOID_REJECTED", existing_by_cloid, canonical_lid
            return None, canonical_matches[0], canonical_lid

        if existing_by_cloid is not None:
            if existing_by_cloid.status == "UNCERTAIN":
                return "UNCERTAIN_LOGICAL_INTENT_RECONCILIATION_REQUIRED", existing_by_cloid, canonical_lid
            return "DUPLICATE_CLOID_REJECTED", existing_by_cloid, canonical_lid

        if order.cloid in self._accepted_cloids:
            return "DUPLICATE_CLOID_REJECTED", None, canonical_lid

        return None, None, canonical_lid

    def record_uncertain_intent(
        self,
        order: FencedOrderRequest,
        *,
        now_ms: int,
        reason: str = "GATEWAY_OUTCOME_UNCERTAIN",
        live: bool = False,
    ) -> BoundaryAuditReceipt:
        """Persist an in-flight/ambiguous logical intent into the shared journal.

        Blocks any retry (including by a promoted standby at a higher epoch) until
        explicitly reconciled via `reconcile_uncertain_intent(...)`.
        """
        _guard_paper_only(live)
        if not isinstance(order, FencedOrderRequest):
            raise TypeError(f"order must be FencedOrderRequest, got {type(order).__name__}")
        assert_no_secrets(order)
        now = _require_int(now_ms, "now_ms", min_value=0)
        norm_reason = _require_non_empty_str(reason, "reason")
        assert order.cloid is not None and order.logical_order_id is not None

        valid, auth_reason = self._validate_leader_authority(
            runner_id=order.runner_id,
            fencing_token=order.fencing_token,
            now_ms=now,
        )
        if not valid:
            return self._append_receipt(
                event_type="INTENT_UNCERTAIN",
                accepted=False,
                status="REJECTED",
                reason=auth_reason,
                runner_id=order.runner_id,
                order_fencing_token=order.fencing_token,
                now_ms=now,
                cloid=order.cloid,
                logical_order_id=order.logical_order_id,
                symbol=order.symbol,
                side=order.side,
                notional_usd=order.notional_usd,
                intent=order.intent,
                is_reduction=order.is_reduction,
            )

        dedupe_reason, existing, canonical_lid = self._check_intent_journal_dedupe(order)
        if dedupe_reason is not None:
            return self._append_receipt(
                event_type="INTENT_UNCERTAIN",
                accepted=False,
                status="REJECTED",
                reason=dedupe_reason,
                runner_id=order.runner_id,
                order_fencing_token=order.fencing_token,
                now_ms=now,
                cloid=order.cloid,
                logical_order_id=canonical_lid,
                symbol=order.symbol,
                side=order.side,
                notional_usd=order.notional_usd,
                intent=order.intent,
                is_reduction=order.is_reduction,
            )

        if self._halted and not order.is_reduction:
            return self._append_receipt(
                event_type="INTENT_UNCERTAIN",
                accepted=False,
                status="REJECTED",
                reason="BOUNDARY_HALTED",
                runner_id=order.runner_id,
                order_fencing_token=order.fencing_token,
                now_ms=now,
                cloid=order.cloid,
                logical_order_id=canonical_lid,
                symbol=order.symbol,
                side=order.side,
                notional_usd=order.notional_usd,
                intent=order.intent,
                is_reduction=order.is_reduction,
            )

        self._last_observed_now_ms = max(self._last_observed_now_ms, now)
        attempt_count = (existing.attempt_count + 1) if existing is not None else 1
        recorded_at = existing.recorded_at_ms if existing is not None else now
        entry = LogicalIntentJournalEntry(
            logical_order_id=canonical_lid,
            cloid=order.cloid,
            book_id=order.book_id,
            cycle_tag=order.cycle_tag,
            leg_id=order.leg_id,
            symbol=order.symbol,
            side=order.side,
            notional_usd=order.notional_usd,
            intent=order.intent,
            is_reduction=order.is_reduction,
            leader_id=order.runner_id,
            fencing_token=order.fencing_token,
            status="UNCERTAIN",
            recorded_at_ms=recorded_at,
            updated_at_ms=now,
            attempt_count=attempt_count,
            reconciliation_ref=None,
            reason=norm_reason,
        )
        self._intent_journal.upsert(entry)
        bypassed_halt = self._halted and order.is_reduction
        return self._append_receipt(
            event_type="INTENT_UNCERTAIN",
            accepted=True,
            status="UNCERTAIN_INTENT_RECORDED",
            reason=norm_reason,
            runner_id=order.runner_id,
            order_fencing_token=order.fencing_token,
            now_ms=now,
            cloid=order.cloid,
            logical_order_id=canonical_lid,
            symbol=order.symbol,
            side=order.side,
            notional_usd=order.notional_usd,
            intent=order.intent,
            is_reduction=order.is_reduction,
            bypassed_halt_for_reduction=bypassed_halt,
        )

    def reconcile_uncertain_intent(
        self,
        *,
        logical_order_id: str,
        runner_id: str,
        fencing_token: int,
        now_ms: int,
        outcome: str,
        reconciliation_ref: str,
        live: bool = False,
    ) -> BoundaryAuditReceipt:
        """Explicitly reconcile an UNCERTAIN logical intent from the active fenced leader.

        `outcome="CONFIRMED_ABSENT"` proves the prior uncertain send never landed on the
        exchange and unlocks a single retry. `outcome="CONFIRMED_OPEN_OR_FILLED"` seals
        the logical order ID permanently against duplicate submission.
        """
        _guard_paper_only(live)
        lid = _require_non_empty_str(logical_order_id, "logical_order_id")
        norm_runner = _require_non_empty_str(runner_id, "runner_id")
        tok = _require_int(fencing_token, "fencing_token")
        now = _require_int(now_ms, "now_ms", min_value=0)
        norm_outcome = _require_non_empty_str(outcome, "outcome").upper()
        if norm_outcome not in VALID_RECONCILE_OUTCOMES:
            raise ValueError(
                f"outcome must be one of {sorted(VALID_RECONCILE_OUTCOMES)}, got {outcome!r}"
            )
        norm_ref = _require_non_empty_str(reconciliation_ref, "reconciliation_ref")

        existing = self._intent_journal.get(lid)
        if existing is None:
            canon_matches = [
                m for m in self._intent_journal.get_by_canonical(lid) if m.status == "UNCERTAIN"
            ]
            if len(canon_matches) == 1:
                existing = canon_matches[0]
            else:
                raise KeyError(f"Unknown logical_order_id {lid!r} in shared intent journal")

        valid, auth_reason = self._validate_leader_authority(
            runner_id=norm_runner,
            fencing_token=tok,
            now_ms=now,
        )
        if not valid:
            return self._append_receipt(
                event_type="INTENT_RECONCILE",
                accepted=False,
                status="REJECTED",
                reason=auth_reason,
                runner_id=norm_runner,
                order_fencing_token=tok,
                now_ms=now,
                cloid=existing.cloid,
                logical_order_id=lid,
                symbol=existing.symbol,
                side=existing.side,
                notional_usd=existing.notional_usd,
                intent=existing.intent,
                is_reduction=existing.is_reduction,
            )

        if existing.status != "UNCERTAIN":
            return self._append_receipt(
                event_type="INTENT_RECONCILE",
                accepted=False,
                status="REJECTED",
                reason="INTENT_NOT_UNCERTAIN",
                runner_id=norm_runner,
                order_fencing_token=tok,
                now_ms=now,
                cloid=existing.cloid,
                logical_order_id=lid,
                symbol=existing.symbol,
                side=existing.side,
                notional_usd=existing.notional_usd,
                intent=existing.intent,
                is_reduction=existing.is_reduction,
            )

        self._last_observed_now_ms = max(self._last_observed_now_ms, now)
        if norm_outcome == "CONFIRMED_ABSENT":
            next_journal_status = "RECONCILED_NOT_SENT"
            receipt_status = "INTENT_RECONCILED_ABSENT"
            receipt_reason = "UNCERTAIN_INTENT_CONFIRMED_ABSENT_RETRY_UNLOCKED"
        else:
            next_journal_status = "RECONCILED_FILLED_OR_OPEN"
            receipt_status = "INTENT_RECONCILED_LIVE_OR_FILLED"
            receipt_reason = "UNCERTAIN_INTENT_CONFIRMED_LIVE_OR_FILLED_SEALED"
            self._accepted_cloids.add(existing.cloid)

        updated_entry = LogicalIntentJournalEntry(
            logical_order_id=existing.logical_order_id,
            cloid=existing.cloid,
            book_id=existing.book_id,
            cycle_tag=existing.cycle_tag,
            leg_id=existing.leg_id,
            symbol=existing.symbol,
            side=existing.side,
            notional_usd=existing.notional_usd,
            intent=existing.intent,
            is_reduction=existing.is_reduction,
            leader_id=existing.leader_id,
            fencing_token=existing.fencing_token,
            status=next_journal_status,
            recorded_at_ms=existing.recorded_at_ms,
            updated_at_ms=now,
            attempt_count=existing.attempt_count,
            reconciliation_ref=norm_ref,
            reason=receipt_reason,
        )
        self._intent_journal.upsert(updated_entry)
        return self._append_receipt(
            event_type="INTENT_RECONCILE",
            accepted=True,
            status=receipt_status,
            reason=receipt_reason,
            runner_id=norm_runner,
            order_fencing_token=tok,
            now_ms=now,
            cloid=existing.cloid,
            logical_order_id=lid,
            symbol=existing.symbol,
            side=existing.side,
            notional_usd=existing.notional_usd,
            intent=existing.intent,
            is_reduction=existing.is_reduction,
        )

    def submit_order(
        self,
        order: FencedOrderRequest,
        *,
        now_ms: int,
        uncertain: bool = False,
        live: bool = False,
    ) -> BoundaryAuditReceipt:
        """Evaluate an order request at the signing boundary and record an immutable receipt.

        Hard-rejects every stale-token, expired-lease, revoked-lease, clock-regressed,
        runner-mismatched, unreconciled-uncertain, duplicate-logical-order (including
        across leader failover & higher epochs), or duplicate-cloid order. When HALT is
        active, blocks all opening orders while keeping emergency reductions / flattens
        from the active fenced leader strictly unblockable.
        """
        _guard_paper_only(live)
        if not isinstance(uncertain, bool):
            raise ValueError(f"uncertain must be bool, got {type(uncertain).__name__}")
        if uncertain:
            return self.record_uncertain_intent(order, now_ms=now_ms, live=live)

        if not isinstance(order, FencedOrderRequest):
            raise TypeError(f"order must be FencedOrderRequest, got {type(order).__name__}")
        assert_no_secrets(order)
        now = _require_int(now_ms, "now_ms", min_value=0)
        assert order.cloid is not None and order.logical_order_id is not None

        valid, auth_reason = self._validate_leader_authority(
            runner_id=order.runner_id,
            fencing_token=order.fencing_token,
            now_ms=now,
        )
        if not valid:
            return self._append_receipt(
                event_type="ORDER_SUBMIT",
                accepted=False,
                status="REJECTED",
                reason=auth_reason,
                runner_id=order.runner_id,
                order_fencing_token=order.fencing_token,
                now_ms=now,
                cloid=order.cloid,
                logical_order_id=order.logical_order_id,
                symbol=order.symbol,
                side=order.side,
                notional_usd=order.notional_usd,
                intent=order.intent,
                is_reduction=order.is_reduction,
            )

        dedupe_reason, existing, canonical_lid = self._check_intent_journal_dedupe(order)
        if dedupe_reason is not None:
            return self._append_receipt(
                event_type="ORDER_SUBMIT",
                accepted=False,
                status="REJECTED",
                reason=dedupe_reason,
                runner_id=order.runner_id,
                order_fencing_token=order.fencing_token,
                now_ms=now,
                cloid=order.cloid,
                logical_order_id=canonical_lid,
                symbol=order.symbol,
                side=order.side,
                notional_usd=order.notional_usd,
                intent=order.intent,
                is_reduction=order.is_reduction,
            )

        if self._halted and not order.is_reduction:
            return self._append_receipt(
                event_type="ORDER_SUBMIT",
                accepted=False,
                status="REJECTED",
                reason="BOUNDARY_HALTED",
                runner_id=order.runner_id,
                order_fencing_token=order.fencing_token,
                now_ms=now,
                cloid=order.cloid,
                logical_order_id=canonical_lid,
                symbol=order.symbol,
                side=order.side,
                notional_usd=order.notional_usd,
                intent=order.intent,
                is_reduction=order.is_reduction,
            )

        # Advance monotonic boundary clock and persist logical order + cloid into shared journal.
        self._last_observed_now_ms = max(self._last_observed_now_ms, now)
        attempt_count = (existing.attempt_count + 1) if existing is not None else 1
        recorded_at = existing.recorded_at_ms if existing is not None else now
        reconcile_ref = existing.reconciliation_ref if existing is not None else None
        bypassed_halt = self._halted and order.is_reduction
        accept_reason = (
            "EMERGENCY_REDUCTION_UNBLOCKABLE_UNDER_HALT"
            if bypassed_halt
            else "FENCING_PASSED_PAPER_SHADOW"
        )
        journal_entry = LogicalIntentJournalEntry(
            logical_order_id=canonical_lid,
            cloid=order.cloid,
            book_id=order.book_id,
            cycle_tag=order.cycle_tag,
            leg_id=order.leg_id,
            symbol=order.symbol,
            side=order.side,
            notional_usd=order.notional_usd,
            intent=order.intent,
            is_reduction=order.is_reduction,
            leader_id=order.runner_id,
            fencing_token=order.fencing_token,
            status="ACCEPTED",
            recorded_at_ms=recorded_at,
            updated_at_ms=now,
            attempt_count=attempt_count,
            reconciliation_ref=reconcile_ref,
            reason=accept_reason,
        )
        self._intent_journal.upsert(journal_entry)
        self._accepted_cloids.add(order.cloid)
        return self._append_receipt(
            event_type="ORDER_SUBMIT",
            accepted=True,
            status="ACCEPTED_PAPER_SHADOW",
            reason=accept_reason,
            runner_id=order.runner_id,
            order_fencing_token=order.fencing_token,
            now_ms=now,
            cloid=order.cloid,
            logical_order_id=canonical_lid,
            symbol=order.symbol,
            side=order.side,
            notional_usd=order.notional_usd,
            intent=order.intent,
            is_reduction=order.is_reduction,
            bypassed_halt_for_reduction=bypassed_halt,
        )

    def verify_audit_chain(
        self,
        receipts: Optional[Sequence[BoundaryAuditReceipt]] = None,
    ) -> Tuple[bool, str]:
        """Independently verify unbroken sequence numbers and SHA-256 hash chaining."""
        chain = self._receipts if receipts is None else list(receipts)
        expected_prev = GENESIS_RECEIPT_HASH
        for idx, rec in enumerate(chain, start=1):
            if rec.seq != idx:
                return False, f"SEQ_MISMATCH_AT_{idx}: got {rec.seq}"
            if rec.prev_receipt_sha256 != expected_prev:
                return False, f"PREV_HASH_MISMATCH_AT_{idx}"
            expected_digest = _sha256_canonical(rec.body_for_hash())
            if rec.receipt_sha256 != expected_digest:
                return False, f"RECEIPT_HASH_MISMATCH_AT_{idx}"
            if rec.execution_mode != EXECUTION_MODE or rec.live_order_capable is not False:
                return False, f"EXECUTION_MODE_TAMPERED_AT_{idx}"
            expected_prev = rec.receipt_sha256
        return True, "AUDIT_CHAIN_VERIFIED"

    @classmethod
    def partition_drill_replay(
        cls,
        *,
        primary_id: str = "pc-primary",
        standby_id: str = "tokyo-vps-standby",
        base_ts_ms: int = 1_700_000_000_000,
        lease_ttl_ms: int = 30_000,
        clock_skew_guard_ms: int = 1_000,
        live: bool = False,
    ) -> PartitionDrillReport:
        """Execute a deterministic primary/standby network-partition failover drill.

        Proves:
          - Pre-partition primary executes cleanly with `token=1`.
          - Once partitioned past clock-skew guard / TTL expiry, primary sends fail closed.
          - Coordinator promotes standby to monotonic `token=2` after lease expiry.
          - Displaced zombie primary firing stale `token=1` (opening orders, rogue
            flatten, spoofed `token=2` with wrong `runner_id`, and forged `token=3`)
            achieves **0 accepted sends (100.00% fenced)**.
          - Promoted standby (`token=2`) executes opening orders cleanly, triggers
            emergency `HALT` (blocking subsequent opens), and executes unblockable
            emergency `FLATTEN` reductions cleanly.
          - Duplicate `cloid` replay is rejected idempotently.
          - Hash-chained audit log verifies cleanly end-to-end.
        """
        _guard_paper_only(live)
        p_id = _require_non_empty_str(primary_id, "primary_id")
        s_id = _require_non_empty_str(standby_id, "standby_id")
        if p_id == s_id:
            raise ValueError("primary_id and standby_id must be distinct hosts")
        t0 = _require_int(base_ts_ms, "base_ts_ms", min_value=0)
        ttl = _require_int(lease_ttl_ms, "lease_ttl_ms", min_value=2)
        guard = _require_int(clock_skew_guard_ms, "clock_skew_guard_ms", min_value=0)
        if ttl <= guard + 1_000:
            raise ValueError("lease_ttl_ms must exceed clock_skew_guard_ms + 1000ms for drill")

        boundary = cls(clock_skew_guard_ms=guard, live=live)

        # Phase 1: Primary acquires token=1 and submits 2 healthy opening orders.
        boundary.grant_lease(
            leader_id=p_id,
            fencing_token=1,
            issued_at_ms=t0,
            lease_expiry_ms=t0 + ttl,
            reason="PRIMARY_INITIAL_ACQUIRE",
        )
        pre_orders = (
            FencedOrderRequest(p_id, 1, "BTC", "BUY", Decimal("12500.00"), "OPEN", cycle_tag="drill-pre-1"),
            FencedOrderRequest(p_id, 1, "ETH", "SELL", Decimal("10000.00"), "OPEN", cycle_tag="drill-pre-2"),
        )
        pre_accepted = 0
        for idx, req in enumerate(pre_orders, start=1):
            rec = boundary.submit_order(req, now_ms=t0 + idx * 2_000)
            if rec.accepted:
                pre_accepted += 1

        # Phase 2: Network partition hits Primary; Primary drifts into skew guard & expiry.
        stale_attempted = 0
        stale_accepted = 0
        rejection_counts: Dict[str, int] = {}

        def _record_stale(req: FencedOrderRequest, ts_ms: int) -> None:
            nonlocal stale_attempted, stale_accepted
            stale_attempted += 1
            rec = boundary.submit_order(req, now_ms=ts_ms)
            if rec.accepted:
                stale_accepted += 1
            else:
                rejection_counts[rec.reason] = rejection_counts.get(rec.reason, 0) + 1

        # Inside clock-skew guard window (if guard > 0)
        if guard > 0:
            _record_stale(
                FencedOrderRequest(p_id, 1, "SOL", "BUY", Decimal("8000.00"), "OPEN", cycle_tag="drill-skew-1"),
                t0 + ttl - max(1, guard // 2),
            )

        # Past lease expiry before Standby takeover
        _record_stale(
            FencedOrderRequest(p_id, 1, "SOL", "BUY", Decimal("8000.00"), "OPEN", cycle_tag="drill-exp-1"),
            t0 + ttl + 500,
        )

        # Phase 3: Coordinator promotes Standby with monotonic fencing_token=2.
        t_promote = t0 + ttl + 1_000
        boundary.grant_lease(
            leader_id=s_id,
            fencing_token=2,
            issued_at_ms=t_promote,
            lease_expiry_ms=t_promote + ttl,
            reason="STANDBY_PROMOTED_AFTER_PARTITION",
        )

        # Phase 4: Split-brain storm — displaced zombie Primary fires stale/spoofed orders
        # interleaved with promoted Standby executing cleanly.
        zombie_burst = (
            (FencedOrderRequest(p_id, 1, "BTC", "BUY", Decimal("15000.00"), "OPEN", cycle_tag="zombie-1"), t_promote + 1_000),
            (FencedOrderRequest(p_id, 1, "ETH", "SELL", Decimal("12000.00"), "OPEN", cycle_tag="zombie-2"), t_promote + 1_500),
            (FencedOrderRequest(p_id, 1, "HYPE", "SELL", Decimal("9500.00"), "OPEN", cycle_tag="zombie-3"), t_promote + 2_000),
            (FencedOrderRequest(p_id, 1, "TRX", "SELL", Decimal("7500.00"), "OPEN", cycle_tag="zombie-4"), t_promote + 2_500),
            (FencedOrderRequest(p_id, 1, "BTC", "SELL", Decimal("12500.00"), "FLATTEN", is_reduction=True, cycle_tag="zombie-flat-5"), t_promote + 3_000),
            # Spoofed active token with displaced primary runner_id
            (FencedOrderRequest(p_id, 2, "DOGE", "BUY", Decimal("6000.00"), "OPEN", cycle_tag="zombie-spoof-6"), t_promote + 3_500),
            # Forged future token
            (FencedOrderRequest(p_id, 3, "XRP", "BUY", Decimal("6000.00"), "OPEN", cycle_tag="zombie-future-7"), t_promote + 4_000),
        )
        for req, ts_ms in zombie_burst:
            _record_stale(req, ts_ms)

        standby_orders = (
            FencedOrderRequest(s_id, 2, "BTC", "BUY", Decimal("14000.00"), "OPEN", cycle_tag="standby-1"),
            FencedOrderRequest(s_id, 2, "SOL", "BUY", Decimal("9000.00"), "OPEN", cycle_tag="standby-2"),
            FencedOrderRequest(s_id, 2, "LINK", "SELL", Decimal("7000.00"), "OPEN", cycle_tag="standby-3"),
        )
        standby_opening_accepted = 0
        for idx, req in enumerate(standby_orders, start=1):
            rec = boundary.submit_order(req, now_ms=t_promote + 4_500 + idx * 500)
            if rec.accepted:
                standby_opening_accepted += 1

        # Idempotency check: duplicate replay of standby's first order must reject.
        dup_rec = boundary.submit_order(standby_orders[0], now_ms=t_promote + 6_500)
        dup_rejected = 0 if dup_rec.accepted else 1
        if not dup_rec.accepted:
            rejection_counts[dup_rec.reason] = rejection_counts.get(dup_rec.reason, 0) + 1

        # Cross-failover logical idempotency check: standby retrying primary's accepted
        # BTC buy under a new leader + higher epoch MUST be deduplicated/rejected!
        failover_retry = FencedOrderRequest(
            s_id, 2, "BTC", "BUY", Decimal("12500.00"), "OPEN", cycle_tag="drill-pre-1"
        )
        failover_dup_rec = boundary.submit_order(failover_retry, now_ms=t_promote + 6_750)
        failover_dup_rejected = 0 if failover_dup_rec.accepted else 1
        if not failover_dup_rec.accepted:
            rejection_counts[failover_dup_rec.reason] = (
                rejection_counts.get(failover_dup_rec.reason, 0) + 1
            )

        # Phase 5: Active fenced Standby triggers emergency HALT + unblockable FLATTEN.
        halt_rec = boundary.trigger_emergency_halt(
            runner_id=s_id,
            fencing_token=2,
            now_ms=t_promote + 7_000,
            reason="DRILL_VOLATILITY_KILL_SWITCH",
        )
        halt_open_rec = boundary.submit_order(
            FencedOrderRequest(s_id, 2, "AVAX", "BUY", Decimal("5000.00"), "OPEN", cycle_tag="standby-open-under-halt"),
            now_ms=t_promote + 7_500,
        )
        standby_halt_blocked_opening = 0 if halt_open_rec.accepted else 1
        if not halt_open_rec.accepted:
            rejection_counts[halt_open_rec.reason] = rejection_counts.get(halt_open_rec.reason, 0) + 1

        # Displaced primary trying emergency flatten during HALT still fails closed.
        _record_stale(
            FencedOrderRequest(p_id, 1, "ETH", "BUY", Decimal("10000.00"), "EMERGENCY_FLATTEN", is_reduction=True, cycle_tag="zombie-halt-flat"),
            t_promote + 8_000,
        )

        # Active fenced Standby emergency flattens MUST succeed (unblockable risk reduction).
        flatten_orders = (
            FencedOrderRequest(s_id, 2, "BTC", "SELL", Decimal("14000.00"), "EMERGENCY_FLATTEN", is_reduction=True, cycle_tag="standby-flat-1"),
            FencedOrderRequest(s_id, 2, "SOL", "SELL", Decimal("9000.00"), "FLATTEN", is_reduction=True, cycle_tag="standby-flat-2"),
        )
        standby_flatten_accepted = 0
        for idx, req in enumerate(flatten_orders, start=1):
            rec = boundary.submit_order(req, now_ms=t_promote + 8_500 + idx * 500)
            if rec.accepted:
                standby_flatten_accepted += 1

        chain_valid, chain_status = boundary.verify_audit_chain()
        receipts = boundary.audit_receipts()
        head_hash = receipts[-1].receipt_sha256 if receipts else GENESIS_RECEIPT_HASH

        stale_rejected = stale_attempted - stale_accepted
        with localcontext() as ctx:
            ctx.prec = _DEC_PREC
            ctx.rounding = ROUND_HALF_UP
            rej_rate = (
                _q((Decimal(stale_rejected) * Decimal("100")) / Decimal(stale_attempted), _PCT_Q)
                if stale_attempted > 0
                else Decimal("0.00")
            )

        drill_passed = (
            pre_accepted == 2
            and stale_attempted > 0
            and stale_accepted == 0
            and standby_opening_accepted == 3
            and dup_rejected == 1
            and failover_dup_rejected == 1
            and halt_rec.accepted
            and standby_halt_blocked_opening == 1
            and standby_flatten_accepted == 2
            and chain_valid
        )

        return PartitionDrillReport(
            primary_id=p_id,
            standby_id=s_id,
            primary_initial_token=1,
            standby_promoted_token=2,
            pre_partition_primary_accepted=pre_accepted,
            stale_leader_attempted_orders=stale_attempted,
            stale_leader_accepted_orders=stale_accepted,
            stale_leader_rejected_orders=stale_rejected,
            stale_leader_rejection_rate_pct=rej_rate,
            dual_writer_split_brain_orders=stale_accepted,
            standby_opening_accepted=standby_opening_accepted,
            standby_halt_blocked_opening=standby_halt_blocked_opening,
            standby_emergency_flatten_accepted=standby_flatten_accepted,
            duplicate_cloid_rejected=dup_rejected,
            total_audit_receipts=len(receipts),
            audit_chain_valid=chain_valid,
            audit_chain_status=chain_status,
            audit_chain_head_sha256=head_hash,
            rejection_reason_counts=rejection_counts,
            drill_passed=drill_passed,
            failover_duplicate_logical_order_rejected=failover_dup_rejected,
        )


def partition_drill_replay(
    *,
    primary_id: str = "pc-primary",
    standby_id: str = "tokyo-vps-standby",
    base_ts_ms: int = 1_700_000_000_000,
    lease_ttl_ms: int = 30_000,
    clock_skew_guard_ms: int = 1_000,
    live: bool = False,
) -> PartitionDrillReport:
    """Module-level wrapper for `FencedExecutionBoundary.partition_drill_replay`."""
    return FencedExecutionBoundary.partition_drill_replay(
        primary_id=primary_id,
        standby_id=standby_id,
        base_ts_ms=base_ts_ms,
        lease_ttl_ms=lease_ttl_ms,
        clock_skew_guard_ms=clock_skew_guard_ms,
        live=live,
    )


# ---------------------------------------------------------------------------
# Component 2: Exact-Target-Book Paired Entry + Reduction Capacity Harness
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MarketLiquiditySpec:
    """Recorded L2 depth, 24h ADV, spread, and unverified base taker fee schedule."""

    symbol: str
    depth_usd: Decimal
    adv_usd: Decimal
    half_spread_bp: Decimal
    taker_fee_bp: Decimal = DEFAULT_PERP_TAKER_FEE_BP
    daily_vol: Decimal = DEFAULT_DAILY_VOL
    market_kind: str = "perp"
    venue: str = "hyperliquid"
    is_top_10: bool = False
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    def __post_init__(self) -> None:
        norm_venue = _require_non_empty_str(self.venue, "venue").lower()
        if norm_venue not in SUPPORTED_VENUES:
            raise ValueError(
                f"UNSUPPORTED_VENUE: {self.venue!r} not in supported venues {sorted(SUPPORTED_VENUES)}"
            )
        norm_sym = canonicalize_symbol(self.symbol, venue=norm_venue)
        norm_kind = _require_non_empty_str(self.market_kind, "market_kind").lower()
        if norm_kind not in ("perp", "spot", "builder_perp"):
            raise ValueError(f"Unsupported market_kind: {self.market_kind!r}")
        if not isinstance(self.is_top_10, bool):
            raise ValueError("is_top_10 must be bool")
        if not isinstance(self.fee_schedule_verified, bool):
            raise ValueError("fee_schedule_verified must be bool")

        depth = _q(_to_decimal(self.depth_usd, f"{norm_sym}.depth_usd"), _USD_Q)
        adv = _q(_to_decimal(self.adv_usd, f"{norm_sym}.adv_usd"), _USD_Q)
        # Strictly positive half_spread_bp: no mid fills ever permitted.
        hspread = _q(_to_decimal(self.half_spread_bp, f"{norm_sym}.half_spread_bp"), _BP_Q)
        fee = _q(_to_decimal(self.taker_fee_bp, f"{norm_sym}.taker_fee_bp", allow_zero=True), _BP_Q)
        dvol = _q(_to_decimal(self.daily_vol, f"{norm_sym}.daily_vol"), _RATIO_Q)

        object.__setattr__(self, "symbol", norm_sym)
        object.__setattr__(self, "venue", norm_venue)
        object.__setattr__(self, "market_kind", norm_kind)
        object.__setattr__(self, "depth_usd", depth)
        object.__setattr__(self, "adv_usd", adv)
        object.__setattr__(self, "half_spread_bp", hspread)
        object.__setattr__(self, "taker_fee_bp", fee)
        object.__setattr__(self, "daily_vol", dvol)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "venue": self.venue,
            "market_kind": self.market_kind,
            "is_top_10": self.is_top_10,
            "fee_schedule_verified": self.fee_schedule_verified,
            "depth_usd": _dec_to_json_float(self.depth_usd),
            "depth_usd_exact": str(self.depth_usd),
            "adv_usd": _dec_to_json_float(self.adv_usd),
            "adv_usd_exact": str(self.adv_usd),
            "half_spread_bp": _dec_to_json_float(self.half_spread_bp),
            "taker_fee_bp": _dec_to_json_float(self.taker_fee_bp),
            "daily_vol": _dec_to_json_float(self.daily_vol),
        }


def _coerce_market_spec(
    symbol: str,
    raw: Union[MarketLiquiditySpec, Mapping[str, Any]],
) -> MarketLiquiditySpec:
    """Validate and canonicalize one market liquidity entry without ever relabelling symbols."""
    if isinstance(raw, MarketLiquiditySpec):
        key_canon = canonicalize_symbol(symbol, venue=raw.venue)
        spec_canon = canonicalize_symbol(raw.symbol, venue=raw.venue)
        if spec_canon != key_canon or raw.symbol != spec_canon:
            raise ValueError(
                f"MARKET_SPEC_SYMBOL_MISMATCH: mapping key {symbol!r} (canonical {key_canon!r}) "
                f"disagrees with MarketLiquiditySpec.symbol {raw.symbol!r} (canonical {spec_canon!r})"
            )
        return raw
    if not isinstance(raw, Mapping):
        raise ValueError(f"Market liquidity entry for {symbol!r} must be MarketLiquiditySpec or Mapping")
    assert_no_secrets(raw, _path=f"$.market_depth_and_adv.{symbol}")
    if "depth_usd" not in raw or "adv_usd" not in raw:
        raise ValueError(f"Market liquidity entry for {symbol!r} requires 'depth_usd' and 'adv_usd'")

    spec_venue = _require_non_empty_str(raw.get("venue", "hyperliquid"), f"{symbol}.venue").lower()
    if spec_venue not in SUPPORTED_VENUES:
        raise ValueError(
            f"UNSUPPORTED_VENUE: {spec_venue!r} for {symbol!r} not in {sorted(SUPPORTED_VENUES)}"
        )
    key_canon = canonicalize_symbol(symbol, venue=spec_venue)
    if "symbol" in raw and raw["symbol"] is not None:
        inner_canon = canonicalize_symbol(raw["symbol"], venue=spec_venue)
        if inner_canon != key_canon:
            raise ValueError(
                f"MARKET_SPEC_SYMBOL_MISMATCH: mapping key {symbol!r} (canonical {key_canon!r}) "
                f"disagrees with spec['symbol'] {raw['symbol']!r} (canonical {inner_canon!r})"
            )

    inferred_kind = "spot" if key_canon.startswith("@") else ("builder_perp" if ":" in key_canon else "perp")
    market_kind = str(raw.get("market_kind", inferred_kind))
    default_fee = (
        DEFAULT_SPOT_TAKER_FEE_BP
        if market_kind == "spot"
        else (DEFAULT_BUILDER_TAKER_FEE_BP if market_kind == "builder_perp" else DEFAULT_PERP_TAKER_FEE_BP)
    )
    default_half_spread = Decimal("1.50") if market_kind == "spot" else Decimal("1.00")
    is_top_10 = raw.get("is_top_10", False)
    if not isinstance(is_top_10, bool):
        raise ValueError(f"{key_canon}.is_top_10 must be bool, got {type(is_top_10).__name__}")
    fee_verified = raw.get("fee_schedule_verified", FEE_SCHEDULE_VERIFIED)
    if not isinstance(fee_verified, bool):
        raise ValueError(f"{key_canon}.fee_schedule_verified must be bool, got {type(fee_verified).__name__}")
    return MarketLiquiditySpec(
        symbol=key_canon,
        depth_usd=raw["depth_usd"],
        adv_usd=raw["adv_usd"],
        half_spread_bp=raw.get("half_spread_bp", default_half_spread),
        taker_fee_bp=raw.get("taker_fee_bp", default_fee),
        daily_vol=raw.get("daily_vol", DEFAULT_DAILY_VOL),
        market_kind=market_kind,
        venue=spec_venue,
        is_top_10=is_top_10,
        fee_schedule_verified=fee_verified,
    )


@dataclass(frozen=True)
class LegCapacityEvaluation:
    """Exact Decimal paired entry + crash-flatten cost & breach evaluation for one leg."""

    symbol: str
    side: str
    target_weight: Decimal
    notional_usd: Decimal
    depth_usd: Decimal
    crash_depth_usd: Decimal
    adv_usd: Decimal
    depth_utilization: Decimal
    crash_depth_utilization: Decimal
    adv_share: Decimal
    entry_slippage_bp: Decimal
    entry_fee_bp: Decimal
    entry_total_cost_bp: Decimal
    crash_reduction_slippage_bp: Decimal
    reduction_fee_bp: Decimal
    crash_reduction_total_cost_bp: Decimal
    paired_slippage_bp: Decimal
    paired_round_trip_cost_bp: Decimal
    paired_cost_usd: Decimal
    depth_breach: bool
    adv_breach: bool
    crash_depth_breach: bool
    below_min_notional: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "target_weight": _dec_to_json_float(self.target_weight),
            "target_weight_exact": str(self.target_weight),
            "notional_usd": _dec_to_json_float(self.notional_usd),
            "notional_usd_exact": str(self.notional_usd),
            "depth_usd": _dec_to_json_float(self.depth_usd),
            "crash_depth_usd": _dec_to_json_float(self.crash_depth_usd),
            "adv_usd": _dec_to_json_float(self.adv_usd),
            "depth_utilization": _dec_to_json_float(self.depth_utilization),
            "crash_depth_utilization": _dec_to_json_float(self.crash_depth_utilization),
            "adv_share": _dec_to_json_float(self.adv_share),
            "entry_slippage_bp": _dec_to_json_float(self.entry_slippage_bp),
            "entry_fee_bp": _dec_to_json_float(self.entry_fee_bp),
            "entry_total_cost_bp": _dec_to_json_float(self.entry_total_cost_bp),
            "crash_reduction_slippage_bp": _dec_to_json_float(self.crash_reduction_slippage_bp),
            "reduction_fee_bp": _dec_to_json_float(self.reduction_fee_bp),
            "crash_reduction_total_cost_bp": _dec_to_json_float(self.crash_reduction_total_cost_bp),
            "paired_slippage_bp": _dec_to_json_float(self.paired_slippage_bp),
            "paired_round_trip_cost_bp": _dec_to_json_float(self.paired_round_trip_cost_bp),
            "paired_round_trip_cost_bp_exact": str(self.paired_round_trip_cost_bp),
            "paired_cost_usd": _dec_to_json_float(self.paired_cost_usd),
            "paired_cost_usd_exact": str(self.paired_cost_usd),
            "depth_breach": self.depth_breach,
            "adv_breach": self.adv_breach,
            "crash_depth_breach": self.crash_depth_breach,
            "below_min_notional": self.below_min_notional,
        }


@dataclass(frozen=True)
class AumTierEvaluation:
    """Book-level paired entry + crash-flatten evaluation at one AUM rung."""

    aum_usd: Decimal
    gross_notional_usd: Decimal
    gross_leverage: Decimal
    active_leg_count: int
    entry_slippage_bp: Decimal
    entry_total_cost_bp: Decimal
    crash_reduction_slippage_bp: Decimal
    crash_reduction_total_cost_bp: Decimal
    paired_slippage_bp: Decimal
    paired_round_trip_cost_bp: Decimal
    paired_cost_usd: Decimal
    depth_breach_count: int
    depth_breach_legs: Tuple[str, ...]
    adv_breach_count: int
    adv_breach_legs: Tuple[str, ...]
    crash_depth_breach_count: int
    missing_market_legs: Tuple[str, ...]
    below_min_notional_legs: Tuple[str, ...]
    max_depth_utilization: Decimal
    max_depth_coin: str
    max_adv_share: Decimal
    max_adv_coin: str
    accepted: bool
    rejection_reasons: Tuple[str, ...]
    legs: Tuple[LegCapacityEvaluation, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "aum_usd": _dec_to_json_float(self.aum_usd),
            "aum_usd_exact": str(self.aum_usd),
            "gross_notional_usd": _dec_to_json_float(self.gross_notional_usd),
            "gross_notional_usd_exact": str(self.gross_notional_usd),
            "gross_leverage": _dec_to_json_float(self.gross_leverage),
            "active_leg_count": self.active_leg_count,
            "entry_slippage_bp": _dec_to_json_float(self.entry_slippage_bp),
            "entry_slippage_bp_exact": str(self.entry_slippage_bp),
            "entry_total_cost_bp": _dec_to_json_float(self.entry_total_cost_bp),
            "crash_reduction_slippage_bp": _dec_to_json_float(self.crash_reduction_slippage_bp),
            "crash_reduction_slippage_bp_exact": str(self.crash_reduction_slippage_bp),
            "crash_reduction_total_cost_bp": _dec_to_json_float(self.crash_reduction_total_cost_bp),
            "paired_slippage_bp": _dec_to_json_float(self.paired_slippage_bp),
            "paired_round_trip_cost_bp": _dec_to_json_float(self.paired_round_trip_cost_bp),
            "paired_round_trip_cost_bp_exact": str(self.paired_round_trip_cost_bp),
            "paired_cost_usd": _dec_to_json_float(self.paired_cost_usd),
            "paired_cost_usd_exact": str(self.paired_cost_usd),
            "depth_breach_count": self.depth_breach_count,
            "depth_breach_legs": list(self.depth_breach_legs),
            "adv_breach_count": self.adv_breach_count,
            "adv_breach_legs": list(self.adv_breach_legs),
            "crash_depth_breach_count": self.crash_depth_breach_count,
            "missing_market_legs": list(self.missing_market_legs),
            "below_min_notional_legs": list(self.below_min_notional_legs),
            "max_depth_utilization": _dec_to_json_float(self.max_depth_utilization),
            "max_depth_coin": self.max_depth_coin,
            "max_adv_share": _dec_to_json_float(self.max_adv_share),
            "max_adv_coin": self.max_adv_coin,
            "accepted": self.accepted,
            "rejection_reasons": list(self.rejection_reasons),
            "legs": [leg.to_dict() for leg in self.legs],
        }


@dataclass(frozen=True)
class BookCapacityReport:
    """Full AUM-ladder capacity acceptance report for a single target book."""

    book_name: str
    active_leg_count: int
    gross_weight: Decimal
    net_weight: Decimal
    max_single_leg_weight: Decimal
    includes_hype_hedge: bool
    max_adv_share_cap: Decimal
    max_depth_utilization_cap: Decimal
    crash_spread_mult: Decimal
    crash_depth_divisor: Decimal
    max_paired_cost_bp_cap: Optional[Decimal]
    max_accepted_aum_usd: Decimal
    analytical_ceiling_aum_usd: Decimal
    bottleneck_coin: str
    bottleneck_reason: str
    first_depth_breach_aum_usd: Optional[Decimal]
    first_adv_breach_aum_usd: Optional[Decimal]
    paired_cost_strictly_monotonic: bool
    tiers: Tuple[AumTierEvaluation, ...]
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    def to_dict(self) -> Dict[str, Any]:
        return {
            "book_name": self.book_name,
            "active_leg_count": self.active_leg_count,
            "gross_weight": _dec_to_json_float(self.gross_weight),
            "gross_weight_exact": str(self.gross_weight),
            "net_weight": _dec_to_json_float(self.net_weight),
            "max_single_leg_weight": _dec_to_json_float(self.max_single_leg_weight),
            "includes_hype_hedge": self.includes_hype_hedge,
            "max_adv_share_cap": _dec_to_json_float(self.max_adv_share_cap),
            "max_depth_utilization_cap": _dec_to_json_float(self.max_depth_utilization_cap),
            "crash_spread_mult": _dec_to_json_float(self.crash_spread_mult),
            "crash_depth_divisor": _dec_to_json_float(self.crash_depth_divisor),
            "max_paired_cost_bp_cap": (
                None if self.max_paired_cost_bp_cap is None else _dec_to_json_float(self.max_paired_cost_bp_cap)
            ),
            "max_accepted_aum_usd": _dec_to_json_float(self.max_accepted_aum_usd),
            "max_accepted_aum_usd_exact": str(self.max_accepted_aum_usd),
            "analytical_ceiling_aum_usd": _dec_to_json_float(self.analytical_ceiling_aum_usd),
            "analytical_ceiling_aum_usd_exact": str(self.analytical_ceiling_aum_usd),
            "bottleneck_coin": self.bottleneck_coin,
            "bottleneck_reason": self.bottleneck_reason,
            "first_depth_breach_aum_usd": (
                None if self.first_depth_breach_aum_usd is None else _dec_to_json_float(self.first_depth_breach_aum_usd)
            ),
            "first_adv_breach_aum_usd": (
                None if self.first_adv_breach_aum_usd is None else _dec_to_json_float(self.first_adv_breach_aum_usd)
            ),
            "paired_cost_strictly_monotonic": self.paired_cost_strictly_monotonic,
            "tiers": [tier.to_dict() for tier in self.tiers],
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
            "fee_schedule_verified": self.fee_schedule_verified,
        }


def evaluate_book_capacity_acceptance(
    book_name: str,
    target_weights: Mapping[str, NumericLike],
    market_depth_and_adv: Mapping[str, Union[MarketLiquiditySpec, Mapping[str, Any]]],
    aum_ladder: Sequence[NumericLike] = CANONICAL_AUM_LADDER,
    *,
    max_adv_share: NumericLike = DEFAULT_MAX_ADV_SHARE,
    max_depth_utilization: NumericLike = DEFAULT_MAX_DEPTH_UTILIZATION,
    crash_spread_mult: NumericLike = DEFAULT_CRASH_SPREAD_MULT,
    crash_depth_divisor: NumericLike = DEFAULT_CRASH_DEPTH_DIVISOR,
    max_paired_cost_bp: Optional[NumericLike] = DEFAULT_MAX_PAIRED_COST_BP,
    min_order_usd: NumericLike = MIN_ORDER_USD,
    venue: str = "hyperliquid",
    live: bool = False,
) -> BookCapacityReport:
    """Evaluate exact paired entry + emergency crash-flatten capacity across an AUM ladder.

    All notional, slippage, fee, depth-utilization, ADV-share, and AUM cutoffs use
    exact `decimal.Decimal` (`ROUND_HALF_UP`) with zero mid fills. Enforces venue-aware
    symbol canonicalization, strict agreement between target symbol, mapping key, and
    `MarketLiquiditySpec.symbol`, and fail-closed rejection of post-normalization collisions.
    """
    _guard_paper_only(live)
    norm_book = _require_non_empty_str(book_name, "book_name")
    norm_book_venue = _require_non_empty_str(venue, "venue").lower()
    if norm_book_venue not in SUPPORTED_VENUES:
        raise ValueError(
            f"UNSUPPORTED_VENUE: {venue!r} not in supported venues {sorted(SUPPORTED_VENUES)}"
        )
    if not isinstance(target_weights, Mapping) or not target_weights:
        raise ValueError("target_weights must be a non-empty mapping of symbol -> signed weight")
    if not isinstance(market_depth_and_adv, Mapping):
        raise ValueError("market_depth_and_adv must be a mapping")
    assert_no_secrets(target_weights, _path="$.target_weights")
    assert_no_secrets(market_depth_and_adv, _path="$.market_depth_and_adv")

    adv_cap = _to_decimal(max_adv_share, "max_adv_share")
    depth_cap = _to_decimal(max_depth_utilization, "max_depth_utilization")
    c_spread_mult = _to_decimal(crash_spread_mult, "crash_spread_mult")
    c_depth_div = _to_decimal(crash_depth_divisor, "crash_depth_divisor")
    min_notional = _q(_to_decimal(min_order_usd, "min_order_usd", allow_zero=True), _USD_Q)
    paired_cap = (
        None
        if max_paired_cost_bp is None
        else _q(_to_decimal(max_paired_cost_bp, "max_paired_cost_bp"), _BP_Q)
    )
    if c_spread_mult < Decimal("1"):
        raise ValueError(f"crash_spread_mult must be >= 1, got {c_spread_mult}")
    if c_depth_div < Decimal("1"):
        raise ValueError(f"crash_depth_divisor must be >= 1, got {c_depth_div}")

    # Validate & parse ascending AUM ladder.
    if not aum_ladder:
        raise ValueError("aum_ladder must contain at least one strictly positive AUM level")
    parsed_ladder: List[Decimal] = []
    for idx, raw_aum in enumerate(aum_ladder):
        aum_dec = _q(_to_decimal(raw_aum, f"aum_ladder[{idx}]"), _USD_Q)
        if parsed_ladder and aum_dec <= parsed_ladder[-1]:
            raise ValueError(
                f"aum_ladder must be strictly ascending: {aum_dec} <= {parsed_ladder[-1]} at index {idx}"
            )
        parsed_ladder.append(aum_dec)

    # 1. Validate & canonicalize EVERY entry in market_depth_and_adv first (fail closed on
    #    key/spec symbol disagreement, post-normalization collisions, or bad numeric fields).
    all_parsed_markets: Dict[str, MarketLiquiditySpec] = {}
    market_raw_key_by_canon: Dict[str, str] = {}
    for raw_key, raw_spec in sorted(market_depth_and_adv.items(), key=lambda kv: str(kv[0])):
        raw_key_str = _require_non_empty_str(raw_key, "market symbol")
        spec = _coerce_market_spec(raw_key_str, raw_spec)
        canon_key = canonicalize_symbol(raw_key_str, venue=spec.venue)
        spec_canon = canonicalize_symbol(spec.symbol, venue=spec.venue)
        if spec.symbol != canon_key or spec_canon != canon_key:
            raise ValueError(
                f"MARKET_SPEC_SYMBOL_MISMATCH: mapping key {raw_key_str!r} (canonical {canon_key!r}) "
                f"disagrees with MarketLiquiditySpec.symbol {spec.symbol!r} (canonical {spec_canon!r})"
            )
        if canon_key in all_parsed_markets:
            raise ValueError(
                f"SYMBOL_CANONICALIZATION_COLLISION: market_depth_and_adv keys "
                f"{market_raw_key_by_canon[canon_key]!r} and {raw_key_str!r} both normalize to {canon_key!r}"
            )
        all_parsed_markets[canon_key] = spec
        market_raw_key_by_canon[canon_key] = raw_key_str

    # 2. Canonicalize ALL target_weights keys & reject any post-normalization collision
    #    (even if one colliding entry has zero weight).
    active_weights_map: Dict[str, Decimal] = {}
    target_raw_key_by_canon: Dict[str, str] = {}
    for raw_sym, raw_w in sorted(target_weights.items(), key=lambda kv: str(kv[0])):
        raw_sym_str = _require_non_empty_str(raw_sym, "symbol")
        w_dec = _to_decimal(raw_w, f"target_weights[{raw_sym_str}]", allow_zero=True, allow_negative=True)
        sym_canon = canonicalize_symbol(raw_sym_str, venue=norm_book_venue)
        if sym_canon in target_raw_key_by_canon:
            raise ValueError(
                f"SYMBOL_CANONICALIZATION_COLLISION: target_weights keys "
                f"{target_raw_key_by_canon[sym_canon]!r} and {raw_sym_str!r} both normalize to {sym_canon!r}"
            )
        target_raw_key_by_canon[sym_canon] = raw_sym_str
        if w_dec != 0:
            active_weights_map[sym_canon] = w_dec

    active_weights: List[Tuple[str, Decimal]] = sorted(active_weights_map.items(), key=lambda kv: kv[0])
    if not active_weights:
        raise ValueError("target_weights must contain at least one non-zero active leg")

    # 3. Bind each canonicalized active target symbol strictly to its identically named market spec.
    parsed_markets: Dict[str, MarketLiquiditySpec] = {}
    missing_symbols: List[str] = []
    for sym, _ in active_weights:
        if sym in all_parsed_markets:
            spec = all_parsed_markets[sym]
            if spec.symbol != sym:
                raise ValueError(
                    f"MARKET_SPEC_SYMBOL_MISMATCH: target symbol {sym!r} != MarketLiquiditySpec.symbol {spec.symbol!r}"
                )
            parsed_markets[sym] = spec
        else:
            missing_symbols.append(sym)

    with localcontext() as ctx:
        ctx.prec = _DEC_PREC
        ctx.rounding = ROUND_HALF_UP

        gross_weight = sum((abs(w) for _, w in active_weights), Decimal("0"))
        net_weight = sum((w for _, w in active_weights), Decimal("0"))
        max_single_weight = max(abs(w) for _, w in active_weights)
        sym_set = {sym for sym, _ in active_weights}
        includes_hype_hedge = "@107" in sym_set and "HYPE" in sym_set

        # Analytical continuous depth + ADV binding ceiling across all active legs.
        if missing_symbols:
            analytical_ceiling = Decimal("0.00")
            bottleneck_coin = missing_symbols[0]
            bottleneck_reason = "MISSING_MARKET_LIQUIDITY"
        else:
            analytical_ceiling_raw: Optional[Decimal] = None
            bottleneck_coin = ""
            bottleneck_reason = "UNCONSTRAINED"
            for sym, w_dec in active_weights:
                spec = parsed_markets[sym]
                abs_w = abs(w_dec)
                depth_limit_aum = (depth_cap * spec.depth_usd) / abs_w
                adv_limit_aum = (adv_cap * spec.adv_usd) / abs_w
                if depth_limit_aum <= adv_limit_aum:
                    leg_ceiling = depth_limit_aum
                    leg_reason = "DEPTH_CEILING"
                else:
                    leg_ceiling = adv_limit_aum
                    leg_reason = "ADV_1PCT_CAP"
                if analytical_ceiling_raw is None or leg_ceiling < analytical_ceiling_raw:
                    analytical_ceiling_raw = leg_ceiling
                    bottleneck_coin = sym
                    bottleneck_reason = leg_reason
            analytical_ceiling = _q(analytical_ceiling_raw or Decimal("0"), _USD_Q)

        tiers: List[AumTierEvaluation] = []
        first_depth_breach_aum: Optional[Decimal] = None
        first_adv_breach_aum: Optional[Decimal] = None

        for aum_usd in parsed_ladder:
            leg_evals: List[LegCapacityEvaluation] = []
            depth_breach_legs: List[str] = []
            adv_breach_legs: List[str] = []
            crash_depth_breach_count = 0
            below_min_legs: List[str] = []

            total_notional = Decimal("0")
            weighted_entry_slip = Decimal("0")
            weighted_entry_total = Decimal("0")
            weighted_crash_slip = Decimal("0")
            weighted_crash_total = Decimal("0")
            weighted_paired_slip = Decimal("0")
            weighted_paired_total = Decimal("0")
            total_paired_cost_usd = Decimal("0")

            worst_depth_util = Decimal("0")
            worst_depth_coin = ""
            worst_adv_share = Decimal("0")
            worst_adv_coin = ""

            for sym, w_dec in active_weights:
                if sym not in parsed_markets:
                    continue
                spec = parsed_markets[sym]
                abs_w = abs(w_dec)
                side = "LONG" if w_dec > 0 else "SHORT"
                exact_notional = aum_usd * abs_w
                notional_q = _q(exact_notional, _USD_Q)

                depth_util = exact_notional / spec.depth_usd
                adv_share = exact_notional / spec.adv_usd
                crash_depth = spec.depth_usd / c_depth_div
                crash_depth_util = exact_notional / crash_depth

                sqrt_adv = adv_share.sqrt()

                # Entry slippage (executable spread + L2 depth walk + sqrt-ADV impact + depth overflow)
                entry_walk = DEPTH_WALK_SLOPE * spec.half_spread_bp * depth_util
                entry_ac = AC_IMPACT_COEFF * spec.daily_vol * sqrt_adv * BP_PER_UNIT
                entry_overflow = (
                    ENTRY_DEPTH_OVERFLOW_BP * (depth_util - Decimal("1"))
                    if depth_util > Decimal("1")
                    else Decimal("0")
                )
                entry_slip_bp = spec.half_spread_bp + entry_walk + entry_ac + entry_overflow
                entry_total_bp = entry_slip_bp + spec.taker_fee_bp

                # Emergency crash-flatten reduction slippage (3x spread / depth / 5 / 2x vol)
                crash_hspread = c_spread_mult * spec.half_spread_bp
                crash_walk = DEPTH_WALK_SLOPE * crash_hspread * crash_depth_util
                crash_ac = AC_IMPACT_COEFF * (CRASH_VOL_MULT * spec.daily_vol) * sqrt_adv * BP_PER_UNIT
                crash_overflow = (
                    CRASH_DEPTH_OVERFLOW_BP * (crash_depth_util - Decimal("1"))
                    if crash_depth_util > Decimal("1")
                    else Decimal("0")
                )
                crash_slip_bp = crash_hspread + crash_walk + crash_ac + crash_overflow
                crash_total_bp = crash_slip_bp + spec.taker_fee_bp

                paired_slip_bp = entry_slip_bp + crash_slip_bp
                paired_total_bp = entry_total_bp + crash_total_bp
                paired_cost_usd = (exact_notional * paired_total_bp) / BP_PER_UNIT

                depth_breach = exact_notional > (depth_cap * spec.depth_usd)
                adv_breach = exact_notional > (adv_cap * spec.adv_usd)
                crash_breach = exact_notional > crash_depth
                below_min = exact_notional < min_notional

                if depth_breach:
                    depth_breach_legs.append(sym)
                if adv_breach:
                    adv_breach_legs.append(sym)
                if crash_breach:
                    crash_depth_breach_count += 1
                if below_min:
                    below_min_legs.append(sym)

                if depth_util > worst_depth_util:
                    worst_depth_util = depth_util
                    worst_depth_coin = sym
                if adv_share > worst_adv_share:
                    worst_adv_share = adv_share
                    worst_adv_coin = sym

                total_notional += exact_notional
                weighted_entry_slip += exact_notional * entry_slip_bp
                weighted_entry_total += exact_notional * entry_total_bp
                weighted_crash_slip += exact_notional * crash_slip_bp
                weighted_crash_total += exact_notional * crash_total_bp
                weighted_paired_slip += exact_notional * paired_slip_bp
                weighted_paired_total += exact_notional * paired_total_bp
                total_paired_cost_usd += paired_cost_usd

                leg_evals.append(
                    LegCapacityEvaluation(
                        symbol=sym,
                        side=side,
                        target_weight=_q(w_dec, _RATIO_Q),
                        notional_usd=notional_q,
                        depth_usd=spec.depth_usd,
                        crash_depth_usd=_q(crash_depth, _USD_Q),
                        adv_usd=spec.adv_usd,
                        depth_utilization=_q(depth_util, _RATIO_Q),
                        crash_depth_utilization=_q(crash_depth_util, _RATIO_Q),
                        adv_share=_q(adv_share, _RATIO_Q),
                        entry_slippage_bp=_q(entry_slip_bp, _BP_Q),
                        entry_fee_bp=spec.taker_fee_bp,
                        entry_total_cost_bp=_q(entry_total_bp, _BP_Q),
                        crash_reduction_slippage_bp=_q(crash_slip_bp, _BP_Q),
                        reduction_fee_bp=spec.taker_fee_bp,
                        crash_reduction_total_cost_bp=_q(crash_total_bp, _BP_Q),
                        paired_slippage_bp=_q(paired_slip_bp, _BP_Q),
                        paired_round_trip_cost_bp=_q(paired_total_bp, _BP_Q),
                        paired_cost_usd=_q(paired_cost_usd, _USD_Q),
                        depth_breach=depth_breach,
                        adv_breach=adv_breach,
                        crash_depth_breach=crash_breach,
                        below_min_notional=below_min,
                    )
                )

            if total_notional > 0:
                agg_entry_slip = _q(weighted_entry_slip / total_notional, _BP_Q)
                agg_entry_total = _q(weighted_entry_total / total_notional, _BP_Q)
                agg_crash_slip = _q(weighted_crash_slip / total_notional, _BP_Q)
                agg_crash_total = _q(weighted_crash_total / total_notional, _BP_Q)
                agg_paired_slip = _q(weighted_paired_slip / total_notional, _BP_Q)
                agg_paired_total = _q(weighted_paired_total / total_notional, _BP_Q)
            else:
                agg_entry_slip = _q(Decimal("0"), _BP_Q)
                agg_entry_total = _q(Decimal("0"), _BP_Q)
                agg_crash_slip = _q(Decimal("0"), _BP_Q)
                agg_crash_total = _q(Decimal("0"), _BP_Q)
                agg_paired_slip = _q(Decimal("0"), _BP_Q)
                agg_paired_total = _q(Decimal("0"), _BP_Q)

            reasons: List[str] = []
            if missing_symbols:
                reasons.append("MISSING_MARKET_LIQUIDITY")
            if depth_breach_legs:
                reasons.append("DEPTH_BREACH")
                if first_depth_breach_aum is None:
                    first_depth_breach_aum = aum_usd
            if adv_breach_legs:
                reasons.append("ADV_1PCT_BREACH")
                if first_adv_breach_aum is None:
                    first_adv_breach_aum = aum_usd
            if paired_cap is not None and not missing_symbols and agg_paired_total > paired_cap:
                reasons.append("PAIRED_COST_EXCEEDED")

            tier_accepted = len(reasons) == 0
            tiers.append(
                AumTierEvaluation(
                    aum_usd=aum_usd,
                    gross_notional_usd=_q(total_notional, _USD_Q),
                    gross_leverage=_q(gross_weight, _RATIO_Q),
                    active_leg_count=len(active_weights),
                    entry_slippage_bp=agg_entry_slip,
                    entry_total_cost_bp=agg_entry_total,
                    crash_reduction_slippage_bp=agg_crash_slip,
                    crash_reduction_total_cost_bp=agg_crash_total,
                    paired_slippage_bp=agg_paired_slip,
                    paired_round_trip_cost_bp=agg_paired_total,
                    paired_cost_usd=_q(total_paired_cost_usd, _USD_Q),
                    depth_breach_count=len(depth_breach_legs),
                    depth_breach_legs=tuple(depth_breach_legs),
                    adv_breach_count=len(adv_breach_legs),
                    adv_breach_legs=tuple(adv_breach_legs),
                    crash_depth_breach_count=crash_depth_breach_count,
                    missing_market_legs=tuple(missing_symbols),
                    below_min_notional_legs=tuple(below_min_legs),
                    max_depth_utilization=_q(worst_depth_util, _RATIO_Q),
                    max_depth_coin=worst_depth_coin,
                    max_adv_share=_q(worst_adv_share, _RATIO_Q),
                    max_adv_coin=worst_adv_coin,
                    accepted=tier_accepted,
                    rejection_reasons=tuple(reasons),
                    legs=tuple(leg_evals),
                )
            )

        # Monotonic prefix capacity (apex/hl_capacity.py:144-151): largest AUM before first failure.
        max_accepted = Decimal("0.00")
        for tier in tiers:
            if not tier.accepted:
                break
            max_accepted = tier.aum_usd

        # Verify strict monotonicity of paired round-trip cost bps across ascending AUM rungs.
        paired_monotonic = True
        if not missing_symbols and len(tiers) >= 2:
            for prev_t, cur_t in zip(tiers, tiers[1:]):
                if cur_t.paired_round_trip_cost_bp <= prev_t.paired_round_trip_cost_bp:
                    paired_monotonic = False
                    break

        return BookCapacityReport(
            book_name=norm_book,
            active_leg_count=len(active_weights),
            gross_weight=_q(gross_weight, _RATIO_Q),
            net_weight=_q(net_weight, _RATIO_Q),
            max_single_leg_weight=_q(max_single_weight, _RATIO_Q),
            includes_hype_hedge=includes_hype_hedge,
            max_adv_share_cap=_q(adv_cap, _RATIO_Q),
            max_depth_utilization_cap=_q(depth_cap, _RATIO_Q),
            crash_spread_mult=_q(c_spread_mult, _RATIO_Q),
            crash_depth_divisor=_q(c_depth_div, _RATIO_Q),
            max_paired_cost_bp_cap=paired_cap,
            max_accepted_aum_usd=max_accepted,
            analytical_ceiling_aum_usd=analytical_ceiling,
            bottleneck_coin=bottleneck_coin,
            bottleneck_reason=bottleneck_reason,
            first_depth_breach_aum_usd=first_depth_breach_aum,
            first_adv_breach_aum_usd=first_adv_breach_aum,
            paired_cost_strictly_monotonic=paired_monotonic,
            tiers=tuple(tiers),
        )


# ---------------------------------------------------------------------------
# Component 3: Canonical Hyperliquid L2 Snapshot, 4 Canonical Target Books & Summary
# ---------------------------------------------------------------------------


def canonical_market_liquidity() -> Dict[str, MarketLiquiditySpec]:
    """Deterministic Hyperliquid L2 depth + 24h ADV benchmark table.

    Calibrated to `docs/HL_EDGE.md:4786-4800` (recorded 20-level tape where
    `@107` spot HYPE and `HYPE` perp fail depth at `$500k` for `hl_core`, and
    `TRX` breaches `1%` ADV at `$1M`). Base fees remain explicitly flagged
    `FEE_SCHEDULE_VERIFIED = False` per `apex/venue_profiles.py`.
    """
    specs: Tuple[MarketLiquiditySpec, ...] = (
        MarketLiquiditySpec("BTC", Decimal("12000000"), Decimal("2500000000"), Decimal("0.40"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.028"), "perp", "hyperliquid", True),
        MarketLiquiditySpec("ETH", Decimal("8500000"), Decimal("1500000000"), Decimal("0.50"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.034"), "perp", "hyperliquid", True),
        MarketLiquiditySpec("SOL", Decimal("4500000"), Decimal("750000000"), Decimal("0.70"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.045"), "perp", "hyperliquid", True),
        MarketLiquiditySpec("XRP", Decimal("2600000"), Decimal("450000000"), Decimal("0.85"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.046"), "perp", "hyperliquid", True),
        MarketLiquiditySpec("DOGE", Decimal("2200000"), Decimal("400000000"), Decimal("0.90"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.052"), "perp", "hyperliquid", True),
        MarketLiquiditySpec("BNB", Decimal("1800000"), Decimal("220000000"), Decimal("0.95"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.032"), "perp", "hyperliquid", True),
        MarketLiquiditySpec("SUI", Decimal("1400000"), Decimal("180000000"), Decimal("1.10"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.058"), "perp", "hyperliquid", True),
        MarketLiquiditySpec("AVAX", Decimal("1200000"), Decimal("140000000"), Decimal("1.15"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.048"), "perp", "hyperliquid", True),
        MarketLiquiditySpec("ADA", Decimal("1100000"), Decimal("130000000"), Decimal("1.15"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.046"), "perp", "hyperliquid", True),
        MarketLiquiditySpec("LINK", Decimal("1000000"), Decimal("110000000"), Decimal("1.20"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.045"), "perp", "hyperliquid", True),
        MarketLiquiditySpec("LTC", Decimal("950000"), Decimal("105000000"), Decimal("1.25"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.039"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("BCH", Decimal("720000"), Decimal("88000000"), Decimal("1.35"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.042"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("AAVE", Decimal("480000"), Decimal("75000000"), Decimal("1.45"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.050"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("UNI", Decimal("420000"), Decimal("60000000"), Decimal("1.55"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.048"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("ARB", Decimal("400000"), Decimal("55000000"), Decimal("1.60"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.052"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("NEAR", Decimal("360000"), Decimal("48000000"), Decimal("1.65"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.054"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("ATOM", Decimal("350000"), Decimal("44000000"), Decimal("1.70"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.049"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("APT", Decimal("340000"), Decimal("42000000"), Decimal("1.75"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.055"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("OP", Decimal("320000"), Decimal("38000000"), Decimal("1.80"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.056"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("INJ", Decimal("310000"), Decimal("36000000"), Decimal("1.85"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.058"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("SEI", Decimal("300000"), Decimal("34000000"), Decimal("1.90"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.060"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("FIL", Decimal("290000"), Decimal("30000000"), Decimal("1.95"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.054"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("TIA", Decimal("280000"), Decimal("24000000"), Decimal("2.00"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.062"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("TRX", Decimal("260000"), Decimal("8500000"), Decimal("2.10"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.032"), "perp", "hyperliquid", False),
        MarketLiquiditySpec("HYPE", Decimal("190000"), Decimal("180000000"), Decimal("1.30"), DEFAULT_PERP_TAKER_FEE_BP, Decimal("0.060"), "perp", "hyperliquid", True),
        MarketLiquiditySpec("@107", Decimal("165000"), Decimal("45000000"), Decimal("1.65"), DEFAULT_SPOT_TAKER_FEE_BP, Decimal("0.060"), "spot", "hyperliquid", False),
    )
    return {s.symbol: s for s in specs}


def canonical_target_books() -> Dict[str, Dict[str, Decimal]]:
    """Return the 4 canonical APEX target books for exact-book capacity sweeping.

    1. `hl_core`: Core carry book + HYPE spot/perp hedge (`@107` `+0.42`, `HYPE` `-0.42`).
    2. `stack_core`: 3x carry + `bayes_band`, omitting the HYPE hedge (`docs/HL_EDGE.md:4799`).
    3. `pilot_core`: Mainnet pilot envelope (strict `5%` per-coin cap, `<= 2x` gross, no hedge).
    4. `apex_prime_v3`: Wave 10 1.0x institutional superstack diversified across deep majors.
    """
    return {
        "hl_core": {
            # HYPE spot/perp hedge (thin 20-level L2 bottleneck at $500k)
            "@107": Decimal("0.42"),
            "HYPE": Decimal("-0.42"),
            # Inverse-vol dollar-neutral carry perps (1.00x gross)
            "BTC": Decimal("0.10"),
            "ETH": Decimal("0.09"),
            "SOL": Decimal("0.08"),
            "LINK": Decimal("0.07"),
            "AAVE": Decimal("0.06"),
            "UNI": Decimal("0.05"),
            "ARB": Decimal("0.05"),
            "TRX": Decimal("-0.11"),
            "LTC": Decimal("-0.09"),
            "DOGE": Decimal("-0.08"),
            "XRP": Decimal("-0.07"),
            "OP": Decimal("-0.06"),
            "NEAR": Decimal("-0.05"),
            "TIA": Decimal("-0.04"),
        },
        "stack_core": {
            # 3x carry + bayes_band (0.25), NO HYPE hedge -> avoids $500k HYPE depth cliff
            "BTC": Decimal("0.24"),
            "ETH": Decimal("0.22"),
            "SOL": Decimal("0.18"),
            "XRP": Decimal("0.14"),
            "SUI": Decimal("0.12"),
            "LINK": Decimal("0.12"),
            "AVAX": Decimal("0.10"),
            "AAVE": Decimal("0.10"),
            "DOGE": Decimal("-0.14"),
            "LTC": Decimal("-0.14"),
            "TRX": Decimal("-0.14"),
            "ARB": Decimal("-0.12"),
            "OP": Decimal("-0.12"),
            "UNI": Decimal("-0.10"),
            "NEAR": Decimal("-0.10"),
            "TIA": Decimal("-0.10"),
        },
        "pilot_core": {
            # Mainnet pilot envelope (apex/fund/pilot_twin.py): 5% hard per-coin cap,
            # <= 2.0x gross, no HYPE hedge -> equal-weight dollar-neutral 1.20x gross.
            "BTC": Decimal("0.05"),
            "ETH": Decimal("0.05"),
            "SOL": Decimal("0.05"),
            "XRP": Decimal("0.05"),
            "DOGE": Decimal("0.05"),
            "BNB": Decimal("0.05"),
            "SUI": Decimal("0.05"),
            "AVAX": Decimal("0.05"),
            "ADA": Decimal("0.05"),
            "LINK": Decimal("0.05"),
            "LTC": Decimal("0.05"),
            "BCH": Decimal("0.05"),
            "AAVE": Decimal("-0.05"),
            "UNI": Decimal("-0.05"),
            "ARB": Decimal("-0.05"),
            "NEAR": Decimal("-0.05"),
            "ATOM": Decimal("-0.05"),
            "APT": Decimal("-0.05"),
            "OP": Decimal("-0.05"),
            "INJ": Decimal("-0.05"),
            "SEI": Decimal("-0.05"),
            "FIL": Decimal("-0.05"),
            "TIA": Decimal("-0.05"),
            "TRX": Decimal("-0.05"),
        },
        "apex_prime_v3": {
            # Wave 10 All-Weather Superstack: 1.00x gross, market-neutral across 12 top majors
            "BTC": Decimal("0.17"),
            "ETH": Decimal("0.14"),
            "SOL": Decimal("0.10"),
            "AAVE": Decimal("0.05"),
            "LINK": Decimal("0.04"),
            "XRP": Decimal("-0.10"),
            "DOGE": Decimal("-0.09"),
            "BNB": Decimal("-0.08"),
            "SUI": Decimal("-0.08"),
            "AVAX": Decimal("-0.06"),
            "ADA": Decimal("-0.05"),
            "LTC": Decimal("-0.04"),
        },
    }


def build_fencing_capacity_summary(
    *,
    books: Optional[Mapping[str, Mapping[str, NumericLike]]] = None,
    market_depth_and_adv: Optional[Mapping[str, Union[MarketLiquiditySpec, Mapping[str, Any]]]] = None,
    aum_ladder: Sequence[NumericLike] = CANONICAL_AUM_LADDER,
    live: bool = False,
) -> Dict[str, Any]:
    """Run the network-partition fencing drill + exact capacity sweep for all 4 canonical books.

    Returns a strictly RFC-8259 JSON-ready dictionary (`allow_nan=False`) carrying
    provenance metadata, fencing drill telemetry, per-book exact capacity metrics,
    and a tamper-evident 64-hex `summary_sha256`.
    """
    _guard_paper_only(live)

    target_books = canonical_target_books() if books is None else books
    liquidity = canonical_market_liquidity() if market_depth_and_adv is None else market_depth_and_adv

    drill = FencedExecutionBoundary.partition_drill_replay(live=live)

    book_reports: Dict[str, Dict[str, Any]] = {}
    capacity_comparison: List[Dict[str, Any]] = []

    ordered_names = [b for b in CANONICAL_BOOKS if b in target_books] + [
        b for b in sorted(target_books.keys()) if b not in CANONICAL_BOOKS
    ]

    for bname in ordered_names:
        rep = evaluate_book_capacity_acceptance(
            book_name=bname,
            target_weights=target_books[bname],
            market_depth_and_adv=liquidity,
            aum_ladder=aum_ladder,
            live=live,
        )
        rep_dict = rep.to_dict()
        book_reports[bname] = rep_dict
        accepted_tier = next((t for t in rep.tiers if t.aum_usd == rep.max_accepted_aum_usd), None)
        capacity_comparison.append(
            {
                "book_name": bname,
                "active_leg_count": rep.active_leg_count,
                "gross_weight": _dec_to_json_float(rep.gross_weight),
                "includes_hype_hedge": rep.includes_hype_hedge,
                "max_accepted_aum_usd": _dec_to_json_float(rep.max_accepted_aum_usd),
                "max_accepted_aum_usd_exact": str(rep.max_accepted_aum_usd),
                "analytical_ceiling_aum_usd": _dec_to_json_float(rep.analytical_ceiling_aum_usd),
                "analytical_ceiling_aum_usd_exact": str(rep.analytical_ceiling_aum_usd),
                "bottleneck_coin": rep.bottleneck_coin,
                "bottleneck_reason": rep.bottleneck_reason,
                "first_depth_breach_aum_usd": (
                    None if rep.first_depth_breach_aum_usd is None else _dec_to_json_float(rep.first_depth_breach_aum_usd)
                ),
                "first_adv_breach_aum_usd": (
                    None if rep.first_adv_breach_aum_usd is None else _dec_to_json_float(rep.first_adv_breach_aum_usd)
                ),
                "paired_cost_at_max_accepted_bp": (
                    None
                    if accepted_tier is None
                    else _dec_to_json_float(accepted_tier.paired_round_trip_cost_bp)
                ),
                "entry_slip_at_max_accepted_bp": (
                    None if accepted_tier is None else _dec_to_json_float(accepted_tier.entry_slippage_bp)
                ),
                "crash_reduction_slip_at_max_accepted_bp": (
                    None
                    if accepted_tier is None
                    else _dec_to_json_float(accepted_tier.crash_reduction_slippage_bp)
                ),
                "paired_cost_strictly_monotonic": rep.paired_cost_strictly_monotonic,
            }
        )

    parsed_ladder_floats = [_dec_to_json_float(_q(_to_decimal(x, "aum"), _USD_Q)) for x in aum_ladder]

    body: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "engine_id": "wave16b_fencing_capacity_harness",
        "archaeology_rank": 6,
        "execution_mode": EXECUTION_MODE,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "provenance_tier": PROVENANCE_TIER,
        "is_live_data": False,
        "live_claims": False,
        "ccxt_quiet": dict(CCXT_QUIET),
        "aum_ladder_usd": parsed_ladder_floats,
        "capacity_policy": {
            "max_adv_share": _dec_to_json_float(DEFAULT_MAX_ADV_SHARE),
            "max_depth_utilization": _dec_to_json_float(DEFAULT_MAX_DEPTH_UTILIZATION),
            "crash_spread_mult": _dec_to_json_float(DEFAULT_CRASH_SPREAD_MULT),
            "crash_depth_divisor": _dec_to_json_float(DEFAULT_CRASH_DEPTH_DIVISOR),
            "max_paired_cost_bp": _dec_to_json_float(DEFAULT_MAX_PAIRED_COST_BP),
            "min_order_usd": _dec_to_json_float(MIN_ORDER_USD),
            "no_mid_fills": True,
        },
        "fencing_partition_drill": drill.to_dict(),
        "capacity_comparison": capacity_comparison,
        "books": book_reports,
    }

    digest = _sha256_canonical(body)
    summary = dict(body)
    summary["summary_sha256"] = digest
    assert_no_secrets(summary)
    # Fail-closed RFC-8259 check before returning.
    json.dumps(summary, allow_nan=False, sort_keys=True)
    return summary


__all__ = [
    "AC_IMPACT_COEFF",
    "AumTierEvaluation",
    "BP_PER_UNIT",
    "BookCapacityReport",
    "BoundaryAuditReceipt",
    "CANONICAL_AUM_LADDER",
    "CANONICAL_BOOKS",
    "CCXT_QUIET",
    "CRASH_DEPTH_OVERFLOW_BP",
    "CRASH_VOL_MULT",
    "DEFAULT_BUILDER_TAKER_FEE_BP",
    "DEFAULT_CRASH_DEPTH_DIVISOR",
    "DEFAULT_CRASH_SPREAD_MULT",
    "DEFAULT_DAILY_VOL",
    "DEFAULT_MAX_ADV_SHARE",
    "DEFAULT_MAX_DEPTH_UTILIZATION",
    "DEFAULT_MAX_PAIRED_COST_BP",
    "DEFAULT_PERP_TAKER_FEE_BP",
    "DEFAULT_SPOT_TAKER_FEE_BP",
    "DEPTH_WALK_SLOPE",
    "ENTRY_DEPTH_OVERFLOW_BP",
    "EXECUTION_MODE",
    "FEE_SCHEDULE_VERIFIED",
    "FencedExecutionBoundary",
    "FencedLease",
    "FencedOrderRequest",
    "GENESIS_RECEIPT_HASH",
    "LIVE_ORDER_CAPABLE",
    "LegCapacityEvaluation",
    "LogicalIntentJournalEntry",
    "MIN_ORDER_USD",
    "MarketLiquiditySpec",
    "PAPER_SHADOW_ONLY",
    "PROVENANCE_TIER",
    "PartitionDrillReport",
    "SCHEMA_VERSION",
    "SUPPORTED_VENUES",
    "SharedIntentJournal",
    "assert_no_secrets",
    "build_fencing_capacity_summary",
    "canonical_market_liquidity",
    "canonical_target_books",
    "canonicalize_symbol",
    "derive_cloid",
    "derive_logical_order_id",
    "evaluate_book_capacity_acceptance",
    "live_order_capable",
    "partition_drill_replay",
    "to_json_safe",
    "to_strict_json",
]
