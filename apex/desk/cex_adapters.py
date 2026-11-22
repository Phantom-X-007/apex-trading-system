"""Multi-venue CEX OMS adapters, deterministic fake CEX transport, and desk router.

Why this module exists (Audit V02, V06, V09, V12; docs/pending/MULTI_VENUE_ADAPTERS_SPEC.md):
- Binance USD-M and OKX only deduplicate client order IDs against currently open orders (`open_only`),
  and Deribit carries no server-side label uniqueness (`none`). Resending an IOC order after a gateway
  timeout double-fills unless every order persists a pre-send intent to SentJournal and reconciles
  via lookup() before any retry.
- Every adapter is parameterized strictly by apex.venue_profiles.PROFILES[venue_name] (cloid alphabet,
  max length, uniqueness mode, contract unit, margin currency, taker/maker bps).
- Ships strictly paper_only=True by default (refuses any non-fake transport unless allow_live=True is
  explicitly passed). Contains ZERO HTTP/network libraries, ZERO live URLs, ZERO signing or key code.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_DOWN, ROUND_UP
import json
import re
import sys
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from .. import venue_profiles as vp
from . import venue_spine as vs


# ------------------------------------------------------------------------------------------------ Exceptions


class CexAdapterError(RuntimeError):
    """Base error for multi-venue CEX adapter and simulator operations."""


class PaperOnlyViolationError(PermissionError):
    """Raised when a non-fake transport is supplied while paper_only lock is active."""


class TransportTimeoutError(TimeoutError):
    """Raised by FakeCexTransport on simulated gateway timeouts (before or after accept)."""


class RateLimitError(CexAdapterError):
    """Raised when a venue rate-limit or credit-pool budget is breached."""

    def __init__(
        self,
        venue: str,
        status_code: int = 429,
        venue_code: str = "429",
        retry_after_ms: int = 1000,
        session_terminated: bool = False,
        detail: str = "",
    ):
        self.venue = venue
        self.status_code = int(status_code)
        self.venue_code = str(venue_code)
        self.retry_after_ms = int(retry_after_ms)
        self.session_terminated = bool(session_terminated)
        self.detail = detail or f"{venue}: rate limit exceeded (http={status_code}, code={venue_code})"
        super().__init__(self.detail)


# ------------------------------------------------------------------------------------------------ Exact boundary quantization


def quantize_step(value: Union[float, Decimal], step: float, mode: str = ROUND_DOWN) -> float:
    """Round value onto an exact venue tick/lot grid using Decimal (GROUND_TRUTH §0.2)."""
    if step <= 0:
        raise ValueError(f"step must be positive, got {step}")
    d_val = Decimal(str(value))
    d_step = Decimal(str(step))
    units = (d_val / d_step).to_integral_value(rounding=mode)
    return float(units * d_step)


# ------------------------------------------------------------------------------------------------ Rate-limit metering


@dataclass(frozen=True)
class RateLimitSpec:
    """Per-venue local rate-limit / credit-pool metering budget."""

    max_weight: int
    weight_window_ms: int
    max_orders: int
    order_window_ms: int
    credit_per_call: int = 1
    reserve_ratio: float = 0.20
    critical_codes: Tuple[str, ...] = ()
    default_venue_code: str = "429"
    terminates_session_on_exhaustion: bool = False


DEFAULT_RATE_LIMITS: Dict[str, RateLimitSpec] = {
    "binance": RateLimitSpec(
        max_weight=1200,
        weight_window_ms=60_000,
        max_orders=300,
        order_window_ms=10_000,
        credit_per_call=1,
        reserve_ratio=0.20,
        critical_codes=("418",),
        default_venue_code="429",
        terminates_session_on_exhaustion=False,
    ),
    "bybit": RateLimitSpec(
        max_weight=600,
        weight_window_ms=5_000,
        max_orders=10,
        order_window_ms=1_000,
        credit_per_call=1,
        reserve_ratio=0.20,
        critical_codes=("403", "10006"),
        default_venue_code="10006",
        terminates_session_on_exhaustion=False,
    ),
    "okx": RateLimitSpec(
        max_weight=60,
        weight_window_ms=2_000,
        max_orders=60,
        order_window_ms=2_000,
        credit_per_call=1,
        reserve_ratio=0.20,
        critical_codes=("50011",),
        default_venue_code="50011",
        terminates_session_on_exhaustion=False,
    ),
    "deribit": RateLimitSpec(
        max_weight=50_000,
        weight_window_ms=5_000,
        max_orders=20,
        order_window_ms=1_000,
        credit_per_call=500,
        reserve_ratio=0.20,
        critical_codes=("10028",),
        default_venue_code="10028",
        terminates_session_on_exhaustion=True,
    ),
}


class VenueRateLimiter:
    """Deterministic sliding-window weight/credit & order-count meter with reduction reserve."""

    def __init__(self, venue: str, spec: RateLimitSpec):
        self.venue = venue
        self.spec = spec
        self._weight_events: List[Tuple[int, int]] = []
        self._order_events: List[int] = []

    def _prune(self, now_ms: int) -> None:
        w_cut = now_ms - self.spec.weight_window_ms
        o_cut = now_ms - self.spec.order_window_ms
        if self._weight_events:
            self._weight_events = [(t, w) for t, w in self._weight_events if t > w_cut]
        if self._order_events:
            self._order_events = [t for t in self._order_events if t > o_cut]

    def utilization(self, now_ms: int) -> Dict[str, float]:
        self._prune(now_ms)
        used_w = sum(w for _, w in self._weight_events)
        used_o = len(self._order_events)
        return {
            "weight_used": float(used_w),
            "weight_max": float(self.spec.max_weight),
            "weight_ratio": (used_w / self.spec.max_weight) if self.spec.max_weight > 0 else 0.0,
            "orders_used": float(used_o),
            "orders_max": float(self.spec.max_orders),
            "orders_ratio": (used_o / self.spec.max_orders) if self.spec.max_orders > 0 else 0.0,
        }

    def check_and_consume(
        self,
        now_ms: int,
        is_order: bool = False,
        priority_exempt: bool = False,
        weight: Optional[int] = None,
    ) -> None:
        """Consume budget or raise RateLimitError.

        `priority_exempt=True` (reduce-only orders, cancels, lookups) may draw from the
        reserved safety headroom; opening orders throttle once non-reserved capacity is full.
        """
        self._prune(now_ms)
        cost = self.spec.credit_per_call if weight is None else int(weight)
        used_w = sum(w for _, w in self._weight_events)
        used_o = len(self._order_events)

        eff_max_w = self.spec.max_weight if priority_exempt else max(
            cost, int(self.spec.max_weight * (1.0 - self.spec.reserve_ratio))
        )
        eff_max_o = self.spec.max_orders if priority_exempt else max(
            1, int(self.spec.max_orders * (1.0 - self.spec.reserve_ratio))
        )

        if used_w + cost > eff_max_w:
            raise RateLimitError(
                venue=self.venue,
                status_code=429,
                venue_code=self.spec.default_venue_code,
                retry_after_ms=self.spec.weight_window_ms,
                session_terminated=self.spec.terminates_session_on_exhaustion and (used_w + cost > self.spec.max_weight),
                detail=f"{self.venue}: weight/credit budget exceeded ({used_w + cost}/{eff_max_w})",
            )
        if is_order and used_o + 1 > eff_max_o:
            raise RateLimitError(
                venue=self.venue,
                status_code=429,
                venue_code=self.spec.default_venue_code,
                retry_after_ms=self.spec.order_window_ms,
                session_terminated=self.spec.terminates_session_on_exhaustion and (used_o + 1 > self.spec.max_orders),
                detail=f"{self.venue}: order-rate budget exceeded ({used_o + 1}/{eff_max_o})",
            )

        self._weight_events.append((now_ms, cost))
        if is_order:
            self._order_events.append(now_ms)


# ------------------------------------------------------------------------------------------------ Default venue specs & markets


def _normalize_symbol(symbol: str) -> str:
    s = str(symbol).strip().upper()
    for suffix in ("-USDT-SWAP", "-USDC-SWAP", "-USD-SWAP", "-PERPETUAL", "-PERP", "USDT", "USDC"):
        if s.endswith(suffix) and len(s) > len(suffix):
            return s[: -len(suffix)]
    return s


def default_instruments(venue_name: str) -> Dict[str, vs.InstrumentSpec]:
    """Venue-accurate default InstrumentSpec map derived from apex.venue_profiles."""
    prof = vp.profile(venue_name)
    if venue_name == "binance":
        return {
            "BTC": vs.InstrumentSpec("binance", "BTC", tick_size=0.1, lot_size=0.001, min_notional=10.0, contract_value=1.0, margin_currency=prof.margin_currency),
            "ETH": vs.InstrumentSpec("binance", "ETH", tick_size=0.01, lot_size=0.001, min_notional=10.0, contract_value=1.0, margin_currency=prof.margin_currency),
            "SOL": vs.InstrumentSpec("binance", "SOL", tick_size=0.01, lot_size=0.01, min_notional=10.0, contract_value=1.0, margin_currency=prof.margin_currency),
        }
    if venue_name == "bybit":
        return {
            "BTC": vs.InstrumentSpec("bybit", "BTC", tick_size=0.1, lot_size=0.001, min_notional=10.0, contract_value=1.0, margin_currency=prof.margin_currency),
            "ETH": vs.InstrumentSpec("bybit", "ETH", tick_size=0.01, lot_size=0.01, min_notional=10.0, contract_value=1.0, margin_currency=prof.margin_currency),
            "SOL": vs.InstrumentSpec("bybit", "SOL", tick_size=0.01, lot_size=0.1, min_notional=10.0, contract_value=1.0, margin_currency=prof.margin_currency),
        }
    if venue_name == "okx":
        return {
            "BTC": vs.InstrumentSpec("okx", "BTC", tick_size=0.1, lot_size=0.01, min_notional=10.0, contract_value=0.01, margin_currency=prof.margin_currency),
            "ETH": vs.InstrumentSpec("okx", "ETH", tick_size=0.01, lot_size=0.01, min_notional=10.0, contract_value=0.1, margin_currency=prof.margin_currency),
            "SOL": vs.InstrumentSpec("okx", "SOL", tick_size=0.01, lot_size=0.01, min_notional=10.0, contract_value=1.0, margin_currency=prof.margin_currency),
        }
    if venue_name == "deribit":
        return {
            "BTC": vs.InstrumentSpec("deribit", "BTC", tick_size=0.5, lot_size=1.0, min_notional=10.0, contract_value=10.0, margin_currency="BTC"),
            "ETH": vs.InstrumentSpec("deribit", "ETH", tick_size=0.05, lot_size=1.0, min_notional=10.0, contract_value=1.0, margin_currency="ETH"),
        }
    return {
        "BTC": vs.InstrumentSpec(venue_name, "BTC", tick_size=0.1, lot_size=0.001, min_notional=10.0, contract_value=1.0, margin_currency=prof.margin_currency),
        "ETH": vs.InstrumentSpec(venue_name, "ETH", tick_size=0.01, lot_size=0.001, min_notional=10.0, contract_value=1.0, margin_currency=prof.margin_currency),
    }


@dataclass
class FakeMarket:
    """Deterministic single-symbol order-book model for FakeCexTransport."""

    symbol: str
    mid_px: float
    spread_bp: float = 2.0
    depth_qty: float = 1e9  # executable base quantity at the touch
    leverage: float = 10.0
    partial_fill_ratio: float = 1.0
    spec: Optional[vs.InstrumentSpec] = None

    @property
    def bid_px(self) -> float:
        return float(self.mid_px) * (1.0 - float(self.spread_bp) / 20_000.0)

    @property
    def ask_px(self) -> float:
        return float(self.mid_px) * (1.0 + float(self.spread_bp) / 20_000.0)


def default_markets(venue_name: str) -> Dict[str, FakeMarket]:
    specs = default_instruments(venue_name)
    mids = {"BTC": 100_000.0, "ETH": 3_500.0, "SOL": 180.0}
    out: Dict[str, FakeMarket] = {}
    for sym, spec in specs.items():
        out[sym] = FakeMarket(symbol=sym, mid_px=mids.get(sym, 100.0), spread_bp=2.0, depth_qty=1e9, leverage=10.0, spec=spec)
    return out


# ------------------------------------------------------------------------------------------------ Deterministic Fake CEX Transport


@dataclass
class SimOrder:
    venue_order_id: str
    client_id: str
    symbol: str
    side: str
    tif: str
    requested_qty: float
    filled_qty: float
    remaining_qty: float
    limit_px: float
    avg_px: Optional[float]
    reduce_only: bool
    status: str
    created_ms: int
    updated_ms: int
    contracts: float = 0.0
    usd_notional: float = 0.0
    fee_paid: float = 0.0
    fee_currency: str = "USDT"
    detail: str = ""


class FakeCexTransport:
    """Deterministic in-memory CEX exchange simulator (GROUND_TRUTH §0.3.3 & §6.2).

    Faithfully models:
    - Exact Decimal tick/lot rounding, OKX ctVal contract sizing, Deribit inverse USD coin-margined accounting.
    - Non-mid fills (crosses bid/ask spread + charges venue_profiles taker/maker bps).
    - Minimum notional rejections on openings (reduce-only full closes exempted).
    - Partial fills (IOC partial fills cancel remainder; GTC partial fills rest remainder).
    - Per-venue cloid deduplication semantics (`open_only` double-fills on blind IOC resend vs `forever` vs `none`).
    - Fault injection: timeout-after-accept, timeout-before-accept, 429/418/10006/10028 rate limits, disconnect.
    """

    is_fake: bool = True

    def __init__(
        self,
        venue_name: str,
        markets: Optional[Mapping[str, FakeMarket]] = None,
        initial_equity_usd: float = 100_000.0,
        cloid_mode: Optional[str] = None,
        rate_limit_spec: Optional[RateLimitSpec] = None,
        clock_ms: Optional[Callable[[], int]] = None,
        on_before_submit: Optional[Callable[[str, str], None]] = None,
    ):
        self.venue_name = venue_name
        self.profile = vp.profile(venue_name)
        self.markets: Dict[str, FakeMarket] = dict(markets) if markets is not None else default_markets(venue_name)
        default_specs = default_instruments(venue_name)
        for sym, mk in self.markets.items():
            if mk.spec is None:
                mk.spec = default_specs.get(
                    sym,
                    vs.InstrumentSpec(venue_name, sym, 0.01, 0.001, 10.0, 1.0, self.profile.margin_currency),
                )

        if cloid_mode is None:
            if self.profile.cloid_uniqueness == "open_only":
                self.cloid_mode = "open_only"
            elif self.profile.cloid_uniqueness == "account":
                self.cloid_mode = "forever"
            elif self.profile.cloid_uniqueness == "none":
                self.cloid_mode = "none"
            else:
                self.cloid_mode = "open_only"
        else:
            if cloid_mode not in ("open_only", "forever", "none"):
                raise ValueError(f"unsupported cloid_mode {cloid_mode!r}; expected open_only, forever, or none")
            self.cloid_mode = cloid_mode

        rl_spec = rate_limit_spec or DEFAULT_RATE_LIMITS.get(
            venue_name,
            RateLimitSpec(max_weight=1200, weight_window_ms=60_000, max_orders=100, order_window_ms=10_000),
        )
        self.rate_limiter = VenueRateLimiter(venue_name, rl_spec)

        self._logical_ms = 1_700_000_000_000
        self._clock_fn = clock_ms
        self._on_before_submit = on_before_submit

        self._oid_seq = 1000
        self._fill_seq = 5000
        self._orders: List[SimOrder] = []
        self._orders_by_client_id: Dict[str, List[SimOrder]] = {}
        self._open_orders: Dict[str, SimOrder] = {}
        self._fills: List[Dict[str, Any]] = []

        # Accounting: linear cash in quote currency OR inverse collateral per coin
        self._is_inverse = self.profile.contract_unit == "inverse_usd"
        self.cash_quote: float = 0.0 if self._is_inverse else float(initial_equity_usd)
        self.collateral_coin: Dict[str, float] = {}
        if self._is_inverse and self.markets:
            share_usd = float(initial_equity_usd) / len(self.markets)
            for sym, mk in self.markets.items():
                self.collateral_coin[sym] = share_usd / float(mk.mid_px)
        # Positions:
        # - linear: {"qty": signed base coin qty, "entry_px": float}
        # - inverse: {"usd_notional": signed USD face value, "entry_px": float}
        self._pos: Dict[str, Dict[str, float]] = {}

        # Fault-injection knobs
        self._timeout_after_accept_remaining = 0
        self._timeout_before_accept_remaining = 0
        self._injected_rate_limits: List[Tuple[int, str, bool]] = []
        self.disconnected = False
        self.session_terminated = False

    # ---- Clock & market controls

    def now_ms(self) -> int:
        if self._clock_fn is not None:
            return int(self._clock_fn())
        self._logical_ms += 10
        return self._logical_ms

    def advance_time_ms(self, delta_ms: int) -> int:
        self._logical_ms += int(delta_ms)
        return self._logical_ms

    def _market(self, symbol: str) -> FakeMarket:
        if symbol in self.markets:
            return self.markets[symbol]
        norm = _normalize_symbol(symbol)
        if norm in self.markets:
            return self.markets[norm]
        raise KeyError(f"{self.venue_name}: unknown symbol {symbol!r}")

    def instrument(self, symbol: str) -> vs.InstrumentSpec:
        mk = self._market(symbol)
        assert mk.spec is not None
        return mk.spec

    def mid_px(self, symbol: str) -> float:
        return float(self._market(symbol).mid_px)

    def set_mid_px(self, symbol: str, px: float) -> None:
        self._market(symbol).mid_px = float(px)

    def set_partial_fill_ratio(self, symbol: str, ratio: float) -> None:
        r = float(ratio)
        if not (0.0 < r <= 1.0):
            raise ValueError(f"partial_fill_ratio must be in (0, 1], got {ratio}")
        self._market(symbol).partial_fill_ratio = r

    def set_depth_qty(self, symbol: str, depth_qty: float) -> None:
        self._market(symbol).depth_qty = float(depth_qty)

    # ---- Fault injection controls

    def inject_timeout_after_accept(self, count: int = 1) -> None:
        self._timeout_after_accept_remaining += int(count)

    def inject_timeout_before_accept(self, count: int = 1) -> None:
        self._timeout_before_accept_remaining += int(count)

    def inject_rate_limit(
        self,
        count: int = 1,
        status_code: int = 429,
        venue_code: Optional[str] = None,
        session_terminated: bool = False,
    ) -> None:
        code = venue_code or self.rate_limiter.spec.default_venue_code
        term = bool(session_terminated) or (code == "10028")
        for _ in range(int(count)):
            self._injected_rate_limits.append((int(status_code), str(code), term))

    def inject_disconnect(self, enabled: bool = True) -> None:
        self.disconnected = bool(enabled)

    def reconnect(self) -> None:
        self.disconnected = False
        self.session_terminated = False

    def _check_connectivity(self) -> None:
        if self.disconnected:
            raise ConnectionError(f"{self.venue_name}: simulated transport disconnected")
        if self.session_terminated:
            raise ConnectionError(f"{self.venue_name}: session terminated after critical rate-limit (reconnect required)")

    def _consume_rate_limit(self, now_ms: int, is_order: bool, priority_exempt: bool) -> None:
        if self._injected_rate_limits:
            status_code, venue_code, term = self._injected_rate_limits.pop(0)
            if term:
                self.session_terminated = True
            raise RateLimitError(
                venue=self.venue_name,
                status_code=status_code,
                venue_code=venue_code,
                retry_after_ms=self.rate_limiter.spec.order_window_ms,
                session_terminated=term,
                detail=f"{self.venue_name}: injected rate limit http={status_code} code={venue_code}",
            )
        try:
            self.rate_limiter.check_and_consume(now_ms=now_ms, is_order=is_order, priority_exempt=priority_exempt)
        except RateLimitError as e:
            if e.session_terminated:
                self.session_terminated = True
            raise

    # ---- Core exchange operations

    def _validate_client_id_on_exchange(self, client_id: str) -> Optional[str]:
        if not self.profile.cloid_alphabet or not self.profile.cloid_max_len:
            return "venue_cloid_unsupported"
        if len(client_id) > self.profile.cloid_max_len or not re.fullmatch(self.profile.cloid_alphabet, client_id):
            return f"invalid_client_id_format:{client_id!r}"
        return None

    def _record_order(self, order: SimOrder) -> None:
        self._orders.append(order)
        self._orders_by_client_id.setdefault(order.client_id, []).append(order)
        if order.status == "open":
            self._open_orders[order.client_id] = order

    def submit(
        self,
        client_id: str,
        coin: str,
        side: str,
        qty: float,
        limit_px: float,
        reduce_only: bool,
        tif: str = "IOC",
    ) -> vs.OrderLookup:
        if self._on_before_submit is not None:
            self._on_before_submit(self.venue_name, client_id)

        self._check_connectivity()
        now = self.now_ms()
        self._consume_rate_limit(now_ms=now, is_order=True, priority_exempt=bool(reduce_only))

        if self._timeout_before_accept_remaining > 0:
            self._timeout_before_accept_remaining -= 1
            raise TransportTimeoutError(f"{self.venue_name}: simulated timeout before order accepted ({client_id})")

        bad_cid = self._validate_client_id_on_exchange(client_id)
        if bad_cid is not None:
            return vs.OrderLookup(client_id=client_id, status="rejected", detail=bad_cid)

        # Exchange-side cloid uniqueness semantics
        if self.cloid_mode == "forever" and client_id in self._orders_by_client_id:
            return vs.OrderLookup(client_id=client_id, status="rejected", detail="duplicate_client_id_forever")
        if self.cloid_mode == "open_only" and client_id in self._open_orders:
            return vs.OrderLookup(client_id=client_id, status="rejected", detail="duplicate_client_id_open")

        side_norm = str(side).strip().lower()
        if side_norm not in ("buy", "sell"):
            return vs.OrderLookup(client_id=client_id, status="rejected", detail=f"invalid_side:{side!r}")
        is_buy = side_norm == "buy"
        tif_norm = str(tif).strip().upper()
        if tif_norm not in ("IOC", "GTC"):
            return vs.OrderLookup(client_id=client_id, status="rejected", detail=f"unsupported_tif:{tif!r}")

        try:
            mk = self._market(coin)
        except KeyError as e:
            return vs.OrderLookup(client_id=client_id, status="rejected", detail=str(e))
        spec = mk.spec
        assert spec is not None

        if qty <= 0 or limit_px <= 0:
            return vs.OrderLookup(client_id=client_id, status="rejected", detail="non_positive_qty_or_price")

        # Exact venue-boundary price quantization (buy rounds DOWN, sell rounds UP -> never worsens limit)
        q_limit_px = quantize_step(limit_px, spec.tick_size, ROUND_DOWN if is_buy else ROUND_UP)
        if q_limit_px <= 0:
            return vs.OrderLookup(client_id=client_id, status="rejected", detail="price_rounds_to_zero")

        touch_px = quantize_step(mk.ask_px if is_buy else mk.bid_px, spec.tick_size, ROUND_UP if is_buy else ROUND_DOWN)
        # Ensure non-mid fill strictly respects half-spread
        if is_buy and touch_px <= mk.mid_px:
            touch_px = quantize_step(mk.mid_px + spec.tick_size, spec.tick_size, ROUND_UP)
        elif not is_buy and touch_px >= mk.mid_px:
            touch_px = quantize_step(max(spec.tick_size, mk.mid_px - spec.tick_size), spec.tick_size, ROUND_DOWN)

        crosses = (is_buy and q_limit_px >= touch_px) or (not is_buy and q_limit_px <= touch_px)

        self._oid_seq += 1
        oid = f"{self.venue_name}-{self._oid_seq}"

        if self._is_inverse:
            lookup = self._execute_inverse(
                oid=oid,
                client_id=client_id,
                mk=mk,
                spec=spec,
                is_buy=is_buy,
                side_norm=side_norm,
                tif_norm=tif_norm,
                qty=float(qty),
                q_limit_px=q_limit_px,
                touch_px=touch_px,
                crosses=crosses,
                reduce_only=bool(reduce_only),
                now=now,
            )
        else:
            lookup = self._execute_linear(
                oid=oid,
                client_id=client_id,
                mk=mk,
                spec=spec,
                is_buy=is_buy,
                side_norm=side_norm,
                tif_norm=tif_norm,
                qty=float(qty),
                q_limit_px=q_limit_px,
                touch_px=touch_px,
                crosses=crosses,
                reduce_only=bool(reduce_only),
                now=now,
            )

        # Timeout-after-accept fault: exchange ALREADY processed the order above, then response drops!
        if self._timeout_after_accept_remaining > 0:
            self._timeout_after_accept_remaining -= 1
            raise TransportTimeoutError(
                f"{self.venue_name}: simulated gateway timeout after accept (client_id={client_id}, oid={oid})"
            )
        return lookup

    def _execute_linear(
        self,
        oid: str,
        client_id: str,
        mk: FakeMarket,
        spec: vs.InstrumentSpec,
        is_buy: bool,
        side_norm: str,
        tif_norm: str,
        qty: float,
        q_limit_px: float,
        touch_px: float,
        crosses: bool,
        reduce_only: bool,
        now: int,
    ) -> vs.OrderLookup:
        ct_val = Decimal(str(spec.contract_value))
        cur_qty = self._pos.get(mk.symbol, {}).get("qty", 0.0)

        if reduce_only:
            if abs(cur_qty) < 1e-12 or (cur_qty > 0) == is_buy:
                ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, qty, 0.0, 0.0, q_limit_px, None, True, "rejected", now, now, detail="reduce_only_would_increase")
                self._record_order(ord_obj)
                return vs.OrderLookup(client_id=client_id, status="rejected", venue_order_id=oid, detail="reduce_only_would_increase")
            qty = min(qty, abs(cur_qty))

        contracts = quantize_step(Decimal(str(qty)) / ct_val, spec.lot_size, ROUND_DOWN)
        req_coin = Decimal(str(contracts)) * ct_val
        req_coin_qty = float(req_coin)
        if req_coin_qty <= 0:
            ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, qty, 0.0, 0.0, q_limit_px, None, reduce_only, "rejected", now, now, detail="qty_below_lot_size")
            self._record_order(ord_obj)
            return vs.OrderLookup(client_id=client_id, status="rejected", venue_order_id=oid, detail="qty_below_lot_size")

        est_notional = req_coin_qty * (touch_px if crosses else q_limit_px)
        if not reduce_only and est_notional < spec.min_notional:
            ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, req_coin_qty, 0.0, 0.0, q_limit_px, None, reduce_only, "rejected", now, now, detail=f"below_min_notional:{est_notional:.4f}<{spec.min_notional}")
            self._record_order(ord_obj)
            return vs.OrderLookup(client_id=client_id, status="rejected", venue_order_id=oid, detail=ord_obj.detail)

        if not crosses:
            if tif_norm == "IOC":
                ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, req_coin_qty, 0.0, 0.0, q_limit_px, None, reduce_only, "cancelled", now, now, detail="ioc_no_liquidity")
                self._record_order(ord_obj)
                return vs.OrderLookup(client_id=client_id, status="cancelled", venue_order_id=oid, detail="ioc_no_liquidity")
            ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, req_coin_qty, 0.0, req_coin_qty, q_limit_px, None, reduce_only, "open", now, now, contracts=contracts, detail="resting_gtc")
            self._record_order(ord_obj)
            return vs.OrderLookup(client_id=client_id, status="open", filled_qty=0.0, avg_px=None, venue_order_id=oid, detail="resting_gtc")

        # Determine fill quantity with finite depth & partial_fill_ratio
        avail_qty = min(req_coin, Decimal(str(mk.depth_qty)), req_coin * Decimal(str(mk.partial_fill_ratio)))
        exec_contracts = quantize_step(avail_qty / ct_val, spec.lot_size, ROUND_DOWN)
        exec_coin = Decimal(str(exec_contracts)) * ct_val
        exec_qty = float(exec_coin)
        if exec_qty <= 0:
            ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, req_coin_qty, 0.0, 0.0, q_limit_px, None, reduce_only, "cancelled", now, now, detail="ioc_zero_fill_depth")
            self._record_order(ord_obj)
            return vs.OrderLookup(client_id=client_id, status="cancelled", venue_order_id=oid, detail="ioc_zero_fill_depth")

        # Margin check on opening additions
        if not reduce_only:
            acct = self.account_summary()
            add_margin = (exec_qty * touch_px) / max(1.0, float(mk.leverage))
            if acct["margin_used_usd"] + add_margin > max(0.0, acct["equity_usd"]):
                ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, req_coin_qty, 0.0, 0.0, q_limit_px, None, reduce_only, "rejected", now, now, detail="insufficient_margin")
                self._record_order(ord_obj)
                return vs.OrderLookup(client_id=client_id, status="rejected", venue_order_id=oid, detail="insufficient_margin")

        # Position & PnL update
        p = self._pos.setdefault(mk.symbol, {"qty": 0.0, "entry_px": touch_px})
        q0 = p["qty"]
        closed = 0.0
        realized = 0.0
        if q0 != 0.0 and (q0 > 0.0) != is_buy:
            closed = min(abs(q0), exec_qty)
            realized = closed * (touch_px - p["entry_px"]) * (1.0 if q0 > 0.0 else -1.0)
            self.cash_quote += realized
        new_q = float(Decimal(str(q0)) + (exec_coin if is_buy else -exec_coin))
        if abs(new_q) < 1e-12:
            self._pos.pop(mk.symbol, None)
        else:
            if q0 == 0.0 or ((q0 > 0.0) == (new_q > 0.0) and abs(new_q) > abs(q0)):
                p["entry_px"] = (abs(q0) * p["entry_px"] + (exec_qty - closed) * touch_px) / abs(new_q)
            elif (q0 > 0.0) != (new_q > 0.0):
                p["entry_px"] = touch_px
            p["qty"] = new_q

        notional = exec_qty * touch_px
        fee = notional * (float(self.profile.taker_bp) / 10_000.0)
        self.cash_quote -= fee

        rem_qty = max(0.0, req_coin_qty - exec_qty)
        is_partial = rem_qty > 1e-12
        if is_partial and tif_norm == "GTC":
            status = "open"
            detail = f"partial_fill_gtc:{exec_qty:.8g}/{req_coin_qty:.8g}"
        elif is_partial:
            status = "filled"
            rem_qty = 0.0
            detail = f"partial_fill_ioc:{exec_qty:.8g}/{req_coin_qty:.8g}"
        else:
            status = "filled"
            rem_qty = 0.0
            detail = f"filled_{tif_norm.lower()}"

        self._fill_seq += 1
        self._fills.append(
            {
                "fill_id": f"{self.venue_name}-f-{self._fill_seq}",
                "venue": self.venue_name,
                "venue_order_id": oid,
                "client_id": client_id,
                "symbol": mk.symbol,
                "side": side_norm,
                "qty": exec_qty,
                "contracts": exec_contracts,
                "contract_value": float(ct_val),
                "px": touch_px,
                "notional_usd": notional,
                "fee": fee,
                "fee_currency": spec.margin_currency,
                "realized_pnl": realized,
                "reduce_only": reduce_only,
                "t_ms": now,
            }
        )
        ord_obj = SimOrder(
            venue_order_id=oid,
            client_id=client_id,
            symbol=mk.symbol,
            side=side_norm,
            tif=tif_norm,
            requested_qty=req_coin_qty,
            filled_qty=exec_qty,
            remaining_qty=rem_qty,
            limit_px=q_limit_px,
            avg_px=touch_px,
            reduce_only=reduce_only,
            status=status,
            created_ms=now,
            updated_ms=now,
            contracts=exec_contracts,
            usd_notional=notional,
            fee_paid=fee,
            fee_currency=spec.margin_currency,
            detail=detail,
        )
        self._record_order(ord_obj)
        return vs.OrderLookup(
            client_id=client_id,
            status=status,
            filled_qty=exec_qty,
            avg_px=touch_px,
            venue_order_id=oid,
            detail=detail,
        )

    def _execute_inverse(
        self,
        oid: str,
        client_id: str,
        mk: FakeMarket,
        spec: vs.InstrumentSpec,
        is_buy: bool,
        side_norm: str,
        tif_norm: str,
        qty: float,
        q_limit_px: float,
        touch_px: float,
        crosses: bool,
        reduce_only: bool,
        now: int,
    ) -> vs.OrderLookup:
        ct_usd = Decimal(str(spec.contract_value))
        cur_usd = self._pos.get(mk.symbol, {}).get("usd_notional", 0.0)

        if reduce_only:
            if abs(cur_usd) < 1e-9 or (cur_usd > 0) == is_buy:
                ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, qty, 0.0, 0.0, q_limit_px, None, True, "rejected", now, now, fee_currency=spec.margin_currency, detail="reduce_only_would_increase")
                self._record_order(ord_obj)
                return vs.OrderLookup(client_id=client_id, status="rejected", venue_order_id=oid, detail="reduce_only_would_increase")

        mid_px = Decimal(str(mk.mid_px))
        target_usd = Decimal(str(qty)) * mid_px
        position_usd = Decimal(str(abs(cur_usd)))
        if reduce_only and target_usd >= position_usd * Decimal("0.999999999"):
            target_usd = position_usd

        contracts = quantize_step(target_usd / ct_usd, spec.lot_size, ROUND_DOWN)
        req_notional = Decimal(str(contracts)) * ct_usd
        req_usd = float(req_notional)
        if req_usd <= 0:
            ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, qty, 0.0, 0.0, q_limit_px, None, reduce_only, "rejected", now, now, fee_currency=spec.margin_currency, detail="qty_below_lot_size")
            self._record_order(ord_obj)
            return vs.OrderLookup(client_id=client_id, status="rejected", venue_order_id=oid, detail="qty_below_lot_size")

        if not reduce_only and req_usd < spec.min_notional:
            ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, req_usd / mk.mid_px, 0.0, 0.0, q_limit_px, None, reduce_only, "rejected", now, now, fee_currency=spec.margin_currency, detail=f"below_min_notional:{req_usd:.2f}<{spec.min_notional}")
            self._record_order(ord_obj)
            return vs.OrderLookup(client_id=client_id, status="rejected", venue_order_id=oid, detail=ord_obj.detail)

        if not crosses:
            if tif_norm == "IOC":
                ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, req_usd / mk.mid_px, 0.0, 0.0, q_limit_px, None, reduce_only, "cancelled", now, now, fee_currency=spec.margin_currency, detail="ioc_no_liquidity")
                self._record_order(ord_obj)
                return vs.OrderLookup(client_id=client_id, status="cancelled", venue_order_id=oid, detail="ioc_no_liquidity")
            req_coin = req_usd / q_limit_px
            ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, req_coin, 0.0, req_coin, q_limit_px, None, reduce_only, "open", now, now, contracts=contracts, usd_notional=req_usd, fee_currency=spec.margin_currency, detail="resting_gtc")
            self._record_order(ord_obj)
            return vs.OrderLookup(client_id=client_id, status="open", filled_qty=0.0, avg_px=None, venue_order_id=oid, detail="resting_gtc")

        depth_notional = Decimal(str(mk.depth_qty)) * Decimal(str(touch_px))
        avail_usd = min(req_notional, depth_notional, req_notional * Decimal(str(mk.partial_fill_ratio)))
        exec_contracts = quantize_step(avail_usd / ct_usd, spec.lot_size, ROUND_DOWN)
        exec_usd = float(Decimal(str(exec_contracts)) * ct_usd)
        if exec_usd <= 0:
            ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, req_usd / mk.mid_px, 0.0, 0.0, q_limit_px, None, reduce_only, "cancelled", now, now, fee_currency=spec.margin_currency, detail="ioc_zero_fill_depth")
            self._record_order(ord_obj)
            return vs.OrderLookup(client_id=client_id, status="cancelled", venue_order_id=oid, detail="ioc_zero_fill_depth")

        if not reduce_only:
            coin_eq = self.collateral_coin.get(mk.symbol, 0.0) + self._inverse_upnl_coin(mk.symbol)
            coin_used = (abs(cur_usd) + exec_usd) / (float(mk.mid_px) * max(1.0, float(mk.leverage)))
            if coin_used > max(0.0, coin_eq):
                ord_obj = SimOrder(oid, client_id, mk.symbol, side_norm, tif_norm, req_usd / mk.mid_px, 0.0, 0.0, q_limit_px, None, reduce_only, "rejected", now, now, fee_currency=spec.margin_currency, detail="insufficient_margin")
                self._record_order(ord_obj)
                return vs.OrderLookup(client_id=client_id, status="rejected", venue_order_id=oid, detail="insufficient_margin")

        d = 1.0 if is_buy else -1.0
        p = self._pos.setdefault(mk.symbol, {"usd_notional": 0.0, "entry_px": touch_px})
        u0 = p["usd_notional"]
        closed_usd = 0.0
        realized_coin = 0.0
        if u0 != 0.0 and (u0 > 0.0) != is_buy:
            closed_usd = min(abs(u0), exec_usd)
            sign_u0 = 1.0 if u0 > 0.0 else -1.0
            realized_coin = sign_u0 * closed_usd * ((1.0 / p["entry_px"]) - (1.0 / touch_px))
            self.collateral_coin[mk.symbol] = self.collateral_coin.get(mk.symbol, 0.0) + realized_coin

        new_u = u0 + d * exec_usd
        if abs(new_u) < 1e-9:
            self._pos.pop(mk.symbol, None)
        else:
            if u0 == 0.0 or ((u0 > 0.0) == (new_u > 0.0) and abs(new_u) > abs(u0)):
                # Inverse harmonic-mean average entry price
                added_usd = exec_usd - closed_usd
                denom = (abs(u0) / p["entry_px"]) + (added_usd / touch_px)
                p["entry_px"] = abs(new_u) / denom if denom > 0 else touch_px
            elif (u0 > 0.0) != (new_u > 0.0):
                p["entry_px"] = touch_px
            p["usd_notional"] = new_u

        exec_coin_qty = exec_usd / touch_px
        fee_coin = exec_coin_qty * (float(self.profile.taker_bp) / 10_000.0)
        self.collateral_coin[mk.symbol] = self.collateral_coin.get(mk.symbol, 0.0) - fee_coin

        rem_usd = max(0.0, req_usd - exec_usd)
        is_partial = rem_usd > 1e-9
        if is_partial and tif_norm == "GTC":
            status = "open"
            rem_coin = rem_usd / q_limit_px
            detail = f"partial_fill_gtc:{exec_usd:.2f}/{req_usd:.2f}USD"
        elif is_partial:
            status = "filled"
            rem_coin = 0.0
            detail = f"partial_fill_ioc:{exec_usd:.2f}/{req_usd:.2f}USD"
        else:
            status = "filled"
            rem_coin = 0.0
            detail = f"filled_{tif_norm.lower()}"

        self._fill_seq += 1
        self._fills.append(
            {
                "fill_id": f"{self.venue_name}-f-{self._fill_seq}",
                "venue": self.venue_name,
                "venue_order_id": oid,
                "client_id": client_id,
                "symbol": mk.symbol,
                "side": side_norm,
                "qty": exec_coin_qty,
                "contracts": exec_contracts,
                "contract_value": float(ct_usd),
                "px": touch_px,
                "notional_usd": exec_usd,
                "fee": fee_coin,
                "fee_currency": spec.margin_currency,
                "realized_pnl": realized_coin,
                "reduce_only": reduce_only,
                "t_ms": now,
            }
        )
        ord_obj = SimOrder(
            venue_order_id=oid,
            client_id=client_id,
            symbol=mk.symbol,
            side=side_norm,
            tif=tif_norm,
            requested_qty=req_usd / touch_px,
            filled_qty=exec_coin_qty,
            remaining_qty=rem_coin,
            limit_px=q_limit_px,
            avg_px=touch_px,
            reduce_only=reduce_only,
            status=status,
            created_ms=now,
            updated_ms=now,
            contracts=exec_contracts,
            usd_notional=exec_usd,
            fee_paid=fee_coin,
            fee_currency=spec.margin_currency,
            detail=detail,
        )
        self._record_order(ord_obj)
        return vs.OrderLookup(
            client_id=client_id,
            status=status,
            filled_qty=exec_coin_qty,
            avg_px=touch_px,
            venue_order_id=oid,
            detail=detail,
        )

    def lookup(self, client_id: str) -> vs.OrderLookup:
        self._check_connectivity()
        now = self.now_ms()
        self._consume_rate_limit(now_ms=now, is_order=False, priority_exempt=True)
        if client_id in self._open_orders:
            o = self._open_orders[client_id]
            return vs.OrderLookup(
                client_id=client_id,
                status=o.status,
                filled_qty=o.filled_qty,
                avg_px=o.avg_px,
                venue_order_id=o.venue_order_id,
                detail=o.detail,
            )
        hist = self._orders_by_client_id.get(client_id)
        if not hist:
            return vs.OrderLookup(client_id=client_id, status="not_found", detail="order_not_found")
        latest = hist[-1]
        return vs.OrderLookup(
            client_id=client_id,
            status=latest.status,
            filled_qty=latest.filled_qty,
            avg_px=latest.avg_px,
            venue_order_id=latest.venue_order_id,
            detail=latest.detail,
        )

    def open_orders(self) -> List[Dict[str, Any]]:
        self._check_connectivity()
        now = self.now_ms()
        self._consume_rate_limit(now_ms=now, is_order=False, priority_exempt=True)
        return [
            {
                "venue": self.venue_name,
                "venue_order_id": o.venue_order_id,
                "client_id": o.client_id,
                "symbol": o.symbol,
                "side": o.side,
                "qty": o.remaining_qty,
                "filled_qty": o.filled_qty,
                "limit_px": o.limit_px,
                "reduce_only": o.reduce_only,
                "status": o.status,
                "t_ms": o.created_ms,
            }
            for o in self._open_orders.values()
        ]

    def fills(self, since_ms: int = 0) -> List[Dict[str, Any]]:
        self._check_connectivity()
        now = self.now_ms()
        self._consume_rate_limit(now_ms=now, is_order=False, priority_exempt=True)
        return [dict(f) for f in self._fills if int(f["t_ms"]) >= int(since_ms)]

    def cancel(self, client_id: str) -> bool:
        self._check_connectivity()
        now = self.now_ms()
        self._consume_rate_limit(now_ms=now, is_order=False, priority_exempt=True)
        o = self._open_orders.pop(client_id, None)
        if o is None:
            return False
        o.status = "cancelled" if o.filled_qty <= 0 else "filled"
        o.remaining_qty = 0.0
        o.updated_ms = now
        o.detail = "cancelled_by_client"
        return True

    def positions(self) -> Dict[str, float]:
        """Signed base-coin position per symbol."""
        self._check_connectivity()
        out: Dict[str, float] = {}
        for sym, p in self._pos.items():
            if self._is_inverse:
                u = float(p["usd_notional"])
                if abs(u) > 1e-9:
                    out[sym] = u / float(self._market(sym).mid_px)
            else:
                q = float(p["qty"])
                if abs(q) > 1e-12:
                    out[sym] = q
        return out

    def positions_usd(self) -> Dict[str, float]:
        """Signed USD notional position per base asset."""
        self._check_connectivity()
        out: Dict[str, float] = {}
        for sym, p in self._pos.items():
            if self._is_inverse:
                u = float(p["usd_notional"])
                if abs(u) > 1e-9:
                    out[sym] = u
            else:
                q = float(p["qty"])
                if abs(q) > 1e-12:
                    out[sym] = q * float(self._market(sym).mid_px)
        return out

    def _inverse_upnl_coin(self, sym: str) -> float:
        p = self._pos.get(sym)
        if not p:
            return 0.0
        u = float(p["usd_notional"])
        if abs(u) < 1e-9:
            return 0.0
        sign_u = 1.0 if u > 0.0 else -1.0
        mark = float(self._market(sym).mid_px)
        return sign_u * abs(u) * ((1.0 / float(p["entry_px"])) - (1.0 / mark))

    def account_summary(self) -> Dict[str, Any]:
        """Per-venue equity and margin in USD equivalent (and native margin currency)."""
        self._check_connectivity()
        if self._is_inverse:
            eq_usd = 0.0
            margin_usd = 0.0
            coin_eq_map: Dict[str, float] = {}
            for sym, mk in self.markets.items():
                mark = float(mk.mid_px)
                c_eq = self.collateral_coin.get(sym, 0.0) + self._inverse_upnl_coin(sym)
                coin_eq_map[sym] = c_eq
                eq_usd += c_eq * mark
                u = abs(self._pos.get(sym, {}).get("usd_notional", 0.0))
                margin_usd += u / max(1.0, float(mk.leverage))
            return {
                "venue": self.venue_name,
                "margin_currency": self.profile.margin_currency,
                "equity_usd": eq_usd,
                "margin_used_usd": margin_usd,
                "collateral_coin": coin_eq_map,
                "positions_usd": self.positions_usd(),
            }
        upnl = 0.0
        margin_usd = 0.0
        for sym, p in self._pos.items():
            mk = self._market(sym)
            q = float(p["qty"])
            upnl += q * (float(mk.mid_px) - float(p["entry_px"]))
            margin_usd += abs(q) * float(mk.mid_px) / max(1.0, float(mk.leverage))
        return {
            "venue": self.venue_name,
            "margin_currency": self.profile.margin_currency,
            "equity_usd": self.cash_quote + upnl,
            "margin_used_usd": margin_usd,
            "cash_quote": self.cash_quote,
            "positions_usd": self.positions_usd(),
        }

    def execution_count(self, client_id: Optional[str] = None) -> int:
        """Count actual executed fills (all fills or fills for one client_id)."""
        if client_id is None:
            return len(self._fills)
        return sum(1 for f in self._fills if f["client_id"] == client_id)


# ------------------------------------------------------------------------------------------------ SentJournal helpers


def _called_from_submit_idempotent(journal: vs.SentJournal) -> bool:
    """Detect when venue_spine.submit_idempotent already validated and wrote 'intent' to the same journal."""
    getframe = getattr(sys, "_getframe", None)
    if getframe is None:
        return False
    try:
        frame = getframe(2)
    except ValueError:
        return False
    if frame is None or frame.f_code is not vs.submit_idempotent.__code__:
        return False
    caller_journal = frame.f_locals.get("journal")
    if not isinstance(caller_journal, vs.SentJournal):
        return False
    try:
        return caller_journal.path.resolve() == journal.path.resolve()
    except OSError:
        return caller_journal.path == journal.path


def _heal_torn_tail(journal: vs.SentJournal) -> bool:
    """If an unclean crash left a partial JSONL line without trailing newline, isolate it append-only.

    Appending a non-JSON sentinel + newline guarantees the torn tail still fails json.loads (preserving
    SentJournal's torn-tail discard rule) while ensuring subsequent appends start cleanly on a new line.
    """
    if not journal.path.exists():
        return False
    raw = journal.path.read_bytes()
    if not raw or raw.endswith(b"\n"):
        return False
    with journal.path.open("ab") as fh:
        fh.write(b" #TORN_TAIL\n")
        fh.flush()
    return True


def _pending_coins_on_disk(journal: vs.SentJournal, venue: str, exclude_client_id: Optional[str] = None) -> Dict[str, str]:
    """Return {client_id: coin} for every PENDING (intent/unknown) record on `venue`, ignoring torn tails."""
    if not journal.path.exists():
        return {}
    coin_by_cid: Dict[str, str] = {}
    status_by_cid: Dict[str, str] = {}
    raw_bytes = journal.path.read_bytes()
    for raw in raw_bytes.splitlines(keepends=True):
        if not raw.endswith(b"\n"):
            continue
        try:
            rec = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(rec, dict) or str(rec.get("venue") or "") != venue:
            continue
        cid = str(rec.get("client_id") or "")
        if not cid:
            continue
        if rec.get("coin"):
            coin_by_cid[cid] = _normalize_symbol(str(rec["coin"]))
        if rec.get("status"):
            status_by_cid[cid] = str(rec["status"])
    pending: Dict[str, str] = {}
    for cid, st in status_by_cid.items():
        if exclude_client_id is not None and cid == exclude_client_id:
            continue
        if st in vs.SentJournal.PENDING:
            pending[cid] = coin_by_cid.get(cid, "")
    return pending


# ------------------------------------------------------------------------------------------------ Profiled CEX Adapter


class ProfiledCexAdapter(vs.MultiVenueAdapter):
    """Profile-driven MultiVenueAdapter with durable pre-send SentJournal, open_only IOC guard,
    VenueHealth gating, rate-limit handling, and paper_only=True safety lock.
    """

    default_routed_tif = "IOC"

    def __init__(
        self,
        venue_name: str,
        journal: vs.SentJournal,
        transport: Any = None,
        health_state: vs.VenueHealth = vs.VenueHealth.UP,
        paper_only: bool = True,
        allow_live: bool = False,
        rate_limiter: Optional[VenueRateLimiter] = None,
    ):
        self.profile: vp.VenueProfile = vp.profile(venue_name)
        if not self.profile.cloid_alphabet or not self.profile.cloid_max_len:
            raise ValueError(
                f"{venue_name}: venue profile does not define deterministic client order IDs "
                f"(cloid_uniqueness={self.profile.cloid_uniqueness!r})"
            )
        self.venue_name: str = self.profile.name
        self.journal: vs.SentJournal = journal
        _heal_torn_tail(self.journal)

        if transport is None:
            transport = FakeCexTransport(venue_name=self.venue_name)

        is_fake = isinstance(transport, FakeCexTransport)
        if not is_fake and not allow_live:
            raise PaperOnlyViolationError(
                f"{self.venue_name}: adapter ships paper_only=True; refusing non-fake transport "
                f"{type(transport).__name__} unless allow_live=True is explicitly passed"
            )

        self.transport: Any = transport
        self.paper_only: bool = bool(paper_only) and not bool(allow_live)
        self.allow_live: bool = bool(allow_live)
        self._health: vs.VenueHealth = health_state
        self._halt_reason: Optional[str] = None
        self.rate_limiter: VenueRateLimiter = rate_limiter or VenueRateLimiter(
            self.venue_name,
            DEFAULT_RATE_LIMITS.get(
                self.venue_name,
                RateLimitSpec(max_weight=1200, weight_window_ms=60_000, max_orders=100, order_window_ms=10_000),
            ),
        )

    # ---- Validation & health

    def validate_client_id(self, client_id: str) -> None:
        assert self.profile.cloid_max_len is not None
        if len(client_id) > self.profile.cloid_max_len or not re.fullmatch(self.profile.cloid_alphabet, client_id):
            raise ValueError(
                f"{self.venue_name}: client_id {client_id!r} violates profile alphabet "
                f"{self.profile.cloid_alphabet!r} / max_len {self.profile.cloid_max_len}"
            )

    def health(self) -> vs.VenueHealth:
        return self._health

    def set_health(self, health_state: vs.VenueHealth, reason: str = "") -> None:
        self._health = health_state
        if health_state == vs.VenueHealth.HALTED and reason:
            self._halt_reason = reason

    def can_retry_ioc(self, client_id: str) -> Tuple[bool, str]:
        """Explicit lookup-before-resend and open_only IOC retry guard."""
        ok, why = self.journal.can_submit(self.venue_name, client_id)
        if ok:
            return True, "ok"
        if self.profile.cloid_uniqueness == "open_only":
            return False, f"open_only_ioc_resend_blocked:{why}"
        return False, why

    # ---- MultiVenueAdapter interface

    def instrument(self, symbol: str) -> vs.InstrumentSpec:
        return self.transport.instrument(symbol)

    def lookup(self, client_id: str) -> vs.OrderLookup:
        self.validate_client_id(client_id)
        return self.transport.lookup(client_id)

    def open_orders(self) -> List[Dict[str, Any]]:
        return self.transport.open_orders()

    def fills(self, since_ms: int) -> List[Dict[str, Any]]:
        return self.transport.fills(since_ms)

    def cancel(self, client_id: str) -> bool:
        """Cancels are NEVER blocked by VenueHealth.DEGRADED or VenueHealth.HALTED."""
        self.validate_client_id(client_id)
        return bool(self.transport.cancel(client_id))

    def _check_pending_coin_guard(self, client_id: str, coin: str, reduce_only: bool) -> Optional[str]:
        """Refuse opening/IOC new-leg retries for a coin while an earlier intent on the same venue/coin is PENDING."""
        if reduce_only:
            return None
        norm_coin = _normalize_symbol(coin)
        pending = _pending_coins_on_disk(self.journal, self.venue_name, exclude_client_id=client_id)
        for prior_cid, prior_coin in pending.items():
            if prior_coin == norm_coin:
                prefix = "open_only_ioc_resend_blocked:" if self.profile.cloid_uniqueness == "open_only" else ""
                return f"{prefix}pending_unknown_coin_lookup_required({prior_cid})"
        return None

    def _dispatch_transport(
        self,
        client_id: str,
        coin: str,
        side: str,
        qty: float,
        limit_px: float,
        reduce_only: bool,
        tif: str,
    ) -> vs.OrderLookup:
        try:
            return self.transport.submit(client_id, coin, side, qty, limit_px, reduce_only, tif=tif)
        except TypeError:
            # Allow minimal transport stubs implementing the 6-arg MultiVenueAdapter signature
            return self.transport.submit(client_id, coin, side, qty, limit_px, reduce_only)
        except RateLimitError as e:
            if e.session_terminated or e.venue_code in self.rate_limiter.spec.critical_codes:
                if self._health == vs.VenueHealth.UP:
                    self._health = vs.VenueHealth.DEGRADED
            raise

    def submit(
        self,
        client_id: str,
        coin: str,
        side: str,
        qty: float,
        limit_px: float,
        reduce_only: bool,
        tif: str = "IOC",
    ) -> vs.OrderLookup:
        """Submit order with strict profile validation, health gate, pre-send SentJournal, and open_only guard."""
        self.validate_client_id(client_id)

        ok_h, why_h = vs.may_send_in_health(self.health(), reduce_only)
        if not ok_h:
            return vs.OrderLookup(client_id=client_id, status="rejected", detail=why_h)

        from_spine = _called_from_submit_idempotent(self.journal)
        tif_norm = str(tif).strip().upper()

        if not from_spine:
            if tif_norm == "IOC":
                ok_j, why_j = self.can_retry_ioc(client_id)
            else:
                ok_j, why_j = self.journal.can_submit(self.venue_name, client_id)
            if not ok_j:
                # Never overwrite an existing 'unknown' or 'filled' record in SentJournal!
                return vs.OrderLookup(client_id=client_id, status="rejected", detail=why_j)

        pending_block = self._check_pending_coin_guard(client_id, coin, reduce_only)
        if pending_block is not None:
            return vs.OrderLookup(client_id=client_id, status="rejected", detail=pending_block)

        if not from_spine:
            _heal_torn_tail(self.journal)
            self.journal.record_intent(self.venue_name, client_id, coin, side, qty, reduce_only)

        try:
            res = self._dispatch_transport(client_id, coin, side, qty, limit_px, reduce_only, tif=tif_norm)
        except Exception as e:
            if not from_spine:
                self.journal.record_outcome(self.venue_name, client_id, "unknown", detail=f"{type(e).__name__}: {e}")
            raise

        if not from_spine:
            self.journal.record_outcome(
                self.venue_name,
                client_id,
                res.status,
                filled_qty=res.filled_qty,
                avg_px=res.avg_px,
                detail=res.detail,
            )
        return res

    def submit_order(
        self,
        cycle_id: str,
        coin: str,
        side: str,
        qty: float,
        limit_px: float,
        reduce_only: bool = False,
        leg: str = "",
        tif: str = "IOC",
    ) -> Tuple[bool, str, Optional[vs.OrderLookup]]:
        """High-level idempotent submit wrapper returning (ok, status_or_reason, OrderLookup)."""
        ok_h, why_h = vs.may_send_in_health(self.health(), reduce_only)
        if not ok_h:
            return False, why_h, None
        cid = self.client_id(cycle_id, coin, leg)
        tif_norm = str(tif).strip().upper()
        ok_j, why_j = self.can_retry_ioc(cid) if tif_norm == "IOC" else self.journal.can_submit(self.venue_name, cid)
        if not ok_j:
            return False, why_j, None
        pending_block = self._check_pending_coin_guard(cid, coin, reduce_only)
        if pending_block is not None:
            return False, pending_block, None
        try:
            res = self.submit(cid, coin, side, qty, limit_px, reduce_only, tif=tif_norm)
        except Exception as e:
            return False, f"submit_uncertain_{type(e).__name__}", None
        return res.status in ("filled", "open"), res.status, res

    def reconcile_unknown(self) -> List[vs.OrderLookup]:
        """Resolve all PENDING (intent/unknown) orders for this venue via lookup()."""
        _heal_torn_tail(self.journal)
        return vs.reconcile_unknown(self, self.journal)

    def _cancel_all_open(self) -> Tuple[List[str], List[str]]:
        cancelled: List[str] = []
        errors: List[str] = []
        orders = self._open_orders_for_emergency(errors, "enumerate_open_orders")
        for o in orders or []:
            cid = str(o.get("client_id") or "")
            if not cid:
                errors.append("cancel:missing_client_id")
                continue
            try:
                if self.cancel(cid):
                    cancelled.append(cid)
                else:
                    errors.append(f"{cid}:cancel_not_confirmed")
            except Exception as e:
                errors.append(f"{cid}:{type(e).__name__}:{e}")
        return cancelled, errors

    def halt(self, reason: str) -> Dict[str, Any]:
        """Halt all new openings on this venue and cancel resting open orders."""
        self._health = vs.VenueHealth.HALTED
        self._halt_reason = reason
        cancelled, errors = self._cancel_all_open()
        return {
            "venue": self.venue_name,
            "halted": True,
            "reason": reason,
            "health": self._health.value,
            "cancelled_orders": cancelled,
            "cancel_errors": errors,
            "cancel_error_count": len(errors),
        }

    def flatten(self, reason: str) -> Dict[str, Any]:
        """Halt venue, cancel open orders, and close all non-zero positions with reduce-only orders."""
        self._health = vs.VenueHealth.HALTED
        self._halt_reason = reason

        # Best-effort reconciliation before reading positions
        try:
            self.reconcile_unknown()
        except Exception:
            pass

        cancelled, cancel_errors = self._cancel_all_open()
        positions = self.transport.positions()
        closed_orders: List[Dict[str, Any]] = []
        close_errors: List[str] = []
        cycle_id = self.journal.close_cycle_id(self.venue_name) if positions else ""

        for coin, signed_qty in sorted(positions.items()):
            if abs(float(signed_qty)) < 1e-12:
                continue
            side = "sell" if signed_qty > 0 else "buy"
            try:
                mid = float(self.transport.mid_px(coin))
                limit_px = mid * (0.95 if side == "sell" else 1.05)
                ok, st, lk = self.submit_order(
                    cycle_id=cycle_id,
                    coin=coin,
                    side=side,
                    qty=abs(float(signed_qty)),
                    limit_px=limit_px,
                    reduce_only=True,
                    leg="close",
                    tif="IOC",
                )
                closed_orders.append(
                    {
                        "coin": coin,
                        "side": side,
                        "qty": abs(float(signed_qty)),
                        "ok": ok,
                        "status": st,
                        "filled_qty": lk.filled_qty if lk else 0.0,
                    }
                )
            except Exception as e:
                close_errors.append(f"{coin}:{type(e).__name__}:{e}")

        open_orders = self._open_orders_for_emergency(cancel_errors, "verify_open_orders")
        remaining = self.transport.positions()
        unclosed = sorted(c for c, q in remaining.items() if float(q) != 0.0)
        flatten_left = {c: remaining[c] for c in unclosed}
        pending = self.journal.pending_unknown(self.venue_name)
        fully_flat = open_orders == [] and not cancel_errors and not unclosed and not close_errors and not pending

        return {
            "venue": self.venue_name,
            "status": "flattened" if fully_flat else "flatten_incomplete",
            "flattened": fully_flat,
            "reason": reason,
            "health": self._health.value,
            "cancelled_orders": cancelled,
            "cancel_errors": cancel_errors,
            "cancel_error_count": len(cancel_errors),
            "open_order_count": len(open_orders) if open_orders is not None else None,
            "pending_intent_count": len(pending),
            "closed_orders": closed_orders,
            "close_errors": close_errors,
            "unclosed": unclosed,
            "flatten_left": flatten_left,
        }

    def snapshot(self) -> vs.VenueSnapshot:
        """Build a CrossVenueRiskBook VenueSnapshot from this adapter's independent margin pool."""
        acct = self.transport.account_summary()
        return vs.VenueSnapshot(
            venue=self.venue_name,
            equity_usd=float(acct["equity_usd"]),
            margin_used_usd=float(acct["margin_used_usd"]),
            positions_usd=dict(acct.get("positions_usd") or {}),
            health=self.health(),
        )


# ------------------------------------------------------------------------------------------------ Venue Factories


def make_binance_adapter(
    journal: vs.SentJournal,
    transport: Any = None,
    health_state: vs.VenueHealth = vs.VenueHealth.UP,
    paper_only: bool = True,
    allow_live: bool = False,
) -> ProfiledCexAdapter:
    return ProfiledCexAdapter(
        venue_name="binance",
        journal=journal,
        transport=transport,
        health_state=health_state,
        paper_only=paper_only,
        allow_live=allow_live,
    )


def make_bybit_adapter(
    journal: vs.SentJournal,
    transport: Any = None,
    health_state: vs.VenueHealth = vs.VenueHealth.UP,
    paper_only: bool = True,
    allow_live: bool = False,
) -> ProfiledCexAdapter:
    return ProfiledCexAdapter(
        venue_name="bybit",
        journal=journal,
        transport=transport,
        health_state=health_state,
        paper_only=paper_only,
        allow_live=allow_live,
    )


def make_okx_adapter(
    journal: vs.SentJournal,
    transport: Any = None,
    health_state: vs.VenueHealth = vs.VenueHealth.UP,
    paper_only: bool = True,
    allow_live: bool = False,
) -> ProfiledCexAdapter:
    return ProfiledCexAdapter(
        venue_name="okx",
        journal=journal,
        transport=transport,
        health_state=health_state,
        paper_only=paper_only,
        allow_live=allow_live,
    )


def make_deribit_adapter(
    journal: vs.SentJournal,
    transport: Any = None,
    health_state: vs.VenueHealth = vs.VenueHealth.UP,
    paper_only: bool = True,
    allow_live: bool = False,
) -> ProfiledCexAdapter:
    return ProfiledCexAdapter(
        venue_name="deribit",
        journal=journal,
        transport=transport,
        health_state=health_state,
        paper_only=paper_only,
        allow_live=allow_live,
    )


# ------------------------------------------------------------------------------------------------ Multi-Venue Desk Router


class MultiVenueDeskRouter:
    """Coordinates a CrossVenueRiskBook across Hyperliquid/Intafaced/Binance/Bybit/OKX/Deribit adapters
    with fault-tolerant halt_all() and flatten_all() fan-out."""

    def __init__(
        self,
        adapters: Union[Sequence[vs.MultiVenueAdapter], Mapping[str, vs.MultiVenueAdapter]] = (),
        risk_book: Optional[vs.CrossVenueRiskBook] = None,
        shared_journal: Optional[vs.SentJournal] = None,
    ):
        self.adapters: Dict[str, vs.MultiVenueAdapter] = {}
        self.risk_book: vs.CrossVenueRiskBook = risk_book or vs.CrossVenueRiskBook()
        self.shared_journal: Optional[vs.SentJournal] = shared_journal
        self.halted: bool = False
        self.halt_reason: Optional[str] = None

        items = adapters.values() if isinstance(adapters, Mapping) else adapters
        for ad in items:
            self.register(ad)

    def register(self, adapter: vs.MultiVenueAdapter) -> None:
        if adapter.venue_name in self.adapters:
            raise ValueError(f"adapter for venue {adapter.venue_name!r} already registered")
        self.adapters[adapter.venue_name] = adapter

    def get(self, venue_name: str) -> vs.MultiVenueAdapter:
        try:
            return self.adapters[venue_name]
        except KeyError:
            raise KeyError(f"venue {venue_name!r} not registered; available: {', '.join(sorted(self.adapters))}") from None

    def venues(self) -> List[str]:
        return list(self.adapters.keys())

    def _journal_for(self, adapter: vs.MultiVenueAdapter, journal: Optional[vs.SentJournal]) -> vs.SentJournal:
        if journal is not None:
            return journal
        ad_journal = getattr(adapter, "journal", None)
        if isinstance(ad_journal, vs.SentJournal):
            return ad_journal
        if self.shared_journal is not None:
            return self.shared_journal
        raise ValueError(f"no SentJournal available for venue {adapter.venue_name!r}")

    def health_summary(self) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for name, ad in self.adapters.items():
            try:
                out[name] = ad.health().value
            except Exception as e:
                out[name] = f"error:{type(e).__name__}"
        return out

    def snapshots(self, extra_snapshots: Optional[Sequence[vs.VenueSnapshot]] = None) -> List[vs.VenueSnapshot]:
        snaps: List[vs.VenueSnapshot] = []
        seen: set[str] = set()
        for name, ad in self.adapters.items():
            snap_fn = getattr(ad, "snapshot", None)
            if callable(snap_fn):
                try:
                    snaps.append(snap_fn())
                    seen.add(name)
                except Exception:
                    snaps.append(vs.VenueSnapshot(venue=name, equity_usd=0.0, margin_used_usd=0.0, health=vs.VenueHealth.HALTED))
                    seen.add(name)
        if extra_snapshots:
            for s in extra_snapshots:
                if s.venue not in seen:
                    snaps.append(s)
                    seen.add(s.venue)
        return snaps

    def risk_summary(self, snapshots: Optional[Sequence[vs.VenueSnapshot]] = None) -> Dict[str, Any]:
        snaps = list(snapshots) if snapshots is not None else self.snapshots()
        return self.risk_book.summarize(snaps)

    def route_order(
        self,
        venue_name: str,
        cycle_id: str,
        coin: str,
        side: str,
        qty: float,
        limit_px: float,
        reduce_only: bool = False,
        leg: str = "",
        tif: Optional[str] = None,
        journal: Optional[vs.SentJournal] = None,
    ) -> Tuple[bool, str, Optional[vs.OrderLookup]]:
        """Route a single order through router halt gate, venue health gate, and durable SentJournal."""
        if self.halted and not reduce_only:
            return False, "openings_blocked_router_halted", None
        adapter = self.get(venue_name)
        if tif is None:
            tif = adapter.default_routed_tif
        if isinstance(adapter, ProfiledCexAdapter) and journal is None:
            return adapter.submit_order(
                cycle_id=cycle_id,
                coin=coin,
                side=side,
                qty=qty,
                limit_px=limit_px,
                reduce_only=reduce_only,
                leg=leg,
                tif=tif if tif is not None else "IOC",
            )
        target_journal = self._journal_for(adapter, journal)
        return vs.submit_idempotent(
            adapter=adapter,
            journal=target_journal,
            cycle_id=cycle_id,
            coin=coin,
            side=side,
            qty=qty,
            limit_px=limit_px,
            reduce_only=reduce_only,
            leg=leg,
            tif=tif,
        )

    def reconcile_all(self, journal: Optional[vs.SentJournal] = None) -> Dict[str, Dict[str, Any]]:
        """Fault-tolerant reconciliation across all registered venues."""
        results: Dict[str, Dict[str, Any]] = {}
        for name, ad in self.adapters.items():
            try:
                j = self._journal_for(ad, journal)
                resolved = vs.reconcile_unknown(ad, j)
                results[name] = {"ok": True, "resolved": resolved}
            except Exception as e:
                results[name] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        return results

    def halt_all(self, reason: str) -> Dict[str, Dict[str, Any]]:
        """Fault-tolerant HALT fan-out: one failing venue NEVER stops remaining venues from halting."""
        self.halted = True
        self.halt_reason = reason
        return self.risk_book.fanout_halt(list(self.adapters.values()), reason)

    def flatten_all(self, reason: str) -> Dict[str, Dict[str, Any]]:
        """Fault-tolerant FLATTEN fan-out: one failing venue NEVER stops remaining venues from flattening."""
        self.halted = True
        self.halt_reason = reason
        return self.risk_book.fanout_flatten(list(self.adapters.values()), reason)
