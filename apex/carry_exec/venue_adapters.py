"""OKX and Bybit linear-perp legs for the carry pair: fail-closed parity seams, paper/shadow only. No order leaves this process.

Same leg protocol as hl_perp.HlPerp / binance_spot.BinanceSpot (rules, book, stamp, send, lookup, healthy). Rules are exact Decimals
from the venue's instrument strings (float, NaN, Inf, bool or non-positive refused; OKX sizes in contracts of ctVal). Books come only
from ws_book_cache.BookCache (connected, in order, fresh on the local monotonic clock, post-fill min_ts_ms floor): no REST, no URL, so a
miss refuses. Client ids are engine.client_id(<venue>, ...); send() looks an id up first and never builds it twice. LIVE_ORDER_CAPABLE
is False and there is no transport, signer or key here: send() rounds and checks the IOC exactly (the limit never passes its band),
keeps the venue payload for shadow parity and answers UNSENT. Going live is a separate owner-approved Lane B PR.
transfer_advisory(): read-only rebalance ADVICE (Hard Line 2: zero fund moves); owner execution only, never automated.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Tuple

from apex import venue_profiles as vp
from apex.fund import carry_forward_book as cfb

from . import engine as E
from . import gate
from . import ws_book_cache as W

LIVE_ORDER_CAPABLE = False
EXECUTION_MODE = "PAPER_SHADOW_ONLY"
OKX, BYBIT = "okx", "bybit"
MAX_SLIP_BP = Decimal("100")                      # the shared HL path's 100 bp band: no reference or limit further from the book
GREEN, AMBER, RED, UNREAD = "GREEN", "AMBER", "RED", "UNREAD"
ZERO, ONE = E.ZERO, E.ONE


def _pos(x: Any, what: str, allow_zero: bool = False) -> Decimal:
    """A venue field as an exact Decimal, positive (or >= 0 with allow_zero). Floats and bools are refused, never rounded."""
    if isinstance(x, bool) or not isinstance(x, (str, int, Decimal)):
        raise E.DataError(f"{what}: not a decimal string ({type(x).__name__})")
    d = E.D(x)
    if d < 0 or (d == 0 and not allow_zero):
        raise E.DataError(f"{what}: {x!r} is not positive")
    return d


class _ShadowPerp:
    venue = ""

    def __init__(self, books: W.BookCache, mono_ms: Callable[[], int], wall_ms: Callable[[], int], max_book_age_ms: int = W.MAX_BOOK_AGE_MS):
        if not isinstance(books, W.BookCache):
            raise TypeError("books must be a ws_book_cache.BookCache")
        self.books, self.mono_ms, self.wall_ms = books, mono_ms, wall_ms
        self.max_book_age_ms = min(int(max_book_age_ms), W.MAX_BOOK_AGE_MS)
        self._cloid = re.compile(vp.profile(self.venue).cloid_alphabet)
        self._rules: Dict[str, Tuple[E.Rules, Decimal]] = {}      # symbol -> (rules in base units, base per order unit)
        self._min_ts: Dict[str, int] = {}
        self._shadow: Dict[str, Dict[str, Any]] = {}              # cloid -> the payload that would have been sent
        self.rejected = 0

    def __repr__(self) -> str:
        return f"{type(self).__name__}(paper/shadow, {len(self._shadow)} recorded)"

    # -- rules and books
    def load_instruments(self, rows: Iterable[Mapping[str, Any]]) -> Dict[str, E.Rules]:
        """Rows not trading are evicted on refresh (their rules stay unread); a malformed trading row raises and changes nothing."""
        got: Dict[str, Tuple[E.Rules, Decimal]] = {}
        evict = set()
        for r in rows:
            if not isinstance(r, Mapping):
                continue
            one = self._instrument(r)
            if one is not None:
                got[one[0]] = one[1:]
                evict.discard(one[0])
            else:
                sym = r.get("instId") if self.venue == OKX else r.get("symbol")
                if isinstance(sym, str) and sym and sym not in got:
                    evict.add(sym)
        for s in evict:
            self._rules.pop(s, None)
        self._rules.update(got)
        return {s: v[0] for s, v in got.items()}

    def rules(self, coin: str, symbol: str = "") -> E.Rules:
        got = self._rules.get(symbol or coin)
        if got is None:
            raise E.DataError(f"{self.venue} {symbol or coin}: instrument rules unread or not trading")
        return got[0]

    def ingest(self, frame: Any, recv_ms: int) -> bool:
        """One WS push into the cache. False (counted) when it is not a book, malformed or out of order; nothing is merged."""
        try:
            got = self._parse(frame, int(recv_ms))
        except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
            got = None
        if got is None or not self.books.put(self.venue, got[0], W.DEPTH, got[1], seq=got[2]):
            self.rejected += 1
            return False
        return True

    def book(self, coin: str, symbol: str = "") -> E.Book:
        sym = symbol or coin
        b, why = self.books.lookup(self.venue, sym, int(self.mono_ms()), self.max_book_age_ms, min_ts_ms=self._min_ts.get(sym))
        if b is None:
            raise E.DataError(f"{self.venue} {sym} book {why}: refused (no REST fallback in a shadow seam)")
        return b

    def mark_fill(self, symbol: str) -> int:
        """After a fill or an unknown outcome on this venue: only books received from now on may price an order (PR #429)."""
        self._min_ts[symbol] = max(self._min_ts.get(symbol, 0), int(self.mono_ms()))
        return self._min_ts[symbol]

    def stamp(self) -> int:
        return int(self.wall_ms())

    def healthy(self) -> bool:
        return self.books.is_up(self.venue)

    # -- orders
    def order(self, it: E.Intent) -> Dict[str, Any]:
        """The venue payload for this intent, exactly rounded, or DataError."""
        if it.venue != self.venue or not isinstance(it.cloid, str) or not self._cloid.fullmatch(it.cloid):
            raise E.DataError(f"not a {self.venue} intent under a {self.venue} client id")
        if it.side not in (E.BUY, E.SELL) or (it.side == E.BUY) != it.reduce_only:
            raise E.DataError("a perp buy must be reduce-only, a sell must not (I4)")
        got = self._rules.get(it.symbol)
        if got is None:
            raise E.DataError(f"{self.venue} {it.symbol}: instrument rules unread or not trading")
        rules, unit = got
        if not all(isinstance(v, Decimal) and v.is_finite() for v in (it.qty, it.ref_px, it.slip_bp)):
            raise E.DataError("qty, ref_px and slip_bp must be finite Decimals")
        if it.qty <= 0 or it.ref_px <= 0 or not ZERO <= it.slip_bp <= MAX_SLIP_BP:
            raise E.DataError(f"qty and ref_px must be positive and slip_bp within 0..{MAX_SLIP_BP}")
        if E.floor_to(it.qty, rules.step) != it.qty or it.qty < rules.min_qty or (rules.max_qty is not None and it.qty > rules.max_qty):
            raise E.DataError(f"{cfb.S(it.qty)} is not whole lots of {cfb.S(rules.step)} within the venue's size limits")
        mid = self.book(it.coin, it.symbol).mid                    # a fresh, in-order book or nothing
        if abs(it.ref_px / mid - ONE) * E.BP > MAX_SLIP_BP:
            raise E.DataError(f"reference {cfb.S(it.ref_px)} is more than {MAX_SLIP_BP} bp off the fresh book's mid {cfb.S(mid)}")
        band = it.slip_bp / E.BP
        px = E.floor_to(it.ref_px * (ONE + band), rules.tick) if it.side == E.BUY else E.ceil_to(it.ref_px * (ONE - band), rules.tick)
        if px <= 0 or abs(px / mid - ONE) * E.BP > MAX_SLIP_BP or (not it.reduce_only and it.qty * px < rules.min_notional):
            raise E.DataError("the limit rounds to zero, passes the 100 bp mid band, or the opening is below minimum notional")
        size = it.qty / unit
        if size * unit != it.qty:
            raise E.DataError(f"{cfb.S(it.qty)} is not a whole number of order units of {cfb.S(unit)}")
        return self._payload(it, px, size)

    def send(self, it: E.Intent) -> E.Outcome:
        """Lookup first: an id already recorded is never built or recorded again. Otherwise the exact payload is kept for shadow parity
        and nothing is sent (LIVE_ORDER_CAPABLE is False): UNSENT, provably never executable."""
        if it.cloid in self._shadow:
            return self.lookup(it)
        try:
            payload = self.order(it)
        except (ValueError, TypeError, ArithmeticError) as e:     # DataError is a ValueError; InvalidOperation an ArithmeticError
            return E.Outcome(E.UNSENT, reason=f"refused: {str(e)[:160]}", via="guard")
        self._shadow[it.cloid] = payload
        return E.Outcome(E.UNSENT, reason=f"{self.venue} paper/shadow seam: payload recorded, nothing sent", via="shadow")

    def lookup(self, it: E.Intent) -> E.Outcome:
        """No transport exists here, so no id can have reached the venue: UNSENT, naming the shadow record when there is one."""
        known = it.cloid in self._shadow
        return E.Outcome(E.UNSENT, reason="shadow record: never sent" if known else "unknown here; this seam cannot send", via="lookup")

    def shadow_orders(self) -> Dict[str, Dict[str, Any]]:
        return {k: dict(v) for k, v in sorted(self._shadow.items())}


class OKXVenueAdapter(_ShadowPerp):
    """OKX USDT-margined linear SWAP (instType SWAP, ctType linear, state live); orders in contracts of ctVal, clOrdId as client id."""
    venue = OKX

    def _instrument(self, r: Mapping[str, Any]) -> Optional[Tuple[str, E.Rules, Decimal]]:
        inst = r.get("instId")
        if not isinstance(inst, str) or not inst:
            raise E.DataError("okx instrument without instId")
        if r.get("state") != "live" or r.get("instType", "SWAP") != "SWAP" or r.get("ctType", "linear") != "linear":
            return None
        ct, tick, lot, mn = (_pos(r.get(k), f"okx {inst} {k}") for k in ("ctVal", "tickSz", "lotSz", "minSz"))
        mx = r.get("maxLmtSz")
        return inst, E.Rules(lot * ct, mn * ct, ZERO, tick, None if mx in (None, "") else _pos(mx, f"okx {inst} maxLmtSz") * ct), ct

    def _parse(self, frame: Any, recv_ms: int):
        arg = frame.get("arg") if isinstance(frame, Mapping) else None
        got = self._rules.get(arg.get("instId")) if isinstance(arg, Mapping) else None
        return None if got is None else W.parse_okx_books(frame, recv_ms, got[1])     # no ctVal read: contracts cannot be sized

    def _payload(self, it: E.Intent, px: Decimal, size: Decimal) -> Dict[str, Any]:
        return {"instId": it.symbol, "tdMode": "cross", "side": it.side.lower(), "ordType": "ioc", "sz": cfb.S(size), "px": cfb.S(px),
                "clOrdId": it.cloid, "reduceOnly": it.reduce_only}


class BybitVenueAdapter(_ShadowPerp):
    """Bybit v5 linear perpetual (category linear, status Trading); orders in base units, orderLinkId as client id."""
    venue = BYBIT

    def _instrument(self, r: Mapping[str, Any]) -> Optional[Tuple[str, E.Rules, Decimal]]:
        sym, pf, lf = r.get("symbol"), r.get("priceFilter"), r.get("lotSizeFilter")
        if not isinstance(sym, str) or not sym:
            raise E.DataError("bybit instrument without symbol")
        if r.get("status") != "Trading" or r.get("contractType", "LinearPerpetual") != "LinearPerpetual":
            return None
        if not isinstance(pf, Mapping) or not isinstance(lf, Mapping):
            raise E.DataError(f"bybit {sym}: price or lot filter missing")
        mx, ntl = lf.get("maxOrderQty"), lf.get("minNotionalValue")
        return sym, E.Rules(_pos(lf.get("qtyStep"), f"bybit {sym} qtyStep"), _pos(lf.get("minOrderQty"), f"bybit {sym} minOrderQty"),
                            ZERO if ntl in (None, "") else _pos(ntl, f"bybit {sym} minNotionalValue", allow_zero=True),
                            _pos(pf.get("tickSize"), f"bybit {sym} tickSize"),
                            None if mx in (None, "") else _pos(mx, f"bybit {sym} maxOrderQty")), ONE

    def _parse(self, frame: Any, recv_ms: int):
        return W.parse_bybit_orderbook(frame, recv_ms)

    def _payload(self, it: E.Intent, px: Decimal, size: Decimal) -> Dict[str, Any]:
        return {"category": "linear", "symbol": it.symbol, "side": it.side.title(), "orderType": "Limit", "qty": cfb.S(size),
                "price": cfb.S(px), "timeInForce": "IOC", "orderLinkId": it.cloid, "reduceOnly": it.reduce_only}


# ------------------------------------------------------------------------------------------------ read-only transfer advisory
@dataclass(frozen=True)
class TransferAdvisory:
    """Owner-action-only advice. Hard Line 2: nothing in APEX moves funds on it, and it cannot be built claiming otherwise."""
    level: str
    utilization: Mapping[str, Decimal] = field(default_factory=dict)
    from_venue: Optional[str] = None
    to_venue: Optional[str] = None
    amount_usdc: Decimal = ZERO
    reason: str = ""
    requires_owner_execution: bool = True
    automated_transfer_capable: bool = False

    def __post_init__(self) -> None:
        if self.requires_owner_execution is not True or self.automated_transfer_capable is not False:
            raise ValueError("a transfer advisory is owner-action only: this code moves no funds (Hard Line 2)")


def transfer_advisory(venues: Mapping[str, Tuple[Any, Any]], amber_gap: Decimal = Decimal("0.20"), red_gap: Decimal = Decimal("0.40"),
                      venue_cap: Decimal = gate.MAX_VENUE_MARGIN_FRAC, step_usdc: Decimal = ONE,
                      max_usdc: Optional[Decimal] = None) -> TransferAdvisory:
    """venues: {venue: (margin used, equity)} in USDC. Pure and deterministic. RED when the utilization gap between the most and the least
    used venue reaches red_gap or any venue reaches venue_cap; AMBER at amber_gap; else GREEN. The advised amount takes both venues to
    their pooled utilization (never more than the source's free equity), floored to step_usdc and capped at max_usdc. Any unread, float,
    NaN, Inf, negative or zero-equity input answers UNREAD with no amount: never advice on blind data."""
    for v in (amber_gap, red_gap, venue_cap, step_usdc) + (() if max_usdc is None else (max_usdc,)):
        if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
            raise ValueError("thresholds, step_usdc and max_usdc must be finite positive Decimals")
    if not amber_gap < red_gap:
        raise ValueError("amber_gap must be below red_gap")
    if not isinstance(venues, Mapping):
        return TransferAdvisory(UNREAD, reason="venues must be a mapping: no advice on unread data")
    acct: Dict[str, Tuple[Decimal, Decimal]] = {}
    for v in sorted(venues):
        try:
            pair = venues[v]
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                raise ValueError(f"{v}: expected a 2-tuple of (margin used, equity)")
            acct[v] = (_pos(pair[0], f"{v} margin used", allow_zero=True), _pos(pair[1], f"{v} equity"))
        except (ValueError, TypeError, IndexError, KeyError) as e:
            return TransferAdvisory(UNREAD, reason=f"{str(e)[:120]}: no advice on unread data")
    if len(acct) < 2:
        return TransferAdvisory(UNREAD, reason="a rebalance needs two venues read")
    util = {v: u / e for v, (u, e) in acct.items()}
    hi, lo = max(sorted(util), key=util.__getitem__), min(sorted(util), key=util.__getitem__)
    gap = util[hi] - util[lo]
    level = RED if gap >= red_gap or util[hi] >= venue_cap else AMBER if gap >= amber_gap else GREEN
    pct = {v: (u * 100).quantize(Decimal("0.1")) for v, u in util.items()}
    if level == GREEN:
        return TransferAdvisory(GREEN, util, reason=f"utilization gap {(gap * 100).quantize(Decimal('0.1'))} pp: no transfer advised")
    (uh, eh), (ul, el) = acct[hi], acct[lo]                      # not GREEN: uh > 0
    cap_bound = min(venue_cap, ONE)
    if ul == 0:
        x = max(uh / amber_gap - eh, ZERO)                       # bring hi down to amber_gap without emptying an idle venue
        avail = max(el - max(step_usdc, el * Decimal("0.10")), ZERO)
    else:
        x = (uh * el - ul * eh) / (uh + ul)                      # both venues at the pooled (uh + ul) / (eh + el) afterwards
        avail = max(min(el - ul, el - ul / cap_bound), ZERO)     # never breach lo's venue_cap or free equity
    bound = min(x, avail, max_usdc) if max_usdc is not None else min(x, avail)
    amt = E.floor_to(max(bound, ZERO), step_usdc)
    if amt == 0:
        return TransferAdvisory(level, util, reason=f"{hi} {pct[hi]} % vs {lo} {pct[lo]} %: no transfer of {cfb.S(step_usdc)} USDC or more "
                                                    "evens the venues; reduce exposure instead")
    return TransferAdvisory(level, util, lo, hi, amt, f"{hi} {pct[hi]} % vs {lo} {pct[lo]} %: the owner may move {cfb.S(amt)} USDC "
                                                      f"{lo} -> {hi} by hand")
