"""Signed venue transports for the Wave 51-2 rails (Wave 52-2): Deribit V2 options, IC Markets MT5 bridge, Polymarket CLOB, Kalshi.

What it is. Four transports with the contract the Wave 51-2 rails (apex/live/deribit_options_exec.py, mt5_gold_fx_exec.py and
prediction_markets_exec.py, PR #453) call: lookup(cloid) -> venue record or None, send(payload) -> {"accepted": bool, "status": ...},
Deribit's position(instrument_name) -> {"net_long_amount": ...} and the MT5 bridge's heartbeat_age_ms(). Each carries the venue's exact
rules (ticks, steps, names, comment limit, fee) and signs requests the venue's way. No live entry point imports this module, so
LIVE_ORDER_CAPABLE is False; wiring a transport into a rail is a separate Lane B promotion with owner sign-off.

Gates, checked on every call (nothing cached):
  1. Any I/O at all needs allow_network=True given to the constructor (default False; a non-bool is refused) AND a client the caller
     injects (an HTTP callable for Deribit, Polymarket and Kalshi; a bridge folder / IPC callable for MT5) with the credentials or
     signer the venue needs. Without both nothing is read or sent: send returns {"accepted": False, "status": <reason>}; lookup,
     position and cancel raise TransportBlocked and the heartbeat readers return None, so a rail fails closed.
  2. New risk also needs arming: an OPENING (reduce_only False, checked after the payload validates) is refused TRANSPORT_DISARMED
     unless the transport's own env flag is exactly "1" (APEX_DERIBIT_TRANSPORT_ARMED, APEX_MT5_BRIDGE_ARMED,
     APEX_POLYMARKET_TRANSPORT_ARMED, APEX_KALSHI_TRANSPORT_ARMED; unset by default). Lookups, cancels, positions, heartbeats and
     validated reduce-only orders are never blocked by arming: a risk reduction must always be able to go.
  This module opens no socket and imports no network library: the injected callable is the only way out.

Outcomes. send returns accepted False only when the order certainly did not reach the venue (blocked, invalid, a definite venue
refusal). Anything ambiguous (the client raised, a 5xx, a 408 / 425 / 499, a venue timeout or internal error, a malformed or
contradictory answer) raises TransportError, which the rails record as SEND_UNKNOWN and resolve by lookup before any retry: lookup
first, never resend blind. Every text pattern is matched whole (fullmatch: no trailing newline slips through), credentials and
signatures with control characters are refused, and a JSON answer with a repeated key is refused.

Numbers. Exact Decimal in and out: float and bool are refused, as are NaN / Inf, more than 34 digits and an exponent beyond +-24. Venue
answers are parsed with parse_float=Decimal, so no float ever exists. Sizes and prices are checked on the venue's own grid. send never
re-rounds a rail's number (off grid is refused: PRICE_OFF_TICK, AMOUNT_OFF_STEP, ...); the round_* helpers are for callers and round
the safe way (BUY down, SELL up; sizes down).

Secrets. Credentials sit in _Secret holders (repr "***", not picklable or copyable). The injected client gets an HttpRequest whose repr
shows only method, path and header names. Everything returned is scrubbed by key (secret, token, passphrase, api key, signature,
owner, ...) and by value (every credential and access token string). Exceptions carry reason codes only.

Venue facts (checked 2026-12-02 against the venues' documentation; CONFIRM = read it from the account before arming):
  Deribit     BTC / ETH options: tick 0.0001 below 0.005 and 0.0005 from 0.005 (tick_size 0.0001, tick_size_steps
              [{above_price 0.005, tick_size 0.0005}]; BTC from Deribit's changelog, ETH CONFIRM: deribit_spec_from_instrument builds the
              table from a public/get_instruments record). The REST API rejects an off-tick price. Amount step = minimum = 0.1 BTC / 1 ETH.
              Names like BTC-5JUN26-90000-P (no leading zero on the day, upper-case month, integer strike). Order states open, filled,
              rejected, cancelled, untriggered.
  MT5         IC Markets: XAUUSD digits 2 (point 0.01), EURUSD / GBPUSD digits 5, USDJPY digits 3, lot step and minimum 0.01 (CONFIRM with
              SymbolInfo). The trade comment holds 31 characters and the server may rewrite its tail, so the comment is 24 ASCII
              characters. A hedging account closes a position by its ticket (MqlTradeRequest.position).
  Polymarket  CLOB: tick 0.01 or 0.001 by market, size 2 decimals, amounts in 6-decimal base units. L2 auth: HMAC-SHA256 keyed with the
              url-safe base64 secret over timestamp + METHOD + path + body, url-safe base64 (py-clob-client's own test vector passes).
              The order is EIP-712 signed by an injected order_signer (secp256k1 is not in the stdlib). Salt below 2**52.
  Kalshi      trade-api v2: price in integer cents 1-99, whole contracts, client_order_id (409 when it exists), reduce_only. Signature
              over timestamp_ms + METHOD + path without the query, made by an injected signer (RSA-PSS / Ed25519 need a key library).
              General taker fee ceil(0.07 x C x P x (1 - P)) to the cent.

MT5 bridge contract (the EA side). bridge_dir/inbox/<comment>.json: one command per order, written with fsutil.write_durable (an
own-named *.tmp first, then an atomic replace, so the EA only ever sees a whole *.json). <comment>.claim beside it is this side's
exclusive "ever sent" marker. The EA executes a command once (it checks orders, positions and history for the comment), drops an
opening past expires_ms, verifies digest, never lets a reduce_only command open or flip a position (it closes at most the named
ticket's volume, or on a netting account the symbol's opposite position: reductions flow even while disarmed), and writes
bridge_dir/outbox/<comment>.json {"comment", "retcode", "status"?,
"volume_filled", "order", "deal", "position_ticket"}. bridge_dir/heartbeat.json is rewritten every second with {"trade_mode":
"DEMO" | "REAL" | "CONTEST", "margin_mode": "HEDGING" | "NETTING"}; its age is its mtime on this PC's clock, never the server's.

Owner decisions this module does not take: MT5 stays disarmed (OWNER_MT5_POLICY_DISARMED_DEFAULT; APEX_MT5_BRIDGE_ARMED unset and
allow_network False by default). By the owner directive of 2026-12-02 the bridge may carry real IC Markets money once the owner arms it:
require_demo_account defaults to False and require_real_account to True, so an opening needs a REAL account (DEMO and CONTEST refused;
a demo-only bridge passes require_demo_account=True, require_real_account=False), and a CONTEST account is refused for every opening
whatever the flags. Polymarket / Kalshi eligibility needs counsel
(COUNSEL_ELIGIBILITY_REQUIRED, enforced on every opening: a hash-pinned owner counsel record, plus Polymarket's live geoblock check from the
trading host; see "counsel record + geoblock gate"); the geoblock is never worked around.

Mainnet only (owner directive 2026-12-02: nothing is testnet apart from PAPER). The URL transports (Deribit, Polymarket, Kalshi) take
strict_mainnet_only=True by default and then refuse DERIBIT_TESTNET_URL, KALSHI_DEMO_URL and any URL carrying a testnet / demo / staging
marker or host label (TESTNET_URL_REFUSED), userinfo, a query or fragment, a port other than 443 or an IP literal, and pin the host to
the venue's production host (www.deribit.com, clob.polymarket.com, api.elections.kalshi.com) when they are built.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import ipaddress
import itertools
import json
import logging
import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from json.encoder import encode_basestring_ascii as _json_str
from decimal import ROUND_CEILING, Context, Decimal, DivisionByZero, Inexact, InvalidOperation, Overflow
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple, Union
from urllib.parse import urlencode, urlsplit

from apex import fsutil

if os.name == "nt":
    import msvcrt
else:
    import fcntl

EXECUTION_MODE = "DISARMED_TRANSPORT"
LIVE_ORDER_CAPABLE = False                 # no live entry point imports this module (tests/test_live_reachability.py)
COUNSEL_ELIGIBILITY_REQUIRED = True        # Polymarket / Kalshi: venue eligibility is counsel's call (V11)
OWNER_MT5_POLICY_DISARMED_DEFAULT = True   # the bridge ships disarmed (2026-12-02: real IC Markets money only once the owner arms it)
STRICT_MAINNET_ONLY_DEFAULT = True         # owner directive 2026-12-02: nothing is testnet apart from PAPER
MT5_TRADE_MODES = ("DEMO", "REAL", "CONTEST")
# Matched (any letter case) against a transport's base URL when strict_mainnet_only is True.
_TESTNET_URL_MARKERS = ("testnet", "sandbox", "demo-api", "demo.", "staging", "goerli", "sepolia", "devnet", "fuji", "mumbai", "amoy",
                        "holesky", "hoodi", "//test.", "//api-demo.")
_TESTNET_HOST_LABELS = frozenset({"test", "testnet", "sandbox", "demo", "staging", "stage", "devnet", "uat", "qa"})

_LOG = logging.getLogger(__name__)
_CTX = Context(prec=100, Emin=-999, Emax=999, traps=[InvalidOperation, DivisionByZero, Overflow, Inexact])
MAX_DIGITS = 34
MAX_EXPONENT = 24
REDACTED = "***"
SIDES = ("BUY", "SELL")
# Every pattern below is used with fullmatch: an anchored match() would let "$" accept a trailing newline.
_NUM_RE = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_LABEL_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
_CURRENCY_RE = re.compile(r"[A-Z]{2,10}")
_KEY_NOISE_RE = re.compile(r"[\s_-]+")
_CTL_RE = re.compile(r"[\x00-\x1f\x7f]")   # C0 controls and DEL (C1 0x80-0x9f and other non-ASCII are not control here)
# An HTTP answer with one of these statuses may or may not have been acted on: unknown (raise), never a refusal.
AMBIGUOUS_HTTP_STATUSES = (408, 425, 499)
# Keys dropped from everything returned, at any depth, compared after lower-casing and removing "-", "_" and spaces, so "POLY_API_KEY",
# "KALSHI-ACCESS-SIGNATURE", "client_secret" and "refresh_token" are all caught. "owner" is Polymarket's API key echoed in an order.
_SECRET_KEY_PARTS = ("secret", "passw", "passphrase", "private", "apikey", "accesstoken", "accesskey", "refreshtoken", "sessiontoken",
                     "auth", "bearer", "signature", "credential", "mnemonic", "seed", "cookie", "jwt", "owner")


# ===================================================================================================== errors, numbers, JSON, secrets

class TransportError(RuntimeError):
    """A refusal or failure. The message is a reason code only: never a URL, header, body or credential."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TransportBlocked(TransportError):
    """The I/O gate is shut (disarmed, network not allowed, no client): nothing was read or sent."""


class TransportInputError(TransportError, ValueError):
    """A number or field the transport refuses before any I/O."""


class VenueRejected(TransportError):
    """The venue answered with a definite refusal: the order is not there."""


class LookupUnresolved(TransportError):
    """The transport cannot tell whether the venue has the order; a rail must treat it as unknown (no opening, no blind resend)."""


def dec(value: Any, name: str = "number") -> Decimal:
    """value as an exact Decimal. int, Decimal and numeric text only: float, bool, None, NaN / Inf and numbers too long or too fine
    to stay exact are refused (TransportInputError, reason <NAME>_INVALID / _NOT_FINITE / _OUT_OF_RANGE)."""
    tag = re.sub(r"[^A-Z0-9]+", "_", str(name).upper())
    if isinstance(value, bool) or not isinstance(value, (int, Decimal, str)):
        raise TransportInputError(f"{tag}_INVALID")
    if isinstance(value, str):
        text = value.strip()
        if not _NUM_RE.fullmatch(text):
            raise TransportInputError(f"{tag}_INVALID")
        if len(text) > 64:
            raise TransportInputError(f"{tag}_OUT_OF_RANGE")
        value = text
    try:
        d = Decimal(value)
    except (InvalidOperation, ValueError):
        raise TransportInputError(f"{tag}_INVALID") from None
    if not d.is_finite():
        raise TransportInputError(f"{tag}_NOT_FINITE")
    t = d.as_tuple()
    if len(t.digits) > MAX_DIGITS or int(t.exponent) < -MAX_EXPONENT or d.adjusted() > MAX_EXPONENT:
        raise TransportInputError(f"{tag}_OUT_OF_RANGE")
    return d


def _exact(v: Any) -> bool:
    """v is already a Decimal that dec() accepts (finite, bounded): for spec fields, which must never be floats."""
    if not isinstance(v, Decimal):
        return False
    try:
        dec(v)
    except TransportInputError:
        return False
    return True


def _has_ctl(s: str) -> bool:
    """A control character (header / log injection): below 0x20 or DEL. One compiled-regex scan (W61 B9 P8)."""
    return _CTL_RE.search(s) is not None


def plain(d: Decimal) -> str:
    """Exact text of a Decimal without an exponent or trailing zeros: Decimal("0.10") -> "0.1", Decimal("1E+2") -> "100"."""
    return format(_CTX.normalize(d), "f")


def _on_step(x: Decimal, step: Decimal) -> bool:
    return step > 0 and _CTX.remainder(x, step) == 0


def floor_step(x: Decimal, step: Decimal) -> Decimal:
    """x rounded DOWN onto step (x >= 0)."""
    if step <= 0 or x < 0:
        raise TransportInputError("STEP_INPUT_INVALID")
    q, _r = _CTX.divmod(x, step)
    return _CTX.multiply(q, step)


def ceil_step(x: Decimal, step: Decimal) -> Decimal:
    """x rounded UP onto step (x >= 0)."""
    f = floor_step(x, step)
    return f if f == x else _CTX.add(f, step)


def dumps_exact(obj: Any) -> str:
    """Compact JSON with Decimal written as an exact JSON number and keys in the order given (the bytes signed are the bytes sent).
    A float is refused, so one never reaches a venue.

    W61 B9 P9: exact builtin types (dict, list, tuple, str, int, bool, None) are written here; strings go through the C escaper that
    json.dumps(str) itself uses. Anything else (Decimal, float, subclasses, a non-text key, unsupported values) takes the original
    path (_dumps_exact_slow) for that subtree, so the text and every refusal are the same."""
    t = type(obj)
    if t is str:
        return _json_str(obj)
    if obj is None:
        return "null"
    if obj is True:
        return "true"
    if obj is False:
        return "false"
    if t is int:
        return str(obj)
    if t is dict:
        parts = []
        for k, v in obj.items():
            if type(k) is not str:
                return _dumps_exact_slow(obj)
            parts.append(_json_str(k) + ":" + dumps_exact(v))
        return "{" + ",".join(parts) + "}"
    if t is list or t is tuple:
        return "[" + ",".join([dumps_exact(v) for v in obj]) + "]"
    return _dumps_exact_slow(obj)


def _dumps_exact_slow(obj: Any) -> str:
    """dumps_exact for every type (the original walk): Decimal, subclasses and refusals."""
    if obj is None:
        return "null"
    if obj is True:
        return "true"
    if obj is False:
        return "false"
    if isinstance(obj, int):
        return str(obj)
    if isinstance(obj, Decimal):
        return plain(dec(obj))
    if isinstance(obj, str):
        return json.dumps(obj)
    if isinstance(obj, Mapping):
        parts = []
        for k, v in obj.items():
            if not isinstance(k, str):
                raise TransportInputError("JSON_KEY_NOT_TEXT")
            parts.append(f"{json.dumps(k)}:{dumps_exact(v)}")
        return "{" + ",".join(parts) + "}"
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(dumps_exact(v) for v in obj) + "]"
    raise TransportInputError("FLOAT_REFUSED" if isinstance(obj, float) else "JSON_VALUE_UNSUPPORTED")


def _refuse_constant(_name: str) -> Any:
    raise TransportError("RESPONSE_NOT_FINITE")


def _unique_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in pairs:
        if k in out:                            # two values for one key: which one the venue meant is unknown
            raise TransportError("RESPONSE_DUPLICATE_KEY")
        out[k] = v
    return out


def parse_json_exact(raw: Any) -> Any:
    """A venue or bridge answer as JSON with every non-integer number a Decimal. NaN / Infinity tokens and repeated keys are
    refused."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            raise TransportError("RESPONSE_NOT_UTF8") from None
    elif isinstance(raw, str):
        text = raw
    else:
        raise TransportError("RESPONSE_NOT_TEXT")
    try:
        return json.loads(text, parse_float=Decimal, parse_constant=_refuse_constant, object_pairs_hook=_unique_keys)
    except ValueError:
        raise TransportError("RESPONSE_NOT_JSON") from None


class _Secret:
    """A credential: repr and str are "***", and it cannot be pickled or copied into a log or a file by accident."""

    __slots__ = ("_value",)

    def __init__(self, value: Optional[str], name: str) -> None:
        if value is not None and (not isinstance(value, str) or not value.strip() or _has_ctl(value)):
            raise TransportInputError(f"{name}_INVALID")      # a control character could split a header or a log line
        self._value = value

    @property
    def present(self) -> bool:
        return self._value is not None

    def reveal(self) -> str:
        if self._value is None:
            raise TransportBlocked("CREDENTIALS_MISSING")
        return self._value

    def __repr__(self) -> str:
        return REDACTED

    __str__ = __repr__

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a credential cannot be pickled or copied")


_SECRET_KEY_CACHE_MAX_LEN = 256   # longer keys are judged without the cache, so a hostile answer cannot fill memory with huge keys


def _is_secret_key_uncached(key: Any) -> bool:
    k = _KEY_NOISE_RE.sub("", str(key)).lower()
    return any(part in k for part in _SECRET_KEY_PARTS)


_is_secret_text = functools.lru_cache(maxsize=4096)(_is_secret_key_uncached)


def is_secret_key(key: Any) -> bool:
    """The key looks like a credential. Exact str keys up to 256 characters are answered from a bounded LRU cache (W61 B9 P6: the
    answer depends on the text only); anything else (str subclasses, whose str() may differ, other types, long keys) is judged
    afresh."""
    if type(key) is str and len(key) <= _SECRET_KEY_CACHE_MAX_LEN:
        return _is_secret_text(key)
    return _is_secret_key_uncached(key)


def _mask_values(secret_values: Iterable[str]) -> Tuple[str, ...]:
    """The secret values scrub masks: text of 4+ characters, longest first (the alternation must try a longer secret first)."""
    return tuple(sorted({s for s in secret_values if isinstance(s, str) and len(s) >= 4}, key=len, reverse=True))


def _secret_pattern(values: Tuple[str, ...]) -> Optional["re.Pattern[str]"]:
    return re.compile("|".join(re.escape(s) for s in values), re.IGNORECASE) if values else None


class _ScrubPattern:
    """A transport's compiled secret-value pattern and the values it was built from (W61 B9 P6). It holds secrets, so repr is "***"
    and it cannot be pickled or copied, like _Secret."""

    __slots__ = ("values", "pattern")

    def __init__(self, values: Tuple[str, ...]) -> None:
        self.values = values
        self.pattern = _secret_pattern(values)

    def __repr__(self) -> str:
        return REDACTED

    __str__ = __repr__

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a secret pattern cannot be pickled or copied")


def scrub(obj: Any, secret_values: Iterable[str] = ()) -> Any:
    """obj as plain data with every secret-looking key dropped and every known secret value replaced by "***" inside text, in any
    letter case (a venue may echo a key upper-cased)."""
    return _scrub_with(obj, _secret_pattern(_mask_values(secret_values)))


def _scrub_with(obj: Any, pattern: Optional["re.Pattern[str]"]) -> Any:
    def walk(o: Any) -> Any:
        if isinstance(o, Mapping):
            return {str(k): walk(v) for k, v in o.items() if not is_secret_key(k)}
        if isinstance(o, (list, tuple)):
            return [walk(v) for v in o]
        if isinstance(o, str):
            return pattern.sub(REDACTED, o) if pattern is not None else o
        if o is None or isinstance(o, (bool, int, Decimal)):
            return o
        return type(o).__name__
    return walk(obj)


def _refusal(reason: str, *, status: Optional[str] = None) -> Dict[str, Any]:
    return {"accepted": False, "status": status or reason, "reasons": [reason]}


def _mapping(payload: Any) -> Mapping[str, Any]:
    if not isinstance(payload, Mapping):
        raise TransportInputError("PAYLOAD_NOT_MAPPING")
    return payload


def _label(cloid: Any) -> str:
    if not isinstance(cloid, str) or not _LABEL_RE.fullmatch(cloid):
        raise TransportInputError("CLOID_INVALID")
    return cloid


def _side(side: Any) -> str:
    if side not in SIDES:
        raise TransportInputError("SIDE_INVALID")
    return side


def _flag(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise TransportInputError(f"{name}_NOT_BOOL")
    return value


def refuse_testnet_url(url: Any, strict_mainnet_only: Any = True, *, production_host: Optional[str] = None) -> None:
    """While strict_mainnet_only is True (the default) the base URL must be plain ASCII https on port 443 with no userinfo, query or
    fragment, no IP literal, no testnet marker and no testnet host label (test, testnet, sandbox, demo, staging, stage, devnet, uat,
    qa), and its host must be exactly production_host when one is given (review P0-3). Raises TransportInputError."""
    if not _flag(strict_mainnet_only, "STRICT_MAINNET_ONLY"):
        return
    if not isinstance(url, str) or not url.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in url) or len(url) > 2048:
        raise TransportInputError("BASE_URL_INVALID")
    low = url.lower()
    if url in (DERIBIT_TESTNET_URL, KALSHI_DEMO_URL) or any(m in low for m in _TESTNET_URL_MARKERS):
        raise TransportInputError("TESTNET_URL_REFUSED")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise TransportInputError("BASE_URL_INVALID") from None
    if parts.scheme != "https":
        raise TransportInputError("BASE_URL_NOT_HTTPS")
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        raise TransportInputError("BASE_URL_USERINFO_REFUSED")
    if parts.fragment or "#" in url or parts.query or "?" in url:
        raise TransportInputError("BASE_URL_QUERY_OR_FRAGMENT_REFUSED")
    if port not in (None, 443):
        raise TransportInputError("BASE_URL_PORT_REFUSED")
    host = (parts.hostname or "").lower()
    if not host:
        raise TransportInputError("BASE_URL_INVALID")
    try:
        ipaddress.ip_address(host)
        raise TransportInputError("BASE_URL_IP_LITERAL_REFUSED")
    except ValueError:
        pass
    if any(label in _TESTNET_HOST_LABELS for label in host.split(".")):
        raise TransportInputError("TESTNET_URL_REFUSED")
    if production_host is not None and host != production_host:
        raise TransportInputError("BASE_URL_NOT_PRODUCTION_HOST")


def _is_link(p: Path) -> bool:
    """p is a symlink or a Windows junction (mount-point reparse point). One os.lstat (W61 B9 P7) gives the answer Path.is_symlink()
    plus Path.is_junction() gave with two: False when the path cannot be stat'ed (missing, bad name), as they return. Never cached:
    a swapped folder is refused on the next access."""
    try:
        st = os.lstat(p)
    except (OSError, ValueError):
        return False
    return stat.S_ISLNK(st.st_mode) or getattr(st, "st_reparse_tag", None) == _mount_point_tag()


def _mount_point_tag() -> int:
    """Windows-only stat constant (0xA0000003, winnt.h). Read per call with a fallback (R-020): the bare attribute raised
    AttributeError on Linux, crashing every Polymarket / MT5 file access there; a Linux stat has no st_reparse_tag, so the
    comparison is simply False and S_ISLNK still refuses symlinks."""
    return getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _refuse_link(*paths: Path) -> None:
    for p in paths:
        if _is_link(p):
            raise TransportError("SYMLINK_REFUSED")


_MISSING = object()


def _read_json_file(p: Path) -> Any:
    _refuse_link(p)
    try:
        raw = p.read_bytes()
    except FileNotFoundError:
        return _MISSING
    except OSError:
        raise TransportError("FILE_UNREADABLE") from None
    return parse_json_exact(raw)


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


# One lock per durable path in this process (Polymarket cloid index, MT5 bridge folder): two transports built on the same path
# serialise their check-then-write, so neither can send what the other is sending.
_LOCKS: Dict[Path, Any] = {}
_LOCKS_GUARD = threading.Lock()


def _path_lock(p: Path) -> Any:
    key = Path(os.path.abspath(p)).resolve()
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


class _PolyIndex:
    """The Polymarket cloid index of one path in this process, shared like its lock: the entries (snapshot + journal replayed) and
    the stat signature of the snapshot, .bak and journal when this process last read or wrote them. entries is None until loaded,
    and again after any write that failed or any change on disk this process did not make: the next use then re-reads from disk,
    so outside damage still fails closed."""

    __slots__ = ("entries", "sig", "lock_fd", "ready")

    def __init__(self) -> None:
        self.entries: Optional[Dict[str, Dict[str, Any]]] = None
        self.sig: Any = None
        self.lock_fd: Optional[int] = None      # the OS lock on <index_path>.lock, held for the life of this process
        self.ready = False                      # a journal with no genesis line beside a v2 snapshot + .bak: records may be appended


_POLY_INDEXES: Dict[Path, _PolyIndex] = {}


def _poly_index_state(p: Path) -> _PolyIndex:
    key = Path(os.path.abspath(p)).resolve()
    with _LOCKS_GUARD:
        return _POLY_INDEXES.setdefault(key, _PolyIndex())


def _file_sig(p: Path) -> Optional[Tuple[int, int, int]]:
    try:
        st = os.stat(p)
    except FileNotFoundError:
        return None
    except OSError:
        raise TransportError("FILE_UNREADABLE") from None
    return st.st_ino, st.st_size, st.st_mtime_ns


def _append_line(p: Path, line: bytes, sync: bool) -> None:
    """One record appended with O_APPEND (never O_CREAT: a journal that vanished is an error, not a fresh start), fsync'd when sync.
    A failed write or fsync is cut back off, so the journal never holds half a record with a whole one after it. Local on purpose:
    apex/fsutil.py has no append primitive and is left untouched."""
    fd = os.open(p, os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0))
    try:
        start = os.fstat(fd).st_size
        try:
            view = memoryview(line)
            while view:
                n = os.write(fd, view)
                if n <= 0:
                    raise OSError("SHORT_WRITE")
                view = view[n:]
            if sync:
                os.fsync(fd)
        except BaseException:
            try:
                os.ftruncate(fd, start)
            except OSError:
                pass
            raise
    finally:
        os.close(fd)


def _poly_journal_genesis(journal: Path) -> None:
    """Creates the journal holding only the genesis line, atomically: written and fsync'd under <journal>.new, then moved to the
    journal's name without ever replacing one (os.rename on Windows refuses an existing target, os.link elsewhere), then the folder
    fsync'd. A crash leaves either no journal or the whole genesis journal, never an empty one, so an empty journal still means a
    compacted one whose v2 snapshot must be there (W62 A-6)."""
    tmp = journal.with_name(journal.name + POLY_JOURNAL_NEW_SUFFIX)
    _refuse_link(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    try:
        os.write(fd, POLY_JOURNAL_GENESIS + b"\n")
        os.fsync(fd)
    finally:
        os.close(fd)
    if os.name == "nt":
        os.rename(tmp, journal)
    else:
        os.link(tmp, journal)
        os.unlink(tmp)
    fsutil._fsync_dir(journal.parent)


def _poly_local_order_hash(order: Mapping[str, Any], neg_risk: bool) -> Optional[str]:
    """The order's EIP-712 digest (the id the CLOB gives it), computed here when the signer did not return it (W62 A-13), so a send
    that timed out can still be looked up rather than stay SEND_UNRESOLVED. None when it cannot be computed (no eth_account, an
    order the Order struct refuses): the send goes on as before, with no order id."""
    try:
        from apex.live.live_signers import polymarket_order_hash
        out = polymarket_order_hash(order, neg_risk)
    except Exception:
        return None
    return out if isinstance(out, str) and _ORDER_HASH_RE.fullmatch(out) else None


# Windows byte-range locks are mandatory: the lock is one byte far past the (empty) file's end, so reading the file never trips on it.
POLY_LOCK_OFFSET = 1 << 30
# A dead holder's lock is dropped by the OS, but on Windows not necessarily at once ("the time it takes ... depends upon available
# system resources", LockFileEx). A refused lock is retried over ~70 ms before POLY_INDEX_LOCKED; a held lock is never broken.
POLY_LOCK_RETRY_S = (0.01, 0.02, 0.04)


def _os_lock(p: Path) -> int:
    """An exclusive, non-blocking OS lock on p (msvcrt.locking on Windows, fcntl.flock elsewhere), held through the returned fd. Both
    conflict between two handles even inside one process, and the OS drops the lock when the process dies. Another holder is
    POLY_INDEX_LOCKED: one process per index path, so no other process can compact or append under this one. A lock still held
    means a live handle, so it is never taken over; the holder's pid and lock time are written into the file for the operator
    (polymarket_index_lock_holder)."""
    _refuse_link(p.parent, p)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(p, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    except OSError:
        raise TransportError("POLY_INDEX_LOCK_FAILED") from None
    for delay in (*POLY_LOCK_RETRY_S, None):
        try:
            if os.name == "nt":
                os.lseek(fd, POLY_LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if delay is None:
                os.close(fd)
                _LOG.warning("polymarket index lock held by %s", _poly_lock_holder(p))
                raise TransportError("POLY_INDEX_LOCKED") from None
            time.sleep(delay)
    try:                                                    # diagnostic only: a failed write never costs the lock
        rec = dumps_exact({"pid": os.getpid(), "locked_ms": _now_ms()}).encode("utf-8") + b"\n"
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, rec)
    except OSError:
        pass
    return fd


def _poly_lock_holder(p: Path) -> Optional[Dict[str, Any]]:
    """The holder record in a lock file ({"pid", "locked_ms"}), or None when there is none to read. Diagnostic only."""
    try:
        with open(p, "rb") as f:
            doc = parse_json_exact(f.read(4096).split(b"\n", 1)[0])
    except (OSError, TransportError):
        return None
    if not (isinstance(doc, Mapping) and type(doc.get("pid")) is int):
        return None
    return dict(doc)


def _poly_index_release(st: _PolyIndex) -> None:
    """Drops a path's OS lock and forgets its index. Never called on a live path (the lock is held for the life of the process); it
    stands in for a process exit in tests."""
    fd, st.lock_fd, st.entries, st.sig = st.lock_fd, None, None, None
    if fd is None:
        return
    try:
        if os.name == "nt":
            os.lseek(fd, POLY_LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# ===================================================================================================== HTTP plumbing and the I/O gate

@dataclass(frozen=True, repr=False)
class HttpRequest:
    """What an injected HTTP client is handed. It returns (status_code: int, body: bytes | str); it may raise on a transport failure.
    repr shows the method, the path without its query and the header NAMES only."""

    method: str
    url: str
    path: str
    headers: Mapping[str, str]
    body: bytes = b""

    def __repr__(self) -> str:
        return f"HttpRequest({self.method} {self.path.split('?')[0]}, headers={sorted(self.headers)}, body_bytes={len(self.body)})"

    __str__ = __repr__


HttpClient = Callable[[HttpRequest], Tuple[int, Union[bytes, str]]]


def _http_call(client: Any, req: HttpRequest) -> Tuple[int, Any]:
    try:
        out = client(req)
    except Exception as e:                      # its message may hold a URL or header: only the type is kept
        raise TransportError(f"HTTP_CLIENT_RAISED_{type(e).__name__}") from None
    if not (isinstance(out, tuple) and len(out) == 2 and type(out[0]) is int):
        raise TransportError("HTTP_RESPONSE_MALFORMED")
    status, raw = out
    if raw is None or raw == b"" or raw == "":
        return status, None
    try:
        return status, parse_json_exact(raw)
    except TransportError:
        if status >= 300:                       # an error page that is not JSON: the status says enough
            return status, None
        raise


class _GatedTransport:
    FLAG_ENV = ""
    VENUE = ""

    def __init__(self, *, allow_network: bool, env: Optional[Mapping[str, str]]) -> None:
        self.allow_network = _flag(allow_network, "ALLOW_NETWORK")
        self._env = env
        self._lock = threading.RLock()

    @property
    def armed(self) -> bool:
        """The env flag is exactly "1", read on every call: unsetting it disarms the next opening. Gates openings only."""
        env = os.environ if self._env is None else self._env
        try:
            return env.get(self.FLAG_ENV) == "1"
        except Exception:
            return False

    def _client_missing(self, op: str) -> Optional[str]:
        raise NotImplementedError

    def block_reason(self, op: str = "send") -> Optional[str]:
        """Why no I/O may happen at all (network not allowed, no client or credentials), or None. Arming is not part of it: it
        gates openings only (_disarmed_opening), so lookups, cancels, positions, heartbeats and reductions always go."""
        if self.allow_network is not True:
            return "NETWORK_NOT_ALLOWED"
        return self._client_missing(op)

    NEEDS_ELIGIBILITY = False

    def _disarmed_opening(self, reduce_only: Any, eligibility_checked: bool = False) -> Optional[Dict[str, Any]]:
        """Inside the lock: TRANSPORT_DISARMED for an opening while the flag is not exactly "1"; for a venue that NEEDS_ELIGIBILITY,
        ELIGIBILITY_NOT_CHECKED unless _opening_eligibility() passed for this same call before the lock was taken (it may have
        seen the transport disarmed, or the payload as a reduction). None for a validated reduction or when cleared."""
        if reduce_only is True:
            return None
        if not self.armed:
            return _refusal("TRANSPORT_DISARMED")
        if self.NEEDS_ELIGIBILITY and eligibility_checked is not True:
            return _refusal("ELIGIBILITY_NOT_CHECKED")
        return None

    def _opening_eligibility(self, validated_reduce_only: Callable[[], Any]) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Run BEFORE the per-index lock, which reduce-only sends, cancels and lookups share: the eligibility check may wait on the
        network (Polymarket geoblock), so it must never hold that lock. Returns (refusal or None, checked). Only an armed opening
        whose payload validates with reduce_only not True is checked; anything else returns (None, False) and the locked path
        refuses it with its own code (or sends the reduction)."""
        if not self.NEEDS_ELIGIBILITY or self.block_reason("send") or not self.armed:
            return None, False
        try:
            if validated_reduce_only() is True:
                return None, False
        except (TransportInputError, TransportBlocked):
            return None, False
        try:
            self._eligibility_check()
        except TransportBlocked as e:
            return _refusal(e.reason), False
        return None, True

    def _eligibility_check(self) -> None:
        """Venue eligibility for an OPENING (counsel record / geoblock); raises TransportBlocked. Never called under self._lock."""

    def _env_now(self) -> Mapping[str, str]:
        return os.environ if self._env is None else self._env

    def _counsel_record(self) -> Dict[str, Any]:
        today = datetime.fromtimestamp(int(self._clock_ms()) / 1000, timezone.utc).date()
        return load_counsel_record(self.VENUE, self._env_now(), today)

    def _require_io(self, op: str) -> None:
        reason = self.block_reason(op)
        if reason:
            raise TransportBlocked(reason)

    def _secret_values(self) -> Tuple[str, ...]:
        return ()

    def _clean(self, obj: Any) -> Any:
        """scrub(obj, self._secret_values()) with the secret pattern compiled once and rebuilt only when the secret set changes (a
        token refresh): the values are compared on every call, so a new secret is masked at once (W61 B9 P6)."""
        values = _mask_values(self._secret_values())
        cached = getattr(self, "_scrub_cache", None)
        if cached is None or cached.values != values:
            cached = _ScrubPattern(values)
            self._scrub_cache = cached
        return _scrub_with(obj, cached.pattern)

    def __repr__(self) -> str:
        client = "none" if self._client_missing("send") == "NO_CLIENT_INJECTED" else "injected"
        return (f"{type(self).__name__}(venue={self.VENUE}, armed={self.armed}, allow_network={self.allow_network}, "
                f"client={client}, credentials={REDACTED})")

    __str__ = __repr__

    def __reduce_ex__(self, protocol: Any) -> Any:
        raise TypeError("a transport holds credentials and cannot be pickled or copied")


def _values(*secrets: _Secret) -> Tuple[str, ...]:
    return tuple(s.reveal() for s in secrets if s.present)


# ===================================================================================================== counsel record + geoblock gate
# COUNSEL_ELIGIBILITY_REQUIRED is enforced here (W62 B2): an OPENING on Polymarket or Kalshi needs, on every call,
#   1. a pinned owner counsel record (hash-pinned, not cryptographically signed): env APEX_<VENUE>_COUNSEL_RECORD names a JSON file
#      of COUNSEL_RECORD_FIELDS whose record_sha256 is sha256(canonical JSON of every other field) AND equals the owner's pin in env
#      APEX_<VENUE>_COUNSEL_RECORD_SHA256 (editing the file breaks the hash; swapping files breaks the pin). The record must say
#      eligible true, cover today's UTC date (opinion_date <= today < expiry_date), run at most COUNSEL_RECORD_MAX_VALIDITY_DAYS
#      (366) from opinion_date to expiry_date (a longer record is refused, so counsel is re-confirmed at least yearly) and name this
#      venue. A record anywhere under the repository checkout (not only tests/), or whose pin is a known checked-in fixture / bench
#      pin (KNOWN_FIXTURE_COUNSEL_PINS), is COUNSEL_RECORD_FIXTURE_REFUSED before the file is read; so is one whose counsel or entity
#      text says it is "not a legal opinion" (COUNSEL_NOT_AN_OPINION_PHRASE, what every APEX-minted test / bench record writes);
#   2. Polymarket only: a live check of Polymarket's official geoblock endpoint (GET https://polymarket.com/api/geoblock -> {"blocked":
#      bool, "ip", "country": ISO alpha-2, "region"}; docs.polymarket.com/developers/CLOB/geoblock, checked 2026-12-04) through the
#      injected client, i.e. from the trading host. blocked true, a country other than the record's jurisdiction, an unreachable
#      endpoint (Komdigi blocked Polymarket in Indonesia in May 2026: an ISP block shows up as unreachable) or a malformed answer
#      refuses the opening. A pass is reused for GEOBLOCK_RECHECK_MS (2 min); a failure is cached for GEOBLOCK_NEGATIVE_CACHE_MS
#      (45 s), so while the endpoint is down or blackholed every opening is refused at once without another network call. Kalshi
#      documents no public geoblock endpoint (eligibility is account KYC), so Kalshi needs the counsel record only.
# The check runs in send() BEFORE the per-index lock (_opening_eligibility), only for an armed opening whose validated reduce_only is
# not True: a slow or blackholed geoblock call can never delay a reduce-only SELL, a cancel or a lookup waiting on that lock.
# Reductions, lookups and cancels never pass through this gate; paper and shadow books never build a transport.
COUNSEL_RECORD_SCHEMA = "apex.pred_counsel_record.v1"
COUNSEL_RECORD_FIELDS = ("schema", "venue", "entity", "jurisdiction", "counsel", "opinion_date", "expiry_date", "eligible",
                         "record_sha256")
COUNSEL_RECORD_MAX_BYTES = 16 * 1024
POLYMARKET_GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
POLYMARKET_GEOBLOCK_PATH = "/api/geoblock"
GEOBLOCK_RECHECK_MS = 2 * 60 * 1000          # a pass is reused this long (review: <= 2 min)
GEOBLOCK_NEGATIVE_CACHE_MS = 45 * 1000        # a failure is reused this long: a down endpoint refuses openings without a new call
COUNSEL_RECORD_MAX_VALIDITY_DAYS = 366
# Checked-in test fixtures (tests/fixtures/pred_counsel/*.json) and the latency bench's record (apex/latency_bench.py
# _pred_counsel_env, 2026-01-01..2099-12-31): never accepted as a live counsel record.
KNOWN_FIXTURE_COUNSEL_PINS = frozenset({
    "e48ec175d44e63ffa42303f88ce710ec5b4c93235c98814fab50da08e6587ff2",     # tests/fixtures/pred_counsel/polymarket.json
    "675ffb9a09665f8b99fbd16e0270219d4e36375940431f7e265828dc63524149",     # tests/fixtures/pred_counsel/kalshi.json
    "7b323d996a0d3454cbdcbeacb39e37b7ce6ffb47b5f699bb09800d658f879443",     # latency_bench polymarket
    "0e18f510a60fbc4a924d7c9d4b8db34a77d2b82b90ec8361e84062b478bdfc66",     # latency_bench kalshi
})
# N-008: the bench mints a fresh-token record whose pin is never on the list above, so the text is checked too: a record whose
# counsel or entity contains this phrase (casefold) is COUNSEL_RECORD_FIXTURE_REFUSED. A bare word ("bench", "fixture") is not
# used: it refuses real names (Benchmark Legal LLP, Bench & Partners, Workbench Law, Fixtures & Fittings Holdings).
COUNSEL_NOT_AN_OPINION_PHRASE = "not a legal opinion"
_REPO_ROOT = Path(__file__).resolve().parents[2]
_ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_COUNTRY_RE = re.compile(r"[A-Z]{2}")


def counsel_record_env(venue: str) -> Tuple[str, str]:
    """(path env name, owner pin env name) for a prediction venue."""
    tag = venue.upper()
    return f"APEX_{tag}_COUNSEL_RECORD", f"APEX_{tag}_COUNSEL_RECORD_SHA256"


def counsel_record_sha256(record: Mapping[str, Any]) -> str:
    """sha256 hex of the canonical JSON (sorted keys, compact) of every field except record_sha256."""
    body = {k: v for k, v in record.items() if k != "record_sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")).hexdigest()


def load_counsel_record(venue: str, env: Mapping[str, str], today: date) -> Dict[str, Any]:
    """The venue's counsel record if every check passes; TransportBlocked(<COUNSEL_*>) otherwise. Fails closed on anything odd."""
    path_env, pin_env = counsel_record_env(venue)
    path, pin = env.get(path_env), env.get(pin_env)
    if not path:
        raise TransportBlocked("COUNSEL_RECORD_MISSING")
    if not isinstance(pin, str) or not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise TransportBlocked("COUNSEL_RECORD_PIN_MISSING")
    if pin in KNOWN_FIXTURE_COUNSEL_PINS or _under_repo_checkout(path):
        raise TransportBlocked("COUNSEL_RECORD_FIXTURE_REFUSED")
    try:
        raw = Path(path).read_bytes()
        if len(raw) > COUNSEL_RECORD_MAX_BYTES:
            raise TransportBlocked("COUNSEL_RECORD_UNREADABLE")
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys, parse_float=Decimal,
                         parse_constant=_refuse_constant)
    except TransportBlocked:
        raise
    except (OSError, ValueError, TransportError):
        raise TransportBlocked("COUNSEL_RECORD_UNREADABLE") from None
    if not isinstance(doc, dict) or set(doc) != set(COUNSEL_RECORD_FIELDS) or doc["schema"] != COUNSEL_RECORD_SCHEMA:
        raise TransportBlocked("COUNSEL_RECORD_SCHEMA_INVALID")
    texts = ("entity", "jurisdiction", "counsel", "opinion_date", "expiry_date", "record_sha256")
    if any(not isinstance(doc[k], str) or not doc[k].strip() or _has_ctl(doc[k]) for k in texts) \
            or not _COUNTRY_RE.fullmatch(doc["jurisdiction"]) or type(doc["eligible"]) is not bool:
        raise TransportBlocked("COUNSEL_RECORD_SCHEMA_INVALID")
    if any(COUNSEL_NOT_AN_OPINION_PHRASE in doc[k].casefold() for k in ("counsel", "entity")):
        raise TransportBlocked("COUNSEL_RECORD_FIXTURE_REFUSED")    # N-008: a record that says it is no opinion is never one
    try:
        if not (_ISO_DATE_RE.fullmatch(doc["opinion_date"]) and _ISO_DATE_RE.fullmatch(doc["expiry_date"])):
            raise ValueError
        start, end = date.fromisoformat(doc["opinion_date"]), date.fromisoformat(doc["expiry_date"])
    except ValueError:
        raise TransportBlocked("COUNSEL_RECORD_SCHEMA_INVALID") from None
    if doc["venue"] != venue:
        raise TransportBlocked("COUNSEL_RECORD_VENUE_MISMATCH")
    digest = counsel_record_sha256(doc)
    if not hmac.compare_digest(doc["record_sha256"], digest):
        raise TransportBlocked("COUNSEL_RECORD_HASH_MISMATCH")
    if not hmac.compare_digest(pin, digest):
        raise TransportBlocked("COUNSEL_RECORD_PIN_MISMATCH")
    if doc["eligible"] is not True:
        raise TransportBlocked("COUNSEL_RECORD_NOT_ELIGIBLE")
    if (end - start).days > COUNSEL_RECORD_MAX_VALIDITY_DAYS:
        raise TransportBlocked("COUNSEL_RECORD_VALIDITY_TOO_LONG")
    if today < start:
        raise TransportBlocked("COUNSEL_RECORD_NOT_YET_VALID")
    if today >= end:
        raise TransportBlocked("COUNSEL_RECORD_EXPIRED")
    return doc


def _under_repo_checkout(path: Any) -> bool:
    """N-008: True for a path anywhere under this repository checkout (fixtures, bench output, state/ copies): a live counsel
    record is an owner file kept outside the code tree."""
    try:
        resolved = Path(path).resolve()
    except (OSError, ValueError, TypeError, RuntimeError):
        return True                                       # unresolvable: fail closed
    return resolved == _REPO_ROOT or _REPO_ROOT in resolved.parents


def check_polymarket_geoblock(client: Any, jurisdiction: str) -> Dict[str, Any]:
    """Ask Polymarket's geoblock endpoint through the injected client (the trading host's own IP). TransportBlocked unless the
    answer is a 200 with blocked false and a country equal to the counsel record's jurisdiction."""
    try:
        status, doc = _http_call(client, HttpRequest("GET", POLYMARKET_GEOBLOCK_URL, POLYMARKET_GEOBLOCK_PATH, {}, b""))
    except TransportError:
        raise TransportBlocked("GEOBLOCK_UNREACHABLE") from None
    if status != 200:
        raise TransportBlocked("GEOBLOCK_UNREACHABLE")
    if not isinstance(doc, Mapping) or type(doc.get("blocked")) is not bool or not isinstance(doc.get("country"), str) \
            or not _COUNTRY_RE.fullmatch(doc["country"]):
        raise TransportBlocked("GEOBLOCK_MALFORMED")
    if doc["blocked"]:
        raise TransportBlocked("GEOBLOCK_BLOCKED")
    if doc["country"] != jurisdiction:
        raise TransportBlocked("GEOBLOCK_JURISDICTION_MISMATCH")
    return {"blocked": False, "country": doc["country"]}


# ===================================================================================================== Deribit V2 options

DERIBIT_VENUE = "deribit"
DERIBIT_URL = "https://www.deribit.com/api/v2"
DERIBIT_TESTNET_URL = "https://test.deribit.com/api/v2"
DERIBIT_PRODUCTION_HOST = "www.deribit.com"
DERIBIT_MONTHS = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
DERIBIT_ORDER_STATES = ("open", "filled", "rejected", "cancelled", "untriggered")
DERIBIT_DEAD_STATES = ("rejected", "cancelled")
DERIBIT_AUTH_ERRORS = (13004, 13009)        # invalid_credentials, unauthorized: the cached token is dropped
DERIBIT_AMBIGUOUS_ERRORS = (-32603, 13888)  # internal_error, timed_out: the order may exist, so unknown, never a refusal
_DERIBIT_NAME_RE = re.compile(r"([A-Z]{2,10})-([1-9]|[12][0-9]|3[01])(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)([0-9]{2})"
                              r"-([1-9][0-9]{0,9})-([CP])")


@dataclass(frozen=True)
class DeribitOptionSpec:
    currency: str
    contract_step: Decimal                   # amount step, in contracts (1 contract = 1 coin)
    min_amount: Decimal
    tick_size: Decimal                       # the finest premium tick, in the coin
    tick_size_steps: Tuple[Tuple[Decimal, Decimal], ...] = ()   # (above_price, tick_size), ascending

    def __post_init__(self) -> None:
        ok = isinstance(self.currency, str) and bool(_CURRENCY_RE.fullmatch(self.currency)) \
            and all(_exact(v) for v in (self.contract_step, self.min_amount, self.tick_size)) \
            and isinstance(self.tick_size_steps, tuple) \
            and all(isinstance(s, tuple) and len(s) == 2 and _exact(s[0]) and _exact(s[1]) for s in self.tick_size_steps)
        if ok:
            ok = self.contract_step > 0 and self.min_amount >= self.contract_step and self.tick_size > 0 \
                and all(above > 0 and tick > 0 and _on_step(tick, self.tick_size) for above, tick in self.tick_size_steps)
            aboves = [above for above, _tick in self.tick_size_steps]
            ok = ok and all(b > a for a, b in zip(aboves, aboves[1:]))      # strictly ascending, one tick per band
        if not ok:
            raise TransportInputError("DERIBIT_SPEC_INVALID")


DERIBIT_OPTION_SPECS: Dict[str, DeribitOptionSpec] = {
    "BTC": DeribitOptionSpec("BTC", Decimal("0.1"), Decimal("0.1"), Decimal("0.0001"), ((Decimal("0.005"), Decimal("0.0005")),)),
    "ETH": DeribitOptionSpec("ETH", Decimal("1"), Decimal("1"), Decimal("0.0001"), ((Decimal("0.005"), Decimal("0.0005")),)),
}


def deribit_spec_from_instrument(rec: Mapping[str, Any]) -> DeribitOptionSpec:
    """A spec from one public/get_instruments option record (parsed with parse_json_exact): confirms the table before arming."""
    if not isinstance(rec, Mapping) or rec.get("kind") != "option":
        raise TransportInputError("DERIBIT_INSTRUMENT_NOT_OPTION")
    cur = rec.get("base_currency")
    if not isinstance(cur, str) or not _CURRENCY_RE.fullmatch(cur):
        raise TransportInputError("DERIBIT_INSTRUMENT_CURRENCY_INVALID")
    step = dec(rec.get("min_trade_amount"), "min_trade_amount")
    steps = []
    for s in rec.get("tick_size_steps") or ():
        if not isinstance(s, Mapping):
            raise TransportInputError("DERIBIT_TICK_STEPS_INVALID")
        steps.append((dec(s.get("above_price"), "above_price"), dec(s.get("tick_size"), "tick_size")))
    return DeribitOptionSpec(cur, step, step, dec(rec.get("tick_size"), "tick_size"), tuple(sorted(steps)))


def _deribit_spec(currency: str, spec: Optional[DeribitOptionSpec], specs: Optional[Mapping[str, DeribitOptionSpec]] = None
                  ) -> DeribitOptionSpec:
    if spec is not None:
        return spec
    found = (specs if specs is not None else DERIBIT_OPTION_SPECS).get(currency)
    if found is None:
        raise TransportInputError("DERIBIT_CURRENCY_NOT_SUPPORTED")
    return found


def deribit_tick_for(price: Decimal, spec: DeribitOptionSpec) -> Decimal:
    """The tick that applies at price: tick_size below the first above_price, the step's tick from it on."""
    tick = spec.tick_size
    for above, step_tick in spec.tick_size_steps:
        if price >= above:
            tick = step_tick
    return tick


def deribit_price_on_grid(price: Decimal, spec: DeribitOptionSpec) -> bool:
    return price > 0 and _on_step(price, deribit_tick_for(price, spec))


def round_deribit_option_price(px: Any, *, side: str, currency: str = "BTC", spec: Optional[DeribitOptionSpec] = None) -> Decimal:
    """px on Deribit's tick_size_steps grid, never worse than intended: a BUY rounds DOWN (pay less), a SELL rounds UP (receive more).
    side has no default on purpose: a wrong default would round a SELL the costly way."""
    sp = _deribit_spec(currency, spec)
    buy = _side(side) == "BUY"
    p = dec(px, "price")
    if p <= 0:
        raise TransportInputError("PRICE_NOT_POSITIVE")
    out = p
    for _ in range(8):                          # a rounding that crosses a step boundary is checked against the new band's tick
        tick = deribit_tick_for(out, sp)
        nxt = floor_step(out, tick) if buy else ceil_step(out, tick)
        if nxt == out:
            break
        out = nxt
    else:
        raise TransportInputError("PRICE_GRID_UNSTABLE")
    if out < sp.tick_size:
        raise TransportInputError("PRICE_BELOW_MIN_TICK")
    return out


def round_deribit_option_amount(amount: Any, *, currency: str = "BTC", spec: Optional[DeribitOptionSpec] = None) -> Decimal:
    """amount rounded DOWN onto the contract step (never rounds risk up). May return 0: an opening below min_amount is the caller's
    refusal."""
    sp = _deribit_spec(currency, spec)
    a = dec(amount, "amount")
    if a < 0:
        raise TransportInputError("AMOUNT_NEGATIVE")
    return floor_step(a, sp.contract_step)


def deribit_instrument_name(currency: str, expiry: date, strike: Any, option_type: str) -> str:
    """BTC-5JUN26-90000-P: day without a leading zero, upper-case month, two-digit year, integer strike, C or P."""
    if not isinstance(currency, str) or not _CURRENCY_RE.fullmatch(currency):
        raise TransportInputError("CURRENCY_INVALID")
    if not isinstance(expiry, date):
        raise TransportInputError("EXPIRY_INVALID")
    d = expiry.date() if isinstance(expiry, datetime) else expiry
    k = dec(strike, "strike")
    if k <= 0 or k != k.to_integral_value() or k >= Decimal(10) ** 10:
        raise TransportInputError("STRIKE_INVALID")
    if option_type not in ("C", "P"):
        raise TransportInputError("OPTION_TYPE_INVALID")
    if not 2000 <= d.year <= 2099:
        raise TransportInputError("EXPIRY_INVALID")
    return f"{currency}-{d.day}{DERIBIT_MONTHS[d.month - 1]}{d.year % 100:02d}-{plain(k)}-{option_type}"


def parse_deribit_instrument_name(name: Any) -> Tuple[str, date, Decimal, str]:
    m = _DERIBIT_NAME_RE.fullmatch(name) if isinstance(name, str) else None
    if not m:
        raise TransportInputError("INSTRUMENT_NAME_INVALID")
    cur, day, mon, yy, strike, kind = m.groups()
    try:
        expiry = date(2000 + int(yy), DERIBIT_MONTHS.index(mon) + 1, int(day))
    except ValueError:
        raise TransportInputError("INSTRUMENT_NAME_INVALID") from None
    return cur, expiry, Decimal(strike), kind


def deribit_rpc(method: str, params: Mapping[str, Any], request_id: int) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": dict(params)}


def build_deribit_order_params(payload: Any, specs: Optional[Mapping[str, DeribitOptionSpec]] = None
                               ) -> Tuple[str, Dict[str, Any]]:
    """(method, params) for private/buy or private/sell from a rail payload, every number checked on the venue grid. label = cloid
    is the idempotency key the rails look up; reduce_only and post_only pass through (post_only with reject_post_only, so the venue
    refuses instead of moving the price)."""
    p = _mapping(payload)
    if p.get("venue", DERIBIT_VENUE) != DERIBIT_VENUE:
        raise TransportInputError("VENUE_MISMATCH")
    cloid = _label(p.get("cloid"))
    if p.get("label", cloid) != cloid:
        raise TransportInputError("LABEL_NOT_CLOID")
    side = _side(p.get("side"))
    method = "private/buy" if side == "BUY" else "private/sell"
    if p.get("method", method) != method:
        raise TransportInputError("METHOD_SIDE_MISMATCH")
    name = p.get("instrument_name")
    cur = parse_deribit_instrument_name(name)[0]
    spec = _deribit_spec(cur, None, specs)
    reduce_only = _flag(p.get("reduce_only"), "REDUCE_ONLY")
    post_only = _flag(p.get("post_only", False), "POST_ONLY")
    amount = dec(p.get("amount"), "amount")
    if amount <= 0:
        raise TransportInputError("AMOUNT_NOT_POSITIVE")
    if not _on_step(amount, spec.contract_step):
        raise TransportInputError("AMOUNT_OFF_STEP")
    if not reduce_only and amount < spec.min_amount:
        raise TransportInputError("BELOW_MIN_AMOUNT")
    otype = p.get("type", "limit")
    params: Dict[str, Any] = {"instrument_name": name, "amount": amount, "type": otype, "label": cloid, "reduce_only": reduce_only}
    if otype == "limit":
        price = dec(p.get("price"), "price")
        if not deribit_price_on_grid(price, spec):
            raise TransportInputError("PRICE_OFF_TICK")
        params["price"] = price
        if post_only:
            params["post_only"] = True
            params["reject_post_only"] = True
    elif otype == "market":
        if not reduce_only:
            raise TransportInputError("MARKET_OPENING_REFUSED")     # an opening always names its worst price
        if p.get("price") is not None or post_only:
            raise TransportInputError("MARKET_ORDER_FIELDS_INVALID")
    else:
        raise TransportInputError("ORDER_TYPE_INVALID")
    return method, params


def normalize_deribit_order(o: Any) -> Dict[str, Any]:
    """A Deribit order record in the shape the rails read (status / order_state, filled_amount, direction, reduce_only)."""
    if not isinstance(o, Mapping):
        raise TransportError("DERIBIT_ORDER_INVALID")
    state = str(o.get("order_state", "")).strip().lower()
    direction = str(o.get("direction", "")).strip().upper()
    if state not in DERIBIT_ORDER_STATES or direction not in SIDES:
        raise TransportError("DERIBIT_ORDER_INVALID")
    raw_price = o.get("price")                  # a number, or the text "market_price" for a market order
    try:
        amount = dec(o.get("amount"), "amount")
        filled = dec(o.get("filled_amount"), "filled_amount")
        price = dec(raw_price, "price") if isinstance(raw_price, (int, Decimal)) and not isinstance(raw_price, bool) else None
    except TransportInputError:
        raise TransportError("DERIBIT_ORDER_INVALID") from None
    if amount <= 0 or filled < 0 or filled > amount:
        raise TransportError("DERIBIT_ORDER_INVALID")
    return {"venue": DERIBIT_VENUE, "order_id": str(o.get("order_id", "")), "label": o.get("label"),
            "instrument_name": o.get("instrument_name"), "direction": direction, "side": direction, "order_state": state,
            "status": state, "amount": amount, "filled_amount": filled, "price": price, "reduce_only": o.get("reduce_only") is True,
            "post_only": o.get("post_only") is True}


def parse_deribit_position(result: Any, instrument_name: str) -> Dict[str, Any]:
    """private/get_position -> the exact net position: size is signed contracts (long > 0), direction buy / sell / zero must agree."""
    if not isinstance(result, Mapping):
        raise TransportError("DERIBIT_POSITION_INVALID")
    if result.get("instrument_name") != instrument_name:
        raise TransportError("DERIBIT_POSITION_INSTRUMENT_MISMATCH")
    try:
        size = dec(result.get("size"), "size")
    except TransportInputError:
        raise TransportError("DERIBIT_POSITION_INVALID") from None
    direction = str(result.get("direction", "")).strip().lower()
    if direction != ("buy" if size > 0 else "sell" if size < 0 else "zero"):
        raise TransportError("DERIBIT_POSITION_DIRECTION_MISMATCH")
    zero = Decimal(0)
    return {"venue": DERIBIT_VENUE, "instrument_name": instrument_name, "size": size, "direction": direction,
            "net_long_amount": size if size > 0 else zero, "net_short_amount": size.copy_negate() if size < 0 else zero}


class DeribitV2SignedTransport(_GatedTransport):
    """Deribit V2 JSON-RPC over HTTPS through an injected client. Auth: public/auth client_credentials; the access token is kept in
    memory only (never logged, returned or written) and renewed a minute before it expires; the refresh token is not kept."""

    FLAG_ENV = "APEX_DERIBIT_TRANSPORT_ARMED"
    VENUE = DERIBIT_VENUE

    def __init__(self, *, client_id: Optional[str] = None, client_secret: Optional[str] = None, http: Optional[HttpClient] = None,
                 allow_network: bool = False, env: Optional[Mapping[str, str]] = None, base_url: str = DERIBIT_URL,
                 specs: Optional[Mapping[str, DeribitOptionSpec]] = None, currencies: Tuple[str, ...] = ("BTC", "ETH"),
                 monotonic: Optional[Callable[[], float]] = None, strict_mainnet_only: bool = STRICT_MAINNET_ONLY_DEFAULT) -> None:
        super().__init__(allow_network=allow_network, env=env)
        self._client_id = _Secret(client_id, "CLIENT_ID")
        self._client_secret = _Secret(client_secret, "CLIENT_SECRET")
        self._http = http
        if not isinstance(base_url, str) or not base_url.startswith("https://"):
            raise TransportInputError("BASE_URL_NOT_HTTPS")
        refuse_testnet_url(base_url, strict_mainnet_only, production_host=DERIBIT_PRODUCTION_HOST)
        self.strict_mainnet_only = strict_mainnet_only
        self.base_url = base_url.rstrip("/")
        self._base_path = urlsplit(self.base_url).path
        offered = dict(specs if specs is not None else DERIBIT_OPTION_SPECS)
        if isinstance(currencies, str) or not currencies or any(not isinstance(c, str) or c not in offered for c in currencies) \
                or any(not isinstance(offered[c], DeribitOptionSpec) or offered[c].currency != c for c in currencies):
            raise TransportInputError("DERIBIT_CURRENCY_NOT_SUPPORTED")
        self.currencies = tuple(dict.fromkeys(currencies))
        self.specs = {c: offered[c] for c in self.currencies}      # only what this transport trades: nothing else can be sent
        self._monotonic = monotonic or time.monotonic
        self._token = _Secret(None, "ACCESS_TOKEN")
        self._token_expiry = 0.0
        self._ids = itertools.count(1)

    def _client_missing(self, op: str) -> Optional[str]:
        if not callable(self._http):
            return "NO_CLIENT_INJECTED"
        if not (self._client_id.present and self._client_secret.present):
            return "CREDENTIALS_MISSING"
        return None

    def _secret_values(self) -> Tuple[str, ...]:
        return _values(self._client_id, self._client_secret, self._token)

    def build_order_request(self, payload: Any) -> Dict[str, Any]:
        """The JSON-RPC request for a rail payload (no auth inside: the token goes in the Authorization header)."""
        method, params = build_deribit_order_params(payload, self.specs)
        return deribit_rpc(method, params, next(self._ids))

    def _rpc(self, method: str, params: Mapping[str, Any], *, private: bool = True) -> Any:
        headers = {"Content-Type": "application/json"}
        if private:
            headers["Authorization"] = "Bearer " + self._access_token()
        rid = next(self._ids)
        body = dumps_exact(deribit_rpc(method, params, rid)).encode("utf-8")
        status, doc = _http_call(self._http, HttpRequest("POST", f"{self.base_url}/{method}", f"{self._base_path}/{method}",
                                                         headers, body))
        if status >= 500 or status in AMBIGUOUS_HTTP_STATUSES:
            raise TransportError(f"HTTP_{status}")
        err = doc.get("error") if isinstance(doc, Mapping) else None
        if err is not None:
            code = err.get("code") if isinstance(err, Mapping) else None
            if type(code) is not int or code in DERIBIT_AMBIGUOUS_ERRORS:
                raise TransportError(f"DERIBIT_ERROR_{code if type(code) is int else 'UNKNOWN'}")   # may have been acted on
            if code in DERIBIT_AUTH_ERRORS:
                self._token, self._token_expiry = _Secret(None, "ACCESS_TOKEN"), 0.0
            raise VenueRejected(f"DERIBIT_ERROR_{code}")
        if status >= 300 or not isinstance(doc, Mapping):
            raise TransportError(f"HTTP_{status}" if status >= 300 else "DERIBIT_RESPONSE_MALFORMED")
        if doc.get("id") != rid or "result" not in doc:
            raise TransportError("DERIBIT_RESPONSE_MALFORMED")
        return doc["result"]

    def _access_token(self) -> str:
        with self._lock:
            if self._token.present and self._monotonic() < self._token_expiry:
                return self._token.reveal()
            res = self._rpc("public/auth", {"grant_type": "client_credentials", "client_id": self._client_id.reveal(),
                                            "client_secret": self._client_secret.reveal()}, private=False)
            token = res.get("access_token") if isinstance(res, Mapping) else None
            expires = res.get("expires_in") if isinstance(res, Mapping) else None
            if not isinstance(token, str) or not token.strip() or _has_ctl(token) or type(expires) is not int or expires <= 0:
                raise TransportError("DERIBIT_AUTH_MALFORMED")
            self._token = _Secret(token, "ACCESS_TOKEN")
            self._token_expiry = self._monotonic() + max(0, expires - 60)
            return token

    def send(self, payload: Any) -> Dict[str, Any]:
        with self._lock:
            reason = self.block_reason("send")
            if reason:
                return _refusal(reason)
            try:
                method, params = build_deribit_order_params(payload, self.specs)
            except TransportInputError as e:
                return _refusal(e.reason)
            disarmed = self._disarmed_opening(params["reduce_only"])
            if disarmed:
                return disarmed
            try:
                res = self._rpc(method, params)
            except VenueRejected as e:
                _LOG.warning("deribit %s refused: %s", method, e.reason)
                return _refusal(e.reason, status="VENUE_REJECTED")
            order = res.get("order") if isinstance(res, Mapping) else None
            rec = normalize_deribit_order(order)
            if rec["label"] != params["label"]:
                raise TransportError("DERIBIT_LABEL_MISMATCH")
            return self._clean({"accepted": rec["order_state"] not in DERIBIT_DEAD_STATES, **rec})

    def lookup(self, cloid: str) -> Optional[Dict[str, Any]]:
        """private/get_order_state_by_label in every configured currency. None when no order carries the label; a working or filled
        order wins over a dead one (the rails treat dead and unfilled as retryable)."""
        with self._lock:
            self._require_io("lookup")
            label = _label(cloid)
            found: List[Dict[str, Any]] = []
            for cur in self.currencies:
                res = self._rpc("private/get_order_state_by_label", {"currency": cur, "label": label})
                if not isinstance(res, list):
                    raise TransportError("DERIBIT_LOOKUP_MALFORMED")
                found += [r for r in (normalize_deribit_order(o) for o in res) if r["label"] == label]
            if not found:
                return None
            live = [r for r in found if r["order_state"] not in DERIBIT_DEAD_STATES or r["filled_amount"] > 0]
            return self._clean(max(live or found, key=lambda r: r["filled_amount"]))

    def cancel(self, cloid: str, *, currency: Optional[str] = None) -> Dict[str, Any]:
        """private/cancel_by_label: cancels every open order carrying the label."""
        with self._lock:
            self._require_io("cancel")
            label = _label(cloid)
            curs = (currency,) if currency is not None else self.currencies
            if any(c not in self.currencies for c in curs):
                raise TransportInputError("DERIBIT_CURRENCY_NOT_SUPPORTED")
            total = 0
            for cur in curs:
                res = self._rpc("private/cancel_by_label", {"label": label, "currency": cur})
                if type(res) is not int or res < 0:
                    raise TransportError("DERIBIT_CANCEL_MALFORMED")
                total += res
            return {"accepted": True, "status": "cancel_requested", "label": label, "cancelled": total}

    def position(self, instrument_name: str) -> Dict[str, Any]:
        """private/get_position: the exact net long / short of one option, for the rail's naked-short wing check."""
        with self._lock:
            self._require_io("position")
            cur = parse_deribit_instrument_name(instrument_name)[0]
            if cur not in self.currencies:
                raise TransportInputError("DERIBIT_CURRENCY_NOT_SUPPORTED")
            res = self._rpc("private/get_position", {"instrument_name": instrument_name})
            return self._clean(parse_deribit_position(res, instrument_name))


# ===================================================================================================== IC Markets MT5 bridge

MT5_VENUE = "icmarkets_mt5"
MT5_BRIDGE_SCHEMA = "apex.mt5.bridge.cmd.v1"
MT5_COMMENT_LEN = 24
MT5_COMMENT_MAX = 31
MT5_RETCODES = {10008: "placed", 10009: "filled", 10010: "partially_filled"}   # anything else is a refusal of the request
# The comment is also the bridge file name, so no ":" (an NTFS alternate data stream) and no "." (a second extension).
_MT5_COMMENT_RE = re.compile(r"[A-Za-z0-9_-]{1,31}")
_MT5_SYMBOL_RE = re.compile(r"[A-Za-z0-9_.#+-]{1,32}")


@dataclass(frozen=True)
class Mt5SymbolSpec:
    symbol: str
    digits: int
    point: Decimal                      # SYMBOL_POINT = 10 ** -digits
    lot_step: Decimal = Decimal("0.01")
    min_lot: Decimal = Decimal("0.01")
    max_lot: Decimal = Decimal("10")    # this transport's fat-finger ceiling per opening, below the broker's own
    contract_size: Decimal = Decimal("100000")   # SYMBOL_TRADE_CONTRACT_SIZE (100 oz XAUUSD, 100k FX; CONFIRM with SymbolInfo)

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not _MT5_SYMBOL_RE.fullmatch(self.symbol) or type(self.digits) is not int \
                or not 0 <= self.digits <= 10 \
                or not all(_exact(v) for v in (self.point, self.lot_step, self.min_lot, self.max_lot, self.contract_size)):
            raise TransportInputError("MT5_SPEC_INVALID")
        if self.point != Decimal(1).scaleb(-self.digits) or self.lot_step <= 0 or self.min_lot < self.lot_step \
                or self.max_lot < self.min_lot or self.contract_size <= 0:
            raise TransportInputError("MT5_SPEC_INVALID")


MT5_SYMBOL_SPECS: Dict[str, Mt5SymbolSpec] = {s.symbol: s for s in (
    Mt5SymbolSpec("XAUUSD", 2, Decimal("0.01"), contract_size=Decimal("100")),
    Mt5SymbolSpec("EURUSD", 5, Decimal("0.00001"), contract_size=Decimal("100000")),
    Mt5SymbolSpec("GBPUSD", 5, Decimal("0.00001"), contract_size=Decimal("100000")),
    Mt5SymbolSpec("USDJPY", 3, Decimal("0.001"), contract_size=Decimal("100000")),
)}


def mt5_spec_from_symbol_info(info: Any, *, max_lot: Decimal = Decimal("10")) -> Mt5SymbolSpec:
    """Build a validated Mt5SymbolSpec from an MT5 SymbolInfo mapping or object (populating contract_size)."""
    if info is None or isinstance(info, (str, bytes, int, float, bool)):
        raise TransportInputError("MT5_SPEC_INVALID")
    get = (lambda *ks: next((info[k] for k in ks if k in info and info[k] is not None), None)) if isinstance(info, Mapping) \
        else (lambda *ks: next((getattr(info, k) for k in ks if getattr(info, k, None) is not None), None))
    sym, digits = get("symbol", "name"), get("digits")
    if not isinstance(sym, str) or type(digits) is not int or not 0 <= digits <= 10:
        raise TransportInputError("MT5_SPEC_INVALID")
    raw_pt, raw_step, raw_min, raw_max = get("point"), get("lot_step", "volume_step"), get("min_lot", "volume_min"), get("max_lot", "volume_max")
    point = Decimal(1).scaleb(-digits) if raw_pt is None else dec(raw_pt, "point")
    lot_step = Decimal("0.01") if raw_step is None else dec(raw_step, "lot_step")
    min_lot = lot_step if raw_min is None else dec(raw_min, "min_lot")
    cap = dec(max_lot, "max_lot")
    if raw_max is not None:
        cap = min(cap, dec(raw_max, "max_lot"))
    raw_cs = get("contract_size", "trade_contract_size", "SYMBOL_TRADE_CONTRACT_SIZE")
    if raw_cs is None:
        fb = MT5_SYMBOL_SPECS.get(sym)
        if fb is None:
            raise TransportInputError("MT5_CONTRACT_SIZE_MISSING")
        cs = fb.contract_size
    else:
        cs = dec(raw_cs, "contract_size")
    return Mt5SymbolSpec(sym, digits, point, lot_step=lot_step, min_lot=min_lot, max_lot=cap, contract_size=cs)


def _mt5_spec(symbol: Any, specs: Optional[Mapping[str, Mt5SymbolSpec]]) -> Mt5SymbolSpec:
    found = (specs if specs is not None else MT5_SYMBOL_SPECS).get(symbol)
    if found is None:
        raise TransportInputError("SYMBOL_NOT_SUPPORTED")
    return found


def validate_mt5_comment(comment: Any) -> str:
    if not isinstance(comment, str) or not comment.isascii() or len(comment) > MT5_COMMENT_MAX or not _MT5_COMMENT_RE.fullmatch(comment):
        raise TransportInputError("MT5_COMMENT_INVALID")
    return comment


def mt5_comment(cloid: Any) -> str:
    """The order comment for a cloid: 24 ASCII characters (31 is MT5's limit and the server may rewrite the tail). A rail cloid
    ("apx" + 21 hex) is its own comment; anything else maps to "apx" + 21 hex of its SHA-256, the same every time."""
    if not isinstance(cloid, str) or not cloid.isascii():
        raise TransportInputError("CLOID_INVALID")
    _label(cloid)
    if len(cloid) == MT5_COMMENT_LEN and _MT5_COMMENT_RE.fullmatch(cloid):
        return cloid
    return "apx" + hashlib.sha256(cloid.encode("ascii")).hexdigest()[:MT5_COMMENT_LEN - 3]


def round_mt5_lots(lots: Any, *, symbol: str, specs: Optional[Mapping[str, Mt5SymbolSpec]] = None) -> Decimal:
    """Lots rounded DOWN onto the symbol's lot step (never rounds risk up); may return 0."""
    spec = _mt5_spec(symbol, specs)
    v = dec(lots, "lots")
    if v < 0:
        raise TransportInputError("LOTS_NEGATIVE")
    return floor_step(v, spec.lot_step)


def round_mt5_price(px: Any, *, symbol: str, side: str, specs: Optional[Mapping[str, Mt5SymbolSpec]] = None) -> Decimal:
    """A price on the symbol's point grid, never worse than intended: BUY rounds DOWN, SELL rounds UP."""
    spec = _mt5_spec(symbol, specs)
    p = dec(px, "price")
    if p <= 0:
        raise TransportInputError("PRICE_NOT_POSITIVE")
    out = floor_step(p, spec.point) if _side(side) == "BUY" else ceil_step(p, spec.point)
    if out <= 0:
        raise TransportInputError("PRICE_BELOW_POINT")
    return out


def _mt5_level(value: Any, name: str, spec: Mt5SymbolSpec) -> Optional[str]:
    if value is None:
        return None
    v = dec(value, name)
    if v <= 0:
        raise TransportInputError(f"{name.upper()}_NOT_POSITIVE")
    if not _on_step(v, spec.point):
        raise TransportInputError(f"{name.upper()}_OFF_POINT")
    return plain(v)


def _digest(cmd: Mapping[str, Any]) -> str:
    return hashlib.sha256(dumps_exact(cmd).encode("utf-8")).hexdigest()


def build_mt5_command(payload: Any, *, now_ms: int, specs: Optional[Mapping[str, Mt5SymbolSpec]] = None,
                      hedging_account: bool = True, open_ttl_ms: int = 10_000) -> Dict[str, Any]:
    """The bridge command envelope for a rail payload: a market DEAL, numbers as exact text, comment = 24-char cloid comment, and a
    SHA-256 digest of the rest. A reduction on a hedging account must name position_ticket (a ticketless "close" would open a new
    position); an opening carries a stop loss and expires after open_ttl_ms so a stalled EA cannot fill it late."""
    p = _mapping(payload)
    if p.get("venue", MT5_VENUE) != MT5_VENUE:
        raise TransportInputError("VENUE_MISMATCH")
    if p.get("action", "DEAL") != "DEAL" or p.get("order_type", "MARKET") != "MARKET":
        raise TransportInputError("MT5_ACTION_UNSUPPORTED")
    cloid = _label(p.get("cloid"))
    comment = mt5_comment(cloid)
    if p.get("comment", comment) != comment:
        raise TransportInputError("COMMENT_MISMATCH")
    spec = _mt5_spec(p.get("symbol"), specs)
    side = _side(p.get("side"))
    reduce_only = _flag(p.get("reduce_only"), "REDUCE_ONLY")
    volume = dec(p.get("volume"), "volume")
    if volume <= 0:
        raise TransportInputError("VOLUME_NOT_POSITIVE")
    if not _on_step(volume, spec.lot_step):
        raise TransportInputError("VOLUME_OFF_STEP")
    magic = p.get("magic", 0)
    if type(magic) is not int or not 0 <= magic < 2 ** 63:
        raise TransportInputError("MAGIC_INVALID")
    deviation = p.get("deviation_points", 20)
    if type(deviation) is not int or not 0 <= deviation <= 1_000:
        raise TransportInputError("DEVIATION_INVALID")
    sl = _mt5_level(p.get("sl"), "sl", spec)
    tp = _mt5_level(p.get("tp"), "tp", spec)
    ticket = p.get("position_ticket")
    if ticket is not None and (type(ticket) is not int or ticket <= 0):
        raise TransportInputError("POSITION_TICKET_INVALID")
    if reduce_only:
        if hedging_account and ticket is None:
            raise TransportInputError("REDUCE_NEEDS_POSITION_TICKET")
        if sl is not None or tp is not None:
            raise TransportInputError("REDUCE_TAKES_NO_SL_TP")
    else:
        if ticket is not None:
            raise TransportInputError("OPENING_TAKES_NO_TICKET")
        if volume < spec.min_lot:
            raise TransportInputError("BELOW_MIN_LOT")
        if volume > spec.max_lot:
            raise TransportInputError("ABOVE_MAX_LOT")
        if sl is None:
            raise TransportInputError("OPENING_NEEDS_STOP_LOSS")
    if type(now_ms) is not int or type(open_ttl_ms) is not int or open_ttl_ms <= 0:
        raise TransportInputError("CLOCK_INVALID")
    cmd: Dict[str, Any] = {"schema": MT5_BRIDGE_SCHEMA, "cloid": cloid, "comment": comment, "magic": magic, "action": "DEAL",
                           "symbol": spec.symbol, "side": side, "volume": plain(volume), "sl": sl, "tp": tp, "position_ticket": ticket,
                           "reduce_only": reduce_only, "deviation_points": deviation, "created_ms": now_ms,
                           "expires_ms": None if reduce_only else now_ms + open_ttl_ms}
    cmd["digest"] = _digest(cmd)
    return cmd


def normalize_mt5_result(rec: Any, comment: str) -> Dict[str, Any]:
    """The EA's outbox record as the rails read it: status from the EA or its retcode, filled_amount = volume_filled (exact)."""
    if not isinstance(rec, Mapping) or rec.get("comment") != comment:
        raise TransportError("MT5_RESULT_INVALID")
    retcode = rec.get("retcode")
    if type(retcode) is not int:
        raise TransportError("MT5_RESULT_INVALID")
    status = rec.get("status")
    status = status.strip().lower() if isinstance(status, str) and status.strip() else MT5_RETCODES.get(retcode, "rejected")
    try:
        filled = dec(rec.get("volume_filled", "0"), "volume_filled")
    except TransportInputError:
        raise TransportError("MT5_RESULT_INVALID") from None
    ints = {k: rec.get(k) if type(rec.get(k)) is int else None for k in ("order", "deal", "position_ticket")}
    return {"venue": MT5_VENUE, "comment": comment, "status": status, "retcode": retcode, "filled_amount": filled, **ints}


class Mt5BridgeTransport(_GatedTransport):
    """The IC Markets MT5 bridge: command files into bridge_dir/inbox (or an injected ipc_send), results from bridge_dir/outbox (or
    ipc_lookup), heartbeat from bridge_dir/heartbeat.json. Every folder and file it touches is refused when it is a symlink or a
    junction. Openings also need a fresh heartbeat whose trade_mode is DEMO, REAL or CONTEST and never CONTEST; require_real_account
    pins openings to REAL (real IC Markets money, owner directive 2026-12-02), require_demo_account to DEMO. Reductions need neither."""

    FLAG_ENV = "APEX_MT5_BRIDGE_ARMED"
    VENUE = MT5_VENUE

    def __init__(self, *, bridge_dir: Union[str, Path, None] = None, ipc_send: Optional[Callable[[bytes], Any]] = None,
                 ipc_lookup: Optional[Callable[[str], Any]] = None, allow_network: bool = False, env: Optional[Mapping[str, str]] = None,
                 specs: Optional[Mapping[str, Mt5SymbolSpec]] = None, hedging_account: bool = True, require_demo_account: bool = False,
                 require_real_account: bool = True, max_heartbeat_age_ms: int = 5_000, open_ttl_ms: int = 10_000,
                 clock_ms: Optional[Callable[[], int]] = None) -> None:
        super().__init__(allow_network=allow_network, env=env)
        self.bridge_dir = Path(bridge_dir) if bridge_dir is not None else None
        self._ipc_send = ipc_send
        self._ipc_lookup = ipc_lookup
        self.specs = dict(specs if specs is not None else MT5_SYMBOL_SPECS)
        self.hedging_account = _flag(hedging_account, "HEDGING_ACCOUNT")
        self.require_demo_account = _flag(require_demo_account, "REQUIRE_DEMO_ACCOUNT")
        self.require_real_account = _flag(require_real_account, "REQUIRE_REAL_ACCOUNT")
        if self.require_demo_account and self.require_real_account:
            raise TransportInputError("MT5_ACCOUNT_POLICY_CONFLICT")
        if type(max_heartbeat_age_ms) is not int or max_heartbeat_age_ms <= 0 or type(open_ttl_ms) is not int or open_ttl_ms <= 0:
            raise TransportInputError("MT5_TIMING_INVALID")
        self.max_heartbeat_age_ms = max_heartbeat_age_ms
        self.open_ttl_ms = open_ttl_ms
        self._clock_ms = clock_ms or _now_ms
        if self.bridge_dir is not None:
            self._lock = _path_lock(self.bridge_dir)          # every transport on this bridge folder shares one lock

    def _client_missing(self, op: str) -> Optional[str]:
        if self.bridge_dir is None and not callable(self._ipc_send):
            return "NO_CLIENT_INJECTED"
        if op == "lookup" and self.bridge_dir is None and not callable(self._ipc_lookup):
            return "NO_LOOKUP_CHANNEL"
        if op == "heartbeat" and self.bridge_dir is None:
            return "NO_HEARTBEAT_CHANNEL"
        return None

    def _dirs(self) -> Tuple[Path, Path]:
        assert self.bridge_dir is not None
        inbox, outbox = self.bridge_dir / "inbox", self.bridge_dir / "outbox"
        _refuse_link(self.bridge_dir, inbox, outbox)
        return inbox, outbox

    # ------------------------------------------------------------------ heartbeat (this PC's clock only)
    def _heartbeat_path(self) -> Path:
        assert self.bridge_dir is not None
        p = self.bridge_dir / "heartbeat.json"
        _refuse_link(self.bridge_dir, p)
        return p

    def _heartbeat_recv_ms(self) -> Optional[int]:
        p = self._heartbeat_path()                      # a symlink raises SYMLINK_REFUSED here
        try:
            return p.stat().st_mtime_ns // 1_000_000
        except FileNotFoundError:
            return None
        except OSError:
            raise TransportError("BRIDGE_HEARTBEAT_UNREADABLE") from None

    def heartbeat_recv_ms(self) -> Optional[int]:
        """When the EA last rewrote heartbeat.json, on this PC's clock (file mtime). None (read as stale) when no I/O is allowed, the
        file is missing or unreadable, or it is stamped more than a second in the future (clock skew is never "fresh"). A symlink
        raises SYMLINK_REFUSED."""
        with self._lock:
            if self.block_reason("heartbeat"):
                return None
            try:
                recv = self._heartbeat_recv_ms()
            except TransportError as e:
                if e.reason == "SYMLINK_REFUSED":
                    raise
                return None
            if recv is not None and recv - self._clock_ms() > 1_000:
                return None
            return recv

    def heartbeat_age_ms(self) -> Optional[int]:
        """Milliseconds since the EA's last heartbeat, both ends on this PC's clock. None (read as stale) whenever
        heartbeat_recv_ms is None."""
        with self._lock:
            recv = self.heartbeat_recv_ms()
            return None if recv is None else self._clock_ms() - recv

    def heartbeat(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            if self.block_reason("heartbeat"):
                return None
            doc = _read_json_file(self._heartbeat_path())
            return None if doc is _MISSING or not isinstance(doc, Mapping) else self._clean(doc)

    def _opening_gate(self) -> Optional[str]:
        if self.bridge_dir is None:
            return "BRIDGE_HEARTBEAT_MISSING"
        try:
            recv = self._heartbeat_recv_ms()
            doc = _read_json_file(self._heartbeat_path())
        except TransportError as e:
            return e.reason
        if recv is None or doc is _MISSING:
            return "BRIDGE_HEARTBEAT_MISSING"
        age = self._clock_ms() - recv
        if age > self.max_heartbeat_age_ms:
            return "BRIDGE_HEARTBEAT_STALE"
        if age < -1_000:
            return "BRIDGE_HEARTBEAT_CLOCK"
        if not isinstance(doc, Mapping):
            return "BRIDGE_HEARTBEAT_INVALID"
        trade_mode = doc.get("trade_mode")
        if trade_mode == "CONTEST":                     # never, whatever the flags: a contest account is not real money
            return "MT5_CONTEST_ACCOUNT_REFUSED"
        if trade_mode not in MT5_TRADE_MODES:
            return "MT5_TRADE_MODE_UNKNOWN"
        if self.require_demo_account and trade_mode != "DEMO":
            return "MT5_OWNER_POLICY_DEMO_ONLY"
        if self.require_real_account and trade_mode != "REAL":
            return "MT5_REAL_ACCOUNT_REQUIRED"
        if doc.get("margin_mode") != ("HEDGING" if self.hedging_account else "NETTING"):
            return "MT5_MARGIN_MODE_MISMATCH"
        return None

    # ------------------------------------------------------------------ send / lookup
    def send(self, payload: Any) -> Dict[str, Any]:
        with self._lock:
            reason = self.block_reason("send")
            if reason:
                return _refusal(reason)
            try:
                cmd = build_mt5_command(payload, now_ms=self._clock_ms(), specs=self.specs, hedging_account=self.hedging_account,
                                        open_ttl_ms=self.open_ttl_ms)
            except TransportInputError as e:
                return _refusal(e.reason)
            if not cmd["reduce_only"]:
                disarmed = self._disarmed_opening(False)
                if disarmed:
                    return disarmed
                gate = self._opening_gate()
                if gate:
                    return _refusal(gate)
            data = dumps_exact(cmd).encode("utf-8")
            ack = {"accepted": True, "status": "queued", "cloid": cmd["cloid"], "comment": cmd["comment"]}
            if callable(self._ipc_send):
                try:
                    self._ipc_send(data)
                except Exception as e:
                    raise TransportError(f"IPC_SEND_RAISED_{type(e).__name__}") from None
                return ack
            try:
                inbox, _outbox = self._dirs()
                inbox.mkdir(parents=True, exist_ok=True)
                self._dirs()
                claim, target = inbox / f"{cmd['comment']}.claim", inbox / f"{cmd['comment']}.json"
                _refuse_link(claim, target)
            except TransportError as e:
                return _refusal(e.reason)
            except OSError:
                return _refusal("BRIDGE_DIR_UNAVAILABLE")
            try:
                fd = os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                return _refusal("ALREADY_QUEUED")
            except OSError:
                return _refusal("BRIDGE_DIR_UNAVAILABLE")
            os.close(fd)
            try:
                fsutil.write_durable(target, data, backup=False)
            except OSError:
                if not target.exists():           # nothing the EA can see was written: release the claim
                    claim.unlink(missing_ok=True)
                    return _refusal("BRIDGE_WRITE_FAILED")
                raise TransportError("BRIDGE_WRITE_UNCERTAIN") from None
            return ack

    def lookup(self, cloid: str) -> Optional[Dict[str, Any]]:
        """The EA's result for the cloid's comment; "queued" while the command waits in the inbox; "in_flight" when only the claim
        is left (taken by the EA, or a write that died: never resent blind); None when this bridge never saw the comment."""
        with self._lock:
            self._require_io("lookup")
            comment = mt5_comment(cloid)
            base = {"venue": MT5_VENUE, "comment": comment, "cloid": cloid}
            if callable(self._ipc_lookup):
                try:
                    rec = self._ipc_lookup(comment)
                except Exception as e:
                    raise TransportError(f"IPC_LOOKUP_RAISED_{type(e).__name__}") from None
                if rec is None:
                    return None
                return self._clean({**base, **normalize_mt5_result(parse_json_exact(rec) if isinstance(rec, (bytes, str)) else rec,
                                                                   comment)})
            inbox, outbox = self._dirs()
            res = _read_json_file(outbox / f"{comment}.json")
            if res is not _MISSING:
                return self._clean({**base, **normalize_mt5_result(res, comment)})
            target, claim = inbox / f"{comment}.json", inbox / f"{comment}.claim"
            _refuse_link(target, claim)
            if target.exists():
                return {**base, "status": "queued", "filled_amount": Decimal(0)}
            if claim.exists():
                return {**base, "status": "in_flight", "filled_amount": None}
            return None


# ===================================================================================================== Polymarket CLOB

POLYMARKET_VENUE = "polymarket"
POLYMARKET_CLOB_URL = "https://clob.polymarket.com"
POLYMARKET_PRODUCTION_HOST = "clob.polymarket.com"
POLY_TICK_SIZES = (Decimal("0.01"), Decimal("0.001"))
POLY_PRICE_MIN, POLY_PRICE_MAX = Decimal("0.01"), Decimal("0.99")
POLY_SIZE_STEP = Decimal("0.01")
POLY_BASE_UNITS = Decimal(1_000_000)        # USDC and outcome shares both carry 6 decimals
POLY_SALT_BITS = 52
POLY_ZERO_ADDRESS = "0x" + "0" * 40
POLY_SIGNATURE_TYPES = (0, 1, 2)            # EOA, POLY_PROXY, POLY_GNOSIS_SAFE
POLY_ORDER_TYPES = ("GTC", "FOK", "FAK")
POLY_INDEX_SCHEMA = "apex.polymarket.cloid_index.v2"      # {"schema", "journal": true, "entries"}: a journal must sit beside it
POLY_INDEX_SCHEMA_V1 = "apex.polymarket.cloid_index.v1"   # the pre-journal snapshot: read (no journal beside it), never written
POLY_JOURNAL_SCHEMA = "apex.polymarket.cloid_journal.v1"
POLY_JOURNAL_SUFFIX = ".journal"            # <index_path>.journal: one dumps_exact record per line, appended
POLY_LOCK_SUFFIX = ".lock"                  # <index_path>.lock: the OS lock, one process per index path
POLY_JOURNAL_NEW_SUFFIX = ".new"            # <journal>.new: the genesis journal before it is moved into place
# The journal's only line while the first record on a path makes the v2 snapshot: a journal with it reads beside a v1 snapshot, a
# v2 one or none; once both v2 copies read back it is cut, so a journal never holds it beside a record (W62 A-6).
POLY_JOURNAL_GENESIS = dumps_exact({"schema": POLY_JOURNAL_SCHEMA, "genesis": True}).encode("utf-8")
_ADDR_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_TOKEN_ID_RE = re.compile(r"[0-9]{1,80}")
_HEX_RE = re.compile(r"0x[0-9a-fA-F]{2,1024}")
_ORDER_HASH_RE = re.compile(r"0x[0-9a-fA-F]{64}")
_CONDITION_ID_RE = re.compile(r"0x[0-9a-fA-F]{1,64}")
_POLY_ORDER_ID_RE = re.compile(r"0x[0-9a-fA-F]{64}|[A-Za-z0-9_-]{1,128}")    # saved to the index and put into a URL path
_B64URL_RE = re.compile(r"[A-Za-z0-9_-]+={0,2}")


@dataclass(frozen=True)
class PolymarketMarket:
    """One binary market: the rail's market_id, the CLOB token of each outcome, its tick (CONFIRM per market), its minimum order size
    (markets API min_order_size), its fee rate (signed into the order) and whether it is a neg-risk market (decides the exchange the
    order is signed for)."""

    market_id: str
    yes_token_id: str
    no_token_id: str
    tick_size: Decimal = Decimal("0.01")
    min_size: Decimal = Decimal("5")
    fee_rate_bps: int = 0
    neg_risk: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.market_id, str) or not (_LABEL_RE.fullmatch(self.market_id) or _CONDITION_ID_RE.fullmatch(self.market_id)):
            raise TransportInputError("POLY_MARKET_ID_INVALID")
        if not all(isinstance(t, str) and _TOKEN_ID_RE.fullmatch(t) for t in (self.yes_token_id, self.no_token_id)) \
                or self.yes_token_id == self.no_token_id:
            raise TransportInputError("POLY_TOKEN_ID_INVALID")
        if not (_exact(self.tick_size) and _exact(self.min_size)) or self.tick_size not in POLY_TICK_SIZES or self.min_size <= 0 \
                or type(self.fee_rate_bps) is not int or not 0 <= self.fee_rate_bps <= 10_000 or not isinstance(self.neg_risk, bool):
            raise TransportInputError("POLY_MARKET_SPEC_INVALID")


def round_polymarket_price(px: Any, *, side: str, tick: Any = Decimal("0.01")) -> Decimal:
    """A price on the market's tick inside [0.01, 0.99], never worse than intended (BUY down, SELL up). Outside the band after
    rounding is refused, never clamped."""
    t = dec(tick, "tick")
    if t not in POLY_TICK_SIZES:
        raise TransportInputError("POLY_TICK_UNSUPPORTED")
    p = dec(px, "price")
    if p <= 0:
        raise TransportInputError("PRICE_NOT_POSITIVE")
    out = floor_step(p, t) if _side(side) == "BUY" else ceil_step(p, t)
    if not POLY_PRICE_MIN <= out <= POLY_PRICE_MAX:
        raise TransportInputError("PRICE_OUT_OF_BOUNDS")
    return out


def polymarket_salt(cloid: str) -> int:
    """The order salt from the cloid: 13 hex digits of its SHA-256, so below 2**52 (a JavaScript number holds it exactly) and the same
    on every retry, which signs the same order and so the same order hash."""
    return int(hashlib.sha256(_label(cloid).encode("utf-8")).hexdigest()[:POLY_SALT_BITS // 4], 16)


def polymarket_order_amounts(side: str, price: Decimal, size: Decimal) -> Tuple[int, int]:
    """(makerAmount, takerAmount) in 6-decimal base units. BUY gives USDC (price x size) for shares; SELL gives shares for USDC."""
    usdc = _CTX.multiply(_CTX.multiply(price, size), POLY_BASE_UNITS)
    shares = _CTX.multiply(size, POLY_BASE_UNITS)
    if usdc != usdc.to_integral_value() or shares != shares.to_integral_value():
        raise TransportInputError("POLY_AMOUNT_NOT_WHOLE_UNITS")
    return (int(usdc), int(shares)) if _side(side) == "BUY" else (int(shares), int(usdc))


def polymarket_secret_key(secret: Any) -> bytes:
    """The HMAC key from the L2 secret: strict url-safe base64 (its alphabet only, padded to a multiple of 4, non-empty)."""
    if not isinstance(secret, str) or not secret or len(secret) % 4 or not _B64URL_RE.fullmatch(secret):
        raise TransportInputError("POLY_SECRET_NOT_BASE64")
    try:
        key = base64.b64decode(secret.encode("ascii"), altchars=b"-_", validate=True)
    except ValueError:
        raise TransportInputError("POLY_SECRET_NOT_BASE64") from None
    if not key:
        raise TransportInputError("POLY_SECRET_NOT_BASE64")
    return key


def polymarket_hmac_signature(secret: str, timestamp: Union[int, str], method: str, request_path: str, body: str = "") -> str:
    """Polymarket L2: url-safe base64 of HMAC-SHA256(key = url-safe-base64-decoded secret, timestamp + METHOD + path + body)."""
    key = polymarket_secret_key(secret)
    message = f"{timestamp}{method}{request_path}{body or ''}"
    return base64.urlsafe_b64encode(hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()).decode("ascii")


def polymarket_l2_headers(*, address: str, api_key: str, secret: str, passphrase: str, timestamp: Union[int, str], method: str,
                          request_path: str, body: str = "") -> Dict[str, str]:
    return {"POLY_ADDRESS": address, "POLY_SIGNATURE": polymarket_hmac_signature(secret, timestamp, method, request_path, body),
            "POLY_TIMESTAMP": str(timestamp), "POLY_API_KEY": api_key, "POLY_PASSPHRASE": passphrase}


def normalize_polymarket_order(doc: Any, order_id: str) -> Dict[str, Any]:
    if not isinstance(doc, Mapping):
        raise TransportError("POLY_ORDER_INVALID")
    try:
        filled = dec(doc.get("size_matched"), "size_matched")
        original = dec(doc.get("original_size"), "original_size")
        price = dec(doc.get("price"), "price")
    except TransportInputError:
        raise TransportError("POLY_ORDER_INVALID") from None
    oid = doc.get("id", order_id)
    if not isinstance(oid, str) or oid.lower() != order_id.lower():
        raise TransportError("POLY_ORDER_ID_MISMATCH")
    return {"venue": POLYMARKET_VENUE, "order_id": oid, "status": str(doc.get("status", "")).strip().lower(),
            "side": str(doc.get("side", "")).strip().upper(), "price": price, "original_size": original, "filled_amount": filled,
            "asset_id": str(doc.get("asset_id", ""))}


class PolymarketClobTransport(_GatedTransport):
    """Polymarket CLOB through an injected HTTP client. Openings are BUYs, reductions are SELLs (a SELL needs the shares, so it cannot
    open a short). The order is EIP-712 signed by an injected order_signer(order: dict, neg_risk: bool) -> {"signature": "0x..",
    "order_hash": "0x.." (optional, the order id the CLOB will use)}. Polymarket keeps no client id, so a durable cloid index
    records token and order id BEFORE the send; without the order id a cloid cannot be looked up and is never resent blind. The
    index is a snapshot (index_path, fsutil.write_durable + .bak) plus an append-only journal beside it; it is read once and then
    kept in memory per path, and the snapshot is compacted only at construction, never on the send path. The snapshot is v2 with
    "journal": true, written (and the .bak with it) only once a journal exists, so a v2 snapshot without its journal fails closed
    (the journal was lost) and code that knows only v1 refuses it rather than reading an index with the journal left out. A v1
    snapshot with no journal is read as it always was. ONE PROCESS PER index_path: the first transport on a path takes an OS lock
    on <index_path>.lock for the life of the process; any other process gets POLY_INDEX_LOCKED on every use. When the signer
    returns no order_hash, the order's EIP-712 hash is computed here and recorded in the INTENT."""

    FLAG_ENV = "APEX_POLYMARKET_TRANSPORT_ARMED"
    VENUE = POLYMARKET_VENUE

    def __init__(self, *, address: Optional[str] = None, funder: Optional[str] = None, api_key: Optional[str] = None,
                 api_secret: Optional[str] = None, api_passphrase: Optional[str] = None,
                 markets: Optional[Mapping[str, PolymarketMarket]] = None, http: Optional[HttpClient] = None,
                 order_signer: Optional[Callable[[Dict[str, Any], bool], Any]] = None, index_path: Union[str, Path, None] = None,
                 signature_type: int = 0, allow_network: bool = False, env: Optional[Mapping[str, str]] = None,
                 base_url: str = POLYMARKET_CLOB_URL, clock_s: Optional[Callable[[], int]] = None,
                 clock_ms: Optional[Callable[[], int]] = None, strict_mainnet_only: bool = STRICT_MAINNET_ONLY_DEFAULT) -> None:
        super().__init__(allow_network=allow_network, env=env)
        refuse_testnet_url(base_url, strict_mainnet_only, production_host=POLYMARKET_PRODUCTION_HOST)
        self.strict_mainnet_only = strict_mainnet_only
        for a in (address, funder):
            if a is not None and (not isinstance(a, str) or not _ADDR_RE.fullmatch(a)):
                raise TransportInputError("POLY_ADDRESS_INVALID")
        if api_secret is not None:
            polymarket_secret_key(api_secret)                 # a bad secret fails here, before any index write or send
        if signature_type not in POLY_SIGNATURE_TYPES or isinstance(signature_type, bool):
            raise TransportInputError("POLY_SIGNATURE_TYPE_INVALID")
        if not isinstance(base_url, str) or not base_url.startswith("https://"):
            raise TransportInputError("BASE_URL_NOT_HTTPS")
        self.address = address
        self.funder = funder or address
        self.signature_type = signature_type
        self._api_key = _Secret(api_key, "API_KEY")
        self._api_secret = _Secret(api_secret, "API_SECRET")
        self._passphrase = _Secret(api_passphrase, "API_PASSPHRASE")
        self.markets = dict(markets or {})
        self._http = http
        self._order_signer = order_signer
        self.index_path = Path(index_path) if index_path is not None else None
        self.base_url = base_url.rstrip("/")
        self._clock_s = clock_s or (lambda: int(time.time()))
        self._clock_ms = clock_ms or _now_ms
        if self.index_path is not None:
            self._lock = _path_lock(self.index_path)          # every transport on this index shares one lock
            self._index = _poly_index_state(self.index_path)  # ... and one in-memory index
            with self._lock:
                try:
                    self._index_boot()
                except (OSError, TransportError):
                    self._index.entries = None                # the first send / lookup re-reads and reports why (fail closed)

    def _client_missing(self, op: str) -> Optional[str]:
        if not callable(self._http):
            return "NO_CLIENT_INJECTED"
        if self.address is None or not (self._api_key.present and self._api_secret.present and self._passphrase.present):
            return "CREDENTIALS_MISSING"
        if self.index_path is None:
            return "INDEX_PATH_REQUIRED"
        if op == "send" and not callable(self._order_signer):
            return "NO_ORDER_SIGNER"
        return None

    NEEDS_ELIGIBILITY = True

    def _eligibility_check(self) -> None:
        """COUNSEL_ELIGIBILITY_REQUIRED: owner counsel record, then the live geoblock check. A pass is reused for
        GEOBLOCK_RECHECK_MS and a failure for GEOBLOCK_NEGATIVE_CACHE_MS (same jurisdiction). Runs outside self._lock; the cache
        is two tuples replaced whole, so concurrent openings at worst ask the endpoint twice."""
        record = self._counsel_record()
        jurisdiction, now = record["jurisdiction"], int(self._clock_ms())
        ok_at = getattr(self, "_geoblock_ok", None)
        if ok_at is not None and ok_at[1] == jurisdiction and 0 <= now - ok_at[0] < GEOBLOCK_RECHECK_MS:
            return
        failed = getattr(self, "_geoblock_failed", None)
        if failed is not None and failed[1] == jurisdiction and 0 <= now - failed[0] < GEOBLOCK_NEGATIVE_CACHE_MS:
            raise TransportBlocked(failed[2])
        self._geoblock_ok = None
        try:
            check_polymarket_geoblock(self._http, jurisdiction)
        except TransportBlocked as e:
            self._geoblock_failed = (now, jurisdiction, e.reason)
            raise
        self._geoblock_failed = None
        self._geoblock_ok = (now, jurisdiction)

    def _secret_values(self) -> Tuple[str, ...]:
        return _values(self._api_key, self._api_secret, self._passphrase)

    def __repr__(self) -> str:
        masked = f"{self.address[:6]}...{self.address[-4:]}" if self.address else None
        return super().__repr__()[:-1] + f", address={masked})"

    __str__ = __repr__

    # ------------------------------------------------------------------ order building (pure)
    def build_order(self, payload: Any) -> Tuple[Dict[str, Any], PolymarketMarket, str, str]:
        """(unsigned order, market, cloid, order type) for a rail payload; every rule is checked here, before any I/O."""
        p = _mapping(payload)
        if p.get("venue", POLYMARKET_VENUE) != POLYMARKET_VENUE:
            raise TransportInputError("VENUE_MISMATCH")
        cloid = _label(p.get("cloid"))
        market = self.markets.get(p.get("market_id"))
        if market is None:
            raise TransportInputError("POLY_MARKET_NOT_CONFIGURED")
        outcome = p.get("outcome")
        if outcome not in ("YES", "NO"):
            raise TransportInputError("OUTCOME_INVALID")
        side = _side(p.get("side"))
        reduce_only = _flag(p.get("reduce_only"), "REDUCE_ONLY")
        if reduce_only and side != "SELL":
            raise TransportInputError("REDUCE_MUST_BE_SELL")
        if not reduce_only and side != "BUY":
            raise TransportInputError("OPENING_MUST_BE_BUY")
        price = dec(p.get("price"), "price")
        if not POLY_PRICE_MIN <= price <= POLY_PRICE_MAX:
            raise TransportInputError("PRICE_OUT_OF_BOUNDS")
        if not _on_step(price, market.tick_size):
            raise TransportInputError("PRICE_OFF_TICK")
        size = dec(p.get("size"), "size")
        if size <= 0:
            raise TransportInputError("SIZE_NOT_POSITIVE")
        if not _on_step(size, POLY_SIZE_STEP):
            raise TransportInputError("SIZE_OFF_STEP")
        if not reduce_only and size < market.min_size:
            raise TransportInputError("BELOW_MIN_SIZE")
        salt = p.get("salt")
        salt = polymarket_salt(cloid) if salt is None else salt
        if type(salt) is not int or not 0 <= salt < 2 ** POLY_SALT_BITS:
            raise TransportInputError("SALT_INVALID")
        order_type = p.get("order_type", "GTC")
        if order_type not in POLY_ORDER_TYPES:
            raise TransportInputError("ORDER_TYPE_INVALID")
        maker_amt, taker_amt = polymarket_order_amounts(side, price, size)
        maker = self.funder or POLY_ZERO_ADDRESS
        order = {"salt": salt, "maker": maker, "signer": self.address or POLY_ZERO_ADDRESS, "taker": POLY_ZERO_ADDRESS,
                 "tokenId": market.yes_token_id if outcome == "YES" else market.no_token_id, "makerAmount": str(maker_amt),
                 "takerAmount": str(taker_amt), "expiration": "0", "nonce": "0", "feeRateBps": str(market.fee_rate_bps),
                 "side": side, "signatureType": self.signature_type}
        return order, market, cloid, order_type

    # ------------------------------------------------------------------ the durable cloid index
    @staticmethod
    def _index_files(index_path: Path) -> Tuple[Path, Path, Path]:
        """(snapshot, .bak, journal); a symlink or junction on any of them, or on the folder, is refused."""
        bak = index_path.with_name(index_path.name + fsutil.BAK)
        journal = index_path.with_name(index_path.name + POLY_JOURNAL_SUFFIX)
        _refuse_link(index_path.parent, index_path, bak, journal)
        return index_path, bak, journal

    def _index_paths(self) -> Tuple[Path, Path, Path]:
        assert self.index_path is not None
        return self._index_files(self.index_path)

    @staticmethod
    def _index_read(p: Path) -> Any:
        """The parsed file, _MISSING when absent, None when damaged (a symlink is refused outright)."""
        try:
            return _read_json_file(p)
        except TransportError as e:
            if e.reason == "SYMLINK_REFUSED":
                raise
            return None

    @staticmethod
    def _index_doc_version(doc: Any) -> Optional[int]:
        """2 for a v2 snapshot (it has a journal beside it), 1 for a v1 one, None when it is not a snapshot."""
        entries = doc.get("entries") if isinstance(doc, Mapping) else None
        if not (isinstance(entries, Mapping) and all(isinstance(k, str) and isinstance(v, Mapping) for k, v in entries.items())):
            return None
        if doc.get("schema") == POLY_INDEX_SCHEMA and doc.get("journal") is True:
            return 2
        return 1 if doc.get("schema") == POLY_INDEX_SCHEMA_V1 else None

    @staticmethod
    def _index_snapshot(entries: Mapping[str, Any]) -> bytes:
        return dumps_exact({"schema": POLY_INDEX_SCHEMA, "journal": True, "entries": dict(entries)}).encode("utf-8")

    @classmethod
    def _index_disk(cls, main: Path, bak: Path, journal: Path) -> Tuple[Dict[str, Dict[str, Any]], int, bool]:
        """(every entry, the journal's whole-record length, whether the journal is the genesis one) read from disk. No index at all
        is an empty one; a damaged snapshot (or any entry in it that is not a record) falls back to its .bak, and with both damaged
        it fails closed: an entry is never dropped, so the index never reads as "nothing sent". Records are appended only beside a
        v2 snapshot, so a v2 snapshot with no journal, or a journal (even an empty one) with no snapshot or a v1 one, fails closed
        too (part of the index is gone). The one exception is the genesis journal, made before the first v2 snapshot: it reads
        beside a v1 snapshot, a v2 one or none, and holds no record. The journal is replayed over the snapshot, the last record
        per cloid winning. A final line with no newline is a torn append (its fsync never returned, so no POST followed it) and is
        left out; any other line that is not a record fails closed. A v1 snapshot with no journal is read as it always was."""
        doc = cls._index_read(main)
        try:
            raw: Optional[bytes] = journal.read_bytes()
        except FileNotFoundError:
            raw = None
        except OSError:
            raise TransportError("FILE_UNREADABLE") from None
        good = raw.rfind(b"\n") + 1 if raw else 0
        lines = raw[:good].split(b"\n")[:-1] if raw else []
        genesis = lines[:1] == [POLY_JOURNAL_GENESIS]
        version: Optional[int] = None
        if doc is _MISSING and not bak.exists():
            entries: Dict[str, Dict[str, Any]] = {}
        else:
            version = cls._index_doc_version(doc)
            if version is None:
                doc = cls._index_read(bak)
                version = cls._index_doc_version(doc)
            if version is None:
                raise TransportError("POLY_INDEX_UNREADABLE")
            entries = {k: dict(v) for k, v in doc["entries"].items()}
        if raw is None:
            whole = version != 2                                        # a v2 snapshot whose journal is gone
        elif genesis:
            whole = len(lines) == 1                                     # a record never follows the genesis line
        else:
            whole = version == 2                                        # the snapshot (and its .bak) gone, or v1 beside records
        if not whole:
            raise TransportError("POLY_INDEX_UNREADABLE")
        for line in lines[1:] if genesis else lines:
            try:
                rec = parse_json_exact(line)
            except TransportError:
                rec = None
            if not (isinstance(rec, Mapping) and len(rec) == 3 and rec.get("schema") == POLY_JOURNAL_SCHEMA
                    and isinstance(rec.get("cloid"), str) and isinstance(rec.get("entry"), Mapping)):
                raise TransportError("POLY_INDEX_UNREADABLE")
            entries[rec["cloid"]] = dict(rec["entry"])
        return entries, good, genesis

    def _index_load(self, paths: Optional[Tuple[Path, Path, Path]] = None) -> Dict[str, Dict[str, Any]]:
        """Every entry, from memory (this process is the only writer). It is re-read from disk only when not loaded yet, after a
        failed write, or when the snapshot, .bak or journal changed under it (an operator repair, damage, another writer): damage
        still fails closed on the next use. A torn journal tail is cut off then, so the next append starts on a fresh line. A
        journal that shrank or vanished since this process last wrote it lost records: that fails closed for the life of the
        process. The first use takes the path's OS lock (POLY_INDEX_LOCKED while another process holds it)."""
        paths = paths or self._index_paths()
        st = self._index
        if st.lock_fd is None:
            assert self.index_path is not None
            st.entries = None
            st.lock_fd = _os_lock(self.index_path.with_name(self.index_path.name + POLY_LOCK_SUFFIX))
        sig = tuple(_file_sig(p) for p in paths)
        if st.entries is None or sig != st.sig:
            last = st.sig[2] if st.sig else None
            st.entries = None
            if last is not None and (sig[2] is None or sig[2][1] < last[1]):
                raise TransportError("POLY_INDEX_UNREADABLE")
            entries, good, genesis = self._index_disk(*paths)
            if sig[2] is not None and sig[2][1] != good:
                try:
                    os.truncate(paths[2], good)
                except OSError:
                    raise TransportError("POLY_INDEX_REPAIR_FAILED") from None
                sig = (sig[0], sig[1], _file_sig(paths[2]))
            st.entries, st.sig, st.ready = entries, sig, sig[2] is not None and not genesis
        return st.entries

    def _index_settle(self, entries: Mapping[str, Dict[str, Any]], paths: Tuple[Path, Path, Path]) -> None:
        """The v2 snapshot of entries written (write_durable + .bak), then the journal cut to empty, but only once BOTH copies read
        back as that snapshot: either copy plus the journal is always the whole index, and a crash in between replays records
        already in the snapshot, which changes nothing. Compaction at construction, and the end of a path's first create."""
        main, bak, journal = paths
        raw = self._index_snapshot(entries)
        self._index.entries = None                            # files change below: re-read if anything fails part-way
        fsutil.write_durable(main, raw, backup=True)
        if main.read_bytes() != raw or bak.read_bytes() != raw:
            raise TransportError("POLY_INDEX_SNAPSHOT_FAILED")  # the journal is kept: an old copy plus it is still whole
        fd = os.open(journal, os.O_RDWR | getattr(os, "O_BINARY", 0))
        try:
            os.ftruncate(fd, 0)
            os.fsync(fd)
        finally:
            os.close(fd)
        self._index.entries, self._index.sig, self._index.ready = dict(entries), tuple(_file_sig(p) for p in paths), True

    def _index_boot(self) -> None:
        """At construction only: load once, then compact a journal that holds records into the snapshot and empty it. A genesis
        journal is left for the next record to finish (it holds no record to compact)."""
        paths = self._index_paths()
        entries = self._index_load(paths)
        if self._index.ready and self._index.sig[2][1]:
            self._index_settle(entries, paths)

    def _index_put(self, cloid: str, entry: Mapping[str, Any], *, sync: bool = True) -> None:
        """One journal record. sync=True (the INTENT, before the POST) returns only once it is on disk: the never-resend guarantee.
        The answer after the POST is appended with sync=False when the INTENT's order hash finds it: a crash can lose it, which
        leaves the INTENT, and the next send or lookup of that cloid then asks the CLOB by order hash first (or fails closed without
        one). An ACKED record whose order id is not that hash is fsync'd (send() passes sync=True).
        The first record on a path (W62 A-6) first creates the genesis journal (atomically, so a crash leaves none or all of it),
        THEN writes the v2 snapshot and its .bak, and cuts the genesis line only once both read back. Every crash point reads: no
        journal or the genesis one beside the v1 (or no) snapshot, or beside a v2 snapshot; then an empty journal beside two v2
        copies. None of them refuses a send; a v2 snapshot with no journal still fails closed, as it can now only mean a lost one."""
        paths = self._index_paths()
        journal = paths[2]
        entries = self._index_load(paths)
        line = (dumps_exact({"schema": POLY_JOURNAL_SCHEMA, "cloid": cloid, "entry": dict(entry)}) + "\n").encode("utf-8")
        try:
            if not self._index.ready:                         # first record on this path, or a first create a crash cut short
                if self._index.sig[2] is None:
                    _poly_journal_genesis(journal)
                self._index_settle(entries, paths)
                entries = self._index.entries
            _append_line(journal, line, sync)
            new_sig = _file_sig(journal)
        except BaseException:
            self._index.entries = None                        # what is on disk is unknown: the next use re-reads it
            raise
        entries[cloid] = dict(entry)
        self._index.sig = (self._index.sig[0], self._index.sig[1], new_sig)

    # ------------------------------------------------------------------ HTTP
    def _request(self, method: str, path: str, body_text: str = "") -> Tuple[int, Any]:
        ts = int(self._clock_s())
        headers = polymarket_l2_headers(address=self.address or "", api_key=self._api_key.reveal(), secret=self._api_secret.reveal(),
                                        passphrase=self._passphrase.reveal(), timestamp=ts, method=method, request_path=path,
                                        body=body_text)
        if body_text:
            headers["Content-Type"] = "application/json"
        status, doc = _http_call(self._http, HttpRequest(method, self.base_url + path, path, headers, body_text.encode("utf-8")))
        if status >= 500 or status in AMBIGUOUS_HTTP_STATUSES:
            raise TransportError(f"HTTP_{status}")
        return status, doc

    def _venue_order(self, order_id: Any) -> Optional[Dict[str, Any]]:
        """The CLOB's record of an order id, or None only on a 404 or an empty 2xx answer: any other non-2xx (401, 403, 429, a
        redirect) is an error, never "not there"."""
        if not isinstance(order_id, str) or not _POLY_ORDER_ID_RE.fullmatch(order_id):
            raise TransportError("POLY_ORDER_ID_INVALID")
        status, doc = self._request("GET", f"/data/order/{order_id}")
        if status == 404:
            return None
        if status >= 300:
            raise TransportError(f"HTTP_{status}")
        if doc is None or doc == {}:
            return None
        return normalize_polymarket_order(doc, order_id)

    # ------------------------------------------------------------------ send / lookup / cancel
    def send(self, payload: Any) -> Dict[str, Any]:
        payload = dict(payload) if isinstance(payload, Mapping) else payload   # one snapshot for the gate and the locked send
        refused, checked = self._opening_eligibility(
            lambda: (self.build_order(payload), _mapping(payload).get("reduce_only"))[1])   # before the lock
        if refused:
            return refused
        with self._lock:
            reason = self.block_reason("send")
            if reason:
                return _refusal(reason)
            try:
                order, market, cloid, order_type = self.build_order(payload)
            except TransportInputError as e:
                return _refusal(e.reason)
            disarmed = self._disarmed_opening(_mapping(payload).get("reduce_only"), checked)
            if disarmed:
                return disarmed
            try:
                prior = self._index_load().get(cloid)
            except TransportError as e:
                return _refusal(e.reason)
            if prior is not None and prior.get("state") != "REJECTED":
                oid = prior.get("order_id")
                if not oid:
                    return _refusal("SEND_UNRESOLVED")
                try:
                    at_venue = self._venue_order(oid)                   # asked first: never resend what the venue has
                except TransportError as e:
                    return _refusal(e.reason)
                if at_venue is not None:
                    return _refusal("ALREADY_AT_VENUE")
                if prior.get("state") != "INTENT":
                    # The CLOB acknowledged this cloid once and no longer shows it: never re-sign and re-post blind.
                    return _refusal("POLY_ACKED_ORDER_NOT_FOUND")
            try:
                signed = self._order_signer(dict(order), market.neg_risk)
            except Exception as e:
                return _refusal(f"ORDER_SIGNER_RAISED_{type(e).__name__}")
            sig = signed.get("signature") if isinstance(signed, Mapping) else None
            ohash = signed.get("order_hash") if isinstance(signed, Mapping) else None
            if not isinstance(sig, str) or not _HEX_RE.fullmatch(sig) or (ohash is not None and (
                    not isinstance(ohash, str) or not _ORDER_HASH_RE.fullmatch(ohash))):
                return _refusal("ORDER_SIGNATURE_INVALID")
            if ohash is None:                                    # recorded in the INTENT, so a timed-out send can be looked up
                ohash = _poly_local_order_hash(order, market.neg_risk)
            body_text =dumps_exact({"order": {**order, "signature": sig}, "owner": self._api_key.reveal(), "orderType": order_type})
            entry = {"token_id": order["tokenId"], "order_id": ohash, "state": "INTENT", "ts_ms": self._clock_ms()}
            try:
                self._index_put(cloid, entry, sync=True)        # on disk before the POST
            except (OSError, TransportError):
                return _refusal("INDEX_WRITE_FAILED")
            status, doc = self._request("POST", "/order", body_text)   # 5xx / 408 / 425 / 499 raise: the INTENT entry stays
            reasons: List[str] = []
            if 400 <= status < 500:
                self._index_update(cloid, {**entry, "state": "REJECTED"}, reasons)
                _LOG.warning("polymarket order refused: HTTP %s", status)
                return _refusal(f"VENUE_REJECTED_HTTP_{status}", status="VENUE_REJECTED")
            if status >= 300 or not isinstance(doc, Mapping):
                raise TransportError("POLY_RESPONSE_MALFORMED")
            success = doc.get("success")
            if type(success) is not bool or (success and doc.get("errorMsg")):
                raise TransportError("POLY_RESPONSE_MALFORMED")      # missing or contradictory: placed or not is unknown
            error = self._clean(str(doc.get("errorMsg") or ""))[:200]   # scrubbed whole, then cut: no secret is half kept
            oid = doc.get("orderID", doc.get("orderId"))
            if success:
                if not isinstance(oid, str) or not _POLY_ORDER_ID_RE.fullmatch(oid):
                    raise TransportError("POLY_ORDER_ID_INVALID")
                by_hash = bool(ohash) and oid.lower() == ohash.lower()
                if ohash and not by_hash:
                    reasons.append("ORDER_HASH_MISMATCH")
                # A lost ACKED record is resolved by the INTENT's order hash; when that is not the CLOB's id (or there is none) only
                # this record can find the order again, so it is fsync'd too. The common path stays at one fsync.
                self._index_update(cloid, {**entry, "order_id": oid, "state": "ACKED"}, reasons, sync=not by_hash)
            else:
                self._index_update(cloid, {**entry, "state": "REJECTED"}, reasons)
            return self._clean({"accepted": success, "status": str(doc.get("status") or ("live" if success else "rejected")).lower(),
                                "order_id": oid if success else None, "cloid": cloid, "reasons": reasons, "error": error})

    def _index_update(self, cloid: str, entry: Mapping[str, Any], reasons: List[str], *, sync: bool = False) -> None:
        """After the venue answered: a failed write must not hide the answer. The INTENT entry stays (lookup then resolves it by
        the order hash, or fails closed without one) and the ack says so."""
        try:
            self._index_put(cloid, entry, sync=sync)
        except (OSError, TransportError):
            reasons.append("INDEX_UPDATE_FAILED")

    def lookup(self, cloid: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            self._require_io("lookup")
            label = _label(cloid)
            entry = self._index_load().get(label)
            if entry is None:
                return None
            if entry.get("state") == "REJECTED":
                return {"venue": POLYMARKET_VENUE, "cloid": label, "status": "rejected", "filled_amount": Decimal(0)}
            oid = entry.get("order_id")
            if not isinstance(oid, str) or not oid:
                raise LookupUnresolved("POLY_ORDER_ID_UNKNOWN")
            rec = self._venue_order(oid)
            if rec is None:
                if entry.get("state") == "INTENT":
                    return None                                         # the order never reached the CLOB
                raise LookupUnresolved("POLY_ACKED_ORDER_NOT_FOUND")
            return self._clean({**rec, "cloid": label})

    def cancel(self, cloid: str) -> Dict[str, Any]:
        with self._lock:
            self._require_io("cancel")
            entry = self._index_load().get(_label(cloid))
            oid = entry.get("order_id") if entry else None
            if not isinstance(oid, str) or not oid:
                raise LookupUnresolved("POLY_ORDER_ID_UNKNOWN")
            if not _POLY_ORDER_ID_RE.fullmatch(oid):
                raise TransportError("POLY_ORDER_ID_INVALID")
            status, doc = self._request("DELETE", "/order", dumps_exact({"orderID": oid}))
            canceled = doc.get("canceled") if isinstance(doc, Mapping) else None
            if status >= 300 or not isinstance(canceled, list):
                raise TransportError(f"HTTP_{status}" if status >= 300 else "POLY_RESPONSE_MALFORMED")
            done = oid in canceled                                        # a list: never a substring test on text
            return self._clean({"accepted": done, "status": "canceled" if done else "not_canceled", "order_id": oid})



def polymarket_index_entries(index_path: Union[str, Path]) -> Dict[str, Dict[str, Any]]:
    """Every entry of a Polymarket cloid index on disk (snapshot + journal replayed), read only: nothing is written, compacted or
    cut. For operators and tests; a transport reads its own index once and keeps it in memory."""
    return PolymarketClobTransport._index_disk(*PolymarketClobTransport._index_files(Path(index_path)))[0]


def polymarket_index_lock_holder(index_path: Union[str, Path]) -> Optional[Dict[str, Any]]:
    """Who holds (or last held) the index path's OS lock: {"pid", "locked_ms"}, read only. For an operator
    facing POLY_INDEX_LOCKED: the lock is never taken over, as the OS keeps it only while a live handle holds it."""
    p = Path(index_path)
    return _poly_lock_holder(p.with_name(p.name + POLY_LOCK_SUFFIX))

# ===================================================================================================== Kalshi trade-api v2

KALSHI_VENUE = "kalshi"
KALSHI_API_URL = "https://api.elections.kalshi.com"
KALSHI_DEMO_URL = "https://demo-api.kalshi.co"
KALSHI_PRODUCTION_HOST = "api.elections.kalshi.com"
KALSHI_ORDERS_PATH = "/trade-api/v2/portfolio/orders"
KALSHI_FEE_RATE = Decimal("0.07")           # general taker fee rate; some series charge less or a maker fee: CONFIRM per series
_KALSHI_COID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_KALSHI_TICKER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_KALSHI_OID_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")                  # also put into the DELETE path


class SignerError(TransportError):
    """The injected signer failed before anything was sent."""


def kalshi_price_cents(price: Any) -> int:
    """A [0.01, 0.99] Decimal price as Kalshi's integer cents 1..99. A fraction of a cent is refused, never rounded."""
    cents = _CTX.multiply(dec(price, "price"), Decimal(100))
    if cents != cents.to_integral_value():
        raise TransportInputError("PRICE_NOT_WHOLE_CENT")
    c = int(cents)
    if not 1 <= c <= 99:
        raise TransportInputError("PRICE_OUT_OF_BOUNDS")
    return c


def kalshi_fee_cents(contracts: int, price_cents: int, *, rate: Decimal = KALSHI_FEE_RATE) -> int:
    """Kalshi's fee for one order in whole cents: ceil(rate x C x P x (1 - P)) dollars rounded UP to the cent, computed exactly
    (rate x C x p x (100 - p) / 100 cents for p in cents). Never a fraction of a cent; at most ceil(rate x C x 25) cents. contracts
    goes through dec() like every other number, so an absurd count is refused instead of overflowing the exact context."""
    if type(contracts) is not int or contracts < 1 or type(price_cents) is not int or not 1 <= price_cents <= 99:
        raise TransportInputError("KALSHI_FEE_INPUT_INVALID")
    c = dec(contracts, "contracts")
    r = dec(rate, "fee_rate")
    if not Decimal(0) <= r <= Decimal(1):
        raise TransportInputError("KALSHI_FEE_INPUT_INVALID")
    try:
        raw = _CTX.divide(_CTX.multiply(_CTX.multiply(r, c), Decimal(price_cents * (100 - price_cents))), Decimal(100))
    except (Inexact, Overflow, InvalidOperation):
        raise TransportInputError("KALSHI_FEE_INPUT_INVALID") from None
    return int(raw.to_integral_value(rounding=ROUND_CEILING))


def kalshi_fee(contracts: int, price: Any, *, rate: Decimal = KALSHI_FEE_RATE) -> Decimal:
    """The same fee in dollars, an exact Decimal of whole cents."""
    return _CTX.divide(Decimal(kalshi_fee_cents(contracts, kalshi_price_cents(price), rate=rate)), Decimal(100))


def kalshi_signing_message(timestamp_ms: int, method: str, path: str) -> bytes:
    """What the API key signs: timestamp in ms + METHOD + the path from /trade-api without its query string."""
    if type(timestamp_ms) is not int or timestamp_ms <= 0:
        raise TransportInputError("TIMESTAMP_INVALID")
    return f"{timestamp_ms}{method.upper()}{path.split('?')[0]}".encode("utf-8")


def kalshi_auth_headers(*, key_id: str, timestamp_ms: int, method: str, path: str, signer: Callable[[bytes], Any]) -> Dict[str, str]:
    """The three KALSHI-ACCESS-* headers. A key id or signature with a control character is refused: it could split a header."""
    if not isinstance(key_id, str) or not key_id.strip() or not key_id.isascii() or _has_ctl(key_id):
        raise TransportInputError("KEY_ID_INVALID")
    msg = kalshi_signing_message(timestamp_ms, method, path)
    try:
        sig = signer(msg)
    except Exception as e:
        raise SignerError(f"SIGNER_RAISED_{type(e).__name__}") from None
    if isinstance(sig, (bytes, bytearray)):
        sig = bytes(sig).decode("ascii", errors="replace")
    if not isinstance(sig, str) or not sig.strip() or not sig.isascii() or _has_ctl(sig):
        raise SignerError("SIGNATURE_INVALID")
    return {"KALSHI-ACCESS-KEY": key_id, "KALSHI-ACCESS-TIMESTAMP": str(timestamp_ms), "KALSHI-ACCESS-SIGNATURE": sig}


def build_kalshi_order_body(payload: Any) -> Dict[str, Any]:
    """The POST /portfolio/orders body for a rail payload: client_order_id = cloid, a limit in integer cents on the outcome bought or
    sold, whole contracts, reduce_only. Openings buy; reductions sell."""
    p = _mapping(payload)
    if p.get("venue", KALSHI_VENUE) != KALSHI_VENUE:
        raise TransportInputError("VENUE_MISMATCH")
    cloid = p.get("cloid")
    if p.get("client_order_id", cloid) != cloid or not isinstance(cloid, str) or not _KALSHI_COID_RE.fullmatch(cloid):
        raise TransportInputError("CLIENT_ORDER_ID_INVALID")
    ticker = p.get("market_id")
    if not isinstance(ticker, str) or not _KALSHI_TICKER_RE.fullmatch(ticker):
        raise TransportInputError("TICKER_INVALID")
    outcome = p.get("outcome")
    if outcome not in ("YES", "NO"):
        raise TransportInputError("OUTCOME_INVALID")
    side = _side(p.get("side"))
    reduce_only = _flag(p.get("reduce_only"), "REDUCE_ONLY")
    if reduce_only and side != "SELL":
        raise TransportInputError("REDUCE_MUST_BE_SELL")
    if not reduce_only and side != "BUY":
        raise TransportInputError("OPENING_MUST_BE_BUY")
    cents = kalshi_price_cents(p.get("price"))
    if p.get("price_cents", cents) != cents or isinstance(p.get("price_cents"), bool):
        raise TransportInputError("PRICE_CENTS_MISMATCH")
    size = dec(p.get("size"), "size")
    if size < 1 or size != size.to_integral_value():
        raise TransportInputError("COUNT_NOT_WHOLE_CONTRACTS")
    count = int(size)
    if p.get("count", count) != count or isinstance(p.get("count"), bool):
        raise TransportInputError("COUNT_MISMATCH")
    leg = outcome.lower()
    return {"ticker": ticker, "client_order_id": cloid, "side": leg, "action": "buy" if side == "BUY" else "sell", "count": count,
            "type": "limit", f"{leg}_price": cents, "reduce_only": reduce_only}


def normalize_kalshi_order(o: Any) -> Dict[str, Any]:
    """A Kalshi order as the rails read it. order_id (safe for a URL path), status and a fill count >= 0 are required: a record
    without them cannot say whether the order is working."""
    if not isinstance(o, Mapping):
        raise TransportError("KALSHI_ORDER_INVALID")
    oid, status = o.get("order_id"), o.get("status")
    if not isinstance(oid, str) or not _KALSHI_OID_RE.fullmatch(oid) or not isinstance(status, str) or not status.strip():
        raise TransportError("KALSHI_ORDER_INVALID")
    filled: Optional[Decimal] = None
    try:
        if o.get("fill_count") is not None:
            filled = dec(o.get("fill_count"), "fill_count")
        elif o.get("fill_count_fp") is not None:
            filled = dec(o.get("fill_count_fp"), "fill_count_fp")
        elif o.get("initial_count") is not None and o.get("remaining_count") is not None:
            filled = _CTX.subtract(dec(o.get("initial_count"), "initial_count"), dec(o.get("remaining_count"), "remaining_count"))
    except TransportInputError:
        raise TransportError("KALSHI_ORDER_INVALID") from None
    if filled is None or filled < 0:
        raise TransportError("KALSHI_ORDER_INVALID")
    return {"venue": KALSHI_VENUE, "order_id": oid, "client_order_id": o.get("client_order_id"), "ticker": o.get("ticker"),
            "status": status.strip().lower(), "side": o.get("side"), "action": o.get("action"), "filled_amount": filled}


class KalshiRestTransport(_GatedTransport):
    """Kalshi trade-api v2 through an injected HTTP client; requests signed by an injected signer(message: bytes) -> base64 str
    (RSA-PSS SHA-256 or Ed25519, the key never enters this module). client_order_id = cloid, and the venue refuses a second order with
    the same id (409), so a retry can never double an order."""

    FLAG_ENV = "APEX_KALSHI_TRANSPORT_ARMED"
    VENUE = KALSHI_VENUE

    def __init__(self, *, key_id: Optional[str] = None, signer: Optional[Callable[[bytes], Any]] = None,
                 http: Optional[HttpClient] = None, allow_network: bool = False, env: Optional[Mapping[str, str]] = None,
                 base_url: str = KALSHI_API_URL, clock_ms: Optional[Callable[[], int]] = None, max_lookup_pages: int = 20,
                 page_limit: int = 200, strict_mainnet_only: bool = STRICT_MAINNET_ONLY_DEFAULT) -> None:
        super().__init__(allow_network=allow_network, env=env)
        if not isinstance(base_url, str) or not base_url.startswith("https://"):
            raise TransportInputError("BASE_URL_NOT_HTTPS")
        refuse_testnet_url(base_url, strict_mainnet_only, production_host=KALSHI_PRODUCTION_HOST)
        self.strict_mainnet_only = strict_mainnet_only
        if type(max_lookup_pages) is not int or max_lookup_pages < 1 or type(page_limit) is not int or not 1 <= page_limit <= 1000:
            raise TransportInputError("KALSHI_PAGING_INVALID")
        self._key_id = _Secret(key_id, "KEY_ID")
        self._signer = signer
        self._http = http
        self.base_url = base_url.rstrip("/")
        self._clock_ms = clock_ms or _now_ms
        self.max_lookup_pages = max_lookup_pages
        self.page_limit = page_limit
        self._tickers: Dict[str, str] = {}      # the FIRST ticker a cloid was sent under; a later bad retry cannot replace it

    def _client_missing(self, op: str) -> Optional[str]:
        if not callable(self._http):
            return "NO_CLIENT_INJECTED"
        if not self._key_id.present:
            return "CREDENTIALS_MISSING"
        if not callable(self._signer):
            return "NO_SIGNER_INJECTED"
        return None

    NEEDS_ELIGIBILITY = True

    def _eligibility_check(self) -> None:
        """COUNSEL_ELIGIBILITY_REQUIRED: owner counsel record (Kalshi documents no public geoblock endpoint)."""
        self._counsel_record()

    def _secret_values(self) -> Tuple[str, ...]:
        return _values(self._key_id)

    def _request(self, method: str, path: str, *, query: Optional[Mapping[str, Any]] = None,
                 body: Optional[Mapping[str, Any]] = None) -> Tuple[int, Any]:
        headers = kalshi_auth_headers(key_id=self._key_id.reveal(), timestamp_ms=int(self._clock_ms()), method=method, path=path,
                                      signer=self._signer)
        full = path + ("?" + urlencode(list(query.items())) if query else "")
        raw = b""
        if body is not None:
            raw = dumps_exact(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        status, doc = _http_call(self._http, HttpRequest(method, self.base_url + full, full, headers, raw))
        if status >= 500 or status in AMBIGUOUS_HTTP_STATUSES:
            raise TransportError(f"HTTP_{status}")
        return status, doc

    def send(self, payload: Any) -> Dict[str, Any]:
        payload = dict(payload) if isinstance(payload, Mapping) else payload   # one snapshot for the gate and the locked send
        refused, checked = self._opening_eligibility(lambda: build_kalshi_order_body(payload)["reduce_only"])   # before the lock
        if refused:
            return refused
        with self._lock:
            reason = self.block_reason("send")
            if reason:
                return _refusal(reason)
            try:
                body = build_kalshi_order_body(payload)
            except TransportInputError as e:
                return _refusal(e.reason)
            disarmed = self._disarmed_opening(body["reduce_only"], checked)
            if disarmed:
                return disarmed
            self._tickers.setdefault(body["client_order_id"], body["ticker"])
            try:
                status, doc = self._request("POST", KALSHI_ORDERS_PATH, body=body)   # 5xx / 408 / 425 / 499 raise: unknown
            except SignerError as e:
                return _refusal(e.reason)
            if status == 409:
                return _refusal("DUPLICATE_CLIENT_ORDER_ID", status="VENUE_REJECTED")
            if 400 <= status < 500:
                err = doc.get("error") if isinstance(doc, Mapping) else None
                raw_code = err.get("code") if isinstance(err, Mapping) and isinstance(err.get("code"), str) else f"HTTP_{status}"
                code = re.sub(r"[^A-Za-z0-9_]+", "_", self._clean(raw_code))[:64].upper()   # scrubbed before anything else
                _LOG.warning("kalshi order refused: %s", code)
                return _refusal(f"VENUE_REJECTED_{code}", status="VENUE_REJECTED")
            order = doc.get("order") if isinstance(doc, Mapping) else None
            if status >= 300 or not isinstance(order, Mapping):
                raise TransportError("KALSHI_RESPONSE_MALFORMED")
            rec = normalize_kalshi_order(order)
            if rec["client_order_id"] != body["client_order_id"]:
                raise TransportError("KALSHI_CLIENT_ORDER_ID_MISMATCH")
            return self._clean({"accepted": rec["status"] not in ("canceled", "cancelled", "rejected"), **rec})

    def _scan(self, cloid: str, ticker: Optional[str]) -> Optional[Dict[str, Any]]:
        cursor: Optional[str] = None
        for _ in range(self.max_lookup_pages):
            query: Dict[str, Any] = {"limit": self.page_limit}
            if ticker:
                query["ticker"] = ticker
            if cursor:
                query["cursor"] = cursor
            status, doc = self._request("GET", KALSHI_ORDERS_PATH, query=query)
            orders = doc.get("orders") if isinstance(doc, Mapping) else None
            if status >= 300 or not isinstance(orders, list):
                raise TransportError(f"HTTP_{status}" if status >= 300 else "KALSHI_RESPONSE_MALFORMED")
            for o in orders:
                if isinstance(o, Mapping) and o.get("client_order_id") == cloid:
                    return self._clean(normalize_kalshi_order(o))
            cursor = doc.get("cursor")
            if not cursor:
                return None
            if not isinstance(cursor, str):
                raise TransportError("KALSHI_RESPONSE_MALFORMED")
        raise LookupUnresolved("KALSHI_LOOKUP_PAGES_EXHAUSTED")

    def lookup(self, cloid: str) -> Optional[Dict[str, Any]]:
        """GET /portfolio/orders, every page until the client_order_id is found or the list ends: first narrowed to the ticker this
        process sent it under, then (not found there) across every ticker, so a wrong ticker can never hide a live order. Running
        out of pages first is unresolved, never "not there"."""
        with self._lock:
            self._require_io("lookup")
            if not isinstance(cloid, str) or not _KALSHI_COID_RE.fullmatch(cloid):
                raise TransportInputError("CLIENT_ORDER_ID_INVALID")
            ticker = self._tickers.get(cloid)
            if ticker:
                rec = self._scan(cloid, ticker)
                if rec is not None:
                    return rec
            return self._scan(cloid, None)

    def cancel(self, cloid: str) -> Dict[str, Any]:
        """DELETE /portfolio/orders/{order_id} for the order carrying this client_order_id."""
        with self._lock:
            rec = self.lookup(cloid)
            if rec is None:
                return _refusal("ORDER_NOT_FOUND")
            oid = rec.get("order_id")
            if not isinstance(oid, str) or not _KALSHI_OID_RE.fullmatch(oid):
                raise TransportError("KALSHI_ORDER_ID_INVALID")
            status, doc = self._request("DELETE", f"{KALSHI_ORDERS_PATH}/{oid}")
            order = doc.get("order") if isinstance(doc, Mapping) else None
            if status >= 300 or not isinstance(order, Mapping):
                raise TransportError(f"HTTP_{status}" if status >= 300 else "KALSHI_RESPONSE_MALFORMED")
            return self._clean({"accepted": True, **normalize_kalshi_order(order)})
