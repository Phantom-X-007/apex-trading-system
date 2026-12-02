"""Wave 51-3 (Lane B): on-chain DeFi yield and active CLMM LP live rail. DISARMED BY DEFAULT.

Covers Pendle PT/YT, Aave v3 / Morpho Blue / HyperLend collateral rotation and loops, HLP vault deposits and delta-hedged
active CLMM LP (Meteora DLMM on Solana, HyperSwap v3 on HyperEVM). The rail decides and journals; it never signs and never
talks to an RPC. A pluggable transport does any sending, and the default transport is a no-op that broadcasts nothing.
Nothing in the live entry points imports this module today: wiring a real transport into an entry point is its own
owner-reviewed Lane B change (and flips LIVE_ORDER_CAPABLE, which tests/test_live_reachability.py then checks).

State transitions of one request:
    RECEIVED -> classified OPEN (DEPOSIT, SUPPLY, BORROW, LOOP, ROTATE_COLLATERAL, BUY_PT, BUY_YT, ADD_LIQUIDITY,
                REBALANCE_RANGE) or REDUCE (REPAY, WITHDRAW, DELEVERAGE, HALT/GLOBAL_HALT, FLATTEN)
    OPEN:   gates (armed, halt, journal, protocol, address, action, amount, owner cap, slippage, deadline, telemetry age,
            health factor, perp hedge, ticks, LP EV). Any failure -> REJECTED (journaled best effort, nothing sent).
            All pass -> cloid lookup -> DUPLICATE_LOOKUP_REQUIRED (nothing sent)
                     | INTENT journaled write-ahead (a failed write rejects) -> transport -> RESULT journaled
    REDUCE: no entry gate applies. cloid lookup (HALT/FLATTEN skip it: re-sending them is always safe)
            -> INTENT journaled (a failed write never stops it) -> transport -> RESULT journaled

Invariants:
    I1  nothing opens unless APEX_DEFI_CLMM_LIVE_ARMED == "1" exactly AND the owner configured a notional cap > 0
    I2  every money number is decimal.Decimal; float input is refused and NaN/Inf/missing fail closed
    I3  an opening lending/loop action leaves the post-action health factor >= 1.50
    I4  CLMM LP never opens without a verified perp hedge reference whose residual delta is within 5 % of the LP delta
    I5  a risk reduction is never blocked by an entry gate, GLOBAL_HALT, arming, bad telemetry or a journal failure
    I6  a cloid already in the journal is never sent again (lookup first, never blindly resend)
    I7  the journal is hash-chained and never written over a file it cannot verify; a tampered or unreadable journal
        blocks openings, never reductions

Failure modes:
    crash between INTENT and RESULT -> the cloid sits in the journal with no RESULT; any later send of that cloid returns
        DUPLICATE_LOOKUP_REQUIRED (reconcile on chain, then retry under a new intent_key)
    transport raises or disconnects -> RESULT TRANSPORT_ERROR with broadcast UNKNOWN; same lookup rule
    partial fill (a CLMM add filling part of the range) -> reported by the transport in RESULT; the rail never infers fills
    stale telemetry (HF, price, hedge) -> telemetry_age_s above 30 s rejects an opening
    power cut mid-write -> fsutil.write_durable leaves the old or the new journal; a damaged one falls back to its .bak
    journal edited on disk while running -> the next append sees disk != memory, marks TAMPERED and refuses to write

Clock: the journal stamps pc_utc_ms (this PC's clock) only. Exchange and block times travel inside payloads, labelled.
The journal is single-writer per path (one rail instance per file).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from ..fsutil import CorruptFile, read_json_safe, write_durable

# Not reachable from any live entry point and the default transport is a no-op (see module docstring).
LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "DISARMED_LIVE_RAIL"

RAIL_ID = "defi_yield_clmm_exec/1"
ARM_ENV = "APEX_DEFI_CLMM_LIVE_ARMED"

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_GLOBAL_HALT_PATH = ROOT / "state" / "paper" / "GLOBAL_HALT"   # same flag apex/app/kill_status.py probes

# ------------------------------------------------------------------------------------------------------------- policy
MAX_SLIPPAGE_BP = Decimal("50")
MIN_POST_HF = Decimal("1.50")
MAX_RESIDUAL_DELTA_FRAC = Decimal("0.05")
MAX_DEADLINE_S = Decimal("3600")
MAX_TELEMETRY_AGE_S = Decimal("30")
EMERGENCY_DEADLINE_S = Decimal("120")       # used only when a reduction arrives without a usable deadline
UNIV3_MIN_TICK = -887272                    # Uniswap v3 TickMath bounds (HyperSwap v3 is a v3 fork)
UNIV3_MAX_TICK = 887272

ALLOWED_PROTOCOLS: frozenset = frozenset({
    "pendle", "aave_v3", "morpho_blue", "hyperlend", "hlp_vault", "meteora_dlmm", "hyperswap_v3",
})
LENDING_PROTOCOLS: frozenset = frozenset({"aave_v3", "morpho_blue", "hyperlend"})
CLMM_PROTOCOLS: frozenset = frozenset({"meteora_dlmm", "hyperswap_v3"})
SOLANA_PROTOCOLS: frozenset = frozenset({"meteora_dlmm"})

LENDING_OPEN_ACTIONS: frozenset = frozenset({"SUPPLY", "DEPOSIT", "BORROW", "LOOP", "ROTATE_COLLATERAL"})
CLMM_OPEN_ACTIONS: frozenset = frozenset({"ADD_LIQUIDITY", "REBALANCE_RANGE"})
PROTOCOL_OPEN_ACTIONS: Mapping[str, frozenset] = {
    "pendle": frozenset({"BUY_PT", "BUY_YT", "DEPOSIT"}),
    "aave_v3": LENDING_OPEN_ACTIONS,
    "morpho_blue": LENDING_OPEN_ACTIONS,
    "hyperlend": LENDING_OPEN_ACTIONS,
    "hlp_vault": frozenset({"DEPOSIT"}),
    "meteora_dlmm": CLMM_OPEN_ACTIONS,
    "hyperswap_v3": CLMM_OPEN_ACTIONS,
}
OPEN_ACTIONS: frozenset = frozenset().union(*PROTOCOL_OPEN_ACTIONS.values())
HF_ACTIONS: frozenset = frozenset({"BORROW", "LOOP"})          # need an HF check on any protocol
NO_DEBT_OK_ACTIONS: frozenset = frozenset({"SUPPLY", "DEPOSIT", "ROTATE_COLLATERAL"})
RISK_REDUCING_ACTIONS: frozenset = frozenset({"REPAY", "WITHDRAW", "DELEVERAGE", "HALT", "FLATTEN"})
ACTION_ALIASES: Mapping[str, str] = {"GLOBAL_HALT": "HALT"}
RAIL_WIDE_ACTIONS: frozenset = frozenset({"HALT", "FLATTEN"})  # always re-sendable, no protocol needed

EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
EVM_ZERO_ADDRESS = "0x" + "0" * 40
SOLANA_ADDRESS_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
REF_RE = re.compile(r"^[A-Za-z0-9:_.\-]{1,128}$")


# ------------------------------------------------------------------------------------------------- shared primitives
class FieldError(ValueError):
    """A request field is missing, malformed, a float, or not finite. The message is a stable reason code."""


def to_decimal(value: Any, name: str) -> Decimal:
    """Exact Decimal from Decimal, int or a numeric string. Float, bool, None, NaN and Inf are refused (fail closed)."""
    if value is None:
        raise FieldError(f"{name}:MISSING")
    if isinstance(value, bool):
        raise FieldError(f"{name}:BOOL_REFUSED")
    if isinstance(value, float):
        raise FieldError(f"{name}:FLOAT_REFUSED")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, str):
        s = value.strip()
        if not s or len(s) > 64:
            raise FieldError(f"{name}:BAD_STRING")
        try:
            d = Decimal(s)
        except InvalidOperation:
            raise FieldError(f"{name}:NOT_A_NUMBER") from None
    else:
        raise FieldError(f"{name}:BAD_TYPE")
    if not d.is_finite():
        raise FieldError(f"{name}:NON_FINITE")
    return d


def to_int(value: Any, name: str) -> int:
    """An exact integer (ticks, block numbers, gate counts). bool and float are refused; '12' and Decimal('12') pass."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    d = to_decimal(value, name)
    if d != d.to_integral_value():
        raise FieldError(f"{name}:NOT_INTEGRAL")
    return int(d)


def check_ref(value: Any, name: str) -> str:
    if not isinstance(value, str) or not REF_RE.match(value):
        raise FieldError(f"{name}:BAD_REF")
    return value


def arm_flag_on(env_name: str, env: Optional[Mapping[str, str]] = None) -> bool:
    """True only when the env flag is exactly "1". Missing, empty, "true", "yes" and anything else stay disarmed."""
    src = os.environ if env is None else env
    raw = src.get(env_name, "0")
    return isinstance(raw, str) and raw.strip() == "1"


def global_halt_active(path: Optional[Path]) -> Tuple[bool, str]:
    """The kill-switch flag: present (any type, symlinks included) means halted. A probe error also means halted."""
    if path is None:
        return False, "NO_HALT_PATH"
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return False, "ABSENT"
    except OSError:
        return True, "GLOBAL_HALT_PROBE_ERROR"
    return True, "GLOBAL_HALT_FLAG_PRESENT"


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def jsonable(obj: Any) -> Any:
    """Decimal -> str, tuples -> lists. Floats never enter the journal (they would not round-trip exactly)."""
    if isinstance(obj, Decimal):
        return str(obj)
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        raise TypeError("float refused in journal payload")
    if isinstance(obj, Mapping):
        return {str(k): jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, frozenset, set)):
        items = [jsonable(v) for v in obj]
        return sorted(items, key=canonical_json) if isinstance(obj, (set, frozenset)) else items
    raise TypeError(f"unsupported journal value: {type(obj).__name__}")


def deterministic_id(prefix: str, identity: Mapping[str, Any]) -> str:
    """prefix + 32 hex chars of sha256 over the canonical identity: same intent, same id, before anything is sent."""
    return prefix + hashlib.sha256(canonical_json(jsonable(identity)).encode("utf-8")).hexdigest()[:32]


def pc_utc_ms() -> int:
    return time.time_ns() // 1_000_000


# ------------------------------------------------------------------------------------------------ hash-chained journal
GENESIS_HASH = "GENESIS"
JOURNAL_VERSION = 1
SEND_KINDS: frozenset = frozenset({"INTENT", "RESULT"})


class JournalError(RuntimeError):
    """The journal refused a write (TAMPERED / UNREADABLE / disk error). The message is a stable reason code."""


def _entry_hash(prev_hash: str, body: Mapping[str, Any]) -> str:
    return hashlib.sha256((prev_hash + "|" + canonical_json(body)).encode("utf-8")).hexdigest()


def verify_chain(entries: Any) -> Tuple[bool, Optional[int], str]:
    """(ok, first bad seq, reason). Each entry hashes its own body plus the previous hash, from GENESIS."""
    if not isinstance(entries, list):
        return False, None, "ENTRIES_NOT_LIST"
    prev = GENESIS_HASH
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            return False, i, "ENTRY_NOT_OBJECT"
        seq = e.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq != i:
            return False, i, "SEQ_GAP"
        if e.get("prev_hash") != prev:
            return False, i, "PREV_HASH_MISMATCH"
        body = {k: v for k, v in e.items() if k != "hash"}
        try:
            want = _entry_hash(prev, body)
        except (TypeError, ValueError):
            return False, i, "ENTRY_NOT_CANONICAL"
        if e.get("hash") != want:
            return False, i, "HASH_MISMATCH"
        prev = want
    return True, None, "OK"


def verify_journal_file(path: Path) -> Tuple[bool, Optional[int], str]:
    """Verify a journal on disk from GENESIS. An absent file is an empty, valid journal; an unreadable one is not."""
    p = Path(path)
    if not p.exists():
        return True, None, "ABSENT"
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, None, "UNREADABLE"
    if not isinstance(doc, dict):
        return False, None, "NOT_A_JOURNAL"
    return verify_chain(doc.get("entries"))


class HashChainJournal:
    """Append-only, hash-chained audit journal: one JSON document rewritten atomically by fsutil.write_durable.

    state is OK, TAMPERED (the chain does not verify, or disk changed under us) or UNREADABLE (neither the file nor its
    .bak parses). In TAMPERED and UNREADABLE the journal never writes, so the evidence on disk is kept as found."""

    def __init__(self, path: Path, *, clock_ms: Optional[Callable[[], int]] = None,
                 notify: Optional[Callable[[str], object]] = None) -> None:
        self.path = Path(path)
        self._clock_ms = clock_ms or pc_utc_ms
        self._notify = notify
        self._lock = threading.Lock()
        self._entries: List[dict] = []
        self.state = "OK"
        self.detail = ""
        self._load()

    def _read_doc(self) -> Tuple[str, Any]:
        status: Dict[str, str] = {}
        try:
            doc = read_json_safe(self.path, default=None, strict=True, notify=self._notify, status=status)
        except (CorruptFile, OSError):
            return "UNREADABLE", None
        return status.get("source", "main"), doc

    def _load(self) -> None:
        source, doc = self._read_doc()
        if source == "UNREADABLE":
            self.state, self.detail = "UNREADABLE", "JOURNAL_UNREADABLE"
            return
        if doc is None:
            self._entries, self.state, self.detail = [], "OK", "NEW"
            return
        entries = doc.get("entries") if isinstance(doc, dict) else None
        ok, bad, why = verify_chain(entries)
        if not ok:
            self.state, self.detail = "TAMPERED", f"{why}@{bad}"
            self._entries = [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
            return
        self._entries = list(entries)
        self.detail = "RECOVERED_FROM_BAK" if source == "bak" else "OK"

    @property
    def entries(self) -> Tuple[dict, ...]:
        with self._lock:
            return tuple(dict(e) for e in self._entries)

    def lookup(self, ref: str, kinds: frozenset = SEND_KINDS) -> List[dict]:
        with self._lock:
            return [dict(e) for e in self._entries if e.get("ref") == ref and e.get("kind") in kinds]

    def _disk_matches_memory(self) -> bool:
        source, doc = self._read_doc()
        if source == "UNREADABLE":
            return False
        disk = doc.get("entries") if isinstance(doc, dict) else ([] if doc is None else None)
        if not isinstance(disk, list) or len(disk) != len(self._entries):
            return False
        if not disk:
            return True
        return isinstance(disk[-1], dict) and disk[-1].get("hash") == self._entries[-1].get("hash") \
            and verify_chain(disk)[0]

    def append(self, kind: str, ref: str, payload: Mapping[str, Any]) -> dict:
        with self._lock:
            if self.state != "OK":
                raise JournalError(f"JOURNAL_{self.state}")
            if not self._disk_matches_memory():
                self.state, self.detail = "TAMPERED", "DISK_CHANGED_UNDER_WRITER"
                raise JournalError("JOURNAL_TAMPERED")
            prev = self._entries[-1]["hash"] if self._entries else GENESIS_HASH
            body = {
                "v": JOURNAL_VERSION,
                "seq": len(self._entries),
                "pc_utc_ms": int(self._clock_ms()),
                "kind": str(kind),
                "ref": str(ref),
                "payload": jsonable(payload),
                "prev_hash": prev,
            }
            entry = dict(body, hash=_entry_hash(prev, body))
            new_entries = self._entries + [entry]
            try:
                write_durable(self.path, {"journal": "apex-hash-chain", "v": JOURNAL_VERSION, "entries": new_entries},
                              indent=None)
            except OSError as exc:
                raise JournalError(f"JOURNAL_WRITE_FAILED:{type(exc).__name__}") from None
            self._entries = new_entries
            return dict(entry)

    def verify(self) -> Tuple[bool, Optional[int], str]:
        """Re-verify what is on disk right now (catches edits made after load)."""
        return verify_journal_file(self.path)


# -------------------------------------------------------------------------------------------------------- transport
class DisarmedNoopTransport:
    """Default transport: records what it was handed in memory and broadcasts nothing. Holds no key, opens no socket."""

    name = "disarmed_noop"

    def __init__(self) -> None:
        self.calls: List[dict] = []

    def submit(self, intent: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls.append(dict(intent))
        return {"status": "NOOP_DISARMED_TRANSPORT", "broadcast": False, "transport": self.name}


def call_transport(transport: Any, intent: Mapping[str, Any]) -> Dict[str, Any]:
    """Hand an intent over. Exceptions and malformed replies become an UNKNOWN-broadcast result, never a crash.
    Only the exception type is kept: a transport's message could carry an endpoint or a credential."""
    try:
        res = transport.submit(dict(intent))
    except Exception as exc:  # noqa: BLE001 - any transport failure must surface as a journaled UNKNOWN, not a crash
        return {"status": "TRANSPORT_ERROR", "broadcast": "UNKNOWN", "error": type(exc).__name__}
    if not isinstance(res, Mapping) or not isinstance(res.get("status"), str):
        return {"status": "TRANSPORT_BAD_RESPONSE", "broadcast": "UNKNOWN"}
    out: Dict[str, Any] = {}
    for k, v in res.items():
        try:
            out[str(k)] = jsonable(v)
        except TypeError:
            out[str(k)] = repr(v)[:200]
    return out


# ---------------------------------------------------------------------------------------------------------- decision
@dataclass(frozen=True)
class RailDecision:
    """allowed: the gates passed (a reduction is always allowed). verdict: REJECTED, DUPLICATE_LOOKUP_REQUIRED or
    HANDED_TO_TRANSPORT. handed_to_transport is True only when transport.submit was called."""

    allowed: bool
    verdict: str
    action: str
    cloid: str
    risk_reducing: bool
    reasons: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()
    gates: Mapping[str, bool] = field(default_factory=dict)
    intent: Mapping[str, Any] = field(default_factory=dict)
    transport_result: Mapping[str, Any] = field(default_factory=dict)
    handed_to_transport: bool = False


def _address_family(protocol: str) -> str:
    return "solana" if protocol in SOLANA_PROTOCOLS else "evm"


def valid_contract_address(protocol: str, address: Any) -> bool:
    if not isinstance(address, str):
        return False
    if _address_family(protocol) == "solana":
        return bool(SOLANA_ADDRESS_RE.match(address))
    return bool(EVM_ADDRESS_RE.match(address)) and address.lower() != EVM_ZERO_ADDRESS


def _norm_address(protocol: str, address: str) -> str:
    return address if _address_family(protocol) == "solana" else address.lower()


class DefiYieldClmmRail:
    """Owner-armed DeFi/CLMM rail. evaluate() is side-effect free; execute() journals and hands over to the transport.

    max_action_notional_usd is the owner's per-action cap; the default 0 means no opening action passes until the owner
    sets one. contract_allowlist optionally pins exact contract addresses per protocol on top of the format check."""

    def __init__(
        self,
        journal_path: Path,
        *,
        transport: Any = None,
        env: Optional[Mapping[str, str]] = None,
        halt_path: Optional[Path] = DEFAULT_GLOBAL_HALT_PATH,
        max_action_notional_usd: Any = Decimal("0"),
        contract_allowlist: Optional[Mapping[str, Any]] = None,
        clock_ms: Optional[Callable[[], int]] = None,
        notify: Optional[Callable[[str], object]] = None,
    ) -> None:
        cap = to_decimal(max_action_notional_usd, "max_action_notional_usd")
        if cap < 0:
            raise ValueError("max_action_notional_usd must be >= 0")
        self.cap_usd = cap
        self.transport = transport if transport is not None else DisarmedNoopTransport()
        self._env = env
        self.halt_path = Path(halt_path) if halt_path is not None else None
        self._clock_ms = clock_ms or pc_utc_ms
        self.journal = HashChainJournal(Path(journal_path), clock_ms=self._clock_ms, notify=notify)
        self._halt_latched = False
        self._allow: Dict[str, frozenset] = {}
        for proto, addrs in (contract_allowlist or {}).items():
            if proto not in ALLOWED_PROTOCOLS:
                raise ValueError(f"contract_allowlist names an unallowlisted protocol: {proto}")
            bad = [a for a in addrs if not valid_contract_address(proto, a)]
            if bad:
                raise ValueError(f"contract_allowlist has {len(bad)} malformed address(es) for {proto}")
            self._allow[proto] = frozenset(_norm_address(proto, a) for a in addrs)

    # -- state
    def armed(self) -> bool:
        return arm_flag_on(ARM_ENV, self._env)

    def halted(self) -> Tuple[bool, str]:
        if self._halt_latched:
            return True, "HALT_LATCHED_IN_PROCESS"
        return global_halt_active(self.halt_path)

    def clear_halt_latch(self) -> None:
        """Owner act: release the in-process HALT latch. The GLOBAL_HALT flag file, if present, still blocks openings."""
        self._halt_latched = False

    # -- classification
    @staticmethod
    def _action(req: Mapping[str, Any]) -> str:
        raw = req.get("action")
        a = raw.strip().upper() if isinstance(raw, str) else ""
        return ACTION_ALIASES.get(a, a)

    def _cloid(self, action: str, protocol: str, contract: str, intent_key: str) -> str:
        return deterministic_id("0x", {"rail": RAIL_ID, "action": action, "protocol": protocol,
                                       "contract": contract, "intent_key": intent_key})

    # -- evaluation
    def evaluate(self, req: Mapping[str, Any]) -> RailDecision:
        action = self._action(req)
        if action in RISK_REDUCING_ACTIONS:
            return self._evaluate_reduction(action, req)
        return self._evaluate_open(action, req)

    def _evaluate_reduction(self, action: str, req: Mapping[str, Any]) -> RailDecision:
        warnings: List[str] = []
        protocol = req.get("protocol").strip().lower() if isinstance(req.get("protocol"), str) else ""
        contract = req.get("contract") if isinstance(req.get("contract"), str) else ""
        if action not in RAIL_WIDE_ACTIONS:
            if protocol not in ALLOWED_PROTOCOLS:
                warnings.append("PROTOCOL_NOT_ALLOWLISTED_REDUCTION_NOT_BLOCKED")
            elif not valid_contract_address(protocol, contract):
                warnings.append("BAD_CONTRACT_ADDRESS_REDUCTION_NOT_BLOCKED")
        norm_contract = _norm_address(protocol, contract) if protocol in ALLOWED_PROTOCOLS and contract else contract
        try:
            intent_key = check_ref(req.get("intent_key"), "intent_key")
        except FieldError:
            intent_key = f"auto-{action}-{int(self._clock_ms())}"
            warnings.append("INTENT_KEY_MISSING_AUTO_ASSIGNED")

        amount: Any = "MAX"
        if action not in RAIL_WIDE_ACTIONS and req.get("amount_usd") is not None:
            try:
                amt = to_decimal(req.get("amount_usd"), "amount_usd")
                if amt > 0:
                    amount = amt
                else:
                    warnings.append("AMOUNT_NOT_POSITIVE_REDUCING_MAX")
            except FieldError as exc:
                warnings.append(f"{exc}:REDUCING_MAX")
        slippage: Any = None
        if req.get("max_slippage_bp") is not None:
            try:
                slippage = to_decimal(req.get("max_slippage_bp"), "max_slippage_bp")
                if slippage < 0:
                    slippage = None
                    warnings.append("SLIPPAGE_NEGATIVE_TRANSPORT_DEFAULT")
                elif slippage > MAX_SLIPPAGE_BP:
                    warnings.append("SLIPPAGE_ABOVE_ENTRY_CAP_REDUCTION_NOT_BLOCKED")
            except FieldError as exc:
                warnings.append(f"{exc}:TRANSPORT_DEFAULT")
        deadline = EMERGENCY_DEADLINE_S
        try:
            d = to_decimal(req.get("deadline_s"), "deadline_s")
            if Decimal("0") < d <= MAX_DEADLINE_S:
                deadline = d
            else:
                warnings.append("DEADLINE_OUT_OF_RANGE_EMERGENCY_DEFAULT")
        except FieldError:
            warnings.append("DEADLINE_UNUSABLE_EMERGENCY_DEFAULT")
        post_hf: Any = None
        if req.get("post_hf") is not None:
            try:
                post_hf = to_decimal(req.get("post_hf"), "post_hf")
                if post_hf < MIN_POST_HF:
                    warnings.append("POST_HF_BELOW_FLOOR_REDUCTION_NOT_BLOCKED")
            except FieldError:
                post_hf = None
        if self.halted()[0]:
            warnings.append("GLOBAL_HALT_ACTIVE_REDUCTION_NOT_BLOCKED")
        if not self.armed():
            warnings.append("DISARMED_REDUCTION_NOT_BLOCKED")
        if self.journal.state != "OK":
            warnings.append(f"JOURNAL_{self.journal.state}_REDUCTION_NOT_BLOCKED")

        cloid = self._cloid(action, protocol, norm_contract, intent_key)
        intent = {
            "rail": RAIL_ID, "kind": action if action in RAIL_WIDE_ACTIONS else "REDUCE", "cloid": cloid,
            "intent_key": intent_key, "action": action, "protocol": protocol, "contract": norm_contract,
            "amount_usd": amount, "max_slippage_bp": slippage, "deadline_s": deadline, "post_hf": post_hf,
            "position_id": req.get("position_id") if isinstance(req.get("position_id"), str) else None,
        }
        return RailDecision(True, "ALLOWED", action, cloid, True, (), tuple(warnings), {"risk_reduction": True},
                            jsonable(intent))

    def _evaluate_open(self, action: str, req: Mapping[str, Any]) -> RailDecision:
        reasons: List[str] = []
        gates: Dict[str, bool] = {}

        def gate(name: str, ok: bool, why: str = "") -> bool:
            gates[name] = bool(ok)
            if not ok:
                reasons.append(why or name)
            return bool(ok)

        def dec(name: str) -> Optional[Decimal]:
            try:
                return to_decimal(req.get(name), name)
            except FieldError as exc:
                reasons.append(str(exc))
                return None

        gate("armed", self.armed(), f"DISARMED:{ARM_ENV}!=1")
        halted, why_halt = self.halted()
        gate("no_global_halt", not halted, f"GLOBAL_HALT_ACTIVE:{why_halt}")
        gate("journal_ok", self.journal.state == "OK", f"JOURNAL_{self.journal.state}")
        gate("owner_cap_set", self.cap_usd > 0, "OWNER_CAP_NOT_SET")

        protocol = req.get("protocol").strip().lower() if isinstance(req.get("protocol"), str) else ""
        proto_ok = gate("protocol_allowlisted", protocol in ALLOWED_PROTOCOLS, f"PROTOCOL_NOT_ALLOWLISTED:{protocol!r}")
        gate("action_known", action in OPEN_ACTIONS, f"ACTION_UNKNOWN:{action!r}")
        if proto_ok:
            gate("action_for_protocol", action in PROTOCOL_OPEN_ACTIONS[protocol],
                 f"ACTION_NOT_SUPPORTED_FOR_PROTOCOL:{action}@{protocol}")
        contract = req.get("contract")
        addr_ok = proto_ok and valid_contract_address(protocol, contract)
        gate("contract_address_format", addr_ok, "BAD_CONTRACT_ADDRESS")
        norm_contract = _norm_address(protocol, contract) if addr_ok else ""
        if addr_ok and protocol in self._allow:
            gate("contract_allowlisted", norm_contract in self._allow[protocol], "CONTRACT_NOT_ALLOWLISTED")
        intent_key = ""
        try:
            intent_key = check_ref(req.get("intent_key"), "intent_key")
            gates["intent_key"] = True
        except FieldError as exc:
            gate("intent_key", False, str(exc))

        amount = dec("amount_usd")
        if amount is not None:
            if gate("amount_positive", amount > 0, "AMOUNT_NOT_POSITIVE"):
                gate("amount_within_owner_cap", amount <= self.cap_usd,
                     f"AMOUNT_ABOVE_OWNER_CAP:{amount}>{self.cap_usd}")
        else:
            gates["amount_positive"] = False
        slippage = dec("max_slippage_bp")
        if slippage is not None:
            gate("slippage_cap", Decimal("0") <= slippage <= MAX_SLIPPAGE_BP,
                 f"SLIPPAGE_CAP_EXCEEDED:{slippage}>{MAX_SLIPPAGE_BP}" if slippage > 0 else "SLIPPAGE_NEGATIVE")
        else:
            gates["slippage_cap"] = False
        deadline = dec("deadline_s")
        if deadline is not None:
            gate("deadline_finite", Decimal("0") < deadline <= MAX_DEADLINE_S, f"BAD_DEADLINE:{deadline}")
        else:
            gates["deadline_finite"] = False
        age = dec("telemetry_age_s")
        if age is not None:
            gate("telemetry_fresh", Decimal("0") <= age <= MAX_TELEMETRY_AGE_S, f"STALE_TELEMETRY:{age}s")
        else:
            gates["telemetry_fresh"] = False

        post_hf: Any = None
        if protocol in LENDING_PROTOCOLS or action in HF_ACTIONS:
            raw_hf = req.get("post_hf")
            if isinstance(raw_hf, str) and raw_hf.strip().upper() == "NO_DEBT":
                post_hf = "NO_DEBT"
                gate("post_hf_floor", action in NO_DEBT_OK_ACTIONS, f"HF_NO_DEBT_IMPOSSIBLE_FOR:{action}")
            else:
                post_hf = dec("post_hf")
                if post_hf is not None:
                    gate("post_hf_floor", post_hf >= MIN_POST_HF, f"HF_BELOW_FLOOR:{post_hf}<{MIN_POST_HF}")
                else:
                    gates["post_hf_floor"] = False

        clmm: Dict[str, Any] = {}
        if protocol in CLMM_PROTOCOLS:
            clmm = self._clmm_gates(protocol, req, gate, dec)

        cloid = self._cloid(action, protocol, norm_contract, intent_key) if intent_key else ""
        allowed = not reasons
        intent = {
            "rail": RAIL_ID, "kind": "OPEN", "cloid": cloid, "intent_key": intent_key, "action": action,
            "protocol": protocol, "contract": norm_contract, "amount_usd": amount, "max_slippage_bp": slippage,
            "deadline_s": deadline, "telemetry_age_s": age, "post_hf": post_hf, **clmm,
        }
        return RailDecision(allowed, "ALLOWED" if allowed else "REJECTED", action, cloid, False, tuple(reasons), (),
                            dict(gates), jsonable(intent))

    def _clmm_gates(self, protocol: str, req: Mapping[str, Any], gate: Callable[..., bool],
                    dec: Callable[[str], Optional[Decimal]]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        gate("hedge_verified", req.get("hedge_verified") is True, "UNHEDGED_CLMM:hedge_verified!=True")
        try:
            out["hedge_ref"] = check_ref(req.get("hedge_ref"), "hedge_ref")
            gate("hedge_ref", True)
        except FieldError as exc:
            gate("hedge_ref", False, f"UNHEDGED_CLMM:{exc}")
        resid = dec("residual_delta_frac")
        if resid is not None:
            gate("residual_delta", abs(resid) <= MAX_RESIDUAL_DELTA_FRAC,
                 f"UNHEDGED_CLMM:|residual_delta_frac|={abs(resid)}>{MAX_RESIDUAL_DELTA_FRAC}")
            out["residual_delta_frac"] = resid
        else:
            gate("residual_delta", False, "UNHEDGED_CLMM:residual_delta_frac_unusable")
        try:
            lo, hi = to_int(req.get("tick_lower"), "tick_lower"), to_int(req.get("tick_upper"), "tick_upper")
            ok = lo < hi and (protocol != "hyperswap_v3" or (UNIV3_MIN_TICK <= lo and hi <= UNIV3_MAX_TICK))
            gate("tick_range", ok, f"BAD_TICK_RANGE:{lo}..{hi}")
            out["tick_lower"], out["tick_upper"] = lo, hi
        except FieldError as exc:
            gate("tick_range", False, str(exc))
        fee, lvr, gas = dec("expected_fee_usd"), dec("expected_lvr_usd"), dec("gas_usd")
        if fee is not None and lvr is not None and gas is not None:
            ev = fee - lvr - gas
            nonneg = fee >= 0 and lvr >= 0 and gas >= 0
            gate("lp_ev_positive", nonneg and ev > 0, f"CLMM_NEGATIVE_EV:fee-lvr-gas={ev}" if nonneg else "CLMM_NEGATIVE_COST")
            out.update(expected_fee_usd=fee, expected_lvr_usd=lvr, gas_usd=gas, expected_net_ev_usd=ev)
        else:
            gate("lp_ev_positive", False, "CLMM_EV_INPUTS_UNUSABLE")
        return out

    # -- execution
    def _journal_try(self, kind: str, ref: str, payload: Mapping[str, Any]) -> Optional[str]:
        try:
            self.journal.append(kind, ref, payload)
            return None
        except (JournalError, TypeError, ValueError) as exc:
            return f"{exc}" if isinstance(exc, JournalError) else f"JOURNAL_WRITE_FAILED:{type(exc).__name__}"

    def execute(self, req: Mapping[str, Any]) -> RailDecision:
        d = self.evaluate(req)
        if not d.allowed:
            self._journal_try("REJECTED", d.cloid or "NO_CLOID",
                              {"action": d.action, "reasons": list(d.reasons), "intent": d.intent})
            return replace(d, verdict="REJECTED")
        warnings = list(d.warnings)
        if d.action not in RAIL_WIDE_ACTIONS:
            if d.risk_reducing and self.journal.state != "OK":
                # An untrusted journal could hold a planted entry for this predictable cloid; a reduction is never
                # blocked by it (a repeated reduction only reduces more).
                warnings.append("LOOKUP_SKIPPED_UNTRUSTED_JOURNAL")
            else:
                prior = self.journal.lookup(d.cloid)
                if prior:
                    return replace(d, verdict="DUPLICATE_LOOKUP_REQUIRED",
                                   reasons=d.reasons + (f"CLOID_ALREADY_JOURNALED:seq={prior[0]['seq']}",))
        if d.action in RAIL_WIDE_ACTIONS:
            self._halt_latched = True             # HALT and FLATTEN latch before anything that could fail
        err = self._journal_try("INTENT", d.cloid, d.intent)
        if err is not None:
            if not d.risk_reducing:
                return replace(d, allowed=False, verdict="REJECTED", reasons=d.reasons + (err,))
            warnings.append(f"{err}:REDUCTION_NOT_BLOCKED")
        result = call_transport(self.transport, d.intent)
        err = self._journal_try("RESULT", d.cloid, result)
        if err is not None:
            warnings.append(f"RESULT_{err}")
        return replace(d, verdict="HANDED_TO_TRANSPORT", warnings=tuple(warnings), transport_result=result,
                       handed_to_transport=True)


__all__ = [
    "ACTION_ALIASES", "ALLOWED_PROTOCOLS", "ARM_ENV", "CLMM_PROTOCOLS", "DEFAULT_GLOBAL_HALT_PATH", "DefiYieldClmmRail",
    "DisarmedNoopTransport", "FieldError", "HashChainJournal", "JournalError", "LENDING_PROTOCOLS", "MAX_RESIDUAL_DELTA_FRAC",
    "MAX_SLIPPAGE_BP", "MIN_POST_HF", "RISK_REDUCING_ACTIONS", "RailDecision", "arm_flag_on", "call_transport",
    "canonical_json", "check_ref", "deterministic_id", "global_halt_active", "jsonable", "to_decimal", "to_int",
    "verify_chain", "verify_journal_file",
]
