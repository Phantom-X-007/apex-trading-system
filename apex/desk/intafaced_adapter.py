"""Decoupled Intafaced Exchange market-maker adapter, deterministic simulator, and Avellaneda-Stoikov house MM engine.

Why this module exists:
- Intafaced Exchange (`svc-trade`, `exchange-contract`, `svc-quant`) lives in a separate repository; APEX never imports it.
- This module builds strictly against APEX's `MultiVenueAdapter` spine (`apex/desk/venue_spine.py`) and ships in paper mode
  (`order_path = "paper"`) by default, with zero live URLs, zero wallets, zero private keys, and zero network I/O.
- Full state-transition, crash/disconnect, concurrency, hedging, and insurance-fund specifications live in
  `docs/pending/INTAFACED_ADAPTER_SPEC.md` (per `docs/GROUND_TRUTH.md` §0.3 and §6).
- Wave 41-E (pure Lane A, `PAPER_SHADOW_ONLY = True`, `LIVE_ORDER_CAPABLE = False`) adds, at the end of this file: the
  canonical 2026-11-23 locked commercial/risk spec (`INTAFACED_LOCKED_SPEC`), the 14-venue + 2-guard parallel hedge
  routing descriptor (Drift `PERMANENTLY_BLOCKED`, MT5 `DEMO_ONLY`), and a strictly READ-ONLY loader for the R1 USD
  rate map (`state/usd_rate_map.json`). The loader never writes, never touches `state/mainnet|testnet`, and never
  opens a network connection.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import random
import re
import time
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN
from pathlib import Path
from types import MappingProxyType
from typing import (
    Any,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    Union,
    runtime_checkable,
)

from .. import venue_profiles as vp
from ..rates.usd_rate_map import verify_usd_rate_map_snapshot as _verify_r1_snapshot
from . import venue_spine as vs

INTAFACED_VENUE_NAME = "intafaced"
INTAFACED_CLOID_PREFIX = "ifx-"
INTAFACED_CLOID_PATTERN = r"^ifx-[0-9a-f]{32}$"
INTAFACED_CLOID_MAX_LEN = 36

_GRID_EPS = Decimal("1e-9")


# ------------------------------------------------------------------------------------------------ exceptions
class IntafacedTransportError(RuntimeError):
    """Base transport failure raised by an IntafacedTransport implementation."""


class RateLimitError(IntafacedTransportError):
    """Raised when the exchange returns HTTP 429 / rate-limit throttling."""

    def __init__(self, message: str = "rate_limited_429", retry_after_ms: int = 1_000):
        super().__init__(message)
        self.retry_after_ms = max(0, int(retry_after_ms))


# ------------------------------------------------------------------------------------------------ fixed-point helpers
def _dec(value: Union[float, int, str, Decimal]) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _ticks_floor(value: float, step: float) -> int:
    q = _dec(value) / _dec(step)
    return int(q.to_integral_value(rounding=ROUND_FLOOR))


def _ticks_ceil(value: float, step: float) -> int:
    q = _dec(value) / _dec(step)
    return int(q.to_integral_value(rounding=ROUND_CEILING))


def _is_grid_multiple(value: float, step: float) -> bool:
    if not (math.isfinite(value) and math.isfinite(step)) or step <= 0.0:
        return False
    q = _dec(value) / _dec(step)
    nearest = q.to_integral_value(rounding=ROUND_HALF_EVEN)
    return abs(q - nearest) <= _GRID_EPS


def _snap_dec(value: float, step: float) -> Decimal:
    d_step = _dec(step)
    q = (_dec(value) / d_step).to_integral_value(rounding=ROUND_HALF_EVEN)
    return q * d_step


def round_price_to_tick(price: float, tick_size: float, side: str) -> float:
    """Round price conservatively to exact tick grid: buy rounds down, sell rounds up."""
    if not (math.isfinite(price) and math.isfinite(tick_size)) or price <= 0.0 or tick_size <= 0.0:
        raise ValueError(f"invalid price/tick_size: price={price!r}, tick_size={tick_size!r}")
    s = side.lower()
    if s not in ("buy", "sell"):
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")
    ticks = _ticks_floor(price, tick_size) if s == "buy" else _ticks_ceil(price, tick_size)
    ticks = max(1, ticks)
    return float(Decimal(ticks) * _dec(tick_size))


def round_qty_to_lot(qty: float, lot_size: float) -> float:
    """Floor order quantity to exact lot grid (never rounds size upward past intended risk)."""
    if not (math.isfinite(qty) and math.isfinite(lot_size)) or qty < 0.0 or lot_size <= 0.0:
        raise ValueError(f"invalid qty/lot_size: qty={qty!r}, lot_size={lot_size!r}")
    ticks = _ticks_floor(qty, lot_size)
    return float(Decimal(max(0, ticks)) * _dec(lot_size))


# ------------------------------------------------------------------------------------------------ cloid & journal
def encode_intafaced_cloid(cycle_id: str, coin: str, leg: str = "") -> str:
    """Deterministic Intafaced client order ID: 'ifx-' + 32 lowercase hex chars (36 chars total)."""
    payload = f"{INTAFACED_VENUE_NAME}|{cycle_id}|{coin}|{leg}".encode("utf-8")
    cid = INTAFACED_CLOID_PREFIX + hashlib.sha256(payload).hexdigest()[:32]
    if len(cid) > INTAFACED_CLOID_MAX_LEN or not re.fullmatch(INTAFACED_CLOID_PATTERN, cid):
        raise ValueError(f"encoded cloid {cid!r} violates Intafaced schema")
    return cid


class IntafacedSentJournal(vs.SentJournal):
    """SentJournal subclass that enforces V02 lookup-before-resend for Intafaced without mutating venue_profiles."""

    def can_submit(self, venue: str, client_id: str) -> Tuple[bool, str]:
        if venue != INTAFACED_VENUE_NAME:
            return super().can_submit(venue, client_id)
        rec = self.latest_by_id().get((venue, client_id))
        if rec is None:
            return True, "ok"
        st = str(rec.get("status") or "unknown")
        if st in self.PENDING:
            return False, "unknown_outcome_lookup_required"
        if st in self.TERMINAL_FILLED:
            return False, f"already_{st}"
        return False, f"id_already_used_{st}_use_new_leg_suffix"


# ------------------------------------------------------------------------------------------------ transport contract
@dataclass(frozen=True)
class OrderBookSnapshot:
    symbol: str
    best_bid: float
    best_ask: float
    bid_sz: float
    ask_sz: float
    bids: Tuple[Tuple[float, float], ...]
    asks: Tuple[Tuple[float, float], ...]
    seq: int
    event_ms: int


@dataclass(frozen=True)
class OrderReceipt:
    client_id: str
    venue_order_id: str
    symbol: str
    side: str
    status: str  # "open", "filled", "cancelled", "rejected"
    orig_qty: float
    filled_qty: float
    remaining_qty: float
    limit_px: float
    avg_px: Optional[float]
    seq: int
    event_ms: int
    detail: str = ""
    idempotent_replay: bool = False


@dataclass(frozen=True)
class CancelReceipt:
    client_id: str
    cancelled: bool
    status: str
    filled_qty: float
    remaining_qty: float
    seq: int
    event_ms: int
    detail: str = ""


@runtime_checkable
class IntafacedTransport(Protocol):
    """Decoupled transport protocol for Intafaced Exchange (zero external SDK or network coupling)."""

    is_live: bool

    def get_instrument(self, symbol: str) -> vs.InstrumentSpec: ...

    def get_book(self, symbol: str) -> OrderBookSnapshot: ...

    def place_order(
        self,
        client_id: str,
        symbol: str,
        side: str,
        qty: float,
        limit_px: float,
        reduce_only: bool,
        post_only: bool = False,
        tif: str = "GTC",
    ) -> OrderReceipt: ...

    def cancel_order(self, client_id: str) -> CancelReceipt: ...

    def lookup_order(self, client_id: str) -> vs.OrderLookup: ...

    def list_open_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]: ...

    def list_fills(self, since_ms: int = 0, symbol: Optional[str] = None) -> List[Dict[str, Any]]: ...

    def get_positions(self) -> Dict[str, float]: ...

    def get_sequence(self) -> int: ...

    def ping(self) -> Dict[str, Any]: ...


# ------------------------------------------------------------------------------------------------ deterministic simulator
@dataclass
class _SimMarket:
    spec: vs.InstrumentSpec
    mid: Decimal
    half_spread_ticks: int
    level_qty: Decimal
    levels: int
    event_ms: int
    bids: List[Tuple[Decimal, Decimal]] = field(default_factory=list)
    asks: List[Tuple[Decimal, Decimal]] = field(default_factory=list)

    def rebuild_book(self, event_ms: int) -> None:
        tk = _dec(self.spec.tick_size)
        mid_ticks = self.mid / tk
        # Build an uncrossed symmetric grid book around mid
        best_bid_t = int((mid_ticks - Decimal("0.5") * self.half_spread_ticks * 2).to_integral_value(rounding=ROUND_FLOOR))
        best_ask_t = int((mid_ticks + Decimal("0.5") * self.half_spread_ticks * 2).to_integral_value(rounding=ROUND_CEILING))
        if best_ask_t <= best_bid_t:
            best_ask_t = best_bid_t + 1
        best_bid_t = max(1, best_bid_t)
        self.bids = [(Decimal(max(1, best_bid_t - k)) * tk, self.level_qty) for k in range(self.levels)]
        self.asks = [(Decimal(best_ask_t + k) * tk, self.level_qty) for k in range(self.levels)]
        self.event_ms = event_ms


@dataclass
class _SimOrder:
    client_id: str
    venue_order_id: str
    symbol: str
    side: str
    orig_qty: Decimal
    filled_qty: Decimal
    limit_px: Decimal
    reduce_only: bool
    post_only: bool
    tif: str
    status: str  # "open", "filled", "cancelled", "rejected"
    avg_px: Optional[Decimal]
    created_ms: int
    updated_ms: int
    seq: int
    detail: str = ""

    @property
    def remaining_qty(self) -> Decimal:
        return max(Decimal("0"), self.orig_qty - self.filled_qty)


class FakeIntafacedExchange:
    """Deterministic in-memory Intafaced Exchange simulator implementing IntafacedTransport.

    Features:
    - Exact Decimal tick/lot validation and rejection on off-grid prices/sizes or sub-minimum notionals.
    - Strict post-only (ALO) rejection if an order would cross the touch or self-trade.
    - Realistic finite-depth partial fills for IOC/GTC orders and maker fills under simulated taker flow.
    - Idempotent cloid deduplication (replaying an existing cloid returns the original order with zero double fills).
    - Fault injection: sequence gaps, disconnects, post-execution ambiguous timeouts, HTTP 429s, stale books,
      out-of-order fill streams, and foreign orders/fills.
    """

    is_live: bool = False

    def __init__(
        self,
        instruments: Optional[Sequence[vs.InstrumentSpec]] = None,
        *,
        initial_mids: Optional[Mapping[str, float]] = None,
        half_spread_ticks: int = 1,
        level_qty: float = 5.0,
        levels: int = 10,
        maker_bp: float = 1.0,
        taker_bp: float = 4.0,
        seed: int = 42,
        start_ms: int = 1_700_000_000_000,
    ):
        self.rng = random.Random(seed)
        self.now_ms = int(start_ms)
        self.maker_bp = float(maker_bp)
        self.taker_bp = float(taker_bp)
        self.seq = 1
        self._oid_counter = 1_000
        self._fid_counter = 10_000

        default_specs = instruments or (
            vs.InstrumentSpec(INTAFACED_VENUE_NAME, "BTC", tick_size=0.1, lot_size=0.001, min_notional=10.0),
            vs.InstrumentSpec(INTAFACED_VENUE_NAME, "ETH", tick_size=0.01, lot_size=0.01, min_notional=10.0),
            vs.InstrumentSpec(INTAFACED_VENUE_NAME, "SOL", tick_size=0.01, lot_size=0.1, min_notional=10.0),
        )
        mids = dict(initial_mids or {"BTC": 100_000.0, "ETH": 3_000.0, "SOL": 150.0})
        self._markets: Dict[str, _SimMarket] = {}
        for spec in default_specs:
            mid_val = _dec(mids.get(spec.symbol, 100.0))
            mkt = _SimMarket(
                spec=spec,
                mid=mid_val,
                half_spread_ticks=max(1, int(half_spread_ticks)),
                level_qty=_dec(level_qty),
                levels=max(1, int(levels)),
                event_ms=self.now_ms,
            )
            mkt.rebuild_book(self.now_ms)
            self._markets[spec.symbol] = mkt

        self._orders_by_cloid: Dict[str, _SimOrder] = {}
        self._fills: List[Dict[str, Any]] = []
        self._positions: Dict[str, Decimal] = {}
        self._cash_usd: Decimal = Decimal("0")
        self._fees_paid_usd: Decimal = Decimal("0")
        self.place_order_calls: int = 0

        # Fault injection knobs (deterministic, off by default)
        self.fault_disconnect_next: bool = False
        self.fault_timeout_after_execute_next: bool = False
        self.fault_rate_limit_next: bool = False
        self.fault_rate_limit_retry_ms: int = 1_000
        self.fault_out_of_order_fills: bool = False
        self.fault_freeze_book_ms: Optional[int] = None

    # ---- simulation controls
    def advance_time(self, dt_ms: int) -> int:
        if dt_ms < 0:
            raise ValueError("dt_ms must be non-negative")
        self.now_ms += int(dt_ms)
        if self.fault_freeze_book_ms is None:
            for mkt in self._markets.values():
                mkt.event_ms = self.now_ms
        return self.now_ms

    def set_book_touch(
        self,
        symbol: str,
        best_bid: float,
        best_ask: float,
        *,
        level_qty: Optional[float] = None,
        levels: Optional[int] = None,
    ) -> OrderBookSnapshot:
        mkt = self._require_market(symbol)
        tk = _dec(mkt.spec.tick_size)
        bb = _snap_dec(best_bid, mkt.spec.tick_size)
        ba = _snap_dec(best_ask, mkt.spec.tick_size)
        qty = _dec(level_qty) if level_qty is not None else mkt.level_qty
        lv = int(levels) if levels is not None else mkt.levels
        self.seq += 1
        mkt.mid = (bb + ba) / Decimal("2")
        mkt.bids = [(max(tk, bb - Decimal(k) * tk), qty) for k in range(lv)]
        mkt.asks = [(ba + Decimal(k) * tk, qty) for k in range(lv)]
        mkt.event_ms = self.fault_freeze_book_ms if self.fault_freeze_book_ms is not None else self.now_ms
        return self.get_book(symbol)

    def set_mid(self, symbol: str, new_mid: float, half_spread_ticks: Optional[int] = None) -> OrderBookSnapshot:
        mkt = self._require_market(symbol)
        mkt.mid = _dec(new_mid)
        if half_spread_ticks is not None:
            mkt.half_spread_ticks = max(1, int(half_spread_ticks))
        self.seq += 1
        ev_ms = self.fault_freeze_book_ms if self.fault_freeze_book_ms is not None else self.now_ms
        mkt.rebuild_book(ev_ms)
        return self.get_book(symbol)

    def set_position(self, symbol: str, qty: float) -> None:
        self._require_market(symbol)
        d = _dec(qty)
        if d == 0:
            self._positions.pop(symbol, None)
        else:
            self._positions[symbol] = d
        self._cancel_invalid_reducers(symbol)

    def inject_sequence_gap(self, skip: int = 5) -> int:
        if skip <= 0:
            raise ValueError("skip must be positive")
        self.seq += int(skip)
        return self.seq

    def inject_foreign_fill(self, symbol: str, side: str, qty: float, px: float, cloid: str = "ext-foreign-001") -> Dict[str, Any]:
        """Inject a fill originating outside APEX's cloid namespace (tests second-loop/foreign-fill detection)."""
        self._require_market(symbol)
        d_qty = _dec(qty)
        d_px = _dec(px)
        self.seq += 1
        self._fid_counter += 1
        signed = d_qty if side == "buy" else -d_qty
        self._positions[symbol] = self._positions.get(symbol, Decimal("0")) + signed
        fill = {
            "fill_id": f"fill-{self._fid_counter}",
            "client_id": cloid,
            "venue_order_id": f"oid-foreign-{self._fid_counter}",
            "symbol": symbol,
            "side": side,
            "qty": float(d_qty),
            "px": float(d_px),
            "fee_usd": float(d_qty * d_px * _dec(self.taker_bp) * Decimal("1e-4")),
            "liquidity": "taker",
            "seq": self.seq,
            "event_ms": self.now_ms,
        }
        self._fills.append(fill)
        self._cancel_invalid_reducers(symbol)
        return dict(fill)

    def apply_taker_flow(
        self,
        symbol: str,
        taker_side: str,
        qty: float,
        limit_px: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Match an incoming client taker order against resting house maker orders (partial or full fills)."""
        self._require_market(symbol)
        t_side = taker_side.lower()
        if t_side not in ("buy", "sell"):
            raise ValueError(f"taker_side must be 'buy' or 'sell', got {taker_side!r}")
        rem = _dec(qty)
        if rem <= 0:
            return []
        maker_side = "sell" if t_side == "buy" else "buy"
        lim = _dec(limit_px) if limit_px is not None else None

        candidates = [
            o for o in self._orders_by_cloid.values()
            if o.symbol == symbol and o.side == maker_side and o.status == "open" and o.remaining_qty > 0
        ]
        # Price-time priority
        candidates.sort(key=lambda o: (o.limit_px if maker_side == "sell" else -o.limit_px, o.seq))

        emitted: List[Dict[str, Any]] = []
        for order in candidates:
            if rem <= 0:
                break
            if lim is not None:
                if t_side == "buy" and order.limit_px > lim:
                    break
                if t_side == "sell" and order.limit_px < lim:
                    break
            take = self._match_qty(order, rem)
            if take <= 0:
                continue
            rem -= take
            fill = self._record_fill(order, take, order.limit_px, is_maker=True)
            emitted.append(fill)
        return emitted

    # ---- internal helpers
    def _require_market(self, symbol: str) -> _SimMarket:
        if symbol not in self._markets:
            raise KeyError(f"unknown Intafaced symbol {symbol!r}")
        return self._markets[symbol]

    def _effective_touch(self, symbol: str) -> Tuple[Optional[Decimal], Optional[Decimal]]:
        mkt = self._require_market(symbol)
        bb = mkt.bids[0][0] if mkt.bids else None
        ba = mkt.asks[0][0] if mkt.asks else None
        for o in self._orders_by_cloid.values():
            if o.symbol != symbol or o.status != "open" or o.remaining_qty <= 0:
                continue
            if o.side == "buy":
                bb = o.limit_px if bb is None else max(bb, o.limit_px)
            else:
                ba = o.limit_px if ba is None else min(ba, o.limit_px)
        return bb, ba

    def _reduce_only_capacity(self, symbol: str, side: str) -> Decimal:
        pos = self._positions.get(symbol, Decimal("0"))
        if pos == 0 or (pos > 0) == (side == "buy"):
            return Decimal("0")
        lot = _dec(self._require_market(symbol).spec.lot_size)
        return (abs(pos) // lot) * lot

    def _match_qty(self, order: _SimOrder, available: Decimal) -> Decimal:
        if order.status != "open":
            return Decimal("0")
        qty = min(available, order.remaining_qty)
        if order.reduce_only:
            qty = min(qty, self._reduce_only_capacity(order.symbol, order.side))
        return qty

    def _cancel_invalid_reducers(self, symbol: str) -> None:
        for order in self._orders_by_cloid.values():
            if order.symbol != symbol or not order.reduce_only or order.status != "open":
                continue
            if self._reduce_only_capacity(symbol, order.side) == 0:
                self.seq += 1
                order.seq = self.seq
                order.updated_ms = self.now_ms
                order.status = "cancelled"
                order.detail = "reduce_only_no_remaining_position"

    def _record_fill(self, order: _SimOrder, fill_qty: Decimal, fill_px: Decimal, *, is_maker: bool) -> Dict[str, Any]:
        prev_filled = order.filled_qty
        prev_notional = prev_filled * (order.avg_px or Decimal("0"))
        new_filled = prev_filled + fill_qty
        order.filled_qty = new_filled
        order.avg_px = (prev_notional + fill_qty * fill_px) / new_filled
        order.updated_ms = self.now_ms
        self.seq += 1
        order.seq = self.seq
        if order.remaining_qty <= 0:
            order.status = "filled"

        signed = fill_qty if order.side == "buy" else -fill_qty
        cur_pos = self._positions.get(order.symbol, Decimal("0")) + signed
        if cur_pos == 0:
            self._positions.pop(order.symbol, None)
        else:
            self._positions[order.symbol] = cur_pos

        fee_bp = self.maker_bp if is_maker else self.taker_bp
        fee_usd = fill_qty * fill_px * _dec(fee_bp) * Decimal("1e-4")
        self._fees_paid_usd += fee_usd
        self._cash_usd += (-signed * fill_px) - fee_usd

        self._fid_counter += 1
        rec = {
            "fill_id": f"fill-{self._fid_counter}",
            "client_id": order.client_id,
            "venue_order_id": order.venue_order_id,
            "symbol": order.symbol,
            "side": order.side,
            "qty": float(fill_qty),
            "px": float(fill_px),
            "fee_usd": float(fee_usd),
            "liquidity": "maker" if is_maker else "taker",
            "seq": self.seq,
            "event_ms": self.now_ms,
        }
        self._fills.append(rec)
        self._cancel_invalid_reducers(order.symbol)
        return dict(rec)

    def _receipt_of(self, order: _SimOrder, *, idempotent_replay: bool = False) -> OrderReceipt:
        return OrderReceipt(
            client_id=order.client_id,
            venue_order_id=order.venue_order_id,
            symbol=order.symbol,
            side=order.side,
            status=order.status,
            orig_qty=float(order.orig_qty),
            filled_qty=float(order.filled_qty),
            remaining_qty=float(order.remaining_qty),
            limit_px=float(order.limit_px),
            avg_px=float(order.avg_px) if order.avg_px is not None else None,
            seq=order.seq,
            event_ms=order.updated_ms,
            detail=order.detail,
            idempotent_replay=idempotent_replay,
        )

    def _check_pre_faults(self) -> None:
        if self.fault_rate_limit_next:
            self.fault_rate_limit_next = False
            raise RateLimitError("simulated_http_429", retry_after_ms=self.fault_rate_limit_retry_ms)
        if self.fault_disconnect_next:
            self.fault_disconnect_next = False
            raise ConnectionError("simulated_disconnect_before_accept")

    # ---- IntafacedTransport methods
    def get_instrument(self, symbol: str) -> vs.InstrumentSpec:
        return self._require_market(symbol).spec

    def get_book(self, symbol: str) -> OrderBookSnapshot:
        self._check_pre_faults()
        mkt = self._require_market(symbol)
        bb = float(mkt.bids[0][0]) if mkt.bids else 0.0
        ba = float(mkt.asks[0][0]) if mkt.asks else 0.0
        bsz = float(mkt.bids[0][1]) if mkt.bids else 0.0
        asz = float(mkt.asks[0][1]) if mkt.asks else 0.0
        return OrderBookSnapshot(
            symbol=symbol,
            best_bid=bb,
            best_ask=ba,
            bid_sz=bsz,
            ask_sz=asz,
            bids=tuple((float(p), float(q)) for p, q in mkt.bids),
            asks=tuple((float(p), float(q)) for p, q in mkt.asks),
            seq=self.seq,
            event_ms=mkt.event_ms,
        )

    def place_order(
        self,
        client_id: str,
        symbol: str,
        side: str,
        qty: float,
        limit_px: float,
        reduce_only: bool,
        post_only: bool = False,
        tif: str = "GTC",
    ) -> OrderReceipt:
        self.place_order_calls += 1
        self._check_pre_faults()

        # Exchange-level idempotent cloid deduplication
        existing = self._orders_by_cloid.get(client_id)
        if existing is not None:
            return self._receipt_of(existing, idempotent_replay=True)

        mkt = self._require_market(symbol)
        spec = mkt.spec
        s = side.lower()
        tif_u = tif.upper()
        is_alo = bool(post_only) or tif_u == "ALO"

        self._oid_counter += 1
        oid = f"ifx-oid-{self._oid_counter}"

        def _reject(detail: str) -> OrderReceipt:
            self.seq += 1
            ord_obj = _SimOrder(
                client_id=client_id,
                venue_order_id=oid,
                symbol=symbol,
                side=s,
                orig_qty=_dec(max(0.0, qty)) if math.isfinite(qty) else Decimal("0"),
                filled_qty=Decimal("0"),
                limit_px=_dec(max(0.0, limit_px)) if math.isfinite(limit_px) else Decimal("0"),
                reduce_only=bool(reduce_only),
                post_only=is_alo,
                tif=tif_u,
                status="rejected",
                avg_px=None,
                created_ms=self.now_ms,
                updated_ms=self.now_ms,
                seq=self.seq,
                detail=detail,
            )
            self._orders_by_cloid[client_id] = ord_obj
            return self._receipt_of(ord_obj)

        if s not in ("buy", "sell"):
            return _reject("invalid_side")
        if not (math.isfinite(qty) and qty > 0.0):
            return _reject("invalid_qty")
        if not (math.isfinite(limit_px) and limit_px > 0.0):
            return _reject("invalid_price")
        if not _is_grid_multiple(limit_px, spec.tick_size):
            return _reject("price_not_divisible_by_tick")
        if not _is_grid_multiple(qty, spec.lot_size):
            return _reject("qty_not_divisible_by_lot")

        d_px = _snap_dec(limit_px, spec.tick_size)
        d_qty = _snap_dec(qty, spec.lot_size)

        cur_pos = self._positions.get(symbol, Decimal("0"))
        if reduce_only:
            if cur_pos == 0 or (cur_pos > 0 and s == "buy") or (cur_pos < 0 and s == "sell"):
                return _reject("reduce_only_would_increase")
            max_close = self._reduce_only_capacity(symbol, s)
            d_qty = min(d_qty, max_close)
            if d_qty <= 0:
                return _reject("reduce_only_dust")
        else:
            if float(d_qty * d_px) < spec.min_notional:
                return _reject("below_min_notional")

        eff_bid, eff_ask = self._effective_touch(symbol)
        if is_alo:
            if s == "buy" and eff_ask is not None and d_px >= eff_ask:
                return _reject("alo_would_cross_touch")
            if s == "sell" and eff_bid is not None and d_px <= eff_bid:
                return _reject("alo_would_cross_touch")

        self.seq += 1
        ord_obj = _SimOrder(
            client_id=client_id,
            venue_order_id=oid,
            symbol=symbol,
            side=s,
            orig_qty=d_qty,
            filled_qty=Decimal("0"),
            limit_px=d_px,
            reduce_only=bool(reduce_only),
            post_only=is_alo,
            tif=tif_u,
            status="open",
            avg_px=None,
            created_ms=self.now_ms,
            updated_ms=self.now_ms,
            seq=self.seq,
            detail="resting_alo" if is_alo else "accepted",
        )
        self._orders_by_cloid[client_id] = ord_obj

        if not is_alo:
            book_side = mkt.asks if s == "buy" else mkt.bids
            new_levels: List[Tuple[Decimal, Decimal]] = []
            for lv_px, lv_qty in book_side:
                crosses = (s == "buy" and lv_px <= d_px) or (s == "sell" and lv_px >= d_px)
                take = self._match_qty(ord_obj, lv_qty) if crosses else Decimal("0")
                if take > 0:
                    self._record_fill(ord_obj, take, lv_px, is_maker=False)
                    left = lv_qty - take
                    if left > 0:
                        new_levels.append((lv_px, left))
                else:
                    new_levels.append((lv_px, lv_qty))
            if s == "buy":
                mkt.asks = new_levels
            else:
                mkt.bids = new_levels

            if tif_u == "IOC":
                if ord_obj.filled_qty <= 0:
                    ord_obj.status = "rejected"
                    ord_obj.detail = "ioc_no_liquidity"
                elif ord_obj.remaining_qty > 0:
                    ord_obj.status = "filled"
                    ord_obj.detail = "partial_fill_ioc"
                else:
                    ord_obj.status = "filled"
                    ord_obj.detail = "filled_ioc"

        receipt = self._receipt_of(ord_obj)

        # Ambiguous network timeout AFTER exchange accepted/executed the order
        if self.fault_timeout_after_execute_next:
            self.fault_timeout_after_execute_next = False
            raise TimeoutError("simulated_timeout_after_exchange_accept")

        return receipt

    def cancel_order(self, client_id: str) -> CancelReceipt:
        self._check_pre_faults()
        order = self._orders_by_cloid.get(client_id)
        if order is None:
            return CancelReceipt(
                client_id=client_id,
                cancelled=False,
                status="not_found",
                filled_qty=0.0,
                remaining_qty=0.0,
                seq=self.seq,
                event_ms=self.now_ms,
                detail="order_not_found",
            )
        if order.status != "open":
            return CancelReceipt(
                client_id=client_id,
                cancelled=False,
                status=order.status,
                filled_qty=float(order.filled_qty),
                remaining_qty=float(order.remaining_qty),
                seq=self.seq,
                event_ms=self.now_ms,
                detail=f"not_cancellable_status_{order.status}",
            )
        self.seq += 1
        order.status = "cancelled"
        order.updated_ms = self.now_ms
        order.seq = self.seq
        order.detail = "cancelled_after_partial_fill" if order.filled_qty > 0 else "cancelled"
        return CancelReceipt(
            client_id=client_id,
            cancelled=True,
            status=order.status,
            filled_qty=float(order.filled_qty),
            remaining_qty=0.0,
            seq=self.seq,
            event_ms=self.now_ms,
            detail=order.detail,
        )

    def lookup_order(self, client_id: str) -> vs.OrderLookup:
        self._check_pre_faults()
        order = self._orders_by_cloid.get(client_id)
        if order is None:
            return vs.OrderLookup(client_id=client_id, status="not_found", detail="not_on_exchange")
        return vs.OrderLookup(
            client_id=client_id,
            status=order.status,
            filled_qty=float(order.filled_qty),
            avg_px=float(order.avg_px) if order.avg_px is not None else None,
            venue_order_id=order.venue_order_id,
            detail=order.detail,
        )

    def list_open_orders(self, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        self._check_pre_faults()
        out: List[Dict[str, Any]] = []
        for o in self._orders_by_cloid.values():
            if o.status != "open":
                continue
            if symbol is not None and o.symbol != symbol:
                continue
            out.append({
                "client_id": o.client_id,
                "venue_order_id": o.venue_order_id,
                "symbol": o.symbol,
                "side": o.side,
                "orig_qty": float(o.orig_qty),
                "filled_qty": float(o.filled_qty),
                "remaining_qty": float(o.remaining_qty),
                "limit_px": float(o.limit_px),
                "reduce_only": o.reduce_only,
                "post_only": o.post_only,
                "seq": o.seq,
                "event_ms": o.updated_ms,
            })
        return out

    def list_fills(self, since_ms: int = 0, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        self._check_pre_faults()
        rows = [
            dict(f) for f in self._fills
            if f["event_ms"] >= since_ms and (symbol is None or f["symbol"] == symbol)
        ]
        if self.fault_out_of_order_fills:
            rows.reverse()
        return rows

    def get_positions(self) -> Dict[str, float]:
        self._check_pre_faults()
        return {sym: float(pos) for sym, pos in sorted(self._positions.items()) if pos != 0}

    def get_sequence(self) -> int:
        return self.seq

    def ping(self) -> Dict[str, Any]:
        self._check_pre_faults()
        return {"ok": True, "seq": self.seq, "event_ms": self.now_ms}


# ------------------------------------------------------------------------------------------------ venue adapter
class IntafacedVenueAdapter(vs.MultiVenueAdapter):
    """MultiVenueAdapter for Intafaced Exchange enforcing V02 idempotency, SentJournal durability, and VenueHealth gating.

    Defaults strictly to `order_path = "paper"`. Enabling `"live"` requires explicit `allow_live=True` opt-in.
    """

    venue_name = INTAFACED_VENUE_NAME
    default_routed_tif = "IOC"

    def __init__(
        self,
        transport: IntafacedTransport,
        journal: vs.SentJournal,
        *,
        order_path: str = "paper",
        allow_live: bool = False,
        max_book_age_ms: int = 5_000,
        max_skew_ms: int = 0,
        clock_fn: Optional[Callable[[], int]] = None,
    ):
        if order_path not in ("paper", "live"):
            raise ValueError(f"order_path must be 'paper' or 'live', got {order_path!r}")
        if order_path == "live" and not allow_live:
            raise PermissionError(
                "IntafacedVenueAdapter defaults to paper mode; live mode requires explicit allow_live=True opt-in"
            )
        if order_path == "paper" and getattr(transport, "is_live", False):
            raise PermissionError("paper order_path cannot attach to a live IntafacedTransport")

        self.transport = transport
        self.journal = journal
        self.order_path = order_path
        self.allow_live = bool(allow_live)
        self.max_book_age_ms = max(1, int(max_book_age_ms))
        self.max_skew_ms = max(0, int(max_skew_ms))
        self._clock_fn = clock_fn or (
            (lambda: int(getattr(transport, "now_ms")))
            if hasattr(transport, "now_ms")
            else (lambda: int(time.time() * 1000))
        )

        self._health: vs.VenueHealth = vs.VenueHealth.UP
        self._health_reason: str = "ok"
        self._last_seq: Optional[int] = None
        self._rate_limit_until_ms: int = 0
        self._seen_fill_ids: set[str] = set()
        self._known_fills: List[Dict[str, Any]] = []
        self._foreign_fills: List[Dict[str, Any]] = []
        self._reconciled_positions: Dict[str, float] = {}

        # Any intent/unknown persisted prior to this adapter booting MUST be reconciled via lookup before resend
        self._boot_pending_cloids: set[str] = {
            str(rec["client_id"]) for rec in self.journal.pending_unknown(self.venue_name)
        }

    # ---- MultiVenueAdapter core interface
    def client_id(self, cycle_id: str, coin: str, leg: str = "") -> str:
        return encode_intafaced_cloid(cycle_id, coin, leg)

    def instrument(self, symbol: str) -> vs.InstrumentSpec:
        return self.transport.get_instrument(symbol)

    def lookup(self, client_id: str) -> vs.OrderLookup:
        try:
            return self.transport.lookup_order(client_id)
        except RateLimitError as e:
            self._degrade(f"rate_limited_lookup:{e}")
            self._rate_limit_until_ms = self._now_ms() + e.retry_after_ms
            return vs.OrderLookup(client_id=client_id, status="unknown", detail=str(e))
        except Exception as e:
            self._degrade(f"lookup_error:{type(e).__name__}")
            return vs.OrderLookup(client_id=client_id, status="unknown", detail=f"{type(e).__name__}: {e}")

    def open_orders(self) -> List[Dict[str, Any]]:
        return self.transport.list_open_orders()

    def fills(self, since_ms: int = 0) -> List[Dict[str, Any]]:
        """Fetch fills, deduplicate out-of-order / replayed records, and halt on foreign fills."""
        raw = self.transport.list_fills(since_ms=since_ms)
        known_ids = {cid for (v, cid) in self.journal.latest_by_id().keys() if v == self.venue_name}
        new_rows: List[Dict[str, Any]] = []
        for f in sorted(raw, key=lambda r: (int(r.get("seq", 0)), int(r.get("event_ms", 0)), str(r.get("fill_id", "")))):
            fid = str(f.get("fill_id") or "")
            if not fid or fid in self._seen_fill_ids:
                continue
            self._seen_fill_ids.add(fid)
            cid = str(f.get("client_id") or "")
            if not cid.startswith(INTAFACED_CLOID_PREFIX) or cid not in known_ids:
                self._foreign_fills.append(dict(f))
                self._health = vs.VenueHealth.HALTED
                self._health_reason = f"foreign_fill_detected:{cid}"
            self._known_fills.append(dict(f))
            new_rows.append(dict(f))
        return new_rows

    def cancel(self, client_id: str) -> bool:
        """Cancels are ALWAYS permitted regardless of VenueHealth state."""
        cancelled, _ = self._cancel_with_detail(client_id)
        return cancelled

    def _cancel_with_detail(self, client_id: str) -> Tuple[bool, str]:
        try:
            rec = self.transport.cancel_order(client_id)
        except RateLimitError as e:
            self._degrade(f"rate_limited_cancel:{e}")
            self._rate_limit_until_ms = self._now_ms() + e.retry_after_ms
            return False, f"{type(e).__name__}:{e}"
        except Exception as e:
            self._degrade(f"cancel_error:{type(e).__name__}")
            return False, f"{type(e).__name__}:{e}"

        self._observe_seq(rec.seq, check_gap=False)
        if rec.cancelled:
            self.journal.record_outcome(
                self.venue_name,
                client_id,
                "cancelled",
                filled_qty=rec.filled_qty,
                detail=rec.detail,
                now_ms=self._now_ms(),
            )
            self._boot_pending_cloids.discard(client_id)
        elif rec.status in ("filled", "cancelled", "rejected"):
            self.journal.record_outcome(
                self.venue_name,
                client_id,
                rec.status,
                filled_qty=rec.filled_qty,
                detail=rec.detail,
                now_ms=self._now_ms(),
            )
            self._boot_pending_cloids.discard(client_id)
        return bool(rec.cancelled), rec.detail or rec.status

    def health(self) -> vs.VenueHealth:
        return self._health

    def submit(
        self,
        client_id: str,
        coin: str,
        side: str,
        qty: float,
        limit_px: float,
        reduce_only: bool,
        *,
        post_only: bool = False,
        tif: str = "GTC",
    ) -> vs.OrderLookup:
        """Low-level MultiVenueAdapter.submit compatible with venue_spine.submit_idempotent.

        Enforces VenueHealth gating, fixed-point tick/lot rounding, pre-send SentJournal persistence,
        and lookup-before-resend protection against boot-pending / unknown cloids.
        """
        ok_h, why_h = vs.may_send_in_health(self._health, reduce_only)
        if not ok_h:
            return vs.OrderLookup(client_id=client_id, status="rejected", detail=why_h)

        if not reduce_only and self._now_ms() < self._rate_limit_until_ms:
            return vs.OrderLookup(client_id=client_id, status="rejected", detail="rate_limit_backoff_active")

        latest = self.journal.latest_by_id().get((self.venue_name, client_id))
        if client_id in self._boot_pending_cloids:
            return vs.OrderLookup(client_id=client_id, status="rejected", detail="unknown_outcome_lookup_required")

        managed_by_adapter = False
        if latest is None:
            # Direct submit() call (not via venue_spine.submit_idempotent): persist intent BEFORE wire send
            spec = self.instrument(coin)
            q_qty = round_qty_to_lot(qty, spec.lot_size)
            q_px = round_price_to_tick(limit_px, spec.tick_size, side)
            self.journal.record_intent(
                self.venue_name, client_id, coin, side, q_qty, reduce_only, now_ms=self._now_ms()
            )
            managed_by_adapter = True
        else:
            st = str(latest.get("status") or "unknown")
            if st == "unknown":
                return vs.OrderLookup(client_id=client_id, status="rejected", detail="unknown_outcome_lookup_required")
            if st in self.journal.TERMINAL_FILLED:
                return vs.OrderLookup(client_id=client_id, status="rejected", detail=f"already_{st}")
            if st in self.journal.TERMINAL_CLOSED:
                return vs.OrderLookup(client_id=client_id, status="rejected", detail=f"id_already_used_{st}_use_new_leg_suffix")
            # st == "intent" written in this live process by submit_idempotent / submit_order
            spec = self.instrument(coin)
            q_qty = round_qty_to_lot(qty, spec.lot_size)
            q_px = round_price_to_tick(limit_px, spec.tick_size, side)

        if q_qty <= 0.0:
            lk = vs.OrderLookup(client_id=client_id, status="rejected", detail="qty_rounded_to_zero")
            if managed_by_adapter:
                self.journal.record_outcome(self.venue_name, client_id, lk.status, detail=lk.detail, now_ms=self._now_ms())
            return lk

        try:
            receipt = self.transport.place_order(
                client_id=client_id,
                symbol=coin,
                side=side,
                qty=q_qty,
                limit_px=q_px,
                reduce_only=reduce_only,
                post_only=post_only,
                tif=tif,
            )
        except RateLimitError as e:
            self._degrade(f"rate_limited_429:{e}")
            self._rate_limit_until_ms = self._now_ms() + e.retry_after_ms
            if managed_by_adapter:
                self.journal.record_outcome(self.venue_name, client_id, "unknown", detail=f"RateLimitError: {e}", now_ms=self._now_ms())
            raise
        except Exception as e:
            self._degrade(f"transport_error:{type(e).__name__}")
            if managed_by_adapter:
                self.journal.record_outcome(self.venue_name, client_id, "unknown", detail=f"{type(e).__name__}: {e}", now_ms=self._now_ms())
            raise

        self._observe_seq(receipt.seq, check_gap=False)
        lk = vs.OrderLookup(
            client_id=receipt.client_id,
            status=receipt.status,
            filled_qty=receipt.filled_qty,
            avg_px=receipt.avg_px,
            venue_order_id=receipt.venue_order_id,
            detail=receipt.detail,
        )
        if managed_by_adapter:
            self.journal.record_outcome(
                self.venue_name,
                client_id,
                lk.status,
                filled_qty=lk.filled_qty,
                avg_px=lk.avg_px,
                detail=lk.detail,
                now_ms=self._now_ms(),
            )
        return lk

    def submit_order(
        self,
        cycle_id: str,
        coin: str,
        side: str,
        qty: float,
        limit_px: float,
        *,
        reduce_only: bool = False,
        post_only: bool = False,
        tif: str = "GTC",
        leg: str = "",
    ) -> Tuple[bool, str, Optional[vs.OrderLookup]]:
        """Full V02 safe submit wrapper supporting ALO/post-only and TIF options."""
        ok_h, why_h = vs.may_send_in_health(self._health, reduce_only)
        if not ok_h:
            return False, why_h, None
        if not reduce_only and self._now_ms() < self._rate_limit_until_ms:
            return False, "rate_limit_backoff_active", None

        cid = self.client_id(cycle_id, coin, leg)
        ok_j, why_j = self._journal_can_submit(cid)
        if not ok_j:
            return False, why_j, None

        spec = self.instrument(coin)
        q_qty = round_qty_to_lot(qty, spec.lot_size)
        q_px = round_price_to_tick(limit_px, spec.tick_size, side)
        if q_qty <= 0.0:
            return False, "qty_rounded_to_zero", None

        self.journal.record_intent(self.venue_name, cid, coin, side, q_qty, reduce_only, now_ms=self._now_ms())
        try:
            res = self.submit(cid, coin, side, q_qty, q_px, reduce_only, post_only=post_only, tif=tif)
        except Exception as e:
            self.journal.record_outcome(
                self.venue_name, cid, "unknown", detail=f"{type(e).__name__}: {e}", now_ms=self._now_ms()
            )
            return False, f"submit_uncertain_{type(e).__name__}", None

        self.journal.record_outcome(
            self.venue_name,
            cid,
            res.status,
            filled_qty=res.filled_qty,
            avg_px=res.avg_px,
            detail=res.detail,
            now_ms=self._now_ms(),
        )
        return res.status in ("filled", "open"), res.status, res

    def halt(self, reason: str) -> Dict[str, Any]:
        """Halt all openings immediately and cancel every resting order."""
        self._health = vs.VenueHealth.HALTED
        self._health_reason = str(reason)
        cancelled: List[str] = []
        failed_cancels: List[str] = []
        cancel_errors: List[str] = []
        orders = self._open_orders_for_emergency(cancel_errors, "enumerate_open_orders")
        for o in orders or []:
            cid = str(o.get("client_id") or "")
            if not cid:
                cancel_errors.append("cancel:missing_client_id")
                continue
            ok, detail = self._cancel_with_detail(cid)
            if ok:
                cancelled.append(cid)
            else:
                failed_cancels.append(cid)
                cancel_errors.append(f"{cid}:{detail}")
        return {
            "venue": self.venue_name,
            "halted": True,
            "reason": str(reason),
            "cancelled": cancelled,
            "failed_cancels": failed_cancels,
            "cancel_errors": cancel_errors,
            "cancel_error_count": len(cancel_errors),
        }

    def flatten(self, reason: str) -> Dict[str, Any]:
        """Halt openings, cancel resting orders, and close all open positions via reduce_only IOC orders."""
        halt_res = self.halt(reason)
        self.reconcile_unknown()
        positions = self.transport.get_positions()
        close_results: Dict[str, Dict[str, Any]] = {}
        cycle_tag = self.journal.close_cycle_id(self.venue_name) if positions else ""
        for idx, (sym, pos) in enumerate(sorted(positions.items())):
            if abs(pos) <= 0.0:
                continue
            spec = self.instrument(sym)
            close_qty = round_qty_to_lot(abs(pos), spec.lot_size)
            if close_qty <= 0.0:
                continue
            side = "sell" if pos > 0 else "buy"
            book = self.transport.get_book(sym)
            ref_px = book.best_bid if side == "sell" else book.best_ask
            if ref_px <= 0.0:
                close_results[sym] = {"ok": False, "status": "no_book"}
                continue
            slip_px = ref_px * (0.95 if side == "sell" else 1.05)
            # Aggressive reduce-only close: floor sell limit, ceil buy limit so even 1-tick markets cross cleanly
            limit_px = round_price_to_tick(slip_px, spec.tick_size, "buy" if side == "sell" else "sell")
            ok, st, lk = self.submit_order(
                cycle_id=cycle_tag,
                coin=sym,
                side=side,
                qty=close_qty,
                limit_px=limit_px,
                reduce_only=True,
                post_only=False,
                tif="IOC",
                leg=f"close-{idx}",
            )
            close_results[sym] = {
                "ok": ok,
                "status": st,
                "filled_qty": lk.filled_qty if lk else 0.0,
            }

        cancel_errors = list(halt_res["cancel_errors"])
        open_orders = self._open_orders_for_emergency(cancel_errors, "verify_open_orders")
        unclosed = {sym: pos for sym, pos in self.transport.get_positions().items() if pos != 0.0}
        dust_positions = {
            sym: pos for sym, pos in unclosed.items()
            if round_qty_to_lot(abs(pos), self.instrument(sym).lot_size) == 0.0
        }
        pending = self.journal.pending_unknown(self.venue_name)
        fully_flat = open_orders == [] and not cancel_errors and not unclosed and not pending
        return {
            "venue": self.venue_name,
            "status": "flattened" if fully_flat else "flatten_incomplete",
            "flattened": fully_flat,
            "reason": str(reason),
            "halt": halt_res,
            "cancel_errors": cancel_errors,
            "cancel_error_count": len(cancel_errors),
            "open_order_count": len(open_orders) if open_orders is not None else None,
            "pending_intent_count": len(pending),
            "closes": close_results,
            "unclosed": unclosed,
            "dust_positions": dust_positions,
        }

    # ---- reconciliation, book freshness & sequence gating
    def reconcile_unknown(self) -> List[vs.OrderLookup]:
        """Resolve all pending/unknown journal entries via exchange lookup before allowing retries."""
        resolved: List[vs.OrderLookup] = []
        for rec in self.journal.pending_unknown(self.venue_name):
            cid = str(rec["client_id"])
            lk = self.lookup(cid)
            if lk.status != "unknown":
                self.journal.record_outcome(
                    self.venue_name,
                    cid,
                    lk.status,
                    filled_qty=lk.filled_qty,
                    avg_px=lk.avg_px,
                    detail=lk.detail,
                    now_ms=self._now_ms(),
                )
                self._boot_pending_cloids.discard(cid)
            resolved.append(lk)
        return resolved

    def read_book_checked(self, symbol: str) -> OrderBookSnapshot:
        """Read BBO while enforcing sequence-gap, staleness, and crossed-book health checks."""
        try:
            book = self.transport.get_book(symbol)
        except RateLimitError as e:
            self._degrade(f"rate_limited_book:{e}")
            self._rate_limit_until_ms = self._now_ms() + e.retry_after_ms
            raise
        except Exception as e:
            self._degrade(f"book_error:{type(e).__name__}")
            raise

        time_error = self._book_time_error(book)
        if time_error:
            self._degrade(time_error)
        elif book.best_bid <= 0.0 or book.best_ask <= 0.0 or book.best_bid >= book.best_ask:
            self._degrade("invalid_or_crossed_book")
        else:
            self._observe_seq(book.seq, check_gap=True)
        return book

    def resync_and_recover(self, symbols: Sequence[str], *, clear_halt: bool = False) -> bool:
        """Reconcile pending intents, fills, positions, and sequence state; restore UP only when clean."""
        if self._health == vs.VenueHealth.HALTED and not clear_halt:
            return False
        if self._foreign_fills and not clear_halt:
            return False

        self.reconcile_unknown()
        if self.journal.pending_unknown(self.venue_name):
            return False

        self.fills(since_ms=0)
        if self._foreign_fills and not clear_halt:
            return False

        try:
            ping_res = self.transport.ping()
            self._last_seq = int(ping_res["seq"])
            self._reconciled_positions = self.transport.get_positions()
            for sym in symbols:
                book = self.transport.get_book(sym)
                time_error = self._book_time_error(book)
                if time_error:
                    self._degrade(f"{time_error}_on_resync_{sym}")
                    return False
                if book.best_bid <= 0.0 or book.best_ask <= 0.0 or book.best_bid >= book.best_ask:
                    self._degrade(f"invalid_book_on_resync_{sym}")
                    return False
                self._last_seq = max(self._last_seq, book.seq)
        except Exception as e:
            self._degrade(f"resync_failed:{type(e).__name__}")
            return False

        self._health = vs.VenueHealth.UP
        self._health_reason = "ok"
        self._rate_limit_until_ms = 0
        return True

    # ---- internals
    def _now_ms(self) -> int:
        return int(self._clock_fn())

    def _book_time_error(self, book: OrderBookSnapshot) -> Optional[str]:
        age_ms = self._now_ms() - book.event_ms
        if age_ms < -self.max_skew_ms:
            return f"future_book_skew_{-age_ms}ms"
        if age_ms > self.max_book_age_ms:
            return f"stale_book_age_{age_ms}ms"
        return None

    def _degrade(self, reason: str) -> None:
        if self._health != vs.VenueHealth.HALTED:
            self._health = vs.VenueHealth.DEGRADED
            self._health_reason = reason

    def _observe_seq(self, seq: int, *, check_gap: bool) -> None:
        if self._last_seq is not None and check_gap:
            if seq > self._last_seq + 1:
                self._degrade(f"sequence_gap_{self._last_seq}_to_{seq}")
            elif seq < self._last_seq:
                self._degrade(f"sequence_regression_{self._last_seq}_to_{seq}")
        if self._last_seq is None or seq > self._last_seq:
            self._last_seq = seq

    def _journal_can_submit(self, client_id: str) -> Tuple[bool, str]:
        if isinstance(self.journal, IntafacedSentJournal):
            return self.journal.can_submit(self.venue_name, client_id)
        rec = self.journal.latest_by_id().get((self.venue_name, client_id))
        if rec is None:
            return True, "ok"
        st = str(rec.get("status") or "unknown")
        if st in self.journal.PENDING:
            return False, "unknown_outcome_lookup_required"
        if st in self.journal.TERMINAL_FILLED:
            return False, f"already_{st}"
        return False, f"id_already_used_{st}_use_new_leg_suffix"


# ------------------------------------------------------------------------------------------------ pure causal House MM engine
@dataclass(frozen=True)
class QuoteDecision:
    bid: Optional[float]
    ask: Optional[float]
    reservation: float
    half_spread: float
    skew: float
    skew_clamped: bool
    toxic_halted: bool
    allow_bid: bool
    allow_ask: bool
    mid: float
    external_mid: float
    reason: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "bid": self.bid,
            "ask": self.ask,
            "reservation": self.reservation,
            "half_spread": self.half_spread,
            "skew": self.skew,
            "skew_clamped": self.skew_clamped,
            "toxic_halted": self.toxic_halted,
            "allow_bid": self.allow_bid,
            "allow_ask": self.allow_ask,
            "mid": self.mid,
            "external_mid": self.external_mid,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ExternalVenueCapacity:
    venue: str
    max_notional_usd: float
    fee_bp: float = 4.5
    health: vs.VenueHealth = vs.VenueHealth.UP
    priority: int = 0


@dataclass(frozen=True)
class HedgeOrder:
    venue: str
    symbol: str
    side: str  # "buy" or "sell"
    qty: Optional[float]  # None for USD-only allocations that lack a base conversion mark
    notional_usd: float
    reduce_only: bool
    reason: str


@dataclass(frozen=True)
class HedgePlan:
    orders: Tuple[HedgeOrder, ...]
    excess_notional_usd: float
    planned_notional_usd: float
    hedge_gap_usd: float
    breached: bool
    skipped_venues: Tuple[Tuple[str, str], ...] = ()

    def as_dict(self) -> Dict[str, Any]:
        return {
            "orders": [
                {
                    "venue": o.venue,
                    "symbol": o.symbol,
                    "side": o.side,
                    "qty": o.qty,
                    "notional_usd": o.notional_usd,
                    "reduce_only": o.reduce_only,
                    "reason": o.reason,
                }
                for o in self.orders
            ],
            "excess_notional_usd": self.excess_notional_usd,
            "planned_notional_usd": self.planned_notional_usd,
            "hedge_gap_usd": self.hedge_gap_usd,
            "breached": self.breached,
            "skipped_venues": dict(self.skipped_venues),
        }


@dataclass(frozen=True)
class InsuranceGuardrailState:
    status: str  # "ok", "warn_throttle", "halt_openings"
    coverage_ratio: float
    stressed_loss_usd: float
    reasons: Tuple[str, ...] = ()


def check_insurance_guardrail(
    insurance_fund_usd: float,
    net_exposure_usd: float,
    hedge_gap_usd: float,
    *,
    daily_drawdown_frac: float = 0.0,
    stress_shock_frac: float = 0.20,
    hard_exposure_cap_usd: Optional[float] = None,
) -> InsuranceGuardrailState:
    """Pure causal insurance-fund guardrail evaluator (see INTAFACED_ADAPTER_SPEC.md §6)."""
    inputs = {
        "insurance_fund_usd": insurance_fund_usd,
        "net_exposure_usd": net_exposure_usd,
        "hedge_gap_usd": hedge_gap_usd,
        "daily_drawdown_frac": daily_drawdown_frac,
        "stress_shock_frac": stress_shock_frac,
    }
    if hard_exposure_cap_usd is not None:
        inputs["hard_exposure_cap_usd"] = hard_exposure_cap_usd
    invalid = tuple(f"non_finite_{name}" for name, value in inputs.items() if not math.isfinite(value))
    if invalid:
        return InsuranceGuardrailState("halt_openings", 0.0, 0.0, invalid)

    abs_exp = abs(float(net_exposure_usd))
    abs_gap = abs(float(hedge_gap_usd))
    fund = float(insurance_fund_usd)
    stressed = abs_exp * max(0.0, float(stress_shock_frac))
    if not math.isfinite(stressed):
        return InsuranceGuardrailState("halt_openings", 0.0, stressed, ("non_finite_stressed_loss_usd",))
    cov = math.inf if stressed <= 0.0 else (fund / stressed if fund > 0.0 else 0.0)

    halt_reasons: List[str] = []
    warn_reasons: List[str] = []

    if abs_exp > 0.0 and fund <= 0.0:
        halt_reasons.append("insurance_fund_depleted")
    elif cov < 1.0:
        halt_reasons.append(f"coverage_ratio_below_1x:{cov:.2f}")
    elif cov < 2.0:
        warn_reasons.append(f"coverage_ratio_below_2x:{cov:.2f}")

    if daily_drawdown_frac >= 0.10:
        halt_reasons.append(f"insurance_daily_dd_breach:{daily_drawdown_frac:.2%}")
    elif daily_drawdown_frac >= 0.05:
        warn_reasons.append(f"insurance_daily_dd_warn:{daily_drawdown_frac:.2%}")

    if hard_exposure_cap_usd is not None and abs_exp > hard_exposure_cap_usd:
        halt_reasons.append("hard_exposure_cap_breached")

    if fund > 0.0 and abs_gap > 0.25 * fund:
        warn_reasons.append("hedge_gap_exceeds_25pct_insurance")

    if halt_reasons:
        return InsuranceGuardrailState("halt_openings", cov, stressed, tuple(halt_reasons + warn_reasons))
    if warn_reasons:
        return InsuranceGuardrailState("warn_throttle", cov, stressed, tuple(warn_reasons))
    return InsuranceGuardrailState("ok", cov, stressed, ())


def compute_as_quotes(
    mid: float,
    sigma: float,
    inventory: float,
    max_inventory: float,
    gamma: float,
    kappa: float,
    toxic_score: float,
    external_mid: Optional[float],
    fee_bp: float,
    tick_size: float,
    *,
    best_bid: Optional[float] = None,
    best_ask: Optional[float] = None,
    tau: float = 1.0,
    toxic_cutoff: float = 0.75,
    toxic_widen_mult: float = 2.0,
    max_skew_frac: float = 0.05,
    external_mid_weight: float = 0.5,
    basis_widen_mult: float = 0.5,
    min_half_spread_bp: float = 0.0,
) -> QuoteDecision:
    """Pure causal Avellaneda-Stoikov quote generator with toxicity pullback and touch-safe tick rounding."""
    if not (math.isfinite(mid) and mid > 0.0):
        raise ValueError(f"mid must be finite and > 0, got {mid!r}")
    if not (math.isfinite(tick_size) and tick_size > 0.0):
        raise ValueError(f"tick_size must be finite and > 0, got {tick_size!r}")
    if not (math.isfinite(max_inventory) and max_inventory > 0.0):
        raise ValueError(f"max_inventory must be finite and > 0, got {max_inventory!r}")
    if not (math.isfinite(gamma) and gamma > 0.0):
        raise ValueError(f"gamma must be finite and > 0, got {gamma!r}")
    if not (math.isfinite(kappa) and kappa > 0.0):
        raise ValueError(f"kappa must be finite and > 0, got {kappa!r}")
    if not (math.isfinite(tau) and tau > 0.0):
        raise ValueError(f"tau must be finite and > 0, got {tau!r}")
    if not (math.isfinite(toxic_cutoff) and toxic_cutoff > 0.0):
        raise ValueError(f"toxic_cutoff must be finite and > 0, got {toxic_cutoff!r}")

    ext = float(mid) if external_mid is None else float(external_mid)
    if not (math.isfinite(ext) and ext > 0.0):
        return QuoteDecision(
            bid=None, ask=None, reservation=float(mid), half_spread=0.0, skew=0.0,
            skew_clamped=False, toxic_halted=True, allow_bid=False, allow_ask=False,
            mid=float(mid), external_mid=ext, reason="invalid_external_mid",
        )
    if not (math.isfinite(sigma) and sigma >= 0.0 and math.isfinite(inventory) and math.isfinite(fee_bp)):
        return QuoteDecision(
            bid=None, ask=None, reservation=float(mid), half_spread=0.0, skew=0.0,
            skew_clamped=False, toxic_halted=True, allow_bid=False, allow_ask=False,
            mid=float(mid), external_mid=ext, reason="invalid_state",
        )

    if (
        (best_bid is not None and (not math.isfinite(best_bid) or best_bid <= 0.0))
        or (best_ask is not None and (not math.isfinite(best_ask) or best_ask <= 0.0))
        or (best_bid is not None and best_ask is not None and best_bid >= best_ask)
    ):
        return QuoteDecision(
            bid=None, ask=None, reservation=float(mid), half_spread=0.0, skew=0.0,
            skew_clamped=False, toxic_halted=False, allow_bid=False, allow_ask=False,
            mid=float(mid), external_mid=ext, reason="invalid_or_crossed_book",
        )

    basis = ext - float(mid)
    anchor = float(mid) + float(external_mid_weight) * basis

    q_clamped = max(-float(max_inventory), min(float(max_inventory), float(inventory)))
    raw_skew = q_clamped * float(gamma) * (float(sigma) ** 2) * float(tau)
    max_skew = max(float(tick_size), float(max_skew_frac) * anchor)
    skew = max(-max_skew, min(max_skew, raw_skew))
    skew_clamped = (abs(float(inventory)) > float(max_inventory)) or (abs(raw_skew) > max_skew)
    reservation = anchor - skew

    # Fail-closed toxicity pullback
    if not math.isfinite(toxic_score) or float(toxic_score) >= float(toxic_cutoff):
        return QuoteDecision(
            bid=None,
            ask=None,
            reservation=reservation,
            half_spread=0.0,
            skew=skew,
            skew_clamped=skew_clamped,
            toxic_halted=True,
            allow_bid=False,
            allow_ask=False,
            mid=float(mid),
            external_mid=ext,
            reason="toxic_pullback",
        )

    tox = max(0.0, float(toxic_score))
    tox_ratio = tox / float(toxic_cutoff)
    tox_mult = 1.0 + float(toxic_widen_mult) * tox_ratio

    as_half = 0.5 * float(gamma) * (float(sigma) ** 2) * float(tau) + (1.0 / float(gamma)) * math.log(
        1.0 + float(gamma) / float(kappa)
    )
    basis_pad = float(basis_widen_mult) * abs(basis)
    fee_px = float(fee_bp) * 1e-4 * anchor
    min_half_px = max(float(tick_size), float(min_half_spread_bp) * 1e-4 * anchor)
    half_spread = max(min_half_px, as_half * tox_mult + basis_pad + fee_px)

    raw_bid = reservation - half_spread
    raw_ask = reservation + half_spread

    # Exact Decimal integer-tick rounding + touch-safe ALO bounds
    d_tick = _dec(tick_size)
    bid_ticks = _ticks_floor(raw_bid, tick_size)
    ask_ticks = _ticks_ceil(raw_ask, tick_size)

    if best_ask is not None:
        max_bid_ticks = _ticks_floor(best_ask, tick_size) - 1
    else:
        # Tightest possible uncrossed tick-grid book with midpoint `mid`
        max_bid_ticks = int(((_dec(mid) - Decimal("0.5") * d_tick) / d_tick).to_integral_value(rounding=ROUND_FLOOR))

    if best_bid is not None:
        min_ask_ticks = _ticks_ceil(best_bid, tick_size) + 1
    else:
        min_ask_ticks = int(((_dec(mid) + Decimal("0.5") * d_tick) / d_tick).to_integral_value(rounding=ROUND_CEILING))

    bid_ticks = max(1, min(bid_ticks, max(1, max_bid_ticks)))
    ask_ticks = max(2, max(ask_ticks, min_ask_ticks))

    # Guarantee strict non-crossing bid < ask without violating touch bounds
    if bid_ticks >= ask_ticks:
        if inventory > 0:
            bid_ticks = max(1, ask_ticks - 1)
        else:
            ask_ticks = bid_ticks + 1

    bid_px: Optional[float] = float(Decimal(bid_ticks) * d_tick)
    ask_px: Optional[float] = float(Decimal(ask_ticks) * d_tick)

    allow_bid = float(inventory) < float(max_inventory)
    allow_ask = float(inventory) > -float(max_inventory)
    if not allow_bid:
        bid_px = None
    if not allow_ask:
        ask_px = None

    if not allow_bid:
        reason = "inventory_band_long_ask_only"
    elif not allow_ask:
        reason = "inventory_band_short_bid_only"
    elif tox > 0.0:
        reason = "toxic_widened"
    else:
        reason = "ok"

    return QuoteDecision(
        bid=bid_px,
        ask=ask_px,
        reservation=reservation,
        half_spread=half_spread,
        skew=skew,
        skew_clamped=skew_clamped,
        toxic_halted=False,
        allow_bid=allow_bid,
        allow_ask=allow_ask,
        mid=float(mid),
        external_mid=ext,
        reason=reason,
    )


def _normalize_external_venues(
    external_venues: Sequence[Union[str, ExternalVenueCapacity, Mapping[str, Any]]],
    default_cap_usd: float,
) -> List[ExternalVenueCapacity]:
    out: List[ExternalVenueCapacity] = []
    for idx, item in enumerate(external_venues):
        if isinstance(item, ExternalVenueCapacity):
            out.append(item)
        elif isinstance(item, str):
            prof = vp.PROFILES.get(item)
            fee = float(prof.taker_bp) if prof is not None else 5.0
            out.append(ExternalVenueCapacity(venue=item, max_notional_usd=float(default_cap_usd), fee_bp=fee, priority=idx))
        elif isinstance(item, Mapping):
            name = str(item["venue"])
            prof = vp.PROFILES.get(name)
            default_fee = float(prof.taker_bp) if prof is not None else 5.0
            raw_health = item.get("health", vs.VenueHealth.UP)
            health = raw_health if isinstance(raw_health, vs.VenueHealth) else vs.VenueHealth(str(raw_health))
            out.append(
                ExternalVenueCapacity(
                    venue=name,
                    max_notional_usd=float(item.get("max_notional_usd", item.get("max_notional", default_cap_usd))),
                    fee_bp=float(item.get("fee_bp", default_fee)),
                    health=health,
                    priority=int(item.get("priority", idx)),
                )
            )
        else:
            raise TypeError(f"unsupported external venue entry: {item!r}")
    return out


class IntafacedHouseMM:
    """Pure causal house market-making, external hedging, and read-only desk telemetry engine.

    Quote and hedge calculations use caller inputs and confirmed hedge fills available at decision time.
    Latest decisions and realized fill metrics are cached for read-only `desk_snapshot()` telemetry.
    """

    def __init__(
        self,
        *,
        symbol: str = "BTC",
        order_path: str = "paper",
        toxic_cutoff: float = 0.75,
        toxic_widen_mult: float = 2.0,
        max_skew_frac: float = 0.05,
        external_mid_weight: float = 0.5,
        basis_widen_mult: float = 0.5,
        min_half_spread_bp: float = 0.0,
        insurance_fund_usd: float = 0.0,
        apex_mm_account: Optional[str] = None,
        intafaced_builder_address: Optional[str] = None,
        apex_account_mode: str = "unified",
        builder_address_mode: str = "standard",
    ):
        # W62 A10 (I-3): the string-level isolation guard runs at construction, fail closed (identical identifiers or the
        # wrong declared modes refuse). W65 R-101: it never certifies isolation. Two distinct strings say nothing about
        # Hyperliquid's entity links (master / sub-account / agent / approved builder), which only the Stage 2 C04
        # linkage read can see, so the evidence reports isolated=False, status NOT_CHECKED and real_addresses_verified=
        # False even when real addresses are supplied (`real_addresses_supplied` records that they were).
        from .intafaced_mm_engine import verify_three_plane_isolation  # local: the engine imports this module

        if (apex_mm_account is None) != (intafaced_builder_address is None):
            raise ValueError("pass both apex_mm_account and intafaced_builder_address, or neither")
        real = apex_mm_account is not None
        evidence = verify_three_plane_isolation(
            apex_mm_account if real else "apex-unified-mm-plane",
            intafaced_builder_address if real else "intafaced-standard-builder-plane",
            apex_account_mode,
            builder_address_mode,
        )
        evidence["real_addresses_supplied"] = real
        evidence["real_addresses_verified"] = False
        self.isolation_evidence: Dict[str, Any] = evidence
        self.symbol = str(symbol)
        self.order_path = str(order_path)
        self.toxic_cutoff = float(toxic_cutoff)
        self.toxic_widen_mult = float(toxic_widen_mult)
        self.max_skew_frac = float(max_skew_frac)
        self.external_mid_weight = float(external_mid_weight)
        self.basis_widen_mult = float(basis_widen_mult)
        self.min_half_spread_bp = float(min_half_spread_bp)
        self.insurance_fund_usd = float(insurance_fund_usd)

        self._health_state: vs.VenueHealth = vs.VenueHealth.UP
        self._last_quote: Optional[QuoteDecision] = None
        self._last_hedge_plan: Optional[HedgePlan] = None
        self._net_client_inventory: Dict[str, float] = {}
        # W62 A10b (I-2): the house position comes from APEX's OWN MM-account fills (record_fill), never from customer data.
        self._own_inventory_units: Dict[str, float] = {}
        self._own_inventory_usd: Dict[str, float] = {}
        self._inventory_source: str = "NONE"
        self._hedge_marks: Optional[Dict[str, float]] = None
        self._external_hedges: Dict[str, Dict[str, float]] = {}  # venue -> {symbol: confirmed signed position}
        self._fills_count: int = 0
        self._captured_bp_notional_sum: float = 0.0
        self._captured_notional_sum: float = 0.0
        self._fee_income_usd: float = 0.0

    def compute_quotes(
        self,
        mid: float,
        sigma: float,
        inventory: float,
        max_inventory: float,
        gamma: float,
        kappa: float,
        toxic_score: float,
        external_mid: Optional[float],
        fee_bp: float,
        tick_size: float,
        *,
        best_bid: Optional[float] = None,
        best_ask: Optional[float] = None,
        tau: float = 1.0,
        toxic_cutoff: Optional[float] = None,
    ) -> QuoteDecision:
        """Pure causal Avellaneda-Stoikov quote calculation with toxicity gate and touch-safe rounding."""
        decision = compute_as_quotes(
            mid=mid,
            sigma=sigma,
            inventory=inventory,
            max_inventory=max_inventory,
            gamma=gamma,
            kappa=kappa,
            toxic_score=toxic_score,
            external_mid=external_mid,
            fee_bp=fee_bp,
            tick_size=tick_size,
            best_bid=best_bid,
            best_ask=best_ask,
            tau=tau,
            toxic_cutoff=self.toxic_cutoff if toxic_cutoff is None else float(toxic_cutoff),
            toxic_widen_mult=self.toxic_widen_mult,
            max_skew_frac=self.max_skew_frac,
            external_mid_weight=self.external_mid_weight,
            basis_widen_mult=self.basis_widen_mult,
            min_half_spread_bp=self.min_half_spread_bp,
        )
        self._last_quote = decision
        return decision

    def own_inventory(self, *, usd: bool = False) -> Dict[str, float]:
        """APEX's own signed MM-account position per symbol, accumulated from record_fill (base units, or USD at fill)."""
        return dict(self._own_inventory_usd if usd else self._own_inventory_units)

    def external_hedge_plan(
        self,
        net_client_inventory: Union[None, float, Mapping[str, float]],
        hedge_band: float,
        external_venues: Sequence[Union[str, ExternalVenueCapacity, Mapping[str, Any]]],
        max_hedge_notional: float,
        *,
        mark_prices: Optional[Mapping[str, float]] = None,
        default_symbol: Optional[str] = None,
        pending_external_hedges: Optional[Mapping[str, float]] = None,
    ) -> HedgePlan:
        """Compute net risk-reducing external hedge orders when client exposure breaches `hedge_band`.

        Sign convention:
        - `net_client_inventory > 0`: clients are net long against the house (house is net short) -> BUY externally.
        - `net_client_inventory < 0`: clients are net short against the house (house is net long) -> SELL externally.
        Inventory, the hedge band, confirmed hedges, and the caller's outstanding hedge quantities use
        base units with `mark_prices` and USD otherwise. USD-only plans return notional allocations with no
        base quantity. The caller supplies signed remaining quantities for submitted, unconfirmed hedges.
        A new hedge must reduce both the confirmed exposure and the exposure projected after pending fills.

        W62 A10b (I-2, three-plane isolation): pass `net_client_inventory=None` to derive the exposure from APEX's OWN
        MM-account fills (`record_fill`): clients-long-positive = -(own position), in base units with `mark_prices` and USD
        otherwise. A caller-supplied figure is still accepted (labelled CALLER_SUPPLIED in the snapshot) and must itself be
        the mirror of APEX's own position; APEX never reads individual customer orders or positions.
        """
        band = float(hedge_band)
        max_cap = float(max_hedge_notional)
        if not (math.isfinite(band) and band >= 0.0):
            raise ValueError(f"hedge_band must be finite and >= 0, got {hedge_band!r}")
        if not (math.isfinite(max_cap) and max_cap >= 0.0):
            raise ValueError(f"max_hedge_notional must be finite and >= 0, got {max_hedge_notional!r}")

        marks = None if mark_prices is None else {str(k): float(v) for k, v in mark_prices.items()}
        for sym, mark in (marks or {}).items():
            if not (math.isfinite(mark) and mark > 0.0):
                raise ValueError(f"invalid mark price for {sym}: {mark!r}")
        confirmed_symbols = {sym for positions in self._external_hedges.values() for sym, qty in positions.items() if qty}
        if confirmed_symbols and self._last_hedge_plan is not None and (marks is None) != (self._hedge_marks is None):
            raise ValueError("cannot change hedge units while confirmed external positions remain")
        pending = {str(k): float(v) for k, v in (pending_external_hedges or {}).items()}

        sym_default = default_symbol or self.symbol
        if net_client_inventory is None:
            own = self._own_inventory_units if marks is not None else self._own_inventory_usd
            net_client_inventory = {sym: -pos for sym, pos in own.items()}
            source = "OWN_FILLS"
        else:
            source = "CALLER_SUPPLIED"
        if isinstance(net_client_inventory, Mapping):
            inv_map = {str(k): float(v) for k, v in net_client_inventory.items()}
        else:
            inv_map = {sym_default: float(net_client_inventory)}

        venues = _normalize_external_venues(external_venues, default_cap_usd=max_cap)
        skipped: List[Tuple[str, str]] = []
        healthy_venues: List[ExternalVenueCapacity] = []
        for v in venues:
            ok_h, why_h = vs.may_send_in_health(v.health, reduce_only=False)
            if not ok_h:
                skipped.append((v.venue, why_h))
            elif v.max_notional_usd <= 0.0:
                skipped.append((v.venue, "zero_capacity"))
            else:
                healthy_venues.append(v)

        healthy_venues.sort(key=lambda v: (v.priority, v.fee_bp, v.venue))
        remaining_venue_cap: Dict[str, float] = {v.venue: float(v.max_notional_usd) for v in healthy_venues}

        orders: List[HedgeOrder] = []
        total_excess_usd = 0.0
        total_planned_usd = 0.0
        remaining_global_cap = max_cap

        for sym in sorted(inv_map.keys() | confirmed_symbols | pending.keys()):
            raw_inv = inv_map.get(sym, 0.0)
            if not math.isfinite(raw_inv):
                raise ValueError(f"non-finite net_client_inventory for {sym}: {raw_inv!r}")
            pending_qty = pending.get(sym, 0.0)
            if not math.isfinite(pending_qty):
                raise ValueError(f"non-finite pending external hedge for {sym}: {pending_qty!r}")
            if marks is not None and sym not in marks:
                raise ValueError(f"missing mark price for {sym}")
            px = 1.0 if marks is None else marks[sym]

            confirmed_residual = raw_inv - self._confirmed_external_position(sym)
            projected_residual = confirmed_residual - pending_qty
            if (confirmed_residual > 0.0) != (projected_residual > 0.0):
                continue
            excess_units = min(abs(confirmed_residual), abs(projected_residual)) - band
            if excess_units <= 1e-12:
                continue

            excess_usd = excess_units * px
            if not math.isfinite(excess_usd):
                raise ValueError(f"non-finite USD hedge exposure for {sym}")
            total_excess_usd += excess_usd
            # Clients net long (>0) -> house net short -> BUY externally; clients net short (<0) -> SELL externally
            side = "buy" if confirmed_residual > 0.0 else "sell"

            need_usd = min(excess_usd, remaining_global_cap)
            for v in healthy_venues:
                if need_usd <= 1e-12:
                    break
                avail = remaining_venue_cap.get(v.venue, 0.0)
                if avail <= 1e-12:
                    continue
                alloc_usd = min(need_usd, avail)
                orders.append(
                    HedgeOrder(
                        venue=v.venue,
                        symbol=sym,
                        side=side,
                        qty=alloc_usd / px if marks is not None else None,
                        notional_usd=alloc_usd,
                        reduce_only=False,
                        reason=f"house_band_breach_{side}",
                    )
                )
                remaining_venue_cap[v.venue] = avail - alloc_usd
                remaining_global_cap -= alloc_usd
                need_usd -= alloc_usd
                total_planned_usd += alloc_usd

        hedge_gap = max(0.0, total_excess_usd - total_planned_usd)
        plan = HedgePlan(
            orders=tuple(orders),
            excess_notional_usd=total_excess_usd,
            planned_notional_usd=total_planned_usd,
            hedge_gap_usd=hedge_gap,
            breached=total_excess_usd > 0.0,
            skipped_venues=tuple(skipped),
        )

        # Update read-only telemetry cache
        self._net_client_inventory = dict(inv_map)
        self._inventory_source = source
        self._hedge_marks = marks
        self._last_hedge_plan = plan
        return plan

    # ---- read-only telemetry updates & snapshot
    def set_health_state(self, health: vs.VenueHealth) -> None:
        self._health_state = health

    def record_external_hedge(self, venue: str, symbol: str, signed_position: float) -> None:
        """Apply a confirmed fill delta in the same units as client inventory."""
        bucket = self._external_hedges.setdefault(str(venue), {})
        position = bucket.get(str(symbol), 0.0) + float(signed_position)
        if not math.isfinite(position):
            raise ValueError(f"non-finite external hedge position for {symbol}: {position!r}")
        bucket[str(symbol)] = position

    def _confirmed_external_position(self, symbol: str) -> float:
        return sum(positions.get(symbol, 0.0) for positions in self._external_hedges.values())

    def record_fill(
        self,
        side: str,
        fill_px: float,
        qty: float,
        ref_mid: float,
        *,
        fee_bp: float = 0.0,
        symbol: Optional[str] = None,
    ) -> float:
        """Update realized maker spread capture telemetry from a confirmed fill of APEX's OWN MM account (and APEX's own
        position per symbol, the hedge-plan input since W62 A10b); returns fill capture in bp."""
        s = side.lower()
        if s not in ("buy", "sell"):
            raise ValueError(f"invalid fill side {side!r}")
        notional = abs(float(qty)) * float(fill_px)
        if math.isfinite(notional) and notional > 0.0:
            sym = str(symbol) if symbol is not None else self.symbol
            sign = 1.0 if s == "buy" else -1.0
            self._own_inventory_units[sym] = self._own_inventory_units.get(sym, 0.0) + sign * abs(float(qty))
            self._own_inventory_usd[sym] = self._own_inventory_usd.get(sym, 0.0) + sign * notional
        if notional <= 0.0 or ref_mid <= 0.0:
            return 0.0
        gross_bp = ((ref_mid - fill_px) / ref_mid * 1e4) if s == "buy" else ((fill_px - ref_mid) / ref_mid * 1e4)
        net_bp = gross_bp - float(fee_bp)
        self._fills_count += 1
        self._captured_bp_notional_sum += net_bp * notional
        self._captured_notional_sum += notional
        self._fee_income_usd += notional * net_bp * 1e-4
        return net_bp

    def desk_snapshot(self, adapter: Optional[IntafacedVenueAdapter] = None) -> Dict[str, Any]:
        """Read-only telemetry dict compatible with APEX Terminal's `Treasury › Intafaced desk`."""
        health = adapter.health() if adapter is not None else self._health_state
        order_path = adapter.order_path if adapter is not None else self.order_path

        # Net house exposure per market = -net_client_inventory + sum(external_hedges)
        markets = set(self._net_client_inventory.keys())
        for vmap in self._external_hedges.values():
            markets.update(vmap.keys())

        net_by_market: Dict[str, float] = {}
        gross_exposure_usd = 0.0
        for sym in sorted(markets):
            house_inv = -self._net_client_inventory.get(sym, 0.0)
            residual = house_inv + self._confirmed_external_position(sym)
            net_by_market[sym] = round(residual, 8)
            if residual != 0.0:
                px = 1.0 if self._hedge_marks is None else self._hedge_marks.get(sym, math.nan)
                gross_exposure_usd += abs(residual) * px

        net_exposure = round(sum(net_by_market.values()), 8)
        hedge_gap = round(self._last_hedge_plan.hedge_gap_usd, 8) if self._last_hedge_plan is not None else 0.0
        spread_capture_bp = (
            round(self._captured_bp_notional_sum / self._captured_notional_sum, 4)
            if self._captured_notional_sum > 0.0
            else 0.0
        )

        if self._last_quote is not None:
            quotes_dict: Dict[str, Any] = {
                "bid": self._last_quote.bid,
                "ask": self._last_quote.ask,
                "reservation": self._last_quote.reservation,
                "half_spread": self._last_quote.half_spread,
                "mid": self._last_quote.mid,
                "external_mid": self._last_quote.external_mid,
                "reason": self._last_quote.reason,
            }
            toxic_halted = bool(self._last_quote.toxic_halted)
        else:
            quotes_dict = {
                "bid": None,
                "ask": None,
                "reservation": None,
                "half_spread": None,
                "mid": None,
                "external_mid": None,
                "reason": "no_quotes_computed",
            }
            toxic_halted = False

        guard = check_insurance_guardrail(
            insurance_fund_usd=self.insurance_fund_usd,
            net_exposure_usd=gross_exposure_usd,
            hedge_gap_usd=hedge_gap,
        )

        snap = {
            "venue": INTAFACED_VENUE_NAME,
            "order_path": order_path,
            "symbol": self.symbol,
            "net_exposure": net_exposure,
            "net_exposure_by_market": net_by_market,
            "net_client_inventory": dict(self._net_client_inventory),
            "inventory_source": self._inventory_source,
            "own_inventory_units": dict(self._own_inventory_units),
            "external_hedges": copy.deepcopy(self._external_hedges),
            "quotes": quotes_dict,
            "hedge_gap": hedge_gap,
            "spread_capture_bp": spread_capture_bp,
            "toxic_halted": toxic_halted,
            "health_state": health.value,
            "insurance_fund_usd": round(self.insurance_fund_usd, 2),
            "insurance_guardrail": {
                "status": guard.status,
                "coverage_ratio": None if math.isinf(guard.coverage_ratio) else round(guard.coverage_ratio, 4),
                "stressed_loss_usd": round(guard.stressed_loss_usd, 2),
                "reasons": list(guard.reasons),
            },
            "fee_income_usd": round(self._fee_income_usd, 4),
            "fills_count": self._fills_count,
            "read_only": True,
        }
        return copy.deepcopy(snap)


# ================================================================================================
# Wave 41-E (pure Lane A): locked 2026-11-23 spec, 14-venue hedge routing descriptor, R1 state loader
# ================================================================================================
# Everything below is OFFLINE / PAPER_SHADOW_ONLY. Nothing here places, cancels or signs an order, and nothing here
# reads a secret. Three-plane isolation (AGENTS.md): APEX's unified-mode MM account is a different plane from
# Intafaced's standard-mode builder-fee address; APEX never reads customer orders and never holds customer funds.
PAPER_SHADOW_ONLY: bool = True
LIVE_ORDER_CAPABLE: bool = False
EXECUTION_MODE_PAPER_SHADOW: str = "PAPER_SHADOW_ONLY"

LOCKED_SPEC_SCHEMA: str = "apex.intafaced_locked_spec.v1"
HEDGE_ROUTING_SCHEMA: str = "apex.intafaced_14venue_hedge_routing.v1"

APEX_PLANE_MODE: str = "unified"
BUILDER_PLANE_MODE: str = "standard"

_D = Decimal


def _wire_decimal(value: Decimal) -> str:
    """Exact, float-free wire form of a Decimal (no exponent, no trailing zeros)."""
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"cannot wire non-finite or non-Decimal value {value!r}")
    if value == 0:
        return "0"
    return format(value.normalize(), "f")


def _canonical_json_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ------------------------------------------------------------------------------------------------ locked spec
#: Canonical, immutable 2026-11-23 Intafaced commercial + risk constants (AGENTS.md "Locked 2026-11-23 split & launch
#: facts"). Exact `Decimal` fractions; use `intafaced_locked_spec_wire()` for the float-free JSON form.
INTAFACED_LOCKED_SPEC: Mapping[str, Any] = MappingProxyType({
    "locked_on": "2026-11-23",
    "perp_builder_fee_frac": _D("0.00025"),            # 0.025 % on perps
    "perp_builder_fee_bp": _D("2.5"),
    "all_in_taker_frac": _D("0.00070"),                # 0.070 % all-in perp taker
    "all_in_taker_bp": _D("7.0"),
    "venue_taker_component_bp": _D("4.5"),             # all-in minus builder fee (Hyperliquid base-tier taker)
    "spot_builder_fee_frac": _D("0.0010"),             # 0.10 % on spot
    "spot_builder_fee_bp": _D("10"),
    "default_slippage_frac": _D("0.02"),               # 2 % default slippage
    "stop_loss_slippage_frac": _D("0.10"),             # 10 % slippage for SL / reduce-only
    "stop_loss_reduce_only": True,
    "one_click_cap_usd": _D("10000"),                  # $10,000 default one-click cap
    "margin_warning_frac": _D("0.80"),                 # 80 % margin warning
    "transfer_card_fx_markup_frac": _D("0"),           # 0 % transfer / card FX markup
    "referral_share_frac": MappingProxyType({"tier_1": _D("0.20"), "tier_2": _D("0.10")}),
    "referral_lifetime_volume_capped": True,
    "copy_trading_v1_scope": "TRADING_FEE_SHARE_ONLY",
    "apex_account_mode": APEX_PLANE_MODE,              # APEX MM account: unified
    "builder_address_mode": BUILDER_PLANE_MODE,        # Intafaced builder-fee address: standard
    "builder_fee_accrues_to_apex": False,
    "apex_reads_customer_orders": False,
    "apex_holds_customer_funds": False,
})


def _validate_locked_spec(spec: Mapping[str, Any]) -> None:
    """Import-time self-consistency check so the constants cannot silently drift apart."""
    bp = _D("10000")
    if spec["perp_builder_fee_frac"] * bp != spec["perp_builder_fee_bp"]:
        raise RuntimeError("locked spec drift: perp builder fee frac/bp mismatch")
    if spec["all_in_taker_frac"] * bp != spec["all_in_taker_bp"]:
        raise RuntimeError("locked spec drift: all-in taker frac/bp mismatch")
    if spec["spot_builder_fee_frac"] * bp != spec["spot_builder_fee_bp"]:
        raise RuntimeError("locked spec drift: spot builder fee frac/bp mismatch")
    if spec["perp_builder_fee_bp"] + spec["venue_taker_component_bp"] != spec["all_in_taker_bp"]:
        raise RuntimeError("locked spec drift: builder + venue taker component != all-in taker")
    if spec["builder_fee_accrues_to_apex"] or spec["apex_reads_customer_orders"] or spec["apex_holds_customer_funds"]:
        raise RuntimeError("locked spec drift: three-plane isolation flags must all be False")


_validate_locked_spec(INTAFACED_LOCKED_SPEC)


def _wire_any(value: Any) -> Any:
    if isinstance(value, Decimal):
        return _wire_decimal(value)
    if isinstance(value, Mapping):
        return {str(k): _wire_any(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_wire_any(v) for v in value]
    if isinstance(value, float):
        raise TypeError("floats are not allowed on the locked-spec wire")
    return value


def intafaced_locked_spec_wire() -> Dict[str, Any]:
    """Float-free JSON form of `INTAFACED_LOCKED_SPEC` (every number is an exact decimal string)."""
    out = _wire_any(INTAFACED_LOCKED_SPEC)
    out["schema"] = LOCKED_SPEC_SCHEMA
    return out


INTAFACED_LOCKED_SPEC_SHA256: str = _canonical_json_sha256(intafaced_locked_spec_wire())


# ------------------------------------------------------------------------------------------------ 14-venue hedge routing
ROUTE_STATUS_ACTIVE = "ACTIVE"
ROUTE_STATUS_PERMANENTLY_BLOCKED = "PERMANENTLY_BLOCKED"
ROUTE_STATUS_DEMO_ONLY = "DEMO_ONLY"
ROUTE_STATUS_UNKNOWN = "UNKNOWN_VENUE"
ROUTE_STATUS_SELF = "SELF_VENUE"

ROLE_PRIMARY_PERP_HEDGE = "PRIMARY_PERP_HEDGE"
ROLE_SECONDARY_PERP_HEDGE = "SECONDARY_PERP_HEDGE"
ROLE_NOT_A_DELTA_HEDGE = "NOT_A_DELTA_HEDGE_VENUE"
ROLE_BLOCKED_GUARD = "BLOCKED_GUARD"

#: The five venues the cross-venue delta-hedge router may split a house-MM hedge across (dry-run planning only).
HEDGE_CANDIDATE_VENUE_IDS: Tuple[str, ...] = (
    "hyperliquid",
    "bybit_v5",
    "okx_v5",
    "binance_usdm",
    "coinbase_adv",
)

# (venue_id, display, tier, route_status, hedge_role, note)
_ROUTE_ROWS: Tuple[Tuple[str, str, Optional[int], str, str, str], ...] = (
    ("evm_flash_mev", "EVM atomic flash MEV", 1, ROUTE_STATUS_ACTIVE, ROLE_NOT_A_DELTA_HEDGE,
     "atomic zero-collateral route; holds no standing delta to hedge against"),
    ("solana_jito_kamino", "Solana atomic (Jito, Kamino)", 1, ROUTE_STATUS_ACTIVE, ROLE_NOT_A_DELTA_HEDGE,
     "atomic zero-collateral route; holds no standing delta to hedge against"),
    ("sui_atomic_ptb", "Sui atomic PTB", 1, ROUTE_STATUS_ACTIVE, ROLE_NOT_A_DELTA_HEDGE,
     "atomic zero-collateral route; holds no standing delta to hedge against"),
    ("hyperevm_atomic", "HyperEVM atomic", 1, ROUTE_STATUS_ACTIVE, ROLE_NOT_A_DELTA_HEDGE,
     "atomic zero-collateral route; holds no standing delta to hedge against"),
    ("hyperliquid", "Hyperliquid", 2, ROUTE_STATUS_ACTIVE, ROLE_PRIMARY_PERP_HEDGE,
     "unified-mode perps; the only venue on the Lane B live path"),
    ("bybit_v5", "Bybit V5", 2, ROUTE_STATUS_ACTIVE, ROLE_PRIMARY_PERP_HEDGE, "USDT perps, own margin pool"),
    ("okx_v5", "OKX V5", 2, ROUTE_STATUS_ACTIVE, ROLE_PRIMARY_PERP_HEDGE, "USDT swaps, own margin pool"),
    ("binance_usdm", "Binance USD-M", 2, ROUTE_STATUS_ACTIVE, ROLE_PRIMARY_PERP_HEDGE, "USDT perps, own margin pool"),
    ("coinbase_adv", "Coinbase Advanced / International", 2, ROUTE_STATUS_ACTIVE, ROLE_PRIMARY_PERP_HEDGE,
     "International perps; spot leg is a higher-fee fallback"),
    ("deribit", "Deribit", 3, ROUTE_STATUS_ACTIVE, ROLE_SECONDARY_PERP_HEDGE,
     "BTC/ETH perps only; offshore counterparty cap applies"),
    ("ibkr", "Interactive Brokers", 3, ROUTE_STATUS_ACTIVE, ROLE_NOT_A_DELTA_HEDGE, "macro ETFs and CME micro futures"),
    ("upbit", "Upbit", 3, ROUTE_STATUS_ACTIVE, ROLE_NOT_A_DELTA_HEDGE, "KRW spot, regional premium only"),
    ("polymarket_kalshi", "Polymarket / Kalshi", 3, ROUTE_STATUS_ACTIVE, ROLE_NOT_A_DELTA_HEDGE, "prediction markets"),
    ("defi_yield_rails", "DeFi yield rails", 3, ROUTE_STATUS_ACTIVE, ROLE_NOT_A_DELTA_HEDGE, "yield, not a delta hedge"),
    ("drift", "Drift Protocol", None, ROUTE_STATUS_PERMANENTLY_BLOCKED, ROLE_BLOCKED_GUARD,
     "owner hard line: refused on every route, lender, protocol, instrument and allocation"),
    ("icmarkets_mt5", "IC Markets (MT5)", None, ROUTE_STATUS_DEMO_ONLY, ROLE_BLOCKED_GUARD,
     "tester/demo only; a live MT5 ticket or allocation is refused"),
)

_VENUE_ALIASES: Mapping[str, str] = MappingProxyType({
    "hyperliquid": "hyperliquid", "hl": "hyperliquid", "hyperliquid_perp": "hyperliquid",
    "bybit": "bybit_v5", "bybit_v5": "bybit_v5",
    "okx": "okx_v5", "okx_v5": "okx_v5", "okex": "okx_v5",
    "binance": "binance_usdm", "binance_usdm": "binance_usdm", "binance_futures": "binance_usdm",
    "coinbase": "coinbase_adv", "coinbase_adv": "coinbase_adv", "coinbase_intl": "coinbase_adv",
    "coinbase_international": "coinbase_adv", "coinbase_advanced": "coinbase_adv",
    "deribit": "deribit", "ibkr": "ibkr", "upbit": "upbit",
    "polymarket": "polymarket_kalshi", "kalshi": "polymarket_kalshi", "polymarket_kalshi": "polymarket_kalshi",
    "defi_yield_rails": "defi_yield_rails",
    "evm_flash_mev": "evm_flash_mev", "solana_jito_kamino": "solana_jito_kamino",
    "sui_atomic_ptb": "sui_atomic_ptb", "hyperevm_atomic": "hyperevm_atomic",
})

_DRIFT_TOKENS: Tuple[str, ...] = ("drift",)
_MT5_TOKENS: Tuple[str, ...] = ("mt5", "metatrader", "icmarkets", "ic_markets", "icmarket")


class HedgeRouteRefused(ValueError):
    """Raised when a hedge route names a venue that is blocked, demo-only, unknown or the house venue itself."""


def _norm_venue_token(venue: Any) -> str:
    if not isinstance(venue, str) or not venue.strip():
        raise HedgeRouteRefused(f"venue must be a non-empty string, got {venue!r}")
    out = re.sub(r"[^a-z0-9]+", "_", venue.strip().lower()).strip("_")
    if not out:
        raise HedgeRouteRefused(f"venue must contain letters or digits, got {venue!r}")
    return out


def resolve_hedge_route(venue: Any) -> Dict[str, Any]:
    """Classify one venue name for hedge routing. Never raises for a well-formed string; unknown venues fail closed.

    Drift is `PERMANENTLY_BLOCKED` however it is spelled (`drift`, `Drift Protocol`, `DRIFT-PERP`, a Drift-routed leg);
    MetaTrader / IC Markets spellings are `DEMO_ONLY`. Unknown venues and the house venue are not hedge routes.
    """
    tok = _norm_venue_token(venue)
    if any(t in tok for t in _DRIFT_TOKENS):
        return {"venue_id": "drift", "input": tok, "status": ROUTE_STATUS_PERMANENTLY_BLOCKED, "hedge_allowed": False,
                "reason": "DRIFT_PERMANENTLY_BLOCKED_OWNER_HARD_LINE"}
    if any(t in tok for t in _MT5_TOKENS):
        return {"venue_id": "icmarkets_mt5", "input": tok, "status": ROUTE_STATUS_DEMO_ONLY, "hedge_allowed": False,
                "reason": "MT5_DEMO_ONLY_NO_LIVE_HEDGE"}
    if tok == INTAFACED_VENUE_NAME:
        return {"venue_id": INTAFACED_VENUE_NAME, "input": tok, "status": ROUTE_STATUS_SELF, "hedge_allowed": False,
                "reason": "SELF_VENUE_NOT_A_HEDGE_ROUTE"}
    vid = _VENUE_ALIASES[tok] if tok in _VENUE_ALIASES else None
    if vid is None:
        return {"venue_id": tok, "input": tok, "status": ROUTE_STATUS_UNKNOWN, "hedge_allowed": False,
                "reason": "UNKNOWN_VENUE_FAIL_CLOSED"}
    role = next(r[4] for r in _ROUTE_ROWS if r[0] == vid)
    allowed = vid in HEDGE_CANDIDATE_VENUE_IDS
    return {"venue_id": vid, "input": tok, "status": ROUTE_STATUS_ACTIVE, "hedge_allowed": allowed,
            "reason": "HEDGE_CANDIDATE" if allowed else f"ROLE_{role}"}


def assert_hedge_route_allowed(venue: Any) -> str:
    """Return the canonical venue id of an allowed hedge candidate, else raise `HedgeRouteRefused`."""
    res = resolve_hedge_route(venue)
    if not res["hedge_allowed"]:
        raise HedgeRouteRefused(f"hedge route refused: {res['venue_id']} ({res['status']}: {res['reason']})")
    return str(res["venue_id"])


def build_hedge_routing_descriptor() -> Dict[str, Any]:
    """14 active venues + 2 guards, as a float-free, sealed descriptor of where a house-MM hedge may go."""
    rows: List[Dict[str, Any]] = []
    for vid, label, tier, status, role, note in _ROUTE_ROWS:
        rows.append({
            "venue_id": vid,
            "display_name": label,
            "tier": tier,
            "route_status": status,
            "hedge_role": role,
            "hedge_candidate": vid in HEDGE_CANDIDATE_VENUE_IDS,
            "live_order_capable": False,
            "account_plane": "APEX_PROPRIETARY" if status == ROUTE_STATUS_ACTIVE else "NONE",
            "margin_ceiling_frac": _wire_decimal(INTAFACED_LOCKED_SPEC["margin_warning_frac"])
            if vid in HEDGE_CANDIDATE_VENUE_IDS else None,
            "note": note,
        })
    active = [r for r in rows if r["route_status"] == ROUTE_STATUS_ACTIVE]
    doc: Dict[str, Any] = {
        "schema": HEDGE_ROUTING_SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "execution_mode": EXECUTION_MODE_PAPER_SHADOW,
        "active_venue_count": len(active),
        "guard_count": len(rows) - len(active),
        "hedge_candidate_venue_ids": list(HEDGE_CANDIDATE_VENUE_IDS),
        "drift_status": ROUTE_STATUS_PERMANENTLY_BLOCKED,
        "mt5_status": ROUTE_STATUS_DEMO_ONLY,
        "venues": rows,
    }
    doc["routing_sha256"] = _canonical_json_sha256(doc)
    return doc


HEDGE_ROUTING_SHA256: str = build_hedge_routing_descriptor()["routing_sha256"]


# ------------------------------------------------------------------------------------------------ R1 state loader
STATE_DIR_ENV = "APEX_STATE_DIR"
R1_RATE_MAP_FILENAME = "usd_rate_map.json"
R1_RATE_MAP_SCHEMA = "apex.usd_rate_map.v1"
_FORBIDDEN_STATE_PARTS = frozenset({"mainnet", "testnet", ".git"})
_MAX_STATE_JSON_BYTES = 8 * 1024 * 1024

R1_STATUS_LOADED = "LOADED"
R1_STATUS_ABSENT = "ABSENT"
R1_STATUS_NO_STATE_DIR = "STATE_DIR_NOT_FOUND"
R1_STATUS_INVALID_JSON = "INVALID_JSON"
R1_STATUS_INVALID_SCHEMA = "INVALID_SCHEMA"
R1_STATUS_SHA_MISMATCH = "SNAPSHOT_SHA256_MISMATCH"


def _main_checkout_of(root: Path) -> Optional[Path]:
    """When `root` is a git worktree, `.git` is a file naming `<main>/.git/worktrees/<name>`; return `<main>`."""
    marker = root / ".git"
    try:
        if marker.is_file():
            text = marker.read_text(encoding="utf-8", errors="replace").strip()
            if text.lower().startswith("gitdir:"):
                gitdir = Path(text.split(":", 1)[1].strip())
                if gitdir.parent.name == "worktrees":
                    return gitdir.parent.parent.parent
    except OSError:
        return None
    return None


def discover_state_dir(explicit: Optional[Union[str, Path]] = None) -> Optional[Path]:
    """Find the read-only state directory.

    Order: explicit argument (no fallback if it is not a directory) -> `APEX_STATE_DIR` -> `<repo>/state` ->
    `<main checkout>/state` (resolved through the worktree's `.git` pointer file). Returns None when nothing exists.
    """
    if explicit is not None:
        p = Path(explicit)
        return p if p.is_dir() else None
    candidates: List[Path] = []
    env = os.environ[STATE_DIR_ENV] if STATE_DIR_ENV in os.environ else ""
    if env.strip():
        candidates.append(Path(env.strip()))
    root = Path(__file__).resolve().parent.parent.parent
    candidates.append(root / "state")
    main = _main_checkout_of(root)
    if main is not None:
        candidates.append(main / "state")
    for cand in candidates:
        try:
            if cand.is_dir():
                return cand
        except OSError:
            continue
    return None


def _strict_json_loads(text: str) -> Any:
    def _no_dupes(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for key, val in pairs:
            if key in out:
                raise ValueError(f"duplicate key {key!r}")
            out[key] = val
        return out

    def _no_constants(name: str) -> Any:
        raise ValueError(f"non-finite JSON constant {name}")

    return json.loads(text, object_pairs_hook=_no_dupes, parse_constant=_no_constants)


def load_r1_usd_rate_map(state_dir: Optional[Union[str, Path]] = None) -> Tuple[Optional[Dict[str, Any]], str]:
    """Read `state/usd_rate_map.json` strictly and read-only; return `(document_or_None, status)`.

    Fail-closed: NaN/Infinity, duplicate keys, symlinks, files over 8 MiB, anything under `mainnet`/`testnet`/`.git`,
    a wrong schema, or a `snapshot_sha256` that does not match the body all return `(None, <reason>)`.
    """
    base = discover_state_dir(state_dir)
    if base is None:
        return None, R1_STATUS_NO_STATE_DIR
    path = base / R1_RATE_MAP_FILENAME
    try:
        if any(part in _FORBIDDEN_STATE_PARTS for part in path.parts):
            return None, R1_STATUS_NO_STATE_DIR
        if path.is_symlink() or not path.is_file():
            return None, R1_STATUS_ABSENT
        if path.stat().st_size > _MAX_STATE_JSON_BYTES:
            return None, R1_STATUS_INVALID_JSON
        doc = _strict_json_loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return None, R1_STATUS_INVALID_JSON
    if not isinstance(doc, dict) or doc.get("schema") != R1_RATE_MAP_SCHEMA:
        return None, R1_STATUS_INVALID_SCHEMA
    if not isinstance(doc.get("borrow_ladder"), list) or not isinstance(doc.get("lend_carry_ladder"), list):
        return None, R1_STATUS_INVALID_SCHEMA
    if not _verify_r1_snapshot(doc):
        return None, R1_STATUS_SHA_MISMATCH
    return doc, R1_STATUS_LOADED


# ------------------------------------------------------------------------------------------------ Wave 49: Three-Plane Isolation Verifier
# W65 R-101: v2 reports a PASS / FAIL / NOT_CHECKED status per check and per plane. The audit can only check what it is
# handed (declared modes, the locked spec, whether identifiers are real and distinct); it cannot read Hyperliquid's entity
# links (userRole / subAccounts / extraAgents / approvedBuilders), customer order reads or fund custody, so those stay
# NOT_CHECKED and `three_plane_isolated` stays False. An absence of violations is never reported as isolation.
THREE_PLANE_AUDIT_SCHEMA = "apex.intafaced_three_plane_audit.v2"
CHECK_PASS = "PASS"
CHECK_FAIL = "FAIL"
CHECK_NOT_CHECKED = "NOT_CHECKED"
ISOLATION_STATUS_ISOLATED = "ISOLATED"
ISOLATION_STATUS_NOT_CHECKED = "NOT_CHECKED"
ISOLATION_STATUS_BREACH = "BREACH"
_EVM_ADDRESS_RE = re.compile(r"(?:0x)?[0-9a-f]{40}")


def _plane_norm(identifier: Optional[str]) -> Optional[str]:
    """Lower-case, stripped identifier; a 40-hex EVM address loses its optional `0x` so `0xAB..` and `ab..` collide."""
    if identifier is None:
        return None
    norm = str(identifier).strip().lower()
    if not norm:
        return None
    if _EVM_ADDRESS_RE.fullmatch(norm) and norm.startswith("0x"):
        norm = norm[2:]
    return norm


def _plane_fingerprint(identifier: Optional[str]) -> Optional[str]:
    """Return a 16-hex SHA-256 fingerprint of a plane identifier without echoing any raw address or secret."""
    norm = _plane_norm(identifier)
    if norm is None:
        return None
    return hashlib.sha256(f"apex-plane-v1:{norm}".encode("utf-8")).hexdigest()[:16]


def _plane_status(checks: Mapping[str, str]) -> str:
    """FAIL if any check failed, PASS only if every check passed, else NOT_CHECKED."""
    values = list(checks.values())
    if CHECK_FAIL in values:
        return CHECK_FAIL
    if values and all(v == CHECK_PASS for v in values):
        return CHECK_PASS
    return CHECK_NOT_CHECKED


def _isolation_status(plane_checks: Mapping[str, Mapping[str, Any]], violations: Sequence[str]) -> str:
    """BREACH on any violation or failed plane; ISOLATED only when every plane PASSED; NOT_CHECKED otherwise."""
    statuses = [p.get("status") for p in plane_checks.values() if isinstance(p, Mapping)]
    if violations or CHECK_FAIL in statuses:
        return ISOLATION_STATUS_BREACH
    if len(statuses) == 3 and all(s == CHECK_PASS for s in statuses):
        return ISOLATION_STATUS_ISOLATED
    return ISOLATION_STATUS_NOT_CHECKED


def _to_exact_decimal(value: Any) -> Optional[Decimal]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, (int, str)):
        try:
            d = Decimal(str(value).strip())
            return d if d.is_finite() else None
        except Exception:
            return None
    return None


def audit_three_plane_isolation(
    *,
    apex_account_mode: str = "unified",
    builder_address_mode: str = "standard",
    apex_plane_id: Optional[str] = "apex-unified-prop-plane",
    builder_plane_id: Optional[str] = "intafaced-standard-builder-plane",
    customer_plane_id: Optional[str] = "intafaced-turnkey-self-custody-plane",
    builder_fee_accrues_to_apex: bool = False,
    apex_reads_customer_orders: bool = False,
    apex_holds_customer_funds: bool = False,
    customer_custody_model: str = "turnkey_self_custody",
    risk_limits_source: str = "trader_questionnaire",
    sanctions_list_count: int = 4,
    spec_overrides: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Mechanical fail-closed audit of APEX <-> Intafaced Three-Plane Isolation & Locked 2026-11-23 Split.

    Returns a float-free, address-free dictionary sealed with canonical ``audit_sha256``.
    Any breach of plane separation, customer-order/fund access, unified-vs-standard mode isolation,
    or drift from ``INTAFACED_LOCKED_SPEC`` records explicit violation codes and ``isolation_status = "BREACH"``.

    W65 R-101: the audit never certifies isolation from an absence of findings. ``plane_checks`` gives every check a
    PASS / FAIL / NOT_CHECKED status; caller declarations ("APEX does not read customer orders") and Hyperliquid entity
    linkage are NOT_CHECKED, so with no violations the result is ``isolation_status = "NOT_CHECKED"`` and
    ``ok = three_plane_isolated = False``. ``no_violations_found`` carries the plain lint result.
    """
    violations: List[str] = []

    if str(apex_account_mode).strip().lower() != INTAFACED_LOCKED_SPEC["apex_account_mode"]:
        violations.append(f"APEX_ACCOUNT_MODE_MISMATCH:{apex_account_mode}")
    if str(builder_address_mode).strip().lower() != INTAFACED_LOCKED_SPEC["builder_address_mode"]:
        violations.append(f"BUILDER_ADDRESS_MODE_MISMATCH:{builder_address_mode}")
    if builder_fee_accrues_to_apex is not False:
        violations.append("BUILDER_FEE_MUST_NOT_ACCRUE_TO_APEX")
    if apex_reads_customer_orders is not False:
        violations.append("APEX_MUST_NEVER_READ_CUSTOMER_ORDERS")
    if apex_holds_customer_funds is not False:
        violations.append("APEX_MUST_NEVER_HOLD_CUSTOMER_FUNDS")
    if str(customer_custody_model).strip().lower() != "turnkey_self_custody":
        violations.append(f"CUSTOMER_CUSTODY_MODEL_DRIFT:{customer_custody_model}")
    if str(risk_limits_source).strip().lower() != "trader_questionnaire":
        violations.append(f"RISK_LIMITS_SOURCE_FORBIDDEN:{risk_limits_source}")
    if type(sanctions_list_count) is not int or sanctions_list_count != 4:
        violations.append("OPENSANCTIONS_LIST_COUNT_MUST_BE_4")

    p1 = _plane_fingerprint(apex_plane_id)
    p2 = _plane_fingerprint(builder_plane_id)
    p3 = _plane_fingerprint(customer_plane_id)
    collision = False
    if not p1 or not p2 or not p3:
        violations.append("MISSING_PLANE_IDENTIFIER")
    elif len({p1, p2, p3}) != 3:
        collision = True
        violations.append("PLANE_IDENTIFIER_COLLISION_ISOLATION_BREACH")

    def _identifier_check(fp: Optional[str], raw: Optional[str]) -> str:
        # PASS only for a real 40-hex address that collides with no other plane; a symbolic name proves nothing.
        if fp is None or collision:
            return CHECK_FAIL
        norm = _plane_norm(raw)
        return CHECK_PASS if norm is not None and _EVM_ADDRESS_RE.fullmatch(norm) else CHECK_NOT_CHECKED

    def _declared(breach_declared: bool) -> str:
        # A caller's "no" is a declaration, not evidence: FAIL when a breach is declared, else NOT_CHECKED.
        return CHECK_FAIL if breach_declared else CHECK_NOT_CHECKED

    # Verify locked 2026-11-23 economic & risk parameters with exact Decimal arithmetic
    ov = dict(spec_overrides or {})
    decimal_checks = (
        ("perp_builder_fee_frac", INTAFACED_LOCKED_SPEC["perp_builder_fee_frac"]),
        ("all_in_taker_frac", INTAFACED_LOCKED_SPEC["all_in_taker_frac"]),
        ("spot_builder_fee_frac", INTAFACED_LOCKED_SPEC["spot_builder_fee_frac"]),
        ("default_slippage_frac", INTAFACED_LOCKED_SPEC["default_slippage_frac"]),
        ("stop_loss_slippage_frac", INTAFACED_LOCKED_SPEC["stop_loss_slippage_frac"]),
        ("one_click_cap_usd", INTAFACED_LOCKED_SPEC["one_click_cap_usd"]),
        ("margin_warning_frac", INTAFACED_LOCKED_SPEC["margin_warning_frac"]),
        ("transfer_card_fx_markup_frac", INTAFACED_LOCKED_SPEC["transfer_card_fx_markup_frac"]),
    )
    checked_decimals: Dict[str, str] = {}
    for key, expected in decimal_checks:
        raw = ov.get(key, expected)
        actual = _to_exact_decimal(raw)
        if actual is None or actual != expected:
            violations.append(f"LOCKED_SPEC_DRIFT:{key}")
            checked_decimals[key] = "INVALID"
        else:
            checked_decimals[key] = _wire_decimal(actual)

    ref_t1 = _to_exact_decimal(ov.get("referral_tier1_frac", INTAFACED_LOCKED_SPEC["referral_share_frac"]["tier_1"]))
    ref_t2 = _to_exact_decimal(ov.get("referral_tier2_frac", INTAFACED_LOCKED_SPEC["referral_share_frac"]["tier_2"]))
    if ref_t1 != INTAFACED_LOCKED_SPEC["referral_share_frac"]["tier_1"]:
        violations.append("LOCKED_SPEC_DRIFT:referral_tier1_frac")
    if ref_t2 != INTAFACED_LOCKED_SPEC["referral_share_frac"]["tier_2"]:
        violations.append("LOCKED_SPEC_DRIFT:referral_tier2_frac")
    if ov.get("referral_lifetime_volume_capped", True) is not True:
        violations.append("LOCKED_SPEC_DRIFT:referral_lifetime_volume_capped")
    if ov.get("stop_loss_reduce_only", True) is not True:
        violations.append("LOCKED_SPEC_DRIFT:stop_loss_reduce_only")
    if str(ov.get("copy_trading_v1_scope", INTAFACED_LOCKED_SPEC["copy_trading_v1_scope"])) != "TRADING_FEE_SHARE_ONLY":
        violations.append("LOCKED_SPEC_DRIFT:copy_trading_v1_scope")

    routing = build_hedge_routing_descriptor()
    if routing.get("drift_status") != ROUTE_STATUS_PERMANENTLY_BLOCKED:
        violations.append("DRIFT_NOT_PERMANENTLY_BLOCKED")
    if routing.get("mt5_status") != ROUTE_STATUS_DEMO_ONLY:
        violations.append("MT5_NOT_DEMO_ONLY")
    if PAPER_SHADOW_ONLY is not True or LIVE_ORDER_CAPABLE is not False:
        violations.append("ADAPTER_NOT_PAPER_SHADOW_ONLY")

    def _spec(*keys: str) -> str:
        # The locked-spec values ARE checked here (exact Decimal against INTAFACED_LOCKED_SPEC): PASS or FAIL.
        return CHECK_FAIL if any(f"LOCKED_SPEC_DRIFT:{k}" in violations for k in keys) else CHECK_PASS

    mode_apex = CHECK_FAIL if any(v.startswith("APEX_ACCOUNT_MODE_MISMATCH") for v in violations) else CHECK_NOT_CHECKED
    mode_builder = CHECK_FAIL if any(v.startswith("BUILDER_ADDRESS_MODE_MISMATCH") for v in violations) else CHECK_NOT_CHECKED
    p3_identifier = CHECK_FAIL if (p3 is None or collision) else CHECK_NOT_CHECKED  # one id cannot stand for every customer
    plane_checks: Dict[str, Dict[str, Any]] = {
        "plane_1_apex_proprietary": {
            "identifier_real_and_distinct": _identifier_check(p1, apex_plane_id),
            "account_mode_on_venue": mode_apex,                      # declared here; only a venue read can confirm
            "venue_entity_linkage": CHECK_NOT_CHECKED,               # userRole/subAccounts/extraAgents/approvedBuilders
            "customer_order_reads": _declared(apex_reads_customer_orders is not False),
            "customer_funds_custody": _declared(apex_holds_customer_funds is not False),
            "builder_fee_receipt": _declared(builder_fee_accrues_to_apex is not False),
        },
        "plane_2_intafaced_builder": {
            "identifier_real_and_distinct": _identifier_check(p2, builder_plane_id),
            "account_mode_on_venue": mode_builder,
            "venue_entity_linkage": CHECK_NOT_CHECKED,
            "locked_fee_spec": _spec("perp_builder_fee_frac", "all_in_taker_frac", "spot_builder_fee_frac",
                                     "copy_trading_v1_scope"),
        },
        "plane_3_customer_self_custody": {
            "identifier_real_and_distinct": p3_identifier,
            "custody_model": _declared(any(v.startswith("CUSTOMER_CUSTODY_MODEL_DRIFT") for v in violations)),
            "risk_limits_source": _declared(any(v.startswith("RISK_LIMITS_SOURCE_FORBIDDEN") for v in violations)),
            "sanctions_lists": _declared("OPENSANCTIONS_LIST_COUNT_MUST_BE_4" in violations),
            "locked_customer_spec": _spec("default_slippage_frac", "stop_loss_slippage_frac", "one_click_cap_usd",
                                          "margin_warning_frac", "transfer_card_fx_markup_frac", "referral_tier1_frac",
                                          "referral_tier2_frac", "referral_lifetime_volume_capped",
                                          "stop_loss_reduce_only"),
        },
    }
    for plane in plane_checks.values():
        plane["status"] = _plane_status(plane)
    isolation_status = _isolation_status(plane_checks, violations)

    doc: Dict[str, Any] = {
        "schema": THREE_PLANE_AUDIT_SCHEMA,
        "locked_on": INTAFACED_LOCKED_SPEC["locked_on"],
        # ok / three_plane_isolated are True only when every plane was actually verified (never from "no violations").
        "ok": isolation_status == ISOLATION_STATUS_ISOLATED,
        "three_plane_isolated": isolation_status == ISOLATION_STATUS_ISOLATED,
        "isolation_status": isolation_status,
        "no_violations_found": len(violations) == 0,
        "plane_checks": plane_checks,
        "linkage_evidence_source": "NONE: Hyperliquid entity links are read only by the Stage 2 C04 arm-time check",
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "planes": {
            "plane_1_apex_proprietary": {
                "account_mode": str(apex_account_mode).strip().lower(),
                "fingerprint16": p1,
                "reads_customer_orders": bool(apex_reads_customer_orders),
                "holds_customer_funds": bool(apex_holds_customer_funds),
                "receives_builder_fee": bool(builder_fee_accrues_to_apex),
            },
            "plane_2_intafaced_builder": {
                "account_mode": str(builder_address_mode).strip().lower(),
                "fingerprint16": p2,
                "perp_builder_fee_frac": checked_decimals["perp_builder_fee_frac"],
                "all_in_taker_frac": checked_decimals["all_in_taker_frac"],
                "spot_builder_fee_frac": checked_decimals["spot_builder_fee_frac"],
                "copy_trading_v1_scope": INTAFACED_LOCKED_SPEC["copy_trading_v1_scope"],
            },
            "plane_3_customer_self_custody": {
                "fingerprint16": p3,
                "custody_model": str(customer_custody_model).strip().lower(),
                "risk_limits_source": str(risk_limits_source).strip().lower(),
                "sanctions_list_count": sanctions_list_count if type(sanctions_list_count) is int else -1,
                "default_slippage_frac": checked_decimals["default_slippage_frac"],
                "stop_loss_slippage_frac": checked_decimals["stop_loss_slippage_frac"],
                "stop_loss_reduce_only": bool(ov.get("stop_loss_reduce_only", True)),
                "one_click_cap_usd": checked_decimals["one_click_cap_usd"],
                "margin_warning_frac": checked_decimals["margin_warning_frac"],
                "transfer_card_fx_markup_frac": checked_decimals["transfer_card_fx_markup_frac"],
                "referral_tier1_frac": _wire_decimal(ref_t1) if ref_t1 is not None else "INVALID",
                "referral_tier2_frac": _wire_decimal(ref_t2) if ref_t2 is not None else "INVALID",
                "referral_lifetime_volume_capped": bool(ov.get("referral_lifetime_volume_capped", True)),
            },
        },
        "routing_guards": {
            "hedge_routing_sha256": routing["routing_sha256"],
            "drift_status": routing["drift_status"],
            "mt5_status": routing["mt5_status"],
        },
        "violations": sorted(set(violations)),
    }
    doc["audit_sha256"] = _canonical_json_sha256(doc)
    return doc


def verify_three_plane_audit_certificate(doc: Mapping[str, Any]) -> Tuple[bool, str]:
    """Fail-closed SHA-256 and invariant verifier for an ``audit_three_plane_isolation`` certificate.

    ``(True, "ok")`` only when the seal holds, there are no violations, and every plane's checks all PASSED. A clean
    audit that could not verify a plane returns ``(False, "isolation_not_checked")``; a re-sealed document whose flags
    claim more than its per-check statuses support returns ``(False, "isolation_claim_unsupported")``.
    """
    if not isinstance(doc, Mapping) or doc.get("schema") != THREE_PLANE_AUDIT_SCHEMA:
        return False, "invalid_schema"
    digest = doc.get("audit_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return False, "invalid_digest"
    body = {k: v for k, v in doc.items() if k != "audit_sha256"}
    if _canonical_json_sha256(body) != digest:
        return False, "digest_mismatch"
    planes = doc.get("plane_checks")
    if not isinstance(planes, Mapping) or len(planes) != 3:
        return False, "invalid_schema"
    allowed = {CHECK_PASS, CHECK_FAIL, CHECK_NOT_CHECKED}
    for plane in planes.values():
        if not isinstance(plane, Mapping) or any(v not in allowed for v in plane.values()):
            return False, "invalid_schema"
        checks = {k: v for k, v in plane.items() if k != "status"}
        if plane.get("status") != _plane_status(checks):
            return False, "isolation_claim_unsupported"
    violations = doc.get("violations")
    derived = _isolation_status(planes, violations if isinstance(violations, list) else ["INVALID_VIOLATIONS"])
    isolated = derived == ISOLATION_STATUS_ISOLATED
    if (doc.get("isolation_status") != derived or doc.get("three_plane_isolated") is not isolated
            or doc.get("ok") is not isolated):
        return False, "isolation_claim_unsupported"
    if derived == ISOLATION_STATUS_BREACH:
        return False, "isolation_failed"
    if derived != ISOLATION_STATUS_ISOLATED:
        return False, "isolation_not_checked"
    return True, "ok"
