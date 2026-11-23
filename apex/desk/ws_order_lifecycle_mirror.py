"""APEX Wave 16B Engine #1 (Archaeology Rank #4) — Read-Only WebSocket Private
Order Lifecycle Mirror & Paper Post-Only Execution Router.

================================================================================
FORMAL SPECIFICATION (docs/GROUND_TRUTH.md §0, §1, §4, §6 & AGENTS.md Benchmark)
================================================================================

1. Purpose & Architectural Bridge
   Solves ``gpt-6.2-sol (high)`` Archaeology Rank #4 by bridging deterministic
   pre-send ``cloid`` journaling (``apex/desk/venue_spine.py::SentJournal``)
   with:
     (a) ``OrderLifecycleMirror`` — a strictly read-only, deterministic private
         WebSocket order-lifecycle state machine mirroring exchange events
         (``ACK``, ``PARTIAL_FILL``, ``FILL``, ``CANCEL_ACK``,
         ``POST_ONLY_REJECT``, ``EXPIRED``, ``SEQ_GAP``, ``DISCONNECT``),
         enforcing sequence-gap fail-closed halts, REST snapshot reconciliation,
         cancel-vs-fill race safety, foreign-order alerting, paired one-leg
         orphan exposure detection, and a tamper-evident SHA-256 event chain.
     (b) ``PaperPostOnlyRouter`` — an offline paper post-only (ALO) execution
         router with bounded timeout (``ttl_ms``), strict stale-book and
         causal arrival-latency guards, tick/lot precision rounding, and
         explicit fallback IOC taker crossing on unfilled remainder, measuring
         exact Implementation Shortfall (IS) in basis points against an
         Immediate IOC benchmark with full HL_EDGE 145 / C318 honesty (never
         masking or clamping negative savings vs immediate IOC).

2. Constitutional Execution Safety & Purity Invariants
   - ``EXECUTION_MODE = "PAPER_SHADOW_ONLY"``
   - ``LIVE_ORDER_CAPABLE = False``
   - ``FEE_SCHEDULE_VERIFIED = False`` (base-tier estimates per GROUND_TRUTH §1)
   - ``ADVISORY_ONLY = True``
   - ``MAX_BBO_AGE_MS = 30_000`` (30 s quote freshness bar, GROUND_TRUTH §6.1)
   - Passing ``live=True`` to any constructor, routing method, or replay helper
     MUST fail closed with ``PermissionError``.
   - 100% pure Python stdlib ONLY: zero third-party packages, zero network I/O,
     zero disk I/O, zero ambient wall-clock reads (``now_ms`` / ``decision_ts_ms``
     are always explicit integer inputs), zero signing/secret reads, exact
     ``decimal.Decimal`` (``ROUND_HALF_UP``) monetary/qty/shortfall arithmetic,
     and strict RFC-8259 JSON serialization (``allow_nan=False``, ``-0.0``
     normalized to ``0.0``).

3. Order-Lifecycle State Machine & Crash/Disconnect Invariants (§0.3)
   Tracked states (``OrderState``):
     - ``INTENT_RECORDED``         : Pre-send ``cloid`` recorded before wire send
                                     (``filled_qty = 0``, ``open_qty = 0``).
     - ``OPEN``                    : ``ACK`` confirmed by venue
                                     (``open_qty = sent_qty - filled_qty``).
     - ``PARTIALLY_FILLED``        : ``0 < filled_qty < sent_qty``; remainder
                                     still resting on book.
     - ``CANCEL_PENDING_UNCERTAIN``: Cancel transmitted via ``record_cancel_sent``
                                     while ``CANCEL_ACK`` has not yet arrived.
                                     Invariant: order remains potentially fillable
                                     (``exposure_uncertain = True``); NEVER assume
                                     a cancel succeeded before ``CANCEL_ACK`` or
                                     authoritative REST reconciliation!
     - ``CANCEL_REJECTED_FILLED``  : Late ``FILL`` (or cumulative ``PARTIAL_FILL``
                                     reaching ``sent_qty``) arrived AFTER cancel
                                     was sent. Terminal filled state preserving
                                     exact ``filled_qty == sent_qty``,
                                     ``remaining_qty == 0``, zero double-count.
                                     Any subsequent late ``CANCEL_ACK`` echo is
                                     safely ignored without mutating fills/state.
     - ``FILLED``                  : Terminal fully filled (``remaining_qty == 0``).
     - ``CANCELLED``               : Terminal ``CANCEL_ACK`` confirmed; prior
                                     partial fills are strictly preserved and
                                     ``cancelled_qty = sent_qty - filled_qty``.
     - ``POST_ONLY_REJECTED``      : Venue rejected post-only (ALO) order for
                                     crossing the touch (``filled_qty = 0``).
     - ``EXPIRED``                 : Order expired (TTL/IOC); preserves partials.
     - ``RECONCILED_TERMINAL``     : Terminal state established by authoritative
                                     REST snapshot reconciliation after halt.

   Quantity conservation invariant at every transition:
     ``0 <= filled_qty <= sent_qty``
     ``open_qty + filled_qty + cancelled_qty == sent_qty`` (once ACKed/terminal)
     ``remaining_qty == sent_qty - filled_qty`` (while live/uncertain)
     Any fill pushing ``filled_qty > sent_qty`` fails closed with ``OverfillError``.

4. Concurrency & Failure-Mode Guarantees (§0.3)
   (a) Sequence-Gap & Out-of-Order Guard:
       Every WS frame carries strict monotonic ``seq_num >= 1`` and
       ``arrival_ts_ms >= event_ts_ms``. On ANY ``seq_num != last_seq + 1``
       (gap, duplicate seq, out-of-order) or explicit ``SEQ_GAP`` frame, the
       mirror IMMEDIATELY transitions feed health to ``SEQUENCE_GAP_HALT``:
         ``openings_allowed = False``
         ``reductions_allowed = True``   (risk reductions are NEVER blocked!)
         ``reconcile_required = True``
       Unverified deltas from gapped frames are NOT applied. Openings remain
       blocked until ``reconcile_rest_snapshot(...)`` verifies open orders/fills
       against a fresh, non-rewinding authoritative REST snapshot.
   (b) Disconnect & Foreign-Order Guard:
       ``DISCONNECT`` enters ``DISCONNECTED_HALT`` (``openings_allowed = False``,
       ``reductions_allowed = True``, ``reconcile_required = True``). Any WS
       order event for an unregistered ``cloid`` raises a ``FOREIGN_ORDER_HALT``
       alert (``GROUND_TRUTH.md`` §0.3 / ``mainnet.py:119-132``).
   (c) Duplicate Fill Replay Guard:
       Duplicate ``fill_id`` frames (~3.7% reconnect trade replays, §3) are
       strictly deduplicated so ``filled_qty`` and notional are never doubled.
   (d) Stale-Book & Unarrived Quote Guard (§6.1):
       Every quote carries ``book_ts_ms`` and ``arrival_ts_ms >= book_ts_ms``.
       At ``decision_ts_ms``:
         - ``arrival_ts_ms > decision_ts_ms`` -> REJECT (``UNARRIVED_QUOTE_REJECTED``)
         - ``decision_ts_ms - book_ts_ms > MAX_BBO_AGE_MS`` (30,000 ms) -> REJECT
           (``STALE_BOOK_REJECTED``)
         - ``bid <= 0`` or ``ask <= bid`` -> REJECT.
   (e) One-Leg Orphan Exposure Detector (``pair_id``):
       For paired legs sharing ``pair_id``, computes exact signed USD exposure:
         ``net_orphan_usd = sum_i (s_i * Q_filled_i * P_mark_i)``
       where ``s_i = +1`` for ``BUY`` and ``-1`` for ``SELL``. Whenever one leg
       has filled qty ``> 0`` while a paired hedge leg fails/rejects/cancels/
       expires underfilled AND ``|net_orphan_usd| > max_orphan_usd``, the mirror
       IMMEDIATELY emits a mandatory risk-reducing ``ORPHAN_FALLBACK_CROSS``
       exit (``reduce_only = True``) priced with realistic taker execution (NO
       mid fills):
         - ``SELL`` flatten: ``cross_px = bid * (1 - impact_bp / 10_000)``
         - ``BUY``  flatten: ``cross_px = ask * (1 + impact_bp / 10_000)``
         - ``total_orphan_cost_usd = half_spread_cost_usd + impact_cost_usd + taker_fee_usd``

5. Implementation Shortfall (IS) Accounting & C318 Honesty
   Let ``s = +1`` (``BUY``) or ``-1`` (``SELL``), arrival mid
   ``m_0 = (bid_0 + ask_0) / 2``, rounded target quantity ``Q``, and arrival
   notional ``N_0 = Q * m_0``:
   - Immediate IOC Benchmark (never filled at mid):
       ``p_ioc = ask_0 * (1 + slip_bp / 10^4)``  (BUY)
       ``p_ioc = bid_0 * (1 - slip_bp / 10^4)``  (SELL)
       ``PriceCost_ioc = s * Q * (p_ioc - m_0)``
       ``Fee_ioc       = Q * p_ioc * (taker_fee_bp / 10^4)``
       ``IS_ioc_usd    = PriceCost_ioc + Fee_ioc``
       ``IS_ioc_bp     = (IS_ioc_usd / N_0) * 10^4``
   - Paper Post-Only + Bounded TTL + Fallback IOC:
       ``PriceCost_maker = s * Q_maker * (p_limit - m_0)``
       ``PriceCost_taker = s * Q_taker * (p_fallback - m_0)``
       ``Fee_maker       = Q_maker * p_limit * (maker_fee_bp / 10^4)``
       ``Fee_taker       = Q_taker * p_fallback * (taker_fee_bp / 10^4)``
       ``IS_usd          = PriceCost_maker + PriceCost_taker + Fee_maker + Fee_taker + OrphanCost_usd``
       ``IS_bp           = (IS_usd / N_filled_arrival) * 10^4``
       ``Savings_usd     = IS_ioc_usd - IS_usd``
       ``Savings_bp      = IS_ioc_bp - IS_bp``
   Sign convention:
     - Positive ``IS_bp`` = execution cost relative to arrival mid.
     - Positive ``Savings_bp`` = post-only beat immediate IOC.
     - Negative ``Savings_bp`` = post-only lost to immediate IOC due to adverse
       drift, fallback crossing, or orphan-leg cost. Per HL_EDGE 145 / C318,
       negative savings are ALWAYS reported verbatim and never masked.

6. Tamper-Evident Cryptographic Event Chain
   Every registered intent, cancel-sent mark, WS frame, REST reconciliation,
   and orphan fallback emission extends a deterministic SHA-256 hash chain:
     ``H_0 = "0" * 64``
     ``H_k = sha256(f"{H_{k-1}}|{canonical_rfc8259_json(entry_k)}").hexdigest()``
================================================================================
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_HALF_UP
from enum import Enum
import hashlib
import json
import math
import re
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, Union


# ---------------------------------------------------------------------------
# Constitutional Safety Constants
# ---------------------------------------------------------------------------
SCHEMA_VERSION: str = "APEX_WAVE16B_WS_LIFECYCLE_MIRROR_V1"
EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
LIVE_ORDER_CAPABLE: bool = False
FEE_SCHEDULE_VERIFIED: bool = False
ADVISORY_ONLY: bool = True
PROVENANCE_TIER: str = "PAPER_SHADOW_ONLY"

MAX_BBO_AGE_MS: int = 30_000
MIN_ORDER_USD_DEFAULT: Decimal = Decimal("10.00")
DEFAULT_MAX_ORPHAN_USD: Decimal = Decimal("250.00")
DEFAULT_ORPHAN_FALLBACK_HALF_SPREAD_BP: Decimal = Decimal("2.5000")
GENESIS_CHAIN_HASH: str = "0" * 64

_DEC_ZERO: Decimal = Decimal("0")
_DEC_ONE: Decimal = Decimal("1")
_DEC_TWO: Decimal = Decimal("2")
_DEC_BPS: Decimal = Decimal("10000")

_Q_PX: Decimal = Decimal("0.00000001")
_Q_QTY: Decimal = Decimal("0.00000001")
_Q_USD: Decimal = Decimal("0.000001")
_Q_BP: Decimal = Decimal("0.0001")
_Q_RATE: Decimal = Decimal("0.000001")


# ---------------------------------------------------------------------------
# Fail-Closed Exceptions
# ---------------------------------------------------------------------------
class FeedHaltError(RuntimeError):
    """Raised when an opening order is attempted while feed openings are halted."""


class StaleQuoteError(ValueError):
    """Raised when a BBO or snapshot quote exceeds MAX_BBO_AGE_MS."""


class UnarrivedQuoteError(ValueError):
    """Raised when an event or quote has arrival_ts_ms > decision_ts_ms."""


class DuplicateCloidError(ValueError):
    """Raised when a client order ID is registered twice in the lifecycle mirror."""


class OverfillError(ValueError):
    """Raised when cumulative filled quantity exceeds submitted order quantity."""


class QuantityConservationError(ValueError):
    """Raised when an order transition violates sent == filled + open + cancelled."""


class OrphanFallbackStatus(str, Enum):
    PENDING = "PENDING"
    AMBIGUOUS = "AMBIGUOUS"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    FAILED = "FAILED"


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------
class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class WsEventType(str, Enum):
    ACK = "ACK"
    PARTIAL_FILL = "PARTIAL_FILL"
    FILL = "FILL"
    CANCEL_ACK = "CANCEL_ACK"
    POST_ONLY_REJECT = "POST_ONLY_REJECT"
    EXPIRED = "EXPIRED"
    SEQ_GAP = "SEQ_GAP"
    DISCONNECT = "DISCONNECT"


class OrderState(str, Enum):
    INTENT_RECORDED = "INTENT_RECORDED"
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    CANCEL_PENDING_UNCERTAIN = "CANCEL_PENDING_UNCERTAIN"
    CANCEL_REJECTED_FILLED = "CANCEL_REJECTED_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    POST_ONLY_REJECTED = "POST_ONLY_REJECTED"
    EXPIRED = "EXPIRED"
    RECONCILED_TERMINAL = "RECONCILED_TERMINAL"


TERMINAL_ORDER_STATES: FrozenSet[OrderState] = frozenset({
    OrderState.FILLED,
    OrderState.CANCEL_REJECTED_FILLED,
    OrderState.CANCELLED,
    OrderState.POST_ONLY_REJECTED,
    OrderState.EXPIRED,
    OrderState.RECONCILED_TERMINAL,
})

LIVE_ORDER_STATES: FrozenSet[OrderState] = frozenset({
    OrderState.INTENT_RECORDED,
    OrderState.OPEN,
    OrderState.PARTIALLY_FILLED,
    OrderState.CANCEL_PENDING_UNCERTAIN,
})


class FeedHealthState(str, Enum):
    HEALTHY = "HEALTHY"
    SEQUENCE_GAP_HALT = "SEQUENCE_GAP_HALT"
    DISCONNECTED_HALT = "DISCONNECTED_HALT"
    STALE_FEED_HALT = "STALE_FEED_HALT"
    FOREIGN_ORDER_HALT = "FOREIGN_ORDER_HALT"


# ---------------------------------------------------------------------------
# Venue Fee & Cloid Schedules (Unverified Base Tier — GROUND_TRUTH.md §1)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class VenueFeeSchedule:
    venue: str
    taker_bp: Decimal
    maker_bp: Decimal
    default_slip_bp: Decimal
    cloid_alphabet: str
    cloid_max_len: int
    cloid_uniqueness: str
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    def to_dict(self) -> Dict[str, Any]:
        return {
            "venue": self.venue,
            "taker_bp": _dec_to_json_float(self.taker_bp),
            "maker_bp": _dec_to_json_float(self.maker_bp),
            "default_slip_bp": _dec_to_json_float(self.default_slip_bp),
            "cloid_max_len": int(self.cloid_max_len),
            "cloid_uniqueness": self.cloid_uniqueness,
            "fee_schedule_verified": bool(self.fee_schedule_verified),
        }


VENUE_FEE_SCHEDULES: Mapping[str, VenueFeeSchedule] = {
    "hyperliquid": VenueFeeSchedule(
        venue="hyperliquid",
        taker_bp=Decimal("4.5"),
        maker_bp=Decimal("1.5"),
        default_slip_bp=Decimal("2.0"),
        cloid_alphabet=r"^0x[0-9a-f]{32}$",
        cloid_max_len=34,
        cloid_uniqueness="unverified",
        fee_schedule_verified=False,
    ),
    "hyperliquid_builder_standard": VenueFeeSchedule(
        venue="hyperliquid_builder_standard",
        taker_bp=Decimal("9.0"),
        maker_bp=Decimal("3.0"),
        default_slip_bp=Decimal("3.0"),
        cloid_alphabet=r"^0x[0-9a-f]{32}$",
        cloid_max_len=34,
        cloid_uniqueness="unverified",
        fee_schedule_verified=False,
    ),
    "binance": VenueFeeSchedule(
        venue="binance",
        taker_bp=Decimal("5.0"),
        maker_bp=Decimal("2.0"),
        default_slip_bp=Decimal("2.0"),
        cloid_alphabet=r"^[\.A-Z:/a-z0-9_-]{1,36}$",
        cloid_max_len=36,
        cloid_uniqueness="open_only",
        fee_schedule_verified=False,
    ),
    "okx": VenueFeeSchedule(
        venue="okx",
        taker_bp=Decimal("5.0"),
        maker_bp=Decimal("2.0"),
        default_slip_bp=Decimal("2.0"),
        cloid_alphabet=r"^[A-Za-z0-9]{1,32}$",
        cloid_max_len=32,
        cloid_uniqueness="open_only",
        fee_schedule_verified=False,
    ),
    "bybit": VenueFeeSchedule(
        venue="bybit",
        taker_bp=Decimal("5.5"),
        maker_bp=Decimal("2.0"),
        default_slip_bp=Decimal("2.0"),
        cloid_alphabet=r"^[A-Za-z0-9_-]{1,36}$",
        cloid_max_len=36,
        cloid_uniqueness="account",
        fee_schedule_verified=False,
    ),
    "deribit": VenueFeeSchedule(
        venue="deribit",
        taker_bp=Decimal("3.5"),
        maker_bp=Decimal("1.5"),
        default_slip_bp=Decimal("2.0"),
        cloid_alphabet=r"^[A-Za-z0-9_-]{1,64}$",
        cloid_max_len=64,
        cloid_uniqueness="none",
        fee_schedule_verified=False,
    ),
}


def get_venue_schedule(venue: str) -> VenueFeeSchedule:
    key = _require_non_empty_str("venue", venue).lower()
    if key not in VENUE_FEE_SCHEDULES:
        raise KeyError(
            f"Unknown venue {venue!r}; supported venues: {', '.join(sorted(VENUE_FEE_SCHEDULES))}"
        )
    return VENUE_FEE_SCHEDULES[key]


def encode_deterministic_cloid(venue: str, cycle_id: str, coin: str, leg: str = "") -> str:
    """Encode deterministic venue client order ID matching apex/desk/venue_spine.py."""
    sched = get_venue_schedule(venue)
    cyc = _require_non_empty_str("cycle_id", cycle_id)
    cn = _require_non_empty_str("coin", coin)
    if not isinstance(leg, str):
        raise ValueError(f"leg must be str, got {type(leg).__name__}")
    payload = f"{sched.venue}|{cyc}|{cn}|{leg}".encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    if sched.venue in ("hyperliquid", "hyperliquid_builder_standard"):
        cid = "0x" + digest[:32]
    elif sched.venue == "okx":
        cid = "apx" + digest[:29]
    else:
        max_hash = max(8, min(32, sched.cloid_max_len - 4))
        cid = "apx-" + digest[:max_hash]
    if len(cid) > sched.cloid_max_len or not re.fullmatch(sched.cloid_alphabet, cid):
        raise ValueError(
            f"{sched.venue}: encoded cloid {cid!r} violates profile constraints"
        )
    return cid


# ---------------------------------------------------------------------------
# Security Guard, Strict Validation, Exact Decimal & RFC-8259 JSON Helpers
# ---------------------------------------------------------------------------
_FORBIDDEN_EXACT_TOKENS: FrozenSet[str] = frozenset({
    "secret",
    "seed",
    "mnemonic",
    "passphrase",
    "keystore",
    "xprv",
    "wif",
    "nsec",
})

_FORBIDDEN_COMPACT_SUBSTRINGS: Tuple[str, ...] = (
    "privatekey",
    "privkey",
    "signingkey",
    "secretkey",
    "apisecret",
    "mnemonic",
    "passphrase",
    "seedphrase",
    "recoveryphrase",
    "walletseed",
    "masterseed",
    "hdseed",
    "rawkey",
    "keystore",
    "xprv",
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
    """Recursively reject secret/key/seed/mnemonic field names without echoing values."""
    seen: Set[int] = set()

    def _walk(obj: Any, path: str) -> None:
        if obj is None or isinstance(obj, (str, bytes, bytearray, int, float, bool, Decimal, Enum)):
            return
        oid = id(obj)
        if oid in seen:
            return
        seen.add(oid)
        try:
            if isinstance(obj, Mapping):
                for k, v in obj.items():
                    ks = str(k)
                    child = f"{path}.{ks}"
                    if _is_forbidden_secret_key(ks):
                        raise ValueError(
                            f"Forbidden secret/key field rejected in read-only mirror payload at {child}"
                        )
                    _walk(v, child)
            elif is_dataclass(obj) and not isinstance(obj, type):
                for f in fields(obj):
                    child = f"{path}.{f.name}"
                    if _is_forbidden_secret_key(f.name):
                        raise ValueError(
                            f"Forbidden secret/key field rejected in read-only mirror payload at {child}"
                        )
                    _walk(getattr(obj, f.name), child)
            elif isinstance(obj, (list, tuple, set, frozenset)):
                for idx, item in enumerate(obj):
                    _walk(item, f"{path}[{idx}]")
        finally:
            seen.discard(oid)

    _walk(payload, _path)


def assert_paper_only(live: bool = False) -> None:
    """Fail closed with PermissionError whenever live=True is requested."""
    if not isinstance(live, bool):
        raise TypeError(f"live flag must be bool, got {type(live).__name__}")
    if live:
        raise PermissionError(
            "LIVE execution is strictly forbidden: ws_order_lifecycle_mirror runs "
            "exclusively in PAPER_SHADOW_ONLY mode (LIVE_ORDER_CAPABLE=False)."
        )


def _require_non_empty_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value.strip()


def _require_bool(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be bool, got {type(value).__name__}: {value!r}")
    return value


def _require_int(name: str, value: Any, *, min_val: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a strict int (no bool/float), got {value!r}")
    if value < min_val:
        raise ValueError(f"{name} must be >= {min_val}, got {value!r}")
    return value


def _normalize_zero(d: Decimal) -> Decimal:
    return _DEC_ZERO if d == _DEC_ZERO else d


def to_decimal(
    name: str,
    value: Any,
    *,
    allow_zero: bool = False,
    allow_negative: bool = False,
) -> Decimal:
    """Convert numeric input to finite exact Decimal, rejecting bool/None/NaN/Inf."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a finite numeric value (no bool/None), got {value!r}")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite (no NaN/Inf), got {value!r}")
        dec = Decimal(str(value))
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            raise ValueError(f"{name} must be a non-empty numeric string")
        try:
            dec = Decimal(raw)
        except InvalidOperation as exc:
            raise ValueError(f"{name} is not a valid decimal number: {value!r}") from exc
    else:
        raise ValueError(f"{name} has unsupported numeric type {type(value).__name__}: {value!r}")

    if not dec.is_finite():
        raise ValueError(f"{name} must be finite (no NaN/sNaN/Inf), got {value!r}")
    dec = _normalize_zero(dec)
    if not allow_negative and dec < _DEC_ZERO:
        raise ValueError(f"{name} must be >= 0, got {dec}")
    if not allow_zero and dec == _DEC_ZERO:
        raise ValueError(f"{name} must be strictly > 0, got {dec}")
    return dec


def normalize_side(side: Union[str, OrderSide]) -> OrderSide:
    if isinstance(side, OrderSide):
        return side
    if not isinstance(side, str):
        raise ValueError(f"side must be BUY/SELL, got {side!r}")
    s = side.strip().upper()
    if s in ("BUY", "B", "LONG", "+1"):
        return OrderSide.BUY
    if s in ("SELL", "S", "SHORT", "-1"):
        return OrderSide.SELL
    raise ValueError(f"side must be BUY or SELL, got {side!r}")


def side_sign(side: OrderSide) -> Decimal:
    return _DEC_ONE if side == OrderSide.BUY else -_DEC_ONE


def opposite_side(side: OrderSide) -> OrderSide:
    return OrderSide.SELL if side == OrderSide.BUY else OrderSide.BUY


def q_px(value: Decimal) -> Decimal:
    return _normalize_zero(value.quantize(_Q_PX, rounding=ROUND_HALF_UP))


def q_qty(value: Decimal) -> Decimal:
    return _normalize_zero(value.quantize(_Q_QTY, rounding=ROUND_HALF_UP))


def q_usd(value: Decimal) -> Decimal:
    return _normalize_zero(value.quantize(_Q_USD, rounding=ROUND_HALF_UP))


def q_bp(value: Decimal) -> Decimal:
    return _normalize_zero(value.quantize(_Q_BP, rounding=ROUND_HALF_UP))


def q_rate(value: Decimal) -> Decimal:
    return _normalize_zero(value.quantize(_Q_RATE, rounding=ROUND_HALF_UP))


def round_to_lot(qty: Decimal, lot_size: Decimal) -> Decimal:
    """Round quantity down to exact lot multiple (never over-sizing)."""
    qty_d = to_decimal("qty", qty, allow_zero=True)
    lot_d = to_decimal("lot_size", lot_size)
    steps = (qty_d / lot_d).to_integral_value(rounding=ROUND_DOWN)
    return _normalize_zero(steps * lot_d)


def round_passive_price(price: Decimal, tick_size: Decimal, side: OrderSide) -> Decimal:
    """Round passive post-only limit price away from crossing the touch.

    BUY rests at/below bid (ROUND_FLOOR); SELL rests at/above ask (ROUND_CEILING).
    """
    px_d = to_decimal("price", price)
    tick_d = to_decimal("tick_size", tick_size)
    rounding_mode = ROUND_FLOOR if side == OrderSide.BUY else ROUND_CEILING
    steps = (px_d / tick_d).to_integral_value(rounding=rounding_mode)
    return _normalize_zero(steps * tick_d)


def _dec_to_json_float(value: Optional[Decimal]) -> Optional[float]:
    if value is None:
        return None
    if not value.is_finite():
        raise ValueError(f"Non-finite Decimal cannot be JSON-serialized: {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"Non-finite float derived from Decimal: {value!r}")
    return 0.0 if out == 0.0 else out


def _dec_to_canon_str(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    if not value.is_finite():
        raise ValueError(f"Non-finite Decimal cannot be canonicalized: {value!r}")
    d = _normalize_zero(value)
    return format(d, "f")


def sanitize_for_strict_json(obj: Any) -> Any:
    """Recursively normalize structures into RFC-8259 strict JSON primitives."""
    if obj is None or isinstance(obj, (bool, str)):
        return obj
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, int):
        return int(obj)
    if isinstance(obj, Decimal):
        return _dec_to_json_float(obj)
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float rejected in strict RFC-8259 JSON: {obj!r}")
        return 0.0 if obj == 0.0 else obj
    if isinstance(obj, Mapping):
        return {str(k): sanitize_for_strict_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [sanitize_for_strict_json(v) for v in obj]
    raise TypeError(f"Unsupported type for strict RFC-8259 JSON: {type(obj).__name__}")


def to_strict_json(payload: Any, *, indent: Optional[int] = None) -> str:
    """Serialize payload to strict RFC-8259 JSON (allow_nan=False, deterministic keys)."""
    clean = sanitize_for_strict_json(payload)
    return json.dumps(clean, allow_nan=False, sort_keys=True, indent=indent)


def _canonical_chain_json(entry: Mapping[str, Any]) -> str:
    """Canonical compact RFC-8259 JSON for SHA-256 hash chaining."""
    return json.dumps(
        entry,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _decimal_quantile_p95(values: Sequence[Decimal]) -> Optional[Decimal]:
    """Deterministic Type-7 linear-interpolated 95th percentile in exact Decimal."""
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    if n == 1:
        return q_bp(ordered[0])
    idx = Decimal("0.95") * Decimal(n - 1)
    lo = int(idx.to_integral_value(rounding=ROUND_DOWN))
    hi = min(n - 1, lo + 1)
    frac = idx - Decimal(lo)
    interp = ordered[lo] + frac * (ordered[hi] - ordered[lo])
    return q_bp(interp)


# ---------------------------------------------------------------------------
# Core Data Contracts
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BookQuote:
    """Validated top-of-book snapshot with explicit exchange and arrival timestamps."""

    coin: str
    bid: Decimal
    ask: Decimal
    bid_sz: Decimal
    ask_sz: Decimal
    book_ts_ms: int
    arrival_ts_ms: int
    tick_size: Decimal = Decimal("0.01")
    lot_size: Decimal = Decimal("0.0001")

    def __post_init__(self) -> None:
        object.__setattr__(self, "coin", _require_non_empty_str("coin", self.coin))
        bid_d = to_decimal("bid", self.bid)
        ask_d = to_decimal("ask", self.ask)
        if bid_d >= ask_d:
            raise ValueError(f"Crossed/invalid book: bid ({bid_d}) must be < ask ({ask_d})")
        object.__setattr__(self, "bid", bid_d)
        object.__setattr__(self, "ask", ask_d)
        object.__setattr__(self, "bid_sz", to_decimal("bid_sz", self.bid_sz))
        object.__setattr__(self, "ask_sz", to_decimal("ask_sz", self.ask_sz))
        bts = _require_int("book_ts_ms", self.book_ts_ms, min_val=0)
        ats = _require_int("arrival_ts_ms", self.arrival_ts_ms, min_val=0)
        if ats < bts:
            raise ValueError(
                f"Causal violation: arrival_ts_ms ({ats}) < book_ts_ms ({bts})"
            )
        object.__setattr__(self, "book_ts_ms", bts)
        object.__setattr__(self, "arrival_ts_ms", ats)
        object.__setattr__(self, "tick_size", to_decimal("tick_size", self.tick_size))
        object.__setattr__(self, "lot_size", to_decimal("lot_size", self.lot_size))

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / _DEC_TWO

    @property
    def half_spread_bp(self) -> Decimal:
        return q_bp(((self.ask - self.bid) / (self.bid + self.ask)) * _DEC_BPS)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "coin": self.coin,
            "bid": _dec_to_json_float(self.bid),
            "ask": _dec_to_json_float(self.ask),
            "mid": _dec_to_json_float(q_px(self.mid)),
            "half_spread_bp": _dec_to_json_float(self.half_spread_bp),
            "bid_sz": _dec_to_json_float(self.bid_sz),
            "ask_sz": _dec_to_json_float(self.ask_sz),
            "book_ts_ms": self.book_ts_ms,
            "arrival_ts_ms": self.arrival_ts_ms,
            "tick_size": _dec_to_json_float(self.tick_size),
            "lot_size": _dec_to_json_float(self.lot_size),
        }


def check_book_quote(
    book: BookQuote,
    decision_ts_ms: int,
    *,
    max_bbo_age_ms: int = MAX_BBO_AGE_MS,
) -> Tuple[bool, str]:
    """Check causal arrival latency and BBO staleness without throwing."""
    if not isinstance(book, BookQuote):
        return False, "INVALID_BOOK_OBJECT"
    dts = _require_int("decision_ts_ms", decision_ts_ms, min_val=0)
    max_age = _require_int("max_bbo_age_ms", max_bbo_age_ms, min_val=1)
    if book.arrival_ts_ms > dts:
        return False, "UNARRIVED_QUOTE_REJECTED"
    if dts - book.book_ts_ms > max_age:
        return False, "STALE_BOOK_REJECTED"
    return True, "OK"


def validate_book_quote(
    book: BookQuote,
    decision_ts_ms: int,
    *,
    max_bbo_age_ms: int = MAX_BBO_AGE_MS,
) -> None:
    """Fail-closed quote validator raising UnarrivedQuoteError or StaleQuoteError."""
    ok, reason = check_book_quote(book, decision_ts_ms, max_bbo_age_ms=max_bbo_age_ms)
    if not ok:
        if reason == "UNARRIVED_QUOTE_REJECTED":
            raise UnarrivedQuoteError(
                f"Quote arrival_ts_ms ({book.arrival_ts_ms}) > decision_ts_ms ({decision_ts_ms})"
            )
        if reason == "STALE_BOOK_REJECTED":
            age = decision_ts_ms - book.book_ts_ms
            raise StaleQuoteError(
                f"Stale book quote for {book.coin}: age {age}ms exceeds max_bbo_age_ms ({max_bbo_age_ms}ms)"
            )
        raise ValueError(f"Invalid book quote: {reason}")


@dataclass(frozen=True)
class PreSendJournalRecord:
    """Pre-send intent record compatible with apex/desk/venue_spine.py::SentJournal."""

    venue: str
    cloid: str
    coin: str
    side: OrderSide
    qty: Decimal
    limit_px: Decimal
    reduce_only: bool
    sent_ts_ms: int
    post_only: bool = True
    pair_id: Optional[str] = None
    leg_role: Optional[str] = None
    max_orphan_usd: Optional[Decimal] = None

    def __post_init__(self) -> None:
        sched = get_venue_schedule(self.venue)
        object.__setattr__(self, "venue", sched.venue)
        object.__setattr__(self, "cloid", _require_non_empty_str("cloid", self.cloid))
        object.__setattr__(self, "coin", _require_non_empty_str("coin", self.coin))
        object.__setattr__(self, "side", normalize_side(self.side))
        object.__setattr__(self, "qty", to_decimal("qty", self.qty))
        object.__setattr__(self, "limit_px", to_decimal("limit_px", self.limit_px))
        object.__setattr__(self, "reduce_only", _require_bool("reduce_only", self.reduce_only))
        object.__setattr__(self, "sent_ts_ms", _require_int("sent_ts_ms", self.sent_ts_ms, min_val=0))
        object.__setattr__(self, "post_only", _require_bool("post_only", self.post_only))
        if self.pair_id is not None:
            object.__setattr__(self, "pair_id", _require_non_empty_str("pair_id", self.pair_id))
        if self.leg_role is not None:
            object.__setattr__(self, "leg_role", _require_non_empty_str("leg_role", self.leg_role))
        if self.max_orphan_usd is not None:
            object.__setattr__(
                self,
                "max_orphan_usd",
                to_decimal("max_orphan_usd", self.max_orphan_usd, allow_zero=True),
            )

    @classmethod
    def from_sent_journal_dict(
        cls,
        rec: Mapping[str, Any],
        *,
        limit_px: Union[Decimal, float, int, str],
        post_only: bool = True,
        pair_id: Optional[str] = None,
        leg_role: Optional[str] = None,
        max_orphan_usd: Optional[Decimal] = None,
    ) -> "PreSendJournalRecord":
        """Bridge a ``venue_spine.SentJournal`` intent dict into a validated record."""
        assert_no_secrets(rec)
        cloid = rec.get("cloid") or rec.get("client_id")
        qty = rec.get("sent_qty") if rec.get("sent_qty") is not None else rec.get("qty")
        sent_ts = rec.get("sent_ts_ms") if rec.get("sent_ts_ms") is not None else rec.get("t_ms")
        return cls(
            venue=str(rec.get("venue", "")),
            cloid=str(cloid or ""),
            coin=str(rec.get("coin", "")),
            side=normalize_side(rec.get("side", "")),
            qty=to_decimal("qty", qty),
            limit_px=to_decimal("limit_px", limit_px),
            reduce_only=_require_bool("reduce_only", rec.get("reduce_only")),
            sent_ts_ms=_require_int("sent_ts_ms", sent_ts, min_val=0),
            post_only=post_only,
            pair_id=pair_id if pair_id is not None else rec.get("pair_id"),
            leg_role=leg_role if leg_role is not None else rec.get("leg_role"),
            max_orphan_usd=max_orphan_usd,
        )


@dataclass(frozen=True)
class WsOrderEvent:
    """Private WebSocket order-lifecycle frame."""

    venue: str
    seq_num: int
    event_type: WsEventType
    event_ts_ms: int
    arrival_ts_ms: int
    cloid: Optional[str] = None
    venue_order_id: Optional[str] = None
    fill_id: Optional[str] = None
    fill_qty: Decimal = _DEC_ZERO
    fill_px: Optional[Decimal] = None
    is_maker: Optional[bool] = None
    fee_usd: Optional[Decimal] = None
    reason: str = ""
    book: Optional[BookQuote] = None
    mark_px: Optional[Decimal] = None

    def __post_init__(self) -> None:
        sched = get_venue_schedule(self.venue)
        object.__setattr__(self, "venue", sched.venue)
        object.__setattr__(self, "seq_num", _require_int("seq_num", self.seq_num, min_val=1))
        if not isinstance(self.event_type, WsEventType):
            if isinstance(self.event_type, str):
                object.__setattr__(self, "event_type", WsEventType(self.event_type.strip().upper()))
            else:
                raise ValueError(f"event_type must be WsEventType, got {self.event_type!r}")
        ets = _require_int("event_ts_ms", self.event_ts_ms, min_val=0)
        ats = _require_int("arrival_ts_ms", self.arrival_ts_ms, min_val=0)
        if ats < ets:
            raise ValueError(
                f"Causal violation: arrival_ts_ms ({ats}) < event_ts_ms ({ets})"
            )
        object.__setattr__(self, "event_ts_ms", ets)
        object.__setattr__(self, "arrival_ts_ms", ats)

        stream_level = self.event_type in (WsEventType.SEQ_GAP, WsEventType.DISCONNECT)
        if not stream_level:
            object.__setattr__(self, "cloid", _require_non_empty_str("cloid", self.cloid))
        elif self.cloid is not None:
            object.__setattr__(self, "cloid", _require_non_empty_str("cloid", self.cloid))

        if self.venue_order_id is not None:
            object.__setattr__(
                self,
                "venue_order_id",
                _require_non_empty_str("venue_order_id", self.venue_order_id),
            )
        if self.fill_id is not None:
            object.__setattr__(self, "fill_id", _require_non_empty_str("fill_id", self.fill_id))

        fq = to_decimal("fill_qty", self.fill_qty, allow_zero=True)
        object.__setattr__(self, "fill_qty", fq)

        if self.event_type in (WsEventType.PARTIAL_FILL, WsEventType.FILL):
            if fq <= _DEC_ZERO:
                raise ValueError(f"{self.event_type.value} requires fill_qty > 0, got {fq}")
            if self.fill_px is None:
                raise ValueError(f"{self.event_type.value} requires fill_px > 0")
            object.__setattr__(self, "fill_px", to_decimal("fill_px", self.fill_px))
        else:
            if fq != _DEC_ZERO:
                raise ValueError(f"{self.event_type.value} must have fill_qty == 0, got {fq}")
            if self.fill_px is not None:
                object.__setattr__(self, "fill_px", to_decimal("fill_px", self.fill_px))

        if self.is_maker is not None:
            object.__setattr__(self, "is_maker", _require_bool("is_maker", self.is_maker))
        if self.fee_usd is not None:
            object.__setattr__(
                self,
                "fee_usd",
                to_decimal("fee_usd", self.fee_usd, allow_zero=True, allow_negative=True),
            )
        if not isinstance(self.reason, str):
            raise ValueError(f"reason must be str, got {type(self.reason).__name__}")
        if self.book is not None and not isinstance(self.book, BookQuote):
            raise ValueError(f"book must be BookQuote or None, got {type(self.book).__name__}")
        if self.mark_px is not None:
            object.__setattr__(self, "mark_px", to_decimal("mark_px", self.mark_px))


@dataclass(frozen=True)
class RestFillRecord:
    """Authoritative REST fill record used for omitted-order fill + position reconciliation."""

    cloid: str
    coin: str
    fill_id: str
    fill_qty: Decimal
    fill_px: Decimal
    is_maker: bool = True
    fee_usd: Optional[Decimal] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "cloid", _require_non_empty_str("cloid", self.cloid))
        object.__setattr__(self, "coin", _require_non_empty_str("coin", self.coin))
        object.__setattr__(self, "fill_id", _require_non_empty_str("fill_id", self.fill_id))
        object.__setattr__(self, "fill_qty", to_decimal("fill_qty", self.fill_qty))
        object.__setattr__(self, "fill_px", to_decimal("fill_px", self.fill_px))
        object.__setattr__(self, "is_maker", _require_bool("is_maker", self.is_maker))
        if self.fee_usd is not None:
            object.__setattr__(
                self,
                "fee_usd",
                to_decimal("fee_usd", self.fee_usd, allow_zero=True, allow_negative=True),
            )


@dataclass(frozen=True)
class RestOrderSnapshot:
    """Authoritative REST order snapshot used to recover from WS sequence gaps/disconnects."""

    cloid: str
    coin: str
    status: OrderState
    filled_qty: Decimal
    avg_fill_px: Optional[Decimal] = None
    venue_order_id: Optional[str] = None
    fill_ids: Tuple[str, ...] = ()
    fees_paid_usd: Optional[Decimal] = None
    open_qty: Optional[Decimal] = None
    cancelled_qty: Optional[Decimal] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "cloid", _require_non_empty_str("cloid", self.cloid))
        object.__setattr__(self, "coin", _require_non_empty_str("coin", self.coin))
        if not isinstance(self.status, OrderState):
            object.__setattr__(self, "status", OrderState(str(self.status).strip().upper()))
        fq = to_decimal("filled_qty", self.filled_qty, allow_zero=True)
        object.__setattr__(self, "filled_qty", fq)
        if fq > _DEC_ZERO:
            if self.avg_fill_px is None:
                raise ValueError("RestOrderSnapshot with filled_qty > 0 requires avg_fill_px")
            object.__setattr__(self, "avg_fill_px", to_decimal("avg_fill_px", self.avg_fill_px))
        elif self.avg_fill_px is not None:
            object.__setattr__(self, "avg_fill_px", to_decimal("avg_fill_px", self.avg_fill_px))
        if self.venue_order_id is not None:
            object.__setattr__(
                self,
                "venue_order_id",
                _require_non_empty_str("venue_order_id", self.venue_order_id),
            )
        object.__setattr__(
            self,
            "fill_ids",
            tuple(_require_non_empty_str("fill_id", fid) for fid in self.fill_ids),
        )
        if self.fees_paid_usd is not None:
            object.__setattr__(
                self,
                "fees_paid_usd",
                to_decimal("fees_paid_usd", self.fees_paid_usd, allow_zero=True, allow_negative=True),
            )
        if self.open_qty is not None:
            object.__setattr__(self, "open_qty", to_decimal("open_qty", self.open_qty, allow_zero=True))
        if self.cancelled_qty is not None:
            object.__setattr__(
                self,
                "cancelled_qty",
                to_decimal("cancelled_qty", self.cancelled_qty, allow_zero=True),
            )


@dataclass
class OrderLifecycleState:
    """Live mirrored state of one pre-send journaled order."""

    venue: str
    cloid: str
    coin: str
    side: OrderSide
    sent_qty: Decimal
    limit_px: Decimal
    reduce_only: bool
    post_only: bool
    sent_ts_ms: int
    state: OrderState = OrderState.INTENT_RECORDED
    pair_id: Optional[str] = None
    leg_role: Optional[str] = None
    venue_order_id: Optional[str] = None
    filled_qty: Decimal = _DEC_ZERO
    open_qty: Decimal = _DEC_ZERO
    cancelled_qty: Decimal = _DEC_ZERO
    filled_notional_usd: Decimal = _DEC_ZERO
    avg_fill_px: Optional[Decimal] = None
    fees_paid_usd: Decimal = _DEC_ZERO
    maker_filled_qty: Decimal = _DEC_ZERO
    taker_filled_qty: Decimal = _DEC_ZERO
    fill_ids: Tuple[str, ...] = ()
    last_event_ts_ms: Optional[int] = None
    last_arrival_ts_ms: Optional[int] = None
    cancel_sent_ts_ms: Optional[int] = None
    created_seq_num: int = 0
    last_seq_num: int = 0
    exposure_uncertain: bool = False
    cancel_race_resolved: bool = False
    stale_cancel_ack_ignored: bool = False
    reject_reason: str = ""

    @property
    def created_ts_ms(self) -> int:
        return self.sent_ts_ms

    @property
    def remaining_qty(self) -> Decimal:
        if self.state in TERMINAL_ORDER_STATES:
            return _DEC_ZERO
        return _normalize_zero(self.sent_qty - self.filled_qty)

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_ORDER_STATES

    def to_dict(self) -> Dict[str, Any]:
        return {
            "venue": self.venue,
            "cloid": self.cloid,
            "coin": self.coin,
            "side": self.side.value,
            "sent_qty": _dec_to_json_float(q_qty(self.sent_qty)),
            "limit_px": _dec_to_json_float(q_px(self.limit_px)),
            "reduce_only": self.reduce_only,
            "post_only": self.post_only,
            "sent_ts_ms": self.sent_ts_ms,
            "state": self.state.value,
            "pair_id": self.pair_id,
            "leg_role": self.leg_role,
            "venue_order_id": self.venue_order_id,
            "filled_qty": _dec_to_json_float(q_qty(self.filled_qty)),
            "open_qty": _dec_to_json_float(q_qty(self.open_qty)),
            "remaining_qty": _dec_to_json_float(q_qty(self.remaining_qty)),
            "cancelled_qty": _dec_to_json_float(q_qty(self.cancelled_qty)),
            "filled_notional_usd": _dec_to_json_float(q_usd(self.filled_notional_usd)),
            "avg_fill_px": _dec_to_json_float(q_px(self.avg_fill_px)) if self.avg_fill_px is not None else None,
            "fees_paid_usd": _dec_to_json_float(q_usd(self.fees_paid_usd)),
            "maker_filled_qty": _dec_to_json_float(q_qty(self.maker_filled_qty)),
            "taker_filled_qty": _dec_to_json_float(q_qty(self.taker_filled_qty)),
            "fill_count": len(self.fill_ids),
            "last_event_ts_ms": self.last_event_ts_ms,
            "last_arrival_ts_ms": self.last_arrival_ts_ms,
            "cancel_sent_ts_ms": self.cancel_sent_ts_ms,
            "exposure_uncertain": self.exposure_uncertain,
            "cancel_race_resolved": self.cancel_race_resolved,
            "stale_cancel_ack_ignored": self.stale_cancel_ack_ignored,
            "reject_reason": self.reject_reason,
        }


@dataclass
class OrphanFallbackState:
    """Tracked lifecycle state of one emitted orphan fallback mitigation request."""

    fallback_id: str
    pair_id: str
    venue: str
    coin: str
    side: OrderSide
    requested_qty: Decimal
    attempt_number: int
    emitted_at_ms: int
    status: OrphanFallbackStatus = OrphanFallbackStatus.PENDING
    confirmed_filled_qty: Decimal = _DEC_ZERO
    pending_qty: Decimal = _DEC_ZERO
    failed_qty: Decimal = _DEC_ZERO
    avg_fill_px: Optional[Decimal] = None
    fill_ids: Tuple[str, ...] = ()
    last_updated_ms: int = 0
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fallback_id": self.fallback_id,
            "pair_id": self.pair_id,
            "venue": self.venue,
            "coin": self.coin,
            "side": self.side.value,
            "requested_qty": _dec_to_json_float(q_qty(self.requested_qty)),
            "attempt_number": self.attempt_number,
            "emitted_at_ms": self.emitted_at_ms,
            "status": self.status.value,
            "confirmed_filled_qty": _dec_to_json_float(q_qty(self.confirmed_filled_qty)),
            "pending_qty": _dec_to_json_float(q_qty(self.pending_qty)),
            "failed_qty": _dec_to_json_float(q_qty(self.failed_qty)),
            "avg_fill_px": _dec_to_json_float(q_px(self.avg_fill_px)) if self.avg_fill_px is not None else None,
            "fill_ids": list(self.fill_ids),
            "last_updated_ms": self.last_updated_ms,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class OrphanFallbackAction:
    """Mandatory risk-reducing taker fallback exit emitted on one-leg orphan exposure."""

    action_type: str
    pair_id: str
    venue: str
    coin: str
    side: OrderSide
    reduce_only: bool
    orphan_qty: Decimal
    net_orphan_usd: Decimal
    max_orphan_usd: Decimal
    reference_mid_px: Decimal
    fallback_cross_px: Decimal
    half_spread_cost_usd: Decimal
    impact_cost_usd: Decimal
    taker_fee_usd: Decimal
    total_orphan_cost_usd: Decimal
    total_orphan_cost_bp: Decimal
    book_derived: bool
    trigger_reason: str
    detected_at_ms: int
    source_cloid: str
    failed_hedge_cloids: Tuple[str, ...]
    fallback_id: str = ""
    attempt_number: int = 1
    escalation_level: str = "INITIAL"
    prior_pending_fallback_ids: Tuple[str, ...] = ()
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action_type": self.action_type,
            "fallback_id": self.fallback_id,
            "attempt_number": self.attempt_number,
            "escalation_level": self.escalation_level,
            "prior_pending_fallback_ids": list(self.prior_pending_fallback_ids),
            "pair_id": self.pair_id,
            "venue": self.venue,
            "coin": self.coin,
            "side": self.side.value,
            "reduce_only": self.reduce_only,
            "orphan_qty": _dec_to_json_float(q_qty(self.orphan_qty)),
            "net_orphan_usd": _dec_to_json_float(q_usd(self.net_orphan_usd)),
            "max_orphan_usd": _dec_to_json_float(q_usd(self.max_orphan_usd)),
            "reference_mid_px": _dec_to_json_float(q_px(self.reference_mid_px)),
            "fallback_cross_px": _dec_to_json_float(q_px(self.fallback_cross_px)),
            "half_spread_cost_usd": _dec_to_json_float(q_usd(self.half_spread_cost_usd)),
            "impact_cost_usd": _dec_to_json_float(q_usd(self.impact_cost_usd)),
            "taker_fee_usd": _dec_to_json_float(q_usd(self.taker_fee_usd)),
            "total_orphan_cost_usd": _dec_to_json_float(q_usd(self.total_orphan_cost_usd)),
            "total_orphan_cost_bp": _dec_to_json_float(q_bp(self.total_orphan_cost_bp)),
            "book_derived": self.book_derived,
            "trigger_reason": self.trigger_reason,
            "detected_at_ms": self.detected_at_ms,
            "source_cloid": self.source_cloid,
            "failed_hedge_cloids": list(self.failed_hedge_cloids),
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
            "fee_schedule_verified": self.fee_schedule_verified,
        }


@dataclass(frozen=True)
class OrderGateDecision:
    """Result of fail-closed pre-submit order gate evaluation."""

    allowed: bool
    reason: str
    openings_allowed: bool
    reductions_allowed: bool
    feed_health: FeedHealthState

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "openings_allowed": self.openings_allowed,
            "reductions_allowed": self.reductions_allowed,
            "feed_health": self.feed_health.value,
        }


@dataclass(frozen=True)
class IngestResult:
    """Deterministic outcome of ingesting one private WS frame."""

    accepted: bool
    status: str
    seq_num: int
    expected_seq: int
    feed_health: FeedHealthState
    openings_allowed: bool
    reductions_allowed: bool
    reconcile_required: bool
    order_state: Optional[OrderState]
    cloid: Optional[str]
    orphan_actions: Tuple[OrphanFallbackAction, ...]
    duplicate_fill_ignored: bool
    stale_cancel_ack_ignored: bool
    chain_digest: str
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "accepted": self.accepted,
            "status": self.status,
            "seq_num": self.seq_num,
            "expected_seq": self.expected_seq,
            "feed_health": self.feed_health.value,
            "openings_allowed": self.openings_allowed,
            "reductions_allowed": self.reductions_allowed,
            "reconcile_required": self.reconcile_required,
            "order_state": self.order_state.value if self.order_state is not None else None,
            "cloid": self.cloid,
            "orphan_actions": [a.to_dict() for a in self.orphan_actions],
            "duplicate_fill_ignored": self.duplicate_fill_ignored,
            "stale_cancel_ack_ignored": self.stale_cancel_ack_ignored,
            "chain_digest": self.chain_digest,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class ReconcileResult:
    """Outcome of authoritative REST snapshot reconciliation."""

    reconciled: bool
    status: str
    snapshot_seq_num: int
    previous_seq_num: int
    feed_health: FeedHealthState
    openings_allowed: bool
    reductions_allowed: bool
    reconcile_required: bool
    orders_updated: Tuple[str, ...]
    foreign_orders: Tuple[str, ...]
    conflicts: Tuple[str, ...]
    orphan_actions: Tuple[OrphanFallbackAction, ...]
    chain_digest: str
    unresolved_orders: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "reconciled": self.reconciled,
            "status": self.status,
            "snapshot_seq_num": self.snapshot_seq_num,
            "previous_seq_num": self.previous_seq_num,
            "feed_health": self.feed_health.value,
            "openings_allowed": self.openings_allowed,
            "reductions_allowed": self.reductions_allowed,
            "reconcile_required": self.reconcile_required,
            "orders_updated": list(self.orders_updated),
            "foreign_orders": list(self.foreign_orders),
            "conflicts": list(self.conflicts),
            "unresolved_orders": list(self.unresolved_orders),
            "orphan_actions": [a.to_dict() for a in self.orphan_actions],
            "chain_digest": self.chain_digest,
        }


# ---------------------------------------------------------------------------
# Engine 1: OrderLifecycleMirror
# ---------------------------------------------------------------------------
class OrderLifecycleMirror:
    """Deterministic read-only WebSocket private order-lifecycle state machine.

    Bridges pre-send ``SentJournal`` intents with private WS order updates,
    enforcing sequence-gap fail-closed halts, REST reconciliation recovery,
    cancel-vs-fill race safety, one-leg orphan fallback alerts, and a
    cryptographic SHA-256 event chain.
    """

    def __init__(
        self,
        *,
        venue: str = "hyperliquid",
        initial_seq: int = 0,
        max_bbo_age_ms: int = MAX_BBO_AGE_MS,
        max_feed_stale_ms: int = MAX_BBO_AGE_MS,
        default_max_orphan_usd: Decimal = DEFAULT_MAX_ORPHAN_USD,
        taker_fee_bp: Optional[Decimal] = None,
        maker_fee_bp: Optional[Decimal] = None,
        taker_slip_bp: Optional[Decimal] = None,
        live: bool = False,
    ) -> None:
        assert_paper_only(live)
        self._schedule = get_venue_schedule(venue)
        self.venue: str = self._schedule.venue
        self._last_seq: int = _require_int("initial_seq", initial_seq, min_val=0)
        self.max_bbo_age_ms: int = _require_int("max_bbo_age_ms", max_bbo_age_ms, min_val=1)
        self.max_feed_stale_ms: int = _require_int("max_feed_stale_ms", max_feed_stale_ms, min_val=1)
        self.default_max_orphan_usd: Decimal = to_decimal(
            "default_max_orphan_usd", default_max_orphan_usd, allow_zero=True
        )
        self.taker_fee_bp: Decimal = (
            self._schedule.taker_bp
            if taker_fee_bp is None
            else to_decimal("taker_fee_bp", taker_fee_bp, allow_zero=True)
        )
        self.maker_fee_bp: Decimal = (
            self._schedule.maker_bp
            if maker_fee_bp is None
            else to_decimal("maker_fee_bp", maker_fee_bp, allow_zero=True)
        )
        self.taker_slip_bp: Decimal = (
            self._schedule.default_slip_bp
            if taker_slip_bp is None
            else to_decimal("taker_slip_bp", taker_slip_bp, allow_zero=True)
        )

        self._feed_health: FeedHealthState = FeedHealthState.HEALTHY
        self._openings_allowed: bool = True
        self._reductions_allowed: bool = True
        self._reconcile_required: bool = False
        self._last_event_arrival_ms: Optional[int] = None
        self._last_known_event_ts_ms: Optional[int] = None
        self._highest_observed_seq: int = self._last_seq

        self._orders: Dict[str, OrderLifecycleState] = {}
        self._pair_limits: Dict[str, Decimal] = {}
        self._pair_orders: Dict[str, List[str]] = {}
        self._orphan_fallback_states: Dict[str, OrphanFallbackState] = {}
        self._pair_fallback_ids: Dict[str, List[str]] = {}
        self._pair_fallback_attempts: Dict[str, int] = {}
        self._seen_fill_ids: Set[str] = set()
        self._confirmed_fill_attribution: Dict[str, str] = {}
        self._confirmed_fill_details: Dict[
            str, Tuple[str, str, Decimal, Decimal, Optional[Decimal], Optional[bool]]
        ] = {}

        self._orphan_actions: List[OrphanFallbackAction] = []
        self._foreign_events: List[Dict[str, Any]] = []
        self._gap_events: List[Dict[str, Any]] = []

        self._sequence_gap_count: int = 0
        self._disconnect_count: int = 0
        self._cancel_race_resolved_count: int = 0
        self._duplicate_fill_count: int = 0
        self._reconcile_count: int = 0

        self._chain_digest: str = GENESIS_CHAIN_HASH
        self._chain_entries: List[Tuple[str, str, Dict[str, Any]]] = []

    # -- Read-Only Properties -----------------------------------------------
    @property
    def feed_health(self) -> FeedHealthState:
        return self._feed_health

    @property
    def openings_allowed(self) -> bool:
        return self._openings_allowed

    @property
    def reductions_allowed(self) -> bool:
        return True  # Constitutional invariant: risk reductions are NEVER blocked.

    @property
    def reconcile_required(self) -> bool:
        return self._reconcile_required

    @property
    def last_seq(self) -> int:
        return self._last_seq

    @property
    def chain_digest(self) -> str:
        return self._chain_digest

    @property
    def chain_length(self) -> int:
        return len(self._chain_entries)

    @property
    def orphan_actions(self) -> Tuple[OrphanFallbackAction, ...]:
        return tuple(self._orphan_actions)

    @property
    def sequence_gap_count(self) -> int:
        return self._sequence_gap_count

    @property
    def disconnect_count(self) -> int:
        return self._disconnect_count

    @property
    def cancel_race_resolved_count(self) -> int:
        return self._cancel_race_resolved_count

    @property
    def duplicate_fill_count(self) -> int:
        return self._duplicate_fill_count

    @property
    def confirmed_fill_attribution(self) -> Dict[str, str]:
        """Read-only mirror-wide mapping of confirmed venue fill_id -> unique owner."""
        return dict(self._confirmed_fill_attribution)

    @property
    def last_known_event_ts_ms(self) -> Optional[int]:
        return self._last_known_event_ts_ms

    # -- SHA-256 Tamper-Evident Event Chain ---------------------------------
    def _append_chain(self, kind: str, payload: Dict[str, Any]) -> str:
        prev = self._chain_digest
        entry = {
            "index": len(self._chain_entries) + 1,
            "kind": kind,
            "venue": self.venue,
            "payload": payload,
        }
        body = _canonical_chain_json(entry)
        nxt = hashlib.sha256(f"{prev}|{body}".encode("utf-8")).hexdigest()
        self._chain_entries.append((prev, nxt, entry))
        self._chain_digest = nxt
        return nxt

    def verify_event_chain(self) -> bool:
        """Recompute the full SHA-256 event chain from genesis and verify integrity."""
        cur = GENESIS_CHAIN_HASH
        for prev, recorded_next, entry in self._chain_entries:
            if prev != cur:
                return False
            body = _canonical_chain_json(entry)
            expected = hashlib.sha256(f"{cur}|{body}".encode("utf-8")).hexdigest()
            if expected != recorded_next:
                return False
            cur = recorded_next
        return cur == self._chain_digest

    # -- Pair Configuration & Gate Evaluation -------------------------------
    def register_pair(self, pair_id: str, *, max_orphan_usd: Optional[Decimal] = None) -> None:
        pid = _require_non_empty_str("pair_id", pair_id)
        cap = (
            self.default_max_orphan_usd
            if max_orphan_usd is None
            else to_decimal("max_orphan_usd", max_orphan_usd, allow_zero=True)
        )
        self._pair_limits[pid] = cap
        self._pair_orders.setdefault(pid, [])
        self._pair_fallback_ids.setdefault(pid, [])
        self._pair_fallback_attempts.setdefault(pid, 0)

    def check_feed_freshness(self, now_ms: int) -> FeedHealthState:
        """Fail-closed freshness check against last observed WS arrival time."""
        ts = _require_int("now_ms", now_ms, min_val=0)
        if self._feed_health == FeedHealthState.HEALTHY and self._last_event_arrival_ms is not None:
            if ts - self._last_event_arrival_ms > self.max_feed_stale_ms:
                self._feed_health = FeedHealthState.STALE_FEED_HALT
                self._openings_allowed = False
                self._reconcile_required = True
                self._append_chain(
                    "STALE_FEED_HALT",
                    {
                        "now_ms": ts,
                        "last_event_arrival_ms": self._last_event_arrival_ms,
                        "age_ms": ts - self._last_event_arrival_ms,
                        "max_feed_stale_ms": self.max_feed_stale_ms,
                    },
                )
        return self._feed_health

    def can_submit_order(
        self,
        *,
        reduce_only: bool,
        book: Optional[BookQuote] = None,
        now_ms: Optional[int] = None,
        pair_id: Optional[str] = None,
    ) -> OrderGateDecision:
        """Evaluate fail-closed order gate: reductions NEVER blocked by feed halts."""
        ro = _require_bool("reduce_only", reduce_only)
        if now_ms is not None:
            _require_int("now_ms", now_ms, min_val=0)

        if book is not None:
            if now_ms is None:
                raise ValueError("now_ms is required when checking a BookQuote")
            ok_q, reason_q = check_book_quote(book, now_ms, max_bbo_age_ms=self.max_bbo_age_ms)
            if not ok_q and (reason_q == "UNARRIVED_QUOTE_REJECTED" or not ro):
                return OrderGateDecision(
                    allowed=False,
                    reason=reason_q,
                    openings_allowed=self._openings_allowed,
                    reductions_allowed=True,
                    feed_health=self._feed_health,
                )

        if ro:
            return OrderGateDecision(
                allowed=True,
                reason="REDUCTION_ALWAYS_ALLOWED"
                if self._feed_health != FeedHealthState.HEALTHY
                else "OK",
                openings_allowed=self._openings_allowed,
                reductions_allowed=True,
                feed_health=self._feed_health,
            )

        if not self._openings_allowed:
            return OrderGateDecision(
                allowed=False,
                reason=f"OPENINGS_BLOCKED_{self._feed_health.value}",
                openings_allowed=False,
                reductions_allowed=True,
                feed_health=self._feed_health,
            )

        if pair_id is not None:
            pid = _require_non_empty_str("pair_id", pair_id)
            for cid in self._pair_orders.get(pid, ()):
                st = self._orders.get(cid)
                if st is not None and st.exposure_uncertain:
                    return OrderGateDecision(
                        allowed=False,
                        reason="PAIR_CANCEL_PENDING_UNCERTAIN",
                        openings_allowed=self._openings_allowed,
                        reductions_allowed=True,
                        feed_health=self._feed_health,
                    )

        return OrderGateDecision(
            allowed=True,
            reason="OK",
            openings_allowed=self._openings_allowed,
            reductions_allowed=True,
            feed_health=self._feed_health,
        )

    # -- Pre-Send Intent Registration & Cancel-Sent Marking -----------------
    def register_intent(
        self,
        record: PreSendJournalRecord,
        *,
        check_gate: bool = True,
        book: Optional[BookQuote] = None,
        now_ms: Optional[int] = None,
    ) -> OrderLifecycleState:
        """Register a pre-send journaled order intent before exchange confirmation."""
        if not isinstance(record, PreSendJournalRecord):
            raise TypeError(f"Expected PreSendJournalRecord, got {type(record).__name__}")
        assert_no_secrets(record)
        if record.venue != self.venue:
            raise ValueError(f"Venue mismatch: mirror={self.venue!r}, record={record.venue!r}")
        if record.cloid in self._orders:
            raise DuplicateCloidError(
                f"Duplicate pre-send cloid {record.cloid!r} already registered in mirror"
            )

        eval_ts = record.sent_ts_ms if now_ms is None else _require_int("now_ms", now_ms, min_val=0)
        if book is not None:
            if not record.reduce_only:
                validate_book_quote(book, eval_ts, max_bbo_age_ms=self.max_bbo_age_ms)

        if check_gate:
            gate = self.can_submit_order(
                reduce_only=record.reduce_only,
                book=book,
                now_ms=eval_ts,
                pair_id=record.pair_id,
            )
            if not gate.allowed:
                raise FeedHaltError(
                    f"Opening order {record.cloid} blocked by fail-closed gate: {gate.reason}"
                )

        order = OrderLifecycleState(
            venue=record.venue,
            cloid=record.cloid,
            coin=record.coin,
            side=record.side,
            sent_qty=record.qty,
            limit_px=record.limit_px,
            reduce_only=record.reduce_only,
            post_only=record.post_only,
            sent_ts_ms=record.sent_ts_ms,
            state=OrderState.INTENT_RECORDED,
            pair_id=record.pair_id,
            leg_role=record.leg_role,
            created_seq_num=self._last_seq,
            last_seq_num=self._last_seq,
        )
        self._orders[record.cloid] = order

        if record.pair_id is not None:
            if record.pair_id not in self._pair_limits:
                self.register_pair(record.pair_id, max_orphan_usd=record.max_orphan_usd)
            elif record.max_orphan_usd is not None:
                self._pair_limits[record.pair_id] = record.max_orphan_usd
            self._pair_orders[record.pair_id].append(record.cloid)

        self._append_chain(
            "INTENT_REGISTERED",
            {
                "cloid": record.cloid,
                "coin": record.coin,
                "side": record.side.value,
                "qty": _dec_to_canon_str(record.qty),
                "limit_px": _dec_to_canon_str(record.limit_px),
                "reduce_only": record.reduce_only,
                "post_only": record.post_only,
                "pair_id": record.pair_id,
                "sent_ts_ms": record.sent_ts_ms,
            },
        )
        return order

    def register_sent_journal_dict(
        self,
        rec: Mapping[str, Any],
        *,
        limit_px: Union[Decimal, float, int, str],
        post_only: bool = True,
        pair_id: Optional[str] = None,
        leg_role: Optional[str] = None,
        max_orphan_usd: Optional[Decimal] = None,
        check_gate: bool = True,
        book: Optional[BookQuote] = None,
        now_ms: Optional[int] = None,
    ) -> OrderLifecycleState:
        """Convenience bridge accepting a raw ``SentJournal`` JSONL dict."""
        record = PreSendJournalRecord.from_sent_journal_dict(
            rec,
            limit_px=limit_px,
            post_only=post_only,
            pair_id=pair_id,
            leg_role=leg_role,
            max_orphan_usd=max_orphan_usd,
        )
        return self.register_intent(record, check_gate=check_gate, book=book, now_ms=now_ms)

    def record_cancel_sent(self, cloid: str, now_ms: int) -> OrderLifecycleState:
        """Mark cancel request transmitted; NEVER assumes cancel succeeded before CANCEL_ACK."""
        cid = _require_non_empty_str("cloid", cloid)
        ts = _require_int("now_ms", now_ms, min_val=0)
        order = self._orders.get(cid)
        if order is None:
            raise KeyError(f"Unknown cloid {cid!r} in mirror")
        if order.is_terminal:
            return order

        order.state = OrderState.CANCEL_PENDING_UNCERTAIN
        order.cancel_sent_ts_ms = ts
        order.exposure_uncertain = True
        self._append_chain(
            "CANCEL_SENT",
            {
                "cloid": cid,
                "now_ms": ts,
                "filled_qty_at_cancel": _dec_to_canon_str(order.filled_qty),
                "remaining_qty_at_cancel": _dec_to_canon_str(order.remaining_qty),
            },
        )
        return order

    # -- WebSocket Frame Ingestion ------------------------------------------
    def _estimate_fill_fee(self, fill_qty: Decimal, fill_px: Decimal, is_maker: bool) -> Decimal:
        fee_bp = self.maker_fee_bp if is_maker else self.taker_fee_bp
        return q_usd(fill_qty * fill_px * (fee_bp / _DEC_BPS))

    @staticmethod
    def _verify_quantity_conservation(
        sent_qty: Decimal,
        filled_qty: Decimal,
        open_qty: Decimal,
        cancelled_qty: Decimal,
    ) -> bool:
        return (
            filled_qty >= _DEC_ZERO
            and open_qty >= _DEC_ZERO
            and cancelled_qty >= _DEC_ZERO
            and _normalize_zero(filled_qty + open_qty + cancelled_qty) == sent_qty
        )

    def _halt_on_conservation_violation(
        self,
        *,
        kind: str,
        payload: Dict[str, Any],
        rollback_seq: Optional[int] = None,
        rollback_arrival_ms: Optional[int] = None,
        restore_arrival: bool = False,
    ) -> None:
        if rollback_seq is not None:
            self._last_seq = rollback_seq
        if restore_arrival:
            self._last_event_arrival_ms = rollback_arrival_ms
        self._feed_health = FeedHealthState.SEQUENCE_GAP_HALT
        self._openings_allowed = False
        self._reconcile_required = True
        self._append_chain(kind, payload)

    def _apply_fill(
        self,
        order: OrderLifecycleState,
        *,
        fill_qty: Decimal,
        fill_px: Decimal,
        fill_id: str,
        is_maker: bool,
        fee_usd: Optional[Decimal],
        event_type: WsEventType,
        rollback_seq: Optional[int] = None,
        rollback_arrival_ms: Optional[int] = None,
    ) -> Tuple[bool, str]:
        """Apply one fill slice with strict idempotent deduplication, overfill guard,
        and exact Decimal quantity conservation (sent == filled + open + cancelled).

        Returns (applied, status_label). Validates ALL invariants BEFORE mutating order.
        """
        owner_key = f"order:{order.cloid}"
        existing_owner = self._confirmed_fill_attribution.get(fill_id)
        if existing_owner is not None and existing_owner != owner_key:
            self._halt_on_conservation_violation(
                kind="DUPLICATE_FILL_ATTRIBUTION_HALT",
                payload={
                    "fill_id": fill_id,
                    "existing_owner": existing_owner,
                    "attempted_owner": owner_key,
                    "cloid": order.cloid,
                },
                rollback_seq=rollback_seq,
                rollback_arrival_ms=rollback_arrival_ms,
                restore_arrival=rollback_seq is not None,
            )
            raise QuantityConservationError(
                f"DUPLICATE_FILL_ATTRIBUTION: fill_id {fill_id!r} already confirmed on "
                f"{existing_owner!r}; cannot re-attribute to {owner_key!r}"
            )
        if fill_id in self._seen_fill_ids or fill_id in order.fill_ids:
            self._duplicate_fill_count += 1
            return False, "DUPLICATE_FILL_IGNORED"

        if order.state == OrderState.POST_ONLY_REJECTED:
            self._halt_on_conservation_violation(
                kind="QUANTITY_CONSERVATION_HALT",
                payload={
                    "cloid": order.cloid,
                    "reason": "FILL_ON_POST_ONLY_REJECTED",
                    "fill_qty": _dec_to_canon_str(fill_qty),
                },
                rollback_seq=rollback_seq,
                rollback_arrival_ms=rollback_arrival_ms,
                restore_arrival=rollback_seq is not None,
            )
            raise QuantityConservationError(
                f"Cannot apply fill ({fill_qty}) to POST_ONLY_REJECTED order {order.cloid}"
            )

        new_filled = _normalize_zero(order.filled_qty + fill_qty)
        if new_filled > order.sent_qty:
            self._halt_on_conservation_violation(
                kind="OVERFILL_HALT",
                payload={
                    "cloid": order.cloid,
                    "sent_qty": _dec_to_canon_str(order.sent_qty),
                    "current_filled_qty": _dec_to_canon_str(order.filled_qty),
                    "fill_qty": _dec_to_canon_str(fill_qty),
                },
                rollback_seq=rollback_seq,
                rollback_arrival_ms=rollback_arrival_ms,
                restore_arrival=rollback_seq is not None,
            )
            raise OverfillError(
                f"Overfill detected for {order.cloid}: filled {new_filled} > sent {order.sent_qty}"
            )

        was_cancel_pending = order.state == OrderState.CANCEL_PENDING_UNCERTAIN
        was_terminal_cancelled = order.state in (
            OrderState.CANCELLED,
            OrderState.EXPIRED,
            OrderState.RECONCILED_TERMINAL,
        )

        # Compute & validate post-transition quantities BEFORE mutating order state!
        if was_terminal_cancelled:
            if order.open_qty != _DEC_ZERO or fill_qty > order.cancelled_qty:
                self._halt_on_conservation_violation(
                    kind="QUANTITY_CONSERVATION_HALT",
                    payload={
                        "cloid": order.cloid,
                        "reason": "LATE_FILL_EXCEEDS_CANCELLED_QTY",
                        "fill_qty": _dec_to_canon_str(fill_qty),
                        "cancelled_qty": _dec_to_canon_str(order.cancelled_qty),
                        "open_qty": _dec_to_canon_str(order.open_qty),
                    },
                    rollback_seq=rollback_seq,
                    rollback_arrival_ms=rollback_arrival_ms,
                    restore_arrival=rollback_seq is not None,
                )
                raise OverfillError(
                    f"Late fill ({fill_qty}) exceeds cancelled_qty ({order.cancelled_qty}) "
                    f"for terminal order {order.cloid}"
                )
            new_open = _DEC_ZERO
            new_cancelled = _normalize_zero(order.cancelled_qty - fill_qty)
            new_exposure_uncertain = False
            if new_cancelled == _DEC_ZERO and order.state == OrderState.CANCELLED:
                new_state = OrderState.CANCEL_REJECTED_FILLED
                resolved_cancel_race = True
                status_label = "CANCEL_REJECTED_FILLED"
            else:
                new_state = order.state  # Preserve terminal status; never reopen open_qty!
                resolved_cancel_race = False
                status_label = "LATE_FILL_ON_TERMINAL_ORDER"
        else:
            if event_type == WsEventType.FILL and new_filled < order.sent_qty:
                self._halt_on_conservation_violation(
                    kind="QUANTITY_CONSERVATION_HALT",
                    payload={
                        "cloid": order.cloid,
                        "reason": "TERMINAL_FILL_UNDERFILLED",
                        "sent_qty": _dec_to_canon_str(order.sent_qty),
                        "candidate_filled_qty": _dec_to_canon_str(new_filled),
                    },
                    rollback_seq=rollback_seq,
                    rollback_arrival_ms=rollback_arrival_ms,
                    restore_arrival=rollback_seq is not None,
                )
                raise QuantityConservationError(
                    f"Terminal FILL for {order.cloid} leaves filled_qty ({new_filled}) "
                    f"< sent_qty ({order.sent_qty}); use PARTIAL_FILL for partial executions."
                )

            fully_filled = new_filled == order.sent_qty
            if fully_filled:
                new_open = _DEC_ZERO
                new_cancelled = _DEC_ZERO
                new_exposure_uncertain = False
                if was_cancel_pending:
                    new_state = OrderState.CANCEL_REJECTED_FILLED
                    resolved_cancel_race = True
                    status_label = "CANCEL_REJECTED_FILLED"
                else:
                    new_state = OrderState.FILLED
                    resolved_cancel_race = False
                    status_label = event_type.value
            else:
                new_open = _normalize_zero(order.sent_qty - new_filled)
                new_cancelled = _DEC_ZERO
                resolved_cancel_race = False
                status_label = event_type.value
                if was_cancel_pending:
                    new_state = OrderState.CANCEL_PENDING_UNCERTAIN
                    new_exposure_uncertain = True
                else:
                    new_state = OrderState.PARTIALLY_FILLED
                    new_exposure_uncertain = False

        if not self._verify_quantity_conservation(
            order.sent_qty, new_filled, new_open, new_cancelled
        ):
            self._halt_on_conservation_violation(
                kind="QUANTITY_CONSERVATION_HALT",
                payload={
                    "cloid": order.cloid,
                    "sent_qty": _dec_to_canon_str(order.sent_qty),
                    "filled_qty": _dec_to_canon_str(new_filled),
                    "open_qty": _dec_to_canon_str(new_open),
                    "cancelled_qty": _dec_to_canon_str(new_cancelled),
                },
                rollback_seq=rollback_seq,
                rollback_arrival_ms=rollback_arrival_ms,
                restore_arrival=rollback_seq is not None,
            )
            raise QuantityConservationError(
                f"Quantity conservation violated for {order.cloid}: "
                f"filled({new_filled}) + open({new_open}) + cancelled({new_cancelled}) != sent({order.sent_qty})"
            )

        # Commit validated fill atomically.
        slice_notional = fill_qty * fill_px
        order.filled_qty = new_filled
        order.open_qty = new_open
        order.cancelled_qty = new_cancelled
        order.state = new_state
        order.exposure_uncertain = new_exposure_uncertain
        if resolved_cancel_race:
            order.cancel_race_resolved = True
            self._cancel_race_resolved_count += 1
        order.filled_notional_usd = _normalize_zero(order.filled_notional_usd + slice_notional)
        order.avg_fill_px = order.filled_notional_usd / order.filled_qty
        fee_val = self._estimate_fill_fee(fill_qty, fill_px, is_maker) if fee_usd is None else fee_usd
        order.fees_paid_usd = _normalize_zero(order.fees_paid_usd + fee_val)
        if is_maker:
            order.maker_filled_qty = _normalize_zero(order.maker_filled_qty + fill_qty)
        else:
            order.taker_filled_qty = _normalize_zero(order.taker_filled_qty + fill_qty)
        order.fill_ids = order.fill_ids + (fill_id,)
        self._seen_fill_ids.add(fill_id)
        self._confirmed_fill_attribution[fill_id] = owner_key
        self._confirmed_fill_details[fill_id] = (
            owner_key,
            order.coin,
            fill_qty,
            fill_px,
            fee_val,
            is_maker,
        )
        return True, status_label

    def ingest_event(self, frame: WsOrderEvent, now_ms: int) -> IngestResult:
        """Deterministically ingest one private WS order-lifecycle frame."""
        if not isinstance(frame, WsOrderEvent):
            raise TypeError(f"Expected WsOrderEvent, got {type(frame).__name__}")
        assert_no_secrets(frame)
        ts = _require_int("now_ms", now_ms, min_val=0)
        if frame.venue != self.venue:
            raise ValueError(f"Venue mismatch: mirror={self.venue!r}, frame={frame.venue!r}")
        if frame.arrival_ts_ms > ts:
            raise UnarrivedQuoteError(
                f"Causal violation: frame arrival_ts_ms ({frame.arrival_ts_ms}) > now_ms ({ts})"
            )

        expected_seq = self._last_seq + 1

        # 1. If already halted awaiting REST reconciliation, refuse unverified stream deltas.
        if self._reconcile_required:
            digest = self._append_chain(
                "FRAME_BLOCKED_RECONCILE_REQUIRED",
                {
                    "seq_num": frame.seq_num,
                    "expected_seq": expected_seq,
                    "event_type": frame.event_type.value,
                    "cloid": frame.cloid,
                    "feed_health": self._feed_health.value,
                    "now_ms": ts,
                },
            )
            return IngestResult(
                accepted=False,
                status="FEED_HALTED_RECONCILE_REQUIRED",
                seq_num=frame.seq_num,
                expected_seq=expected_seq,
                feed_health=self._feed_health,
                openings_allowed=False,
                reductions_allowed=True,
                reconcile_required=True,
                order_state=self._orders[frame.cloid].state if frame.cloid in self._orders else None,
                cloid=frame.cloid,
                orphan_actions=(),
                duplicate_fill_ignored=False,
                stale_cancel_ack_ignored=False,
                chain_digest=digest,
                detail=f"Feed is in {self._feed_health.value}; REST snapshot reconciliation required.",
            )

        # 2. Explicit DISCONNECT frame halts openings immediately while keeping reductions allowed.
        if frame.event_type == WsEventType.DISCONNECT:
            self._feed_health = FeedHealthState.DISCONNECTED_HALT
            self._openings_allowed = False
            self._reconcile_required = True
            self._disconnect_count += 1
            if self._last_known_event_ts_ms is None or frame.event_ts_ms > self._last_known_event_ts_ms:
                self._last_known_event_ts_ms = frame.event_ts_ms
            if frame.seq_num > self._highest_observed_seq:
                self._highest_observed_seq = frame.seq_num
            digest = self._append_chain(
                "WS_DISCONNECT",
                {
                    "seq_num": frame.seq_num,
                    "expected_seq": expected_seq,
                    "event_ts_ms": frame.event_ts_ms,
                    "arrival_ts_ms": frame.arrival_ts_ms,
                    "reason": frame.reason or "ws_disconnect",
                },
            )
            return IngestResult(
                accepted=False,
                status="DISCONNECTED_HALT",
                seq_num=frame.seq_num,
                expected_seq=expected_seq,
                feed_health=self._feed_health,
                openings_allowed=False,
                reductions_allowed=True,
                reconcile_required=True,
                order_state=None,
                cloid=frame.cloid,
                orphan_actions=(),
                duplicate_fill_ignored=False,
                stale_cancel_ack_ignored=False,
                chain_digest=digest,
                detail=frame.reason or "Private WS disconnected; REST reconciliation required.",
            )

        # 3. Strict monotonic sequence-gap & out-of-order guard.
        if frame.event_type == WsEventType.SEQ_GAP or frame.seq_num != expected_seq:
            self._feed_health = FeedHealthState.SEQUENCE_GAP_HALT
            self._openings_allowed = False
            self._reconcile_required = True
            self._sequence_gap_count += 1
            if self._last_known_event_ts_ms is None or frame.event_ts_ms > self._last_known_event_ts_ms:
                self._last_known_event_ts_ms = frame.event_ts_ms
            if frame.seq_num > self._highest_observed_seq:
                self._highest_observed_seq = frame.seq_num
            gap_rec = {
                "expected_seq": expected_seq,
                "received_seq": frame.seq_num,
                "gap_size": frame.seq_num - expected_seq,
                "event_type": frame.event_type.value,
                "detected_at_ms": ts,
            }
            self._gap_events.append(gap_rec)
            digest = self._append_chain("SEQUENCE_GAP_HALT", gap_rec)
            return IngestResult(
                accepted=False,
                status="SEQUENCE_GAP_HALT",
                seq_num=frame.seq_num,
                expected_seq=expected_seq,
                feed_health=self._feed_health,
                openings_allowed=False,
                reductions_allowed=True,
                reconcile_required=True,
                order_state=self._orders[frame.cloid].state if frame.cloid in self._orders else None,
                cloid=frame.cloid,
                orphan_actions=(),
                duplicate_fill_ignored=False,
                stale_cancel_ack_ignored=False,
                chain_digest=digest,
                detail=(
                    f"Sequence gap detected: expected seq {expected_seq}, got {frame.seq_num}. "
                    "Openings halted; reductions remain allowed; REST reconciliation required."
                ),
            )

        # Sequence is contiguous -> capture rollback point before advancing watermark.
        prev_seq = self._last_seq
        prev_arrival_ms = self._last_event_arrival_ms
        self._last_seq = frame.seq_num
        self._last_event_arrival_ms = frame.arrival_ts_ms

        assert frame.cloid is not None
        order = self._orders.get(frame.cloid)
        if order is None:
            # Foreign / unregistered order alert (GROUND_TRUTH.md §0.3 / mainnet.py:119-132).
            self._feed_health = FeedHealthState.FOREIGN_ORDER_HALT
            self._openings_allowed = False
            self._reconcile_required = True
            foreign = {
                "seq_num": frame.seq_num,
                "cloid": frame.cloid,
                "event_type": frame.event_type.value,
                "event_ts_ms": frame.event_ts_ms,
                "arrival_ts_ms": frame.arrival_ts_ms,
            }
            self._foreign_events.append(foreign)
            digest = self._append_chain("FOREIGN_ORDER_HALT", foreign)
            return IngestResult(
                accepted=False,
                status="FOREIGN_ORDER_HALT",
                seq_num=frame.seq_num,
                expected_seq=expected_seq,
                feed_health=self._feed_health,
                openings_allowed=False,
                reductions_allowed=True,
                reconcile_required=True,
                order_state=None,
                cloid=frame.cloid,
                orphan_actions=(),
                duplicate_fill_ignored=False,
                stale_cancel_ack_ignored=False,
                chain_digest=digest,
                detail=f"Unregistered cloid {frame.cloid!r} observed on private WS feed.",
            )

        duplicate_ignored = False
        stale_cancel_ack = False
        status_label = frame.event_type.value

        if frame.event_type == WsEventType.ACK:
            if order.state == OrderState.INTENT_RECORDED:
                order.state = OrderState.OPEN
                order.open_qty = _normalize_zero(order.sent_qty - order.filled_qty)
                order.cancelled_qty = _DEC_ZERO
            elif order.state == OrderState.CANCEL_PENDING_UNCERTAIN:
                order.open_qty = _normalize_zero(order.sent_qty - order.filled_qty)
                order.cancelled_qty = _DEC_ZERO
            else:
                status_label = "ACK_IGNORED_LATE"

        elif frame.event_type in (WsEventType.PARTIAL_FILL, WsEventType.FILL):
            assert frame.fill_px is not None
            fid = (
                frame.fill_id
                if frame.fill_id is not None
                else f"{order.cloid}:seq{frame.seq_num}:{frame.event_ts_ms}"
            )
            is_maker = order.post_only if frame.is_maker is None else frame.is_maker
            applied, fill_status = self._apply_fill(
                order,
                fill_qty=frame.fill_qty,
                fill_px=frame.fill_px,
                fill_id=fid,
                is_maker=is_maker,
                fee_usd=frame.fee_usd,
                event_type=frame.event_type,
                rollback_seq=prev_seq,
                rollback_arrival_ms=prev_arrival_ms,
            )
            status_label = fill_status
            if not applied:
                duplicate_ignored = True

        elif frame.event_type == WsEventType.CANCEL_ACK:
            if order.state in (OrderState.FILLED, OrderState.CANCEL_REJECTED_FILLED):
                # Late CANCEL_ACK arriving after a cancel-vs-fill race already filled the order.
                order.stale_cancel_ack_ignored = True
                stale_cancel_ack = True
                status_label = "STALE_CANCEL_ACK_IGNORED"
            elif not order.is_terminal:
                order.state = OrderState.CANCELLED
                order.open_qty = _DEC_ZERO
                order.cancelled_qty = _normalize_zero(order.sent_qty - order.filled_qty)
                order.exposure_uncertain = False
            else:
                status_label = "CANCEL_ACK_NOOP_TERMINAL"

        elif frame.event_type == WsEventType.POST_ONLY_REJECT:
            if order.filled_qty > _DEC_ZERO or (
                order.is_terminal and order.state != OrderState.POST_ONLY_REJECTED
            ):
                self._halt_on_conservation_violation(
                    kind="QUANTITY_CONSERVATION_HALT",
                    payload={
                        "cloid": order.cloid,
                        "reason": "INCONSISTENT_POST_ONLY_REJECT",
                        "state": order.state.value,
                        "filled_qty": _dec_to_canon_str(order.filled_qty),
                    },
                    rollback_seq=prev_seq,
                    rollback_arrival_ms=prev_arrival_ms,
                    restore_arrival=True,
                )
                raise QuantityConservationError(
                    f"Inconsistent POST_ONLY_REJECT for {order.cloid}: state={order.state.value}, "
                    f"filled_qty={order.filled_qty}"
                )
            order.state = OrderState.POST_ONLY_REJECTED
            order.open_qty = _DEC_ZERO
            order.cancelled_qty = order.sent_qty
            order.exposure_uncertain = False
            order.reject_reason = frame.reason or "post_only_would_cross_touch"

        elif frame.event_type == WsEventType.EXPIRED:
            if not order.is_terminal:
                order.state = OrderState.EXPIRED
                order.open_qty = _DEC_ZERO
                order.cancelled_qty = _normalize_zero(order.sent_qty - order.filled_qty)
                order.exposure_uncertain = False
                order.reject_reason = frame.reason or "expired"

        if not duplicate_ignored:
            if order.state == OrderState.INTENT_RECORDED:
                conservation_ok = (
                    order.filled_qty == _DEC_ZERO
                    and order.open_qty == _DEC_ZERO
                    and order.cancelled_qty == _DEC_ZERO
                )
            else:
                conservation_ok = self._verify_quantity_conservation(
                    order.sent_qty, order.filled_qty, order.open_qty, order.cancelled_qty
                )
            if not conservation_ok:
                self._halt_on_conservation_violation(
                    kind="QUANTITY_CONSERVATION_HALT",
                    payload={
                        "cloid": order.cloid,
                        "sent_qty": _dec_to_canon_str(order.sent_qty),
                        "filled_qty": _dec_to_canon_str(order.filled_qty),
                        "open_qty": _dec_to_canon_str(order.open_qty),
                        "cancelled_qty": _dec_to_canon_str(order.cancelled_qty),
                    },
                    rollback_seq=prev_seq,
                    rollback_arrival_ms=prev_arrival_ms,
                    restore_arrival=True,
                )
                raise QuantityConservationError(
                    f"Post-transition quantity conservation violated for {order.cloid}"
                )

        if frame.venue_order_id is not None:
            order.venue_order_id = frame.venue_order_id
        order.last_event_ts_ms = frame.event_ts_ms
        order.last_arrival_ts_ms = frame.arrival_ts_ms
        order.last_seq_num = frame.seq_num
        if self._last_known_event_ts_ms is None or frame.event_ts_ms > self._last_known_event_ts_ms:
            self._last_known_event_ts_ms = frame.event_ts_ms
        if frame.seq_num > self._highest_observed_seq:
            self._highest_observed_seq = frame.seq_num

        # Check paired one-leg orphan exposure if this order belongs to a pair_id.
        emitted_orphans: List[OrphanFallbackAction] = []
        if order.pair_id is not None:
            book_map = {frame.book.coin: frame.book} if frame.book is not None else None
            mark_map = {order.coin: frame.mark_px} if frame.mark_px is not None else None
            orphan_action = self.evaluate_orphan_exposure(
                order.pair_id,
                ts,
                book_by_coin=book_map,
                mark_px_by_coin=mark_map,
            )
            if orphan_action is not None:
                emitted_orphans.append(orphan_action)

        digest = self._append_chain(
            "WS_EVENT",
            {
                "seq_num": frame.seq_num,
                "event_type": frame.event_type.value,
                "status": status_label,
                "cloid": order.cloid,
                "order_state": order.state.value,
                "filled_qty": _dec_to_canon_str(order.filled_qty),
                "open_qty": _dec_to_canon_str(order.open_qty),
                "cancelled_qty": _dec_to_canon_str(order.cancelled_qty),
                "event_ts_ms": frame.event_ts_ms,
                "arrival_ts_ms": frame.arrival_ts_ms,
                "orphan_triggered": len(emitted_orphans) > 0,
            },
        )
        return IngestResult(
            accepted=True,
            status=status_label,
            seq_num=frame.seq_num,
            expected_seq=expected_seq,
            feed_health=self._feed_health,
            openings_allowed=self._openings_allowed,
            reductions_allowed=True,
            reconcile_required=self._reconcile_required,
            order_state=order.state,
            cloid=order.cloid,
            orphan_actions=tuple(emitted_orphans),
            duplicate_fill_ignored=duplicate_ignored,
            stale_cancel_ack_ignored=stale_cancel_ack,
            chain_digest=digest,
            detail=frame.reason,
        )

    # -- REST Snapshot Reconciliation ---------------------------------------
    def reconcile_rest_snapshot(
        self,
        snapshot_seq_num: int,
        order_snapshots: Sequence[RestOrderSnapshot],
        now_ms: int,
        *,
        snapshot_ts_ms: Optional[int] = None,
        arrival_ts_ms: Optional[int] = None,
        book_by_coin: Optional[Mapping[str, BookQuote]] = None,
        acknowledge_foreign: bool = False,
        terminal_order_snapshots: Optional[Sequence[RestOrderSnapshot]] = None,
        reconciled_fills: Optional[Sequence[RestFillRecord]] = None,
        reconciled_positions_by_coin: Optional[Mapping[str, Decimal]] = None,
    ) -> ReconcileResult:
        """Reconcile mirror against an authoritative REST snapshot to recover from halts.

        Fail-closed invariants:
          1. Sequence cannot rewind (`snapshot_seq_num >= last_seq`).
          2. Fresh authoritative REST timestamp (`snapshot_ts_ms`) is required and must
             satisfy `0 <= now_ms - snapshot_ts_ms <= max_bbo_age_ms`.
          3. Every REST order transition must satisfy exact Decimal quantity conservation
             (`sent == filled + open + cancelled` with non-negative components).
          4. Every tracked unresolved order (`INTENT_RECORDED`, `OPEN`, `PARTIALLY_FILLED`,
             `CANCEL_PENDING_UNCERTAIN`) omitted from `order_snapshots` MUST be explicitly
             accounted for via `terminal_order_snapshots` OR complete `reconciled_fills` +
             `reconciled_positions_by_coin` evidence. Otherwise the halt persists atomically.
        """
        snap_seq = _require_int("snapshot_seq_num", snapshot_seq_num, min_val=0)
        ts = _require_int("now_ms", now_ms, min_val=0)
        prev_seq = self._last_seq

        if snap_seq < prev_seq:
            raise ValueError(
                f"Cannot rewind sequence during REST reconcile: snapshot_seq_num ({snap_seq}) < last_seq ({prev_seq})"
            )

        conflicts: List[str] = []
        non_omission_conflicts: List[str] = []
        sts: Optional[int] = None

        if snapshot_ts_ms is not None:
            sts = _require_int("snapshot_ts_ms", snapshot_ts_ms, min_val=0)
            if sts > ts:
                raise UnarrivedQuoteError(
                    f"Causal violation: snapshot_ts_ms ({sts}) > now_ms ({ts})"
                )
            if ts - sts > self.max_bbo_age_ms:
                raise StaleQuoteError(
                    f"Stale REST snapshot: age {ts - sts}ms > max_bbo_age_ms ({self.max_bbo_age_ms}ms)"
                )
            if arrival_ts_ms is not None:
                ats = _require_int("arrival_ts_ms", arrival_ts_ms, min_val=0)
                if ats < sts:
                    raise ValueError(
                        f"Causal violation: arrival_ts_ms ({ats}) < snapshot_ts_ms ({sts})"
                    )
                if ats > ts:
                    raise UnarrivedQuoteError(
                        f"Causal violation: arrival_ts_ms ({ats}) > now_ms ({ts})"
                    )
        else:
            if arrival_ts_ms is not None:
                ats = _require_int("arrival_ts_ms", arrival_ts_ms, min_val=0)
                if ats > ts:
                    raise UnarrivedQuoteError(
                        f"Causal violation: arrival_ts_ms ({ats}) > now_ms ({ts})"
                    )
            msg = (
                "REST_SNAPSHOT_FRESHNESS_UNVERIFIED: snapshot_ts_ms is required "
                "to confirm authoritative REST snapshot freshness"
            )
            conflicts.append(msg)
            non_omission_conflicts.append(msg)

        # Normalize and validate optional authoritative position map upfront.
        norm_rest_positions: Optional[Dict[str, Decimal]] = None
        if reconciled_positions_by_coin is not None:
            if not isinstance(reconciled_positions_by_coin, Mapping):
                raise TypeError("reconciled_positions_by_coin must be a Mapping or None")
            assert_no_secrets(reconciled_positions_by_coin)
            norm_rest_positions = {}
            for raw_coin, raw_pos in reconciled_positions_by_coin.items():
                c = _require_non_empty_str("position coin", raw_coin)
                norm_rest_positions[c] = to_decimal(
                    f"reconciled_positions_by_coin[{c}]",
                    raw_pos,
                    allow_zero=True,
                    allow_negative=True,
                )

        # Combine primary order_snapshots + optional terminal_order_snapshots with duplicate guard.
        combined_snaps: List[Tuple[RestOrderSnapshot, bool]] = []
        for snap in order_snapshots:
            if not isinstance(snap, RestOrderSnapshot):
                raise TypeError(f"Expected RestOrderSnapshot, got {type(snap).__name__}")
            assert_no_secrets(snap)
            combined_snaps.append((snap, False))
        if terminal_order_snapshots is not None:
            for snap in terminal_order_snapshots:
                if not isinstance(snap, RestOrderSnapshot):
                    raise TypeError(f"Expected RestOrderSnapshot, got {type(snap).__name__}")
                assert_no_secrets(snap)
                combined_snaps.append((snap, True))

        foreign: List[str] = []
        seen_snap_cloids: Set[str] = set()
        conflicted_cloids: Set[str] = set()
        planned_updates: Dict[str, Dict[str, Any]] = {}
        batch_fill_owners: Dict[str, str] = {}

        def _add_conflict(message: str, *, cloid: Optional[str] = None, is_omission: bool = False) -> None:
            conflicts.append(message)
            if not is_omission:
                non_omission_conflicts.append(message)
            if cloid is not None:
                conflicted_cloids.add(cloid)

        def _check_rest_fill_owner(fill_id: str, cloid: str) -> bool:
            owner_key = f"order:{cloid}"
            existing_owner = self._confirmed_fill_attribution.get(fill_id)
            if existing_owner is not None and existing_owner != owner_key:
                _add_conflict(
                    f"{cloid}: DUPLICATE_FILL_ATTRIBUTION — fill_id {fill_id!r} already confirmed on "
                    f"{existing_owner!r}; cannot re-attribute to {owner_key!r}",
                    cloid=cloid,
                )
                return False
            batch_owner = batch_fill_owners.get(fill_id)
            if batch_owner is not None and batch_owner != owner_key:
                _add_conflict(
                    f"{cloid}: DUPLICATE_FILL_ATTRIBUTION — fill_id {fill_id!r} claimed by multiple "
                    f"orders in REST snapshot ({batch_owner!r} vs {owner_key!r})",
                    cloid=cloid,
                )
                return False
            batch_fill_owners[fill_id] = owner_key
            return True

        def _order_watermark_floors(ord_obj: OrderLifecycleState) -> Tuple[int, int]:
            floor_ts = ord_obj.sent_ts_ms
            if ord_obj.last_event_ts_ms is not None and ord_obj.last_event_ts_ms > floor_ts:
                floor_ts = ord_obj.last_event_ts_ms
            if ord_obj.cancel_sent_ts_ms is not None and ord_obj.cancel_sent_ts_ms > floor_ts:
                floor_ts = ord_obj.cancel_sent_ts_ms
            if self._last_known_event_ts_ms is not None and self._last_known_event_ts_ms > floor_ts:
                floor_ts = self._last_known_event_ts_ms
            floor_seq = max(ord_obj.created_seq_num, ord_obj.last_seq_num, self._highest_observed_seq)
            return floor_ts, floor_seq

        # Validate optional reconciled_fills upfront so snapshot cumulative fills AND omitted
        # orders share one authoritative fill-evidence table and global fill_id attribution guard.
        fills_by_cloid: Dict[str, List[RestFillRecord]] = {}
        batch_fill_records: Dict[str, RestFillRecord] = {}
        if reconciled_fills is not None:
            for frec in reconciled_fills:
                if not isinstance(frec, RestFillRecord):
                    raise TypeError(f"Expected RestFillRecord, got {type(frec).__name__}")
                assert_no_secrets(frec)
                order = self._orders.get(frec.cloid)
                if order is None:
                    if frec.cloid not in foreign:
                        foreign.append(frec.cloid)
                    continue
                if frec.coin != order.coin:
                    _add_conflict(
                        f"{frec.cloid}: REST fill coin ({frec.coin}) != local coin ({order.coin})",
                        cloid=frec.cloid,
                    )
                    continue
                if not _check_rest_fill_owner(frec.fill_id, frec.cloid):
                    continue
                prev_batch = batch_fill_records.get(frec.fill_id)
                if prev_batch is not None:
                    if (
                        prev_batch.cloid != frec.cloid
                        or prev_batch.coin != frec.coin
                        or prev_batch.fill_qty != frec.fill_qty
                        or prev_batch.fill_px != frec.fill_px
                        or prev_batch.is_maker != frec.is_maker
                        or prev_batch.fee_usd != frec.fee_usd
                    ):
                        _add_conflict(
                            f"{frec.cloid}: REST_FILL_CONFLICTING_EVIDENCE — conflicting duplicate "
                            f"RestFillRecord for fill_id {frec.fill_id!r}",
                            cloid=frec.cloid,
                        )
                    continue
                prev_confirmed = self._confirmed_fill_details.get(frec.fill_id)
                if prev_confirmed is not None:
                    _, p_coin, p_qty, p_px, p_fee, p_maker = prev_confirmed
                    fee_conflict = (
                        frec.fee_usd is not None
                        and p_fee is not None
                        and q_usd(frec.fee_usd) != q_usd(p_fee)
                    )
                    maker_conflict = p_maker is not None and p_maker != frec.is_maker
                    if (
                        p_coin != frec.coin
                        or p_qty != frec.fill_qty
                        or q_px(p_px) != q_px(frec.fill_px)
                        or maker_conflict
                        or fee_conflict
                    ):
                        _add_conflict(
                            f"{frec.cloid}: REST_FILL_CONFLICTING_EVIDENCE — fill_id {frec.fill_id!r} "
                            f"disagrees with previously confirmed fill details",
                            cloid=frec.cloid,
                        )
                        continue
                batch_fill_records[frec.fill_id] = frec
                fills_by_cloid.setdefault(frec.cloid, []).append(frec)

        for snap, must_be_terminal in combined_snaps:
            if snap.cloid in seen_snap_cloids:
                _add_conflict(
                    f"{snap.cloid}: DUPLICATE_REST_SNAPSHOT entry for cloid",
                    cloid=snap.cloid,
                )
                continue
            seen_snap_cloids.add(snap.cloid)

            if must_be_terminal and snap.status not in TERMINAL_ORDER_STATES:
                _add_conflict(
                    f"{snap.cloid}: terminal_order_snapshots entry must have terminal status, got {snap.status.value}",
                    cloid=snap.cloid,
                )
                continue

            order = self._orders.get(snap.cloid)
            if order is None:
                foreign.append(snap.cloid)
                continue
            if snap.coin != order.coin:
                _add_conflict(
                    f"{snap.cloid}: REST coin ({snap.coin}) != local coin ({order.coin})",
                    cloid=snap.cloid,
                )
                continue
            order_floor_ts, order_floor_seq = _order_watermark_floors(order)
            if sts is None or sts < order_floor_ts:
                _add_conflict(
                    f"{snap.cloid}: REST_SNAPSHOT_PREDATES_UNRESOLVED_INTENT — "
                    f"snapshot_ts_ms={sts} < required_ts_ms={order_floor_ts} "
                    f"(created_ts_ms={order.sent_ts_ms}, last_known_event_ts_ms={self._last_known_event_ts_ms})",
                    cloid=snap.cloid,
                )
                continue
            if snap_seq < order_floor_seq:
                _add_conflict(
                    f"{snap.cloid}: REST_SNAPSHOT_SEQ_PREDATES_INTENT — "
                    f"snapshot_seq_num={snap_seq} < required_seq={order_floor_seq}",
                    cloid=snap.cloid,
                )
                continue
            snap_fill_owner_ok = True
            for sfid in snap.fill_ids:
                if not _check_rest_fill_owner(sfid, snap.cloid):
                    snap_fill_owner_ok = False
            if not snap_fill_owner_ok:
                continue
            if snap.filled_qty < order.filled_qty:
                _add_conflict(
                    f"{snap.cloid}: REST filled_qty ({snap.filled_qty}) < local filled_qty ({order.filled_qty})",
                    cloid=snap.cloid,
                )
                continue
            if snap.filled_qty > order.sent_qty:
                _add_conflict(
                    f"{snap.cloid}: REST filled_qty ({snap.filled_qty}) > sent_qty ({order.sent_qty})",
                    cloid=snap.cloid,
                )
                continue

            # Validate authoritative status & exact quantity conservation BEFORE planning commit.
            was_cancel_race = order.state in (
                OrderState.CANCEL_PENDING_UNCERTAIN,
                OrderState.CANCEL_REJECTED_FILLED,
            )
            increment_cancel_race = False
            if snap.status in (OrderState.FILLED, OrderState.CANCEL_REJECTED_FILLED):
                if snap.filled_qty != order.sent_qty:
                    _add_conflict(
                        f"{snap.cloid}: QUANTITY_CONSERVATION_VIOLATION — REST {snap.status.value} "
                        f"reports filled_qty={snap.filled_qty} != sent_qty={order.sent_qty} "
                        f"with open_qty=0, cancelled_qty=0",
                        cloid=snap.cloid,
                    )
                    continue
                if snap.open_qty is not None and snap.open_qty != _DEC_ZERO:
                    _add_conflict(
                        f"{snap.cloid}: QUANTITY_CONSERVATION_VIOLATION — REST {snap.status.value} "
                        f"must have open_qty=0, got {snap.open_qty}",
                        cloid=snap.cloid,
                    )
                    continue
                if snap.cancelled_qty is not None and snap.cancelled_qty != _DEC_ZERO:
                    _add_conflict(
                        f"{snap.cloid}: QUANTITY_CONSERVATION_VIOLATION — REST {snap.status.value} "
                        f"must have cancelled_qty=0, got {snap.cancelled_qty}",
                        cloid=snap.cloid,
                    )
                    continue
                target_open = _DEC_ZERO
                target_cancelled = _DEC_ZERO
                if order.state == OrderState.CANCEL_PENDING_UNCERTAIN:
                    target_state = OrderState.CANCEL_REJECTED_FILLED
                    increment_cancel_race = True
                elif was_cancel_race or order.state == OrderState.CANCELLED:
                    target_state = OrderState.CANCEL_REJECTED_FILLED
                    increment_cancel_race = order.state == OrderState.CANCELLED
                else:
                    target_state = snap.status
            elif snap.status == OrderState.POST_ONLY_REJECTED:
                if snap.filled_qty != _DEC_ZERO or order.filled_qty != _DEC_ZERO:
                    _add_conflict(
                        f"{snap.cloid}: QUANTITY_CONSERVATION_VIOLATION — REST POST_ONLY_REJECTED "
                        f"cannot have filled_qty={snap.filled_qty}",
                        cloid=snap.cloid,
                    )
                    continue
                if order.is_terminal and order.state != OrderState.POST_ONLY_REJECTED:
                    _add_conflict(
                        f"{snap.cloid}: cannot transition terminal {order.state.value} to POST_ONLY_REJECTED",
                        cloid=snap.cloid,
                    )
                    continue
                target_open = _DEC_ZERO
                target_cancelled = order.sent_qty
                if snap.open_qty is not None and snap.open_qty != _DEC_ZERO:
                    _add_conflict(
                        f"{snap.cloid}: QUANTITY_CONSERVATION_VIOLATION — REST POST_ONLY_REJECTED open_qty={snap.open_qty}",
                        cloid=snap.cloid,
                    )
                    continue
                if snap.cancelled_qty is not None and snap.cancelled_qty != target_cancelled:
                    _add_conflict(
                        f"{snap.cloid}: QUANTITY_CONSERVATION_VIOLATION — REST POST_ONLY_REJECTED "
                        f"cancelled_qty={snap.cancelled_qty} != sent_qty={order.sent_qty}",
                        cloid=snap.cloid,
                    )
                    continue
                target_state = OrderState.POST_ONLY_REJECTED
            elif snap.status in (
                OrderState.CANCELLED,
                OrderState.EXPIRED,
                OrderState.RECONCILED_TERMINAL,
            ):
                if (
                    order.state in (OrderState.FILLED, OrderState.CANCEL_REJECTED_FILLED)
                    and snap.status != OrderState.RECONCILED_TERMINAL
                ):
                    _add_conflict(
                        f"{snap.cloid}: cannot downgrade terminal {order.state.value} to {snap.status.value}",
                        cloid=snap.cloid,
                    )
                    continue
                target_open = _DEC_ZERO
                target_cancelled = _normalize_zero(order.sent_qty - snap.filled_qty)
                if snap.open_qty is not None and snap.open_qty != _DEC_ZERO:
                    _add_conflict(
                        f"{snap.cloid}: QUANTITY_CONSERVATION_VIOLATION — terminal REST {snap.status.value} "
                        f"must have open_qty=0, got {snap.open_qty}",
                        cloid=snap.cloid,
                    )
                    continue
                if snap.cancelled_qty is not None and snap.cancelled_qty != target_cancelled:
                    _add_conflict(
                        f"{snap.cloid}: QUANTITY_CONSERVATION_VIOLATION — REST {snap.status.value} "
                        f"cancelled_qty={snap.cancelled_qty} != sent-filled={target_cancelled}",
                        cloid=snap.cloid,
                    )
                    continue
                target_state = snap.status
            elif snap.status in (OrderState.OPEN, OrderState.PARTIALLY_FILLED):
                if order.is_terminal:
                    _add_conflict(
                        f"{snap.cloid}: cannot reopen terminal {order.state.value} order via REST {snap.status.value}",
                        cloid=snap.cloid,
                    )
                    continue
                if snap.filled_qty >= order.sent_qty:
                    _add_conflict(
                        f"{snap.cloid}: QUANTITY_CONSERVATION_VIOLATION — REST {snap.status.value} "
                        f"has zero remaining open_qty (filled={snap.filled_qty}, sent={order.sent_qty})",
                        cloid=snap.cloid,
                    )
                    continue
                if snap.status == OrderState.PARTIALLY_FILLED and snap.filled_qty == _DEC_ZERO:
                    _add_conflict(
                        f"{snap.cloid}: inconsistent REST PARTIALLY_FILLED with filled_qty=0",
                        cloid=snap.cloid,
                    )
                    continue
                target_open = _normalize_zero(order.sent_qty - snap.filled_qty)
                target_cancelled = _DEC_ZERO
                if snap.open_qty is not None and snap.open_qty != target_open:
                    _add_conflict(
                        f"{snap.cloid}: QUANTITY_CONSERVATION_VIOLATION — REST {snap.status.value} "
                        f"open_qty={snap.open_qty} != sent-filled={target_open}",
                        cloid=snap.cloid,
                    )
                    continue
                if snap.cancelled_qty is not None and snap.cancelled_qty != _DEC_ZERO:
                    _add_conflict(
                        f"{snap.cloid}: QUANTITY_CONSERVATION_VIOLATION — live REST {snap.status.value} "
                        f"must have cancelled_qty=0, got {snap.cancelled_qty}",
                        cloid=snap.cloid,
                    )
                    continue
                target_state = (
                    OrderState.PARTIALLY_FILLED if snap.filled_qty > _DEC_ZERO else OrderState.OPEN
                )
            else:
                _add_conflict(
                    f"{snap.cloid}: non-authoritative REST status {snap.status.value} cannot reconcile order",
                    cloid=snap.cloid,
                )
                continue

            if not self._verify_quantity_conservation(
                order.sent_qty, snap.filled_qty, target_open, target_cancelled
            ):
                _add_conflict(
                    f"{snap.cloid}: QUANTITY_CONSERVATION_VIOLATION — "
                    f"filled({snap.filled_qty})+open({target_open})+cancelled({target_cancelled}) != sent({order.sent_qty})",
                    cloid=snap.cloid,
                )
                continue

            # Fix #8: Match & retain REST reconciled_fills / fill_ids for EVERY cumulative fill
            # increase (including terminal rows) and verify unique qty/notional/fee consistency
            # BEFORE commit so delayed WS frames can never double-credit or misstate a fill.
            delta_qty = _normalize_zero(snap.filled_qty - order.filled_qty)
            already_seen_for_order = set(order.fill_ids)
            commit_fill_ids: List[str] = list(snap.fill_ids)
            snap_new_fills: List[RestFillRecord] = []
            if reconciled_fills is not None:
                cloid_fills = fills_by_cloid.get(snap.cloid, ())
                local_seen_fids = set(already_seen_for_order)
                new_evidence_qty = _DEC_ZERO
                new_evidence_notional = _DEC_ZERO
                new_evidence_fees = _DEC_ZERO
                for frec in cloid_fills:
                    if frec.fill_id not in commit_fill_ids:
                        commit_fill_ids.append(frec.fill_id)
                    if frec.fill_id in local_seen_fids:
                        continue
                    local_seen_fids.add(frec.fill_id)
                    snap_new_fills.append(frec)
                    new_evidence_qty = _normalize_zero(new_evidence_qty + frec.fill_qty)
                    new_evidence_notional = _normalize_zero(
                        new_evidence_notional + (frec.fill_qty * frec.fill_px)
                    )
                    fee_val = (
                        self._estimate_fill_fee(frec.fill_qty, frec.fill_px, frec.is_maker)
                        if frec.fee_usd is None
                        else frec.fee_usd
                    )
                    new_evidence_fees = _normalize_zero(new_evidence_fees + fee_val)
                if new_evidence_qty != delta_qty:
                    _add_conflict(
                        f"{snap.cloid}: REST_FILL_EVIDENCE_MISMATCH — REST cumulative filled_qty increase "
                        f"({delta_qty}) does not reconcile to supplied reconciled_fills ({new_evidence_qty})",
                        cloid=snap.cloid,
                    )
                    continue
                unmatched_snap_fids = [fid for fid in snap.fill_ids if fid not in local_seen_fids]
                if unmatched_snap_fids:
                    _add_conflict(
                        f"{snap.cloid}: REST_FILL_EVIDENCE_MISMATCH — snapshot fill_ids "
                        f"{unmatched_snap_fids!r} missing from supplied reconciled_fills",
                        cloid=snap.cloid,
                    )
                    continue
                if delta_qty > _DEC_ZERO and snap.avg_fill_px is not None:
                    expected_cum_notional = _normalize_zero(
                        order.filled_notional_usd + new_evidence_notional
                    )
                    expected_avg_px = expected_cum_notional / snap.filled_qty
                    if abs(q_px(expected_avg_px) - q_px(snap.avg_fill_px)) > Decimal("0.000001"):
                        _add_conflict(
                            f"{snap.cloid}: REST_FILL_NOTIONAL_MISMATCH — reconciled_fills VWAP "
                            f"({q_px(expected_avg_px)}) != snapshot avg_fill_px ({q_px(snap.avg_fill_px)})",
                            cloid=snap.cloid,
                        )
                        continue
                if delta_qty > _DEC_ZERO and snap.fees_paid_usd is not None:
                    expected_cum_fees = _normalize_zero(order.fees_paid_usd + new_evidence_fees)
                    if abs(q_usd(expected_cum_fees) - q_usd(snap.fees_paid_usd)) > Decimal("0.000001"):
                        _add_conflict(
                            f"{snap.cloid}: REST_FILL_FEE_MISMATCH — reconciled_fills cumulative fees "
                            f"({q_usd(expected_cum_fees)}) != snapshot fees_paid_usd ({q_usd(snap.fees_paid_usd)})",
                            cloid=snap.cloid,
                        )
                        continue
            else:
                new_snap_fids = list(
                    dict.fromkeys(fid for fid in snap.fill_ids if fid not in already_seen_for_order)
                )
                if delta_qty > _DEC_ZERO and not new_snap_fids:
                    _add_conflict(
                        f"{snap.cloid}: REST_FILL_EVIDENCE_MISSING — REST filled_qty increase "
                        f"({delta_qty}) requires attributable fill_ids or reconciled_fills evidence",
                        cloid=snap.cloid,
                    )
                    continue
                if delta_qty > _DEC_ZERO and len(new_snap_fids) > 1:
                    _add_conflict(
                        f"{snap.cloid}: REST_FILL_EVIDENCE_AMBIGUOUS — multiple new fill_ids "
                        f"{new_snap_fids!r} for delta ({delta_qty}) require itemized reconciled_fills",
                        cloid=snap.cloid,
                    )
                    continue
                single_snap_detail: Optional[Tuple[str, Decimal, Decimal, Optional[Decimal]]] = None
                if delta_qty > _DEC_ZERO and len(new_snap_fids) == 1:
                    assert snap.avg_fill_px is not None
                    delta_notional = _normalize_zero(
                        (snap.filled_qty * snap.avg_fill_px) - order.filled_notional_usd
                    )
                    if delta_notional <= _DEC_ZERO:
                        _add_conflict(
                            f"{snap.cloid}: REST_FILL_NOTIONAL_MISMATCH — implied delta notional "
                            f"({delta_notional}) must be > 0 for delta ({delta_qty})",
                            cloid=snap.cloid,
                        )
                        continue
                    implied_px = delta_notional / delta_qty
                    implied_fee = (
                        _normalize_zero(snap.fees_paid_usd - order.fees_paid_usd)
                        if snap.fees_paid_usd is not None
                        else self._estimate_fill_fee(delta_qty, implied_px, order.post_only)
                    )
                    single_snap_detail = (new_snap_fids[0], delta_qty, implied_px, implied_fee)

            planned_updates[snap.cloid] = {
                "kind": "snapshot",
                "snap": snap,
                "target_state": target_state,
                "target_filled": snap.filled_qty,
                "target_open": target_open,
                "target_cancelled": target_cancelled,
                "increment_cancel_race": increment_cancel_race,
                "commit_fill_ids": tuple(dict.fromkeys(commit_fill_ids)),
                "new_fills": snap_new_fills,
                "single_snap_fill_detail": single_snap_detail if reconciled_fills is None else None,
            }

        # Account for EVERY tracked unresolved order omitted from REST open/terminal snapshots.
        unresolved_orders: List[str] = []
        omitted_resolved_by_coin: Dict[str, List[str]] = {}
        has_fill_and_pos_evidence = (
            reconciled_fills is not None and norm_rest_positions is not None
        )

        for cid in sorted(self._orders.keys()):
            order = self._orders[cid]
            if order.is_terminal:
                continue
            if cid in planned_updates:
                continue
            if cid in conflicted_cloids:
                unresolved_orders.append(cid)
                continue

            if not has_fill_and_pos_evidence:
                unresolved_orders.append(cid)
                _add_conflict(
                    f"{cid}: UNRESOLVED_OMITTED_ORDER (state={order.state.value}, coin={order.coin}) "
                    "omitted from REST snapshot without confirmed terminal outcome or "
                    "complete fill+position reconciliation evidence",
                    cloid=cid,
                    is_omission=True,
                )
                continue

            # Fix #7: Require REST snapshot timestamp & watermark to cover both the unresolved
            # intent creation time AND last known event timestamp before resolving as terminal.
            order_floor_ts = order.sent_ts_ms
            if order.last_event_ts_ms is not None and order.last_event_ts_ms > order_floor_ts:
                order_floor_ts = order.last_event_ts_ms
            if order.cancel_sent_ts_ms is not None and order.cancel_sent_ts_ms > order_floor_ts:
                order_floor_ts = order.cancel_sent_ts_ms
            if self._last_known_event_ts_ms is not None and self._last_known_event_ts_ms > order_floor_ts:
                order_floor_ts = self._last_known_event_ts_ms
            order_floor_seq = max(order.created_seq_num, order.last_seq_num, self._highest_observed_seq)

            if sts is None or sts < order_floor_ts:
                unresolved_orders.append(cid)
                _add_conflict(
                    f"{cid}: REST_SNAPSHOT_PREDATES_UNRESOLVED_INTENT — "
                    f"snapshot_ts_ms={sts} < required_ts_ms={order_floor_ts} "
                    f"(created_ts_ms={order.sent_ts_ms}, last_known_event_ts_ms={self._last_known_event_ts_ms})",
                    cloid=cid,
                )
                continue
            if snap_seq < order_floor_seq:
                unresolved_orders.append(cid)
                _add_conflict(
                    f"{cid}: REST_SNAPSHOT_SEQ_PREDATES_INTENT — "
                    f"snapshot_seq_num={snap_seq} < required_seq={order_floor_seq}",
                    cloid=cid,
                )
                continue

            assert norm_rest_positions is not None
            if order.coin not in norm_rest_positions:
                unresolved_orders.append(cid)
                _add_conflict(
                    f"{cid}: UNRESOLVED_OMITTED_ORDER (state={order.state.value}) "
                    f"missing authoritative REST position for coin {order.coin}",
                    cloid=cid,
                    is_omission=True,
                )
                continue

            # Stage omitted-order fill reconciliation (deduplicating fill_ids).
            local_seen = set(self._seen_fill_ids) | set(order.fill_ids)
            new_fills: List[RestFillRecord] = []
            added_qty = _DEC_ZERO
            for frec in fills_by_cloid.get(cid, ()):
                if frec.fill_id in local_seen:
                    continue
                local_seen.add(frec.fill_id)
                new_fills.append(frec)
                added_qty = _normalize_zero(added_qty + frec.fill_qty)

            candidate_filled = _normalize_zero(order.filled_qty + added_qty)
            if candidate_filled > order.sent_qty:
                unresolved_orders.append(cid)
                _add_conflict(
                    f"{cid}: REST reconciled_fills overfill ({candidate_filled} > sent {order.sent_qty})",
                    cloid=cid,
                )
                continue

            target_open = _DEC_ZERO
            target_cancelled = _normalize_zero(order.sent_qty - candidate_filled)
            inc_race = False
            if candidate_filled == order.sent_qty:
                if order.state == OrderState.CANCEL_PENDING_UNCERTAIN:
                    target_state = OrderState.CANCEL_REJECTED_FILLED
                    inc_race = True
                else:
                    target_state = OrderState.FILLED
            else:
                target_state = OrderState.RECONCILED_TERMINAL

            planned_updates[cid] = {
                "kind": "fill_position_evidence",
                "new_fills": new_fills,
                "target_state": target_state,
                "target_filled": candidate_filled,
                "target_open": target_open,
                "target_cancelled": target_cancelled,
                "increment_cancel_race": inc_race,
            }
            omitted_resolved_by_coin.setdefault(order.coin, []).append(cid)

        # Cross-check authoritative REST net positions whenever provided.
        if norm_rest_positions is not None:
            planned_pos: Dict[str, Decimal] = {}
            for cid, order in self._orders.items():
                plan = planned_updates.get(cid)
                fqty = plan["target_filled"] if plan is not None else order.filled_qty
                if fqty > _DEC_ZERO:
                    delta = side_sign(order.side) * fqty
                    planned_pos[order.coin] = _normalize_zero(planned_pos.get(order.coin, _DEC_ZERO) + delta)
            for fb in self._orphan_fallback_states.values():
                if fb.confirmed_filled_qty > _DEC_ZERO:
                    delta = side_sign(fb.side) * fb.confirmed_filled_qty
                    planned_pos[fb.coin] = _normalize_zero(planned_pos.get(fb.coin, _DEC_ZERO) + delta)

            for coin, rest_pos in sorted(norm_rest_positions.items()):
                exp_pos = q_qty(planned_pos.get(coin, _DEC_ZERO))
                act_pos = q_qty(rest_pos)
                if exp_pos != act_pos:
                    _add_conflict(
                        f"POSITION_RECONCILIATION_MISMATCH({coin}): mirrored_qty={exp_pos} != rest_qty={act_pos}"
                    )
                    for ocid in omitted_resolved_by_coin.get(coin, ()):
                        if ocid not in unresolved_orders:
                            unresolved_orders.append(ocid)

        unresolved_sorted = tuple(sorted(set(unresolved_orders)))
        has_unacked_foreign = bool(foreign) and not acknowledge_foreign
        updated: List[str] = []
        orphans: List[OrphanFallbackAction] = []

        if conflicts or unresolved_sorted or has_unacked_foreign:
            if has_unacked_foreign and not conflicts and not unresolved_sorted:
                self._feed_health = FeedHealthState.FOREIGN_ORDER_HALT
            elif self._feed_health == FeedHealthState.HEALTHY:
                self._feed_health = FeedHealthState.SEQUENCE_GAP_HALT
            self._openings_allowed = False
            self._reconcile_required = True
            reconciled_ok = False
            if unresolved_sorted and not non_omission_conflicts and not has_unacked_foreign:
                status_str = "RECONCILE_INCOMPLETE_UNRESOLVED_ORDERS"
            else:
                status_str = "RECONCILE_FAILED_HALT_MAINTAINED"
        else:
            # Phase 2: Atomic commit of all validated planned updates.
            for cid in sorted(planned_updates.keys()):
                plan = planned_updates[cid]
                order = self._orders[cid]
                if plan["kind"] == "snapshot":
                    snap = plan["snap"]
                    if snap.venue_order_id is not None:
                        order.venue_order_id = snap.venue_order_id
                    owner_key = f"order:{cid}"
                    delta_qty = _normalize_zero(snap.filled_qty - order.filled_qty)
                    plan_new_fills: List[RestFillRecord] = plan.get("new_fills", [])
                    if delta_qty > _DEC_ZERO:
                        if plan_new_fills:
                            for frec in plan_new_fills:
                                slice_notional = frec.fill_qty * frec.fill_px
                                order.filled_qty = _normalize_zero(order.filled_qty + frec.fill_qty)
                                order.filled_notional_usd = _normalize_zero(
                                    order.filled_notional_usd + slice_notional
                                )
                                order.avg_fill_px = order.filled_notional_usd / order.filled_qty
                                fee_val = (
                                    self._estimate_fill_fee(frec.fill_qty, frec.fill_px, frec.is_maker)
                                    if frec.fee_usd is None
                                    else frec.fee_usd
                                )
                                order.fees_paid_usd = _normalize_zero(order.fees_paid_usd + fee_val)
                                if frec.is_maker:
                                    order.maker_filled_qty = _normalize_zero(
                                        order.maker_filled_qty + frec.fill_qty
                                    )
                                else:
                                    order.taker_filled_qty = _normalize_zero(
                                        order.taker_filled_qty + frec.fill_qty
                                    )
                                self._confirmed_fill_details[frec.fill_id] = (
                                    owner_key,
                                    order.coin,
                                    frec.fill_qty,
                                    frec.fill_px,
                                    fee_val,
                                    frec.is_maker,
                                )
                        else:
                            assert snap.avg_fill_px is not None
                            order.filled_qty = snap.filled_qty
                            order.avg_fill_px = snap.avg_fill_px
                            order.filled_notional_usd = _normalize_zero(
                                snap.filled_qty * snap.avg_fill_px
                            )
                            single_detail = plan.get("single_snap_fill_detail")
                            if snap.fees_paid_usd is not None:
                                order.fees_paid_usd = snap.fees_paid_usd
                            elif single_detail is not None and single_detail[3] is not None:
                                order.fees_paid_usd = _normalize_zero(
                                    order.fees_paid_usd + single_detail[3]
                                )
                            else:
                                order.fees_paid_usd = _normalize_zero(
                                    order.fees_paid_usd
                                    + self._estimate_fill_fee(delta_qty, snap.avg_fill_px, order.post_only)
                                )
                            if order.post_only:
                                order.maker_filled_qty = _normalize_zero(
                                    order.maker_filled_qty + delta_qty
                                )
                            else:
                                order.taker_filled_qty = _normalize_zero(
                                    order.taker_filled_qty + delta_qty
                                )
                            if single_detail is not None:
                                s_fid, s_qty, s_px, s_fee = single_detail
                                self._confirmed_fill_details[s_fid] = (
                                    owner_key,
                                    order.coin,
                                    s_qty,
                                    s_px,
                                    s_fee,
                                    None,
                                )
                    for fid in plan["commit_fill_ids"]:
                        if fid not in order.fill_ids:
                            order.fill_ids = order.fill_ids + (fid,)
                        self._seen_fill_ids.add(fid)
                        self._confirmed_fill_attribution[fid] = owner_key
                else:
                    owner_key = f"order:{cid}"
                    for frec in plan["new_fills"]:
                        slice_notional = frec.fill_qty * frec.fill_px
                        order.filled_qty = _normalize_zero(order.filled_qty + frec.fill_qty)
                        order.filled_notional_usd = _normalize_zero(
                            order.filled_notional_usd + slice_notional
                        )
                        order.avg_fill_px = order.filled_notional_usd / order.filled_qty
                        fee_val = (
                            self._estimate_fill_fee(frec.fill_qty, frec.fill_px, frec.is_maker)
                            if frec.fee_usd is None
                            else frec.fee_usd
                        )
                        order.fees_paid_usd = _normalize_zero(order.fees_paid_usd + fee_val)
                        if frec.is_maker:
                            order.maker_filled_qty = _normalize_zero(order.maker_filled_qty + frec.fill_qty)
                        else:
                            order.taker_filled_qty = _normalize_zero(order.taker_filled_qty + frec.fill_qty)
                        self._confirmed_fill_details[frec.fill_id] = (
                            owner_key,
                            order.coin,
                            frec.fill_qty,
                            frec.fill_px,
                            fee_val,
                            frec.is_maker,
                        )
                        order.fill_ids = order.fill_ids + (frec.fill_id,)
                        self._seen_fill_ids.add(frec.fill_id)
                        self._confirmed_fill_attribution[frec.fill_id] = owner_key

                order.state = plan["target_state"]
                order.open_qty = plan["target_open"]
                order.cancelled_qty = plan["target_cancelled"]
                order.exposure_uncertain = False
                if plan["increment_cancel_race"]:
                    order.cancel_race_resolved = True
                    self._cancel_race_resolved_count += 1
                assert self._verify_quantity_conservation(
                    order.sent_qty, order.filled_qty, order.open_qty, order.cancelled_qty
                )
                updated.append(cid)

            self._last_seq = snap_seq
            if snap_seq > self._highest_observed_seq:
                self._highest_observed_seq = snap_seq
            if sts is not None and (self._last_known_event_ts_ms is None or sts > self._last_known_event_ts_ms):
                self._last_known_event_ts_ms = sts
            self._last_event_arrival_ms = ts if arrival_ts_ms is None else arrival_ts_ms
            self._feed_health = FeedHealthState.HEALTHY
            self._openings_allowed = True
            self._reconcile_required = False
            self._reconcile_count += 1
            reconciled_ok = True
            status_str = "RECONCILED_HEALTHY"

            # Re-evaluate all tracked pairs for one-leg orphan exposure after clean reconciliation.
            for pid in sorted(self._pair_orders.keys()):
                act = self.evaluate_orphan_exposure(pid, ts, book_by_coin=book_by_coin)
                if act is not None:
                    orphans.append(act)

        digest = self._append_chain(
            "REST_RECONCILE",
            {
                "status": status_str,
                "previous_seq": prev_seq,
                "snapshot_seq": snap_seq,
                "updated_count": len(updated),
                "foreign_orders": foreign,
                "conflicts": conflicts,
                "unresolved_orders": list(unresolved_sorted),
                "orphan_count": len(orphans),
                "now_ms": ts,
            },
        )
        return ReconcileResult(
            reconciled=reconciled_ok,
            status=status_str,
            snapshot_seq_num=snap_seq,
            previous_seq_num=prev_seq,
            feed_health=self._feed_health,
            openings_allowed=self._openings_allowed,
            reductions_allowed=True,
            reconcile_required=self._reconcile_required,
            orders_updated=tuple(updated),
            foreign_orders=tuple(foreign),
            conflicts=tuple(conflicts),
            orphan_actions=tuple(orphans),
            chain_digest=digest,
            unresolved_orders=unresolved_sorted,
        )

    # -- One-Leg Orphan Exposure Detector & Fallback Reconciliation ---------
    @staticmethod
    def _derive_orphan_fallback_id(
        *,
        venue: str,
        pair_id: str,
        coin: str,
        side: OrderSide,
        attempt_number: int,
        detected_at_ms: int,
        source_cloid: str,
    ) -> str:
        material = f"{venue}|{pair_id}|{coin}|{side.value}|{attempt_number}|{detected_at_ms}|{source_cloid}"
        return "ofb-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]

    def get_orphan_fallback(self, fallback_id: str) -> Optional[OrphanFallbackState]:
        return self._orphan_fallback_states.get(_require_non_empty_str("fallback_id", fallback_id))

    def pending_orphan_fallbacks(self, pair_id: Optional[str] = None) -> Tuple[OrphanFallbackState, ...]:
        """Return all pending/ambiguous/partially-filled unclosed orphan fallback requests."""
        open_statuses = frozenset({
            OrphanFallbackStatus.PENDING,
            OrphanFallbackStatus.AMBIGUOUS,
            OrphanFallbackStatus.PARTIALLY_FILLED,
        })
        if pair_id is not None:
            pid = _require_non_empty_str("pair_id", pair_id)
            ids = self._pair_fallback_ids.get(pid, [])
            return tuple(
                self._orphan_fallback_states[fid]
                for fid in ids
                if fid in self._orphan_fallback_states
                and self._orphan_fallback_states[fid].status in open_statuses
            )
        return tuple(
            fb for fb in self._orphan_fallback_states.values() if fb.status in open_statuses
        )

    def reconcile_orphan_fallback(
        self,
        fallback_id: str,
        *,
        status: Union[OrphanFallbackStatus, str],
        confirmed_filled_qty: Decimal,
        now_ms: int,
        avg_fill_px: Optional[Decimal] = None,
        fill_ids: Sequence[str] = (),
        reason: str = "",
    ) -> OrphanFallbackState:
        """Reconcile an emitted/pending/ambiguous orphan fallback request by deterministic ID.

        ONLY confirmed filled quantity credits orphan mitigation; exact quantity conservation
        (requested == confirmed_filled + pending + failed) is strictly enforced.
        """
        fid = _require_non_empty_str("fallback_id", fallback_id)
        ts = _require_int("now_ms", now_ms, min_val=0)
        fb = self._orphan_fallback_states.get(fid)
        if fb is None:
            raise KeyError(f"Unknown orphan fallback_id {fid!r} in mirror")

        if isinstance(status, OrphanFallbackStatus):
            target_status = status
        elif isinstance(status, str):
            target_status = OrphanFallbackStatus(status.strip().upper())
        else:
            raise ValueError(f"status must be OrphanFallbackStatus, got {status!r}")

        new_filled = to_decimal("confirmed_filled_qty", confirmed_filled_qty, allow_zero=True)
        if new_filled < fb.confirmed_filled_qty:
            raise ValueError(
                f"Cannot rewind confirmed_filled_qty for {fid}: {new_filled} < {fb.confirmed_filled_qty}"
            )
        if new_filled > fb.requested_qty:
            self._halt_on_conservation_violation(
                kind="ORPHAN_FALLBACK_OVERFILL_HALT",
                payload={
                    "fallback_id": fid,
                    "requested_qty": _dec_to_canon_str(fb.requested_qty),
                    "confirmed_filled_qty": _dec_to_canon_str(new_filled),
                },
            )
            raise OverfillError(
                f"Orphan fallback {fid} overfill: confirmed {new_filled} > requested {fb.requested_qty}"
            )

        if new_filled > _DEC_ZERO and avg_fill_px is None and fb.avg_fill_px is None:
            raise ValueError(f"Orphan fallback {fid} with confirmed_filled_qty > 0 requires avg_fill_px")
        parsed_px = (
            to_decimal("avg_fill_px", avg_fill_px)
            if avg_fill_px is not None
            else fb.avg_fill_px
        )
        parsed_fids = tuple(_require_non_empty_str("fill_id", x) for x in fill_ids)
        if not isinstance(reason, str):
            raise ValueError(f"reason must be str, got {type(reason).__name__}")

        if target_status == OrphanFallbackStatus.FILLED:
            if new_filled != fb.requested_qty:
                self._halt_on_conservation_violation(
                    kind="QUANTITY_CONSERVATION_HALT",
                    payload={
                        "fallback_id": fid,
                        "reason": "ORPHAN_FALLBACK_FILLED_QTY_MISMATCH",
                        "requested_qty": _dec_to_canon_str(fb.requested_qty),
                        "confirmed_filled_qty": _dec_to_canon_str(new_filled),
                    },
                )
                raise QuantityConservationError(
                    f"Orphan fallback {fid} marked FILLED with confirmed_filled_qty ({new_filled}) "
                    f"!= requested_qty ({fb.requested_qty})"
                )
            new_pending = _DEC_ZERO
            new_failed = _DEC_ZERO
        elif target_status == OrphanFallbackStatus.FAILED:
            new_pending = _DEC_ZERO
            new_failed = _normalize_zero(fb.requested_qty - new_filled)
        elif target_status == OrphanFallbackStatus.PARTIALLY_FILLED:
            if new_filled <= _DEC_ZERO or new_filled >= fb.requested_qty:
                raise QuantityConservationError(
                    f"Orphan fallback {fid} PARTIALLY_FILLED requires 0 < confirmed_filled_qty < requested_qty"
                )
            new_pending = _normalize_zero(fb.requested_qty - new_filled)
            new_failed = _DEC_ZERO
        else:
            # PENDING / AMBIGUOUS
            if new_filled == fb.requested_qty:
                target_status = OrphanFallbackStatus.FILLED
                new_pending = _DEC_ZERO
                new_failed = _DEC_ZERO
            else:
                new_pending = _normalize_zero(fb.requested_qty - new_filled)
                new_failed = _DEC_ZERO

        assert self._verify_quantity_conservation(
            fb.requested_qty, new_filled, new_pending, new_failed
        )

        # Fix #9: Require new, globally unique per-fill evidence for EVERY positive confirmed
        # quantity delta while keeping exact replays idempotent. Bind each confirmed fill_id
        # globally to ONE unique order or fallback BEFORE mutating confirmed_filled_qty.
        owner_key = f"fallback:{fid}"
        unique_fids = tuple(dict.fromkeys(parsed_fids))
        for cfid in unique_fids:
            existing_owner = self._confirmed_fill_attribution.get(cfid)
            if existing_owner is not None and existing_owner != owner_key:
                self._halt_on_conservation_violation(
                    kind="DUPLICATE_FILL_ATTRIBUTION_HALT",
                    payload={
                        "fill_id": cfid,
                        "existing_owner": existing_owner,
                        "attempted_owner": owner_key,
                        "fallback_id": fid,
                    },
                )
                raise QuantityConservationError(
                    f"DUPLICATE_FILL_ATTRIBUTION: fill_id {cfid!r} already confirmed on "
                    f"{existing_owner!r}; cannot re-attribute to {owner_key!r}"
                )

        delta_filled = _normalize_zero(new_filled - fb.confirmed_filled_qty)
        new_fids = tuple(cfid for cfid in unique_fids if cfid not in fb.fill_ids)
        if delta_filled > _DEC_ZERO:
            if not new_fids:
                self._halt_on_conservation_violation(
                    kind="FALLBACK_FILL_EVIDENCE_MISSING_HALT",
                    payload={
                        "fallback_id": fid,
                        "delta_filled": _dec_to_canon_str(delta_filled),
                        "supplied_fill_ids": list(unique_fids),
                        "existing_fill_ids": list(fb.fill_ids),
                    },
                )
                raise QuantityConservationError(
                    f"FALLBACK_FILL_EVIDENCE_REQUIRED: positive confirmed_filled_qty delta "
                    f"({delta_filled}) for fallback {fid} requires new globally unique fill_ids"
                )
            for cfid in new_fids:
                if cfid in self._seen_fill_ids or cfid in self._confirmed_fill_attribution:
                    self._halt_on_conservation_violation(
                        kind="DUPLICATE_FILL_ATTRIBUTION_HALT",
                        payload={
                            "fill_id": cfid,
                            "attempted_owner": owner_key,
                            "fallback_id": fid,
                        },
                    )
                    raise QuantityConservationError(
                        f"DUPLICATE_FILL_ATTRIBUTION: fill_id {cfid!r} already consumed; "
                        f"cannot reuse for positive delta on {owner_key!r}"
                    )
        elif new_fids:
            self._halt_on_conservation_violation(
                kind="FALLBACK_ZERO_DELTA_NEW_FILL_IDS_HALT",
                payload={
                    "fallback_id": fid,
                    "new_fill_ids": list(new_fids),
                },
            )
            raise QuantityConservationError(
                f"FALLBACK_ZERO_DELTA_NEW_FILL_IDS: cannot attach new fill_ids {list(new_fids)!r} "
                f"to zero confirmed_filled_qty delta on fallback {fid}"
            )

        fb.status = target_status
        fb.confirmed_filled_qty = new_filled
        fb.pending_qty = new_pending
        fb.failed_qty = new_failed
        fb.avg_fill_px = parsed_px
        for cfid in unique_fids:
            if cfid not in fb.fill_ids:
                fb.fill_ids = fb.fill_ids + (cfid,)
            self._seen_fill_ids.add(cfid)
            self._confirmed_fill_attribution[cfid] = owner_key
        fb.last_updated_ms = ts
        if reason:
            fb.reason = reason

        self._append_chain(
            "ORPHAN_FALLBACK_RECONCILED",
            {
                "fallback_id": fid,
                "pair_id": fb.pair_id,
                "coin": fb.coin,
                "side": fb.side.value,
                "status": fb.status.value,
                "requested_qty": _dec_to_canon_str(fb.requested_qty),
                "confirmed_filled_qty": _dec_to_canon_str(fb.confirmed_filled_qty),
                "pending_qty": _dec_to_canon_str(fb.pending_qty),
                "failed_qty": _dec_to_canon_str(fb.failed_qty),
                "now_ms": ts,
            },
        )
        return fb

    def evaluate_orphan_exposure(
        self,
        pair_id: str,
        now_ms: int,
        *,
        book_by_coin: Optional[Mapping[str, BookQuote]] = None,
        mark_px_by_coin: Optional[Mapping[str, Decimal]] = None,
    ) -> Optional[OrphanFallbackAction]:
        """Detect one-leg orphan exposure on ``pair_id`` and emit mandatory taker fallback.

        Never credits unconfirmed fallback emissions toward exposure reduction:
        residual exposure is dynamically revalued from actual open leg quantities
        minus ONLY confirmed filled fallback quantities at the current mark/book price.
        """
        pid = _require_non_empty_str("pair_id", pair_id)
        ts = _require_int("now_ms", now_ms, min_val=0)
        cloids = self._pair_orders.get(pid, [])
        if len(cloids) < 2:
            return None

        legs = [self._orders[c] for c in cloids if c in self._orders]
        filled_legs = [o for o in legs if o.filled_qty > _DEC_ZERO]
        if not filled_legs:
            return None

        failed_hedge_states = frozenset({
            OrderState.POST_ONLY_REJECTED,
            OrderState.CANCELLED,
            OrderState.EXPIRED,
            OrderState.RECONCILED_TERMINAL,
        })
        failed_legs = [
            o for o in legs if o.state in failed_hedge_states and o.filled_qty < o.sent_qty
        ]
        all_terminal = all(o.is_terminal for o in legs)
        if not failed_legs and not all_terminal:
            return None

        # Compute actual net open signed quantity per coin from legs + CONFIRMED fallback fills ONLY.
        net_qty_by_coin: Dict[str, Decimal] = {}
        ref_px_by_coin: Dict[str, Decimal] = {}
        legs_by_coin: Dict[str, List[OrderLifecycleState]] = {}

        for leg in legs:
            legs_by_coin.setdefault(leg.coin, []).append(leg)
            if leg.coin not in ref_px_by_coin:
                ref_px_by_coin[leg.coin] = self._resolve_valuation_px(
                    leg, ts, book_by_coin, mark_px_by_coin
                )
            if leg.filled_qty > _DEC_ZERO:
                signed_qty = side_sign(leg.side) * leg.filled_qty
                net_qty_by_coin[leg.coin] = _normalize_zero(
                    net_qty_by_coin.get(leg.coin, _DEC_ZERO) + signed_qty
                )

        # Credit ONLY confirmed_filled_qty from reconciled fallback requests (never pending emissions!).
        pair_fb_ids = self._pair_fallback_ids.get(pid, [])
        prior_unconfirmed_ids: List[str] = []
        for fid in pair_fb_ids:
            fb = self._orphan_fallback_states[fid]
            if fb.confirmed_filled_qty > _DEC_ZERO:
                signed_fb_qty = side_sign(fb.side) * fb.confirmed_filled_qty
                net_qty_by_coin[fb.coin] = _normalize_zero(
                    net_qty_by_coin.get(fb.coin, _DEC_ZERO) + signed_fb_qty
                )
            if fb.status in (
                OrphanFallbackStatus.PENDING,
                OrphanFallbackStatus.AMBIGUOUS,
                OrphanFallbackStatus.PARTIALLY_FILLED,
            ):
                prior_unconfirmed_ids.append(fid)

        # Dynamically revalue residual exposure at current mark/book prices.
        residual_net_usd = _DEC_ZERO
        coin_signed_usd: List[Tuple[str, Decimal, Decimal, Decimal]] = []
        for coin in sorted(net_qty_by_coin.keys()):
            net_q = net_qty_by_coin[coin]
            if net_q == _DEC_ZERO:
                continue
            ref_px = ref_px_by_coin[coin]
            susd = _normalize_zero(net_q * ref_px)
            residual_net_usd = _normalize_zero(residual_net_usd + susd)
            coin_signed_usd.append((coin, net_q, susd, ref_px))

        max_orphan = self._pair_limits.get(pid, self.default_max_orphan_usd)
        if abs(residual_net_usd) <= max_orphan:
            return None

        # Choose the dominant coin/leg matching the direction of residual naked exposure.
        orphan_sign = _DEC_ONE if residual_net_usd > _DEC_ZERO else -_DEC_ONE
        same_dir_coins = [
            (coin, net_q, susd, ref_px)
            for coin, net_q, susd, ref_px in coin_signed_usd
            if susd * orphan_sign > _DEC_ZERO
        ]
        if not same_dir_coins:
            return None
        dom_coin, dom_net_qty, _dom_usd, dom_ref_px = max(same_dir_coins, key=lambda x: abs(x[2]))

        coin_legs = [o for o in legs_by_coin.get(dom_coin, []) if o.filled_qty > _DEC_ZERO]
        if not coin_legs:
            coin_legs = legs_by_coin.get(dom_coin, [])
        dominant_leg = max(coin_legs, key=lambda o: o.filled_qty)

        flatten_side = OrderSide.SELL if residual_net_usd > _DEC_ZERO else OrderSide.BUY
        raw_exit_qty = abs(residual_net_usd) / dom_ref_px
        exit_qty = q_qty(min(abs(dom_net_qty), raw_exit_qty))
        if exit_qty <= _DEC_ZERO:
            return None

        # Any prior PENDING fallback still unconfirmed when exposure remains live becomes AMBIGUOUS.
        for pfid in prior_unconfirmed_ids:
            pfb = self._orphan_fallback_states[pfid]
            if pfb.status == OrphanFallbackStatus.PENDING:
                pfb.status = OrphanFallbackStatus.AMBIGUOUS
                pfb.last_updated_ms = ts
                pfb.reason = pfb.reason or "unconfirmed_on_subsequent_exposure_evaluation"

        attempt_num = self._pair_fallback_attempts.get(pid, 0) + 1
        self._pair_fallback_attempts[pid] = attempt_num
        if attempt_num == 1:
            escalation_level = "INITIAL"
        elif attempt_num == 2:
            escalation_level = "ESCALATED_REEMIT"
        else:
            escalation_level = "ESCALATED_CRITICAL"

        fallback_id = self._derive_orphan_fallback_id(
            venue=self.venue,
            pair_id=pid,
            coin=dom_coin,
            side=flatten_side,
            attempt_number=attempt_num,
            detected_at_ms=ts,
            source_cloid=dominant_leg.cloid,
        )

        # Realistic taker fallback crossing cost (NEVER mid fill!).
        fresh_book: Optional[BookQuote] = None
        if book_by_coin is not None and dom_coin in book_by_coin:
            candidate_book = book_by_coin[dom_coin]
            ok_b, _ = check_book_quote(candidate_book, ts, max_bbo_age_ms=self.max_bbo_age_ms)
            if ok_b:
                fresh_book = candidate_book

        impact_frac = self.taker_slip_bp / _DEC_BPS
        if fresh_book is not None:
            ref_mid = fresh_book.mid
            if flatten_side == OrderSide.SELL:
                touch_px = fresh_book.bid
                cross_px = touch_px * (_DEC_ONE - impact_frac)
                half_spread_cost = q_usd(exit_qty * (ref_mid - touch_px))
                impact_cost = q_usd(exit_qty * (touch_px - cross_px))
            else:
                touch_px = fresh_book.ask
                cross_px = touch_px * (_DEC_ONE + impact_frac)
                half_spread_cost = q_usd(exit_qty * (touch_px - ref_mid))
                impact_cost = q_usd(exit_qty * (cross_px - touch_px))
            book_derived = True
        else:
            ref_mid = dom_ref_px
            hs_frac = DEFAULT_ORPHAN_FALLBACK_HALF_SPREAD_BP / _DEC_BPS
            if flatten_side == OrderSide.SELL:
                touch_px = ref_mid * (_DEC_ONE - hs_frac)
                cross_px = touch_px * (_DEC_ONE - impact_frac)
                half_spread_cost = q_usd(exit_qty * (ref_mid - touch_px))
                impact_cost = q_usd(exit_qty * (touch_px - cross_px))
            else:
                touch_px = ref_mid * (_DEC_ONE + hs_frac)
                cross_px = touch_px * (_DEC_ONE + impact_frac)
                half_spread_cost = q_usd(exit_qty * (touch_px - ref_mid))
                impact_cost = q_usd(exit_qty * (cross_px - touch_px))
            book_derived = False

        taker_fee = q_usd(exit_qty * cross_px * (self.taker_fee_bp / _DEC_BPS))
        total_cost = _normalize_zero(half_spread_cost + impact_cost + taker_fee)
        exit_notional_mid = exit_qty * ref_mid
        total_cost_bp = q_bp((total_cost / exit_notional_mid) * _DEC_BPS)

        if prior_unconfirmed_ids:
            trigger_reason = (
                f"UNMITIGATED_EXPOSURE_ESCALATION (attempt={attempt_num}, "
                f"prior_pending={','.join(prior_unconfirmed_ids)}): "
                f"|net_orphan_usd|={q_usd(abs(residual_net_usd))} > "
                f"max_orphan_usd={q_usd(max_orphan)}"
            )
        else:
            trigger_reason = (
                f"ONE_LEG_ORPHAN_EXPOSURE: |net_orphan_usd|={q_usd(abs(residual_net_usd))} > "
                f"max_orphan_usd={q_usd(max_orphan)} after hedge leg failure "
                f"({','.join(o.state.value for o in failed_legs) or 'TERMINAL_ASYMMETRY'})"
            )
        action = OrphanFallbackAction(
            action_type="ORPHAN_FALLBACK_CROSS",
            pair_id=pid,
            venue=self.venue,
            coin=dom_coin,
            side=flatten_side,
            reduce_only=True,
            orphan_qty=exit_qty,
            net_orphan_usd=q_usd(residual_net_usd),
            max_orphan_usd=q_usd(max_orphan),
            reference_mid_px=q_px(ref_mid),
            fallback_cross_px=q_px(cross_px),
            half_spread_cost_usd=half_spread_cost,
            impact_cost_usd=impact_cost,
            taker_fee_usd=taker_fee,
            total_orphan_cost_usd=total_cost,
            total_orphan_cost_bp=total_cost_bp,
            book_derived=book_derived,
            trigger_reason=trigger_reason,
            detected_at_ms=ts,
            source_cloid=dominant_leg.cloid,
            failed_hedge_cloids=tuple(o.cloid for o in failed_legs),
            fallback_id=fallback_id,
            attempt_number=attempt_num,
            escalation_level=escalation_level,
            prior_pending_fallback_ids=tuple(prior_unconfirmed_ids),
        )
        self._orphan_actions.append(action)
        self._orphan_fallback_states[fallback_id] = OrphanFallbackState(
            fallback_id=fallback_id,
            pair_id=pid,
            venue=self.venue,
            coin=dom_coin,
            side=flatten_side,
            requested_qty=exit_qty,
            attempt_number=attempt_num,
            emitted_at_ms=ts,
            status=OrphanFallbackStatus.PENDING,
            confirmed_filled_qty=_DEC_ZERO,
            pending_qty=exit_qty,
            failed_qty=_DEC_ZERO,
            last_updated_ms=ts,
        )
        self._pair_fallback_ids.setdefault(pid, []).append(fallback_id)

        self._append_chain(
            "ORPHAN_FALLBACK_CROSS",
            {
                "fallback_id": fallback_id,
                "attempt_number": attempt_num,
                "escalation_level": escalation_level,
                "prior_pending_fallback_ids": prior_unconfirmed_ids,
                "pair_id": pid,
                "coin": dom_coin,
                "side": flatten_side.value,
                "reduce_only": True,
                "orphan_qty": _dec_to_canon_str(exit_qty),
                "net_orphan_usd": _dec_to_canon_str(q_usd(residual_net_usd)),
                "total_orphan_cost_usd": _dec_to_canon_str(total_cost),
                "total_orphan_cost_bp": _dec_to_canon_str(total_cost_bp),
                "detected_at_ms": ts,
            },
        )
        return action

    def _resolve_valuation_px(
        self,
        leg: OrderLifecycleState,
        now_ms: int,
        book_by_coin: Optional[Mapping[str, BookQuote]],
        mark_px_by_coin: Optional[Mapping[str, Decimal]],
    ) -> Decimal:
        if book_by_coin is not None and leg.coin in book_by_coin:
            bk = book_by_coin[leg.coin]
            ok_b, _ = check_book_quote(bk, now_ms, max_bbo_age_ms=self.max_bbo_age_ms)
            if ok_b:
                return bk.mid
        if mark_px_by_coin is not None and leg.coin in mark_px_by_coin:
            return to_decimal("mark_px", mark_px_by_coin[leg.coin])
        if leg.avg_fill_px is not None:
            return leg.avg_fill_px
        return leg.limit_px

    # -- Inspection Helpers -------------------------------------------------
    def get_order(self, cloid: str) -> Optional[OrderLifecycleState]:
        return self._orders.get(_require_non_empty_str("cloid", cloid))

    def position_qty_by_coin(self) -> Dict[str, Decimal]:
        """Exact signed filled net position quantity by coin across orders and confirmed fallbacks."""
        pos: Dict[str, Decimal] = {}
        for o in self._orders.values():
            if o.filled_qty > _DEC_ZERO:
                delta = side_sign(o.side) * o.filled_qty
                pos[o.coin] = _normalize_zero(pos.get(o.coin, _DEC_ZERO) + delta)
        for fb in self._orphan_fallback_states.values():
            if fb.confirmed_filled_qty > _DEC_ZERO:
                delta = side_sign(fb.side) * fb.confirmed_filled_qty
                pos[fb.coin] = _normalize_zero(pos.get(fb.coin, _DEC_ZERO) + delta)
        return {k: q_qty(v) for k, v in sorted(pos.items())}

    def snapshot(self) -> Dict[str, Any]:
        """Return a strictly RFC-8259 JSON-safe snapshot of mirror state."""
        return {
            "schema_version": SCHEMA_VERSION,
            "execution_mode": EXECUTION_MODE,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
            "advisory_only": ADVISORY_ONLY,
            "venue": self.venue,
            "feed_health": self._feed_health.value,
            "openings_allowed": self._openings_allowed,
            "reductions_allowed": True,
            "reconcile_required": self._reconcile_required,
            "last_seq": self._last_seq,
            "last_event_arrival_ms": self._last_event_arrival_ms,
            "order_count": len(self._orders),
            "sequence_gap_count": self._sequence_gap_count,
            "disconnect_count": self._disconnect_count,
            "reconcile_count": self._reconcile_count,
            "cancel_race_resolved_count": self._cancel_race_resolved_count,
            "duplicate_fill_count": self._duplicate_fill_count,
            "foreign_event_count": len(self._foreign_events),
            "orphan_fallback_count": len(self._orphan_actions),
            "pending_orphan_fallback_count": len(self.pending_orphan_fallbacks()),
            "chain_length": self.chain_length,
            "chain_digest": self._chain_digest,
            "chain_valid": self.verify_event_chain(),
            "positions_by_coin": {
                k: _dec_to_json_float(v) for k, v in self.position_qty_by_coin().items()
            },
            "orders": {k: self._orders[k].to_dict() for k in sorted(self._orders.keys())},
            "orphan_fallback_actions": [a.to_dict() for a in self._orphan_actions],
            "orphan_fallback_states": {
                k: self._orphan_fallback_states[k].to_dict()
                for k in sorted(self._orphan_fallback_states.keys())
            },
        }


# ---------------------------------------------------------------------------
# Engine 2: PaperPostOnlyRouter (Bounded Post-Only + Fallback IOC Shortfall)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MarketStep:
    """One strictly causal market/tape step during passive order lifetime."""

    event_ts_ms: int
    arrival_ts_ms: int
    bid: Decimal
    ask: Decimal
    trade_px: Optional[Decimal] = None
    trade_sz: Decimal = _DEC_ZERO
    aggressor_side: Optional[OrderSide] = None
    post_only_rejected: bool = False
    cancel_race_fill_qty: Decimal = _DEC_ZERO

    def __post_init__(self) -> None:
        ets = _require_int("event_ts_ms", self.event_ts_ms, min_val=0)
        ats = _require_int("arrival_ts_ms", self.arrival_ts_ms, min_val=0)
        if ats < ets:
            raise ValueError(f"Causal violation: arrival_ts_ms ({ats}) < event_ts_ms ({ets})")
        object.__setattr__(self, "event_ts_ms", ets)
        object.__setattr__(self, "arrival_ts_ms", ats)

        bid_d = to_decimal("bid", self.bid)
        ask_d = to_decimal("ask", self.ask)
        if bid_d >= ask_d:
            raise ValueError(f"Crossed/invalid MarketStep book: bid ({bid_d}) >= ask ({ask_d})")
        object.__setattr__(self, "bid", bid_d)
        object.__setattr__(self, "ask", ask_d)

        tsz = to_decimal("trade_sz", self.trade_sz, allow_zero=True)
        object.__setattr__(self, "trade_sz", tsz)
        if tsz > _DEC_ZERO:
            if self.trade_px is None:
                raise ValueError("MarketStep with trade_sz > 0 requires trade_px")
            if self.aggressor_side is None:
                raise ValueError("MarketStep with trade_sz > 0 requires aggressor_side")
            object.__setattr__(self, "trade_px", to_decimal("trade_px", self.trade_px))
            object.__setattr__(self, "aggressor_side", normalize_side(self.aggressor_side))
        else:
            if self.trade_px is not None:
                object.__setattr__(self, "trade_px", to_decimal("trade_px", self.trade_px))
            if self.aggressor_side is not None:
                object.__setattr__(self, "aggressor_side", normalize_side(self.aggressor_side))

        object.__setattr__(
            self, "post_only_rejected", _require_bool("post_only_rejected", self.post_only_rejected)
        )
        object.__setattr__(
            self,
            "cancel_race_fill_qty",
            to_decimal("cancel_race_fill_qty", self.cancel_race_fill_qty, allow_zero=True),
        )

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / _DEC_TWO


@dataclass(frozen=True)
class PaperRouteRequest:
    """Input specification for one paper post-only order routing simulation."""

    cycle_id: str
    coin: str
    side: OrderSide
    target_qty: Decimal
    decision_ts_ms: int
    arrival_book: BookQuote
    ttl_ms: Optional[int] = None
    reduce_only: bool = False
    leg: str = ""
    pair_id: Optional[str] = None
    queue_ahead_qty: Decimal = _DEC_ZERO
    orphan_cost_usd: Decimal = _DEC_ZERO
    live: bool = False

    def __post_init__(self) -> None:
        assert_paper_only(self.live)
        object.__setattr__(self, "cycle_id", _require_non_empty_str("cycle_id", self.cycle_id))
        object.__setattr__(self, "coin", _require_non_empty_str("coin", self.coin))
        object.__setattr__(self, "side", normalize_side(self.side))
        object.__setattr__(self, "target_qty", to_decimal("target_qty", self.target_qty))
        object.__setattr__(
            self, "decision_ts_ms", _require_int("decision_ts_ms", self.decision_ts_ms, min_val=0)
        )
        if not isinstance(self.arrival_book, BookQuote):
            raise TypeError(f"arrival_book must be BookQuote, got {type(self.arrival_book).__name__}")
        if self.arrival_book.coin != self.coin:
            raise ValueError(
                f"Book coin mismatch: request coin={self.coin!r} != arrival_book.coin={self.arrival_book.coin!r}"
            )
        if self.ttl_ms is not None:
            object.__setattr__(self, "ttl_ms", _require_int("ttl_ms", self.ttl_ms, min_val=0))
        object.__setattr__(self, "reduce_only", _require_bool("reduce_only", self.reduce_only))
        if not isinstance(self.leg, str):
            raise ValueError(f"leg must be str, got {type(self.leg).__name__}")
        if self.pair_id is not None:
            object.__setattr__(self, "pair_id", _require_non_empty_str("pair_id", self.pair_id))
        object.__setattr__(
            self,
            "queue_ahead_qty",
            to_decimal("queue_ahead_qty", self.queue_ahead_qty, allow_zero=True),
        )
        object.__setattr__(
            self,
            "orphan_cost_usd",
            to_decimal("orphan_cost_usd", self.orphan_cost_usd, allow_zero=True),
        )


@dataclass(frozen=True)
class RoutedOrderReport:
    """Exact Decimal execution & implementation-shortfall audit for one routed order."""

    venue: str
    cloid: str
    coin: str
    side: OrderSide
    status: str
    reject_reason: str
    reduce_only: bool
    decision_ts_ms: int
    completed_ts_ms: int
    ttl_ms: int
    arrival_mid_px: Decimal
    post_only_limit_px: Optional[Decimal]
    fallback_ioc_px: Optional[Decimal]
    immediate_ioc_px: Decimal
    target_qty: Decimal
    filled_maker_qty: Decimal
    filled_taker_qty: Decimal
    unfilled_qty: Decimal
    avg_exec_px: Optional[Decimal]
    arrival_notional_usd: Decimal
    maker_price_cost_usd: Decimal
    taker_price_cost_usd: Decimal
    total_price_cost_usd: Decimal
    maker_fee_usd: Decimal
    taker_fee_usd: Decimal
    total_fee_usd: Decimal
    orphan_cost_usd: Decimal
    total_is_usd: Decimal
    total_is_bp: Optional[Decimal]
    immediate_ioc_price_cost_usd: Decimal
    immediate_ioc_fee_usd: Decimal
    immediate_ioc_is_usd: Decimal
    immediate_ioc_is_bp: Decimal
    savings_vs_ioc_usd: Optional[Decimal]
    savings_vs_ioc_bp: Optional[Decimal]
    maker_fill_ratio: Decimal
    used_fallback_cross: bool
    post_only_rejected: bool
    aborted_adverse_drift: bool
    cancel_race_fill_qty: Decimal
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    @property
    def filled_total_qty(self) -> Decimal:
        return _normalize_zero(self.filled_maker_qty + self.filled_taker_qty)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "venue": self.venue,
            "cloid": self.cloid,
            "coin": self.coin,
            "side": self.side.value,
            "status": self.status,
            "reject_reason": self.reject_reason,
            "reduce_only": self.reduce_only,
            "decision_ts_ms": self.decision_ts_ms,
            "completed_ts_ms": self.completed_ts_ms,
            "ttl_ms": self.ttl_ms,
            "arrival_mid_px": _dec_to_json_float(self.arrival_mid_px),
            "post_only_limit_px": _dec_to_json_float(self.post_only_limit_px),
            "fallback_ioc_px": _dec_to_json_float(self.fallback_ioc_px),
            "immediate_ioc_px": _dec_to_json_float(self.immediate_ioc_px),
            "target_qty": _dec_to_json_float(self.target_qty),
            "filled_maker_qty": _dec_to_json_float(self.filled_maker_qty),
            "filled_taker_qty": _dec_to_json_float(self.filled_taker_qty),
            "filled_total_qty": _dec_to_json_float(self.filled_total_qty),
            "unfilled_qty": _dec_to_json_float(self.unfilled_qty),
            "avg_exec_px": _dec_to_json_float(self.avg_exec_px),
            "arrival_notional_usd": _dec_to_json_float(self.arrival_notional_usd),
            "maker_price_cost_usd": _dec_to_json_float(self.maker_price_cost_usd),
            "taker_price_cost_usd": _dec_to_json_float(self.taker_price_cost_usd),
            "total_price_cost_usd": _dec_to_json_float(self.total_price_cost_usd),
            "maker_fee_usd": _dec_to_json_float(self.maker_fee_usd),
            "taker_fee_usd": _dec_to_json_float(self.taker_fee_usd),
            "total_fee_usd": _dec_to_json_float(self.total_fee_usd),
            "orphan_cost_usd": _dec_to_json_float(self.orphan_cost_usd),
            "total_is_usd": _dec_to_json_float(self.total_is_usd),
            "total_is_bp": _dec_to_json_float(self.total_is_bp),
            "immediate_ioc_price_cost_usd": _dec_to_json_float(self.immediate_ioc_price_cost_usd),
            "immediate_ioc_fee_usd": _dec_to_json_float(self.immediate_ioc_fee_usd),
            "immediate_ioc_is_usd": _dec_to_json_float(self.immediate_ioc_is_usd),
            "immediate_ioc_is_bp": _dec_to_json_float(self.immediate_ioc_is_bp),
            "savings_vs_ioc_usd": _dec_to_json_float(self.savings_vs_ioc_usd),
            "savings_vs_ioc_bp": _dec_to_json_float(self.savings_vs_ioc_bp),
            "maker_fill_ratio": _dec_to_json_float(self.maker_fill_ratio),
            "used_fallback_cross": self.used_fallback_cross,
            "post_only_rejected": self.post_only_rejected,
            "aborted_adverse_drift": self.aborted_adverse_drift,
            "cancel_race_fill_qty": _dec_to_json_float(self.cancel_race_fill_qty),
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
            "fee_schedule_verified": self.fee_schedule_verified,
        }


@dataclass(frozen=True)
class SideShortfallSummary:
    """Aggregated Implementation Shortfall & C318 honesty breakdown for one cohort/side."""

    cohort: str
    order_count: int
    executed_count: int
    rejected_count: int
    mean_is_bp: Optional[Decimal]
    p95_is_bp: Optional[Decimal]
    notional_weighted_is_bp: Optional[Decimal]
    mean_ioc_benchmark_is_bp: Optional[Decimal]
    mean_savings_vs_ioc_bp: Optional[Decimal]
    notional_weighted_savings_vs_ioc_bp: Optional[Decimal]
    maker_fill_rate: Optional[Decimal]
    fallback_cross_rate: Optional[Decimal]
    taker_fallback_notional_share: Optional[Decimal]
    orphan_leg_count: int
    total_orphan_cost_usd: Decimal
    mean_orphan_cost_bp: Optional[Decimal]
    total_arrival_notional_usd: Decimal
    total_is_usd: Decimal
    total_ioc_benchmark_is_usd: Decimal
    total_savings_vs_ioc_usd: Decimal
    negative_savings_detected: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cohort": self.cohort,
            "order_count": self.order_count,
            "executed_count": self.executed_count,
            "rejected_count": self.rejected_count,
            "mean_is_bp": _dec_to_json_float(self.mean_is_bp),
            "p95_is_bp": _dec_to_json_float(self.p95_is_bp),
            "notional_weighted_is_bp": _dec_to_json_float(self.notional_weighted_is_bp),
            "mean_ioc_benchmark_is_bp": _dec_to_json_float(self.mean_ioc_benchmark_is_bp),
            "mean_savings_vs_ioc_bp": _dec_to_json_float(self.mean_savings_vs_ioc_bp),
            "notional_weighted_savings_vs_ioc_bp": _dec_to_json_float(
                self.notional_weighted_savings_vs_ioc_bp
            ),
            "maker_fill_rate": _dec_to_json_float(self.maker_fill_rate),
            "fallback_cross_rate": _dec_to_json_float(self.fallback_cross_rate),
            "taker_fallback_notional_share": _dec_to_json_float(self.taker_fallback_notional_share),
            "orphan_leg_count": self.orphan_leg_count,
            "total_orphan_cost_usd": _dec_to_json_float(self.total_orphan_cost_usd),
            "mean_orphan_cost_bp": _dec_to_json_float(self.mean_orphan_cost_bp),
            "total_arrival_notional_usd": _dec_to_json_float(self.total_arrival_notional_usd),
            "total_is_usd": _dec_to_json_float(self.total_is_usd),
            "total_ioc_benchmark_is_usd": _dec_to_json_float(self.total_ioc_benchmark_is_usd),
            "total_savings_vs_ioc_usd": _dec_to_json_float(self.total_savings_vs_ioc_usd),
            "negative_savings_detected": self.negative_savings_detected,
        }


@dataclass(frozen=True)
class RouterExecutionStats:
    """Complete router execution shortfall report with per-side BUY/SELL C318 honesty."""

    venue: str
    overall: SideShortfallSummary
    by_side: Mapping[str, SideShortfallSummary]
    c318_honesty_note: str
    execution_mode: str = EXECUTION_MODE
    live_order_capable: bool = LIVE_ORDER_CAPABLE
    fee_schedule_verified: bool = FEE_SCHEDULE_VERIFIED

    def to_dict(self) -> Dict[str, Any]:
        return {
            "venue": self.venue,
            "execution_mode": self.execution_mode,
            "live_order_capable": self.live_order_capable,
            "fee_schedule_verified": self.fee_schedule_verified,
            "overall": self.overall.to_dict(),
            "by_side": {k: v.to_dict() for k, v in sorted(self.by_side.items())},
            "c318_honesty_note": self.c318_honesty_note,
        }


def _aggregate_cohort(
    cohort: str,
    reports: Sequence[RoutedOrderReport],
) -> SideShortfallSummary:
    order_count = len(reports)
    executed = [r for r in reports if r.filled_total_qty > _DEC_ZERO and r.total_is_bp is not None]
    rejected_count = sum(1 for r in reports if r.status == "REJECTED")
    exec_count = len(executed)

    if exec_count == 0:
        return SideShortfallSummary(
            cohort=cohort,
            order_count=order_count,
            executed_count=0,
            rejected_count=rejected_count,
            mean_is_bp=None,
            p95_is_bp=None,
            notional_weighted_is_bp=None,
            mean_ioc_benchmark_is_bp=None,
            mean_savings_vs_ioc_bp=None,
            notional_weighted_savings_vs_ioc_bp=None,
            maker_fill_rate=None,
            fallback_cross_rate=None,
            taker_fallback_notional_share=None,
            orphan_leg_count=0,
            total_orphan_cost_usd=_DEC_ZERO,
            mean_orphan_cost_bp=None,
            total_arrival_notional_usd=_DEC_ZERO,
            total_is_usd=_DEC_ZERO,
            total_ioc_benchmark_is_usd=_DEC_ZERO,
            total_savings_vs_ioc_usd=_DEC_ZERO,
            negative_savings_detected=False,
        )

    is_bps = [r.total_is_bp for r in executed if r.total_is_bp is not None]
    ioc_bps = [r.immediate_ioc_is_bp for r in executed]
    sav_bps = [r.savings_vs_ioc_bp for r in executed if r.savings_vs_ioc_bp is not None]

    n_dec = Decimal(exec_count)
    mean_is = q_bp(sum(is_bps, _DEC_ZERO) / n_dec)
    p95_is = _decimal_quantile_p95(is_bps)
    mean_ioc = q_bp(sum(ioc_bps, _DEC_ZERO) / n_dec)
    mean_sav = q_bp(sum(sav_bps, _DEC_ZERO) / n_dec)

    total_notional = q_usd(sum((r.arrival_notional_usd for r in executed), _DEC_ZERO))
    total_is_usd = q_usd(sum((r.total_is_usd for r in executed), _DEC_ZERO))
    total_ioc_usd = q_usd(sum((r.immediate_ioc_is_usd for r in executed), _DEC_ZERO))
    total_sav_usd = _normalize_zero(total_ioc_usd - total_is_usd)

    nw_is_bp = q_bp((total_is_usd / total_notional) * _DEC_BPS) if total_notional > _DEC_ZERO else None
    nw_ioc_bp = (
        q_bp((total_ioc_usd / total_notional) * _DEC_BPS) if total_notional > _DEC_ZERO else None
    )
    nw_sav_bp = (
        _normalize_zero(nw_ioc_bp - nw_is_bp)
        if (nw_ioc_bp is not None and nw_is_bp is not None)
        else None
    )

    sum_maker_notional = sum((r.filled_maker_qty * r.arrival_mid_px for r in executed), _DEC_ZERO)
    sum_taker_notional = sum((r.filled_taker_qty * r.arrival_mid_px for r in executed), _DEC_ZERO)
    sum_filled_notional = sum_maker_notional + sum_taker_notional
    maker_fill_rate = (
        q_rate(sum_maker_notional / sum_filled_notional)
        if sum_filled_notional > _DEC_ZERO
        else None
    )
    taker_share = (
        _normalize_zero(_DEC_ONE - maker_fill_rate)
        if maker_fill_rate is not None
        else None
    )
    fallback_rate = q_rate(Decimal(sum(1 for r in executed if r.used_fallback_cross)) / n_dec)

    orphan_orders = [r for r in executed if r.orphan_cost_usd > _DEC_ZERO]
    total_orphan_usd = q_usd(sum((r.orphan_cost_usd for r in executed), _DEC_ZERO))
    orphan_bps = [
        q_bp((r.orphan_cost_usd / r.arrival_notional_usd) * _DEC_BPS)
        for r in executed
        if r.arrival_notional_usd > _DEC_ZERO
    ]
    mean_orphan_bp = q_bp(sum(orphan_bps, _DEC_ZERO) / n_dec) if orphan_bps else _DEC_ZERO

    neg_detected = bool(
        (mean_sav is not None and mean_sav < _DEC_ZERO)
        or (nw_sav_bp is not None and nw_sav_bp < _DEC_ZERO)
        or any(s < _DEC_ZERO for s in sav_bps)
    )

    return SideShortfallSummary(
        cohort=cohort,
        order_count=order_count,
        executed_count=exec_count,
        rejected_count=rejected_count,
        mean_is_bp=mean_is,
        p95_is_bp=p95_is,
        notional_weighted_is_bp=nw_is_bp,
        mean_ioc_benchmark_is_bp=mean_ioc,
        mean_savings_vs_ioc_bp=mean_sav,
        notional_weighted_savings_vs_ioc_bp=nw_sav_bp,
        maker_fill_rate=maker_fill_rate,
        fallback_cross_rate=fallback_rate,
        taker_fallback_notional_share=taker_share,
        orphan_leg_count=len(orphan_orders),
        total_orphan_cost_usd=total_orphan_usd,
        mean_orphan_cost_bp=mean_orphan_bp,
        total_arrival_notional_usd=total_notional,
        total_is_usd=total_is_usd,
        total_ioc_benchmark_is_usd=total_ioc_usd,
        total_savings_vs_ioc_usd=total_sav_usd,
        negative_savings_detected=neg_detected,
    )


class PaperPostOnlyRouter:
    """Offline paper post-only execution router with bounded TTL and IOC fallback.

    Enforces:
      - ``PAPER_SHADOW_ONLY`` / ``LIVE_ORDER_CAPABLE = False`` (``live=True`` -> ``PermissionError``)
      - Causal arrival-latency and 30 s BBO freshness guards
      - No-mid-fill realistic execution (touch + slip + maker/taker fees)
      - Exact ``Decimal`` (`ROUND_HALF_UP`) IS accounting vs Immediate IOC benchmark
      - Full HL_EDGE 145 / C318 honesty (never masking negative savings vs IOC)
    """

    def __init__(
        self,
        *,
        venue: str = "hyperliquid",
        maker_fee_bp: Optional[Decimal] = None,
        taker_fee_bp: Optional[Decimal] = None,
        taker_slip_bp: Optional[Decimal] = None,
        max_bbo_age_ms: int = MAX_BBO_AGE_MS,
        min_notional_usd: Decimal = MIN_ORDER_USD_DEFAULT,
        default_ttl_ms: int = 10_000,
        abort_drift_bp: Optional[Decimal] = None,
        mirror: Optional[OrderLifecycleMirror] = None,
        live: bool = False,
    ) -> None:
        assert_paper_only(live)
        self._schedule = get_venue_schedule(venue)
        self.venue: str = self._schedule.venue
        self.maker_fee_bp: Decimal = (
            self._schedule.maker_bp
            if maker_fee_bp is None
            else to_decimal("maker_fee_bp", maker_fee_bp, allow_zero=True)
        )
        self.taker_fee_bp: Decimal = (
            self._schedule.taker_bp
            if taker_fee_bp is None
            else to_decimal("taker_fee_bp", taker_fee_bp, allow_zero=True)
        )
        self.taker_slip_bp: Decimal = (
            self._schedule.default_slip_bp
            if taker_slip_bp is None
            else to_decimal("taker_slip_bp", taker_slip_bp, allow_zero=True)
        )
        self.max_bbo_age_ms: int = _require_int("max_bbo_age_ms", max_bbo_age_ms, min_val=1)
        self.min_notional_usd: Decimal = to_decimal(
            "min_notional_usd", min_notional_usd, allow_zero=True
        )
        self.default_ttl_ms: int = _require_int("default_ttl_ms", default_ttl_ms, min_val=0)
        self.abort_drift_bp: Optional[Decimal] = (
            None
            if abort_drift_bp is None
            else to_decimal("abort_drift_bp", abort_drift_bp)
        )
        self.mirror: Optional[OrderLifecycleMirror] = mirror
        self._reports: List[RoutedOrderReport] = []

    @property
    def reports(self) -> Tuple[RoutedOrderReport, ...]:
        return tuple(self._reports)

    def _ioc_cross_px(self, side: OrderSide, bid: Decimal, ask: Decimal) -> Decimal:
        slip_frac = self.taker_slip_bp / _DEC_BPS
        if side == OrderSide.BUY:
            return q_px(ask * (_DEC_ONE + slip_frac))
        return q_px(bid * (_DEC_ONE - slip_frac))

    def _make_rejected_report(
        self,
        *,
        cloid: str,
        req: PaperRouteRequest,
        ttl_ms: int,
        reason: str,
        rounded_qty: Decimal,
        ioc_px: Decimal,
        ioc_price_cost: Decimal,
        ioc_fee: Decimal,
        ioc_is_usd: Decimal,
        ioc_is_bp: Decimal,
    ) -> RoutedOrderReport:
        arr_mid = q_px(req.arrival_book.mid)
        arr_ntl = q_usd(rounded_qty * arr_mid) if rounded_qty > _DEC_ZERO else _DEC_ZERO
        rep = RoutedOrderReport(
            venue=self.venue,
            cloid=cloid,
            coin=req.coin,
            side=req.side,
            status="REJECTED",
            reject_reason=reason,
            reduce_only=req.reduce_only,
            decision_ts_ms=req.decision_ts_ms,
            completed_ts_ms=req.decision_ts_ms,
            ttl_ms=ttl_ms,
            arrival_mid_px=arr_mid,
            post_only_limit_px=None,
            fallback_ioc_px=None,
            immediate_ioc_px=ioc_px,
            target_qty=rounded_qty,
            filled_maker_qty=_DEC_ZERO,
            filled_taker_qty=_DEC_ZERO,
            unfilled_qty=rounded_qty,
            avg_exec_px=None,
            arrival_notional_usd=arr_ntl,
            maker_price_cost_usd=_DEC_ZERO,
            taker_price_cost_usd=_DEC_ZERO,
            total_price_cost_usd=_DEC_ZERO,
            maker_fee_usd=_DEC_ZERO,
            taker_fee_usd=_DEC_ZERO,
            total_fee_usd=_DEC_ZERO,
            orphan_cost_usd=q_usd(req.orphan_cost_usd),
            total_is_usd=_DEC_ZERO,
            total_is_bp=None,
            immediate_ioc_price_cost_usd=ioc_price_cost,
            immediate_ioc_fee_usd=ioc_fee,
            immediate_ioc_is_usd=ioc_is_usd,
            immediate_ioc_is_bp=ioc_is_bp,
            savings_vs_ioc_usd=None,
            savings_vs_ioc_bp=None,
            maker_fill_ratio=_DEC_ZERO,
            used_fallback_cross=False,
            post_only_rejected=False,
            aborted_adverse_drift=False,
            cancel_race_fill_qty=_DEC_ZERO,
        )
        self._reports.append(rep)
        return rep

    def route_order(
        self,
        request: PaperRouteRequest,
        market_steps: Sequence[MarketStep] = (),
        *,
        live: bool = False,
    ) -> RoutedOrderReport:
        """Simulate one bounded post-only order with explicit IOC fallback & IS accounting."""
        assert_paper_only(live)
        if not isinstance(request, PaperRouteRequest):
            raise TypeError(f"Expected PaperRouteRequest, got {type(request).__name__}")
        assert_paper_only(request.live)
        assert_no_secrets(request)

        ttl_ms = self.default_ttl_ms if request.ttl_ms is None else request.ttl_ms
        cloid = encode_deterministic_cloid(self.venue, request.cycle_id, request.coin, request.leg)
        book0 = request.arrival_book
        arr_mid = q_px(book0.mid)
        s_sign = side_sign(request.side)

        rounded_qty = q_qty(round_to_lot(request.target_qty, book0.lot_size))
        bench_qty = rounded_qty if rounded_qty > _DEC_ZERO else q_qty(request.target_qty)
        ioc_px = self._ioc_cross_px(request.side, book0.bid, book0.ask)
        arr_ntl_bench = q_usd(bench_qty * arr_mid)
        ioc_price_cost = q_usd(s_sign * bench_qty * (ioc_px - arr_mid))
        ioc_fee = q_usd(bench_qty * ioc_px * (self.taker_fee_bp / _DEC_BPS))
        ioc_is_usd = _normalize_zero(ioc_price_cost + ioc_fee)
        ioc_is_bp = q_bp((ioc_is_usd / arr_ntl_bench) * _DEC_BPS)

        # 1. Fail-closed mirror feed-health gate (reductions always allowed).
        if self.mirror is not None:
            gate = self.mirror.can_submit_order(
                reduce_only=request.reduce_only,
                book=book0,
                now_ms=request.decision_ts_ms,
                pair_id=request.pair_id,
            )
            if not gate.allowed:
                return self._make_rejected_report(
                    cloid=cloid,
                    req=request,
                    ttl_ms=ttl_ms,
                    reason=gate.reason,
                    rounded_qty=rounded_qty,
                    ioc_px=ioc_px,
                    ioc_price_cost=ioc_price_cost,
                    ioc_fee=ioc_fee,
                    ioc_is_usd=ioc_is_usd,
                    ioc_is_bp=ioc_is_bp,
                )

        # 2. Causal arrival-latency & 30s BBO staleness guard (GROUND_TRUTH.md §6.1).
        ok_q, reason_q = check_book_quote(
            book0, request.decision_ts_ms, max_bbo_age_ms=self.max_bbo_age_ms
        )
        if not ok_q:
            return self._make_rejected_report(
                cloid=cloid,
                req=request,
                ttl_ms=ttl_ms,
                reason=reason_q,
                rounded_qty=rounded_qty,
                ioc_px=ioc_px,
                ioc_price_cost=ioc_price_cost,
                ioc_fee=ioc_fee,
                ioc_is_usd=ioc_is_usd,
                ioc_is_bp=ioc_is_bp,
            )

        # 3. Lot rounding & $10 minimum notional guard (GROUND_TRUTH.md §1.1).
        if rounded_qty <= _DEC_ZERO or (
            not request.reduce_only and (rounded_qty * arr_mid) < self.min_notional_usd
        ):
            return self._make_rejected_report(
                cloid=cloid,
                req=request,
                ttl_ms=ttl_ms,
                reason="MIN_NOTIONAL_OR_LOT_REJECTED",
                rounded_qty=rounded_qty,
                ioc_px=ioc_px,
                ioc_price_cost=ioc_price_cost,
                ioc_fee=ioc_fee,
                ioc_is_usd=ioc_is_usd,
                ioc_is_bp=ioc_is_bp,
            )

        # 4. Compute strictly non-crossing passive limit price rounded to venue tick.
        raw_touch = book0.bid if request.side == OrderSide.BUY else book0.ask
        p_limit = q_px(round_passive_price(raw_touch, book0.tick_size, request.side))
        if (request.side == OrderSide.BUY and p_limit >= book0.ask) or (
            request.side == OrderSide.SELL and p_limit <= book0.bid
        ):
            return self._make_rejected_report(
                cloid=cloid,
                req=request,
                ttl_ms=ttl_ms,
                reason="POST_ONLY_WOULD_CROSS_AFTER_TICK_ROUNDING",
                rounded_qty=rounded_qty,
                ioc_px=ioc_px,
                ioc_price_cost=ioc_price_cost,
                ioc_fee=ioc_fee,
                ioc_is_usd=ioc_is_usd,
                ioc_is_bp=ioc_is_bp,
            )

        # 5. Walk strictly causal market steps through bounded TTL window.
        deadline_ms = request.decision_ts_ms + ttl_ms
        remaining = rounded_qty
        filled_maker = _DEC_ZERO
        cancel_race_filled = _DEC_ZERO
        queue_ahead = request.queue_ahead_qty

        latest_bid = book0.bid
        latest_ask = book0.ask
        latest_book_ts = book0.book_ts_ms
        completed_ts = request.decision_ts_ms

        post_only_rej = False
        aborted_drift = False
        prev_arrival: Optional[int] = None

        for step in market_steps:
            if not isinstance(step, MarketStep):
                raise TypeError(f"Expected MarketStep, got {type(step).__name__}")
            if prev_arrival is not None and step.arrival_ts_ms < prev_arrival:
                raise ValueError(
                    f"Non-monotonic market step arrival_ts_ms: {step.arrival_ts_ms} < {prev_arrival}"
                )
            prev_arrival = step.arrival_ts_ms

            if step.arrival_ts_ms < request.decision_ts_ms:
                continue

            if step.arrival_ts_ms <= deadline_ms:
                latest_bid = step.bid
                latest_ask = step.ask
                latest_book_ts = step.event_ts_ms
                completed_ts = step.arrival_ts_ms

                if step.post_only_rejected and filled_maker == _DEC_ZERO:
                    post_only_rej = True
                    break

                # Optional C318 hard arrival-anchored adverse-drift abort.
                if self.abort_drift_bp is not None:
                    drift_bp = s_sign * ((step.mid - arr_mid) / arr_mid) * _DEC_BPS
                    if drift_bp >= self.abort_drift_bp:
                        aborted_drift = True
                        if step.cancel_race_fill_qty > _DEC_ZERO and remaining > _DEC_ZERO:
                            race_take = q_qty(min(remaining, step.cancel_race_fill_qty))
                            filled_maker = _normalize_zero(filled_maker + race_take)
                            cancel_race_filled = _normalize_zero(cancel_race_filled + race_take)
                            remaining = _normalize_zero(remaining - race_take)
                        break

                # Conservative queue-aware passive fill matching (maker_exec / carry_maker_bounded).
                opposing_aggressor = opposite_side(request.side)
                if (
                    remaining > _DEC_ZERO
                    and step.trade_sz > _DEC_ZERO
                    and step.trade_px is not None
                    and step.aggressor_side == opposing_aggressor
                ):
                    if request.side == OrderSide.BUY:
                        strictly_through = step.trade_px < p_limit
                        at_limit = step.trade_px == p_limit
                    else:
                        strictly_through = step.trade_px > p_limit
                        at_limit = step.trade_px == p_limit

                    fillable = _DEC_ZERO
                    if strictly_through:
                        queue_ahead = _DEC_ZERO
                        fillable = min(remaining, step.trade_sz)
                    elif at_limit:
                        if step.trade_sz <= queue_ahead:
                            queue_ahead = _normalize_zero(queue_ahead - step.trade_sz)
                        else:
                            excess = _normalize_zero(step.trade_sz - queue_ahead)
                            queue_ahead = _DEC_ZERO
                            fillable = min(remaining, excess)

                    if fillable > _DEC_ZERO:
                        take = q_qty(fillable)
                        filled_maker = _normalize_zero(filled_maker + take)
                        remaining = _normalize_zero(remaining - take)

                if step.cancel_race_fill_qty > _DEC_ZERO and remaining > _DEC_ZERO and step.arrival_ts_ms == deadline_ms:
                    race_take = q_qty(min(remaining, step.cancel_race_fill_qty))
                    filled_maker = _normalize_zero(filled_maker + race_take)
                    cancel_race_filled = _normalize_zero(cancel_race_filled + race_take)
                    remaining = _normalize_zero(remaining - race_take)

                if remaining == _DEC_ZERO:
                    break
            else:
                # First step after deadline triggers timeout cancel; honor any late cancel-race fill.
                if step.cancel_race_fill_qty > _DEC_ZERO and remaining > _DEC_ZERO:
                    race_take = q_qty(min(remaining, step.cancel_race_fill_qty))
                    filled_maker = _normalize_zero(filled_maker + race_take)
                    cancel_race_filled = _normalize_zero(cancel_race_filled + race_take)
                    remaining = _normalize_zero(remaining - race_take)
                    completed_ts = step.arrival_ts_ms
                break

        # 6. Fallback IOC cross for any unfilled remainder (checking fallback book staleness!).
        filled_taker = _DEC_ZERO
        unfilled_qty = _DEC_ZERO
        fallback_px: Optional[Decimal] = None
        used_fallback = False

        if remaining > _DEC_ZERO:
            fallback_eval_ts = max(completed_ts, deadline_ms if not (post_only_rej or aborted_drift) else completed_ts)
            if fallback_eval_ts - latest_book_ts > self.max_bbo_age_ms:
                unfilled_qty = remaining
                completed_ts = fallback_eval_ts
            else:
                fallback_px = self._ioc_cross_px(request.side, latest_bid, latest_ask)
                filled_taker = remaining
                used_fallback = True
                completed_ts = fallback_eval_ts

        filled_total = _normalize_zero(filled_maker + filled_taker)
        assert _normalize_zero(filled_maker + filled_taker + unfilled_qty) == rounded_qty, (
            "Quantity conservation invariant violated"
        )

        # 7. Exact Decimal Implementation Shortfall & conservation accounting.
        maker_price_cost = q_usd(s_sign * filled_maker * (p_limit - arr_mid))
        taker_price_cost = (
            q_usd(s_sign * filled_taker * (fallback_px - arr_mid))
            if (filled_taker > _DEC_ZERO and fallback_px is not None)
            else _DEC_ZERO
        )
        total_price_cost = _normalize_zero(maker_price_cost + taker_price_cost)

        maker_fee = q_usd(filled_maker * p_limit * (self.maker_fee_bp / _DEC_BPS))
        taker_fee = (
            q_usd(filled_taker * fallback_px * (self.taker_fee_bp / _DEC_BPS))
            if (filled_taker > _DEC_ZERO and fallback_px is not None)
            else _DEC_ZERO
        )
        total_fee = _normalize_zero(maker_fee + taker_fee)
        orphan_cost = q_usd(request.orphan_cost_usd)

        total_is_usd = _normalize_zero(total_price_cost + total_fee + orphan_cost)

        if filled_total > _DEC_ZERO:
            exec_notional = filled_maker * p_limit + (
                filled_taker * fallback_px if fallback_px is not None else _DEC_ZERO
            )
            avg_exec_px: Optional[Decimal] = q_px(exec_notional / filled_total)
            filled_arr_notional = q_usd(filled_total * arr_mid)
            total_is_bp: Optional[Decimal] = q_bp((total_is_usd / filled_arr_notional) * _DEC_BPS)
            if unfilled_qty == _DEC_ZERO:
                savings_usd: Optional[Decimal] = _normalize_zero(ioc_is_usd - total_is_usd)
                savings_bp: Optional[Decimal] = _normalize_zero(ioc_is_bp - total_is_bp)
            else:
                savings_usd = None
                savings_bp = None
            maker_ratio = q_rate(filled_maker / filled_total)
        else:
            avg_exec_px = None
            total_is_bp = None
            savings_usd = None
            savings_bp = None
            maker_ratio = _DEC_ZERO

        if unfilled_qty > _DEC_ZERO:
            status = "UNFILLED_STALE_FALLBACK"
            reject_reason = "STALE_BOOK_AT_FALLBACK"
        elif filled_taker == _DEC_ZERO:
            status = "MAKER_FILLED"
            reject_reason = ""
        elif post_only_rej:
            status = "POST_ONLY_REJECT_FALLBACK_IOC"
            reject_reason = "POST_ONLY_REJECT"
        elif aborted_drift:
            status = "ADVERSE_DRIFT_ABORT_FALLBACK_IOC"
            reject_reason = "ADVERSE_DRIFT_ABORT"
        elif filled_maker > _DEC_ZERO:
            status = "PARTIAL_MAKER_FALLBACK_IOC"
            reject_reason = ""
        else:
            status = "TIMEOUT_FALLBACK_IOC"
            reject_reason = ""

        report = RoutedOrderReport(
            venue=self.venue,
            cloid=cloid,
            coin=request.coin,
            side=request.side,
            status=status,
            reject_reason=reject_reason,
            reduce_only=request.reduce_only,
            decision_ts_ms=request.decision_ts_ms,
            completed_ts_ms=completed_ts,
            ttl_ms=ttl_ms,
            arrival_mid_px=arr_mid,
            post_only_limit_px=p_limit,
            fallback_ioc_px=fallback_px,
            immediate_ioc_px=ioc_px,
            target_qty=rounded_qty,
            filled_maker_qty=filled_maker,
            filled_taker_qty=filled_taker,
            unfilled_qty=unfilled_qty,
            avg_exec_px=avg_exec_px,
            arrival_notional_usd=arr_ntl_bench,
            maker_price_cost_usd=maker_price_cost,
            taker_price_cost_usd=taker_price_cost,
            total_price_cost_usd=total_price_cost,
            maker_fee_usd=maker_fee,
            taker_fee_usd=taker_fee,
            total_fee_usd=total_fee,
            orphan_cost_usd=orphan_cost,
            total_is_usd=total_is_usd,
            total_is_bp=total_is_bp,
            immediate_ioc_price_cost_usd=ioc_price_cost,
            immediate_ioc_fee_usd=ioc_fee,
            immediate_ioc_is_usd=ioc_is_usd,
            immediate_ioc_is_bp=ioc_is_bp,
            savings_vs_ioc_usd=savings_usd,
            savings_vs_ioc_bp=savings_bp,
            maker_fill_ratio=maker_ratio,
            used_fallback_cross=used_fallback,
            post_only_rejected=post_only_rej,
            aborted_adverse_drift=aborted_drift,
            cancel_race_fill_qty=cancel_race_filled,
        )
        self._reports.append(report)
        return report

    def summarize(
        self,
        reports: Optional[Sequence[RoutedOrderReport]] = None,
    ) -> RouterExecutionStats:
        """Aggregate IS vs Immediate IOC statistics overall and by side (BUY/SELL)."""
        source = self._reports if reports is None else list(reports)
        overall = _aggregate_cohort("ALL", source)
        by_side = {
            OrderSide.BUY.value: _aggregate_cohort(
                OrderSide.BUY.value, [r for r in source if r.side == OrderSide.BUY]
            ),
            OrderSide.SELL.value: _aggregate_cohort(
                OrderSide.SELL.value, [r for r in source if r.side == OrderSide.SELL]
            ),
        }

        neg_sides = [
            side_name
            for side_name, stats in by_side.items()
            if stats.mean_savings_vs_ioc_bp is not None and stats.mean_savings_vs_ioc_bp < _DEC_ZERO
        ]
        if overall.mean_savings_vs_ioc_bp is not None and overall.mean_savings_vs_ioc_bp < _DEC_ZERO:
            note = (
                f"C318 HONESTY: Post-only underperformed Immediate IOC overall "
                f"(mean_savings_vs_ioc_bp={overall.mean_savings_vs_ioc_bp} bp; "
                f"negative sides={neg_sides or ['ALL']}). Reported verbatim without clamping."
            )
        elif neg_sides:
            note = (
                f"C318 HONESTY: Side asymmetry detected — negative mean savings vs Immediate IOC "
                f"on side(s) {neg_sides} despite overall mean_savings_vs_ioc_bp="
                f"{overall.mean_savings_vs_ioc_bp} bp. Reported verbatim."
            )
        else:
            note = (
                f"C318 HONESTY: All executed cohorts outperformed Immediate IOC in this sample "
                f"(overall mean_savings_vs_ioc_bp={overall.mean_savings_vs_ioc_bp} bp; "
                f"any individual adverse orders remain unmasked in p95_is_bp={overall.p95_is_bp} bp)."
            )

        return RouterExecutionStats(
            venue=self.venue,
            overall=overall,
            by_side=by_side,
            c318_honesty_note=note,
        )


# ---------------------------------------------------------------------------
# Deterministic Replay Summary Builder
# ---------------------------------------------------------------------------
def build_ws_lifecycle_mirror_summary(*, live: bool = False) -> Dict[str, Any]:
    """Run deterministic offline replay across all 5 canonical OMS & routing scenarios.

    Scenarios covered:
      1. Normal passive maker fill (BUY BTC-PERP)
      2. Partial maker fill + adverse drift + TTL timeout fallback IOC cross
         (BUY ETH-PERP yielding honest negative savings vs Immediate IOC — C318)
      3. Cancel-vs-fill race (SELL SOL-PERP: cancel sent -> CANCEL_PENDING_UNCERTAIN
         -> late FILL -> CANCEL_REJECTED_FILLED -> stale CANCEL_ACK ignored cleanly)
      4. WS Sequence Gap (seq jump) -> SEQUENCE_GAP_HALT (openings blocked,
         reductions allowed) -> authoritative REST snapshot reconciliation -> recovery
      5. One-leg orphan exposure detection (paired basis trade: Leg A fills, Leg B
         POST_ONLY_REJECTED) -> immediate mandatory reduce-only ORPHAN_FALLBACK_CROSS
         exit charging realistic taker fee + half-spread + impact
      Plus stale-book (>30s) and unarrived-quote rejection checks.

    Returns a strictly RFC-8259 JSON-safe dictionary (`json.dumps(..., allow_nan=False)`).
    """
    assert_paper_only(live)

    t0 = 1_763_000_000_000  # Deterministic UTC ms anchor (zero ambient clock reads)
    mirror = OrderLifecycleMirror(
        venue="hyperliquid",
        initial_seq=0,
        max_bbo_age_ms=MAX_BBO_AGE_MS,
        default_max_orphan_usd=Decimal("250.00"),
        live=False,
    )
    router = PaperPostOnlyRouter(
        venue="hyperliquid",
        max_bbo_age_ms=MAX_BBO_AGE_MS,
        default_ttl_ms=10_000,
        mirror=mirror,
        live=False,
    )

    # -- Scenario 1: Normal passive maker fill (BUY BTC) --------------------
    btc_book0 = BookQuote(
        coin="BTC",
        bid=Decimal("64000.00"),
        ask=Decimal("64008.00"),
        bid_sz=Decimal("2.50"),
        ask_sz=Decimal("2.50"),
        book_ts_ms=t0 - 150,
        arrival_ts_ms=t0 - 100,
        tick_size=Decimal("0.50"),
        lot_size=Decimal("0.001"),
    )
    cloid_s1 = encode_deterministic_cloid("hyperliquid", "wave16b-replay-1", "BTC", "maker")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cloid_s1,
            coin="BTC",
            side=OrderSide.BUY,
            qty=Decimal("0.200"),
            limit_px=Decimal("64000.00"),
            reduce_only=False,
            sent_ts_ms=t0,
            post_only=True,
        ),
        book=btc_book0,
        now_ms=t0,
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=1,
            event_type=WsEventType.ACK,
            event_ts_ms=t0 + 25,
            arrival_ts_ms=t0 + 40,
            cloid=cloid_s1,
            venue_order_id="hl-oid-1001",
        ),
        now_ms=t0 + 40,
    )
    s1_fill_res = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=2,
            event_type=WsEventType.FILL,
            event_ts_ms=t0 + 1_200,
            arrival_ts_ms=t0 + 1_230,
            cloid=cloid_s1,
            venue_order_id="hl-oid-1001",
            fill_id="fill-btc-1001",
            fill_qty=Decimal("0.200"),
            fill_px=Decimal("64000.00"),
            is_maker=True,
        ),
        now_ms=t0 + 1_230,
    )
    s1_route = router.route_order(
        PaperRouteRequest(
            cycle_id="wave16b-replay-1",
            coin="BTC",
            side=OrderSide.BUY,
            target_qty=Decimal("0.200"),
            decision_ts_ms=t0,
            arrival_book=btc_book0,
            ttl_ms=10_000,
            leg="maker",
        ),
        market_steps=[
            MarketStep(
                event_ts_ms=t0 + 1_200,
                arrival_ts_ms=t0 + 1_230,
                bid=Decimal("64000.00"),
                ask=Decimal("64008.00"),
                trade_px=Decimal("64000.00"),
                trade_sz=Decimal("0.300"),
                aggressor_side=OrderSide.SELL,
            )
        ],
    )

    # -- Scenario 2: Partial fill + adverse upward drift + TTL fallback IOC -
    t2 = t0 + 20_000
    eth_book0 = BookQuote(
        coin="ETH",
        bid=Decimal("3000.00"),
        ask=Decimal("3001.00"),
        bid_sz=Decimal("10.0"),
        ask_sz=Decimal("10.0"),
        book_ts_ms=t2 - 120,
        arrival_ts_ms=t2 - 80,
        tick_size=Decimal("0.10"),
        lot_size=Decimal("0.01"),
    )
    cloid_s2 = encode_deterministic_cloid("hyperliquid", "wave16b-replay-2", "ETH", "partial")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cloid_s2,
            coin="ETH",
            side=OrderSide.BUY,
            qty=Decimal("2.00"),
            limit_px=Decimal("3000.00"),
            reduce_only=False,
            sent_ts_ms=t2,
            post_only=True,
        ),
        book=eth_book0,
        now_ms=t2,
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=3,
            event_type=WsEventType.ACK,
            event_ts_ms=t2 + 20,
            arrival_ts_ms=t2 + 35,
            cloid=cloid_s2,
            venue_order_id="hl-oid-1002",
        ),
        now_ms=t2 + 35,
    )
    s2_pf1 = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=4,
            event_type=WsEventType.PARTIAL_FILL,
            event_ts_ms=t2 + 2_000,
            arrival_ts_ms=t2 + 2_030,
            cloid=cloid_s2,
            venue_order_id="hl-oid-1002",
            fill_id="fill-eth-1002-a",
            fill_qty=Decimal("0.50"),
            fill_px=Decimal("3000.00"),
            is_maker=True,
        ),
        now_ms=t2 + 2_030,
    )
    # Duplicate replay of the same fill_id -> must be ignored without double-counting!
    s2_dup = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=5,
            event_type=WsEventType.PARTIAL_FILL,
            event_ts_ms=t2 + 2_000,
            arrival_ts_ms=t2 + 2_050,
            cloid=cloid_s2,
            venue_order_id="hl-oid-1002",
            fill_id="fill-eth-1002-a",
            fill_qty=Decimal("0.50"),
            fill_px=Decimal("3000.00"),
            is_maker=True,
        ),
        now_ms=t2 + 2_050,
    )
    mirror.record_cancel_sent(cloid_s2, now_ms=t2 + 10_000)
    s2_cancel = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=6,
            event_type=WsEventType.CANCEL_ACK,
            event_ts_ms=t2 + 10_020,
            arrival_ts_ms=t2 + 10_040,
            cloid=cloid_s2,
            venue_order_id="hl-oid-1002",
        ),
        now_ms=t2 + 10_040,
    )
    s2_route = router.route_order(
        PaperRouteRequest(
            cycle_id="wave16b-replay-2",
            coin="ETH",
            side=OrderSide.BUY,
            target_qty=Decimal("2.00"),
            decision_ts_ms=t2,
            arrival_book=eth_book0,
            ttl_ms=10_000,
            leg="partial",
        ),
        market_steps=[
            MarketStep(
                event_ts_ms=t2 + 2_000,
                arrival_ts_ms=t2 + 2_030,
                bid=Decimal("3000.00"),
                ask=Decimal("3001.00"),
                trade_px=Decimal("3000.00"),
                trade_sz=Decimal("0.50"),
                aggressor_side=OrderSide.SELL,
            ),
            MarketStep(
                event_ts_ms=t2 + 9_500,
                arrival_ts_ms=t2 + 9_540,
                bid=Decimal("3006.00"),
                ask=Decimal("3007.00"),
            ),
        ],
    )

    # -- Scenario 3: Cancel-vs-Fill Race (SELL SOL) -------------------------
    t3 = t0 + 40_000
    sol_book0 = BookQuote(
        coin="SOL",
        bid=Decimal("180.00"),
        ask=Decimal("180.10"),
        bid_sz=Decimal("100.0"),
        ask_sz=Decimal("100.0"),
        book_ts_ms=t3 - 100,
        arrival_ts_ms=t3 - 50,
        tick_size=Decimal("0.01"),
        lot_size=Decimal("0.1"),
    )
    cloid_s3 = encode_deterministic_cloid("hyperliquid", "wave16b-replay-3", "SOL", "race")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cloid_s3,
            coin="SOL",
            side=OrderSide.SELL,
            qty=Decimal("20.0"),
            limit_px=Decimal("180.10"),
            reduce_only=False,
            sent_ts_ms=t3,
            post_only=True,
        ),
        book=sol_book0,
        now_ms=t3,
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=7,
            event_type=WsEventType.ACK,
            event_ts_ms=t3 + 20,
            arrival_ts_ms=t3 + 35,
            cloid=cloid_s3,
            venue_order_id="hl-oid-1003",
        ),
        now_ms=t3 + 35,
    )
    s3_uncertain = mirror.record_cancel_sent(cloid_s3, now_ms=t3 + 5_000)
    s3_uncertain_state = s3_uncertain.state.value
    s3_late_fill = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=8,
            event_type=WsEventType.FILL,
            event_ts_ms=t3 + 5_010,
            arrival_ts_ms=t3 + 5_030,
            cloid=cloid_s3,
            venue_order_id="hl-oid-1003",
            fill_id="fill-sol-1003",
            fill_qty=Decimal("20.0"),
            fill_px=Decimal("180.10"),
            is_maker=True,
        ),
        now_ms=t3 + 5_030,
    )
    s3_stale_cancel_ack = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=9,
            event_type=WsEventType.CANCEL_ACK,
            event_ts_ms=t3 + 5_025,
            arrival_ts_ms=t3 + 5_055,
            cloid=cloid_s3,
            venue_order_id="hl-oid-1003",
        ),
        now_ms=t3 + 5_055,
    )
    s3_route = router.route_order(
        PaperRouteRequest(
            cycle_id="wave16b-replay-3",
            coin="SOL",
            side=OrderSide.SELL,
            target_qty=Decimal("20.0"),
            decision_ts_ms=t3,
            arrival_book=sol_book0,
            ttl_ms=5_000,
            leg="race",
        ),
        market_steps=[
            MarketStep(
                event_ts_ms=t3 + 5_010,
                arrival_ts_ms=t3 + 5_030,
                bid=Decimal("180.00"),
                ask=Decimal("180.10"),
                cancel_race_fill_qty=Decimal("20.0"),
            )
        ],
    )

    # -- Scenario 4: WS Sequence Gap + Halt + REST Snapshot Recovery --------
    t4 = t0 + 60_000
    s4_gap = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=12,  # Jump from 9 -> 12 (missing 10, 11)!
            event_type=WsEventType.ACK,
            event_ts_ms=t4,
            arrival_ts_ms=t4 + 20,
            cloid=cloid_s3,
        ),
        now_ms=t4 + 20,
    )
    s4_open_gate_during_halt = mirror.can_submit_order(reduce_only=False)
    s4_reduce_gate_during_halt = mirror.can_submit_order(reduce_only=True)
    s4_reconcile = mirror.reconcile_rest_snapshot(
        snapshot_seq_num=12,
        order_snapshots=[
            RestOrderSnapshot(
                cloid=cloid_s3,
                coin="SOL",
                status=OrderState.FILLED,
                filled_qty=Decimal("20.0"),
                avg_fill_px=Decimal("180.10"),
                venue_order_id="hl-oid-1003",
                fill_ids=("fill-sol-1003",),
            )
        ],
        now_ms=t4 + 500,
        snapshot_ts_ms=t4 + 420,
        arrival_ts_ms=t4 + 470,
    )

    # -- Scenario 5: One-Leg Orphan Exposure + Mandatory Fallback Cross -----
    t5 = t0 + 80_000
    arb_book = BookQuote(
        coin="ARB",
        bid=Decimal("1.0000"),
        ask=Decimal("1.0010"),
        bid_sz=Decimal("50000"),
        ask_sz=Decimal("50000"),
        book_ts_ms=t5 - 100,
        arrival_ts_ms=t5 - 60,
        tick_size=Decimal("0.0001"),
        lot_size=Decimal("1"),
    )
    pair_id = "pair-arb-basis-001"
    mirror.register_pair(pair_id, max_orphan_usd=Decimal("250.00"))
    cloid_leg_a = encode_deterministic_cloid("hyperliquid", "wave16b-replay-5", "ARB", "legA")
    cloid_leg_b = encode_deterministic_cloid("hyperliquid", "wave16b-replay-5", "ARB", "legB")
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cloid_leg_a,
            coin="ARB",
            side=OrderSide.BUY,
            qty=Decimal("5000"),
            limit_px=Decimal("1.0000"),
            reduce_only=False,
            sent_ts_ms=t5,
            post_only=True,
            pair_id=pair_id,
            leg_role="LEG_A",
        ),
        book=arb_book,
        now_ms=t5,
    )
    mirror.register_intent(
        PreSendJournalRecord(
            venue="hyperliquid",
            cloid=cloid_leg_b,
            coin="ARB",
            side=OrderSide.SELL,
            qty=Decimal("5000"),
            limit_px=Decimal("1.0010"),
            reduce_only=False,
            sent_ts_ms=t5,
            post_only=True,
            pair_id=pair_id,
            leg_role="LEG_B",
        ),
        book=arb_book,
        now_ms=t5,
    )
    mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=13,
            event_type=WsEventType.FILL,
            event_ts_ms=t5 + 100,
            arrival_ts_ms=t5 + 120,
            cloid=cloid_leg_a,
            venue_order_id="hl-oid-1005a",
            fill_id="fill-arb-1005a",
            fill_qty=Decimal("5000"),
            fill_px=Decimal("1.0000"),
            is_maker=True,
            book=arb_book,
        ),
        now_ms=t5 + 120,
    )
    s5_leg_b_reject = mirror.ingest_event(
        WsOrderEvent(
            venue="hyperliquid",
            seq_num=14,
            event_type=WsEventType.POST_ONLY_REJECT,
            event_ts_ms=t5 + 140,
            arrival_ts_ms=t5 + 160,
            cloid=cloid_leg_b,
            reason="post_only_crossed_bid",
            book=arb_book,
        ),
        now_ms=t5 + 160,
    )
    orphan_action = s5_leg_b_reject.orphan_actions[0]
    s5_route = router.route_order(
        PaperRouteRequest(
            cycle_id="wave16b-replay-5",
            coin="ARB",
            side=OrderSide.SELL,
            target_qty=Decimal("5000"),
            decision_ts_ms=t5,
            arrival_book=arb_book,
            ttl_ms=5_000,
            leg="legB",
            orphan_cost_usd=orphan_action.total_orphan_cost_usd,
        ),
        market_steps=[
            MarketStep(
                event_ts_ms=t5 + 140,
                arrival_ts_ms=t5 + 160,
                bid=Decimal("1.0000"),
                ask=Decimal("1.0010"),
                post_only_rejected=True,
            )
        ],
    )

    # -- Guard Checks: Stale Book (>30s) & Unarrived Quote Rejections -------
    stale_book = BookQuote(
        coin="BTC",
        bid=Decimal("64000.00"),
        ask=Decimal("64008.00"),
        bid_sz=Decimal("1.0"),
        ask_sz=Decimal("1.0"),
        book_ts_ms=t5 - 45_000,
        arrival_ts_ms=t5 - 44_900,
    )
    stale_rejection = router.route_order(
        PaperRouteRequest(
            cycle_id="wave16b-guard-stale",
            coin="BTC",
            side=OrderSide.BUY,
            target_qty=Decimal("0.10"),
            decision_ts_ms=t5,
            arrival_book=stale_book,
        )
    )
    unarrived_book = BookQuote(
        coin="BTC",
        bid=Decimal("64000.00"),
        ask=Decimal("64008.00"),
        bid_sz=Decimal("1.0"),
        ask_sz=Decimal("1.0"),
        book_ts_ms=t5,
        arrival_ts_ms=t5 + 250,  # Arrives 250ms AFTER decision_ts_ms!
    )
    unarrived_rejection = router.route_order(
        PaperRouteRequest(
            cycle_id="wave16b-guard-unarrived",
            coin="BTC",
            side=OrderSide.SELL,
            target_qty=Decimal("0.10"),
            decision_ts_ms=t5,
            arrival_book=unarrived_book,
        )
    )

    router_summary = router.summarize()
    mirror_snapshot = mirror.snapshot()

    payload: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "execution_mode": EXECUTION_MODE,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "fee_schedule_verified": FEE_SCHEDULE_VERIFIED,
        "advisory_only": ADVISORY_ONLY,
        "is_live_data": False,
        "live_claims": False,
        "provenance_tier": PROVENANCE_TIER,
        "max_bbo_age_ms": MAX_BBO_AGE_MS,
        "scenarios": {
            "normal_maker_fill": {
                "cloid": cloid_s1,
                "ingest": s1_fill_res.to_dict(),
                "route": s1_route.to_dict(),
            },
            "partial_fill_and_fallback_ioc": {
                "cloid": cloid_s2,
                "partial_fill_ingest": s2_pf1.to_dict(),
                "duplicate_replay_ingest": s2_dup.to_dict(),
                "cancel_ack_ingest": s2_cancel.to_dict(),
                "route": s2_route.to_dict(),
            },
            "cancel_vs_fill_race": {
                "cloid": cloid_s3,
                "state_after_cancel_sent": s3_uncertain_state,
                "late_fill_ingest": s3_late_fill.to_dict(),
                "stale_cancel_ack_ingest": s3_stale_cancel_ack.to_dict(),
                "route": s3_route.to_dict(),
            },
            "sequence_gap_and_rest_recovery": {
                "gap_ingest": s4_gap.to_dict(),
                "openings_gate_during_halt": s4_open_gate_during_halt.to_dict(),
                "reductions_gate_during_halt": s4_reduce_gate_during_halt.to_dict(),
                "rest_reconcile": s4_reconcile.to_dict(),
            },
            "one_leg_orphan_fallback_cross": {
                "pair_id": pair_id,
                "leg_b_reject_ingest": s5_leg_b_reject.to_dict(),
                "orphan_fallback_action": orphan_action.to_dict(),
                "route": s5_route.to_dict(),
            },
            "quote_guards": {
                "stale_book_rejection": stale_rejection.to_dict(),
                "unarrived_quote_rejection": unarrived_rejection.to_dict(),
            },
        },
        "mirror_snapshot": mirror_snapshot,
        "router_summary": router_summary.to_dict(),
    }

    sanitized = sanitize_for_strict_json(payload)
    canon_bytes = json.dumps(sanitized, allow_nan=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    sanitized["summary_sha256"] = hashlib.sha256(canon_bytes).hexdigest()
    # Verify strict RFC-8259 round-trip before returning.
    json.dumps(sanitized, allow_nan=False)
    return sanitized


__all__ = [
    "SCHEMA_VERSION",
    "EXECUTION_MODE",
    "LIVE_ORDER_CAPABLE",
    "FEE_SCHEDULE_VERIFIED",
    "ADVISORY_ONLY",
    "PROVENANCE_TIER",
    "MAX_BBO_AGE_MS",
    "MIN_ORDER_USD_DEFAULT",
    "DEFAULT_MAX_ORPHAN_USD",
    "DEFAULT_ORPHAN_FALLBACK_HALF_SPREAD_BP",
    "GENESIS_CHAIN_HASH",
    "VENUE_FEE_SCHEDULES",
    "FeedHaltError",
    "StaleQuoteError",
    "UnarrivedQuoteError",
    "DuplicateCloidError",
    "OverfillError",
    "QuantityConservationError",
    "OrphanFallbackStatus",
    "OrderSide",
    "WsEventType",
    "OrderState",
    "TERMINAL_ORDER_STATES",
    "LIVE_ORDER_STATES",
    "FeedHealthState",
    "VenueFeeSchedule",
    "BookQuote",
    "PreSendJournalRecord",
    "WsOrderEvent",
    "RestFillRecord",
    "RestOrderSnapshot",
    "OrderLifecycleState",
    "OrphanFallbackState",
    "OrphanFallbackAction",
    "OrderGateDecision",
    "IngestResult",
    "ReconcileResult",
    "MarketStep",
    "PaperRouteRequest",
    "RoutedOrderReport",
    "SideShortfallSummary",
    "RouterExecutionStats",
    "OrderLifecycleMirror",
    "PaperPostOnlyRouter",
    "get_venue_schedule",
    "encode_deterministic_cloid",
    "assert_no_secrets",
    "assert_paper_only",
    "to_decimal",
    "normalize_side",
    "round_to_lot",
    "round_passive_price",
    "check_book_quote",
    "validate_book_quote",
    "sanitize_for_strict_json",
    "to_strict_json",
    "build_ws_lifecycle_mirror_summary",
]
