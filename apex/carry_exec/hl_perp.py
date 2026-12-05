"""The Hyperliquid perp leg of the pair, on APEX's existing HL order path: ccxt.hyperliquid built the way the desk builds it
(CCXT_QUIET: no builder fee, no referrer), and every order through apex.desk.execution.send_batch, which signs the action with an
expiresAfter, checks the signed action field by field and the 100 bp price band, never resends, and looks an unanswered order up by
client id (orderStatus + userFillsByTime) before calling it unsent. This file adds no signing or sending of its own.

A restart's lookup of an order whose answer was never journaled uses the same lookup (execution._looked_up). Its "never sent" proof is
on HL's own clock (clearinghouseState.time), past the intent's wall time + the action's expiry (BATCH_EXPIRES_S) + the largest clock
offset send_batch may add (MAX_CLOCK_OFFSET_MS) + its settle time, so an action still in flight can never be mistaken for a dead one.

Testnet: the venue is apex.desk.execution.HyperliquidTestnetVenue (testnet URL check, plain-or-unified account check, markets loaded),
given this executor's OWN account (APEX_PAIR_HL_TESTNET_*), never the testnet copy's. Production is refused here unless the gate is open.
"""
from __future__ import annotations

import decimal
import time
from decimal import Decimal
from typing import Any, Callable, Dict, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from apex.desk import execution as X
from apex.fund import carry_forward_book as cfb

from . import engine as E
from . import gate

PROOF_MARGIN_MS = 2000


def _hosts(ex) -> set:
    urls = ex.urls.get("api", {}) if isinstance(getattr(ex, "urls", None), dict) else {}
    vals = urls.values() if isinstance(urls, dict) else [urls]
    return {(urlsplit(u).hostname or "").lower() for u in vals if isinstance(u, str)}


def shared_meter(bucket: str) -> Callable[[dict], None]:
    """Draw each HL request from the machine's shared request budget (apex.ratelimit, priority "trade": never waits, may overdraw)."""
    from apex import ratelimit as RL

    def meter(body: dict) -> None:
        w = RL.exchange_weight(1) if body.get("type") == "__exchange__" else RL.info_weight(body)
        RL.acquire(w, "trade", bucket=bucket, block=False)
    return meter


class HlPerp:
    venue = E.HL

    def __init__(self, ex, address: str, info: Callable[[dict], Any], wall_ms: Callable[[], int] = lambda: int(time.time() * 1000),
                 mono_ms: Callable[[], int] = lambda: int(time.monotonic() * 1000), sleep: Callable[[float], None] = time.sleep,
                 meter: Optional[Callable[[dict], None]] = None):
        hosts = _hosts(ex)
        if not hosts or not all(gate.hl_host_allowed(h) for h in hosts):
            raise gate.GateRefused(f"Hyperliquid hosts not allowed in this build: {sorted(hosts)}")
        if not address:
            raise gate.GateRefused("no Hyperliquid account address")
        self.ex, self.address, self._info = ex, address, info
        self.wall_ms, self.mono_ms, self.sleep = wall_ms, mono_ms, sleep
        self.meter = meter
        self._steps: Dict[str, Decimal] = {}
        self.last_error = ""

    @classmethod
    def testnet(cls, address: str, key: str, **kw) -> "HlPerp":
        """The executor's own testnet account through the desk's testnet venue (URL and account-mode checks, markets loaded)."""
        venue = X.HyperliquidTestnetVenue(env={"HL_TESTNET_ADDRESS": address, "HL_TESTNET_KEY": key})
        return cls(venue.ex, address, venue._lookup, **kw)

    def __repr__(self) -> str:
        return f"HlPerp({sorted(_hosts(self.ex))}, {self.address[:6]}...)"

    def _guard(self) -> None:
        hosts = _hosts(self.ex)
        if not hosts or not all(gate.hl_host_allowed(h) for h in hosts):
            raise gate.GateRefused("refusing to send: the exchange is not pointed at an allowed Hyperliquid host")

    def info(self, body: dict) -> Any:
        if self.meter is not None:
            self.meter(body)
        return self._info(body)

    # -- market data and rules
    def rules(self, coin: str, symbol: str = "") -> E.Rules:
        if coin not in self._steps:
            meta = self.info({"type": "meta"})
            for u in meta.get("universe") or ():
                if not u.get("isDelisted"):
                    self._steps[str(u["name"])] = Decimal(1).scaleb(-int(u["szDecimals"]))
        step = self._steps.get(coin)
        if step is None:
            raise E.DataError(f"{coin} is not a listed Hyperliquid perp")
        return E.Rules(step=step, min_qty=step, min_notional=E.HL_MIN_ORDER_USDC)

    def book(self, coin: str, symbol: str = "") -> E.Book:
        b = cfb.parse_hl_book(self.info({"type": "l2Book", "coin": coin}))
        return E.make_book(b["bids"], b["asks"], self.mono_ms(), b["t"])

    def stamp(self) -> int:
        return self.wall_ms()

    # -- account
    def state(self) -> Dict[str, Any]:
        return self.info({"type": "clearinghouseState", "user": self.address})

    def positions(self, st: Optional[Mapping[str, Any]] = None) -> Dict[str, Decimal]:
        """{coin: szi} of every open position. An answer without an assetPositions list is unread (DataError), never flat: a flat
        account answers with an empty list (#663 review P1-1)."""
        st = st if st is not None else self.state()
        aps = st.get("assetPositions") if isinstance(st, Mapping) else None
        if not isinstance(aps, list):
            raise E.DataError("clearinghouseState: no assetPositions list (an incomplete answer is unread, never flat)")
        out = {}
        for ap in aps:
            p = ap.get("position") or {}
            q = E.D(p.get("szi", "0"))
            if q != 0:
                out[str(p["coin"])] = q
        return out

    def account(self, st: Optional[Mapping[str, Any]] = None) -> Tuple[Decimal, Decimal]:
        """(accountValue, total notional) of the perp account, from clearinghouseState's marginSummary."""
        st = st if st is not None else self.state()
        ms = st.get("marginSummary") or {}
        av = E.D(ms.get("accountValue"))
        ntl = E.D(ms.get("totalNtlPos", "0"))
        if ntl == 0:
            for ap in st.get("assetPositions") or ():
                ntl += abs(E.D((ap.get("position") or {}).get("positionValue", "0")))
        return av, ntl

    def margin_used(self, st: Optional[Mapping[str, Any]] = None) -> Decimal:
        """marginSummary.totalMarginUsed (USDC): the HL side of the per-venue margin cap. Raises DataError when absent or not finite."""
        st = st if st is not None else self.state()
        used = E.D((st.get("marginSummary") or {}).get("totalMarginUsed"))
        if used < 0:
            raise E.DataError("totalMarginUsed is negative")
        return used

    def funding_rates(self) -> Dict[str, Decimal]:
        """The current hourly funding rate per perp, as published (metaAndAssetCtxs: universe[i].name with ctxs[i].funding). A coin
        whose rate is missing or not a finite number is left out: unread, never zero."""
        raw = self.info({"type": "metaAndAssetCtxs"})
        if not isinstance(raw, list) or len(raw) != 2 or not isinstance(raw[0], Mapping) or not isinstance(raw[1], list):
            raise E.DataError("metaAndAssetCtxs: unexpected shape")
        uni = raw[0].get("universe") or []
        if len(uni) != len(raw[1]):
            raise E.DataError("metaAndAssetCtxs: universe and contexts differ in length")
        out: Dict[str, Decimal] = {}
        for u, ctx in zip(uni, raw[1]):
            try:
                out[str(u["name"])] = E.D(ctx["funding"])
            except (KeyError, TypeError, E.DataError):
                continue
        return out

    def liquidation_prices(self, st: Optional[Mapping[str, Any]] = None) -> Dict[str, Decimal]:
        """Per-coin positive liquidationPx reported by clearinghouseState (empty when absent or unreadable)."""
        st = st if st is not None else self.state()
        out: Dict[str, Decimal] = {}
        for ap in st.get("assetPositions") or ():
            p = ap.get("position") or {}
            coin = p.get("coin")
            raw = p.get("liquidationPx")
            if not coin or raw in (None, ""):
                continue
            try:
                px = E.D(raw)
            except E.DataError:
                continue
            if px > 0:
                out[str(coin)] = px
        return out

    # -- orders
    def _leg(self, it: E.Intent) -> X.BatchLeg:
        sym = X._symbol(it.coin)
        with decimal.localcontext():
            amount = Decimal(str(self.ex.amount_to_precision(sym, float(it.qty))))
        if amount != it.qty:
            raise E.DataError(f"{it.coin}: ccxt rounds {it.qty} to {amount}; the steps disagree")
        with decimal.localcontext():
            price = float(self.ex.price_to_precision(sym, float(it.ref_px)))
        order = X.Order(it.coin, 1 if it.side == E.BUY else -1, float(it.qty), it.reduce_only, float(it.ref_px), it.cloid)
        return X.BatchLeg(order, sym, float(it.qty), price, slippage=str(it.slip_bp / E.BP))

    def send(self, it: E.Intent) -> E.Outcome:
        if it.venue != E.HL or it.qty <= 0 or (it.side == E.BUY) != it.reduce_only:
            return E.Outcome(E.UNSENT, reason="malformed HL intent (a perp buy must be reduce-only, a sell must not)")
        try:
            leg = self._leg(it)
        except (E.DataError, ValueError, KeyError, TypeError) as e:
            return E.Outcome(E.UNSENT, reason=f"not built: {e}", via="unbuilt")
        try:
            if self.meter is not None:
                self.meter({"type": "__exchange__"})
            r = X.send_batch(self.ex, [leg], self._guard, self.info, self.address, sleep=self.sleep, clock_ms=self.wall_ms)[0]
        except gate.GateRefused as e:
            return E.Outcome(E.UNSENT, reason=str(e), via="guard")
        return self._outcome(it, r)

    def _outcome(self, it: E.Intent, r: X.BatchResult) -> E.Outcome:
        if r.state == X.LEG_FILLED:
            filled = E.D(r.filled)
            if filled > it.qty:
                return E.Outcome(E.UNKNOWN, reason=f"filled {filled} is more than the {it.qty} sent", via=r.via)
            avg = E.D(r.avg) if r.avg is not None else None
            fee = E.D(r.fee) if r.fee is not None else (filled * (avg or it.ref_px) * Decimal("0.00045"))
            return E.Outcome(E.DONE, filled=filled, avg_px=avg, fee=fee, fee_ccy="USDC", status=r.status or "filled", via=r.via,
                             venue_order_id=r.oid, reason="" if r.fee is not None else "fee estimated at 4.5 bp")
        if r.state == X.LEG_REFUSED:
            return E.Outcome(E.DONE, status="refused", reason=r.error[:200], via=r.via, venue_order_id=r.oid)
        if r.state == X.LEG_UNSENT:
            return E.Outcome(E.UNSENT, reason=r.error[:200], via=r.via)
        return E.Outcome(E.UNKNOWN, reason=r.error[:200], via=r.via)

    def lookup(self, it: E.Intent) -> E.Outcome:
        try:
            leg = self._leg(it)
        except (E.DataError, ValueError, KeyError, TypeError) as e:
            return E.Outcome(E.UNKNOWN, reason=f"lookup not built: {e}", via="lookup")
        since = (it.ts_ms or self.wall_ms()) - 60_000
        try:
            r = X._looked_up(self.info, self.address, [leg], since)[0]
        except Exception as e:                                # the info read raises many types; the order stays unknown
            return E.Outcome(E.UNKNOWN, reason=f"lookup failed ({type(e).__name__})", via="lookup")
        if r is not None:
            return self._outcome(it, r)
        dead_at = (it.ts_ms or 0) + int(X.BATCH_EXPIRES_S * 1000) + X.MAX_CLOCK_OFFSET_MS + int(X.BATCH_SETTLE_S * 1000) + PROOF_MARGIN_MS
        try:
            t = E.D(self.state().get("time"))
        except Exception:                                     # no clock, no proof
            return E.Outcome(E.UNKNOWN, reason="not found; HL's clock unread", via="lookup")
        if it.ts_ms and t >= dead_at:
            return E.Outcome(E.UNSENT, reason="unknown to HL past the action's expiry on HL's clock", via="expired")
        return E.Outcome(E.UNKNOWN, reason="not found yet; the action may still land before its expiry", via="lookup")

    def healthy(self) -> bool:
        return True
