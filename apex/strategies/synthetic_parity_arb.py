"""Edge #5: Put-Call-Forward Parity (Conversion / Reversal / Box) & Multi-Hop Finite-Depth L2 Triangular Arbitrage Engine.

Why (docs/pending/STRAT_SYNTHETIC_PARITY_ARB.md; docs/GROUND_TRUTH.md §0, §1, §5, §6):
  - European options + matching-expiry quarterly futures satisfy exact model-free
    put-call-forward parity C(K, T) - P(K, T) == (F(T) - K) * exp(-r * T), and
    four-leg box spreads lock a deterministic terminal payoff (K2 - K1) implying a
    synthetic risk-free lend/borrow rate. Evaluating these on mid prices fabricates
    phantom alpha; real arbitrage exists only on executable bid/ask prices net of
    Deribit/CEX 12.5%-capped option fees, futures fees, timestamp skew, finite size,
    and locked-margin cost of capital.
  - Multi-hop spot triangular and cross-stablecoin cycles (e.g. USDC -> BTC -> ETH -> USDC,
    USDT -> SOL -> USDC -> USDT) operate on discrete concave L2 depth with tick/lot
    quantization, per-leg venue fees, and non-atomic leg-drop unwind risk. Optimizing
    starting notional via exact depth breakpoints + golden-section refinement while
    deducting reverse-L2 unwind risk avoids mid-price and atomic-fill illusions.
  - Causal stream simulation enforces monotonic clock ordering, strict quote freshness,
    and canonical quote-state fingerprinting so unchanged resting quotes are never
    double-counted and future frames never perturb past decisions.

Pure causal Python (stdlib + numpy only). ZERO I/O, ZERO network, ZERO signing/keys,
100% strict JSON-safe outputs (no NaN/Inf).
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

# ---------------------------------------------------------------------------
# Default venue / model constants (docs/pending/STRAT_SYNTHETIC_PARITY_ARB.md)
# Note: Deribit/OKX/Bybit/Binance options fee tiers are UNVERIFIED in
# apex/venue_profiles.py (order_path = "none") and must be confirmed live.
# ---------------------------------------------------------------------------
DEFAULT_OPTION_FEE_RATE: float = 0.0003          # 3.0 bps of underlying spot
DEFAULT_OPTION_PREMIUM_FEE_CAP: float = 0.125    # 12.5% of option execution premium
DEFAULT_FUTURE_TAKER_FEE_RATE: float = 0.0005    # 5.0 bps of futures notional
DEFAULT_FUTURE_MAKER_FEE_RATE: float = 0.0       # 0.0 bps Deribit futures maker
DEFAULT_MAX_SKEW_MS: int = 250
DEFAULT_MAX_QUOTE_AGE_MS: int = 1_000
DEFAULT_MARGIN_FRACTION: float = 0.15            # Conservative cross-margin fraction
DEFAULT_COST_OF_CAPITAL_APR: float = 0.06
DEFAULT_LEG_DROP_PROB: float = 0.02
DEFAULT_ADVERSE_UNWIND_BPS: float = 5.0

_EPS: float = 1e-12
_GOLDEN_INV_PHI: float = (math.sqrt(5.0) - 1.0) / 2.0


# ---------------------------------------------------------------------------
# Helpers: validation, tick/lot quantization, JSON safety
# ---------------------------------------------------------------------------
def _require_finite(val: float, name: str) -> float:
    f = float(val)
    if not math.isfinite(f):
        raise ValueError(f"{name} must be finite, got {val!r}")
    return f


def _require_nonneg(val: float, name: str) -> float:
    f = _require_finite(val, name)
    if f < 0.0:
        raise ValueError(f"{name} must be >= 0, got {val!r}")
    return f


def _require_pos(val: float, name: str) -> float:
    f = _require_finite(val, name)
    if f <= 0.0:
        raise ValueError(f"{name} must be > 0, got {val!r}")
    return f


def _normalize_option_type(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"option_type must be a string, got {raw!r}")
    key = raw.strip().lower()
    if key in ("c", "call"):
        return "call"
    if key in ("p", "put"):
        return "put"
    raise ValueError(f"option_type must be 'call'/'C' or 'put'/'P', got {raw!r}")


def _normalize_side(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"side must be a string, got {raw!r}")
    key = raw.strip().lower()
    if key in ("buy", "b", "ask", "asks"):
        return "buy"
    if key in ("sell", "s", "bid", "bids"):
        return "sell"
    raise ValueError(f"side must be 'buy' or 'sell', got {raw!r}")


def _quantize_price(px: float, tick_size: float, side: str) -> float:
    """Conservatively quantize execution price to venue tick size.

    - Buying on asks rounds UP to the next valid tick (never cheaper than resting ask).
    - Selling on bids rounds DOWN to the previous valid tick (never richer than resting bid).
    """
    if tick_size <= 0.0:
        return float(px)
    units = px / tick_size
    if side == "buy":
        q_units = math.ceil(units - 1e-12)
    else:
        q_units = math.floor(units + 1e-12)
    return float(max(tick_size, q_units * tick_size))


def _quantize_lot_down(qty: float, lot_size: float) -> float:
    """Truncate base quantity down to an integer multiple of venue lot_size."""
    if lot_size <= 0.0:
        return float(max(0.0, qty))
    if qty <= 0.0:
        return 0.0
    steps = math.floor(qty / lot_size + 1e-12)
    return float(max(0.0, steps * lot_size))


def _safe_float(val: Optional[float]) -> Optional[float]:
    if val is None:
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _round_fp(val: float, digits: int = 10) -> float:
    f = float(val)
    if not math.isfinite(f):
        return 0.0
    return round(f, digits)


# ---------------------------------------------------------------------------
# Core Data Models
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OptionQuote:
    """Executable top-of-book European option quote.

    Prices (`bid`, `ask`, `strike`, `spot_px`) are denominated in USD per 1 unit of underlying.
    `bid_size` and `ask_size` are executable contract counts at the top of book.
    """

    option_type: str
    strike: float
    expiry_years: float
    bid: float
    ask: float
    bid_size: float = 1.0
    ask_size: float = 1.0
    timestamp_ms: int = 0
    spot_px: Optional[float] = None
    venue: str = "deribit"
    symbol: str = ""
    underlying: str = "BTC"
    fee_rate: float = DEFAULT_OPTION_FEE_RATE
    max_premium_cap: float = DEFAULT_OPTION_PREMIUM_FEE_CAP
    contract_multiplier: float = 1.0
    tick_size: float = 0.0
    lot_size: float = 0.0

    def __post_init__(self) -> None:
        norm_type = _normalize_option_type(self.option_type)
        object.__setattr__(self, "option_type", norm_type)
        _require_pos(self.strike, "OptionQuote.strike")
        _require_nonneg(self.expiry_years, "OptionQuote.expiry_years")
        _require_finite(self.bid, "OptionQuote.bid")
        _require_finite(self.ask, "OptionQuote.ask")
        _require_nonneg(self.bid_size, "OptionQuote.bid_size")
        _require_nonneg(self.ask_size, "OptionQuote.ask_size")
        if self.spot_px is not None:
            _require_pos(self.spot_px, "OptionQuote.spot_px")
        _require_nonneg(self.fee_rate, "OptionQuote.fee_rate")
        _require_nonneg(self.max_premium_cap, "OptionQuote.max_premium_cap")
        _require_pos(self.contract_multiplier, "OptionQuote.contract_multiplier")
        _require_nonneg(self.tick_size, "OptionQuote.tick_size")
        _require_nonneg(self.lot_size, "OptionQuote.lot_size")
        object.__setattr__(self, "timestamp_ms", int(self.timestamp_ms))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "option_type": self.option_type,
            "strike": float(self.strike),
            "expiry_years": float(self.expiry_years),
            "bid": float(self.bid),
            "ask": float(self.ask),
            "bid_size": float(self.bid_size),
            "ask_size": float(self.ask_size),
            "timestamp_ms": int(self.timestamp_ms),
            "spot_px": _safe_float(self.spot_px),
            "venue": str(self.venue),
            "symbol": str(self.symbol),
            "underlying": str(self.underlying),
            "fee_rate": float(self.fee_rate),
            "max_premium_cap": float(self.max_premium_cap),
            "contract_multiplier": float(self.contract_multiplier),
            "tick_size": float(self.tick_size),
            "lot_size": float(self.lot_size),
        }


@dataclass(frozen=True)
class FutureQuote:
    """Executable top-of-book matching-expiry quarterly future quote."""

    expiry_years: float
    bid: float
    ask: float
    bid_size: float = 1.0
    ask_size: float = 1.0
    timestamp_ms: int = 0
    spot_px: Optional[float] = None
    venue: str = "deribit"
    symbol: str = ""
    underlying: str = "BTC"
    taker_fee_rate: float = DEFAULT_FUTURE_TAKER_FEE_RATE
    maker_fee_rate: float = DEFAULT_FUTURE_MAKER_FEE_RATE
    is_maker: bool = False
    contract_multiplier: float = 1.0
    tick_size: float = 0.0
    lot_size: float = 0.0

    def __post_init__(self) -> None:
        _require_nonneg(self.expiry_years, "FutureQuote.expiry_years")
        _require_finite(self.bid, "FutureQuote.bid")
        _require_finite(self.ask, "FutureQuote.ask")
        _require_nonneg(self.bid_size, "FutureQuote.bid_size")
        _require_nonneg(self.ask_size, "FutureQuote.ask_size")
        if self.spot_px is not None:
            _require_pos(self.spot_px, "FutureQuote.spot_px")
        _require_nonneg(self.taker_fee_rate, "FutureQuote.taker_fee_rate")
        _require_nonneg(self.maker_fee_rate, "FutureQuote.maker_fee_rate")
        _require_pos(self.contract_multiplier, "FutureQuote.contract_multiplier")
        _require_nonneg(self.tick_size, "FutureQuote.tick_size")
        _require_nonneg(self.lot_size, "FutureQuote.lot_size")
        object.__setattr__(self, "timestamp_ms", int(self.timestamp_ms))

    @property
    def active_fee_rate(self) -> float:
        return float(self.maker_fee_rate if self.is_maker else self.taker_fee_rate)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "expiry_years": float(self.expiry_years),
            "bid": float(self.bid),
            "ask": float(self.ask),
            "bid_size": float(self.bid_size),
            "ask_size": float(self.ask_size),
            "timestamp_ms": int(self.timestamp_ms),
            "spot_px": _safe_float(self.spot_px),
            "venue": str(self.venue),
            "symbol": str(self.symbol),
            "underlying": str(self.underlying),
            "taker_fee_rate": float(self.taker_fee_rate),
            "maker_fee_rate": float(self.maker_fee_rate),
            "is_maker": bool(self.is_maker),
            "contract_multiplier": float(self.contract_multiplier),
            "tick_size": float(self.tick_size),
            "lot_size": float(self.lot_size),
        }


@dataclass(frozen=True)
class L2BookLeg:
    """Directed L2 orderbook hop in a closed currency cycle.

    - `side == "buy"`: spends `in_asset` (quote) across `asks` to acquire `out_asset` (base).
    - `side == "sell"`: sells `in_asset` (base) into `bids` to acquire `out_asset` (quote).
    - Every level `(px, sz)` has `px` in quote per 1 base and `sz` in base units.
    """

    symbol: str
    in_asset: str
    out_asset: str
    side: str
    bids: Tuple[Tuple[float, float], ...]
    asks: Tuple[Tuple[float, float], ...]
    timestamp_ms: int = 0
    venue: str = "binance"
    tick_size: float = 0.0
    lot_size: float = 0.0
    min_notional: float = 0.0

    def __post_init__(self) -> None:
        object.__setattr__(self, "side", _normalize_side(self.side))
        object.__setattr__(self, "in_asset", str(self.in_asset).strip().upper())
        object.__setattr__(self, "out_asset", str(self.out_asset).strip().upper())
        object.__setattr__(self, "timestamp_ms", int(self.timestamp_ms))
        _require_nonneg(self.tick_size, "L2BookLeg.tick_size")
        _require_nonneg(self.lot_size, "L2BookLeg.lot_size")
        _require_nonneg(self.min_notional, "L2BookLeg.min_notional")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "symbol": str(self.symbol),
            "in_asset": self.in_asset,
            "out_asset": self.out_asset,
            "side": self.side,
            "bids": [[float(p), float(s)] for p, s in self.bids],
            "asks": [[float(p), float(s)] for p, s in self.asks],
            "timestamp_ms": int(self.timestamp_ms),
            "venue": str(self.venue),
            "tick_size": float(self.tick_size),
            "lot_size": float(self.lot_size),
            "min_notional": float(self.min_notional),
        }


OptionQuoteLike = Union[OptionQuote, Mapping[str, Any]]
FutureQuoteLike = Union[FutureQuote, Mapping[str, Any]]
L2BookLegLike = Union[L2BookLeg, Mapping[str, Any]]


def _coerce_option_quote(q: OptionQuoteLike) -> OptionQuote:
    if isinstance(q, OptionQuote):
        return q
    if isinstance(q, Mapping):
        return OptionQuote(**dict(q))
    raise TypeError(f"Expected OptionQuote or mapping, got {type(q).__name__}")


def _coerce_future_quote(q: FutureQuoteLike) -> FutureQuote:
    if isinstance(q, FutureQuote):
        return q
    if isinstance(q, Mapping):
        return FutureQuote(**dict(q))
    raise TypeError(f"Expected FutureQuote or mapping, got {type(q).__name__}")


def _coerce_l2_leg(raw: L2BookLegLike) -> L2BookLeg:
    if isinstance(raw, L2BookLeg):
        return raw
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected L2BookLeg or mapping, got {type(raw).__name__}")
    bids_raw = raw.get("bids", ())
    asks_raw = raw.get("asks", ())
    bids = tuple((float(lv[0]), float(lv[1])) for lv in bids_raw)
    asks = tuple((float(lv[0]), float(lv[1])) for lv in asks_raw)
    return L2BookLeg(
        symbol=str(raw.get("symbol", "")),
        in_asset=str(raw["in_asset"]),
        out_asset=str(raw["out_asset"]),
        side=str(raw["side"]),
        bids=bids,
        asks=asks,
        timestamp_ms=int(raw.get("timestamp_ms", 0)),
        venue=str(raw.get("venue", "binance")),
        tick_size=float(raw.get("tick_size", 0.0)),
        lot_size=float(raw.get("lot_size", 0.0)),
        min_notional=float(raw.get("min_notional", 0.0)),
    )


# ---------------------------------------------------------------------------
# 1. Option Fee Cap (Deribit / CEX formula)
# ---------------------------------------------------------------------------
def option_fee_usd(
    spot_px: float,
    option_px: float,
    fee_rate: float = DEFAULT_OPTION_FEE_RATE,
    max_premium_cap: float = DEFAULT_OPTION_PREMIUM_FEE_CAP,
) -> float:
    """Exact Deribit / CEX capped option fee per 1 unit of underlying in USD.

    Formula:
        fee_usd = min(fee_rate * spot_px, max_premium_cap * option_px)

    Default parameters reflect Deribit's base schedule (0.03% of underlying spot,
    capped at 12.5% of option execution premium). Both `spot_px` and `option_px`
    are denominated in USD per 1 unit of underlying.
    """
    s = _require_pos(spot_px, "spot_px")
    p = _require_nonneg(option_px, "option_px")
    r = _require_nonneg(fee_rate, "fee_rate")
    cap = _require_nonneg(max_premium_cap, "max_premium_cap")
    return float(min(r * s, cap * p))


# ---------------------------------------------------------------------------
# 2. Put-Call-Forward Parity Arbitrage (Conversion & Reversal)
# ---------------------------------------------------------------------------
def _resolve_spot_reference(
    quotes: Sequence[Union[OptionQuote, FutureQuote]],
    fallback_forward: Optional[float] = None,
    discount: float = 1.0,
) -> float:
    for q in quotes:
        if q.spot_px is not None and math.isfinite(q.spot_px) and q.spot_px > 0.0:
            return float(q.spot_px)
    if fallback_forward is not None and math.isfinite(fallback_forward) and fallback_forward > 0.0:
        return float(fallback_forward * discount)
    raise ValueError("Unable to resolve positive spot_px reference from quotes")


def detect_put_call_forward_arb(
    call_quote: OptionQuoteLike,
    put_quote: OptionQuoteLike,
    future_quote: FutureQuoteLike,
    rate: float = 0.0,
    size_contracts: float = 1.0,
    max_skew_ms: int = DEFAULT_MAX_SKEW_MS,
    *,
    margin_fraction: float = DEFAULT_MARGIN_FRACTION,
    min_profit_usd: float = 0.0,
    min_net_bps: float = 0.0,
    now_ms: Optional[int] = None,
    max_age_ms: Optional[int] = None,
    cost_multiplier: float = 1.0,
) -> Dict[str, Any]:
    """Detect Put-Call-Forward parity arbitrage strictly on executable bid/ask quotes.

    Evaluates BOTH structural directions against exact European no-arbitrage parity
    `C(K, T) - P(K, T) == (F(T) - K) * exp(-r * T)`:
      - Conversion: Short Call @ call.bid + Long Put @ put.ask + Long Future @ future.ask
      - Reversal:   Long Call @ call.ask + Short Put @ put.bid + Short Future @ future.bid

    Enforces:
      - Exact strike, expiry, underlying, and option-type matching.
      - Executable bid/ask execution only (NEVER mid fills) with optional tick quantization.
      - Deribit 12.5% option premium fee cap on each option leg + futures taker/maker fee.
      - Cross-leg timestamp skew check (`<= max_skew_ms`) and optional causality/age check.
      - Finite top-of-book size availability across all 3 legs.
      - Conservative locked-margin requirement and annualized ROE calculation.

    Returns a 100% strict JSON-safe dict.
    """
    call = _coerce_option_quote(call_quote)
    put = _coerce_option_quote(put_quote)
    fut = _coerce_future_quote(future_quote)

    r = _require_finite(rate, "rate")
    sz = _require_pos(size_contracts, "size_contracts")
    max_skew = int(_require_nonneg(max_skew_ms, "max_skew_ms"))
    m_frac = _require_pos(margin_fraction, "margin_fraction")
    min_prof = _require_nonneg(min_profit_usd, "min_profit_usd")
    min_bps = _require_nonneg(min_net_bps, "min_net_bps")
    cost_mult = _require_nonneg(cost_multiplier, "cost_multiplier")

    timestamps = (call.timestamp_ms, put.timestamp_ms, fut.timestamp_ms)
    skew_ms = int(max(timestamps) - min(timestamps))
    quote_age_ms = int(now_ms - min(timestamps)) if now_ms is not None else None

    # --- Structural & clock validation ---
    structural_reject: Optional[str] = None
    if call.option_type != "call" or put.option_type != "put":
        structural_reject = "invalid_option_types"
    elif (
        call.underlying
        and put.underlying
        and fut.underlying
        and not (call.underlying.upper() == put.underlying.upper() == fut.underlying.upper())
    ):
        structural_reject = "underlying_mismatch"
    elif abs(call.strike - put.strike) > 1e-9 * max(1.0, call.strike):
        structural_reject = "strike_mismatch"
    elif (
        call.expiry_years <= 0.0
        or abs(call.expiry_years - put.expiry_years) > 1e-6
        or abs(call.expiry_years - fut.expiry_years) > 1e-6
    ):
        structural_reject = "expiry_mismatch"
    elif (
        call.bid < 0.0
        or call.ask <= 0.0
        or call.bid > call.ask
        or put.bid < 0.0
        or put.ask <= 0.0
        or put.bid > put.ask
        or fut.bid <= 0.0
        or fut.ask <= 0.0
        or fut.bid > fut.ask
    ):
        structural_reject = "invalid_or_crossed_quote"
    elif now_ms is not None and max(timestamps) > int(now_ms):
        structural_reject = "future_quote"
    elif now_ms is not None and max_age_ms is not None and (int(now_ms) - min(timestamps)) > int(max_age_ms):
        structural_reject = "stale_quote"
    elif skew_ms > max_skew:
        structural_reject = "timestamp_skew_exceeded"

    T = float(call.expiry_years)
    K = float(call.strike)
    discount = math.exp(-r * T) if T > 0.0 else 1.0

    # Conservative tick-quantized executable leg prices (never better than resting quote)
    c_bid = _quantize_price(call.bid, call.tick_size, "sell") if call.bid > 0.0 else 0.0
    c_ask = _quantize_price(call.ask, call.tick_size, "buy") if call.ask > 0.0 else 0.0
    p_bid = _quantize_price(put.bid, put.tick_size, "sell") if put.bid > 0.0 else 0.0
    p_ask = _quantize_price(put.ask, put.tick_size, "buy") if put.ask > 0.0 else 0.0
    f_bid = _quantize_price(fut.bid, fut.tick_size, "sell") if fut.bid > 0.0 else 0.0
    f_ask = _quantize_price(fut.ask, fut.tick_size, "buy") if fut.ask > 0.0 else 0.0

    if structural_reject is not None:
        return {
            "mechanism": "put_call_forward_parity",
            "direction": "none",
            "best_candidate": "none",
            "executable": False,
            "reject_reason": structural_reject,
            "net_profit_usd": 0.0,
            "raw_net_profit_usd": 0.0,
            "gross_profit_usd": 0.0,
            "total_fee_usd": 0.0,
            "net_bps": 0.0,
            "required_margin_usd": 0.0,
            "roe_period": 0.0,
            "annualized_roe": 0.0,
            "size_contracts": float(sz),
            "underlying_qty": float(sz * call.contract_multiplier),
            "strike": K,
            "expiry_years": T,
            "rate": r,
            "discount_factor": float(discount),
            "skew_ms": skew_ms,
            "quote_age_ms": quote_age_ms,
            "conversion": None,
            "reversal": None,
        }

    fut_mid = 0.5 * (f_bid + f_ask)
    spot_ref = _resolve_spot_reference((call, put, fut), fallback_forward=fut_mid, discount=discount)
    req_qty = float(sz * call.contract_multiplier)
    fut_fee_rate = fut.active_fee_rate

    def _eval_side(side_name: str) -> Dict[str, Any]:
        if side_name == "conversion":
            # Short Call @ c_bid, Long Put @ p_ask, Long Future @ f_ask
            avail_qty = min(
                call.bid_size * call.contract_multiplier,
                put.ask_size * put.contract_multiplier,
                fut.ask_size * fut.contract_multiplier,
            )
            side_reject: Optional[str] = None
            if c_bid <= 0.0:
                side_reject = "no_call_bid"
            elif avail_qty + _EPS < req_qty:
                side_reject = "insufficient_depth"

            upfront_cf_unit = c_bid - p_ask
            expiry_payoff_unit = K - f_ask
            gross_unit = upfront_cf_unit + expiry_payoff_unit * discount

            call_fee_u = option_fee_usd(spot_ref, c_bid, call.fee_rate, call.max_premium_cap) * cost_mult
            put_fee_u = option_fee_usd(spot_ref, p_ask, put.fee_rate, put.max_premium_cap) * cost_mult
            fut_fee_u = f_ask * fut_fee_rate * cost_mult
            f_exec = f_ask
            legs_exec = {
                "call_action": "sell",
                "call_px": c_bid,
                "put_action": "buy",
                "put_px": p_ask,
                "future_action": "buy",
                "future_px": f_ask,
            }
        else:
            # Reversal: Long Call @ c_ask, Short Put @ p_bid, Short Future @ f_bid
            avail_qty = min(
                call.ask_size * call.contract_multiplier,
                put.bid_size * put.contract_multiplier,
                fut.bid_size * fut.contract_multiplier,
            )
            side_reject = None
            if p_bid <= 0.0:
                side_reject = "no_put_bid"
            elif avail_qty + _EPS < req_qty:
                side_reject = "insufficient_depth"

            upfront_cf_unit = p_bid - c_ask
            expiry_payoff_unit = f_bid - K
            gross_unit = expiry_payoff_unit * discount + upfront_cf_unit

            call_fee_u = option_fee_usd(spot_ref, c_ask, call.fee_rate, call.max_premium_cap) * cost_mult
            put_fee_u = option_fee_usd(spot_ref, p_bid, put.fee_rate, put.max_premium_cap) * cost_mult
            fut_fee_u = f_bid * fut_fee_rate * cost_mult
            f_exec = f_bid
            legs_exec = {
                "call_action": "buy",
                "call_px": c_ask,
                "put_action": "sell",
                "put_px": p_bid,
                "future_action": "sell",
                "future_px": f_bid,
            }

        total_fee_u = call_fee_u + put_fee_u + fut_fee_u
        net_unit = gross_unit - total_fee_u

        gross_usd = float(req_qty * gross_unit)
        call_fee_usd = float(req_qty * call_fee_u)
        put_fee_usd = float(req_qty * put_fee_u)
        fut_fee_usd = float(req_qty * fut_fee_u)
        total_fee_usd = float(req_qty * total_fee_u)
        net_usd = float(req_qty * net_unit)
        notional_usd = float(req_qty * f_exec)
        net_bps = float(10_000.0 * net_usd / notional_usd) if notional_usd > 0.0 else 0.0
        gross_bps = float(10_000.0 * gross_usd / notional_usd) if notional_usd > 0.0 else 0.0

        req_margin_usd = float(
            req_qty * (m_frac * f_exec + max(0.0, -upfront_cf_unit) + total_fee_u)
        )
        roe_period = float(net_usd / req_margin_usd) if req_margin_usd > 0.0 else 0.0
        ann_roe = float(roe_period / T) if (req_margin_usd > 0.0 and T > 0.0) else 0.0

        fp_tol = 1e-9 * max(1.0, notional_usd)
        if side_reject is None:
            if net_usd <= min_prof + fp_tol:
                side_reject = "unprofitable_after_costs"
            elif net_bps < min_bps - 1e-9:
                side_reject = "below_min_net_bps"

        return {
            "direction": side_name,
            "executable": side_reject is None,
            "reject_reason": side_reject,
            "available_qty": float(avail_qty),
            "requested_qty": float(req_qty),
            "notional_usd": notional_usd,
            "upfront_option_cf_usd": float(req_qty * upfront_cf_unit),
            "expiry_payoff_usd": float(req_qty * expiry_payoff_unit),
            "gross_profit_usd": gross_usd,
            "gross_bps": gross_bps,
            "call_fee_usd": call_fee_usd,
            "put_fee_usd": put_fee_usd,
            "future_fee_usd": fut_fee_usd,
            "total_fee_usd": total_fee_usd,
            "net_profit_usd": net_usd,
            "net_bps": net_bps,
            "required_margin_usd": req_margin_usd,
            "roe_period": roe_period,
            "annualized_roe": ann_roe,
            "legs": legs_exec,
        }

    conv = _eval_side("conversion")
    rev = _eval_side("reversal")

    # Deterministic winner: executable beats non-executable, higher net_profit_usd wins, conversion on tie
    def _rank(side_dict: Dict[str, Any]) -> Tuple[int, float, int]:
        return (
            1 if side_dict["executable"] else 0,
            float(side_dict["net_profit_usd"]),
            1 if side_dict["direction"] == "conversion" else 0,
        )

    winner = max((conv, rev), key=_rank)
    is_exec = bool(winner["executable"])

    return {
        "mechanism": "put_call_forward_parity",
        "direction": winner["direction"] if is_exec else "none",
        "best_candidate": winner["direction"],
        "executable": is_exec,
        "reject_reason": None if is_exec else winner["reject_reason"],
        "net_profit_usd": float(winner["net_profit_usd"]) if is_exec else 0.0,
        "raw_net_profit_usd": float(winner["net_profit_usd"]),
        "gross_profit_usd": float(winner["gross_profit_usd"]),
        "total_fee_usd": float(winner["total_fee_usd"]),
        "net_bps": float(winner["net_bps"]) if is_exec else 0.0,
        "raw_net_bps": float(winner["net_bps"]),
        "required_margin_usd": float(winner["required_margin_usd"]),
        "roe_period": float(winner["roe_period"]) if is_exec else 0.0,
        "annualized_roe": float(winner["annualized_roe"]) if is_exec else 0.0,
        "size_contracts": float(sz),
        "underlying_qty": float(req_qty),
        "strike": K,
        "expiry_years": T,
        "rate": r,
        "discount_factor": float(discount),
        "spot_ref_usd": float(spot_ref),
        "skew_ms": skew_ms,
        "quote_age_ms": quote_age_ms,
        "conversion": conv,
        "reversal": rev,
    }


# ---------------------------------------------------------------------------
# 3. Box Spread Arbitrage (Synthetic Lending / Borrowing vs Cost of Capital)
# ---------------------------------------------------------------------------
def detect_box_spread_arb(
    call_k1: OptionQuoteLike,
    put_k1: OptionQuoteLike,
    call_k2: OptionQuoteLike,
    put_k2: OptionQuoteLike,
    tte_years: float,
    cost_of_capital_apr: float = DEFAULT_COST_OF_CAPITAL_APR,
    *,
    size_contracts: float = 1.0,
    max_skew_ms: int = DEFAULT_MAX_SKEW_MS,
    spot_px: Optional[float] = None,
    min_profit_usd: float = 0.0,
    now_ms: Optional[int] = None,
    max_age_ms: Optional[int] = None,
    cost_multiplier: float = 1.0,
) -> Dict[str, Any]:
    """Detect European Box Spread financing arbitrage across strikes K1 < K2.

    Evaluates BOTH:
      - Long Box  (+Call K1 - Put K1 - Call K2 + Put K2): synthetic lending; pays
        deterministic (K2 - K1) at expiry. Profitable iff implied lend rate > cost_of_capital_apr.
      - Short Box (-Call K1 + Put K1 + Call K2 - Put K2): synthetic borrowing; owes
        deterministic (K2 - K1) at expiry. Profitable iff implied borrow rate < cost_of_capital_apr.

    Strictly uses executable bid/ask prices across all 4 legs, applies Deribit 12.5%
    premium fee cap to every option leg, and checks 4-leg timestamp skew & depth.
    Returns a 100% strict JSON-safe dict.
    """
    c1 = _coerce_option_quote(call_k1)
    p1 = _coerce_option_quote(put_k1)
    c2 = _coerce_option_quote(call_k2)
    p2 = _coerce_option_quote(put_k2)

    T = _require_pos(tte_years, "tte_years")
    r_cap = _require_finite(cost_of_capital_apr, "cost_of_capital_apr")
    sz = _require_pos(size_contracts, "size_contracts")
    max_skew = int(_require_nonneg(max_skew_ms, "max_skew_ms"))
    min_prof = _require_nonneg(min_profit_usd, "min_profit_usd")
    cost_mult = _require_nonneg(cost_multiplier, "cost_multiplier")
    if spot_px is not None:
        _require_pos(spot_px, "spot_px")

    all_quotes = (c1, p1, c2, p2)
    timestamps = tuple(q.timestamp_ms for q in all_quotes)
    skew_ms = int(max(timestamps) - min(timestamps))
    quote_age_ms = int(now_ms - min(timestamps)) if now_ms is not None else None

    K1 = float(c1.strike)
    K2 = float(c2.strike)
    box_width = K2 - K1
    discount_cap = math.exp(-r_cap * T)
    pv_payoff_unit = box_width * discount_cap

    # --- Structural & clock checks ---
    structural_reject: Optional[str] = None
    if (
        c1.option_type != "call"
        or p1.option_type != "put"
        or c2.option_type != "call"
        or p2.option_type != "put"
    ):
        structural_reject = "invalid_option_types"
    elif abs(c1.strike - p1.strike) > 1e-9 * max(1.0, K1) or abs(c2.strike - p2.strike) > 1e-9 * max(1.0, K2):
        structural_reject = "strike_pair_mismatch"
    elif K2 <= K1:
        structural_reject = "invalid_strike_order"
    elif (
        len({q.underlying.upper() for q in all_quotes if q.underlying}) > 1
    ):
        structural_reject = "underlying_mismatch"
    elif any(q.expiry_years > 0.0 and abs(q.expiry_years - T) > 1e-4 for q in all_quotes):
        structural_reject = "expiry_mismatch"
    elif any(q.bid < 0.0 or q.ask <= 0.0 or q.bid > q.ask for q in all_quotes):
        structural_reject = "invalid_or_crossed_quote"
    elif now_ms is not None and max(timestamps) > int(now_ms):
        structural_reject = "future_quote"
    elif now_ms is not None and max_age_ms is not None and (int(now_ms) - min(timestamps)) > int(max_age_ms):
        structural_reject = "stale_quote"
    elif skew_ms > max_skew:
        structural_reject = "timestamp_skew_exceeded"

    if structural_reject is not None:
        return {
            "mechanism": "box_spread",
            "direction": "none",
            "best_candidate": "none",
            "executable": False,
            "reject_reason": structural_reject,
            "net_arb_usd": 0.0,
            "raw_net_arb_usd": 0.0,
            "implied_rate_apr": None,
            "gross_implied_rate_apr": None,
            "rate_edge_apr": 0.0,
            "cost_of_capital_apr": float(r_cap),
            "box_width_usd": float(box_width),
            "pv_payoff_usd": float(sz * c1.contract_multiplier * pv_payoff_unit),
            "total_fee_usd": 0.0,
            "k1": K1,
            "k2": K2,
            "tte_years": T,
            "size_contracts": float(sz),
            "skew_ms": skew_ms,
            "quote_age_ms": quote_age_ms,
            "long_box": None,
            "short_box": None,
        }

    # Resolve spot reference (for option fee cap): explicit spot_px -> quote spot_px -> strike midpoint
    if spot_px is not None:
        spot_ref = float(spot_px)
    else:
        found = next((q.spot_px for q in all_quotes if q.spot_px is not None and q.spot_px > 0.0), None)
        spot_ref = float(found) if found is not None else 0.5 * (K1 + K2)

    req_qty = float(sz * c1.contract_multiplier)

    c1_bid = _quantize_price(c1.bid, c1.tick_size, "sell") if c1.bid > 0.0 else 0.0
    c1_ask = _quantize_price(c1.ask, c1.tick_size, "buy")
    p1_bid = _quantize_price(p1.bid, p1.tick_size, "sell") if p1.bid > 0.0 else 0.0
    p1_ask = _quantize_price(p1.ask, p1.tick_size, "buy")
    c2_bid = _quantize_price(c2.bid, c2.tick_size, "sell") if c2.bid > 0.0 else 0.0
    c2_ask = _quantize_price(c2.ask, c2.tick_size, "buy")
    p2_bid = _quantize_price(p2.bid, p2.tick_size, "sell") if p2.bid > 0.0 else 0.0
    p2_ask = _quantize_price(p2.ask, p2.tick_size, "buy")

    def _implied_rates(capital_unit: float) -> Tuple[Optional[float], Optional[float]]:
        if capital_unit <= 0.0 or box_width <= 0.0:
            return None, None
        cont = math.log(box_width / capital_unit) / T
        simple = (box_width / capital_unit - 1.0) / T
        return _safe_float(cont), _safe_float(simple)

    # --- Long Box: +C(K1)@ask - P(K1)@bid - C(K2)@bid + P(K2)@ask ---
    long_avail = min(
        c1.ask_size * c1.contract_multiplier,
        p1.bid_size * p1.contract_multiplier,
        c2.bid_size * c2.contract_multiplier,
        p2.ask_size * p2.contract_multiplier,
    )
    long_reject: Optional[str] = None
    if p1_bid <= 0.0 or c2_bid <= 0.0:
        long_reject = "no_sold_leg_bid"
    elif long_avail + _EPS < req_qty:
        long_reject = "insufficient_depth"

    long_gross_cost_u = (c1_ask - p1_bid) - (c2_bid - p2_ask)
    long_fees_u = (
        option_fee_usd(spot_ref, c1_ask, c1.fee_rate, c1.max_premium_cap)
        + option_fee_usd(spot_ref, p1_bid, p1.fee_rate, p1.max_premium_cap)
        + option_fee_usd(spot_ref, c2_bid, c2.fee_rate, c2.max_premium_cap)
        + option_fee_usd(spot_ref, p2_ask, p2.fee_rate, p2.max_premium_cap)
    ) * cost_mult
    long_all_in_cost_u = long_gross_cost_u + long_fees_u
    long_net_u = pv_payoff_unit - long_all_in_cost_u
    long_gross_u = pv_payoff_unit - long_gross_cost_u
    long_gross_r, long_gross_simple = _implied_rates(long_gross_cost_u)
    long_net_r, long_net_simple = _implied_rates(long_all_in_cost_u)
    long_net_usd = float(req_qty * long_net_u)
    long_fee_usd = float(req_qty * long_fees_u)
    box_fp_tol = 1e-9 * max(1.0, req_qty * max(box_width, K2))
    if long_reject is None and long_net_usd <= min_prof + box_fp_tol:
        long_reject = "implied_rate_below_cost_of_capital"

    long_box = {
        "direction": "long_box",
        "role": "synthetic_lend",
        "executable": long_reject is None,
        "reject_reason": long_reject,
        "available_qty": float(long_avail),
        "gross_cost_usd": float(req_qty * long_gross_cost_u),
        "total_fee_usd": long_fee_usd,
        "all_in_cost_usd": float(req_qty * long_all_in_cost_u),
        "terminal_payoff_usd": float(req_qty * box_width),
        "pv_payoff_usd": float(req_qty * pv_payoff_unit),
        "gross_arb_usd": float(req_qty * long_gross_u),
        "net_arb_usd": long_net_usd,
        "gross_implied_rate_apr": long_gross_r,
        "gross_implied_simple_apr": long_gross_simple,
        "implied_rate_apr": long_net_r,
        "implied_simple_apr": long_net_simple,
        "rate_edge_apr": _safe_float(long_net_r - r_cap) if long_net_r is not None else None,
        "net_bps": float(10_000.0 * long_net_usd / (req_qty * box_width)),
    }

    # --- Short Box: -C(K1)@bid + P(K1)@ask + C(K2)@ask - P(K2)@bid ---
    short_avail = min(
        c1.bid_size * c1.contract_multiplier,
        p1.ask_size * p1.contract_multiplier,
        c2.ask_size * c2.contract_multiplier,
        p2.bid_size * p2.contract_multiplier,
    )
    short_reject: Optional[str] = None
    if c1_bid <= 0.0 or p2_bid <= 0.0:
        short_reject = "no_sold_leg_bid"
    elif short_avail + _EPS < req_qty:
        short_reject = "insufficient_depth"

    short_gross_proc_u = (c1_bid - p1_ask) - (c2_ask - p2_bid)
    short_fees_u = (
        option_fee_usd(spot_ref, c1_bid, c1.fee_rate, c1.max_premium_cap)
        + option_fee_usd(spot_ref, p1_ask, p1.fee_rate, p1.max_premium_cap)
        + option_fee_usd(spot_ref, c2_ask, c2.fee_rate, c2.max_premium_cap)
        + option_fee_usd(spot_ref, p2_bid, p2.fee_rate, p2.max_premium_cap)
    ) * cost_mult
    short_net_proc_u = short_gross_proc_u - short_fees_u
    short_net_u = short_net_proc_u - pv_payoff_unit
    short_gross_u = short_gross_proc_u - pv_payoff_unit
    short_gross_r, short_gross_simple = _implied_rates(short_gross_proc_u)
    short_net_r, short_net_simple = _implied_rates(short_net_proc_u)
    short_net_usd = float(req_qty * short_net_u)
    short_fee_usd = float(req_qty * short_fees_u)
    if short_reject is None and short_net_usd <= min_prof + box_fp_tol:
        short_reject = "implied_rate_above_cost_of_capital"

    short_box = {
        "direction": "short_box",
        "role": "synthetic_borrow",
        "executable": short_reject is None,
        "reject_reason": short_reject,
        "available_qty": float(short_avail),
        "gross_proceeds_usd": float(req_qty * short_gross_proc_u),
        "total_fee_usd": short_fee_usd,
        "net_proceeds_usd": float(req_qty * short_net_proc_u),
        "terminal_obligation_usd": float(req_qty * box_width),
        "pv_obligation_usd": float(req_qty * pv_payoff_unit),
        "gross_arb_usd": float(req_qty * short_gross_u),
        "net_arb_usd": short_net_usd,
        "gross_implied_rate_apr": short_gross_r,
        "gross_implied_simple_apr": short_gross_simple,
        "implied_rate_apr": short_net_r,
        "implied_simple_apr": short_net_simple,
        "rate_edge_apr": _safe_float(r_cap - short_net_r) if short_net_r is not None else None,
        "net_bps": float(10_000.0 * short_net_usd / (req_qty * box_width)),
    }

    def _rank_box(b: Dict[str, Any]) -> Tuple[int, float, int]:
        return (
            1 if b["executable"] else 0,
            float(b["net_arb_usd"]),
            1 if b["direction"] == "long_box" else 0,
        )

    winner = max((long_box, short_box), key=_rank_box)
    is_exec = bool(winner["executable"])

    return {
        "mechanism": "box_spread",
        "direction": winner["direction"] if is_exec else "none",
        "best_candidate": winner["direction"],
        "executable": is_exec,
        "reject_reason": None if is_exec else winner["reject_reason"],
        "net_arb_usd": float(winner["net_arb_usd"]) if is_exec else 0.0,
        "raw_net_arb_usd": float(winner["net_arb_usd"]),
        "gross_arb_usd": float(winner["gross_arb_usd"]),
        "implied_rate_apr": winner["implied_rate_apr"],
        "gross_implied_rate_apr": winner["gross_implied_rate_apr"],
        "rate_edge_apr": winner["rate_edge_apr"] if is_exec else 0.0,
        "cost_of_capital_apr": float(r_cap),
        "box_width_usd": float(box_width),
        "pv_payoff_usd": float(req_qty * pv_payoff_unit),
        "total_fee_usd": float(winner["total_fee_usd"]),
        "net_bps": float(winner["net_bps"]) if is_exec else 0.0,
        "spot_ref_usd": float(spot_ref),
        "k1": K1,
        "k2": K2,
        "tte_years": T,
        "size_contracts": float(sz),
        "underlying_qty": float(req_qty),
        "skew_ms": skew_ms,
        "quote_age_ms": quote_age_ms,
        "long_box": long_box,
        "short_box": short_box,
    }


# ---------------------------------------------------------------------------
# 4. Multi-Hop Finite-Depth L2 Triangular & Cross-Stablecoin Arbitrage
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _NormBook:
    """Internal normalized L2 book with conservatively tick-quantized sorted sides."""

    leg: L2BookLeg
    bids: Tuple[Tuple[float, float], ...]   # descending by px
    asks: Tuple[Tuple[float, float], ...]   # ascending by px
    fee_rate: float


def _normalize_l2_levels(
    raw_levels: Sequence[Tuple[float, float]],
    *,
    side: str,
    tick_size: float,
) -> Tuple[Tuple[float, float], ...]:
    cleaned: List[Tuple[float, float]] = []
    for px_raw, sz_raw in raw_levels:
        px = _require_pos(px_raw, f"L2 {side} price")
        sz = _require_nonneg(sz_raw, f"L2 {side} size")
        if sz <= 0.0:
            continue
        q_px = _quantize_price(px, tick_size, side)
        cleaned.append((q_px, sz))
    cleaned.sort(key=lambda t: t[0], reverse=(side == "sell"))
    return tuple(cleaned)


def _walk_buy_asks(
    asks: Tuple[Tuple[float, float], ...],
    quote_in: float,
    fee_rate: float,
    lot_size: float,
    min_notional: float,
) -> Dict[str, Any]:
    """Spend `quote_in` across ascending asks `(px, base_sz)` to acquire base."""
    if quote_in <= 0.0 or not asks:
        return {
            "fully_filled": False,
            "reject_reason": "unfilled_hop",
            "in_requested": float(quote_in),
            "in_used": 0.0,
            "stranded_dust": float(quote_in),
            "gross_out": 0.0,
            "fee_out": 0.0,
            "net_out": 0.0,
            "vwap": 0.0,
            "top_px": float(asks[0][0]) if asks else 0.0,
            "worst_px": 0.0,
            "levels_consumed": 0,
        }

    rem_q = float(quote_in)
    raw_base = 0.0
    for px, sz in asks:
        lvl_q = px * sz
        if rem_q >= lvl_q:
            raw_base += sz
            rem_q -= lvl_q
        else:
            raw_base += rem_q / px
            rem_q = 0.0
            break

    if rem_q > 1e-10 * quote_in:
        return {
            "fully_filled": False,
            "reject_reason": "unfilled_hop",
            "in_requested": float(quote_in),
            "in_used": float(quote_in - rem_q),
            "stranded_dust": float(rem_q),
            "gross_out": float(raw_base),
            "fee_out": 0.0,
            "net_out": 0.0,
            "vwap": float((quote_in - rem_q) / raw_base) if raw_base > 0.0 else 0.0,
            "top_px": float(asks[0][0]),
            "worst_px": float(asks[-1][0]),
            "levels_consumed": len(asks),
        }

    base_filled = _quantize_lot_down(raw_base, lot_size)
    if base_filled <= 0.0:
        return {
            "fully_filled": False,
            "reject_reason": "below_lot_size",
            "in_requested": float(quote_in),
            "in_used": 0.0,
            "stranded_dust": float(quote_in),
            "gross_out": 0.0,
            "fee_out": 0.0,
            "net_out": 0.0,
            "vwap": 0.0,
            "top_px": float(asks[0][0]),
            "worst_px": 0.0,
            "levels_consumed": 0,
        }

    # Exact quote spent for quantized `base_filled`
    rem_b = base_filled
    quote_used = 0.0
    worst_px = asks[0][0]
    levels_consumed = 0
    for px, sz in asks:
        if rem_b <= 1e-12 * base_filled:
            break
        take = min(rem_b, sz)
        quote_used += take * px
        rem_b -= take
        worst_px = px
        levels_consumed += 1

    if min_notional > 0.0 and quote_used + _EPS < min_notional:
        return {
            "fully_filled": False,
            "reject_reason": "below_min_notional",
            "in_requested": float(quote_in),
            "in_used": float(quote_used),
            "stranded_dust": float(max(0.0, quote_in - quote_used)),
            "gross_out": float(base_filled),
            "fee_out": 0.0,
            "net_out": 0.0,
            "vwap": float(quote_used / base_filled),
            "top_px": float(asks[0][0]),
            "worst_px": float(worst_px),
            "levels_consumed": levels_consumed,
        }

    fee_out = base_filled * fee_rate
    net_out = base_filled - fee_out
    return {
        "fully_filled": True,
        "reject_reason": None,
        "in_requested": float(quote_in),
        "in_used": float(quote_used),
        "stranded_dust": float(max(0.0, quote_in - quote_used)),
        "gross_out": float(base_filled),
        "fee_out": float(fee_out),
        "net_out": float(net_out),
        "vwap": float(quote_used / base_filled),
        "top_px": float(asks[0][0]),
        "worst_px": float(worst_px),
        "levels_consumed": levels_consumed,
    }


def _walk_sell_bids(
    bids: Tuple[Tuple[float, float], ...],
    base_in: float,
    fee_rate: float,
    lot_size: float,
    min_notional: float,
) -> Dict[str, Any]:
    """Sell `base_in` into descending bids `(px, base_sz)` to acquire quote."""
    if base_in <= 0.0 or not bids:
        return {
            "fully_filled": False,
            "reject_reason": "unfilled_hop",
            "in_requested": float(base_in),
            "in_used": 0.0,
            "stranded_dust": float(base_in),
            "gross_out": 0.0,
            "fee_out": 0.0,
            "net_out": 0.0,
            "vwap": 0.0,
            "top_px": float(bids[0][0]) if bids else 0.0,
            "worst_px": 0.0,
            "levels_consumed": 0,
        }

    sell_qty = _quantize_lot_down(base_in, lot_size)
    if sell_qty <= 0.0:
        return {
            "fully_filled": False,
            "reject_reason": "below_lot_size",
            "in_requested": float(base_in),
            "in_used": 0.0,
            "stranded_dust": float(base_in),
            "gross_out": 0.0,
            "fee_out": 0.0,
            "net_out": 0.0,
            "vwap": 0.0,
            "top_px": float(bids[0][0]),
            "worst_px": 0.0,
            "levels_consumed": 0,
        }

    rem_b = sell_qty
    gross_quote = 0.0
    worst_px = bids[0][0]
    levels_consumed = 0
    for px, sz in bids:
        if rem_b <= 1e-12 * sell_qty:
            break
        take = min(rem_b, sz)
        gross_quote += take * px
        rem_b -= take
        worst_px = px
        levels_consumed += 1

    if rem_b > 1e-10 * sell_qty:
        return {
            "fully_filled": False,
            "reject_reason": "unfilled_hop",
            "in_requested": float(base_in),
            "in_used": float(sell_qty - rem_b),
            "stranded_dust": float(base_in - (sell_qty - rem_b)),
            "gross_out": float(gross_quote),
            "fee_out": 0.0,
            "net_out": 0.0,
            "vwap": float(gross_quote / (sell_qty - rem_b)) if (sell_qty - rem_b) > 0.0 else 0.0,
            "top_px": float(bids[0][0]),
            "worst_px": float(worst_px),
            "levels_consumed": levels_consumed,
        }

    if min_notional > 0.0 and gross_quote + _EPS < min_notional:
        return {
            "fully_filled": False,
            "reject_reason": "below_min_notional",
            "in_requested": float(base_in),
            "in_used": float(sell_qty),
            "stranded_dust": float(max(0.0, base_in - sell_qty)),
            "gross_out": float(gross_quote),
            "fee_out": 0.0,
            "net_out": 0.0,
            "vwap": float(gross_quote / sell_qty),
            "top_px": float(bids[0][0]),
            "worst_px": float(worst_px),
            "levels_consumed": levels_consumed,
        }

    fee_out = gross_quote * fee_rate
    net_out = gross_quote - fee_out
    return {
        "fully_filled": True,
        "reject_reason": None,
        "in_requested": float(base_in),
        "in_used": float(sell_qty),
        "stranded_dust": float(max(0.0, base_in - sell_qty)),
        "gross_out": float(gross_quote),
        "fee_out": float(fee_out),
        "net_out": float(net_out),
        "vwap": float(gross_quote / sell_qty),
        "top_px": float(bids[0][0]),
        "worst_px": float(worst_px),
        "levels_consumed": levels_consumed,
    }


def _invert_leg_for_gross_output(nb: _NormBook, target_gross_out: float) -> float:
    """Invert a leg's L2 book: exact input required to generate `target_gross_out` gross output."""
    if target_gross_out <= 0.0:
        return 0.0
    if nb.leg.side == "buy":
        # Need `target_gross_out` base from asks -> compute quote required
        rem_b = float(target_gross_out)
        q_req = 0.0
        for px, sz in nb.asks:
            take = min(rem_b, sz)
            q_req += take * px
            rem_b -= take
            if rem_b <= 1e-12 * target_gross_out:
                break
        return float(q_req)
    else:
        # Need `target_gross_out` quote from bids -> compute base required
        rem_q = float(target_gross_out)
        b_req = 0.0
        for px, sz in nb.bids:
            lvl_q = px * sz
            if rem_q >= lvl_q:
                b_req += sz
                rem_q -= lvl_q
            else:
                b_req += rem_q / px
                rem_q = 0.0
                break
        return float(b_req)


def _max_leg_gross_output(nb: _NormBook) -> float:
    if nb.leg.side == "buy":
        return float(sum(sz for _, sz in nb.asks))
    return float(sum(px * sz for px, sz in nb.bids))


def _max_leg_input_capacity(nb: _NormBook) -> float:
    if nb.leg.side == "buy":
        return float(sum(px * sz for px, sz in nb.asks))
    return float(sum(sz for _, sz in nb.bids))


def _propagate_input_backward(
    books: Sequence[_NormBook],
    from_leg_idx: int,
    target_input_at_leg: float,
) -> float:
    """Map an input amount at `from_leg_idx` backward to the equivalent starting amount at leg 0."""
    amt = float(target_input_at_leg)
    for k in range(from_leg_idx - 1, -1, -1):
        nb = books[k]
        denom = 1.0 - nb.fee_rate
        if denom <= 0.0:
            return 0.0
        gross_needed = min(amt / denom, _max_leg_gross_output(nb))
        amt = _invert_leg_for_gross_output(nb, gross_needed)
    return float(amt)


def _compute_cycle_capacity_and_breakpoints(
    books: Sequence[_NormBook],
    upper_bound: float,
) -> Tuple[float, List[float]]:
    """Compute exact max fillable starting amount and all L2 depth kink breakpoints in (0, U]."""
    m = len(books)
    if m == 0 or upper_bound <= 0.0:
        return 0.0, []

    # Exact backward capacity from last leg to leg 0
    cap = _max_leg_input_capacity(books[-1])
    if cap <= 0.0:
        return 0.0, []
    for k in range(m - 2, -1, -1):
        nb = books[k]
        max_gross = _max_leg_gross_output(nb)
        if max_gross <= 0.0:
            return 0.0, []
        denom = 1.0 - nb.fee_rate
        if denom <= 0.0:
            return 0.0, []
        gross_needed = min(cap / denom, max_gross)
        cap = _invert_leg_for_gross_output(nb, gross_needed)
        if cap <= 0.0:
            return 0.0, []

    u = min(float(upper_bound), float(cap))
    if u <= 0.0:
        return float(cap), []

    raw_pts: List[float] = [u]
    # Forward level breakpoints on every leg k mapped back to leg 0
    for k, nb in enumerate(books):
        if nb.leg.side == "buy":
            cum_q = 0.0
            for px, sz in nb.asks:
                cum_q += px * sz
                x0 = cum_q if k == 0 else _propagate_input_backward(books, k, cum_q)
                if 0.0 < x0 <= u + 1e-9 * u:
                    raw_pts.append(min(x0, u))
        else:
            cum_b = 0.0
            for _, sz in nb.bids:
                cum_b += sz
                x0 = cum_b if k == 0 else _propagate_input_backward(books, k, cum_b)
                if 0.0 < x0 <= u + 1e-9 * u:
                    raw_pts.append(min(x0, u))

    # Reverse-unwind opposite-side level breakpoints on legs 0..m-2
    for k in range(m - 1):
        nb = books[k]
        if nb.leg.side == "buy":
            # Unwind sells base back into bids -> cumulative base breakpoints at leg k output
            cum_b = 0.0
            for _, sz in nb.bids:
                cum_b += sz
                denom = 1.0 - nb.fee_rate
                if denom > 0.0:
                    gross_needed = min(cum_b / denom, _max_leg_gross_output(nb))
                    x_k = _invert_leg_for_gross_output(nb, gross_needed)
                    x0 = x_k if k == 0 else _propagate_input_backward(books, k, x_k)
                    if 0.0 < x0 <= u + 1e-9 * u:
                        raw_pts.append(min(x0, u))
        else:
            # Unwind buys base back from asks -> cumulative quote breakpoints at leg k output
            cum_q = 0.0
            for px, sz in nb.asks:
                cum_q += px * sz
                denom = 1.0 - nb.fee_rate
                if denom > 0.0:
                    gross_needed = min(cum_q / denom, _max_leg_gross_output(nb))
                    x_k = _invert_leg_for_gross_output(nb, gross_needed)
                    x0 = x_k if k == 0 else _propagate_input_backward(books, k, x_k)
                    if 0.0 < x0 <= u + 1e-9 * u:
                        raw_pts.append(min(x0, u))

    # Deduplicate breakpoints within relative tolerance
    raw_pts.sort()
    dedup: List[float] = []
    for pt in raw_pts:
        if not dedup or (pt - dedup[-1]) > 1e-9 * max(1.0, pt):
            dedup.append(float(pt))
    return float(cap), dedup


def _unwind_inventory_to_start(
    books: Sequence[_NormBook],
    dropped_leg_idx: int,
    held_amount: float,
    adverse_unwind_bps: float,
) -> float:
    """Reverse-walk held intermediate inventory at `dropped_leg_idx` back to start asset A_0.

    Uses the opposite side of live L2 books on legs `dropped_leg_idx - 1` down to `0`,
    charging venue fees and an adverse-selection haircut `adverse_unwind_bps`.
    If an opposite-side book lacks depth, applies a conservative worst-level + penalty haircut.
    """
    amt = float(held_amount)
    if amt <= 0.0:
        return 0.0
    adv_factor = max(0.0, 1.0 - adverse_unwind_bps * 1e-4)

    for k in range(dropped_leg_idx - 1, -1, -1):
        nb = books[k]
        if nb.leg.side == "buy":
            # Entered by buying base (asks); unwind by selling base into bids
            if nb.bids:
                res = _walk_sell_bids(nb.bids, amt, nb.fee_rate, 0.0, 0.0)
                if res["fully_filled"]:
                    amt = res["net_out"]
                else:
                    # Partial unwind on live bids + conservative haircut on remainder at worst bid
                    filled_q = res["gross_out"] * (1.0 - nb.fee_rate)
                    unfilled_b = max(0.0, amt - res["in_used"])
                    worst_bid = nb.bids[-1][0]
                    amt = filled_q + unfilled_b * worst_bid * (1.0 - nb.fee_rate) * 0.995
            else:
                # No bid side present -> conservative fallback from ask top with 50 bp spread haircut
                fallback_px = nb.asks[0][0] * 0.995 if nb.asks else 0.0
                amt = amt * fallback_px * (1.0 - nb.fee_rate)
        else:
            # Entered by selling base (bids); unwind by buying base from asks
            if nb.asks:
                res = _walk_buy_asks(nb.asks, amt, nb.fee_rate, 0.0, 0.0)
                if res["fully_filled"]:
                    amt = res["net_out"]
                else:
                    filled_b = res["gross_out"] * (1.0 - nb.fee_rate)
                    unfilled_q = max(0.0, amt - res["in_used"])
                    worst_ask = nb.asks[-1][0]
                    amt = filled_b + (unfilled_q / (worst_ask * 1.005)) * (1.0 - nb.fee_rate)
            else:
                fallback_px = nb.bids[0][0] * 1.005 if nb.bids else 0.0
                amt = (amt / fallback_px) * (1.0 - nb.fee_rate) if fallback_px > 0.0 else 0.0

    return float(amt * adv_factor)


def _evaluate_triangular_at_size(
    books: Sequence[_NormBook],
    start_amount: float,
    leg_drop_prob: float,
    adverse_unwind_bps: float,
) -> Dict[str, Any]:
    """Evaluate exact multi-hop L2 execution + zero-fee benchmark + unwind risk at one size."""
    m = len(books)
    current = float(start_amount)
    leg_reports: List[Dict[str, Any]] = []
    held_after_leg: List[float] = []

    for k, nb in enumerate(books):
        if nb.leg.side == "buy":
            step = _walk_buy_asks(nb.asks, current, nb.fee_rate, nb.leg.lot_size, nb.leg.min_notional)
        else:
            step = _walk_sell_bids(nb.bids, current, nb.fee_rate, nb.leg.lot_size, nb.leg.min_notional)
        step["leg_index"] = k
        step["symbol"] = nb.leg.symbol
        step["venue"] = nb.leg.venue
        step["in_asset"] = nb.leg.in_asset
        step["out_asset"] = nb.leg.out_asset
        step["side"] = nb.leg.side
        step["fee_bps"] = float(nb.fee_rate * 10_000.0)
        leg_reports.append(step)

        if not step["fully_filled"]:
            return {
                "fully_filled": False,
                "unfilled_leg": k,
                "reject_reason": step["reject_reason"] or "unfilled_hop",
                "start_amount_requested": float(start_amount),
                "start_amount_used": float(leg_reports[0]["in_used"]) if leg_reports else 0.0,
                "end_amount": 0.0,
                "gross_end_amount_zero_fee": 0.0,
                "gross_profit_before_fees": 0.0,
                "total_fee_cost": 0.0,
                "completed_net_profit": 0.0,
                "expected_unwind_cost": 0.0,
                "expected_net_profit": -1e18,
                "completed_net_bps": 0.0,
                "expected_net_bps": 0.0,
                "completion_prob": float((1.0 - leg_drop_prob) ** max(0, m - 1)),
                "legs": leg_reports,
            }
        current = float(step["net_out"])
        held_after_leg.append(current)

    actual_start = float(leg_reports[0]["in_used"])
    end_amount = float(current)

    # Zero-fee L2 walk at exact `actual_start` for transparent fee attribution
    zf_curr = actual_start
    zf_ok = True
    for nb in books:
        if nb.leg.side == "buy":
            s0 = _walk_buy_asks(nb.asks, zf_curr, 0.0, nb.leg.lot_size, 0.0)
        else:
            s0 = _walk_sell_bids(nb.bids, zf_curr, 0.0, nb.leg.lot_size, 0.0)
        if not s0["fully_filled"]:
            zf_ok = False
            break
        zf_curr = float(s0["net_out"])

    if zf_ok:
        gross_end_zero_fee = float(zf_curr)
    else:
        # Fallback: remove multiplicative fee factor from realized end_amount
        prod_keep = float(np.prod([1.0 - nb.fee_rate for nb in books]))
        gross_end_zero_fee = float(end_amount / prod_keep) if prod_keep > 0.0 else end_amount

    gross_profit = float(gross_end_zero_fee - actual_start)
    completed_net = float(end_amount - actual_start)
    total_fee_cost = float(max(0.0, gross_end_zero_fee - end_amount))

    # Expected non-atomic dropped-leg unwind cost across downstream legs j = 1..m-1
    p = float(leg_drop_prob)
    completion_prob = float((1.0 - p) ** max(0, m - 1))
    expected_unwind_cost = 0.0
    if p > 0.0 and m > 1:
        for j in range(1, m):
            prob_first_drop_j = ((1.0 - p) ** (j - 1)) * p
            recovered_a0 = _unwind_inventory_to_start(
                books,
                dropped_leg_idx=j,
                held_amount=held_after_leg[j - 1],
                adverse_unwind_bps=adverse_unwind_bps,
            )
            loss_j = max(0.0, actual_start - recovered_a0)
            expected_unwind_cost += prob_first_drop_j * loss_j

    expected_net = float(completion_prob * completed_net - expected_unwind_cost)
    completed_bps = float(10_000.0 * completed_net / actual_start) if actual_start > 0.0 else 0.0
    expected_bps = float(10_000.0 * expected_net / actual_start) if actual_start > 0.0 else 0.0

    return {
        "fully_filled": True,
        "unfilled_leg": None,
        "reject_reason": None,
        "start_amount_requested": float(start_amount),
        "start_amount_used": actual_start,
        "end_amount": end_amount,
        "gross_end_amount_zero_fee": gross_end_zero_fee,
        "gross_profit_before_fees": gross_profit,
        "total_fee_cost": total_fee_cost,
        "completed_net_profit": completed_net,
        "expected_unwind_cost": float(expected_unwind_cost),
        "expected_net_profit": expected_net,
        "completed_net_bps": completed_bps,
        "expected_net_bps": expected_bps,
        "completion_prob": completion_prob,
        "legs": leg_reports,
    }


def _diagnostic_mid_cycle_bps(books: Sequence[_NormBook]) -> Optional[float]:
    """Diagnostic mid-price cycle return (NEVER used for execution; proves mid-fill traps)."""
    mult = 1.0
    for nb in books:
        if not nb.bids or not nb.asks:
            return None
        mid = 0.5 * (nb.bids[0][0] + nb.asks[0][0])
        if mid <= 0.0:
            return None
        if nb.leg.side == "buy":
            mult /= mid
        else:
            mult *= mid
    return _safe_float((mult - 1.0) * 10_000.0)


def walk_triangular_cycle_l2(
    cycle_books: Sequence[L2BookLegLike],
    start_amount: float,
    fee_bps_by_leg: Union[Sequence[float], Mapping[str, float]],
    max_skew_ms: int = DEFAULT_MAX_SKEW_MS,
    leg_drop_prob: float = DEFAULT_LEG_DROP_PROB,
    *,
    optimize_size: bool = True,
    require_full_requested_fill: bool = False,
    adverse_unwind_bps: float = DEFAULT_ADVERSE_UNWIND_BPS,
    min_profit: float = 0.0,
    min_net_bps: float = 0.0,
    now_ms: Optional[int] = None,
    max_age_ms: Optional[int] = None,
    cost_multiplier: float = 1.0,
    golden_iters: int = 28,
) -> Dict[str, Any]:
    """Exact multi-hop finite-depth L2 orderbook walk across a closed currency cycle.

    Features:
      - Strictly walks discrete bid/ask L2 levels (NEVER mid prices).
      - Enforces conservative per-leg tick rounding and lot truncation.
      - Enforces closed cycle topology, non-crossed books, timestamp skew (`<= max_skew_ms`),
        and optional freshness/causality checks (`now_ms`, `max_age_ms`).
      - Deducts per-leg venue taker/maker fees AND expected non-atomic dropped-leg
        reverse-L2 unwind risk.
      - When `optimize_size=True`, maximizes concave expected net profit over `(0, min(start_amount, cap)]`
        using exact depth-breakpoint scanning plus golden-section search refinement.
      - Rejects stale/skewed legs, empty books, and unfilled hops cleanly.

    Returns a 100% strict JSON-safe dict.
    """
    budget = _require_pos(start_amount, "start_amount")
    max_skew = int(_require_nonneg(max_skew_ms, "max_skew_ms"))
    p_drop = _require_nonneg(leg_drop_prob, "leg_drop_prob")
    if p_drop > 1.0:
        raise ValueError(f"leg_drop_prob must be in [0, 1], got {leg_drop_prob!r}")
    adv_bps = _require_nonneg(adverse_unwind_bps, "adverse_unwind_bps")
    min_prof = _require_nonneg(min_profit, "min_profit")
    min_bps = _require_nonneg(min_net_bps, "min_net_bps")
    cost_mult = _require_nonneg(cost_multiplier, "cost_multiplier")

    if len(cycle_books) < 2:
        raise ValueError("cycle_books must contain at least 2 legs")

    legs = [_coerce_l2_leg(b) for b in cycle_books]
    m = len(legs)

    # Resolve fee_bps per leg
    fees_bps: List[float] = []
    if isinstance(fee_bps_by_leg, Mapping):
        for idx, lg in enumerate(legs):
            if lg.symbol in fee_bps_by_leg:
                fb = _require_nonneg(fee_bps_by_leg[lg.symbol], f"fee_bps[{lg.symbol}]")
            elif str(idx) in fee_bps_by_leg:
                fb = _require_nonneg(fee_bps_by_leg[str(idx)], f"fee_bps[{idx}]")
            else:
                raise KeyError(f"Missing fee_bps for leg {idx} ({lg.symbol!r})")
            fees_bps.append(fb * cost_mult)
    else:
        if len(fee_bps_by_leg) != m:
            raise ValueError(
                f"fee_bps_by_leg length ({len(fee_bps_by_leg)}) must match cycle_books ({m})"
            )
        for idx, fb_raw in enumerate(fee_bps_by_leg):
            fb = _require_nonneg(fb_raw, f"fee_bps_by_leg[{idx}]")
            fees_bps.append(fb * cost_mult)

    for idx, fb in enumerate(fees_bps):
        if fb >= 10_000.0:
            raise ValueError(f"Effective fee_bps_by_leg[{idx}] must be < 10000, got {fb!r}")

    cycle_path = [lg.in_asset for lg in legs] + [legs[-1].out_asset]
    timestamps = tuple(lg.timestamp_ms for lg in legs)
    skew_ms = int(max(timestamps) - min(timestamps))
    quote_age_ms = int(now_ms - min(timestamps)) if now_ms is not None else None

    def _reject_payload(
        reason: str,
        *,
        max_cap: float = 0.0,
        unfilled_leg: Optional[int] = None,
        diag_mid_bps: Optional[float] = None,
        leg_details: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        return {
            "mechanism": "triangular_l2",
            "cycle_path": cycle_path,
            "start_asset": legs[0].in_asset,
            "executable": False,
            "reject_reason": reason,
            "unfilled_leg": unfilled_leg,
            "requested_start_amount": float(budget),
            "optimal_start_amount": 0.0,
            "start_amount_used": 0.0,
            "end_amount": 0.0,
            "max_cycle_capacity": float(max_cap),
            "requested_fully_fillable": bool(max_cap >= budget - 1e-9 * budget),
            "gross_profit_before_fees": 0.0,
            "total_fee_cost": 0.0,
            "completed_net_profit": 0.0,
            "expected_unwind_cost": 0.0,
            "net_profit": 0.0,
            "raw_net_profit": 0.0,
            "completed_net_bps": 0.0,
            "net_bps": 0.0,
            "raw_net_bps": 0.0,
            "completion_prob": float((1.0 - p_drop) ** max(0, m - 1)),
            "leg_drop_prob": float(p_drop),
            "skew_ms": skew_ms,
            "quote_age_ms": quote_age_ms,
            "diagnostic_mid_return_bps": diag_mid_bps,
            "legs": leg_details or [],
        }

    # --- Closed cycle topology check ---
    for k in range(m - 1):
        if legs[k].out_asset != legs[k + 1].in_asset:
            return _reject_payload("cycle_not_closed")
    if legs[-1].out_asset != legs[0].in_asset:
        return _reject_payload("cycle_not_closed")

    # --- Clock causality, freshness & skew check ---
    if now_ms is not None and max(timestamps) > int(now_ms):
        return _reject_payload("future_quote")
    if now_ms is not None and max_age_ms is not None and (int(now_ms) - min(timestamps)) > int(max_age_ms):
        return _reject_payload("stale_quote")
    if skew_ms > max_skew:
        return _reject_payload("timestamp_skew_exceeded")

    # --- Normalize L2 books & validate non-crossed books ---
    norm_books: List[_NormBook] = []
    for k, lg in enumerate(legs):
        bids_n = _normalize_l2_levels(lg.bids, side="sell", tick_size=lg.tick_size)
        asks_n = _normalize_l2_levels(lg.asks, side="buy", tick_size=lg.tick_size)
        if bids_n and asks_n and bids_n[0][0] >= asks_n[0][0]:
            return _reject_payload("crossed_book", unfilled_leg=k)
        norm_books.append(_NormBook(leg=lg, bids=bids_n, asks=asks_n, fee_rate=fees_bps[k] * 1e-4))

    diag_mid_bps = _diagnostic_mid_cycle_bps(norm_books)

    # Check if any active side is completely empty
    for k, nb in enumerate(norm_books):
        if (nb.leg.side == "buy" and not nb.asks) or (nb.leg.side == "sell" and not nb.bids):
            return _reject_payload("unfilled_hop", max_cap=0.0, unfilled_leg=k, diag_mid_bps=diag_mid_bps)

    max_cap, breakpoints = _compute_cycle_capacity_and_breakpoints(norm_books, budget)
    if max_cap <= 0.0:
        return _reject_payload("unfilled_hop", max_cap=0.0, diag_mid_bps=diag_mid_bps)

    if (not optimize_size) or require_full_requested_fill:
        # Strict check that the requested start_amount fills across every hop
        fixed_eval = _evaluate_triangular_at_size(norm_books, budget, p_drop, adv_bps)
        if not fixed_eval["fully_filled"]:
            return _reject_payload(
                fixed_eval["reject_reason"] or "unfilled_hop",
                max_cap=max_cap,
                unfilled_leg=fixed_eval["unfilled_leg"],
                diag_mid_bps=diag_mid_bps,
                leg_details=fixed_eval["legs"],
            )
        if not optimize_size:
            best_eval = fixed_eval
            opt_size = float(budget)
        else:
            best_eval = fixed_eval
            opt_size = float(budget)
            # Fall through to optimization over breakpoints within [0, budget]
    else:
        best_eval = None
        opt_size = 0.0

    if optimize_size:
        upper = min(budget, max_cap)
        # Ensure we evaluate a rich grid of breakpoints + upper bound
        candidates = list(breakpoints)
        if not candidates or abs(candidates[-1] - upper) > 1e-9 * max(1.0, upper):
            candidates.append(upper)
        # Add small probe near the bottom in case lot-size starts small
        first_bp = candidates[0]
        if first_bp > 0.0:
            for frac in (0.25, 0.5, 0.75):
                candidates.append(first_bp * frac)
        candidates = sorted(set(pt for pt in candidates if 0.0 < pt <= upper + 1e-12 * upper))

        eval_cache: Dict[float, Dict[str, Any]] = {}

        def _score_at(x: float) -> Dict[str, Any]:
            key = round(float(x), 12)
            if key not in eval_cache:
                eval_cache[key] = _evaluate_triangular_at_size(norm_books, float(x), p_drop, adv_bps)
            return eval_cache[key]

        best_idx = -1
        best_score = -math.inf
        best_res: Optional[Dict[str, Any]] = None
        best_x = 0.0
        for idx_c, xc in enumerate(candidates):
            ev = _score_at(xc)
            if ev["fully_filled"]:
                sc = float(ev["expected_net_profit"])
                if sc > best_score:
                    best_score = sc
                    best_idx = idx_c
                    best_res = ev
                    best_x = xc

        if best_res is None:
            # Even at all feasible breakpoints no hop filled (e.g. lot_size / min_notional blocked all sizes)
            probe = _evaluate_triangular_at_size(norm_books, upper, p_drop, adv_bps)
            return _reject_payload(
                probe["reject_reason"] or "unfilled_hop",
                max_cap=max_cap,
                unfilled_leg=probe["unfilled_leg"],
                diag_mid_bps=diag_mid_bps,
                leg_details=probe["legs"],
            )

        # Golden-section search refinement on the bracket around best breakpoint
        lo = candidates[best_idx - 1] if best_idx > 0 else 0.0
        hi = candidates[best_idx + 1] if best_idx + 1 < len(candidates) else upper
        if hi - lo > 1e-9 * max(1.0, hi):
            a, b = float(lo), float(hi)
            c = b - _GOLDEN_INV_PHI * (b - a)
            d = a + _GOLDEN_INV_PHI * (b - a)
            fc = _score_at(c)["expected_net_profit"] if c > 0.0 else -math.inf
            fd = _score_at(d)["expected_net_profit"] if d > 0.0 else -math.inf
            for _ in range(int(golden_iters)):
                if (b - a) <= 1e-9 * max(1.0, b):
                    break
                if fc >= fd:
                    b = d
                    d = c
                    fd = fc
                    c = b - _GOLDEN_INV_PHI * (b - a)
                    fc = _score_at(c)["expected_net_profit"] if c > 0.0 else -math.inf
                else:
                    a = c
                    c = d
                    fc = fd
                    d = a + _GOLDEN_INV_PHI * (b - a)
                    fd = _score_at(d)["expected_net_profit"] if d > 0.0 else -math.inf
            mid_g = 0.5 * (a + b)
            for xg in (c, d, mid_g):
                if 0.0 < xg <= upper:
                    ev = _score_at(xg)
                    if ev["fully_filled"] and float(ev["expected_net_profit"]) > best_score:
                        best_score = float(ev["expected_net_profit"])
                        best_res = ev
                        best_x = float(xg)

        best_eval = best_res
        opt_size = float(best_x)

    assert best_eval is not None
    comp_net = float(best_eval["completed_net_profit"])
    exp_net = float(best_eval["expected_net_profit"])
    exp_bps = float(best_eval["expected_net_bps"])

    tri_fp_tol = max(1e-15, 1e-9 * float(best_eval["start_amount_used"]))
    reject_reason: Optional[str] = None
    if comp_net <= tri_fp_tol:
        reject_reason = "unprofitable_after_fees"
    elif exp_net <= min_prof + tri_fp_tol:
        reject_reason = "unprofitable_after_unwind_risk"
    elif exp_bps < min_bps - 1e-9:
        reject_reason = "below_min_net_bps"

    is_exec = reject_reason is None
    return {
        "mechanism": "triangular_l2",
        "cycle_path": cycle_path,
        "start_asset": legs[0].in_asset,
        "executable": is_exec,
        "reject_reason": reject_reason,
        "unfilled_leg": None,
        "requested_start_amount": float(budget),
        "optimal_start_amount": float(opt_size) if is_exec else float(opt_size),
        "start_amount_used": float(best_eval["start_amount_used"]),
        "end_amount": float(best_eval["end_amount"]),
        "max_cycle_capacity": float(max_cap),
        "requested_fully_fillable": bool(max_cap >= budget - 1e-9 * budget),
        "gross_profit_before_fees": float(best_eval["gross_profit_before_fees"]),
        "total_fee_cost": float(best_eval["total_fee_cost"]),
        "completed_net_profit": comp_net,
        "expected_unwind_cost": float(best_eval["expected_unwind_cost"]),
        "net_profit": exp_net if is_exec else 0.0,
        "raw_net_profit": exp_net,
        "completed_net_bps": float(best_eval["completed_net_bps"]),
        "net_bps": exp_bps if is_exec else 0.0,
        "raw_net_bps": exp_bps,
        "completion_prob": float(best_eval["completion_prob"]),
        "leg_drop_prob": float(p_drop),
        "skew_ms": skew_ms,
        "quote_age_ms": quote_age_ms,
        "diagnostic_mid_return_bps": diag_mid_bps,
        "legs": best_eval["legs"],
    }


# ---------------------------------------------------------------------------
# 5. Strictly Causal Frame-by-Frame Stream Simulator
# ---------------------------------------------------------------------------
def _parity_fingerprint(
    call: OptionQuote,
    put: OptionQuote,
    fut: FutureQuote,
) -> Tuple[Any, ...]:
    """Canonical quote-state fingerprint (prices & sizes) for anti-double-counting."""
    return (
        _round_fp(call.bid),
        _round_fp(call.ask),
        _round_fp(call.bid_size),
        _round_fp(call.ask_size),
        _round_fp(put.bid),
        _round_fp(put.ask),
        _round_fp(put.bid_size),
        _round_fp(put.ask_size),
        _round_fp(fut.bid),
        _round_fp(fut.ask),
        _round_fp(fut.bid_size),
        _round_fp(fut.ask_size),
    )


def _box_fingerprint(
    c1: OptionQuote,
    p1: OptionQuote,
    c2: OptionQuote,
    p2: OptionQuote,
) -> Tuple[Any, ...]:
    return (
        _round_fp(c1.bid),
        _round_fp(c1.ask),
        _round_fp(c1.bid_size),
        _round_fp(c1.ask_size),
        _round_fp(p1.bid),
        _round_fp(p1.ask),
        _round_fp(p1.bid_size),
        _round_fp(p1.ask_size),
        _round_fp(c2.bid),
        _round_fp(c2.ask),
        _round_fp(c2.bid_size),
        _round_fp(c2.ask_size),
        _round_fp(p2.bid),
        _round_fp(p2.ask),
        _round_fp(p2.bid_size),
        _round_fp(p2.ask_size),
    )


def _triangular_fingerprint(legs: Sequence[L2BookLeg]) -> Tuple[Any, ...]:
    return tuple(
        (
            lg.symbol,
            lg.side,
            tuple((_round_fp(p), _round_fp(s)) for p, s in lg.bids),
            tuple((_round_fp(p), _round_fp(s)) for p, s in lg.asks),
        )
        for lg in legs
    )


def simulate_parity_stream_causal(
    frames: Sequence[Mapping[str, Any]],
    config: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Strictly causal frame-by-frame simulator for Parity, Box, and Triangular L2 streams.

    Causality guarantees (`GROUND_TRUTH.md §0.2, §6.5`):
      - Processes `frames` strictly in arrival order; never sorts or inspects future frames.
      - Rejects out-of-order frames (`frame.timestamp_ms < last_stream_ts`) and future-dated
        quotes (`quote.timestamp_ms > frame.timestamp_ms`).
      - Prevents double-counting unchanged resting quotes via per-slot canonical state
        fingerprinting (if the book state has not transitioned away from an already-executed
        quote state, repeated frames are skipped as `"unchanged_state"`).
      - Mutating, scrambling, or appending frames strictly after `t0` leaves every decision
        at `<= t0` bit-for-bit identical.

    Each frame mapping must provide `"timestamp_ms"` and one or more opportunity specs:
      - `"parity"` (or top-level `"call_quote"`, `"put_quote"`, `"future_quote"`)
      - `"box"` (or top-level `"call_k1"`, `"put_k1"`, `"call_k2"`, `"put_k2"`, `"tte_years"`)
      - `"triangular"` (or top-level `"cycle_books"`, `"start_amount"`, `"fee_bps_by_leg"`)

    Returns a 100% strict JSON-safe dict.
    """
    cfg = dict(config) if config is not None else {}
    max_skew_ms = int(cfg.get("max_skew_ms", DEFAULT_MAX_SKEW_MS))
    max_quote_age_ms_raw = cfg.get("max_quote_age_ms", DEFAULT_MAX_QUOTE_AGE_MS)
    max_quote_age_ms = int(max_quote_age_ms_raw) if max_quote_age_ms_raw is not None else None
    default_rate = float(cfg.get("rate", 0.0))
    default_cap_apr = float(cfg.get("cost_of_capital_apr", DEFAULT_COST_OF_CAPITAL_APR))
    default_size = float(cfg.get("size_contracts", 1.0))
    default_margin = float(cfg.get("margin_fraction", DEFAULT_MARGIN_FRACTION))
    default_drop_prob = float(cfg.get("leg_drop_prob", DEFAULT_LEG_DROP_PROB))
    default_adv_bps = float(cfg.get("adverse_unwind_bps", DEFAULT_ADVERSE_UNWIND_BPS))
    min_profit_usd = float(cfg.get("min_profit_usd", 0.0))
    min_net_bps = float(cfg.get("min_net_bps", 0.0))
    cooldown_ms = int(cfg.get("cooldown_ms", 0))
    dedup_unchanged = bool(cfg.get("deduplicate_unchanged", True))
    opt_tri_size = bool(cfg.get("optimize_triangular_size", True))
    req_full_tri = bool(cfg.get("require_full_triangular_fill", False))
    cost_mult = float(cfg.get("cost_multiplier", 1.0))

    # Strictly causal running state
    last_stream_ts: Optional[int] = None
    last_executed_fp: Dict[str, Tuple[Any, ...]] = {}
    last_executed_ts_vec: Dict[str, Tuple[int, ...]] = {}
    last_trade_ts: Dict[str, int] = {}

    cum_net = 0.0
    peak_net = 0.0
    max_dd = 0.0
    total_gross = 0.0
    total_fees = 0.0
    total_unwind = 0.0
    n_evaluated = 0
    n_trades = 0
    n_rejected = 0
    n_skipped_unchanged = 0
    traded_bps: List[float] = []
    trades_by_mech: Dict[str, int] = {"parity": 0, "box": 0, "triangular": 0}
    pnl_by_mech: Dict[str, float] = {"parity": 0.0, "box": 0.0, "triangular": 0.0}
    rejection_counts: Dict[str, int] = {}
    decisions: List[Dict[str, Any]] = []

    def _record_decision(
        *,
        frame_index: int,
        timestamp_ms: int,
        mechanism: str,
        slot_key: str,
        executed: bool,
        direction: str,
        net_profit_usd: float,
        gross_profit_usd: float,
        fee_usd: float,
        unwind_risk_usd: float,
        net_bps: float,
        reject_reason: Optional[str],
        details: Dict[str, Any],
    ) -> None:
        nonlocal cum_net, peak_net, max_dd, total_gross, total_fees, total_unwind
        nonlocal n_evaluated, n_trades, n_rejected, n_skipped_unchanged

        n_evaluated += 1
        if executed:
            n_trades += 1
            cum_net += net_profit_usd
            if cum_net > peak_net:
                peak_net = cum_net
            dd = peak_net - cum_net
            if dd > max_dd:
                max_dd = dd
            total_gross += gross_profit_usd
            total_fees += fee_usd
            total_unwind += unwind_risk_usd
            traded_bps.append(net_bps)
            if mechanism in trades_by_mech:
                trades_by_mech[mechanism] += 1
                pnl_by_mech[mechanism] += net_profit_usd
        else:
            n_rejected += 1
            reason_key = reject_reason or "rejected"
            rejection_counts[reason_key] = rejection_counts.get(reason_key, 0) + 1
            if reason_key == "unchanged_state":
                n_skipped_unchanged += 1

        decisions.append(
            {
                "frame_index": int(frame_index),
                "timestamp_ms": int(timestamp_ms),
                "mechanism": mechanism,
                "slot_key": slot_key,
                "executed": bool(executed),
                "direction": str(direction),
                "net_profit_usd": float(net_profit_usd),
                "gross_profit_usd": float(gross_profit_usd),
                "fee_usd": float(fee_usd),
                "unwind_risk_usd": float(unwind_risk_usd),
                "net_bps": float(net_bps),
                "cumulative_net_profit_usd": float(cum_net),
                "reject_reason": reject_reason,
                "details": details,
            }
        )

    def _is_duplicate_state(
        slot_key: str,
        fp: Tuple[Any, ...],
        ts_vec: Tuple[int, ...],
    ) -> bool:
        if not dedup_unchanged:
            return False
        if slot_key in last_executed_fp and last_executed_fp[slot_key] == fp:
            return True
        if (
            slot_key in last_executed_ts_vec
            and all(t > 0 for t in ts_vec)
            and last_executed_ts_vec[slot_key] == ts_vec
        ):
            return True
        return False

    def _clear_executed_if_changed(slot_key: str, fp: Tuple[Any, ...]) -> None:
        if slot_key in last_executed_fp and last_executed_fp[slot_key] != fp:
            del last_executed_fp[slot_key]
            last_executed_ts_vec.pop(slot_key, None)

    for frame_idx, frame in enumerate(frames):
        frame_ts = int(frame["timestamp_ms"])

        # 1. Strict monotonic stream arrival ordering (never sort ahead)
        if last_stream_ts is not None and frame_ts < last_stream_ts:
            _record_decision(
                frame_index=frame_idx,
                timestamp_ms=frame_ts,
                mechanism="frame",
                slot_key="stream",
                executed=False,
                direction="none",
                net_profit_usd=0.0,
                gross_profit_usd=0.0,
                fee_usd=0.0,
                unwind_risk_usd=0.0,
                net_bps=0.0,
                reject_reason="out_of_order",
                details={"last_stream_ts": last_stream_ts, "frame_ts": frame_ts},
            )
            continue
        last_stream_ts = frame_ts

        # Extract opportunity payloads (supports nested or flat frame layout)
        parity_spec: Optional[Mapping[str, Any]] = frame.get("parity")
        if parity_spec is None and all(k in frame for k in ("call_quote", "put_quote", "future_quote")):
            parity_spec = frame

        box_spec: Optional[Mapping[str, Any]] = frame.get("box")
        if box_spec is None and all(k in frame for k in ("call_k1", "put_k1", "call_k2", "put_k2")):
            box_spec = frame

        tri_spec: Optional[Mapping[str, Any]] = frame.get("triangular")
        if tri_spec is None and all(k in frame for k in ("cycle_books", "start_amount", "fee_bps_by_leg")):
            tri_spec = frame

        # --- Mechanism 1A: Put-Call-Forward Parity ---
        if parity_spec is not None:
            call_q = _coerce_option_quote(parity_spec["call_quote"])
            put_q = _coerce_option_quote(parity_spec["put_quote"])
            fut_q = _coerce_future_quote(parity_spec["future_quote"])
            slot_key = str(
                parity_spec.get(
                    "slot_key",
                    f"parity:{call_q.underlying}:{call_q.strike:g}:{call_q.expiry_years:.6f}",
                )
            )
            fp = _parity_fingerprint(call_q, put_q, fut_q)
            ts_vec = (call_q.timestamp_ms, put_q.timestamp_ms, fut_q.timestamp_ms)

            res = detect_put_call_forward_arb(
                call_q,
                put_q,
                fut_q,
                rate=float(parity_spec.get("rate", default_rate)),
                size_contracts=float(parity_spec.get("size_contracts", default_size)),
                max_skew_ms=int(parity_spec.get("max_skew_ms", max_skew_ms)),
                margin_fraction=float(parity_spec.get("margin_fraction", default_margin)),
                min_profit_usd=min_profit_usd,
                min_net_bps=min_net_bps,
                now_ms=frame_ts,
                max_age_ms=max_quote_age_ms,
                cost_multiplier=cost_mult,
            )

            # Only transition/dedup against valid fresh quotes (stale/skew/future errors don't reset traded state)
            fresh_ok = res["reject_reason"] not in (
                "future_quote",
                "stale_quote",
                "timestamp_skew_exceeded",
            )
            if fresh_ok and _is_duplicate_state(slot_key, fp, ts_vec):
                _record_decision(
                    frame_index=frame_idx,
                    timestamp_ms=frame_ts,
                    mechanism="parity",
                    slot_key=slot_key,
                    executed=False,
                    direction="none",
                    net_profit_usd=0.0,
                    gross_profit_usd=0.0,
                    fee_usd=0.0,
                    unwind_risk_usd=0.0,
                    net_bps=0.0,
                    reject_reason="unchanged_state",
                    details=res,
                )
            else:
                if fresh_ok:
                    _clear_executed_if_changed(slot_key, fp)
                if (
                    res["executable"]
                    and cooldown_ms > 0
                    and slot_key in last_trade_ts
                    and (frame_ts - last_trade_ts[slot_key]) < cooldown_ms
                ):
                    _record_decision(
                        frame_index=frame_idx,
                        timestamp_ms=frame_ts,
                        mechanism="parity",
                        slot_key=slot_key,
                        executed=False,
                        direction="none",
                        net_profit_usd=0.0,
                        gross_profit_usd=0.0,
                        fee_usd=0.0,
                        unwind_risk_usd=0.0,
                        net_bps=0.0,
                        reject_reason="cooldown_active",
                        details=res,
                    )
                elif res["executable"]:
                    last_executed_fp[slot_key] = fp
                    last_executed_ts_vec[slot_key] = ts_vec
                    last_trade_ts[slot_key] = frame_ts
                    _record_decision(
                        frame_index=frame_idx,
                        timestamp_ms=frame_ts,
                        mechanism="parity",
                        slot_key=slot_key,
                        executed=True,
                        direction=res["direction"],
                        net_profit_usd=res["net_profit_usd"],
                        gross_profit_usd=res["gross_profit_usd"],
                        fee_usd=res["total_fee_usd"],
                        unwind_risk_usd=0.0,
                        net_bps=res["net_bps"],
                        reject_reason=None,
                        details=res,
                    )
                else:
                    _record_decision(
                        frame_index=frame_idx,
                        timestamp_ms=frame_ts,
                        mechanism="parity",
                        slot_key=slot_key,
                        executed=False,
                        direction="none",
                        net_profit_usd=0.0,
                        gross_profit_usd=0.0,
                        fee_usd=0.0,
                        unwind_risk_usd=0.0,
                        net_bps=0.0,
                        reject_reason=res["reject_reason"],
                        details=res,
                    )

        # --- Mechanism 1B: Box Spread ---
        if box_spec is not None:
            c1 = _coerce_option_quote(box_spec["call_k1"])
            p1 = _coerce_option_quote(box_spec["put_k1"])
            c2 = _coerce_option_quote(box_spec["call_k2"])
            p2 = _coerce_option_quote(box_spec["put_k2"])
            tte = float(box_spec.get("tte_years", c1.expiry_years))
            slot_key = str(
                box_spec.get(
                    "slot_key",
                    f"box:{c1.underlying}:{c1.strike:g}:{c2.strike:g}:{tte:.6f}",
                )
            )
            fp = _box_fingerprint(c1, p1, c2, p2)
            ts_vec = (c1.timestamp_ms, p1.timestamp_ms, c2.timestamp_ms, p2.timestamp_ms)

            res = detect_box_spread_arb(
                c1,
                p1,
                c2,
                p2,
                tte_years=tte,
                cost_of_capital_apr=float(box_spec.get("cost_of_capital_apr", default_cap_apr)),
                size_contracts=float(box_spec.get("size_contracts", default_size)),
                max_skew_ms=int(box_spec.get("max_skew_ms", max_skew_ms)),
                spot_px=box_spec.get("spot_px"),
                min_profit_usd=min_profit_usd,
                now_ms=frame_ts,
                max_age_ms=max_quote_age_ms,
                cost_multiplier=cost_mult,
            )

            fresh_ok = res["reject_reason"] not in (
                "future_quote",
                "stale_quote",
                "timestamp_skew_exceeded",
            )
            if fresh_ok and _is_duplicate_state(slot_key, fp, ts_vec):
                _record_decision(
                    frame_index=frame_idx,
                    timestamp_ms=frame_ts,
                    mechanism="box",
                    slot_key=slot_key,
                    executed=False,
                    direction="none",
                    net_profit_usd=0.0,
                    gross_profit_usd=0.0,
                    fee_usd=0.0,
                    unwind_risk_usd=0.0,
                    net_bps=0.0,
                    reject_reason="unchanged_state",
                    details=res,
                )
            else:
                if fresh_ok:
                    _clear_executed_if_changed(slot_key, fp)
                if (
                    res["executable"]
                    and cooldown_ms > 0
                    and slot_key in last_trade_ts
                    and (frame_ts - last_trade_ts[slot_key]) < cooldown_ms
                ):
                    _record_decision(
                        frame_index=frame_idx,
                        timestamp_ms=frame_ts,
                        mechanism="box",
                        slot_key=slot_key,
                        executed=False,
                        direction="none",
                        net_profit_usd=0.0,
                        gross_profit_usd=0.0,
                        fee_usd=0.0,
                        unwind_risk_usd=0.0,
                        net_bps=0.0,
                        reject_reason="cooldown_active",
                        details=res,
                    )
                elif res["executable"]:
                    last_executed_fp[slot_key] = fp
                    last_executed_ts_vec[slot_key] = ts_vec
                    last_trade_ts[slot_key] = frame_ts
                    _record_decision(
                        frame_index=frame_idx,
                        timestamp_ms=frame_ts,
                        mechanism="box",
                        slot_key=slot_key,
                        executed=True,
                        direction=res["direction"],
                        net_profit_usd=res["net_arb_usd"],
                        gross_profit_usd=res["gross_arb_usd"],
                        fee_usd=res["total_fee_usd"],
                        unwind_risk_usd=0.0,
                        net_bps=res["net_bps"],
                        reject_reason=None,
                        details=res,
                    )
                else:
                    _record_decision(
                        frame_index=frame_idx,
                        timestamp_ms=frame_ts,
                        mechanism="box",
                        slot_key=slot_key,
                        executed=False,
                        direction="none",
                        net_profit_usd=0.0,
                        gross_profit_usd=0.0,
                        fee_usd=0.0,
                        unwind_risk_usd=0.0,
                        net_bps=0.0,
                        reject_reason=res["reject_reason"],
                        details=res,
                    )

        # --- Mechanism 2: Triangular L2 Cycle ---
        if tri_spec is not None:
            raw_legs = [_coerce_l2_leg(b) for b in tri_spec["cycle_books"]]
            chain_name = "->".join([lg.in_asset for lg in raw_legs] + [raw_legs[-1].out_asset])
            slot_key = str(tri_spec.get("slot_key", f"triangular:{chain_name}"))
            fp = _triangular_fingerprint(raw_legs)
            ts_vec = tuple(lg.timestamp_ms for lg in raw_legs)

            res = walk_triangular_cycle_l2(
                raw_legs,
                start_amount=float(tri_spec["start_amount"]),
                fee_bps_by_leg=tri_spec["fee_bps_by_leg"],
                max_skew_ms=int(tri_spec.get("max_skew_ms", max_skew_ms)),
                leg_drop_prob=float(tri_spec.get("leg_drop_prob", default_drop_prob)),
                optimize_size=bool(tri_spec.get("optimize_size", opt_tri_size)),
                require_full_requested_fill=bool(
                    tri_spec.get("require_full_requested_fill", req_full_tri)
                ),
                adverse_unwind_bps=float(tri_spec.get("adverse_unwind_bps", default_adv_bps)),
                min_profit=min_profit_usd,
                min_net_bps=min_net_bps,
                now_ms=frame_ts,
                max_age_ms=max_quote_age_ms,
                cost_multiplier=cost_mult,
            )

            fresh_ok = res["reject_reason"] not in (
                "future_quote",
                "stale_quote",
                "timestamp_skew_exceeded",
            )
            if fresh_ok and _is_duplicate_state(slot_key, fp, ts_vec):
                _record_decision(
                    frame_index=frame_idx,
                    timestamp_ms=frame_ts,
                    mechanism="triangular",
                    slot_key=slot_key,
                    executed=False,
                    direction="none",
                    net_profit_usd=0.0,
                    gross_profit_usd=0.0,
                    fee_usd=0.0,
                    unwind_risk_usd=0.0,
                    net_bps=0.0,
                    reject_reason="unchanged_state",
                    details=res,
                )
            else:
                if fresh_ok:
                    _clear_executed_if_changed(slot_key, fp)
                if (
                    res["executable"]
                    and cooldown_ms > 0
                    and slot_key in last_trade_ts
                    and (frame_ts - last_trade_ts[slot_key]) < cooldown_ms
                ):
                    _record_decision(
                        frame_index=frame_idx,
                        timestamp_ms=frame_ts,
                        mechanism="triangular",
                        slot_key=slot_key,
                        executed=False,
                        direction="none",
                        net_profit_usd=0.0,
                        gross_profit_usd=0.0,
                        fee_usd=0.0,
                        unwind_risk_usd=0.0,
                        net_bps=0.0,
                        reject_reason="cooldown_active",
                        details=res,
                    )
                elif res["executable"]:
                    last_executed_fp[slot_key] = fp
                    last_executed_ts_vec[slot_key] = ts_vec
                    last_trade_ts[slot_key] = frame_ts
                    _record_decision(
                        frame_index=frame_idx,
                        timestamp_ms=frame_ts,
                        mechanism="triangular",
                        slot_key=slot_key,
                        executed=True,
                        direction=chain_name,
                        net_profit_usd=res["net_profit"],
                        gross_profit_usd=res["gross_profit_before_fees"],
                        fee_usd=res["total_fee_cost"],
                        unwind_risk_usd=res["expected_unwind_cost"],
                        net_bps=res["net_bps"],
                        reject_reason=None,
                        details=res,
                    )
                else:
                    _record_decision(
                        frame_index=frame_idx,
                        timestamp_ms=frame_ts,
                        mechanism="triangular",
                        slot_key=slot_key,
                        executed=False,
                        direction="none",
                        net_profit_usd=0.0,
                        gross_profit_usd=0.0,
                        fee_usd=0.0,
                        unwind_risk_usd=0.0,
                        net_bps=0.0,
                        reject_reason=res["reject_reason"],
                        details=res,
                    )

    mean_net_bps = float(np.mean(traded_bps)) if traded_bps else 0.0
    return {
        "n_frames": len(frames),
        "n_opportunities_evaluated": n_evaluated,
        "n_trades": n_trades,
        "n_rejected": n_rejected,
        "n_skipped_unchanged": n_skipped_unchanged,
        "total_net_profit_usd": float(cum_net),
        "total_gross_profit_usd": float(total_gross),
        "total_fees_usd": float(total_fees),
        "total_unwind_risk_usd": float(total_unwind),
        "max_drawdown_usd": float(max_dd),
        "mean_net_bps": mean_net_bps,
        "trades_by_mechanism": trades_by_mech,
        "pnl_by_mechanism": {k: float(v) for k, v in pnl_by_mech.items()},
        "rejection_counts": rejection_counts,
        "decisions": decisions,
    }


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
    """Price a same-expiry European box using executable four-leg cash flows.

    Premium, fees and financing/collateral cost are exact Decimal USD
    per box, with strikes already normalized for the contract multiplier.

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

    def flag(key):
        value = snapshot[key]
        if type(value) is not bool:
            raise ValueError(key)
        return value

    try:
        styles = snapshot["option_styles"]
        if not isinstance(styles, (tuple, list)) or len(styles) != 4 or any(
            type(style) is not str or style != "european" for style in styles
        ):
            return {"allowed": False, "reason": "EUROPEAN_ONLY"}
        side = snapshot["box_side"]
        low = number("strike_low", 0)
        high = number("strike_high", 0)
        premium = number("premium_usd", 0)
        fees = number("fees_usd", 0)
        carry_cost = number("financing_cost_usd", 0)
        stress = number("box_stress_bp")
        o4_veto = flag("o4_veto")
        drift_veto = flag("drift_veto")
        if type(side) is not str or side not in ("BUY", "SELL") or not 0 < low < high:
            raise ValueError("box side or strikes")
        if drift_veto:
            return {"allowed": False, "reason": "DRIFT_BLOCKED"}
        if o4_veto:
            return {"allowed": False, "reason": "O4_VETO"}
        if stress >= 100:
            return {"allowed": False, "reason": "R2_BOX_STRESS"}
        payoff = high - low
        gross = payoff - premium if side == "BUY" else premium - payoff
        net = gross - fees - carry_cost
        return {
            "allowed": net > 0, "reason": "PASS" if net > 0 else "NONPOSITIVE_PARITY",
            "box_payoff_usd": payoff, "net_parity_usd": net,
            "size_multiplier": type(stress)("0.75" if stress >= 60 else "1"),
        }
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return {"allowed": False, "reason": "INVALID_TELEMETRY"}


# ---------------------------------------------------------------------------
# Wave 52-5: Fail-Closed Rust-Kernel Fast-Path (apex_core / core_bridge) +
#            Startup Self-Parity Canary + Exact Python Fallback +
#            Native Wave 33 Interoperability Metadata & Causal prefix_sha256 Proof
# ---------------------------------------------------------------------------
live_order_capable: bool = False
WAVE33_OVERLAY_MODULE: str = "synthetic_parity_arb"
WAVE33_OVERLAY_SCHEMA: str = "apex.wave33.synthetic_parity_arb.v1"
WAVE33_OVERLAY_EXECUTION_MODE: str = "PAPER_SHADOW_ONLY"
WAVE33_OVERLAY_LIVE_ORDER_CAPABLE: bool = False
RUST_KERNELS: Tuple[str, ...] = ("hl_alo", "jito_ev", "mc_sui_deepbook_clob")

_SPA_I64_MAX: int = (1 << 63) - 1
_SPA_I128_MIN: int = -(1 << 127)
_SPA_I128_MAX: int = (1 << 127) - 1
_SPA_U32_MAX: int = (1 << 32) - 1
_SPA_U128_MAX: int = (1 << 128) - 1
_SPA_MAX_SIG_FIGS: int = 36
_SPA_MAX_PRICE_DECIMALS: int = 8
_SPA_I64_DIGITS: int = 19
_SPA_MC_Q64_SHIFT: int = 64
_SPA_MC_FEE_PPM_DENOM: int = 1_000_000
_SPA_MC_MAX_LEVELS: int = 1_024

_SPA_BOUND_RUST_BRIDGE: List[Any] = [None]
_SPA_RUST_PARITY_CACHE: Dict[int, Tuple[Any, bool, str]] = {}

_SPA_SHA256_K: Tuple[int, ...] = (
    0x428A2F98, 0x71374491, 0xB5C0FBCF, 0xE9B5DBA5, 0x3956C25B, 0x59F111F1, 0x923F82A4, 0xAB1C5ED5,
    0xD807AA98, 0x12835B01, 0x243185BE, 0x550C7DC3, 0x72BE5D74, 0x80DEB1FE, 0x9BDC06A7, 0xC19BF174,
    0xE49B69C1, 0xEFBE4786, 0x0FC19DC6, 0x240CA1CC, 0x2DE92C6F, 0x4A7484AA, 0x5CB0A9DC, 0x76F988DA,
    0x983E5152, 0xA831C66D, 0xB00327C8, 0xBF597FC7, 0xC6E00BF3, 0xD5A79147, 0x06CA6351, 0x14292967,
    0x27B70A85, 0x2E1B2138, 0x4D2C6DFC, 0x53380D13, 0x650A7354, 0x766A0ABB, 0x81C2C92E, 0x92722C85,
    0xA2BFE8A1, 0xA81A664B, 0xC24B8B70, 0xC76C51A3, 0xD192E819, 0xD6990624, 0xF40E3585, 0x106AA070,
    0x19A4C116, 0x1E376C08, 0x2748774C, 0x34B0BCB5, 0x391C0CB3, 0x4ED8AA4A, 0x5B9CCA4F, 0x682E6FF3,
    0x748F82EE, 0x78A5636F, 0x84C87814, 0x8CC70208, 0x90BEFFFA, 0xA4506CEB, 0xBEF9A3F7, 0xC67178F2,
)


def _spa_pure_sha256_hex(raw_bytes: bytes) -> str:
    """Pure-Python FIPS 180-4 SHA-256 (bit-exact with stdlib sha256, zero extra imports)."""
    mask = 0xFFFFFFFF
    h0, h1, h2, h3 = 0x6A09E667, 0xBB67AE85, 0x3C6EF372, 0xA54FF53A
    h4, h5, h6, h7 = 0x510E527F, 0x9B05688C, 0x1F83D9AB, 0x5BE0CD19
    bit_len = len(raw_bytes) * 8
    msg = bytearray(raw_bytes)
    msg.append(0x80)
    while (len(msg) % 64) != 56:
        msg.append(0)
    msg.extend(bit_len.to_bytes(8, "big"))
    for offset in range(0, len(msg), 64):
        w = [int.from_bytes(msg[offset + 4 * i : offset + 4 * (i + 1)], "big") for i in range(16)]
        for i in range(16, 64):
            x0 = w[i - 15]
            s0 = ((x0 >> 7) | ((x0 << 25) & mask)) ^ ((x0 >> 18) | ((x0 << 14) & mask)) ^ (x0 >> 3)
            x1 = w[i - 2]
            s1 = ((x1 >> 17) | ((x1 << 15) & mask)) ^ ((x1 >> 19) | ((x1 << 13) & mask)) ^ (x1 >> 10)
            w.append((w[i - 16] + s0 + w[i - 7] + s1) & mask)
        a, b, c, d, e, f, g, h = h0, h1, h2, h3, h4, h5, h6, h7
        for i in range(64):
            s1 = ((e >> 6) | ((e << 26) & mask)) ^ ((e >> 11) | ((e << 21) & mask)) ^ ((e >> 25) | ((e << 7) & mask))
            ch = (e & f) ^ ((~e & mask) & g)
            t1 = (h + s1 + ch + _SPA_SHA256_K[i] + w[i]) & mask
            s0 = ((a >> 2) | ((a << 30) & mask)) ^ ((a >> 13) | ((a << 19) & mask)) ^ ((a >> 22) | ((a << 10) & mask))
            maj = (a & b) ^ (a & c) ^ (b & c)
            t2 = (s0 + maj) & mask
            h, g, f, e = g, f, e, (d + t1) & mask
            d, c, b, a = c, b, a, (t1 + t2) & mask
        h0, h1, h2, h3 = (h0 + a) & mask, (h1 + b) & mask, (h2 + c) & mask, (h3 + d) & mask
        h4, h5, h6, h7 = (h4 + e) & mask, (h5 + f) & mask, (h6 + g) & mask, (h7 + h) & mask
    return f"{h0:08x}{h1:08x}{h2:08x}{h3:08x}{h4:08x}{h5:08x}{h6:08x}{h7:08x}"


def _spa_canonical_str(obj: Any) -> str:
    if obj is None:
        return "null"
    if isinstance(obj, bool):
        return "true" if obj else "false"
    if isinstance(obj, (int, np.integer)):
        return str(int(obj))
    if isinstance(obj, (float, np.floating)):
        fv = float(obj)
        if not math.isfinite(fv):
            raise ValueError(f"Non-finite float in canonical encoding: {fv!r}")
        return repr(0.0 if fv == 0.0 else fv)
    if isinstance(obj, str):
        return repr(obj)
    if isinstance(obj, Mapping):
        items = ",".join(f"{repr(str(k))}:{_spa_canonical_str(obj[k])}" for k in sorted(obj, key=str))
        return "{" + items + "}"
    if isinstance(obj, (list, tuple)):
        return "[" + ",".join(_spa_canonical_str(v) for v in obj) + "]"
    return repr(str(obj))


def _spa_ceil_div(a: int, d: int) -> int:
    return -(-a // d)


def _spa_py_pairwise_sum(values: Sequence[float]) -> float:
    """Bit-for-bit Python twin of rust/apex-core/src/pynum.rs::pairwise_sum."""
    n = len(values)
    if n < 8:
        res = 0.0
        for x in values:
            res += x
        return res
    if n <= 128:
        r0, r1, r2, r3, r4, r5, r6, r7 = (
            values[0], values[1], values[2], values[3],
            values[4], values[5], values[6], values[7],
        )
        limit = n - (n % 8)
        i = 8
        while i < limit:
            r0 += values[i]
            r1 += values[i + 1]
            r2 += values[i + 2]
            r3 += values[i + 3]
            r4 += values[i + 4]
            r5 += values[i + 5]
            r6 += values[i + 6]
            r7 += values[i + 7]
            i += 8
        res = ((r0 + r1) + (r2 + r3)) + ((r4 + r5) + (r6 + r7))
        while i < n:
            res += values[i]
            i += 1
        return res
    n2 = n // 2
    n2 -= n2 % 8
    return _spa_py_pairwise_sum(values[:n2]) + _spa_py_pairwise_sum(values[n2:])


def _spa_parse_scaled_int(value: Any, name: str, decimals: int, *, allow_negative: bool = False) -> int:
    if isinstance(value, bool) or value is None or isinstance(value, (float, np.floating)):
        raise ValueError(f"{name} must be exact Decimal, int, or decimal string")
    cls = type(value)
    if isinstance(value, (int, np.integer)):
        s = str(int(value))
    elif (cls.__module__, cls.__name__) == ("decimal", "Decimal"):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite")
        s = format(value, "f")
    elif isinstance(value, str):
        s = value.strip()
    else:
        raise ValueError(f"{name} has unsupported exact numeric type {cls.__name__}")
    if not s:
        raise ValueError(f"{name} is empty")
    neg = False
    if s[0] in "+-":
        neg = s[0] == "-"
        s = s[1:]
    if not s:
        raise ValueError(f"{name} is invalid decimal text")
    exp = 0
    if "e" in s or "E" in s:
        idx = s.lower().find("e")
        mant, exp_s = s[:idx], s[idx + 1 :]
        exp = int(exp_s)
    else:
        mant = s
    if mant.count(".") > 1:
        raise ValueError(f"{name} has multiple decimal points")
    int_p, frac_p = mant.split(".", 1) if "." in mant else (mant, "")
    digits = int_p + frac_p
    if not digits or not digits.isdigit():
        raise ValueError(f"{name} is not valid decimal text")
    shift = decimals + exp - len(frac_p)
    raw = int(digits)
    if shift >= 0:
        scaled = raw * (10**shift)
    else:
        denom = 10 ** (-shift)
        if raw % denom != 0:
            raise ValueError(f"{name} has more than {decimals} fractional decimals")
        scaled = raw // denom
    out = -scaled if neg else scaled
    if not allow_negative and out < 0:
        raise ValueError(f"{name} must be non-negative")
    return out


def _spa_format_scaled_int(units: int, decimals: int) -> str:
    neg = units < 0
    mag = abs(units)
    scale = 10**decimals
    whole, frac = divmod(mag, scale)
    prefix = "-" if (neg and mag != 0) else ""
    if frac == 0:
        return f"{prefix}{whole}"
    return f"{prefix}{whole}.{frac:0{decimals}d}".rstrip("0")


def _spa_py_jito_ev(gross: int, c1: int, c2: int, c3: int, floor: int) -> Tuple[bool, int]:
    """Exact i128 Python twin of apex_core.eval_jito_ev_lamports."""
    for v in (gross, c1, c2, c3, floor):
        if isinstance(v, bool) or not isinstance(v, int) or v < _SPA_I128_MIN or v > _SPA_I128_MAX:
            return False, _SPA_I128_MIN
    if min(c1, c2, c3, floor) < 0:
        return False, _SPA_I128_MIN
    net = gross - c1 - c2 - c3
    if net <= _SPA_I128_MIN:
        return False, _SPA_I128_MIN
    return net > floor, net


def _spa_py_hl_alo_maker_price(
    best_bid: Any,
    best_ask: Any,
    is_buy: bool,
    tick: Any,
    sig_figs: int,
    max_decimals: int,
) -> str:
    """Bit-for-bit Python twin of apex_core.hl_alo_maker_price_str."""
    if not isinstance(is_buy, bool):
        raise ValueError("is_buy must be bool")
    if isinstance(sig_figs, bool) or not isinstance(sig_figs, int) or not (1 <= sig_figs <= _SPA_MAX_SIG_FIGS):
        raise ValueError(f"sig_figs must be int in 1..{_SPA_MAX_SIG_FIGS}")
    if (
        isinstance(max_decimals, bool)
        or not isinstance(max_decimals, int)
        or not (0 <= max_decimals <= _SPA_MAX_PRICE_DECIMALS)
    ):
        raise ValueError(f"max_decimals must be int in 0..{_SPA_MAX_PRICE_DECIMALS}")
    bid = _spa_parse_scaled_int(best_bid, "best_bid", _SPA_MAX_PRICE_DECIMALS)
    ask = _spa_parse_scaled_int(best_ask, "best_ask", _SPA_MAX_PRICE_DECIMALS)
    step_tick = _spa_parse_scaled_int(tick, "tick", _SPA_MAX_PRICE_DECIMALS)
    if min(bid, ask, step_tick) <= 0 or max(bid, ask, step_tick) > _SPA_I64_MAX:
        raise ValueError("prices and tick must be positive within i64 price bounds")
    if ask <= bid:
        raise ValueError("best_ask must be strictly greater than best_bid")
    decimals_step = 10 ** (_SPA_MAX_PRICE_DECIMALS - max_decimals)

    def _class_step(digits: int) -> int:
        fig_step = 10 ** min(max(digits - sig_figs, 0), _SPA_MAX_PRICE_DECIMALS)
        return math.lcm(step_tick, max(decimals_step, fig_step))

    snapped: Optional[int] = None
    if is_buy:
        for digits in range(len(str(bid)), 0, -1):
            top = min(bid, 10**digits - 1)
            q = top - (top % _class_step(digits))
            if q >= 10 ** (digits - 1):
                snapped = q
                break
        if snapped is None:
            raise ValueError("snapped price must be positive")
    else:
        for digits in range(len(str(ask)), _SPA_I64_DIGITS + 1):
            bottom = max(ask, 10 ** (digits - 1))
            st = _class_step(digits)
            q = bottom + ((-bottom) % st)
            if q < 10**digits:
                if q > _SPA_I64_MAX:
                    raise ValueError("snapped price out of range")
                snapped = q
                break
        if snapped is None:
            raise ValueError("snapped price out of range")
    return _spa_format_scaled_int(snapped, _SPA_MAX_PRICE_DECIMALS)


def _spa_req_uint(val: Any, name: str, hi: int) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, np.integer)):
        raise ValueError(f"{name} must be an integer")
    v = int(val)
    if not (0 <= v <= hi):
        raise ValueError(f"{name} out of range [0, {hi}]")
    return v


def _spa_normalize_clob_pool(
    levels: Sequence[Tuple[int, int]],
    sell_base: bool,
    taker_fee_ppm: int,
    lot_size: int,
    min_size: int,
) -> Tuple[Tuple[Tuple[int, int], ...], bool, int, int, int]:
    if not isinstance(sell_base, bool):
        raise ValueError("sell_base must be bool")
    if not isinstance(levels, (list, tuple)) or len(levels) > _SPA_MC_MAX_LEVELS:
        raise ValueError(f"levels must be sequence of <= {_SPA_MC_MAX_LEVELS} (price_q64, qty) pairs")
    norm_lvls: List[Tuple[int, int]] = []
    for item in levels:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError("each CLOB level must be a (price_q64, qty) pair")
        norm_lvls.append((_spa_req_uint(item[0], "price_q64", _SPA_U128_MAX), _spa_req_uint(item[1], "qty", _SPA_U128_MAX)))
    fee_u = _spa_req_uint(taker_fee_ppm, "taker_fee_ppm", _SPA_U32_MAX)
    lot_u = _spa_req_uint(lot_size, "lot_size", _SPA_U128_MAX)
    min_u = _spa_req_uint(min_size, "min_size", _SPA_U128_MAX)
    return tuple(norm_lvls), sell_base, fee_u, lot_u, min_u


def _spa_py_deepbook_clob_quote(
    amount: int,
    pool: Tuple[Tuple[Tuple[int, int], ...], bool, int, int, int],
) -> Tuple[int, int, int, int, int, bool]:
    """Bit-for-bit Python twin of apex_core.mc_sui_deepbook_clob_quote."""
    levels, sell_base, fee_rate, lot_size, min_size = pool
    if fee_rate >= _SPA_MC_FEE_PPM_DENOM:
        raise ValueError("taker_fee_ppm must be below 1,000,000")
    if lot_size == 0:
        raise ValueError("lot_size must be positive")
    if min_size == 0 or min_size < lot_size or min_size % lot_size != 0:
        raise ValueError("min_size must be a positive multiple of lot_size")
    prev: Optional[int] = None
    for price, qty in levels:
        if price == 0:
            raise ValueError("level price_q64 must be positive")
        if qty == 0 or qty % lot_size != 0:
            raise ValueError("level qty must be a positive multiple of lot_size")
        if prev is not None:
            ordered = price < prev if sell_base else price > prev
            if not ordered:
                raise ValueError("levels must be strictly monotonic in price for the swap direction")
        prev = price

    one = 1 << _SPA_MC_Q64_SHIFT
    if amount == 0:
        return 0, 0, 0, 0, 0, False
    if sell_base:
        total_raw_fee = _spa_ceil_div(amount * fee_rate, _SPA_MC_FEE_PPM_DENOM)
        if total_raw_fee > _SPA_U128_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        total_raw_base = amount - total_raw_fee
        if (total_raw_base // lot_size) * lot_size < min_size:
            raise ValueError("below min_size: order cannot fill DeepBook V3 minimum base size")
    remaining, used, fee, out, levels_used, last_price, base_filled_total = amount, 0, 0, 0, 0, 0, 0
    stopped_on_partial = False
    for price, qty in levels:
        max_in_net = qty if sell_base else _spa_ceil_div(qty * price, one)
        if max_in_net > _SPA_U128_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        max_fee = _spa_ceil_div(max_in_net * fee_rate, _SPA_MC_FEE_PPM_DENOM - fee_rate)
        if max_fee > _SPA_U128_MAX or max_in_net + max_fee > _SPA_U128_MAX:
            raise ValueError("overflow: a value does not fit its integer type")
        with_fee = max_in_net + max_fee
        if remaining >= with_fee:
            step_out = (qty * price) >> _SPA_MC_Q64_SHIFT if sell_base else qty
            if step_out > _SPA_U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            remaining -= with_fee
            used += with_fee
            fee += max_fee
            out += step_out
            base_filled_total += qty
            if out > _SPA_U128_MAX or base_filled_total > _SPA_U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            levels_used += 1
            last_price = price
            if remaining == 0:
                break
        else:
            raw_fee = _spa_ceil_div(remaining * fee_rate, _SPA_MC_FEE_PPM_DENOM)
            if raw_fee > _SPA_U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            net_in = remaining - raw_fee
            if sell_base:
                raw_base = min(net_in, qty)
            else:
                q_base = (net_in << _SPA_MC_Q64_SHIFT) // price
                if q_base > _SPA_U128_MAX:
                    raise ValueError("overflow: a value does not fit its integer type")
                raw_base = min(q_base, qty)
            base_filled = (raw_base // lot_size) * lot_size
            stopped_on_partial = True
            if base_filled == 0:
                break
            req_net = base_filled if sell_base else _spa_ceil_div(base_filled * price, one)
            if req_net > _SPA_U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            step_fee = _spa_ceil_div(req_net * fee_rate, _SPA_MC_FEE_PPM_DENOM - fee_rate)
            if step_fee > _SPA_U128_MAX or req_net + step_fee > _SPA_U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            step_used = req_net + step_fee
            if step_used > remaining:
                raise ValueError("internal: a proved invariant failed")
            step_out = (base_filled * price) >> _SPA_MC_Q64_SHIFT if sell_base else base_filled
            if step_out > _SPA_U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            remaining -= step_used
            used += step_used
            fee += step_fee
            out += step_out
            base_filled_total += base_filled
            if out > _SPA_U128_MAX or base_filled_total > _SPA_U128_MAX:
                raise ValueError("overflow: a value does not fit its integer type")
            levels_used += 1
            last_price = price
            break
    book_exhausted = (not stopped_on_partial) and remaining > 0
    if base_filled_total < min_size and (not book_exhausted or not sell_base):
        raise ValueError("DeepBook fill below min_size")
    return used, fee, out, levels_used, last_price, book_exhausted


def _spa_extract_rust_handles(bridge: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    """Inspect a bound apex.core_bridge object; return compiled Rust callables or reason."""
    if bridge is None:
        return None, "python: rust bridge not bound (call bind_rust_kernel_bridge(core_bridge))"
    try:
        avail_fn = getattr(bridge, "available", None)
        if not callable(avail_fn) or not avail_fn():
            return None, "python: apex_core not built or switched off (APEX_RUST_CORE=0)"
        core = getattr(bridge, "_core", None)
        speed_route = getattr(bridge, "_speed_route", None)
        mc_route = getattr(bridge, "_mc_route", None)
        if core is None or not callable(speed_route) or not callable(mc_route):
            return None, "python: bridge missing required apex_core routing interface"
        hl_alo_fn, hl_why = speed_route("hl_alo")
        if hl_alo_fn is None:
            return None, f"python: hl_alo route inactive ({hl_why})"
        jito_ev_fn, jito_why = speed_route("jito_ev")
        if jito_ev_fn is None:
            return None, f"python: jito_ev route inactive ({jito_why})"
        clob_fn, clob_why = mc_route("sui_deepbook_clob")
        if clob_fn is None:
            return None, f"python: mc_sui_deepbook_clob route inactive ({clob_why})"
        pw_sum_fn = getattr(core, "pairwise_sum", None)
        if not callable(pw_sum_fn):
            return None, "python: apex_core.pairwise_sum missing"
        ver_fn = getattr(bridge, "version", None)
        ver = ver_fn() if callable(ver_fn) else None
        return {
            "core": core,
            "pairwise_sum": pw_sum_fn,
            "hl_alo": hl_alo_fn,
            "jito_ev": jito_ev_fn,
            "clob": clob_fn,
            "rust_version": ver,
        }, "rust"
    except Exception as exc:
        return None, f"python: rust bridge inspection error ({type(exc).__name__})"


def verify_rust_kernel_parity(bridge: Any) -> Dict[str, Any]:
    """Run deterministic 0-tolerance startup self-parity canary across synthetic_parity_arb Rust kernels."""
    handles, why = _spa_extract_rust_handles(bridge)
    if handles is None:
        return {
            "parity_verified": False,
            "rust_kernel_used": False,
            "engine": "python",
            "kernels": list(RUST_KERNELS),
            "reason": why,
            "vectors_checked": 0,
        }
    vectors_checked = 0
    try:
        pw_vectors = (
            [],
            [25.1],
            [125.1, -100.0, -23.0, -0.2, -0.3],
            [10.0 * math.sin(i * 0.29) for i in range(40)],
            [1.0 + 0.001 * i for i in range(160)],
        )
        for vec in pw_vectors:
            buf = np.ascontiguousarray(np.asarray(vec, dtype=np.float64), dtype="<f8").tobytes()
            got = float(handles["pairwise_sum"](buf))
            exp = _spa_py_pairwise_sum(vec)
            vectors_checked += 1
            if got != exp:
                return {
                    "parity_verified": False,
                    "rust_kernel_used": False,
                    "engine": "python",
                    "kernels": list(RUST_KERNELS),
                    "reason": "python: parity canary mismatch on pairwise_sum",
                    "vectors_checked": vectors_checked,
                }

        alo_vectors = (
            ("2495.5", "2500.5", True, "0.5", 5, 2),
            ("2495.5", "2500.5", False, "0.5", 5, 2),
            ("99990.5", "100005.5", True, "0.5", 5, 1),
        )
        for bid_s, ask_s, is_buy, tick_s, sig_f, max_d in alo_vectors:
            got_s = str(handles["hl_alo"](bid_s, ask_s, is_buy, tick_s, sig_f, max_d))
            exp_s = _spa_py_hl_alo_maker_price(bid_s, ask_s, is_buy, tick_s, sig_f, max_d)
            vectors_checked += 1
            if got_s != exp_s:
                return {
                    "parity_verified": False,
                    "rust_kernel_used": False,
                    "engine": "python",
                    "kernels": list(RUST_KERNELS),
                    "reason": "python: parity canary mismatch on hl_alo",
                    "vectors_checked": vectors_checked,
                }

        ev_vectors = (
            (2_100_000, 200_000, 300_000, 0, 0),
            (500_000, 200_000, 300_000, 0, 0),
            (400_000, 200_000, 300_000, 50_000, 0),
        )
        for gross, c1, c2, c3, floor in ev_vectors:
            got_p, got_n = handles["jito_ev"](gross, c1, c2, c3, floor)
            exp_p, exp_n = _spa_py_jito_ev(gross, c1, c2, c3, floor)
            vectors_checked += 1
            if (bool(got_p), int(got_n)) != (exp_p, exp_n):
                return {
                    "parity_verified": False,
                    "rust_kernel_used": False,
                    "engine": "python",
                    "kernels": list(RUST_KERNELS),
                    "reason": "python: parity canary mismatch on jito_ev",
                    "vectors_checked": vectors_checked,
                }

        # 4. mc_sui_deepbook_clob Q64.64 level-walking parity
        q_one = 1 << _SPA_MC_Q64_SHIFT
        clob_vectors = (
            (500, ((2 * q_one, 300), (q_one, 400)), True, 500, 10, 10),
            (1_500, ((q_one, 500), (2 * q_one, 500)), False, 1_000, 10, 10),
        )
        for amt, lvls, sell_b, fee_ppm, lot_s, min_s in clob_vectors:
            pool = _spa_normalize_clob_pool(lvls, sell_b, fee_ppm, lot_s, min_s)
            got_t = tuple(handles["clob"](amt, pool))
            exp_t = _spa_py_deepbook_clob_quote(amt, pool)
            vectors_checked += 1
            if got_t != exp_t:
                return {
                    "parity_verified": False,
                    "rust_kernel_used": False,
                    "engine": "python",
                    "kernels": list(RUST_KERNELS),
                    "reason": "python: parity canary mismatch on mc_sui_deepbook_clob",
                    "vectors_checked": vectors_checked,
                }
    except Exception as exc:
        return {
            "parity_verified": False,
            "rust_kernel_used": False,
            "engine": "python",
            "kernels": list(RUST_KERNELS),
            "reason": f"python: parity canary exception ({type(exc).__name__})",
            "vectors_checked": vectors_checked,
        }

    return {
        "parity_verified": True,
        "rust_kernel_used": True,
        "engine": "rust",
        "rust_version": handles["rust_version"],
        "kernels": list(RUST_KERNELS),
        "reason": "rust",
        "vectors_checked": vectors_checked,
    }


def _spa_resolve_active_rust(
    rust_bridge: Any = None,
    use_rust: bool = True,
) -> Tuple[Optional[Dict[str, Any]], str]:
    if not isinstance(use_rust, bool):
        raise ValueError(f"use_rust must be bool, got {type(use_rust).__name__}")
    if not use_rust:
        return None, "python: exact fallback forced (use_rust=False)"
    bridge = rust_bridge if rust_bridge is not None else _SPA_BOUND_RUST_BRIDGE[0]
    handles, why = _spa_extract_rust_handles(bridge)
    if handles is None:
        return None, why
    core = handles["core"]
    cached = _SPA_RUST_PARITY_CACHE.get(id(core))
    if cached is not None and cached[0] is core:
        ok, reason = cached[1], cached[2]
    else:
        report = verify_rust_kernel_parity(bridge)
        ok = bool(report["parity_verified"])
        reason = str(report["reason"])
        _SPA_RUST_PARITY_CACHE[id(core)] = (core, ok, reason)
    if not ok:
        return None, reason
    return handles, "rust"


def bind_rust_kernel_bridge(bridge: Any) -> Dict[str, Any]:
    """Bind apex.core_bridge and execute mandatory startup self-parity check (fail-closed)."""
    if bridge is None:
        _SPA_BOUND_RUST_BRIDGE[0] = None
        return rust_kernel_status()
    report = verify_rust_kernel_parity(bridge)
    core = getattr(bridge, "_core", None)
    if core is not None:
        _SPA_RUST_PARITY_CACHE[id(core)] = (core, bool(report["parity_verified"]), str(report["reason"]))
    if report["parity_verified"]:
        _SPA_BOUND_RUST_BRIDGE[0] = bridge
    else:
        _SPA_BOUND_RUST_BRIDGE[0] = None
    return report


def unbind_rust_kernel_bridge() -> Dict[str, Any]:
    """Clear bound Rust bridge and parity cache (restoring exact Python fallback)."""
    _SPA_BOUND_RUST_BRIDGE[0] = None
    _SPA_RUST_PARITY_CACHE.clear()
    return rust_kernel_status()


def rust_kernel_status(rust_bridge: Any = None) -> Dict[str, Any]:
    """Report current synthetic_parity_arb Rust-kernel fast-path availability and parity status."""
    handles, reason = _spa_resolve_active_rust(rust_bridge=rust_bridge, use_rust=True)
    used = handles is not None
    return {
        "module": WAVE33_OVERLAY_MODULE,
        "engine": "rust" if used else "python",
        "rust_kernel_used": used,
        "rust_version": handles["rust_version"] if used else None,
        "kernels": list(RUST_KERNELS),
        "reason": reason,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def fast_parity_and_box_spread_kernel(
    *,
    best_bid: Any,
    best_ask: Any,
    is_buy: bool,
    tick: Any,
    strike_low: Any,
    strike_high: Any,
    box_premium_usd: Any,
    box_side: str = "BUY",
    option_fees_usd: Any = "0",
    financing_cost_usd: Any = "0",
    unwind_cost_usd: Any = "0",
    min_net_usd: Any = "0",
    tte_years: float = 0.25,
    sig_figs: int = 5,
    max_decimals: int = 6,
    rust_bridge: Any = None,
    use_rust: bool = True,
) -> Dict[str, Any]:
    """Rust-accelerated put-call-forward parity / box-rate spread EV & tick-snap kernel."""
    side_norm = str(box_side or "").strip().upper()
    if side_norm not in ("BUY", "SELL"):
        raise ValueError(f"box_side must be 'BUY' or 'SELL', got {box_side!r}")
    tte_f = _require_pos(tte_years, "tte_years")

    bid_u = _spa_parse_scaled_int(best_bid, "best_bid", _SPA_MAX_PRICE_DECIMALS)
    ask_u = _spa_parse_scaled_int(best_ask, "best_ask", _SPA_MAX_PRICE_DECIMALS)
    tick_u = _spa_parse_scaled_int(tick, "tick", _SPA_MAX_PRICE_DECIMALS)
    bid_s = _spa_format_scaled_int(bid_u, _SPA_MAX_PRICE_DECIMALS)
    ask_s = _spa_format_scaled_int(ask_u, _SPA_MAX_PRICE_DECIMALS)
    tick_s = _spa_format_scaled_int(tick_u, _SPA_MAX_PRICE_DECIMALS)

    low_u = _spa_parse_scaled_int(strike_low, "strike_low", 6, allow_negative=False)
    high_u = _spa_parse_scaled_int(strike_high, "strike_high", 6, allow_negative=False)
    prem_u = _spa_parse_scaled_int(box_premium_usd, "box_premium_usd", 6, allow_negative=False)
    if low_u <= 0 or high_u <= low_u or prem_u <= 0:
        raise ValueError("Require 0 < strike_low < strike_high and box_premium_usd > 0")
    fee_u = _spa_parse_scaled_int(option_fees_usd, "option_fees_usd", 6, allow_negative=False)
    fin_u = _spa_parse_scaled_int(financing_cost_usd, "financing_cost_usd", 6, allow_negative=False)
    unw_u = _spa_parse_scaled_int(unwind_cost_usd, "unwind_cost_usd", 6, allow_negative=False)
    floor_u = _spa_parse_scaled_int(min_net_usd, "min_net_usd", 6, allow_negative=False)

    payoff_u = high_u - low_u
    gross_u = (payoff_u - prem_u) if side_norm == "BUY" else (prem_u - payoff_u)

    handles, reason = _spa_resolve_active_rust(rust_bridge=rust_bridge, use_rust=use_rust)
    invoked: List[str] = []

    passive_price: Optional[str] = None
    if handles is not None:
        try:
            passive_price = str(handles["hl_alo"](bid_s, ask_s, bool(is_buy), tick_s, int(sig_figs), int(max_decimals)))
            invoked.append("hl_alo")
        except Exception:
            passive_price = None
    if passive_price is None:
        passive_price = _spa_py_hl_alo_maker_price(bid_s, ask_s, bool(is_buy), tick_s, int(sig_figs), int(max_decimals))

    parity_passed: Optional[bool] = None
    net_u: Optional[int] = None
    if handles is not None:
        try:
            p_raw, n_raw = handles["jito_ev"](gross_u, fee_u, fin_u, unw_u, floor_u)
            parity_passed, net_u = bool(p_raw), int(n_raw)
            invoked.append("jito_ev")
        except Exception:
            parity_passed = None
    if parity_passed is None or net_u is None:
        parity_passed, net_u = _spa_py_jito_ev(gross_u, fee_u, fin_u, unw_u, floor_u)

    leg_cashflows = [
        float(high_u) * 1e-6,
        -float(low_u) * 1e-6,
        -float(prem_u) * 1e-6 if side_norm == "BUY" else float(prem_u) * 1e-6,
    ]
    if side_norm == "SELL":
        leg_cashflows = [float(prem_u) * 1e-6, -float(high_u) * 1e-6, float(low_u) * 1e-6]
    gross_float_sum: Optional[float] = None
    if handles is not None:
        try:
            buf = np.ascontiguousarray(np.asarray(leg_cashflows, dtype=np.float64), dtype="<f8").tobytes()
            gross_float_sum = float(handles["pairwise_sum"](buf))
            invoked.append("pairwise_sum")
        except Exception:
            gross_float_sum = None
    if gross_float_sum is None:
        gross_float_sum = _spa_py_pairwise_sum(leg_cashflows)

    implied_box_rate_apr = math.log((float(payoff_u) * 1e-6) / (float(prem_u) * 1e-6)) / tte_f
    used_rust = "hl_alo" in invoked and "jito_ev" in invoked
    return {
        "module": WAVE33_OVERLAY_MODULE,
        "schema": WAVE33_OVERLAY_SCHEMA,
        "engine": "rust" if used_rust else "python",
        "rust_kernel_used": used_rust,
        "rust_kernels_invoked": invoked,
        "engine_reason": "rust" if used_rust else reason,
        "box_side": side_norm,
        "passive_price": passive_price,
        "box_payoff_usd": _spa_format_scaled_int(payoff_u, 6),
        "gross_parity_usd": _spa_format_scaled_int(gross_u, 6),
        "gross_cashflow_sum": gross_float_sum,
        "net_parity_uusd": int(net_u),
        "net_parity_usd": _spa_format_scaled_int(int(net_u), 6),
        "parity_passed": bool(parity_passed),
        "implied_box_rate_apr": float(implied_box_rate_apr),
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def fast_clob_level_walk_kernel(
    *,
    amount_in: int,
    levels: Sequence[Tuple[int, int]],
    sell_base: bool,
    taker_fee_ppm: int,
    lot_size: int = 1,
    min_size: int = 1,
    rust_bridge: Any = None,
    use_rust: bool = True,
) -> Dict[str, Any]:
    """Rust-accelerated Q64.64 CLOB L2 level-walk kernel (mc_sui_deepbook_clob) with exact Python twin."""
    amt_u = _spa_req_uint(amount_in, "amount_in", _SPA_U128_MAX)
    pool = _spa_normalize_clob_pool(levels, sell_base, taker_fee_ppm, lot_size, min_size)
    handles, reason = _spa_resolve_active_rust(rust_bridge=rust_bridge, use_rust=use_rust)

    used_rust = False
    raw_tuple: Optional[Tuple[int, int, int, int, int, bool]] = None
    if handles is not None:
        try:
            raw_tuple = tuple(handles["clob"](amt_u, pool))
            used_rust = True
        except Exception:
            raw_tuple = None
    if raw_tuple is None:
        raw_tuple = _spa_py_deepbook_clob_quote(amt_u, pool)

    used_in, fee_amt, out_amt, lvls_used, last_px, exhausted = raw_tuple
    return {
        "module": WAVE33_OVERLAY_MODULE,
        "schema": WAVE33_OVERLAY_SCHEMA,
        "engine": "rust" if used_rust else "python",
        "rust_kernel_used": used_rust,
        "rust_kernels_invoked": ["mc_sui_deepbook_clob"] if used_rust else [],
        "engine_reason": "rust" if used_rust else reason,
        "amount_in_used": int(used_in),
        "fee": int(fee_amt),
        "amount_out": int(out_amt),
        "levels_used": int(lvls_used),
        "last_price_q64": int(last_px),
        "book_exhausted": bool(exhausted),
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
    }


def prove_wave33_causality(
    frames: Optional[Sequence[Mapping[str, Any]]] = None,
    *,
    cutoff_index: Optional[int] = None,
    rust_bridge: Any = None,
    use_rust: bool = True,
) -> Dict[str, Any]:
    """Causal lookahead-shuffling ``prefix_sha256`` proof + leaky negative control."""
    base_ms = 1_796_000_000_000
    if frames is None:
        series: List[Dict[str, Any]] = [
            {
                "timestamp_ms": base_ms + i * 1_000,
                "best_bid": f"{2495 + i}.5",
                "best_ask": f"{2500 + i}.5",
                "strike_low": "100",
                "strike_high": f"{125 + (i % 4)}.1",
                "box_premium_usd": f"{23 + (i % 3)}",
                "option_fees_usd": "0.2",
                "financing_cost_usd": "0.3",
            }
            for i in range(10)
        ]
    else:
        series = [dict(f) for f in frames]
    if len(series) < 3:
        raise ValueError("prove_wave33_causality requires at least 3 frames")
    cut = len(series) // 2 if cutoff_index is None else int(cutoff_index)
    if not (0 <= cut <= len(series) - 2):
        raise ValueError(f"cutoff_index out of range: {cut}")

    mutated = [dict(f) for f in series]
    for idx_off, item in enumerate(reversed(mutated[cut + 1 :])):
        orig = series[cut + 1 + idx_off]
        shocked = dict(item)
        shocked["timestamp_ms"] = orig["timestamp_ms"]
        shocked["strike_high"] = "160.5"
        shocked["box_premium_usd"] = "21"
        mutated[cut + 1 + idx_off] = shocked

    _runtime_meta = {"engine", "rust_kernel_used", "rust_kernels_invoked", "engine_reason"}

    def _eval_series(seq: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        return [
            {
                k: v
                for k, v in fast_parity_and_box_spread_kernel(
                    best_bid=frame["best_bid"],
                    best_ask=frame["best_ask"],
                    is_buy=True,
                    tick="0.5",
                    strike_low=frame["strike_low"],
                    strike_high=frame["strike_high"],
                    box_premium_usd=frame["box_premium_usd"],
                    option_fees_usd=frame["option_fees_usd"],
                    financing_cost_usd=frame["financing_cost_usd"],
                    rust_bridge=rust_bridge,
                    use_rust=use_rust,
                ).items()
                if k not in _runtime_meta
            }
            for frame in seq
        ]

    base_out = _eval_series(series)
    mut_out = _eval_series(mutated)
    prefix_base = _spa_pure_sha256_hex(_spa_canonical_str(base_out[: cut + 1]).encode("utf-8"))
    prefix_mut = _spa_pure_sha256_hex(_spa_canonical_str(mut_out[: cut + 1]).encode("utf-8"))
    full_base = _spa_pure_sha256_hex(_spa_canonical_str(base_out).encode("utf-8"))
    full_mut = _spa_pure_sha256_hex(_spa_canonical_str(mut_out).encode("utf-8"))

    def _leaky_prefix(seq: Sequence[Mapping[str, Any]]) -> str:
        peak = max(_spa_parse_scaled_int(f["strike_high"], "strike_high", 6) for f in seq)
        scaled = [
            round(_spa_parse_scaled_int(f["strike_high"], "strike_high", 6) / max(peak, 1), 8)
            for f in seq[: cut + 1]
        ]
        return _spa_pure_sha256_hex(_spa_canonical_str(scaled).encode("utf-8"))

    leaky_base = _leaky_prefix(series)
    leaky_mut = _leaky_prefix(mutated)
    prefix_identical = prefix_base == prefix_mut
    full_changed = full_base != full_mut
    leak_detected = leaky_base != leaky_mut
    return {
        "schema": WAVE33_OVERLAY_SCHEMA,
        "module": WAVE33_OVERLAY_MODULE,
        "causal_invariant_holds": prefix_identical and full_changed,
        "prefix_identical": prefix_identical,
        "full_changed": full_changed,
        "negative_control_detects_lookahead": leak_detected,
        "proof_has_power": prefix_identical and full_changed and leak_detected,
        "cutoff_index": cut,
        "frame_count": len(series),
        "prefix_sha256": prefix_base,
        "full_base_sha256": full_base,
        "full_mutated_sha256": full_mut,
        "leaky_prefix_base_sha256": leaky_base,
        "leaky_prefix_mutated_sha256": leaky_mut,
    }
