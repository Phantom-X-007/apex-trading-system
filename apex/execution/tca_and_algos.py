"""APEX Institutional Execution Quality, TCA & Algorithmic Execution Simulator.

Offline, strictly causal, deterministic execution analytics engine built for APEX
research and terminal comparisons. Zero network calls, zero disk I/O, pure stdlib
plus numpy, and strictly JSON-safe outputs.

Formal mathematical specification: ``docs/pending/EXECUTION_TCA_ALGOS_SPEC.md``.
Venue and engineering invariants: ``docs/GROUND_TRUTH.md`` (§0, §1, §3, §6).
"""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

__all__ = [
    "DEFAULT_MARKOUT_HORIZONS_S",
    "BookFrame",
    "FillEvent",
    "RejectionEvent",
    "ExecutionResult",
    "walk_l2_book",
    "almgren_chriss_schedule",
    "simulate_twap",
    "simulate_vwap",
    "simulate_pov",
    "simulate_adaptive_maker",
    "simulate_iceberg",
    "simulate_cross_venue_sor_twap",
    "tca_report",
    "compare_execution_algos",
]

DEFAULT_MARKOUT_HORIZONS_S: Tuple[int, ...] = (1, 5, 30, 300, 1800)

_DEC_EPS = Decimal("1e-12")
_BP_SCALE = 10_000.0


# ---------------------------------------------------------------------------
# Precision, validation & sign helpers
# ---------------------------------------------------------------------------

def _normalize_side(side: str) -> Tuple[str, int]:
    """Validate execution side and return (canonical_side, sign: +1 buy, -1 sell)."""
    if not isinstance(side, str):
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")
    s = side.strip().lower()
    if s == "buy":
        return "buy", 1
    if s == "sell":
        return "sell", -1
    raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")


def _require_finite(name: str, value: float) -> float:
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return v


def _require_positive(name: str, value: float) -> float:
    v = _require_finite(name, value)
    if v <= 0.0:
        raise ValueError(f"{name} must be > 0, got {value!r}")
    return v


def _require_non_negative(name: str, value: float) -> float:
    v = _require_finite(name, value)
    if v < 0.0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return v


def _round_down_step(value: float, step: float) -> float:
    """Exact Decimal floor to an integer multiple of ``step`` (with 1e-12 step noise guard)."""
    v = _require_finite("value", value)
    st = _require_positive("step", step)
    if v <= 0.0:
        return 0.0
    d_val = Decimal(str(v))
    d_step = Decimal(str(st))
    ticks = (d_val / d_step + _DEC_EPS).to_integral_value(rounding=ROUND_FLOOR)
    if ticks <= 0:
        return 0.0
    return float(ticks * d_step)


def _round_up_step(value: float, step: float) -> float:
    """Exact Decimal ceiling to an integer multiple of ``step`` (with 1e-12 step noise guard)."""
    v = _require_finite("value", value)
    st = _require_positive("step", step)
    if v <= 0.0:
        return 0.0
    d_val = Decimal(str(v))
    d_step = Decimal(str(st))
    ticks = (d_val / d_step - _DEC_EPS).to_integral_value(rounding=ROUND_CEILING)
    if ticks <= 0:
        return 0.0
    return float(ticks * d_step)


def _add_qty(a: float, b: float) -> float:
    return float(Decimal(str(float(a))) + Decimal(str(float(b))))


def _sub_qty(a: float, b: float) -> float:
    diff = Decimal(str(float(a))) - Decimal(str(float(b)))
    return float(diff) if diff > 0 else 0.0


def _validate_frames(
    frames: Sequence["BookFrame"],
    *,
    require_single_venue: bool = True,
) -> None:
    if not frames:
        raise ValueError("frames must be non-empty")
    prev_ts: Optional[int] = None
    first_venue: Optional[str] = None
    for idx, frame in enumerate(frames):
        if not isinstance(frame, BookFrame):
            raise TypeError(f"frames[{idx}] must be a BookFrame, got {type(frame).__name__}")
        if prev_ts is not None and frame.timestamp_ms < prev_ts:
            raise ValueError(
                f"frames must be causally ordered (non-decreasing timestamp_ms): "
                f"frames[{idx}].timestamp_ms={frame.timestamp_ms} < {prev_ts}"
            )
        if require_single_venue:
            if first_venue is None:
                first_venue = frame.venue
            elif frame.venue != first_venue:
                raise ValueError(
                    f"mixed venues in single-venue frame sequence: "
                    f"frames[0].venue={first_venue!r} != frames[{idx}].venue={frame.venue!r}"
                )
        prev_ts = frame.timestamp_ms


def _normalize_levels(
    levels: Sequence[Tuple[float, float]],
    *,
    descending: bool,
) -> Tuple[Tuple[float, float], ...]:
    cleaned: List[Tuple[float, float]] = []
    for lvl in levels:
        if len(lvl) != 2:
            raise ValueError(f"book level must be a (price, size) 2-tuple, got {lvl!r}")
        px = _require_finite("level price", lvl[0])
        sz = _require_finite("level size", lvl[1])
        if px <= 0.0:
            raise ValueError(f"book level price must be > 0, got {px!r}")
        if sz < 0.0:
            raise ValueError(f"book level size must be >= 0, got {sz!r}")
        if sz > 0.0:
            cleaned.append((px, sz))
    cleaned.sort(key=lambda item: item[0], reverse=descending)
    return tuple(cleaned)


def _format_horizon_key(horizon: Any) -> Tuple[float, str]:
    """Parse horizon key (int, float, or '<num>s' string) into (seconds_float, canonical_str)."""
    if isinstance(horizon, (int, float)) and not isinstance(horizon, bool):
        h = _require_non_negative("horizon_s", float(horizon))
    elif isinstance(horizon, str):
        raw = horizon.strip().lower()
        if raw.endswith("s"):
            raw = raw[:-1]
        h = _require_non_negative("horizon_s", float(raw))
    else:
        raise ValueError(f"Invalid markout horizon key: {horizon!r}")
    if abs(h - round(h)) < 1e-12:
        label = f"{int(round(h))}s"
    else:
        label = f"{h:g}s"
    return h, label


# ---------------------------------------------------------------------------
# Core Data Contracts
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BookFrame:
    """Strictly causal L2 orderbook snapshot at ``timestamp_ms`` (naive UTC ms).

    Per ``docs/GROUND_TRUTH.md`` §1.1 & §2:
    - Default fees match Hyperliquid perp base tier (1.5 bp maker, 4.5 bp taker).
      Negative ``maker_fee_bp`` represents a maker rebate received.
    - Default ``min_notional_usd`` is $10.0 (Hyperliquid ``MIN_ORDER_USD``).
    - ``trade_volume_base`` represents traded market volume in the interval labelled
      by ``timestamp_ms``. Strictly causal volume-dependent rules (POV, online VWAP)
      consume only strictly prior completed intervals ``k < i``.
    """

    timestamp_ms: int
    bids: Tuple[Tuple[float, float], ...]
    asks: Tuple[Tuple[float, float], ...]
    trade_volume_base: float = 0.0
    venue: str = "hyperliquid"
    maker_fee_bp: float = 1.5
    taker_fee_bp: float = 4.5
    tick_size: float = 0.01
    lot_size: float = 0.001
    min_notional_usd: float = 10.0

    def __post_init__(self) -> None:
        if isinstance(self.timestamp_ms, bool) or not isinstance(self.timestamp_ms, (int, np.integer)):
            raise ValueError(f"timestamp_ms must be an integer, got {self.timestamp_ms!r}")
        object.__setattr__(self, "timestamp_ms", int(self.timestamp_ms))
        object.__setattr__(self, "bids", _normalize_levels(self.bids, descending=True))
        object.__setattr__(self, "asks", _normalize_levels(self.asks, descending=False))
        object.__setattr__(self, "trade_volume_base", _require_non_negative("trade_volume_base", self.trade_volume_base))
        if not isinstance(self.venue, str) or not self.venue.strip():
            raise ValueError("venue must be a non-empty string")
        object.__setattr__(self, "venue", self.venue.strip())
        object.__setattr__(self, "maker_fee_bp", _require_finite("maker_fee_bp", self.maker_fee_bp))
        object.__setattr__(self, "taker_fee_bp", _require_finite("taker_fee_bp", self.taker_fee_bp))
        object.__setattr__(self, "tick_size", _require_positive("tick_size", self.tick_size))
        object.__setattr__(self, "lot_size", _require_positive("lot_size", self.lot_size))
        object.__setattr__(self, "min_notional_usd", _require_non_negative("min_notional_usd", self.min_notional_usd))

    @property
    def best_bid(self) -> Optional[float]:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> Optional[float]:
        return self.asks[0][0] if self.asks else None

    @property
    def is_crossed(self) -> bool:
        return (
            self.best_bid is not None
            and self.best_ask is not None
            and self.best_bid >= self.best_ask
        )

    @property
    def mid_price(self) -> Optional[float]:
        if self.best_bid is None or self.best_ask is None or self.is_crossed:
            return None
        return 0.5 * (self.best_bid + self.best_ask)

    @property
    def spread_usd(self) -> Optional[float]:
        if self.best_bid is None or self.best_ask is None or self.is_crossed:
            return None
        return self.best_ask - self.best_bid

    @property
    def spread_bp(self) -> Optional[float]:
        mid = self.mid_price
        spr = self.spread_usd
        if mid is None or spr is None or mid <= 0.0:
            return None
        return (spr / mid) * _BP_SCALE


@dataclass(frozen=True)
class FillEvent:
    """Single deterministic simulated execution fill."""

    timestamp_ms: int
    venue: str
    side: str
    qty: float
    price: float
    notional_usd: float
    fee_bp: float
    fee_usd: float
    liquidity: str  # "taker" | "maker"
    frame_index: int
    slice_index: int
    frame_mid: Optional[float]
    touch_price: Optional[float]
    levels_consumed: int
    order_type: str
    level_fills: Tuple[Tuple[float, float], ...] = ()
    adverse_selection_bp: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timestamp_ms": int(self.timestamp_ms),
            "venue": str(self.venue),
            "side": str(self.side),
            "qty": float(self.qty),
            "price": float(self.price),
            "notional_usd": float(self.notional_usd),
            "fee_bp": float(self.fee_bp),
            "fee_usd": float(self.fee_usd),
            "liquidity": str(self.liquidity),
            "frame_index": int(self.frame_index),
            "slice_index": int(self.slice_index),
            "frame_mid": None if self.frame_mid is None else float(self.frame_mid),
            "touch_price": None if self.touch_price is None else float(self.touch_price),
            "levels_consumed": int(self.levels_consumed),
            "order_type": str(self.order_type),
            "level_fills": [[float(p), float(q)] for p, q in self.level_fills],
            "adverse_selection_bp": float(self.adverse_selection_bp),
        }


@dataclass(frozen=True)
class RejectionEvent:
    """Explicit venue rejection record (a paper venue that cannot reject proves nothing)."""

    timestamp_ms: int
    venue: str
    side: str
    requested_qty: float
    reason: str
    frame_index: int
    slice_index: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timestamp_ms": int(self.timestamp_ms),
            "venue": str(self.venue),
            "side": str(self.side),
            "requested_qty": float(self.requested_qty),
            "reason": str(self.reason),
            "frame_index": int(self.frame_index),
            "slice_index": int(self.slice_index),
        }


@dataclass(frozen=True)
class ExecutionResult:
    """Complete deterministic output of an offline algorithmic execution run."""

    algo: str
    side: str
    target_qty: float
    filled_qty: float
    unfilled_qty: float
    fill_rate: float
    avg_fill_price: Optional[float]
    filled_notional_usd: float
    total_fees_usd: float
    maker_share: float
    fills: Tuple[FillEvent, ...]
    rejections: Tuple[RejectionEvent, ...]
    params: Dict[str, Any]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "algo": str(self.algo),
            "side": str(self.side),
            "target_qty": float(self.target_qty),
            "filled_qty": float(self.filled_qty),
            "unfilled_qty": float(self.unfilled_qty),
            "fill_rate": float(self.fill_rate),
            "avg_fill_price": None if self.avg_fill_price is None else float(self.avg_fill_price),
            "filled_notional_usd": float(self.filled_notional_usd),
            "total_fees_usd": float(self.total_fees_usd),
            "maker_share": float(self.maker_share),
            "n_fills": len(self.fills),
            "n_rejections": len(self.rejections),
            "fills": [f.to_dict() for f in self.fills],
            "rejections": [r.to_dict() for r in self.rejections],
            "params": {str(k): _json_safe(v) for k, v in self.params.items()},
        }


def _json_safe(value: Any) -> Any:
    """Recursively coerce values into strict RFC 8259 JSON-safe Python primitives."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        f = float(value)
        if not math.isfinite(f):
            raise ValueError(f"Non-finite float encountered in JSON output: {value!r}")
        return f
    if isinstance(value, (list, tuple, np.ndarray)):
        return [_json_safe(item) for item in value]
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    raise TypeError(f"Unsupported type for JSON-safe output: {type(value).__name__}")


def _build_execution_result(
    *,
    algo: str,
    side: str,
    target_qty: float,
    fills: Sequence[FillEvent],
    rejections: Sequence[RejectionEvent],
    params: Dict[str, Any],
) -> ExecutionResult:
    filled_qty = 0.0
    filled_notional = 0.0
    total_fees = 0.0
    maker_qty = 0.0
    for f in fills:
        filled_qty = _add_qty(filled_qty, f.qty)
        filled_notional += f.notional_usd
        total_fees += f.fee_usd
        if f.liquidity == "maker":
            maker_qty = _add_qty(maker_qty, f.qty)
    unfilled_qty = _sub_qty(target_qty, filled_qty)
    fill_rate = min(1.0, filled_qty / target_qty) if target_qty > 0.0 else 0.0
    avg_px = (filled_notional / filled_qty) if filled_qty > 0.0 else None
    maker_share = (maker_qty / filled_qty) if filled_qty > 0.0 else 0.0
    return ExecutionResult(
        algo=algo,
        side=side,
        target_qty=float(target_qty),
        filled_qty=float(filled_qty),
        unfilled_qty=float(unfilled_qty),
        fill_rate=float(fill_rate),
        avg_fill_price=None if avg_px is None else float(avg_px),
        filled_notional_usd=float(filled_notional),
        total_fees_usd=float(total_fees),
        maker_share=float(maker_share),
        fills=tuple(fills),
        rejections=tuple(rejections),
        params=dict(params),
    )


# ---------------------------------------------------------------------------
# Discrete L2 Orderbook Walk Engine
# ---------------------------------------------------------------------------

def walk_l2_book(
    frame: BookFrame,
    side: str,
    target_qty: float,
    *,
    frame_index: int = 0,
    slice_index: int = 0,
    price_limit: Optional[float] = None,
    max_slippage_bp: Optional[float] = None,
    order_type: str = "ioc_l2",
    reference_mid: Optional[float] = None,
) -> Tuple[Optional[FillEvent], Optional[RejectionEvent]]:
    """Walk discrete L2 book levels conservatively for a taker IOC child order.

    Guarantees:
    - Never fills at mid (buys walk asks >= best_ask > mid; sells walk bids <= best_bid < mid).
    - Every executed level price is quantized conservatively to ``frame.tick_size``.
    - Every executed level quantity is floored to ``frame.lot_size``.
    - Enforces ``frame.min_notional_usd`` and returns explicit ``RejectionEvent`` on failure.
    - Supports partial fills cleanly when book depth or price limit exhausts before ``target_qty``.
    """
    side_norm, side_sign = _normalize_side(side)
    req_qty = _require_non_negative("target_qty", target_qty)
    if req_qty <= 0.0:
        return None, None

    if frame.is_crossed:
        return None, RejectionEvent(
            timestamp_ms=frame.timestamp_ms,
            venue=frame.venue,
            side=side_norm,
            requested_qty=req_qty,
            reason="crossed_book_rejected",
            frame_index=frame_index,
            slice_index=slice_index,
        )

    levels = frame.asks if side_sign > 0 else frame.bids
    if not levels:
        return None, RejectionEvent(
            timestamp_ms=frame.timestamp_ms,
            venue=frame.venue,
            side=side_norm,
            requested_qty=req_qty,
            reason="empty_book_rejected",
            frame_index=frame_index,
            slice_index=slice_index,
        )

    order_qty = _round_down_step(req_qty, frame.lot_size)
    if order_qty <= 0.0:
        return None, RejectionEvent(
            timestamp_ms=frame.timestamp_ms,
            venue=frame.venue,
            side=side_norm,
            requested_qty=req_qty,
            reason="below_lot_size_rejected",
            frame_index=frame_index,
            slice_index=slice_index,
        )

    # Effective price bound combining explicit price_limit and max_slippage_bp.
    eff_limit: Optional[float] = None
    if price_limit is not None:
        pl = _require_positive("price_limit", price_limit)
        eff_limit = (
            _round_down_step(pl, frame.tick_size)
            if side_sign > 0
            else _round_up_step(pl, frame.tick_size)
        )

    ref_mid = reference_mid if reference_mid is not None else frame.mid_price
    if max_slippage_bp is not None:
        slip_bp = _require_non_negative("max_slippage_bp", max_slippage_bp)
        if ref_mid is not None:
            if side_sign > 0:
                slip_lim = _round_down_step(ref_mid * (1.0 + slip_bp / _BP_SCALE), frame.tick_size)
                eff_limit = slip_lim if eff_limit is None else min(eff_limit, slip_lim)
            else:
                slip_lim = _round_up_step(ref_mid * (1.0 - slip_bp / _BP_SCALE), frame.tick_size)
                eff_limit = slip_lim if eff_limit is None else max(eff_limit, slip_lim)

    rem = order_qty
    filled_qty = 0.0
    filled_notional = 0.0
    level_fills: List[Tuple[float, float]] = []
    limit_blocked = False

    for raw_px, raw_sz in levels:
        lvl_px = (
            _round_up_step(raw_px, frame.tick_size)
            if side_sign > 0
            else _round_down_step(raw_px, frame.tick_size)
        )
        if lvl_px <= 0.0:
            continue
        if eff_limit is not None:
            if side_sign > 0 and lvl_px > eff_limit + 1e-12 * frame.tick_size:
                limit_blocked = True
                break
            if side_sign < 0 and lvl_px < eff_limit - 1e-12 * frame.tick_size:
                limit_blocked = True
                break

        lvl_sz = _round_down_step(raw_sz, frame.lot_size)
        if lvl_sz <= 0.0:
            continue

        take = _round_down_step(min(rem, lvl_sz), frame.lot_size)
        if take <= 0.0:
            break

        level_fills.append((lvl_px, take))
        filled_qty = _add_qty(filled_qty, take)
        filled_notional += take * lvl_px
        rem = _sub_qty(rem, take)
        if rem < frame.lot_size - 1e-12 * frame.lot_size:
            break

    if filled_qty <= 0.0:
        reason = "no_liquidity_within_limit" if limit_blocked else "empty_book_rejected"
        return None, RejectionEvent(
            timestamp_ms=frame.timestamp_ms,
            venue=frame.venue,
            side=side_norm,
            requested_qty=order_qty,
            reason=reason,
            frame_index=frame_index,
            slice_index=slice_index,
        )

    if filled_notional + 1e-12 < frame.min_notional_usd:
        return None, RejectionEvent(
            timestamp_ms=frame.timestamp_ms,
            venue=frame.venue,
            side=side_norm,
            requested_qty=order_qty,
            reason="min_notional_rejected",
            frame_index=frame_index,
            slice_index=slice_index,
        )

    avg_px = filled_notional / filled_qty
    fee_bp = frame.taker_fee_bp
    fee_usd = filled_notional * (fee_bp / _BP_SCALE)

    touch_raw = frame.best_ask if side_sign > 0 else frame.best_bid
    touch_px = (
        None
        if touch_raw is None
        else (
            _round_up_step(touch_raw, frame.tick_size)
            if side_sign > 0
            else _round_down_step(touch_raw, frame.tick_size)
        )
    )

    fill = FillEvent(
        timestamp_ms=frame.timestamp_ms,
        venue=frame.venue,
        side=side_norm,
        qty=float(filled_qty),
        price=float(avg_px),
        notional_usd=float(filled_notional),
        fee_bp=float(fee_bp),
        fee_usd=float(fee_usd),
        liquidity="taker",
        frame_index=int(frame_index),
        slice_index=int(slice_index),
        frame_mid=frame.mid_price,
        touch_price=touch_px,
        levels_consumed=len(level_fills),
        order_type=str(order_type),
        level_fills=tuple(level_fills),
        adverse_selection_bp=0.0,
    )
    return fill, None


# ---------------------------------------------------------------------------
# 1. Almgren-Chriss (2000) Optimal Execution Trajectory
# ---------------------------------------------------------------------------

def _ac_solve_single(
    *,
    total_qty: float,
    n_slices: int,
    dt_s: float,
    sigma_usd: float,
    eta_tilde_usd: float,
    gamma_usd: float,
    risk_aversion: float,
    notional_usd: float,
) -> Dict[str, Any]:
    horizon_s = float(n_slices) * dt_s
    kappa_tilde_sq = (risk_aversion * (sigma_usd ** 2)) / eta_tilde_usd
    kappa_tilde = math.sqrt(max(0.0, kappa_tilde_sq))

    if kappa_tilde == 0.0 or n_slices == 1:
        kappa = 0.0
        remaining = np.linspace(total_qty, 0.0, n_slices + 1, dtype=np.float64)
        remaining[0] = total_qty
        remaining[-1] = 0.0
    else:
        # Exact discrete-time Almgren-Chriss (2000): cosh(kappa * dt) = 1 + 0.5 * (kappa_tilde * dt)^2
        # Equivalent to sinh(kappa * dt / 2) = kappa_tilde * dt / 2 (avoids cancellation near 1).
        kappa = (2.0 / dt_s) * math.asinh(0.5 * kappa_tilde * dt_s)
        t_grid = np.arange(n_slices + 1, dtype=np.float64) * dt_s
        # Numerically stable evaluation of sinh(kappa*(T - t_j)) / sinh(kappa*T)
        # = exp(-kappa * t_j) * (-expm1(-2*kappa*(T - t_j))) / (-expm1(-2*kappa*T))
        denom = -math.expm1(-2.0 * kappa * horizon_s)
        remaining = np.empty(n_slices + 1, dtype=np.float64)
        remaining[0] = total_qty
        remaining[-1] = 0.0
        for j in range(1, n_slices):
            tj = float(t_grid[j])
            rem_t = horizon_s - tj
            num = math.exp(-kappa * tj) * (-math.expm1(-2.0 * kappa * rem_t))
            remaining[j] = total_qty * (num / denom)

    slices = np.diff(-remaining)
    slices = np.maximum(slices, 0.0)
    # Enforce exact conservation sum(slices) == total_qty without distorting monotonicity.
    slice_sum = float(np.sum(slices))
    if slice_sum > 0.0 and abs(slice_sum - total_qty) > 0.0:
        slices *= total_qty / slice_sum
        remaining = np.empty(n_slices + 1, dtype=np.float64)
        remaining[0] = total_qty
        remaining[1:] = np.maximum(0.0, total_qty - np.cumsum(slices))
        remaining[-1] = 0.0

    perm_cost_usd = 0.5 * gamma_usd * (total_qty ** 2)
    temp_cost_usd = (eta_tilde_usd / dt_s) * float(np.sum(slices ** 2))
    total_cost_usd = perm_cost_usd + temp_cost_usd
    cost_var_usd2 = (sigma_usd ** 2) * dt_s * float(np.sum(remaining[1:-1] ** 2))
    cost_std_usd = math.sqrt(max(0.0, cost_var_usd2))

    perm_cost_bp = (perm_cost_usd / notional_usd) * _BP_SCALE
    temp_cost_bp = (temp_cost_usd / notional_usd) * _BP_SCALE
    total_cost_bp = (total_cost_usd / notional_usd) * _BP_SCALE
    cost_std_bp = (cost_std_usd / notional_usd) * _BP_SCALE
    objective_usd = total_cost_usd + risk_aversion * cost_var_usd2
    half_life_s = (math.log(2.0) / kappa) if kappa > 0.0 else None

    return {
        "kappa_per_s": float(kappa),
        "kappa_tilde_per_s": float(kappa_tilde),
        "half_life_s": None if half_life_s is None else float(half_life_s),
        "slice_quantities": [float(v) for v in slices],
        "slice_fractions": [float(v / total_qty) for v in slices],
        "remaining_inventory": [float(v) for v in remaining],
        "expected_permanent_cost_usd": float(perm_cost_usd),
        "expected_temporary_cost_usd": float(temp_cost_usd),
        "expected_total_cost_usd": float(total_cost_usd),
        "expected_permanent_cost_bp": float(perm_cost_bp),
        "expected_temporary_cost_bp": float(temp_cost_bp),
        "expected_total_cost_bp": float(total_cost_bp),
        "cost_variance_usd2": float(cost_var_usd2),
        "cost_std_usd": float(cost_std_usd),
        "cost_std_bp": float(cost_std_bp),
        "objective_usd": float(objective_usd),
    }


def almgren_chriss_schedule(
    total_qty: float,
    n_slices: int,
    dt_s: float,
    sigma_per_sqrt_s: float,
    eta_temp: float,
    gamma_perm: float,
    risk_aversion: float,
    mid_price: float,
    *,
    frontier_lambdas: Optional[Sequence[float]] = None,
) -> Dict[str, Any]:
    """Compute exact discrete-time Almgren-Chriss (2000) optimal execution trajectory.

    Parameters use fractional price space scaled by ``mid_price`` (``S_0``):
    - ``sigma_per_sqrt_s``: fractional return volatility per sqrt(second); dollar vol = ``S_0 * sigma``.
    - ``eta_temp``: fractional temporary impact per (base unit / s); dollar eta = ``S_0 * eta``.
    - ``gamma_perm``: fractional permanent impact per base unit; dollar gamma = ``S_0 * gamma``.
    - ``risk_aversion``: mean-variance risk aversion lambda >= 0 in USD^-1.
    - ``mid_price``: arrival mid price S_0 > 0 in USD / base unit.

    Requires the Almgren-Chriss (2000) discrete convexity condition
    ``eta_temp - 0.5 * gamma_perm * dt_s > 0``.
    """
    qty = _require_positive("total_qty", total_qty)
    if isinstance(n_slices, bool) or not isinstance(n_slices, (int, np.integer)) or int(n_slices) < 1:
        raise ValueError(f"n_slices must be an integer >= 1, got {n_slices!r}")
    n = int(n_slices)
    dt = _require_positive("dt_s", dt_s)
    sigma = _require_non_negative("sigma_per_sqrt_s", sigma_per_sqrt_s)
    eta = _require_positive("eta_temp", eta_temp)
    gamma = _require_non_negative("gamma_perm", gamma_perm)
    lam = _require_non_negative("risk_aversion", risk_aversion)
    s0 = _require_positive("mid_price", mid_price)

    eta_tilde = eta - 0.5 * gamma * dt
    if eta_tilde <= 0.0:
        raise ValueError(
            "Almgren-Chriss convexity violated: effective temporary impact "
            f"eta_tilde = eta_temp - 0.5 * gamma_perm * dt_s = {eta_tilde:.6g} <= 0. "
            "Require eta_temp > 0.5 * gamma_perm * dt_s."
        )

    sigma_usd = s0 * sigma
    eta_tilde_usd = s0 * eta_tilde
    gamma_usd = s0 * gamma
    notional_usd = qty * s0
    horizon_s = float(n) * dt

    primary = _ac_solve_single(
        total_qty=qty,
        n_slices=n,
        dt_s=dt,
        sigma_usd=sigma_usd,
        eta_tilde_usd=eta_tilde_usd,
        gamma_usd=gamma_usd,
        risk_aversion=lam,
        notional_usd=notional_usd,
    )

    if frontier_lambdas is not None:
        raw_lams = [_require_non_negative("frontier_lambda", v) for v in frontier_lambdas]
        if not raw_lams:
            raise ValueError("frontier_lambdas must be non-empty when provided")
        lam_grid = sorted(set(raw_lams))
    else:
        lam_candidates: List[float] = [0.0, lam]
        if sigma_usd > 0.0 and horizon_s > 0.0:
            # Dimensionless urgency u = kappa_tilde * T spans TWAP (0) to aggressive front-load (16).
            scale = eta_tilde_usd / ((sigma_usd ** 2) * (horizon_s ** 2))
            for u in (0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0):
                lam_candidates.append(scale * (u ** 2))
        lam_grid = sorted(set(lam_candidates))

    frontier: List[Dict[str, Any]] = []
    for grid_lam in lam_grid:
        sol = _ac_solve_single(
            total_qty=qty,
            n_slices=n,
            dt_s=dt,
            sigma_usd=sigma_usd,
            eta_tilde_usd=eta_tilde_usd,
            gamma_usd=gamma_usd,
            risk_aversion=grid_lam,
            notional_usd=notional_usd,
        )
        frontier.append(
            {
                "risk_aversion": float(grid_lam),
                "kappa_per_s": sol["kappa_per_s"],
                "expected_cost_usd": sol["expected_total_cost_usd"],
                "expected_cost_bp": sol["expected_total_cost_bp"],
                "cost_variance_usd2": sol["cost_variance_usd2"],
                "cost_std_usd": sol["cost_std_usd"],
                "cost_std_bp": sol["cost_std_bp"],
                "front_load_fraction": float(sol["slice_fractions"][0]),
            }
        )

    result: Dict[str, Any] = {
        "total_qty": float(qty),
        "n_slices": int(n),
        "dt_s": float(dt),
        "horizon_s": float(horizon_s),
        "mid_price": float(s0),
        "notional_usd": float(notional_usd),
        "risk_aversion": float(lam),
        "sigma_per_sqrt_s": float(sigma),
        "eta_temp": float(eta),
        "gamma_perm": float(gamma),
        "eta_tilde_usd": float(eta_tilde_usd),
        "slice_times_s": [float((k + 1) * dt) for k in range(n)],
        **primary,
        "efficient_frontier": frontier,
    }
    return _json_safe(result)


# ---------------------------------------------------------------------------
# 2. Offline Deterministic Execution Algorithm Simulators
# ---------------------------------------------------------------------------

def simulate_twap(
    frames: Sequence[BookFrame],
    side: str,
    total_qty: float,
    *,
    max_slippage_bp: Optional[float] = None,
    catch_up: bool = True,
) -> ExecutionResult:
    """Time-Weighted Average Price (TWAP) taker execution over discrete L2 frames.

    Strictly causal: slice ``i`` uses only ``frames[i]`` and realized prior fills.
    """
    _validate_frames(frames)
    side_norm, _ = _normalize_side(side)
    qty = _require_positive("total_qty", total_qty)
    n = len(frames)

    remaining = qty
    base_slice = qty / float(n)
    fills: List[FillEvent] = []
    rejections: List[RejectionEvent] = []

    for i, frame in enumerate(frames):
        if remaining <= 0.0:
            break
        slices_left = n - i
        target_slice = (remaining / float(slices_left)) if catch_up else min(remaining, base_slice)
        fill, rej = walk_l2_book(
            frame,
            side_norm,
            target_slice,
            frame_index=i,
            slice_index=i,
            max_slippage_bp=max_slippage_bp,
            order_type="twap_ioc",
        )
        if fill is not None:
            fills.append(fill)
            remaining = _sub_qty(remaining, fill.qty)
        elif rej is not None:
            rejections.append(rej)

    return _build_execution_result(
        algo="twap",
        side=side_norm,
        target_qty=qty,
        fills=fills,
        rejections=rejections,
        params={"max_slippage_bp": max_slippage_bp, "catch_up": bool(catch_up)},
    )


def simulate_vwap(
    frames: Sequence[BookFrame],
    side: str,
    total_qty: float,
    *,
    volume_profile: Optional[Sequence[float]] = None,
    max_slippage_bp: Optional[float] = None,
    prior_interval_volume: Optional[float] = None,
) -> ExecutionResult:
    """Volume-Weighted Average Price (VWAP) execution with strict causal integrity.

    - If ``volume_profile`` is provided, it must be an *a priori* historical profile
      (from prior sessions, length == ``len(frames)``, non-negative, positive sum).
    - If ``volume_profile`` is ``None``, uses a strictly causal online adaptive pace
      computed solely from strictly prior completed intervals ``frames[0..i-1]``
      (plus optional ``prior_interval_volume`` before ``t_0``). Never reads future volumes.
    """
    _validate_frames(frames)
    side_norm, _ = _normalize_side(side)
    qty = _require_positive("total_qty", total_qty)
    n = len(frames)

    norm_weights: Optional[List[float]] = None
    if volume_profile is not None:
        if len(volume_profile) != n:
            raise ValueError(
                f"volume_profile length ({len(volume_profile)}) must match len(frames) ({n})"
            )
        raw_w = [_require_non_negative("volume_profile weight", w) for w in volume_profile]
        w_sum = sum(raw_w)
        if w_sum <= 0.0:
            raise ValueError("volume_profile must have a strictly positive sum")
        norm_weights = [w / w_sum for w in raw_w]

    init_prior = (
        None
        if prior_interval_volume is None
        else _require_non_negative("prior_interval_volume", prior_interval_volume)
    )

    remaining = qty
    fills: List[FillEvent] = []
    rejections: List[RejectionEvent] = []
    prior_vols: List[float] = []
    if init_prior is not None and init_prior > 0.0:
        prior_vols.append(init_prior)

    for i, frame in enumerate(frames):
        if remaining <= 0.0:
            break
        slices_left = n - i

        if norm_weights is not None:
            rem_weight = sum(norm_weights[i:])
            target_slice = (remaining * (norm_weights[i] / rem_weight)) if rem_weight > 0.0 else 0.0
        else:
            if slices_left == 1:
                target_slice = remaining
            else:
                base_rate = remaining / float(slices_left)
                if prior_vols:
                    mean_prior = sum(prior_vols) / float(len(prior_vols))
                    last_prior = prior_vols[-1]
                    alpha = (last_prior / mean_prior) if mean_prior > 0.0 else 1.0
                    alpha = min(2.5, max(0.25, alpha))
                else:
                    alpha = 1.0
                target_slice = min(remaining, base_rate * alpha)

        if target_slice > 0.0:
            fill, rej = walk_l2_book(
                frame,
                side_norm,
                target_slice,
                frame_index=i,
                slice_index=i,
                max_slippage_bp=max_slippage_bp,
                order_type="vwap_ioc",
            )
            if fill is not None:
                fills.append(fill)
                remaining = _sub_qty(remaining, fill.qty)
            elif rej is not None:
                rejections.append(rej)

        # Record frame i's volume ONLY AFTER step i finishes (strictly causal for steps > i).
        if frame.trade_volume_base > 0.0:
            prior_vols.append(frame.trade_volume_base)

    return _build_execution_result(
        algo="vwap",
        side=side_norm,
        target_qty=qty,
        fills=fills,
        rejections=rejections,
        params={
            "has_historical_profile": volume_profile is not None,
            "max_slippage_bp": max_slippage_bp,
            "prior_interval_volume": init_prior,
        },
    )


def simulate_pov(
    frames: Sequence[BookFrame],
    side: str,
    total_qty: float,
    *,
    participation_rate: float = 0.10,
    prior_interval_volume: float = 0.0,
    max_slippage_bp: Optional[float] = None,
) -> ExecutionResult:
    """Percentage-of-Volume (POV) execution strictly capped by prior-interval volume.

    At frame ``i``:
    - ``observed_prior_vol = prior_interval_volume`` if ``i == 0`` else ``frames[i - 1].trade_volume_base``.
    - ``slice_target = min(remaining_qty, participation_rate * observed_prior_vol)``.
    Never reads ``frames[i].trade_volume_base`` or any future frame ``frames[i + 1:]`` at step ``i``.
    """
    _validate_frames(frames)
    side_norm, _ = _normalize_side(side)
    qty = _require_positive("total_qty", total_qty)
    pov = _require_positive("participation_rate", participation_rate)
    if pov > 1.0:
        raise ValueError(f"participation_rate must be in (0, 1], got {participation_rate!r}")
    init_vol = _require_non_negative("prior_interval_volume", prior_interval_volume)

    remaining = qty
    fills: List[FillEvent] = []
    rejections: List[RejectionEvent] = []

    for i, frame in enumerate(frames):
        if remaining <= 0.0:
            break
        observed_prior_vol = init_vol if i == 0 else frames[i - 1].trade_volume_base
        if observed_prior_vol <= 0.0:
            continue
        target_slice = min(remaining, pov * observed_prior_vol)
        fill, rej = walk_l2_book(
            frame,
            side_norm,
            target_slice,
            frame_index=i,
            slice_index=i,
            max_slippage_bp=max_slippage_bp,
            order_type="pov_ioc",
        )
        if fill is not None:
            fills.append(fill)
            remaining = _sub_qty(remaining, fill.qty)
        elif rej is not None:
            rejections.append(rej)

    return _build_execution_result(
        algo="pov",
        side=side_norm,
        target_qty=qty,
        fills=fills,
        rejections=rejections,
        params={
            "participation_rate": float(pov),
            "prior_interval_volume": float(init_vol),
            "max_slippage_bp": max_slippage_bp,
        },
    )


def _compute_post_only_price(
    frame: BookFrame,
    side_sign: int,
    peg_offset_ticks: int,
    price_limit: Optional[float] = None,
) -> Optional[float]:
    """Compute a tick-quantized post-only resting price strictly behind the opposite touch."""
    if frame.is_crossed or frame.best_bid is None or frame.best_ask is None:
        return None
    d_tick = Decimal(str(frame.tick_size))
    if side_sign > 0:
        raw = float(Decimal(str(frame.best_bid)) - Decimal(peg_offset_ticks) * d_tick)
        rest_px = _round_down_step(raw, frame.tick_size)
        if price_limit is not None:
            rest_px = min(rest_px, _round_down_step(price_limit, frame.tick_size))
        max_non_cross = _round_down_step(
            float(Decimal(str(frame.best_ask)) - d_tick),
            frame.tick_size,
        )
        rest_px = min(rest_px, max_non_cross)
        if rest_px <= 0.0 or rest_px >= frame.best_ask - 1e-12 * frame.tick_size:
            return None
        return rest_px

    raw = float(Decimal(str(frame.best_ask)) + Decimal(peg_offset_ticks) * d_tick)
    rest_px = _round_up_step(raw, frame.tick_size)
    if price_limit is not None:
        rest_px = max(rest_px, _round_up_step(price_limit, frame.tick_size))
    min_non_cross = _round_up_step(
        float(Decimal(str(frame.best_bid)) + d_tick),
        frame.tick_size,
    )
    rest_px = max(rest_px, min_non_cross)
    if rest_px <= frame.best_bid + 1e-12 * frame.tick_size:
        return None
    return rest_px


def _evaluate_passive_interval_fill(
    *,
    prev_frame: BookFrame,
    curr_frame: BookFrame,
    side_norm: str,
    side_sign: int,
    rest_px: float,
    rest_qty: float,
    queue_fill_prob: float,
    frame_index: int,
    slice_index: int,
    order_type: str,
) -> Optional[FillEvent]:
    """Evaluate passive fill during ``(prev_frame, curr_frame]`` without lookahead."""
    if prev_frame.venue != curr_frame.venue:
        raise ValueError(
            f"mixed venues across passive interval: "
            f"prev_frame.venue={prev_frame.venue!r} != curr_frame.venue={curr_frame.venue!r}"
        )
    if curr_frame.is_crossed:
        return None

    tol = 1e-12 * prev_frame.tick_size
    interval_vol = curr_frame.trade_volume_base

    if side_sign > 0:
        crossed_through = curr_frame.best_ask is not None and curr_frame.best_ask <= rest_px + tol
        traded_through = (
            not crossed_through
            and curr_frame.best_bid is not None
            and curr_frame.best_bid < rest_px - tol
        )
        touched = (
            not crossed_through
            and not traded_through
            and curr_frame.best_bid is not None
            and abs(curr_frame.best_bid - rest_px) <= tol
        )
    else:
        crossed_through = curr_frame.best_bid is not None and curr_frame.best_bid >= rest_px - tol
        traded_through = (
            not crossed_through
            and curr_frame.best_ask is not None
            and curr_frame.best_ask > rest_px + tol
        )
        touched = (
            not crossed_through
            and not traded_through
            and curr_frame.best_ask is not None
            and abs(curr_frame.best_ask - rest_px) <= tol
        )

    if crossed_through:
        # Require realized interval volume; never assume 100% passive fill with 0 traded volume.
        raw_fill = min(rest_qty, interval_vol) if interval_vol > 0.0 else 0.0
    elif traded_through:
        raw_fill = min(rest_qty, interval_vol) if interval_vol > 0.0 else 0.0
    elif touched:
        raw_fill = min(rest_qty, queue_fill_prob * interval_vol) if interval_vol > 0.0 else 0.0
    else:
        raw_fill = 0.0

    fill_qty = _round_down_step(raw_fill, curr_frame.lot_size)
    if fill_qty <= 0.0:
        return None

    notional = fill_qty * rest_px
    fee_bp = curr_frame.maker_fee_bp
    fee_usd = notional * (fee_bp / _BP_SCALE)

    curr_mid = curr_frame.mid_price
    if curr_mid is not None:
        adv_bp = (side_sign * (rest_px - curr_mid) / rest_px) * _BP_SCALE
        near_touch = curr_frame.best_bid if side_sign > 0 else curr_frame.best_ask
        fill_mid = curr_mid
    else:
        adv_bp = 0.0
        near_touch = prev_frame.best_bid if side_sign > 0 else prev_frame.best_ask
        fill_mid = prev_frame.mid_price

    return FillEvent(
        timestamp_ms=curr_frame.timestamp_ms,
        venue=curr_frame.venue,
        side=side_norm,
        qty=float(fill_qty),
        price=float(rest_px),
        notional_usd=float(notional),
        fee_bp=float(fee_bp),
        fee_usd=float(fee_usd),
        liquidity="maker",
        frame_index=int(frame_index),
        slice_index=int(slice_index),
        frame_mid=fill_mid,
        touch_price=near_touch,
        levels_consumed=0,
        order_type=order_type,
        level_fills=((float(rest_px), float(fill_qty)),),
        adverse_selection_bp=float(adv_bp),
    )


def simulate_adaptive_maker(
    frames: Sequence[BookFrame],
    side: str,
    total_qty: float,
    *,
    peg_offset_ticks: int = 0,
    queue_fill_prob: float = 0.55,
    fallback_ioc_last_slice: bool = True,
    max_slippage_bp: Optional[float] = None,
) -> ExecutionResult:
    """Adaptive Post-Only Pegged Maker with queue-priority fills & adverse selection.

    Places a strictly non-crossing post-only order at ``best_bid - peg_offset_ticks * tick``
    (buy) or ``best_ask + peg_offset_ticks * tick`` (sell), evaluates passive touch /
    trade-through fills across each causal interval ``(t_{i-1}, t_i]`` with maker fee/rebate,
    re-pegs on market drift, and optionally sweeps unfilled residual via IOC on the final frame.
    """
    _validate_frames(frames)
    side_norm, side_sign = _normalize_side(side)
    qty = _require_positive("total_qty", total_qty)
    if isinstance(peg_offset_ticks, bool) or not isinstance(peg_offset_ticks, (int, np.integer)):
        raise ValueError(f"peg_offset_ticks must be an int >= 0, got {peg_offset_ticks!r}")
    peg = int(peg_offset_ticks)
    if peg < 0:
        raise ValueError(f"peg_offset_ticks must be >= 0 (post-only), got {peg}")
    q_prob = _require_non_negative("queue_fill_prob", queue_fill_prob)
    if q_prob > 1.0:
        raise ValueError(f"queue_fill_prob must be in [0, 1], got {queue_fill_prob!r}")

    remaining = qty
    fills: List[FillEvent] = []
    rejections: List[RejectionEvent] = []

    for i in range(1, len(frames)):
        if remaining <= 0.0:
            break
        prev_frame = frames[i - 1]
        curr_frame = frames[i]

        if prev_frame.is_crossed:
            rejections.append(
                RejectionEvent(
                    timestamp_ms=prev_frame.timestamp_ms,
                    venue=prev_frame.venue,
                    side=side_norm,
                    requested_qty=remaining,
                    reason="crossed_book_rejected",
                    frame_index=i - 1,
                    slice_index=i - 1,
                )
            )
            continue

        if prev_frame.best_bid is None or prev_frame.best_ask is None:
            rejections.append(
                RejectionEvent(
                    timestamp_ms=prev_frame.timestamp_ms,
                    venue=prev_frame.venue,
                    side=side_norm,
                    requested_qty=remaining,
                    reason="empty_book_rejected",
                    frame_index=i - 1,
                    slice_index=i - 1,
                )
            )
            continue

        rest_px = _compute_post_only_price(prev_frame, side_sign, peg)
        if rest_px is None:
            rejections.append(
                RejectionEvent(
                    timestamp_ms=prev_frame.timestamp_ms,
                    venue=prev_frame.venue,
                    side=side_norm,
                    requested_qty=remaining,
                    reason="post_only_would_cross_rejected",
                    frame_index=i - 1,
                    slice_index=i - 1,
                )
            )
            continue

        rest_qty = _round_down_step(remaining, prev_frame.lot_size)
        if rest_qty <= 0.0:
            rejections.append(
                RejectionEvent(
                    timestamp_ms=prev_frame.timestamp_ms,
                    venue=prev_frame.venue,
                    side=side_norm,
                    requested_qty=remaining,
                    reason="below_lot_size_rejected",
                    frame_index=i - 1,
                    slice_index=i - 1,
                )
            )
            continue

        if rest_qty * rest_px + 1e-12 < prev_frame.min_notional_usd:
            rejections.append(
                RejectionEvent(
                    timestamp_ms=prev_frame.timestamp_ms,
                    venue=prev_frame.venue,
                    side=side_norm,
                    requested_qty=rest_qty,
                    reason="min_notional_rejected",
                    frame_index=i - 1,
                    slice_index=i - 1,
                )
            )
            continue

        passive_fill = _evaluate_passive_interval_fill(
            prev_frame=prev_frame,
            curr_frame=curr_frame,
            side_norm=side_norm,
            side_sign=side_sign,
            rest_px=rest_px,
            rest_qty=rest_qty,
            queue_fill_prob=q_prob,
            frame_index=i,
            slice_index=i,
            order_type="post_only_peg",
        )
        if passive_fill is not None:
            fills.append(passive_fill)
            remaining = _sub_qty(remaining, passive_fill.qty)

    if fallback_ioc_last_slice and remaining > 0.0:
        last_idx = len(frames) - 1
        ioc_fill, ioc_rej = walk_l2_book(
            frames[last_idx],
            side_norm,
            remaining,
            frame_index=last_idx,
            slice_index=last_idx,
            max_slippage_bp=max_slippage_bp,
            order_type="fallback_ioc",
        )
        if ioc_fill is not None:
            fills.append(ioc_fill)
            remaining = _sub_qty(remaining, ioc_fill.qty)
        elif ioc_rej is not None:
            rejections.append(ioc_rej)

    return _build_execution_result(
        algo="adaptive_maker",
        side=side_norm,
        target_qty=qty,
        fills=fills,
        rejections=rejections,
        params={
            "peg_offset_ticks": peg,
            "queue_fill_prob": float(q_prob),
            "fallback_ioc_last_slice": bool(fallback_ioc_last_slice),
            "max_slippage_bp": max_slippage_bp,
        },
    )


def simulate_iceberg(
    frames: Sequence[BookFrame],
    side: str,
    total_qty: float,
    *,
    display_qty: float,
    price_limit: Optional[float] = None,
    max_slippage_bp: Optional[float] = None,
    passive: bool = False,
    queue_fill_prob: float = 0.55,
    fallback_ioc_last_slice: bool = False,
) -> ExecutionResult:
    """Iceberg / Reserve execution exposing at most ``display_qty`` per interval.

    - ``passive=False`` (default): submits at most one visible ``display_qty`` child
      tranche per frame against the L2 book (limiting instantaneous depth footprint).
    - ``passive=True``: rests only ``min(remaining_qty, display_qty)`` post-only at the
      touch (capped by ``price_limit``), replenishing from hidden reserve as clips fill.
    """
    _validate_frames(frames)
    side_norm, side_sign = _normalize_side(side)
    qty = _require_positive("total_qty", total_qty)
    clip = _require_positive("display_qty", display_qty)
    q_prob = _require_non_negative("queue_fill_prob", queue_fill_prob)
    if q_prob > 1.0:
        raise ValueError(f"queue_fill_prob must be in [0, 1], got {queue_fill_prob!r}")

    remaining = qty
    fills: List[FillEvent] = []
    rejections: List[RejectionEvent] = []

    if not passive:
        for i, frame in enumerate(frames):
            if remaining <= 0.0:
                break
            tranche = min(remaining, clip)
            fill, rej = walk_l2_book(
                frame,
                side_norm,
                tranche,
                frame_index=i,
                slice_index=i,
                price_limit=price_limit,
                max_slippage_bp=max_slippage_bp,
                order_type="iceberg_tranche",
            )
            if fill is not None:
                fills.append(fill)
                remaining = _sub_qty(remaining, fill.qty)
            elif rej is not None:
                rejections.append(rej)
    else:
        for i in range(1, len(frames)):
            if remaining <= 0.0:
                break
            prev_frame = frames[i - 1]
            curr_frame = frames[i]
            if prev_frame.is_crossed:
                rejections.append(
                    RejectionEvent(
                        timestamp_ms=prev_frame.timestamp_ms,
                        venue=prev_frame.venue,
                        side=side_norm,
                        requested_qty=min(remaining, clip),
                        reason="crossed_book_rejected",
                        frame_index=i - 1,
                        slice_index=i - 1,
                    )
                )
                continue
            if prev_frame.best_bid is None or prev_frame.best_ask is None:
                rejections.append(
                    RejectionEvent(
                        timestamp_ms=prev_frame.timestamp_ms,
                        venue=prev_frame.venue,
                        side=side_norm,
                        requested_qty=min(remaining, clip),
                        reason="empty_book_rejected",
                        frame_index=i - 1,
                        slice_index=i - 1,
                    )
                )
                continue
            rest_px = _compute_post_only_price(prev_frame, side_sign, 0, price_limit=price_limit)
            if rest_px is None:
                rejections.append(
                    RejectionEvent(
                        timestamp_ms=prev_frame.timestamp_ms,
                        venue=prev_frame.venue,
                        side=side_norm,
                        requested_qty=min(remaining, clip),
                        reason="post_only_would_cross_rejected",
                        frame_index=i - 1,
                        slice_index=i - 1,
                    )
                )
                continue
            rest_qty = _round_down_step(min(remaining, clip), prev_frame.lot_size)
            if rest_qty <= 0.0:
                rejections.append(
                    RejectionEvent(
                        timestamp_ms=prev_frame.timestamp_ms,
                        venue=prev_frame.venue,
                        side=side_norm,
                        requested_qty=min(remaining, clip),
                        reason="below_lot_size_rejected",
                        frame_index=i - 1,
                        slice_index=i - 1,
                    )
                )
                continue
            if rest_qty * rest_px + 1e-12 < prev_frame.min_notional_usd:
                rejections.append(
                    RejectionEvent(
                        timestamp_ms=prev_frame.timestamp_ms,
                        venue=prev_frame.venue,
                        side=side_norm,
                        requested_qty=rest_qty,
                        reason="min_notional_rejected",
                        frame_index=i - 1,
                        slice_index=i - 1,
                    )
                )
                continue
            passive_fill = _evaluate_passive_interval_fill(
                prev_frame=prev_frame,
                curr_frame=curr_frame,
                side_norm=side_norm,
                side_sign=side_sign,
                rest_px=rest_px,
                rest_qty=rest_qty,
                queue_fill_prob=q_prob,
                frame_index=i,
                slice_index=i,
                order_type="iceberg_passive",
            )
            if passive_fill is not None:
                fills.append(passive_fill)
                remaining = _sub_qty(remaining, passive_fill.qty)

        if fallback_ioc_last_slice and remaining > 0.0:
            last_idx = len(frames) - 1
            ioc_fill, ioc_rej = walk_l2_book(
                frames[last_idx],
                side_norm,
                remaining,
                frame_index=last_idx,
                slice_index=last_idx,
                price_limit=price_limit,
                max_slippage_bp=max_slippage_bp,
                order_type="iceberg_fallback_ioc",
            )
            if ioc_fill is not None:
                fills.append(ioc_fill)
                remaining = _sub_qty(remaining, ioc_fill.qty)
            elif ioc_rej is not None:
                rejections.append(ioc_rej)

    return _build_execution_result(
        algo="iceberg",
        side=side_norm,
        target_qty=qty,
        fills=fills,
        rejections=rejections,
        params={
            "display_qty": float(clip),
            "price_limit": price_limit,
            "max_slippage_bp": max_slippage_bp,
            "passive": bool(passive),
            "queue_fill_prob": float(q_prob),
            "fallback_ioc_last_slice": bool(fallback_ioc_last_slice),
        },
    )


def simulate_cross_venue_sor_twap(
    frames_by_venue: Mapping[str, Sequence[BookFrame]],
    side: str,
    total_qty: float,
    *,
    max_slippage_bp: Optional[float] = None,
    catch_up: bool = True,
) -> ExecutionResult:
    """Cross-Venue Smart Order Router TWAP splitting each slice by fee-adjusted L2 depth.

    At each aligned timestamp, builds a consolidated priority queue over all active venues'
    L2 levels ordered by all-in fee-adjusted marginal price (ascending for buy, descending
    for sell). An iterative min-notional feasibility pass consolidates sub-minimum dust legs
    onto remaining feasible venues before executing each venue leg via ``walk_l2_book``.
    """
    if not frames_by_venue:
        raise ValueError("frames_by_venue must be non-empty")
    side_norm, side_sign = _normalize_side(side)
    qty = _require_positive("total_qty", total_qty)

    venue_names = sorted(frames_by_venue.keys())
    # Align slices deterministically by (timestamp_ms, occurrence_within_same_ts) per venue.
    venue_indexed: Dict[str, Dict[Tuple[int, int], Tuple[int, BookFrame]]] = {}
    all_keys_set = set()
    for v_name in venue_names:
        v_frames = frames_by_venue[v_name]
        _validate_frames(v_frames)
        ts_counts: Dict[int, int] = {}
        key_map: Dict[Tuple[int, int], Tuple[int, BookFrame]] = {}
        for f_idx, frame in enumerate(v_frames):
            occ = ts_counts.get(frame.timestamp_ms, 0)
            ts_counts[frame.timestamp_ms] = occ + 1
            key = (frame.timestamp_ms, occ)
            key_map[key] = (f_idx, frame)
            all_keys_set.add(key)
        venue_indexed[v_name] = key_map

    sorted_keys = sorted(all_keys_set)
    n_slices = len(sorted_keys)
    base_slice = qty / float(n_slices)

    remaining = qty
    fills: List[FillEvent] = []
    rejections: List[RejectionEvent] = []

    for slice_idx, key in enumerate(sorted_keys):
        if remaining <= 0.0:
            break
        slices_left = n_slices - slice_idx
        slice_target = (remaining / float(slices_left)) if catch_up else min(remaining, base_slice)

        active: Dict[str, Tuple[int, BookFrame]] = {
            v_name: venue_indexed[v_name][key]
            for v_name in venue_names
            if key in venue_indexed[v_name]
        }

        # Consolidated reference mid across active valid venues (for optional max_slippage_bp).
        valid_bids = [f.best_bid for _, f in active.values() if not f.is_crossed and f.best_bid is not None]
        valid_asks = [f.best_ask for _, f in active.values() if not f.is_crossed and f.best_ask is not None]
        cons_mid: Optional[float] = None
        if valid_bids and valid_asks:
            cb, ca = max(valid_bids), min(valid_asks)
            if cb < ca:
                cons_mid = 0.5 * (cb + ca)
            else:
                mids = [f.mid_price for _, f in active.values() if f.mid_price is not None]
                cons_mid = (sum(mids) / float(len(mids))) if mids else None

        eligible = set(active.keys())
        executed_this_slice = False

        while eligible:
            # Build consolidated fee-adjusted level queue across currently eligible venues.
            consolidated: List[Tuple[float, str, int, float]] = []
            for v_name in sorted(eligible):
                _, frame = active[v_name]
                if frame.is_crossed:
                    continue
                levels = frame.asks if side_sign > 0 else frame.bids
                if not levels:
                    continue
                fee_mult = 1.0 + (side_sign * frame.taker_fee_bp / _BP_SCALE)

                slip_lim: Optional[float] = None
                ref_mid = cons_mid if cons_mid is not None else frame.mid_price
                if max_slippage_bp is not None and ref_mid is not None:
                    slip_bp = _require_non_negative("max_slippage_bp", max_slippage_bp)
                    slip_lim = (
                        _round_down_step(ref_mid * (1.0 + slip_bp / _BP_SCALE), frame.tick_size)
                        if side_sign > 0
                        else _round_up_step(ref_mid * (1.0 - slip_bp / _BP_SCALE), frame.tick_size)
                    )

                for lvl_idx, (raw_px, raw_sz) in enumerate(levels):
                    lvl_px = (
                        _round_up_step(raw_px, frame.tick_size)
                        if side_sign > 0
                        else _round_down_step(raw_px, frame.tick_size)
                    )
                    if lvl_px <= 0.0:
                        continue
                    if slip_lim is not None:
                        if side_sign > 0 and lvl_px > slip_lim + 1e-12 * frame.tick_size:
                            break
                        if side_sign < 0 and lvl_px < slip_lim - 1e-12 * frame.tick_size:
                            break
                    lvl_sz = _round_down_step(raw_sz, frame.lot_size)
                    if lvl_sz <= 0.0:
                        continue
                    eff_px = lvl_px * fee_mult
                    consolidated.append((eff_px, v_name, lvl_idx, lvl_sz))

            if not consolidated:
                break

            if side_sign > 0:
                consolidated.sort(key=lambda row: (row[0], row[1], row[2]))
            else:
                consolidated.sort(key=lambda row: (-row[0], row[1], row[2]))

            provisional: Dict[str, float] = {}
            worst_eff_by_venue: Dict[str, float] = {}
            slice_rem = slice_target

            for eff_px, v_name, _, lvl_sz in consolidated:
                if slice_rem <= 0.0:
                    break
                _, frame = active[v_name]
                take = _round_down_step(min(slice_rem, lvl_sz), frame.lot_size)
                if take <= 0.0:
                    continue
                provisional[v_name] = _add_qty(provisional.get(v_name, 0.0), take)
                worst_eff_by_venue[v_name] = eff_px
                slice_rem = _sub_qty(slice_rem, take)

            if not provisional:
                break

            # Evaluate candidate venue legs via exact walk_l2_book (enforces min_notional per venue).
            leg_fills: List[FillEvent] = []
            min_notional_failures: List[Tuple[str, RejectionEvent]] = []
            other_rejections: List[RejectionEvent] = []

            for v_name in sorted(provisional.keys()):
                f_idx, frame = active[v_name]
                fill, rej = walk_l2_book(
                    frame,
                    side_norm,
                    provisional[v_name],
                    frame_index=f_idx,
                    slice_index=slice_idx,
                    max_slippage_bp=max_slippage_bp,
                    order_type="sor_leg",
                    reference_mid=cons_mid,
                )
                if fill is not None:
                    leg_fills.append(fill)
                elif rej is not None:
                    if rej.reason == "min_notional_rejected":
                        min_notional_failures.append((v_name, rej))
                    else:
                        other_rejections.append(rej)

            if min_notional_failures and len(eligible) > 1:
                # Consolidate: drop the worst-marginal sub-min-notional venue and re-route its qty.
                if side_sign > 0:
                    worst_v = max(
                        min_notional_failures,
                        key=lambda item: (worst_eff_by_venue[item[0]], -provisional[item[0]], item[0]),
                    )[0]
                else:
                    worst_v = max(
                        min_notional_failures,
                        key=lambda item: (-worst_eff_by_venue[item[0]], -provisional[item[0]], item[0]),
                    )[0]
                eligible.remove(worst_v)
                continue

            if leg_fills:
                for lf in leg_fills:
                    fills.append(lf)
                    remaining = _sub_qty(remaining, lf.qty)
                executed_this_slice = True
            for _, rej in min_notional_failures:
                rejections.append(rej)
            rejections.extend(other_rejections)
            break

        if not executed_this_slice and not any(r.slice_index == slice_idx for r in rejections):
            # All active venues were empty, crossed, or blocked by limits/lot size.
            for v_name in sorted(active.keys()):
                f_idx, frame = active[v_name]
                _, rej = walk_l2_book(
                    frame,
                    side_norm,
                    slice_target,
                    frame_index=f_idx,
                    slice_index=slice_idx,
                    max_slippage_bp=max_slippage_bp,
                    order_type="sor_leg",
                    reference_mid=cons_mid,
                )
                if rej is not None:
                    rejections.append(rej)

    return _build_execution_result(
        algo="cross_venue_sor_twap",
        side=side_norm,
        target_qty=qty,
        fills=fills,
        rejections=rejections,
        params={
            "venues": list(venue_names),
            "max_slippage_bp": max_slippage_bp,
            "catch_up": bool(catch_up),
        },
    )


# ---------------------------------------------------------------------------
# 3. Institutional TCA Report (Implementation Shortfall & Markout Curve)
# ---------------------------------------------------------------------------

def _extract_fill_fields(fill: Any) -> Dict[str, Any]:
    if isinstance(fill, FillEvent):
        qty = _require_non_negative("fill.qty", fill.qty)
        px = _require_positive("fill.price", fill.price)
        expected_notional = qty * px
        notional = _require_non_negative("fill.notional_usd", fill.notional_usd)
        if not math.isclose(notional, expected_notional, rel_tol=1e-6, abs_tol=1e-9):
            raise ValueError(
                f"fill.notional_usd ({notional}) is inconsistent with qty * price ({expected_notional})"
            )
        fee_usd = _require_finite("fill.fee_usd", fill.fee_usd)
        frame_mid = None if fill.frame_mid is None else _require_positive("fill.frame_mid", fill.frame_mid)
        touch_price = None if fill.touch_price is None else _require_positive("fill.touch_price", fill.touch_price)
        return {
            "timestamp_ms": int(fill.timestamp_ms),
            "qty": qty,
            "price": px,
            "notional_usd": notional,
            "fee_usd": fee_usd,
            "liquidity": str(fill.liquidity),
            "frame_mid": frame_mid,
            "touch_price": touch_price,
        }
    if isinstance(fill, Mapping):
        qty = _require_non_negative("fill.qty", fill["qty"])
        px = _require_positive("fill.price", fill["price"])
        expected_notional = qty * px
        if "notional_usd" in fill and fill["notional_usd"] is not None:
            notional = _require_non_negative("fill.notional_usd", fill["notional_usd"])
            if not math.isclose(notional, expected_notional, rel_tol=1e-6, abs_tol=1e-9):
                raise ValueError(
                    f"fill.notional_usd ({notional}) is inconsistent with qty * price ({expected_notional})"
                )
        else:
            notional = expected_notional
        if "fee_usd" in fill and fill["fee_usd"] is not None:
            fee_usd = _require_finite("fill.fee_usd", fill["fee_usd"])
        else:
            fee_bp = _require_finite("fill.fee_bp", fill.get("fee_bp", 0.0))
            fee_usd = notional * fee_bp / _BP_SCALE
        frame_mid = None if fill.get("frame_mid") is None else _require_positive("fill.frame_mid", fill["frame_mid"])
        touch_price = (
            None if fill.get("touch_price") is None else _require_positive("fill.touch_price", fill["touch_price"])
        )
        return {
            "timestamp_ms": int(fill.get("timestamp_ms", 0)),
            "qty": qty,
            "price": px,
            "notional_usd": notional,
            "fee_usd": fee_usd,
            "liquidity": str(fill.get("liquidity", "taker")),
            "frame_mid": frame_mid,
            "touch_price": touch_price,
        }
    raise TypeError(f"Unsupported fill entry type: {type(fill).__name__}")


def _resolve_future_mids_for_horizon(
    horizon_spec: Any,
    fills_norm: Sequence[Dict[str, Any]],
) -> List[Optional[float]]:
    n_fills = len(fills_norm)
    if horizon_spec is None:
        return [None] * n_fills
    if isinstance(horizon_spec, (int, float, np.integer, np.floating)) and not isinstance(horizon_spec, bool):
        val = _require_positive("future_mid", float(horizon_spec))
        return [val] * n_fills
    if isinstance(horizon_spec, Mapping):
        out: List[Optional[float]] = []
        for f in fills_norm:
            raw = horizon_spec.get(f["timestamp_ms"])
            if raw is None:
                raw = horizon_spec.get(str(f["timestamp_ms"]))
            out.append(None if raw is None else _require_positive("future_mid", float(raw)))
        return out
    if isinstance(horizon_spec, (list, tuple, np.ndarray)):
        if len(horizon_spec) != n_fills:
            raise ValueError(
                f"Per-fill future mids sequence length ({len(horizon_spec)}) "
                f"must match len(fills) ({n_fills})"
            )
        return [
            None if v is None else _require_positive("future_mid", float(v))
            for v in horizon_spec
        ]
    raise TypeError(f"Unsupported future_mids_by_horizon_s value type: {type(horizon_spec).__name__}")


def _infer_end_mid(
    *,
    explicit_end_mid: Optional[float],
    arrival_mid: float,
    fills_norm: Sequence[Dict[str, Any]],
    parsed_horizons: Sequence[Tuple[float, str, Any]],
) -> float:
    if explicit_end_mid is not None:
        return _require_positive("end_mid", explicit_end_mid)

    # Prefer the longest available finite post-trade horizon mid if provided.
    for _, _, spec in reversed(parsed_horizons):
        if spec is None:
            continue
        if isinstance(spec, (int, float, np.integer, np.floating)) and not isinstance(spec, bool):
            return _require_positive("future_mid", float(spec))
        if isinstance(spec, Mapping) and spec:
            numeric_items = [
                (int(k), float(v))
                for k, v in spec.items()
                if v is not None and math.isfinite(float(v))
            ]
            if numeric_items:
                numeric_items.sort(key=lambda item: item[0])
                return _require_positive("future_mid", numeric_items[-1][1])
        if isinstance(spec, (list, tuple, np.ndarray)):
            for val in reversed(spec):
                if val is not None and math.isfinite(float(val)):
                    return _require_positive("future_mid", float(val))

    for f in reversed(fills_norm):
        if f["frame_mid"] is not None:
            return _require_positive("frame_mid", f["frame_mid"])

    return arrival_mid


def tca_report(
    fills: Sequence[FillEvent],
    arrival_mid: float,
    decision_mid: float,
    future_mids_by_horizon_s: Mapping[Any, Any],
    side: str,
    target_qty: float,
    *,
    end_mid: Optional[float] = None,
) -> Dict[str, Any]:
    """Compute exact institutional TCA Implementation Shortfall decomposition & Markout Curve.

    Exact Perold (1988) additive identities (all in bp of decision benchmark notional Q * P_d):
      1. ``spread_cost_bp + impact_cost_bp == arrival_slippage_bp``
      2. ``decision_to_arrival_delay_bp + spread_cost_bp + impact_cost_bp
            + fee_rebate_bp + opportunity_cost_unfilled_bp == total_implementation_shortfall_bp``

    Markout curve sign convention:
      - Buy:  ``(mid(t + h) - fill_px) / fill_px * 1e4``
      - Sell: ``(fill_px - mid(t + h)) / fill_px * 1e4``
      Negative markout indicates adverse selection (toxic fill).
    """
    side_norm, side_sign = _normalize_side(side)
    q_target = _require_positive("target_qty", target_qty)
    p_arr = _require_positive("arrival_mid", arrival_mid)
    p_dec = _require_positive("decision_mid", decision_mid)

    fills_norm = [_extract_fill_fields(f) for f in fills]

    parsed_horizons: List[Tuple[float, str, Any]] = []
    if future_mids_by_horizon_s:
        for h_key, h_spec in future_mids_by_horizon_s.items():
            h_sec, h_label = _format_horizon_key(h_key)
            parsed_horizons.append((h_sec, h_label, h_spec))
        parsed_horizons.sort(key=lambda item: item[0])

    p_end = _infer_end_mid(
        explicit_end_mid=end_mid,
        arrival_mid=p_arr,
        fills_norm=fills_norm,
        parsed_horizons=parsed_horizons,
    )

    decision_notional_usd = q_target * p_dec
    bp_denom = decision_notional_usd

    filled_qty = 0.0
    filled_notional_usd = 0.0
    total_fees_usd = 0.0
    maker_qty = 0.0
    maker_notional_usd = 0.0
    arrival_slip_usd = 0.0
    spread_cost_usd = 0.0

    for f in fills_norm:
        fq = f["qty"]
        fp = f["price"]
        fn = f["notional_usd"]
        filled_qty = _add_qty(filled_qty, fq)
        filled_notional_usd += fn
        total_fees_usd += f["fee_usd"]
        if f["liquidity"] == "maker":
            maker_qty = _add_qty(maker_qty, fq)
            maker_notional_usd += fn

        arrival_slip_usd += side_sign * fq * (fp - p_arr)
        if f["frame_mid"] is not None and f["touch_price"] is not None:
            spread_cost_usd += side_sign * fq * (f["touch_price"] - f["frame_mid"])

    if filled_qty > q_target + 1e-9 * q_target:
        raise ValueError(
            f"Total filled_qty ({filled_qty}) exceeds target_qty ({q_target})"
        )

    unfilled_qty = _sub_qty(q_target, filled_qty)
    fill_rate = min(1.0, filled_qty / q_target)
    maker_share = (maker_qty / filled_qty) if filled_qty > 0.0 else 0.0
    maker_notional_share = (maker_notional_usd / filled_notional_usd) if filled_notional_usd > 0.0 else 0.0
    avg_fill_price = (filled_notional_usd / filled_qty) if filled_qty > 0.0 else None

    delay_usd = side_sign * q_target * (p_arr - p_dec)
    impact_cost_usd = arrival_slip_usd - spread_cost_usd
    opp_cost_usd = side_sign * unfilled_qty * (p_end - p_arr)

    # Exact Paper P&L - Actual P&L (Perold 1988):
    paper_pnl_usd = side_sign * q_target * (p_end - p_dec)
    actual_pnl_usd = (
        side_sign * (filled_qty * p_end - filled_notional_usd) - total_fees_usd
    )
    total_is_usd = paper_pnl_usd - actual_pnl_usd

    delay_bp = (delay_usd / bp_denom) * _BP_SCALE
    arrival_slippage_bp = (arrival_slip_usd / bp_denom) * _BP_SCALE
    spread_cost_bp = (spread_cost_usd / bp_denom) * _BP_SCALE
    impact_cost_bp = (impact_cost_usd / bp_denom) * _BP_SCALE
    fee_rebate_bp = (total_fees_usd / bp_denom) * _BP_SCALE
    opportunity_cost_unfilled_bp = (opp_cost_usd / bp_denom) * _BP_SCALE
    total_is_bp = (total_is_usd / bp_denom) * _BP_SCALE

    component_sum_bp = (
        delay_bp
        + spread_cost_bp
        + impact_cost_bp
        + fee_rebate_bp
        + opportunity_cost_unfilled_bp
    )
    identity_residual_bp = abs(total_is_bp - component_sum_bp)

    # Markout curve across requested horizons (notional-weighted).
    markout_curve_bp: Dict[str, Optional[float]] = {}
    for _, h_label, h_spec in parsed_horizons:
        if not fills_norm:
            markout_curve_bp[h_label] = None
            continue
        future_mids = _resolve_future_mids_for_horizon(h_spec, fills_norm)
        weighted_num = 0.0
        weighted_den = 0.0
        for f, fut_mid in zip(fills_norm, future_mids):
            if fut_mid is None or f["qty"] <= 0.0 or f["price"] <= 0.0:
                continue
            notional_k = f["qty"] * f["price"]
            markout_k_bp = (side_sign * (fut_mid - f["price"]) / f["price"]) * _BP_SCALE
            weighted_num += notional_k * markout_k_bp
            weighted_den += notional_k
        markout_curve_bp[h_label] = (
            None if weighted_den <= 0.0 else float(weighted_num / weighted_den)
        )

    report = {
        "side": side_norm,
        "target_qty": float(q_target),
        "filled_qty": float(filled_qty),
        "unfilled_qty": float(unfilled_qty),
        "fill_rate": float(fill_rate),
        "maker_share": float(maker_share),
        "maker_notional_share": float(maker_notional_share),
        "n_fills": len(fills_norm),
        "decision_mid": float(p_dec),
        "arrival_mid": float(p_arr),
        "end_mid": float(p_end),
        "avg_fill_price": None if avg_fill_price is None else float(avg_fill_price),
        "filled_notional_usd": float(filled_notional_usd),
        "decision_notional_usd": float(decision_notional_usd),
        "total_fees_usd": float(total_fees_usd),
        "decision_to_arrival_delay_bp": float(delay_bp),
        "arrival_slippage_bp": float(arrival_slippage_bp),
        "spread_cost_bp": float(spread_cost_bp),
        "impact_cost_bp": float(impact_cost_bp),
        "fee_rebate_bp": float(fee_rebate_bp),
        "opportunity_cost_unfilled_bp": float(opportunity_cost_unfilled_bp),
        "total_implementation_shortfall_bp": float(total_is_bp),
        "total_implementation_shortfall_usd": float(total_is_usd),
        "is_identity_residual_bp": float(identity_residual_bp),
        "markout_curve_bp": markout_curve_bp,
    }
    return _json_safe(report)


# ---------------------------------------------------------------------------
# 4. Multi-Algo Comparison Harness for APEX Terminal
# ---------------------------------------------------------------------------

def _lookup_markout_mids_for_fills(
    fills: Sequence[FillEvent],
    markout_tape: Sequence[BookFrame],
    horizons_s: Sequence[int],
) -> Dict[int, List[Optional[float]]]:
    """Resolve exact post-fill mid(t_fill + h) from a time-ordered tape via binary search."""
    valid_ts: List[int] = []
    valid_mids: List[float] = []
    for f in markout_tape:
        m = f.mid_price
        if m is not None:
            valid_ts.append(f.timestamp_ms)
            valid_mids.append(m)

    out: Dict[int, List[Optional[float]]] = {}
    for h in horizons_s:
        h_ms = int(round(float(h) * 1000.0))
        mids_for_h: List[Optional[float]] = []
        for fill in fills:
            target_ts = fill.timestamp_ms + h_ms
            pos = bisect_left(valid_ts, target_ts)
            if pos < len(valid_ts):
                mids_for_h.append(valid_mids[pos])
            else:
                mids_for_h.append(None)
        out[int(h)] = mids_for_h
    return out


def compare_execution_algos(
    frames: Sequence[BookFrame],
    side: str,
    total_qty: float,
    *,
    decision_mid: Optional[float] = None,
    post_trade_frames: Optional[Sequence[BookFrame]] = None,
    markout_horizons_s: Sequence[int] = DEFAULT_MARKOUT_HORIZONS_S,
    volume_profile: Optional[Sequence[float]] = None,
    participation_rate: float = 0.10,
    prior_interval_volume: float = 0.0,
    peg_offset_ticks: int = 0,
    queue_fill_prob: float = 0.55,
    fallback_ioc_last_slice: bool = True,
    display_qty: Optional[float] = None,
    extra_venue_frames: Optional[Mapping[str, Sequence[BookFrame]]] = None,
    max_slippage_bp: Optional[float] = None,
) -> Dict[str, Any]:
    """Run all 6 execution algorithms on an identical L2 tape and return a ranked TCA table.

    ``post_trade_frames`` (if provided) are used exclusively for post-trade markout
    evaluation in TCA and are never exposed to any execution algorithm.
    """
    _validate_frames(frames)
    side_norm, _ = _normalize_side(side)
    qty = _require_positive("total_qty", total_qty)

    valid_mids = [f.mid_price for f in frames if f.mid_price is not None]
    if not valid_mids:
        raise ValueError("frames must contain at least one valid two-sided non-crossed mid price")
    arrival_mid = float(valid_mids[0])
    end_mid = float(valid_mids[-1])
    dec_mid = arrival_mid if decision_mid is None else _require_positive("decision_mid", decision_mid)

    markout_tape: List[BookFrame] = list(frames)
    if post_trade_frames:
        _validate_frames(post_trade_frames, require_single_venue=False)
        if post_trade_frames[0].timestamp_ms < frames[-1].timestamp_ms:
            raise ValueError("post_trade_frames must start at or after frames[-1].timestamp_ms")
        markout_tape.extend(post_trade_frames)

    horizons = [int(h) for h in markout_horizons_s]

    if display_qty is None:
        raw_clip = qty / float(max(4, len(frames) // 2))
        eff_display = max(frames[0].lot_size, _round_down_step(raw_clip, frames[0].lot_size))
        min_qty_for_notional = _round_up_step(
            frames[0].min_notional_usd / arrival_mid, frames[0].lot_size
        )
        if qty >= min_qty_for_notional:
            eff_display = min(qty, max(eff_display, min_qty_for_notional))
    else:
        eff_display = _require_positive("display_qty", display_qty)

    primary_venue = frames[0].venue
    frames_by_venue: Dict[str, Sequence[BookFrame]] = {primary_venue: frames}
    if extra_venue_frames:
        for v_name, v_frames in extra_venue_frames.items():
            frames_by_venue[str(v_name)] = v_frames

    executions: Dict[str, ExecutionResult] = {
        "twap": simulate_twap(
            frames, side_norm, qty, max_slippage_bp=max_slippage_bp
        ),
        "vwap": simulate_vwap(
            frames,
            side_norm,
            qty,
            volume_profile=volume_profile,
            max_slippage_bp=max_slippage_bp,
            prior_interval_volume=prior_interval_volume if prior_interval_volume > 0.0 else None,
        ),
        "pov": simulate_pov(
            frames,
            side_norm,
            qty,
            participation_rate=participation_rate,
            prior_interval_volume=prior_interval_volume,
            max_slippage_bp=max_slippage_bp,
        ),
        "adaptive_maker": simulate_adaptive_maker(
            frames,
            side_norm,
            qty,
            peg_offset_ticks=peg_offset_ticks,
            queue_fill_prob=queue_fill_prob,
            fallback_ioc_last_slice=fallback_ioc_last_slice,
            max_slippage_bp=max_slippage_bp,
        ),
        "iceberg": simulate_iceberg(
            frames,
            side_norm,
            qty,
            display_qty=eff_display,
            max_slippage_bp=max_slippage_bp,
        ),
        "cross_venue_sor_twap": simulate_cross_venue_sor_twap(
            frames_by_venue,
            side_norm,
            qty,
            max_slippage_bp=max_slippage_bp,
        ),
    }

    reports_by_algo: Dict[str, Dict[str, Any]] = {}
    rows: List[Dict[str, Any]] = []
    for algo_name, exec_res in executions.items():
        future_mids = _lookup_markout_mids_for_fills(exec_res.fills, markout_tape, horizons)
        rep = tca_report(
            exec_res.fills,
            arrival_mid=arrival_mid,
            decision_mid=dec_mid,
            future_mids_by_horizon_s=future_mids,
            side=side_norm,
            target_qty=qty,
            end_mid=end_mid,
        )
        reports_by_algo[algo_name] = rep
        rows.append(
            {
                "algo": algo_name,
                "total_implementation_shortfall_bp": rep["total_implementation_shortfall_bp"],
                "total_implementation_shortfall_usd": rep["total_implementation_shortfall_usd"],
                "decision_to_arrival_delay_bp": rep["decision_to_arrival_delay_bp"],
                "arrival_slippage_bp": rep["arrival_slippage_bp"],
                "spread_cost_bp": rep["spread_cost_bp"],
                "impact_cost_bp": rep["impact_cost_bp"],
                "fee_rebate_bp": rep["fee_rebate_bp"],
                "opportunity_cost_unfilled_bp": rep["opportunity_cost_unfilled_bp"],
                "fill_rate": rep["fill_rate"],
                "filled_qty": rep["filled_qty"],
                "unfilled_qty": rep["unfilled_qty"],
                "maker_share": rep["maker_share"],
                "n_fills": rep["n_fills"],
                "n_rejections": len(exec_res.rejections),
                "avg_fill_price": rep["avg_fill_price"],
                "markout_curve_bp": rep["markout_curve_bp"],
            }
        )

    rows.sort(
        key=lambda row: (
            row["total_implementation_shortfall_bp"],
            -row["fill_rate"],
            row["algo"],
        )
    )
    ranked_table: List[Dict[str, Any]] = [
        {"rank": idx + 1, **row} for idx, row in enumerate(rows)
    ]

    output = {
        "schema_version": "1.0",
        "side": side_norm,
        "target_qty": float(qty),
        "primary_venue": primary_venue,
        "venues": sorted(frames_by_venue.keys()),
        "n_frames": len(frames),
        "decision_mid": float(dec_mid),
        "arrival_mid": float(arrival_mid),
        "end_mid": float(end_mid),
        "markout_horizons_s": horizons,
        "best_algo": ranked_table[0]["algo"],
        "ranked_table": ranked_table,
        "reports_by_algo": reports_by_algo,
        "executions_by_algo": {k: v.to_dict() for k, v in executions.items()},
    }
    return _json_safe(output)
