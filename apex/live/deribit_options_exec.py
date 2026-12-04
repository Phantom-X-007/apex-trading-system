"""Deribit options / vol live rail (Wave 51-2): VRP, skew and funding-financed OTM put tail hedges. Disarmed by default; a naked short
option is refused unconditionally; reductions are never blocked.

What it is. The one place a Deribit BTC / ETH option order is checked, given an idempotent label, journalled and handed to a transport.
It sends nothing by itself: the transport defaults to DisarmedTransport (no network), and no live entry point imports this module
(tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE is False. Wiring a Deribit client in is the owner's Lane B promotion.

Units. amount is in contracts of the underlying coin (1 = 1 BTC). Premiums (limit_price, mark_price) are in the coin, as Deribit quotes
inverse options. Strikes and underlying_price_usd are USD. mark_iv is a fraction (0.55 = 55 %). Fee per leg (venue_profiles.py "deribit",
verified): 3 bp of the underlying a contract, capped at 12.5 % of the premium.

Gates for an order that opens or adds risk, all required:
  1. owner arming: os.environ["APEX_DERIBIT_LIVE_ARMED"] == "1" (default "0"); 2. proof_gate_passed=True; 3. not HALTed;
  4. currency allowlisted (BTC, ETH); instrument valid (strike a positive whole number, type C or P), expiry at 08:00 UTC at least
     min_time_to_expiry_s ahead and at most max_days_to_expiry; amount rounded DOWN to the step, then within [min_amount, max_amount];
  5. a fresh mark: quote_recv_ms (this PC's receive clock, the clock now_ms uses) no older than max_quote_age_ms; mark > 0; 0 < IV <=
     max_iv; underlying price > 0. The limit is moved onto the tick conservatively (BUY down, SELL up) and must not cross the mark by
     more than max_limit_vs_mark (a fat-finger band);
  6. BUY: premium + fee in USD <= max_premium_usd (a long option's whole loss).
  7. SELL (opening): HARD NAKED-SHORT BLOCK. Refused unless it names a protective long wing (wing + defined_risk_wing_id) of the same
     currency, expiry and type, further out of the money (put wing strike below, call wing strike above), that the venue shows FILLED
     (transport.lookup(defined_risk_wing_id): a BUY of that instrument, not reduce-only there or in the journal) for at least this amount
     plus every other short pledged against it (journal INTENT or DUPLICATE records), after subtracting the reduce-only SELLs of the wing
     instrument journalled since; when the transport reports the live position (transport.position), its net long must cover the same.
     And the structure's worst loss, strike width x amount + both legs' maximum fees (the credit is ignored, so this is an upper bound),
     is <= max_structure_loss_usd. Arming and the proof gate never lift this block.
     submit_vertical() buys the wing first and sends the short only after the wing is placed; the short still needs the wing filled.

Reductions (reduce_only=True, or risk_action "HALT" / "FLATTEN", which force reduce_only on the venue order) skip 1-7; their limit, if
any, is moved onto the tick toward a fill (SELL down, BUY up); without one they go as market orders. Refused only when malformed.

Idempotency ("lookup first, never blindly resend"): label = cloid = "apx" + sha256(account|strategy|cycle|instrument|tag|side|O or R)[:29]
(32 characters; Deribit labels allow 64 of [A-Za-z0-9_-]). Before any send the journal is read and the venue asked for the label (open
orders and history); found: DUPLICATE, nothing sent. The intent is journalled BEFORE the send.

State per label: none -> REJECT | INTENT -> ACK(accepted) | ACK(not accepted) | SEND_ERROR; any -> DUPLICATE.
  crash / disconnect  INTENT without ACK: the next pass in the same cycle asks the venue first and resends only after resend_quiet_ms with
                      no venue record. ACK(accepted) but no venue record: openings refuse (RECONCILE_REQUIRED).
  partial fill        a resting limit may fill in part; the wing's FILLED amount, not its order amount, is what covers a short.
  stale book          a stale or missing mark refuses openings.
  wing pledges        a short's pledge on its wing is released only if the venue refused that short; closing a short does not free the
                      wing within this journal (conservative). A journal that does not verify refuses every opening.
  FLATTEN             flatten() buys shorts back before selling longs, and keeps a wing (DEFERRED) until the venue confirms its short's
                      buy-back FILLED in full, so a refused, partial or resting buy-back never uncovers a short. A single reduce-only
                      order sent through submit() is never held back.
UNVERIFIED (confirm with public/get_instruments before arming): the BTC / ETH amount steps and minimums below, the price tick (Deribit
publishes tick_size_steps per instrument), and the day-without-leading-zero instrument name format (BTC-5JAN27-100000-P).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from datetime import time as _dtime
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

# ===================================================================================================== Deribit options rail

FLAG_ENV = "APEX_DERIBIT_LIVE_ARMED"
VENUE = "deribit"
JOURNAL_SCHEMA = "apex.live.deribit_options_exec.journal.v1"
OPTION_TYPES = ("C", "P")
MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
EXPIRY_TIME_UTC = _dtime(8, 0, tzinfo=timezone.utc)      # Deribit options expire at 08:00 UTC on the expiry date
FEE_RATE_UNDERLYING = Decimal("0.0003")                  # 3 bp of the underlying a contract (venue_profiles.py deribit, verified)
FEE_CAP_OF_PREMIUM = Decimal("0.125")                    # capped at 12.5 % of the option's premium
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_CURRENCY_RE = re.compile(r"^[A-Z]{2,10}$")


@dataclass(frozen=True)
class CurrencySpec:
    currency: str
    amount_step: Decimal
    min_amount: Decimal
    max_amount: Decimal          # this rail's opening cap per order, in contracts
    price_tick: Decimal          # finest premium tick in the coin
    tick_size_steps: Tuple[Tuple[Decimal, Decimal], ...] = ()   # (above_price, tick_size), ascending


DEFAULT_CURRENCIES: Dict[str, CurrencySpec] = {
    "BTC": CurrencySpec("BTC", Decimal("0.1"), Decimal("0.1"), Decimal("5"), Decimal("0.0001"),
                        ((Decimal("0.005"), Decimal("0.0005")),)),
    "ETH": CurrencySpec("ETH", Decimal("1"), Decimal("1"), Decimal("50"), Decimal("0.0001"),
                        ((Decimal("0.005"), Decimal("0.0005")),)),
}


def tick_for_price(price: Decimal, spec: CurrencySpec) -> Decimal:
    """Deribit tiered premium tick: price_tick below above_price, step_tick at >= above_price."""
    tick = spec.price_tick
    for above, step_tick in spec.tick_size_steps:
        if price >= above:
            tick = step_tick
    return tick


def round_option_price(price: Decimal, spec: CurrencySpec, *, down: bool) -> Decimal:
    """Round price onto spec's tiered tick grid (converging across step boundaries)."""
    out = price
    for _ in range(8):
        tick = tick_for_price(out, spec)
        nxt = floor_to_step(out, tick) if down else ceil_to_step(out, tick)
        if nxt == out:
            return out
        out = nxt
    raise RailInputError("price grid unstable")


@dataclass(frozen=True)
class OptionLeg:
    currency: str
    expiry: date
    strike: Any
    option_type: str             # "C" or "P"


@dataclass(frozen=True)
class OptionPosition:
    leg: OptionLeg
    side: str                    # the position's side: BUY (long) or SELL (short)
    amount: Any


DEFERRED = "DEFERRED"            # flatten(): a wing close held back because the short it covers did not close


@dataclass(frozen=True)
class OptionOrder:
    leg: OptionLeg
    side: str
    amount: Any
    cycle: str
    limit_price: Any = None
    tag: str = "main"
    strategy_id: str = "apex"
    mark_price: Any = None
    mark_iv: Any = None
    underlying_price_usd: Any = None
    quote_recv_ms: Optional[int] = None
    reduce_only: bool = False
    risk_action: Optional[str] = None
    wing: Optional[OptionLeg] = None
    defined_risk_wing_id: Optional[str] = None


def instrument_name(leg: OptionLeg) -> str:
    """BTC-27DEC26-100000-P. Raises RailInputError for a leg that is not a valid inverse option."""
    cur = leg.currency
    if not (isinstance(cur, str) and _CURRENCY_RE.fullmatch(cur)):
        raise RailInputError("currency")
    d = leg.expiry
    if not isinstance(d, date):
        raise RailInputError("expiry")
    if isinstance(d, datetime):
        d = d.date()
    strike = dec(leg.strike, "strike")
    if strike <= 0 or strike != strike.to_integral_value():
        raise RailInputError("strike")
    if leg.option_type not in OPTION_TYPES:
        raise RailInputError("option_type")
    return f"{cur}-{d.day}{MONTHS[d.month - 1]}{d.year % 100:02d}-{int(strike)}-{leg.option_type}"


def expiry_ms(d: date) -> int:
    if isinstance(d, datetime):
        d = d.date()
    return (datetime.combine(d, EXPIRY_TIME_UTC) - _EPOCH) // timedelta(milliseconds=1)


_NOT_DONE_STATUSES = ("open", "untriggered", "rejected", "cancelled", "canceled", "expired")


def structure_key(leg: Any) -> Tuple[Any, Any, Any]:
    """(currency, expiry date, type): legs that can cover each other. A datetime expiry is taken as its date."""
    exp = getattr(leg, "expiry", None)
    if isinstance(exp, datetime):
        exp = exp.date()
    return getattr(leg, "currency", None), exp, getattr(leg, "option_type", None)


def closed_in_full(res: ExecResult) -> bool:
    """A close the venue confirms done: NOTHING_TO_REDUCE, or ACCEPTED / DUPLICATE with filled_amount >= the close amount in a state
    that is neither working (open, untriggered) nor dead. Anything else, a missing fill included, is not confirmed."""
    if res.status == NOTHING_TO_REDUCE:
        return True
    if res.status not in (ACCEPTED, DUPLICATE):
        return False
    v = res.venue or {}
    if str(v.get("status", v.get("order_state", ""))).strip().lower() in _NOT_DONE_STATUSES:
        return False
    try:
        return dec(v.get("filled_amount"), "filled_amount") >= dec(res.payload.get("amount"), "amount")
    except RailInputError:
        return False


def leg_fee_coin(price: Decimal, amount: Decimal) -> Decimal:
    """One leg's fee in the coin: min(3 bp x amount, 12.5 % x premium x amount)."""
    return min(_CTX.multiply(FEE_RATE_UNDERLYING, amount), _CTX.multiply(_CTX.multiply(FEE_CAP_OF_PREMIUM, price), amount))


class DeribitOptionsRail(_RailBase):
    FLAG_ENV = FLAG_ENV
    SCHEMA = JOURNAL_SCHEMA

    def __init__(self, journal_path: Union[str, Path], *, account_tag: str = "drb",
                 currencies: Optional[Mapping[str, CurrencySpec]] = None, max_quote_age_ms: int = 3_000,
                 max_premium_usd: Any = Decimal("1000"), max_structure_loss_usd: Any = Decimal("1000"),
                 max_limit_vs_mark: Any = Decimal("0.20"), max_iv: Any = Decimal("5"), min_time_to_expiry_s: int = 3_600,
                 max_days_to_expiry: int = 400, **kw: Any) -> None:
        super().__init__(journal_path, **kw)
        self.account_tag = account_tag
        self.currencies = dict(currencies if currencies is not None else DEFAULT_CURRENCIES)
        self.max_quote_age_ms = int(max_quote_age_ms)
        self.max_premium_usd = dec(max_premium_usd, "max_premium_usd")
        self.max_structure_loss_usd = dec(max_structure_loss_usd, "max_structure_loss_usd")
        self.max_limit_vs_mark = dec(max_limit_vs_mark, "max_limit_vs_mark")
        self.max_iv = dec(max_iv, "max_iv")
        self.min_time_to_expiry_ms = int(min_time_to_expiry_s) * 1000
        self.max_time_to_expiry_ms = int(max_days_to_expiry) * 86_400_000

    def cloid(self, order: OptionOrder) -> str:
        kind = "R" if is_reducing(order.reduce_only, order.risk_action) else "O"
        return make_cloid(("deribit", self.account_tag, order.strategy_id, order.cycle, instrument_name(order.leg), order.tag,
                           order.side, kind), 29)

    def _submit(self, order: OptionOrder) -> ExecResult:
        reducing = is_reducing(order.reduce_only, order.risk_action)
        reasons, name, amount = self._structural(order)
        if reasons:
            return self._reject("", reasons, reducing=reducing)
        cloid = self.cloid(order)
        spec = self.currencies.get(order.leg.currency)
        if reducing:
            return self._reduce(order, name, spec, amount, cloid)
        reasons, payload, identity = self._evaluate_open(order, name, spec, amount, cloid)
        if not reasons and order.side == "SELL":
            reasons = self._wing_held(order, payload, cloid)
        if reasons:
            return self._reject(cloid, reasons, payload)
        return self._dispatch(cloid, payload, identity, reducing=False)

    def flatten(self, positions: Sequence[OptionPosition], cycle: str, strategy_id: str = "apex") -> List[ExecResult]:
        """FLATTEN: HALT (no new risk), then reduce-only market closes, SHORTS FIRST (buy back), long legs after. Never blocked by
        arming, proof or quotes. Closing a wing while its short is open would leave the short naked, so a long close is DEFERRED
        (not sent) while a short of the same currency, expiry and type is not CONFIRMED closed (closed_in_full): a refused, partial
        or still-resting buy-back keeps the wing. The next FLATTEN pass in the same cycle reuses the same ids, asks the venue first,
        and sells the wing once the buy-back shows filled."""
        with self._lock:
            self.halt()
            shorts = [p for p in positions if p.side == "SELL"]
            longs = [p for p in positions if p.side != "SELL"]
            uncovered = set()
            out: List[ExecResult] = []
            for p in shorts + longs:
                key = structure_key(p.leg)
                if p.side != "SELL" and key in uncovered:
                    out.append(ExecResult(DEFERRED, "", ("SHORT_STILL_OPEN_WING_KEPT",), True))
                    continue
                close = "BUY" if p.side == "SELL" else "SELL" if p.side == "BUY" else p.side
                res = self.submit(OptionOrder(leg=p.leg, side=close, amount=p.amount, cycle=cycle, tag="flatten",
                                              strategy_id=strategy_id, reduce_only=True, risk_action="FLATTEN"))
                if p.side == "SELL" and not closed_in_full(res):
                    uncovered.add(key)
                out.append(res)
            return out

    def submit_vertical(self, wing_order: OptionOrder, short_order: OptionOrder) -> Tuple[ExecResult, ExecResult]:
        """A defined-risk vertical: the short leg is checked in full first (all but "wing filled"), then the protective wing is bought,
        then the short is submitted; it still goes only once the venue shows the wing filled (else WING_NOT_HELD: retry next pass).
        The whole pair runs under the journal's lock, so no other thread can pledge the wing in between."""
        with self._lock:
            problems: List[str] = []
            try:
                wreasons, _wname, wamount = self._structural(wing_order)
                sreasons, sname, samount = self._structural(short_order)
                problems += wreasons + sreasons
                if not problems:
                    if wing_order.side != "BUY" or short_order.side != "SELL" \
                            or is_reducing(wing_order.reduce_only, wing_order.risk_action) \
                            or is_reducing(short_order.reduce_only, short_order.risk_action):
                        problems.append("VERTICAL_SIDES_INVALID")
                    elif short_order.wing != wing_order.leg or short_order.defined_risk_wing_id != self.cloid(wing_order):
                        problems.append("VERTICAL_WING_NOT_LINKED")
                    elif wamount < samount:
                        problems.append("WING_UNDERSIZED")
                if not problems:
                    scloid = self.cloid(short_order)
                    problems, _p, _i = self._evaluate_open(short_order, sname, self.currencies.get(short_order.leg.currency), samount,
                                                           scloid)
            except RailInputError:
                problems = ["NUMBER_OUT_OF_RANGE"]
            if problems:
                rej = self._reject("", problems)
                return rej, rej
            wing_res = self.submit(wing_order)
            if wing_res.status not in (ACCEPTED, DUPLICATE):
                return wing_res, ExecResult(REJECTED, "", ("WING_NOT_PLACED",))
            return wing_res, self.submit(short_order)

    def _structural(self, order: OptionOrder) -> Tuple[List[str], str, Optional[Decimal]]:
        reasons: List[str] = []
        name = ""
        if order.risk_action is not None and order.risk_action not in RISK_ACTIONS:
            reasons.append("RISK_ACTION_INVALID")
        if order.side not in SIDES:
            reasons.append("SIDE_INVALID")
        if not (label_ok(order.cycle) and label_ok(order.tag) and label_ok(order.strategy_id)):
            reasons.append("LABEL_INVALID")
        if not isinstance(order.leg, OptionLeg):
            reasons.append("INSTRUMENT_INVALID")
        else:
            try:
                name = instrument_name(order.leg)
            except RailInputError:
                reasons.append("INSTRUMENT_INVALID")
        amount = _num(order.amount, "AMOUNT", reasons)
        if amount is not None and amount <= 0:
            reasons.append("AMOUNT_NOT_POSITIVE")
        return reasons, name, amount

    def _reduce(self, order: OptionOrder, name: str, spec: Optional[CurrencySpec], amount: Decimal, cloid: str) -> ExecResult:
        amt = floor_to_step(amount, spec.amount_step) if spec is not None else amount
        if amt <= 0:
            return ExecResult(NOTHING_TO_REDUCE, cloid, ("BELOW_AMOUNT_STEP",), True)
        price = None
        if order.limit_price is not None:
            rs: List[str] = []
            p = _num(order.limit_price, "LIMIT_PRICE", rs)
            if p is None or p <= 0:
                return self._reject(cloid, rs or ["LIMIT_PRICE_NOT_POSITIVE"], reducing=True)
            price = p
            if spec is not None:                                       # toward a fill: getting out must always be possible
                price = round_option_price(p, spec, down=(order.side == "SELL"))
                if price <= 0:
                    price = spec.price_tick
        payload = {"venue": VENUE, "method": "private/buy" if order.side == "BUY" else "private/sell", "instrument_name": name,
                   "side": order.side, "amount": amt, "type": "limit" if price is not None else "market", "price": price,
                   "label": cloid, "cloid": cloid, "reduce_only": True, "risk_action": order.risk_action, "wing_id": None}
        identity = {"instrument_name": name, "side": order.side, "amount": amt, "reduce_only": True}
        return self._dispatch(cloid, payload, identity, reducing=True)

    def _evaluate_open(self, order: OptionOrder, name: str, spec: Optional[CurrencySpec], amount: Decimal,
                       cloid: str) -> Tuple[List[str], Dict[str, Any], Dict[str, Any]]:
        """Every opening check except "the wing is filled at the venue"."""
        reasons = self.entry_gates()
        buy = order.side == "BUY"
        amt: Optional[Decimal] = None
        if spec is None:
            reasons.append("CURRENCY_NOT_ALLOWLISTED")
        else:
            amt = floor_to_step(amount, spec.amount_step)              # ROUND_DOWN: never rounds risk up
            if amt < spec.min_amount:
                reasons.append("BELOW_MIN_AMOUNT")
            elif amt > spec.max_amount:
                reasons.append("ABOVE_MAX_AMOUNT")
        now = self._now_ms()
        to_expiry = expiry_ms(order.leg.expiry) - now
        if to_expiry < self.min_time_to_expiry_ms:
            reasons.append("EXPIRY_TOO_NEAR")
        elif to_expiry > self.max_time_to_expiry_ms:
            reasons.append("EXPIRY_TOO_FAR")
        limit = _num(order.limit_price, "LIMIT_PRICE", reasons)
        mark = _num(order.mark_price, "MARK_PRICE", reasons)
        iv = _num(order.mark_iv, "MARK_IV", reasons)
        und = _num(order.underlying_price_usd, "UNDERLYING_PRICE", reasons)
        qr = order.quote_recv_ms
        if type(qr) is not int:
            reasons.append("QUOTE_TIME_MISSING")
        elif now - qr > self.max_quote_age_ms:
            reasons.append("QUOTE_STALE")
        elif now - qr < -CLOCK_SLACK_MS:
            reasons.append("QUOTE_CLOCK")
        if mark is not None and mark <= 0:
            reasons.append("MARK_NOT_POSITIVE")
            mark = None
        if iv is not None and not (Decimal(0) < iv <= self.max_iv):
            reasons.append("IV_INVALID")
        if und is not None and und <= 0:
            reasons.append("UNDERLYING_NOT_POSITIVE")
            und = None
        price: Optional[Decimal] = None
        if limit is not None:
            if limit <= 0:
                reasons.append("LIMIT_PRICE_NOT_POSITIVE")
            elif spec is not None:                                     # conservative: pay less, receive more
                price = round_option_price(limit, spec, down=buy)
                if price <= 0:
                    reasons.append("LIMIT_PRICE_BELOW_TICK")
                    price = None
        if price is not None and mark is not None:
            band = _CTX.multiply(mark, self.max_limit_vs_mark)
            if (buy and price > _CTX.add(mark, band)) or (not buy and price < _CTX.subtract(mark, band)):
                reasons.append("LIMIT_THROUGH_MARK")
        wing_name: Optional[str] = None
        if buy:
            if price is not None and amt is not None and und is not None:
                cost = _CTX.multiply(_CTX.add(_CTX.multiply(price, amt), leg_fee_coin(price, amt)), und)
                if cost > self.max_premium_usd:
                    reasons.append("PREMIUM_ABOVE_CAP")
        else:
            wreasons, wing_name = self._short_structure(order, amt, und)
            reasons += wreasons
        payload = {"venue": VENUE, "method": "private/buy" if buy else "private/sell", "instrument_name": name, "side": order.side,
                   "amount": amt, "type": "limit", "price": price, "label": cloid, "cloid": cloid, "reduce_only": False,
                   "risk_action": None, "wing_id": None if buy else order.defined_risk_wing_id, "wing_instrument": wing_name}
        identity = {"instrument_name": name, "side": order.side, "amount": amt, "reduce_only": False,
                    "wing_id": None if buy else order.defined_risk_wing_id}
        return reasons, payload, identity

    def _short_structure(self, order: OptionOrder, amt: Optional[Decimal], und: Optional[Decimal]) -> Tuple[List[str], Optional[str]]:
        """The naked-short block, static half: a protective long wing must be named and must make the structure defined-risk, and the
        structure's worst loss must fit the cap."""
        wing, wid = order.wing, order.defined_risk_wing_id
        if not isinstance(wing, OptionLeg) or not label_ok(wid):
            return ["NAKED_SHORT_BLOCKED"], None
        try:
            wing_name = instrument_name(wing)
        except RailInputError:
            return ["NAKED_SHORT_BLOCKED", "WING_INVALID"], None
        leg = order.leg
        reasons: List[str] = []
        if wing.currency != leg.currency or expiry_ms(wing.expiry) != expiry_ms(leg.expiry) or wing.option_type != leg.option_type:
            reasons.append("WING_MISMATCH")
        k_short, k_wing = dec(leg.strike, "strike"), dec(wing.strike, "strike")
        if not (k_wing < k_short if leg.option_type == "P" else k_wing > k_short):
            reasons.append("WING_NOT_PROTECTIVE")
        if reasons:
            return ["NAKED_SHORT_BLOCKED"] + reasons, wing_name
        if amt is not None and und is not None:
            width = abs(_CTX.subtract(k_short, k_wing))
            fees_usd = _CTX.multiply(_CTX.multiply(Decimal(2), _CTX.multiply(FEE_RATE_UNDERLYING, amt)), und)
            if _CTX.add(_CTX.multiply(width, amt), fees_usd) > self.max_structure_loss_usd:
                reasons.append("STRUCTURE_LOSS_ABOVE_CAP")
        return reasons, wing_name

    def _wing_held(self, order: OptionOrder, payload: Mapping[str, Any], cloid: str) -> List[str]:
        """The naked-short block, venue half. The wing order must be a BUY of the wing instrument that is not a reduce-only order (at the
        venue or in the journal: a buy-back of a short is not a long wing). Its filled amount, less the reduce-only SELLs of that
        instrument journalled since (wing closes), must cover this short plus every live pledge on the wing. When the transport can
        report the live position (transport.position(instrument) -> {"net_long_amount": ...}) the net long must cover them too; a
        position it cannot read fails closed."""
        wid, wing_name, amount = order.defined_risk_wing_id, payload.get("wing_instrument"), payload["amount"]
        try:
            rec = self.transport.lookup(wid)
        except Exception:
            return ["NAKED_SHORT_BLOCKED", "WING_LOOKUP_UNAVAILABLE"]
        if not isinstance(rec, Mapping) or rec.get("instrument_name") != wing_name \
                or str(rec.get("direction", rec.get("side", ""))).upper() != "BUY":
            return ["NAKED_SHORT_BLOCKED", "WING_NOT_HELD"]
        if str(rec.get("reduce_only", "")).strip().lower() == "true":
            return ["NAKED_SHORT_BLOCKED", "WING_IS_A_REDUCTION"]
        try:
            filled = dec(rec.get("filled_amount"), "filled_amount")
        except RailInputError:
            return ["NAKED_SHORT_BLOCKED", "WING_RECORD_INVALID"]
        try:
            book = self._wing_book(wid, wing_name, exclude_cloid=cloid)
        except JournalError as e:
            return [e.reason]
        if book["wing_is_reduction"]:
            return ["NAKED_SHORT_BLOCKED", "WING_IS_A_REDUCTION"]
        required = _CTX.add(book["pledged"], amount)
        if _CTX.subtract(filled, book["closed"]) < required:
            return ["NAKED_SHORT_BLOCKED", "WING_UNDERSIZED"]
        position = getattr(self.transport, "position", None)
        if callable(position):
            try:
                pos = position(wing_name)
            except Exception:
                return ["NAKED_SHORT_BLOCKED", "WING_POSITION_UNAVAILABLE"]
            try:
                net_long = dec(pos.get("net_long_amount") if isinstance(pos, Mapping) else None, "net_long_amount")
            except RailInputError:
                return ["NAKED_SHORT_BLOCKED", "WING_POSITION_INVALID"]
            if net_long < required:
                return ["NAKED_SHORT_BLOCKED", "WING_POSITION_TOO_SMALL"]
        return []

    def _wing_book(self, wing_id: str, wing_instrument: Optional[str], exclude_cloid: str = "") -> Dict[str, Any]:
        """What the journal says about a wing: "pledged", contracts of opening SELLs naming it (INTENT or DUPLICATE) whose last word is
        not a venue refusal; "closed", contracts of reduce-only SELLs of its instrument not refused (they shrink the long); and
        "wing_is_reduction", whether wing_id itself was journalled as a reduce-only order. Conservative: closing a short never frees
        its pledge, and every close of the instrument counts against the wing."""
        pledges: Dict[str, List[Any]] = {}
        closes: Dict[str, List[Any]] = {}
        wing_is_reduction = False
        for r in self.journal.records():
            c, ev = r.get("cloid"), r.get("event")
            d = r.get("data") or {}
            p = d.get("payload") or {}
            if ev in ("INTENT", "DUPLICATE") and c == wing_id and p.get("reduce_only") is True:
                wing_is_reduction = True
            if c == exclude_cloid:
                continue
            if ev in ("INTENT", "DUPLICATE") and p.get("side") == "SELL":
                if p.get("reduce_only") is False and p.get("wing_id") == wing_id:
                    pledges[c] = [dec(p.get("amount"), "amount"), True]
                elif p.get("reduce_only") is True and wing_instrument is not None and p.get("instrument_name") == wing_instrument:
                    closes[c] = [dec(p.get("amount"), "amount"), True]
            elif ev == "ACK":
                for book in (pledges, closes):
                    if c in book:
                        book[c][1] = d.get("accepted") is True

        def live(book: Dict[str, List[Any]]) -> Decimal:
            total = Decimal(0)
            for amount, still in book.values():
                if still:
                    total = _CTX.add(total, amount)
            return total

        return {"pledged": live(pledges), "closed": live(closes), "wing_is_reduction": wing_is_reduction}

    def pledged(self, wing_id: str, exclude_cloid: str = "") -> Decimal:
        """Contracts of shorts already journalled against wing_id whose last word is not a venue refusal."""
        with self._lock:
            return self._wing_book(wing_id, None, exclude_cloid)["pledged"]
