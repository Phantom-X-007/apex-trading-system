"""Deterministic Price-Time Priority (FIFO) Continuous Limit Order Book (CLOB)
Matching Engine & Multi-Agent Synthetic Market Microstructure Simulator.

Why it exists
  Live quoting and execution algorithms (such as Intafaced House MM and Smart
  Maker engines) cannot be validated by mid-price backtests: real maker PnL is
  governed by exact tick/lot quantization, FIFO queue priority, order-type
  semantics (POST_ONLY, IOC, FOK, STOP_MARKET, REDUCE_ONLY), self-trade
  prevention, and asynchronous wire latency races where a maker's cancel
  arrives milliseconds AFTER an informed taker sweep has already picked off a
  stale quote.

  This module provides a strictly offline, zero-I/O, bit-for-bit deterministic
  exact-Decimal CLOB matching engine, a discrete-event latency queue, four
  seeded synthetic market microstructure scenarios, and a benchmark runner for
  repeatable pre-live stress testing.

Formal specification: docs/pending/DETERMINISTIC_CLOB_SIM_SPEC.md
Governing mandates:   docs/GROUND_TRUTH.md (§0, §1, §3, §6)
"""
from __future__ import annotations

import bisect
from collections import deque
from dataclasses import dataclass, field
from decimal import (
    Decimal,
    InvalidOperation,
    ROUND_CEILING,
    ROUND_DOWN,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    ROUND_UP,
)
from enum import StrEnum
import heapq
import math
from typing import Any, Callable, Deque, Dict, Iterable, List, Optional, Sequence, Tuple

import numpy as np

ZERO = Decimal("0")
ONE = Decimal("1")
TWO = Decimal("2")
BPS_DIVISOR = Decimal("10000")

SCENARIO_CALM_TWO_SIDED = "CALM_TWO_SIDED"
SCENARIO_HAWKES_TOXIC_BURST = "HAWKES_TOXIC_BURST"
SCENARIO_FLASH_CRASH_VACUUM = "FLASH_CRASH_VACUUM"
SCENARIO_LIQUIDATION_CASCADE_REBOUND = "LIQUIDATION_CASCADE_REBOUND"

SCENARIO_NAMES: Tuple[str, ...] = (
    SCENARIO_CALM_TWO_SIDED,
    SCENARIO_HAWKES_TOXIC_BURST,
    SCENARIO_FLASH_CRASH_VACUUM,
    SCENARIO_LIQUIDATION_CASCADE_REBOUND,
)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class Side(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(StrEnum):
    LIMIT = "LIMIT"
    POST_ONLY = "POST_ONLY"
    IOC = "IOC"
    FOK = "FOK"
    MARKET = "MARKET"
    STOP_MARKET = "STOP_MARKET"


class STPMode(StrEnum):
    CANCEL_NEWEST = "CANCEL_NEWEST"
    CANCEL_OLDEST = "CANCEL_OLDEST"
    DECREMENT_AND_CANCEL = "DECREMENT_AND_CANCEL"
    NONE = "NONE"


class OrderStatus(StrEnum):
    NEW = "NEW"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"
    TRIGGER_PENDING = "TRIGGER_PENDING"


_ORDER_TYPE_ALIASES: Dict[str, OrderType] = {
    "LIMIT": OrderType.LIMIT,
    "GTC": OrderType.LIMIT,
    "POST_ONLY": OrderType.POST_ONLY,
    "POST-ONLY": OrderType.POST_ONLY,
    "ALO": OrderType.POST_ONLY,
    "IOC": OrderType.IOC,
    "FOK": OrderType.FOK,
    "MARKET": OrderType.MARKET,
    "STOP_MARKET": OrderType.STOP_MARKET,
    "STOP-MARKET": OrderType.STOP_MARKET,
}


# ---------------------------------------------------------------------------
# Exact Decimal & JSON-Safe Conversion Utilities
# ---------------------------------------------------------------------------


def _normalize_side(raw: Side | str) -> Side:
    if isinstance(raw, Side):
        return raw
    if not isinstance(raw, str):
        raise ValueError(f"Invalid side: {raw!r}")
    key = raw.strip().upper()
    if key == "BUY":
        return Side.BUY
    if key == "SELL":
        return Side.SELL
    raise ValueError(f"Invalid side: {raw!r}")


def _normalize_order_type(raw: OrderType | str) -> OrderType:
    if isinstance(raw, OrderType):
        return raw
    if not isinstance(raw, str):
        raise ValueError(f"Invalid order_type: {raw!r}")
    key = raw.strip().upper()
    if key in _ORDER_TYPE_ALIASES:
        return _ORDER_TYPE_ALIASES[key]
    raise ValueError(f"Invalid order_type: {raw!r}")


def _normalize_stp_mode(raw: STPMode | str) -> STPMode:
    if isinstance(raw, STPMode):
        return raw
    if not isinstance(raw, str):
        raise ValueError(f"Invalid stp_mode: {raw!r}")
    key = raw.strip().upper()
    try:
        return STPMode(key)
    except ValueError as exc:
        raise ValueError(f"Invalid stp_mode: {raw!r}") from exc


def to_decimal(value: Decimal | int | float | str) -> Decimal:
    """Convert a numeric input to Decimal cleanly; non-finite floats become Decimal('NaN')."""
    if isinstance(value, bool):
        raise ValueError(f"Boolean is not a valid Decimal value: {value!r}")
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        try:
            return Decimal(value.strip())
        except InvalidOperation:
            return Decimal("NaN")
    if isinstance(value, float):
        if not math.isfinite(value):
            return Decimal("NaN")
        return Decimal(str(value))
    raise ValueError(f"Cannot convert {type(value).__name__} to Decimal: {value!r}")


def decimal_to_str(d: Decimal) -> str:
    """Canonical non-scientific JSON-safe string representation of a finite Decimal."""
    if not d.is_finite():
        raise ValueError(f"Non-finite Decimal cannot be serialized: {d!r}")
    if d == ZERO:
        return "0"
    s = format(d.normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _decimal_to_scaled_int(d: Decimal, target_exp: int) -> int:
    t = d.as_tuple()
    sign = -1 if t.sign else 1
    digits_int = 0
    for dig in t.digits:
        digits_int = digits_int * 10 + dig
    shift = int(t.exponent) - target_exp
    return sign * digits_int * (10 ** shift)


def is_exact_multiple(value: Decimal, step: Decimal) -> bool:
    """True iff finite value > 0 and value is an exact integer multiple of step > 0."""
    if not (value.is_finite() and step.is_finite()):
        return False
    if value <= ZERO or step <= ZERO:
        return False
    v_norm = value.normalize()
    s_norm = step.normalize()
    exp = min(int(v_norm.as_tuple().exponent), int(s_norm.as_tuple().exponent))
    v_int = _decimal_to_scaled_int(v_norm, exp)
    s_int = _decimal_to_scaled_int(s_norm, exp)
    return s_int > 0 and (v_int % s_int) == 0


def quantize_to_step(
    value: Decimal | int | float | str,
    step: Decimal,
    rounding: str = ROUND_HALF_EVEN,
) -> Decimal:
    """Quantize value to an exact integer multiple of step."""
    dec = to_decimal(value)
    if not dec.is_finite() or not step.is_finite() or step <= ZERO:
        raise ValueError(f"Cannot quantize value={value!r} with step={step!r}")
    units = (dec / step).to_integral_value(rounding=rounding)
    return units * step


def _safe_float(val: Decimal | float | int, digits: int = 8) -> float:
    f = float(val)
    if not math.isfinite(f):
        return 0.0
    out = round(f, digits)
    return 0.0 if out == 0.0 else out


# ---------------------------------------------------------------------------
# Core Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OrderSpec:
    """Immutable specification for an incoming order submission."""

    owner_id: str
    side: Side | str
    order_type: OrderType | str
    qty: Decimal | int | float | str
    price: Optional[Decimal | int | float | str] = None
    trigger_price: Optional[Decimal | int | float | str] = None
    reduce_only: bool = False
    stp_mode: STPMode | str = STPMode.CANCEL_NEWEST
    client_order_id: Optional[str] = None
    ts_ms: int = 0
    tag: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "owner_id", str(self.owner_id))
        object.__setattr__(self, "side", _normalize_side(self.side))
        object.__setattr__(self, "order_type", _normalize_order_type(self.order_type))
        object.__setattr__(self, "qty", to_decimal(self.qty))
        object.__setattr__(
            self,
            "price",
            None if self.price is None else to_decimal(self.price),
        )
        object.__setattr__(
            self,
            "trigger_price",
            None if self.trigger_price is None else to_decimal(self.trigger_price),
        )
        object.__setattr__(self, "reduce_only", bool(self.reduce_only))
        object.__setattr__(self, "stp_mode", _normalize_stp_mode(self.stp_mode))
        object.__setattr__(
            self,
            "client_order_id",
            None if self.client_order_id is None else str(self.client_order_id),
        )
        object.__setattr__(self, "ts_ms", int(self.ts_ms))
        object.__setattr__(self, "tag", str(self.tag))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "owner_id": self.owner_id,
            "side": str(self.side),
            "order_type": str(self.order_type),
            "qty": decimal_to_str(self.qty) if self.qty.is_finite() else "NaN",
            "price": (
                None
                if self.price is None
                else (decimal_to_str(self.price) if self.price.is_finite() else "NaN")
            ),
            "trigger_price": (
                None
                if self.trigger_price is None
                else (
                    decimal_to_str(self.trigger_price)
                    if self.trigger_price.is_finite()
                    else "NaN"
                )
            ),
            "reduce_only": self.reduce_only,
            "stp_mode": str(self.stp_mode),
            "client_order_id": self.client_order_id,
            "ts_ms": self.ts_ms,
            "tag": self.tag,
        }


@dataclass
class RestingOrder:
    """Live order resting in an L2 FIFO price-level queue or pending stop book."""

    order_id: str
    client_order_id: Optional[str]
    owner_id: str
    side: Side
    order_type: OrderType
    price: Optional[Decimal]
    qty: Decimal
    remaining_qty: Decimal
    filled_qty: Decimal = ZERO
    trigger_price: Optional[Decimal] = None
    reduce_only: bool = False
    stp_mode: STPMode = STPMode.CANCEL_NEWEST
    created_ts_ms: int = 0
    updated_ts_ms: int = 0
    seq: int = 0
    status: OrderStatus = OrderStatus.NEW
    tag: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order_id": self.order_id,
            "client_order_id": self.client_order_id,
            "owner_id": self.owner_id,
            "side": str(self.side),
            "order_type": str(self.order_type),
            "price": None if self.price is None else decimal_to_str(self.price),
            "qty": decimal_to_str(self.qty),
            "remaining_qty": decimal_to_str(self.remaining_qty),
            "filled_qty": decimal_to_str(self.filled_qty),
            "trigger_price": (
                None
                if self.trigger_price is None
                else decimal_to_str(self.trigger_price)
            ),
            "reduce_only": self.reduce_only,
            "stp_mode": str(self.stp_mode),
            "created_ts_ms": int(self.created_ts_ms),
            "updated_ts_ms": int(self.updated_ts_ms),
            "seq": int(self.seq),
            "status": str(self.status),
            "tag": self.tag,
        }


@dataclass(frozen=True)
class TradeFill:
    """Immutable fill execution record priced strictly at the resting maker's tick."""

    trade_id: str
    seq: int
    ts_ms: int
    symbol: str
    price: Decimal
    qty: Decimal
    notional: Decimal
    aggressor_side: Side
    maker_order_id: str
    maker_client_order_id: Optional[str]
    maker_owner_id: str
    taker_order_id: str
    taker_client_order_id: Optional[str]
    taker_owner_id: str
    maker_fee: Decimal
    taker_fee: Decimal
    maker_tag: str = ""
    taker_tag: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "trade_id": self.trade_id,
            "seq": int(self.seq),
            "ts_ms": int(self.ts_ms),
            "symbol": self.symbol,
            "price": decimal_to_str(self.price),
            "qty": decimal_to_str(self.qty),
            "notional": decimal_to_str(self.notional),
            "aggressor_side": str(self.aggressor_side),
            "maker_order_id": self.maker_order_id,
            "maker_client_order_id": self.maker_client_order_id,
            "maker_owner_id": self.maker_owner_id,
            "taker_order_id": self.taker_order_id,
            "taker_client_order_id": self.taker_client_order_id,
            "taker_owner_id": self.taker_owner_id,
            "maker_fee": decimal_to_str(self.maker_fee),
            "taker_fee": decimal_to_str(self.taker_fee),
            "maker_tag": self.maker_tag,
            "taker_tag": self.taker_tag,
        }


@dataclass(frozen=True)
class OrderAck:
    """Deterministic acknowledgement for order submit, cancel, modify, or stop trigger."""

    order_id: Optional[str]
    client_order_id: Optional[str]
    owner_id: str
    side: Side
    order_type: OrderType
    status: OrderStatus
    ts_ms: int
    seq: int
    qty: Decimal
    filled_qty: Decimal
    remaining_qty: Decimal
    avg_fill_price: Optional[Decimal] = None
    price: Optional[Decimal] = None
    trigger_price: Optional[Decimal] = None
    reject_reason: Optional[str] = None
    fills: Tuple[TradeFill, ...] = ()
    stp_cancelled_order_ids: Tuple[str, ...] = ()
    stp_decremented_qty: Decimal = ZERO
    reduce_only: bool = False
    tag: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "order_id": self.order_id,
            "client_order_id": self.client_order_id,
            "owner_id": self.owner_id,
            "side": str(self.side),
            "order_type": str(self.order_type),
            "status": str(self.status),
            "ts_ms": int(self.ts_ms),
            "seq": int(self.seq),
            "qty": decimal_to_str(self.qty) if self.qty.is_finite() else "NaN",
            "filled_qty": decimal_to_str(self.filled_qty),
            "remaining_qty": decimal_to_str(self.remaining_qty),
            "avg_fill_price": (
                None
                if self.avg_fill_price is None
                else decimal_to_str(self.avg_fill_price)
            ),
            "price": (
                None
                if self.price is None
                else (decimal_to_str(self.price) if self.price.is_finite() else "NaN")
            ),
            "trigger_price": (
                None
                if self.trigger_price is None
                else (
                    decimal_to_str(self.trigger_price)
                    if self.trigger_price.is_finite()
                    else "NaN"
                )
            ),
            "reject_reason": self.reject_reason,
            "fills": [f.to_dict() for f in self.fills],
            "stp_cancelled_order_ids": list(self.stp_cancelled_order_ids),
            "stp_decremented_qty": decimal_to_str(self.stp_decremented_qty),
            "reduce_only": self.reduce_only,
            "tag": self.tag,
        }


@dataclass
class _AccountBook:
    owner_id: str
    position: Decimal = ZERO
    cost_basis: Decimal = ZERO
    avg_entry_price: Decimal = ZERO
    realized_pnl: Decimal = ZERO
    fees_paid: Decimal = ZERO
    maker_volume: Decimal = ZERO
    taker_volume: Decimal = ZERO
    maker_fills: int = 0
    taker_fills: int = 0


# ---------------------------------------------------------------------------
# Deterministic Price-Time Priority (FIFO) CLOB Matching Engine
# ---------------------------------------------------------------------------


class DeterministicCLOB:
    """Exact-Decimal Price-Time Priority (FIFO) Continuous Limit Order Book.

    Supports LIMIT, POST_ONLY (ALO), IOC, FOK, MARKET, STOP_MARKET, REDUCE_ONLY
    enforcement, duplicate client_order_id rejection, and all three STP modes
    (CANCEL_NEWEST, CANCEL_OLDEST, DECREMENT_AND_CANCEL).
    """

    def __init__(
        self,
        symbol: str = "PERP-USD",
        tick_size: Decimal | int | float | str = Decimal("0.01"),
        lot_size: Decimal | int | float | str = Decimal("0.001"),
        maker_fee_bps: Decimal | int | float | str = Decimal("1.5"),
        taker_fee_bps: Decimal | int | float | str = Decimal("4.5"),
        min_notional: Decimal | int | float | str = Decimal("0"),
        default_stp_mode: STPMode | str = STPMode.CANCEL_NEWEST,
    ) -> None:
        self.symbol = str(symbol)
        self.tick_size = to_decimal(tick_size)
        self.lot_size = to_decimal(lot_size)
        self.maker_fee_bps = to_decimal(maker_fee_bps)
        self.taker_fee_bps = to_decimal(taker_fee_bps)
        self.min_notional = to_decimal(min_notional)
        self.default_stp_mode = _normalize_stp_mode(default_stp_mode)

        if not self.tick_size.is_finite() or self.tick_size <= ZERO:
            raise ValueError(f"tick_size must be finite > 0, got {tick_size!r}")
        if not self.lot_size.is_finite() or self.lot_size <= ZERO:
            raise ValueError(f"lot_size must be finite > 0, got {lot_size!r}")
        if not self.maker_fee_bps.is_finite() or not self.taker_fee_bps.is_finite():
            raise ValueError("Fee bps must be finite")
        if not self.min_notional.is_finite() or self.min_notional < ZERO:
            raise ValueError(f"min_notional must be finite >= 0, got {min_notional!r}")

        self.maker_fee_rate: Decimal = self.maker_fee_bps / BPS_DIVISOR
        self.taker_fee_rate: Decimal = self.taker_fee_bps / BPS_DIVISOR

        # Price levels: price -> FIFO deque of RestingOrder
        self._bids: Dict[Decimal, Deque[RestingOrder]] = {}
        self._asks: Dict[Decimal, Deque[RestingOrder]] = {}
        # Sorted ascending active price keys: best bid = _bid_prices[-1], best ask = _ask_prices[0]
        self._bid_prices: List[Decimal] = []
        self._ask_prices: List[Decimal] = []

        self._orders: Dict[str, RestingOrder] = {}
        self._stop_orders: Dict[str, RestingOrder] = {}
        self._client_id_index: Dict[Tuple[str, str], str] = {}
        self._accounts: Dict[str, _AccountBook] = {}
        self._trades: List[TradeFill] = []

        self.now_ms: int = 0
        self.seq: int = 0
        self._order_counter: int = 0
        self._trade_counter: int = 0
        self.last_trade_price: Optional[Decimal] = None
        self.mark_price: Optional[Decimal] = None

    # ------------------------------------------------------------------ internals

    def _advance_clock(self, ts_ms: Optional[int], spec_ts_ms: int = 0) -> int:
        if ts_ms is not None:
            t = int(ts_ms)
        elif spec_ts_ms > 0:
            t = int(spec_ts_ms)
        else:
            t = self.now_ms
        if t > self.now_ms:
            self.now_ms = t
        return self.now_ms

    def _next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def _next_order_id(self) -> str:
        self._order_counter += 1
        return f"ord-{self._order_counter:08d}"

    def _next_trade_id(self) -> str:
        self._trade_counter += 1
        return f"trd-{self._trade_counter:08d}"

    def _get_account(self, owner_id: str) -> _AccountBook:
        acct = self._accounts.get(owner_id)
        if acct is None:
            acct = _AccountBook(owner_id=owner_id)
            self._accounts[owner_id] = acct
        return acct

    def _best_bid_price(self) -> Optional[Decimal]:
        return self._bid_prices[-1] if self._bid_prices else None

    def _best_ask_price(self) -> Optional[Decimal]:
        return self._ask_prices[0] if self._ask_prices else None

    def _add_resting_order(self, order: RestingOrder) -> None:
        assert order.price is not None
        levels = self._bids if order.side == Side.BUY else self._asks
        prices = self._bid_prices if order.side == Side.BUY else self._ask_prices
        q = levels.get(order.price)
        if q is None:
            q = deque()
            levels[order.price] = q
            bisect.insort(prices, order.price)
        q.append(order)
        self._orders[order.order_id] = order

    def _remove_resting_order(self, order: RestingOrder) -> None:
        assert order.price is not None
        levels = self._bids if order.side == Side.BUY else self._asks
        prices = self._bid_prices if order.side == Side.BUY else self._ask_prices
        q = levels.get(order.price)
        if q is not None:
            q.remove(order)
            if not q:
                del levels[order.price]
                idx = bisect.bisect_left(prices, order.price)
                if idx < len(prices) and prices[idx] == order.price:
                    prices.pop(idx)
        self._orders.pop(order.order_id, None)

    def _pop_head_at_price(self, side: Side, price: Decimal) -> RestingOrder:
        levels = self._bids if side == Side.BUY else self._asks
        prices = self._bid_prices if side == Side.BUY else self._ask_prices
        q = levels[price]
        order = q.popleft()
        if not q:
            del levels[price]
            idx = bisect.bisect_left(prices, price)
            if idx < len(prices) and prices[idx] == price:
                prices.pop(idx)
        self._orders.pop(order.order_id, None)
        return order

    def _reference_mark_price(self, fallback: Decimal = ZERO) -> Optional[Decimal]:
        if self.mark_price is not None:
            return self.mark_price
        bb = self._best_bid_price()
        ba = self._best_ask_price()
        if bb is not None and ba is not None:
            return (bb + ba) / TWO
        if self.last_trade_price is not None:
            return self.last_trade_price
        return fallback if fallback > ZERO else None

    def _reject_ack(
        self,
        *,
        owner_id: str,
        side: Side,
        order_type: OrderType,
        qty: Decimal,
        price: Optional[Decimal],
        trigger_price: Optional[Decimal],
        client_order_id: Optional[str],
        ts_ms: int,
        reason: str,
        reduce_only: bool = False,
        tag: str = "",
        order_id: Optional[str] = None,
    ) -> OrderAck:
        return OrderAck(
            order_id=order_id,
            client_order_id=client_order_id,
            owner_id=owner_id,
            side=side,
            order_type=order_type,
            status=OrderStatus.REJECTED,
            ts_ms=ts_ms,
            seq=self.seq,
            qty=qty,
            filled_qty=ZERO,
            remaining_qty=ZERO,
            avg_fill_price=None,
            price=price,
            trigger_price=trigger_price,
            reject_reason=reason,
            fills=(),
            stp_cancelled_order_ids=(),
            stp_decremented_qty=ZERO,
            reduce_only=reduce_only,
            tag=tag,
        )

    def _apply_fill_to_account(
        self,
        owner_id: str,
        side: Side,
        qty: Decimal,
        price: Decimal,
        fee: Decimal,
        is_maker: bool,
    ) -> None:
        acct = self._get_account(owner_id)
        dq = qty if side == Side.BUY else -qty
        q = acct.position
        notional = qty * price
        realized_delta = ZERO

        if q == ZERO or (q > ZERO and dq > ZERO) or (q < ZERO and dq < ZERO):
            new_q = q + dq
            new_basis = acct.cost_basis + notional
            new_e = new_basis / abs(new_q)
        else:
            abs_q = abs(q)
            abs_dq = abs(dq)
            closed_qty = min(abs_dq, abs_q)
            if closed_qty == abs_q:
                closed_basis = acct.cost_basis
                remaining_qty = abs_dq - abs_q
                new_basis = remaining_qty * price
            else:
                closed_basis = (acct.cost_basis * closed_qty) / abs_q
                new_basis = acct.cost_basis - closed_basis

            if q > ZERO:
                realized_delta = closed_qty * price - closed_basis
            else:
                realized_delta = closed_basis - closed_qty * price

            new_q = q + dq
            if new_q == ZERO:
                new_basis = ZERO
                new_e = ZERO
            elif (new_q > ZERO) != (q > ZERO):
                new_e = price
            else:
                new_e = new_basis / abs(new_q)

        acct.position = new_q
        acct.cost_basis = new_basis
        acct.avg_entry_price = new_e
        acct.realized_pnl += realized_delta
        acct.fees_paid += fee
        if is_maker:
            acct.maker_volume += notional
            acct.maker_fills += 1
        else:
            acct.taker_volume += notional
            acct.taker_fills += 1

    def _trim_resting_reduce_only(self, owner_id: str, event_ts: int) -> None:
        """Ensure resting reduce-only orders can never exceed or flip remaining position."""
        acct = self._get_account(owner_id)
        pos = acct.position
        owned_ro = [
            o for o in self._orders.values() if o.owner_id == owner_id and o.reduce_only
        ]
        if not owned_ro:
            return
        # Process in FIFO order: earliest orders keep priority up to remaining |pos|
        owned_ro.sort(key=lambda o: o.seq)
        remaining_cap = abs(pos)
        for o in owned_ro:
            valid_dir = (pos > ZERO and o.side == Side.SELL) or (
                pos < ZERO and o.side == Side.BUY
            )
            if not valid_dir or remaining_cap <= ZERO:
                self._remove_resting_order(o)
                o.remaining_qty = ZERO
                o.status = OrderStatus.CANCELLED
                o.updated_ts_ms = event_ts
                continue
            if o.remaining_qty > remaining_cap:
                o.remaining_qty = remaining_cap
                o.updated_ts_ms = event_ts
            remaining_cap -= o.remaining_qty

    def _fok_can_fill_all(
        self,
        *,
        owner_id: str,
        side: Side,
        qty: Decimal,
        limit_price: Decimal,
        stp_mode: STPMode,
    ) -> bool:
        """Pure dry-run scan checking whether FOK can fill full qty without mutating book."""
        opp_levels = self._asks if side == Side.BUY else self._bids
        opp_prices = self._ask_prices if side == Side.BUY else self._bid_prices
        price_iter = opp_prices if side == Side.BUY else reversed(opp_prices)

        fillable = ZERO
        for level_px in price_iter:
            if side == Side.BUY and level_px > limit_price:
                break
            if side == Side.SELL and level_px < limit_price:
                break
            for resting in opp_levels[level_px]:
                if resting.owner_id == owner_id and stp_mode != STPMode.NONE:
                    if stp_mode in (STPMode.CANCEL_NEWEST, STPMode.DECREMENT_AND_CANCEL):
                        return False
                    # STPMode.CANCEL_OLDEST skips resting self-order without filling
                    continue
                fillable += resting.remaining_qty
                if fillable >= qty:
                    return True
        return fillable >= qty

    def _would_cross_opposite_touch(self, side: Side, price: Decimal) -> bool:
        if side == Side.BUY:
            ba = self._best_ask_price()
            return ba is not None and price >= ba
        bb = self._best_bid_price()
        return bb is not None and price <= bb

    def _execute_matching(
        self,
        *,
        order_id: str,
        client_order_id: Optional[str],
        owner_id: str,
        side: Side,
        order_type: OrderType,
        orig_qty: Decimal,
        limit_price: Optional[Decimal],
        reduce_only: bool,
        stp_mode: STPMode,
        event_ts: int,
        tag: str,
        trigger_price: Optional[Decimal] = None,
    ) -> OrderAck:
        """Run exact FIFO matching loop with STP, fee accounting, and residual handling."""
        opp_side = Side.SELL if side == Side.BUY else Side.BUY
        opp_levels = self._asks if side == Side.BUY else self._bids
        opp_prices = self._ask_prices if side == Side.BUY else self._bid_prices

        rem = orig_qty
        filled_qty = ZERO
        total_notional = ZERO
        fills: List[TradeFill] = []
        stp_cancelled: List[str] = []
        stp_decremented = ZERO
        stp_aborted = False

        while rem > ZERO and opp_prices:
            best_opp_px = opp_prices[0] if side == Side.BUY else opp_prices[-1]
            if limit_price is not None:
                if side == Side.BUY and best_opp_px > limit_price:
                    break
                if side == Side.SELL and best_opp_px < limit_price:
                    break

            level_queue = opp_levels[best_opp_px]
            resting = level_queue[0]

            # Self-Trade Prevention (STP) check
            if resting.owner_id == owner_id and stp_mode != STPMode.NONE:
                if stp_mode == STPMode.CANCEL_NEWEST:
                    stp_aborted = True
                    stp_cancelled.append(order_id)
                    self._next_seq()
                    rem = ZERO
                    break
                if stp_mode == STPMode.CANCEL_OLDEST:
                    cancelled_order = self._pop_head_at_price(opp_side, best_opp_px)
                    cancelled_order.remaining_qty = ZERO
                    cancelled_order.status = OrderStatus.CANCELLED
                    cancelled_order.updated_ts_ms = event_ts
                    stp_cancelled.append(cancelled_order.order_id)
                    self._next_seq()
                    continue
                if stp_mode == STPMode.DECREMENT_AND_CANCEL:
                    dec = min(rem, resting.remaining_qty)
                    rem -= dec
                    resting.remaining_qty -= dec
                    resting.updated_ts_ms = event_ts
                    stp_decremented += dec
                    self._next_seq()
                    if resting.remaining_qty == ZERO:
                        cancelled_order = self._pop_head_at_price(opp_side, best_opp_px)
                        cancelled_order.status = OrderStatus.CANCELLED
                        stp_cancelled.append(cancelled_order.order_id)
                    if rem == ZERO:
                        stp_cancelled.append(order_id)
                        break
                    continue

            # Normal FIFO match strictly at resting maker's price
            fill_qty = min(rem, resting.remaining_qty)
            fill_px = resting.price
            assert fill_px is not None
            notional = fill_qty * fill_px
            maker_fee = notional * self.maker_fee_rate
            taker_fee = notional * self.taker_fee_rate
            trade_seq = self._next_seq()
            trade_id = self._next_trade_id()

            trade = TradeFill(
                trade_id=trade_id,
                seq=trade_seq,
                ts_ms=event_ts,
                symbol=self.symbol,
                price=fill_px,
                qty=fill_qty,
                notional=notional,
                aggressor_side=side,
                maker_order_id=resting.order_id,
                maker_client_order_id=resting.client_order_id,
                maker_owner_id=resting.owner_id,
                taker_order_id=order_id,
                taker_client_order_id=client_order_id,
                taker_owner_id=owner_id,
                maker_fee=maker_fee,
                taker_fee=taker_fee,
                maker_tag=resting.tag,
                taker_tag=tag,
            )
            self._trades.append(trade)
            fills.append(trade)

            rem -= fill_qty
            filled_qty += fill_qty
            total_notional += notional
            resting.remaining_qty -= fill_qty
            resting.filled_qty += fill_qty
            resting.updated_ts_ms = event_ts
            self.last_trade_price = fill_px

            if resting.remaining_qty == ZERO:
                filled_resting = self._pop_head_at_price(opp_side, best_opp_px)
                filled_resting.status = OrderStatus.FILLED
            else:
                resting.status = OrderStatus.PARTIALLY_FILLED

            # Exact Decimal account updates
            self._apply_fill_to_account(
                resting.owner_id,
                resting.side,
                fill_qty,
                fill_px,
                maker_fee,
                is_maker=True,
            )
            self._apply_fill_to_account(
                owner_id,
                side,
                fill_qty,
                fill_px,
                taker_fee,
                is_maker=False,
            )
            # Enforce reduce-only invariants after position change
            self._trim_resting_reduce_only(resting.owner_id, event_ts)
            if owner_id != resting.owner_id:
                self._trim_resting_reduce_only(owner_id, event_ts)

        avg_px = (total_notional / filled_qty) if filled_qty > ZERO else None

        # Residual handling
        if order_type == OrderType.LIMIT and rem > ZERO and not stp_aborted:
            assert limit_price is not None
            # For reduce-only resting residual, re-verify remaining position cap
            rest_qty = rem
            if reduce_only:
                pos = self._get_account(owner_id).position
                valid_dir = (pos > ZERO and side == Side.SELL) or (
                    pos < ZERO and side == Side.BUY
                )
                if not valid_dir:
                    rest_qty = ZERO
                else:
                    rest_qty = min(rest_qty, abs(pos))

            if rest_qty > ZERO:
                rest_seq = self._next_seq()
                status = (
                    OrderStatus.PARTIALLY_FILLED
                    if filled_qty > ZERO
                    else OrderStatus.NEW
                )
                resting_new = RestingOrder(
                    order_id=order_id,
                    client_order_id=client_order_id,
                    owner_id=owner_id,
                    side=side,
                    order_type=OrderType.LIMIT,
                    price=limit_price,
                    qty=filled_qty + rest_qty,
                    remaining_qty=rest_qty,
                    filled_qty=filled_qty,
                    trigger_price=trigger_price,
                    reduce_only=reduce_only,
                    stp_mode=stp_mode,
                    created_ts_ms=event_ts,
                    updated_ts_ms=event_ts,
                    seq=rest_seq,
                    status=status,
                    tag=tag,
                )
                self._add_resting_order(resting_new)
                if reduce_only:
                    self._trim_resting_reduce_only(owner_id, event_ts)
                final_rem = resting_new.remaining_qty
                final_status = resting_new.status
                return OrderAck(
                    order_id=order_id,
                    client_order_id=client_order_id,
                    owner_id=owner_id,
                    side=side,
                    order_type=order_type,
                    status=final_status,
                    ts_ms=event_ts,
                    seq=self.seq,
                    qty=orig_qty,
                    filled_qty=filled_qty,
                    remaining_qty=final_rem,
                    avg_fill_price=avg_px,
                    price=limit_price,
                    trigger_price=trigger_price,
                    reject_reason=None,
                    fills=tuple(fills),
                    stp_cancelled_order_ids=tuple(stp_cancelled),
                    stp_decremented_qty=stp_decremented,
                    reduce_only=reduce_only,
                    tag=tag,
                )

        # Non-resting terminal outcomes (filled, IOC residual cancel, MARKET exhaust, STP abort)
        reject_reason: Optional[str] = None
        if filled_qty == orig_qty and stp_decremented == ZERO and not stp_aborted:
            final_status = OrderStatus.FILLED
        elif stp_aborted:
            final_status = OrderStatus.CANCELLED
            reject_reason = "STP_CANCEL_NEWEST"
        elif stp_decremented > ZERO:
            final_status = OrderStatus.CANCELLED
            reject_reason = "STP_DECREMENT_AND_CANCEL"
        elif order_type == OrderType.IOC:
            final_status = OrderStatus.CANCELLED
            reject_reason = (
                "IOC_NO_LIQUIDITY" if filled_qty == ZERO else "IOC_PARTIAL_CANCELLED"
            )
        elif order_type in (OrderType.MARKET, OrderType.STOP_MARKET):
            final_status = OrderStatus.CANCELLED
            reject_reason = "MARKET_INSUFFICIENT_LIQUIDITY"
        else:
            final_status = OrderStatus.CANCELLED
            reject_reason = "REDUCE_ONLY_TRIMMED"

        return OrderAck(
            order_id=order_id,
            client_order_id=client_order_id,
            owner_id=owner_id,
            side=side,
            order_type=order_type,
            status=final_status,
            ts_ms=event_ts,
            seq=self.seq,
            qty=orig_qty,
            filled_qty=filled_qty,
            remaining_qty=ZERO,
            avg_fill_price=avg_px,
            price=limit_price,
            trigger_price=trigger_price,
            reject_reason=reject_reason,
            fills=tuple(fills),
            stp_cancelled_order_ids=tuple(stp_cancelled),
            stp_decremented_qty=stp_decremented,
            reduce_only=reduce_only,
            tag=tag,
        )

    # ------------------------------------------------------------------ public API

    def submit_order(self, spec: OrderSpec, ts_ms: Optional[int] = None) -> OrderAck:
        """Validate and process a new order in strict price-time priority."""
        event_ts = self._advance_clock(ts_ms, spec.ts_ms)
        side = _normalize_side(spec.side)
        order_type = _normalize_order_type(spec.order_type)
        stp_mode = _normalize_stp_mode(spec.stp_mode)

        if not spec.owner_id or not spec.owner_id.strip():
            return self._reject_ack(
                owner_id=spec.owner_id,
                side=side,
                order_type=order_type,
                qty=spec.qty,
                price=spec.price,
                trigger_price=spec.trigger_price,
                client_order_id=spec.client_order_id,
                ts_ms=event_ts,
                reason="INVALID_OWNER",
                reduce_only=spec.reduce_only,
                tag=spec.tag,
            )

        # Duplicate client_order_id idempotency check
        if spec.client_order_id is not None:
            if (spec.owner_id, spec.client_order_id) in self._client_id_index:
                return self._reject_ack(
                    owner_id=spec.owner_id,
                    side=side,
                    order_type=order_type,
                    qty=spec.qty,
                    price=spec.price,
                    trigger_price=spec.trigger_price,
                    client_order_id=spec.client_order_id,
                    ts_ms=event_ts,
                    reason="DUPLICATE_CLIENT_ORDER_ID",
                    reduce_only=spec.reduce_only,
                    tag=spec.tag,
                )

        # Strict Decimal lot validation
        if not is_exact_multiple(spec.qty, self.lot_size):
            return self._reject_ack(
                owner_id=spec.owner_id,
                side=side,
                order_type=order_type,
                qty=spec.qty,
                price=spec.price,
                trigger_price=spec.trigger_price,
                client_order_id=spec.client_order_id,
                ts_ms=event_ts,
                reason="INVALID_LOT",
                reduce_only=spec.reduce_only,
                tag=spec.tag,
            )

        # Strict Decimal tick & trigger price validation
        if order_type in (
            OrderType.LIMIT,
            OrderType.POST_ONLY,
            OrderType.IOC,
            OrderType.FOK,
        ):
            if spec.price is None or not is_exact_multiple(spec.price, self.tick_size):
                return self._reject_ack(
                    owner_id=spec.owner_id,
                    side=side,
                    order_type=order_type,
                    qty=spec.qty,
                    price=spec.price,
                    trigger_price=spec.trigger_price,
                    client_order_id=spec.client_order_id,
                    ts_ms=event_ts,
                    reason="INVALID_TICK",
                    reduce_only=spec.reduce_only,
                    tag=spec.tag,
                )
        elif order_type == OrderType.MARKET:
            if spec.price is not None and not is_exact_multiple(
                spec.price, self.tick_size
            ):
                return self._reject_ack(
                    owner_id=spec.owner_id,
                    side=side,
                    order_type=order_type,
                    qty=spec.qty,
                    price=spec.price,
                    trigger_price=spec.trigger_price,
                    client_order_id=spec.client_order_id,
                    ts_ms=event_ts,
                    reason="INVALID_TICK",
                    reduce_only=spec.reduce_only,
                    tag=spec.tag,
                )
        elif order_type == OrderType.STOP_MARKET:
            if spec.trigger_price is None or not is_exact_multiple(
                spec.trigger_price, self.tick_size
            ):
                return self._reject_ack(
                    owner_id=spec.owner_id,
                    side=side,
                    order_type=order_type,
                    qty=spec.qty,
                    price=spec.price,
                    trigger_price=spec.trigger_price,
                    client_order_id=spec.client_order_id,
                    ts_ms=event_ts,
                    reason="INVALID_TRIGGER_PRICE",
                    reduce_only=spec.reduce_only,
                    tag=spec.tag,
                )
            if spec.price is not None and not is_exact_multiple(
                spec.price, self.tick_size
            ):
                return self._reject_ack(
                    owner_id=spec.owner_id,
                    side=side,
                    order_type=order_type,
                    qty=spec.qty,
                    price=spec.price,
                    trigger_price=spec.trigger_price,
                    client_order_id=spec.client_order_id,
                    ts_ms=event_ts,
                    reason="INVALID_TICK",
                    reduce_only=spec.reduce_only,
                    tag=spec.tag,
                )

        # REDUCE_ONLY validation & clamping
        acct = self._get_account(spec.owner_id)
        effective_qty = spec.qty
        closes_full_position = False
        if spec.reduce_only:
            pos = acct.position
            valid_dir = (pos > ZERO and side == Side.SELL) or (
                pos < ZERO and side == Side.BUY
            )
            if not valid_dir:
                return self._reject_ack(
                    owner_id=spec.owner_id,
                    side=side,
                    order_type=order_type,
                    qty=spec.qty,
                    price=spec.price,
                    trigger_price=spec.trigger_price,
                    client_order_id=spec.client_order_id,
                    ts_ms=event_ts,
                    reason="REDUCE_ONLY_WOULD_INCREASE",
                    reduce_only=True,
                    tag=spec.tag,
                )
            if order_type == OrderType.FOK and spec.qty > abs(pos):
                return self._reject_ack(
                    owner_id=spec.owner_id,
                    side=side,
                    order_type=order_type,
                    qty=spec.qty,
                    price=spec.price,
                    trigger_price=spec.trigger_price,
                    client_order_id=spec.client_order_id,
                    ts_ms=event_ts,
                    reason="REDUCE_ONLY_EXCEEDS_POSITION",
                    reduce_only=True,
                    tag=spec.tag,
                )
            if spec.qty > abs(pos):
                effective_qty = abs(pos)
            closes_full_position = effective_qty == abs(pos)

        # Min-notional validation (exempts full-position reduce-only close per GROUND_TRUTH §1.1)
        if self.min_notional > ZERO and not (spec.reduce_only and closes_full_position):
            ref_px = (
                spec.price
                if spec.price is not None
                else (
                    spec.trigger_price
                    if spec.trigger_price is not None
                    else (
                        self._best_ask_price()
                        if side == Side.BUY
                        else self._best_bid_price()
                    )
                )
            )
            if ref_px is not None and (effective_qty * ref_px) < self.min_notional:
                return self._reject_ack(
                    owner_id=spec.owner_id,
                    side=side,
                    order_type=order_type,
                    qty=spec.qty,
                    price=spec.price,
                    trigger_price=spec.trigger_price,
                    client_order_id=spec.client_order_id,
                    ts_ms=event_ts,
                    reason="MIN_NOTIONAL",
                    reduce_only=spec.reduce_only,
                    tag=spec.tag,
                )

        # POST_ONLY (ALO): strictly reject before touching book if crossing or locking touch
        if order_type == OrderType.POST_ONLY:
            assert spec.price is not None
            if self._would_cross_opposite_touch(side, spec.price):
                return self._reject_ack(
                    owner_id=spec.owner_id,
                    side=side,
                    order_type=order_type,
                    qty=effective_qty,
                    price=spec.price,
                    trigger_price=spec.trigger_price,
                    client_order_id=spec.client_order_id,
                    ts_ms=event_ts,
                    reason="POST_ONLY_WOULD_CROSS",
                    reduce_only=spec.reduce_only,
                    tag=spec.tag,
                )
            order_id = self._next_order_id()
            order_seq = self._next_seq()
            if spec.client_order_id is not None:
                self._client_id_index[(spec.owner_id, spec.client_order_id)] = order_id
            resting = RestingOrder(
                order_id=order_id,
                client_order_id=spec.client_order_id,
                owner_id=spec.owner_id,
                side=side,
                order_type=OrderType.POST_ONLY,
                price=spec.price,
                qty=effective_qty,
                remaining_qty=effective_qty,
                filled_qty=ZERO,
                trigger_price=None,
                reduce_only=spec.reduce_only,
                stp_mode=stp_mode,
                created_ts_ms=event_ts,
                updated_ts_ms=event_ts,
                seq=order_seq,
                status=OrderStatus.NEW,
                tag=spec.tag,
            )
            self._add_resting_order(resting)
            if spec.reduce_only:
                self._trim_resting_reduce_only(spec.owner_id, event_ts)
            return OrderAck(
                order_id=order_id,
                client_order_id=spec.client_order_id,
                owner_id=spec.owner_id,
                side=side,
                order_type=OrderType.POST_ONLY,
                status=resting.status,
                ts_ms=event_ts,
                seq=self.seq,
                qty=effective_qty,
                filled_qty=ZERO,
                remaining_qty=resting.remaining_qty,
                avg_fill_price=None,
                price=spec.price,
                trigger_price=None,
                reject_reason=None,
                fills=(),
                stp_cancelled_order_ids=(),
                stp_decremented_qty=ZERO,
                reduce_only=spec.reduce_only,
                tag=spec.tag,
            )

        # STOP_MARKET: register in pending stop book until trigger_stops(ref_px)
        if order_type == OrderType.STOP_MARKET:
            assert spec.trigger_price is not None
            order_id = self._next_order_id()
            order_seq = self._next_seq()
            if spec.client_order_id is not None:
                self._client_id_index[(spec.owner_id, spec.client_order_id)] = order_id
            stop_order = RestingOrder(
                order_id=order_id,
                client_order_id=spec.client_order_id,
                owner_id=spec.owner_id,
                side=side,
                order_type=OrderType.STOP_MARKET,
                price=spec.price,
                qty=effective_qty,
                remaining_qty=effective_qty,
                filled_qty=ZERO,
                trigger_price=spec.trigger_price,
                reduce_only=spec.reduce_only,
                stp_mode=stp_mode,
                created_ts_ms=event_ts,
                updated_ts_ms=event_ts,
                seq=order_seq,
                status=OrderStatus.TRIGGER_PENDING,
                tag=spec.tag,
            )
            self._stop_orders[order_id] = stop_order
            return OrderAck(
                order_id=order_id,
                client_order_id=spec.client_order_id,
                owner_id=spec.owner_id,
                side=side,
                order_type=OrderType.STOP_MARKET,
                status=OrderStatus.TRIGGER_PENDING,
                ts_ms=event_ts,
                seq=self.seq,
                qty=effective_qty,
                filled_qty=ZERO,
                remaining_qty=effective_qty,
                avg_fill_price=None,
                price=spec.price,
                trigger_price=spec.trigger_price,
                reject_reason=None,
                fills=(),
                stp_cancelled_order_ids=(),
                stp_decremented_qty=ZERO,
                reduce_only=spec.reduce_only,
                tag=spec.tag,
            )

        # FOK: atomic all-or-nothing pre-check BEFORE touching book or allocating seq
        if order_type == OrderType.FOK:
            assert spec.price is not None
            if not self._fok_can_fill_all(
                owner_id=spec.owner_id,
                side=side,
                qty=effective_qty,
                limit_price=spec.price,
                stp_mode=stp_mode,
            ):
                return self._reject_ack(
                    owner_id=spec.owner_id,
                    side=side,
                    order_type=OrderType.FOK,
                    qty=effective_qty,
                    price=spec.price,
                    trigger_price=None,
                    client_order_id=spec.client_order_id,
                    ts_ms=event_ts,
                    reason="FOK_INSUFFICIENT_LIQUIDITY",
                    reduce_only=spec.reduce_only,
                    tag=spec.tag,
                )

        order_id = self._next_order_id()
        if spec.client_order_id is not None:
            self._client_id_index[(spec.owner_id, spec.client_order_id)] = order_id

        return self._execute_matching(
            order_id=order_id,
            client_order_id=spec.client_order_id,
            owner_id=spec.owner_id,
            side=side,
            order_type=order_type,
            orig_qty=effective_qty,
            limit_price=spec.price,
            reduce_only=spec.reduce_only,
            stp_mode=stp_mode,
            event_ts=event_ts,
            tag=spec.tag,
            trigger_price=spec.trigger_price,
        )

    def resolve_order_id(
        self, owner_id: str, client_order_id: str
    ) -> Optional[str]:
        """Resolve an exchange order_id from (owner_id, client_order_id), if seen."""
        return self._client_id_index.get((owner_id, client_order_id))

    def cancel_order(
        self,
        order_id: Optional[str] = None,
        *,
        client_order_id: Optional[str] = None,
        owner_id: Optional[str] = None,
        ts_ms: Optional[int] = None,
    ) -> OrderAck:
        """Cancel an active resting L2 order or pending STOP_MARKET order."""
        event_ts = self._advance_clock(ts_ms)
        target_id = order_id
        if target_id is None and client_order_id is not None and owner_id is not None:
            target_id = self._client_id_index.get((owner_id, client_order_id))

        order: Optional[RestingOrder] = None
        is_stop = False
        if target_id is not None:
            order = self._orders.get(target_id)
            if order is None:
                order = self._stop_orders.get(target_id)
                is_stop = order is not None

        if order is None:
            return OrderAck(
                order_id=target_id,
                client_order_id=client_order_id,
                owner_id=owner_id or "",
                side=Side.BUY,
                order_type=OrderType.LIMIT,
                status=OrderStatus.REJECTED,
                ts_ms=event_ts,
                seq=self.seq,
                qty=ZERO,
                filled_qty=ZERO,
                remaining_qty=ZERO,
                reject_reason="ORDER_NOT_FOUND",
            )

        if owner_id is not None and order.owner_id != owner_id:
            return OrderAck(
                order_id=order.order_id,
                client_order_id=order.client_order_id,
                owner_id=owner_id,
                side=order.side,
                order_type=order.order_type,
                status=OrderStatus.REJECTED,
                ts_ms=event_ts,
                seq=self.seq,
                qty=order.qty,
                filled_qty=order.filled_qty,
                remaining_qty=order.remaining_qty,
                price=order.price,
                trigger_price=order.trigger_price,
                reject_reason="ORDER_NOT_OWNED",
                reduce_only=order.reduce_only,
                tag=order.tag,
            )

        if is_stop:
            self._stop_orders.pop(order.order_id, None)
        else:
            self._remove_resting_order(order)

        order.remaining_qty = ZERO
        order.status = OrderStatus.CANCELLED
        order.updated_ts_ms = event_ts
        self._next_seq()

        return OrderAck(
            order_id=order.order_id,
            client_order_id=order.client_order_id,
            owner_id=order.owner_id,
            side=order.side,
            order_type=order.order_type,
            status=OrderStatus.CANCELLED,
            ts_ms=event_ts,
            seq=self.seq,
            qty=order.qty,
            filled_qty=order.filled_qty,
            remaining_qty=ZERO,
            price=order.price,
            trigger_price=order.trigger_price,
            reject_reason=None,
            reduce_only=order.reduce_only,
            tag=order.tag,
        )

    def modify_order(
        self,
        order_id: str,
        *,
        new_price: Optional[Decimal | int | float | str] = None,
        new_qty: Optional[Decimal | int | float | str] = None,
        owner_id: Optional[str] = None,
        ts_ms: Optional[int] = None,
    ) -> OrderAck:
        """Modify a resting L2 order's price and/or remaining quantity.

        Strict price-time priority semantics:
        - In-place size reduction at the same price preserves FIFO `seq`.
        - Price change or size increase loses FIFO priority (re-queued with fresh `seq`).
        """
        event_ts = self._advance_clock(ts_ms)
        order = self._orders.get(order_id)
        if order is None:
            return OrderAck(
                order_id=order_id,
                client_order_id=None,
                owner_id=owner_id or "",
                side=Side.BUY,
                order_type=OrderType.LIMIT,
                status=OrderStatus.REJECTED,
                ts_ms=event_ts,
                seq=self.seq,
                qty=ZERO,
                filled_qty=ZERO,
                remaining_qty=ZERO,
                reject_reason="ORDER_NOT_FOUND",
            )

        if owner_id is not None and order.owner_id != owner_id:
            return self._reject_ack(
                owner_id=owner_id,
                side=order.side,
                order_type=order.order_type,
                qty=order.remaining_qty,
                price=order.price,
                trigger_price=None,
                client_order_id=order.client_order_id,
                ts_ms=event_ts,
                reason="ORDER_NOT_OWNED",
                reduce_only=order.reduce_only,
                tag=order.tag,
                order_id=order.order_id,
            )

        assert order.price is not None
        target_price = order.price if new_price is None else to_decimal(new_price)
        target_qty = order.remaining_qty if new_qty is None else to_decimal(new_qty)

        if not is_exact_multiple(target_price, self.tick_size):
            return self._reject_ack(
                owner_id=order.owner_id,
                side=order.side,
                order_type=order.order_type,
                qty=target_qty,
                price=target_price,
                trigger_price=None,
                client_order_id=order.client_order_id,
                ts_ms=event_ts,
                reason="INVALID_TICK",
                reduce_only=order.reduce_only,
                tag=order.tag,
                order_id=order.order_id,
            )

        if not is_exact_multiple(target_qty, self.lot_size):
            return self._reject_ack(
                owner_id=order.owner_id,
                side=order.side,
                order_type=order.order_type,
                qty=target_qty,
                price=target_price,
                trigger_price=None,
                client_order_id=order.client_order_id,
                ts_ms=event_ts,
                reason="INVALID_LOT",
                reduce_only=order.reduce_only,
                tag=order.tag,
                order_id=order.order_id,
            )

        # Reduce-only cap check
        if order.reduce_only:
            pos = self._get_account(order.owner_id).position
            valid_dir = (pos > ZERO and order.side == Side.SELL) or (
                pos < ZERO and order.side == Side.BUY
            )
            if not valid_dir:
                return self._reject_ack(
                    owner_id=order.owner_id,
                    side=order.side,
                    order_type=order.order_type,
                    qty=target_qty,
                    price=target_price,
                    trigger_price=None,
                    client_order_id=order.client_order_id,
                    ts_ms=event_ts,
                    reason="REDUCE_ONLY_WOULD_INCREASE",
                    reduce_only=True,
                    tag=order.tag,
                    order_id=order.order_id,
                )
            if target_qty > abs(pos):
                target_qty = abs(pos)

        # POST_ONLY crossing check before removing old order
        if order.order_type == OrderType.POST_ONLY and target_price != order.price:
            if self._would_cross_opposite_touch(order.side, target_price):
                return self._reject_ack(
                    owner_id=order.owner_id,
                    side=order.side,
                    order_type=order.order_type,
                    qty=target_qty,
                    price=target_price,
                    trigger_price=None,
                    client_order_id=order.client_order_id,
                    ts_ms=event_ts,
                    reason="POST_ONLY_WOULD_CROSS",
                    reduce_only=order.reduce_only,
                    tag=order.tag,
                    order_id=order.order_id,
                )

        # Case 1: Same price and size reduction (or no-op) -> preserve FIFO priority!
        if target_price == order.price and target_qty <= order.remaining_qty:
            order.remaining_qty = target_qty
            order.qty = order.filled_qty + target_qty
            order.updated_ts_ms = event_ts
            return OrderAck(
                order_id=order.order_id,
                client_order_id=order.client_order_id,
                owner_id=order.owner_id,
                side=order.side,
                order_type=order.order_type,
                status=order.status,
                ts_ms=event_ts,
                seq=order.seq,
                qty=order.qty,
                filled_qty=order.filled_qty,
                remaining_qty=order.remaining_qty,
                price=order.price,
                reduce_only=order.reduce_only,
                tag=order.tag,
            )

        # Case 2: Price change or size increase -> lose FIFO priority and re-enter book
        self._remove_resting_order(order)
        if order.order_type == OrderType.POST_ONLY:
            new_seq = self._next_seq()
            order.price = target_price
            order.remaining_qty = target_qty
            order.qty = order.filled_qty + target_qty
            order.seq = new_seq
            order.updated_ts_ms = event_ts
            self._add_resting_order(order)
            if order.reduce_only:
                self._trim_resting_reduce_only(order.owner_id, event_ts)
            return OrderAck(
                order_id=order.order_id,
                client_order_id=order.client_order_id,
                owner_id=order.owner_id,
                side=order.side,
                order_type=order.order_type,
                status=order.status,
                ts_ms=event_ts,
                seq=self.seq,
                qty=order.qty,
                filled_qty=order.filled_qty,
                remaining_qty=order.remaining_qty,
                price=order.price,
                reduce_only=order.reduce_only,
                tag=order.tag,
            )

        # Re-match as LIMIT order with fresh priority
        return self._execute_matching(
            order_id=order.order_id,
            client_order_id=order.client_order_id,
            owner_id=order.owner_id,
            side=order.side,
            order_type=OrderType.LIMIT,
            orig_qty=target_qty,
            limit_price=target_price,
            reduce_only=order.reduce_only,
            stp_mode=order.stp_mode,
            event_ts=event_ts,
            tag=order.tag,
        )

    def trigger_stops(
        self,
        reference_price: Decimal | int | float | str,
        ts_ms: Optional[int] = None,
    ) -> List[OrderAck]:
        """Trigger all pending STOP_MARKET orders whose condition holds at reference_price.

        BUY stop fires when reference_price >= trigger_price.
        SELL stop fires when reference_price <= trigger_price.
        Triggered orders execute in strict FIFO creation `seq` order.
        """
        event_ts = self._advance_clock(ts_ms)
        ref_px = to_decimal(reference_price)
        if not ref_px.is_finite() or ref_px <= ZERO:
            raise ValueError(f"reference_price must be finite > 0, got {reference_price!r}")
        self.mark_price = ref_px

        to_fire: List[RestingOrder] = []
        for stop_ord in self._stop_orders.values():
            assert stop_ord.trigger_price is not None
            if stop_ord.side == Side.BUY and ref_px >= stop_ord.trigger_price:
                to_fire.append(stop_ord)
            elif stop_ord.side == Side.SELL and ref_px <= stop_ord.trigger_price:
                to_fire.append(stop_ord)

        to_fire.sort(key=lambda o: o.seq)
        acks: List[OrderAck] = []
        for stop_ord in to_fire:
            self._stop_orders.pop(stop_ord.order_id, None)
            exec_qty = stop_ord.remaining_qty
            if stop_ord.reduce_only:
                pos = self._get_account(stop_ord.owner_id).position
                valid_dir = (pos > ZERO and stop_ord.side == Side.SELL) or (
                    pos < ZERO and stop_ord.side == Side.BUY
                )
                if not valid_dir:
                    stop_ord.status = OrderStatus.CANCELLED
                    stop_ord.remaining_qty = ZERO
                    stop_ord.updated_ts_ms = event_ts
                    self._next_seq()
                    acks.append(
                        OrderAck(
                            order_id=stop_ord.order_id,
                            client_order_id=stop_ord.client_order_id,
                            owner_id=stop_ord.owner_id,
                            side=stop_ord.side,
                            order_type=OrderType.STOP_MARKET,
                            status=OrderStatus.CANCELLED,
                            ts_ms=event_ts,
                            seq=self.seq,
                            qty=stop_ord.qty,
                            filled_qty=ZERO,
                            remaining_qty=ZERO,
                            price=stop_ord.price,
                            trigger_price=stop_ord.trigger_price,
                            reject_reason="REDUCE_ONLY_WOULD_INCREASE",
                            reduce_only=True,
                            tag=stop_ord.tag,
                        )
                    )
                    continue
                if exec_qty > abs(pos):
                    exec_qty = abs(pos)

            ack = self._execute_matching(
                order_id=stop_ord.order_id,
                client_order_id=stop_ord.client_order_id,
                owner_id=stop_ord.owner_id,
                side=stop_ord.side,
                order_type=OrderType.STOP_MARKET,
                orig_qty=exec_qty,
                limit_price=stop_ord.price,
                reduce_only=stop_ord.reduce_only,
                stp_mode=stop_ord.stp_mode,
                event_ts=event_ts,
                tag=stop_ord.tag,
                trigger_price=stop_ord.trigger_price,
            )
            acks.append(ack)
        return acks

    # ------------------------------------------------------------------ JSON-safe snapshots

    def bbo_decimal(
        self,
    ) -> Tuple[Optional[Decimal], Optional[Decimal], Optional[Decimal], Optional[Decimal]]:
        """Return exact Decimal tuple (best_bid_px, best_bid_qty, best_ask_px, best_ask_qty)."""
        bb = self._best_bid_price()
        ba = self._best_ask_price()
        bb_qty = (
            sum((o.remaining_qty for o in self._bids[bb]), ZERO)
            if bb is not None
            else None
        )
        ba_qty = (
            sum((o.remaining_qty for o in self._asks[ba]), ZERO)
            if ba is not None
            else None
        )
        return bb, bb_qty, ba, ba_qty

    def bbo(self) -> Dict[str, Any]:
        """Return JSON-safe Best Bid/Offer snapshot."""
        bb, bb_qty, ba, ba_qty = self.bbo_decimal()
        mid: Optional[Decimal] = None
        spread: Optional[Decimal] = None
        spread_bps: Optional[float] = None
        if bb is not None and ba is not None:
            mid = (bb + ba) / TWO
            spread = ba - bb
            if mid > ZERO:
                spread_bps = _safe_float((spread / mid) * BPS_DIVISOR, 6)
        return {
            "symbol": self.symbol,
            "ts_ms": int(self.now_ms),
            "seq": int(self.seq),
            "bid_price": None if bb is None else decimal_to_str(bb),
            "bid_qty": None if bb_qty is None else decimal_to_str(bb_qty),
            "ask_price": None if ba is None else decimal_to_str(ba),
            "ask_qty": None if ba_qty is None else decimal_to_str(ba_qty),
            "mid": None if mid is None else decimal_to_str(mid),
            "spread": None if spread is None else decimal_to_str(spread),
            "spread_bps": spread_bps,
        }

    def l2_snapshot(self, depth: int = 20) -> Dict[str, Any]:
        """Return JSON-safe aggregated L2 order book snapshot up to `depth` levels per side."""
        d = max(0, int(depth))
        bids_out: List[Dict[str, Any]] = []
        for px in reversed(self._bid_prices[-d:] if d > 0 else []):
            q = self._bids[px]
            total_qty = sum((o.remaining_qty for o in q), ZERO)
            bids_out.append(
                {
                    "price": decimal_to_str(px),
                    "qty": decimal_to_str(total_qty),
                    "order_count": len(q),
                }
            )
        asks_out: List[Dict[str, Any]] = []
        for px in (self._ask_prices[:d] if d > 0 else []):
            q = self._asks[px]
            total_qty = sum((o.remaining_qty for o in q), ZERO)
            asks_out.append(
                {
                    "price": decimal_to_str(px),
                    "qty": decimal_to_str(total_qty),
                    "order_count": len(q),
                }
            )

        bb = self._best_bid_price()
        ba = self._best_ask_price()
        mid: Optional[Decimal] = None
        spread: Optional[Decimal] = None
        spread_bps: Optional[float] = None
        if bb is not None and ba is not None:
            mid = (bb + ba) / TWO
            spread = ba - bb
            if mid > ZERO:
                spread_bps = _safe_float((spread / mid) * BPS_DIVISOR, 6)

        return {
            "symbol": self.symbol,
            "ts_ms": int(self.now_ms),
            "seq": int(self.seq),
            "tick_size": decimal_to_str(self.tick_size),
            "lot_size": decimal_to_str(self.lot_size),
            "best_bid": None if bb is None else decimal_to_str(bb),
            "best_ask": None if ba is None else decimal_to_str(ba),
            "mid": None if mid is None else decimal_to_str(mid),
            "spread": None if spread is None else decimal_to_str(spread),
            "spread_bps": spread_bps,
            "last_trade_price": (
                None
                if self.last_trade_price is None
                else decimal_to_str(self.last_trade_price)
            ),
            "mark_price": (
                None if self.mark_price is None else decimal_to_str(self.mark_price)
            ),
            "bids": bids_out,
            "asks": asks_out,
        }

    def account_state(self, owner_id: str) -> Dict[str, Any]:
        """Return JSON-safe exact-Decimal account position, PnL, fee, and open-order state."""
        acct = self._get_account(owner_id)
        ref_px = self._reference_mark_price(fallback=acct.avg_entry_price)
        if acct.position == ZERO or ref_px is None:
            upnl = ZERO
        elif acct.position > ZERO:
            upnl = acct.position * ref_px - acct.cost_basis
        else:
            upnl = acct.cost_basis - (-acct.position) * ref_px
        net_pnl = acct.realized_pnl + upnl - acct.fees_paid

        open_ids = sorted(
            (o.order_id for o in self._orders.values() if o.owner_id == owner_id),
            key=lambda oid: self._orders[oid].seq,
        )
        stop_ids = sorted(
            (o.order_id for o in self._stop_orders.values() if o.owner_id == owner_id),
            key=lambda oid: self._stop_orders[oid].seq,
        )
        return {
            "owner_id": owner_id,
            "symbol": self.symbol,
            "ts_ms": int(self.now_ms),
            "position": decimal_to_str(acct.position),
            "avg_entry_price": decimal_to_str(acct.avg_entry_price),
            "realized_pnl": decimal_to_str(acct.realized_pnl),
            "unrealized_pnl": decimal_to_str(upnl),
            "fees_paid": decimal_to_str(acct.fees_paid),
            "net_pnl": decimal_to_str(net_pnl),
            "maker_volume": decimal_to_str(acct.maker_volume),
            "taker_volume": decimal_to_str(acct.taker_volume),
            "maker_fills": int(acct.maker_fills),
            "taker_fills": int(acct.taker_fills),
            "fill_count": int(acct.maker_fills + acct.taker_fills),
            "open_order_count": len(open_ids),
            "open_order_ids": open_ids,
            "stop_order_count": len(stop_ids),
            "stop_order_ids": stop_ids,
            "mark_price": None if ref_px is None else decimal_to_str(ref_px),
        }

    def open_orders(self, owner_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return JSON-safe list of active resting L2 orders sorted by FIFO seq."""
        orders = [
            o
            for o in self._orders.values()
            if owner_id is None or o.owner_id == owner_id
        ]
        orders.sort(key=lambda o: o.seq)
        return [o.to_dict() for o in orders]

    def stop_orders(self, owner_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return JSON-safe list of active pending STOP_MARKET orders sorted by FIFO seq."""
        orders = [
            o
            for o in self._stop_orders.values()
            if owner_id is None or o.owner_id == owner_id
        ]
        orders.sort(key=lambda o: o.seq)
        return [o.to_dict() for o in orders]

    def get_order(self, order_id: str) -> Optional[RestingOrder]:
        """Look up an active resting or pending stop order by order_id."""
        return self._orders.get(order_id) or self._stop_orders.get(order_id)

    def trades(self, since_seq: int = 0) -> List[TradeFill]:
        """Return recorded fills with seq > since_seq."""
        if since_seq <= 0:
            return list(self._trades)
        return [t for t in self._trades if t.seq > since_seq]

    def check_invariants(self) -> None:
        """Assert hard book, FIFO queue, and zero-sum accounting conservation invariants."""
        bb = self._best_bid_price()
        ba = self._best_ask_price()
        if bb is not None and ba is not None:
            assert bb < ba, f"Crossed/locked book invariant violated: bid={bb}, ask={ba}"

        assert self._bid_prices == sorted(self._bids.keys())
        assert self._ask_prices == sorted(self._asks.keys())

        counted = 0
        for side, levels in ((Side.BUY, self._bids), (Side.SELL, self._asks)):
            for px, q in levels.items():
                assert len(q) > 0, f"Empty level left in book at {px}"
                prev_seq = -1
                for o in q:
                    assert o.side == side
                    assert o.price == px
                    assert o.remaining_qty > ZERO
                    assert o.seq > prev_seq, "FIFO seq order violated within price level"
                    assert self._orders.get(o.order_id) is o
                    prev_seq = o.seq
                    counted += 1
        assert counted == len(self._orders)

        # Zero-sum position and pre-fee PnL conservation across all accounts
        total_pos = sum((a.position for a in self._accounts.values()), ZERO)
        assert total_pos == ZERO, f"Position conservation violated: sum={total_pos}"

        ref_px = self._reference_mark_price()
        if ref_px is not None:
            total_gross_pnl = ZERO
            for a in self._accounts.values():
                upnl = (
                    a.position * ref_px - a.cost_basis
                    if a.position > ZERO
                    else a.cost_basis - (-a.position) * ref_px
                    if a.position < ZERO
                    else ZERO
                )
                total_gross_pnl += a.realized_pnl + upnl
            assert abs(total_gross_pnl) <= Decimal(
                "1e-22"
            ), f"Pre-fee PnL conservation violated: sum={total_gross_pnl}"


# ---------------------------------------------------------------------------
# Deterministic Discrete-Event Latency Queue
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LatencyEvent:
    """Scheduled discrete-event wire message with separate send and delivery clocks."""

    event_type: str
    send_ts_ms: int
    deliver_ts_ms: int
    seq: int
    payload: Any
    source: str = ""

    def to_dict(self) -> Dict[str, Any]:
        payload_out = (
            self.payload.to_dict()
            if hasattr(self.payload, "to_dict") and callable(self.payload.to_dict)
            else self.payload
        )
        return {
            "event_type": self.event_type,
            "send_ts_ms": int(self.send_ts_ms),
            "deliver_ts_ms": int(self.deliver_ts_ms),
            "seq": int(self.seq),
            "source": self.source,
            "payload": payload_out,
        }


class LatencyEventQueue:
    """Deterministic min-heap priority queue ordered by (deliver_ts_ms, seq, event).

    Models exact asynchronous network & matching-engine latency races across
    three independent wire channels: order_latency_ms, cancel_latency_ms, and
    md_latency_ms.
    """

    def __init__(
        self,
        order_latency_ms: int = 25,
        cancel_latency_ms: int = 25,
        md_latency_ms: int = 10,
    ) -> None:
        if order_latency_ms < 0 or cancel_latency_ms < 0 or md_latency_ms < 0:
            raise ValueError("Latencies must be non-negative integers")
        self.order_latency_ms = int(order_latency_ms)
        self.cancel_latency_ms = int(cancel_latency_ms)
        self.md_latency_ms = int(md_latency_ms)
        self._heap: List[Tuple[int, int, LatencyEvent]] = []
        self._seq: int = 0
        self.now_ms: int = 0

    def _default_latency(self, event_type: str) -> int:
        et = event_type.upper()
        if et in ("SUBMIT_ORDER", "MODIFY_ORDER"):
            return self.order_latency_ms
        if et == "CANCEL_ORDER":
            return self.cancel_latency_ms
        if et == "MARKET_DATA":
            return self.md_latency_ms
        return 0

    def schedule(
        self,
        event_type: str,
        send_ts_ms: int,
        payload: Any,
        *,
        latency_ms: Optional[int] = None,
        source: str = "",
    ) -> LatencyEvent:
        lat = self._default_latency(event_type) if latency_ms is None else int(latency_ms)
        if lat < 0:
            raise ValueError(f"latency_ms must be >= 0, got {lat}")
        s_ts = int(send_ts_ms)
        d_ts = s_ts + lat
        self._seq += 1
        ev = LatencyEvent(
            event_type=str(event_type),
            send_ts_ms=s_ts,
            deliver_ts_ms=d_ts,
            seq=self._seq,
            payload=payload,
            source=str(source),
        )
        heapq.heappush(self._heap, (d_ts, ev.seq, ev))
        return ev

    def schedule_order(
        self,
        send_ts_ms: int,
        spec: OrderSpec,
        *,
        latency_ms: Optional[int] = None,
        source: str = "",
    ) -> LatencyEvent:
        return self.schedule(
            "SUBMIT_ORDER",
            send_ts_ms,
            spec,
            latency_ms=latency_ms,
            source=source,
        )

    def schedule_cancel(
        self,
        send_ts_ms: int,
        order_id: Optional[str] = None,
        *,
        client_order_id: Optional[str] = None,
        owner_id: Optional[str] = None,
        md_event_ts_ms: Optional[int] = None,
        latency_ms: Optional[int] = None,
        source: str = "",
    ) -> LatencyEvent:
        payload = {
            "order_id": order_id,
            "client_order_id": client_order_id,
            "owner_id": owner_id,
            "md_event_ts_ms": md_event_ts_ms,
        }
        return self.schedule(
            "CANCEL_ORDER",
            send_ts_ms,
            payload,
            latency_ms=latency_ms,
            source=source,
        )

    def schedule_modify(
        self,
        send_ts_ms: int,
        order_id: str,
        *,
        new_price: Optional[Any] = None,
        new_qty: Optional[Any] = None,
        owner_id: Optional[str] = None,
        latency_ms: Optional[int] = None,
        source: str = "",
    ) -> LatencyEvent:
        payload = {
            "order_id": order_id,
            "new_price": new_price,
            "new_qty": new_qty,
            "owner_id": owner_id,
        }
        return self.schedule(
            "MODIFY_ORDER",
            send_ts_ms,
            payload,
            latency_ms=latency_ms,
            source=source,
        )

    def schedule_market_data(
        self,
        send_ts_ms: int,
        snapshot: Dict[str, Any],
        *,
        latency_ms: Optional[int] = None,
        source: str = "exchange",
    ) -> LatencyEvent:
        return self.schedule(
            "MARKET_DATA",
            send_ts_ms,
            snapshot,
            latency_ms=latency_ms,
            source=source,
        )

    def peek_ts(self) -> Optional[int]:
        return self._heap[0][0] if self._heap else None

    def pop(self) -> Optional[LatencyEvent]:
        if not self._heap:
            return None
        d_ts, _, ev = heapq.heappop(self._heap)
        if d_ts > self.now_ms:
            self.now_ms = d_ts
        return ev

    def pop_due(self, up_to_ts_ms: int) -> List[LatencyEvent]:
        due: List[LatencyEvent] = []
        limit = int(up_to_ts_ms)
        while self._heap and self._heap[0][0] <= limit:
            ev = self.pop()
            assert ev is not None
            due.append(ev)
        return due

    def drain(self) -> List[LatencyEvent]:
        out: List[LatencyEvent] = []
        while self._heap:
            ev = self.pop()
            assert ev is not None
            out.append(ev)
        return out

    def __len__(self) -> int:
        return len(self._heap)

    def __bool__(self) -> bool:
        return bool(self._heap)


# ---------------------------------------------------------------------------
# Seeded Synthetic Market Microstructure Scenario Generator
# ---------------------------------------------------------------------------


def generate_synthetic_market_scenario(
    scenario_name: str,
    n_steps: int = 500,
    seed: int = 42,
    initial_mid: float = 100.0,
    *,
    tick_size: Decimal | str | float = Decimal("0.01"),
    lot_size: Decimal | str | float = Decimal("0.01"),
    step_ms: int = 100,
) -> Dict[str, Any]:
    """Generate a 100% deterministic, JSON-safe synthetic market microstructure scenario.

    Supported scenarios:
      - CALM_TWO_SIDED
      - HAWKES_TOXIC_BURST
      - FLASH_CRASH_VACUUM
      - LIQUIDATION_CASCADE_REBOUND
    """
    canon = str(scenario_name).strip().upper()
    if canon not in SCENARIO_NAMES:
        raise ValueError(
            f"Unknown scenario_name={scenario_name!r}; expected one of {SCENARIO_NAMES}"
        )
    if n_steps <= 0:
        raise ValueError(f"n_steps must be > 0, got {n_steps}")
    if step_ms <= 0:
        raise ValueError(f"step_ms must be > 0, got {step_ms}")

    tick = to_decimal(tick_size)
    lot = to_decimal(lot_size)
    init_mid_dec = quantize_to_step(to_decimal(initial_mid), tick, ROUND_HALF_EVEN)
    if init_mid_dec <= ZERO:
        raise ValueError(f"initial_mid must be > 0, got {initial_mid!r}")

    rng = np.random.default_rng(int(seed))
    log_s0 = math.log(float(init_mid_dec))
    log_s = log_s0

    # Hawkes state (used primarily in HAWKES_TOXIC_BURST, tracked across all)
    hawkes_mu = 0.15
    hawkes_alpha = 0.65
    hawkes_beta = 0.85
    hawkes_decay = math.exp(-hawkes_beta)
    hawkes_lambda = hawkes_mu
    burst_dir = 1
    burst_remaining = 0

    # Phase boundaries for crash / liquidation scenarios
    p1 = max(1, int(round(0.25 * n_steps)))
    p2 = max(p1 + 1, int(round(0.55 * n_steps)))
    p2_liq = max(p1 + 1, int(round(0.50 * n_steps)))
    p3_liq = max(p2_liq + 1, int(round(0.80 * n_steps)))

    steps: List[Dict[str, Any]] = []
    min_fair = init_mid_dec
    max_fair = init_mid_dec
    peak_fair = init_mid_dec
    max_dd_bps = 0.0
    total_taker_orders = 0
    toxic_step_count = 0
    liquidation_step_count = 0
    liq_mult_sum = 0.0

    # Deterministic periodic burst anchors for HAWKES_TOXIC_BURST (plus stochastic excitations)
    burst_stride = max(12, n_steps // 12)

    for i in range(n_steps):
        ts_ms = (i + 1) * int(step_ms)
        prev_log_s = log_s
        events: List[Dict[str, Any]] = []
        regime = "CALM"
        toxicity = 0.12
        liq_mult = 1.0
        bg_half_spread_ticks = 2
        n_exciting = 0

        if canon == SCENARIO_CALM_TWO_SIDED:
            eps = float(rng.normal(0.0, 1.0))
            log_s = log_s - 0.02 * (log_s - log_s0) + 0.0004 * eps
            regime = "CALM"
            toxicity = float(np.clip(0.10 + 0.05 * abs(eps), 0.05, 0.25))
            liq_mult = float(np.clip(1.0 + rng.normal(0.0, 0.05), 0.85, 1.15))
            bg_half_spread_ticks = int(1 if abs(eps) < 1.2 else 2)
            hawkes_lambda = hawkes_mu

            n_orders = int(rng.choice([1, 2], p=[0.45, 0.55]))
            for k in range(n_orders):
                side = "BUY" if float(rng.random()) < 0.5 else "SELL"
                qty_raw = float(rng.uniform(0.5, 2.5))
                qty_dec = max(lot, quantize_to_step(qty_raw, lot, ROUND_DOWN))
                offset_ms = int(rng.integers(10, max(11, step_ms - 5)))
                events.append(
                    {
                        "kind": "TAKER_ORDER",
                        "offset_ms": offset_ms,
                        "owner_id": "noise_taker",
                        "side": side,
                        "order_type": "MARKET",
                        "qty": decimal_to_str(qty_dec),
                        "price": None,
                        "is_informed": False,
                        "tag": "calm_noise",
                    }
                )

        elif canon == SCENARIO_HAWKES_TOXIC_BURST:
            # Self-exciting Hawkes intensity
            hawkes_lambda = hawkes_mu + (hawkes_lambda - hawkes_mu) * hawkes_decay
            scheduled_seed_burst = (
                i >= 4 and (i % burst_stride == 0) and burst_remaining == 0
            )
            stochastic_burst = (
                burst_remaining == 0 and float(rng.random()) < min(0.25, 0.04 * hawkes_lambda)
            )
            if scheduled_seed_burst or stochastic_burst:
                burst_dir = -1 if ((i // burst_stride) % 2 == 0) else 1
                burst_remaining = int(rng.integers(3, 6))

            if burst_remaining > 0:
                regime = "TOXIC_BURST"
                burst_remaining -= 1
                jump_bps = float(rng.uniform(18.0, 42.0))
                log_s = log_s + burst_dir * (jump_bps / 10_000.0)
                n_exciting = int(rng.integers(2, 4))
                hawkes_lambda = min(6.0, hawkes_lambda + hawkes_alpha * n_exciting)
                toxicity = float(np.clip(0.70 + 0.06 * hawkes_lambda, 0.72, 0.98))
                liq_mult = float(np.clip(0.65 - 0.05 * hawkes_lambda, 0.30, 0.75))
                bg_half_spread_ticks = int(np.clip(2 + int(hawkes_lambda * 0.6), 2, 5))
                toxic_step_count += 1

                sweep_side = "BUY" if burst_dir > 0 else "SELL"
                # Spread offsets across [15, 65] ms so low cancel latency wins & high latency loses!
                base_offsets = np.linspace(15, min(65, step_ms - 10), n_exciting)
                for k in range(n_exciting):
                    jitter = int(rng.integers(-3, 4))
                    offset_ms = int(np.clip(int(base_offsets[k]) + jitter, 10, max(12, step_ms - 5)))
                    qty_raw = float(rng.uniform(2.0, 5.5))
                    qty_dec = max(lot, quantize_to_step(qty_raw, lot, ROUND_DOWN))
                    events.append(
                        {
                            "kind": "TAKER_ORDER",
                            "offset_ms": offset_ms,
                            "owner_id": "informed_taker",
                            "side": sweep_side,
                            "order_type": "MARKET",
                            "qty": decimal_to_str(qty_dec),
                            "price": None,
                            "is_informed": True,
                            "tag": "hawkes_toxic_sweep",
                        }
                    )
            else:
                regime = "CALM"
                eps = float(rng.normal(0.0, 1.0))
                log_s = log_s - 0.01 * (log_s - log_s0) + 0.00045 * eps
                toxicity = float(np.clip(0.10 + 0.06 * (hawkes_lambda - hawkes_mu), 0.08, 0.35))
                liq_mult = float(np.clip(0.95 + rng.normal(0.0, 0.05), 0.80, 1.10))
                bg_half_spread_ticks = 2

                side = "BUY" if float(rng.random()) < 0.5 else "SELL"
                qty_dec = max(lot, quantize_to_step(float(rng.uniform(0.6, 2.0)), lot, ROUND_DOWN))
                offset_ms = int(rng.integers(15, max(16, step_ms - 5)))
                events.append(
                    {
                        "kind": "TAKER_ORDER",
                        "offset_ms": offset_ms,
                        "owner_id": "noise_taker",
                        "side": side,
                        "order_type": "MARKET",
                        "qty": decimal_to_str(qty_dec),
                        "price": None,
                        "is_informed": False,
                        "tag": "calm_noise",
                    }
                )

        elif canon == SCENARIO_FLASH_CRASH_VACUUM:
            if i < p1:
                regime = "CALM"
                eps = float(rng.normal(0.0, 1.0))
                log_s = log_s - 0.015 * (log_s - log_s0) + 0.0005 * eps
                toxicity = float(np.clip(0.12 + 0.05 * abs(eps), 0.06, 0.25))
                liq_mult = 1.0
                bg_half_spread_ticks = 2
                side = "BUY" if float(rng.random()) < 0.5 else "SELL"
                qty_dec = max(lot, quantize_to_step(float(rng.uniform(0.8, 2.2)), lot, ROUND_DOWN))
                events.append(
                    {
                        "kind": "TAKER_ORDER",
                        "offset_ms": int(rng.integers(15, max(16, step_ms - 5))),
                        "owner_id": "noise_taker",
                        "side": side,
                        "order_type": "MARKET",
                        "qty": decimal_to_str(qty_dec),
                        "price": None,
                        "is_informed": False,
                        "tag": "pre_crash_noise",
                    }
                )
            elif i < p2:
                regime = "CRASH_VACUUM"
                crash_len = max(1, p2 - p1)
                progress = (i - p1) / float(crash_len)
                # Target cumulative ~-11.5% log drop over the vacuum phase
                step_drift = -(0.125 / crash_len) * (0.7 + 0.6 * math.sin(math.pi * progress))
                eps = float(rng.normal(0.0, 1.0))
                log_s = log_s + step_drift + 0.0012 * eps
                toxicity = float(np.clip(0.82 + 0.14 * math.sin(math.pi * progress), 0.78, 0.99))
                liq_mult = float(np.clip(0.18 - 0.11 * math.sin(math.pi * progress), 0.05, 0.22))
                bg_half_spread_ticks = int(15 + round(22 * math.sin(math.pi * progress)))
                hawkes_lambda = 3.5 + 2.0 * math.sin(math.pi * progress)
                toxic_step_count += 1

                n_sweeps = int(rng.integers(2, 4))
                offsets = np.linspace(12, min(60, step_ms - 10), n_sweeps)
                for k in range(n_sweeps):
                    side = "SELL" if float(rng.random()) < 0.88 else "BUY"
                    qty_dec = max(lot, quantize_to_step(float(rng.uniform(2.5, 6.5)), lot, ROUND_DOWN))
                    events.append(
                        {
                            "kind": "TAKER_ORDER",
                            "offset_ms": int(np.clip(int(offsets[k]), 8, max(10, step_ms - 5))),
                            "owner_id": "informed_taker",
                            "side": side,
                            "order_type": "MARKET",
                            "qty": decimal_to_str(qty_dec),
                            "price": None,
                            "is_informed": side == "SELL",
                            "tag": "flash_crash_sweep",
                        }
                    )
            else:
                regime = "POST_CRASH_CHOP"
                rec_len = max(1, n_steps - p2)
                progress = (i - p2) / float(rec_len)
                # Partial recovery (~40% of drop) with elevated volatility
                target_log = log_s0 - 0.072
                eps = float(rng.normal(0.0, 1.0))
                log_s = log_s + 0.03 * (target_log - log_s) + 0.0011 * eps
                toxicity = float(np.clip(0.50 - 0.25 * progress, 0.22, 0.55))
                liq_mult = float(np.clip(0.32 + 0.42 * progress, 0.30, 0.75))
                bg_half_spread_ticks = int(max(4, round(12 - 7 * progress)))
                hawkes_lambda = max(hawkes_mu, 1.5 * (1.0 - progress))

                n_ord = int(rng.choice([1, 2], p=[0.5, 0.5]))
                for _ in range(n_ord):
                    side = "BUY" if float(rng.random()) < 0.53 else "SELL"
                    qty_dec = max(lot, quantize_to_step(float(rng.uniform(1.0, 3.0)), lot, ROUND_DOWN))
                    events.append(
                        {
                            "kind": "TAKER_ORDER",
                            "offset_ms": int(rng.integers(15, max(16, step_ms - 5))),
                            "owner_id": "noise_taker",
                            "side": side,
                            "order_type": "MARKET",
                            "qty": decimal_to_str(qty_dec),
                            "price": None,
                            "is_informed": False,
                            "tag": "aftermath_flow",
                        }
                    )

        elif canon == SCENARIO_LIQUIDATION_CASCADE_REBOUND:
            if i < p1:
                regime = "BUILDUP_DRIFT"
                drift_len = max(1, p1)
                eps = float(rng.normal(0.0, 1.0))
                log_s = log_s - (0.025 / drift_len) + 0.0005 * eps
                toxicity = float(np.clip(0.20 + 0.15 * (i / float(drift_len)), 0.15, 0.38))
                liq_mult = float(np.clip(0.95 - 0.15 * (i / float(drift_len)), 0.75, 1.0))
                bg_half_spread_ticks = 2
                side = "SELL" if float(rng.random()) < 0.58 else "BUY"
                qty_dec = max(lot, quantize_to_step(float(rng.uniform(0.8, 2.2)), lot, ROUND_DOWN))
                events.append(
                    {
                        "kind": "TAKER_ORDER",
                        "offset_ms": int(rng.integers(15, max(16, step_ms - 5))),
                        "owner_id": "noise_taker",
                        "side": side,
                        "order_type": "MARKET",
                        "qty": decimal_to_str(qty_dec),
                        "price": None,
                        "is_informed": False,
                        "tag": "buildup_drift",
                    }
                )
            elif i < p2_liq:
                regime = "LIQ_CASCADE"
                casc_len = max(1, p2_liq - p1)
                progress = (i - p1) / float(casc_len)
                wave = 0.6 + 0.8 * (math.sin(3.0 * math.pi * progress) ** 2)
                step_drift = -(0.12 / casc_len) * wave
                eps = float(rng.normal(0.0, 1.0))
                log_s = log_s + step_drift + 0.0010 * eps
                toxicity = float(np.clip(0.80 + 0.18 * wave / 1.4, 0.80, 0.99))
                liq_mult = float(np.clip(0.28 - 0.12 * progress, 0.15, 0.32))
                bg_half_spread_ticks = int(8 + round(10 * wave))
                hawkes_lambda = 4.0 * wave
                toxic_step_count += 1
                liquidation_step_count += 1

                n_liqs = int(rng.integers(2, 4))
                offsets = np.linspace(12, min(62, step_ms - 10), n_liqs)
                for k in range(n_liqs):
                    qty_dec = max(lot, quantize_to_step(float(rng.uniform(3.0, 7.5)), lot, ROUND_DOWN))
                    events.append(
                        {
                            "kind": "LIQUIDATION_ORDER",
                            "offset_ms": int(np.clip(int(offsets[k]), 8, max(10, step_ms - 5))),
                            "owner_id": "liquidation_engine",
                            "side": "SELL",
                            "order_type": "MARKET",
                            "qty": decimal_to_str(qty_dec),
                            "price": None,
                            "is_informed": True,
                            "tag": "forced_liquidation_sell",
                        }
                    )
            elif i < p3_liq:
                regime = "REBOUND"
                reb_len = max(1, p3_liq - p2_liq)
                progress = (i - p2_liq) / float(reb_len)
                # V-shaped rebound recovering ~75% of overshoot
                step_drift = (0.105 / reb_len) * (1.2 - 0.4 * progress)
                eps = float(rng.normal(0.0, 1.0))
                log_s = log_s + step_drift + 0.0009 * eps
                toxicity = float(np.clip(0.62 - 0.30 * progress, 0.28, 0.65))
                liq_mult = float(np.clip(0.35 + 0.45 * progress, 0.30, 0.85))
                bg_half_spread_ticks = int(max(3, round(9 - 6 * progress)))
                hawkes_lambda = max(hawkes_mu, 2.2 * (1.0 - 0.6 * progress))

                n_ord = int(rng.integers(1, 3))
                offsets = np.linspace(15, min(65, step_ms - 10), n_ord)
                for k in range(n_ord):
                    side = "BUY" if float(rng.random()) < 0.78 else "SELL"
                    qty_dec = max(lot, quantize_to_step(float(rng.uniform(1.5, 4.0)), lot, ROUND_DOWN))
                    events.append(
                        {
                            "kind": "TAKER_ORDER",
                            "offset_ms": int(np.clip(int(offsets[k]), 10, max(12, step_ms - 5))),
                            "owner_id": "rebound_taker",
                            "side": side,
                            "order_type": "MARKET",
                            "qty": decimal_to_str(qty_dec),
                            "price": None,
                            "is_informed": side == "BUY",
                            "tag": "rebound_sweep",
                        }
                    )
            else:
                regime = "NORMALIZED"
                eps = float(rng.normal(0.0, 1.0))
                log_s = log_s + 0.00045 * eps
                toxicity = float(np.clip(0.14 + 0.04 * abs(eps), 0.08, 0.26))
                liq_mult = float(np.clip(0.92 + rng.normal(0.0, 0.05), 0.80, 1.05))
                bg_half_spread_ticks = 2
                hawkes_lambda = hawkes_mu
                side = "BUY" if float(rng.random()) < 0.5 else "SELL"
                qty_dec = max(lot, quantize_to_step(float(rng.uniform(0.6, 2.0)), lot, ROUND_DOWN))
                events.append(
                    {
                        "kind": "TAKER_ORDER",
                        "offset_ms": int(rng.integers(15, max(16, step_ms - 5))),
                        "owner_id": "noise_taker",
                        "side": side,
                        "order_type": "MARKET",
                        "qty": decimal_to_str(qty_dec),
                        "price": None,
                        "is_informed": False,
                        "tag": "post_rebound_noise",
                    }
                )

        # Quantize fair & mark price strictly onto tick grid (floor at 10 ticks)
        fair_raw = math.exp(log_s)
        fair_px = max(tick * Decimal("10"), quantize_to_step(fair_raw, tick, ROUND_HALF_EVEN))
        mark_px = fair_px
        informed_drift_bps = _safe_float((log_s - prev_log_s) * 10_000.0, 4)

        if fair_px < min_fair:
            min_fair = fair_px
        if fair_px > max_fair:
            max_fair = fair_px
        if fair_px > peak_fair:
            peak_fair = fair_px
        dd_bps = float((peak_fair - fair_px) / peak_fair * BPS_DIVISOR) if peak_fair > ZERO else 0.0
        if dd_bps > max_dd_bps:
            max_dd_bps = dd_bps

        events.sort(key=lambda e: int(e["offset_ms"]))
        total_taker_orders += len(events)
        liq_mult_sum += liq_mult

        steps.append(
            {
                "step": int(i),
                "ts_ms": int(ts_ms),
                "fair_price": decimal_to_str(fair_px),
                "mark_price": decimal_to_str(mark_px),
                "regime": regime,
                "toxicity": _safe_float(toxicity, 6),
                "hawkes_intensity": _safe_float(hawkes_lambda, 6),
                "liquidity_multiplier": _safe_float(liq_mult, 6),
                "bg_half_spread_ticks": int(bg_half_spread_ticks),
                "informed_drift_bps": informed_drift_bps,
                "events": events,
            }
        )

    return {
        "scenario_name": canon,
        "seed": int(seed),
        "n_steps": int(n_steps),
        "step_ms": int(step_ms),
        "initial_mid": decimal_to_str(init_mid_dec),
        "tick_size": decimal_to_str(tick),
        "lot_size": decimal_to_str(lot),
        "summary": {
            "min_fair_price": decimal_to_str(min_fair),
            "max_fair_price": decimal_to_str(max_fair),
            "end_fair_price": steps[-1]["fair_price"],
            "max_drawdown_bps": _safe_float(max_dd_bps, 4),
            "total_taker_orders": int(total_taker_orders),
            "toxic_step_count": int(toxic_step_count),
            "liquidation_step_count": int(liquidation_step_count),
            "mean_liquidity_multiplier": _safe_float(liq_mult_sum / float(n_steps), 6),
        },
        "steps": steps,
    }


# ---------------------------------------------------------------------------
# Reference Passive MM Callback & Latency-Delayed CLOB Replay Benchmark
# ---------------------------------------------------------------------------


def make_passive_mm_callback(
    *,
    quote_size: Decimal | str | float = Decimal("1.0"),
    half_spread_ticks: int = 1,
    inventory_skew_ticks_per_unit: Decimal | str | float = Decimal("0.5"),
    max_inventory: Decimal | str | float = Decimal("10.0"),
    toxic_cancel_threshold: float = 0.60,
    requote_drift_ticks: int = 1,
    owner_id: str = "strategy",
) -> Callable[[Dict[str, Any]], List[Dict[str, Any]]]:
    """Build a deterministic causal passive quoting callback for benchmark stress tests.

    The callback:
      - Pulls all resting quotes immediately whenever observed toxicity >= threshold;
      - Cancels stale quotes that drifted >= requote_drift_ticks from target fair price;
      - Maintains touch-safe POST_ONLY quotes skewed by current inventory.
    """
    q_size = to_decimal(quote_size)
    skew_per_unit = to_decimal(inventory_skew_ticks_per_unit)
    max_inv = to_decimal(max_inventory)

    def _callback(obs: Dict[str, Any]) -> List[Dict[str, Any]]:
        actions: List[Dict[str, Any]] = []
        open_orders: List[Dict[str, Any]] = obs["open_orders"]
        toxicity = float(obs.get("toxicity", 0.0))
        bbo = obs["bbo"]
        tick = Decimal(obs["tick_size"])
        lot = Decimal(obs["lot_size"])
        acct = obs["account"]
        pos = Decimal(acct["position"])

        # Pull quotes on elevated toxicity
        if toxicity >= toxic_cancel_threshold:
            for o in open_orders:
                actions.append({"action": "cancel", "order_id": o["order_id"]})
            return actions

        if bbo["bid_price"] is None or bbo["ask_price"] is None:
            for o in open_orders:
                actions.append({"action": "cancel", "order_id": o["order_id"]})
            return actions

        best_bid = Decimal(bbo["bid_price"])
        best_ask = Decimal(bbo["ask_price"])
        mid = Decimal(bbo["mid"])

        # Compute inventory-skewed touch-safe POST_ONLY targets
        skew_ticks = int(
            (pos * skew_per_unit).to_integral_value(rounding=ROUND_HALF_EVEN)
        )
        raw_bid = quantize_to_step(
            mid - Decimal(half_spread_ticks + skew_ticks) * tick,
            tick,
            ROUND_FLOOR,
        )
        raw_ask = quantize_to_step(
            mid + Decimal(half_spread_ticks - skew_ticks) * tick,
            tick,
            ROUND_CEILING,
        )
        # Strictly touch-safe against opposite BBO for POST_ONLY
        target_bid = min(raw_bid, best_ask - tick)
        target_ask = max(raw_ask, best_bid + tick)
        if target_bid >= target_ask:
            target_bid = best_bid
            target_ask = best_ask

        size_q = max(lot, quantize_to_step(q_size, lot, ROUND_DOWN))
        drift_lim = Decimal(max(1, int(requote_drift_ticks))) * tick

        has_good_bid = False
        has_good_ask = False

        for o in open_orders:
            px = Decimal(o["price"])
            if o["side"] == "BUY":
                if pos >= max_inv or abs(px - target_bid) >= drift_lim or px >= best_ask:
                    actions.append({"action": "cancel", "order_id": o["order_id"]})
                elif not has_good_bid:
                    has_good_bid = True
                else:
                    actions.append({"action": "cancel", "order_id": o["order_id"]})
            else:
                if pos <= -max_inv or abs(px - target_ask) >= drift_lim or px <= best_bid:
                    actions.append({"action": "cancel", "order_id": o["order_id"]})
                elif not has_good_ask:
                    has_good_ask = True
                else:
                    actions.append({"action": "cancel", "order_id": o["order_id"]})

        if not has_good_bid and pos < max_inv and target_bid > ZERO:
            actions.append(
                {
                    "action": "submit",
                    "order": OrderSpec(
                        owner_id=owner_id,
                        side=Side.BUY,
                        order_type=OrderType.POST_ONLY,
                        qty=size_q,
                        price=target_bid,
                        stp_mode=STPMode.CANCEL_NEWEST,
                        tag="mm_bid",
                    ),
                }
            )
        if not has_good_ask and pos > -max_inv and target_ask > ZERO:
            actions.append(
                {
                    "action": "submit",
                    "order": OrderSpec(
                        owner_id=owner_id,
                        side=Side.SELL,
                        order_type=OrderType.POST_ONLY,
                        qty=size_q,
                        price=target_ask,
                        stp_mode=STPMode.CANCEL_NEWEST,
                        tag="mm_ask",
                    ),
                }
            )
        return actions

    return _callback


def _refresh_background_mm_book(
    clob: DeterministicCLOB,
    bg_owner_id: str,
    fair_price: Decimal,
    half_spread_ticks: int,
    liquidity_multiplier: float,
    ts_ms: int,
    bg_order_ids: List[str],
    n_levels: int = 6,
) -> List[str]:
    """Cancel prior background MM quotes and post fresh touch-safe L2 depth around fair_price."""
    for oid in bg_order_ids:
        clob.cancel_order(oid, owner_id=bg_owner_id, ts_ms=ts_ms)

    tick = clob.tick_size
    lot = clob.lot_size
    new_ids: List[str] = []

    # Respect any resting external (strategy) orders so background MM stays strictly POST_ONLY
    bb, _, ba, _ = clob.bbo_decimal()
    spread_t = max(1, int(half_spread_ticks))
    base_bid = max(tick, fair_price - Decimal(spread_t) * tick)
    base_ask = fair_price + Decimal(spread_t) * tick

    if ba is not None and base_bid >= ba:
        base_bid = max(tick, ba - tick)
    if bb is not None and base_ask <= bb:
        base_ask = bb + tick
    if base_bid >= base_ask:
        base_ask = base_bid + tick

    # Level sizes scale with liquidity_multiplier (thins dramatically in FLASH_CRASH_VACUUM)
    base_level_qty = max(0.25, 3.0 * float(liquidity_multiplier))
    for lvl in range(n_levels):
        level_step = Decimal(lvl * max(1, spread_t // 2 if spread_t >= 4 else 1)) * tick
        level_qty = max(
            lot,
            quantize_to_step(base_level_qty * (1.0 + 0.35 * lvl), lot, ROUND_DOWN),
        )
        bid_px = base_bid - level_step
        if bid_px > ZERO:
            ack_b = clob.submit_order(
                OrderSpec(
                    owner_id=bg_owner_id,
                    side=Side.BUY,
                    order_type=OrderType.POST_ONLY,
                    qty=level_qty,
                    price=bid_px,
                    stp_mode=STPMode.CANCEL_NEWEST,
                    tag="bg_mm_bid",
                ),
                ts_ms=ts_ms,
            )
            if ack_b.status == OrderStatus.NEW and ack_b.order_id is not None:
                new_ids.append(ack_b.order_id)

        ask_px = base_ask + level_step
        ack_a = clob.submit_order(
            OrderSpec(
                owner_id=bg_owner_id,
                side=Side.SELL,
                order_type=OrderType.POST_ONLY,
                qty=level_qty,
                price=ask_px,
                stp_mode=STPMode.CANCEL_NEWEST,
                tag="bg_mm_ask",
            ),
            ts_ms=ts_ms,
        )
        if ack_a.status == OrderStatus.NEW and ack_a.order_id is not None:
            new_ids.append(ack_a.order_id)

    return new_ids


def _parse_strategy_action(
    raw_action: Any,
    strategy_owner_id: str,
) -> Optional[Tuple[str, Any]]:
    """Normalize a callback return item into ('submit'|'cancel'|'cancel_all'|'modify', payload)."""
    if isinstance(raw_action, OrderSpec):
        spec = (
            raw_action
            if raw_action.owner_id
            else OrderSpec(
                owner_id=strategy_owner_id,
                side=raw_action.side,
                order_type=raw_action.order_type,
                qty=raw_action.qty,
                price=raw_action.price,
                trigger_price=raw_action.trigger_price,
                reduce_only=raw_action.reduce_only,
                stp_mode=raw_action.stp_mode,
                client_order_id=raw_action.client_order_id,
                ts_ms=raw_action.ts_ms,
                tag=raw_action.tag,
            )
        )
        return ("submit", spec)

    if not isinstance(raw_action, dict):
        raise TypeError(
            f"Strategy action must be OrderSpec or dict, got {type(raw_action).__name__}"
        )

    act = str(raw_action.get("action", "")).strip().lower()
    if act == "submit":
        if "order" in raw_action and isinstance(raw_action["order"], OrderSpec):
            spec = raw_action["order"]
            if not spec.owner_id:
                spec = OrderSpec(
                    owner_id=strategy_owner_id,
                    side=spec.side,
                    order_type=spec.order_type,
                    qty=spec.qty,
                    price=spec.price,
                    trigger_price=spec.trigger_price,
                    reduce_only=spec.reduce_only,
                    stp_mode=spec.stp_mode,
                    client_order_id=spec.client_order_id,
                    ts_ms=spec.ts_ms,
                    tag=spec.tag,
                )
            return ("submit", spec)
        spec = OrderSpec(
            owner_id=str(raw_action.get("owner_id") or strategy_owner_id),
            side=raw_action["side"],
            order_type=raw_action.get("order_type", OrderType.POST_ONLY),
            qty=raw_action["qty"],
            price=raw_action.get("price"),
            trigger_price=raw_action.get("trigger_price"),
            reduce_only=bool(raw_action.get("reduce_only", False)),
            stp_mode=raw_action.get("stp_mode", STPMode.CANCEL_NEWEST),
            client_order_id=raw_action.get("client_order_id"),
            tag=str(raw_action.get("tag", "")),
        )
        return ("submit", spec)

    if act == "cancel":
        return (
            "cancel",
            {
                "order_id": raw_action.get("order_id"),
                "client_order_id": raw_action.get("client_order_id"),
                "owner_id": str(raw_action.get("owner_id") or strategy_owner_id),
            },
        )

    if act == "cancel_all":
        return ("cancel_all", None)

    if act == "modify":
        return (
            "modify",
            {
                "order_id": raw_action["order_id"],
                "new_price": raw_action.get("new_price"),
                "new_qty": raw_action.get("new_qty"),
                "owner_id": str(raw_action.get("owner_id") or strategy_owner_id),
            },
        )

    raise ValueError(f"Unsupported strategy action: {raw_action!r}")


def run_clob_replay_benchmark(
    strategy_callback: Callable[[Dict[str, Any]], Optional[Sequence[Any]]],
    scenario_name: str,
    latency_ms: int = 25,
    seed: int = 42,
    *,
    n_steps: int = 500,
    initial_mid: float = 100.0,
    tick_size: Decimal | str | float = Decimal("0.01"),
    lot_size: Decimal | str | float = Decimal("0.01"),
    order_latency_ms: Optional[int] = None,
    cancel_latency_ms: Optional[int] = None,
    md_latency_ms: Optional[int] = None,
    maker_fee_bps: Decimal | str | float = Decimal("1.5"),
    taker_fee_bps: Decimal | str | float = Decimal("4.5"),
    strategy_owner_id: str = "strategy",
    step_ms: int = 100,
    min_notional: Decimal | str | float = Decimal("0"),
    symbol: str = "PERP-USD",
) -> Dict[str, Any]:
    """Run a quoting/execution callback through the full latency-delayed CLOB.

    Returns a 100% JSON-safe deterministic benchmark report containing PnL,
    fill counts, maker/taker ratios, cancel-race adverse fills, and L2 spread
    statistics.
    """
    if latency_ms < 0:
        raise ValueError(f"latency_ms must be >= 0, got {latency_ms}")
    o_lat = int(latency_ms) if order_latency_ms is None else int(order_latency_ms)
    c_lat = int(latency_ms) if cancel_latency_ms is None else int(cancel_latency_ms)
    m_lat = (
        max(0, int(latency_ms) // 2)
        if md_latency_ms is None
        else int(md_latency_ms)
    )

    scenario = generate_synthetic_market_scenario(
        scenario_name=scenario_name,
        n_steps=n_steps,
        seed=seed,
        initial_mid=initial_mid,
        tick_size=tick_size,
        lot_size=lot_size,
        step_ms=step_ms,
    )

    clob = DeterministicCLOB(
        symbol=symbol,
        tick_size=tick_size,
        lot_size=lot_size,
        maker_fee_bps=maker_fee_bps,
        taker_fee_bps=taker_fee_bps,
        min_notional=min_notional,
        default_stp_mode=STPMode.CANCEL_NEWEST,
    )
    queue = LatencyEventQueue(
        order_latency_ms=o_lat,
        cancel_latency_ms=c_lat,
        md_latency_ms=m_lat,
    )

    bg_owner = "bg_mm"
    bg_order_ids: List[str] = []
    init_fair = Decimal(scenario["initial_mid"])
    clob.mark_price = init_fair
    current_fair = init_fair

    # Seed initial two-sided L2 book at ts_ms = 0
    bg_order_ids = _refresh_background_mm_book(
        clob=clob,
        bg_owner_id=bg_owner,
        fair_price=init_fair,
        half_spread_ticks=2,
        liquidity_multiplier=1.0,
        ts_ms=0,
        bg_order_ids=bg_order_ids,
    )

    # Telemetry accumulators
    orders_submitted = 0
    orders_accepted = 0
    orders_rejected = 0
    reject_reasons: Dict[str, int] = {}
    stp_events = 0

    cancels_sent = 0
    cancels_succeeded = 0
    late_cancels = 0
    cancel_race_trade_ids: set[str] = set()
    cancel_race_adverse_trade_ids: set[str] = set()
    adverse_pnl_impact = ZERO
    adverse_fills = 0
    all_markout_bps: List[float] = []
    max_abs_position = ZERO

    # Strategy fill index by order_id for exact cancel-race attribution
    fills_by_order: Dict[str, List[Dict[str, Any]]] = {}
    last_md_trade_seq = 0
    last_md_strategy_fill_idx = 0
    strategy_fills_chron: List[Dict[str, Any]] = []

    spread_bps_samples: List[float] = []
    top5_bid_depths: List[float] = []
    top5_ask_depths: List[float] = []
    one_sided_samples = 0

    def _record_fills_from_ack(ack: OrderAck, fair_at_exec: Decimal) -> None:
        nonlocal adverse_fills, max_abs_position
        for f in ack.fills:
            for is_maker, oid, owner in (
                (True, f.maker_order_id, f.maker_owner_id),
                (False, f.taker_order_id, f.taker_owner_id),
            ):
                if owner != strategy_owner_id:
                    continue
                fill_side = (
                    (Side.BUY if f.aggressor_side == Side.SELL else Side.SELL)
                    if is_maker
                    else f.aggressor_side
                )
                if fill_side == Side.BUY:
                    edge_per_unit = fair_at_exec - f.price
                else:
                    edge_per_unit = f.price - fair_at_exec
                edge_bps = (
                    float((edge_per_unit / fair_at_exec) * BPS_DIVISOR)
                    if fair_at_exec > ZERO
                    else 0.0
                )
                edge_usd = edge_per_unit * f.qty
                is_adverse = edge_per_unit < ZERO
                if is_adverse:
                    adverse_fills += 1
                all_markout_bps.append(edge_bps)

                rec = {
                    "trade_id": f.trade_id,
                    "order_id": oid,
                    "ts_ms": f.ts_ms,
                    "side": str(fill_side),
                    "price": decimal_to_str(f.price),
                    "qty": decimal_to_str(f.qty),
                    "is_maker": is_maker,
                    "fair_price": decimal_to_str(fair_at_exec),
                    "edge_bps": _safe_float(edge_bps, 4),
                    "edge_usd": edge_usd,
                    "is_adverse": is_adverse,
                }
                fills_by_order.setdefault(oid, []).append(rec)
                strategy_fills_chron.append(rec)

        strat_pos = abs(clob._get_account(strategy_owner_id).position)
        if strat_pos > max_abs_position:
            max_abs_position = strat_pos

    steps = scenario["steps"]
    step_cursor = 0

    def _schedule_next_step() -> None:
        nonlocal step_cursor
        if step_cursor < len(steps):
            st = steps[step_cursor]
            queue.schedule(
                "STEP_BEGIN",
                st["ts_ms"],
                st,
                latency_ms=0,
                source="exchange",
            )
            step_cursor += 1

    _schedule_next_step()

    while queue:
        # Ensure the next scheduled step enters the heap before any later event executes
        if step_cursor < len(steps):
            next_step_ts = steps[step_cursor]["ts_ms"]
            peek = queue.peek_ts()
            if peek is None or next_step_ts <= peek:
                _schedule_next_step()

        ev = queue.pop()
        assert ev is not None
        et = ev.event_type

        if et == "STEP_BEGIN":
            st = ev.payload
            step_ts = int(st["ts_ms"])
            current_fair = Decimal(st["fair_price"])
            mark_px = Decimal(st["mark_price"])
            clob.mark_price = mark_px

            # Refresh fast background MM book around new fair value
            bg_order_ids = _refresh_background_mm_book(
                clob=clob,
                bg_owner_id=bg_owner,
                fair_price=current_fair,
                half_spread_ticks=int(st["bg_half_spread_ticks"]),
                liquidity_multiplier=float(st["liquidity_multiplier"]),
                ts_ms=step_ts,
                bg_order_ids=bg_order_ids,
            )

            # Trigger any pending stop orders at mark price
            stop_acks = clob.trigger_stops(mark_px, ts_ms=step_ts)
            for s_ack in stop_acks:
                _record_fills_from_ack(s_ack, current_fair)

            # Sample L2 spread & depth telemetry
            l2_now = clob.l2_snapshot(depth=10)
            if l2_now["spread_bps"] is not None:
                spread_bps_samples.append(float(l2_now["spread_bps"]))
            else:
                one_sided_samples += 1
            top5_bid_depths.append(
                sum(float(Decimal(lvl["qty"])) for lvl in l2_now["bids"][:5])
            )
            top5_ask_depths.append(
                sum(float(Decimal(lvl["qty"])) for lvl in l2_now["asks"][:5])
            )

            # Capture strictly causal MD snapshot at step_ts (delivered after md_latency_ms)
            recent_trades = [t.to_dict() for t in clob.trades(since_seq=last_md_trade_seq)]
            if clob._trades:
                last_md_trade_seq = clob._trades[-1].seq
            recent_strat_fills = [
                {k: v for k, v in r.items() if k != "edge_usd"}
                for r in strategy_fills_chron[last_md_strategy_fill_idx:]
            ]
            last_md_strategy_fill_idx = len(strategy_fills_chron)

            md_payload = {
                "step": int(st["step"]),
                "md_event_ts_ms": step_ts,
                "scenario_name": scenario["scenario_name"],
                "symbol": clob.symbol,
                "tick_size": decimal_to_str(clob.tick_size),
                "lot_size": decimal_to_str(clob.lot_size),
                "bbo": clob.bbo(),
                "l2": l2_now,
                "account": clob.account_state(strategy_owner_id),
                "open_orders": clob.open_orders(strategy_owner_id),
                "recent_fills": recent_strat_fills,
                "recent_trades": recent_trades,
                "toxicity": float(st["toxicity"]),
                "regime": str(st["regime"]),
                "mark_price": decimal_to_str(mark_px),
            }
            queue.schedule_market_data(step_ts, md_payload, source="exchange")

            # Enqueue this step's market flow orders at their sub-step arrival offsets
            for flow_ev in st["events"]:
                flow_spec = OrderSpec(
                    owner_id=flow_ev["owner_id"],
                    side=flow_ev["side"],
                    order_type=flow_ev["order_type"],
                    qty=flow_ev["qty"],
                    price=flow_ev["price"],
                    stp_mode=STPMode.CANCEL_NEWEST,
                    tag=flow_ev.get("tag", "market_flow"),
                )
                queue.schedule(
                    "MARKET_FLOW_ORDER",
                    step_ts,
                    flow_spec,
                    latency_ms=int(flow_ev["offset_ms"]),
                    source="market_flow",
                )

            # Pre-schedule next step so heap always knows upcoming step boundary
            _schedule_next_step()

        elif et == "MARKET_DATA":
            obs = dict(ev.payload)
            obs["now_ms"] = int(ev.deliver_ts_ms)
            obs["md_age_ms"] = int(ev.deliver_ts_ms - obs["md_event_ts_ms"])

            raw_actions = strategy_callback(obs)
            if not raw_actions:
                continue

            for raw_act in raw_actions:
                parsed = _parse_strategy_action(raw_act, strategy_owner_id)
                if parsed is None:
                    continue
                kind, data = parsed
                if kind == "submit":
                    queue.schedule_order(ev.deliver_ts_ms, data, source="strategy")
                elif kind == "cancel":
                    queue.schedule_cancel(
                        ev.deliver_ts_ms,
                        order_id=data["order_id"],
                        client_order_id=data["client_order_id"],
                        owner_id=data["owner_id"],
                        md_event_ts_ms=int(obs["md_event_ts_ms"]),
                        source="strategy",
                    )
                elif kind == "cancel_all":
                    for open_ord in obs["open_orders"]:
                        queue.schedule_cancel(
                            ev.deliver_ts_ms,
                            order_id=open_ord["order_id"],
                            owner_id=strategy_owner_id,
                            md_event_ts_ms=int(obs["md_event_ts_ms"]),
                            source="strategy",
                        )
                elif kind == "modify":
                    queue.schedule_modify(
                        ev.deliver_ts_ms,
                        order_id=data["order_id"],
                        new_price=data["new_price"],
                        new_qty=data["new_qty"],
                        owner_id=data["owner_id"],
                        source="strategy",
                    )

        elif et == "MARKET_FLOW_ORDER":
            ack = clob.submit_order(ev.payload, ts_ms=ev.deliver_ts_ms)
            _record_fills_from_ack(ack, current_fair)

        elif et == "SUBMIT_ORDER":
            orders_submitted += 1
            ack = clob.submit_order(ev.payload, ts_ms=ev.deliver_ts_ms)
            if ack.status == OrderStatus.REJECTED:
                orders_rejected += 1
                rkey = ack.reject_reason or "UNKNOWN"
                reject_reasons[rkey] = reject_reasons.get(rkey, 0) + 1
            else:
                orders_accepted += 1
            if ack.stp_cancelled_order_ids or ack.stp_decremented_qty > ZERO:
                stp_events += 1
            _record_fills_from_ack(ack, current_fair)

        elif et == "MODIFY_ORDER":
            p = ev.payload
            ack = clob.modify_order(
                p["order_id"],
                new_price=p["new_price"],
                new_qty=p["new_qty"],
                owner_id=p["owner_id"],
                ts_ms=ev.deliver_ts_ms,
            )
            if ack.status == OrderStatus.REJECTED:
                orders_rejected += 1
                rkey = ack.reject_reason or "UNKNOWN"
                reject_reasons[rkey] = reject_reasons.get(rkey, 0) + 1
            if ack.stp_cancelled_order_ids or ack.stp_decremented_qty > ZERO:
                stp_events += 1
            _record_fills_from_ack(ack, current_fair)

        elif et == "CANCEL_ORDER":
            cancels_sent += 1
            p = ev.payload
            target_oid = p["order_id"]
            if target_oid is None and p["client_order_id"] is not None:
                target_oid = clob.resolve_order_id(
                    p["owner_id"] or strategy_owner_id,
                    p["client_order_id"],
                )
            md_ref_ts = p.get("md_event_ts_ms")
            race_window_start = int(md_ref_ts) if md_ref_ts is not None else ev.send_ts_ms

            ack = clob.cancel_order(
                order_id=p["order_id"],
                client_order_id=p["client_order_id"],
                owner_id=p["owner_id"],
                ts_ms=ev.deliver_ts_ms,
            )

            # Attribute any fills that struck this quote in the race window before cancel arrived
            had_race_fill = False
            if target_oid is not None and target_oid in fills_by_order:
                for frec in fills_by_order[target_oid]:
                    if race_window_start < frec["ts_ms"] <= ev.deliver_ts_ms:
                        had_race_fill = True
                        tid = frec["trade_id"]
                        if tid not in cancel_race_trade_ids:
                            cancel_race_trade_ids.add(tid)
                            if frec["is_adverse"]:
                                cancel_race_adverse_trade_ids.add(tid)
                                adverse_pnl_impact += frec["edge_usd"]

            if ack.status == OrderStatus.CANCELLED:
                cancels_succeeded += 1
            elif ack.reject_reason == "ORDER_NOT_FOUND":
                if had_race_fill or (
                    target_oid is not None and target_oid in fills_by_order
                ):
                    late_cancels += 1

    # Final mark-to-market snapshot & summary stats
    clob.mark_price = current_fair
    final_acct = clob.account_state(strategy_owner_id)
    final_bbo = clob.bbo()
    final_l2 = clob.l2_snapshot(depth=10)

    maker_fills = int(final_acct["maker_fills"])
    taker_fills = int(final_acct["taker_fills"])
    total_fills = maker_fills + taker_fills
    maker_ratio = _safe_float(maker_fills / total_fills, 6) if total_fills > 0 else 0.0
    taker_ratio = _safe_float(taker_fills / total_fills, 6) if total_fills > 0 else 0.0

    maker_vol = Decimal(final_acct["maker_volume"])
    taker_vol = Decimal(final_acct["taker_volume"])
    total_vol = maker_vol + taker_vol
    maker_vol_ratio = (
        _safe_float(maker_vol / total_vol, 6) if total_vol > ZERO else 0.0
    )

    if spread_bps_samples:
        arr = np.asarray(spread_bps_samples, dtype=np.float64)
        spread_stats = {
            "samples": int(len(spread_bps_samples)),
            "mean_spread_bps": _safe_float(float(np.mean(arr)), 6),
            "median_spread_bps": _safe_float(float(np.median(arr)), 6),
            "p95_spread_bps": _safe_float(float(np.percentile(arr, 95)), 6),
            "max_spread_bps": _safe_float(float(np.max(arr)), 6),
            "min_spread_bps": _safe_float(float(np.min(arr)), 6),
            "mean_top5_bid_depth": _safe_float(float(np.mean(top5_bid_depths)), 6),
            "mean_top5_ask_depth": _safe_float(float(np.mean(top5_ask_depths)), 6),
            "one_sided_samples": int(one_sided_samples),
        }
    else:
        spread_stats = {
            "samples": 0,
            "mean_spread_bps": 0.0,
            "median_spread_bps": 0.0,
            "p95_spread_bps": 0.0,
            "max_spread_bps": 0.0,
            "min_spread_bps": 0.0,
            "mean_top5_bid_depth": 0.0,
            "mean_top5_ask_depth": 0.0,
            "one_sided_samples": int(one_sided_samples),
        }

    avg_markout_bps = (
        _safe_float(float(np.mean(all_markout_bps)), 4) if all_markout_bps else 0.0
    )
    adverse_ratio = (
        _safe_float(adverse_fills / total_fills, 6) if total_fills > 0 else 0.0
    )

    return {
        "scenario_name": scenario["scenario_name"],
        "seed": int(seed),
        "n_steps": int(n_steps),
        "latency_ms": int(latency_ms),
        "order_latency_ms": int(o_lat),
        "cancel_latency_ms": int(c_lat),
        "md_latency_ms": int(m_lat),
        "strategy_owner_id": strategy_owner_id,
        "pnl": {
            "realized_pnl": _safe_float(Decimal(final_acct["realized_pnl"]), 8),
            "unrealized_pnl": _safe_float(Decimal(final_acct["unrealized_pnl"]), 8),
            "fees_paid": _safe_float(Decimal(final_acct["fees_paid"]), 8),
            "net_pnl": _safe_float(Decimal(final_acct["net_pnl"]), 8),
            "realized_pnl_exact": final_acct["realized_pnl"],
            "unrealized_pnl_exact": final_acct["unrealized_pnl"],
            "fees_paid_exact": final_acct["fees_paid"],
            "net_pnl_exact": final_acct["net_pnl"],
            "final_position": final_acct["position"],
            "max_abs_position": decimal_to_str(max_abs_position),
            "mark_price": final_acct["mark_price"],
        },
        "fills": {
            "total_fills": total_fills,
            "maker_fills": maker_fills,
            "taker_fills": taker_fills,
            "maker_ratio": maker_ratio,
            "taker_ratio": taker_ratio,
            "maker_volume": decimal_to_str(maker_vol),
            "taker_volume": decimal_to_str(taker_vol),
            "total_volume": decimal_to_str(total_vol),
            "maker_volume_ratio": maker_vol_ratio,
            "avg_markout_bps": avg_markout_bps,
        },
        "latency_race": {
            "cancels_sent": int(cancels_sent),
            "cancels_succeeded": int(cancels_succeeded),
            "late_cancels": int(late_cancels),
            "cancel_race_fills": int(len(cancel_race_trade_ids)),
            "cancel_race_adverse_fills": int(len(cancel_race_adverse_trade_ids)),
            "adverse_fills": int(adverse_fills),
            "adverse_fill_ratio": adverse_ratio,
            "adverse_pnl_impact": _safe_float(adverse_pnl_impact, 8),
        },
        "orders": {
            "submitted": int(orders_submitted),
            "accepted": int(orders_accepted),
            "rejected": int(orders_rejected),
            "reject_reasons": dict(sorted(reject_reasons.items())),
            "stp_events": int(stp_events),
        },
        "l2_spread_stats": spread_stats,
        "final_bbo": final_bbo,
        "final_l2": final_l2,
        "final_account": final_acct,
        "market_summary": scenario["summary"],
    }


__all__ = [
    "Side",
    "OrderType",
    "STPMode",
    "OrderStatus",
    "OrderSpec",
    "RestingOrder",
    "TradeFill",
    "OrderAck",
    "DeterministicCLOB",
    "LatencyEvent",
    "LatencyEventQueue",
    "SCENARIO_CALM_TWO_SIDED",
    "SCENARIO_HAWKES_TOXIC_BURST",
    "SCENARIO_FLASH_CRASH_VACUUM",
    "SCENARIO_LIQUIDATION_CASCADE_REBOUND",
    "SCENARIO_NAMES",
    "generate_synthetic_market_scenario",
    "make_passive_mm_callback",
    "run_clob_replay_benchmark",
    "to_decimal",
    "decimal_to_str",
    "is_exact_multiple",
    "quantize_to_step",
]
