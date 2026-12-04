"""Stage 1-7 cross-venue boot reconciliation, orphan-order recovery and live slippage circuit breaker (Wave 60 PR-B9, Lane B, standalone).

One reconciler over the seven APEX rails (universal_fleet_launcher.VENUE_RAILS). It never sends an opening order: the only calls it makes
on a venue are the caller's read callables, the lookup-first settlement callable, the orphan cancel callable and (opt-in) a reduce-only
unwind callable. No live entry point imports this module (tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE stays False until an
armed entry point wires it in through its own Lane B review with owner sign-off. Mainnet only: a state dir, Stage 1 root or venue whose
name carries a testnet word is refused (STRICT_MAINNET_ONLY, TESTNET_ALLOWED False).

STATE TRANSITIONS (reconcile_boot / reconcile_periodic; one pass)
  1  integrity: the launcher's hash-chained journal (verify_fleet_journal), every rail's DurableRailState canary file, and the previous
     reconcile receipt's own SHA-256. Any of them corrupt, tampered or unreadable -> GLOBAL_HALT (latched in process, GLOBAL_HALT file
     written beside the journal) and the pass stops: no lookup, cancel or unwind runs on state that cannot be trusted.
  2  an existing GLOBAL_HALT file (present or unreadable) -> every rail blocked, the pass stops (the owner removes it by hand).
  3  per rail, in VENUE_RAILS order: durable RAIL_HALT_<rail> marker -> rail blocked (checks still run, reductions still go);
     venue open orders + positions read (unreadable, raising or malformed -> RAIL_HALT);
     pending orders SENDING | SEND_UNCONFIRMED | UNKNOWN -> lookup first: the venue's own open orders, then the rail's lookup callable;
       FILLED / CANCELLED / REJECTED settle, RESTING / PARTIAL become tracked, NOT_FOUND settles only past LOOKUP_GRACE_MS, anything
       else (no callable, raising, unknown answer) -> PENDING_UNRESOLVED -> RAIL_HALT. Nothing is ever resent.
     orphans: an open venue order whose cloid / comment is not tracked, checked in this order (mirrors apex/live/reconcile.py):
       not proven ours (adapter.owns absent, raising or not exactly True) -> FOREIGN_ORDER -> RAIL_HALT, never cancelled (hand-placed,
         another runner's);
       one of the caller's resting intents (protective stops, resting closes) -> RESTING_INTENT_KEPT, never cancelled;
       reduce-only -> ORPHAN_REDUCE_ONLY_KEPT, trigger / OCO / stop (protective) -> ORPHAN_PROTECTIVE_KEPT, both RAIL_HALT, kept;
       a PERIODIC pass -> ORPHAN_HELD_PERIODIC -> RAIL_HALT (the pending snapshot predates the venue read, so a fresh order could look
         orphaned); venue created_ms younger than lookup_grace_ms (or in the future) -> ORPHAN_TOO_RECENT, kept, rail RECHECK (not
         cleared, not halted; the caller re-runs reconcile_boot after rails[rail].recheck_after_ms);
       otherwise (BOOT only) cancel callable -> ORPHAN_CANCELLED, or ORPHAN_CANCEL_FAILED -> RAIL_HALT.
     drift: |live_qty - expected_qty| > tol_qty or |live_notional - expected_notional| > tol_usd -> POSITION_DRIFT -> RAIL_HALT, and with
       auto_unwind_on_drift a reduce-only order toward the expected size that never crosses zero (never opens risk), only on quantity
       drift, never on a DeltaPair leg (a one-sided unwind leaves naked delta), and never on a rail whose pass saw a pending order,
       a tracked order missing from the venue or an unreadable venue (the book may be stale): UNWIND_SKIPPED records why.
  4  Stage 1 (state/paper, 14 sleeves): every pre-send record (pending_tx.json, chains/*/pending_tx.json, felix_pending_tx.json,
     v3_pending_tx.json, Sui submission_pending, EVM live_pending_tx_*.json, Solana live_journal/*.json not LANDED / FAILED_ONCHAIN /
     EXPIRED, today's atom_bid_journal.json bid ids) is an orphaned on-chain send unless stage1_lookup answers a settled state;
     orphaned, corrupt or truncated -> RAIL_HALT_ZERO_CAP_MEV_FLASHLOAN_11BOTS.
  5  cross-venue delta: for each DeltaPair the signed delta_usd of its live legs is summed; |net| > max_net_delta_usd ->
     DELTA_DRIFT_BREACH, a leg unreadable -> DELTA_UNVERIFIABLE; both halt only the pair's rails (surgical).
  6  every newly halted rail gets a durable file MainnetRailHandler reads before every opening. A sticky halt (FOREIGN, DRIFT,
     orphan, delta, Stage 1, a marker or hold already on disk) writes the shared RAIL_HALT_<rail> marker (DurableRailState.write_halt,
     first reason kept), which this module NEVER removes (the mainnet runtime writes the same file). A recoverable halt
     (VENUE_UNREADABLE / PENDING_UNRESOLVED) writes RAIL_HOLD_<rail>, a file only this module writes and removes: a later fully passing
     pass on the rail clears the latch and its own recoverable hold (also after a restart). The receipt is written.
  evaluate_slippage_breaker: execution_slippage_meter records over a rolling window + the venue outcome streak -> SLIPPAGE_BREAKER_TRIP
     -> breaker OPEN (RAIL_HOLD_<rail>, escalating a recoverable hold) -> after its cooldown HALF_OPEN (opening_clip =
     BREAKER_HALF_OPEN_CLIP) -> a clean evaluation with a half-open fill -> CLOSED (its own hold removed, or put back to the recoverable
     hold it replaced while that cause is unresolved); a trip from HALF_OPEN doubles the cooldown. Only a hold this process wrote is
     its own: a breaker hold left by an earlier process is sticky (RAIL_HOLD_PRESENT, the operator removes it).

INVARIANTS
  R1  opening_allowed(rail) is True only after a pass cleared that rail in this process, with no in-process latch, no breaker trip, no
      GLOBAL_HALT file, no RAIL_HALT marker and no RAIL_HOLD file but the live breaker's own (re-probed on every call; unknown =
      halted). Only recoverable latches (read / lookup errors) clear, and only on a fully passing pass; a breaker closes only after a
      measured clean half-open fill. RAIL_HALT_<rail> is never removed by this module.
  R2  reduction_allowed() is always True: halts, drift, orphans and breakers never block risk coming down.
  R3  The reconciler opens no risk: the only order it can originate is a reduce-only unwind, sized so the position never crosses zero.
  R4  Money is exact Decimal: float, bool, NaN, Infinity and out-of-range exponents are refused in every contract.
  R5  Receipts are canonical JSON (sorted keys, no floats) sealed with receipt_sha256 over everything else, written atomically
      (fsutil.write_durable), chained by prev_receipt_sha256, scrubbed of secret-looking keys and values, addresses masked.
  R6  Every order the reconciler originates carries a deterministic client id (same drift -> same cloid).

FAILURE MODES
  crash mid-pass -> nothing was sent except cancels / reduce-only unwinds; the next boot re-reads the venue and starts over.
  adapter read raises / returns junk -> that rail is halted, other rails continue.
  lookup raises / times out -> PENDING_UNRESOLVED (never treated as "not sent").
  halt marker / hold cannot be written -> the in-process latch still holds and the receipt records the write failure.
  receipt unwritable -> the report says so (receipt.written False); the halts stand.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Context, Decimal, DecimalException, InvalidOperation, ROUND_HALF_EVEN
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from apex.fsutil import write_durable
from apex.live import universal_fleet_launcher as fleet
from apex.live.execution_slippage_meter import summarize_slippage_gap
from apex.live.mainnet_fleet_wiring import DurableRailState, RailStateError

LIVE_ORDER_CAPABLE = False
STRICT_MAINNET_ONLY = True
TESTNET_ALLOWED = False
MODULE_ID = "apex.live.fleet_reconciler"

STAGE_RAILS: Tuple[str, ...] = (
    "ZERO_CAP_MEV_FLASHLOAN_11BOTS",
    "HL_UNIVERSAL_PERP_HIP3",
    "CEX_MULTI_VENUE_PERP_SPOT",
    "MT5_GOLD_FX_BRIDGE",
    "DERIBIT_OPTIONS_VOL_SURFACE",
    "PREDICTION_MARKETS_WEATHER",
    "DEFI_YIELD_ACTIVE_CLMM_LP",
)
STAGE1_RAIL = "ZERO_CAP_MEV_FLASHLOAN_11BOTS"
RECEIPT_NAME = "fleet_reconcile_receipt.json"
RECEIPT_SCHEMA = "apex.live.fleet_reconcile_receipt.v1"
GLOBAL_HALT_NAME = fleet.GLOBAL_HALT_NAME
JOURNAL_NAME = fleet.JOURNAL_NAME
RAIL_HALT_PREFIX = "RAIL_HALT_"

VERDICT_PASS, VERDICT_RAIL_HALT, VERDICT_GLOBAL_HALT = "PASS", "RAIL_HALT", "GLOBAL_HALT"
RAIL_CLEAR, RAIL_HALTED, RAIL_NOT_WIRED = "CLEAR", "RAIL_HALT", "NOT_WIRED"

# Pending order states (PendingOrderRecord.state). The first three have no established outcome and need a lookup.
SENDING, SEND_UNCONFIRMED, UNKNOWN, RESTING, PARTIAL = "SENDING", "SEND_UNCONFIRMED", "UNKNOWN", "RESTING", "PARTIAL"
PENDING_STATES = frozenset({SENDING, SEND_UNCONFIRMED, UNKNOWN, RESTING, PARTIAL})
UNRESOLVED_STATES = frozenset({SENDING, SEND_UNCONFIRMED, UNKNOWN})
LOOKUP_SETTLED = frozenset({"FILLED", "CANCELLED", "CANCELED", "REJECTED"})
LOOKUP_LIVE = frozenset({RESTING, PARTIAL})
LOOKUP_NOT_FOUND = "NOT_FOUND"
LOOKUP_GRACE_MS = 120_000          # a NOT_FOUND younger than this may still be on its way (reconcile.GRACE_S)

# Stage 1 on-chain record states that mean "no send is outstanding".
STAGE1_SETTLED = frozenset({"CONFIRMED", "FAILED_ONCHAIN", "EXPIRED", "REPLACED", "AUCTION_SETTLED", "AUCTION_LOST"})
SOL_JOURNAL_FINAL = frozenset({"LANDED", "FAILED_ONCHAIN", "EXPIRED"})      # sol_jito_bot/jito_bundle_broadcaster.mjs
STAGE1_SCAN_MAX = 256              # records inspected per sleeve; more -> truncated -> fail closed
STAGE1_FILE_MAX_BYTES = 1 << 20

# Finding kinds
JOURNAL_CORRUPT = "JOURNAL_CORRUPT"
RAIL_STATE_CORRUPT = "RAIL_STATE_CORRUPT"
RECEIPT_TAMPERED = "RECEIPT_TAMPERED"
GLOBAL_HALT_PRESENT = "GLOBAL_HALT_PRESENT"
RAIL_HALT_MARKER_PRESENT = "RAIL_HALT_MARKER_PRESENT"
RAIL_HOLD_PRESENT = "RAIL_HOLD_PRESENT"
RAIL_NOT_WIRED_WITH_STATE = "RAIL_NOT_WIRED_WITH_STATE"
VENUE_UNREADABLE = "VENUE_UNREADABLE"
PENDING_RESOLVED = "PENDING_RESOLVED"
PENDING_UNRESOLVED = "PENDING_UNRESOLVED"
TRACKED_ORDER_NOT_ON_VENUE = "TRACKED_ORDER_NOT_ON_VENUE"
ORPHAN_CANCELLED = "ORPHAN_CANCELLED"
ORPHAN_CANCEL_FAILED = "ORPHAN_CANCEL_FAILED"
ORPHAN_REDUCE_ONLY_KEPT = "ORPHAN_REDUCE_ONLY_KEPT"
ORPHAN_PROTECTIVE_KEPT = "ORPHAN_PROTECTIVE_KEPT"
ORPHAN_HELD_PERIODIC = "ORPHAN_HELD_PERIODIC"
ORPHAN_TOO_RECENT = "ORPHAN_TOO_RECENT"
FOREIGN_ORDER = "FOREIGN_ORDER"
RESTING_INTENT_KEPT = "RESTING_INTENT_KEPT"
UNWIND_SKIPPED = "UNWIND_SKIPPED"
POSITION_MATCHED = "POSITION_MATCHED"
POSITION_DRIFT = "POSITION_DRIFT"
DUPLICATE_POSITION_KEY = "DUPLICATE_POSITION_KEY"
UNWIND_DISPATCHED = "UNWIND_DISPATCHED"
UNWIND_FAILED = "UNWIND_FAILED"
STAGE1_ORPHAN_PENDING = "STAGE1_ORPHAN_PENDING"
STAGE1_JOURNAL_CORRUPT = "STAGE1_JOURNAL_CORRUPT"
STAGE1_RECORD_SETTLED = "STAGE1_RECORD_SETTLED"
DELTA_DRIFT_BREACH = "DELTA_DRIFT_BREACH"
DELTA_UNVERIFIABLE = "DELTA_UNVERIFIABLE"
SLIPPAGE_BREAKER_TRIP = "SLIPPAGE_BREAKER_TRIP"

RAIL_LATCH_CLEARED = "RAIL_LATCH_CLEARED"
RAIL_HOLD_CLEARED = "RAIL_HOLD_CLEARED"
SLIPPAGE_BREAKER_OPEN = "SLIPPAGE_BREAKER_OPEN"
SLIPPAGE_BREAKER_HALF_OPEN = "SLIPPAGE_BREAKER_HALF_OPEN"

# ORPHAN_TOO_RECENT is not halting: it leaves the rail RECHECK (not cleared, openings blocked) until a BOOT pass after the grace.
_HALTING = frozenset({RAIL_HALT_MARKER_PRESENT, RAIL_HOLD_PRESENT, RAIL_NOT_WIRED_WITH_STATE, VENUE_UNREADABLE, PENDING_UNRESOLVED,
                      ORPHAN_CANCEL_FAILED, ORPHAN_REDUCE_ONLY_KEPT, ORPHAN_PROTECTIVE_KEPT, ORPHAN_HELD_PERIODIC, FOREIGN_ORDER,
                      POSITION_DRIFT, DUPLICATE_POSITION_KEY, STAGE1_ORPHAN_PENDING, STAGE1_JOURNAL_CORRUPT, DELTA_DRIFT_BREACH,
                      DELTA_UNVERIFIABLE, SLIPPAGE_BREAKER_TRIP})
# Halts caused only by a read / lookup error: a later fully passing pass on the rail (venue read, every pending order resolved, no
# orphan, positions matched, no delta breach) clears the latch and its own RAIL_HOLD file. Every other halt is sticky (operator).
_RECOVERABLE = frozenset({VENUE_UNREADABLE, PENDING_UNRESOLVED})
# RAIL_HOLD reasons a fully passing pass may lift (also when an earlier process wrote them).
_RECOVERABLE_HOLDS = frozenset(f"{MODULE_ID}:{k}" for k in _RECOVERABLE)
_HOLD_GONE = frozenset({"RAIL_HOLD_REMOVED", "RAIL_HOLD_ABSENT", "RAIL_HOLD_REPLACED", "RAIL_HOLD_WRITTEN", "RAIL_HOLD_NOT_OWNED"})
_BREAKER_MARKER_PREFIX = f"{MODULE_ID}:{SLIPPAGE_BREAKER_TRIP}:"
# A rail whose pass saw any of these is not unwound: its live book may not yet reflect a fill the pass just learned about.
_UNWIND_BLOCKERS = frozenset({PENDING_RESOLVED, PENDING_UNRESOLVED, TRACKED_ORDER_NOT_ON_VENUE, VENUE_UNREADABLE})
# PARTIAL is a normal IOC outcome (filled what the book had), not a reject; PARTIAL_FILL_ANOMALY still counts.
_REJECT_OUTCOMES = frozenset({"REJECTED", "VENUE_REJECTED", "PARTIAL_FILL_ANOMALY", "UNSETTLED", "SEND_UNCONFIRMED"})

# Slippage breaker recovery (in process; timing only, not money). A trip is OPEN for its cooldown, then HALF_OPEN: opening_allowed
# stays False (as does the durable RAIL_HOLD file, so a file-only consumer stays blocked) and opening_clip answers
# BREAKER_HALF_OPEN_CLIP. The first clean evaluation that measured a fill made after the half-open start CLOSES the breaker (its own
# RAIL_HOLD removed). A trip while HALF_OPEN, or within BREAKER_MEMORY_MS of the last close, doubles the cooldown (capped); a trip while
# OPEN restarts the same cooldown. A restart forgets the timer: the breaker's hold is then sticky (operator).
BREAKER_BASE_COOLDOWN_MS = 15 * 60_000
BREAKER_MAX_COOLDOWN_MS = 24 * 3_600_000
BREAKER_MEMORY_MS = 24 * 3_600_000
BREAKER_HALF_OPEN_CLIP = Decimal("0.25")
BREAKER_CLOSED, BREAKER_OPEN, BREAKER_HALF_OPEN = "CLOSED", "OPEN", "HALF_OPEN"
VERDICT_RECHECK, RAIL_RECHECK = "RECHECK", "RECHECK"

_EXACT = Context(prec=80, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation])
_MAX_ABS_EXPONENT = 40
_MAX_MONEY = Decimal(10) ** 15
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@#-]{0,127}")
_TESTNET_WORD_RE = re.compile(r"(?i)testnet|sandbox|devnet|goerli|sepolia|holesky|hoodi")
_PATH_TOKEN_RE = re.compile(r"[a-z]+")
_TESTNET_PATH_TOKENS = frozenset({"testnet", "testnets", "sandbox", "devnet", "demo", "staging", "goerli", "sepolia", "holesky",
                                  "hoodi"})
_SECRET_KEY_RE = re.compile(
    r"(?i)(priv(?:ate)?[_-]?key|private|secret|token|passw|mnemonic|seed|api[_-]?key|signature|auth|cookie|bearer|credential|raw_?tx)")
_SECRET_VALUE_RE = re.compile(
    r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}|\b0x[0-9a-f]{64}\b|\bsk-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{16,}"
    r"|\bAKIA[0-9A-Z]{16}\b|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|\b[1-9A-HJ-NP-Za-km-z]{80,90}\b")
_ADDRESS_RE = re.compile(r"(?<![0-9a-zA-Z])0x[0-9a-fA-F]{40}(?![0-9a-fA-F])")    # also inside live_pending_tx_<chain>_0x...json
_SHA_RE = re.compile(r"[0-9a-f]{64}")
_EVM_PENDING_RE = re.compile(r"live_pending_tx_[0-9]{1,10}_0x[0-9a-fA-F]{40}\.json")


class ReconcileContractError(ValueError):
    """A data contract was violated (float, NaN, unknown rail, testnet venue, malformed id ...)."""


# ------------------------------------------------------------------------------------------------------------ exact numbers
def _dec(value: Any, name: str, *, lo: Decimal = -_MAX_MONEY, hi: Decimal = _MAX_MONEY) -> Decimal:
    """Decimal, int (not bool) or a clean decimal string -> finite bounded Decimal; float / bool / NaN / Inf / junk raise."""
    if isinstance(value, (bool, float)) or not isinstance(value, (int, str, Decimal)):
        raise ReconcileContractError(f"{name}: {type(value).__name__} refused (Decimal, int or decimal string only)")
    if isinstance(value, str):
        if not value or value != value.strip() or "_" in value or len(value) > 96:
            raise ReconcileContractError(f"{name}: not a clean decimal string")
        try:
            d = Decimal(value)
        except DecimalException:
            raise ReconcileContractError(f"{name}: not a decimal") from None
    elif isinstance(value, int):
        if value.bit_length() > 160:
            raise ReconcileContractError(f"{name}: out of bounds")
        d = Decimal(value)
    else:
        d = value
    if not d.is_finite():
        raise ReconcileContractError(f"{name}: NaN/Infinity refused")
    if d.is_zero():
        return Decimal(0)
    exp = d.as_tuple().exponent
    if abs(d.adjusted()) > _MAX_ABS_EXPONENT or (isinstance(exp, int) and -exp > _MAX_ABS_EXPONENT):
        raise ReconcileContractError(f"{name}: exponent out of bounds")
    if d < lo or d > hi:
        raise ReconcileContractError(f"{name}: outside [{lo}, {hi}]")
    return d


def _sub(a: Decimal, b: Decimal) -> Decimal:
    return _EXACT.subtract(a, b)


def _sign(d: Decimal) -> int:
    return (d > 0) - (d < 0)


def _id(value: Any, name: str, *, allow_empty: bool = False) -> str:
    if allow_empty and value in (None, ""):
        return ""
    if not isinstance(value, str) or not _ID_RE.fullmatch(value):
        raise ReconcileContractError(f"{name}: malformed id")
    return value


def _rail(value: Any) -> str:
    if value not in STAGE_RAILS:
        raise ReconcileContractError(f"unknown rail {_clean(value)}")
    return value


def _venue(value: Any) -> str:
    v = _id(value, "venue")
    if _TESTNET_WORD_RE.search(v):
        raise ReconcileContractError("venue names a testnet (STRICT_MAINNET_ONLY)")
    return v


def _clean(value: Any, limit: int = 160) -> str:
    txt = value if isinstance(value, str) else type(value).__name__
    return "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in txt)[:limit]


def _path_names_testnet(path: Any) -> bool:
    return any(tok in _TESTNET_PATH_TOKENS for part in Path(path).parts for tok in _PATH_TOKEN_RE.findall(part.lower()))


# ------------------------------------------------------------------------------------------------------------ data contracts
@dataclass(frozen=True)
class _Position:
    rail: str
    venue: str
    symbol: str
    qty: Decimal                       # signed: long > 0, short < 0
    notional_usd: Decimal              # signed like qty (0 when flat)
    margin_used_usd: Decimal = Decimal(0)
    delta_usd: Optional[Decimal] = None  # signed USD delta for the cross-venue check; None -> notional_usd

    def __post_init__(self) -> None:
        _rail(self.rail)
        _venue(self.venue)
        _id(self.symbol, "symbol")
        qty = _dec(self.qty, "qty")
        notional = _dec(self.notional_usd, "notional_usd")
        margin = _dec(self.margin_used_usd, "margin_used_usd", lo=Decimal(0))
        if _sign(notional) not in (0, _sign(qty)) or (qty.is_zero() and not notional.is_zero()):
            raise ReconcileContractError("notional_usd sign must follow qty")
        delta = None if self.delta_usd is None else _dec(self.delta_usd, "delta_usd")
        for k, v in (("qty", qty), ("notional_usd", notional), ("margin_used_usd", margin), ("delta_usd", delta)):
            object.__setattr__(self, k, v)

    @property
    def key(self) -> Tuple[str, str, str]:
        return self.rail, self.venue, self.symbol

    @property
    def delta(self) -> Decimal:
        return self.notional_usd if self.delta_usd is None else self.delta_usd

    def to_dict(self) -> Dict[str, Any]:
        return {"rail": self.rail, "venue": self.venue, "symbol": self.symbol, "qty": self.qty, "notional_usd": self.notional_usd,
                "margin_used_usd": self.margin_used_usd, "delta_usd": self.delta}


@dataclass(frozen=True)
class ExpectedPosition(_Position):
    """What the book / ledger says the rail should hold."""


@dataclass(frozen=True)
class LiveVenuePosition(_Position):
    """What the venue reports the rail holds."""


@dataclass(frozen=True)
class PendingOrderRecord:
    rail: str
    venue: str
    cloid: str
    state: str                         # SENDING | SEND_UNCONFIRMED | UNKNOWN | RESTING | PARTIAL
    created_ms: int                    # UTC epoch ms the order intent was written (receipt clock, never the venue's)
    symbol: str = ""

    def __post_init__(self) -> None:
        _rail(self.rail)
        _venue(self.venue)
        _id(self.cloid, "cloid")
        _id(self.symbol, "symbol", allow_empty=True)
        if self.state not in PENDING_STATES:
            raise ReconcileContractError(f"state {_clean(self.state)} not in {sorted(PENDING_STATES)}")
        if type(self.created_ms) is not int or self.created_ms <= 0:
            raise ReconcileContractError("created_ms must be a positive int (epoch ms)")


@dataclass(frozen=True)
class VenueOpenOrder:
    rail: str
    venue: str
    symbol: str
    venue_order_id: str
    cloid: Optional[str] = None        # client order id (HL cloid, CEX clientOrderId, Deribit label)
    comment: Optional[str] = None      # MT5 order comment (the bridge's tag)
    reduce_only: bool = False
    protective: bool = False           # a trigger / stop / take-profit / OCO leg (spot stops carry no reduce-only flag): never cancelled
    created_ms: Optional[int] = None   # the venue's own order time, UTC epoch ms; used only to hold back a cancel, never to allow one

    def __post_init__(self) -> None:
        _rail(self.rail)
        _venue(self.venue)
        _id(self.symbol, "symbol")
        _id(self.venue_order_id, "venue_order_id")
        _id(self.cloid, "cloid", allow_empty=True)
        _id(self.comment, "comment", allow_empty=True)
        if type(self.reduce_only) is not bool or type(self.protective) is not bool:
            raise ReconcileContractError("reduce_only and protective must be bools")
        if self.created_ms is not None and (type(self.created_ms) is not int or self.created_ms <= 0):
            raise ReconcileContractError("created_ms must be None or a positive int (epoch ms)")

    def ids(self) -> Set[str]:
        return {i for i in (self.cloid, self.comment) if i}


@dataclass(frozen=True)
class DeltaPair:
    """Legs (rail, venue, symbol) whose signed delta_usd must net to within max_net_delta_usd, e.g. HL perp short vs Binance spot long,
    Deribit option delta vs its perp hedge, a CLMM LP's delta vs its perp hedge."""
    pair_id: str
    legs: Tuple[Tuple[str, str, str], ...]
    max_net_delta_usd: Decimal

    def __post_init__(self) -> None:
        _id(self.pair_id, "pair_id")
        legs = tuple(tuple(leg) for leg in self.legs)
        if len(legs) < 2 or len(set(legs)) != len(legs):
            raise ReconcileContractError("a delta pair needs at least two distinct legs")
        for leg in legs:
            if len(leg) != 3:
                raise ReconcileContractError("a leg is (rail, venue, symbol)")
            _rail(leg[0]), _venue(leg[1]), _id(leg[2], "symbol")
        object.__setattr__(self, "legs", legs)
        object.__setattr__(self, "max_net_delta_usd", _dec(self.max_net_delta_usd, "max_net_delta_usd", lo=Decimal(0)))

    @property
    def rails(self) -> Tuple[str, ...]:
        return tuple(sorted({leg[0] for leg in self.legs}))


@dataclass(frozen=True)
class RailAdapter:
    """A rail's venue access. read_* are read-only; lookup(record) answers an order's outcome by client id (lookup first, never
    resend); cancel(order) cancels one orphan; unwind(order) sends one reduce-only order (used only with auto_unwind_on_drift);
    owns(order) answers exactly True only for an order this rail's runner placed (its own client-id scheme, as reconcile.ours()).
    owns is required before any cancel: without it every untracked open order is FOREIGN_ORDER and nothing is cancelled."""
    rail: str
    read_positions: Callable[[], Iterable[LiveVenuePosition]]
    read_open_orders: Callable[[], Iterable[VenueOpenOrder]]
    lookup: Optional[Callable[[PendingOrderRecord], Any]] = None
    cancel: Optional[Callable[[VenueOpenOrder], Any]] = None
    unwind: Optional[Callable[[Mapping[str, Any]], Any]] = None
    tol_qty: Decimal = Decimal(0)
    tol_usd: Decimal = Decimal(1)
    owns: Optional[Callable[[VenueOpenOrder], Any]] = None

    def __post_init__(self) -> None:
        _rail(self.rail)
        if not callable(self.read_positions) or not callable(self.read_open_orders):
            raise ReconcileContractError("read_positions and read_open_orders must be callable")
        for name in ("lookup", "cancel", "unwind", "owns"):
            if getattr(self, name) is not None and not callable(getattr(self, name)):
                raise ReconcileContractError(f"{name} must be callable or None")
        object.__setattr__(self, "tol_qty", _dec(self.tol_qty, "tol_qty", lo=Decimal(0)))
        object.__setattr__(self, "tol_usd", _dec(self.tol_usd, "tol_usd", lo=Decimal(0)))


@dataclass(frozen=True)
class SlippageBreakerPolicy:
    max_avg_slip_bp: Decimal           # rolling mean of gap_bp (realised - modelled) above this trips
    max_single_fill_slip_bp: Decimal   # any one fill's gap_bp above this trips
    max_consecutive_rejects: int       # a trailing streak of this many rejects / partial-fill anomalies / unconfirmed trips
    window: int = 20                   # fills in the rolling window (most recent last)

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_avg_slip_bp", _dec(self.max_avg_slip_bp, "max_avg_slip_bp", lo=Decimal(0)))
        object.__setattr__(self, "max_single_fill_slip_bp", _dec(self.max_single_fill_slip_bp, "max_single_fill_slip_bp", lo=Decimal(0)))
        for name in ("max_consecutive_rejects", "window"):
            v = getattr(self, name)
            if type(v) is not int or not 1 <= v <= 10_000:
                raise ReconcileContractError(f"{name} must be an int in [1, 10000]")


# ------------------------------------------------------------------------------------------------------------ safe file reads
def _read_small(path: Path, limit: int = STAGE1_FILE_MAX_BYTES) -> Tuple[str, Optional[bytes]]:
    """('absent', None) | ('ok', bytes) | ('<ERROR_CODE>', None). Never follows a link, never reads a non-regular file."""
    state, err = fleet.probe_flag(path)
    if state == "absent":
        return "absent", None
    if state != "active":
        return err or "UNKNOWN", None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except OSError as exc:
        return f"UNREADABLE:{type(exc).__name__}", None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return "NOT_REGULAR_OR_TOO_LARGE", None
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                return "TOO_LARGE", None
            chunks.append(chunk)
        return "ok", b"".join(chunks)
    except OSError as exc:
        return f"UNREADABLE:{type(exc).__name__}", None
    finally:
        os.close(fd)


def _refuse_float(token: str) -> Any:
    raise ValueError("float or non-finite constant refused")


def _parse_json(raw: bytes) -> Any:
    return json.loads(raw.decode("utf-8"), parse_float=_refuse_float, parse_constant=_refuse_float)


def _list_dir(path: Path) -> Tuple[str, List[str]]:
    """('absent', []) | ('ok', names) | ('irregular', []) for a link, junction, file, or unreadable dir."""
    try:
        if fleet._ancestor_link(path):
            return "irregular", []
        st = os.lstat(path)
    except FileNotFoundError:
        return "absent", []
    except OSError:
        return "irregular", []
    if fleet._is_link(st) or not stat.S_ISDIR(st.st_mode):
        return "irregular", []
    try:
        return "ok", sorted(os.listdir(path))
    except OSError:
        return "irregular", []


# ------------------------------------------------------------------------------------------------------------ receipts
def _mask_address(m: "re.Match[str]") -> str:
    a = m.group(0)
    return f"{a[:6]}...{a[-4:]}"


def scrub(obj: Any, depth: int = 0) -> Any:
    """Receipt-safe copy: Decimal -> str, floats / NaN / Inf refused, secret-looking keys and values redacted, addresses masked."""
    if depth > 16:
        raise ReconcileContractError("receipt payload too deep")
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        raise ReconcileContractError("float refused in receipt")
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ReconcileContractError("non-finite Decimal refused in receipt")
        return str(obj)
    if isinstance(obj, str):
        return _ADDRESS_RE.sub(_mask_address, _SECRET_VALUE_RE.sub("[REDACTED]", _clean(obj, 512)))
    if isinstance(obj, (list, tuple)):
        return [scrub(v, depth + 1) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted(scrub(v, depth + 1) for v in obj)
    if isinstance(obj, Mapping):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            key = _clean(str(k), 64)
            out[key] = "[REDACTED]" if _SECRET_KEY_RE.search(key) else scrub(v, depth + 1)
        return out
    return _clean(type(obj).__name__)


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def seal_receipt(body: Mapping[str, Any]) -> Dict[str, Any]:
    """Scrubbed body + receipt_sha256 = sha256(canonical JSON of everything else)."""
    doc = scrub({k: v for k, v in body.items() if k != "receipt_sha256"})
    doc["receipt_sha256"] = hashlib.sha256(_canon(doc)).hexdigest()
    return doc


def verify_reconcile_receipt(doc: Any) -> Dict[str, Any]:
    """{'ok': bool, 'reason': None | code}. Recomputes the seal; refuses floats, a wrong schema and non-canonical content."""
    if not isinstance(doc, Mapping):
        return {"ok": False, "reason": "NOT_A_MAPPING"}
    seal = doc.get("receipt_sha256")
    if not isinstance(seal, str) or not _SHA_RE.fullmatch(seal):
        return {"ok": False, "reason": "MISSING_OR_MALFORMED_SEAL"}
    if doc.get("schema") != RECEIPT_SCHEMA or doc.get("module") != MODULE_ID:
        return {"ok": False, "reason": "SCHEMA_MISMATCH"}
    body = {k: v for k, v in doc.items() if k != "receipt_sha256"}
    try:
        if scrub(body) != body:
            return {"ok": False, "reason": "NOT_SCRUBBED_OR_NOT_CANONICAL"}
        digest = hashlib.sha256(_canon(body)).hexdigest()
    except (ReconcileContractError, TypeError, ValueError):
        return {"ok": False, "reason": "UNSERIALIZABLE"}
    if digest != seal:
        return {"ok": False, "reason": "SEAL_MISMATCH"}
    return {"ok": True, "reason": None}


def load_reconcile_receipt(path: Any) -> Tuple[str, Optional[Dict[str, Any]]]:
    """('absent', None) | ('ok', doc) | ('<reason>', None) for an unreadable, unparseable or tampered receipt."""
    code, raw = _read_small(Path(path))
    if code != "ok":
        return code, None
    try:
        doc = _parse_json(raw or b"")
    except (ValueError, UnicodeDecodeError, RecursionError):
        return "UNPARSEABLE", None
    v = verify_reconcile_receipt(doc)
    return ("ok", doc) if v["ok"] else (v["reason"], None)


# ------------------------------------------------------------------------------------------------------------ Stage 1 journals
@dataclass(frozen=True)
class Stage1Sleeve:
    sleeve_id: str
    state_dir: str                                   # relative to the Stage 1 root (state/paper)
    journals: Tuple[Tuple[str, str], ...]            # (name, kind): file | evm_glob | chain_glob | sol_dir | atom_ledger


# The 14 Stage 1 sleeves (apex/app/kill_status.STAGE1_RUNTIME_SPECS) and the pre-send records their own code writes.
STAGE1_SLEEVES: Tuple[Stage1Sleeve, ...] = (
    Stage1Sleeve("mev_bot", "mev_bot", (("pending_tx.json", "file"), ("felix_pending_tx.json", "file"), ("chains", "chain_glob"))),
    Stage1Sleeve("sui_mev_bot", "sui_mev_bot", (("submission_pending", "file"),)),
    Stage1Sleeve("keepers_evm", "keepers_evm", (("live_pending_tx_*.json", "evm_glob"),)),
    Stage1Sleeve("evm_hidden_edges_bot", "evm_hidden_edges_bot", (("live_pending_tx_*.json", "evm_glob"),)),
    Stage1Sleeve("univ4_fluid_bot", "univ4_fluid_bot", (("live_pending_tx_*.json", "evm_glob"),)),
    Stage1Sleeve("oracle_rebase_bot", "oracle_rebase_bot", (("live_pending_tx_*.json", "evm_glob"),)),
    Stage1Sleeve("pga_gas_optimizer", "pga_gas_optimizer", ()),
    Stage1Sleeve("sol_jito_bot", "sol_jito_bot", (("live_journal", "sol_dir"),)),
    Stage1Sleeve("stablecoin_depeg_bot", "stablecoin_depeg_bot", (("live_pending_tx_*.json", "evm_glob"),)),
    Stage1Sleeve("hypercore_evm_arb", "hypercore_evm_arb", ()),
    Stage1Sleeve("meme_jito_bot", "meme_jito_bot", (("live_journal", "sol_dir"),)),
    Stage1Sleeve("mev_bot_v3", "mev_bot_v3", (("v3_pending_tx.json", "file"),)),
    Stage1Sleeve("mev_bot_felix_v3", "mev_bot_v3", (("felix_pending_tx.json", "file"),)),
    Stage1Sleeve("mev_bot_atom", "mev_bot_atom", (("atom_bid_journal.json", "atom_ledger"),)),
)


class Stage1PendingJournalCheck:
    """Finds every Stage 1 pre-send record that is not proven settled on chain. lookup(record) gets a summary
    {'sleeve', 'path', 'kind', 'hash'|'signature'|'bid_id', 'nonce', 'chain_id'} and answers a STAGE1_SETTLED state; anything else, an
    exception, or no lookup at all leaves the record orphaned (fail closed: the sleeves themselves block every send on it)."""

    def __init__(self, root: Any, *, lookup: Optional[Callable[[Mapping[str, Any]], Any]] = None,
                 sleeves: Sequence[Stage1Sleeve] = STAGE1_SLEEVES) -> None:
        if _path_names_testnet(root):
            raise ReconcileContractError("Stage 1 root names a testnet (STRICT_MAINNET_ONLY)")
        if lookup is not None and not callable(lookup):
            raise ReconcileContractError("stage1 lookup must be callable")
        self.root = Path(root)
        self.lookup = lookup
        self.sleeves = tuple(sleeves)

    def _settled(self, summary: Dict[str, Any]) -> Tuple[bool, str]:
        if self.lookup is None:
            return False, "NO_LOOKUP"
        try:
            ans = self.lookup(dict(summary))
        except Exception as exc:
            return False, f"LOOKUP_ERROR:{type(exc).__name__}"
        status = ans.get("status") if isinstance(ans, Mapping) else ans
        status = status.upper() if isinstance(status, str) else None
        return (True, status) if status in STAGE1_SETTLED else (False, f"LOOKUP_{_clean(status or 'NO_ANSWER', 40)}")

    def _record(self, out: Dict[str, Any], sleeve: str, rel: str, kind: str, doc: Any) -> None:
        summary: Dict[str, Any] = {"sleeve": sleeve, "path": rel, "kind": kind}
        if isinstance(doc, Mapping):
            for src, dst in (("hash", "hash"), ("nonce", "nonce"), ("chainId", "chain_id"), ("signature", "signature"),
                             ("bidId", "bid_id"), ("state", "state")):
                v = doc.get(src)
                if isinstance(v, (str, int)) and not isinstance(v, bool):
                    summary[dst] = v
        ok, status = self._settled(summary)
        row = {"sleeve": sleeve, "path": rel, "kind": kind, "status": status}
        (out["settled"] if ok else out["orphans"]).append(row)

    def _corrupt(self, out: Dict[str, Any], sleeve: str, rel: str, code: str) -> None:
        out["corrupt"].append({"sleeve": sleeve, "path": rel, "code": _clean(code, 60)})

    def _file(self, out: Dict[str, Any], sleeve: str, path: Path, rel: str, kind: str) -> None:
        code, raw = _read_small(path)
        if code == "absent":
            return
        if code != "ok":
            self._corrupt(out, sleeve, rel, code)
            return
        try:
            doc = _parse_json(raw or b"") if path.suffix == ".json" else None
        except (ValueError, UnicodeDecodeError, RecursionError):
            self._corrupt(out, sleeve, rel, "UNPARSEABLE")
            return
        if path.suffix == ".json" and not isinstance(doc, Mapping):
            self._corrupt(out, sleeve, rel, "NOT_AN_OBJECT")
            return
        self._record(out, sleeve, rel, kind, doc)

    def run(self, now_ms: int) -> Dict[str, Any]:
        out: Dict[str, Any] = {"root_present": None, "sleeves": len(self.sleeves), "orphans": [], "settled": [], "corrupt": [],
                               "truncated": []}
        root_kind, _ = _list_dir(self.root)
        out["root_present"] = root_kind == "ok"
        if root_kind == "irregular":
            self._corrupt(out, "*", ".", "ROOT_IRREGULAR")
            return out
        if root_kind == "absent":
            return out
        today = now_ms // 86_400_000
        for sl in self.sleeves:
            sdir = self.root / sl.state_dir
            for name, kind in sl.journals:
                if kind == "file":
                    self._file(out, sl.sleeve_id, sdir / name, f"{sl.state_dir}/{name}", kind)
                elif kind in ("evm_glob", "chain_glob"):
                    base = sdir / name if kind == "chain_glob" else sdir
                    dk, names = _list_dir(base)
                    if dk == "irregular":
                        self._corrupt(out, sl.sleeve_id, f"{sl.state_dir}/{name}", "DIR_IRREGULAR")
                        continue
                    if kind == "evm_glob":
                        files = [(base / n, f"{sl.state_dir}/{n}") for n in names if _EVM_PENDING_RE.fullmatch(n)]
                    else:
                        files = [(base / n / "pending_tx.json", f"{sl.state_dir}/{name}/{n}/pending_tx.json") for n in names
                                 if _ID_RE.fullmatch(n)]
                    if len(files) > STAGE1_SCAN_MAX:
                        out["truncated"].append({"sleeve": sl.sleeve_id, "path": f"{sl.state_dir}/{name}"})
                    for p, rel in files[:STAGE1_SCAN_MAX]:
                        self._file(out, sl.sleeve_id, p, _ADDRESS_RE.sub(_mask_address, rel), kind)
                elif kind == "sol_dir":
                    self._sol_dir(out, sl, sdir / name, f"{sl.state_dir}/{name}")
                elif kind == "atom_ledger":
                    self._atom(out, sl, sdir / name, f"{sl.state_dir}/{name}", today)
        return out

    def _sol_dir(self, out: Dict[str, Any], sl: Stage1Sleeve, jdir: Path, rel: str) -> None:
        dk, names = _list_dir(jdir)
        if dk == "irregular":
            self._corrupt(out, sl.sleeve_id, rel, "DIR_IRREGULAR")
            return
        entries = [n for n in names if n.endswith(".json") and not n.startswith(".")]
        if len(entries) > STAGE1_SCAN_MAX:
            out["truncated"].append({"sleeve": sl.sleeve_id, "path": rel})
        for n in entries[:STAGE1_SCAN_MAX]:
            label = f"{rel}/{n[:6]}...{n[-9:]}" if len(n) > 20 else f"{rel}/{n}"
            code, raw = _read_small(jdir / n)
            try:
                doc = _parse_json(raw or b"") if code == "ok" else None
            except (ValueError, UnicodeDecodeError, RecursionError):
                doc, code = None, "UNPARSEABLE"
            state = doc.get("state") if isinstance(doc, Mapping) else None
            if not isinstance(state, str):
                self._corrupt(out, sl.sleeve_id, label, code if code != "ok" else "NO_STATE")
                continue
            if state in SOL_JOURNAL_FINAL:
                continue
            self._record(out, sl.sleeve_id, label, "sol_dir", {**doc, "signature": n[:-5]})

    def _atom(self, out: Dict[str, Any], sl: Stage1Sleeve, path: Path, rel: str, today: int) -> None:
        code, raw = _read_small(path)
        if code == "absent":
            return
        if code != "ok":
            self._corrupt(out, sl.sleeve_id, rel, code)
            return
        try:
            doc = _parse_json(raw or b"")
        except (ValueError, UnicodeDecodeError, RecursionError):
            self._corrupt(out, sl.sleeve_id, rel, "UNPARSEABLE")
            return
        ids = doc.get("bidIds") if isinstance(doc, Mapping) else None
        day = doc.get("day") if isinstance(doc, Mapping) else None
        spent = doc.get("spentWei") if isinstance(doc, Mapping) else None
        if (not isinstance(ids, list) or type(day) is not int or not isinstance(spent, str) or not spent.isdigit()
                or not all(isinstance(i, str) and i for i in ids)):
            self._corrupt(out, sl.sleeve_id, rel, "SCHEMA_MISMATCH")
            return
        if day != today:              # the solver keeps old ids only for dedupe; a past day's auctions are long closed
            return
        if len(ids) > STAGE1_SCAN_MAX:
            out["truncated"].append({"sleeve": sl.sleeve_id, "path": rel})
        for i, bid in enumerate(ids[-STAGE1_SCAN_MAX:]):
            self._record(out, sl.sleeve_id, f"{rel}#bid{i}", "atom_ledger", {"bidId": bid})


# ------------------------------------------------------------------------------------------------------------ the reconciler
def _utc(now_ms: int) -> str:
    return datetime.fromtimestamp(now_ms // 1000, tz=timezone.utc).replace(microsecond=(now_ms % 1000) * 1000).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ")


def _cloid(*parts: Any) -> str:
    return "0x" + hashlib.sha256("|".join([MODULE_ID, *(str(p) for p in parts)]).encode("utf-8")).hexdigest()[:32]


def _ack_ok(ack: Any) -> bool:
    """A callable's answer counts as done only for True or a mapping with ok / cancelled / accepted exactly True."""
    if ack is True:
        return True
    return isinstance(ack, Mapping) and any(ack.get(k) is True for k in ("ok", "cancelled", "canceled", "accepted"))


class FleetReconciler:
    """Boot-time and periodic reconciler for the 7 rails plus the live slippage circuit breaker. See the module docstring."""

    def __init__(self, state_dir: Any, *, adapters: Sequence[RailAdapter] = (), delta_pairs: Sequence[DeltaPair] = (),
                 stage1_root: Any = None, stage1_lookup: Optional[Callable[[Mapping[str, Any]], Any]] = None,
                 auto_unwind_on_drift: bool = False, lookup_grace_ms: int = LOOKUP_GRACE_MS) -> None:
        if _path_names_testnet(state_dir):
            raise ReconcileContractError("state_dir names a testnet (STRICT_MAINNET_ONLY)")
        if type(auto_unwind_on_drift) is not bool or type(lookup_grace_ms) is not int or lookup_grace_ms < 0:
            raise ReconcileContractError("auto_unwind_on_drift must be a bool and lookup_grace_ms an int >= 0")
        self.state_dir = Path(state_dir)
        self.journal_path = self.state_dir / JOURNAL_NAME
        self.global_halt_path = self.state_dir / GLOBAL_HALT_NAME
        self.receipt_path = self.state_dir / RECEIPT_NAME
        self._adapters: Dict[str, RailAdapter] = {}
        for a in adapters:
            if not isinstance(a, RailAdapter) or a.rail in self._adapters:
                raise ReconcileContractError("adapters must be RailAdapter, one per rail")
            self._adapters[a.rail] = a
        self._pairs = tuple(delta_pairs)
        if not all(isinstance(p, DeltaPair) for p in self._pairs) or len({p.pair_id for p in self._pairs}) != len(self._pairs):
            raise ReconcileContractError("delta_pairs must be DeltaPair with unique ids")
        self._pair_legs: Set[Tuple[str, str, str]] = {leg for p in self._pairs for leg in p.legs}
        self._stage1 = None if stage1_root is None else Stage1PendingJournalCheck(stage1_root, lookup=stage1_lookup)
        self.auto_unwind_on_drift = auto_unwind_on_drift
        self.lookup_grace_ms = lookup_grace_ms
        self._lock = threading.RLock()
        self._global_latch: Optional[str] = None
        self._rail_latch: Dict[str, str] = {}
        self._cleared: Set[str] = set()
        self._breaker_trips: List[Dict[str, Any]] = []
        self._breaker: Dict[str, Dict[str, Any]] = {}

    # ---- gates
    def opening_allowed(self, rail: str, *, now_ms: Optional[int] = None) -> Tuple[bool, str]:
        """(allowed, reason). R1: cleared by a pass in this process, no latch, no open or half-open slippage breaker (without now_ms a
        tripped breaker counts as OPEN), no GLOBAL_HALT file, no RAIL_HALT marker. Full clip only; see opening_clip."""
        return self._gate(rail, now_ms, half_open_ok=False)

    def opening_clip(self, rail: str, *, now_ms: int) -> Tuple[Decimal, str]:
        """(fraction of the normal opening clip, reason): 1 when opening_allowed, BREAKER_HALF_OPEN_CLIP while the rail's slippage
        breaker is HALF_OPEN and nothing else blocks it, else 0. Only a clip-aware caller may open on a half-open rail."""
        ok, why = self._gate(rail, now_ms, half_open_ok=True)
        if not ok:
            return Decimal(0), why
        return (BREAKER_HALF_OPEN_CLIP, why) if why == SLIPPAGE_BREAKER_HALF_OPEN else (Decimal(1), why)

    def _gate(self, rail: str, now_ms: Optional[int], *, half_open_ok: bool) -> Tuple[bool, str]:
        if rail not in STAGE_RAILS:
            return False, "UNKNOWN_RAIL"
        if now_ms is not None and (type(now_ms) is not int or now_ms <= 0):
            return False, "BAD_NOW_MS"
        with self._lock:
            if self._global_latch:
                return False, f"GLOBAL_HALT_LATCHED:{self._global_latch}"
            if rail in self._rail_latch:
                return False, f"RAIL_HALT_LATCHED:{self._rail_latch[rail]}"
            if rail not in self._cleared:
                return False, "NOT_RECONCILED"
            phase = self._breaker_phase(rail, now_ms)
            if phase == BREAKER_OPEN:
                return False, SLIPPAGE_BREAKER_OPEN
            if phase == BREAKER_HALF_OPEN and not half_open_ok:
                return False, f"{SLIPPAGE_BREAKER_HALF_OPEN}:USE_OPENING_CLIP"
            own_marker = self._breaker[rail]["marker_reason"] if phase == BREAKER_HALF_OPEN else None
        gh, err = fleet.probe_flag(self.global_halt_path)
        if gh != "absent":
            return False, f"GLOBAL_HALT_FILE:{err or 'PRESENT'}"
        st = DurableRailState(self.state_dir, rail)
        marker, reason = st.halt_marker()
        if marker != "absent":
            return False, f"RAIL_HALT_MARKER:{reason}"
        hold, why = st.hold_marker()
        if hold != "absent" and not (hold == "active" and own_marker and why == own_marker):
            return False, f"RAIL_HOLD:{why}"
        return (True, SLIPPAGE_BREAKER_HALF_OPEN) if phase == BREAKER_HALF_OPEN else (True, "CLEAR")

    def _breaker_phase(self, rail: str, now_ms: Optional[int]) -> str:
        b = self._breaker.get(rail)
        if b is None or b["state"] == BREAKER_CLOSED:
            return BREAKER_CLOSED
        if now_ms is None or now_ms < b["tripped_at_ms"] + b["cooldown_ms"]:
            return BREAKER_OPEN
        return BREAKER_HALF_OPEN

    def breaker_state(self, rail: str, *, now_ms: Optional[int] = None) -> Dict[str, Any]:
        """The rail's breaker: phase, trips, tripped_at_ms, cooldown_ms, half_open_at_ms. After a trip the caller passes only outcomes
        observed after tripped_at_ms (fills at or before it are left out automatically); a stale reject streak trips again."""
        _rail(rail)
        with self._lock:
            b = dict(self._breaker.get(rail) or {})
            phase = self._breaker_phase(rail, now_ms)
        out = {"rail": rail, "phase": phase, "trips": b.get("trips", 0), "tripped_at_ms": b.get("tripped_at_ms"),
               "cooldown_ms": b.get("cooldown_ms"), "closed_at_ms": b.get("closed_at_ms")}
        out["half_open_at_ms"] = b["tripped_at_ms"] + b["cooldown_ms"] if b else None
        return out

    @staticmethod
    def reduction_allowed(rail: str = "") -> bool:
        """R2: risk reductions (reduce-only, HALT, FLATTEN) are never blocked by the reconciler."""
        return True

    # ---- halts
    def _latch_rail(self, rail: str, reason: str, ts: str) -> Dict[str, Any]:
        """First reason kept, except that a sticky reason replaces a recoverable one in process. A recoverable reason goes to this
        module's own RAIL_HOLD file (a breaker or earlier hold is kept); a sticky one to the shared RAIL_HALT marker, never removed
        here (so neither a later clean pass nor a restart can lift it); RAIL_HOLD_PRESENT is already durable."""
        with self._lock:
            prev = self._rail_latch.get(rail)
            upgrade = prev in _RECOVERABLE and reason not in _RECOVERABLE
            if prev is None or upgrade:
                self._rail_latch[rail] = reason
            self._cleared.discard(rail)
            if prev is not None and not upgrade:
                return {"rail": rail, "reason": reason, "marker": "LATCH_ALREADY_HELD"}
            st = DurableRailState(self.state_dir, rail)
            want = f"{MODULE_ID}:{reason}"
            if reason in _RECOVERABLE:
                marker = self._swap_hold(st, None, want, ts)
            elif reason == RAIL_HOLD_PRESENT:
                marker = "RAIL_HOLD_ALREADY_PRESENT"
            else:
                marker = st.write_halt(want, ts)
        return {"rail": rail, "reason": reason, "marker": marker}

    @staticmethod
    def _swap_hold(st: DurableRailState, expect: Optional[str], want: Optional[str], ts: str) -> str:
        """RAIL_HOLD_<rail> is this module's own file (MainnetRailHandler only reads it). expect None: write want only when no hold
        exists. Otherwise compare-and-swap: a hold that no longer reads exactly expect is left alone (RAIL_HOLD_CHANGED); it is
        replaced by want, or removed for want None. A vanished hold is written again when want is a reason (fail closed)."""
        state, cur = st.hold_marker()
        if expect is None and state == "active":
            return "RAIL_HOLD_ALREADY_PRESENT"
        if state == "absent" and want is None:
            return "RAIL_HOLD_ABSENT"
        if state == "unknown" or (expect is not None and state == "active" and cur != expect):
            return "RAIL_HOLD_CHANGED" if expect is not None else f"RAIL_HOLD_REFUSED:{cur}"
        try:
            if want is None:
                os.remove(st.hold_path)
                return "RAIL_HOLD_REMOVED"
            doc = {"rail_id": st.rail_id, "reason": _clean(want), "triggered_at_utc": _clean(ts, 40), "source": MODULE_ID}
            write_durable(st.hold_path, json.dumps(doc, sort_keys=True, separators=(",", ":")).encode("ascii"), backup=False)
            return "RAIL_HOLD_WRITTEN" if state == "absent" else "RAIL_HOLD_REPLACED"
        except Exception as exc:
            return f"RAIL_HOLD_WRITE_FAILED:{type(exc).__name__}"

    def _latch_global(self, reason: str, ts: str) -> Dict[str, Any]:
        with self._lock:
            self._global_latch = self._global_latch or reason
            self._cleared.clear()
        state, err = fleet.probe_flag(self.global_halt_path)
        if state == "active":
            return {"written": False, "code": "GLOBAL_HALT_ALREADY_PRESENT"}
        if state != "absent":
            return {"written": False, "code": f"GLOBAL_HALT_REFUSED:{err}"}
        try:
            write_durable(self.global_halt_path, _canon({"triggered_at_utc": ts, "source": MODULE_ID, "reason": _clean(reason)}),
                          backup=False)
            return {"written": True, "code": "GLOBAL_HALT_WRITTEN"}
        except Exception as exc:
            return {"written": False, "code": f"GLOBAL_HALT_WRITE_FAILED:{type(exc).__name__}"}

    # ---- integrity (step 1)
    def _integrity(self) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        findings: List[Dict[str, Any]] = []
        j = fleet.verify_fleet_journal(self.journal_path)
        if not j["ok"]:
            findings.append({"kind": JOURNAL_CORRUPT, "rail": "*", "detail": {"reason": j["reason"], "first_bad_seq": j["first_bad_seq"]}})
        for rail in STAGE_RAILS:
            try:
                DurableRailState(self.state_dir, rail).read()
            except RailStateError as exc:
                findings.append({"kind": RAIL_STATE_CORRUPT, "rail": rail, "detail": {"code": exc.code}})
        code, prev = load_reconcile_receipt(self.receipt_path)
        if code not in ("ok", "absent"):
            findings.append({"kind": RECEIPT_TAMPERED, "rail": "*", "detail": {"code": code}})
        return findings, (prev or {}).get("receipt_sha256") if code == "ok" else None

    # ---- per rail (step 3)
    def _read(self, adapter: RailAdapter, which: str, typ: type) -> Tuple[Optional[List[Any]], Optional[str]]:
        try:
            rows = list(getattr(adapter, which)())
        except Exception as exc:
            return None, f"{which.upper()}_RAISED:{type(exc).__name__}"
        if not all(isinstance(r, typ) and r.rail == adapter.rail for r in rows):
            return None, f"{which.upper()}_MALFORMED"
        return rows, None

    def _resolve(self, adapter: Optional[RailAdapter], rec: PendingOrderRecord, on_venue: Set[str], now_ms: int) -> Tuple[str, str]:
        """(outcome, source). outcome: SETTLED | LIVE | UNRESOLVED."""
        if rec.cloid in on_venue:
            return "LIVE", "venue_open_orders"
        if adapter is None or adapter.lookup is None:
            return "UNRESOLVED", "NO_LOOKUP"
        try:
            ans = adapter.lookup(rec)
        except Exception as exc:
            return "UNRESOLVED", f"LOOKUP_ERROR:{type(exc).__name__}"
        status = ans.get("status") if isinstance(ans, Mapping) else ans
        status = status.upper() if isinstance(status, str) else ""
        if status in LOOKUP_SETTLED:
            return "SETTLED", status
        if status in LOOKUP_LIVE:
            return "LIVE", status
        if status == LOOKUP_NOT_FOUND:
            return ("SETTLED", status) if now_ms - rec.created_ms >= self.lookup_grace_ms else ("UNRESOLVED", "NOT_FOUND_WITHIN_GRACE")
        return "UNRESOLVED", f"LOOKUP_{_clean(status or 'NO_ANSWER', 40)}"

    def _unwind_order(self, adapter: RailAdapter, exp: Decimal, live: LiveVenuePosition) -> Optional[Dict[str, Any]]:
        """R3: a reduce-only order moving live toward exp without crossing zero; None when only an opening would close the gap."""
        lq = live.qty
        if lq.is_zero():
            return None
        if _sign(exp) == _sign(lq) and abs(exp) < abs(lq):
            size = _sub(abs(lq), abs(exp))
        elif _sign(exp) != _sign(lq):
            size = abs(lq)
        else:
            return None
        return {"rail": adapter.rail, "venue": live.venue, "symbol": live.symbol, "side": "SELL" if lq > 0 else "BUY", "qty": size,
                "reduce_only": True, "cloid": _cloid("unwind", adapter.rail, live.venue, live.symbol, lq, exp)}

    def _orphan(self, adapter: RailAdapter, o: VenueOpenOrder, phase: str, intents: Set[str], now_ms: int) -> Dict[str, Any]:
        """One untracked open order -> one finding. Only an owned, non-protective, non-intent, old-enough order on a BOOT pass is
        cancelled; every other case keeps the order (and halts the rail unless it is a declared resting intent)."""
        base = {"rail": adapter.rail, "venue": o.venue, "symbol": o.symbol, "cloid": o.cloid or o.comment or "",
                "detail": {"venue_order_id": o.venue_order_id, "reduce_only": o.reduce_only, "protective": o.protective}}

        def row(kind: str, code: Optional[str] = None) -> Dict[str, Any]:
            return {"kind": kind, **base, "detail": {**base["detail"], **({"code": code} if code else {})}}

        if adapter.owns is None:
            return row(FOREIGN_ORDER, "NO_OWNS_CALLABLE")
        try:
            owned = adapter.owns(o) is True
        except Exception as exc:
            return row(FOREIGN_ORDER, f"OWNS_ERROR:{type(exc).__name__}")
        if not owned:
            return row(FOREIGN_ORDER, "NOT_OURS")
        if {i.lower() for i in o.ids()} & intents:
            return row(RESTING_INTENT_KEPT)
        if o.reduce_only:
            return row(ORPHAN_REDUCE_ONLY_KEPT)
        if o.protective:
            return row(ORPHAN_PROTECTIVE_KEPT)
        if phase != "BOOT":
            return row(ORPHAN_HELD_PERIODIC, "CANCEL_ONLY_AT_BOOT")
        if o.created_ms is not None and now_ms - o.created_ms < self.lookup_grace_ms:
            out = row(ORPHAN_TOO_RECENT, "WITHIN_LOOKUP_GRACE")          # not cleared yet: re-check with a BOOT pass after this
            out["detail"]["recheck_after_ms"] = o.created_ms + self.lookup_grace_ms
            return out
        if adapter.cancel is None:
            return row(ORPHAN_CANCEL_FAILED, "NO_CANCEL_CALLABLE")
        try:
            ok, code = _ack_ok(adapter.cancel(o)), "NOT_CONFIRMED"
        except Exception as exc:
            ok, code = False, f"CANCEL_ERROR:{type(exc).__name__}"
        return row(ORPHAN_CANCELLED) if ok else row(ORPHAN_CANCEL_FAILED, code)

    def _rail_pass(self, rail: str, expected: List[ExpectedPosition], pending: List[PendingOrderRecord], now_ms: int,
                   live_by_rail: Dict[str, Optional[List[LiveVenuePosition]]], phase: str = "BOOT",
                   intents: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
        f: List[Dict[str, Any]] = []
        adapter = self._adapters.get(rail)
        st = DurableRailState(self.state_dir, rail)
        marker, reason = st.halt_marker()
        if marker != "absent":                                                           # shared marker: always sticky
            f.append({"kind": RAIL_HALT_MARKER_PRESENT, "rail": rail, "detail": {"reason": reason}})
        hold, why = st.hold_marker()
        breaker = self._breaker.get(rail)
        if hold != "absent" and not (hold == "active" and breaker and self._breaker_phase(rail, now_ms) != BREAKER_CLOSED
                                     and why == breaker["marker_reason"]):               # the live breaker gates its own hold
            f.append({"kind": RAIL_HOLD_PRESENT, "rail": rail,
                      "detail": {"reason": why, "recoverable": hold == "active" and why in _RECOVERABLE_HOLDS}})
        if adapter is None:
            live_by_rail[rail] = None
            if expected or pending:
                f.append({"kind": RAIL_NOT_WIRED_WITH_STATE, "rail": rail,
                          "detail": {"expected_positions": len(expected), "pending_orders": len(pending)}})
            return f
        orders, err_o = self._read(adapter, "read_open_orders", VenueOpenOrder)
        positions, err_p = self._read(adapter, "read_positions", LiveVenuePosition)
        live_by_rail[rail] = positions
        for err in (err_o, err_p):
            if err:
                f.append({"kind": VENUE_UNREADABLE, "rail": rail, "detail": {"code": err}})
        on_venue: Set[str] = set().union(*(o.ids() for o in orders)) if orders else set()
        tracked: Set[str] = set()
        for rec in sorted(pending, key=lambda r: (r.venue, r.cloid)):
            if rec.state not in UNRESOLVED_STATES:
                tracked.add(rec.cloid)
                if orders is not None and rec.cloid not in on_venue:
                    f.append({"kind": TRACKED_ORDER_NOT_ON_VENUE, "rail": rail, "venue": rec.venue, "cloid": rec.cloid,
                              "detail": {"state": rec.state}})
                continue
            outcome, source = self._resolve(adapter, rec, on_venue, now_ms)
            if outcome == "LIVE":
                tracked.add(rec.cloid)
            kind = PENDING_UNRESOLVED if outcome == "UNRESOLVED" else PENDING_RESOLVED
            f.append({"kind": kind, "rail": rail, "venue": rec.venue, "cloid": rec.cloid,
                      "detail": {"state": rec.state, "outcome": outcome, "source": source}})
        for o in sorted(orders or (), key=lambda x: (x.venue, x.venue_order_id)):
            if o.ids() & tracked:
                continue
            f.append(self._orphan(adapter, o, phase, intents or set(), now_ms))
        if positions is not None:
            stale = sorted({x["kind"] for x in f if x["kind"] in _UNWIND_BLOCKERS})
            f.extend(self._drift(adapter, expected, positions, unwind_block=",".join(stale)))
        return f

    def _drift(self, adapter: RailAdapter, expected: List[ExpectedPosition], positions: List[LiveVenuePosition], *,
               unwind_block: str = "") -> List[Dict[str, Any]]:
        f: List[Dict[str, Any]] = []
        rail = adapter.rail
        exp_map: Dict[Tuple[str, str, str], ExpectedPosition] = {}
        live_map: Dict[Tuple[str, str, str], LiveVenuePosition] = {}
        for src, dst in ((expected, exp_map), (positions, live_map)):
            for p in src:
                if p.key in dst:
                    f.append({"kind": DUPLICATE_POSITION_KEY, "rail": rail, "venue": p.venue, "symbol": p.symbol,
                              "detail": {"side": "expected" if dst is exp_map else "live"}})
                dst[p.key] = p
        if f:
            return f
        for key in sorted(set(exp_map) | set(live_map)):
            e, l_ = exp_map.get(key), live_map.get(key)
            eq, en = (e.qty, e.notional_usd) if e else (Decimal(0), Decimal(0))
            lq, ln = (l_.qty, l_.notional_usd) if l_ else (Decimal(0), Decimal(0))
            dq, dn = abs(_sub(lq, eq)), abs(_sub(ln, en))
            detail = {"expected_qty": eq, "live_qty": lq, "expected_notional_usd": en, "live_notional_usd": ln, "qty_gap": dq,
                      "notional_gap_usd": dn, "expected_margin_used_usd": e.margin_used_usd if e else Decimal(0),
                      "live_margin_used_usd": l_.margin_used_usd if l_ else Decimal(0)}
            row = {"rail": rail, "venue": key[1], "symbol": key[2], "detail": detail}
            if dq <= adapter.tol_qty and dn <= adapter.tol_usd:
                f.append({"kind": POSITION_MATCHED, **row})
                continue
            f.append({"kind": POSITION_DRIFT, **row})
            if not self.auto_unwind_on_drift or l_ is None:
                continue
            skip = (f"STALE_BOOK:{unwind_block}" if unwind_block else "DELTA_PAIR_LEG" if key in self._pair_legs
                    else "NOTIONAL_ONLY_DRIFT" if dq <= adapter.tol_qty else None)
            if skip:
                f.append({"kind": UNWIND_SKIPPED, **row, "detail": {"code": skip}})
                continue
            order = self._unwind_order(adapter, eq, l_)
            if order is None:
                continue
            if adapter.unwind is None:
                f.append({"kind": UNWIND_FAILED, **row, "detail": {"code": "NO_UNWIND_CALLABLE", "order": order}})
                continue
            try:
                ok, code = _ack_ok(adapter.unwind(dict(order))), "NOT_CONFIRMED"
            except Exception as exc:
                ok, code = False, f"UNWIND_ERROR:{type(exc).__name__}"
            f.append({"kind": UNWIND_DISPATCHED if ok else UNWIND_FAILED, **row,
                      "detail": {"order": order, **({} if ok else {"code": code})}})
        return f

    def _delta(self, live_by_rail: Dict[str, Optional[List[LiveVenuePosition]]]) -> List[Dict[str, Any]]:
        f: List[Dict[str, Any]] = []
        for pair in self._pairs:
            unreadable = [r for r in pair.rails if live_by_rail.get(r) is None]
            if unreadable:
                for r in pair.rails:
                    f.append({"kind": DELTA_UNVERIFIABLE, "rail": r, "detail": {"pair_id": pair.pair_id, "unreadable_rails": unreadable}})
                continue
            legs = set(pair.legs)
            net, per_leg = Decimal(0), {}
            for r in pair.rails:
                for p in live_by_rail[r] or ():
                    if p.key in legs:
                        net = _EXACT.add(net, p.delta)
                        per_leg["/".join(p.key)] = p.delta
            detail = {"pair_id": pair.pair_id, "net_delta_usd": net, "max_net_delta_usd": pair.max_net_delta_usd, "legs": per_leg}
            if abs(net) > pair.max_net_delta_usd:
                for r in pair.rails:
                    f.append({"kind": DELTA_DRIFT_BREACH, "rail": r, "detail": detail})
        return f

    # ---- the pass
    def reconcile_boot(self, expected: Sequence[ExpectedPosition] = (), pending: Sequence[PendingOrderRecord] = (), *,
                       now_ms: int, intents: Iterable[str] = ()) -> Dict[str, Any]:
        """The boot gate: must PASS for a rail before any opening order is allowed on it (opening_allowed). intents: client ids of
        orders meant to rest besides the pending records (protective stops, resting closes; exch_stops.status / is_own_stop); they
        are never cancelled. The only pass that may cancel an orphan."""
        return self._reconcile("BOOT", expected, pending, now_ms, intents)

    def reconcile_periodic(self, expected: Sequence[ExpectedPosition] = (), pending: Sequence[PendingOrderRecord] = (), *,
                           now_ms: int, intents: Iterable[str] = ()) -> Dict[str, Any]:
        """Same checks on a schedule; a finding halts the rail, a fully passing pass clears only a recoverable latch, and an orphan
        is never cancelled (ORPHAN_HELD_PERIODIC halts the rail instead: the pending snapshot predates the venue read)."""
        return self._reconcile("PERIODIC", expected, pending, now_ms, intents)

    def _reconcile(self, phase: str, expected: Sequence[ExpectedPosition], pending: Sequence[PendingOrderRecord],
                   now_ms: int, intents: Iterable[str] = ()) -> Dict[str, Any]:
        if type(now_ms) is not int or now_ms <= 0:
            raise ReconcileContractError("now_ms must be a positive int (UTC epoch ms)")
        expected, pending = list(expected), list(pending)
        if not all(isinstance(p, ExpectedPosition) for p in expected) or not all(isinstance(p, PendingOrderRecord) for p in pending):
            raise ReconcileContractError("expected must be ExpectedPosition and pending PendingOrderRecord")
        if isinstance(intents, (str, bytes)):
            raise ReconcileContractError("intents must be an iterable of client ids, not one string")
        intent_ids = {_id(i, "intent").lower() for i in intents}
        ts = _utc(now_ms)
        with self._lock:
            report: Dict[str, Any] = {"schema": RECEIPT_SCHEMA, "module": MODULE_ID, "phase": phase, "ts_utc": ts, "now_ms": now_ms,
                                      "live_order_capable": LIVE_ORDER_CAPABLE, "strict_mainnet_only": STRICT_MAINNET_ONLY,
                                      "findings": [], "halts": [], "global_halt": None, "stage1": None}
            integrity, prev_seal = self._integrity()
            report["prev_receipt_sha256"] = prev_seal
            report["findings"].extend(integrity)
            if integrity:
                reason = ",".join(sorted({x["kind"] for x in integrity}))
                report["global_halt"] = {"reason": reason, "file": self._latch_global(reason, ts)}
                return self._finish(report, rails={r: {"status": RAIL_HALTED, "reasons": [VERDICT_GLOBAL_HALT]} for r in STAGE_RAILS})
            gh, err = fleet.probe_flag(self.global_halt_path)
            if gh != "absent" or self._global_latch:
                report["findings"].append({"kind": GLOBAL_HALT_PRESENT, "rail": "*", "detail": {"code": err or "PRESENT"}})
                with self._lock:
                    self._global_latch = self._global_latch or GLOBAL_HALT_PRESENT
                    self._cleared.clear()
                report["global_halt"] = {"reason": self._global_latch, "file": {"written": False, "code": "PRE_EXISTING"}}
                return self._finish(report, rails={r: {"status": RAIL_HALTED, "reasons": [VERDICT_GLOBAL_HALT]} for r in STAGE_RAILS})

            live_by_rail: Dict[str, Optional[List[LiveVenuePosition]]] = {}
            for rail in STAGE_RAILS:
                report["findings"].extend(self._rail_pass(rail, [p for p in expected if p.rail == rail],
                                                          [p for p in pending if p.rail == rail], now_ms, live_by_rail,
                                                          phase, intent_ids))
            if self._stage1 is not None:
                s1 = self._stage1.run(now_ms)
                report["stage1"] = {k: (len(v) if isinstance(v, list) else v) for k, v in s1.items()}
                report["stage1"].update(orphan_records=s1["orphans"], corrupt_records=s1["corrupt"] + s1["truncated"])
                for row in s1["orphans"]:
                    report["findings"].append({"kind": STAGE1_ORPHAN_PENDING, "rail": STAGE1_RAIL, "detail": row})
                for row in s1["corrupt"] + [{**t, "code": "SCAN_TRUNCATED"} for t in s1["truncated"]]:
                    report["findings"].append({"kind": STAGE1_JOURNAL_CORRUPT, "rail": STAGE1_RAIL, "detail": row})
                for row in s1["settled"]:
                    report["findings"].append({"kind": STAGE1_RECORD_SETTLED, "rail": STAGE1_RAIL, "detail": row})
            report["findings"].extend(self._delta(live_by_rail))

            rails: Dict[str, Dict[str, Any]] = {}
            for rail in STAGE_RAILS:
                rows = [x for x in report["findings"] if x.get("rail") == rail]
                reasons = sorted({x["kind"] for x in rows if x["kind"] in _HALTING})
                holds = [x["detail"] for x in rows if x["kind"] == RAIL_HOLD_PRESENT]
                own_hold = holds[0]["reason"] if holds and holds[0]["recoverable"] else None
                blocking = [k for k in reasons if not (k == RAIL_HOLD_PRESENT and own_hold)]
                recheck = [x["detail"]["recheck_after_ms"] for x in rows if x["kind"] == ORPHAN_TOO_RECENT]
                latch = self._rail_latch.get(rail)
                if blocking:
                    sticky = [k for k in blocking if k not in _RECOVERABLE]
                    report["halts"].append(self._latch_rail(rail, (sticky or blocking)[0], ts))
                    rails[rail] = {"status": RAIL_HALTED, "reasons": reasons}
                elif latch is not None and latch not in _RECOVERABLE:
                    rails[rail] = {"status": RAIL_HALTED, "reasons": [f"LATCHED:{latch}"]}
                elif recheck:
                    self._cleared.discard(rail)          # an unexplained own order rests: no opening until the re-check
                    rails[rail] = {"status": RAIL_RECHECK, "reasons": [ORPHAN_TOO_RECENT] + ([f"LATCHED:{latch}"] if latch else []),
                                   "recheck_after_ms": max(recheck)}
                elif rail not in self._adapters:
                    rails[rail] = ({"status": RAIL_HALTED, "reasons": reasons} if reasons
                                   else {"status": RAIL_NOT_WIRED, "reasons": []})
                else:                       # a fully passing pass: a recoverable latch and this module's recoverable hold clear
                    if latch is not None:
                        del self._rail_latch[rail]
                        report["findings"].append({"kind": RAIL_LATCH_CLEARED, "rail": rail, "detail": {"reason": latch}})
                    if own_hold:
                        code = self._swap_hold(DurableRailState(self.state_dir, rail), own_hold, None, ts)
                        report["findings"].append({"kind": RAIL_HOLD_CLEARED, "rail": rail, "detail": {"reason": own_hold, "code": code}})
                        if code not in ("RAIL_HOLD_REMOVED", "RAIL_HOLD_ABSENT"):
                            rails[rail] = {"status": RAIL_HALTED, "reasons": reasons}
                            continue
                    if rail in self._breaker:            # the recoverable cause a breaker trip replaced is resolved too
                        self._breaker[rail]["replaced"] = None
                    self._cleared.add(rail)
                    phase = self._breaker_phase(rail, now_ms)
                    rails[rail] = ({"status": RAIL_CLEAR, "reasons": []} if phase == BREAKER_CLOSED else
                                   {"status": RAIL_HALTED, "reasons": [SLIPPAGE_BREAKER_OPEN if phase == BREAKER_OPEN
                                                                       else SLIPPAGE_BREAKER_HALF_OPEN]})
            return self._finish(report, rails=rails)

    def _finish(self, report: Dict[str, Any], *, rails: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        report["rails"] = rails
        report["rails_cleared"] = [r for r in STAGE_RAILS if rails[r]["status"] == RAIL_CLEAR]
        report["rails_halted"] = [r for r in STAGE_RAILS if rails[r]["status"] == RAIL_HALTED]
        report["rails_recheck"] = [r for r in STAGE_RAILS if rails[r]["status"] == RAIL_RECHECK]
        report["verdict"] = (VERDICT_GLOBAL_HALT if report["global_halt"] else VERDICT_RAIL_HALT if report["rails_halted"]
                             else VERDICT_RECHECK if report["rails_recheck"] else VERDICT_PASS)
        report["breaker_trips"] = list(self._breaker_trips)
        doc = seal_receipt(report)
        try:
            state, err = fleet.probe_flag(self.receipt_path)
            if state == "unknown":
                raise OSError(err or "RECEIPT_PATH_REFUSED")
            write_durable(self.receipt_path, _canon(doc), backup=False)
            doc_receipt = {"written": True, "path": RECEIPT_NAME}
        except Exception as exc:
            doc_receipt = {"written": False, "code": _clean(f"{type(exc).__name__}:{exc}", 80)}
        return {**doc, "receipt": doc_receipt}

    # ---- live slippage & anomaly circuit breaker
    def evaluate_slippage_breaker(self, rail: str, fills: Sequence[Mapping[str, Any]], outcomes: Sequence[str],
                                  policy: SlippageBreakerPolicy, *, now_ms: int) -> Dict[str, Any]:
        """fills: execution_slippage_meter.record_fill_slippage results for this rail, oldest first; outcomes: the rail's venue
        outcomes, oldest first. Trips RAIL_HALT_<rail> on a single-fill outlier, a rolling mean breach, a reject streak, or telemetry
        that is not sound (fail closed). Returns a sealed result."""
        _rail(rail)
        if not isinstance(policy, SlippageBreakerPolicy) or type(now_ms) is not int or now_ms <= 0:
            raise ReconcileContractError("policy must be SlippageBreakerPolicy and now_ms a positive int")
        with self._lock:
            b = dict(self._breaker.get(rail) or {})
            phase = self._breaker_phase(rail, now_ms)
        window = list(fills)[-policy.window:]
        if b:                                        # a fill is judged once: those up to the last trip are already accounted for
            window = [r for r in window if not (isinstance(r, Mapping) and r.get("ok") is True and type(r.get("fill_ts_ms")) is int
                                                and r["fill_ts_ms"] <= b["tripped_at_ms"])]
        reasons: List[str] = []
        detail: Dict[str, Any] = {"window_fills": len(window), "breaker_phase": phase}
        # summarize_slippage_gap counts meter rejects (ok False) and leaves them out of the means, as the reject streak is the policy
        # for those; anything else that is not a sound ok record fails the whole summary closed.
        summary = summarize_slippage_gap(window)
        detail.update(summary_status=summary["status"], fill_rejects=summary["rejected"])
        if summary["status"] == "fail_closed":
            reasons.append("SLIPPAGE_TELEMETRY_UNSOUND")
            detail["unsound_reason"] = summary["reason"]
        elif summary["status"] == "no_data":
            if summary["rejected"]:                   # fills happened but not one could be measured: fail closed
                reasons.append("SLIPPAGE_TELEMETRY_UNSOUND")
                detail["unsound_reason"] = "no_measurable_fill"
        elif summary["status"] == "ok":
            detail.update(mean_gap_bp=summary["mean_gap_bp"], worst_gap_bp=summary["worst_gap_bp"])
            if summary["worst_gap_bp"] > policy.max_single_fill_slip_bp:
                reasons.append("SINGLE_FILL_SLIP_BREACH")
            if summary["mean_gap_bp"] > policy.max_avg_slip_bp:
                reasons.append("ROLLING_AVG_SLIP_BREACH")
        else:
            reasons.append("SLIPPAGE_TELEMETRY_UNSOUND")
            detail["unsound_reason"] = "unknown_summary_status"
        streak = 0
        for o in reversed(list(outcomes)):
            if not isinstance(o, str):
                reasons.append("OUTCOME_TELEMETRY_UNSOUND")
                break
            if o.upper() not in _REJECT_OUTCOMES:
                break
            streak += 1
        detail["reject_streak"] = streak
        if streak >= policy.max_consecutive_rejects:
            reasons.append("CONSECUTIVE_REJECT_STREAK")
        result: Dict[str, Any] = {"schema": RECEIPT_SCHEMA, "module": MODULE_ID, "kind": "SLIPPAGE_BREAKER", "rail": rail,
                                  "ts_utc": _utc(now_ms), "tripped": bool(reasons), "reasons": reasons, "detail": detail,
                                  "policy": {"max_avg_slip_bp": policy.max_avg_slip_bp, "window": policy.window,
                                             "max_single_fill_slip_bp": policy.max_single_fill_slip_bp,
                                             "max_consecutive_rejects": policy.max_consecutive_rejects}}
        if reasons:
            result["halt"] = self._trip_breaker(rail, b, phase, reasons, now_ms, result["ts_utc"])
        elif phase == BREAKER_HALF_OPEN and any(isinstance(r, Mapping) and r.get("ok") is True and type(r.get("fill_ts_ms")) is int
                                                and r["fill_ts_ms"] >= b["tripped_at_ms"] + b["cooldown_ms"] for r in window):
            with self._lock:             # a clean evaluation that measured a half-open fill closes the breaker
                live = self._breaker[rail]
                latch = self._rail_latch.get(rail)   # an unresolved recoverable cause keeps (or gets back) its hold
                back = f"{MODULE_ID}:{latch}" if latch in _RECOVERABLE else live.get("replaced")
                code = (self._swap_hold(DurableRailState(self.state_dir, rail), live["marker_reason"], back, result["ts_utc"])
                        if live["marker_reason"] else "RAIL_HOLD_NOT_OWNED")
                if code in _HOLD_GONE:
                    live.update(state=BREAKER_CLOSED, closed_at_ms=now_ms, marker_reason=None, replaced=None)
            result["breaker_close"] = {"code": code, "closed": live["state"] == BREAKER_CLOSED}
        result["breaker"] = self.breaker_state(rail, now_ms=now_ms)
        return seal_receipt(result)

    def _trip_breaker(self, rail: str, b: Dict[str, Any], phase: str, reasons: List[str], now_ms: int, ts: str) -> Dict[str, Any]:
        """OPEN the breaker: restart the same cooldown while OPEN, double it (capped) from HALF_OPEN or within BREAKER_MEMORY_MS of the
        last close, else BREAKER_BASE_COOLDOWN_MS. Durable RAIL_HOLD (a recoverable hold is escalated and remembered). The hold is
        this breaker's own only if this call wrote it or it is still the live breaker's: a hold left by an earlier process is not
        adopted (it stays sticky; the breaker then never removes it)."""
        if phase == BREAKER_OPEN:
            trips, cooldown = b["trips"], b["cooldown_ms"]
        elif phase == BREAKER_HALF_OPEN or (b.get("closed_at_ms") is not None and now_ms - b["closed_at_ms"] < BREAKER_MEMORY_MS):
            trips, cooldown = b["trips"] + 1, min(2 * b["cooldown_ms"], BREAKER_MAX_COOLDOWN_MS)
        else:
            trips, cooldown = 1, BREAKER_BASE_COOLDOWN_MS
        want = f"{_BREAKER_MARKER_PREFIX}{reasons[0]}"
        with self._lock:
            st = DurableRailState(self.state_dir, rail)
            live = phase != BREAKER_CLOSED
            replaced = b.get("replaced") if live else None
            marker = self._swap_hold(st, None, want, ts)
            state, cur = st.hold_marker()
            if marker == "RAIL_HOLD_ALREADY_PRESENT" and state == "active" and cur in _RECOVERABLE_HOLDS:
                marker = self._swap_hold(st, cur, want, ts)
                replaced = cur if marker == "RAIL_HOLD_REPLACED" else replaced
                state, cur = st.hold_marker()
            if marker in ("RAIL_HOLD_WRITTEN", "RAIL_HOLD_REPLACED") and state == "active" and cur == want:
                own = want
            elif live and state == "active" and b.get("marker_reason") is not None and cur == b["marker_reason"]:
                own = cur
            else:
                own = None
            self._breaker[rail] = {"state": BREAKER_OPEN, "trips": trips, "tripped_at_ms": now_ms, "cooldown_ms": cooldown,
                                   "closed_at_ms": None, "marker_reason": own, "replaced": replaced}
            self._breaker_trips.append({"rail": rail, "ts_utc": ts, "reasons": list(reasons)})
        return {"rail": rail, "reason": f"{SLIPPAGE_BREAKER_TRIP}:{reasons[0]}", "marker": marker}

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {"module": MODULE_ID, "live_order_capable": LIVE_ORDER_CAPABLE, "strict_mainnet_only": STRICT_MAINNET_ONLY,
                    "global_latch": self._global_latch, "rail_latches": dict(self._rail_latch),
                    "cleared": [r for r in STAGE_RAILS if r in self._cleared], "wired": sorted(self._adapters),
                    "breaker_trips": len(self._breaker_trips),
                    "breakers": {r: {k: v for k, v in b.items() if k not in ("marker_reason", "replaced")}
                                 for r, b in sorted(self._breaker.items())}}


__all__ = [
    "LIVE_ORDER_CAPABLE", "STRICT_MAINNET_ONLY", "TESTNET_ALLOWED", "STAGE_RAILS", "RECEIPT_NAME", "RECEIPT_SCHEMA",
    "ExpectedPosition", "LiveVenuePosition", "PendingOrderRecord", "VenueOpenOrder", "DeltaPair", "RailAdapter",
    "SlippageBreakerPolicy", "Stage1Sleeve", "STAGE1_SLEEVES", "Stage1PendingJournalCheck", "FleetReconciler",
    "ReconcileContractError", "seal_receipt", "verify_reconcile_receipt", "load_reconcile_receipt", "scrub",
]
