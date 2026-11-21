"""An in-memory Hyperliquid for the deterministic simulation (apex/sim/__init__.py). Sends nothing anywhere.

What it keeps, per venue (one for mainnet, one for the testnet)
  - a book per coin with price-time priority: makers' quotes regenerated around the coin's price path each simulated second (thin and
    sometimes one-sided on the testnet), and the accounts' own resting orders, which keep their place in the queue;
  - orders as Hyperliquid takes them on its exchange endpoint (ccxt builds the wire form): immediate-or-cancel, good-till-cancel and
    post-only limits, reduce-only, trigger orders (stop-market, triggered on the mark and filled within the price the order carries),
    the lot and tick rules (5 significant figures, 6 - szDecimals decimals, integer prices always), the $10 minimum (a reduce-only order
    that closes the whole position is taken below it), the margin check, cancels by client id;
  - positions, cross margin at each coin's leverage, liquidation at half the initial margin at the coin's top leverage, funding settled
    on every hour on the mark, and the unified account (the account's dollars are its spot USDC; the perp accountValue is the margin
    posted from them);
  - the info endpoint for every read the loops make: allMids, l2Book, meta, metaAndAssetCtxs, clearinghouseState,
    spotClearinghouseState, userAbstraction, userFillsByTime, extraAgents, openOrders, frontendOpenOrders, orderStatus,
    activeAssetData, fundingHistory, predictedFundings, candleSnapshot, borrowLendReserveState.

What it can be told to do (world.py decides, from the seed)
  fills listed late and out of order, a stale allMids, a restart that loses every open order but the triggers, a coin whose size step
  changes under a loop's loaded markets, duplicate client ids refused or taken (Hyperliquid's documentation does not say which: read
  2026-11-20, docs "Error responses" lists no duplicate-id error).

Prices are a function of time alone (a path fixed by the seed, one point a second), never of how many requests were made, so two runs
of one seed see the same market whatever the loop did.
"""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np

GRID_S = 1.0
TAKER_FEE, MAKER_FEE = 0.00045, 0.00015
MIN_NTL = 10.0
MAINT_SHARE = 0.5                     # maintenance margin: half the initial margin at the coin's top leverage
ERR = {
    "tick": "Price must be divisible by tick size.",
    "size": "Order has invalid size.",
    "min": "Order must have minimum value of $10.",
    "margin": "Insufficient margin to place order.",
    "ro": "Reduce only order would increase position.",
    "alo": "Post only order would have immediately matched, bbo was {bbo}.",
    "ioc": "Order could not immediately match against any resting orders.",
    "trigger": "Invalid TP/SL price.",
    "cancel": "Order was never placed, already canceled, or filled.",
    "dup": "Duplicate client order id (sim: the venue's behaviour for a reused id is not documented).",
    "asset": "Invalid asset.",
    "expired": "Action expired.",
}


def px_decimals(px: float, sz_dec: int, max_decimals: int = 6) -> int:
    """The decimals a price may carry on Hyperliquid: 5 significant figures, at most max_decimals - szDecimals."""
    maxd = max_decimals - sz_dec
    if not px > 0:
        return max(0, maxd)
    if px >= 1:
        return max(0, min(maxd, 5 - len(str(int(px)))))
    z = -int(math.floor(math.log10(px))) - 1
    return max(0, min(maxd, z + 5))


def valid_px(px: float, sz_dec: int) -> bool:
    if not (math.isfinite(px) and px > 0):
        return False
    if abs(px - round(px)) < 1e-9 * max(1.0, px):     # integer prices are always allowed
        return True
    d = px_decimals(px, sz_dec)
    x = px * 10 ** d
    return abs(x - round(x)) < 1e-6 * max(1.0, abs(x)) * 1e-3 + 1e-6


def round_px(px: float, sz_dec: int, how: str = "near") -> float:
    d = px_decimals(px, sz_dec)
    k = 10 ** d
    f = {"near": round, "down": math.floor, "up": math.ceil}[how]
    out = f(px * k - (1e-9 if how == "up" else -1e-9 if how == "down" else 0)) / k
    return float(out) if out > 0 else float(1 / k)


def valid_sz(sz: float, sz_dec: int) -> bool:
    if not (math.isfinite(sz) and sz > 0):
        return False
    x = sz * 10 ** sz_dec
    return abs(x - round(x)) < 1e-6


def _s(x: float) -> str:
    return f"{x:.10g}"


@dataclass
class CoinSpec:
    name: str
    px0: float
    sz_dec: int
    lev: int = 10            # the account's cross leverage on the coin
    max_lev: int = 20
    vol_h: float = 0.01      # hourly volatility of the price path
    depth_usd: float = 50_000.0
    levels: int = 10
    spread_bp: float = 2.0
    step_bp: float = 3.0
    empty_p: float = 0.0     # the chance a side of its book is empty for a whole hour (thin testnet books)


@dataclass
class Rest:
    oid: int
    user: str
    coin: str
    side: int                # +1 bid, -1 ask
    px: float
    sz: float
    orig: float
    seq: int
    cloid: Optional[str] = None
    ro: bool = False
    tif: str = "Gtc"
    t_ms: int = 0
    trigger: Optional[dict] = None     # {"triggerPx": float, "tpsl": "sl"|"tp", "isMarket": bool, "limit": float}


@dataclass
class Account:
    addr: str
    cash: float
    unified: bool = True
    agents: List[dict] = field(default_factory=list)
    pos: Dict[str, List[float]] = field(default_factory=dict)       # coin -> [szi, entry]
    lev: Dict[str, int] = field(default_factory=dict)
    fills: List[dict] = field(default_factory=list)
    orders: Dict[int, dict] = field(default_factory=dict)
    by_cloid: Dict[str, List[int]] = field(default_factory=dict)
    funding_paid: float = 0.0

    def szi(self, coin: str) -> float:
        p = self.pos.get(coin)
        return p[0] if p else 0.0


class Market:
    def __init__(self, spec: CoinSpec, idx: int, path: np.ndarray, funding: np.ndarray, empty: np.ndarray, quote_seed: int):
        self.spec, self.name, self.idx = spec, spec.name, idx
        self.sz_dec = spec.sz_dec
        self.path, self.funding, self.empty = path, funding, empty      # price a second, rate an hour, (bid empty, ask empty) an hour
        self.bids: List[Rest] = []
        self.asks: List[Rest] = []
        self.mm_g = -1
        self.quote_seed = quote_seed


class FakeHL:
    """One venue. clock: apex.sim.clock.SimClock. t0: the epoch second the paths start at."""

    def __init__(self, name: str, clock, t0: float, specs: List[CoinSpec], paths: Dict[str, np.ndarray], funding: Dict[str, np.ndarray],
                 empty: Optional[Dict[str, np.ndarray]] = None, seed: int = 0, dedupe_cloid: bool = True):
        self.name, self.clock, self.t0 = name, clock, float(t0)
        self.markets: Dict[str, Market] = {}
        self.by_idx: Dict[int, str] = {}
        for i, s in enumerate(specs):
            e = (empty or {}).get(s.name)
            if e is None:
                e = np.zeros((len(funding[s.name]), 2), dtype=bool)
            self.markets[s.name] = Market(s, i, paths[s.name], funding[s.name], e, seed * 1000 + i)
            self.by_idx[i] = s.name
        self.accounts: Dict[str, Account] = {}
        self.seed, self.dedupe_cloid = seed, dedupe_cloid
        self._oid, self._seq, self._tid = 1000, 0, 5000
        self._synced = self.clock.t
        self.events: List[Tuple[float, str, dict]] = []      # scheduled venue events: (venue time, kind, args), kept sorted
        self.fill_lag_s: Callable[[dict], float] = lambda f: 0.0
        self.shuffle_fills: Callable[[], bool] = lambda: False
        self.stale_mids_s: Callable[[], float] = lambda: 0.0
        self.observer = None                 # world: on_order(venue, acct, coin, wire, ctx) before, on_outcome(...) after
        self.log: List[str] = []
        self.restarts = 0
        clock.hooks.append(self._on_clock)

    # ------------------------------------------------------------------ time
    def g(self, t: Optional[float] = None) -> int:
        t = self.clock.t if t is None else t
        n = len(next(iter(self.markets.values())).path)
        return int(min(max((t - self.t0) // GRID_S, 0), n - 1))

    def mark(self, coin: str, g: Optional[int] = None) -> float:
        m = self.markets[coin]
        return float(m.path[self.g() if g is None else g])

    def hour(self, t: Optional[float] = None) -> int:
        t = self.clock.t if t is None else t
        return int(max(0, (t - self.t0) // 3600))

    def rate(self, coin: str, h: Optional[int] = None) -> float:
        f = self.markets[coin].funding
        return float(f[min(self.hour() if h is None else h, len(f) - 1)])

    def _on_clock(self, t: float) -> None:
        self.sync(t)

    def sync(self, t: Optional[float] = None) -> None:
        """Brings the venue to time t: triggers, liquidations, crossed resting orders, funding on the hour and scheduled events, in
        time order."""
        t = self.clock.t if t is None else t
        cur = self._synced
        if t <= cur:
            return
        while True:
            nxt_h = self.t0 + (math.floor((cur - self.t0) / 3600) + 1) * 3600
            nxt_e = self.events[0][0] if self.events else math.inf
            fixed = min(nxt_h, nxt_e)
            end = min(t, fixed)
            ev = self._first_price_event(cur, end)
            if ev is not None:
                g, kind, arg = ev
                cur = self.t0 + g * GRID_S
                self._at = cur
                if kind == "trigger":
                    self._fire(arg, g)
                elif kind == "liq":
                    self._liquidate(arg, g)
                else:
                    self._cross(arg, g)
                cur += 1e-6
                continue
            if fixed <= t:
                cur = fixed
                self._at = cur
                if fixed == nxt_e:
                    _, kind, args = self.events.pop(0)
                    self._event(kind, args)
                else:
                    self._settle_funding(self.hour(fixed) - 1, fixed)
                cur += 1e-6
                continue
            break
        self._synced = t
        self._at = None

    _at: Optional[float] = None

    def now_ms(self) -> int:
        return int((self._at if self._at is not None else self.clock.t) * 1000)

    def _first_price_event(self, a: float, b: float) -> Optional[Tuple[int, str, object]]:
        """The first grid step in (a, b] at which a trigger fires, an account is liquidated or a resting order is crossed."""
        if b <= a:
            return None
        g0, g1 = self.g(a) + 1, self.g(b)
        if g1 < g0:
            return None
        best: Optional[Tuple[int, str, object]] = None
        for acct in self.accounts.values():
            if acct.pos:
                k = self._liq_step(acct, g0, g1)
                if k is not None and (best is None or k < best[0]):
                    best = (k, "liq", acct)
        for m in self.markets.values():
            for book in (m.bids, m.asks):
                for r in book:
                    if r.user == "MM":
                        continue
                    seg = m.path[g0:g1 + 1]
                    if r.trigger is not None:
                        tp = r.trigger["triggerPx"]
                        hit = (seg <= tp) if (r.trigger["tpsl"] == "sl") == (r.side < 0) else (seg >= tp)
                    else:                                     # a resting limit the market moved through
                        half = m.spec.spread_bp / 2e4
                        hit = (seg * (1 + half) <= r.px) if r.side > 0 else (seg * (1 - half) >= r.px)
                    if hit.any():
                        k = g0 + int(np.argmax(hit))
                        if best is None or k < best[0]:
                            best = (k, "trigger" if r.trigger is not None else "cross", r)
        return best

    # ------------------------------------------------------------------ accounts
    def add_account(self, addr: str, deposit: float, unified: bool = True, agents: Optional[List[dict]] = None) -> Account:
        a = Account(addr.lower(), float(deposit), unified, list(agents or []))
        for c, m in self.markets.items():
            a.lev[c] = m.spec.lev
        self.accounts[a.addr] = a
        return a

    def acct(self, addr) -> Account:
        a = self.accounts.get(str(addr or "").lower())
        if a is None:
            a = self.add_account(str(addr or "0x0"), 0.0)
        return a

    def equity(self, a: Account, g: Optional[int] = None) -> float:
        return a.cash + sum(q * (self.mark(c, g) - e) for c, (q, e) in a.pos.items())

    def margin_used(self, a: Account, g: Optional[int] = None) -> float:
        return sum(abs(q) * self.mark(c, g) / a.lev.get(c, 10) for c, (q, _) in a.pos.items())

    def maint(self, a: Account, g: Optional[int] = None) -> float:
        return sum(abs(q) * self.mark(c, g) * MAINT_SHARE / self.markets[c].spec.max_lev for c, (q, _) in a.pos.items())

    def _liq_step(self, a: Account, g0: int, g1: int) -> Optional[int]:
        eq = np.full(g1 - g0 + 1, a.cash, dtype=float)
        mt = np.zeros(g1 - g0 + 1, dtype=float)
        for c, (q, e) in a.pos.items():
            p = self.markets[c].path[g0:g1 + 1]
            eq += q * (p - e)
            mt += abs(q) * p * MAINT_SHARE / self.markets[c].spec.max_lev
        hit = eq < mt
        return g0 + int(np.argmax(hit)) if hit.any() else None

    def positions(self, addr: str) -> Dict[str, float]:
        a = self.accounts.get(addr.lower())
        return {c: p[0] for c, p in (a.pos.items() if a else []) if p[0]}

    # ------------------------------------------------------------------ the book
    def _key(self, r: Rest):
        return (-r.px, r.seq) if r.side > 0 else (r.px, r.seq)

    def _insert(self, m: Market, r: Rest) -> None:
        book = m.bids if r.side > 0 else m.asks
        keys = [self._key(x) for x in book]
        book.insert(bisect.bisect(keys, self._key(r)), r)

    def _quotes(self, m: Market, g: int) -> None:
        """The makers' quotes at step g (only when the step changed): theirs are replaced, the accounts' own orders keep their place."""
        if m.mm_g == g:
            return
        m.bids = [r for r in m.bids if r.user != "MM"]
        m.asks = [r for r in m.asks if r.user != "MM"]
        m.mm_g = g
        s = m.spec
        mid = float(m.path[g])
        h = min(self.hour(self.t0 + g * GRID_S), len(m.empty) - 1)
        rng = np.random.default_rng((m.quote_seed, g))
        sizes = rng.uniform(0.4, 1.6, size=(2, s.levels))
        half = s.spread_bp / 2e4
        for side_i, side in ((0, 1), (1, -1)):
            if m.empty[h][side_i]:
                continue
            for k in range(s.levels):
                raw = mid * (1 - side * (half + k * s.step_bp / 1e4))
                px = round_px(raw, m.sz_dec, "down" if side > 0 else "up")
                sz = math.floor(sizes[side_i][k] * s.depth_usd / mid * 10 ** m.sz_dec) / 10 ** m.sz_dec
                if sz <= 0:
                    continue
                self._seq += 1
                r = Rest(0, "MM", m.name, side, px, sz, sz, self._seq)
                (m.bids if side > 0 else m.asks).append(r)
        m.bids.sort(key=self._key)
        m.asks.sort(key=self._key)
        self._uncross(m)

    def _uncross(self, m: Market) -> None:
        """An account's resting order the new quotes cross trades against them at its own price (it was there first)."""
        while m.bids and m.asks and m.bids[0].px >= m.asks[0].px:
            b, a = m.bids[0], m.asks[0]
            maker, taker = (b, a) if b.seq < a.seq else (a, b)
            if maker.trigger is not None or taker.trigger is not None:
                break
            q = min(b.sz, a.sz)
            self._trade(taker, maker, maker.px, q)
            for r in (b, a):
                if r.sz <= 1e-12:
                    (m.bids if r.side > 0 else m.asks).remove(r)
                    self._closed(r, "filled")

    def _closed(self, r: Rest, status: str) -> None:
        if r.user == "MM":
            return
        o = self.accounts[r.user].orders.get(r.oid)
        if o is not None:
            o["status"], o["sz"], o["statusTimestamp"] = status, r.sz, self.now_ms()

    def _trade(self, taker: Rest, maker: Rest, px: float, q: float, liquidation: Optional[dict] = None) -> None:
        taker.sz -= q
        maker.sz -= q
        for r, crossed in ((taker, True), (maker, False)):
            if r.user == "MM":
                continue
            self._apply(self.accounts[r.user], r.coin, r.side * q, px, TAKER_FEE if crossed else MAKER_FEE, r.cloid, r.oid, crossed, liquidation)

    def _apply(self, a: Account, coin: str, dq: float, px: float, fee_rate: float, cloid, oid, crossed: bool,
               liquidation: Optional[dict] = None) -> None:
        q, e = a.pos.get(coin, [0.0, 0.0])
        start = q
        closed = 0.0
        if q == 0 or (q > 0) == (dq > 0):
            e = (abs(q) * e + abs(dq) * px) / (abs(q) + abs(dq))
            q += dq
        else:
            c = min(abs(dq), abs(q))
            closed = c * (px - e) * (1 if q > 0 else -1)
            q += dq
            if abs(q) < 1e-12:
                q = 0.0
            elif (q > 0) != (start > 0):
                e = px
        fee = abs(dq) * px * fee_rate
        a.cash += closed - fee
        if q == 0.0:
            a.pos.pop(coin, None)
        else:
            a.pos[coin] = [q, e]
        self._tid += 1
        f = {"coin": coin, "px": _s(px), "sz": _s(abs(dq)), "side": "B" if dq > 0 else "A", "time": self.now_ms(), "startPosition": _s(start),
             "dir": ("Open " if start * dq >= 0 else "Close ") + ("Long" if (dq > 0) == (start * dq >= 0) else "Short"),
             "closedPnl": _s(closed), "hash": f"0x{self._tid:064x}", "oid": oid, "crossed": crossed, "fee": _s(fee), "tid": self._tid,
             "feeToken": "USDC", "cloid": cloid}
        if liquidation:
            f["liquidation"] = liquidation
        a.fills.append(f)

    def _match(self, m: Market, taker: Rest, limit: float, cap: Optional[float] = None) -> Tuple[float, float]:
        """Takes the book against taker up to its limit price (and, reduce-only, up to cap). (size filled, notional)."""
        book = m.asks if taker.side > 0 else m.bids
        filled = notional = 0.0
        i = 0
        while i < len(book) and taker.sz > 1e-12:
            r = book[i]
            if (taker.side > 0 and r.px > limit + 1e-12) or (taker.side < 0 and r.px < limit - 1e-12):
                break
            if r.trigger is not None:
                i += 1
                continue
            if r.user == taker.user:                   # self-trade: the resting order expires, as Hyperliquid's expire-maker
                book.pop(i)
                self._closed(r, "canceled")
                continue
            q = min(r.sz, taker.sz)
            if cap is not None:
                q = min(q, cap - filled)
            if q <= 1e-12:
                break
            self._trade(taker, r, r.px, q)
            filled += q
            notional += q * r.px
            if r.sz <= 1e-12:
                book.pop(i)
                self._closed(r, "filled")
            else:
                i += 1
        return filled, notional

    # ------------------------------------------------------------------ events at a step
    def _fire(self, r: Rest, g: int) -> None:
        m = self.markets[r.coin]
        (m.bids if r.side > 0 else m.asks).remove(r)
        a = self.accounts[r.user]
        q = a.szi(r.coin)
        o = a.orders.get(r.oid)
        if not q or (q > 0) == (r.side > 0):                   # nothing to reduce: a reduce-only trigger does nothing
            if o is not None:
                o["status"] = "canceled"
            return
        self._quotes(m, g)
        t = Rest(r.oid, r.user, r.coin, r.side, r.trigger["limit"], min(r.sz, abs(q)), r.orig, r.seq, r.cloid, True, "Ioc", self.now_ms())
        filled, _ = self._match(m, t, r.trigger["limit"], cap=abs(q))
        if o is not None:
            o["status"], o["sz"], o["statusTimestamp"] = ("filled" if filled > 0 else "canceled"), t.sz, self.now_ms()
        self.log.append(f"{self.name}: stop {r.coin} {r.cloid} fired at step {g}, filled {filled:g}")

    def _cross(self, r: Rest, g: int) -> None:
        self._quotes(self.markets[r.coin], g)                   # regenerating the quotes trades what crosses

    def _liquidate(self, a: Account, g: int) -> None:
        for c in sorted(a.pos):
            q, _ = a.pos[c]
            px = self.mark(c, g)
            self._oid += 1
            self._apply(a, c, -q, px, TAKER_FEE, None, self._oid, True, {"liquidatedUser": a.addr, "markPx": _s(px), "method": "market"})
        for m in self.markets.values():                        # Hyperliquid cancels the account's orders as it liquidates it
            for book in (m.bids, m.asks):
                for r in [r for r in book if r.user == a.addr]:
                    book.remove(r)
                    self._closed(r, "canceled")
        a.cash = max(a.cash, 0.0)
        self.log.append(f"{self.name}: {a.addr[:8]} liquidated at step {g}")

    def _settle_funding(self, h: int, t: float) -> None:
        for a in self.accounts.values():
            for c, (q, _) in list(a.pos.items()):
                pay = q * self.mark(c, self.g(t)) * self.rate(c, h)
                a.cash -= pay
                a.funding_paid += pay

    def _event(self, kind: str, args: dict) -> None:
        if kind == "restart":                                  # every open order is lost but the triggers
            self.restarts += 1
            for m in self.markets.values():
                for book in (m.bids, m.asks):
                    for r in [r for r in book if r.user != "MM" and r.trigger is None]:
                        book.remove(r)
                        self._closed(r, "canceled")
                m.mm_g = -1
            self.log.append(f"{self.name}: restart, resting orders lost")
        elif kind == "sz_dec":                                 # the coin's size step (and so its tick) changes
            m = self.markets[args["coin"]]
            m.sz_dec = int(args["sz_dec"])
            m.mm_g = -1
            for book in (m.bids, m.asks):
                for r in book:
                    if r.user != "MM":
                        r.sz = math.floor(r.sz * 10 ** m.sz_dec) / 10 ** m.sz_dec
            self.log.append(f"{self.name}: {m.name} szDecimals now {m.sz_dec}")

    def schedule(self, t: float, kind: str, **args) -> None:
        self.events.append((float(t), kind, args))
        self.events.sort(key=lambda e: e[0])

    # ------------------------------------------------------------------ the exchange endpoint
    def exchange(self, user: str, req: dict) -> dict:
        self.sync()
        action = (req or {}).get("action") or {}
        kind = action.get("type")
        exp = req.get("expiresAfter")
        if exp is not None and self.now_ms() > int(exp):
            return {"status": "err", "response": ERR["expired"]}
        a = self.acct(user)
        if kind == "order":
            sts = [self._order(a, w) for w in action.get("orders") or []]
            return {"status": "ok", "response": {"type": "order", "data": {"statuses": sts}}}
        if kind == "cancelByCloid":
            out = []
            for cx in action.get("cancels") or []:
                out.append(self._cancel(a, self.by_idx.get(int(cx.get("asset", -1))), str(cx.get("cloid") or "").lower()))
            return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": out}}}
        if kind == "updateLeverage":
            c = self.by_idx.get(int(action.get("asset", -1)))
            if c:
                a.lev[c] = int(action.get("leverage") or a.lev.get(c, 10))
            return {"status": "ok", "response": {"type": "default"}}
        return {"status": "err", "response": f"unknown action type {kind}"}

    def _cancel(self, a: Account, coin: Optional[str], cloid: str):
        if coin is None:
            return {"error": ERR["asset"]}
        m = self.markets[coin]
        for book in (m.bids, m.asks):
            for r in book:
                if r.user == a.addr and str(r.cloid or "").lower() == cloid:
                    book.remove(r)
                    self._closed(r, "canceled")
                    return "success"
        return {"error": ERR["cancel"]}

    def _order(self, a: Account, w: dict):
        coin = self.by_idx.get(int(w.get("a", -1)))
        if coin is None:
            return {"error": ERR["asset"]}
        m = self.markets[coin]
        side = 1 if w.get("b") else -1
        try:
            sz, px = float(w.get("s")), float(w.get("p"))
        except (TypeError, ValueError):
            return {"error": ERR["size"]}
        ro = bool(w.get("r"))
        t = w.get("t") or {}
        cloid = (str(w["c"]).lower() if w.get("c") else None)
        trig = t.get("trigger") if isinstance(t, dict) else None
        ctx = {"coin": coin, "side": side, "sz": sz, "px": px, "ro": ro, "cloid": cloid, "trigger": trig is not None,
               "pos": a.szi(coin), "equity": self.equity(a), "margin": self.margin_used(a), "mark": self.mark(coin),
               "tif": (t.get("limit") or {}).get("tif") if isinstance(t, dict) else None}
        st = self._order_checked(a, m, w, side, sz, px, ro, t, cloid, trig, ctx)
        if self.observer is not None:
            self.observer.on_outcome(self, a, ctx, st)
        return st

    def _order_checked(self, a, m, w, side, sz, px, ro, t, cloid, trig, ctx):
        coin = m.name
        if self.observer is not None:
            self.observer.on_order(self, a, ctx)
        if not valid_sz(sz, m.sz_dec):
            return {"error": ERR["size"]}
        if not valid_px(px, m.sz_dec):
            return {"error": ERR["tick"]}
        if trig is not None:
            try:
                tp = float(trig.get("triggerPx"))
            except (TypeError, ValueError):
                return {"error": ERR["trigger"]}
            if not valid_px(tp, m.sz_dec):
                return {"error": ERR["tick"]}
        if cloid is not None and a.by_cloid.get(cloid):
            ctx["reused"] = list(a.by_cloid[cloid])
            if self.dedupe_cloid:
                return {"error": ERR["dup"]}
        self._oid += 1
        oid = self._oid
        self._seq += 1
        rec = {"coin": coin, "side": "B" if side > 0 else "A", "limitPx": _s(px), "sz": _s(sz), "origSz": _s(sz), "oid": oid, "timestamp": self.now_ms(),
               "cloid": cloid, "reduceOnly": ro, "isTrigger": trig is not None, "triggerPx": _s(float(trig["triggerPx"])) if trig else "0.0",
               "orderType": ("Stop Market" if trig else "Limit"), "tif": None if trig else (t.get("limit") or {}).get("tif"),
               "status": "open", "statusTimestamp": self.now_ms()}
        a.orders[oid] = rec
        if cloid is not None:
            a.by_cloid.setdefault(cloid, []).append(oid)
        ctx["oid"] = oid
        if trig is not None:
            r = Rest(oid, a.addr, coin, side, px, sz, sz, self._seq, cloid, ro, "Gtc", self.now_ms(),
                     {"triggerPx": float(trig["triggerPx"]), "tpsl": trig.get("tpsl", "sl"), "isMarket": bool(trig.get("isMarket")), "limit": px})
            self._insert(m, r)
            return "waitingForTrigger"
        g = self.g()
        self._quotes(m, g)
        q = a.szi(coin)
        eff = sz
        if ro:
            if not q or (q > 0) == (side > 0):
                rec["status"] = "reduceOnlyRejected"
                return {"error": ERR["ro"]}
            eff = min(sz, abs(q))
        if sz * px < MIN_NTL and not (ro and eff >= abs(q) - 1e-12):
            rec["status"] = "minTradeNtlRejected"
            return {"error": ERR["min"]}
        if not ro:
            mark = self.mark(coin)
            new = q + side * sz
            add = max(0.0, abs(new) - abs(q)) * mark / a.lev.get(coin, 10)
            if add > 0 and self.margin_used(a) + add > self.equity(a) + 1e-9:
                rec["status"] = "marginCanceled"
                return {"error": ERR["margin"]}
        tif = (t.get("limit") or {}).get("tif", "Gtc") if isinstance(t, dict) else "Gtc"
        book_opp = m.asks if side > 0 else m.bids
        best = next((r for r in book_opp if r.trigger is None), None)
        if tif == "Alo":
            if best is not None and ((side > 0 and best.px <= px) or (side < 0 and best.px >= px)):
                rec["status"] = "badAloPxRejected"
                bb = (m.bids[0].px if m.bids else None, m.asks[0].px if m.asks else None)
                return {"error": ERR["alo"].format(bbo=bb)}
            self._insert(m, Rest(oid, a.addr, coin, side, px, eff, sz, self._seq, cloid, ro, "Alo", self.now_ms()))
            return {"resting": {"oid": oid, **({"cloid": cloid} if cloid else {})}}
        taker = Rest(oid, a.addr, coin, side, px, eff, sz, self._seq, cloid, ro, tif, self.now_ms())
        filled, notional = self._match(m, taker, px, cap=abs(q) if ro else None)
        if tif == "Ioc":
            if filled <= 0:
                rec["status"] = "iocCancelRejected"
                return {"error": ERR["ioc"]}
            rec["status"], rec["sz"] = ("filled" if taker.sz <= 1e-12 else "canceled"), _s(max(taker.sz, 0.0))
            return {"filled": {"totalSz": _s(filled), "avgPx": _s(notional / filled), "oid": oid, **({"cloid": cloid} if cloid else {})}}
        if taker.sz > 1e-12:
            self._insert(m, Rest(oid, a.addr, coin, side, px, taker.sz, sz, self._seq, cloid, ro, tif, self.now_ms()))
            rec["sz"] = _s(taker.sz)
            return {"resting": {"oid": oid, **({"cloid": cloid} if cloid else {})}}
        rec["status"] = "filled"
        return {"filled": {"totalSz": _s(filled), "avgPx": _s(notional / filled), "oid": oid, **({"cloid": cloid} if cloid else {})}}

    # ------------------------------------------------------------------ the info endpoint
    def info(self, body: dict):
        self.sync()
        t = body.get("type")
        dex = body.get("dex") or ""
        f = getattr(self, "_i_" + str(t), None)
        if f is None:
            raise KeyError(f"info type {t!r} is not simulated")
        if dex and t not in ("perpDexs",):
            return self._builder(t)
        return f(body)

    def _builder(self, t):
        """No builder dex is simulated: its markets are empty, its account holds nothing."""
        if t == "clearinghouseState":
            return {"marginSummary": {"accountValue": "0.0", "totalMarginUsed": "0.0", "totalNtlPos": "0.0", "totalRawUsd": "0.0"},
                    "assetPositions": [], "withdrawable": "0.0", "time": self.now_ms()}
        if t in ("meta",):
            return {"universe": []}
        if t == "metaAndAssetCtxs":
            return [{"universe": []}, []]
        if t in ("frontendOpenOrders", "openOrders", "userFillsByTime"):
            return []
        return {}

    def _universe(self) -> List[dict]:
        return [{"name": m.name, "szDecimals": m.sz_dec, "maxLeverage": m.spec.max_lev, "marginTableId": m.spec.max_lev} for m in self.markets.values()]

    def _i_meta(self, b):
        return {"universe": self._universe()}

    def _i_perpDexs(self, b):
        return [None]

    def _i_metaAndAssetCtxs(self, b):
        ctx = []
        for m in self.markets.values():
            p = self.mark(m.name)
            ctx.append({"funding": _s(self.rate(m.name)), "openInterest": "1000000", "prevDayPx": _s(p), "dayNtlVlm": "10000000",
                        "premium": "0.0", "oraclePx": _s(p), "markPx": _s(p), "midPx": _s(self._mid(m)), "impactPxs": [_s(p), _s(p)],
                        "dayBaseVlm": "1000"})
        return [{"universe": self._universe()}, ctx]

    def _mid(self, m: Market, g: Optional[int] = None) -> float:
        g = self.g() if g is None else g
        if g != m.mm_g:
            return float(m.path[g])
        bb = next((r.px for r in m.bids if r.trigger is None), None)
        ba = next((r.px for r in m.asks if r.trigger is None), None)
        return (bb + ba) / 2 if bb and ba else float(m.path[g])

    def _i_allMids(self, b):
        lag = float(self.stale_mids_s() or 0.0)
        g = self.g(self.clock.t - lag) if lag else None
        out = {m.name: _s(round_px(self._mid(m, g), m.sz_dec)) for m in self.markets.values()}
        out["@107"] = out.get("HYPE", "1.0")                       # a spot entry, which the loops drop
        return out

    def _i_l2Book(self, b):
        m = self.markets[b["coin"]]
        self._quotes(m, self.g())

        def agg(book):
            out: List[dict] = []
            for r in book:
                if r.trigger is not None:
                    continue
                if out and float(out[-1]["px"]) == r.px:
                    out[-1]["sz"] = _s(float(out[-1]["sz"]) + r.sz)
                    out[-1]["n"] += 1
                elif len(out) < 20:
                    out.append({"px": _s(r.px), "sz": _s(r.sz), "n": 1})
            return out
        return {"coin": m.name, "time": self.now_ms(), "levels": [agg(m.bids), agg(m.asks)]}

    def _positions_json(self, a: Account) -> List[dict]:
        out = []
        for c, (q, e) in sorted(a.pos.items()):
            mk = self.mark(c)
            lev = a.lev.get(c, 10)
            out.append({"type": "oneWay", "position": {"coin": c, "szi": _s(q), "entryPx": _s(e), "positionValue": _s(abs(q) * mk),
                                                       "unrealizedPnl": _s(q * (mk - e)), "returnOnEquity": "0.0",
                                                       "leverage": {"type": "cross", "value": lev}, "liquidationPx": self._liq_px(a, c),
                                                       "marginUsed": _s(abs(q) * mk / lev), "maxLeverage": self.markets[c].spec.max_lev,
                                                       "cumFunding": {"allTime": "0.0", "sinceOpen": "0.0", "sinceChange": "0.0"}}})
        return out

    def _liq_px(self, a: Account, c: str) -> Optional[str]:
        q, e = a.pos[c]
        k = MAINT_SHARE / self.markets[c].spec.max_lev
        other = self.equity(a) - q * (self.mark(c) - e) - (self.maint(a) - abs(q) * self.mark(c) * k)
        den = q - abs(q) * k
        if abs(den) < 1e-12:
            return None
        p = (q * e - other) / den
        return _s(p) if p > 0 else None

    def _i_clearinghouseState(self, b):
        a = self.acct(b.get("user"))
        eq, used = self.equity(a), self.margin_used(a)
        ntl = sum(abs(q) * self.mark(c) for c, (q, _) in a.pos.items())
        perp = (min(used, eq) if a.unified else eq)
        ms = {"accountValue": _s(perp), "totalNtlPos": _s(ntl), "totalRawUsd": _s(perp - ntl), "totalMarginUsed": _s(used)}
        return {"marginSummary": ms, "crossMarginSummary": dict(ms), "crossMaintenanceMarginUsed": _s(self.maint(a)),
                "withdrawable": _s(max(0.0, (0.0 if a.unified else eq) - used)), "assetPositions": self._positions_json(a), "time": self.now_ms()}

    def _i_spotClearinghouseState(self, b):
        a = self.acct(b.get("user"))
        if a.unified:
            return {"balances": [{"coin": "USDC", "token": 0, "total": _s(self.equity(a)), "hold": _s(self.margin_used(a)), "entryNtl": "0.0"}]}
        return {"balances": [{"coin": "USDC", "token": 0, "total": "0.0", "hold": "0.0", "entryNtl": "0.0"}]}

    def _i_userAbstraction(self, b):
        return "unifiedAccount" if self.acct(b.get("user")).unified else "default"

    def _i_extraAgents(self, b):
        return list(self.acct(b.get("user")).agents)

    def _i_userFillsByTime(self, b):
        a = self.acct(b.get("user"))
        now = self.now_ms()
        lo = int(b.get("startTime") or 0)
        hi = int(b.get("endTime") or now)
        out = [dict(f) for f in a.fills if lo <= f["time"] <= hi and f["time"] <= now - 1000 * self.fill_lag_s(f)]
        out = out[-2000:]
        if self.shuffle_fills():
            out = out[::-1]
        return out

    def _open_rows(self, a: Account) -> List[dict]:
        out = []
        for m in self.markets.values():
            for r in m.bids + m.asks:
                if r.user != a.addr:
                    continue
                o = dict(a.orders.get(r.oid) or {})
                o.update({"sz": _s(r.sz), "limitPx": _s(r.px)})
                if r.trigger is not None:
                    o["triggerCondition"] = f"Price {'below' if r.side < 0 else 'above'} {_s(r.trigger['triggerPx'])}"
                    o["isPositionTpsl"] = False
                o.pop("status", None)
                o.pop("statusTimestamp", None)
                out.append(o)
        return sorted(out, key=lambda o: o["oid"])

    def _i_openOrders(self, b):
        return self._open_rows(self.acct(b.get("user")))

    def _i_frontendOpenOrders(self, b):
        return self._open_rows(self.acct(b.get("user")))

    def _i_orderStatus(self, b):
        a = self.acct(b.get("user"))
        key = b.get("oid")
        oid = None
        if isinstance(key, str) and key.startswith("0x"):
            ids = a.by_cloid.get(key.lower()) or []
            oid = ids[-1] if ids else None
        else:
            try:
                oid = int(key)
            except (TypeError, ValueError):
                oid = None
        o = a.orders.get(oid) if oid is not None else None
        if o is None:
            return {"status": "unknownOid"}
        inner = {k: v for k, v in o.items() if k not in ("status", "statusTimestamp")}
        return {"status": "order", "order": {"order": inner, "status": o["status"], "statusTimestamp": o["statusTimestamp"]}}

    def _i_activeAssetData(self, b):
        a = self.acct(b.get("user"))
        c = b.get("coin")
        return {"user": a.addr, "coin": c, "leverage": {"type": "cross", "value": a.lev.get(c, 10)}, "maxTradeSzs": ["0", "0"],
                "availableToTrade": ["0", "0"], "markPx": _s(self.mark(c)) if c in self.markets else "0"}

    def _i_fundingHistory(self, b):
        c = b.get("coin")
        if c not in self.markets:
            return []
        lo, hi = int(b.get("startTime") or 0), int(b.get("endTime") or self.now_ms())
        out = []
        for h in range(self.hour() + 1):
            ms = int((self.t0 + (h + 1) * 3600) * 1000)
            if lo <= ms <= hi and ms <= self.now_ms():
                out.append({"coin": c, "fundingRate": _s(self.rate(c, h)), "premium": "0.0", "time": ms})
        return out[:500]

    def _i_predictedFundings(self, b):
        return [[m.name, [["HlPerp", {"fundingRate": _s(self.rate(m.name)), "nextFundingTime": int((self.t0 + (self.hour() + 1) * 3600) * 1000)}]]]
                for m in self.markets.values()]

    def _i_candleSnapshot(self, b):
        return []

    def _i_borrowLendReserveState(self, b):
        return {"supplyYearlyRate": "0.03", "borrowYearlyRate": "0.05"}

    def _i_spotMetaAndAssetCtxs(self, b):
        return [{"tokens": [{"name": "USDC", "szDecimals": 8, "weiDecimals": 8, "index": 0, "tokenId": "0x" + "0" * 32, "isCanonical": True}],
                 "universe": []}, []]

    def _i_spotMeta(self, b):
        return self._i_spotMetaAndAssetCtxs(b)[0]

    # ------------------------------------------------------------------ truth, for the invariants
    def own_stops(self, addr: str, pred: Callable[[Optional[str]], bool]) -> Dict[str, List[Rest]]:
        out: Dict[str, List[Rest]] = {}
        for m in self.markets.values():
            for r in m.bids + m.asks:
                if r.user == addr.lower() and r.trigger is not None and pred(r.cloid):
                    out.setdefault(m.name, []).append(r)
        return out

    def resting(self, addr: str) -> List[Rest]:
        return [r for m in self.markets.values() for r in m.bids + m.asks if r.user == addr.lower()]


__all__ = ["FakeHL", "CoinSpec", "Account", "Rest", "ERR", "px_decimals", "valid_px", "valid_sz", "round_px", "GRID_S", "MIN_NTL"]
_ = field
