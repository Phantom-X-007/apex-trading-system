"""Concrete signed REST transports for CexMultiVenueExecutor (PR #455): Binance USD-M perps and spot, Bybit V5 linear perps and spot,
OKX V5 SWAP perps and spot, and (Wave 60 PR-B3) Coinbase Advanced Trade spot. Each turns the rail's Decimal order dicts (qty in BASE
units) into the venue's own request, rounded to the venue's own tick and step, signs it with the venue's scheme (HMAC for Binance, Bybit
and OKX; an ES256 or EdDSA JWT for Coinbase) and sends it through an HTTP callable the owner injects. CexRoutingTransport puts them all
behind the one transport the executor takes.

Not wired anywhere. No live entry point imports this module (tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE is False and that
is literally true; wiring it and flipping the constant is the owner's Lane B promotion.

Two locks, as hl_universal_transport.WireGate
  WIRE    allow_network is True AND an http_request callable was injected; otherwise every call raises DisarmedHttpBlocked before a
          request is built. The default transport opens no connection, reads no file and holds no key.
  ARMED   armed=True, or armed=None and APEX_CEX_MULTI_VENUE_LIVE_ARMED is exactly "1". It holds OPENINGS only: a reduction (reduce_only
          True, every stop, every cancel), a lookup and a margin read need only the wire (the rail's invariant I2).
  Credentials come from the environment only (read_creds_from_env: BINANCE_API_KEY / _SECRET, BYBIT_API_KEY / _SECRET, OKX_API_KEY /
  _SECRET / _PASSPHRASE; read_coinbase_creds_from_env: COINBASE_API_KEY_NAME / COINBASE_API_PRIVATE_KEY, or an injected JWT signer),
  never from a file, and are never in a repr, a log line or an exception (scrub()).
  Clock: a signed request goes only while a server-time read made in the last TIME_SYNC_MAX_AGE_MS put this PC within MAX_CLOCK_SKEW_MS
  of the venue (the read is made when needed, through the same wire). The request carries THIS PC's time; the venue's time is never
  added to it (GROUND_TRUTH 0.2: clocks are never mixed). A venue "timestamp outside recvWindow" answer drops the read.

State transitions of one submit
  PRECHECK  venue, cloid ("ax" + 30 hex, 32 characters: Binance and Bybit take at most 36, OKX at most 32 letters and digits), side,
            market type, known instrument, qty and price finite positive Decimal, qty rounded DOWN to the step (OKX: base -> contracts
            = floor(qty / ctVal / lotSz) * lotSz), price rounded passively to the tick, minimum size and notional for openings, spot
            openings buy and spot reductions and stops sell, wire, arming, credentials, a fresh clock read. Any refusal ->
            {"status": "rejected", "sent": False}: nothing left this process.
  SEND      one signed create, never repeated here.
            Transport error, timeout, HTTP 5xx / 408 / 3xx, a venue code (an OKX item's sCode included) that says the outcome is
            unknown, an unreadable or empty answer to a write ->
            VenueUnknownError raised: the rail's lookup settles it. Any other refusal (a 4xx, a non-zero code) -> {"status":
            "rejected", "sent": True}.
  SETTLE    an answer that is only an acknowledgement (Bybit, OKX, Binance algo orders, an IOC still NEW) is read back by cloid up to
            settle_lookups times. A final state (filled, canceled or expired with its fill, rejected), a resting post-only order or a
            resting stop is returned; otherwise {"status": "accepted"}, which the rail reads as UNKNOWN and settles with its own lookup.
Fills are always reported in BASE units (OKX SWAP contracts are converted back with ctVal).
Invariants: as hl_universal_transport T1-T4; sizes only round down; no reduction is held by arming; a spot order never borrows (Binance
spot, Bybit isLeverage 0, OKX tdMode cash) so a spot "reduce-only" sell is bounded by the venue's own balance check.
Failure modes: crash after the send -> the rail's journal suppresses the cloid and its lookup settles it. Disconnect -> UNKNOWN.
Partial fill -> the fill as reported. Clock drift -> refused before signing. A hedge-mode account (two-way positions) refuses the
reduce-only and one-way fields sent here: the order is rejected, never sent on the wrong side.

Stops: the rail's {"kind": "stop_loss"} order (reduce-only, market on trigger) becomes Binance USD-M's Algo Service CONDITIONAL
STOP_MARKET (POST /fapi/v1/algoOrder; plain /fapi/v1/order refuses stop types with -4120 since 2025-12) or a spot STOP_LOSS, a Bybit
conditional market order (triggerDirection 2 falls / 1 rises, triggered on the mark), an OKX "conditional" algo order (slOrdPx -1).
The transport remembers which cloids it sent as stops, so a lookup or cancel asks the right endpoint. A cloid it did not send (after a
restart) is asked on the plain endpoint AND, where stops live apart (Binance USD-M, OKX, Bybit spot), on the stop endpoint, so a stop
resting from before the restart is never missed; reconcile may still call register_stop_cloid() to ask only the stop endpoint.

Venue facts used and where they come from are in UNVERIFIED_VENUE_SPECS when they were not read from the venue's own page for this PR.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets as _token_source
import threading
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass, replace
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal, localcontext
from typing import Any, Callable, Dict, FrozenSet, Iterable, Iterator, List, Mapping, Optional, Sequence, Set, Tuple, Union
from urllib.parse import urlencode

from .hl_universal_transport import (BUY, EXACT, SELL, ClockSkewError, DisarmedHttpBlocked, HttpRequest, MalformedVenueResponse,
                                     TRIGGER_SLIPPAGE, PreSendRefusal, TransportError, VenueHttpError, VenueMarginSnapshot,
                                     VenueUnknownError, WireGate, check_base_url, http_answer, nonneg_dec, outcome_unknown_status,
                                     parse_venue_json, pos_dec, refused_answer, scrub, wire)

LIVE_ORDER_CAPABLE = False            # no live entry point imports this module; flipping it is the owner's Lane B promotion
EXECUTION_MODE = "DISARMED_UNWIRED"

CEX_ARMED_ENV = "APEX_CEX_MULTI_VENUE_LIVE_ARMED"     # the CEX rail's own switch: only the exact value "1" arms
PERP, SPOT = "perp", "spot"
RECV_WINDOW_MS = 5_000
MAX_CLOCK_SKEW_MS = 1_000             # hl_universal_router.MAX_CLOCK_SKEW_MS
MAX_FALLBACK_SKEW_MS = 86_400_000     # plausibility ceiling for emergency reduce/stop/cancel/lookup clock offset
TIME_SYNC_MAX_AGE_MS = 300_000
SETTLE_LOOKUPS, SETTLE_WAIT_MS = 3, 150

ROUTER_CLOID = re.compile(r"ax[0-9a-f]{30}")          # hl_universal_router._fmt_cloid's CEX form: 32 characters
CLOID_RULES: Dict[str, Tuple["re.Pattern[str]", int]] = {
    "binance": (re.compile(r"[.A-Z:/a-z0-9_-]{1,36}"), 36),       # newClientOrderId / clientAlgoId
    "bybit": (re.compile(r"[A-Za-z0-9_-]{1,36}"), 36),            # orderLinkId
    "okx": (re.compile(r"[A-Za-z0-9]{1,32}"), 32),                # clOrdId / algoClOrdId: case-sensitive letters and digits
    "coinbase_adv": (re.compile(r"[A-Za-z0-9_-]{1,128}"), 36),    # client_order_id: the venue returns the existing order on a repeat
}
CRED_ENV: Dict[str, Tuple[str, str, Optional[str]]] = {
    "binance": ("BINANCE_API_KEY", "BINANCE_API_SECRET", None),
    "bybit": ("BYBIT_API_KEY", "BYBIT_API_SECRET", None),
    "okx": ("OKX_API_KEY", "OKX_API_SECRET", "OKX_API_PASSPHRASE"),
}
BINANCE_PERP_URL, BINANCE_SPOT_URL = "https://fapi.binance.com", "https://api.binance.com"
BINANCE_PERP_HOSTS = frozenset({"fapi.binance.com", "testnet.binancefuture.com"})
BINANCE_SPOT_HOSTS = frozenset({"api.binance.com", "testnet.binance.vision"})
BINANCE_MAINNET_HOSTS = frozenset({"fapi.binance.com", "api.binance.com"})
BINANCE_HOSTS = BINANCE_PERP_HOSTS | BINANCE_SPOT_HOSTS
BYBIT_URL = "https://api.bybit.com"
BYBIT_HOSTS = frozenset({"api.bybit.com", "api-testnet.bybit.com", "api-demo.bybit.com"})
OKX_URL = "https://www.okx.com"
OKX_HOSTS = frozenset({"www.okx.com", "eea.okx.com", "us.okx.com"})
COINBASE_VENUE = "coinbase_adv"
COINBASE_URL = "https://api.coinbase.com"
COINBASE_ALLOWED_HOSTS = frozenset({"api.coinbase.com"})      # mainnet only: no sandbox host is accepted
COINBASE_KEY_ENV, COINBASE_PRIVATE_KEY_ENV = "COINBASE_API_KEY_NAME", "COINBASE_API_PRIVATE_KEY"
COINBASE_JWT_TTL_S = 120                                        # the venue's own ceiling for a request JWT
COINBASE_IOC_LIMIT_CONFIG = "sor_limit_ioc"                     # Coinbase's limit IOC order_configuration key
COINBASE_LOOKUP_PAGE, COINBASE_LOOKUP_MAX_PAGES, COINBASE_ACCOUNT_MAX_PAGES = 100, 5, 10
COINBASE_USD_CASH = frozenset({"USD", "USDC"})                  # balances counted 1:1 as USD equity
COINBASE_MAX_ORDER_IDS = 10_000                                 # cloid -> order_id map kept per process, oldest dropped first
COINBASE_RECENT_TOKENS = 8                                      # the newest request JWTs, scrubbed from every message like a key
INSTRUMENT_VENUES = frozenset(CRED_ENV) | {COINBASE_VENUE}

# Read 2026-12-02 from search snippets of the venues' docs, not from the full pages, or carried from APEX's own signing KATs: confirm
# each on the venue's testnet or demo account before arming.
UNVERIFIED_VENUE_SPECS = (
    "binance: Algo Service CONDITIONAL STOP_MARKET field names (algoType, triggerPrice, clientAlgoId, algoStatus) and the code for an "
    "unknown clientAlgoId (assumed -2013 or a 'does not exist' message)",
    "binance: newOrderRespType=RESULT on USD-M LIMIT IOC answers its final status; otherwise the settle lookup covers it",
    "binance spot: the stop is sent as STOP_LOSS (market on trigger); a symbol whose orderTypes lists only STOP_LOSS_LIMIT refuses it "
    "(the rail then unwinds the opening); confirm each spot symbol's orderTypes before arming",
    "binance: Algo Service status names beyond NEW/CANCELED/TRIGGERED/FINISHED/EXPIRED/REJECTED (WORKING, CANCELLED, FAILED are mapped "
    "defensively; anything else reads as unknown)",
    "bybit: spot conditional stop via orderFilter=StopOrder + marketUnit=baseCoin, and realtime/history listing it with that filter",
    "bybit: codes 10002 (timestamp), 10000/10016 (outcome unknown); triggerDirection 1 rises / 2 falls; positionIdx 0 one-way mode",
    "okx: algoClOrdId charset and length (assumed as clOrdId: 1-32 letters and digits) and 51603 for an unknown algo order",
    "okx: codes 50102/50112 (timestamp), 50001/50004/50013/50026 (outcome unknown); adjEq and imr empty outside multi-currency/PM",
    "okx: spot conditional stop triggered on last price (slTriggerPxType last); SWAP stops on mark",
    "coinbase: limit IOC is order_configuration.sor_limit_ioc (no limit_limit_ioc key is documented); stop is stop_limit_stop_limit_gtc "
    "with STOP_DIRECTION_STOP_DOWN and a limit 10 % under the trigger (spot has no stop-market)",
    "coinbase: GET /orders/historical/batch filtered by product_ids lists every status newest first; the cloid is matched on "
    "client_order_id across at most COINBASE_LOOKUP_MAX_PAGES pages, after which absence is UNKNOWN, never assumed",
    "coinbase: success=false with UNKNOWN_FAILURE_REASON is read as outcome unknown; a 401 may be a clock or a key fault (the clock read "
    "is dropped either way)",
    "coinbase: accounts' available_balance + hold in USD/USDC count as equity and hold as margin in use; other assets count only with "
    "an injected usd price",
    "coinbase: list answers carry has_next (bool) and a non-empty cursor while has_next is true; any other shape is read as malformed",
    "coinbase: an order's filled_size is always present once it is past PENDING; a final order without it is read as malformed",
)

_BINANCE_UNKNOWN = frozenset({"-1006", "-1007"})        # "execution status unknown"
_BINANCE_NOT_FOUND = frozenset({"-2013"})              # "Order does not exist."
_BYBIT_UNKNOWN = frozenset({"10000", "10016"})
_BYBIT_CLOCK = frozenset({"10002"})
_OKX_UNKNOWN = frozenset({"50001", "50004", "50013", "50026"})
_OKX_CLOCK = frozenset({"50102", "50112"})
_OKX_NOT_FOUND = frozenset({"51603"})
_FINAL = frozenset({"filled", "rejected", "canceled", "expired"})
_SECRET_TEXT = re.compile(r"[\x21-\x7e]{8,512}")


class MissingCredentials(TransportError):
    """The environment does not hold this venue's credentials. The message names the variables, never a value."""


# ------------------------------------------------------------------------------------------------ credentials (env only)
class CexCredentials:
    """One venue's API credentials. Immutable, never printed (repr and str show ***), never pickled."""
    __slots__ = ("venue", "_api_key", "_api_secret", "_passphrase")

    def __init__(self, venue: str, api_key: str, api_secret: str, passphrase: Optional[str] = None):
        if venue not in CRED_ENV:
            raise ValueError(f"unknown venue {str(venue)[:20]!r}")
        need_pp = CRED_ENV[venue][2] is not None
        for name, v in (("api_key", api_key), ("api_secret", api_secret)) + ((("passphrase", passphrase),) if need_pp else ()):
            if not isinstance(v, str) or not _SECRET_TEXT.fullmatch(v):
                raise ValueError(f"{venue} {name} is not 8-512 printable characters without spaces")
        if not need_pp and passphrase is not None:
            raise ValueError(f"{venue} takes no passphrase")
        for k, v in (("venue", venue), ("_api_key", api_key), ("_api_secret", api_secret), ("_passphrase", passphrase)):
            object.__setattr__(self, k, v)

    def __setattr__(self, k: str, v: Any) -> None:
        raise AttributeError("credentials are immutable")

    def __delattr__(self, k: str) -> None:
        raise AttributeError("credentials are immutable")

    def __repr__(self) -> str:
        return f"CexCredentials(venue={self.venue!r}, api_key='***', api_secret='***'" + (", passphrase='***')" if self._passphrase else ")")

    __str__ = __repr__

    def __reduce__(self) -> Any:
        raise TypeError("credentials are not serialised")

    def secret_values(self) -> Tuple[str, ...]:
        return tuple(v for v in (self._api_key, self._api_secret, self._passphrase) if v)


def read_creds_from_env(venue: str, env: Optional[Mapping[str, str]] = None) -> CexCredentials:
    """The venue's credentials from the environment (os.environ, or `env`). Never reads a file. Missing -> MissingCredentials naming the
    variables; malformed -> ValueError naming the field; no value is ever in a message."""
    if venue not in CRED_ENV:
        raise ValueError(f"unknown venue {str(venue)[:20]!r}")
    src = os.environ if env is None else env
    names = CRED_ENV[venue]
    missing = [n for n in names if n and not src.get(n)]
    if missing:
        raise MissingCredentials(f"{venue}: {', '.join(missing)} not set in the environment")
    return CexCredentials(venue, src[names[0]], src[names[1]], src[names[2]] if names[2] else None)


# ------------------------------------------------------------------------------------------------ signing (pure)
def binance_sign(secret: str, query: str) -> str:
    """Binance SIGNED endpoints: hex HMAC-SHA256 of the query string exactly as sent (spot and USD-M alike)."""
    return hmac.new(secret.encode("utf-8"), query.encode("utf-8"), hashlib.sha256).hexdigest()


# urllib.parse's always-safe set (quote_plus leaves these unchanged) plus the '=' / '&' joiners urlencode itself inserts.
_PLAIN_QUERY_CHARS = re.compile(r"[A-Za-z0-9_.~=&-]*").fullmatch


def _plain_query(pairs: List[Any]) -> Optional[str]:
    """urlencode(pairs) for the common case, without quote_plus: every pair an exact 2-tuple of exact str whose characters quote_plus
    leaves unchanged. None for anything else (then the caller runs urlencode itself). Runs no user code (exact builtins only)."""
    for pair in pairs:
        if type(pair) is not tuple or len(pair) != 2 or type(pair[0]) is not str or type(pair[1]) is not str:
            return None
    q = "&".join(map("=".join, pairs))
    n = len(pairs)
    # only the n '=' and n-1 '&' joiners may be '=' / '&'; one inside a key or value must be percent-encoded, so fall back
    if _PLAIN_QUERY_CHARS(q) is None or q.count("=") != n or q.count("&") != n - 1:
        return None
    return q


def binance_signed_query(params: Sequence[Tuple[str, str]], secret: str, timestamp_ms: int, recv_window_ms: int = RECV_WINDOW_MS) -> str:
    """params + recvWindow + timestamp, url-encoded in that order, then &signature= its HMAC.

    W61 B12 / P13: pairs that need no quoting are joined directly (same bytes as urlencode); anything else goes through urlencode."""
    pairs = list(params) + [("recvWindow", str(recv_window_ms)), ("timestamp", str(timestamp_ms))]
    q = _plain_query(pairs)
    if q is None:
        q = urlencode(pairs)
    return f"{q}&signature={binance_sign(secret, q)}"


def bybit_v5_sign(secret: str, timestamp_ms: int, api_key: str, recv_window_ms: int, payload: str) -> str:
    """Bybit V5: hex HMAC-SHA256 of timestamp + api_key + recv_window + payload (the query string of a GET, the JSON body of a POST)."""
    msg = f"{timestamp_ms}{api_key}{recv_window_ms}{payload}"
    return hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()


def okx_iso_timestamp(ms: int) -> str:
    """OKX's OK-ACCESS-TIMESTAMP: ISO 8601 UTC with milliseconds, e.g. 2026-11-30T00:00:00.000Z. Integer arithmetic only."""
    if type(ms) is not int or ms < 0:
        raise ValueError("timestamp must be a non-negative int of ms")
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(ms // 1000)) + f".{ms % 1000:03d}Z"


def okx_v5_sign(secret: str, iso_timestamp: str, method: str, request_path: str, body: str = "") -> str:
    """OKX V5: base64 HMAC-SHA256 of timestamp + METHOD + request path (with its query) + body."""
    msg = f"{iso_timestamp}{method.upper()}{request_path}{body}"
    return base64.b64encode(hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()).decode("ascii")


# ------------------------------------------------------------------------------------------------ instruments and rounding
def round_to_step(x: Decimal, step: Decimal, rounding: str) -> Decimal:
    """x as a whole number of steps, exactly."""
    with localcontext(EXACT):
        return (x / step).to_integral_value(rounding=rounding) * step


def cex_round_qty(qty: Any, step: Decimal) -> Decimal:
    """qty cut DOWN to the step (Binance stepSize, Bybit qtyStep, OKX lotSz): risk never rounds up. May be 0."""
    return round_to_step(pos_dec(qty, "qty"), step, ROUND_DOWN)


def cex_round_price(px: Any, tick: Decimal, side: str, *, aggressive: bool = False) -> Decimal:
    """px on the tick, passively for `side` (a buy rounds down, a sell up; for a stop's trigger that is nearer the price, the tighter
    stop) unless aggressive. Raises ValueError when nothing above zero is left."""
    if side not in (BUY, SELL):
        raise ValueError(f"side must be 'buy' or 'sell', not {side!r}")
    down = (side == BUY) != aggressive
    out = round_to_step(pos_dec(px, "price"), tick, ROUND_FLOOR if down else ROUND_CEILING)
    if out <= 0:
        raise ValueError("price rounds to nothing on the tick")
    return out


def okx_contracts(qty_base: Any, ct_val: Decimal, lot_sz: Decimal, min_sz: Decimal, *, check_min: bool = True) -> Decimal:
    """OKX SWAP size: contracts = floor(qty_base / ctVal / lotSz) * lotSz. Below minSz (an opening) -> PreSendRefusal; zero always."""
    with localcontext(EXACT):
        c = round_to_step(pos_dec(qty_base, "qty") / pos_dec(ct_val, "ctVal"), pos_dec(lot_sz, "lotSz"), ROUND_DOWN)
    if c <= 0 or (check_min and c < min_sz):
        raise PreSendRefusal(f"BELOW_MIN_SZ:{wire(c)}<{wire(min_sz)} contracts")
    return c


def okx_base_from_contracts(contracts: Decimal, ct_val: Decimal) -> Decimal:
    with localcontext(EXACT):
        return contracts * ct_val


@dataclass(frozen=True)
class CexInstrument:
    """One market as the venue's exchangeInfo / instruments-info / instruments answer states it. step_size and min_qty are in the
    venue's own size unit: base for Binance, Bybit and all spot, CONTRACTS for an OKX SWAP (lotSz, minSz), which also needs ct_val
    (base per contract, a linear swap's ctVal). venue_symbol is the venue's id when it differs from the rail's symbol."""
    venue: str
    symbol: str
    market_type: str
    tick_size: Decimal
    step_size: Decimal
    min_qty: Decimal
    min_notional: Decimal = Decimal(0)
    ct_val: Optional[Decimal] = None
    venue_symbol: str = ""

    def __post_init__(self) -> None:
        bad = [k for k, ok in (
            ("venue", self.venue in INSTRUMENT_VENUES), ("market_type", self.market_type in (PERP, SPOT)),
            ("symbol", isinstance(self.symbol, str) and bool(re.fullmatch(r"[A-Z0-9]{1,20}(?:[-_/][A-Z0-9]{1,20}){0,3}", self.symbol))),
            ("tick_size", _pos_d(self.tick_size)), ("step_size", _pos_d(self.step_size)),
            ("min_qty", _nonneg_d(self.min_qty)), ("min_notional", _nonneg_d(self.min_notional)),
            ("ct_val", (_pos_d(self.ct_val)) if (self.venue == "okx" and self.market_type == PERP) else self.ct_val is None),
            ("venue_symbol", isinstance(self.venue_symbol, str) and len(self.venue_symbol) <= 40),
        ) if not ok]
        if bad:
            raise ValueError(f"instrument {str(self.symbol)[:40]!r}: malformed {', '.join(bad)}")
        if not self.venue_symbol:
            object.__setattr__(self, "venue_symbol", self.symbol)


def _pos_d(v: Any) -> bool:
    return isinstance(v, Decimal) and v.is_finite() and v > 0


def _nonneg_d(v: Any) -> bool:
    return isinstance(v, Decimal) and v.is_finite() and v >= 0


@dataclass(frozen=True)
class PreparedOrder:
    """An order checked and rounded for its venue. qty is in the venue's unit (contracts for an OKX SWAP), qty_base in base."""
    inst: CexInstrument
    cloid: str
    side: str
    qty: Decimal
    qty_base: Decimal
    price: Optional[Decimal]
    trigger: Optional[Decimal]
    tif: str
    reduce_only: bool
    is_stop: bool


# ------------------------------------------------------------------------------------------------ the shared engine
class CexSignedTransport(WireGate):
    """What Binance, Bybit and OKX share: the rail's protocol (lookup_order_by_cloid, submit, cancel_by_cloid, place_stop_trigger,
    fetch_margin_snapshot), the two locks, the clock read and the settle loop. A subclass supplies the venue's requests."""
    ARMED_ENV = CEX_ARMED_ENV
    VENUE = ""
    HOSTS: FrozenSet[str] = frozenset()

    def __init__(self, instruments: Iterable[CexInstrument], *, creds: Optional[CexCredentials] = None,
                 http_request: Optional[HttpRequest] = None, allow_network: bool = False, armed: Optional[bool] = None,
                 env: Optional[Mapping[str, str]] = None, clock_ms: Optional[Callable[[], int]] = None,
                 recv_window_ms: int = RECV_WINDOW_MS, max_clock_skew_ms: int = MAX_CLOCK_SKEW_MS,
                 time_sync_max_age_ms: int = TIME_SYNC_MAX_AGE_MS, require_time_sync: bool = True,
                 settle_lookups: int = SETTLE_LOOKUPS, settle_wait_ms: int = SETTLE_WAIT_MS,
                 sleep_ms: Optional[Callable[[int], None]] = None):
        self._init_gate(allow_network=allow_network, armed=armed, env=env, http=http_request)
        if creds is not None and (not isinstance(creds, CexCredentials) or creds.venue != self.VENUE):
            raise ValueError(f"creds must be this venue's CexCredentials ({self.VENUE})")
        for name, v, lo, hi in (("recv_window_ms", recv_window_ms, 1, 60_000), ("max_clock_skew_ms", max_clock_skew_ms, 1, 5_000),
                                ("time_sync_max_age_ms", time_sync_max_age_ms, 1_000, 3_600_000), ("settle_lookups", settle_lookups, 0, 10),
                                ("settle_wait_ms", settle_wait_ms, 0, 5_000)):
            if type(v) is not int or not lo <= v <= hi:
                raise ValueError(f"{name} must be an int from {lo} to {hi}")
        if not isinstance(require_time_sync, bool):
            raise ValueError("require_time_sync must be True or False")
        rows = list(instruments)
        self.instruments: Dict[Tuple[str, str], CexInstrument] = {}
        for i in rows:
            if not isinstance(i, CexInstrument) or i.venue != self.VENUE:
                raise ValueError(f"instruments must be {self.VENUE} CexInstrument rows")
            if (i.symbol, i.market_type) in self.instruments:
                raise ValueError(f"{i.symbol} {i.market_type} appears twice")
            self.instruments[(i.symbol, i.market_type)] = i
        self._creds = creds
        self.clock_ms: Callable[[], int] = clock_ms or (lambda: time.time_ns() // 1_000_000)
        self.recv_window_ms, self.max_clock_skew_ms, self.time_sync_max_age_ms = recv_window_ms, max_clock_skew_ms, time_sync_max_age_ms
        self.require_time_sync = require_time_sync
        self.settle_lookups, self.settle_wait_ms = settle_lookups, settle_wait_ms
        self._sleep: Callable[[int], None] = sleep_ms or (lambda ms: time.sleep(ms / 1000))
        self._lock = threading.Lock()
        self._clock: Dict[str, Tuple[int, int]] = {}               # clock key -> (read at, skew ms)
        self._last_skew: Dict[str, int] = {}                       # clock key -> last measured (venue - pc) ms
        self._clock_ctx = threading.local()                        # per-thread fallback offset for reduce/stop/cancel/lookup
        self._cloids: Dict[str, Tuple[str, str, bool]] = {}        # cloid -> (symbol, market type, is a stop)
        self._canceled_cloids: Set[str] = set()                    # cloids canceled by this process (post-cancel lookup fallback)

    def __repr__(self) -> str:
        return (f"{type(self).__name__}(venue={self.VENUE!r}, instruments={len(self.instruments)}, wired={self.wired}, "
                f"armed={self.owner_armed}, creds={'***' if self._creds else 'none'})")

    __str__ = __repr__

    # ------------------------------------------------------------------ helpers
    def _secrets(self) -> Tuple[str, ...]:
        return self._creds.secret_values() if self._creds else ()

    def _need_creds(self) -> CexCredentials:
        if self._creds is None:
            raise PreSendRefusal("NO_CREDENTIALS: pass read_creds_from_env(venue)")
        return self._creds

    def _venue_ok(self, venue: Any) -> None:
        if venue != self.VENUE:
            raise PreSendRefusal(f"WRONG_VENUE:{str(venue)[:20]}")

    def cloid_ok(self, cloid: Any) -> str:
        """The rail's "ax" + 30 hex id, within this venue's own limit (<= 36 Binance/Bybit, <= 32 alphanumerics OKX)."""
        pat, limit = CLOID_RULES[self.VENUE]
        if not isinstance(cloid, str) or not ROUTER_CLOID.fullmatch(cloid) or len(cloid) > limit or not pat.fullmatch(cloid):
            raise PreSendRefusal("BAD_CLOID: the rail's ids are 'ax' + 30 hex")
        return cloid

    def instrument(self, symbol: Any, market_type: Any) -> CexInstrument:
        inst = self.instruments.get((symbol, market_type)) if isinstance(symbol, str) and isinstance(market_type, str) else None
        if inst is None:
            raise PreSendRefusal(f"UNKNOWN_INSTRUMENT:{str(symbol)[:40]}/{str(market_type)[:8]}")
        return inst

    def register_stop_cloid(self, symbol: str, cloid: str, market_type: str = PERP) -> None:
        """For reconcile after a restart: this cloid is a stop on (symbol, market_type), so lookups and cancels ask the stop endpoint."""
        self.instrument(symbol, market_type)
        with self._lock:
            self._cloids[self.cloid_ok(cloid)] = (symbol, market_type, True)

    def _stop_uses_separate_endpoint(self, inst: CexInstrument) -> bool:
        """True where a stop is NOT found by the plain order lookup (a separate algo endpoint or a filter): Binance USD-M, OKX perp and
        spot, Bybit spot. A cloid this process did not send is then asked there too, so a stop placed before a restart is never missed."""
        return False

    def _candidates(self, symbol: Any, cloid: str) -> List[Tuple[CexInstrument, bool]]:
        """(instrument, ask the stop endpoint) pairs to ask about cloid: the one it was sent on when this process sent it, otherwise
        every market listed under the symbol (perp first), plain order endpoint first, then the stop endpoint where it is separate."""
        with self._lock:
            known = self._cloids.get(cloid)
        if known is not None and known[0] == symbol:
            return [(self.instrument(known[0], known[1]), known[2])]
        out: List[Tuple[CexInstrument, bool]] = []
        for (s, mt), i in sorted(self.instruments.items(), key=lambda kv: kv[0][1] != PERP):
            if s == symbol:
                out.append((i, False))
                if self._stop_uses_separate_endpoint(i):
                    out.append((i, True))
        if not out:
            raise PreSendRefusal(f"UNKNOWN_INSTRUMENT:{str(symbol)[:40]}")
        return out

    def _http(self, method: str, url: str, headers: Mapping[str, str], body: Optional[str]) -> Tuple[int, str]:
        http = self._require_wire()
        try:
            status, text = http_answer(http(method, url, dict(headers), body))
        except TransportError:
            raise
        except Exception as e:                       # requests/urllib raise many types: the outcome is not known
            raise VenueUnknownError(scrub(f"{self.VENUE}: {type(e).__name__}", self._secrets())) from None
        if outcome_unknown_status(status):
            raise VenueUnknownError(f"{self.VENUE}: HTTP {status}")
        return status, text

    def _parse(self, text: Any) -> Any:
        return parse_venue_json(text, self._secrets())

    def _refusal(self, path: str, status: int, code: Any, msg: Any) -> VenueHttpError:
        sec = self._secrets()
        c = scrub(str(code), sec)[:24]
        return VenueHttpError(f"{self.VENUE} {path}: HTTP {status} code {c}: {scrub(str(msg), sec)[:120]}", status, c)

    # ------------------------------------------------------------------ clock
    def _clock_key(self, market_type: str) -> str:
        return ""

    def sync_server_time(self, market_type: str = PERP) -> int:
        """One read of the venue's public time. Returns the skew (venue - this PC, ms, against the read's midpoint) and raises
        ClockSkewError when it, or the read's round trip, is too large. Never used to correct a timestamp: only to refuse one."""
        key = self._clock_key(market_type)
        try:
            t0 = int(self.clock_ms())
            server = self._server_time_ms(market_type)
            t1 = int(self.clock_ms())
            rtt, skew = t1 - t0, server - (t0 + t1) // 2
            if 0 <= rtt <= self.recv_window_ms:
                with self._lock:
                    if abs(skew) <= MAX_FALLBACK_SKEW_MS:
                        self._last_skew[key] = skew
                    else:
                        self._last_skew.pop(key, None)
            if rtt < 0 or rtt > self.recv_window_ms or abs(skew) + (rtt + 1) // 2 > self.max_clock_skew_ms:
                raise ClockSkewError(f"CLOCK_SKEW:{skew}ms, round trip {rtt}ms (max skew {self.max_clock_skew_ms}ms "
                                     f"including half the round trip, max round trip {self.recv_window_ms}ms)")
        except BaseException:
            with self._lock:                         # a failed read leaves no read: the one before it proves nothing now
                self._clock.pop(key, None)
            raise
        with self._lock:
            self._clock[key] = (t1, skew)
        return skew

    def _fresh(self, read: Tuple[int, int]) -> bool:
        """A read taken 0..time_sync_max_age_ms ago on this PC's clock: a clock stepped back (NTP) makes it stale, never fresher."""
        return 0 <= int(self.clock_ms()) - read[0] <= self.time_sync_max_age_ms

    def _fallback_offset(self, key: str) -> int:
        with self._lock:
            off = self._last_skew.get(key, 0)
        return off if abs(off) <= MAX_FALLBACK_SKEW_MS else 0

    def _ensure_clock(self, market_type: str, *, allow_fallback: bool = False) -> Optional[int]:
        key = self._clock_key(market_type)
        with self._lock:
            read = self._clock.get(key)
        if read is None or not self._fresh(read) or abs(read[1]) > self.max_clock_skew_ms:
            if self.require_time_sync:                   # a bad or stale read is read again, so a clock put right is seen at once
                try:
                    self.sync_server_time(market_type)
                    return None
                except DisarmedHttpBlocked:
                    raise
                except TransportError:
                    if not allow_fallback:
                        raise
                    return self._fallback_offset(key)
        try:
            self._assert_clock(market_type)
        except ClockSkewError:
            if not allow_fallback:
                raise
            return self._fallback_offset(key)
        return None

    @contextmanager
    def _clock_fallback(self, market_type: str, offset_ms: Optional[int]) -> Iterator[None]:
        if offset_ms is None:
            yield
            return
        prev = getattr(self._clock_ctx, "fallback", None)
        self._clock_ctx.fallback = (self._clock_key(market_type), offset_ms)
        try:
            yield
        finally:
            self._clock_ctx.fallback = prev

    def _signing_ts_ms(self, market_type: str) -> int:
        fb = getattr(self._clock_ctx, "fallback", None)
        if fb is not None and fb[0] == self._clock_key(market_type):
            return max(0, int(self.clock_ms()) + fb[1])
        self._assert_clock(market_type)
        return int(self.clock_ms())

    def _assert_clock(self, market_type: str) -> None:
        with self._lock:
            read = self._clock.get(self._clock_key(market_type))
        if read is not None and not self._fresh(read):
            if self.require_time_sync:
                raise ClockSkewError("CLOCK_READ_STALE")
            read = None                                  # opted out of syncs: a stale read is not used as proof either way
        if read is None:
            if self.require_time_sync:
                raise ClockSkewError("CLOCK_NOT_READ: no venue time read yet")
            return
        if abs(read[1]) > self.max_clock_skew_ms:
            raise ClockSkewError(f"CLOCK_SKEW:{read[1]}ms")

    def _drop_clock(self, market_type: str) -> None:
        key = self._clock_key(market_type)
        with self._lock:
            self._clock.pop(key, None)
            self._last_skew.pop(key, None)

    # ------------------------------------------------------------------ checks and rounding
    def prepare(self, order: Mapping[str, Any]) -> PreparedOrder:
        """The order checked and rounded for this venue, or PreSendRefusal. No network."""
        try:
            kind = order.get("kind", "order")
            if kind not in ("order", "stop_loss"):
                raise PreSendRefusal(f"UNKNOWN_KIND:{str(kind)[:20]}")
            self._venue_ok(order.get("venue", self.VENUE))
            is_stop = kind == "stop_loss"
            cloid = self.cloid_ok(order.get("cloid"))
            side = order.get("side")
            if side not in (BUY, SELL):
                raise PreSendRefusal("BAD_SIDE")
            inst = self.instrument(order.get("symbol"), order.get("market_type", PERP))
            reduce_only = order.get("reduce_only", False)
            if not isinstance(reduce_only, bool):
                raise PreSendRefusal("BAD_REDUCE_ONLY")
            if is_stop and (reduce_only is not True or order.get("tpsl", "sl") != "sl" or order.get("is_market", True) is not True):
                raise PreSendRefusal("STOP_MUST_BE_REDUCE_ONLY_SL_MARKET")
            if inst.market_type == SPOT and (side != SELL if (reduce_only or is_stop) else side != BUY):
                raise PreSendRefusal("SPOT_OPENS_BUY_AND_REDUCES_SELL")
            qty = self._venue_qty(inst, pos_dec(order.get("qty"), "qty"), check_min=not reduce_only)
            if qty <= 0:
                raise PreSendRefusal("SIZE_BELOW_STEP")
            if not reduce_only and qty < inst.min_qty:
                raise PreSendRefusal(f"BELOW_MIN_QTY:{wire(inst.min_qty)}")
            qty_base = okx_base_from_contracts(qty, inst.ct_val) if inst.ct_val is not None else qty
            price = trigger = None
            tif = "Ioc"
            if is_stop:
                trigger = cex_round_price(order.get("trigger"), inst.tick_size, side)
            else:
                tif = order.get("tif", "Ioc")
                if tif not in ("Ioc", "Alo") or (tif == "Alo" and reduce_only):
                    raise PreSendRefusal(f"BAD_TIF:{str(tif)[:8]}")
                price = cex_round_price(order.get("price"), inst.tick_size, side)
                if not reduce_only and inst.min_notional > 0:
                    with localcontext(EXACT):
                        if qty_base * price < inst.min_notional:
                            raise PreSendRefusal(f"BELOW_MIN_NOTIONAL:{wire(inst.min_notional)}")
        except ValueError as e:
            raise PreSendRefusal(f"BAD_ORDER:{e}") from None
        return PreparedOrder(inst, cloid, side, qty, qty_base, price, trigger, tif, reduce_only, is_stop)

    def _venue_qty(self, inst: CexInstrument, qty: Decimal, *, check_min: bool) -> Decimal:
        return cex_round_qty(qty, inst.step_size)

    # ------------------------------------------------------------------ the rail's protocol
    def lookup_order_by_cloid(self, venue: str, symbol: str, cloid: str) -> Optional[Mapping[str, Any]]:
        """{"status", "filled_qty" (base)} for an order the venue knows under cloid; None when it does not; raises when it cannot be asked."""
        self._venue_ok(venue)
        self._require_wire()
        self._need_creds()
        c = self.cloid_ok(cloid)
        with self._lock:
            allow_fb = c in self._cloids or c in self._canceled_cloids
        for inst, is_stop in self._candidates(symbol, c):
            clock_offset = self._ensure_clock(inst.market_type, allow_fallback=allow_fb)
            with self._clock_fallback(inst.market_type, clock_offset):
                ans = self._lookup_one(inst, c, is_stop)
            if ans is not None:
                return ans
        return None

    def submit(self, order: Mapping[str, Any]) -> Mapping[str, Any]:
        """One order or stop, sent once (module docstring for every answer)."""
        if not isinstance(order, Mapping):
            return refused_answer("BAD_ORDER:not a mapping", sent=False)
        try:
            self._require_wire()
            p = self.prepare(order)
            self._require_opening_armed(p.reduce_only)
            self._need_creds()
        except (DisarmedHttpBlocked, PreSendRefusal) as e:
            return refused_answer(f"{type(e).__name__}:{e}", sent=False)
        try:
            clock_offset = self._ensure_clock(p.inst.market_type, allow_fallback=p.reduce_only)
        except TransportError as e:                  # the time read failed or is out of bounds: the order was never sent
            return refused_answer(f"CLOCK_UNVERIFIED:{type(e).__name__}", sent=False)
        with self._lock:
            self._cloids[p.cloid] = (p.inst.symbol, p.inst.market_type, p.is_stop)
        with self._clock_fallback(p.inst.market_type, clock_offset):
            try:
                first = self._create(p)
            except (DisarmedHttpBlocked, PreSendRefusal, ClockSkewError) as e:
                return refused_answer(f"{type(e).__name__}:{e}", sent=False)
            except VenueHttpError as e:
                return refused_answer(f"VENUE_REFUSED:{e.code or e.http_status}", sent=True)
            except MalformedVenueResponse as e:          # it went: an answer that cannot be read establishes nothing
                raise VenueUnknownError(str(e)) from None
            if first is not None and self._settled(first, p):
                return {**first, "sent": True}
            return self._settle(p)

    def place_stop_trigger(self, order: Mapping[str, Any]) -> Mapping[str, Any]:
        if not isinstance(order, Mapping) or order.get("kind", "stop_loss") != "stop_loss":
            return refused_answer("BAD_ORDER:not a stop_loss", sent=False)
        return self.submit({**order, "kind": "stop_loss"})

    def cancel_by_cloid(self, venue: str, symbol: str, cloid: str) -> Mapping[str, Any]:
        """Cancels by cloid; never held by arming. The rail reads the order back after it, so this answer is only a note."""
        self._venue_ok(venue)
        self._require_wire()
        self._need_creds()
        c = self.cloid_ok(cloid)
        candidates = self._candidates(symbol, c)
        with self._lock:
            self._canceled_cloids.add(c)
        out: Dict[str, Any] = {"status": "rejected", "reason": "NOT_FOUND"}
        for inst, is_stop in candidates:
            clock_offset = self._ensure_clock(inst.market_type, allow_fallback=True)
            with self._clock_fallback(inst.market_type, clock_offset):
                try:
                    self._cancel_one(inst, c, is_stop)
                    return {"status": "canceled"}
                except VenueHttpError as e:
                    out = {"status": "rejected", "reason": f"VENUE_REFUSED:{e.code or e.http_status}"}
        return out

    def fetch_margin_snapshot(self) -> VenueMarginSnapshot:
        self._require_wire()
        self._need_creds()
        self._ensure_clock(PERP)
        eq, used, detail = self._margin()
        if eq <= 0:
            raise MalformedVenueResponse(f"{self.VENUE}: equity is not above zero")
        return VenueMarginSnapshot(self.VENUE, eq, used, int(self.clock_ms()), detail)

    # ------------------------------------------------------------------ settle
    @staticmethod
    def _settled(ans: Mapping[str, Any], p: PreparedOrder) -> bool:
        st = ans.get("status")
        return st in _FINAL or (st in ("open", "partially_filled") and (p.is_stop or p.tif == "Alo"))

    def _settle(self, p: PreparedOrder) -> Dict[str, Any]:
        for i in range(self.settle_lookups):
            if i:
                self._sleep(self.settle_wait_ms)
            try:
                ans = self._lookup_one(p.inst, p.cloid, p.is_stop)
            except TransportError:
                ans = None
            if ans is not None and self._settled(ans, p):
                return {**ans, "sent": True}
        return {"status": "accepted", "filled_qty": None, "sent": True}

    # ------------------------------------------------------------------ venue hooks
    def _server_time_ms(self, market_type: str) -> int:
        raise NotImplementedError

    def _create(self, p: PreparedOrder) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def _lookup_one(self, inst: CexInstrument, cloid: str, is_stop: bool) -> Optional[Dict[str, Any]]:
        raise NotImplementedError

    def _cancel_one(self, inst: CexInstrument, cloid: str, is_stop: bool) -> None:
        raise NotImplementedError

    def _margin(self) -> Tuple[Decimal, Decimal, Tuple[Tuple[str, str], ...]]:
        raise NotImplementedError


def _int_ms(v: Any, name: str) -> int:
    if type(v) is int and 0 < v < 10 ** 14:
        return v
    if isinstance(v, str) and v.isdigit() and 0 < len(v) <= 14:
        return int(v)
    raise MalformedVenueResponse(f"{name} is not a time in ms")


def _fill(x: Any, name: str) -> Decimal:
    try:
        return nonneg_dec(x, name)
    except ValueError as e:
        raise MalformedVenueResponse(str(e)) from None


def _answer(status: str, filled: Optional[Decimal], venue_status: Any) -> Dict[str, Any]:
    if status == "open" and filled is not None and filled > 0:
        status = "partially_filled"
    return {"status": status, "filled_qty": None if filled is None or (status == "open" and filled == 0) else wire(filled),
            "venue_status": str(venue_status)[:40]}


# ------------------------------------------------------------------------------------------------ Binance (USD-M perps and spot)
_BINANCE_STATES = {"NEW": "open", "PARTIALLY_FILLED": "partially_filled", "FILLED": "filled", "CANCELED": "canceled",
                   "EXPIRED": "expired", "EXPIRED_IN_MATCH": "expired", "REJECTED": "rejected"}
_BINANCE_ALGO_STATES = {"NEW": "open", "WORKING": "open", "TRIGGERING": "open", "TRIGGERED": "filled", "FINISHED": "filled",
                        "CANCELED": "canceled", "CANCELLED": "canceled", "EXPIRED": "canceled", "REJECTED": "rejected",
                        "FAILED": "rejected"}
_BINANCE_ALGO_DEAD = frozenset({"CANCELED", "CANCELLED", "EXPIRED", "REJECTED", "FAILED"})


def binance_order_answer(d: Any) -> Dict[str, Any]:
    if not isinstance(d, Mapping) or not isinstance(d.get("status"), str):
        raise MalformedVenueResponse("binance order answer has no status")
    return _answer(_BINANCE_STATES.get(d["status"], "unknown"), _fill(d.get("executedQty"), "executedQty"), d["status"])


def binance_algo_answer(d: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(d, Mapping):
        raise MalformedVenueResponse("binance algo answer is not an object")
    st = d.get("algoStatus")
    if not isinstance(st, str):
        return None
    return _answer(_BINANCE_ALGO_STATES.get(st, "unknown"), Decimal(0) if st in _BINANCE_ALGO_DEAD else None, st)


class BinanceSignedTransport(CexSignedTransport):
    """Binance USD-M perps (fapi) and spot (api). One-way position mode is assumed for reduceOnly (a hedge-mode account refuses it)."""
    VENUE = "binance"
    HOSTS = BINANCE_HOSTS

    def __init__(self, instruments: Iterable[CexInstrument], *, perp_base_url: str = BINANCE_PERP_URL,
                 spot_base_url: str = BINANCE_SPOT_URL, **kw: Any):
        self.perp_base = check_base_url(perp_base_url, BINANCE_PERP_HOSTS)
        self.spot_base = check_base_url(spot_base_url, BINANCE_SPOT_HOSTS)
        if (self.perp_base[8:] in BINANCE_MAINNET_HOSTS) != (self.spot_base[8:] in BINANCE_MAINNET_HOSTS):
            raise ValueError("binance perp and spot base URLs must both be mainnet or both be testnet")
        super().__init__(instruments, **kw)

    def _stop_uses_separate_endpoint(self, inst: CexInstrument) -> bool:
        return inst.market_type == PERP              # USD-M stops live on the Algo Service; spot STOP_LOSS on the plain endpoint

    def _clock_key(self, market_type: str) -> str:
        return self.perp_base if market_type == PERP else self.spot_base

    def _call(self, market_type: str, method: str, path: str, params: Sequence[Tuple[str, str]], *, signed: bool = True) -> Any:
        base = self._clock_key(market_type)
        headers: Dict[str, str] = {}
        if signed:
            creds = self._need_creds()
            query = binance_signed_query(params, creds._api_secret, self._signing_ts_ms(market_type), self.recv_window_ms)
            headers["X-MBX-APIKEY"] = creds._api_key
        else:
            query = urlencode(list(params))
        status, text = self._http(method, f"{base}{path}" + (f"?{query}" if query else ""), headers, None)
        if status < 400:
            return self._parse(text)
        try:
            err = self._parse(text)
        except MalformedVenueResponse:
            err = {}
        code = str(err.get("code", "")) if isinstance(err, Mapping) else ""
        if code in _BINANCE_UNKNOWN:
            raise VenueUnknownError(f"binance {path}: code {code}, execution status unknown")
        if code == "-1021":
            self._drop_clock(market_type)
        raise self._refusal(path, status, code, err.get("msg", "") if isinstance(err, Mapping) else "")

    def _server_time_ms(self, market_type: str) -> int:
        d = self._call(market_type, "GET", "/fapi/v1/time" if market_type == PERP else "/api/v3/time", (), signed=False)
        return _int_ms(d.get("serverTime") if isinstance(d, Mapping) else None, "serverTime")

    def _create(self, p: PreparedOrder) -> Optional[Dict[str, Any]]:
        i, side = p.inst, p.side.upper()
        if p.is_stop and i.market_type == PERP:
            d = self._call(PERP, "POST", "/fapi/v1/algoOrder", [
                ("algoType", "CONDITIONAL"), ("symbol", i.venue_symbol), ("side", side), ("type", "STOP_MARKET"),
                ("quantity", wire(p.qty)), ("triggerPrice", wire(p.trigger)), ("reduceOnly", "true"), ("workingType", "MARK_PRICE"),
                ("clientAlgoId", p.cloid)])
            return binance_algo_answer(d)
        if p.is_stop:
            params = [("symbol", i.venue_symbol), ("side", side), ("type", "STOP_LOSS"), ("quantity", wire(p.qty)),
                      ("stopPrice", wire(p.trigger)), ("newClientOrderId", p.cloid), ("newOrderRespType", "RESULT")]
        elif i.market_type == PERP:
            params = [("symbol", i.venue_symbol), ("side", side), ("type", "LIMIT"), ("timeInForce", "GTX" if p.tif == "Alo" else "IOC"),
                      ("quantity", wire(p.qty)), ("price", wire(p.price))] + ([("reduceOnly", "true")] if p.reduce_only else []) + [
                      ("newClientOrderId", p.cloid), ("newOrderRespType", "RESULT")]
        else:
            params = [("symbol", i.venue_symbol), ("side", side)] + (
                [("type", "LIMIT_MAKER")] if p.tif == "Alo" else [("type", "LIMIT"), ("timeInForce", "IOC")]) + [
                ("quantity", wire(p.qty)), ("price", wire(p.price)), ("newClientOrderId", p.cloid), ("newOrderRespType", "RESULT")]
        d = self._call(i.market_type, "POST", "/fapi/v1/order" if i.market_type == PERP else "/api/v3/order", params)
        return binance_order_answer(d)

    def _lookup_one(self, inst: CexInstrument, cloid: str, is_stop: bool) -> Optional[Dict[str, Any]]:
        try:
            if is_stop and inst.market_type == PERP:
                return binance_algo_answer(self._call(PERP, "GET", "/fapi/v1/algoOrder", [("clientAlgoId", cloid)])) or None
            path = "/fapi/v1/order" if inst.market_type == PERP else "/api/v3/order"
            return binance_order_answer(self._call(inst.market_type, "GET", path,
                                                   [("symbol", inst.venue_symbol), ("origClientOrderId", cloid)]))
        except VenueHttpError as e:
            if e.code in _BINANCE_NOT_FOUND or (is_stop and "not exist" in str(e).lower()):
                return None
            raise

    def _cancel_one(self, inst: CexInstrument, cloid: str, is_stop: bool) -> None:
        if is_stop and inst.market_type == PERP:
            self._call(PERP, "DELETE", "/fapi/v1/algoOrder", [("clientAlgoId", cloid)])
        else:
            self._call(inst.market_type, "DELETE", "/fapi/v1/order" if inst.market_type == PERP else "/api/v3/order",
                       [("symbol", inst.venue_symbol), ("origClientOrderId", cloid)])

    def _margin(self) -> Tuple[Decimal, Decimal, Tuple[Tuple[str, str], ...]]:
        d = self._call(PERP, "GET", "/fapi/v2/account", ())
        if not isinstance(d, Mapping):
            raise MalformedVenueResponse("binance account answer is not an object")
        eq, used = _fill(d.get("totalMarginBalance"), "totalMarginBalance"), _fill(d.get("totalInitialMargin"), "totalInitialMargin")
        return eq, used, (("totalMarginBalance", wire(eq)), ("totalInitialMargin", wire(used)))


# ------------------------------------------------------------------------------------------------ Bybit V5 (linear perps and spot)
_BYBIT_STATES = {"New": "open", "Untriggered": "open", "Triggered": "open", "Active": "open", "PartiallyFilled": "partially_filled",
                 "Filled": "filled", "Cancelled": "canceled", "PartiallyFilledCanceled": "canceled", "Deactivated": "canceled",
                 "Rejected": "rejected"}


def bybit_order_answer(d: Any) -> Dict[str, Any]:
    if not isinstance(d, Mapping) or not isinstance(d.get("orderStatus"), str):
        raise MalformedVenueResponse("bybit order has no orderStatus")
    return _answer(_BYBIT_STATES.get(d["orderStatus"], "unknown"), _fill(d.get("cumExecQty"), "cumExecQty"), d["orderStatus"])


class BybitV5SignedTransport(CexSignedTransport):
    """Bybit V5 unified account: linear perps (category linear, one-way positionIdx 0) and spot (isLeverage 0: never borrows)."""
    VENUE = "bybit"
    HOSTS = BYBIT_HOSTS

    def __init__(self, instruments: Iterable[CexInstrument], *, base_url: str = BYBIT_URL, **kw: Any):
        self.base_url = check_base_url(base_url, BYBIT_HOSTS)
        super().__init__(instruments, **kw)

    def _call(self, method: str, path: str, *, params: Sequence[Tuple[str, str]] = (), body: Optional[Mapping[str, Any]] = None,
              signed: bool = True) -> Any:
        query = urlencode(list(params))
        text = None if method == "GET" else json.dumps(body or {}, separators=(",", ":"))
        headers = {"Content-Type": "application/json"}
        if signed:
            creds = self._need_creds()
            ts = self._signing_ts_ms(PERP)
            headers.update({"X-BAPI-API-KEY": creds._api_key, "X-BAPI-TIMESTAMP": str(ts), "X-BAPI-RECV-WINDOW": str(self.recv_window_ms),
                            "X-BAPI-SIGN": bybit_v5_sign(creds._api_secret, ts, creds._api_key, self.recv_window_ms,
                                                         query if method == "GET" else text or ""),
                            "X-BAPI-SIGN-TYPE": "2"})
        status, raw = self._http(method, f"{self.base_url}{path}" + (f"?{query}" if query else ""), headers, text)
        try:
            d = self._parse(raw)
        except MalformedVenueResponse:
            if status >= 400:
                raise self._refusal(path, status, "", "") from None
            raise
        rc = str(d.get("retCode", "")) if isinstance(d, Mapping) else ""
        if status < 400 and rc == "0":
            return d
        if rc in _BYBIT_UNKNOWN:
            raise VenueUnknownError(f"bybit {path}: retCode {rc}, outcome unknown")
        if rc in _BYBIT_CLOCK:
            self._drop_clock(PERP)
        raise self._refusal(path, status, rc, d.get("retMsg", "") if isinstance(d, Mapping) else "")

    def _server_time_ms(self, market_type: str) -> int:
        d = self._call("GET", "/v5/market/time", signed=False)
        nano = (d.get("result") or {}).get("timeNano") if isinstance(d.get("result"), Mapping) else None
        if isinstance(nano, str) and nano.isdigit() and 13 <= len(nano) <= 23:
            return int(nano) // 1_000_000
        return _int_ms(d.get("time"), "time")

    def _stop_uses_separate_endpoint(self, inst: CexInstrument) -> bool:
        return inst.market_type == SPOT              # linear conditional orders are listed with plain orders; spot needs StopOrder

    @staticmethod
    def _cat(inst: CexInstrument) -> str:
        return "linear" if inst.market_type == PERP else "spot"

    def _create(self, p: PreparedOrder) -> Optional[Dict[str, Any]]:
        i = p.inst
        side = "Buy" if p.side == BUY else "Sell"
        if p.is_stop:
            body: Dict[str, Any] = {"category": self._cat(i), "symbol": i.venue_symbol, "side": side, "orderType": "Market",
                                    "qty": wire(p.qty), "triggerPrice": wire(p.trigger)}
            if i.market_type == PERP:
                body.update({"triggerDirection": 2 if p.side == SELL else 1, "triggerBy": "MarkPrice", "reduceOnly": True, "positionIdx": 0})
            else:
                body.update({"marketUnit": "baseCoin", "orderFilter": "StopOrder", "isLeverage": 0})
        else:
            body = {"category": self._cat(i), "symbol": i.venue_symbol, "side": side, "orderType": "Limit", "qty": wire(p.qty),
                    "price": wire(p.price), "timeInForce": "PostOnly" if p.tif == "Alo" else "IOC"}
            body.update({"reduceOnly": p.reduce_only, "positionIdx": 0} if i.market_type == PERP else {"isLeverage": 0})
        body["orderLinkId"] = p.cloid
        self._call("POST", "/v5/order/create", body=body)
        return None                                  # an acknowledgement only: settled by lookup

    def _query(self, inst: CexInstrument, cloid: str, is_stop: bool) -> List[Tuple[str, str]]:
        q = [("category", self._cat(inst)), ("symbol", inst.venue_symbol), ("orderLinkId", cloid)]
        return q + ([("orderFilter", "StopOrder")] if is_stop and inst.market_type == SPOT else [])

    def _lookup_one(self, inst: CexInstrument, cloid: str, is_stop: bool) -> Optional[Dict[str, Any]]:
        for path in ("/v5/order/realtime", "/v5/order/history"):
            d = self._call("GET", path, params=self._query(inst, cloid, is_stop))
            rows = (d.get("result") or {}).get("list") if isinstance(d.get("result"), Mapping) else None
            if not isinstance(rows, list):
                raise MalformedVenueResponse(f"bybit {path} has no result.list")
            for r in rows:
                if isinstance(r, Mapping) and r.get("orderLinkId") == cloid:
                    return bybit_order_answer(r)
        return None

    def _cancel_one(self, inst: CexInstrument, cloid: str, is_stop: bool) -> None:
        body: Dict[str, Any] = {"category": self._cat(inst), "symbol": inst.venue_symbol, "orderLinkId": cloid}
        if is_stop and inst.market_type == SPOT:
            body["orderFilter"] = "StopOrder"
        self._call("POST", "/v5/order/cancel", body=body)

    def _margin(self) -> Tuple[Decimal, Decimal, Tuple[Tuple[str, str], ...]]:
        d = self._call("GET", "/v5/account/wallet-balance", params=[("accountType", "UNIFIED")])
        rows = (d.get("result") or {}).get("list") if isinstance(d.get("result"), Mapping) else None
        if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], Mapping):
            raise MalformedVenueResponse("bybit wallet-balance has no single UNIFIED account")
        eq, used = _fill(rows[0].get("totalMarginBalance"), "totalMarginBalance"), _fill(rows[0].get("totalInitialMargin"), "totalInitialMargin")
        return eq, used, (("totalMarginBalance", wire(eq)), ("totalInitialMargin", wire(used)))


# ------------------------------------------------------------------------------------------------ OKX V5 (SWAP perps and spot)
_OKX_STATES = {"live": "open", "partially_filled": "partially_filled", "filled": "filled", "canceled": "canceled",
               "mmp_canceled": "canceled"}
_OKX_ALGO_STATES = {"live": "open", "pause": "open", "partially_effective": "open", "effective": "filled", "canceled": "canceled",
                    "order_failed": "rejected"}


def okx_order_answer(d: Any, inst: CexInstrument) -> Dict[str, Any]:
    """An order record; accFillSz is in contracts for a SWAP and is reported back in base."""
    if not isinstance(d, Mapping) or not isinstance(d.get("state"), str):
        raise MalformedVenueResponse("okx order has no state")
    filled = _fill(d.get("accFillSz") or "0", "accFillSz")
    if inst.ct_val is not None:
        filled = okx_base_from_contracts(filled, inst.ct_val)
    return _answer(_OKX_STATES.get(d["state"], "unknown"), filled, d["state"])


def okx_algo_answer(d: Any) -> Dict[str, Any]:
    if not isinstance(d, Mapping) or not isinstance(d.get("state"), str):
        raise MalformedVenueResponse("okx algo order has no state")
    st = d["state"]
    return _answer(_OKX_ALGO_STATES.get(st, "unknown"), Decimal(0) if st in ("canceled", "order_failed") else None, st)


class OkxV5SignedTransport(CexSignedTransport):
    """OKX V5: SWAP perps (tdMode cross, net position mode: no posSide is sent) and spot (tdMode cash: never borrows). Sizes go in
    CONTRACTS for a SWAP (okx_contracts) and come back in base."""
    VENUE = "okx"
    HOSTS = OKX_HOSTS

    def __init__(self, instruments: Iterable[CexInstrument], *, base_url: str = OKX_URL, simulated: bool = False, **kw: Any):
        if not isinstance(simulated, bool):
            raise ValueError("simulated must be True or False")
        self.base_url, self.simulated = check_base_url(base_url, OKX_HOSTS), simulated
        super().__init__(instruments, **kw)

    def _venue_qty(self, inst: CexInstrument, qty: Decimal, *, check_min: bool) -> Decimal:
        if inst.ct_val is None:
            return cex_round_qty(qty, inst.step_size)
        return okx_contracts(qty, inst.ct_val, inst.step_size, inst.min_qty, check_min=check_min)

    def _call(self, method: str, path: str, *, params: Sequence[Tuple[str, str]] = (), body: Any = None, signed: bool = True) -> Any:
        query = urlencode(list(params))
        request_path = path + (f"?{query}" if query else "")
        text = "" if method == "GET" else json.dumps(body if body is not None else {}, separators=(",", ":"))
        headers = {"Content-Type": "application/json"}
        if self.simulated:
            headers["x-simulated-trading"] = "1"
        if signed:
            creds = self._need_creds()
            ts = okx_iso_timestamp(self._signing_ts_ms(PERP))
            headers.update({"OK-ACCESS-KEY": creds._api_key, "OK-ACCESS-SIGN": okx_v5_sign(creds._api_secret, ts, method, request_path, text),
                            "OK-ACCESS-TIMESTAMP": ts, "OK-ACCESS-PASSPHRASE": creds._passphrase or ""})
        status, raw = self._http(method, f"{self.base_url}{request_path}", headers, text or None)
        try:
            d = self._parse(raw)
        except MalformedVenueResponse:
            if status >= 400:
                raise self._refusal(path, status, "", "") from None
            raise
        code = str(d.get("code", "")) if isinstance(d, Mapping) else ""
        items = d.get("data") if isinstance(d, Mapping) else None
        bad = next((r for r in items if isinstance(r, Mapping) and str(r.get("sCode") or "0") != "0"), None) \
            if isinstance(items, list) else None
        if status < 400 and code == "0" and bad is None:
            if not isinstance(items, list):
                raise MalformedVenueResponse(f"okx {path} has no data list")
            if method == "POST" and not items:
                raise MalformedVenueResponse(f"okx {path}: an empty answer to a write establishes nothing")
            return items
        if bad is not None:                          # code "0", "1" or "2" with an item refused: that item's own code decides
            code, msg = str(bad["sCode"]), bad.get("sMsg", "")
        else:
            msg = d.get("msg", "") if isinstance(d, Mapping) else ""
        if code in _OKX_UNKNOWN:
            raise VenueUnknownError(f"okx {path}: code {code}, outcome unknown")
        if code in _OKX_CLOCK:
            self._drop_clock(PERP)
        raise self._refusal(path, status, code, msg)

    def _server_time_ms(self, market_type: str) -> int:
        data = self._call("GET", "/api/v5/public/time", signed=False)
        return _int_ms(data[0].get("ts") if data and isinstance(data[0], Mapping) else None, "ts")

    def _stop_uses_separate_endpoint(self, inst: CexInstrument) -> bool:
        return True                                  # conditional orders live on /api/v5/trade/order-algo for SWAP and spot alike

    @staticmethod
    def _td(inst: CexInstrument) -> str:
        return "cross" if inst.market_type == PERP else "cash"

    def _create(self, p: PreparedOrder) -> Optional[Dict[str, Any]]:
        i = p.inst
        if p.is_stop:
            body: Dict[str, Any] = {"instId": i.venue_symbol, "tdMode": self._td(i), "side": p.side, "ordType": "conditional",
                                    "sz": wire(p.qty), "slTriggerPx": wire(p.trigger), "slOrdPx": "-1",
                                    "slTriggerPxType": "mark" if i.market_type == PERP else "last"}
            if i.market_type == PERP:
                body["reduceOnly"] = True
            body["algoClOrdId"] = p.cloid
            self._call("POST", "/api/v5/trade/order-algo", body=body)
            return None
        body = {"instId": i.venue_symbol, "tdMode": self._td(i), "side": p.side, "ordType": "post_only" if p.tif == "Alo" else "ioc",
                "sz": wire(p.qty), "px": wire(p.price)}
        if i.market_type == PERP and p.reduce_only:
            body["reduceOnly"] = True
        body["clOrdId"] = p.cloid
        self._call("POST", "/api/v5/trade/order", body=body)
        return None                                  # an acknowledgement only: settled by lookup

    def _algo(self, cloid: str) -> Optional[Mapping[str, Any]]:
        try:
            data = self._call("GET", "/api/v5/trade/order-algo", params=[("algoClOrdId", cloid)])
        except VenueHttpError as e:
            if e.code in _OKX_NOT_FOUND:
                return None
            raise
        rows = [r for r in data if isinstance(r, Mapping) and r.get("algoClOrdId") == cloid]
        return rows[0] if rows else None

    def _lookup_one(self, inst: CexInstrument, cloid: str, is_stop: bool) -> Optional[Dict[str, Any]]:
        if is_stop:
            row = self._algo(cloid)
            return None if row is None else okx_algo_answer(row)
        try:
            data = self._call("GET", "/api/v5/trade/order", params=[("instId", inst.venue_symbol), ("clOrdId", cloid)])
        except VenueHttpError as e:
            if e.code in _OKX_NOT_FOUND:
                return None
            raise
        rows = [r for r in data if isinstance(r, Mapping) and r.get("clOrdId") == cloid]
        return okx_order_answer(rows[0], inst) if rows else None

    def _cancel_one(self, inst: CexInstrument, cloid: str, is_stop: bool) -> None:
        if not is_stop:
            self._call("POST", "/api/v5/trade/cancel-order", body={"instId": inst.venue_symbol, "clOrdId": cloid})
            return
        row = self._algo(cloid)
        if row is None or not isinstance(row.get("algoId"), str) or not row["algoId"]:
            raise VenueHttpError(f"okx: no algo order under {cloid}", 0, "51603")
        self._call("POST", "/api/v5/trade/cancel-algos", body=[{"instId": inst.venue_symbol, "algoId": row["algoId"]}])

    def _margin(self) -> Tuple[Decimal, Decimal, Tuple[Tuple[str, str], ...]]:
        data = self._call("GET", "/api/v5/account/balance")
        if len(data) != 1 or not isinstance(data[0], Mapping):
            raise MalformedVenueResponse("okx balance has no single account")
        adj, imr = data[0].get("adjEq"), data[0].get("imr")
        if adj in (None, "") or imr in (None, ""):
            raise MalformedVenueResponse("okx balance carries no adjEq/imr: multi-currency or portfolio margin mode is required")
        eq, used = _fill(adj, "adjEq"), _fill(imr, "imr")
        return eq, used, (("adjEq", wire(eq)), ("imr", wire(used)))


# ------------------------------------------------------------------------------------------------ Coinbase Advanced Trade (spot)
_PEM = re.compile(r"-----BEGIN (EC |)PRIVATE KEY-----\n[A-Za-z0-9+/=\n]{40,4096}-----END (EC |)PRIVATE KEY-----\n?")
_B64_KEY = re.compile(r"[A-Za-z0-9+/]{43,88}={0,2}")
_CB_KEY_NAME = re.compile(r"[A-Za-z0-9/_:.-]{8,256}")
_CB_ORDER_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_CB_UNKNOWN = frozenset({"UNKNOWN_FAILURE_REASON", "INTERNAL_SERVER_ERROR", "UNKNOWN"})
_CB_STATES = {"PENDING": "open", "OPEN": "open", "QUEUED": "open", "CANCEL_QUEUED": "open", "EDIT_QUEUED": "open",
              "FILLED": "filled", "CANCELLED": "canceled", "EXPIRED": "expired", "FAILED": "rejected"}
CoinbaseJwtSigner = Callable[[str, str, str, int], str]        # (METHOD, host, path without query, now in s) -> compact JWT


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode("ascii")


class CoinbaseAdvCredentials:
    """A Coinbase CDP API key: its name (organizations/{org}/apiKeys/{id}, or a key id) and its private key, either an EC P-256 PEM
    (signs ES256) or an Ed25519 key as base64 (signs EdDSA). Immutable, never printed, never pickled."""
    __slots__ = ("venue", "_key_name", "_private_key", "algorithm")

    def __init__(self, key_name: str, private_key: str):
        if not isinstance(key_name, str) or not _CB_KEY_NAME.fullmatch(key_name):
            raise ValueError("coinbase key name is not 8-256 characters of letters, digits and / _ : . -")
        if not isinstance(private_key, str):
            raise ValueError("coinbase private key must be text")
        pk = private_key.replace("\\n", "\n").replace("\r", "").strip()
        if pk.startswith("-----BEGIN"):
            pk += "\n"
            if not _PEM.fullmatch(pk):
                raise ValueError("coinbase private key is not a PEM private key block")
            alg = "ES256" if "BEGIN EC PRIVATE KEY" in pk else "PKCS8"      # PKCS8: EC or Ed25519, told apart on load
        elif _B64_KEY.fullmatch(pk):
            try:
                raw = base64.b64decode(pk, validate=True)
            except ValueError:
                raise ValueError("coinbase private key is not base64") from None
            if len(raw) not in (32, 64):
                raise ValueError("coinbase Ed25519 key must decode to 32 or 64 bytes")
            alg = "EdDSA"
        else:
            raise ValueError("coinbase private key is neither a PEM block nor a base64 Ed25519 key")
        for k, v in (("venue", COINBASE_VENUE), ("_key_name", key_name), ("_private_key", pk), ("algorithm", alg)):
            object.__setattr__(self, k, v)

    def __setattr__(self, k: str, v: Any) -> None:
        raise AttributeError("credentials are immutable")

    def __delattr__(self, k: str) -> None:
        raise AttributeError("credentials are immutable")

    def __repr__(self) -> str:
        return "CoinbaseAdvCredentials(key_name='***', private_key='***')"

    __str__ = __repr__

    def __reduce__(self) -> Any:
        raise TypeError("credentials are not serialised")

    def secret_values(self) -> Tuple[str, ...]:
        lines = tuple(x for x in self._private_key.splitlines() if len(x) >= 16 and not x.startswith("-----"))
        return (self._key_name, self._private_key) + lines


def read_coinbase_creds_from_env(env: Optional[Mapping[str, str]] = None) -> CoinbaseAdvCredentials:
    """COINBASE_API_KEY_NAME and COINBASE_API_PRIVATE_KEY from the environment (a literal \\n in the key is read as a newline). Never
    reads a file; missing -> MissingCredentials naming the variables, never a value."""
    src = os.environ if env is None else env
    missing = [n for n in (COINBASE_KEY_ENV, COINBASE_PRIVATE_KEY_ENV) if not src.get(n)]
    if missing:
        raise MissingCredentials(f"{COINBASE_VENUE}: {', '.join(missing)} not set in the environment")
    return CoinbaseAdvCredentials(src[COINBASE_KEY_ENV], src[COINBASE_PRIVATE_KEY_ENV])


def _coinbase_signing_key(creds: CoinbaseAdvCredentials) -> Tuple[str, Any]:
    """(JWT alg, the cryptography private key object). Errors never carry key material."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec, ed25519
    except ImportError:                                          # pragma: no cover - cryptography is in requirements.lock
        raise PreSendRefusal("NO_JWT_SIGNER: the cryptography package is not installed") from None
    try:
        if creds.algorithm == "EdDSA":
            raw = base64.b64decode(creds._private_key, validate=True)
            return "EdDSA", ed25519.Ed25519PrivateKey.from_private_bytes(raw[:32])
        key = serialization.load_pem_private_key(creds._private_key.encode("ascii"), password=None)
    except Exception:
        raise PreSendRefusal("BAD_COINBASE_KEY: the private key could not be loaded") from None
    if isinstance(key, ec.EllipticCurvePrivateKey) and isinstance(key.curve, ec.SECP256R1):
        return "ES256", key
    if isinstance(key, ed25519.Ed25519PrivateKey):
        return "EdDSA", key
    raise PreSendRefusal("BAD_COINBASE_KEY: only EC P-256 (ES256) and Ed25519 (EdDSA) keys sign Coinbase requests")


def build_coinbase_jwt(creds: CoinbaseAdvCredentials, method: str, host: str, path: str, now_s: int, *,
                       nonce: Optional[str] = None, _key: Optional[Tuple[str, Any]] = None) -> str:
    """The request JWT Coinbase's CDP keys sign: header {alg, kid, nonce, typ}, claims {iss "cdp", sub key name, nbf now, exp now+120,
    uri "METHOD host/path"} (the path without its query). ES256 signatures are raw r||s (RFC 7518 3.4), not DER."""
    if type(now_s) is not int or now_s <= 0:
        raise ValueError("now_s must be a positive int of seconds")
    if method not in ("GET", "POST", "DELETE", "PUT") or host not in COINBASE_ALLOWED_HOSTS or not path.startswith("/") or "?" in path:
        raise ValueError("JWT uri must be METHOD + an allowed host + a path without query")
    alg, key = _key or _coinbase_signing_key(creds)
    n = nonce if nonce is not None else _token_source.token_hex(16)
    if not re.fullmatch(r"[0-9a-f]{16,64}", n):
        raise ValueError("nonce must be 16-64 lower-case hex")
    header = {"alg": alg, "kid": creds._key_name, "nonce": n, "typ": "JWT"}
    claims = {"iss": "cdp", "sub": creds._key_name, "nbf": now_s, "exp": now_s + COINBASE_JWT_TTL_S, "uri": f"{method} {host}{path}"}
    signing_input = (_b64url(json.dumps(header, separators=(",", ":")).encode("utf-8")) + "." +
                     _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8")))
    if alg == "ES256":
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
        r, s_ = decode_dss_signature(key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256())))
        sig = r.to_bytes(32, "big") + s_.to_bytes(32, "big")
    else:
        sig = key.sign(signing_input.encode("ascii"))
    return signing_input + "." + _b64url(sig)


def coinbase_order_configuration(kind: str, base_size: Decimal, *, limit_price: Optional[Decimal] = None,
                                 stop_price: Optional[Decimal] = None, post_only: bool = False) -> Dict[str, Any]:
    """{kind: {...}} for limit_limit_gtc (post_only), sor_limit_ioc, market_market_ioc and stop_limit_stop_limit_gtc (a sell stop:
    STOP_DIRECTION_STOP_DOWN). Sizes and prices as the venue spells them (wire), never a float."""
    size = wire(pos_dec(base_size, "base_size"))
    if kind == "market_market_ioc":
        return {kind: {"base_size": size}}
    lim = wire(pos_dec(limit_price, "limit_price"))
    if kind == "limit_limit_gtc":
        if not isinstance(post_only, bool):
            raise ValueError("post_only must be True or False")
        return {kind: {"base_size": size, "limit_price": lim, "post_only": post_only}}
    if kind == COINBASE_IOC_LIMIT_CONFIG:
        return {kind: {"base_size": size, "limit_price": lim}}
    if kind == "stop_limit_stop_limit_gtc":
        stop = pos_dec(stop_price, "stop_price")
        if pos_dec(limit_price, "limit_price") > stop:
            raise ValueError("a sell stop's limit must not be above its stop price")
        return {kind: {"base_size": size, "limit_price": lim, "stop_price": wire(stop), "stop_direction": "STOP_DIRECTION_STOP_DOWN"}}
    raise ValueError(f"unknown order configuration {str(kind)[:30]!r}")


def coinbase_order_answer(d: Any) -> Dict[str, Any]:
    """{"status", "filled_qty"} of a Coinbase order. filled_size missing on an open order reads as no fill known (filled_qty None);
    missing on any other status is malformed, never a zero fill."""
    if not isinstance(d, Mapping) or not isinstance(d.get("status"), str):
        raise MalformedVenueResponse("coinbase order has no status")
    st = _CB_STATES.get(d["status"], "unknown")
    raw = d.get("filled_size")
    if raw is None or raw == "":
        if st != "open":
            raise MalformedVenueResponse("coinbase order has no filled_size")
        return _answer(st, None, d["status"])
    return _answer(st, _fill(raw, "filled_size"), d["status"])


def _coinbase_next_cursor(d: Mapping[str, Any], what: str) -> Optional[str]:
    """None at the last page (has_next is exactly False); the cursor of the next page when has_next is True and a cursor is given;
    MalformedVenueResponse for anything else, so a malformed page never reads as the end of the list."""
    has_next = d.get("has_next")
    if has_next is False:
        return None
    cursor = d.get("cursor")
    if has_next is not True or not isinstance(cursor, str) or not cursor:
        raise MalformedVenueResponse(f"coinbase {what} page has no has_next flag or no cursor to follow")
    return cursor


class CoinbaseAdvSignedTransport(CexSignedTransport):
    """Coinbase Advanced Trade spot on api.coinbase.com (mainnet only). Openings buy, reductions and stops sell (the shared prepare());
    spot never borrows, so a reduce-only sell is bounded by the account's own balance. Requests carry a fresh JWT from an injected
    signer (jwt_signer(method, host, path, now_s)) or from CoinbaseAdvCredentials (ES256 / EdDSA via cryptography).
    Market orders: an order with "market": True is sent as market_market_ioc only when it is a reduction (an emergency flatten)."""
    VENUE = COINBASE_VENUE
    HOSTS = COINBASE_ALLOWED_HOSTS

    def __init__(self, instruments: Iterable[CexInstrument], *, base_url: str = COINBASE_URL,
                 creds: Optional[CoinbaseAdvCredentials] = None, jwt_signer: Optional[CoinbaseJwtSigner] = None,
                 usd_price: Optional[Callable[[str], Optional[Decimal]]] = None, lookup_max_pages: int = COINBASE_LOOKUP_MAX_PAGES,
                 **kw: Any):
        self.base_url = check_base_url(base_url, COINBASE_ALLOWED_HOSTS)
        if creds is not None and not isinstance(creds, CoinbaseAdvCredentials):
            raise ValueError("creds must be CoinbaseAdvCredentials (read_coinbase_creds_from_env)")
        if jwt_signer is not None and not callable(jwt_signer):
            raise ValueError("jwt_signer must be callable")
        if usd_price is not None and not callable(usd_price):
            raise ValueError("usd_price must be callable")
        if type(lookup_max_pages) is not int or not 1 <= lookup_max_pages <= 20:
            raise ValueError("lookup_max_pages must be an int from 1 to 20")
        super().__init__(instruments, **kw)
        if any(i.market_type != SPOT for i in self.instruments.values()):
            raise ValueError("coinbase_adv instruments must be spot")
        self._creds = creds                                         # type: ignore[assignment]  (same secret_values() interface)
        self._jwt_signer, self._usd_price, self.lookup_max_pages = jwt_signer, usd_price, lookup_max_pages
        self._key_cache: Optional[Tuple[str, Any]] = None
        # cloid -> venue order_id, from a confirmed create or a lookup row: either proves the order exists at the venue
        self._order_ids: "OrderedDict[str, str]" = OrderedDict()
        self._tokens: "deque[str]" = deque(maxlen=COINBASE_RECENT_TOKENS)

    def __repr__(self) -> str:
        return (f"CoinbaseAdvSignedTransport(venue={self.VENUE!r}, instruments={len(self.instruments)}, wired={self.wired}, "
                f"armed={self.owner_armed}, creds={'***' if (self._creds or self._jwt_signer) else 'none'})")

    __str__ = __repr__

    def _secrets(self) -> Tuple[str, ...]:
        """The key's own values and the newest request JWTs (a bearer token, from the signer or from the key) for scrub()."""
        with self._lock:
            tokens = tuple(self._tokens)
        return (self._creds.secret_values() if self._creds else ()) + tokens

    def _remember_order_id(self, cloid: str, oid: str) -> None:
        with self._lock:
            self._order_ids[cloid] = oid
            self._order_ids.move_to_end(cloid)
            while len(self._order_ids) > COINBASE_MAX_ORDER_IDS:
                self._order_ids.popitem(last=False)

    # ------------------------------------------------------------------ signing
    def _need_creds(self) -> Any:
        if self._jwt_signer is None and self._creds is None:
            raise PreSendRefusal("NO_CREDENTIALS: pass read_coinbase_creds_from_env() or a jwt_signer")
        return self._creds or self._jwt_signer

    def _jwt(self, method: str, path: str) -> str:
        now_s = self._signing_ts_ms(SPOT) // 1000
        host = self.base_url[8:]
        if self._jwt_signer is not None:
            try:
                tok = self._jwt_signer(method, host, path, now_s)
            except Exception as e:
                raise PreSendRefusal(scrub(f"JWT_SIGNER_FAILED:{type(e).__name__}", self._secrets())) from None
            if not isinstance(tok, str) or not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", tok):
                raise PreSendRefusal("JWT_SIGNER_FAILED: not a compact JWS")
        else:
            creds = self._creds
            assert isinstance(creds, CoinbaseAdvCredentials)
            if self._key_cache is None:
                self._key_cache = _coinbase_signing_key(creds)
            tok = build_coinbase_jwt(creds, method, host, path, now_s, _key=self._key_cache)
        with self._lock:
            self._tokens.append(tok)
        return tok

    # ------------------------------------------------------------------ requests
    def _call(self, method: str, path: str, *, params: Sequence[Tuple[str, str]] = (), body: Any = None, signed: bool = True) -> Any:
        query = urlencode(list(params))
        text = None if method == "GET" else json.dumps(body if body is not None else {}, separators=(",", ":"))
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if signed:
            self._need_creds()
            headers["Authorization"] = f"Bearer {self._jwt(method, path)}"
        status, raw = self._http(method, f"{self.base_url}{path}" + (f"?{query}" if query else ""), headers, text)
        try:
            d = self._parse(raw)
        except MalformedVenueResponse:
            if status >= 400:
                raise self._refusal(path, status, "", "") from None
            raise
        if status < 400:
            return d
        if status == 401:
            self._drop_clock(SPOT)                                  # nbf/exp outside the window reads as 401: read the clock again
        err = d if isinstance(d, Mapping) else {}
        code = err.get("error") or err.get("error_details") or err.get("code") or ""
        raise self._refusal(path, status, code, err.get("message", ""))

    def _server_time_ms(self, market_type: str) -> int:
        d = self._call("GET", "/api/v3/brokerage/time", signed=False)
        return _int_ms(d.get("epochMillis") if isinstance(d, Mapping) else None, "epochMillis")

    def prepare(self, order: Mapping[str, Any]) -> PreparedOrder:
        """The shared checks, then Coinbase's own: a market order only as a reduction (it needs no price: an emergency flatten is never
        refused for the lack of one), and a stop's 10 % worst price kept on at least one tick."""
        want_market = order.get("market", False) if isinstance(order, Mapping) else False
        if not isinstance(want_market, bool):
            raise PreSendRefusal("BAD_MARKET_FLAG")
        market_order = want_market and isinstance(order, Mapping) and order.get("kind", "order") == "order"
        if market_order:
            if order.get("reduce_only", False) is not True:
                raise PreSendRefusal("MARKET_ONLY_FOR_REDUCTIONS")
            inst = self.instruments.get((order.get("symbol"), order.get("market_type", PERP)))
            if order.get("price") is None and inst is not None:
                order = {**order, "price": inst.tick_size}       # a placeholder the shared checks read; never sent (market_market_ioc)
        p = super().prepare(order)
        if market_order:
            p = replace(p, tif="Mkt", price=None)
        if p.is_stop:
            self._stop_limit(p)                                     # refused here, before the cloid is recorded, if it cannot be built
        return p

    @staticmethod
    def _stop_limit(p: PreparedOrder) -> Decimal:
        """A sell stop's limit: 10 % under the trigger, rounded down on the tick, never below one tick."""
        i = p.inst
        try:
            with localcontext(EXACT):
                worst = p.trigger * (1 - TRIGGER_SLIPPAGE)          # type: ignore[operator]
            lim = round_to_step(worst, i.tick_size, ROUND_FLOOR)
            return max(lim, i.tick_size)
        except (TypeError, ValueError, ArithmeticError) as e:
            raise PreSendRefusal(f"BAD_STOP:{str(e)[:40]}") from None

    def _create(self, p: PreparedOrder) -> Optional[Dict[str, Any]]:
        i = p.inst
        try:
            if p.is_stop:
                cfg = coinbase_order_configuration("stop_limit_stop_limit_gtc", p.qty, limit_price=self._stop_limit(p),
                                                   stop_price=p.trigger)
            elif p.tif == "Mkt":
                cfg = coinbase_order_configuration("market_market_ioc", p.qty)
            elif p.tif == "Alo":
                cfg = coinbase_order_configuration("limit_limit_gtc", p.qty, limit_price=p.price, post_only=True)
            else:
                cfg = coinbase_order_configuration(COINBASE_IOC_LIMIT_CONFIG, p.qty, limit_price=p.price)
        except ValueError as e:                                     # nothing was sent: a refusal, never a raw error
            raise PreSendRefusal(f"BAD_ORDER:{str(e)[:60]}") from None
        body = {"client_order_id": p.cloid, "product_id": i.venue_symbol, "side": p.side.upper(), "order_configuration": cfg}
        d = self._call("POST", "/api/v3/brokerage/orders", body=body)
        if not isinstance(d, Mapping) or not isinstance(d.get("success"), bool):
            raise MalformedVenueResponse("coinbase create answer has no success flag")
        if d["success"]:
            sr = d.get("success_response")
            oid = sr.get("order_id") if isinstance(sr, Mapping) else None
            if not isinstance(oid, str) or not _CB_ORDER_ID.fullmatch(oid):
                raise MalformedVenueResponse("coinbase create answer has no order_id")
            self._remember_order_id(p.cloid, oid)
            return None                                             # an acknowledgement only: settled by lookup
        er = d.get("error_response") if isinstance(d.get("error_response"), Mapping) else {}
        reason = str(er.get("new_order_failure_reason") or er.get("preview_failure_reason") or er.get("error") or
                     d.get("failure_reason") or "")
        if not reason or reason in _CB_UNKNOWN:
            raise VenueUnknownError(f"coinbase create: {scrub(reason, self._secrets())[:40] or 'no reason'}, outcome unknown")
        raise self._refusal("/api/v3/brokerage/orders", 200, reason, er.get("message", ""))

    def _row_for(self, cloid: str, row: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(row, Mapping) or row.get("client_order_id") != cloid:
            return None
        oid = row.get("order_id")
        if isinstance(oid, str) and _CB_ORDER_ID.fullmatch(oid):
            self._remember_order_id(cloid, oid)
        return coinbase_order_answer(row)

    def _find_row(self, inst: CexInstrument, cloid: str) -> Optional[Mapping[str, Any]]:
        with self._lock:
            oid = self._order_ids.get(cloid)
        if oid is not None:
            try:
                d = self._call("GET", f"/api/v3/brokerage/orders/historical/{oid}")
            except VenueHttpError as e:
                if e.http_status != 404:
                    raise
            else:
                row = d.get("order") if isinstance(d, Mapping) else None
                if not isinstance(row, Mapping) or row.get("client_order_id") != cloid:
                    raise MalformedVenueResponse("coinbase order answer does not carry this cloid")
                return row
        cursor = ""
        for _ in range(self.lookup_max_pages):
            params = [("product_ids", inst.venue_symbol), ("limit", str(COINBASE_LOOKUP_PAGE))] + ([("cursor", cursor)] if cursor else [])
            d = self._call("GET", "/api/v3/brokerage/orders/historical/batch", params=params)
            rows = d.get("orders") if isinstance(d, Mapping) else None
            if not isinstance(rows, list):
                raise MalformedVenueResponse("coinbase order list has no orders")
            for r in rows:
                if isinstance(r, Mapping) and r.get("client_order_id") == cloid:
                    return r
            nxt = _coinbase_next_cursor(d, "order list")
            if nxt is None:
                if oid is not None:                                 # it was created (or seen): absence here is index lag
                    raise VenueUnknownError(f"coinbase: {cloid} has an order_id but is not listed yet; absence is not proven")
                return None
            cursor = nxt
        raise VenueUnknownError(f"coinbase: {cloid} not in the newest {self.lookup_max_pages * COINBASE_LOOKUP_PAGE} orders; "
                                "absence is not proven")

    def _lookup_one(self, inst: CexInstrument, cloid: str, is_stop: bool) -> Optional[Dict[str, Any]]:
        row = self._find_row(inst, cloid)
        return None if row is None else self._row_for(cloid, row)

    def _cancel_one(self, inst: CexInstrument, cloid: str, is_stop: bool) -> None:
        """Cancels by the order_id this process already holds for cloid (no lookup in front of a cancel); otherwise finds it first."""
        with self._lock:
            oid: Any = self._order_ids.get(cloid)
        if oid is None:
            row = self._find_row(inst, cloid)
            oid = row.get("order_id") if row is not None else None
        if not isinstance(oid, str) or not _CB_ORDER_ID.fullmatch(oid):
            raise VenueHttpError(f"coinbase: no order under {cloid}", 0, "NOT_FOUND")
        d = self._call("POST", "/api/v3/brokerage/orders/batch_cancel", body={"order_ids": [oid]})
        results = d.get("results") if isinstance(d, Mapping) else None
        if not isinstance(results, list):
            raise MalformedVenueResponse("coinbase batch_cancel answer has no results")
        mine = next((r for r in results if isinstance(r, Mapping) and r.get("order_id") == oid), None)
        if mine is None:
            raise MalformedVenueResponse("coinbase batch_cancel answer does not name the order")
        if mine.get("success") is not True:
            raise self._refusal("/api/v3/brokerage/orders/batch_cancel", 200, mine.get("failure_reason", ""), "")

    def _margin(self) -> Tuple[Decimal, Decimal, Tuple[Tuple[str, str], ...]]:
        eq, used, unpriced, cursor = Decimal(0), Decimal(0), 0, ""
        for _ in range(COINBASE_ACCOUNT_MAX_PAGES):
            d = self._call("GET", "/api/v3/brokerage/accounts", params=[("limit", "250")] + ([("cursor", cursor)] if cursor else []))
            rows = d.get("accounts") if isinstance(d, Mapping) else None
            if not isinstance(rows, list):
                raise MalformedVenueResponse("coinbase accounts answer has no accounts")
            for a in rows:
                if not isinstance(a, Mapping) or not isinstance(a.get("currency"), str):
                    raise MalformedVenueResponse("coinbase account row has no currency")
                avail_d, hold_d = a.get("available_balance"), a.get("hold")
                avail = _fill(avail_d.get("value") if isinstance(avail_d, Mapping) else None, "available_balance")
                hold = _fill(hold_d.get("value") if isinstance(hold_d, Mapping) else None, "hold")    # missing: malformed, never 0
                cur = a["currency"]
                with localcontext(EXACT):
                    if cur in COINBASE_USD_CASH:
                        eq, used = eq + avail + hold, used + hold
                    elif avail + hold > 0:
                        px = self._usd_price(cur) if self._usd_price is not None else None
                        if isinstance(px, Decimal) and px.is_finite() and px > 0:
                            eq, used = eq + (avail + hold) * px, used + hold * px
                        else:
                            unpriced += 1                          # left out: equity is understated, never overstated
            nxt = _coinbase_next_cursor(d, "accounts")
            if nxt is None:
                break
            cursor = nxt
        else:
            raise MalformedVenueResponse("coinbase accounts did not end within the page limit")
        return eq, used, (("equity_usd", wire(eq)), ("hold_usd", wire(used)), ("unpriced_assets", str(unpriced)))


# ------------------------------------------------------------------------------------------------ one transport for the rail
class CexRoutingTransport:
    """The one transport CexMultiVenueExecutor takes: each call goes to its venue's transport ("binance", "bybit", "okx",
    "coinbase_adv"). An order for a venue it does not hold is refused, nothing sent."""

    def __init__(self, transports: Union[Mapping[str, CexSignedTransport], Iterable[CexSignedTransport]]):
        rows = list(transports.values()) if isinstance(transports, Mapping) else list(transports)
        self.transports: Dict[str, CexSignedTransport] = {}
        for t in rows:
            if not isinstance(t, CexSignedTransport) or t.VENUE in self.transports:
                raise ValueError("transports must be one CexSignedTransport per venue")
            self.transports[t.VENUE] = t
        if isinstance(transports, Mapping) and any(k != t.VENUE for k, t in transports.items()):
            raise ValueError("transports must map each venue to its own transport")

    def __repr__(self) -> str:
        return f"CexRoutingTransport({', '.join(repr(t) for t in self.transports.values())})"

    def _t(self, venue: Any) -> CexSignedTransport:
        t = self.transports.get(venue) if isinstance(venue, str) else None
        if t is None:
            raise PreSendRefusal(f"NO_TRANSPORT_FOR_VENUE:{str(venue)[:20]}")
        return t

    def lookup_order_by_cloid(self, venue: str, symbol: str, cloid: str) -> Optional[Mapping[str, Any]]:
        return self._t(venue).lookup_order_by_cloid(venue, symbol, cloid)

    def submit(self, order: Mapping[str, Any]) -> Mapping[str, Any]:
        try:
            t = self._t(order.get("venue") if isinstance(order, Mapping) else None)
        except PreSendRefusal as e:
            return refused_answer(f"PreSendRefusal:{e}", sent=False)
        return t.submit(order)

    def place_stop_trigger(self, order: Mapping[str, Any]) -> Mapping[str, Any]:
        try:
            t = self._t(order.get("venue") if isinstance(order, Mapping) else None)
        except PreSendRefusal as e:
            return refused_answer(f"PreSendRefusal:{e}", sent=False)
        return t.place_stop_trigger(order)

    def cancel_by_cloid(self, venue: str, symbol: str, cloid: str) -> Mapping[str, Any]:
        return self._t(venue).cancel_by_cloid(venue, symbol, cloid)

    def fetch_margin_snapshot(self, venue: str) -> VenueMarginSnapshot:
        return self._t(venue).fetch_margin_snapshot()
