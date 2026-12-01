"""A deterministic simulator of Binance spot and the Hyperliquid perp, for the pair executor's tests. No network, no keys.

Both venues answer the executor through the same methods and Outcome model as the real adapters (binance_spot.BinanceSpot,
hl_perp.HlPerp), and keep the facts the tests check against: every order by client id, how many times each id was sent, oversell and
flip attempts. Faults (Faults) are drawn from one seeded random.Random per venue, so a seed replays exactly:
  reset_before  the request never arrives; the client sees no answer
  reset_after   the order executes; its answer is lost
  delay         the request arrives late but inside its expiry (Binance recvWindow, HL expiresAfter)
  reject        the venue refuses the order (nothing is recorded, as with a Binance -2010 or an HL error status)
  partial       an IOC fills part of what the book holds;  empty: it fills nothing
  lookup_fail   a lookup by client id fails;  read_fail: a book, balance or account read fails;  down: every call fails
Latency: Binance 2-5 ms, Hyperliquid 200-900 ms of simulated time per order (ARCHITECTURE 1.1). Books regenerate around each venue's mid.
"""
from __future__ import annotations

import random
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import binance_spot as B
from . import engine as E
from . import hl_perp as H
from apex.desk import execution as X

ZERO = Decimal(0)


class SimClock:
    def __init__(self, wall_ms: int = 1_795_654_800_000):
        self.wall, self.mono = int(wall_ms), 1_000_000

    def wall_ms(self) -> int:
        return self.wall

    def mono_ms(self) -> int:
        return self.mono

    def advance(self, ms) -> None:
        self.wall += int(ms)
        self.mono += int(ms)

    def sleep(self, s) -> None:
        self.advance(int(Decimal(str(s)) * 1000))


@dataclass
class Faults:
    reset_before: float = 0.0
    reset_after: float = 0.0
    delay: float = 0.0
    reject: float = 0.0
    partial: float = 0.0
    empty: float = 0.0
    lookup_fail: float = 0.0
    read_fail: float = 0.0
    down: bool = False


@dataclass
class CoinSim:
    mid: Decimal                      # Binance mid, USDT
    basis_bp: Decimal = Decimal("5")  # HL perp mid = Binance mid x (1 + basis): HL tracks the USDT number
    spread_bp: Decimal = Decimal("4")
    level_qty: Decimal = Decimal("50")
    level_bp: Decimal = Decimal("3")
    levels: int = 10
    bn_step: Decimal = Decimal("0.1")
    bn_tick: Decimal = Decimal("0.0001")
    hl_step: Decimal = Decimal("0.1")
    bn_min_notional: Decimal = Decimal("5")


class SimMarket:
    def __init__(self, coins: Mapping[str, CoinSim], fx: Decimal = Decimal("1.0012"), seed: int = 0):
        self.coins = dict(coins)
        self.fx = Decimal(fx)
        self.rng = random.Random(seed)

    def hl_mid(self, coin: str) -> Decimal:
        c = self.coins[coin]
        return c.mid * (1 + c.basis_bp / E.BP)

    def levels(self, mid: Decimal, c: CoinSim, tick: Optional[Decimal]) -> Tuple[List, List]:
        half = c.spread_bp / 2 / E.BP
        bids, asks = [], []
        for k in range(c.levels):
            b = mid * (1 - half - c.level_bp * k / E.BP)
            a = mid * (1 + half + c.level_bp * k / E.BP)
            if tick:
                b, a = E.floor_to(b, tick), E.ceil_to(a, tick)
            bids.append((b, c.level_qty))
            asks.append((a, c.level_qty))
        return bids, asks

    def step(self, sigma_bp: float = 20.0) -> None:
        for c in self.coins.values():
            c.mid = (c.mid * Decimal(str(1 + self.rng.gauss(0, sigma_bp) / 1e4))).quantize(Decimal("1e-6"))


def _walk(levels, qty: Decimal, limit: Decimal, buying: bool, step: Decimal) -> Tuple[Decimal, Decimal]:
    left, quote = qty, ZERO
    for px, sz in levels:
        if left <= 0 or (buying and px > limit) or (not buying and px < limit):
            break
        take = min(left, sz)
        quote += take * px
        left -= take
    filled = E.floor_to(qty - left, step)
    if filled < qty - left:                          # floored to the step: recompute the quote on the floored size
        return _walk(levels, filled, limit, buying, step) if filled > 0 else (ZERO, ZERO)
    return filled, quote


class _Venue:
    def __init__(self, market: SimMarket, clock: SimClock, seed: int, faults: Optional[Faults]):
        self.m, self.clock = market, clock
        self.rng = random.Random(seed)
        self.faults = faults or Faults()
        self.orders: Dict[str, Dict[str, Any]] = {}
        self.sends: Counter = Counter()
        self.executions: Counter = Counter()
        self.inflight: List[Tuple[int, E.Intent]] = []
        self.next_oid = 1

    def _roll(self, p: float) -> bool:
        return p > 0 and self.rng.random() < p

    def _read(self) -> None:
        if self.faults.down or self._roll(self.faults.read_fail):
            raise B.TransportError("simulated connection reset")

    def healthy(self) -> bool:
        return not self.faults.down

    def duplicates(self) -> Dict[str, int]:
        return {c: n for c, n in self.sends.items() if n > 1}


class SimBinance(_Venue):
    venue = E.BN

    def __init__(self, market: SimMarket, clock: SimClock, seed: int = 1, faults: Optional[Faults] = None,
                 balances: Optional[Mapping[str, Decimal]] = None, recv_window_ms: int = 5000, fee_bp: Decimal = Decimal("10"),
                 fee_in_base: bool = True, server_offset_ms: int = 0):
        super().__init__(market, clock, seed, faults)
        self.free: Dict[str, Decimal] = {k: Decimal(v) for k, v in (balances or {"USDT": Decimal("5000")}).items()}
        self.locked: Dict[str, Decimal] = {}
        self.recv_window_ms, self.fee_bp, self.fee_in_base = recv_window_ms, Decimal(fee_bp), fee_in_base
        self.server_offset_ms, self.offset_ms = server_offset_ms, 0
        self.need_resync = False
        self.oversell_attempts = 0
        self.book_reads = 0

    def server_now(self) -> int:
        return self.clock.wall + self.server_offset_ms

    def sync_time(self) -> int:
        self._read()
        self.offset_ms = self.server_offset_ms
        return self.offset_ms

    def stamp(self) -> int:
        return self.clock.wall + self.offset_ms

    def rules(self, coin: str, symbol: str) -> E.Rules:
        c = self.m.coins[coin]
        return E.Rules(step=c.bn_step, min_qty=c.bn_step, min_notional=c.bn_min_notional, tick=c.bn_tick)

    def book(self, coin: str, symbol: str) -> E.Book:
        self.book_reads += 1
        self._read()
        if symbol == "USDCUSDT":
            x = self.m.fx
            return E.make_book([(x - Decimal("0.0001"), Decimal("100000"))], [(x + Decimal("0.0001"), Decimal("100000"))], self.clock.mono)
        c = self.m.coins[coin]
        bids, asks = self.m.levels(c.mid, c, c.bn_tick)
        return E.make_book(bids, asks, self.clock.mono)

    def balances(self) -> Tuple[Dict[str, Decimal], Dict[str, Decimal]]:
        self._read()
        total = {a: self.free.get(a, ZERO) + self.locked.get(a, ZERO) for a in set(self.free) | set(self.locked)}
        return dict(self.free), total

    def open_orders(self, symbol: str) -> List[Dict[str, Any]]:
        self._read()
        return []

    def _process_inflight(self) -> None:
        keep = []
        for arrive, it in self.inflight:
            if arrive <= self.server_now():
                if arrive - it.ts_ms <= self.recv_window_ms:
                    self._execute(it)
            else:
                keep.append((arrive, it))
        self.inflight = keep

    def send(self, it: E.Intent) -> E.Outcome:
        self.sends[it.cloid] += 1
        self.clock.advance(self.rng.randint(2, 5))
        self._process_inflight()
        f = self.faults
        if f.down or self._roll(f.reset_before):
            return E.Outcome(E.UNKNOWN, reason="simulated reset before arrival", via="transport")
        if self._roll(f.delay):
            self.inflight.append((self.server_now() + self.rng.randint(100, self.recv_window_ms - 500), it))
            return E.Outcome(E.UNKNOWN, reason="simulated slow request", via="transport")
        out = self._execute(it)
        if self._roll(f.reset_after):
            return E.Outcome(E.UNKNOWN, reason="simulated reset after execution", via="transport")
        return out

    def _execute(self, it: E.Intent) -> E.Outcome:
        now = self.server_now()
        if now - it.ts_ms > self.recv_window_ms or it.ts_ms > now + 1000:
            self.need_resync = True
            return E.Outcome(E.DONE, status="REJECTED", reason="refused -1021: outside recvWindow")
        prev = self.orders.get(it.cloid)
        if prev is not None and prev["status"] != "FILLED":
            return E.Outcome(E.DONE, status="REJECTED", reason="refused -2010: Duplicate order sent.")
        c = self.m.coins[it.coin]
        base = it.coin
        if (it.qty / c.bn_step) % 1 != 0 or it.qty < c.bn_step or (it.limit_px / c.bn_tick) % 1 != 0:
            return E.Outcome(E.DONE, status="REJECTED", reason="refused -1013: Filter failure: LOT_SIZE or PRICE_FILTER")
        if self._roll(self.faults.reject):
            return E.Outcome(E.DONE, status="REJECTED", reason="refused -2010: simulated rejection")
        if it.side == E.SELL and it.qty > self.free.get(base, ZERO):
            self.oversell_attempts += 1
            return E.Outcome(E.DONE, status="REJECTED", reason="refused -2010: Account has insufficient balance")
        fee = self.fee_bp / E.BP
        if it.side == E.BUY and it.qty * it.limit_px * (1 + fee) > self.free.get("USDT", ZERO):
            return E.Outcome(E.DONE, status="REJECTED", reason="refused -2010: Account has insufficient balance")
        bids, asks = self.m.levels(c.mid, c, c.bn_tick)
        qty = it.qty
        if self._roll(self.faults.empty):
            qty = ZERO
        elif self._roll(self.faults.partial):
            qty = E.floor_to(it.qty * Decimal(str(self.rng.uniform(0.1, 0.9))), c.bn_step)
        filled, quote = _walk(asks if it.side == E.BUY else bids, qty, it.limit_px, it.side == E.BUY, c.bn_step) if qty > 0 else (ZERO, ZERO)
        fills = []
        if filled > 0:
            if it.side == E.BUY:
                com_ccy, com = (base, (filled * fee).quantize(Decimal("1e-8"))) if self.fee_in_base else ("USDT", (quote * fee).quantize(Decimal("1e-8")))
                self.free["USDT"] = self.free.get("USDT", ZERO) - quote - (com if com_ccy == "USDT" else ZERO)
                self.free[base] = self.free.get(base, ZERO) + filled - (com if com_ccy == base else ZERO)
            else:
                com_ccy, com = "USDT", (quote * fee).quantize(Decimal("1e-8"))
                self.free[base] = self.free.get(base, ZERO) - filled
                self.free["USDT"] = self.free.get("USDT", ZERO) + quote - com
            fills = [{"price": str(quote / filled), "qty": str(filled), "commission": str(com), "commissionAsset": com_ccy, "tradeId": self.next_oid}]
        status = "FILLED" if filled == it.qty else "EXPIRED"
        ans = {"symbol": it.symbol, "orderId": self.next_oid, "clientOrderId": it.cloid, "status": status, "executedQty": str(filled),
               "cummulativeQuoteQty": str(quote), "fills": fills}
        self.next_oid += 1
        self.orders[it.cloid] = ans
        self.executions[it.cloid] += 1
        return self._outcome(it, ans, fills)

    def _outcome(self, it: E.Intent, ans: Mapping[str, Any], fills, via: str = "answer") -> E.Outcome:
        real = B.BinanceSpot.__new__(B.BinanceSpot)          # the real client's answer parser, without its transport
        real.symbols = {}
        return real._from_order(it, ans, fills=fills, via=via)

    def lookup(self, it: E.Intent) -> E.Outcome:
        self.clock.advance(self.rng.randint(2, 5))
        self._process_inflight()
        if self.faults.down or self._roll(self.faults.lookup_fail):
            return E.Outcome(E.UNKNOWN, reason="simulated lookup failure", via="lookup")
        ans = self.orders.get(it.cloid)
        if ans is not None:
            return self._outcome(it, ans, ans["fills"], via="lookup")
        if self.server_now() >= it.ts_ms + self.recv_window_ms + B.SETTLE_MS:
            return E.Outcome(E.UNSENT, reason="not found past recvWindow", via="expired")
        return E.Outcome(E.UNKNOWN, reason="not found yet", via="lookup")


class SimHyperliquid(_Venue):
    venue = E.HL
    EXPIRES_MS = int(X.BATCH_EXPIRES_S * 1000)

    def __init__(self, market: SimMarket, clock: SimClock, seed: int = 2, faults: Optional[Faults] = None,
                 account_value: Decimal = Decimal("5000"), fee_bp: Decimal = Decimal("4.5")):
        super().__init__(market, clock, seed, faults)
        self.pos: Dict[str, Decimal] = {}
        self.account_value, self.fee_bp = Decimal(account_value), Decimal(fee_bp)
        self.liq_px_override: Dict[str, Decimal] = {}
        self.flip_attempts = 0
        self.funding: Dict[str, Decimal] = {}             # hourly rate per coin, as metaAndAssetCtxs publishes it; absent = unread
        self.margin_lev: Optional[Decimal] = None         # set: totalMarginUsed = notional / margin_lev; None: margin unread
        self.book_reads = 0

    def stamp(self) -> int:
        return self.clock.wall

    def rules(self, coin: str, symbol: str = "") -> E.Rules:
        c = self.m.coins[coin]
        return E.Rules(step=c.hl_step, min_qty=c.hl_step, min_notional=E.HL_MIN_ORDER_USDC)

    def book(self, coin: str, symbol: str = "") -> E.Book:
        self.book_reads += 1
        self._read()
        c = self.m.coins[coin]
        bids, asks = self.m.levels(self.m.hl_mid(coin), c, None)
        return E.make_book(bids, asks, self.clock.mono, self.clock.wall)

    def state(self) -> Dict[str, Any]:
        self._read()
        ntl = sum((abs(q) * self.m.hl_mid(c) for c, q in self.pos.items()), ZERO)
        aps = []
        for c, q in sorted(self.pos.items()):
            if q == 0:
                continue
            pos_d: Dict[str, Any] = {"coin": c, "szi": str(q)}
            if c in self.liq_px_override:
                pos_d["liquidationPx"] = str(self.liq_px_override[c])
            aps.append({"position": pos_d})
        ms = {"accountValue": str(self.account_value), "totalNtlPos": str(ntl)}
        if self.margin_lev is not None:
            ms["totalMarginUsed"] = str(ntl / self.margin_lev)
        return {"marginSummary": ms, "assetPositions": aps, "time": self.clock.wall}

    def margin_used(self, st: Optional[Mapping[str, Any]] = None) -> Optional[Decimal]:
        st = st if st is not None else self.state()
        raw = st["marginSummary"].get("totalMarginUsed")
        return None if raw is None else E.D(raw)

    def funding_rates(self) -> Dict[str, Decimal]:
        if self.faults.down:                              # no random draw here: seeded runs replay exactly as before
            raise B.TransportError("simulated connection reset")
        return dict(self.funding)

    def positions(self, st: Optional[Mapping[str, Any]] = None) -> Dict[str, Decimal]:
        st = st if st is not None else self.state()
        return {p["position"]["coin"]: E.D(p["position"]["szi"]) for p in st["assetPositions"]}

    def account(self, st: Optional[Mapping[str, Any]] = None) -> Tuple[Decimal, Decimal]:
        st = st if st is not None else self.state()
        return E.D(st["marginSummary"]["accountValue"]), E.D(st["marginSummary"]["totalNtlPos"])

    def liquidation_prices(self, st: Optional[Mapping[str, Any]] = None) -> Dict[str, Decimal]:
        st = st if st is not None else self.state()
        out: Dict[str, Decimal] = {}
        for ap in st.get("assetPositions") or ():
            p = ap.get("position") or {}
            raw = p.get("liquidationPx")
            if raw not in (None, ""):
                out[str(p["coin"])] = E.D(raw)
        return out

    def _process_inflight(self) -> None:
        keep = []
        for arrive, it in self.inflight:
            if arrive <= self.clock.wall:
                if arrive <= it.ts_ms + self.EXPIRES_MS:
                    self._execute(it)
            else:
                keep.append((arrive, it))
        self.inflight = keep

    def send(self, it: E.Intent) -> E.Outcome:
        self.sends[it.cloid] += 1
        self.clock.advance(self.rng.randint(200, 900))
        self._process_inflight()
        f = self.faults
        if f.down or self._roll(f.reset_before):
            return E.Outcome(E.UNKNOWN, reason="simulated reset before arrival", via="transport")
        if self._roll(f.delay):
            self.inflight.append((self.clock.wall + self.rng.randint(500, self.EXPIRES_MS - 1000), it))
            return E.Outcome(E.UNKNOWN, reason="simulated slow action", via="transport")
        out = self._execute(it)
        if self._roll(f.reset_after):
            return E.Outcome(E.UNKNOWN, reason="simulated reset after execution", via="transport")
        return out

    def _execute(self, it: E.Intent) -> E.Outcome:
        c = self.m.coins[it.coin]
        if it.cloid in self.orders:
            return E.Outcome(E.DONE, status="refused", reason="duplicate cloid")
        if (it.qty / c.hl_step) % 1 != 0:
            return E.Outcome(E.DONE, status="refused", reason="invalid size")
        if self._roll(self.faults.reject):
            return E.Outcome(E.DONE, status="refused", reason="simulated: Insufficient margin to place order.")
        held = self.pos.get(it.coin, ZERO)
        qty = it.qty
        if it.side == E.BUY:
            if not it.reduce_only:
                self.flip_attempts += 1
            qty = min(qty, max(-held, ZERO)) if it.reduce_only else qty
            if qty <= 0:
                return E.Outcome(E.DONE, status="refused", reason="Reduce only order would increase position.")
        elif it.reduce_only:
            return E.Outcome(E.DONE, status="refused", reason="Reduce only order would increase position.")
        if self._roll(self.faults.empty):
            return E.Outcome(E.DONE, status="refused", reason="Order could not immediately match against any resting orders.")
        if self._roll(self.faults.partial):
            qty = E.floor_to(qty * Decimal(str(self.rng.uniform(0.1, 0.9))), c.hl_step)
        mid = self.m.hl_mid(it.coin)
        bids, asks = self.m.levels(mid, c, None)
        lim = it.ref_px * (1 + it.slip_bp / E.BP) if it.side == E.BUY else it.ref_px * (1 - it.slip_bp / E.BP)
        filled, quote = _walk(asks if it.side == E.BUY else bids, qty, lim, it.side == E.BUY, c.hl_step) if qty > 0 else (ZERO, ZERO)
        if filled <= 0:
            return E.Outcome(E.DONE, status="refused", reason="Order could not immediately match against any resting orders.")
        self.pos[it.coin] = held + (filled if it.side == E.BUY else -filled)
        fee = quote * self.fee_bp / E.BP
        self.account_value -= fee
        rec = {"filled": filled, "avg": quote / filled, "fee": fee, "oid": str(self.next_oid)}
        self.next_oid += 1
        self.orders[it.cloid] = rec
        self.executions[it.cloid] += 1
        return E.Outcome(E.DONE, filled=filled, avg_px=rec["avg"], fee=fee, fee_ccy="USDC", status="filled", venue_order_id=rec["oid"])

    def lookup(self, it: E.Intent) -> E.Outcome:
        self.clock.advance(self.rng.randint(20, 80))
        self._process_inflight()
        if self.faults.down or self._roll(self.faults.lookup_fail):
            return E.Outcome(E.UNKNOWN, reason="simulated lookup failure", via="lookup")
        r = self.orders.get(it.cloid)
        if r is not None:
            return E.Outcome(E.DONE, filled=r["filled"], avg_px=r["avg"], fee=r["fee"], fee_ccy="USDC", status="filled", via="lookup",
                             venue_order_id=r["oid"])
        dead = it.ts_ms + self.EXPIRES_MS + X.MAX_CLOCK_OFFSET_MS + int(X.BATCH_SETTLE_S * 1000) + H.PROOF_MARGIN_MS
        if self.clock.wall >= dead:
            return E.Outcome(E.UNSENT, reason="unknown past the action's expiry", via="expired")
        return E.Outcome(E.UNKNOWN, reason="not found yet", via="lookup")
