"""Stoikov Markov microprice, causal Kyle's lambda, multi-level OFI, and FIFO
queue-position passive maker quote-offset engine.

Strictly offline, deterministic, pure stdlib + numpy (zero network, signing,
or file I/O). Formal mathematical specification lives in
``docs/pending/STRAT_ORDERBOOK_MICROPRICE_ALPHA.md``.

Why this module exists:
  Passive touch market-making earns half-spread on balanced two-sided flow but
  bleeds heavily to informed adverse selection during directional sweeps and
  thin-book shocks. This engine unifies four strictly causal microstructure
  estimators on L2 orderbook streams:
    1. Stoikov (2018) volume-weighted mid and causal multi-state Markov
       continuation microprice fitted strictly on transitions <= t.
    2. Causal rolling OLS/EWMA Kyle's lambda (permanent price-impact slope)
       with t-statistic and liquidity regime tagging (LIQUID / THIN /
       TOXIC_IMPACT).
    3. Multi-level Cont-Kukanov-Stoikov Order-Flow Imbalance (ML-OFI) across
       L1-L5 with exponential depth decay.
    4. FIFO queue-position fill-probability and expected-PnL quote-offset
       optimizer selecting optimal passive bid/ask offsets (0..5 ticks) or
       PULL_QUOTE when expected adverse selection + maker fee exceeds spread.

All public outputs are JSON-serializable with ``json.dumps(..., allow_nan=False)``.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

import numpy as np

# Default Hyperliquid base-tier perp maker fee and venue rules (GROUND_TRUTH.md §1.1)
DEFAULT_MAKER_FEE_BP: float = 1.5
DEFAULT_MIN_ORDER_USD: float = 10.0
DEFAULT_MAX_AGE_MS: int = 30_000
_EPS: float = 1e-12
_MAX_FINITE_TSTAT: float = 1000.0


def _safe_float(value: float, default: float = 0.0) -> float:
    """Convert numeric scalar to a finite native Python float."""
    val = float(value)
    return val if math.isfinite(val) else float(default)


def hl_tick(price: float) -> float:
    """Hyperliquid 5-significant-figure tick rule (GROUND_TRUTH.md §1.1)."""
    if not math.isfinite(price) or price <= 0.0:
        raise ValueError(f"price must be finite and positive, got {price!r}")
    return float(10.0 ** (math.floor(math.log10(price)) - 4))


def _tick_decimals(tick_size: float) -> int:
    if tick_size <= 0.0 or not math.isfinite(tick_size):
        return 8
    return max(0, min(12, -int(math.floor(math.log10(tick_size))) + 2))


def quantize_passive_price(
    side: int,
    target_px: float,
    best_bid: float,
    best_ask: float,
    tick_size: float,
) -> float:
    """Quantize a post-only ALO price onto the tick grid without crossing touch.

    side = +1 (bid): rounded down to tick, strictly < best_ask and > 0.
    side = -1 (ask): rounded up to tick, strictly > best_bid.
    """
    if side not in (+1, -1):
        raise ValueError(f"side must be +1 or -1, got {side!r}")
    if tick_size <= 0.0 or not math.isfinite(tick_size):
        raise ValueError(f"tick_size must be finite and positive, got {tick_size!r}")
    dec = _tick_decimals(tick_size)
    if side == +1:
        raw = math.floor(target_px / tick_size + 1e-9) * tick_size
        max_bid = math.floor((best_ask - tick_size) / tick_size + 1e-9) * tick_size
        px = min(raw, max_bid)
        if px >= best_ask - 1e-12:
            px = best_ask - tick_size
        px = round(max(px, tick_size), dec)
        if px >= best_ask:
            px = round(best_ask - tick_size, dec)
        return float(max(px, tick_size))
    raw = math.ceil(target_px / tick_size - 1e-9) * tick_size
    min_ask = math.ceil((best_bid + tick_size) / tick_size - 1e-9) * tick_size
    px = max(raw, min_ask)
    if px <= best_bid + 1e-12:
        px = best_bid + tick_size
    px = round(px, dec)
    if px <= best_bid:
        px = round(best_bid + tick_size, dec)
    return float(px)


# ---------------------------------------------------------------------------
# Data Structures (strictly JSON-safe with allow_nan=False)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class L2OrderBookTick:
    """Single L2 orderbook snapshot with optional contemporaneous aggressive flow.

    Clock domains are kept strictly separate (GROUND_TRUTH.md §0.2, §6.1):
      - ``event_ms``: exchange event timestamp in epoch UTC milliseconds.
      - ``recv_ms``: local receipt timestamp in epoch UTC milliseconds
        (defaults to ``event_ms`` in offline replay).
    """

    event_ms: int
    bids: Tuple[Tuple[float, float], ...]
    asks: Tuple[Tuple[float, float], ...]
    recv_ms: Optional[int] = None
    trade_signed_vol: float = 0.0
    trade_px: Optional[float] = None
    trade_buy_vol: float = 0.0
    trade_sell_vol: float = 0.0
    tid: Optional[int] = None
    tick_size: Optional[float] = None

    def __post_init__(self) -> None:
        norm_bids = tuple((float(p), float(q)) for p, q in self.bids)
        norm_asks = tuple((float(p), float(q)) for p, q in self.asks)
        object.__setattr__(self, "event_ms", int(self.event_ms))
        object.__setattr__(self, "bids", norm_bids)
        object.__setattr__(self, "asks", norm_asks)
        if self.recv_ms is not None:
            object.__setattr__(self, "recv_ms", int(self.recv_ms))
        object.__setattr__(self, "trade_signed_vol", float(self.trade_signed_vol))
        if self.trade_px is not None:
            object.__setattr__(self, "trade_px", float(self.trade_px))
        object.__setattr__(self, "trade_buy_vol", float(self.trade_buy_vol))
        object.__setattr__(self, "trade_sell_vol", float(self.trade_sell_vol))
        if self.tick_size is not None:
            object.__setattr__(self, "tick_size", float(self.tick_size))

    @property
    def effective_recv_ms(self) -> int:
        if self.recv_ms is None:
            return self.event_ms
        return max(self.event_ms, self.recv_ms)

    @property
    def best_bid(self) -> float:
        return self.bids[0][0] if self.bids else 0.0

    @property
    def best_bid_sz(self) -> float:
        return self.bids[0][1] if self.bids else 0.0

    @property
    def best_ask(self) -> float:
        return self.asks[0][0] if self.asks else 0.0

    @property
    def best_ask_sz(self) -> float:
        return self.asks[0][1] if self.asks else 0.0

    @property
    def mid_px(self) -> float:
        return 0.5 * (self.best_bid + self.best_ask)

    @property
    def spread_px(self) -> float:
        return self.best_ask - self.best_bid

    @property
    def effective_tick_size(self) -> float:
        if self.tick_size is not None and math.isfinite(self.tick_size) and self.tick_size > 0.0:
            return self.tick_size
        m = self.mid_px
        if math.isfinite(m) and m > 0.0:
            return hl_tick(m)
        return 0.01

    @property
    def effective_buy_vol(self) -> float:
        if self.trade_buy_vol > 0.0 or self.trade_sell_vol > 0.0:
            return max(self.trade_buy_vol, 0.0)
        return max(self.trade_signed_vol, 0.0)

    @property
    def effective_sell_vol(self) -> float:
        if self.trade_buy_vol > 0.0 or self.trade_sell_vol > 0.0:
            return max(self.trade_sell_vol, 0.0)
        return max(-self.trade_signed_vol, 0.0)

    def is_valid(self) -> bool:
        """Check strict book integrity: finite, positive, uncrossed, ordered levels."""
        if self.event_ms < 0:
            return False
        if self.recv_ms is not None and self.recv_ms < 0:
            return False
        if not self.bids or not self.asks:
            return False
        if not (
            math.isfinite(self.trade_signed_vol)
            and math.isfinite(self.trade_buy_vol)
            and math.isfinite(self.trade_sell_vol)
        ):
            return False
        if self.trade_buy_vol < 0.0 or self.trade_sell_vol < 0.0:
            return False
        if self.trade_px is not None and (not math.isfinite(self.trade_px) or self.trade_px <= 0.0):
            return False
        if self.tick_size is not None and (not math.isfinite(self.tick_size) or self.tick_size <= 0.0):
            return False

        prev_bid: Optional[float] = None
        for p, q in self.bids:
            if not (math.isfinite(p) and math.isfinite(q)) or p <= 0.0 or q < 0.0:
                return False
            if prev_bid is not None and p >= prev_bid:
                return False
            prev_bid = p

        prev_ask: Optional[float] = None
        for p, q in self.asks:
            if not (math.isfinite(p) and math.isfinite(q)) or p <= 0.0 or q < 0.0:
                return False
            if prev_ask is not None and p <= prev_ask:
                return False
            prev_ask = p

        return self.bids[0][0] < self.asks[0][0]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_ms": self.event_ms,
            "recv_ms": self.recv_ms,
            "bids": [[_safe_float(p), _safe_float(q)] for p, q in self.bids],
            "asks": [[_safe_float(p), _safe_float(q)] for p, q in self.asks],
            "trade_signed_vol": _safe_float(self.trade_signed_vol),
            "trade_px": None if self.trade_px is None else _safe_float(self.trade_px),
            "trade_buy_vol": _safe_float(self.trade_buy_vol),
            "trade_sell_vol": _safe_float(self.trade_sell_vol),
            "tid": self.tid,
            "tick_size": None if self.tick_size is None else _safe_float(self.tick_size),
        }


class WeightedMidImbalance(NamedTuple):
    """Exact Stoikov (2018) L1 weighted mid-price and normalized volume imbalance."""

    weighted_mid: float
    imbalance: float

    def to_dict(self) -> Dict[str, float]:
        return {
            "weighted_mid": _safe_float(self.weighted_mid),
            "imbalance": _safe_float(self.imbalance),
        }


@dataclass(frozen=True)
class MarkovMicropriceEstimate:
    """Single-tick output of causal Stoikov Markov microprice estimation."""

    event_ms: int
    recv_ms: int
    valid: bool
    is_stale: bool
    best_bid: float
    best_ask: float
    mid_px: float
    spread_px: float
    weighted_mid: float
    imbalance: float
    imbalance_bin: int
    spread_state: int
    markov_adjustment_px: float
    markov_microprice: float
    markov_microprice_raw: float
    crossed_touch: bool
    microprice_edge_bp: float
    transitions_observed: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_ms": int(self.event_ms),
            "recv_ms": int(self.recv_ms),
            "valid": bool(self.valid),
            "is_stale": bool(self.is_stale),
            "best_bid": _safe_float(self.best_bid),
            "best_ask": _safe_float(self.best_ask),
            "mid_px": _safe_float(self.mid_px),
            "spread_px": _safe_float(self.spread_px),
            "weighted_mid": _safe_float(self.weighted_mid),
            "imbalance": _safe_float(self.imbalance),
            "imbalance_bin": int(self.imbalance_bin),
            "spread_state": int(self.spread_state),
            "markov_adjustment_px": _safe_float(self.markov_adjustment_px),
            "markov_microprice": _safe_float(self.markov_microprice),
            "markov_microprice_raw": _safe_float(self.markov_microprice_raw),
            "crossed_touch": bool(self.crossed_touch),
            "microprice_edge_bp": _safe_float(self.microprice_edge_bp),
            "transitions_observed": int(self.transitions_observed),
        }


@dataclass(frozen=True)
class KylesLambdaEstimate:
    """Single-step output of causal rolling Kyle's lambda estimation."""

    index: int
    kyles_lambda: float
    intercept: float
    t_stat: float
    r_squared: float
    residual_std: float
    impact_ratio: float
    n_obs: int
    valid: bool
    regime: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": int(self.index),
            "kyles_lambda": _safe_float(self.kyles_lambda),
            "intercept": _safe_float(self.intercept),
            "t_stat": _safe_float(self.t_stat),
            "r_squared": _safe_float(self.r_squared),
            "residual_std": _safe_float(self.residual_std),
            "impact_ratio": _safe_float(self.impact_ratio),
            "n_obs": int(self.n_obs),
            "valid": bool(self.valid),
            "regime": str(self.regime),
        }


@dataclass(frozen=True)
class MultiLevelOFIEstimate:
    """Single-tick output of causal Multi-Level OFI (L1-L5)."""

    event_ms: int
    recv_ms: int
    valid: bool
    is_stale: bool
    level_ofi: Tuple[float, ...]
    weighted_ofi: float
    instant_score: float
    rolling_weighted_ofi: float
    composite_score: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_ms": int(self.event_ms),
            "recv_ms": int(self.recv_ms),
            "valid": bool(self.valid),
            "is_stale": bool(self.is_stale),
            "level_ofi": [_safe_float(v) for v in self.level_ofi],
            "weighted_ofi": _safe_float(self.weighted_ofi),
            "instant_score": _safe_float(self.instant_score),
            "rolling_weighted_ofi": _safe_float(self.rolling_weighted_ofi),
            "composite_score": _safe_float(self.composite_score),
        }


@dataclass(frozen=True)
class MicrostructureState:
    """Unified strictly causal microstructure state at a single L2 tick."""

    event_ms: int
    recv_ms: int
    valid: bool
    is_stale: bool
    best_bid: float
    best_ask: float
    mid_px: float
    spread_px: float
    spread_bp: float
    weighted_mid: float
    imbalance: float
    imbalance_bin: int
    spread_state: int
    markov_adjustment_px: float
    markov_microprice: float
    markov_microprice_raw: float
    crossed_touch: bool
    microprice_edge_bp: float
    kyles_lambda: float
    kyles_lambda_tstat: float
    kyles_lambda_r2: float
    liquidity_regime: str
    ml_ofi_levels: Tuple[float, ...]
    ml_ofi_weighted: float
    ml_ofi_score: float
    transitions_observed: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_ms": int(self.event_ms),
            "recv_ms": int(self.recv_ms),
            "valid": bool(self.valid),
            "is_stale": bool(self.is_stale),
            "best_bid": _safe_float(self.best_bid),
            "best_ask": _safe_float(self.best_ask),
            "mid_px": _safe_float(self.mid_px),
            "spread_px": _safe_float(self.spread_px),
            "spread_bp": _safe_float(self.spread_bp),
            "weighted_mid": _safe_float(self.weighted_mid),
            "imbalance": _safe_float(self.imbalance),
            "imbalance_bin": int(self.imbalance_bin),
            "spread_state": int(self.spread_state),
            "markov_adjustment_px": _safe_float(self.markov_adjustment_px),
            "markov_microprice": _safe_float(self.markov_microprice),
            "markov_microprice_raw": _safe_float(self.markov_microprice_raw),
            "crossed_touch": bool(self.crossed_touch),
            "microprice_edge_bp": _safe_float(self.microprice_edge_bp),
            "kyles_lambda": _safe_float(self.kyles_lambda),
            "kyles_lambda_tstat": _safe_float(self.kyles_lambda_tstat),
            "kyles_lambda_r2": _safe_float(self.kyles_lambda_r2),
            "liquidity_regime": str(self.liquidity_regime),
            "ml_ofi_levels": [_safe_float(v) for v in self.ml_ofi_levels],
            "ml_ofi_weighted": _safe_float(self.ml_ofi_weighted),
            "ml_ofi_score": _safe_float(self.ml_ofi_score),
            "transitions_observed": int(self.transitions_observed),
        }


@dataclass(frozen=True)
class MakerOffsetDecision:
    """Optimal passive bid/ask tick-offset decision or PULL_QUOTE protection."""

    action: str
    bid_action: str
    ask_action: str
    bid_offset_ticks: Optional[int]
    ask_offset_ticks: Optional[int]
    bid_price: Optional[float]
    ask_price: Optional[float]
    bid_fill_prob: float
    ask_fill_prob: float
    bid_expected_adverse_bp: float
    ask_expected_adverse_bp: float
    bid_expected_pnl_bp: float
    ask_expected_pnl_bp: float
    bid_candidates: Tuple[Dict[str, float], ...]
    ask_candidates: Tuple[Dict[str, float], ...]
    half_spread_bp: float
    kyles_lambda_impact_bp: float
    microprice_edge_bp: float
    maker_fee_bp: float
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action": str(self.action),
            "bid_action": str(self.bid_action),
            "ask_action": str(self.ask_action),
            "bid_offset_ticks": None if self.bid_offset_ticks is None else int(self.bid_offset_ticks),
            "ask_offset_ticks": None if self.ask_offset_ticks is None else int(self.ask_offset_ticks),
            "bid_price": None if self.bid_price is None else _safe_float(self.bid_price),
            "ask_price": None if self.ask_price is None else _safe_float(self.ask_price),
            "bid_fill_prob": _safe_float(self.bid_fill_prob),
            "ask_fill_prob": _safe_float(self.ask_fill_prob),
            "bid_expected_adverse_bp": _safe_float(self.bid_expected_adverse_bp),
            "ask_expected_adverse_bp": _safe_float(self.ask_expected_adverse_bp),
            "bid_expected_pnl_bp": _safe_float(self.bid_expected_pnl_bp),
            "ask_expected_pnl_bp": _safe_float(self.ask_expected_pnl_bp),
            "bid_candidates": [
                {k: _safe_float(v) for k, v in cand.items()} for cand in self.bid_candidates
            ],
            "ask_candidates": [
                {k: _safe_float(v) for k, v in cand.items()} for cand in self.ask_candidates
            ],
            "half_spread_bp": _safe_float(self.half_spread_bp),
            "kyles_lambda_impact_bp": _safe_float(self.kyles_lambda_impact_bp),
            "microprice_edge_bp": _safe_float(self.microprice_edge_bp),
            "maker_fee_bp": _safe_float(self.maker_fee_bp),
            "reason": str(self.reason),
        }


@dataclass(frozen=True)
class MakerFillRecord:
    """Single passive maker fill recorded during causal L2 replay."""

    event_ms: int
    side: int
    fill_price: float
    fill_qty: float
    mid_at_fill: float
    spread_capture_bp: float
    fee_usd: float
    offset_ticks: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_ms": int(self.event_ms),
            "side": int(self.side),
            "fill_price": _safe_float(self.fill_price),
            "fill_qty": _safe_float(self.fill_qty),
            "mid_at_fill": _safe_float(self.mid_at_fill),
            "spread_capture_bp": _safe_float(self.spread_capture_bp),
            "fee_usd": _safe_float(self.fee_usd),
            "offset_ticks": int(self.offset_ticks),
        }


@dataclass(frozen=True)
class MakerStepTrace:
    """Strictly causal per-tick trace entry (depends only on data <= t)."""

    event_ms: int
    action: str
    bid_offset_ticks: Optional[int]
    ask_offset_ticks: Optional[int]
    bid_price: Optional[float]
    ask_price: Optional[float]
    fill_qty_bid: float
    fill_qty_ask: float
    inventory_base: float
    cash_usd: float
    equity_usd: float
    microprice_edge_bp: float
    kyles_lambda: float
    liquidity_regime: str
    ml_ofi_score: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_ms": int(self.event_ms),
            "action": str(self.action),
            "bid_offset_ticks": None if self.bid_offset_ticks is None else int(self.bid_offset_ticks),
            "ask_offset_ticks": None if self.ask_offset_ticks is None else int(self.ask_offset_ticks),
            "bid_price": None if self.bid_price is None else _safe_float(self.bid_price),
            "ask_price": None if self.ask_price is None else _safe_float(self.ask_price),
            "fill_qty_bid": _safe_float(self.fill_qty_bid),
            "fill_qty_ask": _safe_float(self.fill_qty_ask),
            "inventory_base": _safe_float(self.inventory_base),
            "cash_usd": _safe_float(self.cash_usd),
            "equity_usd": _safe_float(self.equity_usd),
            "microprice_edge_bp": _safe_float(self.microprice_edge_bp),
            "kyles_lambda": _safe_float(self.kyles_lambda),
            "liquidity_regime": str(self.liquidity_regime),
            "ml_ofi_score": _safe_float(self.ml_ofi_score),
        }


@dataclass(frozen=True)
class MakerReplaySummary:
    """Aggregate execution and PnL metrics for a single causal maker policy."""

    quotes_posted: int
    quotes_pulled: int
    fill_count: int
    fill_rate: float
    total_filled_base: float
    total_notional_usd: float
    mean_markout_1s_bp: float
    mean_markout_5s_bp: float
    mean_adverse_selection_1s_bp: float
    mean_adverse_selection_5s_bp: float
    mean_spread_capture_bp: float
    total_maker_fees_usd: float
    gross_pnl_usd: float
    net_pnl_usd: float
    max_abs_inventory_base: float
    final_inventory_base: float
    rejected_orders: int
    duplicate_tids_skipped: int
    avg_offset_ticks: float
    fills: Tuple[MakerFillRecord, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "quotes_posted": int(self.quotes_posted),
            "quotes_pulled": int(self.quotes_pulled),
            "fill_count": int(self.fill_count),
            "fill_rate": _safe_float(self.fill_rate),
            "total_filled_base": _safe_float(self.total_filled_base),
            "total_notional_usd": _safe_float(self.total_notional_usd),
            "mean_markout_1s_bp": _safe_float(self.mean_markout_1s_bp),
            "mean_markout_5s_bp": _safe_float(self.mean_markout_5s_bp),
            "mean_adverse_selection_1s_bp": _safe_float(self.mean_adverse_selection_1s_bp),
            "mean_adverse_selection_5s_bp": _safe_float(self.mean_adverse_selection_5s_bp),
            "mean_spread_capture_bp": _safe_float(self.mean_spread_capture_bp),
            "total_maker_fees_usd": _safe_float(self.total_maker_fees_usd),
            "gross_pnl_usd": _safe_float(self.gross_pnl_usd),
            "net_pnl_usd": _safe_float(self.net_pnl_usd),
            "max_abs_inventory_base": _safe_float(self.max_abs_inventory_base),
            "final_inventory_base": _safe_float(self.final_inventory_base),
            "rejected_orders": int(self.rejected_orders),
            "duplicate_tids_skipped": int(self.duplicate_tids_skipped),
            "avg_offset_ticks": _safe_float(self.avg_offset_ticks),
            "fills": [f.to_dict() for f in self.fills],
        }


@dataclass(frozen=True)
class MakerSimulationComparison:
    """Side-by-side causal replay comparison: microprice alpha maker vs naive touch."""

    smart_maker: MakerReplaySummary
    naive_touch_maker: MakerReplaySummary
    net_pnl_improvement_usd: float
    adverse_selection_reduction_1s_bp: float
    adverse_selection_reduction_5s_bp: float
    markout_improvement_1s_bp: float
    markout_improvement_5s_bp: float
    smart_trace: Tuple[MakerStepTrace, ...]
    naive_trace: Tuple[MakerStepTrace, ...]
    microstructure_states: Tuple[MicrostructureState, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "smart_maker": self.smart_maker.to_dict(),
            "naive_touch_maker": self.naive_touch_maker.to_dict(),
            "net_pnl_improvement_usd": _safe_float(self.net_pnl_improvement_usd),
            "adverse_selection_reduction_1s_bp": _safe_float(self.adverse_selection_reduction_1s_bp),
            "adverse_selection_reduction_5s_bp": _safe_float(self.adverse_selection_reduction_5s_bp),
            "markout_improvement_1s_bp": _safe_float(self.markout_improvement_1s_bp),
            "markout_improvement_5s_bp": _safe_float(self.markout_improvement_5s_bp),
            "smart_trace": [s.to_dict() for s in self.smart_trace],
            "naive_trace": [s.to_dict() for s in self.naive_trace],
            "microstructure_states": [st.to_dict() for st in self.microstructure_states],
        }


# ---------------------------------------------------------------------------
# 1. Stoikov (2018) Weighted Mid & Causal Markov Microprice
# ---------------------------------------------------------------------------


def compute_weighted_mid_and_imbalance(tick: L2OrderBookTick) -> WeightedMidImbalance:
    """Exact Stoikov (2018) L1 volume-weighted mid-price and imbalance.

    P_wm = (V_a * P_b + V_b * P_a) / (V_a + V_b) = P_mid + 0.5 * spread * I
    I    = (V_b - V_a) / (V_b + V_a) in [-1, +1]

    Exact boundary identities:
      - I = +1 (V_b > 0, V_a = 0) -> P_wm == best_ask
      - I = -1 (V_b = 0, V_a > 0) -> P_wm == best_bid
      - I =  0 (V_b == V_a)       -> P_wm == mid
    """
    if not tick.is_valid():
        raise ValueError("tick has invalid, crossed, or non-finite orderbook levels")
    pb, vb = tick.best_bid, tick.best_bid_sz
    pa, va = tick.best_ask, tick.best_ask_sz
    denom = vb + va
    if denom <= 0.0:
        return WeightedMidImbalance(weighted_mid=0.5 * (pb + pa), imbalance=0.0)
    imbalance = (vb - va) / denom
    imbalance = max(-1.0, min(1.0, imbalance))
    weighted_mid = (va * pb + vb * pa) / denom
    # Guard against floating-point overshoot beyond exact touch bounds
    weighted_mid = max(pb, min(pa, weighted_mid))
    return WeightedMidImbalance(weighted_mid=float(weighted_mid), imbalance=float(imbalance))


def _imbalance_to_bin(imbalance: float, n_bins: int) -> int:
    """Antisymmetric binning of I in [-1, 1] into 0..n_bins-1: bin(-I) == n_bins-1-bin(I)."""
    clipped = max(-1.0, min(1.0, float(imbalance)))
    if clipped == 0.0:
        return n_bins // 2
    if clipped < 0.0:
        return (n_bins - 1) - _imbalance_to_bin(-clipped, n_bins)
    raw = (clipped + 1.0) * 0.5 * n_bins
    return min(n_bins - 1, max(0, int(math.floor(raw))))


def _bin_center(bin_idx: int, n_bins: int) -> float:
    return -1.0 + (2.0 * bin_idx + 1.0) / float(n_bins)


def _spread_to_state(spread_px: float, tick_size: float, n_spread_states: int) -> int:
    if n_spread_states <= 1:
        return 0
    s_ticks = spread_px / max(tick_size, _EPS)
    if n_spread_states == 2:
        return 0 if s_ticks <= 1.5 else 1
    if n_spread_states == 3:
        if s_ticks <= 1.5:
            return 0
        if s_ticks <= 3.5:
            return 1
        return 2
    return min(n_spread_states - 1, max(0, int(round(s_ticks)) - 1))


def _solve_markov_adjustments(
    c_q: np.ndarray,
    c_r: np.ndarray,
    j_sum: np.ndarray,
    n_obs: np.ndarray,
    n_imbalance_bins: int,
    n_spread_states: int,
    prior_strength: float,
    markov_order: int,
    continuation_decay: float,
    max_q_row_sum: float,
) -> np.ndarray:
    """Solve Stoikov (2018) multi-jump Markov continuation vector g_state in spread units.

    Uses a Bayesian first-order weighted-mid prior so (I - Q) is strictly
    diagonally dominant and invertible on every tick, reducing identically to
    0.5 * bar_I_b when zero transitions have been observed.
    """
    n_states = n_imbalance_bins * n_spread_states
    q_mat = np.zeros((n_states, n_states), dtype=np.float64)
    r_mat = np.zeros((n_states, n_states), dtype=np.float64)
    b_vec = np.zeros(n_states, dtype=np.float64)

    for s_idx in range(n_spread_states):
        if n_imbalance_bins % 2 == 1:
            center_bins = ((n_imbalance_bins // 2, 1.0),)
        else:
            center_bins = (
                (n_imbalance_bins // 2 - 1, 0.5),
                (n_imbalance_bins // 2, 0.5),
            )
        for b_idx in range(n_imbalance_bins):
            row = s_idx * n_imbalance_bins + b_idx
            bar_i = _bin_center(b_idx, n_imbalance_bins)
            denom = float(n_obs[row]) + prior_strength

            q_row = c_q[row].copy()
            q_row[row] += 0.5 * prior_strength
            r_row = c_r[row].copy()
            for cb, w in center_bins:
                r_row[s_idx * n_imbalance_bins + cb] += 0.5 * prior_strength * w

            q_probs = q_row / denom
            r_probs = r_row / denom
            q_sum = float(q_probs.sum())
            if q_sum > max_q_row_sum:
                scale = max_q_row_sum / q_sum
                q_probs *= scale
                r_sum = float(r_probs.sum())
                if r_sum > _EPS:
                    r_probs *= (1.0 - max_q_row_sum) / r_sum
                else:
                    for cb, w in center_bins:
                        r_probs[s_idx * n_imbalance_bins + cb] += (1.0 - max_q_row_sum) * w

            q_mat[row] = q_probs
            r_mat[row] = r_probs
            b_vec[row] = (float(j_sum[row]) + 0.25 * prior_strength * bar_i) / denom

    eye_minus_q = np.eye(n_states, dtype=np.float64) - q_mat
    g1 = np.linalg.solve(eye_minus_q, b_vec)
    b_absorb = np.linalg.solve(eye_minus_q, r_mat)

    g_total = g1.copy()
    term = g1.copy()
    for _ in range(1, markov_order):
        term = continuation_decay * (b_absorb @ term)
        g_total = g_total + term
    return g_total


def estimate_markov_microprice_causal(
    ticks: Sequence[L2OrderBookTick],
    n_imbalance_bins: int = 5,
    *,
    n_spread_states: int = 3,
    markov_order: int = 3,
    continuation_decay: float = 0.5,
    prior_strength: float = 5.0,
    ewma_decay: float = 1.0,
    window: Optional[int] = None,
    symmetrize: bool = True,
    clip_to_touch: bool = True,
    max_age_ms: Optional[int] = DEFAULT_MAX_AGE_MS,
    max_q_row_sum: float = 0.98,
) -> List[MarkovMicropriceEstimate]:
    """Strictly causal expanding/rolling Stoikov (2018) Markov microprice estimator.

    At every tick ``t``, the Markov transition matrices ``Q`` (no mid-change)
    and ``R`` (mid-change) and expected jump vector ``b`` are fitted strictly on
    transitions observed at timestamps ``<= t``. Modifying or shuffling any
    ticks strictly after ``t`` leaves estimates ``0..t`` bit-for-bit invariant.
    """
    if n_imbalance_bins < 2:
        raise ValueError(f"n_imbalance_bins must be >= 2, got {n_imbalance_bins}")
    if n_spread_states < 1:
        raise ValueError(f"n_spread_states must be >= 1, got {n_spread_states}")
    if markov_order < 1:
        raise ValueError(f"markov_order must be >= 1, got {markov_order}")
    if prior_strength <= 0.0 or not math.isfinite(prior_strength):
        raise ValueError(f"prior_strength must be finite and > 0, got {prior_strength}")
    if not (0.0 < ewma_decay <= 1.0) or not math.isfinite(ewma_decay):
        raise ValueError(f"ewma_decay must be in (0, 1], got {ewma_decay}")
    if window is not None and window < 1:
        raise ValueError(f"window must be >= 1 when set, got {window}")

    n_states = n_imbalance_bins * n_spread_states
    c_q = np.zeros((n_states, n_states), dtype=np.float64)
    c_r = np.zeros((n_states, n_states), dtype=np.float64)
    j_sum = np.zeros(n_states, dtype=np.float64)
    n_obs = np.zeros(n_states, dtype=np.float64)
    trans_window: Optional[deque[Tuple[int, int, int, int, bool, float]]] = (
        deque(maxlen=window) if window is not None else None
    )

    prev_valid: Optional[Tuple[int, int, float, float, int]] = None  # (b_idx, s_idx, mid, spread, avail_ms)
    prev_avail_ms: Optional[int] = None
    transitions_seen = 0
    results: List[MarkovMicropriceEstimate] = []

    def _add_transition(
        b0: int, s0: int, b1: int, s1: int, is_jump: bool, delta_norm: float,
        mat_q: np.ndarray, mat_r: np.ndarray, vec_j: np.ndarray, vec_n: np.ndarray,
    ) -> None:
        r0 = s0 * n_imbalance_bins + b0
        r1 = s1 * n_imbalance_bins + b1
        if symmetrize:
            mb0 = (n_imbalance_bins - 1) - b0
            mb1 = (n_imbalance_bins - 1) - b1
            mr0 = s0 * n_imbalance_bins + mb0
            mr1 = s1 * n_imbalance_bins + mb1
            w = 0.5
            vec_n[r0] += w
            vec_n[mr0] += w
            if is_jump:
                mat_r[r0, r1] += w
                mat_r[mr0, mr1] += w
                vec_j[r0] += w * delta_norm
                vec_j[mr0] -= w * delta_norm
            else:
                mat_q[r0, r1] += w
                mat_q[mr0, mr1] += w
        else:
            vec_n[r0] += 1.0
            if is_jump:
                mat_r[r0, r1] += 1.0
                vec_j[r0] += delta_norm
            else:
                mat_q[r0, r1] += 1.0

    for tick in ticks:
        avail_ms = tick.effective_recv_ms
        arrival_stale = (
            max_age_ms is not None
            and tick.recv_ms is not None
            and (tick.recv_ms - tick.event_ms) > max_age_ms
        )
        out_of_order = prev_avail_ms is not None and avail_ms < prev_avail_ms
        if not tick.is_valid() or arrival_stale or out_of_order:
            results.append(
                MarkovMicropriceEstimate(
                    event_ms=tick.event_ms,
                    recv_ms=avail_ms,
                    valid=False,
                    is_stale=bool(arrival_stale or out_of_order),
                    best_bid=_safe_float(tick.best_bid),
                    best_ask=_safe_float(tick.best_ask),
                    mid_px=_safe_float(tick.mid_px),
                    spread_px=_safe_float(tick.spread_px),
                    weighted_mid=_safe_float(tick.mid_px),
                    imbalance=0.0,
                    imbalance_bin=n_imbalance_bins // 2,
                    spread_state=0,
                    markov_adjustment_px=0.0,
                    markov_microprice=_safe_float(tick.mid_px),
                    markov_microprice_raw=_safe_float(tick.mid_px),
                    crossed_touch=False,
                    microprice_edge_bp=0.0,
                    transitions_observed=transitions_seen,
                )
            )
            if arrival_stale:
                prev_valid = None
            continue

        prev_avail_ms = avail_ms
        wm, imb = compute_weighted_mid_and_imbalance(tick)
        mid_px = tick.mid_px
        spread_px = tick.spread_px
        b_idx = _imbalance_to_bin(imb, n_imbalance_bins)
        s_idx = _spread_to_state(spread_px, tick.effective_tick_size, n_spread_states)

        if prev_valid is not None:
            pb_idx, ps_idx, p_mid, p_spread, p_avail = prev_valid
            gap_stale = max_age_ms is not None and (avail_ms - p_avail) > max_age_ms
            if not gap_stale:
                delta_mid = mid_px - p_mid
                delta_norm = delta_mid / max(p_spread, _EPS)
                is_jump = abs(delta_mid) > 1e-12 * max(1.0, p_mid)
                transitions_seen += 1
                if trans_window is not None:
                    trans_window.append((pb_idx, ps_idx, b_idx, s_idx, is_jump, delta_norm))
                    c_q.fill(0.0)
                    c_r.fill(0.0)
                    j_sum.fill(0.0)
                    n_obs.fill(0.0)
                    for tb0, ts0, tb1, ts1, tj, td in trans_window:
                        if ewma_decay < 1.0:
                            c_q *= ewma_decay
                            c_r *= ewma_decay
                            j_sum *= ewma_decay
                            n_obs *= ewma_decay
                        _add_transition(tb0, ts0, tb1, ts1, tj, td, c_q, c_r, j_sum, n_obs)
                else:
                    if ewma_decay < 1.0:
                        c_q *= ewma_decay
                        c_r *= ewma_decay
                        j_sum *= ewma_decay
                        n_obs *= ewma_decay
                    _add_transition(pb_idx, ps_idx, b_idx, s_idx, is_jump, delta_norm, c_q, c_r, j_sum, n_obs)

        prev_valid = (b_idx, s_idx, mid_px, spread_px, avail_ms)

        g_state = _solve_markov_adjustments(
            c_q=c_q,
            c_r=c_r,
            j_sum=j_sum,
            n_obs=n_obs,
            n_imbalance_bins=n_imbalance_bins,
            n_spread_states=n_spread_states,
            prior_strength=prior_strength,
            markov_order=markov_order,
            continuation_decay=continuation_decay,
            max_q_row_sum=max_q_row_sum,
        )
        state_row = s_idx * n_imbalance_bins + b_idx
        bar_i = _bin_center(b_idx, n_imbalance_bins)
        # Continuous intra-bin adjustment preserves exact weighted-mid identity at t=0
        g_norm = float(g_state[state_row]) + 0.5 * (imb - bar_i)
        raw_micro = mid_px + spread_px * g_norm
        crossed_touch = bool(raw_micro < tick.best_bid - 1e-12 or raw_micro > tick.best_ask + 1e-12)
        micro_px = max(tick.best_bid, min(tick.best_ask, raw_micro)) if clip_to_touch else raw_micro
        adj_px = micro_px - mid_px
        edge_bp = (adj_px / max(mid_px, _EPS)) * 1e4

        results.append(
            MarkovMicropriceEstimate(
                event_ms=tick.event_ms,
                recv_ms=avail_ms,
                valid=True,
                is_stale=False,
                best_bid=tick.best_bid,
                best_ask=tick.best_ask,
                mid_px=mid_px,
                spread_px=spread_px,
                weighted_mid=wm,
                imbalance=imb,
                imbalance_bin=b_idx,
                spread_state=s_idx,
                markov_adjustment_px=_safe_float(adj_px),
                markov_microprice=_safe_float(micro_px),
                markov_microprice_raw=_safe_float(raw_micro),
                crossed_touch=crossed_touch,
                microprice_edge_bp=_safe_float(edge_bp),
                transitions_observed=transitions_seen,
            )
        )

    return results


# ---------------------------------------------------------------------------
# 2. Causal Rolling Kyle's Lambda (Permanent Price-Impact Slope)
# ---------------------------------------------------------------------------


def compute_kyles_lambda_causal(
    signed_volumes: Sequence[float],
    price_changes: Sequence[float],
    window: int = 50,
    *,
    min_periods: int = 5,
    include_intercept: bool = True,
    ewma_halflife: Optional[float] = None,
    thin_lambda_threshold: Optional[float] = None,
    toxic_lambda_threshold: Optional[float] = None,
    thin_tstat: float = 2.0,
    toxic_tstat: float = 3.5,
    thin_ratio: float = 2.0,
    toxic_ratio: float = 4.0,
) -> List[KylesLambdaEstimate]:
    """Strictly causal rolling OLS / EWMA Kyle's lambda regression.

    Fits ``Delta P_tau = alpha + lambda * SignedVolume_tau + eps_tau`` over
    ``tau in [max(0, t - window + 1), ..., t]`` (zero lookahead). Classifies
    each tick into ``LIQUID``, ``THIN``, or ``TOXIC_IMPACT``.
    """
    if len(signed_volumes) != len(price_changes):
        raise ValueError(
            f"signed_volumes ({len(signed_volumes)}) and price_changes ({len(price_changes)}) must have equal length"
        )
    if window < 3:
        raise ValueError(f"window must be >= 3, got {window}")
    if min_periods < 3:
        raise ValueError(f"min_periods must be >= 3, got {min_periods}")
    if ewma_halflife is not None and (not math.isfinite(ewma_halflife) or ewma_halflife <= 0.0):
        raise ValueError(f"ewma_halflife must be finite and > 0, got {ewma_halflife}")

    x_arr = np.asarray(signed_volumes, dtype=np.float64)
    y_arr = np.asarray(price_changes, dtype=np.float64)
    n_total = len(x_arr)
    prior_positive_lambdas: List[float] = []
    results: List[KylesLambdaEstimate] = []

    for t in range(n_total):
        start = max(0, t - window + 1)
        xw = x_arr[start : t + 1]
        yw = y_arr[start : t + 1]
        finite_mask = np.isfinite(xw) & np.isfinite(yw)
        xf = xw[finite_mask]
        yf = yw[finite_mask]
        n = int(len(xf))
        dof_sub = 2 if include_intercept else 1

        if n < min_periods or n <= dof_sub:
            results.append(
                KylesLambdaEstimate(
                    index=t,
                    kyles_lambda=0.0,
                    intercept=0.0,
                    t_stat=0.0,
                    r_squared=0.0,
                    residual_std=0.0,
                    impact_ratio=1.0,
                    n_obs=n,
                    valid=False,
                    regime="LIQUID",
                )
            )
            continue

        if ewma_halflife is not None:
            ages = np.arange(n - 1, -1, -1, dtype=np.float64)
            w = np.power(2.0, -ages / ewma_halflife)
            w_sum = float(np.sum(w))
            w_norm = w / max(w_sum, _EPS)
            n_eff = float((w_sum * w_sum) / max(float(np.sum(w * w)), _EPS))
            if include_intercept:
                x_mean = float(np.sum(w_norm * xf))
                y_mean = float(np.sum(w_norm * yf))
                dx = xf - x_mean
                dy = yf - y_mean
            else:
                x_mean = 0.0
                y_mean = 0.0
                dx = xf
                dy = yf
            sxx = float(np.sum(w_norm * dx * dx))
            sxy = float(np.sum(w_norm * dx * dy))
            syy = float(np.sum(w_norm * dy * dy))
            if sxx <= 1e-18 or n_eff <= dof_sub:
                results.append(
                    KylesLambdaEstimate(
                        index=t,
                        kyles_lambda=0.0,
                        intercept=0.0,
                        t_stat=0.0,
                        r_squared=0.0,
                        residual_std=0.0,
                        impact_ratio=1.0,
                        n_obs=n,
                        valid=False,
                        regime="LIQUID",
                    )
                )
                continue
            lam = sxy / sxx
            alpha = (y_mean - lam * x_mean) if include_intercept else 0.0
            resid = yf - (alpha + lam * xf)
            sse_w = float(np.sum(w_norm * resid * resid))
            var_e = sse_w * (n_eff / max(n_eff - dof_sub, 1e-6))
            se_lam = math.sqrt(max(var_e / max(n_eff * sxx, 1e-30), 0.0))
            r2 = max(0.0, min(1.0, 1.0 - sse_w / syy)) if syy > 1e-18 else 0.0
            resid_std = math.sqrt(max(var_e, 0.0))
        else:
            if include_intercept:
                x_mean = float(np.mean(xf))
                y_mean = float(np.mean(yf))
                dx = xf - x_mean
                dy = yf - y_mean
            else:
                x_mean = 0.0
                y_mean = 0.0
                dx = xf
                dy = yf
            sxx = float(np.dot(dx, dx))
            sxy = float(np.dot(dx, dy))
            syy = float(np.dot(dy, dy))
            if sxx <= 1e-18:
                results.append(
                    KylesLambdaEstimate(
                        index=t,
                        kyles_lambda=0.0,
                        intercept=0.0,
                        t_stat=0.0,
                        r_squared=0.0,
                        residual_std=0.0,
                        impact_ratio=1.0,
                        n_obs=n,
                        valid=False,
                        regime="LIQUID",
                    )
                )
                continue
            lam = sxy / sxx
            alpha = (y_mean - lam * x_mean) if include_intercept else 0.0
            resid = yf - (alpha + lam * xf)
            sse = float(np.dot(resid, resid))
            dof = n - dof_sub
            var_e = sse / float(dof)
            se_lam = math.sqrt(max(var_e / sxx, 0.0))
            r2 = max(0.0, min(1.0, 1.0 - sse / syy)) if syy > 1e-18 else 0.0
            resid_std = math.sqrt(max(var_e, 0.0))

        if se_lam > 1e-15:
            t_stat = max(-_MAX_FINITE_TSTAT, min(_MAX_FINITE_TSTAT, lam / se_lam))
        elif abs(lam) > 1e-15:
            t_stat = _MAX_FINITE_TSTAT if lam > 0.0 else -_MAX_FINITE_TSTAT
        else:
            t_stat = 0.0

        # Strictly causal baseline uses only prior (< t) positive valid lambdas
        if len(prior_positive_lambdas) >= min_periods:
            baseline_lam = float(np.percentile(prior_positive_lambdas, 35.0))
        else:
            baseline_lam = 0.0
        impact_ratio = (lam / baseline_lam) if (baseline_lam > 1e-15 and lam > 0.0) else 1.0

        # Regime classification
        if thin_lambda_threshold is not None or toxic_lambda_threshold is not None:
            tox_thr = toxic_lambda_threshold if toxic_lambda_threshold is not None else float("inf")
            thin_thr = thin_lambda_threshold if thin_lambda_threshold is not None else tox_thr
            if lam >= tox_thr and t_stat >= thin_tstat:
                regime = "TOXIC_IMPACT"
            elif lam >= thin_thr and t_stat >= thin_tstat:
                regime = "THIN"
            else:
                regime = "LIQUID"
        else:
            if lam > 0.0 and baseline_lam > 1e-15:
                if impact_ratio >= toxic_ratio and t_stat >= toxic_tstat:
                    regime = "TOXIC_IMPACT"
                elif impact_ratio >= thin_ratio and t_stat >= thin_tstat:
                    regime = "THIN"
                else:
                    regime = "LIQUID"
            else:
                regime = "LIQUID"

        if lam > 0.0 and math.isfinite(lam):
            prior_positive_lambdas.append(float(lam))

        results.append(
            KylesLambdaEstimate(
                index=t,
                kyles_lambda=_safe_float(lam),
                intercept=_safe_float(alpha),
                t_stat=_safe_float(t_stat),
                r_squared=_safe_float(r2),
                residual_std=_safe_float(resid_std),
                impact_ratio=_safe_float(impact_ratio, 1.0),
                n_obs=n,
                valid=True,
                regime=regime,
            )
        )

    return results


# ---------------------------------------------------------------------------
# 3. Multi-Level Cont-Kukanov-Stoikov Order-Flow Imbalance (ML-OFI, L1-L5)
# ---------------------------------------------------------------------------


def _level_ofi_pair(
    prev_levels: Tuple[Tuple[float, float], ...],
    cur_levels: Tuple[Tuple[float, float], ...],
    level_idx: int,
    is_bid: bool,
) -> Tuple[float, float]:
    """Exact single-level CKS flow increment and volume bound (q_prev + q_cur)."""
    has_prev = level_idx < len(prev_levels)
    has_cur = level_idx < len(cur_levels)
    if not has_prev and not has_cur:
        return 0.0, 0.0
    if has_cur and not has_prev:
        q_cur = cur_levels[level_idx][1]
        return q_cur, q_cur
    if has_prev and not has_cur:
        q_prev = prev_levels[level_idx][1]
        return -q_prev, q_prev

    p_prev, q_prev = prev_levels[level_idx]
    p_cur, q_cur = cur_levels[level_idx]
    vol_bound = q_prev + q_cur
    if is_bid:
        if p_cur > p_prev:
            return q_cur, vol_bound
        if p_cur < p_prev:
            return -q_prev, vol_bound
        return q_cur - q_prev, vol_bound
    if p_cur < p_prev:
        return q_cur, vol_bound
    if p_cur > p_prev:
        return -q_prev, vol_bound
    return q_cur - q_prev, vol_bound


def compute_multilevel_ofi_causal(
    ticks: Sequence[L2OrderBookTick],
    levels: int = 5,
    decay: float = 0.6,
    *,
    rolling_window: int = 10,
    max_age_ms: Optional[int] = DEFAULT_MAX_AGE_MS,
) -> List[MultiLevelOFIEstimate]:
    """Strictly causal Multi-Level Cont-Kukanov-Stoikov OFI across L1..L_levels.

    Exponential depth weights ``w_m = decay**(m-1) / sum_j decay**(j-1)``.
    Responds positively to bid additions and ask cancellations, and negatively
    to ask additions and bid cancellations across every level 1..levels.
    """
    if levels < 1:
        raise ValueError(f"levels must be >= 1, got {levels}")
    if not (0.0 < decay <= 1.0) or not math.isfinite(decay):
        raise ValueError(f"decay must be in (0, 1], got {decay}")
    if rolling_window < 1:
        raise ValueError(f"rolling_window must be >= 1, got {rolling_window}")

    raw_w = np.array([decay ** i for i in range(levels)], dtype=np.float64)
    weights = raw_w / float(np.sum(raw_w))

    prev_valid_tick: Optional[L2OrderBookTick] = None
    prev_avail_ms: Optional[int] = None
    ofi_hist: deque[float] = deque(maxlen=rolling_window)
    depth_hist: deque[float] = deque(maxlen=rolling_window)
    results: List[MultiLevelOFIEstimate] = []
    zeros_levels = tuple(0.0 for _ in range(levels))

    for tick in ticks:
        avail_ms = tick.effective_recv_ms
        arrival_stale = (
            max_age_ms is not None
            and tick.recv_ms is not None
            and (tick.recv_ms - tick.event_ms) > max_age_ms
        )
        out_of_order = prev_avail_ms is not None and avail_ms < prev_avail_ms
        if not tick.is_valid() or arrival_stale or out_of_order:
            results.append(
                MultiLevelOFIEstimate(
                    event_ms=tick.event_ms,
                    recv_ms=avail_ms,
                    valid=False,
                    is_stale=bool(arrival_stale or out_of_order),
                    level_ofi=zeros_levels,
                    weighted_ofi=0.0,
                    instant_score=0.0,
                    rolling_weighted_ofi=0.0,
                    composite_score=0.0,
                )
            )
            if arrival_stale:
                prev_valid_tick = None
            continue

        prev_avail_ms = avail_ms
        cur_weighted_depth = 0.0
        for m in range(levels):
            qb = tick.bids[m][1] if m < len(tick.bids) else 0.0
            qa = tick.asks[m][1] if m < len(tick.asks) else 0.0
            cur_weighted_depth += float(weights[m]) * 0.5 * (qb + qa)

        gap_stale = (
            prev_valid_tick is not None
            and max_age_ms is not None
            and (avail_ms - prev_valid_tick.effective_recv_ms) > max_age_ms
        )
        if prev_valid_tick is None or gap_stale:
            if gap_stale:
                ofi_hist.clear()
                depth_hist.clear()
            prev_valid_tick = tick
            depth_hist.append(cur_weighted_depth)
            results.append(
                MultiLevelOFIEstimate(
                    event_ms=tick.event_ms,
                    recv_ms=avail_ms,
                    valid=True,
                    is_stale=False,
                    level_ofi=zeros_levels,
                    weighted_ofi=0.0,
                    instant_score=0.0,
                    rolling_weighted_ofi=0.0,
                    composite_score=0.0,
                )
            )
            continue

        level_ofis: List[float] = []
        weighted_ofi = 0.0
        weighted_denom = 0.0
        for m in range(levels):
            eb, db = _level_ofi_pair(prev_valid_tick.bids, tick.bids, m, is_bid=True)
            ea, da = _level_ofi_pair(prev_valid_tick.asks, tick.asks, m, is_bid=False)
            ofi_m = eb - ea
            level_ofis.append(_safe_float(ofi_m))
            w_m = float(weights[m])
            weighted_ofi += w_m * ofi_m
            weighted_denom += w_m * (db + da)

        instant_score = (weighted_ofi / weighted_denom) if weighted_denom > _EPS else 0.0
        instant_score = max(-1.0, min(1.0, instant_score))

        ofi_hist.append(weighted_ofi)
        depth_hist.append(cur_weighted_depth)
        rolling_ofi = float(sum(ofi_hist))
        mean_depth = float(sum(depth_hist)) / float(len(depth_hist))
        if rolling_window == 1:
            composite_score = instant_score
        else:
            composite_score = math.tanh(rolling_ofi / max(2.0 * mean_depth, _EPS))

        prev_valid_tick = tick
        results.append(
            MultiLevelOFIEstimate(
                event_ms=tick.event_ms,
                recv_ms=avail_ms,
                valid=True,
                is_stale=False,
                level_ofi=tuple(level_ofis),
                weighted_ofi=_safe_float(weighted_ofi),
                instant_score=_safe_float(instant_score),
                rolling_weighted_ofi=_safe_float(rolling_ofi),
                composite_score=_safe_float(composite_score),
            )
        )

    return results


# ---------------------------------------------------------------------------
# Unified Causal Microstructure State Pipeline
# ---------------------------------------------------------------------------


def compute_microstructure_states_causal(
    ticks: Sequence[L2OrderBookTick],
    *,
    n_imbalance_bins: int = 5,
    n_spread_states: int = 3,
    kyle_window: int = 50,
    ofi_levels: int = 5,
    ofi_decay: float = 0.6,
    ofi_rolling_window: int = 10,
    clip_to_touch: bool = True,
    max_age_ms: Optional[int] = DEFAULT_MAX_AGE_MS,
) -> List[MicrostructureState]:
    """Compute unified strictly causal MicrostructureState series over L2 ticks."""
    markov_series = estimate_markov_microprice_causal(
        ticks,
        n_imbalance_bins=n_imbalance_bins,
        n_spread_states=n_spread_states,
        clip_to_touch=clip_to_touch,
        max_age_ms=max_age_ms,
    )
    ofi_series = compute_multilevel_ofi_causal(
        ticks,
        levels=ofi_levels,
        decay=ofi_decay,
        rolling_window=ofi_rolling_window,
        max_age_ms=max_age_ms,
    )

    # Causal mid changes and deduplicated signed trade volumes for Kyle's lambda
    signed_vols: List[float] = []
    price_changes: List[float] = []
    seen_tids: set[int] = set()
    prev_mid: Optional[float] = None
    for tick, mk in zip(ticks, markov_series):
        if not mk.valid:
            signed_vols.append(float("nan"))
            price_changes.append(float("nan"))
            if mk.is_stale:
                prev_mid = None
            continue
        is_dup = tick.tid is not None and tick.tid in seen_tids
        if tick.tid is not None and not is_dup:
            seen_tids.add(tick.tid)
        sv = 0.0 if is_dup else tick.trade_signed_vol
        dp = 0.0 if prev_mid is None else (mk.mid_px - prev_mid)
        prev_mid = mk.mid_px
        signed_vols.append(sv)
        price_changes.append(dp)

    kyle_series = compute_kyles_lambda_causal(
        signed_vols,
        price_changes,
        window=kyle_window,
    )

    states: List[MicrostructureState] = []
    for mk, ky, ofi in zip(markov_series, kyle_series, ofi_series):
        valid = bool(mk.valid and ofi.valid)
        spread_bp = (mk.spread_px / max(mk.mid_px, _EPS)) * 1e4 if valid else 0.0
        states.append(
            MicrostructureState(
                event_ms=mk.event_ms,
                recv_ms=mk.recv_ms,
                valid=valid,
                is_stale=bool(mk.is_stale or ofi.is_stale),
                best_bid=mk.best_bid,
                best_ask=mk.best_ask,
                mid_px=mk.mid_px,
                spread_px=mk.spread_px,
                spread_bp=_safe_float(spread_bp),
                weighted_mid=mk.weighted_mid,
                imbalance=mk.imbalance,
                imbalance_bin=mk.imbalance_bin,
                spread_state=mk.spread_state,
                markov_adjustment_px=mk.markov_adjustment_px,
                markov_microprice=mk.markov_microprice,
                markov_microprice_raw=mk.markov_microprice_raw,
                crossed_touch=mk.crossed_touch,
                microprice_edge_bp=mk.microprice_edge_bp,
                kyles_lambda=ky.kyles_lambda if valid else 0.0,
                kyles_lambda_tstat=ky.t_stat if valid else 0.0,
                kyles_lambda_r2=ky.r_squared if valid else 0.0,
                liquidity_regime=ky.regime if valid else "TOXIC_IMPACT",
                ml_ofi_levels=ofi.level_ofi,
                ml_ofi_weighted=ofi.weighted_ofi,
                ml_ofi_score=ofi.composite_score if valid else 0.0,
                transitions_observed=mk.transitions_observed,
            )
        )
    return states


# ---------------------------------------------------------------------------
# 4. FIFO Queue-Position Fill Probability & Optimal Maker Quote Offset
# ---------------------------------------------------------------------------


def _queue_ahead_at_offset(
    tick: L2OrderBookTick,
    side: int,
    offset_ticks: int,
    quote_px: float,
    queue_ahead_touch: float,
    order_qty_base: float,
) -> float:
    """Cumulative FIFO volume strictly ahead of our passive quote at offset k."""
    if offset_ticks == 0:
        return max(queue_ahead_touch, 0.0) + 0.5 * order_qty_base

    levels = tick.bids if side == +1 else tick.asks
    strictly_better = 0.0
    same_level = 0.0
    for px, sz in levels:
        if side == +1:
            if px > quote_px + 1e-12:
                strictly_better += sz
            elif abs(px - quote_px) <= 1e-12:
                same_level += sz
        else:
            if px < quote_px - 1e-12:
                strictly_better += sz
            elif abs(px - quote_px) <= 1e-12:
                same_level += sz
    # If the synthetic book has fewer levels than k, assume at least touch queue ahead
    if strictly_better <= 0.0:
        strictly_better = max(queue_ahead_touch, tick.best_bid_sz if side == +1 else tick.best_ask_sz)
    level_ahead = same_level if same_level > 0.0 else 0.5 * max(queue_ahead_touch, order_qty_base)
    return strictly_better + level_ahead + 0.5 * order_qty_base


def optimize_maker_quote_offset(
    tick: L2OrderBookTick,
    microprice_edge_bp: float,
    kyles_lambda: float,
    queue_ahead_base: float,
    order_qty_base: float,
    maker_fee_bp: float = DEFAULT_MAKER_FEE_BP,
    *,
    max_offset_ticks: int = 5,
    expected_arrival_vol_base: Optional[float] = None,
    queue_ahead_ask_base: Optional[float] = None,
    ml_ofi_score: float = 0.0,
    liquidity_regime: str = "LIQUID",
    base_adverse_bp: float = 0.25,
    tick_decay_kappa: float = 0.75,
    adverse_decay_eta: float = 0.35,
    kyle_queue_informed_frac: float = 0.50,
    kyle_arrival_vol_frac: float = 0.65,
    kyle_tail_floor: float = 0.55,
    favorable_micro_weight: float = 0.25,
    ofi_adverse_scale_bp: float = 1.5,
    min_edge_bp: float = 0.0,
    inventory_base: float = 0.0,
    max_inventory_base: float = float("inf"),
    inventory_skew_bp_per_unit: float = 0.0,
    is_stale: bool = False,
) -> MakerOffsetDecision:
    """Select optimal passive bid & ask tick offsets (0..max_offset_ticks) or PULL_QUOTE.

    Evaluates FIFO queue-position fill probability and conditional adverse
    selection for each offset ``k in {0, ..., max_offset_ticks}``:

        edge_per_fill(k) = capture_bp(k) + fav_micro_bp - E[AS | fill, k] - maker_fee_bp
        E[PnL(k)]        = P_fill(k) * edge_per_fill(k)

    Pulls a side (``PULL_QUOTE``) whenever no passive offset yields expected
    positive net edge (for example when adverse selection + Kyle's lambda +
    maker fee exceeds half-spread + tick cushion) or when the book is stale,
    invalid, or inventory caps block risk-increasing fills.
    """
    if (
        is_stale
        or not tick.is_valid()
        or not (
            math.isfinite(microprice_edge_bp)
            and math.isfinite(kyles_lambda)
            and math.isfinite(queue_ahead_base)
            and math.isfinite(order_qty_base)
            and math.isfinite(maker_fee_bp)
            and math.isfinite(ml_ofi_score)
            and math.isfinite(inventory_base)
        )
        or order_qty_base <= 0.0
        or max_offset_ticks < 0
    ):
        return MakerOffsetDecision(
            action="PULL_QUOTE",
            bid_action="PULL_QUOTE",
            ask_action="PULL_QUOTE",
            bid_offset_ticks=None,
            ask_offset_ticks=None,
            bid_price=None,
            ask_price=None,
            bid_fill_prob=0.0,
            ask_fill_prob=0.0,
            bid_expected_adverse_bp=0.0,
            ask_expected_adverse_bp=0.0,
            bid_expected_pnl_bp=0.0,
            ask_expected_pnl_bp=0.0,
            bid_candidates=(),
            ask_candidates=(),
            half_spread_bp=0.0,
            kyles_lambda_impact_bp=0.0,
            microprice_edge_bp=_safe_float(microprice_edge_bp),
            maker_fee_bp=_safe_float(maker_fee_bp),
            reason="invalid_or_stale_book",
        )

    mid_px = tick.mid_px
    tick_sz = tick.effective_tick_size
    half_spread_bp = (0.5 * tick.spread_px / max(mid_px, _EPS)) * 1e4
    tick_bp = (tick_sz / max(mid_px, _EPS)) * 1e4

    q_bid_touch = max(queue_ahead_base, 0.0)
    q_ask_touch = max(queue_ahead_base if queue_ahead_ask_base is None else queue_ahead_ask_base, 0.0)

    explicit_arrival = (
        expected_arrival_vol_base is not None
        and math.isfinite(expected_arrival_vol_base)
        and expected_arrival_vol_base > 0.0
    )
    if explicit_arrival:
        v_arr = float(expected_arrival_vol_base)
    else:
        avg_touch = 0.5 * (tick.best_bid_sz + tick.best_ask_sz)
        v_arr = max(2.0 * avg_touch, 2.0 * (max(q_bid_touch, q_ask_touch) + order_qty_base), 1e-6)

    regime_mult = {
        "LIQUID": 1.0,
        "THIN": 1.35,
        "TOXIC_IMPACT": 1.85,
    }.get(liquidity_regime, 1.0)

    lam_pos = max(float(kyles_lambda), 0.0)
    z_micro = max(-2.0, min(2.0, microprice_edge_bp / max(half_spread_bp, tick_bp, 1.0)))
    avg_q_touch = 0.5 * (q_bid_touch + q_ask_touch)
    ref_sweep_vol = order_qty_base + kyle_queue_informed_frac * avg_q_touch
    if explicit_arrival:
        ref_sweep_vol = max(ref_sweep_vol, kyle_arrival_vol_frac * v_arr)
    kyle_impact_ref_bp = (lam_pos * ref_sweep_vol / max(mid_px, _EPS)) * 1e4

    def _evaluate_side(side: int, q_touch: float, allowed: bool) -> Tuple[
        str, Optional[int], Optional[float], float, float, float, Tuple[Dict[str, float], ...]
    ]:
        # Kyle impact scaled to expected informed sweep size (never shrinks just because touch thinned!)
        sweep_vol = order_qty_base + kyle_queue_informed_frac * q_touch
        if explicit_arrival:
            sweep_vol = max(sweep_vol, kyle_arrival_vol_frac * v_arr)
        side_kyle_bp = (lam_pos * sweep_vol / max(mid_px, _EPS)) * 1e4
        # Adverse directional flow against this side (+1 bid hurt by negative microprice/OFI)
        adverse_micro_bp = max(-side * microprice_edge_bp, 0.0)
        fav_micro_bp = favorable_micro_weight * max(side * microprice_edge_bp, 0.0)
        adverse_ofi_bp = ofi_adverse_scale_bp * max(-side * ml_ofi_score, 0.0)
        # Inventory risk skew: long inventory penalizes adding bids, rewards reducing asks
        inv_cost_bp = side * inventory_base * inventory_skew_bp_per_unit

        flow_mult = max(0.5, min(1.5, math.exp(-0.15 * side * z_micro)))
        candidates: List[Dict[str, float]] = []
        best_choice: Optional[Tuple[float, int, float, float, float]] = None

        for k in range(max_offset_ticks + 1):
            raw_target = (tick.best_bid - k * tick_sz) if side == +1 else (tick.best_ask + k * tick_sz)
            quote_px = quantize_passive_price(side, raw_target, tick.best_bid, tick.best_ask, tick_sz)
            capture_bp = (side * (mid_px - quote_px) / max(mid_px, _EPS)) * 1e4

            q_ahead_k = _queue_ahead_at_offset(tick, side, k, quote_px, q_touch, order_qty_base)
            p_fill = min(1.0, max(0.0, math.exp(-tick_decay_kappa * k - q_ahead_k / v_arr) * flow_mult))

            decay_factor = math.exp(-adverse_decay_eta * k)
            touch_adverse = base_adverse_bp + (1.0 - kyle_tail_floor) * side_kyle_bp + adverse_micro_bp + adverse_ofi_bp
            expected_as_bp = regime_mult * (touch_adverse * decay_factor + kyle_tail_floor * side_kyle_bp)

            edge_per_fill_bp = capture_bp + fav_micro_bp - expected_as_bp - maker_fee_bp - inv_cost_bp
            expected_pnl_bp = p_fill * edge_per_fill_bp

            candidates.append(
                {
                    "offset_ticks": float(k),
                    "quote_price": _safe_float(quote_px),
                    "fill_prob": _safe_float(p_fill),
                    "gross_edge_bp": _safe_float(capture_bp),
                    "expected_adverse_bp": _safe_float(expected_as_bp),
                    "maker_fee_bp": _safe_float(maker_fee_bp),
                    "expected_pnl_bp": _safe_float(expected_pnl_bp),
                }
            )

            if allowed and p_fill > 0.0 and edge_per_fill_bp > min_edge_bp and expected_pnl_bp > 0.0:
                if best_choice is None or expected_pnl_bp > best_choice[0] + 1e-12:
                    best_choice = (expected_pnl_bp, k, quote_px, p_fill, expected_as_bp)

        if not allowed or best_choice is None:
            touch_as = candidates[0]["expected_adverse_bp"] if candidates else 0.0
            return "PULL_QUOTE", None, None, 0.0, touch_as, 0.0, tuple(candidates)

        exp_pnl, best_k, best_px, best_pf, best_as = best_choice
        return "QUOTE", best_k, best_px, best_pf, best_as, exp_pnl, tuple(candidates)

    allow_bid = inventory_base < max_inventory_base - 1e-12
    allow_ask = inventory_base > -max_inventory_base + 1e-12

    b_act, b_off, b_px, b_pf, b_as, b_pnl, b_cands = _evaluate_side(+1, q_bid_touch, allow_bid)
    a_act, a_off, a_px, a_pf, a_as, a_pnl, a_cands = _evaluate_side(-1, q_ask_touch, allow_ask)

    if b_act == "QUOTE" and a_act == "QUOTE":
        action = "QUOTE_BOTH"
        if b_off == 0 and a_off == 0:
            reason = "calm_touch_quoting"
        elif b_off != a_off:
            reason = "asymmetric_microprice_skew"
        else:
            reason = "widened_adverse_protection"
    elif b_act == "QUOTE":
        action = "QUOTE_BID_ONLY"
        reason = "inventory_cap_one_sided" if not allow_ask else "ask_pulled_adverse_selection"
    elif a_act == "QUOTE":
        action = "QUOTE_ASK_ONLY"
        reason = "inventory_cap_one_sided" if not allow_bid else "bid_pulled_adverse_selection"
    else:
        action = "PULL_QUOTE"
        reason = "toxic_adverse_selection_pull"

    return MakerOffsetDecision(
        action=action,
        bid_action=b_act,
        ask_action=a_act,
        bid_offset_ticks=b_off,
        ask_offset_ticks=a_off,
        bid_price=b_px,
        ask_price=a_px,
        bid_fill_prob=_safe_float(b_pf),
        ask_fill_prob=_safe_float(a_pf),
        bid_expected_adverse_bp=_safe_float(b_as),
        ask_expected_adverse_bp=_safe_float(a_as),
        bid_expected_pnl_bp=_safe_float(b_pnl),
        ask_expected_pnl_bp=_safe_float(a_pnl),
        bid_candidates=b_cands,
        ask_candidates=a_cands,
        half_spread_bp=_safe_float(half_spread_bp),
        kyles_lambda_impact_bp=_safe_float(kyle_impact_ref_bp),
        microprice_edge_bp=_safe_float(microprice_edge_bp),
        maker_fee_bp=_safe_float(maker_fee_bp),
        reason=reason,
    )


# ---------------------------------------------------------------------------
# 5. Strictly Causal L2 Queue-Priority Maker Replay
# ---------------------------------------------------------------------------


def _book_depth_at_and_better(
    tick: L2OrderBookTick, side: int, price: float
) -> Tuple[float, float]:
    """Return (depth_strictly_better_than_price, depth_at_price) on ``side``."""
    levels = tick.bids if side == +1 else tick.asks
    better = 0.0
    at_px = 0.0
    for px, sz in levels:
        if side == +1:
            if px > price + 1e-12:
                better += sz
            elif abs(px - price) <= 1e-12:
                at_px += sz
        else:
            if px < price - 1e-12:
                better += sz
            elif abs(px - price) <= 1e-12:
                at_px += sz
    return better, at_px


@dataclass
class _MakerBookState:
    """Mutable single-policy replay engine state (internal)."""

    inventory: float = 0.0
    cash: float = 0.0
    total_fees: float = 0.0
    max_abs_inv: float = 0.0
    quotes_posted: int = 0
    quotes_pulled: int = 0
    rejected_orders: int = 0
    duplicate_tids: int = 0
    offset_sum: float = 0.0
    offset_count: int = 0
    # Active resting quotes from t-1: (price, qty, queue_ahead, offset_ticks)
    resting_bid: Optional[Tuple[float, float, float, int]] = None
    resting_ask: Optional[Tuple[float, float, float, int]] = None


def _match_resting_order(
    resting: Optional[Tuple[float, float, float, int]],
    side: int,
    aggressor_vol: float,
    trade_px: Optional[float],
    prev_tick: Optional[L2OrderBookTick],
    cur_tick: L2OrderBookTick,
) -> Tuple[float, Optional[Tuple[float, float, float, int]]]:
    """Strict FIFO queue-priority fill matching against contemporaneous aggressive flow.

    Never fills at mid and never fills without real opposing aggressive volume.
    """
    if resting is None or aggressor_vol <= 0.0:
        return 0.0, resting

    quote_px, quote_qty, q_ahead, offset_ticks = resting
    # Check whether trades traded strictly through our limit price
    swept_through = False
    if trade_px is not None:
        if side == +1 and trade_px < quote_px - 1e-12:
            swept_through = True
        elif side == -1 and trade_px > quote_px + 1e-12:
            swept_through = True
    if side == +1 and cur_tick.best_ask <= quote_px + 1e-12:
        swept_through = True
    elif side == -1 and cur_tick.best_bid >= quote_px - 1e-12:
        swept_through = True

    if swept_through:
        fill_qty = min(quote_qty, aggressor_vol)
        rem_qty = max(0.0, quote_qty - fill_qty)
        next_rest = (quote_px, rem_qty, 0.0, offset_ticks) if rem_qty > 1e-12 else None
        return fill_qty, next_rest

    # Trade strictly away from our passive quote -> zero fill
    if trade_px is not None:
        if side == +1 and trade_px > quote_px + 1e-12:
            return 0.0, resting
        if side == -1 and trade_px < quote_px - 1e-12:
            return 0.0, resting

    # Trade at our price level (or implicit sweep from touch without explicit trade_px)
    better_depth = 0.0
    if prev_tick is not None and trade_px is None:
        better_depth, _ = _book_depth_at_and_better(prev_tick, side, quote_px)

    vol_reaching_level = max(0.0, aggressor_vol - better_depth)
    if vol_reaching_level <= q_ahead:
        new_q = max(0.0, q_ahead - vol_reaching_level)
        return 0.0, (quote_px, quote_qty, new_q, offset_ticks)

    excess = vol_reaching_level - q_ahead
    fill_qty = min(quote_qty, excess)
    rem_qty = max(0.0, quote_qty - fill_qty)
    next_rest = (quote_px, rem_qty, 0.0, offset_ticks) if rem_qty > 1e-12 else None
    return fill_qty, next_rest


def _post_or_keep_quote(
    prev_resting: Optional[Tuple[float, float, float, int]],
    side: int,
    new_px: Optional[float],
    new_offset: Optional[int],
    order_qty_base: float,
    tick: L2OrderBookTick,
    queue_ahead_frac: float,
    inventory: float,
    min_order_usd: float,
) -> Tuple[Optional[Tuple[float, float, float, int]], bool, bool]:
    """Return (new_resting, was_posted, was_rejected_min_notional)."""
    if new_px is None or new_offset is None:
        return None, False, False

    notional = new_px * order_qty_base
    is_full_reducing_close = (
        (side == +1 and inventory < -1e-12 and order_qty_base >= abs(inventory) - 1e-12)
        or (side == -1 and inventory > 1e-12 and order_qty_base >= abs(inventory) - 1e-12)
    )
    if notional < min_order_usd and not is_full_reducing_close:
        return None, False, True

    _, depth_at_px = _book_depth_at_and_better(tick, side, new_px)
    if prev_resting is not None and abs(prev_resting[0] - new_px) <= 1e-12:
        # Preserve remaining FIFO queue priority (capped at current visible depth)
        preserved_q = min(prev_resting[2], depth_at_px)
        return (new_px, order_qty_base, max(preserved_q, 0.0), int(new_offset)), True, False

    new_q = queue_ahead_frac * depth_at_px
    return (new_px, order_qty_base, max(new_q, 0.0), int(new_offset)), True, False


def _evaluate_markouts(
    fills: Sequence[MakerFillRecord],
    valid_times: np.ndarray,
    valid_mids: np.ndarray,
    horizon_ms: int,
) -> Tuple[float, float]:
    """Compute mean realized markout (bps) and mean adverse selection cost (bps) at horizon_ms.

    Only fills whose horizon ``t_f + horizon_ms`` lies within the observed tape
    are averaged, avoiding end-of-tape truncation bias.
    """
    if not fills or len(valid_times) == 0:
        return 0.0, 0.0
    max_t = int(valid_times[-1])
    markouts_bp: List[float] = []
    adverse_bp: List[float] = []
    for f in fills:
        target_t = f.event_ms + horizon_ms
        if target_t > max_t:
            continue
        idx = int(np.searchsorted(valid_times, target_t, side="right")) - 1
        idx = max(0, min(len(valid_mids) - 1, idx))
        fut_mid = float(valid_mids[idx])
        mo = f.side * ((fut_mid - f.fill_price) / max(f.fill_price, _EPS)) * 1e4
        as_cost = -f.side * ((fut_mid - f.mid_at_fill) / max(f.mid_at_fill, _EPS)) * 1e4
        markouts_bp.append(mo)
        adverse_bp.append(as_cost)
    if not markouts_bp:
        return 0.0, 0.0
    return float(np.mean(markouts_bp)), float(np.mean(adverse_bp))


def _summarize_policy(
    st: _MakerBookState,
    fills: Sequence[MakerFillRecord],
    valid_times: np.ndarray,
    valid_mids: np.ndarray,
    final_mid: float,
) -> MakerReplaySummary:
    mo_1s, as_1s = _evaluate_markouts(fills, valid_times, valid_mids, 1_000)
    mo_5s, as_5s = _evaluate_markouts(fills, valid_times, valid_mids, 5_000)
    total_qty = float(sum(f.fill_qty for f in fills))
    total_notional = float(sum(f.fill_price * f.fill_qty for f in fills))
    mean_capture = float(np.mean([f.spread_capture_bp for f in fills])) if fills else 0.0
    net_pnl = st.cash + st.inventory * final_mid
    gross_pnl = net_pnl + st.total_fees
    fill_rate = float(len(fills)) / float(max(st.quotes_posted, 1))
    avg_off = st.offset_sum / float(st.offset_count) if st.offset_count > 0 else 0.0
    return MakerReplaySummary(
        quotes_posted=st.quotes_posted,
        quotes_pulled=st.quotes_pulled,
        fill_count=len(fills),
        fill_rate=_safe_float(fill_rate),
        total_filled_base=_safe_float(total_qty),
        total_notional_usd=_safe_float(total_notional),
        mean_markout_1s_bp=_safe_float(mo_1s),
        mean_markout_5s_bp=_safe_float(mo_5s),
        mean_adverse_selection_1s_bp=_safe_float(as_1s),
        mean_adverse_selection_5s_bp=_safe_float(as_5s),
        mean_spread_capture_bp=_safe_float(mean_capture),
        total_maker_fees_usd=_safe_float(st.total_fees),
        gross_pnl_usd=_safe_float(gross_pnl),
        net_pnl_usd=_safe_float(net_pnl),
        max_abs_inventory_base=_safe_float(st.max_abs_inv),
        final_inventory_base=_safe_float(st.inventory),
        rejected_orders=st.rejected_orders,
        duplicate_tids_skipped=st.duplicate_tids,
        avg_offset_ticks=_safe_float(avg_off),
        fills=tuple(fills),
    )


def simulate_microprice_maker_causal(
    ticks: Sequence[L2OrderBookTick],
    *,
    order_qty_base: float = 1.0,
    maker_fee_bp: float = DEFAULT_MAKER_FEE_BP,
    max_inventory_base: float = 10.0,
    min_order_usd: float = DEFAULT_MIN_ORDER_USD,
    queue_ahead_frac: float = 1.0,
    n_imbalance_bins: int = 5,
    n_spread_states: int = 3,
    kyle_window: int = 50,
    ofi_levels: int = 5,
    ofi_decay: float = 0.6,
    ofi_rolling_window: int = 10,
    max_offset_ticks: int = 5,
    max_age_ms: Optional[int] = DEFAULT_MAX_AGE_MS,
    base_adverse_bp: float = 0.25,
    ofi_adverse_scale_bp: float = 2.0,
    inventory_skew_bp_per_unit: float = 0.15,
) -> MakerSimulationComparison:
    """Strictly causal L2 queue-priority maker replay vs naive touch-quoting.

    Fills at tick ``t`` are matched strictly against quotes placed at ``t - 1``
    using FIFO queue drainage, tick-quantized ALO limit prices, reconnect-replay
    ``tid`` deduplication, ``min_order_usd`` checks, and inventory caps.
    """
    if order_qty_base <= 0.0 or not math.isfinite(order_qty_base):
        raise ValueError(f"order_qty_base must be finite and > 0, got {order_qty_base}")
    if max_inventory_base <= 0.0 or not math.isfinite(max_inventory_base):
        raise ValueError(f"max_inventory_base must be finite and > 0, got {max_inventory_base}")
    if not (0.0 <= queue_ahead_frac <= 1.0):
        raise ValueError(f"queue_ahead_frac must be in [0, 1], got {queue_ahead_frac}")

    states = compute_microstructure_states_causal(
        ticks,
        n_imbalance_bins=n_imbalance_bins,
        n_spread_states=n_spread_states,
        kyle_window=kyle_window,
        ofi_levels=ofi_levels,
        ofi_decay=ofi_decay,
        ofi_rolling_window=ofi_rolling_window,
        max_age_ms=max_age_ms,
    )

    smart = _MakerBookState()
    naive = _MakerBookState()
    smart_fills: List[MakerFillRecord] = []
    naive_fills: List[MakerFillRecord] = []
    smart_trace: List[MakerStepTrace] = []
    naive_trace: List[MakerStepTrace] = []

    seen_tids: set[int] = set()
    vol_hist: deque[float] = deque(maxlen=max(kyle_window, 10))
    prev_valid_tick: Optional[L2OrderBookTick] = None
    last_valid_mid = 0.0
    valid_times_list: List[int] = []
    valid_mids_list: List[float] = []

    for tick, st in zip(ticks, states):
        if not st.valid:
            # Fail-safe: pull resting quotes on invalid or stale tick
            smart.resting_bid = None
            smart.resting_ask = None
            naive.resting_bid = None
            naive.resting_ask = None
            smart.quotes_pulled += 2
            naive.quotes_pulled += 2
            smart_trace.append(
                MakerStepTrace(
                    event_ms=tick.event_ms,
                    action="PULL_QUOTE",
                    bid_offset_ticks=None,
                    ask_offset_ticks=None,
                    bid_price=None,
                    ask_price=None,
                    fill_qty_bid=0.0,
                    fill_qty_ask=0.0,
                    inventory_base=_safe_float(smart.inventory),
                    cash_usd=_safe_float(smart.cash),
                    equity_usd=_safe_float(smart.cash + smart.inventory * last_valid_mid),
                    microprice_edge_bp=0.0,
                    kyles_lambda=0.0,
                    liquidity_regime="TOXIC_IMPACT",
                    ml_ofi_score=0.0,
                )
            )
            naive_trace.append(
                MakerStepTrace(
                    event_ms=tick.event_ms,
                    action="PULL_QUOTE",
                    bid_offset_ticks=None,
                    ask_offset_ticks=None,
                    bid_price=None,
                    ask_price=None,
                    fill_qty_bid=0.0,
                    fill_qty_ask=0.0,
                    inventory_base=_safe_float(naive.inventory),
                    cash_usd=_safe_float(naive.cash),
                    equity_usd=_safe_float(naive.cash + naive.inventory * last_valid_mid),
                    microprice_edge_bp=0.0,
                    kyles_lambda=0.0,
                    liquidity_regime="TOXIC_IMPACT",
                    ml_ofi_score=0.0,
                )
            )
            if st.is_stale:
                prev_valid_tick = None
            continue

        last_valid_mid = st.mid_px
        valid_times_list.append(tick.event_ms)
        valid_mids_list.append(st.mid_px)

        # Deduplicate reconnect replay trades strictly causally
        is_dup_tid = tick.tid is not None and tick.tid in seen_tids
        if tick.tid is not None and not is_dup_tid:
            seen_tids.add(tick.tid)
        if is_dup_tid:
            smart.duplicate_tids += 1
            naive.duplicate_tids += 1
            buy_vol = 0.0
            sell_vol = 0.0
        else:
            buy_vol = tick.effective_buy_vol
            sell_vol = tick.effective_sell_vol

        # 1. Match fills against resting quotes placed at t - 1 (strictly causal)
        def _apply_fills(
            engine: _MakerBookState,
            fills_out: List[MakerFillRecord],
        ) -> Tuple[float, float]:
            fb_qty = 0.0
            fa_qty = 0.0
            if engine.resting_bid is not None and sell_vol > 0.0:
                b_px = engine.resting_bid[0]
                b_off = engine.resting_bid[3]
                fb_qty, engine.resting_bid = _match_resting_order(
                    engine.resting_bid, +1, sell_vol, tick.trade_px, prev_valid_tick, tick
                )
                if fb_qty > 0.0:
                    notional = b_px * fb_qty
                    fee = notional * (maker_fee_bp * 1e-4)
                    engine.inventory += fb_qty
                    engine.cash -= notional + fee
                    engine.total_fees += fee
                    engine.max_abs_inv = max(engine.max_abs_inv, abs(engine.inventory))
                    cap_bp = ((st.mid_px - b_px) / max(st.mid_px, _EPS)) * 1e4
                    fills_out.append(
                        MakerFillRecord(
                            event_ms=tick.event_ms,
                            side=+1,
                            fill_price=b_px,
                            fill_qty=fb_qty,
                            mid_at_fill=st.mid_px,
                            spread_capture_bp=_safe_float(cap_bp),
                            fee_usd=_safe_float(fee),
                            offset_ticks=b_off,
                        )
                    )
            if engine.resting_ask is not None and buy_vol > 0.0:
                a_px = engine.resting_ask[0]
                a_off = engine.resting_ask[3]
                fa_qty, engine.resting_ask = _match_resting_order(
                    engine.resting_ask, -1, buy_vol, tick.trade_px, prev_valid_tick, tick
                )
                if fa_qty > 0.0:
                    notional = a_px * fa_qty
                    fee = notional * (maker_fee_bp * 1e-4)
                    engine.inventory -= fa_qty
                    engine.cash += notional - fee
                    engine.total_fees += fee
                    engine.max_abs_inv = max(engine.max_abs_inv, abs(engine.inventory))
                    cap_bp = ((a_px - st.mid_px) / max(st.mid_px, _EPS)) * 1e4
                    fills_out.append(
                        MakerFillRecord(
                            event_ms=tick.event_ms,
                            side=-1,
                            fill_price=a_px,
                            fill_qty=fa_qty,
                            mid_at_fill=st.mid_px,
                            spread_capture_bp=_safe_float(cap_bp),
                            fee_usd=_safe_float(fee),
                            offset_ticks=a_off,
                        )
                    )
            return fb_qty, fa_qty

        s_fb, s_fa = _apply_fills(smart, smart_fills)
        n_fb, n_fa = _apply_fills(naive, naive_fills)

        # Update causal aggressive arrival volume estimate
        tot_trade_vol = buy_vol + sell_vol
        if tot_trade_vol > 0.0:
            vol_hist.append(tot_trade_vol)
        avg_arr_vol = (
            max(float(sum(vol_hist)) / float(len(vol_hist)), order_qty_base, 1e-6)
            if vol_hist
            else max(2.0 * 0.5 * (tick.best_bid_sz + tick.best_ask_sz), order_qty_base, 1e-6)
        )

        # 2. Compute new quotes for t -> t + 1 using strictly causal state[t]
        smart_q_bid = (
            min(smart.resting_bid[2], tick.best_bid_sz)
            if (smart.resting_bid is not None and abs(smart.resting_bid[0] - tick.best_bid) <= 1e-12)
            else queue_ahead_frac * tick.best_bid_sz
        )
        smart_q_ask = (
            min(smart.resting_ask[2], tick.best_ask_sz)
            if (smart.resting_ask is not None and abs(smart.resting_ask[0] - tick.best_ask) <= 1e-12)
            else queue_ahead_frac * tick.best_ask_sz
        )
        # Preserve extreme Markov continuation signal when raw microprice crosses touch
        raw_edge_bp = ((st.markov_microprice_raw - st.mid_px) / max(st.mid_px, _EPS)) * 1e4
        effective_micro_edge_bp = max(-50.0, min(50.0, raw_edge_bp))

        decision = optimize_maker_quote_offset(
            tick=tick,
            microprice_edge_bp=effective_micro_edge_bp,
            kyles_lambda=st.kyles_lambda,
            queue_ahead_base=smart_q_bid,
            order_qty_base=order_qty_base,
            maker_fee_bp=maker_fee_bp,
            max_offset_ticks=max_offset_ticks,
            expected_arrival_vol_base=avg_arr_vol,
            queue_ahead_ask_base=smart_q_ask,
            ml_ofi_score=st.ml_ofi_score,
            liquidity_regime=st.liquidity_regime,
            base_adverse_bp=base_adverse_bp,
            ofi_adverse_scale_bp=ofi_adverse_scale_bp,
            inventory_base=smart.inventory,
            max_inventory_base=max_inventory_base,
            inventory_skew_bp_per_unit=inventory_skew_bp_per_unit,
        )

        smart.resting_bid, sb_post, sb_rej = _post_or_keep_quote(
            smart.resting_bid, +1, decision.bid_price, decision.bid_offset_ticks,
            order_qty_base, tick, queue_ahead_frac, smart.inventory, min_order_usd,
        )
        smart.resting_ask, sa_post, sa_rej = _post_or_keep_quote(
            smart.resting_ask, -1, decision.ask_price, decision.ask_offset_ticks,
            order_qty_base, tick, queue_ahead_frac, smart.inventory, min_order_usd,
        )
        smart.quotes_posted += int(sb_post) + int(sa_post)
        smart.quotes_pulled += int(not sb_post) + int(not sa_post)
        smart.rejected_orders += int(sb_rej) + int(sa_rej)
        if sb_post and decision.bid_offset_ticks is not None:
            smart.offset_sum += float(decision.bid_offset_ticks)
            smart.offset_count += 1
        if sa_post and decision.ask_offset_ticks is not None:
            smart.offset_sum += float(decision.ask_offset_ticks)
            smart.offset_count += 1

        # Naive touch-quoting baseline: always posts k=0 at touch unless inventory-capped
        tick_sz = tick.effective_tick_size
        n_bid_px = (
            quantize_passive_price(+1, tick.best_bid, tick.best_bid, tick.best_ask, tick_sz)
            if naive.inventory < max_inventory_base - 1e-12
            else None
        )
        n_ask_px = (
            quantize_passive_price(-1, tick.best_ask, tick.best_bid, tick.best_ask, tick_sz)
            if naive.inventory > -max_inventory_base + 1e-12
            else None
        )
        naive.resting_bid, nb_post, nb_rej = _post_or_keep_quote(
            naive.resting_bid, +1, n_bid_px, 0 if n_bid_px is not None else None,
            order_qty_base, tick, queue_ahead_frac, naive.inventory, min_order_usd,
        )
        naive.resting_ask, na_post, na_rej = _post_or_keep_quote(
            naive.resting_ask, -1, n_ask_px, 0 if n_ask_px is not None else None,
            order_qty_base, tick, queue_ahead_frac, naive.inventory, min_order_usd,
        )
        naive.quotes_posted += int(nb_post) + int(na_post)
        naive.quotes_pulled += int(not nb_post) + int(not na_post)
        naive.rejected_orders += int(nb_rej) + int(na_rej)
        if nb_post:
            naive.offset_count += 1
        if na_post:
            naive.offset_count += 1

        naive_action = (
            "QUOTE_BOTH" if (nb_post and na_post)
            else "QUOTE_BID_ONLY" if nb_post
            else "QUOTE_ASK_ONLY" if na_post
            else "PULL_QUOTE"
        )

        smart_trace.append(
            MakerStepTrace(
                event_ms=tick.event_ms,
                action=decision.action,
                bid_offset_ticks=decision.bid_offset_ticks if sb_post else None,
                ask_offset_ticks=decision.ask_offset_ticks if sa_post else None,
                bid_price=smart.resting_bid[0] if smart.resting_bid is not None else None,
                ask_price=smart.resting_ask[0] if smart.resting_ask is not None else None,
                fill_qty_bid=_safe_float(s_fb),
                fill_qty_ask=_safe_float(s_fa),
                inventory_base=_safe_float(smart.inventory),
                cash_usd=_safe_float(smart.cash),
                equity_usd=_safe_float(smart.cash + smart.inventory * st.mid_px),
                microprice_edge_bp=st.microprice_edge_bp,
                kyles_lambda=st.kyles_lambda,
                liquidity_regime=st.liquidity_regime,
                ml_ofi_score=st.ml_ofi_score,
            )
        )
        naive_trace.append(
            MakerStepTrace(
                event_ms=tick.event_ms,
                action=naive_action,
                bid_offset_ticks=0 if nb_post else None,
                ask_offset_ticks=0 if na_post else None,
                bid_price=naive.resting_bid[0] if naive.resting_bid is not None else None,
                ask_price=naive.resting_ask[0] if naive.resting_ask is not None else None,
                fill_qty_bid=_safe_float(n_fb),
                fill_qty_ask=_safe_float(n_fa),
                inventory_base=_safe_float(naive.inventory),
                cash_usd=_safe_float(naive.cash),
                equity_usd=_safe_float(naive.cash + naive.inventory * st.mid_px),
                microprice_edge_bp=st.microprice_edge_bp,
                kyles_lambda=st.kyles_lambda,
                liquidity_regime=st.liquidity_regime,
                ml_ofi_score=st.ml_ofi_score,
            )
        )
        prev_valid_tick = tick

    valid_times = np.asarray(valid_times_list, dtype=np.int64)
    valid_mids = np.asarray(valid_mids_list, dtype=np.float64)
    smart_summary = _summarize_policy(smart, smart_fills, valid_times, valid_mids, last_valid_mid)
    naive_summary = _summarize_policy(naive, naive_fills, valid_times, valid_mids, last_valid_mid)

    return MakerSimulationComparison(
        smart_maker=smart_summary,
        naive_touch_maker=naive_summary,
        net_pnl_improvement_usd=_safe_float(smart_summary.net_pnl_usd - naive_summary.net_pnl_usd),
        adverse_selection_reduction_1s_bp=_safe_float(
            naive_summary.mean_adverse_selection_1s_bp - smart_summary.mean_adverse_selection_1s_bp
        ),
        adverse_selection_reduction_5s_bp=_safe_float(
            naive_summary.mean_adverse_selection_5s_bp - smart_summary.mean_adverse_selection_5s_bp
        ),
        markout_improvement_1s_bp=_safe_float(
            smart_summary.mean_markout_1s_bp - naive_summary.mean_markout_1s_bp
        ),
        markout_improvement_5s_bp=_safe_float(
            smart_summary.mean_markout_5s_bp - naive_summary.mean_markout_5s_bp
        ),
        smart_trace=tuple(smart_trace),
        naive_trace=tuple(naive_trace),
        microstructure_states=tuple(states),
    )


# ===========================================================================
# Wave 33-C opt-in infrastructure overlay (Lane A: offline, advisory, PAPER_SHADOW_ONLY)
# ---------------------------------------------------------------------------
# Nothing below places, signs, routes or cancels an order, and nothing here is imported by the live
# money path. The helper is opt-in (no existing function in this module changed), self-contained
# (stdlib only, zero `apex.live.*` import) and fail-closed: a missing (under `strict`), stale,
# future-dated, non-finite or `bool` telemetry block blocks risk-ADDING requests. `reduce_only`,
# `HALT`, `FLATTEN` and the other exit actions bypass every gate unconditionally. This module's purity
# test forbids `decimal` and it prices no money, so its overlay stays in float; see the helper docstring
# for the module-specific telemetry blocks.
# ===========================================================================
_W33_N = float  # this module's own numeric convention is float; the overlay stays in it

WAVE33_OVERLAY_SCHEMA = "apex.wave33c.orderbook_microprice_alpha.v1"
WAVE33_OVERLAY_EXECUTION_MODE = "PAPER_SHADOW_ONLY"
WAVE33_OVERLAY_LIVE_ORDER_CAPABLE = False

_W33_ZERO = _W33_N("0")
_W33_ONE = _W33_N("1")
_W33_HALF = _W33_N("0.5")
_W33_MAX_AGE_MS = 3_600_000
_W33_MAX_TS_MS = 253_402_300_799_999  # 9999-12-31T23:59:59.999Z
_W33_MAX_ABS = _W33_N("1e15")  # bound on any parsed number: keeps later arithmetic from overflowing
_W33_EXIT_ACTIONS = frozenset({"HALT", "FLATTEN", "REDUCE_ONLY", "REDUCE", "CLOSE", "EXIT"})


def _w33_val(value):
    """Strict finite float or None: `bool`, None, NaN, +/-Inf and non-numeric input all fail closed."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        out = float(value)
    except OverflowError:   # an int beyond float range
        return None
    return out if math.isfinite(out) and abs(out) <= _W33_MAX_ABS else None


def _w33_get(obj, key, default=None):
    """Read `key` from a mapping, or the attribute of that name from an object; never raises."""
    getter = getattr(obj, "get", None)
    if callable(getter):
        try:
            return getter(key, default)
        except (TypeError, ValueError):
            return default
    return getattr(obj, key, default)


def _w33_is_map(obj):
    return callable(getattr(obj, "get", None)) and callable(getattr(obj, "keys", None))


def _w33_ts(value):
    """Strict integer epoch-ms or None (no `bool`, no floats, bounded)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value <= _W33_MAX_TS_MS else None


def _w33_check_age(max_age_ms):
    if isinstance(max_age_ms, bool) or not isinstance(max_age_ms, int) or max_age_ms <= 0:
        raise ValueError("max_age_ms must be a positive int (milliseconds)")
    return max_age_ms


def _w33_block(ctx, name, now_ms, max_age_ms, strict, reasons):
    """The named telemetry block when present and fresh. A stale / future-dated / un-stamped block is a
    fail-closed reason; a missing one is a reason only under `strict`."""
    block = _w33_get(ctx, name)
    tag = name.upper()
    if block is None:
        if strict:
            reasons.append("W33_MISSING_" + tag)
        return None
    ts = _w33_ts(_w33_get(block, "ts_ms")) if _w33_is_map(block) else None
    if ts is None or now_ms is None or ts > now_ms or now_ms - ts > max_age_ms:
        reasons.append("W33_STALE_OR_INVALID_" + tag)
        return None
    return block


def _w33_risk_reducing(ctx):
    """True for `reduce_only=True` (a strict bool) or an exit action: such requests are never gated."""
    if _w33_get(ctx, "reduce_only") is True:
        return True
    action = _w33_get(ctx, "action")
    return isinstance(action, str) and action.strip().upper() in _W33_EXIT_ACTIONS


def _w33_symbol(signal, ctx):
    for src in (ctx, signal):
        for key in ("symbol", "pair"):
            value = _w33_get(src, key)
            if isinstance(value, str) and value.strip():
                return value.strip().upper()
    return None


def _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict):
    """O4 manipulation-radar self-defence (no hold in an attacked market), Drift hard-block and the
    Kamino 0 bp flash-fee refusal. Returns fail-closed reasons for a risk-adding request."""
    reasons = []
    if strict and symbol is None:
        reasons.append("W33_MISSING_SYMBOL")
    o4 = _w33_block(ctx, "o4", now_ms, max_age_ms, strict, reasons)
    if o4 is not None:
        symbols = _w33_get(o4, "symbols")
        if not isinstance(symbols, (list, tuple, set, frozenset)) or not all(isinstance(s, str) for s in symbols):
            reasons.append("W33_INVALID_O4")
        elif symbol is not None and symbol in {s.strip().upper() for s in symbols}:
            reasons.append("W33_O4_APEX_SELF_DEFENCE_NO_HOLD")
    for key in ("venue", "flash_lender"):
        name = _w33_get(ctx, key)
        if isinstance(name, str) and "drift" in name.strip().lower():
            reasons.append("W33_DRIFT_PROTOCOL_HARD_BLOCKED")
            break
    lender = _w33_get(ctx, "flash_lender")
    if isinstance(lender, str) and "kamino" in lender.strip().lower():
        fee = _w33_val(_w33_get(ctx, "flash_fee_bp"))
        if fee is None or fee < _W33_ONE:
            reasons.append("W33_KAMINO_ZERO_BP_REFUSED")
    return reasons


def _w33_opt(src, key, default):
    """Optional numeric field: a missing key takes `default`, a present-but-invalid one returns None."""
    raw = _w33_get(src, key)
    return default if raw is None else _w33_val(raw)


def _w33_result(module, symbol, risk_reducing, reasons, multiplier, components, **extra):
    """Uniform decision record. Any reason blocks a risk-adding request (size 0); risk reductions pass at 1."""
    reasons = () if risk_reducing else tuple(dict.fromkeys(reasons))
    allowed = not reasons
    if risk_reducing:
        size = _W33_ONE
    elif not allowed:
        size = _W33_ZERO
    else:
        size = min(max(multiplier, _W33_ZERO), _W33_ONE)
    out = {
        "schema": WAVE33_OVERLAY_SCHEMA,
        "module": module,
        "execution_mode": WAVE33_OVERLAY_EXECUTION_MODE,
        "live_order_capable": WAVE33_OVERLAY_LIVE_ORDER_CAPABLE,
        "symbol": symbol,
        "risk_reducing": risk_reducing,
        "allowed": allowed,
        "size_multiplier": size,
        "reasons": reasons,
        "components": components,
    }
    out.update(extra)
    return out

_W33_VPIN_ATTENUATE = _W33_N("0.60")
_W33_VPIN_VETO = _W33_N("0.80")


def _w33_vpin(ctx, now_ms, max_age_ms, strict, reasons):
    """Information-clock VPIN toxicity gate (`vpin` block, value in [0, 1]) -> (multiplier, vpin):
    >= 0.60 halves risk, >= 0.80 vetoes."""
    block = _w33_block(ctx, "vpin", now_ms, max_age_ms, strict, reasons)
    if block is None:
        return _W33_ONE, None
    vpin = _w33_val(_w33_get(block, "vpin"))
    if vpin is None or not (_W33_ZERO <= vpin <= _W33_ONE):
        reasons.append("W33_INVALID_VPIN")
        return _W33_ZERO, None
    if vpin >= _W33_VPIN_VETO:
        reasons.append("W33_VPIN_TOXIC_VETO")
        return _W33_ZERO, vpin
    return (_W33_HALF if vpin >= _W33_VPIN_ATTENUATE else _W33_ONE), vpin


# Base-tier Hyperliquid (maker, taker) fees in bp (docs/GROUND_TRUTH.md section 1.1). HIP-3 standard is
# 2x core, growth mode removes 90%; spot is 4 / 7 bp.
_W33_HL_FEE_BP = {
    "HL_PERP": (_W33_N("1.5"), _W33_N("4.5")),
    "HL_HIP3_STANDARD": (_W33_N("3"), _W33_N("9")),
    "HL_HIP3_GROWTH": (_W33_N("0.3"), _W33_N("0.9")),
    "HL_SPOT": (_W33_N("4"), _W33_N("7")),
}
_W33_EDGE_TO_COST = _W33_N("1.65")  # edge must beat 1.65 x round-trip cost (intraday breadth engine's ratio)


def _w33_cost_gate(ctx, reasons):
    """HL cancel-priority ALO cost gate (`cost_gate` config: `market_class`, `route` ALO | TAKER,
    `slippage_bp`, `adverse_bp`, `cancel_priority_capture` in [0, 1], `edge_to_cost_ratio`). ALO pays maker
    fees plus the adverse selection the free cancel does not dodge; TAKER pays taker fees and slippage.
    Returns the cost record or None (absent config, or invalid -> fail-closed reason)."""
    cfg = _w33_get(ctx, "cost_gate")
    if cfg is None:
        return None
    market = _w33_get(cfg, "market_class")
    route = _w33_get(cfg, "route", "ALO")
    market = market.strip().upper() if isinstance(market, str) else None
    route = route.strip().upper() if isinstance(route, str) else None
    fees = _W33_HL_FEE_BP.get(market)
    slip = _w33_opt(cfg, "slippage_bp", _W33_ZERO)
    adverse = _w33_opt(cfg, "adverse_bp", _W33_ZERO)
    capture = _w33_opt(cfg, "cancel_priority_capture", _W33_ZERO)
    ratio = _w33_opt(cfg, "edge_to_cost_ratio", _W33_EDGE_TO_COST)
    if (
        fees is None or route not in ("ALO", "TAKER") or slip is None or adverse is None or capture is None
        or ratio is None or slip < _W33_ZERO or adverse < _W33_ZERO or not (_W33_ZERO <= capture <= _W33_ONE)
        or ratio <= _W33_ZERO
    ):
        reasons.append("W33_INVALID_COST_GATE")
        return None
    alo_cost = 2 * fees[0] + adverse * (_W33_ONE - capture)
    taker_cost = 2 * fees[1] + 2 * slip
    cost = alo_cost if route == "ALO" else taker_cost
    return {
        "market_class": market,
        "route": route,
        "alo_round_trip_cost_bp": alo_cost,
        "taker_round_trip_cost_bp": taker_cost,
        "round_trip_cost_bp": cost,
        "edge_to_cost_ratio": ratio,
        "required_edge_bp": ratio * cost,
    }

_W33_KYLE_TSTAT_TOXIC = _W33_N("3")  # |t| of Kyle's lambda above which price impact is statistically informed flow


def apply_wave33_infra_overlay(signal, context=None, *, strict=False, max_age_ms=_W33_MAX_AGE_MS):
    """Opt-in Wave 33 overlay for a `MicrostructureState`. Pure and advisory: returns a decision record (it never
    mutates `signal` and places nothing). Float-only, like the rest of this module.

    `context` keys (optional; bad blocks fail closed, missing ones only under `strict`):
      * `vpin`: information-clock VPIN (>= 0.60 halves risk, >= 0.80 vetoes). Kyle's lambda from the state itself
        (t-stat >= 3) halves risk too, and a toxic lambda together with VPIN >= 0.60 vetoes;
      * `cost_gate`: HL cancel-priority ALO routing. `|microprice_edge_bp|` must beat `edge_to_cost_ratio` x the
        ALO round-trip cost for `route` to be `"ALO"`; otherwise the route is `"NONE"` and the quote is vetoed.
        The taker alternative is reported for comparison, never chosen;
      * `o4`, `venue`, `flash_lender`, `flash_fee_bp`: O4 / Drift / Kamino 0 bp safety vetoes.
    An invalid or stale state fails closed. `reduce_only=True` or an exit `action` (HALT, FLATTEN, ...) is never
    gated."""
    max_age_ms = _w33_check_age(max_age_ms)
    ctx = {} if context is None else context
    symbol = _w33_symbol(signal, ctx)
    if _w33_risk_reducing(ctx):
        return _w33_result("orderbook_microprice_alpha", symbol, True, (), _W33_ONE, {})
    now_ms = _w33_ts(_w33_get(ctx, "now_ms"))
    reasons = _w33_safety_vetoes(ctx, symbol, now_ms, max_age_ms, strict)
    if _w33_get(signal, "valid") is not True or _w33_get(signal, "is_stale") is not False:
        reasons.append("W33_STALE_OR_INVALID_MICROSTRUCTURE_STATE")
    vpin_mult, vpin = _w33_vpin(ctx, now_ms, max_age_ms, strict, reasons)
    tstat = _w33_val(_w33_get(signal, "kyles_lambda_tstat"))
    lam = _w33_val(_w33_get(signal, "kyles_lambda"))
    if tstat is None or lam is None:
        reasons.append("W33_INVALID_KYLE_LAMBDA")
        toxic = True
    else:
        toxic = lam > _W33_ZERO and tstat >= _W33_KYLE_TSTAT_TOXIC
    kyle_mult = _W33_HALF if toxic else _W33_ONE
    if toxic and vpin is not None and vpin >= _W33_VPIN_ATTENUATE:
        reasons.append("W33_INFORMED_FLOW_VETO")
    comps = {"vpin": vpin, "kyle_lambda_toxic": toxic}
    route = "UNGATED"
    gate = _w33_cost_gate(ctx, reasons)
    if gate is not None:
        edge = _w33_val(_w33_get(signal, "microprice_edge_bp"))
        if edge is None:
            reasons.append("W33_INVALID_MICROPRICE_EDGE")
            route = "NONE"
        else:
            alo_required = gate["edge_to_cost_ratio"] * gate["alo_round_trip_cost_bp"]
            route = "ALO" if abs(edge) > alo_required else "NONE"
            comps["cost_gate"] = {"edge_bp": abs(edge), "alo_required_edge_bp": alo_required,
                                  "taker_required_edge_bp": gate["edge_to_cost_ratio"] * gate["taker_round_trip_cost_bp"]}
            if route == "NONE":
                reasons.append("W33_EDGE_BELOW_ALO_COST")
    return _w33_result("orderbook_microprice_alpha", symbol, False, reasons, vpin_mult * kyle_mult, comps, route=route)
