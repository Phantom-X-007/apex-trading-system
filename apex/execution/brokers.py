"""Broker adapters behind one interface: Paper (simulated fills on a real or replayed feed),
MetaTrader 5 (IC Markets) and ccxt (Binance/Bybit futures).

Every live entry carries a BROKER-SIDE protective stop. The MQL EA kept its stop in memory, so a
VPS restart or disconnect left positions naked. Here the lifecycle's stop is mirrored to the
broker on entry and every time it ratchets.
"""
from __future__ import annotations

import logging
import os
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from ..core.types import SymbolSpec

log = logging.getLogger(__name__)


@dataclass
class OrderResult:
    ok: bool
    price: float = float("nan")
    lots: float = 0.0
    ticket: Optional[int] = None
    error: str = ""


@dataclass
class BrokerPosition:
    ticket: int
    symbol: str
    side: int
    lots: float
    price: float
    sl: float = 0.0


class Broker(ABC):
    name = "broker"

    @abstractmethod
    def spec(self, symbol: str) -> SymbolSpec: ...
    @abstractmethod
    def bars(self, symbol: str, timeframe: str, n: int) -> pd.DataFrame: ...
    @abstractmethod
    def quote(self, symbol: str) -> Tuple[float, float]: ...
    @abstractmethod
    def equity(self) -> float: ...
    @abstractmethod
    def positions(self, symbol: str) -> List[BrokerPosition]: ...
    @abstractmethod
    def market_order(self, symbol: str, side: int, lots: float, sl: Optional[float], comment: str = "") -> OrderResult: ...
    @abstractmethod
    def close(self, symbol: str, ticket: int, lots: float) -> OrderResult: ...
    @abstractmethod
    def modify_sl(self, symbol: str, ticket: int, sl: float) -> bool: ...

    def close_all(self, symbol: str) -> List[OrderResult]:
        return [self.close(symbol, p.ticket, p.lots) for p in self.positions(symbol)]


# ============================================================================ paper
class ReplayFeed:
    """Offline feed: reveals a historical frame one bar at a time. Used for paper dry-runs and tests."""

    def __init__(self, df: pd.DataFrame, start: int = 3000):
        self.df = df
        self.i = start

    def advance(self) -> bool:
        if self.i >= len(self.df):
            return False
        self.i += 1
        return True

    def bars(self, n: int) -> pd.DataFrame:
        # include the "forming" bar like a live terminal does (runner drops it)
        return self.df.iloc[max(0, self.i - n):self.i + 1]

    def quote(self) -> float:
        return float(self.df["close"].iloc[min(self.i, len(self.df) - 1)])


class PaperBroker(Broker):
    name = "paper"

    def __init__(self, specs: Dict[str, SymbolSpec], equity: float = 10_000.0, feeds: Dict[str, object] | None = None,
                 live_source: Optional[Broker] = None):
        self.specs = specs
        self.cash = equity
        self.feeds = feeds or {}
        self.live = live_source
        self._pos: Dict[int, BrokerPosition] = {}
        self._next = 1

    def spec(self, symbol):
        return self.specs[symbol]

    def bars(self, symbol, timeframe, n):
        if symbol in self.feeds:
            return self.feeds[symbol].bars(n)
        return self.live.bars(symbol, timeframe, n)

    def quote(self, symbol):
        if symbol in self.feeds:
            bid = self.feeds[symbol].quote()
            return bid, bid + self.specs[symbol].spread
        return self.live.quote(symbol)

    def _pnl(self, p: BrokerPosition, bid: float, ask: float) -> float:
        exit_px = bid if p.side > 0 else ask
        return p.side * (exit_px - p.price) * p.lots * self.specs[p.symbol].contract_size

    def equity(self):
        eq = self.cash
        for p in self._pos.values():
            bid, ask = self.quote(p.symbol)
            eq += self._pnl(p, bid, ask)
        return eq

    def positions(self, symbol):
        self._check_stops(symbol)
        return [p for p in self._pos.values() if p.symbol == symbol]

    def _check_stops(self, symbol):
        bid, ask = self.quote(symbol)
        for t, p in list(self._pos.items()):
            if p.symbol == symbol and p.sl:
                hit = (p.side > 0 and bid <= p.sl) or (p.side < 0 and ask >= p.sl)
                if hit:
                    self.cash += p.side * (p.sl - p.price) * p.lots * self.specs[symbol].contract_size
                    del self._pos[t]

    def market_order(self, symbol, side, lots, sl, comment=""):
        bid, ask = self.quote(symbol)
        sp = self.specs[symbol]
        px = (ask if side > 0 else bid) + side * sp.slippage
        t = self._next
        self._next += 1
        self._pos[t] = BrokerPosition(t, symbol, side, lots, px, sl or 0.0)
        return OrderResult(True, px, lots, t)

    def close(self, symbol, ticket, lots):
        p = self._pos.get(ticket)
        if p is None:
            return OrderResult(False, error="no such ticket")
        bid, ask = self.quote(symbol)
        sp = self.specs[symbol]
        px = (bid if p.side > 0 else ask) - p.side * sp.slippage
        q = min(lots, p.lots)
        self.cash += p.side * (px - p.price) * q * sp.contract_size - sp.commission_per_lot * q
        p.lots = round(p.lots - q, 10)
        if p.lots <= 1e-12:
            del self._pos[ticket]
        return OrderResult(True, px, q, ticket)

    def modify_sl(self, symbol, ticket, sl):
        if ticket in self._pos:
            self._pos[ticket].sl = sl
            return True
        return False


# ============================================================================ MetaTrader 5
class MT5Broker(Broker):
    """IC Markets MT5 via the MetaTrader5 package (terminal must be running and logged in).

    Owner rule (2026-11-26): MT5 is Strategy Tester and DEMO only, never a live account. market_order() therefore refuses
    to open a position unless the account the terminal is logged into right now reports ACCOUNT_TRADE_MODE_DEMO, checked
    on every order (a re-login mid-session is caught). Unreadable account info refuses too (fail closed). The only way
    past it is the owner's own act of setting APEX_MT5_ALLOW_LIVE=1. close() and modify_sl() are never blocked: risk
    reductions must always go through (AGENTS.md), and with opening blocked APEX cannot hold a live MT5 position anyway.
    Reads (bars, quotes, equity, positions) are unaffected.
    """

    name = "mt5"
    LIVE_OVERRIDE_ENV = "APEX_MT5_ALLOW_LIVE"
    RETRY_CODES = {10004, 10020, 10021, 10024}  # requote, price changed, no quotes, too many requests

    def __init__(self, magic: int = 2340919, deviation: int = 30, login: Optional[int] = None,
                 password: Optional[str] = None, server: Optional[str] = None, server_gmt_offset: Optional[float] = None,
                 commission_per_lot: float = 7.0):
        import MetaTrader5 as mt5

        self.mt5 = mt5
        self.magic = magic
        self.deviation = deviation
        self.commission = commission_per_lot
        kw = {k: v for k, v in {"login": login, "password": password, "server": server}.items() if v}
        if not mt5.initialize(**kw):
            raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
        self.offset = server_gmt_offset
        self._specs: Dict[str, SymbolSpec] = {}

    def _gmt_offset(self, symbol):
        if self.offset is None:
            tick = self.mt5.symbol_info_tick(symbol)
            self.offset = round((tick.time - time.time()) / 3600) if tick else 0
        return self.offset

    def spec(self, symbol):
        if symbol not in self._specs:
            self.mt5.symbol_select(symbol, True)
            i = self.mt5.symbol_info(symbol)
            self._specs[symbol] = SymbolSpec(symbol, i.trade_contract_size, i.volume_min, i.volume_step, i.volume_max,
                                             i.trade_tick_size, spread=i.spread * i.point,
                                             commission_per_lot=self.commission, swap_long=i.swap_long,
                                             swap_short=i.swap_short)
        return self._specs[symbol]

    def bars(self, symbol, timeframe, n):
        tf = getattr(self.mt5, f"TIMEFRAME_{timeframe}")
        r = self.mt5.copy_rates_from_pos(symbol, tf, 0, n)
        if r is None:
            raise RuntimeError(f"copy_rates failed: {self.mt5.last_error()}")
        df = pd.DataFrame(r)
        df.index = pd.to_datetime(df["time"], unit="s") - pd.Timedelta(hours=self._gmt_offset(symbol))
        df = df.rename(columns={"tick_volume": "volume"})
        df["spread_px"] = df["spread"] * self.mt5.symbol_info(symbol).point
        return df[["open", "high", "low", "close", "volume", "spread_px"]]

    def quote(self, symbol):
        t = self.mt5.symbol_info_tick(symbol)
        return t.bid, t.ask

    def equity(self):
        return float(self.mt5.account_info().equity)

    def positions(self, symbol):
        ps = self.mt5.positions_get(symbol=symbol) or []
        return [BrokerPosition(p.ticket, symbol, 1 if p.type == self.mt5.POSITION_TYPE_BUY else -1, p.volume,
                               p.price_open, p.sl) for p in ps if p.magic == self.magic]

    def _filling(self, symbol):
        fm = self.mt5.symbol_info(symbol).filling_mode
        if fm & 2:
            return self.mt5.ORDER_FILLING_IOC
        if fm & 1:
            return self.mt5.ORDER_FILLING_FOK
        return self.mt5.ORDER_FILLING_RETURN

    def _send(self, req) -> OrderResult:
        for attempt in range(4):
            bid, ask = self.quote(req["symbol"])
            req["price"] = ask if req["type"] == self.mt5.ORDER_TYPE_BUY else bid
            res = self.mt5.order_send(req)
            if res is None:
                return OrderResult(False, error=str(self.mt5.last_error()))
            if res.retcode == self.mt5.TRADE_RETCODE_DONE:
                return OrderResult(True, res.price, res.volume, res.order)
            if res.retcode not in self.RETRY_CODES:
                return OrderResult(False, error=f"retcode {res.retcode} {res.comment}")
            time.sleep(0.25 * (attempt + 1))
        return OrderResult(False, error="retries exhausted")

    def open_block_reason(self) -> Optional[str]:
        """Why opening a position is refused right now, or None when the account is a demo (or the owner override is set)."""
        try:
            ai = self.mt5.account_info()
        except Exception as e:  # noqa: BLE001 - any failure to read the account refuses
            return f"MT5 account_info failed ({type(e).__name__}): opening refused (fail closed)"
        if ai is None:
            return "MT5 account_info unavailable: opening refused (fail closed)"
        demo_mode = getattr(self.mt5, "ACCOUNT_TRADE_MODE_DEMO", 0)
        if getattr(ai, "trade_mode", None) == demo_mode:
            return None
        if os.environ.get(self.LIVE_OVERRIDE_ENV) == "1":
            return None
        return (f"MT5 account is not a demo (trade_mode={getattr(ai, 'trade_mode', None)}): opening refused. Owner rule 2026-11-26: "
                f"MT5 is Strategy Tester / demo only; only the owner may set {self.LIVE_OVERRIDE_ENV}=1")

    def market_order(self, symbol, side, lots, sl, comment=""):
        blocked = self.open_block_reason()
        if blocked:
            return OrderResult(False, error=blocked)
        sp = self.spec(symbol)
        fills: List[OrderResult] = []
        for chunk in sp.split_volume(lots):  # algo.mqh: split orders above SYMBOL_VOLUME_MAX
            req = {"action": self.mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": chunk,
                   "type": self.mt5.ORDER_TYPE_BUY if side > 0 else self.mt5.ORDER_TYPE_SELL,
                   "deviation": self.deviation, "magic": self.magic, "comment": comment[:30],
                   "type_filling": self._filling(symbol), "type_time": self.mt5.ORDER_TIME_GTC}
            if sl:
                req["sl"] = sp.round_price(sl)
            r = self._send(req)
            if not r.ok:
                return r if not fills else OrderResult(True, fills[0].price, sum(f.lots for f in fills), fills[0].ticket, r.error)
            fills.append(r)
        vol = sum(f.lots for f in fills)
        avg = sum(f.price * f.lots for f in fills) / vol
        pos = self.positions(symbol)
        return OrderResult(True, avg, vol, pos[-1].ticket if pos else fills[0].ticket)

    def close(self, symbol, ticket, lots):
        ps = [p for p in self.positions(symbol) if p.ticket == ticket]
        if not ps:
            return OrderResult(False, error="position not found")
        p = ps[0]
        req = {"action": self.mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": self.spec(symbol).floor_volume(min(lots, p.lots)) or p.lots,
               "type": self.mt5.ORDER_TYPE_SELL if p.side > 0 else self.mt5.ORDER_TYPE_BUY, "position": ticket,
               "deviation": self.deviation, "magic": self.magic, "type_filling": self._filling(symbol)}
        return self._send(req)

    def modify_sl(self, symbol, ticket, sl):
        req = {"action": self.mt5.TRADE_ACTION_SLTP, "symbol": symbol, "position": ticket,
               "sl": self.spec(symbol).round_price(sl), "magic": self.magic}
        res = self.mt5.order_send(req)
        return bool(res and res.retcode == self.mt5.TRADE_RETCODE_DONE)


# ============================================================================ ccxt
class CCXTBroker(Broker):
    """USDⓈ-M futures via ccxt, one-way mode. Protective stop = reduce-only STOP_MARKET order.

    LEGACY, sandbox only (fenced 2026-11-26): market_order() sends a plain market order with no client order id, so a retry
    after a lost acknowledgement can double a position. It therefore refuses to open anything outside ccxt sandbox mode unless
    the owner sets APEX_CCXT_ALLOW_LIVE=1. close() and modify_sl() (reduce-only) are never blocked: risk reductions always go
    through. Production Binance execution goes through the dedicated pair executor (docs/design/bn_hl_pair_executor.md).
    """

    name = "ccxt"
    LIVE_OVERRIDE_ENV = "APEX_CCXT_ALLOW_LIVE"

    def __init__(self, exchange: str = "binanceusdm", api_key: str = "", secret: str = "", sandbox: bool = True):
        import ccxt

        self.ex = getattr(ccxt, exchange)({"apiKey": api_key, "secret": secret, "enableRateLimit": True})
        self.sandbox = bool(sandbox)
        if self.sandbox:
            self.ex.set_sandbox_mode(True)
        self.ex.load_markets()
        self._stops: Dict[str, str] = {}

    def spec(self, symbol):
        m = self.ex.market(symbol)
        step = m["precision"]["amount"]
        step = step if isinstance(step, float) and step < 1 else 10 ** -(step or 3)
        return SymbolSpec(symbol, m.get("contractSize") or 1, m["limits"]["amount"]["min"] or step, step,
                          m["limits"]["amount"]["max"] or 1e6, 10 ** -(m["precision"]["price"] or 2)
                          if not isinstance(m["precision"]["price"], float) else m["precision"]["price"])

    def bars(self, symbol, timeframe, n):
        tf = {"M1": "1m", "M5": "5m", "M15": "15m", "M30": "30m", "H1": "1h"}.get(timeframe, timeframe)
        b = self.ex.fetch_ohlcv(symbol, tf, limit=min(n, 1500))
        df = pd.DataFrame(b, columns=["time", "open", "high", "low", "close", "volume"])
        df.index = pd.to_datetime(df.pop("time"), unit="ms")
        return df

    def quote(self, symbol):
        t = self.ex.fetch_ticker(symbol)
        return float(t["bid"] or t["last"]), float(t["ask"] or t["last"])

    def equity(self):
        b = self.ex.fetch_balance()
        return float(b["total"].get("USDT", 0.0))

    def positions(self, symbol):
        out = []
        for p in self.ex.fetch_positions([symbol]):
            amt = float(p.get("contracts") or 0)
            if amt:
                out.append(BrokerPosition(1, symbol, 1 if p["side"] == "long" else -1, amt, float(p["entryPrice"])))
        return out

    def open_block_reason(self) -> Optional[str]:
        """Why opening a position is refused, or None in sandbox mode (or with the owner's explicit override)."""
        if getattr(self, "sandbox", False):
            return None
        if os.environ.get(self.LIVE_OVERRIDE_ENV) == "1":
            return None
        return (f"legacy ccxt broker is sandbox-only (no idempotent client order id): opening refused on a live exchange; "
                f"only the owner may set {self.LIVE_OVERRIDE_ENV}=1")

    def market_order(self, symbol, side, lots, sl, comment=""):
        blocked = self.open_block_reason()
        if blocked:
            return OrderResult(False, error=blocked)
        o = self.ex.create_order(symbol, "market", "buy" if side > 0 else "sell", lots)
        px = float(o.get("average") or o.get("price") or self.quote(symbol)[0])
        if sl:
            self.modify_sl(symbol, 1, sl, side=side, lots=lots)
        return OrderResult(True, px, lots, 1)

    def close(self, symbol, ticket, lots):
        ps = self.positions(symbol)
        if not ps:
            return OrderResult(False, error="flat")
        p = ps[0]
        o = self.ex.create_order(symbol, "market", "sell" if p.side > 0 else "buy", min(lots, p.lots), params={"reduceOnly": True})
        if min(lots, p.lots) >= p.lots and symbol in self._stops:
            try:
                self.ex.cancel_order(self._stops.pop(symbol), symbol)
            except Exception:
                pass
        return OrderResult(True, float(o.get("average") or 0), min(lots, p.lots), 1)

    def modify_sl(self, symbol, ticket, sl, side: int = 0, lots: float = 0.0):
        """Place the replacement reduce-only STOP_MARKET BEFORE cancelling the old stop so a failed
        placement never leaves a live position naked."""
        if not side:
            ps = self.positions(symbol)
            if not ps:
                return False
            side, lots = ps[0].side, ps[0].lots
        old_id = self._stops.get(symbol)
        o = self.ex.create_order(
            symbol,
            "STOP_MARKET",
            "sell" if side > 0 else "buy",
            lots,
            params={"stopPrice": self.ex.price_to_precision(symbol, sl), "reduceOnly": True},
        )
        new_id = o["id"]
        self._stops[symbol] = new_id
        if old_id and old_id != new_id:
            try:
                self.ex.cancel_order(old_id, symbol)
            except Exception as exc:
                log.warning(
                    "CCXTBroker.modify_sl: replacement stop %s placed for %s, failed to cancel old stop %s: %s",
                    new_id,
                    symbol,
                    old_id,
                    exc,
                )
        return True
