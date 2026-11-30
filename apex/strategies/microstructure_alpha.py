"""Multi-Horizon Order-Flow Imbalance (OFI), Causal VPIN & Adverse-Selection-Protected Maker Alpha Engine.

Why (docs/pending/STRAT_MICROSTRUCTURE_ALPHA.md; docs/GROUND_TRUTH.md §1.1, §5, §6):
  - APEX Alpha Wave 1 (`carry_maker24`) proved that passive ALO execution captures +5.15 bp
    median savings vs. immediate taker (3.0 bp maker/taker fee edge + spread + avoided impact),
    but suffered a -0.19 bp mean because unbounded chasing into informed sweeps created a
    short-gamma adverse-selection right tail.
  - This module combines three strictly causal microstructure signals:
      1. Exact multi-level Cont-Kukanov-Stoikov Order-Flow Imbalance (`OFI_k`) across L1/L3/L5.
      2. Strictly causal Volume-Synchronized Probability of Informed Trading (`CausalVPIN`)
         with exact multi-bucket trade splitting and WebSocket `tid` replay deduplication.
      3. Multi-level volume-weighted micro-price skew and bounded directional alpha score
         `[-1, +1]` with explicit `event_ms` vs. `recv_ms` clock separation and `30 s`
         stale-quote exclusion.
  - `SmartPassiveExecutor` and `simulate_smart_passive_execution` use these causal signals
    with realistic FIFO queue-position fills and venue-exact fee schedules (Hyperliquid perp
    `1.5 / 4.5 bp`, HIP-3 growth `0.3 / 0.9 bp`, HIP-3 standard `3.0 / 9.0 bp`, Intafaced
    house MM `0.0 / 4.5 bp`) to post ALO when flow is balanced, widen/skew under mild
    pick-off toxicity, and abort chasing / cross early (or defer) when adverse drift exceeds
    the exact fee-differential threshold `(taker_fee_bp - maker_fee_bp) + half_spread_bp`.

Pure causal Python (stdlib + numpy only). ZERO network calls, ZERO file I/O, ZERO signing.
"""
from __future__ import annotations

import bisect
from collections import deque
from dataclasses import dataclass
import math
from typing import Deque, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

import numpy as np

# ---------------------------------------------------------------------------
# Venue fee schedules & microstructure constants (docs/GROUND_TRUTH.md §1.1)
# ---------------------------------------------------------------------------

BP_DIVISOR = 10_000.0
DEFAULT_MAX_AGE_MS = 30_000

HL_PERP_MAKER_BP = 1.5
HL_PERP_TAKER_BP = 4.5
HL_PERP_SLIP_BP = 2.0

HIP3_GROWTH_MAKER_BP = 0.3
HIP3_GROWTH_TAKER_BP = 0.9
HIP3_GROWTH_SLIP_BP = 1.0

HIP3_STANDARD_MAKER_BP = 3.0
HIP3_STANDARD_TAKER_BP = 9.0
HIP3_STANDARD_SLIP_BP = 1.0

INTAFACED_HOUSE_MAKER_BP = 0.0
INTAFACED_EXT_HEDGE_TAKER_BP = 4.5

_EPS = 1e-12


@dataclass(frozen=True)
class FeeSchedule:
    """Immutable venue fee & slippage schedule in basis points."""

    venue: str
    maker_fee_bp: float
    taker_fee_bp: float
    taker_slip_bp: float = HL_PERP_SLIP_BP

    @property
    def fee_diff_bp(self) -> float:
        """Gross fee advantage of passive maker over aggressive taker (bp)."""
        return self.taker_fee_bp - self.maker_fee_bp

    def abort_threshold_bp(self, half_spread_bp: float) -> float:
        """Exact fee-differential threshold: `(taker_bp - maker_bp) + half_spread_bp`."""
        return self.fee_diff_bp + max(0.0, float(half_spread_bp))


HL_PERP_FEES = FeeSchedule(
    venue="hyperliquid_perp",
    maker_fee_bp=HL_PERP_MAKER_BP,
    taker_fee_bp=HL_PERP_TAKER_BP,
    taker_slip_bp=HL_PERP_SLIP_BP,
)
HIP3_GROWTH_FEES = FeeSchedule(
    venue="hyperliquid_hip3_growth",
    maker_fee_bp=HIP3_GROWTH_MAKER_BP,
    taker_fee_bp=HIP3_GROWTH_TAKER_BP,
    taker_slip_bp=HIP3_GROWTH_SLIP_BP,
)
HIP3_STANDARD_FEES = FeeSchedule(
    venue="hyperliquid_hip3_standard",
    maker_fee_bp=HIP3_STANDARD_MAKER_BP,
    taker_fee_bp=HIP3_STANDARD_TAKER_BP,
    taker_slip_bp=HIP3_STANDARD_SLIP_BP,
)
INTAFACED_HOUSE_MM_FEES = FeeSchedule(
    venue="intafaced_house_mm",
    maker_fee_bp=INTAFACED_HOUSE_MAKER_BP,
    taker_fee_bp=INTAFACED_EXT_HEDGE_TAKER_BP,
    taker_slip_bp=HL_PERP_SLIP_BP,
)

FEE_SCHEDULES: Dict[str, FeeSchedule] = {
    "hyperliquid_perp": HL_PERP_FEES,
    "hyperliquid_hip3_growth": HIP3_GROWTH_FEES,
    "hyperliquid_hip3_standard": HIP3_STANDARD_FEES,
    "intafaced_house_mm": INTAFACED_HOUSE_MM_FEES,
}


# ---------------------------------------------------------------------------
# Immutable market data dataclasses with explicit event_ms / recv_ms clocks
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OrderBookSnapshot:
    """Multi-level L2 order book snapshot (bids descending, asks ascending)."""

    event_ms: int
    bids: Tuple[Tuple[float, float], ...]
    asks: Tuple[Tuple[float, float], ...]
    recv_ms: Optional[int] = None
    coin: str = ""

    @property
    def effective_recv_ms(self) -> int:
        return int(self.event_ms if self.recv_ms is None else self.recv_ms)

    @property
    def best_bid(self) -> float:
        return float(self.bids[0][0]) if self.bids else float("nan")

    @property
    def best_bid_sz(self) -> float:
        return float(self.bids[0][1]) if self.bids else 0.0

    @property
    def best_ask(self) -> float:
        return float(self.asks[0][0]) if self.asks else float("nan")

    @property
    def best_ask_sz(self) -> float:
        return float(self.asks[0][1]) if self.asks else 0.0

    @property
    def is_valid(self) -> bool:
        if not self.bids or not self.asks:
            return False
        b, bsz = self.best_bid, self.best_bid_sz
        a, asz = self.best_ask, self.best_ask_sz
        return (
            math.isfinite(b)
            and math.isfinite(a)
            and math.isfinite(bsz)
            and math.isfinite(asz)
            and b > 0.0
            and a > b
            and bsz >= 0.0
            and asz >= 0.0
        )

    @property
    def mid(self) -> float:
        return 0.5 * (self.best_bid + self.best_ask)

    @property
    def spread(self) -> float:
        return self.best_ask - self.best_bid

    @property
    def spread_bp(self) -> float:
        m = self.mid
        return (self.spread / m) * BP_DIVISOR if m > 0.0 else float("nan")

    @property
    def half_spread_bp(self) -> float:
        return 0.5 * self.spread_bp


@dataclass(frozen=True)
class BBOSnapshot:
    """BBO snapshot (optionally enriched with deeper L2-L5 bid/ask levels)."""

    event_ms: int
    bid: float
    bid_sz: float
    ask: float
    ask_sz: float
    recv_ms: Optional[int] = None
    bids: Tuple[Tuple[float, float], ...] = ()
    asks: Tuple[Tuple[float, float], ...] = ()
    coin: str = ""

    @property
    def effective_recv_ms(self) -> int:
        return int(self.event_ms if self.recv_ms is None else self.recv_ms)

    @property
    def best_bid(self) -> float:
        return float(self.bid)

    @property
    def best_bid_sz(self) -> float:
        return float(self.bid_sz)

    @property
    def best_ask(self) -> float:
        return float(self.ask)

    @property
    def best_ask_sz(self) -> float:
        return float(self.ask_sz)

    @property
    def is_valid(self) -> bool:
        return (
            math.isfinite(self.bid)
            and math.isfinite(self.ask)
            and math.isfinite(self.bid_sz)
            and math.isfinite(self.ask_sz)
            and self.bid > 0.0
            and self.ask > self.bid
            and self.bid_sz >= 0.0
            and self.ask_sz >= 0.0
        )

    @property
    def mid(self) -> float:
        return 0.5 * (self.bid + self.ask)

    @property
    def spread(self) -> float:
        return self.ask - self.bid

    @property
    def spread_bp(self) -> float:
        m = self.mid
        return (self.spread / m) * BP_DIVISOR if m > 0.0 else float("nan")

    @property
    def half_spread_bp(self) -> float:
        return 0.5 * self.spread_bp


@dataclass(frozen=True)
class TradeEvent:
    """Signed trade print with explicit exchange event time and receipt time."""

    event_ms: int
    price: float
    size: float
    side: int  # +1 buyer-initiated (lifted ask), -1 seller-initiated (hit bid), 0 unknown
    recv_ms: Optional[int] = None
    tid: Optional[int] = None
    coin: str = ""

    @property
    def effective_recv_ms(self) -> int:
        return int(self.event_ms if self.recv_ms is None else self.recv_ms)


@dataclass(frozen=True)
class TapeEvent:
    """Unified causal tape event carrying BBO/depth and optional trade print."""

    event_ms: int
    bid: float
    bid_sz: float
    ask: float
    ask_sz: float
    recv_ms: Optional[int] = None
    bids: Tuple[Tuple[float, float], ...] = ()
    asks: Tuple[Tuple[float, float], ...] = ()
    trade_px: Optional[float] = None
    trade_sz: float = 0.0
    trade_side: int = 0  # +1 buyer-initiated, -1 seller-initiated, 0 quote-only
    tid: Optional[int] = None
    coin: str = ""

    @property
    def effective_recv_ms(self) -> int:
        return int(self.event_ms if self.recv_ms is None else self.recv_ms)

    @property
    def best_bid(self) -> float:
        return float(self.bid)

    @property
    def best_bid_sz(self) -> float:
        return float(self.bid_sz)

    @property
    def best_ask(self) -> float:
        return float(self.ask)

    @property
    def best_ask_sz(self) -> float:
        return float(self.ask_sz)

    @property
    def is_valid(self) -> bool:
        return (
            math.isfinite(self.bid)
            and math.isfinite(self.ask)
            and math.isfinite(self.bid_sz)
            and math.isfinite(self.ask_sz)
            and self.bid > 0.0
            and self.ask > self.bid
            and self.bid_sz >= 0.0
            and self.ask_sz >= 0.0
        )

    @property
    def mid(self) -> float:
        return 0.5 * (self.bid + self.ask)

    @property
    def spread(self) -> float:
        return self.ask - self.bid

    @property
    def spread_bp(self) -> float:
        m = self.mid
        return (self.spread / m) * BP_DIVISOR if m > 0.0 else float("nan")

    @property
    def half_spread_bp(self) -> float:
        return 0.5 * self.spread_bp


BookInput = Union[OrderBookSnapshot, BBOSnapshot, TapeEvent, Mapping[str, object]]
QuoteSnapshot = Union[BBOSnapshot, OrderBookSnapshot, TapeEvent]


# ---------------------------------------------------------------------------
# Tick rounding & post-only ALO price safety (docs/GROUND_TRUTH.md §1.1)
# ---------------------------------------------------------------------------


def hl_tick(px: float) -> float:
    """Hyperliquid 5-significant-figure tick size: `10^(floor(log10(px)) - 4)`."""
    if not math.isfinite(px) or px <= 0.0:
        raise ValueError(f"invalid price for tick calculation: {px!r}")
    return 10.0 ** (math.floor(math.log10(px)) - 4)


def passive_limit_price(
    side: int,
    bid: float,
    ask: float,
    *,
    tick_size: Optional[float] = None,
    offset_bp: float = 0.0,
) -> float:
    """Strict post-only (ALO) limit price quantized to tick and never reaching opposing touch.

    Parameters
    ----------
    side : int
        `+1` for passive buy (strictly `< ask`), `-1` for passive sell (strictly `> bid`).
    bid, ask : float
        Current valid uncrossed BBO (`0 < bid < ask`).
    tick_size : Optional[float]
        Explicit tick increment; defaults to Hyperliquid 5-sig-fig `hl_tick(mid)`.
    offset_bp : float
        Non-negative defensive step-back behind touch in basis points (buy steps lower,
        sell steps higher).
    """
    if side not in (1, -1):
        raise ValueError("side must be +1 or -1")
    if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0.0 and ask > bid):
        raise ValueError(f"invalid uncrossed BBO: bid={bid!r}, ask={ask!r}")
    if not math.isfinite(offset_bp) or offset_bp < 0.0:
        raise ValueError(f"offset_bp must be finite and >= 0, got {offset_bp!r}")

    mid = 0.5 * (bid + ask)
    t = hl_tick(mid) if tick_size is None else float(tick_size)
    if not math.isfinite(t) or t <= 0.0:
        raise ValueError(f"invalid tick_size: {t!r}")

    if side > 0:
        raw_px = bid * (1.0 - offset_bp / BP_DIVISOR)
        px = math.floor(raw_px / t + 1e-12) * t
        max_alo = math.ceil(ask / t - 1e-12) * t - t
        if px >= ask - 1e-12 * max(1.0, ask):
            px = min(px, max_alo)
        if px >= ask:
            px = ask - t
        px = max(t, px)
        return round(px, 10)

    raw_px = ask * (1.0 + offset_bp / BP_DIVISOR)
    px = math.ceil(raw_px / t - 1e-12) * t
    min_alo = math.floor(bid / t + 1e-12) * t + t
    if px <= bid + 1e-12 * max(1.0, bid):
        px = max(px, min_alo)
    if px <= bid:
        px = bid + t
    return round(px, 10)


# ---------------------------------------------------------------------------
# 1. Exact Multi-Level Cont-Kukanov-Stoikov Order-Flow Imbalance (OFI_k)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OFIResult:
    """Exact multi-level Cont-Kukanov-Stoikov order-flow imbalance between two book updates."""

    levels: int
    level_ofi: Tuple[float, ...]
    bid_flow: Tuple[float, ...]
    ask_flow: Tuple[float, ...]
    ofi_l1: float
    ofi_l3: float
    ofi_l5: float
    total_ofi: float
    weighted_ofi: float
    total_depth_scale: float
    weighted_depth_scale: float
    normalized_ofi: float  # strictly bounded in [-1.0, +1.0]


def _px_eq(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-12 * max(1.0, abs(a), abs(b))


def _default_level_weights(levels: int, decay: float = 0.5) -> Tuple[float, ...]:
    raw = [decay**i for i in range(levels)]
    s = sum(raw)
    return tuple(x / s for x in raw)


def _extract_book_levels(
    book: BookInput,
    levels: int,
) -> Tuple[Tuple[Tuple[float, float], ...], Tuple[Tuple[float, float], ...]]:
    """Extract up to `levels` `(price, size)` pairs for bids and asks."""
    if isinstance(book, OrderBookSnapshot):
        raw_bids = book.bids[:levels]
        raw_asks = book.asks[:levels]
    elif isinstance(book, (BBOSnapshot, TapeEvent)):
        raw_bids = book.bids[:levels] if book.bids else ((book.bid, book.bid_sz),)
        raw_asks = book.asks[:levels] if book.asks else ((book.ask, book.ask_sz),)
    elif isinstance(book, Mapping):
        if "bids" in book and "asks" in book:
            raw_bids = tuple(book["bids"])[:levels]  # type: ignore[arg-type]
            raw_asks = tuple(book["asks"])[:levels]  # type: ignore[arg-type]
        elif "bid" in book and "ask" in book:
            raw_bids = ((float(book["bid"]), float(book.get("bid_sz", 0.0))),)  # type: ignore[arg-type]
            raw_asks = ((float(book["ask"]), float(book.get("ask_sz", 0.0))),)  # type: ignore[arg-type]
        else:
            raise ValueError("book mapping must contain ('bids', 'asks') or ('bid', 'ask')")
    else:
        raise TypeError(f"unsupported book type: {type(book).__name__}")

    def _clean(side_levels: Sequence[Sequence[float]]) -> Tuple[Tuple[float, float], ...]:
        out: List[Tuple[float, float]] = []
        for entry in side_levels:
            px = float(entry[0])
            sz = float(entry[1])
            if not (math.isfinite(px) and math.isfinite(sz) and px > 0.0 and sz >= 0.0):
                raise ValueError(f"invalid book level (px={px!r}, sz={sz!r})")
            out.append((px, sz))
        return tuple(out)

    return _clean(raw_bids), _clean(raw_asks)


def compute_ofi(
    prev_book: BookInput,
    curr_book: BookInput,
    levels: int = 5,
    *,
    level_weights: Optional[Sequence[float]] = None,
) -> OFIResult:
    """Compute exact multi-level Cont-Kukanov-Stoikov Order-Flow Imbalance across `levels`.

    For each level `m = 1..levels`:
      - Bid increment `e_b`: `+q_curr` if `P_curr > P_prev`, `q_curr - q_prev` if equal,
        `-q_prev` if `P_curr < P_prev`.
      - Ask increment `e_a`: `-q_prev` if `P_curr > P_prev` (ask lifted), `q_curr - q_prev`
        if equal, `+q_curr` if `P_curr < P_prev` (lower ask posted).
      - `OFI_m = e_b - e_a` (`> 0` net buying pressure, `< 0` net selling pressure).
    """
    if levels < 1:
        raise ValueError("levels must be >= 1")

    prev_bids, prev_asks = _extract_book_levels(prev_book, levels)
    curr_bids, curr_asks = _extract_book_levels(curr_book, levels)

    if level_weights is None:
        weights = _default_level_weights(levels)
    else:
        if len(level_weights) != levels:
            raise ValueError(f"level_weights length {len(level_weights)} != levels {levels}")
        w_vals = [float(w) for w in level_weights]
        if any(not math.isfinite(w) or w <= 0.0 for w in w_vals):
            raise ValueError("all level_weights must be finite and > 0")
        w_sum = sum(w_vals)
        weights = tuple(w / w_sum for w in w_vals)

    bid_flows: List[float] = []
    ask_flows: List[float] = []
    level_ofis: List[float] = []
    level_depths: List[float] = []

    for k in range(levels):
        pb = prev_bids[k] if k < len(prev_bids) else None
        cb = curr_bids[k] if k < len(curr_bids) else None
        if pb is None and cb is None:
            e_b, d_b = 0.0, 0.0
        elif pb is None and cb is not None:
            e_b, d_b = cb[1], cb[1]
        elif pb is not None and cb is None:
            e_b, d_b = -pb[1], pb[1]
        else:
            assert pb is not None and cb is not None
            d_b = pb[1] + cb[1]
            if _px_eq(cb[0], pb[0]):
                e_b = cb[1] - pb[1]
            elif cb[0] > pb[0]:
                e_b = cb[1]
            else:
                e_b = -pb[1]

        pa = prev_asks[k] if k < len(prev_asks) else None
        ca = curr_asks[k] if k < len(curr_asks) else None
        if pa is None and ca is None:
            e_a, d_a = 0.0, 0.0
        elif pa is None and ca is not None:
            e_a, d_a = ca[1], ca[1]
        elif pa is not None and ca is None:
            e_a, d_a = -pa[1], pa[1]
        else:
            assert pa is not None and ca is not None
            d_a = pa[1] + ca[1]
            if _px_eq(ca[0], pa[0]):
                e_a = ca[1] - pa[1]
            elif ca[0] > pa[0]:
                e_a = -pa[1]
            else:
                e_a = ca[1]

        bid_flows.append(e_b)
        ask_flows.append(e_a)
        level_ofis.append(e_b - e_a)
        level_depths.append(d_b + d_a)

    ofi_l1 = level_ofis[0]
    ofi_l3 = sum(level_ofis[: min(3, levels)])
    ofi_l5 = sum(level_ofis[: min(5, levels)])
    total_ofi = sum(level_ofis)
    weighted_ofi = sum(w * x for w, x in zip(weights, level_ofis))
    total_depth_scale = sum(level_depths)
    weighted_depth_scale = sum(w * d for w, d in zip(weights, level_depths))

    if weighted_depth_scale > 0.0:
        norm = max(-1.0, min(1.0, weighted_ofi / weighted_depth_scale))
    else:
        norm = 0.0

    return OFIResult(
        levels=levels,
        level_ofi=tuple(level_ofis),
        bid_flow=tuple(bid_flows),
        ask_flow=tuple(ask_flows),
        ofi_l1=ofi_l1,
        ofi_l3=ofi_l3,
        ofi_l5=ofi_l5,
        total_ofi=total_ofi,
        weighted_ofi=weighted_ofi,
        total_depth_scale=total_depth_scale,
        weighted_depth_scale=weighted_depth_scale,
        normalized_ofi=norm,
    )


# ---------------------------------------------------------------------------
# 2. Strictly Causal Volume-Bucket VPIN Estimator (CausalVPIN)
# ---------------------------------------------------------------------------


class CausalVPIN:
    """Incremental strictly causal Volume-Synchronized Probability of Informed Trading (VPIN).

    Splits signed trades causally into equal-volume buckets of size `bucket_vol` and evaluates
    toxicity in `[0.0, 1.0]` over the trailing `n_buckets` completed buckets. Recomputes sums
    directly over the bounded deque for zero floating-point drift and exact determinism.
    Deduplicates WebSocket reconnect replay prints when `tid` is supplied.
    """

    def __init__(
        self,
        bucket_vol: float,
        n_buckets: int = 50,
        *,
        min_buckets: int = 1,
    ) -> None:
        if not math.isfinite(bucket_vol) or bucket_vol <= 0.0:
            raise ValueError(f"bucket_vol must be finite and > 0, got {bucket_vol!r}")
        if n_buckets < 1:
            raise ValueError(f"n_buckets must be >= 1, got {n_buckets!r}")
        if min_buckets < 1 or min_buckets > n_buckets:
            raise ValueError(f"min_buckets must satisfy 1 <= min_buckets <= n_buckets, got {min_buckets!r}")

        self.bucket_vol: float = float(bucket_vol)
        self.n_buckets: int = int(n_buckets)
        self.min_buckets: int = int(min_buckets)

        self._buckets: Deque[Tuple[float, float]] = deque(maxlen=self.n_buckets)
        self._cur_buy: float = 0.0
        self._cur_sell: float = 0.0
        self._total_completed: int = 0
        self._total_volume: float = 0.0
        self._seen_tids: Set[int] = set()
        self._last_price: Optional[float] = None
        self._last_tick_side: int = 0

    def reset(self) -> None:
        """Clear all accumulated causal state."""
        self._buckets.clear()
        self._cur_buy = 0.0
        self._cur_sell = 0.0
        self._total_completed = 0
        self._total_volume = 0.0
        self._seen_tids.clear()
        self._last_price = None
        self._last_tick_side = 0

    def copy(self) -> "CausalVPIN":
        """Create an independent deep copy of current causal state."""
        clone = CausalVPIN(self.bucket_vol, self.n_buckets, min_buckets=self.min_buckets)
        clone._buckets = deque(self._buckets, maxlen=self.n_buckets)
        clone._cur_buy = self._cur_buy
        clone._cur_sell = self._cur_sell
        clone._total_completed = self._total_completed
        clone._total_volume = self._total_volume
        clone._seen_tids = set(self._seen_tids)
        clone._last_price = self._last_price
        clone._last_tick_side = self._last_tick_side
        return clone

    @property
    def completed_buckets(self) -> int:
        return self._total_completed

    @property
    def window_buckets(self) -> int:
        return len(self._buckets)

    @property
    def total_volume(self) -> float:
        return self._total_volume

    @property
    def is_warm(self) -> bool:
        return len(self._buckets) >= self.n_buckets

    @property
    def vpin(self) -> float:
        """Exact completed-bucket VPIN in `[0.0, 1.0]` (0.0 until `min_buckets` completed)."""
        k = len(self._buckets)
        if k < self.min_buckets:
            return 0.0
        imb_sum = sum(abs(b - s) for b, s in self._buckets)
        val = imb_sum / (k * self.bucket_vol)
        return max(0.0, min(1.0, val))

    @property
    def vpin_instant(self) -> float:
        """Continuous partial-bucket-aware VPIN in `[0.0, 1.0]` for low-latency execution."""
        k = len(self._buckets)
        cur_vol = self._cur_buy + self._cur_sell
        cur_imb = abs(self._cur_buy - self._cur_sell)
        if k == 0:
            return max(0.0, min(1.0, cur_imb / self.bucket_vol))
        imb_sum = sum(abs(b - s) for b, s in self._buckets)
        if k < self.n_buckets:
            denom = k * self.bucket_vol + cur_vol
            return max(0.0, min(1.0, (imb_sum + cur_imb) / denom)) if denom > 0.0 else 0.0
        oldest_imb = abs(self._buckets[0][0] - self._buckets[0][1])
        frac = min(1.0, cur_vol / self.bucket_vol)
        val = (imb_sum - frac * oldest_imb + cur_imb) / (self.n_buckets * self.bucket_vol)
        return max(0.0, min(1.0, val))

    @property
    def signed_imbalance(self) -> float:
        """Signed directional volume imbalance in `[-1.0, +1.0]` (+1 buy-dominated, -1 sell-dominated)."""
        k = len(self._buckets)
        if k > 0:
            signed_sum = sum(b - s for b, s in self._buckets)
            return max(-1.0, min(1.0, signed_sum / (k * self.bucket_vol)))
        return max(-1.0, min(1.0, (self._cur_buy - self._cur_sell) / self.bucket_vol))

    @property
    def signed_imbalance_instant(self) -> float:
        """Continuous partial-bucket-aware signed imbalance in `[-1.0, +1.0]`."""
        k = len(self._buckets)
        cur_vol = self._cur_buy + self._cur_sell
        cur_signed = self._cur_buy - self._cur_sell
        if k == 0:
            return max(-1.0, min(1.0, cur_signed / self.bucket_vol))
        signed_sum = sum(b - s for b, s in self._buckets)
        if k < self.n_buckets:
            denom = k * self.bucket_vol + cur_vol
            return max(-1.0, min(1.0, (signed_sum + cur_signed) / denom)) if denom > 0.0 else 0.0
        oldest_signed = self._buckets[0][0] - self._buckets[0][1]
        frac = min(1.0, cur_vol / self.bucket_vol)
        val = (signed_sum - frac * oldest_signed + cur_signed) / (self.n_buckets * self.bucket_vol)
        return max(-1.0, min(1.0, val))

    def _resolve_side(self, side: int, price: Optional[float]) -> int:
        if side > 0:
            eff_side = 1
        elif side < 0:
            eff_side = -1
        else:
            eff_side = 0
            if price is not None and math.isfinite(price):
                if self._last_price is not None:
                    if price > self._last_price + _EPS:
                        self._last_tick_side = 1
                    elif price < self._last_price - _EPS:
                        self._last_tick_side = -1
                eff_side = self._last_tick_side
        if price is not None and math.isfinite(price):
            self._last_price = float(price)
        return eff_side

    def update(
        self,
        size: float,
        side: int,
        *,
        price: Optional[float] = None,
        event_ms: Optional[int] = None,
        tid: Optional[int] = None,
    ) -> float:
        """Ingest one trade print causally and return updated completed-bucket VPIN."""
        _ = event_ms  # preserved for clock-annotated callers; volume clock is strictly trade-driven
        if tid is not None:
            if tid in self._seen_tids:
                return self.vpin
            self._seen_tids.add(tid)

        if not math.isfinite(size) or size <= 0.0:
            return self.vpin

        eff_side = self._resolve_side(side, price)
        rem = float(size)
        self._total_volume += rem
        v = self.bucket_vol
        tol = 1e-12 * v

        # Fill partial active bucket first if partially populated
        cur_vol = self._cur_buy + self._cur_sell
        if cur_vol > 0.0:
            space = v - cur_vol
            take = rem if rem < space else space
            if eff_side > 0:
                self._cur_buy += take
            elif eff_side < 0:
                self._cur_sell += take
            else:
                self._cur_buy += 0.5 * take
                self._cur_sell += 0.5 * take
            rem -= take
            if self._cur_buy + self._cur_sell >= v - tol:
                self._buckets.append((self._cur_buy, self._cur_sell))
                self._total_completed += 1
                self._cur_buy = 0.0
                self._cur_sell = 0.0

        # Fast-path any number of complete full buckets from a single large sweep
        if rem >= v - tol:
            full = int(math.floor((rem + tol) / v))
            if full > 0:
                rem = max(0.0, rem - full * v)
                if eff_side > 0:
                    full_bucket = (v, 0.0)
                elif eff_side < 0:
                    full_bucket = (0.0, v)
                else:
                    full_bucket = (0.5 * v, 0.5 * v)
                n_push = min(full, self.n_buckets)
                for _ in range(n_push):
                    self._buckets.append(full_bucket)
                self._total_completed += full

        # Store residual partial volume in the new active bucket
        if rem > tol:
            if eff_side > 0:
                self._cur_buy += rem
            elif eff_side < 0:
                self._cur_sell += rem
            else:
                self._cur_buy += 0.5 * rem
                self._cur_sell += 0.5 * rem

        return self.vpin

    def update_trade(self, trade: TradeEvent) -> float:
        """Ingest one `TradeEvent` causally and return updated VPIN."""
        return self.update(
            trade.size,
            trade.side,
            price=trade.price,
            event_ms=trade.event_ms,
            tid=trade.tid,
        )

    def update_batch(self, trades: Sequence[TradeEvent]) -> np.ndarray:
        """Process a causal sequence of trades and return VPIN after each trade."""
        out = np.empty(len(trades), dtype=np.float64)
        for i, tr in enumerate(trades):
            out[i] = self.update_trade(tr)
        return out


# ---------------------------------------------------------------------------
# 3. Multi-Horizon Micro-Price, OFI & VPIN Alpha Signal
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MicrostructureSignal:
    """Strictly causal microstructure alpha and toxicity reading at `as_of_ms`."""

    as_of_ms: int
    latest_quote_event_ms: Optional[int]
    quote_age_ms: Optional[int]
    valid: bool
    is_stale: bool
    alpha_score: float  # strictly bounded in [-1.0, +1.0]
    ofi_short: float
    ofi_medium: float
    ofi_long: float
    ofi_multi: float
    microprice: float
    mid: float
    spread_bp: float
    microprice_skew: float  # strictly bounded in [-1.0, +1.0]
    microprice_drift_bp: float
    vpin: float  # strictly bounded in [0.0, 1.0]
    vpin_signed: float  # strictly bounded in [-1.0, +1.0]
    toxic_flag: bool
    toxicity_regime: str  # "low" | "elevated" | "toxic" | "stale"
    n_fresh_quotes: int
    n_trades: int


def _weighted_book_imbalance(book: QuoteSnapshot, levels: int) -> float:
    bids, asks = _extract_book_levels(book, levels)
    weights = _default_level_weights(levels)
    num = 0.0
    den = 0.0
    for k in range(levels):
        qb = bids[k][1] if k < len(bids) else 0.0
        qa = asks[k][1] if k < len(asks) else 0.0
        w = weights[k]
        num += w * (qb - qa)
        den += w * (qb + qa)
    if den <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, num / den))


def _weighted_side_depth(book: QuoteSnapshot, levels: int) -> float:
    bids, asks = _extract_book_levels(book, levels)
    weights = _default_level_weights(levels)
    total = 0.0
    for k in range(levels):
        qb = bids[k][1] if k < len(bids) else 0.0
        qa = asks[k][1] if k < len(asks) else 0.0
        total += weights[k] * 0.5 * (qb + qa)
    return total


def _compute_signal_from_causal_state(
    *,
    decision_ms: int,
    fresh_quotes: Sequence[QuoteSnapshot],
    latest_seen_event_ms: Optional[int],
    vpin_est: CausalVPIN,
    n_causal_trades: int,
    max_age_ms: int,
    ofi_levels: int,
    ofi_horizons_ms: Tuple[int, int, int],
    vpin_toxic_threshold: float,
    weights: Tuple[float, float, float],
) -> MicrostructureSignal:
    eff_vpin = (
        vpin_est.vpin
        if vpin_est.window_buckets >= vpin_est.min_buckets
        else (vpin_est.vpin_instant if vpin_est.min_buckets == 1 else 0.0)
    )
    vpin_signed = (
        vpin_est.signed_imbalance
        if vpin_est.window_buckets >= vpin_est.min_buckets
        else (vpin_est.signed_imbalance_instant if vpin_est.min_buckets == 1 else 0.0)
    )

    if not fresh_quotes:
        age = (decision_ms - latest_seen_event_ms) if latest_seen_event_ms is not None else None
        return MicrostructureSignal(
            as_of_ms=decision_ms,
            latest_quote_event_ms=latest_seen_event_ms,
            quote_age_ms=age,
            valid=False,
            is_stale=True,
            alpha_score=0.0,
            ofi_short=0.0,
            ofi_medium=0.0,
            ofi_long=0.0,
            ofi_multi=0.0,
            microprice=float("nan"),
            mid=float("nan"),
            spread_bp=float("nan"),
            microprice_skew=0.0,
            microprice_drift_bp=0.0,
            vpin=eff_vpin,
            vpin_signed=vpin_signed,
            toxic_flag=True,
            toxicity_regime="stale",
            n_fresh_quotes=0,
            n_trades=n_causal_trades,
        )

    curr = fresh_quotes[-1]
    bid, ask = curr.best_bid, curr.best_ask
    bid_sz, ask_sz = curr.best_bid_sz, curr.best_ask_sz
    mid = 0.5 * (bid + ask)
    spread_bp = ((ask - bid) / mid) * BP_DIVISOR

    if bid_sz + ask_sz > 0.0:
        microprice = (ask * bid_sz + bid * ask_sz) / (bid_sz + ask_sz)
    else:
        microprice = mid
    microprice_drift_bp = ((microprice - mid) / mid) * BP_DIVISOR
    microprice_skew = _weighted_book_imbalance(curr, ofi_levels)

    # Multi-horizon normalized OFI over consecutive fresh quotes
    clamped_horizons = tuple(max(1, min(int(h), max_age_ms)) for h in ofi_horizons_ms)
    h_weights = (0.50, 0.30, 0.20)
    h_ofi_sums = [0.0, 0.0, 0.0]
    h_depth_sums = [0.0, 0.0, 0.0]
    h_counts = [0, 0, 0]

    for i in range(1, len(fresh_quotes)):
        prev_q = fresh_quotes[i - 1]
        cur_q = fresh_quotes[i]
        age_i = decision_ms - cur_q.event_ms
        if age_i > clamped_horizons[2]:
            continue
        ofi_res = compute_ofi(prev_q, cur_q, levels=ofi_levels)
        side_depth = 0.5 * (_weighted_side_depth(prev_q, ofi_levels) + _weighted_side_depth(cur_q, ofi_levels))
        for h_idx, h_ms in enumerate(clamped_horizons):
            if age_i <= h_ms:
                h_ofi_sums[h_idx] += ofi_res.weighted_ofi
                h_depth_sums[h_idx] += side_depth
                h_counts[h_idx] += 1

    h_scores = [0.0, 0.0, 0.0]
    active_num = 0.0
    active_den = 0.0
    for h_idx in range(3):
        if h_counts[h_idx] > 0:
            avg_side_depth = h_depth_sums[h_idx] / h_counts[h_idx]
            if avg_side_depth > _EPS:
                sc = math.tanh(h_ofi_sums[h_idx] / (2.0 * avg_side_depth))
            else:
                sc = 0.0
            h_scores[h_idx] = sc
            active_num += h_weights[h_idx] * sc
            active_den += h_weights[h_idx]

    ofi_multi = (active_num / active_den) if active_den > 0.0 else 0.0

    w_ofi, w_micro, w_flow = weights
    w_tot = w_ofi + w_micro + w_flow
    if w_tot <= 0.0:
        raise ValueError("weights must sum to a positive value")
    w_ofi /= w_tot
    w_micro /= w_tot
    w_flow /= w_tot

    flow_component = eff_vpin * vpin_signed
    alpha_raw = w_ofi * ofi_multi + w_micro * microprice_skew + w_flow * flow_component
    alpha_score = max(-1.0, min(1.0, alpha_raw * (1.0 + 0.25 * eff_vpin)))

    vpin_elevated = 0.60 * vpin_toxic_threshold
    if eff_vpin >= vpin_toxic_threshold:
        toxic_flag = True
        regime = "toxic"
    elif eff_vpin >= vpin_elevated:
        toxic_flag = False
        regime = "elevated"
    else:
        toxic_flag = False
        regime = "low"

    return MicrostructureSignal(
        as_of_ms=decision_ms,
        latest_quote_event_ms=curr.event_ms,
        quote_age_ms=decision_ms - curr.event_ms,
        valid=True,
        is_stale=False,
        alpha_score=alpha_score,
        ofi_short=h_scores[0],
        ofi_medium=h_scores[1],
        ofi_long=h_scores[2],
        ofi_multi=ofi_multi,
        microprice=microprice,
        mid=mid,
        spread_bp=spread_bp,
        microprice_skew=microprice_skew,
        microprice_drift_bp=microprice_drift_bp,
        vpin=eff_vpin,
        vpin_signed=vpin_signed,
        toxic_flag=toxic_flag,
        toxicity_regime=regime,
        n_fresh_quotes=len(fresh_quotes),
        n_trades=n_causal_trades,
    )


def microprice_alpha_signal(
    bbo_snapshots: Sequence[QuoteSnapshot],
    trade_events: Sequence[TradeEvent],
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
    *,
    as_of_ms: Optional[int] = None,
    ofi_levels: int = 5,
    ofi_horizons_ms: Tuple[int, int, int] = (5_000, 15_000, 30_000),
    vpin_bucket_vol: Optional[float] = None,
    vpin_n_buckets: int = 50,
    vpin_toxic_threshold: float = 0.70,
    weights: Tuple[float, float, float] = (0.50, 0.30, 0.20),
) -> MicrostructureSignal:
    """Combine normalized multi-horizon OFI, micro-price skew, and causal VPIN into `[-1, 1]`.

    Clock & Freshness Discipline:
      - Events with `effective_recv_ms > as_of_ms` or `event_ms > as_of_ms` are future data
        and strictly excluded.
      - Quotes older than `max_age_ms` (`as_of_ms - event_ms > max_age_ms` or
        `effective_recv_ms - event_ms > max_age_ms`) are strictly excluded.
      - If no fresh valid quote exists, returns `valid=False, is_stale=True, toxic_flag=True,
        alpha_score=0.0`.
    """
    if max_age_ms < 0:
        raise ValueError("max_age_ms must be >= 0")
    if ofi_levels < 1:
        raise ValueError("ofi_levels must be >= 1")
    if len(ofi_horizons_ms) != 3 or any(h <= 0 for h in ofi_horizons_ms):
        raise ValueError("ofi_horizons_ms must be a 3-tuple of positive ms horizons")
    if not (0.0 < vpin_toxic_threshold <= 1.0):
        raise ValueError("vpin_toxic_threshold must be in (0, 1]")

    if as_of_ms is not None:
        decision_ms = int(as_of_ms)
    else:
        ts_candidates: List[int] = []
        if bbo_snapshots:
            ts_candidates.extend(s.effective_recv_ms for s in bbo_snapshots)
        if trade_events:
            ts_candidates.extend(t.effective_recv_ms for t in trade_events)
        if not ts_candidates:
            return MicrostructureSignal(
                as_of_ms=0,
                latest_quote_event_ms=None,
                quote_age_ms=None,
                valid=False,
                is_stale=True,
                alpha_score=0.0,
                ofi_short=0.0,
                ofi_medium=0.0,
                ofi_long=0.0,
                ofi_multi=0.0,
                microprice=float("nan"),
                mid=float("nan"),
                spread_bp=float("nan"),
                microprice_skew=0.0,
                microprice_drift_bp=0.0,
                vpin=0.0,
                vpin_signed=0.0,
                toxic_flag=True,
                toxicity_regime="stale",
                n_fresh_quotes=0,
                n_trades=0,
            )
        decision_ms = max(ts_candidates)

    # Strictly causal filtering: exclude any unarrived or future-timestamped data
    causal_quotes = [
        q
        for q in bbo_snapshots
        if q.effective_recv_ms <= decision_ms and q.event_ms <= decision_ms
    ]
    causal_quotes.sort(key=lambda q: (q.effective_recv_ms, q.event_ms))

    causal_trades = [
        t
        for t in trade_events
        if t.effective_recv_ms <= decision_ms and t.event_ms <= decision_ms
    ]
    causal_trades.sort(key=lambda t: (t.effective_recv_ms, t.event_ms))

    valid_causal_quotes = [q for q in causal_quotes if q.is_valid]
    latest_seen_event_ms = valid_causal_quotes[-1].event_ms if valid_causal_quotes else (
        causal_quotes[-1].event_ms if causal_quotes else None
    )

    fresh_quotes = [
        q
        for q in valid_causal_quotes
        if (decision_ms - q.event_ms) <= max_age_ms
        and (q.effective_recv_ms - q.event_ms) <= max_age_ms
    ]

    # Strictly causal default bucket_vol anchored only to arrival-time observables
    if vpin_bucket_vol is not None:
        bvol = float(vpin_bucket_vol)
    elif valid_causal_quotes and (valid_causal_quotes[0].best_bid_sz + valid_causal_quotes[0].best_ask_sz) > 0.0:
        bvol = 0.25 * (valid_causal_quotes[0].best_bid_sz + valid_causal_quotes[0].best_ask_sz)
    elif causal_trades and causal_trades[0].size > 0.0:
        bvol = 5.0 * float(causal_trades[0].size)
    else:
        bvol = 1.0

    vpin_est = CausalVPIN(bucket_vol=bvol, n_buckets=vpin_n_buckets)
    for tr in causal_trades:
        vpin_est.update_trade(tr)

    return _compute_signal_from_causal_state(
        decision_ms=decision_ms,
        fresh_quotes=fresh_quotes,
        latest_seen_event_ms=latest_seen_event_ms,
        vpin_est=vpin_est,
        n_causal_trades=len(causal_trades),
        max_age_ms=max_age_ms,
        ofi_levels=ofi_levels,
        ofi_horizons_ms=ofi_horizons_ms,
        vpin_toxic_threshold=vpin_toxic_threshold,
        weights=weights,
    )


def compute_microstructure_series(
    bbo_snapshots: Sequence[QuoteSnapshot],
    trade_events: Sequence[TradeEvent],
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
    *,
    ofi_levels: int = 5,
    ofi_horizons_ms: Tuple[int, int, int] = (5_000, 15_000, 30_000),
    vpin_bucket_vol: Optional[float] = None,
    vpin_n_buckets: int = 50,
    vpin_toxic_threshold: float = 0.70,
    weights: Tuple[float, float, float] = (0.50, 0.30, 0.20),
) -> List[MicrostructureSignal]:
    """Evaluate `microprice_alpha_signal` strictly causally at every snapshot arrival time."""
    if not bbo_snapshots:
        return []

    ordered_trades = sorted(trade_events, key=lambda t: (t.effective_recv_ms, t.event_ms))
    trade_recv_times = [t.effective_recv_ms for t in ordered_trades]

    out: List[MicrostructureSignal] = []
    for i, snap in enumerate(bbo_snapshots):
        t_asof = snap.effective_recv_ms
        t_end = bisect.bisect_right(trade_recv_times, t_asof)
        sig = microprice_alpha_signal(
            bbo_snapshots[: i + 1],
            ordered_trades[:t_end],
            max_age_ms=max_age_ms,
            as_of_ms=t_asof,
            ofi_levels=ofi_levels,
            ofi_horizons_ms=ofi_horizons_ms,
            vpin_bucket_vol=vpin_bucket_vol,
            vpin_n_buckets=vpin_n_buckets,
            vpin_toxic_threshold=vpin_toxic_threshold,
            weights=weights,
        )
        out.append(sig)
    return out


# ---------------------------------------------------------------------------
# 4. Adverse-Selection-Protected Passive Executor & Intafaced MM Plug-In
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SmartPassiveConfig:
    """Configuration for `SmartPassiveExecutor`."""

    maker_fee_bp: float = HL_PERP_MAKER_BP
    taker_fee_bp: float = HL_PERP_TAKER_BP
    taker_slip_bp: float = HL_PERP_SLIP_BP
    max_adverse_drift_bp: float = 12.0
    vpin_abort: float = 0.75
    vpin_widen: Optional[float] = None  # defaults to 0.60 * vpin_abort
    queue_ahead_frac: float = 0.50
    max_age_ms: int = DEFAULT_MAX_AGE_MS
    horizon_ms: int = 4 * 3600 * 1000
    ofi_levels: int = 5
    ofi_horizons_ms: Tuple[int, int, int] = (5_000, 15_000, 30_000)
    vpin_bucket_vol: Optional[float] = None
    vpin_n_buckets: int = 20
    vpin_min_buckets: int = 2
    max_reprices: int = 2
    tick_size: Optional[float] = None
    abort_action: str = "cross_early"  # "cross_early" | "defer"
    markout_horizon_ms: int = 60_000
    enforce_min_notional: bool = False
    min_order_usd: float = 10.0

    @property
    def effective_vpin_widen(self) -> float:
        return 0.60 * self.vpin_abort if self.vpin_widen is None else float(self.vpin_widen)

    @property
    def fee_diff_bp(self) -> float:
        return self.taker_fee_bp - self.maker_fee_bp

    def fee_diff_threshold_bp(self, half_spread_bp: float) -> float:
        return self.fee_diff_bp + max(0.0, float(half_spread_bp))


@dataclass(frozen=True)
class MMQuoteGuidance:
    """Pure two-sided market-making guidance plug-in for `IntafacedHouseMM` & HL/HIP-3 quoting."""

    toxic_halt: bool
    reservation_skew_bp: float
    spread_multiplier: float
    bid_offset_bp: float
    ask_offset_bp: float
    fee_diff_threshold_bp: float
    recommended_action: str  # "quote_normal" | "widen_skew" | "pull_vulnerable_side" | "pull_both_toxic" | "halt_stale"
    vpin: float
    alpha_score: float


@dataclass(frozen=True)
class ExecStepDecision:
    """Single causal decision step emitted by `SmartPassiveExecutor`."""

    event_ms: int
    recv_ms: int
    action: str
    limit_px: Optional[float]
    vpin: float
    alpha_score: float
    arrival_drift_bp: float
    fee_diff_threshold_bp: float
    remaining_qty: float


@dataclass(frozen=True)
class StrategyExecResult:
    """Execution summary for one execution strategy over a tape."""

    strategy: str
    side: int
    target_qty: float
    filled_maker: float
    filled_taker: float
    unfilled_qty: float
    maker_fill_ratio: float
    arrival_mid: float
    avg_exec_px: float
    avg_raw_px: float
    fees_paid_bp: float
    is_bp: float
    savings_vs_taker_bp: float
    reprices: int
    widen_events: int
    aborted: bool
    abort_reason: Optional[str]
    abort_event_ms: Optional[int]
    abort_drift_bp: Optional[float]
    peak_vpin: float
    stale_events_skipped: int
    exec_time_ms: int
    markout_bp: float
    decision_trace: Tuple[ExecStepDecision, ...]


@dataclass(frozen=True)
class ExecutionComparison:
    """Head-to-head comparison of immediate taker, naive chasing maker, and adverse-protected maker."""

    target_side: int
    target_qty: float
    arrival_mid: float
    maker_fee_bp: float
    taker_fee_bp: float
    fee_diff_threshold_bp: float
    immediate_taker: StrategyExecResult
    naive_chasing_maker: StrategyExecResult
    adverse_protected_maker: StrategyExecResult
    protected_vs_naive_bp: float
    protected_vs_taker_bp: float
    naive_vs_taker_bp: float


def _ioc_sweep_px(side: int, bid: float, ask: float, taker_slip_bp: float) -> float:
    return (
        ask * (1.0 + taker_slip_bp / BP_DIVISOR)
        if side > 0
        else bid * (1.0 - taker_slip_bp / BP_DIVISOR)
    )


def _compute_post_fill_markout(
    side: int,
    maker_fills: Sequence[Tuple[int, float, float]],
    tape_events: Sequence[TapeEvent],
    markout_horizon_ms: int,
    max_age_ms: int,
) -> float:
    """Post-trade analytical markout ONLY (never consumed causally during execution)."""
    if not maker_fills or markout_horizon_ms <= 0:
        return float("nan")
    valid_ts: List[int] = []
    valid_mid: List[float] = []
    for ev in tape_events:
        if ev.is_valid and (ev.effective_recv_ms - ev.event_ms) <= max_age_ms:
            valid_ts.append(ev.event_ms)
            valid_mid.append(ev.mid)
    if not valid_ts:
        return float("nan")

    w_sum = 0.0
    m_sum = 0.0
    for f_ts, f_px, f_qty in maker_fills:
        idx = bisect.bisect_left(valid_ts, f_ts + markout_horizon_ms)
        if idx < len(valid_ts):
            fut_mid = valid_mid[idx]
            m_sum += f_qty * (side * (fut_mid / f_px - 1.0) * BP_DIVISOR)
            w_sum += f_qty
    return (m_sum / w_sum) if w_sum > 0.0 else float("nan")


class SmartPassiveExecutor:
    """Strictly causal adverse-selection-protected ALO maker execution & MM guidance engine.

    Plugs cleanly into BOTH:
      - Single-side parent order execution (Hyperliquid perp & HIP-3 growth-mode maker execution)
        via `.execute(target_side, target_qty, tape_events)` or incremental `.step(ev)`.
      - Two-sided house market-making (`IntafacedHouseMM`) via `.compute_mm_quote_guidance(...)`.
    """

    def __init__(self, config: SmartPassiveConfig = SmartPassiveConfig()) -> None:
        if config.abort_action not in ("cross_early", "defer"):
            raise ValueError("abort_action must be 'cross_early' or 'defer'")
        if not (0.0 <= config.queue_ahead_frac <= 1.0):
            raise ValueError("queue_ahead_frac must be in [0, 1]")
        if not (0.0 < config.vpin_abort <= 1.0):
            raise ValueError("vpin_abort must be in (0, 1]")
        if config.max_adverse_drift_bp <= 0.0 or not math.isfinite(config.max_adverse_drift_bp):
            raise ValueError("max_adverse_drift_bp must be finite and > 0")
        self.config = config

    @staticmethod
    def compute_mm_quote_guidance(
        signal: MicrostructureSignal,
        *,
        inventory: float = 0.0,
        max_inventory: float = 1.0,
        fee_schedule: FeeSchedule = INTAFACED_HOUSE_MM_FEES,
        vpin_widen: float = 0.45,
        vpin_abort: float = 0.75,
        alpha_skew_mult: float = 1.5,
        toxicity_spread_mult: float = 1.0,
    ) -> MMQuoteGuidance:
        """Pure causal two-sided quoting guidance for `IntafacedHouseMM` & HL/HIP-3 MMs.

        Maps `MicrostructureSignal` + inventory + venue fee schedule into reservation-price
        skew, spread multiplier, asymmetric side offsets, and toxic-halt status with zero I/O.
        """
        half_sp = 0.5 * signal.spread_bp if math.isfinite(signal.spread_bp) else 0.0
        tau_fee = fee_schedule.abort_threshold_bp(half_sp)

        if not signal.valid or signal.is_stale:
            return MMQuoteGuidance(
                toxic_halt=True,
                reservation_skew_bp=0.0,
                spread_multiplier=1.0,
                bid_offset_bp=0.0,
                ask_offset_bp=0.0,
                fee_diff_threshold_bp=tau_fee,
                recommended_action="halt_stale",
                vpin=signal.vpin,
                alpha_score=0.0,
            )

        if signal.vpin >= vpin_abort or signal.toxic_flag:
            return MMQuoteGuidance(
                toxic_halt=True,
                reservation_skew_bp=0.0,
                spread_multiplier=1.0 + toxicity_spread_mult,
                bid_offset_bp=tau_fee,
                ask_offset_bp=tau_fee,
                fee_diff_threshold_bp=tau_fee,
                recommended_action="pull_both_toxic",
                vpin=signal.vpin,
                alpha_score=signal.alpha_score,
            )

        inv_ratio = 0.0
        if max_inventory > 0.0 and math.isfinite(inventory):
            inv_ratio = max(-1.0, min(1.0, inventory / max_inventory))

        base_unit = max(signal.spread_bp, 1.0)
        # Positive alpha_score -> upward expected drift -> shift reservation UP (higher bid & ask);
        # Positive inventory (long) -> shift reservation DOWN to attract sellers and shed risk.
        res_skew_bp = alpha_skew_mult * signal.alpha_score * base_unit - inv_ratio * base_unit

        if signal.vpin >= vpin_widen:
            tox_frac = min(1.0, signal.vpin / max(vpin_abort, _EPS))
            sp_mult = 1.0 + toxicity_spread_mult * tox_frac
            # Asymmetric defense: widen vulnerable side facing directional informed flow
            bid_off = max(0.0, -signal.alpha_score) * tau_fee * tox_frac
            ask_off = max(0.0, signal.alpha_score) * tau_fee * tox_frac
            action = "pull_vulnerable_side" if abs(signal.alpha_score) >= 0.65 else "widen_skew"
        else:
            sp_mult = 1.0
            bid_off = 0.0
            ask_off = 0.0
            action = "quote_normal"

        return MMQuoteGuidance(
            toxic_halt=False,
            reservation_skew_bp=res_skew_bp,
            spread_multiplier=sp_mult,
            bid_offset_bp=bid_off,
            ask_offset_bp=ask_off,
            fee_diff_threshold_bp=tau_fee,
            recommended_action=action,
            vpin=signal.vpin,
            alpha_score=signal.alpha_score,
        )

    def execute(
        self,
        target_side: int,
        target_qty: float,
        tape_events: Sequence[TapeEvent],
        *,
        immediate_taker_is_bp: Optional[float] = None,
    ) -> StrategyExecResult:
        """Run strictly causal queue-aware adverse-selection-protected passive execution."""
        cfg = self.config
        if target_side not in (1, -1):
            raise ValueError("target_side must be +1 or -1")
        if not math.isfinite(target_qty) or target_qty <= 0.0:
            raise ValueError("target_qty must be finite and > 0")
        if not tape_events:
            raise ValueError("tape_events must be non-empty")

        # Validate non-decreasing receipt timestamps across stream
        prev_recv = tape_events[0].effective_recv_ms
        for ev in tape_events[1:]:
            if ev.effective_recv_ms < prev_recv:
                raise ValueError("tape_events must be ordered by non-decreasing recv_ms/event_ms")
            prev_recv = ev.effective_recv_ms

        # Locate first fresh valid arrival event
        first_idx: Optional[int] = None
        stale_skipped = 0
        for idx, ev in enumerate(tape_events):
            if ev.is_valid and (ev.effective_recv_ms - ev.event_ms) <= cfg.max_age_ms:
                first_idx = idx
                break
            stale_skipped += 1

        if first_idx is None:
            raise ValueError("no fresh valid BBO event in tape_events")

        first = tape_events[first_idx]
        arrival_mid = first.mid
        if cfg.enforce_min_notional and (target_qty * arrival_mid) < cfg.min_order_usd:
            raise ValueError(
                f"order notional ${target_qty * arrival_mid:.2f} below min_order_usd ${cfg.min_order_usd:.2f}"
            )

        if immediate_taker_is_bp is None:
            imm_px = _ioc_sweep_px(target_side, first.bid, first.ask, cfg.taker_slip_bp)
            imm_eff = imm_px * (1.0 + target_side * cfg.taker_fee_bp / BP_DIVISOR)
            immediate_taker_is_bp = target_side * (imm_eff / arrival_mid - 1.0) * BP_DIVISOR

        # Strictly causal bucket_vol derived solely from arrival-time observables
        if cfg.vpin_bucket_vol is not None:
            bucket_vol = float(cfg.vpin_bucket_vol)
        else:
            touch_total = first.bid_sz + first.ask_sz
            if touch_total > 0.0:
                bucket_vol = max(1e-9, 0.5 * min(float(target_qty), 0.5 * touch_total))
            else:
                bucket_vol = max(1e-9, 0.25 * float(target_qty))

        vpin_est = CausalVPIN(
            bucket_vol=bucket_vol,
            n_buckets=cfg.vpin_n_buckets,
            min_buckets=min(max(1, cfg.vpin_min_buckets), cfg.vpin_n_buckets),
        )
        seen_fill_tids: Set[int] = set()
        recent_quotes: Deque[TapeEvent] = deque()

        deadline_ms = first.event_ms + cfg.horizon_ms
        remaining = float(target_qty)
        filled_maker = 0.0
        filled_taker = 0.0
        notional_cost = 0.0
        raw_notional = 0.0
        fee_bp_weighted_sum = 0.0
        maker_fills: List[Tuple[int, float, float]] = []

        p_lim: Optional[float] = passive_limit_price(
            target_side, first.bid, first.ask, tick_size=cfg.tick_size
        )
        touch_sz0 = first.bid_sz if target_side > 0 else first.ask_sz
        queue_ahead = cfg.queue_ahead_frac * max(0.0, float(touch_sz0))
        order_active = True
        last_post_idx = first_idx

        reprices = 0
        widen_events = 0
        aborted = False
        abort_reason: Optional[str] = None
        abort_event_ms: Optional[int] = None
        abort_drift_bp: Optional[float] = None
        peak_vpin = 0.0
        n_trades_seen = 0
        last_fresh_ev = first
        done_event_ms = first.event_ms

        vpin_widen = cfg.effective_vpin_widen
        decisions: List[ExecStepDecision] = []

        # Process any trades before first_idx into causal VPIN (no fills yet, order not posted)
        for pre_ev in tape_events[:first_idx]:
            if pre_ev.trade_px is not None and pre_ev.trade_sz > 0.0 and math.isfinite(pre_ev.trade_px):
                vpin_est.update(
                    pre_ev.trade_sz,
                    pre_ev.trade_side,
                    price=pre_ev.trade_px,
                    event_ms=pre_ev.event_ms,
                    tid=pre_ev.tid,
                )
                n_trades_seen += 1

        # Seed arrival event into rolling quote window & VPIN
        recent_quotes.append(first)
        if first.trade_px is not None and first.trade_sz > 0.0 and math.isfinite(first.trade_px):
            vpin_est.update(
                first.trade_sz,
                first.trade_side,
                price=first.trade_px,
                event_ms=first.event_ms,
                tid=first.tid,
            )
            if first.tid is not None:
                seen_fill_tids.add(first.tid)
            n_trades_seen += 1

        arrival_tau_fee = cfg.fee_diff_threshold_bp(first.half_spread_bp)
        init_vpin = vpin_est.vpin
        peak_vpin = max(peak_vpin, init_vpin)
        decisions.append(
            ExecStepDecision(
                event_ms=first.event_ms,
                recv_ms=first.effective_recv_ms,
                action="post_alo",
                limit_px=p_lim,
                vpin=init_vpin,
                alpha_score=0.0,
                arrival_drift_bp=0.0,
                fee_diff_threshold_bp=arrival_tau_fee,
                remaining_qty=remaining,
            )
        )

        # Strictly causal event loop over events strictly after arrival
        for idx in range(first_idx + 1, len(tape_events)):
            if remaining <= _EPS:
                break
            ev = tape_events[idx]
            if ev.event_ms >= deadline_ms:
                break

            # 1. Check quote freshness / validity (clock-separated stale exclusion)
            ev_fresh = ev.is_valid and (ev.effective_recv_ms - ev.event_ms) <= cfg.max_age_ms
            if not ev_fresh:
                stale_skipped += 1
                cur_v = vpin_est.vpin
                decisions.append(
                    ExecStepDecision(
                        event_ms=ev.event_ms,
                        recv_ms=ev.effective_recv_ms,
                        action="skip_stale",
                        limit_px=p_lim,
                        vpin=cur_v,
                        alpha_score=0.0,
                        arrival_drift_bp=float("nan"),
                        fee_diff_threshold_bp=float("nan"),
                        remaining_qty=remaining,
                    )
                )
                continue

            # 2. Deduplicate trade print by `tid` & update causal VPIN
            is_new_trade = (
                ev.trade_px is not None
                and ev.trade_sz > 0.0
                and math.isfinite(ev.trade_px)
                and (ev.tid is None or ev.tid not in seen_fill_tids)
            )
            if is_new_trade:
                if ev.tid is not None:
                    seen_fill_tids.add(ev.tid)
                vpin_est.update(
                    ev.trade_sz,
                    ev.trade_side,
                    price=ev.trade_px,
                    event_ms=ev.event_ms,
                    tid=ev.tid,
                )
                n_trades_seen += 1

            # 3. FIFO queue-position passive fill check on resting ALO order
            if order_active and p_lim is not None and idx > last_post_idx and is_new_trade:
                assert ev.trade_px is not None
                t_px = float(ev.trade_px)
                t_sz = float(ev.trade_sz)
                through = (
                    (t_px < p_lim - _EPS * max(1.0, p_lim))
                    if target_side > 0
                    else (t_px > p_lim + _EPS * max(1.0, p_lim))
                )
                at_touch = _px_eq(t_px, p_lim) and (
                    (target_side > 0 and ev.trade_side <= 0)
                    or (target_side < 0 and ev.trade_side >= 0)
                )
                take = 0.0
                if through:
                    queue_ahead = 0.0
                    take = min(remaining, t_sz)
                elif at_touch:
                    if t_sz <= queue_ahead:
                        queue_ahead -= t_sz
                    else:
                        avail = t_sz - queue_ahead
                        queue_ahead = 0.0
                        take = min(remaining, avail)

                if take > 0.0:
                    remaining -= take
                    filled_maker += take
                    eff_px = p_lim * (1.0 + target_side * cfg.maker_fee_bp / BP_DIVISOR)
                    notional_cost += take * eff_px
                    raw_notional += take * p_lim
                    fee_bp_weighted_sum += take * cfg.maker_fee_bp
                    maker_fills.append((ev.event_ms, p_lim, take))
                    done_event_ms = ev.event_ms

            # 4. Update causal rolling fresh-quote window (evict quotes older than max_age_ms)
            recent_quotes.append(ev)
            last_fresh_ev = ev
            now_recv = ev.effective_recv_ms
            while recent_quotes and (now_recv - recent_quotes[0].event_ms) > cfg.max_age_ms:
                recent_quotes.popleft()

            sig = _compute_signal_from_causal_state(
                decision_ms=now_recv,
                fresh_quotes=recent_quotes,
                latest_seen_event_ms=ev.event_ms,
                vpin_est=vpin_est,
                n_causal_trades=n_trades_seen,
                max_age_ms=cfg.max_age_ms,
                ofi_levels=cfg.ofi_levels,
                ofi_horizons_ms=cfg.ofi_horizons_ms,
                vpin_toxic_threshold=cfg.vpin_abort,
                weights=(0.50, 0.30, 0.20),
            )
            eff_vpin = sig.vpin
            peak_vpin = max(peak_vpin, eff_vpin)

            mid = ev.mid
            tau_fee_bp = cfg.fee_diff_threshold_bp(ev.half_spread_bp)
            drift_arr_bp = target_side * (mid / arrival_mid - 1.0) * BP_DIVISOR
            runaway_align = target_side * sig.alpha_score

            if remaining <= _EPS:
                decisions.append(
                    ExecStepDecision(
                        event_ms=ev.event_ms,
                        recv_ms=now_recv,
                        action="filled_maker",
                        limit_px=p_lim,
                        vpin=eff_vpin,
                        alpha_score=sig.alpha_score,
                        arrival_drift_bp=drift_arr_bp,
                        fee_diff_threshold_bp=tau_fee_bp,
                        remaining_qty=0.0,
                    )
                )
                break

            # 5. Evaluate adverse-selection abort rules (strictly causal)
            trigger_reason: Optional[str] = None
            if drift_arr_bp >= cfg.max_adverse_drift_bp:
                trigger_reason = "hard_adverse_drift"
            elif (
                eff_vpin >= cfg.vpin_abort
                and drift_arr_bp >= tau_fee_bp
                and runaway_align >= -0.10
            ):
                trigger_reason = "vpin_fee_diff_abort"

            if trigger_reason is not None:
                aborted = True
                if abort_reason is None:
                    abort_reason = trigger_reason
                    abort_event_ms = ev.event_ms
                    abort_drift_bp = drift_arr_bp

                if cfg.abort_action == "cross_early":
                    sweep_px = _ioc_sweep_px(target_side, ev.bid, ev.ask, cfg.taker_slip_bp)
                    eff_px = sweep_px * (1.0 + target_side * cfg.taker_fee_bp / BP_DIVISOR)
                    filled_taker += remaining
                    notional_cost += remaining * eff_px
                    raw_notional += remaining * sweep_px
                    fee_bp_weighted_sum += remaining * cfg.taker_fee_bp
                    remaining = 0.0
                    order_active = False
                    done_event_ms = ev.event_ms
                    decisions.append(
                        ExecStepDecision(
                            event_ms=ev.event_ms,
                            recv_ms=now_recv,
                            action="abort_cross_early",
                            limit_px=p_lim,
                            vpin=eff_vpin,
                            alpha_score=sig.alpha_score,
                            arrival_drift_bp=drift_arr_bp,
                            fee_diff_threshold_bp=tau_fee_bp,
                            remaining_qty=0.0,
                        )
                    )
                    break

                # Defer mode: pull resting order and wait out toxic burst
                order_active = False
                p_lim = None
                decisions.append(
                    ExecStepDecision(
                        event_ms=ev.event_ms,
                        recv_ms=now_recv,
                        action="abort_defer",
                        limit_px=None,
                        vpin=eff_vpin,
                        alpha_score=sig.alpha_score,
                        arrival_drift_bp=drift_arr_bp,
                        fee_diff_threshold_bp=tau_fee_bp,
                        remaining_qty=remaining,
                    )
                )
                continue

            # If previously deferred and toxicity has subsided, re-enter passively
            if not order_active:
                if eff_vpin < vpin_widen and drift_arr_bp < tau_fee_bp:
                    p_lim = passive_limit_price(
                        target_side, ev.bid, ev.ask, tick_size=cfg.tick_size
                    )
                    touch_sz = ev.bid_sz if target_side > 0 else ev.ask_sz
                    queue_ahead = cfg.queue_ahead_frac * max(0.0, float(touch_sz))
                    order_active = True
                    last_post_idx = idx
                    reprices += 1
                    decisions.append(
                        ExecStepDecision(
                            event_ms=ev.event_ms,
                            recv_ms=now_recv,
                            action="repost_after_defer",
                            limit_px=p_lim,
                            vpin=eff_vpin,
                            alpha_score=sig.alpha_score,
                            arrival_drift_bp=drift_arr_bp,
                            fee_diff_threshold_bp=tau_fee_bp,
                            remaining_qty=remaining,
                        )
                    )
                else:
                    decisions.append(
                        ExecStepDecision(
                            event_ms=ev.event_ms,
                            recv_ms=now_recv,
                            action="deferred_wait",
                            limit_px=None,
                            vpin=eff_vpin,
                            alpha_score=sig.alpha_score,
                            arrival_drift_bp=drift_arr_bp,
                            fee_diff_threshold_bp=tau_fee_bp,
                            remaining_qty=remaining,
                        )
                    )
                continue

            assert p_lim is not None
            action = "hold_alo"

            # 6. Mild/incoming toxicity pick-off defense: widen/skew behind touch
            if eff_vpin >= vpin_widen and runaway_align <= -0.25:
                t_inc = hl_tick(mid) if cfg.tick_size is None else float(cfg.tick_size)
                tick_bp = (t_inc / mid) * BP_DIVISOR
                widen_bp = max(
                    tick_bp,
                    min(tau_fee_bp, 0.5 * tau_fee_bp * (eff_vpin / max(cfg.vpin_abort, _EPS))),
                )
                defensive_lim = passive_limit_price(
                    target_side,
                    ev.bid,
                    ev.ask,
                    tick_size=cfg.tick_size,
                    offset_bp=widen_bp,
                )
                more_defensive = (
                    (defensive_lim < p_lim - _EPS)
                    if target_side > 0
                    else (defensive_lim > p_lim + _EPS)
                )
                if more_defensive and widen_events < (cfg.max_reprices + 2):
                    p_lim = defensive_lim
                    touch_sz = ev.bid_sz if target_side > 0 else ev.ask_sz
                    queue_ahead = cfg.queue_ahead_frac * max(0.0, float(touch_sz))
                    last_post_idx = idx
                    widen_events += 1
                    action = "widen_skew"
            # 7. Bounded passive step-up when non-toxic and mid drifted moderately away
            elif eff_vpin < cfg.vpin_abort:
                lim_drift_bp = target_side * (mid / p_lim - 1.0) * BP_DIVISOR
                reprice_trigger_bp = max(ev.half_spread_bp + 2.0, tau_fee_bp)
                if lim_drift_bp > reprice_trigger_bp and reprices < cfg.max_reprices:
                    new_lim = passive_limit_price(
                        target_side, ev.bid, ev.ask, tick_size=cfg.tick_size
                    )
                    if not _px_eq(new_lim, p_lim):
                        p_lim = new_lim
                        touch_sz = ev.bid_sz if target_side > 0 else ev.ask_sz
                        queue_ahead = cfg.queue_ahead_frac * max(0.0, float(touch_sz))
                        last_post_idx = idx
                        reprices += 1
                        action = "reprice_alo"

            decisions.append(
                ExecStepDecision(
                    event_ms=ev.event_ms,
                    recv_ms=now_recv,
                    action=action,
                    limit_px=p_lim,
                    vpin=eff_vpin,
                    alpha_score=sig.alpha_score,
                    arrival_drift_bp=drift_arr_bp,
                    fee_diff_threshold_bp=tau_fee_bp,
                    remaining_qty=remaining,
                )
            )

        # 8. Horizon / end-of-tape fallback sweep (only in cross_early mode)
        if remaining > _EPS and cfg.abort_action == "cross_early":
            sweep_px = _ioc_sweep_px(
                target_side, last_fresh_ev.bid, last_fresh_ev.ask, cfg.taker_slip_bp
            )
            eff_px = sweep_px * (1.0 + target_side * cfg.taker_fee_bp / BP_DIVISOR)
            filled_taker += remaining
            notional_cost += remaining * eff_px
            raw_notional += remaining * sweep_px
            fee_bp_weighted_sum += remaining * cfg.taker_fee_bp
            remaining = 0.0
            if abort_reason is None:
                abort_reason = "timeout_taker"
            done_event_ms = last_fresh_ev.event_ms

        total_filled = filled_maker + filled_taker
        if total_filled > 0.0:
            avg_exec_px = notional_cost / total_filled
            avg_raw_px = raw_notional / total_filled
            fees_paid_bp = fee_bp_weighted_sum / total_filled
            is_bp = target_side * (avg_exec_px / arrival_mid - 1.0) * BP_DIVISOR
            savings_bp = float(immediate_taker_is_bp) - is_bp
        else:
            avg_exec_px = float("nan")
            avg_raw_px = float("nan")
            fees_paid_bp = 0.0
            is_bp = 0.0
            savings_bp = float(immediate_taker_is_bp)

        markout_bp = _compute_post_fill_markout(
            target_side,
            maker_fills,
            tape_events,
            cfg.markout_horizon_ms,
            cfg.max_age_ms,
        )

        return StrategyExecResult(
            strategy="adverse_protected_maker",
            side=target_side,
            target_qty=float(target_qty),
            filled_maker=round(filled_maker, 10),
            filled_taker=round(filled_taker, 10),
            unfilled_qty=round(max(0.0, remaining), 10),
            maker_fill_ratio=filled_maker / float(target_qty),
            arrival_mid=arrival_mid,
            avg_exec_px=avg_exec_px,
            avg_raw_px=avg_raw_px,
            fees_paid_bp=fees_paid_bp,
            is_bp=is_bp,
            savings_vs_taker_bp=savings_bp,
            reprices=reprices,
            widen_events=widen_events,
            aborted=aborted,
            abort_reason=abort_reason,
            abort_event_ms=abort_event_ms,
            abort_drift_bp=abort_drift_bp,
            peak_vpin=peak_vpin,
            stale_events_skipped=stale_skipped,
            exec_time_ms=max(0, done_event_ms - first.event_ms),
            markout_bp=markout_bp,
            decision_trace=tuple(decisions),
        )


def _simulate_naive_chasing_maker(
    target_side: int,
    target_qty: float,
    tape_events: Sequence[TapeEvent],
    *,
    maker_fee_bp: float,
    taker_fee_bp: float,
    taker_slip_bp: float,
    queue_ahead_frac: float,
    max_age_ms: int,
    horizon_ms: int,
    naive_reprice_bp: float,
    naive_max_reprices: int,
    tick_size: Optional[float],
    markout_horizon_ms: int,
    immediate_taker_is_bp: float,
) -> StrategyExecResult:
    """Baseline unbounded chasing ALO maker (replicates Wave 1 `carry_maker24` short-gamma trap)."""
    first_idx: Optional[int] = None
    stale_skipped = 0
    for idx, ev in enumerate(tape_events):
        if ev.is_valid and (ev.effective_recv_ms - ev.event_ms) <= max_age_ms:
            first_idx = idx
            break
        stale_skipped += 1
    if first_idx is None:
        raise ValueError("no fresh valid BBO event in tape_events")

    first = tape_events[first_idx]
    arrival_mid = first.mid
    deadline_ms = first.event_ms + horizon_ms

    remaining = float(target_qty)
    filled_maker = 0.0
    filled_taker = 0.0
    notional_cost = 0.0
    raw_notional = 0.0
    fee_bp_weighted_sum = 0.0
    maker_fills: List[Tuple[int, float, float]] = []
    seen_fill_tids: Set[int] = set()
    if first.trade_px is not None and first.tid is not None:
        seen_fill_tids.add(first.tid)

    p_lim = passive_limit_price(target_side, first.bid, first.ask, tick_size=tick_size)
    touch_sz0 = first.bid_sz if target_side > 0 else first.ask_sz
    queue_ahead = queue_ahead_frac * max(0.0, float(touch_sz0))
    last_post_idx = first_idx
    reprices = 0
    last_fresh_ev = first
    done_event_ms = first.event_ms
    decisions: List[ExecStepDecision] = [
        ExecStepDecision(
            event_ms=first.event_ms,
            recv_ms=first.effective_recv_ms,
            action="post_alo",
            limit_px=p_lim,
            vpin=0.0,
            alpha_score=0.0,
            arrival_drift_bp=0.0,
            fee_diff_threshold_bp=(taker_fee_bp - maker_fee_bp) + first.half_spread_bp,
            remaining_qty=remaining,
        )
    ]

    for idx in range(first_idx + 1, len(tape_events)):
        if remaining <= _EPS:
            break
        ev = tape_events[idx]
        if ev.event_ms >= deadline_ms:
            break
        ev_fresh = ev.is_valid and (ev.effective_recv_ms - ev.event_ms) <= max_age_ms
        if not ev_fresh:
            stale_skipped += 1
            continue

        last_fresh_ev = ev
        is_new_trade = (
            ev.trade_px is not None
            and ev.trade_sz > 0.0
            and math.isfinite(ev.trade_px)
            and (ev.tid is None or ev.tid not in seen_fill_tids)
        )
        if is_new_trade and ev.tid is not None:
            seen_fill_tids.add(ev.tid)

        if idx > last_post_idx and is_new_trade:
            assert ev.trade_px is not None
            t_px = float(ev.trade_px)
            t_sz = float(ev.trade_sz)
            through = (
                (t_px < p_lim - _EPS * max(1.0, p_lim))
                if target_side > 0
                else (t_px > p_lim + _EPS * max(1.0, p_lim))
            )
            at_touch = _px_eq(t_px, p_lim) and (
                (target_side > 0 and ev.trade_side <= 0)
                or (target_side < 0 and ev.trade_side >= 0)
            )
            take = 0.0
            if through:
                queue_ahead = 0.0
                take = min(remaining, t_sz)
            elif at_touch:
                if t_sz <= queue_ahead:
                    queue_ahead -= t_sz
                else:
                    avail = t_sz - queue_ahead
                    queue_ahead = 0.0
                    take = min(remaining, avail)
            if take > 0.0:
                remaining -= take
                filled_maker += take
                eff_px = p_lim * (1.0 + target_side * maker_fee_bp / BP_DIVISOR)
                notional_cost += take * eff_px
                raw_notional += take * p_lim
                fee_bp_weighted_sum += take * maker_fee_bp
                maker_fills.append((ev.event_ms, p_lim, take))
                done_event_ms = ev.event_ms

        mid = ev.mid
        drift_arr_bp = target_side * (mid / arrival_mid - 1.0) * BP_DIVISOR
        if remaining <= _EPS:
            decisions.append(
                ExecStepDecision(
                    event_ms=ev.event_ms,
                    recv_ms=ev.effective_recv_ms,
                    action="filled_maker",
                    limit_px=p_lim,
                    vpin=0.0,
                    alpha_score=0.0,
                    arrival_drift_bp=drift_arr_bp,
                    fee_diff_threshold_bp=(taker_fee_bp - maker_fee_bp) + ev.half_spread_bp,
                    remaining_qty=0.0,
                )
            )
            break

        # Unbounded chasing: keep re-pegging to touch whenever mid moves away
        lim_drift_bp = target_side * (mid / p_lim - 1.0) * BP_DIVISOR
        action = "hold_alo"
        if lim_drift_bp > naive_reprice_bp and reprices < naive_max_reprices:
            new_lim = passive_limit_price(target_side, ev.bid, ev.ask, tick_size=tick_size)
            if not _px_eq(new_lim, p_lim):
                p_lim = new_lim
                touch_sz = ev.bid_sz if target_side > 0 else ev.ask_sz
                queue_ahead = queue_ahead_frac * max(0.0, float(touch_sz))
                last_post_idx = idx
                reprices += 1
                action = "chase_reprice"

        decisions.append(
            ExecStepDecision(
                event_ms=ev.event_ms,
                recv_ms=ev.effective_recv_ms,
                action=action,
                limit_px=p_lim,
                vpin=0.0,
                alpha_score=0.0,
                arrival_drift_bp=drift_arr_bp,
                fee_diff_threshold_bp=(taker_fee_bp - maker_fee_bp) + ev.half_spread_bp,
                remaining_qty=remaining,
            )
        )

    abort_reason: Optional[str] = None
    if remaining > _EPS:
        sweep_px = _ioc_sweep_px(target_side, last_fresh_ev.bid, last_fresh_ev.ask, taker_slip_bp)
        eff_px = sweep_px * (1.0 + target_side * taker_fee_bp / BP_DIVISOR)
        filled_taker += remaining
        notional_cost += remaining * eff_px
        raw_notional += remaining * sweep_px
        fee_bp_weighted_sum += remaining * taker_fee_bp
        remaining = 0.0
        abort_reason = "timeout_taker"
        done_event_ms = last_fresh_ev.event_ms

    total_filled = filled_maker + filled_taker
    avg_exec_px = notional_cost / total_filled
    avg_raw_px = raw_notional / total_filled
    fees_paid_bp = fee_bp_weighted_sum / total_filled
    is_bp = target_side * (avg_exec_px / arrival_mid - 1.0) * BP_DIVISOR
    markout_bp = _compute_post_fill_markout(
        target_side, maker_fills, tape_events, markout_horizon_ms, max_age_ms
    )

    return StrategyExecResult(
        strategy="naive_chasing_maker",
        side=target_side,
        target_qty=float(target_qty),
        filled_maker=round(filled_maker, 10),
        filled_taker=round(filled_taker, 10),
        unfilled_qty=0.0,
        maker_fill_ratio=filled_maker / float(target_qty),
        arrival_mid=arrival_mid,
        avg_exec_px=avg_exec_px,
        avg_raw_px=avg_raw_px,
        fees_paid_bp=fees_paid_bp,
        is_bp=is_bp,
        savings_vs_taker_bp=immediate_taker_is_bp - is_bp,
        reprices=reprices,
        widen_events=0,
        aborted=False,
        abort_reason=abort_reason,
        abort_event_ms=None,
        abort_drift_bp=None,
        peak_vpin=0.0,
        stale_events_skipped=stale_skipped,
        exec_time_ms=max(0, done_event_ms - first.event_ms),
        markout_bp=markout_bp,
        decision_trace=tuple(decisions),
    )


def simulate_smart_passive_execution(
    target_side: int,
    target_qty: float,
    tape_events: Sequence[TapeEvent],
    maker_fee_bp: float = HL_PERP_MAKER_BP,
    taker_fee_bp: float = HL_PERP_TAKER_BP,
    max_adverse_drift_bp: float = 12.0,
    vpin_abort: float = 0.75,
    queue_ahead_frac: float = 0.5,
    *,
    taker_slip_bp: float = HL_PERP_SLIP_BP,
    max_age_ms: int = DEFAULT_MAX_AGE_MS,
    horizon_ms: int = 4 * 3600 * 1000,
    vpin_bucket_vol: Optional[float] = None,
    vpin_n_buckets: int = 20,
    vpin_widen: Optional[float] = None,
    max_reprices: int = 2,
    naive_reprice_bp: float = 5.0,
    naive_max_reprices: int = 24,
    tick_size: Optional[float] = None,
    abort_action: str = "cross_early",
    markout_horizon_ms: int = 60_000,
    enforce_min_notional: bool = False,
    min_order_usd: float = 10.0,
) -> ExecutionComparison:
    """Deterministic queue-aware comparison of `naive_chasing_maker`, `adverse_protected_maker`,
    and `immediate_taker` on the exact same tape.
    """
    if target_side not in (1, -1):
        raise ValueError("target_side must be +1 or -1")
    if not math.isfinite(target_qty) or target_qty <= 0.0:
        raise ValueError("target_qty must be finite and > 0")
    if not tape_events:
        raise ValueError("tape_events must be non-empty")

    # Find first fresh arrival event for immediate taker benchmark
    first: Optional[TapeEvent] = None
    stale_before_first = 0
    for ev in tape_events:
        if ev.is_valid and (ev.effective_recv_ms - ev.event_ms) <= max_age_ms:
            first = ev
            break
        stale_before_first += 1
    if first is None:
        raise ValueError("no fresh valid BBO event in tape_events")

    arrival_mid = first.mid
    if enforce_min_notional and (target_qty * arrival_mid) < min_order_usd:
        raise ValueError(
            f"order notional ${target_qty * arrival_mid:.2f} below min_order_usd ${min_order_usd:.2f}"
        )

    imm_raw_px = _ioc_sweep_px(target_side, first.bid, first.ask, taker_slip_bp)
    imm_eff_px = imm_raw_px * (1.0 + target_side * taker_fee_bp / BP_DIVISOR)
    imm_is_bp = target_side * (imm_eff_px / arrival_mid - 1.0) * BP_DIVISOR
    fee_diff_thresh = (taker_fee_bp - maker_fee_bp) + first.half_spread_bp

    imm_result = StrategyExecResult(
        strategy="immediate_taker",
        side=target_side,
        target_qty=float(target_qty),
        filled_maker=0.0,
        filled_taker=round(float(target_qty), 10),
        unfilled_qty=0.0,
        maker_fill_ratio=0.0,
        arrival_mid=arrival_mid,
        avg_exec_px=imm_eff_px,
        avg_raw_px=imm_raw_px,
        fees_paid_bp=float(taker_fee_bp),
        is_bp=imm_is_bp,
        savings_vs_taker_bp=0.0,
        reprices=0,
        widen_events=0,
        aborted=False,
        abort_reason=None,
        abort_event_ms=None,
        abort_drift_bp=None,
        peak_vpin=0.0,
        stale_events_skipped=stale_before_first,
        exec_time_ms=0,
        markout_bp=float("nan"),
        decision_trace=(
            ExecStepDecision(
                event_ms=first.event_ms,
                recv_ms=first.effective_recv_ms,
                action="immediate_taker",
                limit_px=imm_raw_px,
                vpin=0.0,
                alpha_score=0.0,
                arrival_drift_bp=0.0,
                fee_diff_threshold_bp=fee_diff_thresh,
                remaining_qty=0.0,
            ),
        ),
    )

    cfg = SmartPassiveConfig(
        maker_fee_bp=maker_fee_bp,
        taker_fee_bp=taker_fee_bp,
        taker_slip_bp=taker_slip_bp,
        max_adverse_drift_bp=max_adverse_drift_bp,
        vpin_abort=vpin_abort,
        vpin_widen=vpin_widen,
        queue_ahead_frac=queue_ahead_frac,
        max_age_ms=max_age_ms,
        horizon_ms=horizon_ms,
        vpin_bucket_vol=vpin_bucket_vol,
        vpin_n_buckets=vpin_n_buckets,
        max_reprices=max_reprices,
        tick_size=tick_size,
        abort_action=abort_action,
        markout_horizon_ms=markout_horizon_ms,
        enforce_min_notional=enforce_min_notional,
        min_order_usd=min_order_usd,
    )
    executor = SmartPassiveExecutor(cfg)
    protected_result = executor.execute(
        target_side, target_qty, tape_events, immediate_taker_is_bp=imm_is_bp
    )
    naive_result = _simulate_naive_chasing_maker(
        target_side,
        target_qty,
        tape_events,
        maker_fee_bp=maker_fee_bp,
        taker_fee_bp=taker_fee_bp,
        taker_slip_bp=taker_slip_bp,
        queue_ahead_frac=queue_ahead_frac,
        max_age_ms=max_age_ms,
        horizon_ms=horizon_ms,
        naive_reprice_bp=naive_reprice_bp,
        naive_max_reprices=naive_max_reprices,
        tick_size=tick_size,
        markout_horizon_ms=markout_horizon_ms,
        immediate_taker_is_bp=imm_is_bp,
    )

    return ExecutionComparison(
        target_side=target_side,
        target_qty=float(target_qty),
        arrival_mid=arrival_mid,
        maker_fee_bp=float(maker_fee_bp),
        taker_fee_bp=float(taker_fee_bp),
        fee_diff_threshold_bp=fee_diff_thresh,
        immediate_taker=imm_result,
        naive_chasing_maker=naive_result,
        adverse_protected_maker=protected_result,
        protected_vs_naive_bp=naive_result.is_bp - protected_result.is_bp,
        protected_vs_taker_bp=imm_result.is_bp - protected_result.is_bp,
        naive_vs_taker_bp=imm_result.is_bp - naive_result.is_bp,
    )


EXECUTION_MODE = "PAPER_SHADOW_ONLY"
PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
WAVE33_INFRA_UPGRADED = True


def apply_wave33_infra_overlay(
    telemetry: Mapping[str, object] | None,
    *,
    now_ms: int,
    max_age_ms: int = 5_000,
    reduce_only: bool = False,
    action: str = "OPEN",
) -> dict[str, object]:
    """Gate a dollar, volume or tick-imbalance bar and price cancel-priority ALO.

    Use the accumulators for the current information bar and measured VPIN.
    The caller supplies exact Decimal thresholds, fee and markout inputs.

    Supply a point-in-time snapshot with an observed_at_ms UTC timestamp.
    Numeric prices, rates and ratios are finite Decimal values.
    """
    if reduce_only is True or (type(action) is str and action in ("HALT", "FLATTEN")):
        return {"allowed": True, "reason": "RISK_REDUCTION"}
    if reduce_only is not False or type(action) is not str or action not in ("OPEN", "ADD", "REBALANCE"):
        return {"allowed": False, "reason": "INVALID_INTENT"}
    snapshot = telemetry
    observed = snapshot.get("observed_at_ms") if isinstance(snapshot, Mapping) else None
    if (
        type(observed) is not int or type(now_ms) is not int or type(max_age_ms) is not int
        or observed < 0 or not 0 <= now_ms - observed <= max_age_ms
    ):
        return {"allowed": False, "reason": "STALE_TELEMETRY"}

    def number(key, minimum=None, maximum=None):
        value = snapshot[key]
        # The legacy import allowlist excludes decimal. Use the supplied Decimal.
        cls = type(value)
        if (cls.__module__, cls.__name__) != ("decimal", "Decimal") or not value.is_finite():
            raise ValueError("finite Decimal required")
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def integer(key, minimum=None, maximum=None):
        value = snapshot[key]
        if type(value) is not int:
            raise ValueError(key)
        if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
            raise ValueError(key)
        return value

    def flag(key):
        value = snapshot[key]
        if type(value) is not bool:
            raise ValueError(key)
        return value

    try:
        clock = snapshot["clock"]
        dollar = number("dollar_volume", 0)
        volume = number("base_volume", 0)
        ticks = integer("signed_tick_count")
        threshold = number("bar_threshold", 0)
        vpin = number("vpin", 0, 1)
        vpin_limit = number("vpin_limit", 0, 1)
        post_only = flag("post_only")
        cancel_priority = flag("cancel_priority")
        save = number("cancel_save_probability", 0, 1)
        fee = number("fee_bp")
        markout = number("adverse_markout_bp", 0)
        gross = number("gross_edge_bp")
        if type(clock) is not str or threshold == 0:
            raise ValueError("clock or bar_threshold")
        bar_ready = {"DOLLAR": dollar, "VOLUME": volume, "TIB": abs(ticks)}[clock] >= threshold
        if not (post_only and cancel_priority):
            return {"allowed": False, "reason": "CANCEL_PRIORITY_REQUIRED"}
        if vpin >= vpin_limit:
            return {"allowed": False, "reason": "VPIN_TOXICITY"}
        if not bar_ready:
            return {"allowed": False, "reason": "BAR_NOT_READY", "bar_ready": False}
        cost = fee + markout * (1 - save)
        net = gross - cost
        return {
            "allowed": net > 0, "reason": "PASS" if net > 0 else "ALO_COST_GATE",
            "bar_ready": True, "alo_cost_bp": cost, "net_edge_bp": net,
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}
