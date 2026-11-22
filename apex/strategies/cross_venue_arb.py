"""Cross-venue perpetual funding arbitrage, L2 basis arbitrage, and multi-venue smart order router.

Why (docs/pending/CROSS_VENUE_ARB_SPEC.md; docs/GROUND_TRUTH.md §1.2, §5, §6):
  - Perpetual funding rates live on distinct venue settlement clocks (Hyperliquid 1h vs
    Binance/OKX/Bybit/Deribit 8h, with dynamic 4h/1h symbols on Binance). Comparing raw
    per-interval rates introduces up to an 8x error; every comparison must annualise each
    venue on its own clock via `apex.venue_profiles.annualised`.
  - Cross-venue hedges break catastrophically if either profitable leg is auto-deleveraged
    (`apex.adl.band_of(score) == "HIGH"`), so ADL risk must be gated strictly before entry.
  - Spot-perp and cross-venue basis arbitrage cannot be priced at mid quotes: walking real
    L2 ask/bid levels synchronously in matched base quantity exposes spread, book convexity,
    and thin-book partial fills honestly.
  - Splitting a parent order across multiple venues' L2 orderbooks by fee-adjusted effective
    marginal price solves the exact convex separable minimization problem subject to
    per-venue quantity/margin caps.

Pure causal Python (stdlib + numpy/pandas + read-only imports from apex.venue_profiles and
apex.adl). ZERO live network calls, ZERO signing/keys, ZERO ambient file I/O.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

from apex import adl
from apex import venue_profiles as vp

DEFAULT_SLIPPAGE_BP = 2.0
DEFAULT_ADL_WATCH_PENALTY_APR = 0.05
DEFAULT_MARGIN_FRACTION = 0.5
DEFAULT_MIN_NOTIONAL_USD = 10.0
DEFAULT_MAX_BOOK_AGE_MS = 5_000.0
DEFAULT_MAX_BOOK_SKEW_MS = 2_000.0
_EPS = 1e-12


@dataclass(frozen=True)
class VenueFundingQuote:
    """Single-venue perpetual funding quote for cross-venue carry evaluation.

    Sign convention (GROUND_TRUTH.md §1.1): positive `rate` means longs pay and shorts receive.
    If `interval_h` or `taker_bp` is None, the value is resolved from `apex.venue_profiles.PROFILES`.
    """

    rate: float
    interval_h: Optional[int] = None
    taker_bp: Optional[float] = None
    slippage_bp: float = DEFAULT_SLIPPAGE_BP
    isolated_only: bool = False


@dataclass(frozen=True)
class FundingArbOpportunity:
    """Evaluated cross-venue funding arbitrage pair (short `short_venue`, long `long_venue`)."""

    coin: str
    long_venue: str
    short_venue: str
    long_rate_raw: float
    short_rate_raw: float
    long_interval_h: int
    short_interval_h: int
    long_ann_rate: float
    short_ann_rate: float
    gross_ann_spread: float
    round_trip_cost_bp: float
    amortised_cost_ann: float
    borrow_drag_ann: float
    adl_penalty_ann: float
    net_ann_edge: float
    breakeven_days: float
    long_adl_score: float
    short_adl_score: float
    long_adl_band: str
    short_adl_band: str
    accepted: bool
    reject_reason: Optional[str]


@dataclass(frozen=True)
class L2Book:
    """Normalized L2 order book snapshot (bids descending, asks ascending)."""

    bids: Tuple[Tuple[float, float], ...]
    asks: Tuple[Tuple[float, float], ...]
    venue: str = ""
    timestamp_ms: Optional[int] = None


BookLike = Union[L2Book, Mapping[str, Sequence[Sequence[float]]]]


@dataclass(frozen=True)
class BasisArbResult:
    """Exact executable L2 depth-walk evaluation of a cross-venue / spot-perp basis trade."""

    coin: str
    size_usd: float
    filled_qty: float
    filled_buy_usd: float
    filled_sell_usd: float
    unfilled_usd: float
    fill_ratio: float
    is_partial: bool
    fully_filled: bool
    buy_vwap: float
    sell_vwap: float
    buy_mid: float
    sell_mid: float
    mid_basis_bps: float
    gross_bps: float
    buy_fee_bp: float
    sell_fee_bp: float
    transfer_penalty_bp: float
    buy_fee_usd: float
    sell_fee_usd: float
    transfer_penalty_usd: float
    total_cost_bps: float
    net_pnl_usd: float
    net_bps: float
    max_profitable_buy_usd: float
    executable: bool
    reject_reason: Optional[str]
    reject_reasons: Tuple[str, ...] = ()
    common_lot_size: Optional[float] = None
    book_age_ms: Optional[float] = None
    book_skew_ms: Optional[float] = None
    hedged_qty: float = 0.0
    unhedged_qty: float = 0.0
    unhedged_notional_usd: float = 0.0
    is_hedged: bool = True
    dropped_leg_unwind_cost_usd: float = 0.0
    expected_dropped_leg_risk_usd: float = 0.0
    leg_imbalance_qty: float = 0.0
    non_atomic_risk_flag: bool = False


@dataclass(frozen=True)
class VenueSlice:
    """Routed execution slice for one venue from `smart_route_order`."""

    venue: str
    qty: float
    notional_usd: float
    vwap: float
    fee_bp: float
    fee_usd: float
    all_in_usd: float
    all_in_price: float
    levels_consumed: int
    cap_qty: float
    capped: bool


@dataclass(frozen=True)
class SmartRouteResult:
    """Optimal multi-venue L2 order-routing plan and single-venue benchmark comparison."""

    side: str
    target_qty: float
    filled_qty: float
    unfilled_qty: float
    fully_filled: bool
    allocations: Dict[str, VenueSlice]
    total_notional_usd: float
    total_fee_usd: float
    total_all_in_usd: float
    blended_vwap: float
    effective_all_in_price: float
    reference_best_price: float
    impact_bps: float
    all_in_cost_bps: float
    best_single_venue: Optional[str]
    best_single_venue_all_in_price: Optional[float]
    savings_vs_best_single_bps: Optional[float]

    @property
    def active_allocations(self) -> Dict[str, VenueSlice]:
        return {v: s for v, s in self.allocations.items() if s.qty > 0.0}


# ---------------------------------------------------------------------------
# 1. Venue-clock funding annualisation & funding-arb evaluator
# ---------------------------------------------------------------------------


def _validate_interval_h(interval_h: float, context: str = "") -> int:
    try:
        ih = float(interval_h)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{context}interval_h must be numeric, got {interval_h!r}") from exc
    if not math.isfinite(ih) or ih <= 0.0 or abs(ih - round(ih)) > 1e-12:
        raise ValueError(f"{context}interval_h must be a positive integer divisor of 24, got {interval_h!r}")
    k = int(round(ih))
    if 24 % k != 0:
        raise ValueError(f"{context}a funding interval must divide 24 hours, got {k}")
    return k


def annualised_funding(rate: float, interval_h: float) -> float:
    """Annualise a per-interval funding rate on its own venue clock (reuses `venue_profiles.annualised`).

    Formula: `rate * (24 / interval_h) * 365`, where `interval_h` must be a positive integer divisor of 24.
    Never compare raw per-interval rates across venues with different funding clocks.
    """
    try:
        r = float(rate)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"rate must be numeric, got {rate!r}") from exc
    if not math.isfinite(r):
        raise ValueError(f"rate must be finite, got {rate!r}")
    k = _validate_interval_h(interval_h)
    return vp.annualised(r, k)


def _resolve_profile_interval(venue: str, override: Optional[float]) -> int:
    if override is not None:
        return _validate_interval_h(override, context=f"{venue}: ")
    if venue in vp.PROFILES and vp.PROFILES[venue].interval_h is not None:
        return _validate_interval_h(vp.PROFILES[venue].interval_h, context=f"{venue}: ")
    raise ValueError(f"{venue}: interval_h not provided and venue has no default funding interval")


def _resolve_profile_taker_bp(venue: str, override: Optional[float]) -> float:
    if override is not None:
        val = float(override)
    elif venue in vp.PROFILES:
        val = float(vp.PROFILES[venue].taker_bp)
    else:
        raise ValueError(f"{venue}: taker_bp not provided and venue is not in apex.venue_profiles.PROFILES")
    if not math.isfinite(val) or val < 0.0:
        raise ValueError(f"{venue}: taker_bp must be finite and >= 0, got {val!r}")
    return val


def _parse_funding_quote(
    venue: str,
    raw: Union[VenueFundingQuote, Mapping[str, Any]],
) -> Tuple[float, int, float, float]:
    if isinstance(raw, VenueFundingQuote):
        rate = float(raw.rate)
        interval_h = _resolve_profile_interval(venue, raw.interval_h)
        taker_bp = _resolve_profile_taker_bp(venue, raw.taker_bp)
        slippage_bp = float(raw.slippage_bp)
    elif isinstance(raw, Mapping):
        if "rate" not in raw:
            raise ValueError(f"{venue}: funding quote mapping missing required key 'rate'")
        rate = float(raw["rate"])
        interval_h = _resolve_profile_interval(venue, raw.get("interval_h"))
        taker_bp = _resolve_profile_taker_bp(venue, raw.get("taker_bp"))
        slippage_bp = float(raw.get("slippage_bp", DEFAULT_SLIPPAGE_BP))
    else:
        raise TypeError(f"{venue}: expected VenueFundingQuote or mapping, got {type(raw).__name__}")
    if not math.isfinite(rate):
        raise ValueError(f"{venue}: rate must be finite, got {rate!r}")
    if not math.isfinite(slippage_bp) or slippage_bp < 0.0:
        raise ValueError(f"{venue}: slippage_bp must be finite and >= 0, got {slippage_bp!r}")
    return rate, interval_h, taker_bp, slippage_bp


def _resolve_adl_score(
    adl_scores: Optional[Mapping[Any, Any]],
    venue: str,
    coin: str,
    side: str,
) -> float:
    if not adl_scores:
        return 0.0
    val = None
    for key in ((venue, coin, side), (venue, side), (venue, coin), venue):
        if key in adl_scores:
            val = adl_scores[key]
            break
    if val is None:
        return 0.0
    if isinstance(val, Mapping):
        score = adl.adl_priority(
            mark_price=float(val.get("mark_price", 0.0)),
            entry_price=float(val.get("entry_price", 0.0)),
            notional=float(val.get("notional", 0.0)),
            account_value=float(val.get("account_value", 0.0)),
            upnl=float(val.get("upnl", 1.0)),
            side=str(val.get("side", side)),
        )
    else:
        score = float(val)
    if not math.isfinite(score) or score < 0.0:
        raise ValueError(f"{venue}: ADL score must be finite and >= 0, got {val!r}")
    return score


def _adl_watch_penalty(
    score: float,
    *,
    watch: float,
    high: float,
    watch_penalty_apr: float,
) -> float:
    if score < watch:
        return 0.0
    if score >= high:
        return watch_penalty_apr
    frac = (score - watch) / (high - watch)
    return watch_penalty_apr * (0.5 + 0.5 * frac)


def evaluate_funding_arb(
    coin: str,
    venue_quotes: Mapping[str, Union[VenueFundingQuote, Mapping[str, Any]]],
    hold_days: float = 7.0,
    borrow_apr: float = 0.0,
    adl_scores: Optional[Mapping[Any, Any]] = None,
    *,
    adl_watch_penalty_apr: float = DEFAULT_ADL_WATCH_PENALTY_APR,
    margin_fraction: float = DEFAULT_MARGIN_FRACTION,
    adl_high: float = adl.ADL_HIGH,
    adl_watch: float = adl.ADL_WATCH,
    include_rejected: bool = False,
) -> List[FundingArbOpportunity]:
    """Evaluate and rank cross-venue perpetual funding arbitrage pairs for one coin.

    Each pair shorts `short_venue` and longs `long_venue` (since positive funding means longs
    pay and shorts receive). Rates are strictly annualised on each venue's own funding clock,
    charged 2x round-trip taker+slippage (open+close on both legs), cross-venue collateral
    borrow drag `(2 * margin_fraction) * borrow_apr`, and verified ADL priority checks via
    `apex.adl`. Pairs with `net_ann_edge <= 0` or either leg in ADL band `"HIGH"` are strictly
    rejected (omitted unless `include_rejected=True`).
    """
    hold_d = float(hold_days)
    borrow = float(borrow_apr)
    m_frac = float(margin_fraction)
    watch_pen = float(adl_watch_penalty_apr)
    if not math.isfinite(hold_d) or hold_d <= 0.0:
        raise ValueError(f"hold_days must be finite and > 0, got {hold_days!r}")
    if not math.isfinite(borrow) or borrow < 0.0:
        raise ValueError(f"borrow_apr must be finite and >= 0, got {borrow_apr!r}")
    if not math.isfinite(m_frac) or m_frac < 0.0:
        raise ValueError(f"margin_fraction must be finite and >= 0, got {margin_fraction!r}")
    if not math.isfinite(watch_pen) or watch_pen < 0.0:
        raise ValueError(f"adl_watch_penalty_apr must be finite and >= 0, got {adl_watch_penalty_apr!r}")
    if not (0.0 <= adl_watch < adl_high):
        raise ValueError(f"require 0 <= adl_watch < adl_high, got watch={adl_watch!r}, high={adl_high!r}")

    parsed: Dict[str, Tuple[float, int, float, float, float]] = {}
    for venue in sorted(venue_quotes.keys()):
        rate, ih, taker_bp, slip_bp = _parse_funding_quote(venue, venue_quotes[venue])
        ann = annualised_funding(rate, ih)
        parsed[venue] = (rate, ih, taker_bp, slip_bp, ann)

    venues = sorted(parsed.keys())
    if len(venues) < 2:
        return []

    borrow_drag = (2.0 * m_frac) * borrow
    results: List[FundingArbOpportunity] = []

    for short_v in venues:
        s_rate, s_ih, s_taker, s_slip, s_ann = parsed[short_v]
        s_adl = _resolve_adl_score(adl_scores, short_v, coin, "short")
        s_band = adl.band_of(s_adl, high=adl_high, watch=adl_watch)

        for long_v in venues:
            if long_v == short_v:
                continue
            l_rate, l_ih, l_taker, l_slip, l_ann = parsed[long_v]
            l_adl = _resolve_adl_score(adl_scores, long_v, coin, "long")
            l_band = adl.band_of(l_adl, high=adl_high, watch=adl_watch)

            gross_ann = s_ann - l_ann
            rt_cost_bp = 2.0 * (s_taker + s_slip) + 2.0 * (l_taker + l_slip)
            amort_cost_ann = (rt_cost_bp * 1e-4 / hold_d) * 365.0
            adl_pen = (
                _adl_watch_penalty(s_adl, watch=adl_watch, high=adl_high, watch_penalty_apr=watch_pen)
                + _adl_watch_penalty(l_adl, watch=adl_watch, high=adl_high, watch_penalty_apr=watch_pen)
            )
            steady_carry = gross_ann - borrow_drag - adl_pen
            net_edge = steady_carry - amort_cost_ann
            breakeven_d = (365.0 * rt_cost_bp * 1e-4 / steady_carry) if steady_carry > 0.0 else math.inf

            if s_band == "HIGH" or l_band == "HIGH":
                accepted = False
                reason: Optional[str] = "adl_high"
            elif net_edge <= 0.0:
                accepted = False
                reason = "non_positive_net_edge"
            else:
                accepted = True
                reason = None

            opp = FundingArbOpportunity(
                coin=str(coin),
                long_venue=long_v,
                short_venue=short_v,
                long_rate_raw=l_rate,
                short_rate_raw=s_rate,
                long_interval_h=l_ih,
                short_interval_h=s_ih,
                long_ann_rate=l_ann,
                short_ann_rate=s_ann,
                gross_ann_spread=gross_ann,
                round_trip_cost_bp=rt_cost_bp,
                amortised_cost_ann=amort_cost_ann,
                borrow_drag_ann=borrow_drag,
                adl_penalty_ann=adl_pen,
                net_ann_edge=net_edge,
                breakeven_days=breakeven_d,
                long_adl_score=l_adl,
                short_adl_score=s_adl,
                long_adl_band=l_band,
                short_adl_band=s_band,
                accepted=accepted,
                reject_reason=reason,
            )
            if accepted or include_rejected:
                results.append(opp)

    results.sort(key=lambda o: (not o.accepted, -o.net_ann_edge, o.round_trip_cost_bp, o.short_venue, o.long_venue))
    return results


# ---------------------------------------------------------------------------
# 2. L2 orderbook normalization & executable basis / spot-perp arb evaluator
# ---------------------------------------------------------------------------


_BASIS_STRUCTURAL_REJECTIONS = frozenset(
    {
        "missing_timestamp",
        "future_book_timestamp",
        "stale_book",
        "book_timestamp_skew",
        "no_liquidity",
        "below_lot_size",
        "below_min_notional",
        "dropped_hedge_leg",
        "partial_hedge",
        "partial_fill",
        "unhedged_unwind_unresolved",
    }
)


def _validate_optional_timestamp_ms(ts: Any, context: str) -> Optional[int]:
    if ts is None:
        return None
    if isinstance(ts, bool):
        raise ValueError(f"{context}: timestamp_ms must be numeric, got {ts!r}")
    try:
        val = float(ts)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{context}: timestamp_ms must be numeric, got {ts!r}") from exc
    if not math.isfinite(val):
        raise ValueError(f"{context}: timestamp_ms must be finite, got {ts!r}")
    return int(round(val))


def _resolve_common_lot_size(
    lot_size: Optional[float],
    buy_lot_size: Optional[float],
    sell_lot_size: Optional[float],
) -> Optional[Fraction]:
    """Compute exact common base-quantity step (rational LCM) across venue lot sizes."""
    steps: List[Fraction] = []
    for name, raw in (
        ("lot_size", lot_size),
        ("buy_lot_size", buy_lot_size),
        ("sell_lot_size", sell_lot_size),
    ):
        if raw is None:
            continue
        if isinstance(raw, bool):
            raise ValueError(f"{name} must be finite and > 0, got {raw!r}")
        val = float(raw)
        if not math.isfinite(val) or val <= 0.0:
            raise ValueError(f"{name} must be finite and > 0, got {raw!r}")
        frac = Fraction(str(val))
        if frac <= 0:
            raise ValueError(f"{name} must be > 0, got {raw!r}")
        steps.append(frac)

    if not steps:
        return None

    common = steps[0]
    for step in steps[1:]:
        num_lcm = (common.numerator * step.numerator) // math.gcd(common.numerator, step.numerator)
        den_gcd = math.gcd(common.denominator, step.denominator)
        common = Fraction(num_lcm, den_gcd)
    return common


def _walk_levels_exact_qty(
    levels: Tuple[Tuple[float, float], ...],
    qty: float,
) -> Tuple[float, float, bool]:
    """Walk sorted L2 levels for exact base quantity `qty`. Returns (filled_qty, notional_usd, full_fill)."""
    if qty <= 0.0 or not levels:
        return 0.0, 0.0, qty <= 0.0
    rem = float(qty)
    filled = 0.0
    notional = 0.0
    tol = 1e-12 * max(1.0, qty)
    for px, sz in levels:
        if rem <= tol:
            break
        take = min(rem, sz)
        filled += take
        notional += px * take
        rem -= take
    return filled, notional, rem <= tol


def _max_qty_for_notional(levels: Tuple[Tuple[float, float], ...], budget_usd: float) -> float:
    """Maximum base quantity fillable against `levels` within `budget_usd` notional."""
    rem_usd = float(budget_usd)
    qty = 0.0
    for px, sz in levels:
        if rem_usd <= _EPS:
            break
        take = min(sz, rem_usd / px)
        qty += take
        rem_usd = max(0.0, rem_usd - px * take)
    return qty


def _unwind_long_on_bids(
    bids: Tuple[Tuple[float, float], ...],
    qty_to_unwind: float,
    pro_rata_entry_cost_with_fee: float,
    reference_px: float,
    fee_rate: float,
    adverse_bp: float,
) -> float:
    """Exact L2 cost to flatten an unhedged long position back into `bids` (inf if depth exhausted)."""
    if qty_to_unwind <= _EPS:
        return 0.0
    filled, proceeds, full = _walk_levels_exact_qty(bids, qty_to_unwind)
    if not full or filled <= 0.0:
        return math.inf
    exit_fee = proceeds * fee_rate
    net_proceeds = proceeds - exit_fee
    adverse_usd = (qty_to_unwind * reference_px) * (adverse_bp * 1e-4)
    return float(max(0.0, pro_rata_entry_cost_with_fee - net_proceeds) + adverse_usd)


def normalize_l2_book(book: BookLike, venue: str = "") -> L2Book:
    """Validate and canonically sort an L2 orderbook (bids descending, asks ascending)."""
    if isinstance(book, L2Book):
        raw_bids = book.bids
        raw_asks = book.asks
        v_name = book.venue or venue
        ts = _validate_optional_timestamp_ms(book.timestamp_ms, v_name or "book")
    elif isinstance(book, Mapping):
        raw_bids = book.get("bids", ())
        raw_asks = book.get("asks", ())
        v_name = str(book.get("venue", venue))
        ts = _validate_optional_timestamp_ms(book.get("timestamp_ms"), v_name or "book")
    else:
        raise TypeError(f"expected L2Book or mapping with 'bids'/'asks', got {type(book).__name__}")

    def _clean(levels: Sequence[Sequence[float]], *, reverse: bool, side_name: str) -> Tuple[Tuple[float, float], ...]:
        out: List[Tuple[float, float]] = []
        for lvl in levels:
            if len(lvl) < 2:
                raise ValueError(f"{v_name or 'book'} {side_name} level must have (price, size), got {lvl!r}")
            px = float(lvl[0])
            qty = float(lvl[1])
            if not math.isfinite(px) or px <= 0.0:
                raise ValueError(f"{v_name or 'book'} {side_name} price must be finite and > 0, got {px!r}")
            if not math.isfinite(qty) or qty < 0.0:
                raise ValueError(f"{v_name or 'book'} {side_name} size must be finite and >= 0, got {qty!r}")
            if qty > 0.0:
                out.append((px, qty))
        out.sort(key=lambda x: x[0], reverse=reverse)
        return tuple(out)

    bids = _clean(raw_bids, reverse=True, side_name="bids")
    asks = _clean(raw_asks, reverse=False, side_name="asks")
    if bids and asks and bids[0][0] >= asks[0][0]:
        raise ValueError(
            f"{v_name or 'book'}: crossed L2 book (best_bid={bids[0][0]} >= best_ask={asks[0][0]})"
        )
    return L2Book(bids=bids, asks=asks, venue=v_name, timestamp_ms=ts)


def _book_mid(book: L2Book) -> float:
    if book.bids and book.asks:
        return 0.5 * (book.bids[0][0] + book.asks[0][0])
    return math.nan


def evaluate_basis_arb(
    coin: str,
    buy_book: BookLike,
    sell_book: BookLike,
    buy_fee_bp: float,
    sell_fee_bp: float,
    size_usd: float,
    transfer_penalty_bp: float = 0.0,
    *,
    as_of_ms: Optional[int] = None,
    max_age_ms: Optional[float] = DEFAULT_MAX_BOOK_AGE_MS,
    max_skew_ms: Optional[float] = DEFAULT_MAX_BOOK_SKEW_MS,
    max_future_skew_ms: float = 0.0,
    require_timestamps: bool = False,
    lot_size: Optional[float] = None,
    buy_lot_size: Optional[float] = None,
    sell_lot_size: Optional[float] = None,
    min_notional_usd: float = DEFAULT_MIN_NOTIONAL_USD,
    buy_min_notional_usd: Optional[float] = None,
    sell_min_notional_usd: Optional[float] = None,
    require_full_fill: bool = False,
    hedge_fill_ratio: float = 1.0,
    leg_fail_prob: float = 0.0,
    leg_adverse_bp: float = 0.0,
) -> BasisArbResult:
    """Evaluate a delta-neutral cross-venue / spot-perp basis arbitrage by walking real L2 levels.

    Buys base quantity against `buy_book.asks` and simultaneously sells the EXACT same base
    quantity against `sell_book.bids` up to `size_usd` of buy notional (NO mid fills).
    Enforces book freshness (`as_of_ms`, `max_age_ms`), cross-venue timestamp skew
    (`max_skew_ms`), common lot-size quantization (`lot_size` / `buy_lot_size` / `sell_lot_size`),
    minimum notional on BOTH legs (`min_notional_usd`), and explicit non-atomic dropped-leg /
    partial-hedge risk reporting (`hedge_fill_ratio`, `leg_fail_prob`, `require_full_fill`).
    """
    sz = float(size_usd)
    bf = float(buy_fee_bp)
    sf = float(sell_fee_bp)
    tp = float(transfer_penalty_bp)
    if not math.isfinite(sz) or sz <= 0.0:
        raise ValueError(f"size_usd must be finite and > 0, got {size_usd!r}")
    if not math.isfinite(bf) or bf < 0.0 or bf >= 10_000.0:
        raise ValueError(f"buy_fee_bp must be finite in [0, 10000), got {buy_fee_bp!r}")
    if not math.isfinite(sf) or sf < 0.0 or sf >= 10_000.0:
        raise ValueError(f"sell_fee_bp must be finite in [0, 10000), got {sell_fee_bp!r}")
    if not math.isfinite(tp) or tp < 0.0:
        raise ValueError(f"transfer_penalty_bp must be finite and >= 0, got {transfer_penalty_bp!r}")

    as_of = _validate_optional_timestamp_ms(as_of_ms, "as_of_ms")
    if max_age_ms is not None:
        max_age = float(max_age_ms)
        if not math.isfinite(max_age) or max_age < 0.0:
            raise ValueError(f"max_age_ms must be finite and >= 0, got {max_age_ms!r}")
    else:
        max_age = None
    if max_skew_ms is not None:
        max_skew = float(max_skew_ms)
        if not math.isfinite(max_skew) or max_skew < 0.0:
            raise ValueError(f"max_skew_ms must be finite and >= 0, got {max_skew_ms!r}")
    else:
        max_skew = None
    max_fut = float(max_future_skew_ms)
    if not math.isfinite(max_fut) or max_fut < 0.0:
        raise ValueError(f"max_future_skew_ms must be finite and >= 0, got {max_future_skew_ms!r}")

    eff_buy_min = float(min_notional_usd if buy_min_notional_usd is None else buy_min_notional_usd)
    eff_sell_min = float(min_notional_usd if sell_min_notional_usd is None else sell_min_notional_usd)
    if not math.isfinite(eff_buy_min) or eff_buy_min < 0.0:
        raise ValueError(f"buy_min_notional_usd must be finite and >= 0, got {eff_buy_min!r}")
    if not math.isfinite(eff_sell_min) or eff_sell_min < 0.0:
        raise ValueError(f"sell_min_notional_usd must be finite and >= 0, got {eff_sell_min!r}")

    h_ratio = float(hedge_fill_ratio)
    if not math.isfinite(h_ratio) or not (0.0 <= h_ratio <= 1.0):
        raise ValueError(f"hedge_fill_ratio must be in [0, 1], got {hedge_fill_ratio!r}")
    l_fail = float(leg_fail_prob)
    if not math.isfinite(l_fail) or not (0.0 <= l_fail <= 1.0):
        raise ValueError(f"leg_fail_prob must be in [0, 1], got {leg_fail_prob!r}")
    l_adv_bp = float(leg_adverse_bp)
    if not math.isfinite(l_adv_bp) or l_adv_bp < 0.0:
        raise ValueError(f"leg_adverse_bp must be finite and >= 0, got {leg_adverse_bp!r}")

    common_lot_frac = _resolve_common_lot_size(lot_size, buy_lot_size, sell_lot_size)
    common_lot_f: Optional[float] = float(common_lot_frac) if common_lot_frac is not None else None

    b_book = normalize_l2_book(buy_book, venue="buy_book")
    s_book = normalize_l2_book(sell_book, venue="sell_book")

    reasons: List[str] = []
    b_ts = b_book.timestamp_ms
    s_ts = s_book.timestamp_ms
    book_age_ms: Optional[float] = None
    book_skew_ms: Optional[float] = None

    missing_ts = (b_ts is None or s_ts is None) and (
        as_of is not None or require_timestamps or (b_ts is not None) != (s_ts is not None)
    )
    if missing_ts:
        reasons.append("missing_timestamp")

    if b_ts is not None and s_ts is not None:
        book_skew_ms = float(abs(b_ts - s_ts))
        if max_skew is not None and book_skew_ms > max_skew:
            reasons.append("book_timestamp_skew")

    if as_of is not None:
        ages: List[float] = []
        if b_ts is not None:
            ages.append(float(as_of - b_ts))
        if s_ts is not None:
            ages.append(float(as_of - s_ts))
        if ages:
            min_age = min(ages)
            max_obs_age = max(ages)
            if min_age < -max_fut:
                book_age_ms = min_age
                reasons.append("future_book_timestamp")
            else:
                book_age_ms = max_obs_age
                if max_age is not None and max_obs_age > max_age:
                    reasons.append("stale_book")
        else:
            book_age_ms = math.nan

    timestamp_invalid = len(reasons) > 0

    buy_mid = _book_mid(b_book)
    sell_mid = _book_mid(s_book)
    mid_basis_bps = (
        ((sell_mid - buy_mid) / buy_mid) * 1e4
        if (math.isfinite(buy_mid) and math.isfinite(sell_mid) and buy_mid > 0.0)
        else math.nan
    )

    f_buy = bf * 1e-4
    f_sell = sf * 1e-4
    p_xfer = tp * 1e-4

    # Synchronous L2 depth walk in matched base quantity up to `size_usd` buy notional
    asks = b_book.asks
    bids = s_book.bids
    i, j = 0, 0
    rem_ask = asks[0][1] if asks else 0.0
    rem_bid = bids[0][1] if bids else 0.0
    rem_budget = sz

    filled_qty = 0.0
    filled_buy_usd = 0.0
    filled_sell_usd = 0.0

    while i < len(asks) and j < len(bids) and rem_budget > _EPS:
        ask_px = asks[i][0]
        bid_px = bids[j][0]
        max_qty_budget = rem_budget / ask_px
        dq = min(rem_ask, rem_bid, max_qty_budget)
        if dq <= 0.0:
            break
        buy_notional = ask_px * dq
        sell_notional = bid_px * dq
        filled_qty += dq
        filled_buy_usd += buy_notional
        filled_sell_usd += sell_notional
        rem_budget = max(0.0, sz - filled_buy_usd)
        rem_ask -= dq
        rem_bid -= dq
        if rem_ask <= _EPS:
            i += 1
            rem_ask = asks[i][1] if i < len(asks) else 0.0
        if rem_bid <= _EPS:
            j += 1
            rem_bid = bids[j][1] if j < len(bids) else 0.0

    raw_matched_qty = filled_qty
    if common_lot_frac is not None and filled_qty > 0.0:
        assert common_lot_f is not None
        n_lots = math.floor((filled_qty / common_lot_f) + 1e-12)
        if n_lots <= 0:
            filled_qty = 0.0
            filled_buy_usd = 0.0
            filled_sell_usd = 0.0
            reasons.append("below_lot_size")
        else:
            q_lot = float(n_lots * common_lot_frac)
            q_b, buy_usd_q, _ = _walk_levels_exact_qty(asks, q_lot)
            q_s, sell_usd_q, _ = _walk_levels_exact_qty(bids, q_lot)
            filled_qty = min(q_b, q_s)
            filled_buy_usd = buy_usd_q
            filled_sell_usd = sell_usd_q

    # Independent walk to measure maximum profitable matched depth across both full books
    max_prof_buy_usd = 0.0
    if not timestamp_invalid:
        pi, pj = 0, 0
        p_rem_ask = asks[0][1] if asks else 0.0
        p_rem_bid = bids[0][1] if bids else 0.0
        prof_qty = 0.0
        prof_buy_usd = 0.0
        prof_sell_usd = 0.0
        while pi < len(asks) and pj < len(bids):
            ask_px = asks[pi][0]
            bid_px = bids[pj][0]
            marginal_net = bid_px * (1.0 - f_sell) - ask_px * (1.0 + f_buy + p_xfer)
            if marginal_net <= 0.0:
                break
            dq = min(p_rem_ask, p_rem_bid)
            prof_qty += dq
            prof_buy_usd += ask_px * dq
            prof_sell_usd += bid_px * dq
            p_rem_ask -= dq
            p_rem_bid -= dq
            if p_rem_ask <= _EPS:
                pi += 1
                p_rem_ask = asks[pi][1] if pi < len(asks) else 0.0
            if p_rem_bid <= _EPS:
                pj += 1
                p_rem_bid = bids[pj][1] if pj < len(bids) else 0.0
        if common_lot_frac is not None and prof_qty > 0.0:
            assert common_lot_f is not None
            prof_lots = math.floor((prof_qty / common_lot_f) + 1e-12)
            if prof_lots <= 0:
                prof_buy_usd = 0.0
                prof_sell_usd = 0.0
            else:
                q_p = float(prof_lots * common_lot_frac)
                _, prof_buy_usd, _ = _walk_levels_exact_qty(asks, q_p)
                _, prof_sell_usd, _ = _walk_levels_exact_qty(bids, q_p)
        if prof_buy_usd >= eff_buy_min - 1e-12 and prof_sell_usd >= eff_sell_min - 1e-12:
            max_prof_buy_usd = prof_buy_usd

    buy_cap_qty = _max_qty_for_notional(asks, sz)
    sell_cap_qty = _max_qty_for_notional(bids, sz)
    leg_imbalance_qty = max(0.0, buy_cap_qty - filled_qty, sell_cap_qty - filled_qty)
    if leg_imbalance_qty <= 1e-9:
        leg_imbalance_qty = 0.0

    unfilled_usd = max(0.0, sz - filled_buy_usd)
    if unfilled_usd <= 1e-9:
        unfilled_usd = 0.0
    fill_ratio = min(1.0, filled_buy_usd / sz) if filled_buy_usd > 0.0 else 0.0
    is_partial = unfilled_usd > 0.0

    if filled_qty <= 0.0:
        if raw_matched_qty <= 0.0:
            reasons.append("no_liquidity")
        deduped = tuple(dict.fromkeys(reasons))
        return BasisArbResult(
            coin=str(coin),
            size_usd=sz,
            filled_qty=0.0,
            filled_buy_usd=0.0,
            filled_sell_usd=0.0,
            unfilled_usd=sz,
            fill_ratio=0.0,
            is_partial=True,
            fully_filled=False,
            buy_vwap=math.nan,
            sell_vwap=math.nan,
            buy_mid=buy_mid,
            sell_mid=sell_mid,
            mid_basis_bps=mid_basis_bps,
            gross_bps=0.0,
            buy_fee_bp=bf,
            sell_fee_bp=sf,
            transfer_penalty_bp=tp,
            buy_fee_usd=0.0,
            sell_fee_usd=0.0,
            transfer_penalty_usd=0.0,
            total_cost_bps=bf + sf + tp,
            net_pnl_usd=0.0,
            net_bps=0.0,
            max_profitable_buy_usd=max_prof_buy_usd,
            executable=False,
            reject_reason=deduped[0],
            reject_reasons=deduped,
            common_lot_size=common_lot_f,
            book_age_ms=book_age_ms,
            book_skew_ms=book_skew_ms,
            hedged_qty=0.0,
            unhedged_qty=0.0,
            unhedged_notional_usd=0.0,
            is_hedged=False,
            dropped_leg_unwind_cost_usd=0.0,
            expected_dropped_leg_risk_usd=0.0,
            leg_imbalance_qty=leg_imbalance_qty,
            non_atomic_risk_flag=True,
        )

    buy_vwap = filled_buy_usd / filled_qty
    sell_vwap = filled_sell_usd / filled_qty
    gross_bps = ((sell_vwap - buy_vwap) / buy_vwap) * 1e4
    buy_fee_usd = filled_buy_usd * f_buy
    sell_fee_usd = filled_sell_usd * f_sell
    xfer_usd = filled_buy_usd * p_xfer
    net_pnl_usd = filled_sell_usd - filled_buy_usd - buy_fee_usd - sell_fee_usd - xfer_usd
    net_bps = (net_pnl_usd / filled_buy_usd) * 1e4
    total_cost_bps = bf + sf * (sell_vwap / buy_vwap) + tp

    # Minimum notional enforced on BOTH buy and sell legs
    if filled_buy_usd < eff_buy_min - 1e-12 or filled_sell_usd < eff_sell_min - 1e-12:
        reasons.append("below_min_notional")

    # Explicit non-atomic dropped-leg / partial-hedge risk reporting
    hedged_qty = filled_qty * h_ratio
    unhedged_qty = max(0.0, filled_qty - hedged_qty)
    if unhedged_qty <= _EPS:
        unhedged_qty = 0.0
        hedged_qty = filled_qty
    is_hedged = unhedged_qty == 0.0
    unhedged_notional_usd = unhedged_qty * buy_vwap

    if not is_hedged:
        reasons.append("dropped_hedge_leg" if h_ratio == 0.0 else "partial_hedge")
        pro_rata_entry_cost = (unhedged_qty / filled_qty) * (filled_buy_usd + buy_fee_usd)
        dropped_leg_unwind_cost_usd = _unwind_long_on_bids(
            b_book.bids,
            unhedged_qty,
            pro_rata_entry_cost,
            buy_vwap,
            f_buy,
            l_adv_bp,
        )
        expected_dropped_leg_risk_usd = dropped_leg_unwind_cost_usd
        if math.isfinite(dropped_leg_unwind_cost_usd):
            _, hedged_sell_usd, _ = _walk_levels_exact_qty(bids, hedged_qty)
            hedged_buy_usd = (hedged_qty / filled_qty) * filled_buy_usd
            hedged_buy_fee = hedged_buy_usd * f_buy
            hedged_sell_fee = hedged_sell_usd * f_sell
            hedged_xfer = hedged_buy_usd * p_xfer
            hedged_pnl = hedged_sell_usd - hedged_buy_usd - hedged_buy_fee - hedged_sell_fee - hedged_xfer
            net_pnl_usd = hedged_pnl - dropped_leg_unwind_cost_usd
            net_bps = (net_pnl_usd / filled_buy_usd) * 1e4
        else:
            reasons.append("unhedged_unwind_unresolved")
            net_pnl_usd = math.nan
            net_bps = math.nan
    else:
        full_entry_cost = filled_buy_usd + buy_fee_usd
        dropped_leg_unwind_cost_usd = _unwind_long_on_bids(
            b_book.bids,
            filled_qty,
            full_entry_cost,
            buy_vwap,
            f_buy,
            l_adv_bp,
        )
        if l_fail == 0.0:
            expected_dropped_leg_risk_usd = 0.0
        elif not math.isfinite(dropped_leg_unwind_cost_usd):
            expected_dropped_leg_risk_usd = math.inf
            reasons.append("unhedged_unwind_unresolved")
            net_pnl_usd = math.nan
            net_bps = math.nan
        else:
            success_pnl = net_pnl_usd
            failure_pnl = -dropped_leg_unwind_cost_usd
            net_pnl_usd = (1.0 - l_fail) * success_pnl + l_fail * failure_pnl
            expected_dropped_leg_risk_usd = success_pnl - net_pnl_usd
            net_bps = (net_pnl_usd / filled_buy_usd) * 1e4
            if net_pnl_usd <= 0.0 and success_pnl > 0.0:
                reasons.append("dropped_leg_risk_exceeds_edge")

    if require_full_fill and is_partial:
        reasons.append("partial_fill")

    if math.isfinite(net_bps) and net_bps <= 0.0 and "dropped_leg_risk_exceeds_edge" not in reasons:
        reasons.append("non_positive_net_edge")

    deduped_reasons = tuple(dict.fromkeys(reasons))
    executable = len(deduped_reasons) == 0
    reject_reason = None if executable else deduped_reasons[0]
    structural_reject = any(r in _BASIS_STRUCTURAL_REJECTIONS for r in deduped_reasons)
    fully_filled = bool(filled_qty > 0.0 and not is_partial and is_hedged and not structural_reject)
    non_atomic_risk_flag = bool(is_partial or not is_hedged or leg_imbalance_qty > _EPS or l_fail > 0.0)

    return BasisArbResult(
        coin=str(coin),
        size_usd=sz,
        filled_qty=filled_qty,
        filled_buy_usd=filled_buy_usd,
        filled_sell_usd=filled_sell_usd,
        unfilled_usd=unfilled_usd,
        fill_ratio=fill_ratio,
        is_partial=is_partial,
        fully_filled=fully_filled,
        buy_vwap=buy_vwap,
        sell_vwap=sell_vwap,
        buy_mid=buy_mid,
        sell_mid=sell_mid,
        mid_basis_bps=mid_basis_bps,
        gross_bps=gross_bps,
        buy_fee_bp=bf,
        sell_fee_bp=sf,
        transfer_penalty_bp=tp,
        buy_fee_usd=buy_fee_usd,
        sell_fee_usd=sell_fee_usd,
        transfer_penalty_usd=xfer_usd,
        total_cost_bps=total_cost_bps,
        net_pnl_usd=net_pnl_usd,
        net_bps=net_bps,
        max_profitable_buy_usd=max_prof_buy_usd,
        executable=executable,
        reject_reason=reject_reason,
        reject_reasons=deduped_reasons,
        common_lot_size=common_lot_f,
        book_age_ms=book_age_ms,
        book_skew_ms=book_skew_ms,
        hedged_qty=hedged_qty,
        unhedged_qty=unhedged_qty,
        unhedged_notional_usd=unhedged_notional_usd,
        is_hedged=is_hedged,
        dropped_leg_unwind_cost_usd=dropped_leg_unwind_cost_usd,
        expected_dropped_leg_risk_usd=expected_dropped_leg_risk_usd,
        leg_imbalance_qty=leg_imbalance_qty,
        non_atomic_risk_flag=non_atomic_risk_flag,
    )


# ---------------------------------------------------------------------------
# 3. Convex / greedy multi-venue L2 smart order router (SOR)
# ---------------------------------------------------------------------------


def _walk_single_venue_qty(
    levels: Tuple[Tuple[float, float], ...],
    fee_bp: float,
    qty: float,
    side: str,
) -> Optional[Tuple[float, float, float, int]]:
    """Walk one venue's L2 side for exact `qty`. Returns `(notional, fee_usd, all_in_usd, levels)` or None."""
    rem = qty
    notional = 0.0
    consumed = 0
    for px, sz in levels:
        if rem <= _EPS:
            break
        take = min(rem, sz)
        notional += px * take
        rem -= take
        consumed += 1
    if rem > 1e-9:
        return None
    fee_usd = notional * (fee_bp * 1e-4)
    all_in = (notional + fee_usd) if side == "buy" else (notional - fee_usd)
    return notional, fee_usd, all_in, consumed


def smart_route_order(
    side: str,
    target_qty: float,
    venue_books: Mapping[str, BookLike],
    venue_fees_bp: Optional[Mapping[str, float]] = None,
    venue_caps_qty: Optional[Mapping[str, Optional[float]]] = None,
) -> SmartRouteResult:
    """Optimally slice a parent order across multiple venues' L2 orderbooks.

    Solves the exact convex piecewise-linear minimization of total all-in execution cost
    (L2 price impact + venue taker fee) subject to per-venue quantity/margin caps by sorting
    all L2 levels globally by effective fee-adjusted marginal price:
      - buy : `px * (1 + fee_bp * 1e-4)` ascending
      - sell: `px * (1 - fee_bp * 1e-4)` descending
    and greedily filling within level depth and venue caps. By KKT optimality, the resulting
    allocation achieves the global optimum and never underperforms the best feasible single venue.
    """
    side_norm = str(side).strip().lower()
    if side_norm not in ("buy", "sell"):
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")
    tgt = float(target_qty)
    if not math.isfinite(tgt) or tgt <= 0.0:
        raise ValueError(f"target_qty must be finite and > 0, got {target_qty!r}")
    if not venue_books:
        raise ValueError("venue_books must contain at least one venue")

    venues = sorted(venue_books.keys())
    books: Dict[str, L2Book] = {}
    fees: Dict[str, float] = {}
    caps: Dict[str, float] = {}

    for v in venues:
        books[v] = normalize_l2_book(venue_books[v], venue=v)
        fee_override = venue_fees_bp[v] if (venue_fees_bp is not None and v in venue_fees_bp) else None
        fee_val = _resolve_profile_taker_bp(v, fee_override)
        if fee_val >= 10_000.0:
            raise ValueError(f"{v}: taker fee must be < 10000 bp, got {fee_val!r}")
        fees[v] = fee_val

        raw_cap = venue_caps_qty.get(v) if venue_caps_qty is not None else None
        if raw_cap is None:
            cap_val = math.inf
        else:
            cap_val = float(raw_cap)
            if math.isnan(cap_val) or cap_val < 0.0:
                raise ValueError(f"{v}: venue cap must be >= 0 (or inf), got {raw_cap!r}")
        caps[v] = cap_val

    # Gather all fee-adjusted L2 slices from venues with positive cap
    # Tuple: (sort_key, fee_bp, venue, level_idx, raw_px, level_qty)
    slices: List[Tuple[float, float, str, int, float, float]] = []
    ref_prices: List[float] = []
    for v in venues:
        if caps[v] <= 0.0:
            continue
        levels = books[v].asks if side_norm == "buy" else books[v].bids
        if not levels:
            continue
        ref_prices.append(levels[0][0])
        f_dec = fees[v] * 1e-4
        for idx, (px, sz) in enumerate(levels):
            if side_norm == "buy":
                eff_px = px * (1.0 + f_dec)
                sort_key = eff_px
            else:
                eff_px = px * (1.0 - f_dec)
                sort_key = -eff_px
            slices.append((sort_key, fees[v], v, idx, px, sz))

    slices.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

    rem_target = tgt
    rem_cap = dict(caps)
    acc_qty: Dict[str, float] = {v: 0.0 for v in venues}
    acc_notional: Dict[str, float] = {v: 0.0 for v in venues}
    acc_levels: Dict[str, int] = {v: 0 for v in venues}

    for _, _, v, _, px, sz in slices:
        if rem_target <= _EPS:
            break
        avail = min(sz, rem_cap[v])
        if avail <= _EPS:
            continue
        take = min(rem_target, avail)
        acc_qty[v] += take
        acc_notional[v] += px * take
        acc_levels[v] += 1
        rem_target = max(0.0, rem_target - take)
        if math.isfinite(rem_cap[v]):
            rem_cap[v] = max(0.0, rem_cap[v] - take)

    allocations: Dict[str, VenueSlice] = {}
    total_qty = 0.0
    total_notional = 0.0
    total_fee = 0.0
    total_all_in = 0.0

    for v in venues:
        q = acc_qty[v]
        notional = acc_notional[v]
        f_bp = fees[v]
        fee_usd = notional * (f_bp * 1e-4)
        all_in_usd = (notional + fee_usd) if side_norm == "buy" else (notional - fee_usd)
        vwap = (notional / q) if q > 0.0 else math.nan
        all_in_px = (all_in_usd / q) if q > 0.0 else math.nan
        cap_v = caps[v]
        capped = math.isfinite(cap_v) and ((cap_v == 0.0) or (q > 0.0 and (cap_v - q) <= 1e-9))

        allocations[v] = VenueSlice(
            venue=v,
            qty=q,
            notional_usd=notional,
            vwap=vwap,
            fee_bp=f_bp,
            fee_usd=fee_usd,
            all_in_usd=all_in_usd,
            all_in_price=all_in_px,
            levels_consumed=acc_levels[v],
            cap_qty=cap_v,
            capped=capped,
        )
        total_qty += q
        total_notional += notional
        total_fee += fee_usd
        total_all_in += all_in_usd

    unfilled_qty = max(0.0, tgt - total_qty)
    if unfilled_qty <= 1e-9:
        unfilled_qty = 0.0
    fully_filled = total_qty > 0.0 and unfilled_qty == 0.0

    if total_qty <= 0.0:
        return SmartRouteResult(
            side=side_norm,
            target_qty=tgt,
            filled_qty=0.0,
            unfilled_qty=tgt,
            fully_filled=False,
            allocations=allocations,
            total_notional_usd=0.0,
            total_fee_usd=0.0,
            total_all_in_usd=0.0,
            blended_vwap=math.nan,
            effective_all_in_price=math.nan,
            reference_best_price=math.nan,
            impact_bps=0.0,
            all_in_cost_bps=0.0,
            best_single_venue=None,
            best_single_venue_all_in_price=None,
            savings_vs_best_single_bps=None,
        )

    blended_vwap = total_notional / total_qty
    eff_all_in_px = total_all_in / total_qty
    ref_best = min(ref_prices) if side_norm == "buy" else max(ref_prices)

    if side_norm == "buy":
        impact_bps = max(0.0, ((blended_vwap - ref_best) / ref_best) * 1e4)
        all_in_cost_bps = max(0.0, ((eff_all_in_px - ref_best) / ref_best) * 1e4)
    else:
        impact_bps = max(0.0, ((ref_best - blended_vwap) / ref_best) * 1e4)
        all_in_cost_bps = max(0.0, ((ref_best - eff_all_in_px) / ref_best) * 1e4)

    # Compare against every feasible single venue capable of filling `total_qty` within its cap
    best_sv: Optional[str] = None
    best_sv_px: Optional[float] = None
    for v in venues:
        if caps[v] + 1e-9 < total_qty:
            continue
        levels = books[v].asks if side_norm == "buy" else books[v].bids
        walk = _walk_single_venue_qty(levels, fees[v], total_qty, side_norm)
        if walk is None:
            continue
        sv_px = walk[2] / total_qty
        if best_sv_px is None:
            best_sv, best_sv_px = v, sv_px
        elif (side_norm == "buy" and sv_px < best_sv_px) or (side_norm == "sell" and sv_px > best_sv_px):
            best_sv, best_sv_px = v, sv_px

    savings_bps: Optional[float] = None
    if best_sv_px is not None and best_sv_px > 0.0:
        raw_sav = (
            ((best_sv_px - eff_all_in_px) / best_sv_px) * 1e4
            if side_norm == "buy"
            else ((eff_all_in_px - best_sv_px) / best_sv_px) * 1e4
        )
        savings_bps = 0.0 if abs(raw_sav) < 1e-11 else raw_sav

    return SmartRouteResult(
        side=side_norm,
        target_qty=tgt,
        filled_qty=total_qty,
        unfilled_qty=unfilled_qty,
        fully_filled=fully_filled,
        allocations=allocations,
        total_notional_usd=total_notional,
        total_fee_usd=total_fee,
        total_all_in_usd=total_all_in,
        blended_vwap=blended_vwap,
        effective_all_in_price=eff_all_in_px,
        reference_best_price=ref_best,
        impact_bps=impact_bps,
        all_in_cost_bps=all_in_cost_bps,
        best_single_venue=best_sv,
        best_single_venue_all_in_price=best_sv_px,
        savings_vs_best_single_bps=savings_bps,
    )


# ---------------------------------------------------------------------------
# 4. Pure causal panel funding-arb signal generator & causal PnL simulator
# ---------------------------------------------------------------------------


def _resolve_interval_for_panel(
    venue: str,
    coin: str,
    interval_map: Mapping[str, Union[int, float, Mapping[str, Union[int, float]]]],
) -> int:
    if venue in interval_map:
        entry = interval_map[venue]
        if isinstance(entry, Mapping):
            if coin in entry:
                return _validate_interval_h(entry[coin], context=f"{venue}/{coin}: ")
            if "__default__" in entry:
                return _validate_interval_h(entry["__default__"], context=f"{venue}/{coin}: ")
            return _resolve_profile_interval(venue, None)
        return _validate_interval_h(entry, context=f"{venue}: ")
    return _resolve_profile_interval(venue, None)


def _normalize_funding_frames(
    funding_frames: Mapping[str, Union[pd.DataFrame, pd.Series]],
) -> Tuple[List[str], List[str], pd.Index, Dict[str, pd.DataFrame]]:
    if len(funding_frames) < 2:
        raise ValueError("funding_frames must contain at least 2 venues")
    venues = sorted(funding_frames.keys())
    frames: Dict[str, pd.DataFrame] = {}
    all_coins: List[str] = []
    seen_coins = set()
    all_indices: List[pd.Index] = []

    for v in venues:
        obj = funding_frames[v]
        if isinstance(obj, pd.Series):
            col_name = str(obj.name) if obj.name is not None else "ASSET"
            df = obj.to_frame(name=col_name).astype(float)
        elif isinstance(obj, pd.DataFrame):
            df = obj.astype(float)
            df.columns = [str(c) for c in df.columns]
        else:
            raise TypeError(f"{v}: expected DataFrame or Series, got {type(obj).__name__}")
        if not df.index.is_monotonic_increasing:
            df = df.sort_index()
        frames[v] = df
        all_indices.append(df.index)
        for c in df.columns:
            if c not in seen_coins:
                seen_coins.add(c)
                all_coins.append(c)

    coins = sorted(all_coins)
    common_index = all_indices[0]
    for idx in all_indices[1:]:
        common_index = common_index.union(idx)
    common_index = common_index.sort_values()

    aligned = {v: frames[v].reindex(index=common_index, columns=coins) for v in venues}
    return venues, coins, common_index, aligned


def _pair_cost_bp(
    short_v: str,
    long_v: str,
    cost_bp: Union[float, Mapping[str, float]],
) -> float:
    if isinstance(cost_bp, Mapping):
        if short_v not in cost_bp or long_v not in cost_bp:
            raise ValueError(f"cost_bp mapping missing venue ({short_v!r} or {long_v!r})")
        c_s = float(cost_bp[short_v])
        c_l = float(cost_bp[long_v])
        if not (math.isfinite(c_s) and math.isfinite(c_l) and c_s >= 0.0 and c_l >= 0.0):
            raise ValueError(f"per-venue cost_bp must be finite and >= 0, got {c_s!r}, {c_l!r}")
        return 2.0 * (c_s + c_l)
    c = float(cost_bp)
    if not math.isfinite(c) or c < 0.0:
        raise ValueError(f"cost_bp must be finite and >= 0, got {cost_bp!r}")
    return c


def causal_funding_arb_signals(
    funding_frames: Mapping[str, Union[pd.DataFrame, pd.Series]],
    interval_map: Mapping[str, Union[int, float, Mapping[str, Union[int, float]]]],
    cost_bp: Union[float, Mapping[str, float]],
    entry_ann: float,
    exit_ann: float,
    *,
    hold_days: float = 7.0,
    lookback_bars: int = 1,
    borrow_apr: float = 0.0,
    margin_fraction: float = DEFAULT_MARGIN_FRACTION,
    signal_lag: int = 0,
    adl_frames: Optional[Mapping[str, Union[pd.DataFrame, pd.Series]]] = None,
    max_gross_per_coin: float = 1.0,
    adl_high: float = adl.ADL_HIGH,
) -> pd.DataFrame:
    """Strictly causal multi-venue funding arbitrage panel signal generator with hysteresis.

    At every closed bar `t` and coin `c`:
      1. Annualises each venue's funding rate on its own clock via `annualised_funding`
         (preventing 1h vs 8h raw-rate comparison bugs).
      2. Applies causal trailing mean (`lookback_bars >= 1`) and optional `signal_lag`.
      3. Runs a strictly causal hysteresis state machine (`exit_ann <= entry_ann`) net of
         horizon-amortised round-trip cost `cost_bp` and borrow drag, rejecting any leg with
         `adl_frames` score in `"HIGH"` (`>= adl_high`).

    Returns a `pd.DataFrame` indexed by aligned bar timestamps with `MultiIndex` columns
    `(venue, coin)` holding target leg weights in `{-max_gross_per_coin, 0.0, +max_gross_per_coin}`
    satisfying exact per-coin dollar neutrality (`sum_v w[t, (v, c)] == 0.0`).
    """
    en = float(entry_ann)
    ex = float(exit_ann)
    hd = float(hold_days)
    br = float(borrow_apr)
    mf = float(margin_fraction)
    mg = float(max_gross_per_coin)
    lb = int(lookback_bars)
    lag = int(signal_lag)

    if not (math.isfinite(en) and math.isfinite(ex)):
        raise ValueError(f"entry_ann and exit_ann must be finite, got {entry_ann!r}, {exit_ann!r}")
    if ex > en:
        raise ValueError(f"exit_ann ({ex}) must be <= entry_ann ({en}) for valid hysteresis")
    if not math.isfinite(hd) or hd <= 0.0:
        raise ValueError(f"hold_days must be finite and > 0, got {hold_days!r}")
    if not math.isfinite(br) or br < 0.0:
        raise ValueError(f"borrow_apr must be finite and >= 0, got {borrow_apr!r}")
    if not math.isfinite(mf) or mf < 0.0:
        raise ValueError(f"margin_fraction must be finite and >= 0, got {margin_fraction!r}")
    if not math.isfinite(mg) or mg <= 0.0:
        raise ValueError(f"max_gross_per_coin must be finite and > 0, got {max_gross_per_coin!r}")
    if lb < 1:
        raise ValueError(f"lookback_bars must be >= 1, got {lookback_bars!r}")
    if lag < 0:
        raise ValueError(f"signal_lag must be >= 0, got {signal_lag!r}")

    venues, coins, idx, aligned = _normalize_funding_frames(funding_frames)
    n_v, n_t, n_c = len(venues), len(idx), len(coins)

    # Pre-validate pair cost hurdles
    pair_hurdle = np.zeros((n_v, n_v), dtype=float)
    pair_rt_bp = np.zeros((n_v, n_v), dtype=float)
    for si, sv in enumerate(venues):
        for li, lv in enumerate(venues):
            if si == li:
                continue
            rt_bp = _pair_cost_bp(sv, lv, cost_bp)
            pair_rt_bp[si, li] = rt_bp
            pair_hurdle[si, li] = (rt_bp * 1e-4 / hd) * 365.0

    # Strict venue-clock annualisation + causal smoothing + optional lag
    ann_cube = np.full((n_v, n_t, n_c), np.nan, dtype=float)
    for vi, v in enumerate(venues):
        df_ann = pd.DataFrame(index=idx, columns=coins, dtype=float)
        for c in coins:
            ih = _resolve_interval_for_panel(v, c, interval_map)
            scale = (24.0 / float(ih)) * 365.0
            df_ann[c] = aligned[v][c] * scale
        if lb > 1:
            df_ann = df_ann.rolling(lb, min_periods=1).mean()
        if lag > 0:
            df_ann = df_ann.shift(lag)
        ann_cube[vi] = df_ann.to_numpy(dtype=float)

    # Optional causal ADL score cube
    adl_cube = np.zeros((n_v, n_t, n_c), dtype=float)
    if adl_frames:
        for vi, v in enumerate(venues):
            if v not in adl_frames:
                continue
            obj = adl_frames[v]
            if isinstance(obj, pd.Series):
                col_name = str(obj.name) if obj.name is not None else coins[0]
                adf = obj.to_frame(name=col_name).astype(float)
            else:
                adf = obj.astype(float)
                adf.columns = [str(c) for c in adf.columns]
            adf = adf.reindex(index=idx, columns=coins).fillna(0.0)
            if lag > 0:
                adf = adf.shift(lag).fillna(0.0)
            adl_cube[vi] = adf.to_numpy(dtype=float)

    borrow_drag = (2.0 * mf) * br
    entry_bar = max(en, 0.0)
    out = np.zeros((n_t, n_v * n_c), dtype=float)

    for ci in range(n_c):
        active_pair: Optional[Tuple[int, int]] = None  # (short_vi, long_vi)
        for ti in range(n_t):
            elig_idx = [
                vi
                for vi in range(n_v)
                if math.isfinite(ann_cube[vi, ti, ci]) and adl_cube[vi, ti, ci] < adl_high
            ]

            best_pair: Optional[Tuple[int, int]] = None
            best_net_entry = -math.inf
            best_tie = (math.inf, "", "")

            if len(elig_idx) >= 2:
                for si in elig_idx:
                    a_s = ann_cube[si, ti, ci]
                    for li in elig_idx:
                        if si == li:
                            continue
                        a_l = ann_cube[li, ti, ci]
                        net_entry = (a_s - a_l) - borrow_drag - pair_hurdle[si, li]
                        tie = (pair_rt_bp[si, li], venues[si], venues[li])
                        if net_entry > best_net_entry + _EPS or (
                            abs(net_entry - best_net_entry) <= _EPS and tie < best_tie
                        ):
                            best_net_entry = net_entry
                            best_pair = (si, li)
                            best_tie = tie

            if active_pair is None:
                if best_pair is not None and best_net_entry > entry_bar:
                    active_pair = best_pair
            else:
                prev_s, prev_l = active_pair
                if prev_s not in elig_idx or prev_l not in elig_idx:
                    active_pair = None
                    if best_pair is not None and best_net_entry > entry_bar:
                        active_pair = best_pair
                else:
                    hold_spread = (ann_cube[prev_s, ti, ci] - ann_cube[prev_l, ti, ci]) - borrow_drag
                    if hold_spread < ex:
                        active_pair = None
                        if best_pair is not None and best_net_entry > entry_bar:
                            active_pair = best_pair
                    elif (
                        best_pair is not None
                        and best_pair != active_pair
                        and (best_net_entry - hold_spread) > entry_bar
                    ):
                        active_pair = best_pair

            if active_pair is not None:
                si, li = active_pair
                out[ti, si * n_c + ci] = -mg
                out[ti, li * n_c + ci] = +mg

    cols = pd.MultiIndex.from_product([venues, coins], names=["venue", "coin"])
    return pd.DataFrame(out, index=idx, columns=cols, dtype=float)


def simulate_funding_arb_pnl(
    signals: pd.DataFrame,
    funding_frames: Mapping[str, Union[pd.DataFrame, pd.Series]],
    interval_map: Mapping[str, Union[int, float, Mapping[str, Union[int, float]]]],
    cost_bp: Union[float, Mapping[str, float]],
    *,
    bar_hours: float = 24.0,
    borrow_apr: float = 0.0,
    margin_fraction: float = DEFAULT_MARGIN_FRACTION,
) -> pd.DataFrame:
    """Strictly causal funding-arb PnL simulator (`held = signals.shift(1)`).

    Used to evaluate real vs shuffled-label funding arbitrage panels without any lookahead:
    weights decided at bar `t` close are held during bar `t + 1` and collect/pay bar `t + 1`
    funding scaled to `bar_hours / interval_h`, net of turnover fees and borrow drag.
    """
    bh = float(bar_hours)
    br = float(borrow_apr)
    mf = float(margin_fraction)
    if not math.isfinite(bh) or bh <= 0.0:
        raise ValueError(f"bar_hours must be finite and > 0, got {bar_hours!r}")
    if not math.isfinite(br) or br < 0.0:
        raise ValueError(f"borrow_apr must be finite and >= 0, got {borrow_apr!r}")
    if not math.isfinite(mf) or mf < 0.0:
        raise ValueError(f"margin_fraction must be finite and >= 0, got {margin_fraction!r}")

    venues, coins, _, aligned = _normalize_funding_frames(funding_frames)
    cols = pd.MultiIndex.from_product([venues, coins], names=["venue", "coin"])
    w = signals.reindex(columns=cols).fillna(0.0)
    idx = w.index

    # Per-bar funding paid by a +1 long leg on each (venue, coin)
    bar_fund_parts: Dict[Tuple[str, str], pd.Series] = {}
    for v in venues:
        df_v = aligned[v].reindex(index=idx, columns=coins).fillna(0.0)
        for c in coins:
            ih = _resolve_interval_for_panel(v, c, interval_map)
            bar_fund_parts[(v, c)] = df_v[c] * (bh / float(ih))
    bar_fund = pd.DataFrame(bar_fund_parts, index=idx)
    bar_fund.columns = pd.MultiIndex.from_tuples(bar_fund.columns, names=["venue", "coin"])
    bar_fund = bar_fund.reindex(columns=cols).fillna(0.0)

    held = w.shift(1).fillna(0.0)
    turnover = w.diff().abs().fillna(w.abs())

    # Positive funding => longs pay, shorts receive => -held * bar_fund
    funding_pnl = (-held * bar_fund).sum(axis=1)

    # Cost per unit of leg turnover:
    # - Scalar cost_bp is full pair round-trip cost (4 unit leg moves -> cost_bp / 4 per unit leg turn)
    # - Mapping cost_bp gives per-venue one-side cost_bp[venue] per unit leg turn
    if isinstance(cost_bp, Mapping):
        unit_bp = np.array([float(cost_bp[v]) for v, _ in cols], dtype=float)
    else:
        c = float(cost_bp)
        if not math.isfinite(c) or c < 0.0:
            raise ValueError(f"cost_bp must be finite and >= 0, got {cost_bp!r}")
        unit_bp = np.full(len(cols), c / 4.0, dtype=float)
    trade_cost = (turnover.to_numpy(dtype=float) * (unit_bp * 1e-4)).sum(axis=1)
    trade_cost_s = pd.Series(trade_cost, index=idx, dtype=float)

    # Active pair notional = 0.5 * sum(|held|) since each pair has equal +long and -short legs
    pair_notional = 0.5 * held.abs().sum(axis=1)
    borrow_cost = pair_notional * ((2.0 * mf) * br) * (bh / (24.0 * 365.0))

    net = funding_pnl - borrow_cost - trade_cost_s
    return pd.DataFrame(
        {
            "funding_pnl": funding_pnl,
            "borrow_cost": borrow_cost,
            "trade_cost": trade_cost_s,
            "net": net,
            "gross": held.abs().sum(axis=1),
            "turnover": turnover.sum(axis=1),
        },
        index=idx,
    )
