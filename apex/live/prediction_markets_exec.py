"""Polymarket CLOB and Kalshi binary-market live rail (Wave 51-2): weather (I2) and event arbitrage. Disarmed by default; reductions are
never blocked.

What it is. The one place a binary-outcome order is checked, given an idempotent id, journalled and handed to a transport. It sends
nothing by itself: the transport defaults to DisarmedTransport (no network), and no live entry point imports this module
(tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE is False. Eligibility for either venue needs counsel (venue_profiles.py V11) and
the Polymarket geoblock is never worked around (HL_EDGE 17): wiring a client in is the owner's Lane B promotion alone.

Units. A share pays $1 if its outcome resolves true, else $0. limit_price is USD a share. model_prob is the model's probability that the
outcome BOUGHT resolves true. Fees: Polymarket 0 (venue_profiles.py; some markets charge, confirm per market); Kalshi's published general
taker fee 0.07 x contracts x P x (1 - P), rounded up to the cent, UNVERIFIED here and used only to make the edge gate stricter.

Gates for an order that opens or adds risk, all required:
  1. owner arming: os.environ["APEX_PREDICTION_LIVE_ARMED"] == "1" (default "0"); 2. proof_gate_passed=True; 3. not HALTed;
  4. a BUY (an opening SELL is refused: buy the other outcome instead, so the worst loss is always price x shares + fee);
  5. calibration: brier_ece_calibrated is True (the model's Brier / ECE check passed on held-out resolutions);
  6. net edge on the capital at risk: (model_prob x shares - price x shares - fee) / (price x shares + fee), in bp, strictly above
     min_edge_bp;
  7. per-market loss cap: market_exposure_usd (worst-case loss already held in this market, from reconciliation) + this order's worst
     loss <= max_market_loss_usd;
  8. expiry: time_to_expiry_s >= min_expiry_buffer_s (no new risk in the last stretch before a market closes or resolves);
  9. size rounded DOWN to the venue's step and >= its minimum; the price moved DOWN onto the tick (never pay more).

Every order, reductions included (a price outside it is malformed on both venues): Decimal("0.01") <= limit_price <= Decimal("0.99"),
venue in the allowlist ("polymarket", "kalshi"), outcome YES or NO. Reductions (reduce_only=True, or risk_action "HALT" / "FLATTEN",
which force reduce_only) skip 1-9 but must be SELLs: openings are BUY-only, so a reduce-only BUY is refused (REDUCE_MUST_BE_SELL), never
let past the gates. Their price is moved down onto the tick toward a fill. The transport must map
reduce_only to the venue's own semantics (Kalshi reduce-only; on Polymarket a SELL needs the shares, so it cannot open).

Idempotency ("lookup first, never blindly resend"): cloid = "apx" + sha256(account|venue|strategy|cycle|market|outcome|tag|side|O or R)[:29]
(Kalshi client_order_id allows 64 of [A-Za-z0-9_-]); Polymarket assigns its own ids, so the 52-bit order salt is derived from the cloid and the
transport looks up by it. Before any send the journal is read and the venue asked; found: DUPLICATE, nothing sent. The intent is
journalled BEFORE the send.

State per cloid: none -> REJECT | INTENT -> ACK(accepted) | ACK(not accepted) | SEND_ERROR; any -> DUPLICATE.
  crash / disconnect  INTENT without ACK: the next pass in the same cycle asks the venue first and resends only after resend_quiet_ms with
                      no venue record (Polymarket's heartbeat dead-man cancels resting orders 10 s after the client stops). ACK(accepted)
                      but no venue record: openings refuse (RECONCILE_REQUIRED).
  partial fill        a resting limit may fill in part; market_exposure_usd comes from reconciled positions plus open orders.
  journal             one that does not verify refuses every opening; reductions still go.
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
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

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

# ===================================================================================================== binary markets rail

FLAG_ENV = "APEX_PREDICTION_LIVE_ARMED"
JOURNAL_SCHEMA = "apex.live.prediction_markets_exec.journal.v1"
VENUES = ("polymarket", "kalshi")
OUTCOMES = ("YES", "NO")
PRICE_MIN, PRICE_MAX = Decimal("0.01"), Decimal("0.99")
CENT = Decimal("0.01")
_MARKET_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")


def zero_fee(price: Decimal, shares: Decimal) -> Decimal:
    return Decimal(0)


def kalshi_fee(price: Decimal, shares: Decimal) -> Decimal:
    """0.07 x contracts x P x (1 - P), rounded UP to the cent (UNVERIFIED, see the module docstring)."""
    raw = _CTX.multiply(_CTX.multiply(_CTX.multiply(Decimal("0.07"), shares), price), _CTX.subtract(Decimal(1), price))
    return ceil_to_step(raw, CENT)


@dataclass(frozen=True)
class VenueRule:
    venue: str
    price_tick: Decimal
    size_step: Decimal
    min_size: Decimal
    fee: Callable[[Decimal, Decimal], Decimal]


DEFAULT_VENUES: Dict[str, VenueRule] = {
    "polymarket": VenueRule("polymarket", CENT, Decimal("0.01"), Decimal("1"), zero_fee),    # some markets tick 0.001: confirm
    "kalshi": VenueRule("kalshi", CENT, Decimal("1"), Decimal("1"), kalshi_fee),             # integer cents, whole contracts
}


@dataclass(frozen=True)
class BinaryOrder:
    venue: str
    market_id: str
    outcome: str
    side: str
    shares: Any
    limit_price: Any
    cycle: str
    tag: str = "main"
    strategy_id: str = "apex"
    model_prob: Any = None
    brier_ece_calibrated: bool = False
    time_to_expiry_s: Any = None
    market_exposure_usd: Any = None
    reduce_only: bool = False
    risk_action: Optional[str] = None


@dataclass(frozen=True)
class BinaryPosition:
    venue: str
    market_id: str
    outcome: str
    shares: Any
    exit_price: Any              # the limit to sell at (both venues take limit orders); moved down onto the tick toward a fill


JOURNAL_FORMAT = "apex.hash_chain_jsonl.v1"
# Windows byte-range locks are mandatory: the lock is one byte far past the (empty) lock file's end, so reading it never trips on it.
JOURNAL_LOCK_OFFSET = 1 << 30
_JOURNAL_OS_LOCKS: Dict[str, int] = {}


class JournalLocked(JournalError):
    """Another process holds this journal's writer lock: nothing is written, so openings are refused (JOURNAL_WRITE_FAILED) and
    reductions still go, as on any journal write failure."""
    reason = "JOURNAL_LOCKED"


def _journal_os_lock(path: Path) -> None:
    """An exclusive, non-blocking OS lock on <journal>.lock (msvcrt.locking on Windows, fcntl.flock elsewhere), taken at this process's
    first append to the journal and held for the life of the process; the OS drops it when the process dies. The append-only journal
    cuts the file back to the offset it expects before writing, so a second writer process would cut the other's fsync'd record:
    one writer process per journal. Reading is never locked. Another holder raises JournalLocked."""
    key = os.path.normcase(os.path.abspath(str(path)))
    with _PATH_LOCKS_GUARD:
        if key in _JOURNAL_OS_LOCKS:
            return
        lock = path.with_name(path.name + ".lock")
        if lock.is_symlink():
            raise JournalTampered(f"{lock.name}: a symlink, refused")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        except OSError as e:
            raise JournalError(f"{lock.name}: {type(e).__name__}") from None
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, JOURNAL_LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise JournalLocked(f"{path.name}: held by another process (one writer process per journal)") from None
        _JOURNAL_OS_LOCKS[key] = fd


def _journal_os_unlock(path: Union[str, Path]) -> None:
    """Drops this process's OS lock on a journal. Never called on a live path (the lock is held for the life of the process); it
    stands in for a process exit in tests."""
    with _PATH_LOCKS_GUARD:
        fd = _JOURNAL_OS_LOCKS.pop(os.path.normcase(os.path.abspath(str(path))), None)
        if fd is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                os.lseek(fd, JOURNAL_LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


class AppendOnlyChainJournal(HashChainJournal):
    """The kernel's hash-chained journal (same records, same hashes, same anchor), stored append-only (W62 H-3): a header line
    {"format", "schema"}, then one canonical record per line. The kernel's journal rewrote the whole file on every append and
    re-verified the whole chain on every read, all under the rail's lock: 12 ms per append on an empty journal, 48 ms at ~2,000
    records, so a flatten waited on it. Here the chain is verified in full when it is first read (and again whenever the file or
    its .bak changes outside this object, or verify() is called); after that, records and the head hash are kept in memory, and
    an append is one line written and fsync'd, then mirrored to the .bak without fsync.
    Fail closed as the kernel does: a symlink; a journal missing beside its .bak; a record that is damaged, edited, removed,
    reordered or inserted; another rail's schema; a journal behind its .bak or diverging from it: JournalTampered. A journal that
    is unreadable as a whole (no header, a zero-filled file) reads from its .bak, the owner is told, and the next append rewrites
    both copies; with no good .bak it is JournalError. The one new case: a final line with no newline is an append whose fsync
    never returned (nothing was sent after it), so it is left out and cut off before the next append. The .bak is appended after
    the journal's fsync, so it is never ahead of it; a .bak that lost its unsynced tail is behind, which is allowed, and so is one
    whose mirror append failed mid-run: either way the next append rewrites the .bak whole from the verified records (temp, fsync,
    replace), never at its end, which would skip the records it lost and break its chain. A .bak that cannot be rewritten stays an
    older prefix and never blocks the journal. One writer process per journal: an OS lock on <journal>.lock, held from the first
    append for the life of the process (_journal_os_lock); another process's appends raise JournalLocked, so its openings are
    refused and its reductions still go.
    A journal in the kernel's single-document format is read as it always was and rewritten as JSONL (both copies) at its next
    append; the kernel's reader refuses a JSONL journal (JOURNAL_UNREADABLE / JOURNAL_TAMPERED), so a downgrade fails closed."""

    def __init__(self, path: Union[str, Path], schema: str, notify: Optional[Callable[[str], object]] = None) -> None:
        super().__init__(path, schema, notify=notify)
        self._header = _canon({"format": JOURNAL_FORMAT, "schema": schema}) + b"\n"
        self._recs: Optional[List[Dict[str, Any]]] = None
        self._by_cloid: Dict[str, List[Dict[str, Any]]] = {}
        self._sig: Any = None
        self._sizes = (0, 0)                  # whole-record bytes of the journal and its .bak, where the next append starts
        self._rewrite = True                  # both copies must be (re)written as JSONL before the next append
        self._bak_stale = False               # the .bak is behind or torn: the next append rewrites it whole (never at its end)

    @staticmethod
    def _stat(p: Path) -> Optional[Tuple[int, int, int]]:
        try:
            st = os.stat(p)
        except FileNotFoundError:
            return None
        except OSError as e:
            raise JournalError(f"{p.name}: {type(e).__name__}") from None
        return st.st_ino, st.st_size, st.st_mtime_ns

    def _parse(self, raw: bytes, where: str) -> Tuple[List[Dict[str, Any]], int, bool]:
        """(records, whole-record length, is JSONL) of one copy, its chain verified. ValueError when it is no journal at all."""
        if raw.startswith(self._header):
            good = raw.rfind(b"\n") + 1
            recs = []
            for line in raw[len(self._header):good].split(b"\n")[:-1]:
                try:
                    recs.append(json.loads(line.decode("ascii")))
                except (ValueError, UnicodeDecodeError):
                    raise JournalTampered(f"{where}: a damaged record") from None
            self._chain({"schema": self.schema, "records": recs}, where)
            return recs, good, True
        try:
            head = json.loads(raw.split(b"\n", 1)[0].decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            head = None
        if isinstance(head, dict) and "format" in head:
            raise JournalTampered(f"{where}: not a {self.schema} journal")
        return list(self._chain(json.loads(raw.decode("utf-8")), where)), len(raw), False   # the kernel's format

    def _read(self, p: Path) -> bytes:
        try:
            return p.read_bytes()
        except OSError as e:
            raise JournalError(f"{p.name}: {type(e).__name__}") from None

    def _load(self) -> None:
        self._recs = None
        sig = (self._stat(self.path), self._stat(self.bak))
        if sig[0] is None:
            if sig[1] is not None:
                raise JournalTampered(f"{self.path.name}: missing while its .bak exists")     # deleted history is not "no history"
            recs, sizes, rewrite, bak_stale = [], (0, 0), True, False
        else:
            try:
                recs, good, jsonl = self._parse(self._read(self.path), self.path.name)
            except (ValueError, UnicodeDecodeError):
                if sig[1] is None:
                    raise JournalError(f"{self.path.name}: unreadable, and no good .bak") from None
                try:
                    recs, _good, _jsonl = self._parse(self._read(self.bak), self.bak.name)
                except (ValueError, UnicodeDecodeError):
                    raise JournalError(f"{self.path.name}: unreadable, and no good .bak") from None
                self._notify(f"APEX: {self.path} could not be read; its .bak was read instead and the next record rewrites it.")
                sizes, rewrite, bak_stale = (0, 0), True, False
            else:
                bak_good, bak_jsonl, bak_stale = 0, False, True               # no .bak beside the journal: written whole
                if sig[1] is not None:
                    bak_raw = self._read(self.bak)
                    try:
                        bak_recs, bak_good, bak_jsonl = self._parse(bak_raw, self.bak.name)
                    except (ValueError, UnicodeDecodeError):
                        raise JournalTampered(f"{self.bak.name}: unreadable beside a readable journal") from None
                    if len(bak_recs) > len(recs):
                        raise JournalTampered(f"{self.path.name}: behind its .bak (cut or rolled back)")
                    if any(a.get("hash") != b.get("hash") for a, b in zip(recs, bak_recs)):
                        raise JournalTampered(f"{self.path.name}: diverges from its .bak")
                    # Behind (it lost its unsynced tail) or torn: appending at its end would skip the records it lost and break
                    # its chain at the next restart, so the next append rewrites it whole from the verified journal.
                    bak_stale = not bak_jsonl or len(bak_recs) < len(recs) or bak_good < len(bak_raw)
                sizes, rewrite = (good, bak_good), not jsonl
        by_cloid: Dict[str, List[Dict[str, Any]]] = {}
        for r in recs:
            by_cloid.setdefault(r.get("cloid"), []).append(r)
        self._by_cloid, self._sizes, self._rewrite, self._sig, self._recs = by_cloid, sizes, rewrite, sig, recs
        self._bak_stale = bak_stale and not rewrite

    def _current(self) -> List[Dict[str, Any]]:
        self._refuse_links()
        if self._recs is None or (self._stat(self.path), self._stat(self.bak)) != self._sig:
            self._load()
        assert self._recs is not None
        return self._recs

    def records(self) -> List[Dict[str, Any]]:
        with self.lock:
            return list(self._current())

    def for_cloid(self, cloid: str) -> List[Dict[str, Any]]:
        with self.lock:
            self._current()
            return list(self._by_cloid.get(cloid, ()))

    def verify(self) -> Tuple[bool, str]:
        with self.lock:
            self._recs = None                 # an explicit check reads the whole chain from disk again
            return super().verify()

    @staticmethod
    def _append_at(p: Path, at: int, line: bytes, sync: bool) -> None:
        """line written at offset at (a torn tail past it cut first), fsync'd when sync; on any failure cut back to at."""
        fd = os.open(p, os.O_WRONLY | getattr(os, "O_BINARY", 0))
        try:
            size = os.fstat(fd).st_size
            if size < at:
                raise OSError(f"{p.name}: shorter than its last record")
            try:
                if size > at:
                    os.ftruncate(fd, at)
                os.lseek(fd, at, os.SEEK_SET)
                view = memoryview(line)
                while view:
                    n = os.write(fd, view)
                    if n <= 0:
                        raise OSError("short write")
                    view = view[n:]
                if sync:
                    os.fsync(fd)
            except BaseException:
                try:
                    os.ftruncate(fd, at)
                except OSError:
                    pass
                raise
        finally:
            os.close(fd)

    def append(self, event: str, cloid: str, ts_ms: int, data: Mapping[str, Any]) -> Dict[str, Any]:
        with self.lock:
            _journal_os_lock(self.path)       # one writer process per journal, held for the life of this process (JournalLocked)
            recs = self._current()
            try:
                if self._rewrite:             # a new journal, the kernel's format, or one read from its .bak: both copies as JSONL
                    raw = self._header + b"".join(_canon(r) + b"\n" for r in recs)
                    write_durable(self.path, raw, backup=False)
                    write_durable(self.bak, raw, backup=False)
                    self._sizes, self._rewrite, self._bak_stale = (len(raw), len(raw)), False, False
                prev = recs[-1]["hash"] if recs else self.anchor
                body = {"seq": len(recs), "ts_ms": int(ts_ms), "prev": prev, "event": str(event), "cloid": str(cloid),
                        "data": _plain(data)}
                rec = dict(body)
                rec["hash"] = _link(prev, body)
                line = _canon(rec) + b"\n"
                self._append_at(self.path, self._sizes[0], line, True)      # durable before append() returns
            except BaseException:
                self._recs = None             # what is on disk is unknown: the next use reads it again
                raise
            bak_size = self._sizes[1]
            try:                              # after the journal's fsync, so the .bak is never ahead of it
                if self._bak_stale:           # rewritten whole (temp, fsync, replace): an older prefix or every record, never a gap
                    whole = self._header + b"".join(_canon(r) + b"\n" for r in recs) + line
                    write_durable(self.bak, whole, backup=False)
                    bak_size, self._bak_stale = len(whole), False
                else:
                    self._append_at(self.bak, bak_size, line, False)
                    bak_size += len(line)
            except OSError:
                self._bak_stale = True        # the .bak stays a prefix (behind is allowed); the next append rewrites it whole
            rec = json.loads(line.decode("ascii"))
            recs.append(rec)
            self._by_cloid.setdefault(rec["cloid"], []).append(rec)
            self._sizes = (self._sizes[0] + len(line), bak_size)
            self._sig = (self._stat(self.path), self._stat(self.bak))
            return rec


class PredictionMarketsRail(_RailBase):
    FLAG_ENV = FLAG_ENV
    SCHEMA = JOURNAL_SCHEMA

    def __init__(self, journal_path: Union[str, Path], *, account_tag: str = "pm", venues: Optional[Mapping[str, VenueRule]] = None,
                 min_edge_bp: Any = Decimal("250"), max_market_loss_usd: Any = Decimal("500"), min_expiry_buffer_s: Any = 3_600,
                 **kw: Any) -> None:
        super().__init__(journal_path, **kw)
        self.journal = AppendOnlyChainJournal(journal_path, self.SCHEMA, notify=kw.get("notify"))   # W62 H-3; same path lock
        self._lock = self.journal.lock
        rules = dict(venues if venues is not None else DEFAULT_VENUES)
        unknown = sorted(set(rules) - set(VENUES))
        if unknown:
            raise ValueError(f"venues outside the allowlist {VENUES}: {unknown}")
        self.account_tag = account_tag
        self.venues = rules
        self.min_edge_bp = dec(min_edge_bp, "min_edge_bp")
        self.max_market_loss_usd = dec(max_market_loss_usd, "max_market_loss_usd")
        self.min_expiry_buffer_s = dec(min_expiry_buffer_s, "min_expiry_buffer_s")

    def cloid(self, order: BinaryOrder) -> str:
        kind = "R" if is_reducing(order.reduce_only, order.risk_action) else "O"
        return make_cloid(("pred", self.account_tag, order.venue, order.strategy_id, order.cycle, order.market_id, order.outcome,
                           order.tag, order.side, kind), 29)

    def flatten(self, positions: Sequence[BinaryPosition], cycle: str, strategy_id: str = "apex") -> List[ExecResult]:
        """FLATTEN: HALT (no new risk), then a reduce-only SELL of every position given. Never blocked by arming, proof, calibration,
        edge or expiry gates."""
        with self._lock:
            self.halt()
            return [self.submit(BinaryOrder(venue=p.venue, market_id=p.market_id, outcome=p.outcome, side="SELL", shares=p.shares,
                                            limit_price=p.exit_price, cycle=cycle, tag="flatten", strategy_id=strategy_id,
                                            reduce_only=True, risk_action="FLATTEN"))
                    for p in positions]

    @staticmethod
    def salt(cloid: str) -> int:
        """Polymarket's order salt, derived from the cloid so a retry signs the same order and lookup can find it: 13 hex digits, so
        52 bits, inside the 2**53 - 1 a JSON / JavaScript number carries exactly."""
        return int(cloid[3:16], 16)

    def _submit(self, order: BinaryOrder) -> ExecResult:
        reducing = is_reducing(order.reduce_only, order.risk_action)
        reasons: List[str] = []
        if order.risk_action is not None and order.risk_action not in RISK_ACTIONS:
            reasons.append("RISK_ACTION_INVALID")
        if order.side not in SIDES:
            reasons.append("SIDE_INVALID")
        if order.venue not in VENUES or order.venue not in self.venues:
            reasons.append("VENUE_NOT_ALLOWLISTED")
        if order.outcome not in OUTCOMES:
            reasons.append("OUTCOME_INVALID")
        if not (isinstance(order.market_id, str) and _MARKET_RE.fullmatch(order.market_id)):
            reasons.append("MARKET_INVALID")
        if not (label_ok(order.cycle) and label_ok(order.tag) and label_ok(order.strategy_id)):
            reasons.append("LABEL_INVALID")
        shares = _num(order.shares, "SHARES", reasons)
        if shares is not None and shares <= 0:
            reasons.append("SHARES_NOT_POSITIVE")
        limit = _num(order.limit_price, "LIMIT_PRICE", reasons)
        if limit is not None and not (PRICE_MIN <= limit <= PRICE_MAX):
            reasons.append("LIMIT_PRICE_OUT_OF_BOUNDS")
        if reasons:
            return self._reject("", reasons, reducing=reducing)
        cloid = self.cloid(order)
        rule = self.venues[order.venue]
        if reducing:
            if order.side != "SELL":                                   # openings are BUY-only, so only a SELL can reduce
                return self._reject(cloid, ("REDUCE_MUST_BE_SELL",), reducing=True)
            size = floor_to_step(shares, rule.size_step)
            if size <= 0:
                return ExecResult(NOTHING_TO_REDUCE, cloid, ("BELOW_SIZE_STEP",), True)
            price = max(floor_to_step(limit, rule.price_tick), PRICE_MIN)  # toward a fill, inside the venue's bounds
            payload = self._payload(order, size, price, cloid, True, {})
            return self._dispatch(cloid, payload, self._identity(order, size, True), reducing=True)
        return self._open(order, rule, shares, limit, cloid)

    def _open(self, order: BinaryOrder, rule: VenueRule, shares: Decimal, limit: Decimal, cloid: str) -> ExecResult:
        reasons = self.entry_gates()
        if order.side != "BUY":
            reasons.append("OPEN_SELL_NOT_SUPPORTED")
        size = floor_to_step(shares, rule.size_step)                   # ROUND_DOWN: never rounds risk up
        if size < rule.min_size:
            reasons.append("BELOW_MIN_SIZE")
        price = floor_to_step(limit, rule.price_tick)                  # never pay more than asked
        if not (PRICE_MIN <= price <= PRICE_MAX):
            reasons.append("LIMIT_PRICE_OUT_OF_BOUNDS")
        q = _num(order.model_prob, "MODEL_PROB", reasons)
        if q is not None and not (Decimal(0) < q < Decimal(1)):
            reasons.append("MODEL_PROB_OUT_OF_BOUNDS")
            q = None
        if order.brier_ece_calibrated is not True:
            reasons.append("MODEL_NOT_CALIBRATED")
        tte = _num(order.time_to_expiry_s, "TIME_TO_EXPIRY", reasons)
        if tte is not None and tte < self.min_expiry_buffer_s:
            reasons.append("EXPIRY_TOO_NEAR")
        exposure = _num(order.market_exposure_usd, "MARKET_EXPOSURE", reasons)
        if exposure is not None and exposure < 0:
            reasons.append("MARKET_EXPOSURE_INVALID")
            exposure = None
        audit: Dict[str, Any] = {}
        if size > 0 and PRICE_MIN <= price <= PRICE_MAX:
            fee = rule.fee(price, size)
            cost = _CTX.multiply(price, size)
            max_loss = _CTX.add(cost, fee)
            audit = {"fee_usd": fee, "max_loss_usd": max_loss}
            if q is not None:
                edge = _CTX.subtract(_CTX.subtract(_CTX.multiply(q, size), cost), fee)
                edge_bp = _CTX.divide(_CTX.multiply(edge, Decimal(10_000)), max_loss)     # return on the capital at risk, fee included
                audit["net_edge_bp"] = edge_bp.quantize(Decimal("0.01"), context=_CTX)
                if not edge_bp > self.min_edge_bp:
                    reasons.append("EDGE_BELOW_MIN")
            if exposure is not None and _CTX.add(exposure, max_loss) > self.max_market_loss_usd:
                reasons.append("MARKET_LOSS_CAP")
        payload = self._payload(order, size, price, cloid, False, audit)
        if reasons:
            return self._reject(cloid, reasons, payload)
        return self._dispatch(cloid, payload, self._identity(order, size, False), reducing=False)

    def _identity(self, order: BinaryOrder, size: Decimal, reduce_only: bool) -> Dict[str, Any]:
        return {"venue": order.venue, "market_id": order.market_id, "outcome": order.outcome, "side": order.side, "size": size,
                "reduce_only": reduce_only}

    def _payload(self, order: BinaryOrder, size: Decimal, price: Decimal, cloid: str, reduce_only: bool,
                 audit: Mapping[str, Any]) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"venue": order.venue, "market_id": order.market_id, "outcome": order.outcome, "side": order.side,
                                   "size": size, "price": price, "order_type": "GTC", "cloid": cloid, "reduce_only": reduce_only,
                                   "risk_action": order.risk_action if reduce_only else None, "audit": dict(audit)}
        if order.venue == "kalshi":
            payload["client_order_id"] = cloid
            payload["count"] = int(size)
            payload["price_cents"] = int(_CTX.multiply(price, Decimal(100)))
        else:
            payload["salt"] = self.salt(cloid)
        return payload
