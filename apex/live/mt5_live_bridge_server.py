"""Wave 60 PR-B4: IC Markets MT5 live bridge server, the authenticated hop between Mt5BridgeTransport and ApexLiveBridgeEA.

What it is. Mt5BridgeTransport (apex/live/deribit_mt5_pred_transports.py) hands an order to an injected ipc_send(bytes) and asks for
results through ipc_lookup(comment). Mt5BridgeHttpAdapter supplies exactly those two callables (adapter.transport_kwargs()), signs
every call with HMAC-SHA256 and hands it to Mt5LiveBridgeServer: in the same process, or over Mt5LocalHttpBridgeServer, a stdlib
ThreadingHTTPServer that binds 127.0.0.1 only. The server re-checks the command and writes it into the EA's own file bridge, byte for
byte what the transport itself would write, so the shipped EA (apex/live/mt5_ea/ApexLiveBridgeEA.mq5, contract pinned by
apex/live/mt5_ea_verifier.py) runs it unchanged:

  inbox/<comment>.json      the command (APEX -> EA), written own-temp-name + atomic replace (fsutil.write_durable); <comment>.claim
                            beside it is the exclusive "ever sent" marker shared with the transport's own file mode
  outbox/<comment>.json     the EA's ack (EA -> APEX), returned raw to the transport, which normalises it (normalize_mt5_result)
  heartbeat.json            the EA's telemetry (trade_mode, margin_mode, equity, balance, free_margin, symbol_specs bid / ask, ...),
                            rewritten every timer tick (250 ms default); its age is its mtime on this PC's clock
  GLOBAL_HALT               HALT control file: the EA refuses every opening and cancels its pending orders; reductions still run
  FLATTEN                   this server's flatten record: openings stay refused here while it exists
  bridge_wal/<comment>.json this server's write-ahead journal: INTENT before the claim, QUEUED after the command is in the inbox
  cancelled/<comment>.json  an opening this server pulled out of the inbox before the EA took it

Wire protocol (schema MT5_BRIDGE_SCHEMA). A request is {"schema", "payload", "sig"}: payload is the exact text signed, the canonical
JSON of {"schema", "kind": "request", "command", "nonce", "ts_ms", "body"}; sig is the hex HMAC-SHA256 of the payload bytes under
APEX_MT5_BRIDGE_HMAC_SECRET (read from the environment only, at least 32 characters, never logged, returned or written). The server
checks the signature with hmac.compare_digest BEFORE it parses the payload, then the freshness window (|now - ts_ms| <= 5000 ms) and
that the 128-bit random nonce was never seen inside it (replay). The answer is signed the same way with kind "response" and the
request's nonce echoed, and the adapter checks all three before it believes a word. A request that fails authentication gets an
unsigned {"error": <reason>} with HTTP 401 and changes nothing.

Commands: send (the transport's command envelope, rebuilt here with build_mt5_command and refused unless identical, digest included),
lookup, heartbeat, halt, cancel (an opening still in the inbox; a reduction is never cancelled), close_all_flatten.

Gates on an OPENING, all on this server's side and on top of the transport's and the EA's own:
  1. allow_io=True (default False: nothing is read or written at all) and the server's arming flag APEX_MT5_LIVE_BRIDGE_ARMED exactly
     "1" (unset by default: openings refused BRIDGE_DISARMED);
  2. no GLOBAL_HALT / FLATTEN file;
  3. a deadman heartbeat no older than max_heartbeat_age_ms (5000) and not from the future (BridgeHeartbeatStale otherwise);
  4. never a CONTEST account; REAL only when require_real_account (the default), DEMO only when shadow_demo_verification; the margin
     mode the server was built for; terminal connected; the EA not halted;
  5. the stop loss (and any take profit) on the protective side of the EA's live quote: BUY sl < bid (tp > ask), SELL sl > ask (tp < bid);
  6. the command not expired and not stamped in the future on this PC's clock.
Reductions, cancels, lookups, heartbeats, halt and close_all_flatten pass none of 1-6 except allow_io: a risk reduction always goes.

Idempotency, lookup first. Before any write the comment is looked for in outbox, the EA journal, inbox, claim, this server's WAL and
the heartbeat's open positions (by comment, when the EA lists them): found means DUPLICATE_CLOID and nothing is written. Every folder
and file touched is refused when it is a symlink or junction, and the claim is created O_EXCL (O_NOFOLLOW where the OS has it).

LIVE_ORDER_CAPABLE is False: no live entry point imports this module (tests/test_live_reachability.py). Running it against a real
account, arming any of its three flags (this server, the transport, the EA's InpLiveArmed) and choosing REAL over DEMO are the
owner's decisions alone.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import os
import re
import secrets
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

from apex import fsutil

from . import deribit_mt5_pred_transports as T

LIVE_ORDER_CAPABLE = False             # no live entry point imports this module
STRICT_MAINNET_ONLY = True             # owner directive 2026-12-02: no testnet; DEMO only as explicit shadow verification
EXECUTION_MODE = "DISARMED_BRIDGE_SERVER"

MT5_BRIDGE_SCHEMA = "apex.mt5_live_bridge.v1"
EA_COMMAND_SCHEMA = T.MT5_BRIDGE_SCHEMA            # what the EA reads in inbox/<comment>.json
HMAC_SECRET_ENV = "APEX_MT5_BRIDGE_HMAC_SECRET"
HMAC_SECRET_MIN_LEN = 32
ARMED_ENV = "APEX_MT5_LIVE_BRIDGE_ARMED"
LOOPBACK_HOST = "127.0.0.1"
HTTP_PATH = "/apex/mt5-bridge/v1"
MAX_REQUEST_AGE_MS = 5_000
MAX_HEARTBEAT_AGE_MS = 5_000
HEARTBEAT_FUTURE_SLACK_MS = 1_000
MAX_REQUEST_BYTES = 65_536
MAX_RESPONSE_BYTES = 1_048_576
EA_CMD_MAX_BYTES = 4_096                           # the EA's APEX_CMD_MAX_BYTES
EA_MAX_TTL_MS = 300_000                            # the EA's APEX_MAX_TTL_MS
MAX_NONCES = 100_000
MAX_FLATTEN_POSITIONS = 256                        # the EA's MAX_REDUCTIONS_PER_TICK
HTTP_SOCKET_TIMEOUT_S = 5.0
MAX_CONCURRENT_HTTP = 16
WAL_SCHEMA = "apex.mt5_live_bridge.wal.v1"

INBOX, OUTBOX, EA_JOURNAL, WAL_DIR, CANCELLED_DIR = "inbox", "outbox", "journal", "bridge_wal", "cancelled"
HEARTBEAT_FILE, HALT_FILE, HALT_FILE_TXT, FLATTEN_FILE = "heartbeat.json", "GLOBAL_HALT", "GLOBAL_HALT.txt", "FLATTEN"
COMMANDS = ("send", "lookup", "heartbeat", "halt", "cancel", "close_all_flatten")
BODY_KEYS: Dict[str, Tuple[str, ...]] = {"send": ("command",), "lookup": ("comment",), "heartbeat": (), "halt": ("reason",),
                                         "cancel": ("comment",), "close_all_flatten": ("flatten_id", "positions")}
EA_COMMAND_KEYS = ("schema", "cloid", "comment", "magic", "action", "symbol", "side", "volume", "sl", "tp", "position_ticket",
                   "reduce_only", "deviation_points", "created_ms", "expires_ms", "digest")
_REQUEST_KEYS = frozenset({"schema", "kind", "command", "nonce", "ts_ms", "body"})
_RESPONSE_KEYS = frozenset({"schema", "kind", "command", "nonce", "ts_ms", "ok", "reason", "result"})
_ENVELOPE_KEYS = frozenset({"schema", "payload", "sig"})
_NONCE_RE = re.compile(r"[0-9a-f]{32}")
_SIG_RE = re.compile(r"[0-9a-f]{64}")
_FLATTEN_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,24}")
_REASON_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_STALE_REASONS = frozenset({"BRIDGE_HEARTBEAT_MISSING", "BRIDGE_HEARTBEAT_STALE", "BRIDGE_HEARTBEAT_CLOCK",
                            "BRIDGE_HEARTBEAT_INVALID", "BRIDGE_HEARTBEAT_UNREADABLE"})
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


# ===================================================================================================== errors

class BridgeError(RuntimeError):
    """A bridge refusal or failure. The message is a reason code only: never a body, header, path or secret."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class BridgeConfigError(BridgeError, ValueError):
    """The server or adapter cannot be built as asked (secret missing or short, non-loopback bind, policy conflict)."""


class BridgeAuthError(BridgeError):
    """A request or response failed authentication (signature, freshness, replay, nonce echo): it was not acted on."""


class BridgeRequestError(BridgeError):
    """A request that authenticated but is malformed (unknown command, wrong body keys)."""


class BridgeRefused(BridgeError):
    """The server definitely did not write the command (or the halt / cancel did not happen)."""


class BridgeHeartbeatStale(BridgeRefused):
    """The EA heartbeat is missing, stale, unreadable or from the future: every opening fails closed."""


class BridgeDuplicateCloid(BridgeRefused):
    """The comment was seen before (ack, journal, inbox, claim, WAL or open position): never sent twice."""


class BridgeUnavailable(BridgeError):
    """The server could not be reached or answered outside the protocol: the outcome is unknown."""


def _refused(reason: str) -> BridgeRefused:
    if reason in _STALE_REASONS:
        return BridgeHeartbeatStale(reason)
    if reason in ("DUPLICATE_CLOID", "ALREADY_QUEUED"):
        return BridgeDuplicateCloid(reason)
    return BridgeRefused(reason)


# ===================================================================================================== secret and signatures

def load_hmac_secret(env: Optional[Mapping[str, str]] = None) -> T._Secret:
    """APEX_MT5_BRIDGE_HMAC_SECRET from the environment, in a holder whose repr is "***". Missing, shorter than 32 characters or
    holding a control character: BridgeConfigError (reason code only, the value never appears)."""
    src = os.environ if env is None else env
    try:
        value = src.get(HMAC_SECRET_ENV)
    except Exception:
        value = None
    if value is None or value == "":
        raise BridgeConfigError("HMAC_SECRET_MISSING")
    if not isinstance(value, str) or T._has_ctl(value) or value != value.strip():
        raise BridgeConfigError("HMAC_SECRET_INVALID")
    if len(value) < HMAC_SECRET_MIN_LEN:
        raise BridgeConfigError("HMAC_SECRET_TOO_SHORT")
    return T._Secret(value, "HMAC_SECRET")


def _mac(secret: T._Secret, payload: str) -> str:
    return hmac.new(secret.reveal().encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def _seal(secret: T._Secret, doc: Mapping[str, Any]) -> bytes:
    payload = T.dumps_exact(doc)
    return T.dumps_exact({"schema": MT5_BRIDGE_SCHEMA, "payload": payload, "sig": _mac(secret, payload)}).encode("utf-8")


def _open(secret: T._Secret, raw: Any, kind: str, max_bytes: int) -> Dict[str, Any]:
    """Verify an envelope's signature (constant time) and only then parse what it signed. Raises BridgeAuthError."""
    if not isinstance(raw, (bytes, bytearray)) or not 0 < len(raw) <= max_bytes:
        raise BridgeAuthError("AUTH_ENVELOPE_SIZE")
    try:
        env = T.parse_json_exact(bytes(raw))
    except T.TransportError:
        raise BridgeAuthError("AUTH_ENVELOPE_MALFORMED") from None
    if not isinstance(env, dict) or set(env) != _ENVELOPE_KEYS or env["schema"] != MT5_BRIDGE_SCHEMA \
            or not isinstance(env["payload"], str) or not isinstance(env["sig"], str) or not _SIG_RE.fullmatch(env["sig"]):
        raise BridgeAuthError("AUTH_ENVELOPE_MALFORMED")
    if not hmac.compare_digest(_mac(secret, env["payload"]), env["sig"]):
        raise BridgeAuthError("AUTH_SIGNATURE_INVALID")
    try:
        doc = T.parse_json_exact(env["payload"])
    except T.TransportError:
        raise BridgeAuthError("AUTH_PAYLOAD_MALFORMED") from None
    keys = _REQUEST_KEYS if kind == "request" else _RESPONSE_KEYS
    if not isinstance(doc, dict) or set(doc) != keys or doc["schema"] != MT5_BRIDGE_SCHEMA or doc["kind"] != kind \
            or doc["command"] not in COMMANDS or not isinstance(doc["nonce"], str) or not _NONCE_RE.fullmatch(doc["nonce"]) \
            or type(doc["ts_ms"]) is not int:
        raise BridgeAuthError("AUTH_PAYLOAD_MALFORMED")
    return doc


def _error_body(reason: str) -> bytes:
    return T.dumps_exact({"schema": MT5_BRIDGE_SCHEMA, "error": reason}).encode("utf-8")


# ===================================================================================================== the server

class Mt5LiveBridgeServer:
    """The EA-side endpoint: authenticates each request, applies the gates above and reads / writes the EA's bridge folder.
    handle(raw) -> (http_status, body bytes) is the whole interface; Mt5LocalHttpBridgeServer only carries it over loopback."""

    def __init__(self, bridge_dir: Union[str, Path], *, allow_io: bool = False, env: Optional[Mapping[str, str]] = None,
                 specs: Optional[Mapping[str, T.Mt5SymbolSpec]] = None, hedging_account: bool = True,
                 require_real_account: bool = True, shadow_demo_verification: bool = False,
                 max_heartbeat_age_ms: int = MAX_HEARTBEAT_AGE_MS, max_request_age_ms: int = MAX_REQUEST_AGE_MS,
                 clock_ms: Optional[Callable[[], int]] = None) -> None:
        self.bridge_dir = Path(bridge_dir)
        self.allow_io = T._flag(allow_io, "ALLOW_IO")
        self._env = env
        self._secret = load_hmac_secret(env)
        self.specs = dict(specs if specs is not None else T.MT5_SYMBOL_SPECS)
        self.hedging_account = T._flag(hedging_account, "HEDGING_ACCOUNT")
        self.require_real_account = T._flag(require_real_account, "REQUIRE_REAL_ACCOUNT")
        self.shadow_demo_verification = T._flag(shadow_demo_verification, "SHADOW_DEMO_VERIFICATION")
        if self.require_real_account == self.shadow_demo_verification:
            raise BridgeConfigError("ACCOUNT_POLICY_CONFLICT")       # exactly one: REAL money, or DEMO shadow verification
        for v in (max_heartbeat_age_ms, max_request_age_ms):
            if type(v) is not int or not 0 < v <= 60_000:
                raise BridgeConfigError("TIMING_INVALID")
        self.max_heartbeat_age_ms = max_heartbeat_age_ms
        self.max_request_age_ms = max_request_age_ms
        self._clock_ms = clock_ms or T._now_ms
        # Every server on this folder in this process shares one lock. It is NOT the transport's folder lock: a transport holding
        # that lock while it waits on this server over HTTP would deadlock. The O_EXCL claim serialises the two across processes.
        self._lock = T._path_lock(self.bridge_dir / WAL_DIR)
        self._nonces: Dict[str, int] = {}
        self._nonce_lock = threading.Lock()

    # ------------------------------------------------------------------ identity
    @property
    def armed(self) -> bool:
        """APEX_MT5_LIVE_BRIDGE_ARMED is exactly "1", read on every opening. Gates openings only."""
        env = os.environ if self._env is None else self._env
        try:
            return env.get(ARMED_ENV) == "1"
        except Exception:
            return False

    def __repr__(self) -> str:
        return (f"Mt5LiveBridgeServer(armed={self.armed}, allow_io={self.allow_io}, require_real_account={self.require_real_account}, "
                f"hmac={T.REDACTED})")

    __str__ = __repr__

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("the bridge server holds the HMAC secret and cannot be pickled or copied")

    # ------------------------------------------------------------------ request handling
    def handle(self, raw: Any) -> Tuple[int, bytes]:
        """One signed request -> (200, signed response) or (401 / 400, unsigned {"error"}) when it failed authentication or shape."""
        try:
            req = self._authenticate(raw)
        except BridgeAuthError as e:
            return 401, _error_body(e.reason)
        command, nonce, body = req["command"], req["nonce"], req["body"]
        if not isinstance(body, dict) or set(body) != set(BODY_KEYS[command]):
            return 400, _error_body("BODY_KEYS_INVALID")
        ok, reason, result = True, None, None
        with self._lock:
            try:
                if self.allow_io is not True:
                    raise BridgeRefused("BRIDGE_IO_NOT_ALLOWED")
                result = getattr(self, f"_op_{command}")(body)
            except BridgeRefused as e:
                ok, reason = False, e.reason
            except T.TransportError as e:                            # SYMLINK_REFUSED, a malformed ack, ...
                ok, reason = False, e.reason
            except OSError:
                ok, reason = False, "BRIDGE_IO_ERROR"
        doc = {"schema": MT5_BRIDGE_SCHEMA, "kind": "response", "command": command, "nonce": nonce, "ts_ms": self._clock_ms(),
               "ok": ok, "reason": reason,
               "result": T.scrub(result, (self._secret.reveal(),)) if result is not None else None}
        return 200, _seal(self._secret, doc)

    def _authenticate(self, raw: Any) -> Dict[str, Any]:
        req = _open(self._secret, raw, "request", MAX_REQUEST_BYTES)
        now = self._clock_ms()
        if abs(now - req["ts_ms"]) > self.max_request_age_ms:
            raise BridgeAuthError("AUTH_REQUEST_STALE")
        with self._nonce_lock:
            horizon = now - 2 * self.max_request_age_ms
            for n in [n for n, ts in self._nonces.items() if ts < horizon]:
                del self._nonces[n]
            if req["nonce"] in self._nonces:
                raise BridgeAuthError("AUTH_NONCE_REPLAY")
            if len(self._nonces) >= MAX_NONCES:
                raise BridgeAuthError("AUTH_NONCE_CACHE_FULL")       # fail closed rather than forget a nonce inside the window
            self._nonces[req["nonce"]] = req["ts_ms"]
        return req

    # ------------------------------------------------------------------ folders
    def _path(self, *parts: str) -> Path:
        p = self.bridge_dir.joinpath(*parts)
        chain = [self.bridge_dir]
        for i in range(1, len(parts) + 1):
            chain.append(self.bridge_dir.joinpath(*parts[:i]))
        T._refuse_link(*chain)
        return p

    def _halt_present(self) -> bool:
        return any(self._path(n).exists() for n in (HALT_FILE, HALT_FILE_TXT, FLATTEN_FILE))

    # ------------------------------------------------------------------ heartbeat (this PC's clock only)
    def _heartbeat(self) -> Tuple[Optional[Mapping[str, Any]], Optional[int], Optional[str]]:
        p = self._path(HEARTBEAT_FILE)
        try:
            recv = p.stat().st_mtime_ns // 1_000_000
        except FileNotFoundError:
            return None, None, "BRIDGE_HEARTBEAT_MISSING"
        except OSError:
            return None, None, "BRIDGE_HEARTBEAT_UNREADABLE"
        try:
            doc = T._read_json_file(p)
        except T.TransportError as e:
            if e.reason == "SYMLINK_REFUSED":
                raise
            return None, None, "BRIDGE_HEARTBEAT_INVALID"
        if doc is T._MISSING:
            return None, None, "BRIDGE_HEARTBEAT_MISSING"
        age = self._clock_ms() - recv
        if not isinstance(doc, Mapping):
            return None, age, "BRIDGE_HEARTBEAT_INVALID"
        if age > self.max_heartbeat_age_ms:
            return doc, age, "BRIDGE_HEARTBEAT_STALE"
        if age < -HEARTBEAT_FUTURE_SLACK_MS:
            return doc, age, "BRIDGE_HEARTBEAT_CLOCK"
        return doc, age, self._account_gate(doc)

    def _account_gate(self, doc: Mapping[str, Any]) -> Optional[str]:
        mode = doc.get("trade_mode")
        if "account_mode" in doc and doc.get("account_mode") != mode:
            return "MT5_ACCOUNT_MODE_CONFLICT"
        if mode == "CONTEST" or doc.get("account_mode") == "CONTEST":
            return "MT5_CONTEST_ACCOUNT_REFUSED"                     # never, whatever the flags
        if mode not in ("DEMO", "REAL"):
            return "MT5_TRADE_MODE_UNKNOWN"
        if self.require_real_account and mode != "REAL":
            return "MT5_REAL_ACCOUNT_REQUIRED"
        if self.shadow_demo_verification and mode != "DEMO":
            return "MT5_SHADOW_DEMO_ONLY"
        if doc.get("margin_mode") != ("HEDGING" if self.hedging_account else "NETTING"):
            return "MT5_MARGIN_MODE_MISMATCH"
        if doc.get("connected") is not True:
            return "BRIDGE_TERMINAL_DISCONNECTED"
        if doc.get("global_halt") is not False:
            return "BRIDGE_HALTED"
        return None

    @staticmethod
    def _quote_gate(doc: Mapping[str, Any], cmd: Mapping[str, Any]) -> Optional[str]:
        """The protective side of the EA's live quote: BUY sl < bid and tp > ask, SELL sl > ask and tp < bid (exact Decimal)."""
        specs = doc.get("symbol_specs")
        spec = specs.get(cmd["symbol"]) if isinstance(specs, Mapping) else None
        if not isinstance(spec, Mapping) or spec.get("available") is False:
            return "QUOTE_UNAVAILABLE"
        try:
            bid, ask = T.dec(spec.get("bid"), "bid"), T.dec(spec.get("ask"), "ask")
        except T.TransportInputError:
            return "QUOTE_UNAVAILABLE"
        if bid <= 0 or ask < bid:
            return "QUOTE_INVALID"
        buy = cmd["side"] == "BUY"
        sl = Decimal(cmd["sl"])
        if (buy and not sl < bid) or (not buy and not sl > ask):
            return "STOP_LOSS_WRONG_SIDE"
        if cmd["tp"] is not None:
            tp = Decimal(cmd["tp"])
            if (buy and not tp > ask) or (not buy and not tp < bid):
                return "TAKE_PROFIT_WRONG_SIDE"
        return None

    # ------------------------------------------------------------------ command validation and lookup-first
    def _rebuild(self, cmd: Any) -> Dict[str, Any]:
        """The transport's envelope rebuilt by build_mt5_command from its own fields: anything not identical, digest included, is
        refused (a tampered, re-ordered or hand-made command never reaches the EA)."""
        if not isinstance(cmd, Mapping) or tuple(cmd) != EA_COMMAND_KEYS or cmd["schema"] != EA_COMMAND_SCHEMA:
            raise BridgeRefused("COMMAND_SHAPE_INVALID")
        created, expires, reduce_only = cmd["created_ms"], cmd["expires_ms"], cmd["reduce_only"]
        if type(created) is not int or reduce_only not in (True, False):
            raise BridgeRefused("COMMAND_SHAPE_INVALID")
        if reduce_only:
            ttl = 1
        elif type(expires) is not int or not 0 < expires - created <= EA_MAX_TTL_MS:
            raise BridgeRefused("COMMAND_TTL_INVALID")
        else:
            ttl = expires - created
        payload = {k: cmd[k] for k in ("cloid", "comment", "magic", "action", "symbol", "side", "volume", "sl", "tp",
                                       "position_ticket", "reduce_only")}
        payload.update(venue=T.MT5_VENUE, deviation_points=cmd["deviation_points"])
        try:
            rebuilt = T.build_mt5_command(payload, now_ms=created, specs=self.specs, hedging_account=self.hedging_account,
                                          open_ttl_ms=ttl)
        except T.TransportInputError as e:
            raise BridgeRefused(e.reason) from None
        if rebuilt != dict(cmd) or tuple(rebuilt) != EA_COMMAND_KEYS:
            raise BridgeRefused("COMMAND_DIGEST_MISMATCH")
        return rebuilt

    def _wal(self, comment: str) -> Optional[Dict[str, Any]]:
        doc = T._read_json_file(self._path(WAL_DIR, f"{comment}.json"))
        return doc if isinstance(doc, dict) else None

    def _seen(self, comment: str, heartbeat: Optional[Mapping[str, Any]]) -> Optional[str]:
        """Where this comment was already seen, or None: lookup first, never resend blind."""
        name = f"{comment}.json"
        if self._path(OUTBOX, name).exists():
            return "outbox"
        if self._path(EA_JOURNAL, name).exists():
            return "ea_journal"
        if self._path(INBOX, name).exists() or self._path(INBOX, f"{comment}.claim").exists():
            return "inbox"
        if self._path(CANCELLED_DIR, name).exists():
            return "cancelled"
        wal = self._wal(comment)
        if wal is not None and wal.get("phase") != "WRITE_FAILED":
            return "wal"
        positions = heartbeat.get("positions") if isinstance(heartbeat, Mapping) else None
        if isinstance(positions, list) and any(isinstance(p, Mapping) and p.get("comment") == comment for p in positions):
            return "open_position"
        return None

    def _write_wal(self, cmd: Mapping[str, Any], phase: str) -> None:
        doc = {"schema": WAL_SCHEMA, "comment": cmd["comment"], "cloid": cmd["cloid"], "reduce_only": cmd["reduce_only"],
               "phase": phase, "ts_ms": self._clock_ms()}
        fsutil.write_durable(self._path(WAL_DIR, f"{cmd['comment']}.json"), T.dumps_exact(doc).encode("utf-8"), backup=False)

    def _enqueue(self, cmd: Dict[str, Any], heartbeat: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
        comment = cmd["comment"]
        if self._seen(comment, heartbeat):
            raise BridgeRefused("DUPLICATE_CLOID")
        data = T.dumps_exact(cmd).encode("utf-8")
        if len(data) > EA_CMD_MAX_BYTES:
            raise BridgeRefused("COMMAND_TOO_LARGE")
        claim, target = self._path(INBOX, f"{comment}.claim"), self._path(INBOX, f"{comment}.json")
        wal_path = self._path(WAL_DIR, f"{comment}.json")
        self._write_wal(cmd, "INTENT")                               # write-ahead: the intent exists before anything the EA can see
        try:
            claim.parent.mkdir(parents=True, exist_ok=True)
            self._path(INBOX)
            try:
                fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_NOFOLLOW)
            except FileExistsError:
                raise BridgeRefused("ALREADY_QUEUED") from None
            os.close(fd)
            fsutil.write_durable(target, data, backup=False)
        except BridgeRefused:
            raise
        except OSError:
            if not target.exists():                                  # nothing the EA can see: release claim + WAL (needs 0 free blocks)
                claim.unlink(missing_ok=True)
                try:
                    self._write_wal(cmd, "WRITE_FAILED")
                except OSError:
                    wal_path.unlink(missing_ok=True)
                raise BridgeRefused("BRIDGE_WRITE_FAILED") from None
            raise BridgeRefused("BRIDGE_WRITE_UNCERTAIN") from None
        self._write_wal(cmd, "QUEUED")
        return {"accepted": True, "status": "queued", "cloid": cmd["cloid"], "comment": comment, "reduce_only": cmd["reduce_only"]}

    # ------------------------------------------------------------------ operations
    def _op_send(self, body: Mapping[str, Any]) -> Dict[str, Any]:
        cmd = self._rebuild(body["command"])
        if cmd["reduce_only"]:                                       # a reduction: no arming, halt, heartbeat or quote gate
            doc, _age, _gate = self._heartbeat()
            return self._enqueue(cmd, doc)
        if not self.armed:
            raise BridgeRefused("BRIDGE_DISARMED")
        if self._halt_present():
            raise BridgeRefused("BRIDGE_HALTED")
        now = self._clock_ms()
        if cmd["created_ms"] > now + MAX_REQUEST_AGE_MS:
            raise BridgeRefused("COMMAND_CLOCK_SKEW")
        if now >= cmd["expires_ms"]:
            raise BridgeRefused("COMMAND_EXPIRED")
        doc, _age, gate = self._heartbeat()
        if gate:
            raise _refused(gate)
        assert doc is not None
        quote = self._quote_gate(doc, cmd)
        if quote:
            raise BridgeRefused(quote)
        return self._enqueue(cmd, doc)

    def _op_lookup(self, body: Mapping[str, Any]) -> Dict[str, Any]:
        try:
            comment = T.validate_mt5_comment(body["comment"])
        except T.TransportInputError as e:
            raise BridgeRefused(e.reason) from None
        name = f"{comment}.json"
        ack = T._read_json_file(self._path(OUTBOX, name))
        if ack is not T._MISSING:
            if not isinstance(ack, dict) or ack.get("comment") != comment:
                raise BridgeRefused("EA_ACK_INVALID")
            return {"record": ack}
        base = {"comment": comment, "retcode": 0, "volume_filled": "0"}
        if self._path(EA_JOURNAL, name).exists():
            return {"record": {**base, "status": "in_flight"}}         # EA reached WriteJournal(SENDING): never treat as dead
        if self._path(INBOX, name).exists():
            return {"record": {**base, "status": "queued"}}
        if self._path(CANCELLED_DIR, name).exists():
            return {"record": {**base, "status": "cancel_requested"}}  # non-terminal: EA may have read bytes before move
        wal = self._wal(comment)
        if self._path(INBOX, f"{comment}.claim").exists() \
                or (wal is not None and wal.get("phase") != "WRITE_FAILED"):
            return {"record": {**base, "status": "in_flight"}}         # taken by the EA, or a write that died: never resent blind
        return {"record": None}

    def _op_heartbeat(self, body: Mapping[str, Any]) -> Dict[str, Any]:
        doc, age, gate = self._heartbeat()
        return {"heartbeat": dict(doc) if isinstance(doc, Mapping) else None, "age_ms": age, "gate": gate,
                "halt": self._halt_present(), "armed": self.armed}

    def _write_halt(self, reason: str) -> bool:
        p = self._path(HALT_FILE)
        existed = p.exists()
        if not existed:
            doc = {"schema": MT5_BRIDGE_SCHEMA, "halt": True, "reason": reason, "ts_ms": self._clock_ms()}
            fsutil.write_durable(p, T.dumps_exact(doc).encode("utf-8"), backup=False)
        return existed

    def _op_halt(self, body: Mapping[str, Any]) -> Dict[str, Any]:
        reason = body["reason"]
        if not isinstance(reason, str) or not _REASON_RE.fullmatch(reason):
            raise BridgeRefused("HALT_REASON_INVALID")
        existed = self._write_halt(reason)
        return {"halt": True, "already_halted": existed}

    def _op_cancel(self, body: Mapping[str, Any]) -> Dict[str, Any]:
        """Pull an OPENING out of the inbox before the EA takes it. A reduction is never cancelled. The EA may already hold the
        bytes, so the answer is "cancel_requested" and lookup stays the truth (an ack always wins over the cancel marker)."""
        try:
            comment = T.validate_mt5_comment(body["comment"])
        except T.TransportInputError as e:
            raise BridgeRefused(e.reason) from None
        name = f"{comment}.json"
        if self._path(OUTBOX, name).exists():
            return {"status": "already_acked", "comment": comment}
        if self._path(EA_JOURNAL, name).exists():
            return {"status": "in_flight", "comment": comment}         # EA already reached SENDING; keep inbox for crash recovery
        target = self._path(INBOX, name)
        cmd = T._read_json_file(target)
        if cmd is T._MISSING:
            return {"status": "not_queued", "comment": comment}
        if not isinstance(cmd, Mapping) or cmd.get("reduce_only") is not False:
            raise BridgeRefused("REDUCTION_NOT_CANCELLABLE")
        dest = self._path(CANCELLED_DIR, name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        self._path(CANCELLED_DIR)
        try:
            fsutil.replace_retry(target, dest)
        except FileNotFoundError:
            return {"status": "not_queued", "comment": comment}       # the EA took it first: lookup tells the outcome
        except OSError:
            raise BridgeRefused("CANCEL_UNCERTAIN") from None
        return {"status": "cancel_requested", "comment": comment}

    def _op_close_all_flatten(self, body: Mapping[str, Any]) -> Dict[str, Any]:
        """GLOBAL_HALT first (the EA stops opening and cancels its pending orders), the FLATTEN record, then one reduce-only close per
        position the caller names, each with a deterministic cloid so a repeated flatten never doubles a close."""
        flatten_id, positions = body["flatten_id"], body["positions"]
        if not isinstance(flatten_id, str) or not _FLATTEN_ID_RE.fullmatch(flatten_id):
            raise BridgeRefused("FLATTEN_ID_INVALID")
        if not isinstance(positions, list) or len(positions) > MAX_FLATTEN_POSITIONS:
            raise BridgeRefused("FLATTEN_POSITIONS_INVALID")
        already = self._write_halt(f"flatten:{flatten_id}")
        rec = {"schema": MT5_BRIDGE_SCHEMA, "flatten_id": flatten_id, "positions": len(positions), "ts_ms": self._clock_ms()}
        fsutil.write_durable(self._path(FLATTEN_FILE), T.dumps_exact(rec).encode("utf-8"), backup=False)
        doc, _age, _gate = self._heartbeat()
        results: List[Dict[str, Any]] = []
        for i, pos in enumerate(positions):
            out: Dict[str, Any] = {"index": i}
            try:
                if not isinstance(pos, Mapping) or set(pos) - {"position_ticket", "symbol", "side", "volume"}:
                    raise BridgeRefused("FLATTEN_POSITION_INVALID")
                ticket, side = pos.get("position_ticket"), pos.get("side")
                if side not in T.SIDES:
                    raise BridgeRefused("FLATTEN_POSITION_SIDE_INVALID")
                key = ticket if type(ticket) is int else f"{pos.get('symbol')}-{side}"
                cl = "apx" + hashlib.sha256(f"flatten|{flatten_id}|{key}".encode("utf-8")).hexdigest()[:21]
                payload = {"venue": T.MT5_VENUE, "cloid": cl, "symbol": pos.get("symbol"), "side": "SELL" if side == "BUY" else "BUY",
                           "volume": pos.get("volume"), "reduce_only": True, "position_ticket": ticket}
                try:
                    cmd = T.build_mt5_command(payload, now_ms=self._clock_ms(), specs=self.specs, hedging_account=self.hedging_account)
                except T.TransportInputError as e:
                    raise BridgeRefused(e.reason) from None
                out.update(cloid=cl, comment=cmd["comment"])
                out.update(self._enqueue(cmd, doc))
            except BridgeRefused as e:
                out.update(accepted=False, status="duplicate" if e.reason in ("DUPLICATE_CLOID", "ALREADY_QUEUED") else "refused",
                           reason=e.reason)
            results.append(out)
        return {"halt": True, "already_halted": already, "flatten_id": flatten_id, "results": results}


# ===================================================================================================== loopback HTTP carrier

def _handler_for(bridge: Mt5LiveBridgeServer) -> type:
    class _Handler(BaseHTTPRequestHandler):
        server_version = "apex-mt5-bridge"
        sys_version = ""
        timeout = HTTP_SOCKET_TIMEOUT_S
        close_connection = True

        def log_message(self, format: str, *args: Any) -> None:      # noqa: A002 - never log paths, bodies or headers
            return

        def _reply(self, status: int, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:                                    # noqa: N802
            if self.client_address[0] != LOOPBACK_HOST:
                return self._reply(403, _error_body("NON_LOOPBACK_CLIENT_REFUSED"))
            if self.path != HTTP_PATH:
                return self._reply(404, _error_body("NOT_FOUND"))
            if self.headers.get("Origin") is not None:              # a browser page: never a bridge client
                return self._reply(403, _error_body("ORIGIN_REFUSED"))
            raw_len = self.headers.get("Content-Length")
            if raw_len is None or not (raw_len.isascii() and raw_len.isdigit()):
                return self._reply(411, _error_body("LENGTH_REQUIRED"))
            n = int(raw_len)
            if not 0 < n <= MAX_REQUEST_BYTES:
                return self._reply(413, _error_body("REQUEST_TOO_LARGE"))
            try:
                raw = self.rfile.read(n)
            except (TimeoutError, OSError):
                return self._reply(408, _error_body("REQUEST_TIMEOUT"))
            if len(raw) != n:
                return self._reply(400, _error_body("INCOMPLETE_BODY"))
            status, body = bridge.handle(raw)
            return self._reply(status, body)

        def _method_not_allowed(self) -> None:
            self._reply(405, _error_body("METHOD_NOT_ALLOWED"))

        do_GET = do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _method_not_allowed

    return _Handler


class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, server_address: Tuple[str, int], handler_cls: type, *, max_workers: int = MAX_CONCURRENT_HTTP) -> None:
        self._sem = threading.BoundedSemaphore(max_workers)
        super().__init__(server_address, handler_cls)

    def handle_error(self, request: Any, client_address: Any) -> None:
        return                                                        # never dump tracebacks / body fragments on broken pipes

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._sem.acquire(blocking=False):
            try:
                body = _error_body("BRIDGE_BUSY")
                resp = (
                    b"HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                    b"Cache-Control: no-store\r\nConnection: close\r\nContent-Length: "
                    + str(len(body)).encode("ascii")
                    + b"\r\n\r\n"
                    + body
                )
                request.sendall(resp)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._sem.release()
            self.shutdown_request(request)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._sem.release()


class Mt5LocalHttpBridgeServer:
    """Mt5LiveBridgeServer.handle over HTTP on 127.0.0.1 only (any other bind address, "localhost" and "0.0.0.0" included, is
    refused before a socket exists). For a second process on the MT5 host; the HMAC envelope is the authentication."""

    def __init__(self, bridge: Mt5LiveBridgeServer, *, host: str = LOOPBACK_HOST, port: int = 0,
                 max_workers: int = MAX_CONCURRENT_HTTP) -> None:
        if not isinstance(bridge, Mt5LiveBridgeServer):
            raise BridgeConfigError("BRIDGE_SERVER_REQUIRED")
        if host != LOOPBACK_HOST:
            raise BridgeConfigError("NON_LOOPBACK_BIND_REFUSED")
        if type(port) is not int or not 0 <= port <= 65_535:
            raise BridgeConfigError("PORT_INVALID")
        if type(max_workers) is not int or not 1 <= max_workers <= 256:
            raise BridgeConfigError("MAX_WORKERS_INVALID")
        self._httpd = _BoundedThreadingHTTPServer((LOOPBACK_HOST, port), _handler_for(bridge), max_workers=max_workers)
        if self._httpd.server_address[0] != LOOPBACK_HOST:
            self._httpd.server_close()
            raise BridgeConfigError("NON_LOOPBACK_BIND_REFUSED")
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    def start(self) -> "Mt5LocalHttpBridgeServer":
        if self._thread is None:
            self._thread = threading.Thread(target=self._httpd.serve_forever, name="apex-mt5-bridge-http", daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        if self._thread is not None:
            self._httpd.shutdown()
            self._thread.join(timeout=5)
            self._thread = None
        self._httpd.server_close()

    def __enter__(self) -> "Mt5LocalHttpBridgeServer":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()


def loopback_http_post(port: int, *, timeout_s: float = 5.0) -> Callable[[bytes], Tuple[int, bytes]]:
    """A stdlib POST to http://127.0.0.1:<port>/apex/mt5-bridge/v1 (never another host)."""
    if type(port) is not int or not 0 < port <= 65_535:
        raise BridgeConfigError("PORT_INVALID")

    def post(raw: bytes) -> Tuple[int, bytes]:
        conn = http.client.HTTPConnection(LOOPBACK_HOST, port, timeout=timeout_s)
        try:
            conn.request("POST", HTTP_PATH, body=raw, headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            return resp.status, resp.read(MAX_RESPONSE_BYTES + 1)
        finally:
            conn.close()
    return post


# ===================================================================================================== the APEX-side adapter

class Mt5BridgeHttpAdapter:
    """The client end. transport_kwargs() -> {"ipc_send", "ipc_lookup"} plugs straight into Mt5BridgeTransport:

        adapter = Mt5BridgeHttpAdapter(port=bridge_http.port)            # or server=<Mt5LiveBridgeServer> in the same process
        transport = Mt5BridgeTransport(bridge_dir=..., allow_network=True, **adapter.transport_kwargs())

    The adapter is also callable: adapter(command, body) -> the server's signed result, or a BridgeError. ipc_send raises on every
    refusal (the transport then reports the send as unknown and the rail resolves it by lookup, never by a blind resend); it returns
    the server's queued ack otherwise. bridge_dir for openings: the EA folder itself when on the same host, else a local folder kept
    by mirror_heartbeat()."""

    def __init__(self, *, server: Optional[Mt5LiveBridgeServer] = None, port: Optional[int] = None,
                 http_post: Optional[Callable[[bytes], Tuple[int, bytes]]] = None, env: Optional[Mapping[str, str]] = None,
                 clock_ms: Optional[Callable[[], int]] = None, timeout_s: float = 5.0,
                 max_response_age_ms: int = MAX_REQUEST_AGE_MS) -> None:
        if sum(x is not None for x in (server, port, http_post)) != 1:
            raise BridgeConfigError("ONE_CHANNEL_REQUIRED")
        if server is not None:
            if not isinstance(server, Mt5LiveBridgeServer):
                raise BridgeConfigError("BRIDGE_SERVER_REQUIRED")
            self._post: Callable[[bytes], Tuple[int, bytes]] = server.handle
        elif port is not None:
            self._post = loopback_http_post(port, timeout_s=timeout_s)
        else:
            if not callable(http_post):
                raise BridgeConfigError("HTTP_POST_NOT_CALLABLE")
            self._post = http_post
        if type(max_response_age_ms) is not int or not 0 < max_response_age_ms <= 60_000:
            raise BridgeConfigError("TIMING_INVALID")
        self._secret = load_hmac_secret(env)
        self._clock_ms = clock_ms or T._now_ms
        self.max_response_age_ms = max_response_age_ms

    def __repr__(self) -> str:
        return f"Mt5BridgeHttpAdapter(hmac={T.REDACTED})"

    __str__ = __repr__

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("the bridge adapter holds the HMAC secret and cannot be pickled or copied")

    # ------------------------------------------------------------------ signed RPC
    def sign_request(self, command: str, body: Mapping[str, Any], *, nonce: Optional[str] = None,
                     ts_ms: Optional[int] = None) -> Tuple[str, bytes]:
        if command not in COMMANDS:
            raise BridgeRequestError("COMMAND_UNKNOWN")
        nonce = nonce or secrets.token_hex(16)
        doc = {"schema": MT5_BRIDGE_SCHEMA, "kind": "request", "command": command, "nonce": nonce,
               "ts_ms": self._clock_ms() if ts_ms is None else ts_ms, "body": dict(body)}
        return nonce, _seal(self._secret, doc)

    def __call__(self, command: str, body: Optional[Mapping[str, Any]] = None) -> Any:
        nonce, raw = self.sign_request(command, body or {})
        try:
            out = self._post(raw)
        except Exception as e:                                       # its message may carry a path or address: keep the type only
            raise BridgeUnavailable(f"BRIDGE_POST_RAISED_{type(e).__name__}") from None
        if not (isinstance(out, tuple) and len(out) == 2 and type(out[0]) is int and isinstance(out[1], (bytes, bytearray))):
            raise BridgeUnavailable("BRIDGE_RESPONSE_MALFORMED")
        status, resp = out
        if status != 200:
            reason = f"HTTP_{status}"
            try:
                err = T.parse_json_exact(bytes(resp))
                if isinstance(err, dict) and isinstance(err.get("error"), str) and _REASON_RE.fullmatch(err["error"]):
                    reason = err["error"]
            except T.TransportError:
                pass
            raise (BridgeAuthError if status == 401 else BridgeUnavailable)(reason)
        doc = _open(self._secret, resp, "response", MAX_RESPONSE_BYTES)
        if doc["command"] != command or not hmac.compare_digest(doc["nonce"], nonce):
            raise BridgeAuthError("AUTH_RESPONSE_NOT_FOR_REQUEST")
        if abs(self._clock_ms() - doc["ts_ms"]) > self.max_response_age_ms:
            raise BridgeAuthError("AUTH_RESPONSE_STALE")
        if doc["ok"] is not True:
            raise _refused(doc["reason"] if isinstance(doc["reason"], str) else "BRIDGE_REFUSED")
        return doc["result"]

    # ------------------------------------------------------------------ Mt5BridgeTransport's ipc_send / ipc_lookup
    def ipc_send(self, data: Any) -> Dict[str, Any]:
        if not isinstance(data, (bytes, bytearray)) or len(data) > EA_CMD_MAX_BYTES:
            raise BridgeRefused("COMMAND_SIZE_INVALID")
        try:
            cmd = T.parse_json_exact(bytes(data))
        except T.TransportError as e:
            raise BridgeRefused(e.reason) from None
        if T.dumps_exact(cmd).encode("utf-8") != bytes(data):        # only the transport's canonical bytes
            raise BridgeRefused("COMMAND_NOT_CANONICAL")
        return self("send", {"command": cmd})

    def ipc_lookup(self, comment: str) -> Optional[Dict[str, Any]]:
        return self("lookup", {"comment": comment})["record"]

    def transport_kwargs(self) -> Dict[str, Callable[..., Any]]:
        return {"ipc_send": self.ipc_send, "ipc_lookup": self.ipc_lookup}

    # ------------------------------------------------------------------ risk controls and telemetry
    def heartbeat(self) -> Dict[str, Any]:
        return self("heartbeat")

    def halt(self, reason: str = "operator") -> Dict[str, Any]:
        return self("halt", {"reason": reason})

    def cancel(self, comment: str) -> Dict[str, Any]:
        return self("cancel", {"comment": comment})

    def close_all_flatten(self, flatten_id: str, positions: List[Mapping[str, Any]]) -> Dict[str, Any]:
        """positions: [{"position_ticket": int, "symbol": str, "side": "BUY" (a long) | "SELL" (a short), "volume": "0.05"}]."""
        return self("close_all_flatten", {"flatten_id": flatten_id, "positions": [dict(p) for p in positions]})

    def mirror_heartbeat(self, local_dir: Union[str, Path]) -> Optional[int]:
        """For a transport in another process: write local_dir/heartbeat.json from the server's heartbeat, its mtime set to (this
        PC's now - the age the server measured), so the transport's own deadman sees the same age. No heartbeat, an unknown age or
        one past the deadman: the mirror is deleted (the transport then refuses openings BRIDGE_HEARTBEAT_MISSING). Returns the age."""
        d = Path(local_dir)
        p = d / HEARTBEAT_FILE
        T._refuse_link(d, p)
        try:
            hb = self.heartbeat()
        except BridgeError:
            p.unlink(missing_ok=True)
            raise
        doc, age = hb.get("heartbeat"), hb.get("age_ms")
        if not isinstance(doc, Mapping) or type(age) is not int or hb.get("gate") in _STALE_REASONS:
            p.unlink(missing_ok=True)
            return None
        d.mkdir(parents=True, exist_ok=True)
        T._refuse_link(d, p)
        tmp = d / f".{HEARTBEAT_FILE}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        raw = T.dumps_exact(doc).encode("utf-8")
        stamp = (self._clock_ms() - age) * 1_000_000
        try:
            fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_NOFOLLOW, 0o600)
            try:
                os.write(fd, raw)
                os.fsync(fd)
            finally:
                os.close(fd)
            os.utime(tmp, ns=(stamp, stamp))
            fsutil.replace_retry(tmp, p)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return age
