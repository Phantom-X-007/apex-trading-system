"""IC Markets MT5 gold / FX live rail (Wave 51-2). Disarmed by default; never blocks a reduction.

What it is. The one place an MT5 order for XAUUSD or an FX major is checked, given an idempotent id, journalled and handed to a bridge.
It sends nothing by itself: the transport defaults to DisarmedTransport (no network: lookup finds nothing, send refuses), and no live
entry point imports this module (tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE is False. Wiring a real MT5 bridge in is the
owner's Lane B promotion. Owner rule today (apex/venue_profiles.py "icmarkets", docs/GROUND_TRUTH.md 1.2): MT5 access is read-only /
demo; arming this rail is the owner's decision alone.

Gates for an order that opens or adds risk, all required:
  1. owner arming: os.environ["APEX_MT5_LIVE_ARMED"] == "1" (missing, "0" or anything else: disarmed);
  2. proof gate: Mt5GoldFxRail(proof_gate_passed=True), set only from a passed DSR / PBO / walk-forward certificate;
  3. not HALTed (rail.halt(), rail.flatten(), or halt_file exists);
  4. symbol in the allowlist; lots rounded DOWN to lot_step (never up), then >= min_lot and <= max_lot;
  5. a server-side stop loss on the order, on the right side of the entry: BUY needs SL < entry, SELL needs SL > entry; missing or
     inverted is refused. The SL must also sit beyond the price the position closes at (BUY: SL < bid, SELL: SL > ask). An optional take
     profit must be on the other side of the entry and outside the live quote (BUY: TP > ask, SELL: TP < bid). SL and TP are moved onto
     the point grid TOWARD the entry (tighter, never wider);
  6. a sane, tight quote: bid > 0, ask >= bid, (ask - bid) / mid <= max_spread_bp (rollover and the weekend open blow spreads out);
  7. a fresh bridge: its last heartbeat, stamped on THIS PC's receive clock (the same clock as now_ms; exchange time is never compared
     with it), no older than max_heartbeat_age_s and not ahead of now by more than CLOCK_SLACK_MS. A stopped terminal, the weekend
     close or a clock step fails closed.

Reductions (reduce_only=True, or risk_action "HALT" / "FLATTEN", which force reduce-only) skip 1-7. MT5 has no reduce-only flag: a close
is a deal against a named position, so a reduction must carry position_ticket. A "reduce-only" deal without one could open a new position
on a hedging account, so that is the one malformed reduction refused (with a side, symbol, cycle or lot count that does not parse).

Idempotency ("lookup first, never blindly resend"): cloid = "apx" + sha256(account|strategy|cycle|symbol|leg|side|O or R|ticket)[:21]. It is
also the MT5 order comment (24 characters, under MT5's comment limit; confirm the limit with the broker before arming). magic is a
31-bit number from the strategy id. Before any send the journal is read for the cloid and the bridge is asked (transport.lookup) whether
it has ever seen that comment: open orders, positions AND history. Found: DUPLICATE, nothing sent. The intent is journalled BEFORE the send.

State per cloid (journal events): none -> REJECT | INTENT -> ACK(accepted) | ACK(not accepted) | SEND_ERROR; any -> DUPLICATE.
  crash / disconnect  INTENT without ACK means "maybe sent". The next pass in the same cycle has the same cloid, asks the bridge first,
                      and resends only if the bridge has no record AND resend_quiet_ms has passed since the INTENT (time for a late order
                      to show). ACK(accepted) with no record at the bridge is a reconciliation fault: openings refuse until a person looks.
  partial fill        MT5 market deals fill or return; the bridge reports what filled, and the next cycle sizes from positions.
  stale book          a stale heartbeat or a wide spread refuses openings.
  journal             one that does not verify (edited, reordered, cut in the middle, unreadable with no good .bak) refuses every
                      opening; reductions still go. One rail process per journal file (the runner's singleton covers that).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Context, Decimal, DivisionByZero, InvalidOperation, Overflow
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from ..fsutil import read_json_safe, write_durable
from . import host_stamp

LIVE_ORDER_CAPABLE = False            # not reachable from any live entry point; the owner's Lane B promotion changes both together
EXECUTION_MODE = "DISARMED_RAIL"

# ===================================================================================================== rail kernel (Wave 51-2)
# The same kernel is in each Wave 51-2 rail (mt5_gold_fx_exec, deribit_options_exec, prediction_markets_exec). It is kept per file so
# each rail reads and reviews alone and the PR adds no shared module; tests/test_wave51_mt5_deribit_prediction_exec.py pins the three
# copies identical and runs one kernel suite over all three.
#
# Concurrency: one re-entrant lock per journal path in this process (path_lock) serialises submit / submit_vertical / flatten of every
# rail on that journal and every journal append, so two threads can never both pass "lookup first" and send, interleave journal writes,
# or pledge one Deribit wing twice. Across processes it is one rail process per journal (the runner's singleton lock covers that).

_CTX = Context(prec=34, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow])
SIDES = ("BUY", "SELL")
RISK_ACTIONS = ("HALT", "FLATTEN")
GENESIS = "GENESIS"
CLOCK_SLACK_MS = 1_000
MAX_DIGITS = 34                      # what _CTX holds exactly
MAX_EXPONENT = 24                    # |exponent| bound on every number taken in: no price, size or limit needs more
_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_KEY_NOISE_RE = re.compile(r"[\s_-]+")
# Keys dropped from anything journalled, at any depth, matched after lower-casing and removing "-", "_" and spaces (so "X-API-KEY",
# "refresh_token" and "KALSHI-ACCESS-KEY" are caught): nothing secret is ever written, whatever a transport hands back.
_SECRET_KEY_PARTS = ("secret", "passw", "passphrase", "private", "apikey", "accesstoken", "accesskey", "refreshtoken", "sessiontoken",
                     "auth", "bearer", "signature", "credential", "mnemonic", "seed", "cookie", "jwt")
# A venue record in one of these states with filled_amount 0 never traded and never will: a retry under its id is not a DUPLICATE.
_DEAD_STATUSES = ("rejected", "cancelled", "canceled", "expired")

REJECTED, ACCEPTED, NOT_ACCEPTED = "REJECTED", "ACCEPTED", "NOT_ACCEPTED"
DUPLICATE, SEND_UNKNOWN, NOTHING_TO_REDUCE = "DUPLICATE", "SEND_UNKNOWN", "NOTHING_TO_REDUCE"


class RailInputError(ValueError):
    """A number the rail refuses: a float or bool, NaN / Inf, text that is not a number, or one too large or too fine to stay exact."""


class JournalError(RuntimeError):
    reason = "JOURNAL_UNREADABLE"


class JournalTampered(JournalError):
    """The journal cannot be trusted: a record edited, removed, reordered or inserted; not this rail's journal (schema or anchor); the
    file, its .bak, its .corrupt marker or its folder is a symlink; the file is missing beside its .bak; or the file is behind its .bak
    or diverges from it (truncated or rolled back). A person compares the two copies before the rail opens risk again."""
    reason = "JOURNAL_TAMPERED"


def dec(value: Any, name: str) -> Decimal:
    """Exact Decimal from a Decimal, int or numeric str. Floats are refused, never converted: 0.1 is not exact in binary. So is any
    number with more than MAX_DIGITS digits or an exponent beyond +-MAX_EXPONENT, which exact step arithmetic could not hold."""
    if isinstance(value, (bool, float)):
        raise RailInputError(f"{name}: {type(value).__name__} refused; pass Decimal, int or str")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, str):
        try:
            d = Decimal(value.strip())
        except InvalidOperation:
            raise RailInputError(f"{name}: not a number") from None
    else:
        raise RailInputError(f"{name}: {type(value).__name__} refused")
    if not d.is_finite():
        raise RailInputError(f"{name}: not finite")
    t = d.as_tuple()
    if len(t.digits) > MAX_DIGITS or not -MAX_EXPONENT <= t.exponent <= MAX_EXPONENT or (d and abs(d.adjusted()) > MAX_EXPONENT):
        raise RailInputError(f"{name}: out of range")
    return d


def floor_to_step(x: Decimal, step: Decimal) -> Decimal:
    """The largest multiple of step that is <= x, for x >= 0 and step > 0 (exact). Raises RailInputError, never a decimal signal."""
    try:
        return _CTX.multiply(_CTX.divide_int(x, step), step)
    except (InvalidOperation, DivisionByZero, Overflow):
        raise RailInputError("step rounding out of range") from None


def ceil_to_step(x: Decimal, step: Decimal) -> Decimal:
    """The smallest multiple of step that is >= x, for x >= 0 and step > 0 (exact). Raises RailInputError, never a decimal signal."""
    f = floor_to_step(x, step)
    try:
        return f if f == x else _CTX.add(f, step)
    except (InvalidOperation, Overflow):
        raise RailInputError("step rounding out of range") from None


def _num(value: Any, name: str, reasons: List[str], required: bool = True) -> Optional[Decimal]:
    if value is None:
        if required:
            reasons.append(f"{name}_MISSING")
        return None
    try:
        return dec(value, name)
    except RailInputError:
        reasons.append(f"{name}_INVALID")
        return None


def secret_key(key: Any) -> bool:
    norm = _KEY_NOISE_RE.sub("", str(key).lower())
    return any(p in norm for p in _SECRET_KEY_PARTS)


def _plain(obj: Any) -> Any:
    """JSON-safe copy: Decimals as strings, secret-named keys dropped at any depth."""
    if isinstance(obj, Mapping):
        return {str(k): _plain(v) for k, v in obj.items() if not secret_key(k)}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    if isinstance(obj, Decimal):
        return str(obj)
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    return str(obj)


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _link(prev: str, body: Mapping[str, Any]) -> str:
    return hashlib.sha256(prev.encode("ascii") + b"\n" + _canon(body)).hexdigest()


def fingerprint(identity: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canon(_plain(identity))).hexdigest()


def make_cloid(parts: Sequence[str], n: int) -> str:
    return "apx" + hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:n]


def label_ok(s: Any) -> bool:
    return isinstance(s, str) and bool(_LABEL_RE.fullmatch(s))


def venue_record_dead(rec: Mapping[str, Any]) -> bool:
    """A venue record that never traded and never will: rejected / cancelled / expired with filled_amount exactly 0. A missing or
    unreadable fill is not 0 (it may have traded), so such a record still counts as the order being at the venue."""
    if str(rec.get("status", rec.get("order_state", ""))).strip().lower() not in _DEAD_STATUSES:
        return False
    try:
        return dec(rec.get("filled_amount"), "filled_amount") == 0
    except RailInputError:
        return False


_PATH_LOCKS: Dict[str, Any] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def path_lock(path: Union[str, Path]) -> Any:
    """The one re-entrant lock this process uses for a journal path: every rail and journal object on that file shares it."""
    key = os.path.normcase(os.path.abspath(str(path)))
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = _PATH_LOCKS[key] = threading.RLock()
        return lock


class HashChainJournal:
    """Append-only, hash-chained audit journal: {"schema", "records": [...]}, each record carrying seq, ts_ms (PC clock), prev (the
    hash before it; record 0's is the anchor "GENESIS:<schema>", so one rail's journal cannot pass as another's), event, cloid, data
    and hash = sha256(prev + canonical body). Every write is fsutil.write_durable (fsync'd temp, atomic replace, the new bytes in .bak
    first), so a power cut leaves the old journal or the new one. Every read verifies the whole chain and, while the journal reads,
    checks it against its .bak: a .bak that is longer, or that differs on any record both hold, means the journal was cut or rolled
    back. head() is the last hash, for anchoring outside the PC."""

    def __init__(self, path: Union[str, Path], schema: str, notify: Optional[Callable[[str], object]] = None) -> None:
        self.path = Path(path)
        self.schema = schema
        self.anchor = f"{GENESIS}:{schema}"
        self.lock = path_lock(self.path)
        self._notify = notify if notify is not None else (lambda _msg: None)

    @property
    def bak(self) -> Path:
        return self.path.with_name(self.path.name + ".bak")

    def _refuse_links(self) -> None:
        for p in (self.path, self.bak, self.path.with_name(self.path.name + ".corrupt"), self.path.parent):
            if p.is_symlink():
                raise JournalTampered(f"{p.name}: a symlink, refused")

    def _chain(self, doc: Any, where: str) -> List[Dict[str, Any]]:
        if not isinstance(doc, dict) or doc.get("schema") != self.schema or not isinstance(doc.get("records"), list):
            raise JournalTampered(f"{where}: not a {self.schema} journal")
        prev = self.anchor
        for i, rec in enumerate(doc["records"]):
            if not isinstance(rec, dict) or type(rec.get("seq")) is not int or rec["seq"] != i or rec.get("prev") != prev:
                raise JournalTampered(f"{where}: chain broken at record {i}")
            body = {k: v for k, v in rec.items() if k != "hash"}
            if rec.get("hash") != _link(prev, body):
                raise JournalTampered(f"{where}: record {i} does not match its hash")
            prev = rec["hash"]
        return doc["records"]

    def records(self) -> List[Dict[str, Any]]:
        with self.lock:
            self._refuse_links()
            if not self.path.exists() and self.bak.exists():
                raise JournalTampered(f"{self.path.name}: missing while its .bak exists")     # deleted history is not "no history"
            status: Dict[str, Any] = {}
            try:
                doc = read_json_safe(self.path, default={"schema": self.schema, "records": []}, strict=True, notify=self._notify,
                                     status=status)
            except ValueError:
                raise JournalError(f"{self.path.name}: unreadable, and no good .bak") from None
            except OSError as e:
                raise JournalError(f"{self.path.name}: {type(e).__name__}") from None
            recs = self._chain(doc, self.path.name)
            if status.get("source") == "main" and self.bak.exists():
                try:
                    bak_doc = json.loads(self.bak.read_bytes().decode("utf-8"))
                except OSError as e:
                    raise JournalError(f"{self.bak.name}: {type(e).__name__}") from None
                except ValueError:
                    raise JournalTampered(f"{self.bak.name}: unreadable beside a readable journal") from None
                bak_recs = self._chain(bak_doc, self.bak.name)
                if len(bak_recs) > len(recs):
                    raise JournalTampered(f"{self.path.name}: behind its .bak (cut or rolled back)")
                if any(a.get("hash") != b.get("hash") for a, b in zip(recs, bak_recs)):
                    raise JournalTampered(f"{self.path.name}: diverges from its .bak")
            return recs

    def verify(self) -> Tuple[bool, str]:
        try:
            self.records()
            return True, "ok"
        except JournalError as e:
            return False, f"{e.reason}: {e}"

    def head(self) -> str:
        recs = self.records()
        return recs[-1]["hash"] if recs else self.anchor

    def for_cloid(self, cloid: str) -> List[Dict[str, Any]]:
        return [r for r in self.records() if r.get("cloid") == cloid]

    def append(self, event: str, cloid: str, ts_ms: int, data: Mapping[str, Any]) -> Dict[str, Any]:
        with self.lock:
            recs = self.records()
            prev = recs[-1]["hash"] if recs else self.anchor
            body = {"seq": len(recs), "ts_ms": int(ts_ms), "prev": prev, "event": str(event), "cloid": str(cloid),
                    "data": _plain(data)}
            rec = dict(body)
            rec["hash"] = _link(prev, body)
            write_durable(self.path, {"schema": self.schema, "records": recs + [rec]}, indent=None)
            return rec


class DisarmedTransport:
    """The default transport: no network and no venue. lookup finds nothing and send refuses, so an unconfigured rail can send nothing."""

    def lookup(self, cloid: str) -> Optional[Mapping[str, Any]]:
        return None

    def send(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        return {"accepted": False, "status": "DISARMED_NOOP"}


@dataclass(frozen=True)
class ExecResult:
    status: str
    cloid: str = ""
    reasons: Tuple[str, ...] = ()
    risk_reducing: bool = False
    payload: Mapping[str, Any] = field(default_factory=dict)
    venue: Mapping[str, Any] = field(default_factory=dict)

    @property
    def sent(self) -> bool:
        return self.status in (ACCEPTED, NOT_ACCEPTED, SEND_UNKNOWN)


def is_reducing(reduce_only: Any, risk_action: Any) -> bool:
    return reduce_only is True or risk_action in RISK_ACTIONS


class _RailBase:
    """Arming, proof gate, HALT, journal, the per-journal lock and the lookup-first dispatch shared by the rails. Subclasses set FLAG_ENV
    and SCHEMA and implement _submit(order); every public entry point holds self._lock."""

    FLAG_ENV = ""
    SCHEMA = ""

    def __init__(self, journal_path: Union[str, Path], *, proof_gate_passed: bool = False, transport: Any = None,
                 env: Optional[Mapping[str, str]] = None, now_ms: Optional[Callable[[], int]] = None,
                 notify: Optional[Callable[[str], object]] = None, halt_file: Union[str, Path, None] = None,
                 resend_quiet_ms: int = 30_000) -> None:
        self.journal = HashChainJournal(journal_path, self.SCHEMA, notify=notify)
        self._lock = self.journal.lock
        self.transport = transport if transport is not None else DisarmedTransport()
        self._env = env if env is not None else os.environ
        self._now_ms = now_ms if now_ms is not None else (lambda: time.time_ns() // 1_000_000)
        self.proof_gate_passed = proof_gate_passed is True
        self.halt_file = Path(halt_file) if halt_file is not None else None
        self.resend_quiet_ms = int(resend_quiet_ms)
        self._halted = False

    def armed(self) -> bool:
        """Owner arming, read at every order: the env flag must be exactly "1" (default "0")."""
        return str(self._env.get(self.FLAG_ENV, "0")).strip() == "1"

    def halt(self) -> None:
        """No new risk from now on in this process; reductions still go. A new rail (or removing halt_file) is needed to open again."""
        self._halted = True

    def halted(self) -> bool:
        """In-memory HALT, or halt_file present. A symlink there counts as present even when it dangles (fail closed)."""
        return self._halted or (self.halt_file is not None and (self.halt_file.is_symlink() or self.halt_file.exists()))

    def entry_gates(self) -> List[str]:
        reasons = []
        if not self.armed():
            reasons.append("NOT_ARMED")
        if not self.proof_gate_passed:
            reasons.append("PROOF_GATE_NOT_PASSED")
        if self.halted():
            reasons.append("HALTED")
        return reasons

    def submit(self, order: Any) -> ExecResult:
        """One order, under the journal's lock. An order carrying risk_action HALT or FLATTEN halts the rail first (no new risk after
        it, whatever becomes of the order). A number too large or too fine for exact arithmetic is refused, never raised."""
        with self._lock:
            if getattr(order, "risk_action", None) in RISK_ACTIONS:
                self.halt()
            try:
                return self._submit(order)
            except RailInputError:
                reducing = is_reducing(getattr(order, "reduce_only", False), getattr(order, "risk_action", None))
                return self._reject("", ("NUMBER_OUT_OF_RANGE",), reducing=reducing)

    def _submit(self, order: Any) -> ExecResult:
        raise NotImplementedError

    def _try_append(self, event: str, cloid: str, data: Mapping[str, Any]) -> bool:
        """Every record's data carries the machine that wrote it (host_stamp: host, boot_id; none on a shared or empty host id),
        inside the hash, so a journal copied to another machine is not that machine's to cancel (w60_wiring_providers.record_ids).
        Older unstamped records verify and replay as before: the chain hashes each record as it was written."""
        try:
            self.journal.append(event, cloid, self._now_ms(), host_stamp.stamped(data))
            return True
        except (JournalError, OSError, ValueError, TypeError):
            return False

    def _reject(self, cloid: str, reasons: Sequence[str], payload: Optional[Mapping[str, Any]] = None,
                reducing: bool = False) -> ExecResult:
        self._try_append("REJECT", cloid, {"reasons": list(reasons), "payload": dict(payload or {})})
        return ExecResult(REJECTED, cloid, tuple(reasons), reducing, dict(payload or {}))

    def _dispatch(self, cloid: str, payload: Mapping[str, Any], identity: Mapping[str, Any], reducing: bool) -> ExecResult:
        """Lookup first, journal the intent, then send once. Openings fail closed on every doubt; reductions go on any doubt that is
        not "the venue already has this order", because a reduce-only order cannot add risk. A venue record that is dead (rejected /
        cancelled / expired, nothing filled) does not make a retry a DUPLICATE: the order is not working, so it may go again."""
        with self._lock:
            payload = dict(payload)
            fp = fingerprint(identity)
            try:
                history = self.journal.for_cloid(cloid)
            except JournalError as e:
                if not reducing:
                    return ExecResult(REJECTED, cloid, (e.reason,), False, payload)
                history = []
            if not reducing:
                intents = [r for r in history if r.get("event") == "INTENT"]
                if intents and intents[-1].get("data", {}).get("fingerprint") != fp:
                    return self._reject(cloid, ("CLOID_PAYLOAD_MISMATCH",), payload)
            try:
                found = self.transport.lookup(cloid)
            except Exception:
                if not reducing:
                    return self._reject(cloid, ("LOOKUP_UNAVAILABLE",), payload)
                found = None
            venue_dead = False
            if found:
                rec = _plain(found if isinstance(found, Mapping) else {"record": found})
                if venue_record_dead(rec):
                    venue_dead = True
                    self._try_append("VENUE_DEAD", cloid, {"venue": rec})
                else:
                    self._try_append("DUPLICATE", cloid, {"venue": rec, "reducing": reducing, "payload": payload})
                    return ExecResult(DUPLICATE, cloid, ("ALREADY_AT_VENUE",), reducing, payload, rec)
            if not reducing:
                tail = [r for r in history if r.get("event") in ("INTENT", "ACK", "SEND_ERROR")]
                if tail:
                    last = tail[-1]
                    if last["event"] == "ACK" and last.get("data", {}).get("accepted") is True and not venue_dead:
                        return self._reject(cloid, ("RECONCILE_REQUIRED",), payload)
                    if last["event"] in ("INTENT", "SEND_ERROR") and self._now_ms() - int(last.get("ts_ms", 0)) < self.resend_quiet_ms:
                        return self._reject(cloid, ("SEND_UNRESOLVED_WAIT",), payload)
            if not self._try_append("INTENT", cloid, {"fingerprint": fp, "reducing": reducing, "payload": payload}) and not reducing:
                return ExecResult(REJECTED, cloid, ("JOURNAL_WRITE_FAILED",), False, payload)
            try:
                ack = self.transport.send(dict(payload))
            except Exception as e:
                self._try_append("SEND_ERROR", cloid, {"error": type(e).__name__})
                return ExecResult(SEND_UNKNOWN, cloid, (f"SEND_RAISED_{type(e).__name__}",), reducing, payload)
            if not isinstance(ack, Mapping):
                self._try_append("SEND_ERROR", cloid, {"error": "MALFORMED_ACK"})
                return ExecResult(SEND_UNKNOWN, cloid, ("MALFORMED_ACK",), reducing, payload)
            ack = dict(ack)
            accepted = ack.get("accepted") is True
            self._try_append("ACK", cloid, {"accepted": accepted, "venue": ack})
            reasons = () if accepted else (str(ack.get("status", NOT_ACCEPTED)),)
            return ExecResult(ACCEPTED if accepted else NOT_ACCEPTED, cloid, reasons, reducing, payload, _plain(ack))

# ===================================================================================================== MT5 gold / FX rail

FLAG_ENV = "APEX_MT5_LIVE_ARMED"
VENUE = "icmarkets_mt5"
JOURNAL_SCHEMA = "apex.live.mt5_gold_fx_exec.journal.v1"
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9_.#+-]{1,32}$")


@dataclass(frozen=True)
class SymbolSpec:
    """point (MT5 SYMBOL_POINT), lot_step and min_lot are the broker's; the defaults below are UNVERIFIED readings of IC Markets'
    usual specs (confirm with mt5.symbol_info before arming). max_lot is THIS rail's opening cap per order, not the broker's volume_max."""
    symbol: str
    point: Decimal
    lot_step: Decimal = Decimal("0.01")
    min_lot: Decimal = Decimal("0.01")
    max_lot: Decimal = Decimal("1.00")


DEFAULT_SYMBOLS: Dict[str, SymbolSpec] = {s.symbol: s for s in (
    SymbolSpec("XAUUSD", Decimal("0.01")),
    SymbolSpec("EURUSD", Decimal("0.00001")),
    SymbolSpec("GBPUSD", Decimal("0.00001")),
    SymbolSpec("AUDUSD", Decimal("0.00001")),
    SymbolSpec("USDCHF", Decimal("0.00001")),
    SymbolSpec("USDCAD", Decimal("0.00001")),
    SymbolSpec("USDJPY", Decimal("0.001")),
)}


@dataclass(frozen=True)
class Mt5Order:
    """One MT5 market deal. Numbers are Decimal, int or str (floats refused). entry_price is the price the deal is expected at (ask for
    a BUY, bid for a SELL) and the side of the stop loss is checked against it. heartbeat_recv_ms is when this PC last received the
    bridge's heartbeat, on the PC clock now_ms uses."""
    symbol: str
    side: str
    lots: Any
    cycle: str
    leg: str = "main"
    strategy_id: str = "apex"
    entry_price: Any = None
    stop_loss: Any = None
    take_profit: Any = None
    bid: Any = None
    ask: Any = None
    heartbeat_recv_ms: Optional[int] = None
    reduce_only: bool = False
    risk_action: Optional[str] = None
    position_ticket: Optional[int] = None


@dataclass(frozen=True)
class Mt5Position:
    symbol: str
    side: str            # the position's side: BUY (long) or SELL (short)
    lots: Any
    ticket: int


def magic_for(strategy_id: str) -> int:
    """A deterministic MT5 magic number (1 .. 2^31 - 1) for a strategy id: the same strategy always tags its deals the same way."""
    return int(hashlib.sha256(f"apex.mt5.magic|{strategy_id}".encode("utf-8")).hexdigest()[:8], 16) % 0x7FFFFFFE + 1


class Mt5GoldFxRail(_RailBase):
    FLAG_ENV = FLAG_ENV
    SCHEMA = JOURNAL_SCHEMA

    def __init__(self, journal_path: Union[str, Path], *, account_tag: str = "icm",
                 symbols: Optional[Mapping[str, SymbolSpec]] = None, max_spread_bp: Any = Decimal("5"),
                 max_heartbeat_age_s: Any = Decimal("5"), **kw: Any) -> None:
        super().__init__(journal_path, **kw)
        self.account_tag = account_tag
        self.symbols = dict(symbols if symbols is not None else DEFAULT_SYMBOLS)
        self.max_spread_bp = dec(max_spread_bp, "max_spread_bp")
        self.max_heartbeat_age_ms = _CTX.multiply(dec(max_heartbeat_age_s, "max_heartbeat_age_s"), Decimal(1000))

    def cloid(self, order: Mt5Order) -> str:
        """The position ticket is part of the id, so closing two positions of one symbol in one cycle never collides as a DUPLICATE."""
        kind = "R" if is_reducing(order.reduce_only, order.risk_action) else "O"
        return make_cloid(("mt5", self.account_tag, order.strategy_id, order.cycle, order.symbol, order.leg, order.side, kind,
                           str(order.position_ticket or "")), 21)

    def _submit(self, order: Mt5Order) -> ExecResult:
        reducing = is_reducing(order.reduce_only, order.risk_action)
        reasons: List[str] = []
        if order.risk_action is not None and order.risk_action not in RISK_ACTIONS:
            reasons.append("RISK_ACTION_INVALID")
        if order.side not in SIDES:
            reasons.append("SIDE_INVALID")
        if not (isinstance(order.symbol, str) and _SYMBOL_RE.fullmatch(order.symbol)):
            reasons.append("SYMBOL_INVALID")
        if not (label_ok(order.cycle) and label_ok(order.leg) and label_ok(order.strategy_id)):
            reasons.append("LABEL_INVALID")
        lots = _num(order.lots, "LOTS", reasons)
        if lots is not None and lots <= 0:
            reasons.append("LOTS_NOT_POSITIVE")
        if reasons:
            return self._reject("", reasons, reducing=reducing)
        cloid = self.cloid(order)
        spec = self.symbols.get(order.symbol)
        if reducing:
            return self._reduce(order, spec, lots, cloid)
        return self._open(order, spec, lots, cloid)

    def flatten(self, positions: Iterable[Mt5Position], cycle: str, strategy_id: str = "apex") -> List[ExecResult]:
        """FLATTEN: HALT (no new risk), then a reduce-only close of every position given. Never blocked by arming, proof or quotes."""
        with self._lock:
            self.halt()
            out = []
            for p in positions:
                close_side = "SELL" if p.side == "BUY" else "BUY" if p.side == "SELL" else p.side
                out.append(self.submit(Mt5Order(symbol=p.symbol, side=close_side, lots=p.lots, cycle=cycle, leg=f"flatten-{p.ticket}",
                                                 strategy_id=strategy_id, reduce_only=True, risk_action="FLATTEN",
                                                 position_ticket=p.ticket)))
            return out

    def _reduce(self, order: Mt5Order, spec: Optional[SymbolSpec], lots: Decimal, cloid: str) -> ExecResult:
        ticket = order.position_ticket
        if not (type(ticket) is int and ticket > 0):
            return self._reject(cloid, ("REDUCE_NEEDS_POSITION_TICKET",), reducing=True)
        volume = floor_to_step(lots, spec.lot_step) if spec is not None else lots
        if volume <= 0:
            return ExecResult(NOTHING_TO_REDUCE, cloid, ("BELOW_LOT_STEP",), True)
        payload = {"venue": VENUE, "action": "DEAL", "order_type": "MARKET", "symbol": order.symbol, "side": order.side,
                   "volume": volume, "sl": None, "tp": None, "magic": magic_for(order.strategy_id), "comment": cloid, "cloid": cloid,
                   "reduce_only": True, "position_ticket": ticket, "risk_action": order.risk_action}
        identity = {"symbol": order.symbol, "side": order.side, "volume": volume, "reduce_only": True, "position_ticket": ticket}
        return self._dispatch(cloid, payload, identity, reducing=True)

    def _open(self, order: Mt5Order, spec: Optional[SymbolSpec], lots: Decimal, cloid: str) -> ExecResult:
        reasons = self.entry_gates()
        volume: Optional[Decimal] = None
        if spec is None:
            reasons.append("SYMBOL_NOT_ALLOWLISTED")
        else:
            volume = floor_to_step(lots, spec.lot_step)                    # ROUND_DOWN: never rounds risk up
            if volume < spec.min_lot:
                reasons.append("BELOW_MIN_LOT")
            elif volume > spec.max_lot:
                reasons.append("ABOVE_MAX_LOT")
        entry = _num(order.entry_price, "ENTRY_PRICE", reasons)
        sl = _num(order.stop_loss, "STOP_LOSS", reasons)
        tp = _num(order.take_profit, "TAKE_PROFIT", reasons, required=False)
        bid = _num(order.bid, "BID", reasons)
        ask = _num(order.ask, "ASK", reasons)
        buy = order.side == "BUY"
        sl_q = tp_q = None
        if entry is not None and entry <= 0:
            reasons.append("ENTRY_PRICE_NOT_POSITIVE")
            entry = None
        if sl is not None and sl <= 0:
            reasons.append("STOP_LOSS_NOT_POSITIVE")
            sl = None
        if entry is not None and sl is not None:
            sl_q = sl if spec is None else (ceil_to_step(sl, spec.point) if buy else floor_to_step(sl, spec.point))
            if (buy and not (sl < entry and sl_q < entry)) or (not buy and not (sl > entry and sl_q > entry)):
                reasons.append("STOP_LOSS_INVERTED")
        if entry is not None and tp is not None:
            tp_q = tp if spec is None else (floor_to_step(tp, spec.point) if buy else ceil_to_step(tp, spec.point))
            if tp <= 0 or (buy and not (tp_q > entry)) or (not buy and not (tp_q < entry)):
                reasons.append("TAKE_PROFIT_INVERTED")
        if bid is not None and ask is not None:
            if bid <= 0 or ask < bid:
                reasons.append("QUOTE_INVALID")
            else:
                mid = _CTX.divide(_CTX.add(bid, ask), Decimal(2))
                spread_bp = _CTX.divide(_CTX.multiply(_CTX.subtract(ask, bid), Decimal(10_000)), mid)
                if spread_bp > self.max_spread_bp:
                    reasons.append("SPREAD_TOO_WIDE")
                if sl_q is not None and ((buy and not sl_q < bid) or (not buy and not sl_q > ask)):
                    reasons.append("STOP_LOSS_INSIDE_SPREAD")
                if tp_q is not None and ((buy and not tp_q > ask) or (not buy and not tp_q < bid)):
                    reasons.append("TAKE_PROFIT_INSIDE_SPREAD")
        hb = order.heartbeat_recv_ms
        if type(hb) is not int:
            reasons.append("BRIDGE_HEARTBEAT_MISSING")
        else:
            age = self._now_ms() - hb
            if age > self.max_heartbeat_age_ms:
                reasons.append("BRIDGE_HEARTBEAT_STALE")
            elif age < -CLOCK_SLACK_MS:
                reasons.append("BRIDGE_HEARTBEAT_CLOCK")
        payload = {"venue": VENUE, "action": "DEAL", "order_type": "MARKET", "symbol": order.symbol, "side": order.side,
                   "volume": volume, "sl": sl_q, "tp": tp_q, "magic": magic_for(order.strategy_id), "comment": cloid, "cloid": cloid,
                   "reduce_only": False, "position_ticket": None, "risk_action": None}
        if reasons:
            return self._reject(cloid, reasons, payload)
        identity = {"symbol": order.symbol, "side": order.side, "volume": volume, "reduce_only": False, "position_ticket": None}
        return self._dispatch(cloid, payload, identity, reducing=False)
