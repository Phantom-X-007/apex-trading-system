"""The concrete signed Hyperliquid transport for HLUniversalRouter (PR #455): native perps (BTC, kPEPE, ...) and HIP-3 builder perps
(xyz:TSLA, xyz:GOLD). It turns the router's Decimal order dicts into Hyperliquid's own wire actions, has them signed by a signer the
owner injects, and posts them through an HTTP callable the owner injects. Nothing else in the repo imports it.

Not wired anywhere. No live entry point imports this module (tests/test_live_reachability.py), so LIVE_ORDER_CAPABLE is False and that
is literally true; wiring it into an armed runner and flipping the constant is the owner's Lane B promotion.

Two locks, one for every byte and one for every opening
  WIRE    allow_network is True AND an http_post callable was injected. Otherwise every call (lookup, submit, cancel, stop, margin read)
          raises DisarmedHttpBlocked before anything is built for the network: the default transport opens no connection, reads no
          file and holds no key. Offline tests run in this state or with a fake http_post.
  ARMED   armed=True, or armed=None and APEX_HL_UNIVERSAL_LIVE_ARMED is exactly "1" (absent, "0", "true" or anything else: disarmed).
          It holds OPENINGS only. A risk reduction (reduce_only True, every stop trigger, every cancel) is never held by it, nor by the
          HIP-3 dex allowlist: once the wire is in, a reduction always goes (the router's invariant I2). Lookups and margin reads are
          reads and need only the wire, so a disarmed rail can still confirm its flattens.

State transitions of one submit (the router calls it once per cloid and settles anything unclear with one lookup)
  PRECHECK  venue, cloid (0x + 32 hex), side, kind, finite positive Decimal qty and price, known market, sizes and prices rounded to
            the venue's precision (round_hl_size ROUND_DOWN, round_hl_price), $10 minimum for openings, dex allowlist for openings,
            wire and arming as above, a signer present. Any refusal -> {"status": "rejected", "sent": False}: nothing left this
            process, so nothing can be at the venue under the cloid.
  SIGN      sign_action(action, nonce, vault_address) on the exact action that is posted (key order a, b, p, s, r, t, c as the
            venue hashes it); vault_address is the vaultAddress this transport posts (None = no vault), so a signer bound to another
            vault refuses (live_signers.HyperliquidL1Signer: HL_VAULT_MISMATCH) and a two-argument callable fails. A signer error is
            a refusal as above (nothing sent).
  POST      one POST to /exchange, never repeated here.
            HTTP 5xx, 408, a 3xx redirect (never followed), a timeout or any transport error, or an answer that cannot be read ->
            VenueUnknownError raised: the order may be at the venue, so the router's lookup settles it (UNKNOWN). Any other 4xx is
            the venue refusing the request: {"status": "rejected", "sent": True}. A 429 is a refusal too (not processed).
  ANSWER    {"status": "ok"}: the order's own status -> filled (totalSz) | partially_filled (0 < totalSz < size sent) | resting |
            rejected (its error). {"status": "err"}: the whole action refused -> rejected.
Invariants
  T1 nothing is sent while the wire is off; no opening is sent while disarmed; no reduction is ever held by arming or the allowlist;
  T2 a size is only ever rounded DOWN (risk never rounds up); a price is rounded passively (a buy never pays more, a sell never takes
     less than the router's limit), except the worst-price field of a stop-market trigger, which is rounded through the book so the
     stop keeps its full TRIGGER_SLIPPAGE;
  T3 every signed action is exactly what is posted, with a strictly increasing nonce; the cloid sent is the router's cloid;
  T4 no key, signature or credential is ever in a repr, a log line or an exception message (scrub()).
Failure modes
  crash between POST and answer: the router's journal holds the cloid, the restarted rail never sends it again, lookup settles it.
  disconnect, timeout, 5xx: VenueUnknownError -> router lookup. Stale meta (szDecimals changed): the venue refuses with "tick" or
  "invalid size" -> rejected, sent True. Clock: the nonce is this PC's ms clock, strictly increasing; Hyperliquid's nonce window is
  wide (its docs), so no time sync is made here.

Venue rules (GROUND_TRUTH section 1.1; Hyperliquid API docs "Tick and lot size" and "Asset IDs", read 2026-12-02)
  Prices: at most 5 significant figures and at most MAX_DECIMALS - szDecimals decimals (6 for perps, 8 for spot); an integer price
  is always allowed. Sizes: at most szDecimals decimals. szDecimals is never hard-coded here: each market's comes from the venue's
  own meta (hl_markets_from_meta) or an explicit, validated map, as GROUND_TRUTH 1.1 asks.
  Asset ids: native perps are their index in meta; HIP-3 builder perps are 100000 + perp_dex_index * 10000 + index_in_meta (the
  dex's index in perpDexs, 1 for the first builder dex; testnet example test:ABC -> 110000).
  Orders are IOC limits (tif "Ioc"), maker orders ALO; stops are reduce-only stop-market triggers, tpsl "sl", isMarket true, their
  worst price 10 % past the trigger (exch_stops.TRIGGER_SLIPPAGE); $10 minimum for openings (mainnet.MIN_ORDER_USD); APEX never pays a
  builder fee, so no "builder" field is ever built. The mainnet signer allows "order" and "cancelByCloid" only (mainnet.py:83): those
  are the only exchange actions built here, so the router's leverage field is not sent (a market's leverage is the account's own
  setting; updateLeverage is not an action this transport signs).

Money is Decimal end to end. A float or bool is refused at the door, as are NaN, Inf, zero and negative sizes and prices, and numbers
outside 1e-18 to 1e18 or longer than MAX_DIGITS digits. Venue JSON is parsed with parse_float=Decimal; NaN/Infinity constants and
duplicate keys make an answer malformed.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, ROUND_UP, Context, Decimal, InvalidOperation, localcontext
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import urlsplit

LIVE_ORDER_CAPABLE = False            # no live entry point imports this module; flipping it is the owner's Lane B promotion
EXECUTION_MODE = "DISARMED_UNWIRED"

VENUE_HL = "hyperliquid"
HL_ARMED_ENV = "APEX_HL_UNIVERSAL_LIVE_ARMED"     # the router's own switch: only the exact value "1" arms
HL_MAINNET_URL = "https://api.hyperliquid.xyz"
HL_TESTNET_URL = "https://api.hyperliquid-testnet.xyz"
HL_HOSTS = frozenset({"api.hyperliquid.xyz", "api.hyperliquid-testnet.xyz"})
HIP3_DEXES = frozenset({"xyz"})       # builder dexes openings may go to (exch_stops.DEXES); reductions on any known market always go

PERP_MAX_DECIMALS, SPOT_MAX_DECIMALS = 6, 8
PRICE_SIG_FIGS = 5
HIP3_BASE, HIP3_DEX_STRIDE = 100_000, 10_000
MIN_ORDER_USD = Decimal("10")          # mainnet.MIN_ORDER_USD; a reduce-only close below it is taken by the venue (HL_EDGE 67)
TRIGGER_SLIPPAGE = Decimal("0.1")     # exch_stops.TRIGGER_SLIPPAGE: a market stop's worst price, 10 % past its trigger
ACCOUNT_MODES = frozenset({"default", "disabled", "unifiedAccount"})     # mainnet.MODES_OK; portfolio margin is not measured
UNIFIED = "unifiedAccount"
MAX_RESPONSE_CHARS = 2_000_000
MAX_NUM_CHARS, MAX_DIGITS = 64, 40
MIN_ADJ, MAX_ADJ, MIN_EXP = -18, 18, -30
EXACT = Context(prec=100)

# What was not read from the venue's own pages for this module and must be confirmed on the testnet before the owner arms it.
UNVERIFIED_VENUE_SPECS = (
    "orderStatus by cloid for a HIP-3 (dex:COIN) order is asked without a dex field, as reconcile.py asks it; confirm it finds xyz orders",
    "a reduce-only stop-market trigger's worst price (p) is set 10 % past the trigger as ccxt does; the API page does not say it is read",
)

BUY, SELL = "buy", "sell"
_CLOID_HL = re.compile(r"0x[0-9a-f]{32}")
_ADDR = re.compile(r"0x[0-9a-fA-F]{40}")
_DEX = re.compile(r"[a-z][a-z0-9]{0,7}")
_COIN = re.compile(r"[A-Za-z0-9]{1,24}")
_SIG_HEX = re.compile(r"0x[0-9a-fA-F]{1,64}")

# Header and field names whose VALUES never leave this process in a message (T4). Matching is case-insensitive.
SECRET_FIELDS = ("api_key", "apikey", "api-key", "secret", "api_secret", "passphrase", "signature", "x-mbx-apikey",
                 "x-bapi-api-key", "x-bapi-sign", "ok-access-key", "ok-access-sign", "ok-access-passphrase", "private_key")
_SECRET_KV = re.compile(
    r"(?i)(['\"]?(?:api[_-]?key|api[_-]?secret|secret|passphrase|signature|x-mbx-apikey|x-bapi-api-key|x-bapi-sign|ok-access-key|"
    r"ok-access-sign|ok-access-passphrase|private[_-]?key)['\"]?\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,&}]+)")


# ------------------------------------------------------------------------------------------------ errors (all scrubbed)
class TransportError(RuntimeError):
    """Base of every transport error. Its message is scrubbed of credentials before it is built."""


class DisarmedHttpBlocked(TransportError):
    """The wire is off (allow_network not True, or no http callable), or an opening met a disarmed transport. Nothing was sent."""


class PreSendRefusal(TransportError):
    """The order was refused before anything was built for the network (rounding, minimum, unknown market, no signer...)."""


class VenueUnknownError(TransportError):
    """The request may have reached the venue and its outcome is not known (timeout, 5xx, unreadable answer): settle by lookup."""


class VenueHttpError(TransportError):
    """The venue answered with an error that establishes the request was not carried out (a 4xx, a refusal code)."""

    def __init__(self, message: str, http_status: int = 0, code: str = ""):
        super().__init__(message)
        self.http_status, self.code = http_status, code


class MalformedVenueResponse(TransportError):
    """An answer that is not the venue's documented shape: never read as a fill, a refusal or a balance."""


class ClockSkewError(TransportError):
    """This PC's clock is too far from the venue's: signed requests are refused until it is back within bounds."""


def scrub(text: Any, secrets: Iterable[str] = ()) -> str:
    """text with every credential value replaced by ***: each known secret string, and the value after any secret-looking field name
    (api_key=..., "signature": "...", X-MBX-APIKEY: ...). Bounded to 300 characters."""
    s = str(text)
    for sec in secrets:
        if isinstance(sec, str) and len(sec) >= 4:
            s = s.replace(sec, "***")
    s = _SECRET_KV.sub(lambda m: m.group(1) + "***", s)
    return s if len(s) <= 300 else s[:297] + "..."


def mask_address(addr: str) -> str:
    """0x1234...abcd: enough to tell accounts apart in a log, never the whole address (viewer rule)."""
    return f"{addr[:6]}...{addr[-4:]}" if isinstance(addr, str) and len(addr) >= 12 else "0x?"


# ------------------------------------------------------------------------------------------------ exact numbers
def to_dec(x: Any, name: str = "value") -> Decimal:
    """x as a finite Decimal of sane size (as hl_universal_router.dec). A float, a bool, NaN, Inf, an oversized number or anything that
    is not a number raises ValueError."""
    if isinstance(x, (bool, float)) or not isinstance(x, (Decimal, int, str)):
        raise ValueError(f"{name}: a {type(x).__name__} is not accepted (Decimal or str)")
    if (isinstance(x, str) and len(x) > MAX_NUM_CHARS) or (isinstance(x, int) and x.bit_length() > 64):
        raise ValueError(f"{name}: too long to be a price or a size")
    try:
        d = Decimal(x.strip() if isinstance(x, str) else x)
    except (InvalidOperation, ValueError):
        raise ValueError(f"{name}: {str(x)[:40]!r} is not a number") from None
    if not d.is_finite():
        raise ValueError(f"{name}: {str(x)[:40]!r} is not finite")
    _, digits, exp = d.as_tuple()
    if len(digits) > MAX_DIGITS or not isinstance(exp, int) or exp < MIN_EXP or (d and not MIN_ADJ <= d.adjusted() <= MAX_ADJ):
        raise ValueError(f"{name}: {str(x)[:40]!r} is outside the sane range")
    return d


def pos_dec(x: Any, name: str = "value") -> Decimal:
    d = to_dec(x, name)
    if d <= 0:
        raise ValueError(f"{name}: {str(x)[:40]!r} is not above zero")
    return d


def nonneg_dec(x: Any, name: str = "value") -> Decimal:
    d = to_dec(x, name)
    if d < 0:
        raise ValueError(f"{name}: {str(x)[:40]!r} is below zero")
    return d


def wire(d: Decimal) -> str:
    """The venue's spelling of a number: plain digits, no exponent, no trailing zeros, no trailing point ("100", "0.0012", "97000.5").
    Exact: nothing is rounded here (Decimal.normalize would cut to the context's digits)."""
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _int_arg(v: Any, name: str, lo: int, hi: int) -> int:
    if type(v) is not int or not lo <= v <= hi:
        raise ValueError(f"{name} must be an int from {lo} to {hi}, not {v!r}")
    return v


def _side(side: Any) -> str:
    if side not in (BUY, SELL):
        raise ValueError(f"side must be 'buy' or 'sell', not {side!r}")
    return side


# ------------------------------------------------------------------------------------------------ Hyperliquid precision
def round_hl_size(qty: Any, sz_decimals: int, *, round_up: bool = False) -> Decimal:
    """qty cut to the market's szDecimals. ROUND_DOWN unless round_up (only ever asked for a reduction the caller has bounded):
    an opening's size never rounds up. May return 0, which the caller refuses."""
    q = pos_dec(qty, "qty")
    _int_arg(sz_decimals, "sz_decimals", 0, SPOT_MAX_DECIMALS)
    with localcontext(EXACT):
        return q.quantize(Decimal(1).scaleb(-sz_decimals), rounding=ROUND_UP if round_up else ROUND_DOWN)


def hl_max_price_decimals(sz_decimals: int, *, is_perp: bool = True) -> int:
    top = PERP_MAX_DECIMALS if is_perp else SPOT_MAX_DECIMALS
    return top - _int_arg(sz_decimals, "sz_decimals", 0, top)


def _price_rounding(side: str, aggressive: bool) -> str:
    """Passive: a buy rounds down and a sell up, so the signed limit is never worse than the router's. Aggressive (through the book):
    the reverse, for a worst-price field that must keep its full tolerance."""
    down = (side == BUY) != aggressive
    return ROUND_FLOOR if down else ROUND_CEILING


def round_hl_price(px: Any, sz_decimals: int, *, is_perp: bool = True, side: str = BUY, aggressive: bool = False) -> Decimal:
    """px rounded to what Hyperliquid accepts: at most 5 significant figures and at most (6 perps | 8 spot) - szDecimals decimals; an
    integer price is always accepted, so the step is never coarser than 1. Rounded passively for `side` (a buy never pays more, a
    sell never takes less) unless aggressive. Raises ValueError when nothing above zero is left."""
    p = pos_dec(px, "price")
    _side(side)
    max_dec = hl_max_price_decimals(sz_decimals, is_perp=is_perp)
    with localcontext(EXACT):
        if p == p.to_integral_value():
            return p.quantize(Decimal(1))
        q_sig = Decimal(1).scaleb(p.adjusted() - PRICE_SIG_FIGS + 1)
        q_dec = Decimal(1).scaleb(-max_dec)
        step = min(max(q_sig, q_dec), Decimal(1))
        out = p.quantize(step, rounding=_price_rounding(side, aggressive))
    if out <= 0:
        raise ValueError(f"price {wire(p)} rounds to nothing at {max_dec} decimals")
    return out


def hl_price_ok(px: Decimal, sz_decimals: int, *, is_perp: bool = True) -> bool:
    """The venue's rule as a predicate (tests, and a last check before signing)."""
    try:
        max_dec = hl_max_price_decimals(sz_decimals, is_perp=is_perp)
    except ValueError:
        return False
    if not isinstance(px, Decimal) or not px.is_finite() or px <= 0:
        return False
    if px == px.to_integral_value():
        return True
    s = wire(px)
    decimals = len(s.split(".", 1)[1]) if "." in s else 0
    sig = len(s.replace(".", "").lstrip("0"))
    return sig <= PRICE_SIG_FIGS and decimals <= max_dec


def hip3_asset_id(dex_index: int, local_index: int) -> int:
    """A HIP-3 builder perp's asset id: 100000 + perp_dex_index * 10000 + index_in_meta (Hyperliquid docs, "Asset IDs"). perp_dex_index
    is the dex's place in perpDexs, whose entry 0 is the native universe, so a builder dex is 1 or more."""
    _int_arg(dex_index, "dex_index", 1, 9_990)
    _int_arg(local_index, "local_index", 0, HIP3_DEX_STRIDE - 1)
    return HIP3_BASE + dex_index * HIP3_DEX_STRIDE + local_index


def split_symbol(symbol: Any) -> Tuple[str, str]:
    """("", "BTC") for a native perp, ("xyz", "TSLA") for a builder one. Anything else raises ValueError."""
    if not isinstance(symbol, str):
        raise ValueError("symbol must be a string")
    dex, sep, coin = symbol.partition(":")
    if not sep:
        dex, coin = "", symbol
    if (sep and not _DEX.fullmatch(dex)) or not _COIN.fullmatch(coin):
        raise ValueError(f"{symbol[:40]!r} is not a Hyperliquid perp (COIN or dex:COIN)")
    return dex, coin


@dataclass(frozen=True)
class HLMarket:
    """One market as the venue's meta states it: its router symbol ("BTC", "xyz:TSLA"), asset id and szDecimals. Validated when built:
    a native perp's id is under 10000; a builder perp's id is 100000 + k*10000 + i with k >= 1."""
    symbol: str
    asset: int
    sz_decimals: int

    def __post_init__(self) -> None:
        dex, _ = split_symbol(self.symbol)
        _int_arg(self.sz_decimals, "sz_decimals", 0, PERP_MAX_DECIMALS)
        if type(self.asset) is not int:
            raise ValueError(f"{self.symbol}: asset must be an int")
        if not dex and not 0 <= self.asset < HIP3_DEX_STRIDE:
            raise ValueError(f"{self.symbol}: a native perp's asset id {self.asset} must be its meta index (0 to 9999)")
        if dex and not (self.asset >= HIP3_BASE + HIP3_DEX_STRIDE and self.asset < HIP3_BASE + 9_991 * HIP3_DEX_STRIDE):
            raise ValueError(f"{self.symbol}: a builder perp's asset id {self.asset} is not 100000 + dex_index*10000 + index")

    @property
    def dex(self) -> str:
        return split_symbol(self.symbol)[0]


def hl_markets_from_meta(meta: Mapping[str, Any], *, dex: str = "", dex_index: int = 0) -> Dict[str, HLMarket]:
    """Markets from the venue's own `meta` answer ({"type": "meta"} for the native dex, {"type": "meta", "dex": d} for a builder dex):
    asset = index in universe for the native dex, hip3_asset_id(dex_index, index) for a builder dex. A universe name may be "TSLA" or
    "xyz:TSLA" (its dex must then be this one). Delisted markets are kept: they may still need a flatten."""
    if dex:
        if not _DEX.fullmatch(dex):
            raise ValueError(f"{dex!r} is not a dex name")
        _int_arg(dex_index, "dex_index", 1, 9_990)
    elif dex_index != 0:
        raise ValueError("the native dex has dex_index 0")
    uni = meta.get("universe") if isinstance(meta, Mapping) else None
    if not isinstance(uni, list) or not uni:
        raise MalformedVenueResponse("meta carries no universe")
    out: Dict[str, HLMarket] = {}
    for i, row in enumerate(uni):
        if not isinstance(row, Mapping) or not isinstance(row.get("name"), str):
            raise MalformedVenueResponse(f"meta universe entry {i} has no name")
        name = row["name"]
        d, coin = split_symbol(name) if ":" in name else (dex, name)
        if d != dex:
            raise MalformedVenueResponse(f"meta universe entry {i} names dex {d!r}, read as {dex!r}")
        symbol = f"{dex}:{coin}" if dex else coin
        asset = hip3_asset_id(dex_index, i) if dex else i
        if symbol in out:
            raise MalformedVenueResponse(f"meta universe names {symbol} twice")
        out[symbol] = HLMarket(symbol, asset, row.get("szDecimals"))
    return out


def _check_markets(markets: Union[Mapping[str, HLMarket], Iterable[HLMarket]]) -> Dict[str, HLMarket]:
    rows = list(markets.values()) if isinstance(markets, Mapping) else list(markets)
    if isinstance(markets, Mapping) and any(k != m.symbol for k, m in markets.items() if isinstance(m, HLMarket)):
        raise ValueError("markets must map each symbol to its own HLMarket")
    out: Dict[str, HLMarket] = {}
    seen: Dict[int, str] = {}
    for m in rows:
        if not isinstance(m, HLMarket):
            raise ValueError("markets must hold HLMarket rows")
        if m.symbol in out or m.asset in seen:
            raise ValueError(f"{m.symbol}: symbol or asset id {m.asset} appears twice (also {seen.get(m.asset)})")
        out[m.symbol], seen[m.asset] = m, m.symbol
    return out


# ------------------------------------------------------------------------------------------------ venue JSON
def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a number a venue sends")


def _unique(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    d: Dict[str, Any] = {}
    for k, v in pairs:
        if k in d:
            raise ValueError(f"duplicate key {k[:40]!r}")
        d[k] = v
    return d


def parse_venue_json(text: Any, secrets: Iterable[str] = ()) -> Any:
    """A venue's answer as data: floats as Decimal, NaN/Infinity and duplicate keys refused, at most MAX_RESPONSE_CHARS."""
    if isinstance(text, (bytes, bytearray)):
        try:
            text = bytes(text).decode("utf-8")
        except UnicodeDecodeError:
            raise MalformedVenueResponse("answer is not UTF-8") from None
    if not isinstance(text, str) or len(text) > MAX_RESPONSE_CHARS:
        raise MalformedVenueResponse("answer is not text of a sane size")
    try:
        return json.loads(text, parse_float=Decimal, parse_constant=_no_constant, object_pairs_hook=_unique)
    except (ValueError, RecursionError) as e:
        raise MalformedVenueResponse(scrub(f"answer is not JSON: {e}", secrets)) from None


def http_answer(raw: Any) -> Tuple[int, Any]:
    if not (isinstance(raw, tuple) and len(raw) == 2 and type(raw[0]) is int):
        raise MalformedVenueResponse("http callable must return (status:int, body:str)")
    return raw[0], raw[1]


HttpRequest = Callable[[str, str, Mapping[str, str], Optional[str]], Tuple[int, str]]     # (method, url, headers, body) -> (status, text)


def urllib_http_client(*, timeout_ms: int = 10_000) -> HttpRequest:
    """A plain standard-library HTTPS client for wiring, never a default: nothing here calls it unless the owner passes it in. https
    only, one request per call, no retry, never a redirect (a redirect would carry the signed headers to another host: it comes back
    as its 3xx status), at most MAX_RESPONSE_CHARS read. Returns (status, text) for every HTTP status."""
    import urllib.error
    import urllib.request
    _int_arg(timeout_ms, "timeout_ms", 100, 60_000)

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a: Any, **k: Any) -> None:
            return None

    opener = urllib.request.build_opener(_NoRedirect())

    def call(method: str, url: str, headers: Mapping[str, str], body: Optional[str]) -> Tuple[int, str]:
        if not isinstance(url, str) or not url.startswith("https://"):
            raise DisarmedHttpBlocked("HTTPS_ONLY")
        req = urllib.request.Request(url, data=None if body is None else body.encode("utf-8"), headers=dict(headers), method=method)
        try:
            with opener.open(req, timeout=timeout_ms / 1000) as r:                     # https venue hosts only (check_base_url)
                return int(r.status), r.read(MAX_RESPONSE_CHARS + 1).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            with e:
                return int(e.code), e.read(MAX_RESPONSE_CHARS + 1).decode("utf-8", "replace")
    return call


def as_http_post(http_request: HttpRequest) -> Callable[[str, Mapping[str, str], str], Tuple[int, str]]:
    """The (url, headers, body) POST callable HLUniversalTransport takes, from a (method, url, headers, body) client."""
    return lambda url, headers, body: http_request("POST", url, headers, body)


@dataclass(frozen=True)
class VenueMarginSnapshot:
    """A venue account read in USD: equity_usd and used_margin_usd, stamped recv_ms on THIS machine's clock when it arrived. Field names
    match hl_universal_router.MarginSnapshot: MarginSnapshot(s.equity_usd, s.used_margin_usd, s.recv_ms) feeds DualGateRail.set_margin."""
    venue: str
    equity_usd: Decimal
    used_margin_usd: Decimal
    recv_ms: int
    detail: Tuple[Tuple[str, str], ...] = ()


class WireGate:
    """The two locks every transport here shares (module docstring): the wire for every byte, arming for every opening."""
    ARMED_ENV = ""

    def _init_gate(self, *, allow_network: Any, armed: Optional[bool], env: Optional[Mapping[str, str]], http: Optional[Callable]) -> None:
        if allow_network is not True and allow_network is not False:
            raise ValueError("allow_network must be True or False")
        if armed is not None and not isinstance(armed, bool):
            raise ValueError("armed must be True, False or None")
        if http is not None and not callable(http):
            raise ValueError("the http client must be callable")
        self.allow_network: bool = allow_network
        self._armed, self._env, self._client = armed, env, http

    @property
    def owner_armed(self) -> bool:
        if self._armed is not None:
            return self._armed
        return (os.environ if self._env is None else self._env).get(self.ARMED_ENV, "0") == "1"

    @property
    def wired(self) -> bool:
        return self.allow_network is True and self._client is not None

    def disarm(self) -> None:
        """Openings stop at once; reductions still go. There is no arm(): arming is the owner's, at construction or by ARMED_ENV."""
        self._armed = False

    def _require_wire(self) -> Callable:
        if self.allow_network is not True:
            raise DisarmedHttpBlocked("NETWORK_DISABLED: allow_network is False")
        if self._client is None:
            raise DisarmedHttpBlocked("NO_HTTP_CLIENT: no http callable was injected")
        return self._client

    def _require_opening_armed(self, risk_reducing: bool) -> None:
        if not risk_reducing and not self.owner_armed:
            raise DisarmedHttpBlocked(f"DISARMED: openings need {self.ARMED_ENV}=1 or armed=True")


def check_base_url(url: Any, hosts: FrozenSet[str]) -> str:
    if not isinstance(url, str):
        raise ValueError("base_url must be a string")
    u = urlsplit(url)
    if (u.scheme != "https" or (u.hostname or "") not in hosts or u.path not in ("", "/") or u.query or u.username or u.password
            or u.fragment or u.port):
        raise ValueError(f"base_url {url[:80]!r} is not an https venue host this transport knows ({sorted(hosts)})")
    return f"https://{u.hostname}"


def outcome_unknown_status(status: int) -> bool:
    """An HTTP status after which the request may or may not have been carried out: no final answer (< 200), a redirect (3xx: the
    signed request is never followed elsewhere), 408 Request Timeout, any 5xx. Never read as a refusal."""
    return status < 200 or 300 <= status < 400 or status == 408 or status >= 500


def refused_answer(reason: str, *, sent: bool, venue_status: str = "") -> Dict[str, Any]:
    """The router's answer for an order that did not go on the book. sent False: nothing left this process."""
    return {"status": "rejected", "filled_qty": "0", "sent": sent, "reason": reason[:200], "venue_status": venue_status[:80]}


# ------------------------------------------------------------------------------------------------ the transport
class HLUniversalTransport(WireGate):
    """Hyperliquid perps and HIP-3 builder perps for HLUniversalRouter: lookup_order_by_cloid, submit, cancel_by_cloid,
    place_stop_trigger, fetch_margin_snapshot. Disarmed and unwired by default (module docstring)."""
    ARMED_ENV = HL_ARMED_ENV
    VENUE = VENUE_HL

    def __init__(self, markets: Union[Mapping[str, HLMarket], Iterable[HLMarket]], *, user_address: str,
                 sign_action: Optional[Callable[[Mapping[str, Any], int, Optional[str]], Mapping[str, Any]]] = None,
                 http_post: Optional[Callable[[str, Mapping[str, str], str], Tuple[int, str]]] = None,
                 allow_network: bool = False, armed: Optional[bool] = None, env: Optional[Mapping[str, str]] = None,
                 base_url: str = HL_MAINNET_URL, allowed_dexes: Iterable[str] = HIP3_DEXES,
                 clock_ms: Optional[Callable[[], int]] = None, margin_dexes: Sequence[str] = ("", "xyz"),
                 min_order_usd: Decimal = MIN_ORDER_USD, trigger_slippage: Decimal = TRIGGER_SLIPPAGE,
                 vault_address: Optional[str] = None):
        self._init_gate(allow_network=allow_network, armed=armed, env=env, http=http_post)
        if not isinstance(user_address, str) or not _ADDR.fullmatch(user_address):
            raise ValueError("user_address must be 0x + 40 hex (the account the info reads are for)")
        if sign_action is not None and not callable(sign_action):
            raise ValueError("sign_action must be callable")
        # W62 B6: the signer hashes its vault into every action, so the posted vaultAddress must be that same vault (or both None);
        # trading a vault, the account the info reads and lookups are for is the vault itself. The decisive check is at signing
        # (_exchange passes the vault it posts; the signer refuses another): this one only catches a visible mismatch early, as a
        # wrapper (lambda, functools.partial) hides the signer's vault_address from it.
        if vault_address is not None and (not isinstance(vault_address, str) or not _ADDR.fullmatch(vault_address)
                                          or vault_address.lower() != user_address.lower()):
            raise ValueError("vault_address must be 0x + 40 hex and equal user_address (the vault is the traded account)")
        signer_vault = getattr(getattr(sign_action, "__self__", sign_action), "vault_address", None)
        if sign_action is not None and (signer_vault.lower() if isinstance(signer_vault, str) else "") != (vault_address or "").lower():
            raise ValueError("sign_action signs for a different vault than this transport posts (vaultAddress)")
        if isinstance(allowed_dexes, (str, bytes)) or any(not isinstance(d, str) or not _DEX.fullmatch(d) for d in allowed_dexes):
            raise ValueError("allowed_dexes must be a collection of dex names")
        if isinstance(margin_dexes, (str, bytes)) or any(d != "" and (not isinstance(d, str) or not _DEX.fullmatch(d))
                                                         for d in margin_dexes):
            raise ValueError("margin_dexes must be a collection of dex names ('' is the native dex)")
        if "" not in margin_dexes:
            raise ValueError("margin_dexes must include '' (the native dex): its accountValue is the perp value equity is checked against")
        if not (isinstance(min_order_usd, Decimal) and min_order_usd.is_finite() and min_order_usd >= 0):
            raise ValueError("min_order_usd must be a finite Decimal at or above 0")
        if not (isinstance(trigger_slippage, Decimal) and trigger_slippage.is_finite() and 0 < trigger_slippage < 1):
            raise ValueError("trigger_slippage must be a Decimal between 0 and 1")
        self.markets = _check_markets(markets)
        self.user_address = user_address
        self.base_url = check_base_url(base_url, HL_HOSTS)
        self.allowed_dexes = frozenset(allowed_dexes)
        self.margin_dexes = tuple(dict.fromkeys(margin_dexes))
        self.min_order_usd, self.trigger_slippage = min_order_usd, trigger_slippage
        self._sign = sign_action
        self.vault_address = None if vault_address is None else vault_address.lower()
        self.clock_ms: Callable[[], int] = clock_ms or (lambda: time.time_ns() // 1_000_000)
        self._nonce_lock = threading.Lock()
        self._last_nonce = 0

    def __repr__(self) -> str:
        return (f"HLUniversalTransport(user={mask_address(self.user_address)}, base_url={self.base_url!r}, markets={len(self.markets)}, "
                f"wired={self.wired}, armed={self.owner_armed}, signer={'set' if self._sign else 'none'})")

    __str__ = __repr__

    # ------------------------------------------------------------------ pure builders (no network)
    def market(self, symbol: Any) -> HLMarket:
        m = self.markets.get(symbol) if isinstance(symbol, str) else None
        if m is None:
            raise PreSendRefusal(f"UNKNOWN_MARKET:{str(symbol)[:40]}")
        return m

    def next_nonce(self) -> int:
        """This PC's ms clock, strictly increasing across calls (two actions in one ms never share a nonce)."""
        with self._nonce_lock:
            n = max(int(self.clock_ms()), self._last_nonce + 1)
            self._last_nonce = n
            return n

    @staticmethod
    def _cloid(c: Any) -> str:
        if not isinstance(c, str) or not _CLOID_HL.fullmatch(c):
            raise PreSendRefusal("BAD_CLOID: Hyperliquid takes 0x + 32 lowercase hex")
        return c

    def order_wire(self, order: Mapping[str, Any]) -> Dict[str, Any]:
        """One order entry {a, b, p, s, r, t, c} in the venue's key order, for kind "order" (IOC or ALO limit) or "stop_loss" (reduce-only
        stop-market trigger). Sizes rounded down, prices rounded per T2. Raises PreSendRefusal."""
        try:
            kind = order.get("kind", "order")
            m = self.market(order.get("symbol"))
            side = _side(order.get("side"))
            cloid = self._cloid(order.get("cloid"))
            if order.get("market_type", "perp") != "perp":
                raise PreSendRefusal("HL_TRANSPORT_PERPS_ONLY")
            if not isinstance(order.get("reduce_only", False), bool):
                raise PreSendRefusal("BAD_REDUCE_ONLY")
            sz = round_hl_size(order.get("qty"), m.sz_decimals)
            if sz <= 0:
                raise PreSendRefusal(f"SIZE_BELOW_LOT:{m.sz_decimals}dp")
            if kind == "order":
                reduce_only = order.get("reduce_only") is True
                px = round_hl_price(order.get("price"), m.sz_decimals, side=side)
                tif = order.get("tif", "Ioc")
                if tif not in ("Ioc", "Alo") or (tif == "Alo" and reduce_only):
                    raise PreSendRefusal(f"BAD_TIF:{str(tif)[:8]}")
                t: Dict[str, Any] = {"limit": {"tif": tif}}
            elif kind == "stop_loss":
                if order.get("reduce_only") is not True or order.get("tpsl", "sl") != "sl" or order.get("is_market", True) is not True:
                    raise PreSendRefusal("STOP_MUST_BE_REDUCE_ONLY_SL_MARKET")
                reduce_only = True
                trig = round_hl_price(order.get("trigger"), m.sz_decimals, side=side)
                with localcontext(EXACT):
                    worst = trig * (1 + self.trigger_slippage) if side == BUY else trig * (1 - self.trigger_slippage)
                    if side == SELL:                     # never below the finest price the venue takes (a tiny trigger's 10 %)
                        worst = max(worst, Decimal(1).scaleb(-hl_max_price_decimals(m.sz_decimals)))
                px = round_hl_price(worst, m.sz_decimals, side=side, aggressive=True)
                t = {"trigger": {"isMarket": True, "triggerPx": wire(trig), "tpsl": "sl"}}
            else:
                raise PreSendRefusal(f"UNKNOWN_KIND:{str(kind)[:20]}")
        except ValueError as e:
            raise PreSendRefusal(f"BAD_ORDER:{e}") from None
        if not hl_price_ok(px, m.sz_decimals):
            raise PreSendRefusal("PRICE_NOT_ON_TICK")
        if not reduce_only:
            if m.dex and m.dex not in self.allowed_dexes:
                raise PreSendRefusal(f"HIP3_DEX_NOT_ALLOWED:{m.dex}")
            with localcontext(EXACT):
                if sz * px < self.min_order_usd:
                    raise PreSendRefusal(f"BELOW_MIN_NOTIONAL:{wire(self.min_order_usd)}")
        return {"a": m.asset, "b": side == BUY, "p": wire(px), "s": wire(sz), "r": reduce_only, "t": t, "c": cloid}

    def build_order_action(self, order: Mapping[str, Any]) -> Dict[str, Any]:
        """The exchange action for one order or stop: {"type": "order", "orders": [wire], "grouping": "na"}. No builder field, ever."""
        return {"type": "order", "orders": [self.order_wire(order)], "grouping": "na"}

    def build_cancel_action(self, symbol: str, cloid: str) -> Dict[str, Any]:
        return {"type": "cancelByCloid", "cancels": [{"asset": self.market(symbol).asset, "cloid": self._cloid(cloid)}]}

    def order_status_request(self, cloid: str) -> Dict[str, Any]:
        return {"type": "orderStatus", "user": self.user_address, "oid": self._cloid(cloid)}

    def clearinghouse_request(self, dex: str = "") -> Dict[str, Any]:
        return {"type": "clearinghouseState", "user": self.user_address, **({"dex": dex} if dex else {})}

    # ------------------------------------------------------------------ network
    def _post(self, path: str, body: Mapping[str, Any]) -> Any:
        """One POST through the injected client. Transport errors and 5xx raise VenueUnknownError; a 4xx raises VenueHttpError; an
        unreadable answer raises MalformedVenueResponse. Messages are scrubbed."""
        http = self._require_wire()
        text = json.dumps(body, separators=(",", ":"))
        try:
            status, raw = http_answer(http(self.base_url + path, {"Content-Type": "application/json"}, text))
        except TransportError:
            raise
        except Exception as e:                       # requests/urllib raise many types: the outcome is not known
            raise VenueUnknownError(scrub(f"{path}: {type(e).__name__}")) from None
        if outcome_unknown_status(status):
            raise VenueUnknownError(f"{path}: HTTP {status}")
        if status >= 400:
            raise VenueHttpError(f"{path}: HTTP {status}: {scrub(str(raw))[:120]}", status)
        return parse_venue_json(raw)

    def _info(self, body: Mapping[str, Any]) -> Any:
        return self._post("/info", body)

    def _exchange(self, action: Dict[str, Any]) -> Any:
        if self._sign is None:
            raise PreSendRefusal("NO_SIGNER: sign_action was not injected")
        nonce = self.next_nonce()
        try:
            sig = self._sign(action, nonce, self.vault_address)
        except Exception as e:
            raise PreSendRefusal(f"SIGNER_FAILED:{type(e).__name__}") from None
        if not (isinstance(sig, Mapping) and isinstance(sig.get("r"), str) and isinstance(sig.get("s"), str)
                and _SIG_HEX.fullmatch(sig["r"]) and _SIG_HEX.fullmatch(sig["s"]) and type(sig.get("v")) is int):
            raise PreSendRefusal("SIGNER_FAILED:malformed signature")
        return self._post("/exchange", {"action": action, "nonce": nonce, "signature": dict(sig), "vaultAddress": self.vault_address})

    # ------------------------------------------------------------------ the router's protocol
    def lookup_order_by_cloid(self, venue: str, symbol: str, cloid: str) -> Optional[Mapping[str, Any]]:
        """{"status", "filled_qty"} for an order the venue knows under cloid, None when it does not; raises when it cannot be asked."""
        if venue != self.VENUE:
            raise PreSendRefusal(f"WRONG_VENUE:{str(venue)[:20]}")
        ans = self._info(self.order_status_request(cloid))
        if not isinstance(ans, Mapping):
            raise MalformedVenueResponse("orderStatus answer is not an object")
        kind = ans.get("status")
        if kind == "unknownOid":
            return None
        inner = ans.get("order")
        if kind != "order" or not isinstance(inner, Mapping) or not isinstance(inner.get("order"), Mapping):
            raise MalformedVenueResponse(f"orderStatus answered {str(kind)[:40]!r}")
        return order_status_answer(inner)

    def submit(self, order: Mapping[str, Any]) -> Mapping[str, Any]:
        """One order or stop (kind "stop_loss"), sent once. See the module docstring for every answer."""
        if not isinstance(order, Mapping):
            return refused_answer("BAD_ORDER:not a mapping", sent=False)
        if order.get("kind") == "stop_loss":
            return self.place_stop_trigger(order)
        return self._send_order(order)

    def place_stop_trigger(self, order: Mapping[str, Any]) -> Mapping[str, Any]:
        """The reduce-only stop-market trigger (tpsl "sl") the router places after an opening. Never held by arming (a reduction)."""
        if not isinstance(order, Mapping) or order.get("kind", "stop_loss") != "stop_loss":
            return refused_answer("BAD_ORDER:not a stop_loss", sent=False)
        return self._send_order({**order, "kind": "stop_loss"})

    def _send_order(self, order: Mapping[str, Any]) -> Mapping[str, Any]:
        try:
            if order.get("venue", self.VENUE) != self.VENUE:
                raise PreSendRefusal(f"WRONG_VENUE:{str(order.get('venue'))[:20]}")
            self._require_wire()
            action = self.build_order_action(order)
            self._require_opening_armed(action["orders"][0]["r"] is True)
            ans = self._exchange(action)
        except (DisarmedHttpBlocked, PreSendRefusal) as e:
            return refused_answer(f"{type(e).__name__}:{e}", sent=False)
        except VenueHttpError as e:
            return refused_answer(f"HTTP_{e.http_status}", sent=True)
        except MalformedVenueResponse as e:          # it went: an answer that cannot be read establishes nothing
            raise VenueUnknownError(str(e)) from None
        try:
            return exchange_order_answer(ans, Decimal(action["orders"][0]["s"]))
        except MalformedVenueResponse as e:
            raise VenueUnknownError(str(e)) from None

    def cancel_by_cloid(self, venue: str, symbol: str, cloid: str) -> Mapping[str, Any]:
        """One cancelByCloid. Never held by arming. The router reads the order back after it; this answer is only a note."""
        if venue != self.VENUE:
            raise PreSendRefusal(f"WRONG_VENUE:{str(venue)[:20]}")
        self._require_wire()
        ans = self._exchange(self.build_cancel_action(symbol, cloid))
        if not isinstance(ans, Mapping):
            raise MalformedVenueResponse("cancel answer is not an object")
        if ans.get("status") != "ok":
            return {"status": "rejected", "reason": scrub(str(ans.get("response")))[:120]}
        st = answer_statuses(ans)[0]
        if st == "success":
            return {"status": "canceled"}
        err = st.get("error") if isinstance(st, Mapping) else st
        return {"status": "rejected", "reason": scrub(str(err))[:120]}

    def fetch_margin_snapshot(self) -> VenueMarginSnapshot:
        """Equity and margin in use, as mainnet.account_read reads them: the account mode first (userAbstraction; only default, disabled
        and unifiedAccount are read). Plain: equity = native perp accountValue. Unified: equity = spot USDC total, refused when it does
        not cover the perp value. Used margin = totalMarginUsed summed over margin_dexes (unified: at least the USDC held). Any missing
        or non-finite figure raises."""
        mode = self._info({"type": "userAbstraction", "user": self.user_address})
        mode = mode.strip('"') if isinstance(mode, str) else mode
        if mode not in ACCOUNT_MODES:
            raise MalformedVenueResponse(f"account mode {str(mode)[:40]!r} is not one this transport reads")
        perp_value, used = Decimal(0), Decimal(0)
        detail: List[Tuple[str, str]] = [("mode", mode)]
        for dex in self.margin_dexes:
            st = self._info(self.clearinghouse_request(dex))
            ms = st.get("marginSummary") if isinstance(st, Mapping) else None
            if not isinstance(ms, Mapping):
                raise MalformedVenueResponse(f"clearinghouseState{'/' + dex if dex else ''} carries no marginSummary")
            try:
                av, mu = nonneg_dec(ms.get("accountValue"), "accountValue"), nonneg_dec(ms.get("totalMarginUsed"), "totalMarginUsed")
            except ValueError as e:
                raise MalformedVenueResponse(str(e)) from None
            with localcontext(EXACT):
                used += mu
                if not dex:
                    perp_value = av
            detail.append((f"accountValue{':' + dex if dex else ''}", wire(av)))
        if mode == UNIFIED:
            spot = self._info({"type": "spotClearinghouseState", "user": self.user_address})
            bal = spot.get("balances") if isinstance(spot, Mapping) else None
            if not isinstance(bal, list):
                raise MalformedVenueResponse("spotClearinghouseState carries no balances")
            rows = [b for b in bal if isinstance(b, Mapping) and b.get("coin") == "USDC"]
            try:
                with localcontext(EXACT):
                    usdc = sum((nonneg_dec(b.get("total"), "USDC.total") for b in rows), Decimal(0))
                    hold = sum((nonneg_dec(b.get("hold", "0"), "USDC.hold") for b in rows), Decimal(0))
            except ValueError as e:
                raise MalformedVenueResponse(str(e)) from None
            if usdc + 1 < perp_value:
                raise MalformedVenueResponse("unified account: spot USDC below the perp value; not reading an equity from it")
            equity, used = usdc, max(used, hold)         # the margin posted from the one USDC balance, as mainnet.account_read
            detail.append(("USDC.hold", wire(hold)))
        else:
            equity = perp_value
        if equity <= 0:
            raise MalformedVenueResponse("equity is not above zero")
        return VenueMarginSnapshot(self.VENUE, equity, used, int(self.clock_ms()), tuple(detail))


# ------------------------------------------------------------------------------------------------ answers -> the router's shape
_HL_OPEN = frozenset({"open", "triggered", "waitingForTrigger", "waitingForFill"})


def order_status_answer(inner: Mapping[str, Any]) -> Dict[str, Any]:
    """orderStatus's {"order": {..., origSz, sz}, "status": s} as {"status", "filled_qty"}: filled = origSz - sz (sz is what is left)."""
    o, st = inner["order"], str(inner.get("status") or "")
    try:
        orig, left = nonneg_dec(o.get("origSz"), "origSz"), nonneg_dec(o.get("sz"), "sz")
    except ValueError as e:
        raise MalformedVenueResponse(str(e)) from None
    with localcontext(EXACT):
        filled = orig - left
    if filled < 0:
        raise MalformedVenueResponse("orderStatus: more left than was ordered")
    if st == "filled":
        out = {"status": "filled", "filled_qty": wire(orig if left == 0 else filled)}
    elif st in _HL_OPEN:
        out = {"status": "partially_filled" if filled > 0 else "open", "filled_qty": wire(filled) if filled > 0 else None}
    elif st == "rejected" or st.endswith("Rejected"):
        out = {"status": "rejected", "filled_qty": wire(filled)}
    elif st == "canceled" or st.endswith("Canceled"):
        out = {"status": "canceled", "filled_qty": wire(filled)}
    else:
        out = {"status": "unknown", "filled_qty": None}
    out["venue_status"] = st[:60]
    return out


def answer_statuses(ans: Mapping[str, Any]) -> List[Any]:
    """response.data.statuses of an "ok" /exchange answer, each level checked; MalformedVenueResponse when any is missing or empty."""
    resp = ans.get("response")
    data = resp.get("data") if isinstance(resp, Mapping) else None
    sts = data.get("statuses") if isinstance(data, Mapping) else None
    if not isinstance(sts, list) or not sts:
        raise MalformedVenueResponse("exchange answer carries no statuses")
    return sts


def exchange_order_answer(ans: Any, sent_sz: Decimal) -> Dict[str, Any]:
    """The /exchange answer to one order as {"status", "filled_qty", "sent": True}. An answer that is not the venue's shape raises
    MalformedVenueResponse and one that establishes nothing VenueUnknownError (submit turns both into UNKNOWN for the router's lookup)."""
    if not isinstance(ans, Mapping):
        raise MalformedVenueResponse("exchange answer is not an object")
    if ans.get("status") == "err":
        return refused_answer(f"ACTION_REFUSED:{scrub(str(ans.get('response')))[:120]}", sent=True)
    if ans.get("status") != "ok":
        raise MalformedVenueResponse(f"exchange answer status {str(ans.get('status'))[:20]!r}")
    sts = answer_statuses(ans)
    if len(sts) != 1 or not isinstance(sts[0], (Mapping, str)):
        raise MalformedVenueResponse("exchange answer carries no single order status")
    st = sts[0]
    if isinstance(st, str):
        if st in ("waitingForFill", "waitingForTrigger"):
            return {"status": "resting", "filled_qty": None, "sent": True, "venue_status": st}
        raise VenueUnknownError(f"exchange status {st[:40]!r}")
    if "error" in st:
        return refused_answer(f"ORDER_REFUSED:{scrub(str(st.get('error')))[:120]}", sent=True)
    if isinstance(st.get("filled"), Mapping):
        try:
            tot = nonneg_dec(st["filled"].get("totalSz"), "totalSz")
        except ValueError:
            raise VenueUnknownError("filled without a readable totalSz") from None
        if tot <= 0:
            raise VenueUnknownError("filled with a zero size")
        return {"status": "filled" if tot >= sent_sz else "partially_filled", "filled_qty": wire(tot), "sent": True,
                "sent_qty": wire(sent_sz)}
    if isinstance(st.get("resting"), Mapping):
        return {"status": "resting", "filled_qty": None, "sent": True, "sent_qty": wire(sent_sz)}
    raise VenueUnknownError("exchange status not understood")
