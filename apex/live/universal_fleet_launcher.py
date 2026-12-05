"""Unified 7-venue fleet launcher (Wave 52-3, Lane B, standalone): SHADOW_DRY_RUN by default, owner-armed per venue.

One deterministic lifecycle over the seven live venue rails. The launcher never talks to a venue itself: each rail registers a
handler (`submit`, `halt`, `flatten`) and the launcher decides, journals and dispatches. No live entry point imports this module
(tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE stays False until an armed entry point wires it in through Lane B review.

MODES
  SHADOW_DRY_RUN (default)  every intent on all 7 rails is evaluated against the same gates live would use (Center Book netting,
                            proof gate, caps, slippage telemetry); handlers' submit() is never called; $0 live capital at risk.
  LIVE_OWNER_ARMED          an intent is dispatched only when ALL hold:
                              (a) env APEX_UNIVERSAL_FLEET_MASTER_ARMED == "1" exactly
                              (b) env APEX_<RAIL>_LIVE_ARMED == "1" exactly for that rail (the owner arms 1, 3 or every rail one by one)
                              (c) no in-process halt latch and no GLOBAL_HALT file. Only a clean "does not exist" (ENOENT) reads as
                                  absent: a symlinked, non-regular or unreadable flag, a symlinked ancestor directory, or any other
                                  error (EACCES, ELOOP, ENOTDIR, EIO, ...) counts as halted (fail closed)
                              (d) intent.proof_gate_passed is True (the bool True; truthy values are refused)
                              (e) a per-rail notional cap > 0 is configured and this cycle's admitted notional stays within it
                            plus: the journal chain verifies, the rail has a handler, the intent id was never dispatched before,
                            expected slippage <= the intent's limit, and no opposite-side opening on the same rail and symbol
                            (Center Book: net internally instead of crossing on a venue, which risks a self-trade).
                            Reduce-only intents are never blocked by arming flags, halts, caps, proof gates, slippage limits,
                            cross checks or journal write failures: only a duplicate intent id, missing handler or
                            LIVE_LOCKED_RAILS stops them, and they route to handler.reduce(order) when callable.
  FULL (LIVE_OWNER_ARMED with full_mode=True; mainnet_fleet_wiring LIVE_MAINNET_FULL). The per-rail cap above is a per-CYCLE rate, so
                            FULL adds the cumulative walls (R-049 / CEIL-4). It refuses to start when any rail with a cap > 0 lacks
                            open_budget_usd or day_loss_limit_usd (no defaults: absent -> refused). Per opening, after the halt check
                            and BEFORE the write-ahead record: no day-loss latch (memory or DAY_LOSS_LATCH_<RAIL> file; unreadable ->
                            refused), a P&L reading dated (as_of_utc) on the current UTC day and no older than DAY_PNL_MAX_AGE_S, then
                            under the rail lock total + notional x (1 + max_slippage_bps/1e4) <= budget is reserved IN FLIGHT under
                            the client id with write_durable in fleet_full_risk/<RAIL>.json (schema v2: open_by_symbol, unknown_usd,
                            inflight). After the send: DISPATCHED settles it on its symbol, unconfirmed keeps it in flight until a
                            lookup of that order id (resolve_inflight / a handler's lookup_order_open_notional_usd), never sent gives it
                            back. A reduction frees only its venue-reported filled notional, on its own symbol, capped at that symbol
                            (record_reduction). Venue truth (sync_venue_open_notional, or a handler's venue_open_notional_usd()) replaces
                            open_by_symbol / unknown_usd and never in-flight openings. Reductions are all sent first; releases, venue,
                            P&L and lookup reads and every budget lock come after the last one (PR #666 review).
  No rail is live-locked (LIVE_LOCKED_RAILS is empty): by the owner directive of 2026-12-02 MT5_GOLD_FX_BRIDGE is eligible for real
  IC Markets money like the other six rails, and like them it dispatches only when the owner arms it (everything ships disarmed).
  MAINNET ONLY (TESTNET_ALLOWED is False; owner directive 2026-12-02: nothing is testnet apart from PAPER): an intent whose id, strategy
  id or symbol names a testnet, a state dir with a testnet word in any path component, and a handler that declares targets_testnet or
  holds a testnet (marker, host label, userinfo or unparseable) endpoint are all refused.
  A handler whose submit() answers {"sent": False, ...} refused the order itself: the decision is BLOCKED (BLOCKED_AT_HANDLER), not
  DISPATCHED, and is not capital at risk.

STATE TRANSITIONS
  per cycle:  sync journal -> EVALUATE (pure: gates, netting, caps) -> for each admitted intent, in deterministic rail/intent order:
              halt check (latch + GLOBAL_HALT) -> journal LIVE_DISPATCH_INTENT under the cross-process journal lock, after
              re-reading the chain from disk and re-checking the intent id (write-ahead; a write failure blocks this and every later
              dispatch) -> halt check again -> handler.submit(order) -> DISPATCHED | DISPATCH_ERROR_UNCONFIRMED, or BLOCKED
              HALT_LATCHED_BEFORE_SUBMIT -> journal LIVE_DISPATCH_RESULT -> journal CYCLE.
  halt:       any state --emergency_global_halt--> HALTED (process latch, never cleared in-process; the owner removes
              GLOBAL_HALT by hand and restarts to re-arm).

INVARIANTS
  L1  submit() is called only in LIVE_OWNER_ARMED with every gate above true at evaluation, and with the halt latch AND the
      GLOBAL_HALT file re-checked both before the write-ahead record and immediately before submit().
  L2  No dispatch without a durable journal record written first; an intent id is dispatched at most once, across restarts and
      across processes / launcher instances sharing the state dir (the check and the append happen under one OS file lock, after
      re-reading the chain from disk). Each order carries a deterministic client id.
  L3  emergency_global_halt() latches first, then writes GLOBAL_HALT (write_durable, never through a symlink), then sends halt() and
      flatten() to every registered rail. Arming, mode, proof gates, handler errors and journal errors never stop it; its journal
      record waits at most JOURNAL_LOCK_TIMEOUT_S and only after the rails were signalled.
  L4  The journal is hash chained (sha256 over canonical JSON, prev -> hash), written whole with write_durable, holds no floats
      (Decimal as strings) and no secrets (secret-looking keys and secret-looking values are redacted). A chain that does not
      verify, an empty (wiped) journal, a missing journal with a surviving .bak, a journal that is not a regular file or is larger
      than MAX_JOURNAL_BYTES, or a chain on disk that no longer extends the one in memory, all block live dispatch.
  L5  Money is exact Decimal; float and bool are refused as numbers; NaN/Infinity and unbounded exponents are refused.
  L6  FULL: a rail's durable open notional (unresolved in-flight openings included) never goes above its budget through this
      launcher; every opening's slippage upper bound is reserved durably before it can reach the venue; a reduction frees at most its
      venue-reported fill and only on its own symbol; only a lookup of that order id clears an unresolved in-flight amount (a venue
      sync never does); a day-loss latch is never cleared in-process or by a new UTC day; no budget lock, venue / P&L read, latch or
      P&L check (and no budget write) ever runs before a reduction of the cycle is sent.

FAILURE MODES
  crash after the write-ahead record and before submit returns -> on restart the id is in the journal and is never resent;
              the rail's own reconcile decides whether the order exists (lookup by client id). DISPATCH_ERROR_UNCONFIRMED counts
              as capital at risk.
  crash between the .bak write and the main write of the first journal record -> MISSING_MAIN_WITH_BACKUP: fails closed until
              the owner inspects (that record's intent was never submitted: submit only follows a completed write).
  submit raises / times out -> DISPATCH_ERROR_UNCONFIRMED, never retried here.
  journal unwritable / locked by a stuck writer / tampered -> live dispatch blocked; halt still runs and reports the journal error.
  GLOBAL_HALT unreadable / symlinked -> treated as halted.
  FULL: crash after the budget reservation -> it stays in flight (over-counted, the safe side) until resolve_inflight after a lookup;
              budget file corrupt (or its total disagrees with its parts), unwritable (disk full) or missing while the journal shows
              openings on the rail -> that rail is close-only until sync_venue_open_notional rewrites it (a linked one stays refused);
              a v1 file -> its total is one unknown bucket only a venue sync clears; a reduction with no reported fill, or a release
              that fails -> nothing freed until the next venue sync; P&L feed missing, undated, stale or from another UTC day ->
              openings refused; latch file unwritable -> the in-process latch holds, the journal records it, and a restart re-latches
              from the journal and retries the file (DAY_LOSS_LATCH_FILE_WRITTEN consumes the record).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_EVEN, Context, Decimal, DivisionByZero, Inexact, InvalidOperation, Overflow, Rounded
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import urlsplit

from apex.compact import _try_lock, _unlock
from apex.fsutil import BAK, write_durable

LIVE_ORDER_CAPABLE = False
TESTNET_ALLOWED = False            # owner directive 2026-12-02: nothing is testnet apart from PAPER (SHADOW_DRY_RUN here)
MODULE_ID = "apex.live.universal_fleet_launcher"

VENUE_RAILS: Tuple[str, ...] = (
    "HL_UNIVERSAL_PERP_HIP3",
    "ZERO_CAP_MEV_FLASHLOAN_11BOTS",
    "CEX_MULTI_VENUE_PERP_SPOT",
    "MT5_GOLD_FX_BRIDGE",
    "DERIBIT_OPTIONS_VOL_SURFACE",
    "PREDICTION_MARKETS_WEATHER",
    "DEFI_YIELD_ACTIVE_CLMM_LP",
)
MODE_SHADOW_DRY_RUN = "SHADOW_DRY_RUN"
MODE_LIVE_OWNER_ARMED = "LIVE_OWNER_ARMED"
FLEET_MODES: Tuple[str, ...] = (MODE_SHADOW_DRY_RUN, MODE_LIVE_OWNER_ARMED)
MASTER_ARM_ENV = "APEX_UNIVERSAL_FLEET_MASTER_ARMED"
GLOBAL_HALT_NAME = "GLOBAL_HALT"
JOURNAL_NAME = "universal_fleet_journal.jsonl"
LIVE_LOCKED_RAILS: Dict[str, str] = {}          # 2026-12-02: all 7 rails eligible once the owner arms them (MT5 unlocked)
DEFAULT_MAX_SLIPPAGE_BPS = Decimal(50)        # desk.execution.MAX_SLIPPAGE is 0.5 % of mid
MAX_NOTIONAL_USD = Decimal(10) ** 12
MAX_JOURNAL_ENTRIES = 20000                   # each append rewrites the file; the owner archives and starts a new chain past this
MAX_JOURNAL_BYTES = 64 * 1024 * 1024          # a larger journal is refused before it is read
JOURNAL_LOCK_WAIT_S = 10                      # dispatch / cycle path: longest wait for the journal locks
JOURNAL_LOCK_TIMEOUT_S = 2                    # the halt path waits at most this long for the journal, and only after dispatching
GENESIS = "GENESIS"
FULL_RISK_SUBDIR = "fleet_full_risk"          # FULL: <RAIL>.json durable open notional (+ <RAIL>.lock)
OPEN_BUDGET_SCHEMA = "apex.fleet.rail_open_notional.v2"
OPEN_BUDGET_SCHEMA_V1 = "apex.fleet.rail_open_notional.v1"   # read only: its total migrates to the unknown bucket
DAY_LOSS_LATCH_PREFIX = "DAY_LOSS_LATCH_"     # FULL: state_dir/DAY_LOSS_LATCH_<RAIL>, removed only by the owner (then restart)
DAY_PNL_MAX_AGE_S = 300                       # FULL: an older (or other UTC day's) P&L reading refuses openings (staleness, not money)
_RISK_FILE_MAX_BYTES = 256 * 1024
MAX_BUDGET_ENTRIES = 256                      # FULL: per rail, at most this many tracked symbols and in-flight openings
_OPEN_KEYS_V1 = frozenset({"schema", "rail_id", "open_notional_usd", "last_op", "ts_utc"})
_OPEN_KEYS = frozenset({"schema", "rail_id", "open_notional_usd", "open_by_symbol", "unknown_usd", "inflight", "last_op", "ts_utc"})
_INFLIGHT_KEYS = frozenset({"symbol", "usd", "sent"})
_CLIENT_ID_RE = re.compile(r"0x[0-9a-f]{32}")
_LOCK_POLL_NS = 20_000_000                    # 20 ms between OS lock attempts (timing only, not money)

_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}")
_SYMBOL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,47}")
_SECRET_KEY_RE = re.compile(
    r"(?i)(priv(?:ate)?[_-]?key|private|secret|token|passw|mnemonic|seed|api[_-]?key|signature|auth|cookie|bearer|credential)")
_SECRET_VALUE_RE = re.compile(
    r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}|\b0x[0-9a-f]{64}\b|\bsk-[A-Za-z0-9_-]{16,}|\bgh[pousr]_[A-Za-z0-9]{16,}"
    r"|\bAKIA[0-9A-Z]{16}\b|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
_TELEMETRY = Context(prec=50, rounding=ROUND_HALF_EVEN)       # slippage averages only (reported, rounded to 0.0001 bp)
_EXACT = Context(prec=80, rounding=ROUND_HALF_EVEN, traps=[InvalidOperation, DivisionByZero, Overflow, Inexact, Rounded])
_USD_MAX_DP = 8
_BPS_QUANTUM = Decimal("0.0001")
_MAX_ABS_EXPONENT = 40
_LIVE_RISK_STATES = ("DISPATCHED", "DISPATCH_ERROR_UNCONFIRMED")
# Words that only ever name a test network. "demo" and city / chain names such as "fuji" or "mumbai" are left out for intents on
# purpose: they can be part of a real market symbol (a weather or election ticker). Endpoints are checked with the full URL list.
_TESTNET_ID_RE = re.compile(r"(?i)testnet|sandbox|devnet|goerli|sepolia|holesky")
_TESTNET_URL_RE = re.compile(r"(?i)testnet|sandbox|demo-api|demo\.|staging|goerli|sepolia|devnet|fuji|mumbai|amoy|holesky|hoodi"
                             r"|//test\.|//api-demo\.")
_TESTNET_HOST_LABELS = frozenset({"test", "testnet", "sandbox", "demo", "staging", "stage", "devnet", "uat", "qa"})
# state_dir path components are split into letter tokens ("state/testnet-01", "Demo_Fleet" -> testnet, demo). "test" is not a token
# here on purpose: pytest's own temporary folders are named test_*; every other word that only ever names a test network is.
_TESTNET_PATH_TOKENS = frozenset({"testnet", "testnets", "sandbox", "devnet", "demo", "staging", "goerli", "sepolia", "holesky",
                                  "hoodi"})
_PATH_TOKEN_RE = re.compile(r"[a-z]+")


def _path_targets_testnet(path: Any) -> bool:
    return any(tok in _TESTNET_PATH_TOKENS for part in Path(path).parts for tok in _PATH_TOKEN_RE.findall(part.lower()))


def _endpoint_targets_testnet(url: Any) -> bool:
    """True for a testnet marker anywhere in the URL, a testnet host label, userinfo (it can hide the real host), or a URL that does
    not parse: fail closed."""
    if not isinstance(url, str) or not url.isascii() or _TESTNET_URL_RE.search(url):
        return True
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        return True
    host = (parts.hostname or "").lower()
    return "@" in parts.netloc or not host or any(label in _TESTNET_HOST_LABELS for label in host.split("."))
_LINK_REPARSE_TAGS = frozenset(t for t in (getattr(stat, "IO_REPARSE_TAG_SYMLINK", None),
                                           getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)) if t is not None)


def venue_arm_env(rail_id: str) -> str:
    return f"APEX_{rail_id}_LIVE_ARMED"


class FleetJournalError(RuntimeError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


# --------------------------------------------------------------------------------------------------------- exact numbers
def _strict_decimal(value: Any, name: str, *, lo: Decimal, hi: Decimal) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float) or not isinstance(value, (int, str, Decimal)):
        raise ValueError(f"{name}: {type(value).__name__} is not int, str or Decimal (no float, no bool)")
    if isinstance(value, str):
        if not value.strip() or len(value) > 96:
            raise ValueError(f"{name}: empty or too long")
        try:
            d = Decimal(value.strip())
        except InvalidOperation:
            raise ValueError(f"{name}: not a decimal") from None
    elif isinstance(value, int):
        if value.bit_length() > 160:
            raise ValueError(f"{name}: out of bounds")
        d = Decimal(value)
    else:
        d = value
    if not d.is_finite():
        raise ValueError(f"{name}: NaN/Infinity refused")
    if d.is_zero():
        d = Decimal(0)
    else:
        exp = d.as_tuple().exponent
        if abs(d.adjusted()) > _MAX_ABS_EXPONENT or (isinstance(exp, int) and -exp > _MAX_ABS_EXPONENT):
            raise ValueError(f"{name}: exponent out of bounds")
    if d < lo or d > hi:
        raise ValueError(f"{name}: outside [{lo}, {hi}]")
    return d


def _dsum(values: Any) -> Decimal:
    total = Decimal(0)
    for v in values:
        total = _EXACT.add(total, v)
    return total


def _clean(value: Any, limit: int = 160) -> str:
    txt = value if isinstance(value, str) else type(value).__name__
    return "".join(ch if 32 <= ord(ch) < 127 else "?" for ch in txt)[:limit]


def _deadline(timeout_s: int) -> int:
    return time.monotonic_ns() + int(timeout_s) * 1_000_000_000


# --------------------------------------------------------------------------------------------------------- intents
@dataclass(frozen=True)
class StrategyIntent:
    intent_id: str
    rail_id: str
    strategy_id: str
    symbol: str
    side: str
    notional_usd: Any
    proof_gate_passed: Any
    reduce_only: bool = False
    expected_slippage_bps: Any = Decimal(0)
    max_slippage_bps: Any = DEFAULT_MAX_SLIPPAGE_BPS

    def __post_init__(self) -> None:
        for name in ("intent_id", "strategy_id"):
            v = getattr(self, name)
            if not isinstance(v, str) or not _ID_RE.fullmatch(v):
                raise ValueError(f"{name} must match {_ID_RE.pattern}")
        if self.rail_id not in VENUE_RAILS:
            raise ValueError(f"unknown rail_id {_clean(self.rail_id)}")
        if not isinstance(self.symbol, str) or not _SYMBOL_RE.fullmatch(self.symbol):
            raise ValueError("symbol invalid")
        for name in ("intent_id", "strategy_id", "symbol"):
            if _TESTNET_ID_RE.search(getattr(self, name)):
                raise ValueError(f"{name} targets a testnet: TESTNET_ALLOWED is False")
        if self.side not in ("BUY", "SELL"):
            raise ValueError("side must be BUY or SELL")
        if type(self.proof_gate_passed) is not bool:
            raise ValueError("proof_gate_passed must be the bool True or False")
        if type(self.reduce_only) is not bool:
            raise ValueError("reduce_only must be a bool")
        notional = _strict_decimal(self.notional_usd, "notional_usd", lo=Decimal(0), hi=MAX_NOTIONAL_USD)
        if notional <= 0:
            raise ValueError("notional_usd must be > 0")
        if -notional.as_tuple().exponent > _USD_MAX_DP:
            raise ValueError(f"notional_usd: at most {_USD_MAX_DP} decimal places")
        object.__setattr__(self, "notional_usd", notional)
        object.__setattr__(self, "expected_slippage_bps",
                           _strict_decimal(self.expected_slippage_bps, "expected_slippage_bps", lo=Decimal(0), hi=Decimal(10000)))
        object.__setattr__(self, "max_slippage_bps",
                           _strict_decimal(self.max_slippage_bps, "max_slippage_bps", lo=Decimal(0), hi=Decimal(10000)))

    @property
    def client_id(self) -> str:
        """Deterministic 16-byte client order id (0x + 32 hex), the same on every retry or restart."""
        return "0x" + hashlib.sha256(f"apex-fleet|{self.rail_id}|{self.intent_id}".encode("ascii")).hexdigest()[:32]


# --------------------------------------------------------------------------------------------------------- filesystem probes
_os_lstat = os.lstat                          # single seam (tests stand in for it where symlinks need OS privileges)


def _lstat(path: Any) -> Optional[os.stat_result]:
    """os.lstat(path), or None ONLY when the entry does not exist (ENOENT). Every other OSError (EACCES, ELOOP, ENOTDIR, EIO, ...)
    propagates so the caller fails closed: an unreadable answer is never taken for 'absent'."""
    try:
        return _os_lstat(path)
    except FileNotFoundError:
        return None


def _is_link(st: os.stat_result) -> bool:
    """A symlink, or on Windows a symlink / junction reparse point."""
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", None) in _LINK_REPARSE_TAGS


def _ancestor_link(path: Path) -> bool:
    """True when any existing ancestor directory of path (up to the filesystem root) is a link. Raises on a non-ENOENT error."""
    cur = Path(os.path.abspath(path)).parent
    while True:
        st = _lstat(cur)
        if st is not None and _is_link(st):
            return True
        if cur.parent == cur:
            return False
        cur = cur.parent


def probe_flag(path: Path) -> Tuple[str, Optional[str]]:
    """('absent' | 'active' | 'unknown', error code). Unknown is fail-closed: callers treat it as an active halt. Only ENOENT on the
    flag itself is 'absent'."""
    try:
        if _ancestor_link(path):
            return "unknown", "ANCESTOR_SYMLINK"
        st = _lstat(path)
    except Exception:
        return "unknown", "FLAG_PROBE_ERROR"
    if st is None:
        return "absent", None
    if _is_link(st):
        return "unknown", "SYMLINK_FORBIDDEN"
    if not stat.S_ISREG(st.st_mode):
        return "unknown", "NON_REGULAR_FLAG"
    return "active", None


def _symlink_refusal(path: Path, *, with_bak: bool = True) -> Optional[str]:
    """None when path (and its .bak) may be written: no linked ancestor, and each target absent or a regular file. Any probe error
    refuses."""
    try:
        if _ancestor_link(path):
            return "ANCESTOR_SYMLINK"
        for p in ((path, path.with_name(path.name + BAK)) if with_bak else (path,)):
            st = _lstat(p)
            if st is None:
                continue
            if _is_link(st):
                return "TARGET_SYMLINK"
            if not stat.S_ISREG(st.st_mode):
                return "TARGET_NOT_REGULAR"
    except Exception:
        return "PROBE_ERROR"
    return None


# --------------------------------------------------------------------------------------------------------- hash-chained journal
def _journal_safe(obj: Any, depth: int = 0) -> Any:
    """Decimal -> str; floats refused; secret-looking keys and values redacted; strings cleaned and bounded."""
    if depth > 12:
        raise FleetJournalError("JOURNAL_PAYLOAD_TOO_DEEP")
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, float):
        raise FleetJournalError("JOURNAL_FLOAT_REFUSED")
    if isinstance(obj, int):
        return obj
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise FleetJournalError("JOURNAL_NON_FINITE_REFUSED")
        return str(obj)
    if isinstance(obj, str):
        return _SECRET_VALUE_RE.sub("[REDACTED]", _clean(obj, 512))
    if isinstance(obj, (list, tuple)):
        return [_journal_safe(v, depth + 1) for v in obj]
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        for k, v in obj.items():
            key = _clean(str(k), 64)
            out[key] = "[REDACTED]" if _SECRET_KEY_RE.search(key) else _journal_safe(v, depth + 1)
        return out
    return _clean(type(obj).__name__)


def _canon(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _refuse_float(token: str) -> Any:
    raise ValueError("float in journal")


def _refuse_constant(token: str) -> Any:
    raise ValueError("non-finite constant in journal")


class _ChainError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _read_bounded(path: Path, limit: int) -> bytes:
    """Reads a regular file of at most `limit` bytes without following a final symlink (O_NOFOLLOW where the OS has it)."""
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _ChainError("JOURNAL_NOT_REGULAR")
        if st.st_size > limit:
            raise _ChainError("JOURNAL_TOO_LARGE")
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise _ChainError("JOURNAL_TOO_LARGE")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


_ENTRY_KEYS = frozenset({"v", "seq", "ts_utc", "kind", "payload", "prev", "hash"})


def _read_chain(path: Path) -> Dict[str, Any]:
    """Reads and verifies the whole chain. Never raises: every failure is {'ok': False, 'reason': ...}."""
    out: Dict[str, Any] = {"ok": True, "entries": 0, "tip": GENESIS, "first_bad_seq": None, "reason": None,
                           "_lines": [], "_dispatched": set()}

    dispatched: Set[str] = set()
    opened: Set[str] = set()

    def bad(seq: Optional[int], reason: str) -> Dict[str, Any]:
        out.update(ok=False, first_bad_seq=seq, reason=reason, _lines=[], _dispatched=set(dispatched))
        return out

    try:
        if _ancestor_link(path):
            return bad(None, "JOURNAL_ANCESTOR_SYMLINK")
        st = _lstat(path)
        bak = _lstat(path.with_name(path.name + BAK))
    except Exception:
        return bad(None, "JOURNAL_UNREADABLE")
    if st is None:
        return bad(None, "MISSING_MAIN_WITH_BACKUP") if bak is not None else out
    if _is_link(st):
        return bad(None, "JOURNAL_SYMLINK")
    if not stat.S_ISREG(st.st_mode):
        return bad(None, "JOURNAL_NOT_REGULAR")
    if st.st_size == 0:
        return bad(0, "EMPTY_OR_WIPED_JOURNAL")
    if st.st_size > MAX_JOURNAL_BYTES:
        return bad(None, "JOURNAL_TOO_LARGE")
    try:
        raw = _read_bounded(path, MAX_JOURNAL_BYTES)
    except _ChainError as exc:
        return bad(None, exc.code)
    except Exception:
        return bad(None, "JOURNAL_UNREADABLE")
    if not raw:
        return bad(0, "EMPTY_OR_WIPED_JOURNAL")
    torn = not raw.endswith(b"\n")
    lines = [ln + b"\n" for ln in raw.split(b"\n")[:-1]]
    prev = GENESIS
    for i, line in enumerate(lines):
        try:
            entry = json.loads(line.decode("ascii"), parse_float=_refuse_float, parse_constant=_refuse_constant)
            if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
                return bad(i, "SCHEMA_MISMATCH")
            if entry.get("seq") != i or isinstance(entry.get("seq"), bool):
                return bad(i, "SEQ_GAP")
            if entry.get("prev") != prev:
                return bad(i, "PREV_HASH_MISMATCH")
            body = {k: v for k, v in entry.items() if k != "hash"}
            if hashlib.sha256(_canon(body)).hexdigest() != entry.get("hash"):
                return bad(i, "HASH_MISMATCH")
            if _canon(entry) + b"\n" != line:
                return bad(i, "NON_CANONICAL_LINE")
        except (ValueError, UnicodeDecodeError, RecursionError, TypeError):
            return bad(i, "UNPARSEABLE_ENTRY")
        if entry.get("kind") == "LIVE_DISPATCH_INTENT" and isinstance(entry.get("payload"), dict):
            iid = entry["payload"].get("intent_id")
            if isinstance(iid, str):
                dispatched.add(iid)
            if entry["payload"].get("reduce_only") is not True and isinstance(entry["payload"].get("rail_id"), str):
                opened.add(entry["payload"]["rail_id"])
        prev = entry["hash"]
    if torn:
        return bad(len(lines), "TORN_OR_TRUNCATED_TAIL")
    out.update(entries=len(lines), tip=prev, _lines=lines, _dispatched=dispatched, _opened_rails=opened)
    return out


def verify_fleet_journal(path: Any) -> Dict[str, Any]:
    """Recomputes every hash and link. {'ok', 'entries', 'tip', 'first_bad_seq', 'reason'}."""
    res = _read_chain(Path(path))
    return {k: v for k, v in res.items() if not k.startswith("_")}


# FULL budget state: {"by_symbol": {symbol: usd}, "unknown": usd, "inflight": {client_id: (symbol, usd, sent)}}
def _empty_open() -> Dict[str, Any]:
    return {"by_symbol": {}, "unknown": Decimal(0), "inflight": {}}


def _open_total(state: Mapping[str, Any]) -> Decimal:
    return _dsum([state["unknown"], *state["by_symbol"].values(), *(row[1] for row in state["inflight"].values())])


def _usd_str(value: Any, name: str) -> Decimal:
    if not isinstance(value, str):
        raise ValueError(f"{name}: not a string")
    return _strict_decimal(value, name, lo=Decimal(0), hi=MAX_NOTIONAL_USD)


def _parse_open_doc(doc: Any, rail_id: str) -> Dict[str, Any]:
    """A budget file's state. v1 (one total) migrates to the unknown bucket. v2 must be well formed and its total must equal its
    parts. Raises on anything else (the caller reads that as CORRUPT, close-only)."""
    if not isinstance(doc, dict) or doc.get("rail_id") != rail_id:
        raise ValueError("schema")
    if doc.get("schema") == OPEN_BUDGET_SCHEMA_V1 and set(doc) == _OPEN_KEYS_V1:
        return {**_empty_open(), "unknown": _usd_str(doc["open_notional_usd"], "open_notional_usd")}
    if doc.get("schema") != OPEN_BUDGET_SCHEMA or set(doc) != _OPEN_KEYS:
        raise ValueError("schema")
    by, inflight = doc["open_by_symbol"], doc["inflight"]
    if not isinstance(by, dict) or not isinstance(inflight, dict) or max(len(by), len(inflight)) > MAX_BUDGET_ENTRIES:
        raise ValueError("entries")
    state = {**_empty_open(), "unknown": _usd_str(doc["unknown_usd"], "unknown_usd")}
    for sym, v in by.items():
        if not _SYMBOL_RE.fullmatch(sym) or _usd_str(v, "open_by_symbol") <= 0:
            raise ValueError("open_by_symbol")
        state["by_symbol"][sym] = _usd_str(v, "open_by_symbol")
    for cid, row in inflight.items():
        if not _CLIENT_ID_RE.fullmatch(cid) or not isinstance(row, dict) or set(row) != _INFLIGHT_KEYS \
                or not isinstance(row["symbol"], str) or not _SYMBOL_RE.fullmatch(row["symbol"]) or type(row["sent"]) is not bool:
            raise ValueError("inflight")
        state["inflight"][cid] = (row["symbol"], _usd_str(row["usd"], "inflight"), row["sent"])
    if _open_total(state) != _usd_str(doc["open_notional_usd"], "open_notional_usd"):
        raise ValueError("total disagrees with its parts")
    return state


def _reported_fill_usd(ack: Any) -> Optional[Decimal]:
    """A reduction's venue-reported FILLED USD notional (ack["filled_notional_usd"], > 0), or None: anything else frees nothing."""
    if not isinstance(ack, Mapping) or ack.get("sent") is False:
        return None
    try:
        filled = _strict_decimal(ack.get("filled_notional_usd"), "filled_notional_usd", lo=Decimal(0), hi=MAX_NOTIONAL_USD)
    except ValueError:
        return None
    return filled if filled > 0 else None


@contextmanager
def _os_file_lock(lock_path: Path, deadline_ns: int, prefix: str) -> Iterator[None]:
    """The OS lock on lock_path (never through a link), polled until deadline_ns. Raises FleetJournalError(<prefix>_LOCK_*)."""
    refusal = _symlink_refusal(lock_path, with_bak=False)
    if refusal:
        raise FleetJournalError(f"{prefix}_LOCK_{refusal}")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o600)
    except OSError as exc:
        raise FleetJournalError(f"{prefix}_LOCK_OPEN_FAILED:{type(exc).__name__}") from None
    held = False
    try:
        while True:
            try:
                _try_lock(fd)
                held = True
                break
            except OSError:
                if time.monotonic_ns() >= deadline_ns:
                    raise FleetJournalError(f"{prefix}_LOCK_BUSY") from None
                time.sleep(_LOCK_POLL_NS / 1_000_000_000)
        yield
    finally:
        if held:
            try:
                _unlock(fd)
            except OSError:
                pass
        os.close(fd)


class FleetJournal:
    """Hash-chained journal shared by every process and instance using the same state dir. Every append (and every load / refresh)
    holds an in-process lock and the OS lock on <journal>.lock, re-reads the chain from disk, and refuses to continue from a chain
    that no longer extends the one this instance has seen."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self._lock = threading.Lock()
        self._lines: List[bytes] = []
        self._tip: str = GENESIS
        self._dispatched: Set[str] = set()
        self.opened_rails: Set[str] = set()               # rails with any opening write-ahead record (FULL budget history)
        self.broken: Optional[str] = None
        try:
            with self._os_lock(_deadline(JOURNAL_LOCK_WAIT_S)):
                self._adopt(_read_chain(self.path))
        except FleetJournalError as exc:
            if self.broken is None:
                self.broken = f"{exc.code}@load"
        except Exception as exc:                           # a constructor must never crash the launcher (or block its halt)
            if self.broken is None:
                self.broken = f"JOURNAL_LOAD_ERROR:{type(exc).__name__}"

    @property
    def entries(self) -> int:
        return len(self._lines)

    def was_dispatched(self, intent_id: str) -> bool:
        return intent_id in self._dispatched

    def _os_lock(self, deadline_ns: int) -> Any:
        return _os_file_lock(self.lock_path, deadline_ns, "JOURNAL")

    def _adopt(self, res: Dict[str, Any]) -> None:
        """Takes the chain read from disk, which must verify and extend the chain already seen. Otherwise marks the journal broken."""
        self._dispatched.update(res.get("_dispatched", ()))
        self.opened_rails.update(res.get("_opened_rails", ()))
        if not res["ok"]:
            self.broken = f"{res['reason']}@{res['first_bad_seq']}"
            raise FleetJournalError("JOURNAL_CHAIN_BROKEN")
        disk: List[bytes] = res["_lines"]
        if disk[:len(self._lines)] != self._lines:
            self.broken = "JOURNAL_ROLLED_BACK" if len(disk) < len(self._lines) else "JOURNAL_DIVERGED"
            raise FleetJournalError("JOURNAL_CHAIN_BROKEN")
        self._lines, self._tip = list(disk), res["tip"]

    def refresh(self, lock_timeout_s: Optional[int] = None) -> Optional[str]:
        """Best-effort sync for evaluation (None, or an error code). The authoritative duplicate check is inside append()."""
        timeout = JOURNAL_LOCK_WAIT_S if lock_timeout_s is None else lock_timeout_s
        if self.broken:
            return "JOURNAL_CHAIN_BROKEN"
        deadline = _deadline(timeout)
        if not self._lock.acquire(timeout=timeout):
            return "JOURNAL_BUSY"
        try:
            with self._os_lock(deadline):
                self._adopt(_read_chain(self.path))
            return None
        except FleetJournalError as exc:
            return exc.code
        except Exception as exc:
            return f"JOURNAL_REFRESH_ERROR:{type(exc).__name__}"
        finally:
            self._lock.release()

    def append(self, kind: str, payload: Dict[str, Any], ts_utc: str, *, lock_timeout_s: Optional[int] = None,
               require_new_intent: Optional[str] = None) -> str:
        timeout = JOURNAL_LOCK_WAIT_S if lock_timeout_s is None else lock_timeout_s
        deadline = _deadline(timeout)
        if not self._lock.acquire(timeout=timeout):
            raise FleetJournalError("JOURNAL_BUSY")
        try:
            if require_new_intent is not None and require_new_intent in self._dispatched:
                raise FleetJournalError("DUPLICATE_INTENT_ID_ALREADY_DISPATCHED")
            if self.broken:
                raise FleetJournalError("JOURNAL_CHAIN_BROKEN")
            with self._os_lock(deadline):
                try:
                    self._adopt(_read_chain(self.path))             # another process may have appended since
                except FleetJournalError:
                    if require_new_intent is not None and require_new_intent in self._dispatched:
                        raise FleetJournalError("DUPLICATE_INTENT_ID_ALREADY_DISPATCHED") from None
                    raise
                if require_new_intent is not None and require_new_intent in self._dispatched:
                    raise FleetJournalError("DUPLICATE_INTENT_ID_ALREADY_DISPATCHED")
                if len(self._lines) >= MAX_JOURNAL_ENTRIES:
                    raise FleetJournalError("JOURNAL_FULL_ARCHIVE_AND_ROTATE")
                refusal = _symlink_refusal(self.path)
                if refusal:
                    raise FleetJournalError(f"JOURNAL_{refusal}")
                body = {"v": 1, "seq": len(self._lines), "ts_utc": _clean(ts_utc, 40), "kind": _clean(kind, 48),
                        "payload": _journal_safe(payload), "prev": self._tip}
                digest = hashlib.sha256(_canon(body)).hexdigest()
                line = _canon({**body, "hash": digest}) + b"\n"
                new_lines = self._lines + [line]
                try:
                    write_durable(self.path, b"".join(new_lines), backup=True)
                except OSError as exc:
                    raise FleetJournalError(f"JOURNAL_WRITE_FAILED:{type(exc).__name__}") from None
                self._lines = new_lines
                self._tip = digest
                if kind == "LIVE_DISPATCH_INTENT" and isinstance(payload.get("intent_id"), str):
                    self._dispatched.add(payload["intent_id"])
                return digest
        finally:
            self._lock.release()


# --------------------------------------------------------------------------------------------------------- launcher
class UniversalFleetLauncher:
    def __init__(self, state_dir: Any, *, mode: str = MODE_SHADOW_DRY_RUN, venue_caps_usd: Optional[Mapping[str, Any]] = None,
                 env: Optional[Mapping[str, str]] = None, clock: Optional[Callable[[], datetime]] = None,
                 full_mode: bool = False, open_budget_usd: Optional[Mapping[str, Any]] = None,
                 day_loss_limit_usd: Optional[Mapping[str, Any]] = None) -> None:
        if mode not in FLEET_MODES:
            raise ValueError(f"mode must be one of {FLEET_MODES}")
        if type(full_mode) is not bool or (full_mode and mode != MODE_LIVE_OWNER_ARMED):
            raise ValueError("full_mode must be a bool and needs LIVE_OWNER_ARMED")
        if _path_targets_testnet(state_dir):
            raise ValueError("state_dir targets a testnet: TESTNET_ALLOWED is False")
        self.state_dir = Path(state_dir)
        self.mode = mode
        self._env: Mapping[str, str] = os.environ if env is None else env
        self._clock = clock
        self._caps: Dict[str, Decimal] = {}
        for rail, cap in (venue_caps_usd or {}).items():
            if rail not in VENUE_RAILS:
                raise ValueError(f"cap for unknown rail {_clean(rail)}")
            self._caps[rail] = _strict_decimal(cap, f"cap[{rail}]", lo=Decimal(0), hi=MAX_NOTIONAL_USD)
        self.full_mode = full_mode
        self._budgets = self._rail_amounts(open_budget_usd, "open_budget")
        self._loss_limits = self._rail_amounts(day_loss_limit_usd, "day_loss_limit")
        if (self._budgets or self._loss_limits) and not full_mode:
            raise ValueError("open_budget_usd / day_loss_limit_usd are FULL-mode settings (full_mode=True)")
        missing = sorted(r for r, c in self._caps.items() if c > 0 and (r not in self._budgets or r not in self._loss_limits))
        if full_mode and missing:                     # fail closed: FULL never starts with an unbounded rail (R-049 / CEIL-4)
            raise ValueError(f"FULL_MODE_REFUSES_TO_START: a capped rail needs open_budget_usd and day_loss_limit_usd: {missing}")
        self._risk_lock = threading.Lock()
        self._day_pnl: Dict[str, Tuple[datetime, Decimal]] = {}
        self._loss_latched: Dict[str, str] = {}
        self._venue_read_error: Dict[str, str] = {}
        self._handlers: Dict[str, Any] = {}
        self._fallback_dispatched: Set[str] = set()
        self._halt_latch = threading.Event()
        self._halt_reason: Optional[str] = None
        self._cycle_lock = threading.Lock()
        self._cycle_seq = 0
        self.global_halt_path = self.state_dir / GLOBAL_HALT_NAME
        self.journal = FleetJournal(self.state_dir / JOURNAL_NAME)
        if full_mode:
            self._restore_unwritten_latches()

    # ---- registration and gates
    def register_rail(self, rail_id: str, handler: Any) -> None:
        if rail_id not in VENUE_RAILS:
            raise ValueError(f"unknown rail {_clean(rail_id)}")
        for name in ("halt", "flatten"):
            if not callable(getattr(handler, name, None)):
                raise ValueError(f"handler for {rail_id} must provide callable {name}(reason): every rail must be haltable")
        if getattr(handler, "targets_testnet", False) is not False:
            raise ValueError(f"handler for {rail_id} targets a testnet: TESTNET_ALLOWED is False")
        endpoints = getattr(handler, "endpoints", ())
        if isinstance(endpoints, str) or not isinstance(endpoints, (list, tuple, frozenset, set)) \
                or any(_endpoint_targets_testnet(u) for u in endpoints):
            raise ValueError(f"handler for {rail_id} holds a testnet or unreadable endpoint: TESTNET_ALLOWED is False")
        self._handlers[rail_id] = handler

    def master_armed(self) -> bool:
        return self._env.get(MASTER_ARM_ENV) == "1"

    def venue_armed(self, rail_id: str) -> bool:
        return self._env.get(venue_arm_env(rail_id)) == "1"

    @property
    def halted(self) -> bool:
        return self._halt_latch.is_set()

    def _now_dt(self) -> datetime:
        try:
            dt = self._clock() if self._clock is not None else datetime.now(timezone.utc)
            if not isinstance(dt, datetime) or dt.tzinfo is None:
                raise ValueError("clock must return an aware datetime")
        except Exception:
            dt = datetime.now(timezone.utc)
        return dt.astimezone(timezone.utc)

    def _now(self) -> str:
        return self._now_dt().replace(tzinfo=None).isoformat(timespec="microseconds")

    # ---- FULL mode: durable per-rail open-notional budget and day-loss latch (R-049 / CEIL-4; PR #666 review fixes)
    @staticmethod
    def _rail_amounts(values: Optional[Mapping[str, Any]], name: str) -> Dict[str, Decimal]:
        out: Dict[str, Decimal] = {}
        for rail, v in (values or {}).items():
            if rail not in VENUE_RAILS:
                raise ValueError(f"{name} for unknown rail {_clean(rail)}")
            out[rail] = _strict_decimal(v, f"{name}[{rail}]", lo=Decimal(0), hi=MAX_NOTIONAL_USD)
            if out[rail] <= 0:
                raise ValueError(f"{name}[{rail}] must be > 0")
        return out

    def _open_path(self, rail_id: str) -> Path:
        return self.state_dir / FULL_RISK_SUBDIR / f"{rail_id}.json"

    def _latch_path(self, rail_id: str) -> Path:
        return self.state_dir / f"{DAY_LOSS_LATCH_PREFIX}{rail_id}"

    @contextmanager
    def _rail_lock(self, rail_id: str, timeout_s: int) -> Iterator[None]:
        if not self._risk_lock.acquire(timeout=timeout_s):
            raise FleetJournalError("OPEN_BUDGET_BUSY")
        try:
            with _os_file_lock(self._open_path(rail_id).with_suffix(".lock"), _deadline(timeout_s), "OPEN_BUDGET"):
                yield
        finally:
            self._risk_lock.release()

    def _read_open(self, rail_id: str) -> Dict[str, Any]:
        """The rail's durable budget state (caller holds _rail_lock). Raises FleetJournalError: corrupt, linked, or missing while the
        journal shows openings on the rail -> the caller refuses openings (close-only) until the venue sync rewrites it."""
        path = self._open_path(rail_id)
        refusal = _symlink_refusal(path, with_bak=False)
        if refusal:
            raise FleetJournalError(f"OPEN_BUDGET_STATE_{refusal}")
        try:
            missing = _lstat(path) is None
        except OSError:
            raise FleetJournalError("OPEN_BUDGET_STATE_UNREADABLE") from None
        if missing:
            if rail_id in self.journal.opened_rails:
                raise FleetJournalError("OPEN_BUDGET_STATE_MISSING_RECONCILE_FROM_VENUE")
            return _empty_open()
        try:
            return _parse_open_doc(json.loads(_read_bounded(path, _RISK_FILE_MAX_BYTES).decode("ascii"), parse_float=_refuse_float,
                                              parse_constant=_refuse_constant), rail_id)
        except Exception:
            raise FleetJournalError("OPEN_BUDGET_STATE_CORRUPT") from None

    def _write_open(self, rail_id: str, state: Mapping[str, Any], op: str) -> None:
        by = {s: v for s, v in state["by_symbol"].items() if v > 0}
        if max(len(by), len(state["inflight"])) > MAX_BUDGET_ENTRIES:
            raise FleetJournalError("OPEN_BUDGET_TOO_MANY_ENTRIES")
        doc = {"schema": OPEN_BUDGET_SCHEMA, "rail_id": rail_id, "open_notional_usd": format(_open_total(state), "f"),
               "open_by_symbol": {s: format(v, "f") for s, v in sorted(by.items())}, "unknown_usd": format(state["unknown"], "f"),
               "inflight": {c: {"symbol": r[0], "usd": format(r[1], "f"), "sent": r[2]} for c, r in sorted(state["inflight"].items())},
               "last_op": op, "ts_utc": self._now()}
        try:
            write_durable(self._open_path(rail_id), _canon(doc), backup=False)
        except Exception as exc:                          # disk full / unwritable -> the opening is refused (fail closed)
            raise FleetJournalError(f"OPEN_BUDGET_WRITE_FAILED:{type(exc).__name__}") from None

    _RECOVERABLE = ("OPEN_BUDGET_STATE_CORRUPT", "OPEN_BUDGET_STATE_MISSING_RECONCILE_FROM_VENUE")

    def _mutate(self, rail_id: str, op: str, timeout_s: int, fn: Callable[[Dict[str, Any]], Optional[str]],
                recover: bool = False) -> Optional[str]:
        """Read, change and durably write the rail's budget state under _rail_lock. fn returns a refusal (nothing written) or None.
        recover (venue sync only): a corrupt or missing file starts from empty. Raises FleetJournalError."""
        with self._rail_lock(rail_id, timeout_s):
            try:
                state = self._read_open(rail_id)
            except FleetJournalError as exc:
                if not recover or exc.code not in self._RECOVERABLE:
                    raise
                state = _empty_open()
            refusal = fn(state)
            if refusal is None:
                self._write_open(rail_id, state, op)
            return refusal

    @staticmethod
    def _reserve_amount(it: StrategyIntent) -> Decimal:
        """The most an opening may put on: notional x (1 + max_slippage_bps / 1e4), the handler's payload ceiling (review P2-5)."""
        return _EXACT.multiply(it.notional_usd, _EXACT.add(Decimal(1), _EXACT.divide(it.max_slippage_bps, Decimal(10000))))

    def _reserve_opening(self, it: StrategyIntent) -> Optional[str]:
        """FULL: reserve the opening's upper bound durably (in flight, by client id) BEFORE the write-ahead record; None or refusal."""
        rail = it.rail_id
        if rail in self._venue_read_error:
            return f"OPEN_NOTIONAL_UNKNOWN_FAIL_CLOSED:{self._venue_read_error[rail]}"
        latch = self._day_loss_refusal(rail)
        if latch:
            return latch
        budget = self._budgets.get(rail)
        if budget is None:
            return "OPEN_BUDGET_NOT_SET"
        amount = self._reserve_amount(it)

        def reserve(state: Dict[str, Any]) -> Optional[str]:
            if it.client_id in state["inflight"]:
                return "OPEN_BUDGET_INFLIGHT_DUPLICATE"
            if _EXACT.add(_open_total(state), amount) > budget:
                return "OPEN_BUDGET_EXCEEDED"
            state["inflight"][it.client_id] = (it.symbol, amount, False)
            return None
        try:
            return self._mutate(rail, "OPEN_RESERVED", JOURNAL_LOCK_WAIT_S, reserve)
        except FleetJournalError as exc:
            return f"OPEN_BUDGET_UNAVAILABLE_CLOSE_ONLY:{exc.code}"

    def _settle_opening(self, it: StrategyIntent, d: Dict[str, Any], outcome: str) -> None:
        """After an opening's send. SETTLE (DISPATCHED): the reservation becomes the symbol's open notional. UNCONFIRMED: it stays in
        flight, marked sent, until a lookup of that order id resolves it. RELEASE (never reached the venue): it is given back."""
        def settle(state: Dict[str, Any]) -> Optional[str]:
            row = state["inflight"].pop(it.client_id, None)
            if outcome == "RELEASE":
                return None
            sym, amount = (row[0], row[1]) if row is not None else (it.symbol, self._reserve_amount(it))
            if outcome == "UNCONFIRMED":
                state["inflight"][it.client_id] = (sym, amount, True)
            else:
                state["by_symbol"][sym] = _EXACT.add(state["by_symbol"].get(sym, Decimal(0)), amount)
            return None
        try:
            err = self._mutate(it.rail_id, f"OPEN_{outcome}", JOURNAL_LOCK_WAIT_S, settle)
        except FleetJournalError as exc:                  # a failed release leaves it over-counted (the safe side)
            err = exc.code
        if err:
            d["open_budget_release_error" if outcome == "RELEASE" else "open_budget_settle_error"] = err

    def _free(self, rail_id: str, rows: Sequence[Tuple[str, Decimal]]) -> Dict[str, Any]:
        """Venue-reported reduction fills free budget on their own symbol only, each capped at that symbol's figure; never the
        unknown bucket or an in-flight opening (review P1). On error the budget stays over-counted (the safe side)."""
        def free(state: Dict[str, Any]) -> Optional[str]:
            for sym, amount in rows:
                left = _EXACT.subtract(state["by_symbol"].get(sym, Decimal(0)), min(amount, state["by_symbol"].get(sym, Decimal(0))))
                if left > 0:
                    state["by_symbol"][sym] = left
                else:
                    state["by_symbol"].pop(sym, None)
            return None
        try:
            self._mutate(rail_id, "REDUCTION_FILLED", JOURNAL_LOCK_TIMEOUT_S, free)
        except FleetJournalError as exc:
            return {"ok": False, "code": exc.code}
        return {"ok": True, "code": None}

    def _day_loss_refusal(self, rail_id: str) -> Optional[str]:
        if rail_id not in self._loss_latched:
            state, err = probe_flag(self._latch_path(rail_id))
            if state == "active":
                self._loss_latched[rail_id] = "DAY_LOSS_LATCH_FILE"
            elif state != "absent" or err is not None:
                return f"DAY_LOSS_LATCH_UNKNOWN_FAIL_CLOSED:{err}"
        if rail_id in self._loss_latched:
            return "DAY_LOSS_LATCHED_CLOSE_ONLY"
        reading, now = self._day_pnl.get(rail_id), self._now_dt()
        if reading is None or reading[0].date() != now.date() or not 0 <= (now - reading[0]).total_seconds() <= DAY_PNL_MAX_AGE_S:
            return "DAY_PNL_UNKNOWN_FAIL_CLOSED"
        return None

    def _full_rail(self, rail_id: str) -> None:
        if not self.full_mode or rail_id not in self._budgets:
            raise FleetJournalError("OPEN_BUDGET_NOT_SET")

    def sync_venue_open_notional(self, rail_id: str, notional_usd: Any) -> Dict[str, Any]:
        """Venue truth replaces the tracked open notional. A {symbol: usd} map (positions plus resting openings) replaces
        open_by_symbol and clears the unknown bucket; one USD figure replaces the unknown bucket and clears the map. Unresolved
        in-flight openings are KEPT (total = venue + unresolved): only a lookup of that order id clears one (resolve_inflight)."""
        try:
            self._full_rail(rail_id)
            if isinstance(notional_usd, Mapping):
                if len(notional_usd) > MAX_BUDGET_ENTRIES:
                    raise ValueError("too many symbols")
                by: Dict[str, Decimal] = {}
                for sym, v in notional_usd.items():
                    if not isinstance(sym, str) or not _SYMBOL_RE.fullmatch(sym):
                        raise ValueError("symbol")
                    amount = _strict_decimal(v, "venue_open_notional_usd", lo=Decimal(0), hi=MAX_NOTIONAL_USD)
                    if amount > 0:
                        by[sym] = amount
                unknown = Decimal(0)
            else:
                by, unknown = {}, _strict_decimal(notional_usd, "venue_open_notional_usd", lo=Decimal(0), hi=MAX_NOTIONAL_USD)
            out: Dict[str, Decimal] = {}

            def sync(state: Dict[str, Any]) -> Optional[str]:
                state["by_symbol"], state["unknown"] = by, unknown
                out["total"] = _open_total(state)
                return None
            self._mutate(rail_id, "VENUE_SYNC", JOURNAL_LOCK_WAIT_S, sync, recover=True)
        except ValueError:
            return {"ok": False, "code": "VENUE_OPEN_NOTIONAL_INVALID"}
        except FleetJournalError as exc:
            return {"ok": False, "code": exc.code}
        return {"ok": True, "open_notional_usd": format(out["total"], "f")}

    def resolve_inflight(self, rail_id: str, client_id: str, open_notional_usd: Any) -> Dict[str, Any]:
        """Call ONLY with the answer of a venue lookup of that order id (lookup first, never assume): the order's open notional at
        the venue now (filled plus resting, "0" when the venue holds nothing for it). The unresolved reservation leaves flight and
        that figure is added to its symbol."""
        try:
            self._full_rail(rail_id)
            value = _strict_decimal(open_notional_usd, "lookup_open_notional_usd", lo=Decimal(0), hi=MAX_NOTIONAL_USD)
            if not isinstance(client_id, str) or not _CLIENT_ID_RE.fullmatch(client_id):
                raise ValueError("client_id")

            def resolve(state: Dict[str, Any]) -> Optional[str]:
                row = state["inflight"].pop(client_id, None)
                if row is None:
                    return "INFLIGHT_ORDER_ID_UNKNOWN"
                if value > 0:
                    state["by_symbol"][row[0]] = _EXACT.add(state["by_symbol"].get(row[0], Decimal(0)), value)
                return None
            err = self._mutate(rail_id, "INFLIGHT_RESOLVED_BY_LOOKUP", JOURNAL_LOCK_WAIT_S, resolve)
        except ValueError:
            return {"ok": False, "code": "LOOKUP_ANSWER_INVALID"}
        except FleetJournalError as exc:
            return {"ok": False, "code": exc.code}
        return {"ok": err is None, "code": err}

    def record_reduction(self, rail_id: str, symbol: str, filled_notional_usd: Any) -> Dict[str, Any]:
        """A reduction's venue-reported FILLED notional frees budget on that symbol only, capped at the symbol's tracked figure. Call
        it only after every reduction of the cycle was sent: it may wait on the budget lock (review P2-2)."""
        try:
            self._full_rail(rail_id)
            if not isinstance(symbol, str) or not _SYMBOL_RE.fullmatch(symbol):
                raise ValueError("symbol")
            amount = _strict_decimal(filled_notional_usd, "filled_notional_usd", lo=Decimal(0), hi=MAX_NOTIONAL_USD)
        except (ValueError, FleetJournalError) as exc:
            return {"ok": False, "code": getattr(exc, "code", "REDUCTION_NOTIONAL_INVALID")}
        return self._free(rail_id, [(symbol, amount)])

    def _write_latch_file(self, rail_id: str, doc: Dict[str, Any]) -> bool:
        """True when the DAY_LOSS_LATCH_<RAIL> file exists afterwards (already there, or written now)."""
        path = self._latch_path(rail_id)
        try:
            state, err = probe_flag(path)
            if state == "active":
                return True
            if (state, err) == ("absent", None) and _symlink_refusal(path, with_bak=False) is None:
                write_durable(path, _canon(doc), backup=False)
                return True
        except Exception:
            pass
        return False

    def _restore_unwritten_latches(self) -> None:
        """Restart (review P3): a DAY_LOSS_LATCH journal entry whose file write failed (a full disk), not consumed by a later
        DAY_LOSS_LATCH_FILE_WRITTEN, re-latches the rail in memory; the file write is retried so the owner can clear it as usual."""
        pending: Dict[str, str] = {}
        for line in list(self.journal._lines):
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            p = entry.get("payload") if isinstance(entry, dict) else None
            if not isinstance(p, dict) or p.get("rail_id") not in self._loss_limits:
                continue
            if entry.get("kind") == "DAY_LOSS_LATCH" and p.get("latch_file_write_failed") is True:
                pending[p["rail_id"]] = _clean(p.get("reason"), 120)
            elif entry.get("kind") == "DAY_LOSS_LATCH_FILE_WRITTEN":
                pending.pop(p["rail_id"], None)
        for rail, reason in sorted(pending.items()):
            self._loss_latched[rail] = f"DAY_LOSS_LATCH_JOURNAL:{reason}"
            doc = {"rail_id": rail, "reason": reason, "latched_at_utc": self._now(), "restored_from_journal": True}
            if self._write_latch_file(rail, doc):
                try:
                    self.journal.append("DAY_LOSS_LATCH_FILE_WRITTEN", {"rail_id": rail}, self._now(),
                                        lock_timeout_s=JOURNAL_LOCK_TIMEOUT_S)
                except FleetJournalError:
                    pass

    def update_day_pnl(self, rail_id: str, realised_usd: Any, marked_usd: Any, as_of_utc: Any) -> Dict[str, Any]:
        """Today's (UTC day) realised P&L plus the mark of what is open, signed USD, as of as_of_utc (an aware datetime: when the
        figure was true, not when it was passed on). A reading admits openings only while 0 <= now - as_of <= DAY_PNL_MAX_AGE_S on the
        same UTC day. A loss reaching the rail's day_loss_limit_usd latches the rail close-only whatever the reading's age, in memory
        and durably (DAY_LOSS_LATCH_<RAIL>), until the owner removes the file and restarts. An invalid reading drops the last one."""
        limit = self._loss_limits.get(rail_id)
        if not self.full_mode or limit is None:
            return {"ok": False, "code": "DAY_LOSS_LIMIT_NOT_SET"}
        try:
            if not isinstance(as_of_utc, datetime) or as_of_utc.utcoffset() is None:
                raise ValueError("as_of_utc must be an aware datetime")
            as_of = as_of_utc.astimezone(timezone.utc)
            total = _EXACT.add(_strict_decimal(realised_usd, "realised_usd", lo=-MAX_NOTIONAL_USD, hi=MAX_NOTIONAL_USD),
                               _strict_decimal(marked_usd, "marked_usd", lo=-MAX_NOTIONAL_USD, hi=MAX_NOTIONAL_USD))
        except (ValueError, ArithmeticError, OverflowError):
            self._day_pnl.pop(rail_id, None)
            return {"ok": False, "code": "DAY_PNL_INVALID"}
        self._day_pnl[rail_id] = (as_of, total)
        if -total >= limit and rail_id not in self._loss_latched:
            reason = f"DAY_LOSS_LIMIT:{as_of.date().isoformat()}:{total}<=-{limit}"
            self._loss_latched[rail_id] = reason
            doc: Dict[str, Any] = {"rail_id": rail_id, "reason": reason, "latched_at_utc": self._now()}
            if not self._write_latch_file(rail_id, doc):  # the in-process latch still holds; the journal record says so (P3)
                doc["latch_file_write_failed"] = True
            try:
                self.journal.append("DAY_LOSS_LATCH", doc, self._now(), lock_timeout_s=JOURNAL_LOCK_TIMEOUT_S)
            except FleetJournalError:
                pass
        return {"ok": True, "day_pnl_usd": str(total), "latched": rail_id in self._loss_latched}

    def _poll_rail_risk(self) -> None:
        """FULL, once per live cycle, after every reduction was sent and before any opening: per rail a handler's
        lookup_order_open_notional_usd(client_id) for each SENT unresolved opening (None: still unknown), venue_open_notional_usd()
        (venue truth: a {symbol: usd} map or one figure) and day_pnl_usd() -> (realised, marked, as_of_utc). A failing venue read
        refuses that rail's openings this cycle; a failing P&L read drops the reading; a failing lookup keeps the order counted."""
        self._venue_read_error = {}
        for rail, h in self._handlers.items():
            if rail not in self._budgets:
                continue
            lookup = getattr(h, "lookup_order_open_notional_usd", None)
            read_open, read_pnl = getattr(h, "venue_open_notional_usd", None), getattr(h, "day_pnl_usd", None)
            if callable(lookup):
                self._resolve_by_lookup(rail, lookup)
            if callable(read_open):
                try:
                    res = self.sync_venue_open_notional(rail, read_open())
                except Exception as exc:
                    res = {"ok": False, "code": f"VENUE_READ_ERROR:{type(exc).__name__}"}
                if not res["ok"]:
                    self._venue_read_error[rail] = _clean(res["code"], 80)
            if callable(read_pnl):
                try:
                    realised, marked, as_of = read_pnl()
                    self.update_day_pnl(rail, realised, marked, as_of)
                except Exception:
                    self._day_pnl.pop(rail, None)

    def _resolve_by_lookup(self, rail_id: str, lookup: Callable[[str], Any]) -> None:
        try:
            with self._rail_lock(rail_id, JOURNAL_LOCK_WAIT_S):
                ids = sorted(c for c, row in self._read_open(rail_id)["inflight"].items() if row[2] is True)
        except FleetJournalError:
            return
        for cid in ids:                                   # only orders whose send finished unconfirmed (never one being sent now)
            try:
                answer = lookup(cid)
            except Exception:                             # cannot be asked: stays unresolved and counted
                continue
            if answer is not None:
                self.resolve_inflight(rail_id, cid, answer)

    def _halt_check(self) -> Optional[str]:
        """None only when no latch is set AND GLOBAL_HALT reads as cleanly absent; otherwise the reason (fail closed)."""
        if self._halt_latch.is_set():
            return "HALT_LATCHED"
        state, err = probe_flag(self.global_halt_path)
        if state == "absent" and err is None:
            return None
        if state == "active":
            return "GLOBAL_HALT_ACTIVE"
        return f"GLOBAL_HALT_UNKNOWN_FAIL_CLOSED:{err}"

    def _fleet_block_reasons(self) -> Tuple[List[str], Dict[str, Any]]:
        reasons: List[str] = []
        halt_state, halt_err = probe_flag(self.global_halt_path)
        if self._halt_latch.is_set():
            reasons.append("HALT_LATCHED")
        if halt_state == "active":
            reasons.append("GLOBAL_HALT_ACTIVE")
        elif halt_state != "absent" or halt_err is not None:
            reasons.append(f"GLOBAL_HALT_UNKNOWN_FAIL_CLOSED:{halt_err}")
        if self.journal.broken:
            reasons.append("JOURNAL_CHAIN_BROKEN")
        master = self.master_armed()
        if not master:
            reasons.append("MASTER_NOT_ARMED")
        gates = {"master_armed": master, "halt_latched": self._halt_latch.is_set(), "halt_reason": self._halt_reason,
                 "global_halt_file": halt_state, "global_halt_error": halt_err, "journal_ok": self.journal.broken is None,
                 "journal_error": self.journal.broken}
        return reasons, gates

    # ---- Center Book
    @staticmethod
    def _center_book(intents: Sequence[StrategyIntent]) -> Tuple[Dict[str, Any], Set[Tuple[str, str]]]:
        symbols: Dict[str, Dict[str, Decimal]] = {}
        sides: Dict[Tuple[str, str], Set[str]] = {}
        for it in intents:
            row = symbols.setdefault(it.symbol, {"buy": Decimal(0), "sell": Decimal(0)})
            key = "buy" if it.side == "BUY" else "sell"
            row[key] = _EXACT.add(row[key], it.notional_usd)
            if not it.reduce_only:
                sides.setdefault((it.rail_id, it.symbol), set()).add(it.side)
        crossed = {k for k, v in sides.items() if len(v) == 2}
        rows: Dict[str, Dict[str, str]] = {}
        gross = net_abs = Decimal(0)
        for sym, r in sorted(symbols.items()):
            g = _EXACT.add(r["buy"], r["sell"])
            net = _EXACT.subtract(r["buy"], r["sell"])
            gross, net_abs = _EXACT.add(gross, g), _EXACT.add(net_abs, abs(net))
            rows[sym] = {"gross_buy_usd": str(r["buy"]), "gross_sell_usd": str(r["sell"]), "net_usd": str(net),
                         "internalizable_usd": str(_EXACT.subtract(g, abs(net)))}
        out = {
            "symbols": rows,
            "gross_usd": str(gross), "net_abs_usd": str(net_abs), "internalizable_usd": str(_EXACT.subtract(gross, net_abs)),
            "crossed_same_rail": [[r, s] for r, s in sorted(crossed)],
        }
        return out, crossed

    # ---- cycle
    def run_cycle(self, intents: Sequence[StrategyIntent]) -> Dict[str, Any]:
        if isinstance(intents, (str, bytes)) or not isinstance(intents, (list, tuple)):
            raise TypeError("intents must be a list of StrategyIntent")
        for it in intents:
            if not isinstance(it, StrategyIntent):
                raise TypeError("every intent must be a StrategyIntent")
        with self._cycle_lock:
            self._cycle_seq += 1
            ts = self._now()
            live = self.mode == MODE_LIVE_OWNER_ARMED
            journal_errors: List[str] = []
            refresh_err = self.journal.refresh()               # see other writers' dispatches before evaluating
            if refresh_err:
                journal_errors.append(f"REFRESH:{refresh_err}")
            ordered = sorted(intents, key=lambda i: (VENUE_RAILS.index(i.rail_id), i.intent_id))
            fleet_reasons, gates = self._fleet_block_reasons()
            book, crossed = self._center_book(ordered)
            used: Dict[str, Decimal] = {r: Decimal(0) for r in VENUE_RAILS}
            seen: Set[str] = set()
            decisions: List[Dict[str, Any]] = []
            for it in ordered:
                reasons = [] if it.reduce_only else list(fleet_reasons)
                if it.intent_id in seen:
                    reasons.append("DUPLICATE_INTENT_ID_IN_BATCH")
                elif self.journal.was_dispatched(it.intent_id) or it.intent_id in self._fallback_dispatched:
                    reasons.append("DUPLICATE_INTENT_ID_ALREADY_DISPATCHED")
                seen.add(it.intent_id)
                if it.rail_id in LIVE_LOCKED_RAILS:
                    reasons.append(f"RAIL_LIVE_LOCKED:{LIVE_LOCKED_RAILS[it.rail_id]}")
                handler = self._handlers.get(it.rail_id)
                has_fn = (callable(getattr(handler, "reduce", None)) or callable(getattr(handler, "submit", None))
                          if it.reduce_only else callable(getattr(handler, "submit", None)))
                if handler is None or not has_fn:
                    reasons.append("NO_RAIL_HANDLER")
                if not it.reduce_only:
                    if not self.venue_armed(it.rail_id):
                        reasons.append("VENUE_NOT_ARMED")
                    cap = self._caps.get(it.rail_id)
                    if cap is None or cap <= 0:
                        reasons.append("VENUE_CAP_NOT_SET")
                    if it.proof_gate_passed is not True:
                        reasons.append("PROOF_GATE_NOT_PASSED")
                    if it.expected_slippage_bps > it.max_slippage_bps:
                        reasons.append("SLIPPAGE_ABOVE_LIMIT")
                    if (it.rail_id, it.symbol) in crossed:
                        reasons.append("CENTER_BOOK_CROSS_SAME_RAIL")
                    if cap is not None and cap > 0 and _EXACT.add(used[it.rail_id], it.notional_usd) > cap:
                        reasons.append("VENUE_CAP_EXCEEDED")
                if not reasons and not it.reduce_only:
                    used[it.rail_id] = _EXACT.add(used[it.rail_id], it.notional_usd)
                decisions.append({
                    "intent_id": it.intent_id, "rail_id": it.rail_id, "strategy_id": it.strategy_id, "symbol": it.symbol,
                    "side": it.side, "notional_usd": str(it.notional_usd), "reduce_only": it.reduce_only,
                    "client_id": it.client_id, "live_block_reasons": reasons, "would_dispatch_live": not reasons,
                    "status": ("DISPATCH_PENDING" if not reasons else "BLOCKED") if live else "SHADOW_EVALUATED",
                })
            if live:
                self._dispatch(ordered, decisions, ts, journal_errors)
            admitted: Dict[str, Decimal] = {r: Decimal(0) for r in VENUE_RAILS}
            for it, d in zip(ordered, decisions):
                counted = d["status"] in _LIVE_RISK_STATES if live else d["would_dispatch_live"]
                if counted and not it.reduce_only:
                    admitted[it.rail_id] = _EXACT.add(admitted[it.rail_id], it.notional_usd)
            at_risk = _dsum(it.notional_usd for it, d in zip(ordered, decisions)
                            if d["status"] in _LIVE_RISK_STATES and not it.reduce_only)
            report = {
                "module": MODULE_ID, "mode": self.mode, "cycle_seq": self._cycle_seq, "ts_utc": ts,
                "live_order_capable": LIVE_ORDER_CAPABLE, "gates": {**gates, "fleet_block_reasons": fleet_reasons},
                "rails": self._rail_summary(ordered, decisions, admitted),
                "center_book": book, "decisions": decisions,
                "armed_rails": [r for r in VENUE_RAILS if self.venue_armed(r) and r not in LIVE_LOCKED_RAILS],
                "live_capital_at_risk_usd": str(at_risk),
            }
            try:
                self.journal.append("CYCLE", {"mode": self.mode, "cycle_seq": self._cycle_seq,
                                              "fleet_block_reasons": fleet_reasons,
                                              "decisions": [{k: d[k] for k in ("intent_id", "rail_id", "status", "client_id")}
                                                            for d in decisions],
                                              "live_capital_at_risk_usd": str(at_risk)}, ts)
            except FleetJournalError as exc:
                journal_errors.append(exc.code)
            report["journal"] = {"ok": self.journal.broken is None and not journal_errors, "errors": journal_errors,
                                 "entries": self.journal.entries}
            return report

    @staticmethod
    def _block(d: Dict[str, Any], reasons: List[str]) -> None:
        d.update(status="BLOCKED", live_block_reasons=reasons, would_dispatch_live=False)

    def _dispatch(self, ordered: Sequence[StrategyIntent], decisions: List[Dict[str, Any]], ts: str,
                  journal_errors: List[str]) -> None:
        pairs = list(zip(ordered, decisions))
        if not self.full_mode:
            self._dispatch_pass(pairs, ts, journal_errors, None)
            return
        # FULL (L6d, review P2-2): every reduction is sent first. Their budget releases, the venue / P&L / lookup poll and every
        # budget lock come only after the last reduction is out, then the openings.
        freed: Dict[str, List[Tuple[Dict[str, Any], str, Decimal]]] = {}
        self._dispatch_pass([p for p in pairs if p[0].reduce_only], ts, journal_errors, freed)
        for rail, rows in freed.items():
            res = self._free(rail, [(sym, amount) for _d, sym, amount in rows])
            for d, _sym, _amount in rows:
                d["open_budget"] = dict(res)
        self._poll_rail_risk()
        self._dispatch_pass([p for p in pairs if not p[0].reduce_only], ts, journal_errors, None)

    def _dispatch_pass(self, pairs: Sequence[Tuple[StrategyIntent, Dict[str, Any]]], ts: str, journal_errors: List[str],
                       freed: Optional[Dict[str, List[Tuple[Dict[str, Any], str, Decimal]]]]) -> None:
        stop: Optional[str] = None
        for it, d in pairs:
            if d["status"] != "DISPATCH_PENDING":
                continue
            if stop is not None and not it.reduce_only:
                self._block(d, [stop])
                continue
            if not it.reduce_only:
                halt = self._halt_check()                         # latch and GLOBAL_HALT, before the write-ahead record
                if halt:
                    self._block(d, ["HALTED_BEFORE_WRITE_AHEAD", halt])
                    continue
            reserved = self.full_mode and not it.reduce_only
            if reserved:                                          # FULL: durable open-notional budget + day-loss latch
                refusal = self._reserve_opening(it)
                if refusal:
                    self._block(d, [refusal])
                    continue
            order = {"rail_id": it.rail_id, "intent_id": it.intent_id, "client_id": it.client_id,
                     "strategy_id": it.strategy_id, "symbol": it.symbol, "side": it.side, "notional_usd": it.notional_usd,
                     "reduce_only": it.reduce_only, "max_slippage_bps": it.max_slippage_bps}
            lock_s = JOURNAL_LOCK_TIMEOUT_S if it.reduce_only else JOURNAL_LOCK_WAIT_S
            try:
                self.journal.append("LIVE_DISPATCH_INTENT", dict(order), ts, lock_timeout_s=lock_s,
                                    require_new_intent=it.intent_id)
            except FleetJournalError as exc:
                if exc.code == "DUPLICATE_INTENT_ID_ALREADY_DISPATCHED":   # another process/instance got there first
                    self._block(d, [exc.code])
                    if reserved:
                        self._settle_opening(it, d, "RELEASE")
                    continue
                journal_errors.append(exc.code)
                if not it.reduce_only:
                    stop = f"JOURNAL_WRITE_FAILED:{exc.code}"
                    self._block(d, [stop])
                    if reserved:
                        self._settle_opening(it, d, "RELEASE")
                    continue
                d["write_ahead_error"] = exc.code
                self._fallback_dispatched.add(it.intent_id)
            halt = None if it.reduce_only else self._halt_check()          # and again immediately before submit
            ack: Any = None
            if halt:
                self._block(d, ["HALT_LATCHED_BEFORE_SUBMIT", halt])
                result_status = "BLOCKED_HALT_BEFORE_SUBMIT"
            else:
                try:
                    handler = self._handlers[it.rail_id]
                    reduce_fn = getattr(handler, "reduce", None) if it.reduce_only else None
                    ack = reduce_fn(dict(order)) if callable(reduce_fn) else handler.submit(dict(order))
                    if isinstance(ack, Mapping) and ack.get("sent") is False:   # the handler refused it: nothing left (review P1-3)
                        detail = ack.get("detail") or ack.get("reasons") or []
                        why = [_clean(r, 120) for r in detail if isinstance(r, str)] if isinstance(detail, (list, tuple)) else []
                        self._block(d, ["BLOCKED_AT_HANDLER"] + why)
                        d["ack_type"] = type(ack).__name__
                    elif isinstance(ack, Mapping) and ack.get("rail_outcome") == "SEND_UNCONFIRMED":
                        d.update(status="DISPATCH_ERROR_UNCONFIRMED", error="SendUnconfirmed", ack_type=type(ack).__name__)
                    else:
                        d.update(status="DISPATCHED", ack_type=type(ack).__name__)
                except Exception as exc:                       # outcome unknown: journaled, never resent (L2)
                    d.update(status="DISPATCH_ERROR_UNCONFIRMED", error=type(exc).__name__)
                result_status = "BLOCKED_AT_HANDLER" if d["status"] == "BLOCKED" else d["status"]
            if reserved:                                          # FULL opening: settle, keep in flight, or give it back
                self._settle_opening(it, d, {"DISPATCHED": "SETTLE", "DISPATCH_ERROR_UNCONFIRMED": "UNCONFIRMED"}.get(
                    d["status"], "RELEASE"))
            elif freed is not None and it.reduce_only and d["status"] in _LIVE_RISK_STATES:
                fill = _reported_fill_usd(ack)                    # only a venue-reported fill frees budget (review P2-4)
                if fill is not None:                              # released after every reduction is sent (review P2-2)
                    freed.setdefault(it.rail_id, []).append((d, it.symbol, fill))
            try:
                self.journal.append("LIVE_DISPATCH_RESULT", {"intent_id": it.intent_id, "client_id": it.client_id,
                                                             "status": result_status}, ts, lock_timeout_s=lock_s)
            except FleetJournalError as exc:
                journal_errors.append(exc.code)

    def _rail_summary(self, ordered: Sequence[StrategyIntent], decisions: List[Dict[str, Any]],
                      admitted: Dict[str, Decimal]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for rail in VENUE_RAILS:
            rows = [(it, d) for it, d in zip(ordered, decisions) if it.rail_id == rail]
            notional = _dsum(it.notional_usd for it, _ in rows)
            weighted = Decimal(0)
            for it, _ in rows:
                weighted = _TELEMETRY.add(weighted, _TELEMETRY.multiply(it.notional_usd, it.expected_slippage_bps))
            avg = _TELEMETRY.divide(weighted, notional).quantize(_BPS_QUANTUM, context=_TELEMETRY) if notional > 0 else None
            cap = self._caps.get(rail)
            out[rail] = {
                "armed": self.venue_armed(rail), "live_locked": LIVE_LOCKED_RAILS.get(rail),
                "arm_env": venue_arm_env(rail), "cap_usd": str(cap) if cap is not None else None,
                "handler_registered": rail in self._handlers, "intents": len(rows), "gross_notional_usd": str(notional),
                "admitted_notional_usd": str(admitted[rail]),
                "dispatched": sum(1 for _, d in rows if d["status"] == "DISPATCHED"),
                "unconfirmed": sum(1 for _, d in rows if d["status"] == "DISPATCH_ERROR_UNCONFIRMED"),
                "blocked": sum(1 for _, d in rows if d["status"] == "BLOCKED"),
                "slippage": {"max_expected_bps": str(max((it.expected_slippage_bps for it, _ in rows), default=Decimal(0))),
                             "notional_weighted_expected_bps": str(avg) if avg is not None else None,
                             "above_limit": sum(1 for it, _ in rows if it.expected_slippage_bps > it.max_slippage_bps)},
            }
        return out

    # ---- emergency halt
    def emergency_global_halt(self, reason: str) -> Dict[str, Any]:
        """Latch -> GLOBAL_HALT file -> halt()+flatten() to every registered rail -> journal. Never raises, never gated (L3)."""
        self._halt_latch.set()
        try:
            clean_reason = _clean(reason) or "unspecified"
        except Exception:                                 # pragma: no cover - _clean handles any object
            clean_reason = "unspecified"
        self._halt_reason = clean_reason
        ts = self._now()
        report: Dict[str, Any] = {"halt_latched": True, "reason": clean_reason, "ts_utc": ts, "mode": self.mode}
        try:
            refusal = _symlink_refusal(self.global_halt_path, with_bak=False)
            if refusal:
                report["global_halt_file"] = {"written": False, "code": f"GLOBAL_HALT_{refusal}_REFUSED"}
            else:
                doc = {"triggered_at_utc": ts, "source": "universal_fleet_launcher", "reason": clean_reason}
                write_durable(self.global_halt_path, _canon(doc), backup=False)
                report["global_halt_file"] = {"written": True, "code": "GLOBAL_HALT_WRITTEN"}
        except Exception as exc:
            report["global_halt_file"] = {"written": False, "code": f"GLOBAL_HALT_WRITE_FAILED:{type(exc).__name__}"}
        rails: Dict[str, Any] = {}
        for rail in VENUE_RAILS:
            handler = self._handlers.get(rail)
            if handler is None:
                rails[rail] = {"halt": "NO_HANDLER_REGISTERED", "flatten": "NO_HANDLER_REGISTERED"}
                continue
            row: Dict[str, str] = {}
            for signal in ("halt", "flatten"):
                try:
                    getattr(handler, signal)(clean_reason)
                    row[signal] = "DISPATCHED"
                except Exception as exc:
                    row[signal] = f"HANDLER_ERROR:{type(exc).__name__}"
            rails[rail] = row
        report["rails"] = rails
        try:
            self.journal.append("EMERGENCY_GLOBAL_HALT", {"reason": clean_reason, "global_halt_file": report["global_halt_file"],
                                                          "rails": rails}, ts, lock_timeout_s=JOURNAL_LOCK_TIMEOUT_S)
            report["journal"] = {"ok": True}
        except Exception as exc:
            report["journal"] = {"ok": False, "error": exc.code if isinstance(exc, FleetJournalError) else type(exc).__name__}
        return report

    def status(self) -> Dict[str, Any]:
        reasons, gates = self._fleet_block_reasons()
        return {"module": MODULE_ID, "mode": self.mode, "live_order_capable": LIVE_ORDER_CAPABLE, "rails": list(VENUE_RAILS),
                "gates": {**gates, "fleet_block_reasons": reasons},
                "armed_rails": [r for r in VENUE_RAILS if self.venue_armed(r) and r not in LIVE_LOCKED_RAILS],
                "live_locked_rails": dict(LIVE_LOCKED_RAILS), "handlers": sorted(self._handlers),
                "caps_usd": {r: str(c) for r, c in sorted(self._caps.items())}, "journal_entries": self.journal.entries,
                "full_mode": self.full_mode, "open_budget_usd": {r: str(c) for r, c in sorted(self._budgets.items())},
                "day_loss_limit_usd": {r: str(c) for r, c in sorted(self._loss_limits.items())},
                "day_loss_latched": dict(sorted(self._loss_latched.items()))}


__all__ = [
    "LIVE_ORDER_CAPABLE", "TESTNET_ALLOWED", "VENUE_RAILS", "MODE_SHADOW_DRY_RUN", "MODE_LIVE_OWNER_ARMED", "MASTER_ARM_ENV", "GLOBAL_HALT_NAME",
    "JOURNAL_NAME", "LIVE_LOCKED_RAILS", "venue_arm_env", "StrategyIntent", "UniversalFleetLauncher", "FleetJournal",
    "FleetJournalError", "verify_fleet_journal", "probe_flag",
]
