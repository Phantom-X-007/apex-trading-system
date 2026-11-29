"""Plan paper routes and child orders from caller-supplied L2 snapshots.

For side sign s (+1 buy, -1 sell), a level at p with fee f in bp has
effective price p * (1 + s*f/10000). Walk levels by increasing s*effective
price. Cost is s*(all-in VWAP - median eligible mid), expressed in USD or
bp of that mid. The single-venue benchmark fills the same routed quantity
without the diversification cap. Savings are signed and absent if no
single venue can fill that clip under the other constraints.
The greedy walk enforces each venue's lot, limit and minimum as a group.
Discrete lots and minimum orders can leave residuals.

Use each snapshot's displayed depth once per parent scenario. Partition
those allocations into integer lots at elapsed fractions t of the horizon.
TWAP uses uniform weights and VWAP uses weights available at decision time.
IS_MIN uses the continuous Almgren-Chriss linear-impact trajectory with
remaining fraction sinh(k*(1-t))/sinh(k), where k scales with volatility,
urgency and the square root of normalized risk aversion. Maker sizing uses
displayed same-side touch depth as a proxy with no assumed maker fills.
An ADV budget is ADV * horizon_s / 86400 * max_pov_pct / 100 per venue.
Future children are proposals that require fresh quotes before execution.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict, deque
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from decimal import Context, Decimal, DecimalException, ROUND_CEILING, ROUND_DOWN, ROUND_HALF_EVEN, localcontext
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import TYPE_CHECKING

from apex.institutional_exec_fusion import (
    FusionControls,
    ORDER_TYPE_ADAPTIVE_TWAP,
    ORDER_TYPE_ALO_POST_ONLY,
    ORDER_TYPE_CROSS_INTERNAL,
    ORDER_TYPE_DEFER_TOXIC,
    ORDER_TYPE_IOC_REDUCE_ONLY,
    VenueExecutionProfile,
    controls_for_market,
    score_venue_routing,
)
from apex.tca_microstructure import L2Book

if TYPE_CHECKING:
    from apex.fund.portfolio_router import ExternalRouteOrder

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.sor_plan.v1"

_ZERO = Decimal(0)
_ONE = Decimal(1)
_BP = Decimal(10_000)
_PERCENT = Decimal(100)
_ADV_SCALE = Decimal(8_640_000)
_TIME_MAX = 2**63 - 1
_DEFAULT_BOOK_AGE_MS = 5_000
_ALGOS = ("SWEEP_IOC", "TWAP", "VWAP", "IS_MIN", "POST_ONLY_MAKER")
_URGENCY = {"LOW": Decimal("0.5"), "NORMAL": _ONE, "HIGH": Decimal(2), "URGENT": Decimal(4)}
# The input envelope keeps finite products, lot arithmetic and sums exact.
# Recurring ratios and the analytical trajectory use a separate context.
_EXACT = Context(prec=384, rounding=ROUND_HALF_EVEN)
_RATIOS = Context(prec=50, rounding=ROUND_HALF_EVEN)
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]{0,63}")
_ADDRESS = re.compile(r"0x[0-9a-f]{40}", re.IGNORECASE)


@dataclass(frozen=True)
class ParentOrder:
    order_id: str
    symbol: str
    side: str
    target_qty: Decimal
    urgency: str = "NORMAL"
    reduce_only: bool = False
    max_slippage_bp: Decimal = Decimal(50)
    max_venue_share_pct: Decimal = Decimal(70)
    max_pov_pct: Decimal = Decimal(10)
    horizon_s: int = 300
    allowed_venues: Sequence[str] | None = None
    limit_px: Decimal | None = None
    algo: str | None = None

    @classmethod
    def from_external_route(cls, route: ExternalRouteOrder, **options) -> ParentOrder:
        """Keep the residual's hard limit and venue unless explicitly rerouted."""
        options.setdefault("allowed_venues", (route.venue,))
        return cls(route.route_id, route.symbol, route.side, route.qty,
                   reduce_only=route.reduce_only, limit_px=route.limit_px, **options)


@dataclass(frozen=True)
class VenueQuoteBook(L2Book):
    taker_fee_bp: Decimal
    maker_fee_bp: Decimal
    lot_size: Decimal
    tick_size: Decimal
    min_notional_usd: Decimal
    health: str = "up"
    adv_usd: Decimal | None = None
    daily_vol_bp: Decimal | None = None


@dataclass(frozen=True)
class SORConfig:
    algo: str = "SWEEP_IOC"
    max_book_age_ms: int = _DEFAULT_BOOK_AGE_MS
    allow_emergency_sweep: bool = False
    slice_count: int | None = None
    volume_profile_weights: Sequence[Decimal] | None = None
    volume_profile_ts_ms: int | None = None
    risk_aversion: Decimal = _ONE


@dataclass(frozen=True)
class Rejection:
    reason: str
    venue: str | None = None


@dataclass(frozen=True)
class LevelAllocation:
    px: Decimal
    qty: Decimal


@dataclass(frozen=True)
class VenueRoute:
    venue: str
    qty: Decimal
    limit_px: Decimal
    notional_usd: Decimal
    fee_usd: Decimal
    levels: tuple[LevelAllocation, ...]


@dataclass(frozen=True)
class SplitPlan:
    routes: tuple[VenueRoute, ...]
    unfilled_qty: Decimal
    reference_px: Decimal | None
    all_in_vwap_px: Decimal | None
    all_in_cost_bp: Decimal | None
    single_venue: str | None
    single_venue_cost_bp: Decimal | None
    sor_savings_usd: Decimal | None
    sor_savings_bp: Decimal | None
    rejections: tuple[Rejection, ...]


@dataclass(frozen=True)
class ChildSlice:
    ts_ms: int
    qty: Decimal
    routes: tuple[VenueRoute, ...]


@dataclass(frozen=True)
class AlgoSchedule:
    algo: str
    slices: tuple[ChildSlice, ...]
    unfilled_qty: Decimal
    pov_capped: bool
    rejections: tuple[Rejection, ...]


def _sequence(value: object) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def _decimal(value: object, name: str, *, minimum=None, maximum=None, positive=False) -> Decimal:
    if type(value) not in (Decimal, int, str):
        raise ValueError(f"invalid {name}")
    try:
        number = Decimal(value)
    except DecimalException:
        raise ValueError(f"invalid {name}") from None
    if not number.is_finite():
        raise ValueError(f"invalid {name}")
    if number and abs(number.adjusted()) > 38:
        raise ValueError(f"unsupported {name} precision")
    # Remove insignificant trailing zeros before checking input precision.
    number = number.normalize(_EXACT.copy()) if len(number.as_tuple().digits) <= _EXACT.prec else number
    if len(number.as_tuple().digits) > 38:
        raise ValueError(f"unsupported {name} precision")
    if (positive and number <= 0 or minimum is not None and number < minimum
            or maximum is not None and number > maximum):
        raise ValueError(f"invalid {name}")
    return number if number else _ZERO


def _time(value: int, name: str, *, minimum=0, maximum=_TIME_MAX) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"invalid {name}")
    return value


def _label(value: object) -> bool:
    return isinstance(value, str) and bool(_LABEL.fullmatch(value)) and not _ADDRESS.search(value)


def _order(raw: object, now_ms: int) -> ParentOrder:
    if isinstance(raw, Mapping):
        try:
            raw = ParentOrder(**raw)
        except TypeError:
            raise ValueError("invalid order fields") from None
    if not isinstance(raw, ParentOrder):
        raise ValueError("invalid order")
    if (not isinstance(raw.order_id, str) or not 1 <= len(raw.order_id) <= 128
            or not raw.order_id.isascii() or not raw.order_id.isprintable() or not raw.order_id.strip()):
        raise ValueError("invalid order_id")
    if (not _label(raw.symbol) or type(raw.side) is not str or raw.side not in ("buy", "sell")
            or type(raw.reduce_only) is not bool):
        raise ValueError("invalid order symbol, side or reduce_only")
    if not isinstance(raw.urgency, str) or raw.urgency not in _URGENCY:
        raise ValueError("invalid urgency")
    if raw.algo is not None and raw.algo not in _ALGOS:
        raise ValueError("unsupported algo")
    if raw.allowed_venues is not None and (
        not _sequence(raw.allowed_venues) or any(not _label(v) for v in raw.allowed_venues)
    ):
        raise ValueError("invalid allowed_venues")
    _time(raw.horizon_s, "horizon_s", minimum=1, maximum=(_TIME_MAX - now_ms) // 1000)
    return replace(
        raw,
        target_qty=_decimal(raw.target_qty, "target_qty", positive=True),
        max_slippage_bp=_decimal(raw.max_slippage_bp, "max_slippage_bp", minimum=0),
        max_venue_share_pct=_decimal(raw.max_venue_share_pct, "max_venue_share_pct",
                                     positive=True, maximum=100),
        max_pov_pct=_decimal(raw.max_pov_pct, "max_pov_pct", minimum=0, maximum=100),
        limit_px=None if raw.limit_px is None else _decimal(raw.limit_px, "limit_px", positive=True),
    )


def _levels(levels, *, bids: bool) -> tuple[tuple[Decimal, Decimal], ...]:
    if not _sequence(levels) or not levels:
        raise ValueError("empty or invalid book side")
    depth = defaultdict(Decimal)
    for row in levels:
        if not _sequence(row) or len(row) != 2:
            raise ValueError("invalid book level")
        px = _decimal(row[0], "level price", positive=True)
        depth[px] += _decimal(row[1], "level quantity", positive=True)
    return tuple(sorted(depth.items(), reverse=bids))


def _book(raw: VenueQuoteBook) -> VenueQuoteBook:
    bids = _levels(raw.bids, bids=True)
    asks = _levels(raw.asks, bids=False)
    if bids[0][0] >= asks[0][0]:
        raise ValueError("crossed or locked book")
    return replace(
        raw, bids=bids, asks=asks,
        taker_fee_bp=_decimal(raw.taker_fee_bp, "taker_fee_bp", minimum=-9999, maximum=9999),
        maker_fee_bp=_decimal(raw.maker_fee_bp, "maker_fee_bp", minimum=-9999, maximum=9999),
        lot_size=_decimal(raw.lot_size, "lot_size", positive=True),
        tick_size=_decimal(raw.tick_size, "tick_size", positive=True),
        min_notional_usd=_decimal(raw.min_notional_usd, "min_notional_usd", minimum=0),
        adv_usd=None if raw.adv_usd is None else _decimal(raw.adv_usd, "adv_usd", minimum=0),
        daily_vol_bp=None if raw.daily_vol_bp is None else _decimal(raw.daily_vol_bp, "daily_vol_bp", minimum=0),
    )


def _market(order, books, now_ms, max_book_age_ms):
    if not _sequence(books):
        raise ValueError("invalid books")
    snapshots = defaultdict(list)
    rejected = []
    for raw in books:
        if isinstance(raw, Mapping):
            try:
                raw = VenueQuoteBook(**raw)
            except TypeError:
                raw = None
        if not isinstance(raw, VenueQuoteBook) or not _label(raw.venue) or not _label(raw.symbol):
            rejected.append(Rejection("invalid book fields"))
            continue
        if raw.symbol != order.symbol or (
            order.allowed_venues is not None and raw.venue not in order.allowed_venues
        ):
            continue
        if type(raw.ts_ms) is not int or not 0 <= raw.ts_ms <= now_ms:
            rejected.append(Rejection("invalid or future book timestamp", raw.venue))
            continue
        snapshots[raw.venue].append(raw)

    eligible = {}
    for venue, history in sorted(snapshots.items()):
        latest = max(raw.ts_ms for raw in history)
        current = [raw for raw in history if raw.ts_ms == latest]
        if len(current) != 1:
            rejected.append(Rejection("ambiguous latest book", venue))
        elif now_ms - latest > max_book_age_ms:
            rejected.append(Rejection("stale book", venue))
        elif not order.reduce_only and (
            not isinstance(current[0].health, str) or current[0].health != "up"
        ):
            rejected.append(Rejection("venue blocks openings", venue))
        else:
            try:
                eligible[venue] = _book(current[0])
            except ValueError as exc:
                rejected.append(Rejection(str(exc), venue))
    mids = sorted((q.bids[0][0] + q.asks[0][0]) / 2 for q in eligible.values())
    middle = len(mids) // 2
    reference = (mids[middle] + mids[(len(mids) - 1) // 2]) / 2 if mids else None
    return eligible, reference, tuple(sorted(rejected, key=lambda r: (r.venue or "", r.reason)))


def _floor(qty: Decimal, step: Decimal) -> Decimal:
    return (qty // step) * step


def _ceil(qty: Decimal, step: Decimal) -> Decimal:
    rounded = _floor(qty, step)
    return rounded + step if rounded < qty else rounded


def _sign(order: ParentOrder) -> int:
    return 1 if order.side == "buy" else -1


def _fee(book: VenueQuoteBook, maker: bool) -> Decimal:
    return (book.maker_fee_bp if maker else book.taker_fee_bp) / _BP


def _limit(px: Decimal, book: VenueQuoteBook, sign: int, maker: bool) -> Decimal:
    # IOC limits reach the level. Maker prices round away from the spread.
    return _ceil(px, book.tick_size) if (sign == 1) != maker else _floor(px, book.tick_size)


def _candidates(order, book, reference, emergency, maker):
    sign = _sign(order)
    factor = 1 + sign * _fee(book, maker)
    if maker:
        touch, depth = (book.bids if sign == 1 else book.asks)[0]
        levels = ((_limit(touch, book, sign, True), depth),)
    else:
        levels = book.asks if sign == 1 else book.bids
    for px, size in levels:
        limit = _limit(px, book, sign, maker)
        if limit <= 0 or size < book.lot_size:
            continue
        if order.limit_px is not None and sign * (limit - order.limit_px) > 0:
            continue
        if not emergency and sign * (limit * factor - reference) * _BP > reference * order.max_slippage_bp:
            continue
        yield (sign * px * factor, book.venue, sign * px, size)


def _route(venue, fills, book, sign, maker):
    qty = sum((fill.qty for fill in fills), _ZERO)
    gross = sum((fill.px * fill.qty for fill in fills), _ZERO)
    worst = max((fill.px for fill in fills), key=lambda px: sign * px)
    return VenueRoute(venue, qty, _limit(worst, book, sign, maker), gross,
                      gross * _fee(book, maker), tuple(fills))


def _meets_minimum(route, book):
    return min(route.notional_usd, route.qty * route.limit_px) >= book.min_notional_usd


def _largest_valid_prefix(route, book, sign, maker):
    if _meets_minimum(route, book):
        return route.qty
    if sign == 1:
        return _ZERO  # Buy notional can only decrease as the clip shrinks.
    valid = qty = _ZERO
    for level in route.levels:
        qty += level.qty
        if qty * _limit(level.px, book, sign, maker) >= book.min_notional_usd:
            valid = qty
    return valid


def _greedy(target, levels, books, caps, budgets, sign, maker):
    fills = defaultdict(list)
    used = defaultdict(Decimal)
    spent = defaultdict(Decimal)
    remaining = target
    for _, venue, signed_px, size in levels:
        book = books[venue]
        px = sign * signed_px
        qty = _floor(min(remaining, size, caps[venue] - used[venue]), book.lot_size)
        if venue in budgets:
            units = (budgets[venue] - spent[venue]) // (px * _ADV_SCALE * book.lot_size)
            qty = min(qty, units * book.lot_size)
        if qty:
            fills[venue].append(LevelAllocation(px, qty))
            used[venue] += qty
            if venue in budgets:
                spent[venue] += qty * px * _ADV_SCALE
            remaining -= qty
            if not remaining:
                break
    return tuple(_route(venue, rows, books[venue], sign, maker) for venue, rows in fills.items())


def _allocate(order, books, reference, *, emergency, maker=False, pov=False):
    sign = _sign(order)
    target = order.target_qty
    emergency = emergency and order.reduce_only and not maker
    levels = {v: tuple(_candidates(order, b, reference, emergency, maker)) for v, b in books.items()}
    venues = [v for v, rows in levels.items() if rows]
    budgets = {
        v: books[v].adv_usd * order.horizon_s * order.max_pov_pct
        for v in venues if pov and books[v].adv_usd is not None
    }
    def capacities(cap):
        result = {}
        for venue in venues:
            alone = _greedy(target, levels[venue], books, {venue: cap}, budgets, sign, maker)
            result[venue] = _largest_valid_prefix(alone[0], books[venue], sign, maker) if alone else _ZERO
        return result

    # Ignore venues with no placeable clip when deciding if this is a
    # single-venue reduction. Preflight minima before merging ladders.
    caps = capacities(target * order.max_venue_share_pct / _PERCENT)
    if order.reduce_only and order.max_venue_share_pct != _PERCENT:
        full_caps = capacities(target)
        if sum(qty > 0 for qty in full_caps.values()) == 1:
            caps = full_caps
    merged = sorted(level for v, cap in caps.items() if cap for level in levels[v])
    while merged:
        routes = _greedy(target, merged, books, caps, budgets, sign, maker)
        invalid = [r for r in routes if not _meets_minimum(r, books[r.venue])]
        if not invalid:
            return routes, levels
        # Reclaim a sub-minimum tail and re-walk the remaining book.
        route = invalid[-1]
        venue = route.venue
        caps[venue] = _largest_valid_prefix(route, books[venue], sign, maker)
        if not caps[venue]:
            merged = [level for level in merged if level[1] != venue]
    return (), levels


def _remaining(target, quantities):
    routed = sum(quantities, _ZERO)
    residual = target - routed
    if residual < 0 or routed + residual != target:
        raise ArithmeticError("quantity conservation failed")
    return residual


def _costs(routes, sign, mid):
    qty = sum((r.qty for r in routes), _ZERO)
    gross = sum((r.notional_usd for r in routes), _ZERO)
    effective = gross + sign * sum((r.fee_usd for r in routes), _ZERO)
    return qty, gross, effective, sign * (effective - qty * mid) if mid is not None else _ZERO


def _ratio(num, den):
    with localcontext(_RATIOS):
        return num / den


def _split(order, books, reference, rejections, emergency):
    routes, levels = _allocate(order, books, reference, emergency=emergency)
    sign = _sign(order)
    qty, _, effective, cost = _costs(routes, sign, reference)
    residual = _remaining(order.target_qty, (r.qty for r in routes))
    if not qty:
        return SplitPlan(routes, residual, reference, None, None, None, None, None, None, rejections)
    comparisons = []
    for venue, ladder in levels.items():
        alone = _greedy(qty, ladder, books, {venue: qty}, {}, sign, False)
        if alone and alone[0].qty == qty and _meets_minimum(alone[0], books[venue]):
            comparisons.append((_costs(alone, sign, reference)[3], venue))
    denom = qty * reference
    baseline_cost, baseline = min(comparisons) if comparisons else (None, None)
    savings = baseline_cost - cost if baseline_cost is not None else None
    return SplitPlan(
        routes, residual, reference, _ratio(effective, qty), _ratio(cost * _BP, denom),
        baseline, None if baseline_cost is None else _ratio(baseline_cost * _BP, denom),
        savings, None if savings is None else _ratio(savings * _BP, denom), rejections,
    )


def _settings(now_ms, max_book_age_ms, allow_emergency_sweep):
    _time(now_ms, "now_ms")
    _time(max_book_age_ms, "max_book_age_ms")
    if type(allow_emergency_sweep) is not bool:
        raise ValueError("invalid allow_emergency_sweep")


def plan_multi_venue_split(
    order: ParentOrder, books: Sequence[VenueQuoteBook], now_ms: int, *,
    max_book_age_ms: int = _DEFAULT_BOOK_AGE_MS, allow_emergency_sweep: bool = False,
) -> SplitPlan:
    """Estimate a single taker sweep, without the schedule's ADV budget."""
    _settings(now_ms, max_book_age_ms, allow_emergency_sweep)
    with localcontext(_EXACT):
        order = _order(order, now_ms)
        market = _market(order, books, now_ms, max_book_age_ms)
        return _split(order, *market, allow_emergency_sweep)


def _profile(algo: str, now_ms: int, cfg: SORConfig):
    if algo not in _ALGOS:
        raise ValueError("unsupported algo")
    if algo == "SWEEP_IOC":
        return 1, None
    count = cfg.slice_count
    weights = cfg.volume_profile_weights
    if algo == "VWAP":
        if cfg.volume_profile_ts_ms is not None:
            _time(cfg.volume_profile_ts_ms, "volume profile timestamp", maximum=now_ms)
        if not _sequence(weights) or not weights:
            raise ValueError("VWAP needs a nonempty volume profile")
        count = len(weights) if count is None else count
        if count != len(weights):
            raise ValueError("slice_count must match the volume profile")
    count = _time(5 if count is None else count, "slice_count", minimum=1, maximum=1_000)
    if algo == "VWAP":
        return count, tuple(_decimal(w, "volume profile weight", positive=True) for w in weights)
    return count, (_ONE,) * count


def _trajectory(order, book, count, risk):
    weights = (_ONE,) * count
    vol = book.daily_vol_bp if book.daily_vol_bp is not None else _PERCENT
    with localcontext(_RATIOS):
        k = _URGENCY[order.urgency] * risk.sqrt() * vol / _PERCENT
        if k < Decimal("1e-20"):
            return weights
        # Evaluate the sinh ratio with negative exponents to avoid overflow.
        scale = 1 - (-2 * k).exp()
        remaining = [_ONE]
        for i in range(1, count):
            t = Decimal(i) / count
            fraction = (-k * t).exp() * (1 - (-2 * k * (1 - t)).exp()) / scale
            remaining.append(fraction.quantize(Decimal("1e-48")))
        remaining.append(_ZERO)
        return tuple(a - b for a, b in zip(remaining, remaining[1:]))


def _child_routes(route, book, sign, maker, weights):
    # Allocate whole lots by cumulative weight and carry fractions forward.
    # Walk the original allocations in price order without reusing depth.
    lots = route.qty // book.lot_size
    total_weight = sum(weights, _ZERO)
    levels = deque(route.levels)
    placed = _ZERO
    cumulative = _ZERO
    pending = []
    children = []
    for index, weight in enumerate(weights):
        cumulative += weight
        scheduled = (lots * cumulative) // total_weight
        size = (scheduled - placed) * book.lot_size
        placed = scheduled
        while size:
            level = levels.popleft()
            take = min(size, level.qty)
            pending.append(LevelAllocation(level.px, take))
            size -= take
            if take < level.qty:
                levels.appendleft(LevelAllocation(level.px, level.qty - take))
        if pending:
            child = _route(route.venue, pending, book, sign, maker)
            if _meets_minimum(child, book):
                children.append((index, child))
                pending = []
    while pending:
        index, previous = children.pop()
        pending = [*previous.levels, *pending]
        child = _route(route.venue, pending, book, sign, maker)
        if _meets_minimum(child, book):
            children.append((index, child))
            break
    return children


def _schedule(order, books, reference, rejections, now_ms, algo, cfg, split=None):
    count, weights = _profile(algo, now_ms, cfg)
    risk = _decimal(cfg.risk_aversion, "risk_aversion", minimum=0)
    maker = algo == "POST_ONLY_MAKER"
    emergency = cfg.allow_emergency_sweep and algo == "SWEEP_IOC"
    has_adv = any(b.adv_usd is not None for b in books.values())
    if split is not None and algo == "SWEEP_IOC" and not has_adv:
        routes = split.routes
    else:
        routes, _ = _allocate(order, books, reference, emergency=emergency, maker=maker, pov=has_adv)
    uncapped = routes
    if has_adv:
        uncapped, _ = _allocate(order, books, reference, emergency=emergency, maker=maker)
    by_slice = defaultdict(list)
    for route in routes:
        book = books[route.venue]
        if algo == "SWEEP_IOC":
            by_slice[0].append(route)
            continue
        profile = _trajectory(order, book, count, risk) if algo == "IS_MIN" else weights
        for index, child in _child_routes(route, book, _sign(order), maker, profile):
            by_slice[index].append(child)
    slices = tuple(
        ChildSlice(now_ms + order.horizon_s * 1000 * i // count,
                   sum((r.qty for r in children), _ZERO), tuple(children))
        for i, children in sorted(by_slice.items())
    )
    return AlgoSchedule(algo, slices, _remaining(order.target_qty, (c.qty for c in slices)),
                        routes != uncapped, rejections)


def plan_algo_schedule(
    order: ParentOrder, books: Sequence[VenueQuoteBook], now_ms: int, algo: str = "TWAP", *,
    slice_count: int | None = None, volume_profile_weights: Sequence[Decimal] | None = None,
    volume_profile_ts_ms: int | None = None, risk_aversion: Decimal = _ONE,
    max_book_age_ms: int = _DEFAULT_BOOK_AGE_MS, allow_emergency_sweep: bool = False,
) -> AlgoSchedule:
    """Return as-of child proposals. VWAP weights must be known at now_ms."""
    _settings(now_ms, max_book_age_ms, allow_emergency_sweep)
    cfg = SORConfig(algo, max_book_age_ms, allow_emergency_sweep, slice_count,
                    volume_profile_weights, volume_profile_ts_ms, risk_aversion)
    with localcontext(_EXACT):
        order = _order(order, now_ms)
        market = _market(order, books, now_ms, max_book_age_ms)
        return _schedule(order, *market, now_ms, algo, cfg)


@dataclass(frozen=True)
class FusionSchedule:
    """An :class:`AlgoSchedule` with the microstructure-fusion decision that shaped it.

    Exact conservation:
    ``internal_crossed_qty + planned_target_qty + deferred_qty == original_target_qty``.
    The schedule's own ``unfilled_qty`` is measured against ``planned_target_qty``.
    """

    schedule: AlgoSchedule
    regime: str
    requested_algo: str
    selected_algo: str
    passive: bool
    immediate_cross: bool
    clip_size_multiplier: Decimal
    original_target_qty: Decimal
    planned_target_qty: Decimal
    deferred_qty: Decimal
    slice_count: int | None
    reasons: tuple[str, ...]
    controls_sha256: str
    three_plane_isolated: bool = True
    optimal_order_type: str = ORDER_TYPE_ADAPTIVE_TWAP
    internal_crossed_qty: Decimal = _ZERO
    participation_cap_pct: Decimal = _PERCENT
    cascade_victim_side: bool = False
    tca_shortfall_bp: Decimal | None = None
    venue_routing_scores: tuple[tuple[str, Decimal], ...] = ()


def plan_with_microstructure_fusion(
    order: ParentOrder, venues: Sequence[VenueQuoteBook], fusion_ctrl: FusionControls | Mapping,
    now_ms: int, *, algo: str = "TWAP", slice_count: int | None = None,
    volume_profile_weights: Sequence[Decimal] | None = None, volume_profile_ts_ms: int | None = None,
    risk_aversion: Decimal = _ONE, max_book_age_ms: int = _DEFAULT_BOOK_AGE_MS,
    allow_emergency_sweep: bool = False,
    internal_cross_qty: Decimal = _ZERO,
    tca_shortfall_bp: Decimal | None = None,
    venue_profiles: Sequence[VenueExecutionProfile | Mapping] | None = None,
) -> FusionSchedule:
    """Plan an order's child schedule under institutional microstructure-fusion controls.

    * ``reduce_only`` parent: crosses immediately as ``SWEEP_IOC`` (``IOC_REDUCE_ONLY``)
      with the full quantity (optionally netting verified internal counter-flow first
      when ``internal_cross_qty > 0`` and ``internal_cross_priority`` is True). A risk
      reduction is never made passive, shrunk, POV-throttled, deferred or blocked.
      The same holds for a control object carrying a ``reduce_only``/``halt``/``flatten``
      override: the order is planned as ``plan_algo_schedule`` would.
    * Internal-cross netting: for active opens with ``internal_cross_qty > 0`` and
      ``internal_cross_priority=True``, ``min(target, internal_cross_qty)`` nets first
      before clip/POV/slicing applies to the external residual.
    * O2 cascade direction & TCA shortfall conditioning: buying into a downward
      long-liq cascade or selling into an upward short-squeeze cascade (victim side),
      or a TCA shortfall forecast exceeding ``order.max_slippage_bp``, enforces
      passive ``POST_ONLY_MAKER`` (``ALO_POST_ONLY``) and tighter POV participation.
    * Opening parent with ``block_fresh_opens`` (O4 defence, stale telemetry):
      nothing is planned (``DEFER_TOXIC``) and the whole target is deferred.
    * Optional ``venue_profiles`` scores venues with HL Cancel-Priority & HIP-3
      Growth Mode awareness and excludes unhealthy/stale venues for openings only.
    """
    _settings(now_ms, max_book_age_ms, allow_emergency_sweep)
    if algo not in _ALGOS:
        raise ValueError("unsupported algo")
    cross_avail = _decimal(internal_cross_qty, "internal_cross_qty", minimum=0)
    explicit_shortfall = None if tca_shortfall_bp is None else _decimal(tca_shortfall_bp, "tca_shortfall_bp")
    options = {"max_book_age_ms": max_book_age_ms, "allow_emergency_sweep": allow_emergency_sweep}
    with localcontext(_EXACT):
        parent = _order(order, now_ms)
        ctrl = controls_for_market(fusion_ctrl, parent.symbol, now_ms)
        original = parent.target_qty

        active_venues: Sequence[VenueQuoteBook] = venues
        v_scores: tuple[tuple[str, Decimal], ...] = ()
        if venue_profiles is not None:
            scored = score_venue_routing(
                venue_profiles, ctrl, now_ms=now_ms, reduce_only=parent.reduce_only,
            )
            v_scores = tuple((row["venue"], row["score"]) for row in scored)
            if not parent.reduce_only:
                ineligible = {row["venue"] for row in scored if not row["eligible"]}
                if ineligible:
                    active_venues = [
                        b for b in venues
                        if not (isinstance(b, VenueQuoteBook) and b.venue.strip().lower() in ineligible)
                    ]

        def plan(target: ParentOrder, name: str, count: int | None, books: Sequence[VenueQuoteBook] = active_venues) -> AlgoSchedule:
            return plan_algo_schedule(
                target, books, now_ms, name, slice_count=count, volume_profile_weights=volume_profile_weights,
                volume_profile_ts_ms=volume_profile_ts_ms, risk_aversion=risk_aversion, **options)

        def result(
            schedule, selected, passive, cross, planned, count, reasons, *,
            order_type: str, crossed: Decimal = _ZERO, pov_cap: Decimal = _PERCENT,
            victim: bool = False, shortfall: Decimal | None = None,
        ):
            net_base = original - crossed
            if net_base == _ZERO:
                applied_clip = _ONE
            else:
                applied_clip = _ratio(planned, net_base) if planned != net_base else _ONE
            deferred = original - crossed - planned
            return FusionSchedule(
                schedule, ctrl.regime, algo, selected, passive, cross, applied_clip, original,
                planned, deferred, count, tuple(reasons), ctrl.controls_sha256,
                optimal_order_type=order_type,
                internal_crossed_qty=crossed,
                participation_cap_pct=pov_cap,
                cascade_victim_side=victim,
                tca_shortfall_bp=shortfall,
                venue_routing_scores=v_scores,
            )

        if parent.reduce_only:
            if cross_avail > _ZERO and ctrl.internal_cross_priority:
                crossed = min(original, cross_avail)
                residual = original - crossed
                if residual == _ZERO:
                    empty = AlgoSchedule("SWEEP_IOC", (), _ZERO, False, ())
                    return result(
                        empty, "SWEEP_IOC", False, True, _ZERO, None,
                        ("REDUCE_ONLY_INTERNAL_CROSS_FULL",),
                        order_type=ORDER_TYPE_CROSS_INTERNAL, crossed=crossed, pov_cap=_PERCENT,
                        shortfall=explicit_shortfall,
                    )
                schedule = plan_algo_schedule(replace(parent, target_qty=residual), venues, now_ms, "SWEEP_IOC", **options)
                return result(
                    schedule, "SWEEP_IOC", False, True, residual, None,
                    ("REDUCE_ONLY_INTERNAL_CROSS_NETTED", "REDUCE_ONLY_CROSS_IMMEDIATELY"),
                    order_type=ORDER_TYPE_IOC_REDUCE_ONLY, crossed=crossed, pov_cap=_PERCENT,
                    shortfall=explicit_shortfall,
                )
            schedule = plan_algo_schedule(parent, venues, now_ms, "SWEEP_IOC", **options)
            return result(
                schedule, "SWEEP_IOC", False, True, original, None,
                ("REDUCE_ONLY_CROSS_IMMEDIATELY",),
                order_type=ORDER_TYPE_IOC_REDUCE_ONLY, pov_cap=_PERCENT,
                shortfall=explicit_shortfall,
            )
        if ctrl.risk_reduction_override:
            return result(
                plan(parent, algo, slice_count, venues), algo, False, False, original, slice_count,
                ("RISK_REDUCTION_OVERRIDE_UNCHANGED",),
                order_type=ORDER_TYPE_IOC_REDUCE_ONLY, pov_cap=_PERCENT,
                shortfall=explicit_shortfall,
            )

        if ctrl.block_fresh_opens:
            blocked = AlgoSchedule(algo, (), original, False, (Rejection("fusion_block_fresh_opens"),))
            return result(
                blocked, algo, False, False, _ZERO, None, ("FUSION_BLOCK_FRESH_OPENS", *ctrl.reasons),
                order_type=ORDER_TYPE_DEFER_TOXIC, pov_cap=_ZERO, shortfall=explicit_shortfall,
            )

        crossed = min(original, cross_avail) if (cross_avail > _ZERO and ctrl.internal_cross_priority) else _ZERO
        net_target = original - crossed
        if net_target == _ZERO:
            empty = AlgoSchedule(algo, (), _ZERO, False, ())
            return result(
                empty, algo, False, False, _ZERO, None, (*ctrl.reasons, "FUSION_INTERNAL_CROSS_FULL"),
                order_type=ORDER_TYPE_CROSS_INTERNAL, crossed=crossed, pov_cap=ctrl.participation_cap_pct,
                shortfall=explicit_shortfall,
            )

        planned = net_target * ctrl.clip_size_multiplier
        if len(planned.as_tuple().digits) > 38:
            planned = planned.quantize(_ONE.scaleb(planned.adjusted() - 37), rounding=ROUND_DOWN)
        if not planned or planned.adjusted() < -38:
            blocked = AlgoSchedule(algo, (), net_target, False, (Rejection("fusion_block_fresh_opens"),))
            return result(
                blocked, algo, False, False, _ZERO, None, ("FUSION_BLOCK_FRESH_OPENS", *ctrl.reasons),
                order_type=ORDER_TYPE_DEFER_TOXIC, crossed=crossed, pov_cap=_ZERO, shortfall=explicit_shortfall,
            )

        victim = (
            (ctrl.magnet_direction == "DOWN" and parent.side == "buy")
            or (ctrl.magnet_direction == "UP" and parent.side == "sell")
        )
        eff_shortfall = explicit_shortfall if explicit_shortfall is not None else ctrl.tca_shortfall_forecast_bp
        shortfall_passive = eff_shortfall is not None and eff_shortfall > parent.max_slippage_bp
        use_passive = ctrl.force_alo_passive or victim or shortfall_passive
        selected = "POST_ONLY_MAKER" if use_passive else algo

        eff_pov = min(parent.max_pov_pct, ctrl.participation_cap_pct)
        if victim and eff_pov > _ZERO:
            eff_pov = min(eff_pov, max(Decimal("0.5"), _ratio(ctrl.participation_cap_pct, Decimal(2))))
        if len(eff_pov.as_tuple().digits) > 38:
            eff_pov = eff_pov.quantize(Decimal("0.0001"), rounding=ROUND_DOWN)

        count = slice_count
        reasons = list(ctrl.reasons)
        if crossed > _ZERO:
            reasons.append("FUSION_INTERNAL_CROSS_NETTED")
        if victim:
            reasons.append("O2_CASCADE_VICTIM_SIDE_DEFENSIVE")
        if shortfall_passive:
            reasons.append("TCA_SHORTFALL_EXCEEDS_SLIPPAGE_BUDGET")
        if use_passive:
            reasons.append("FUSION_PASSIVE_ALO")
        if planned != net_target:
            reasons.append("FUSION_CLIP_REDUCED")
            if count is None and selected not in ("VWAP", "SWEEP_IOC"):
                count = min(1000, int((Decimal(5) / ctrl.clip_size_multiplier).to_integral_value(ROUND_CEILING)))

        if crossed > _ZERO and crossed * Decimal(4) >= original:
            order_type = ORDER_TYPE_CROSS_INTERNAL
        elif use_passive:
            order_type = ORDER_TYPE_ALO_POST_ONLY
        else:
            order_type = ORDER_TYPE_ADAPTIVE_TWAP

        conditioned_parent = replace(parent, target_qty=planned, max_pov_pct=eff_pov)
        return result(
            plan(conditioned_parent, selected, count), selected,
            use_passive, False, planned, count, reasons,
            order_type=order_type, crossed=crossed, pov_cap=eff_pov,
            victim=victim, shortfall=eff_shortfall,
        )


def _json_ready(value):
    if isinstance(value, Decimal):
        return format(value.normalize(_EXACT.copy()), "f") if value else "0"
    if isinstance(value, dict):
        return {key: _json_ready(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    return value


def _canonical(doc: dict) -> bytes:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def build_sor_plan(orders, books, now_ms: int, cfg: SORConfig | None = None) -> dict:
    """Build independent per-parent scenarios and aggregate reference-weighted costs."""
    cfg = SORConfig() if cfg is None else cfg
    if not isinstance(cfg, SORConfig) or cfg.algo not in _ALGOS:
        raise ValueError("invalid SORConfig")
    _settings(now_ms, cfg.max_book_age_ms, cfg.allow_emergency_sweep)
    if not _sequence(orders) or not _sequence(books):
        raise ValueError("invalid orders or books")
    with localcontext(_EXACT):
        plans = []
        accepted = []
        rejected = Counter()
        rejected_books = Counter()
        for raw in orders:
            try:
                accepted.append(_order(raw, now_ms))
            except ValueError as exc:
                rejected[str(exc)] += 1
        counts = Counter(o.order_id for o in accepted)
        algo_mix = Counter()
        total_gross = total_cost = cost_denom = savings = savings_denom = _ZERO
        for order in sorted(accepted, key=lambda o: o.order_id):
            if counts[order.order_id] != 1:
                rejected["duplicate order_id"] += 1
                continue
            market = _market(order, books, now_ms, cfg.max_book_age_ms)
            rejected_books.update(market[2])
            algo = order.algo or cfg.algo
            split = _split(order, *market, cfg.allow_emergency_sweep and algo == "SWEEP_IOC")
            try:
                schedule = _schedule(order, *market, now_ms, algo, cfg, split=split)
            except ValueError as exc:
                rejected[str(exc)] += 1
                continue
            mid = split.reference_px
            routes = [r for child in schedule.slices for r in child.routes]
            qty, gross, _, cost = _costs(routes, _sign(order), mid)
            total_gross += gross
            total_cost += cost
            if qty:
                cost_denom += qty * mid
            if split.sor_savings_usd is not None:
                savings += split.sor_savings_usd
                savings_denom += (order.target_qty - split.unfilled_qty) * mid
            algo_mix[algo] += 1
            plans.append({
                "order_ref": sha256(order.order_id.encode("ascii")).hexdigest(),
                "symbol": order.symbol,
                "side": order.side,
                "reduce_only": order.reduce_only,
                "target_qty": order.target_qty,
                "split": asdict(split),
                "schedule": asdict(schedule),
            })
        doc = _json_ready({
            "schema": SCHEMA,
            "paper_shadow_only": PAPER_SHADOW_ONLY,
            "live_order_capable": LIVE_ORDER_CAPABLE,
            "now_ms": now_ms,
            "plans": plans,
            "summary": {
                "orders_planned": len(plans),
                "total_notional_usd": total_gross,
                "avg_all_in_cost_bp": _ratio(total_cost * _BP, cost_denom) if cost_denom else None,
                "total_sor_savings_usd": savings,
                "avg_sor_savings_bp": _ratio(savings * _BP, savings_denom) if savings_denom else None,
                "unfilled_order_count": sum(p["schedule"]["unfilled_qty"] > 0 for p in plans),
                "recommended_algo_mix": dict(sorted(algo_mix.items())),
            },
            "rejections": [
                {"kind": "order", "reason": reason, "count": count}
                for reason, count in sorted(rejected.items())
            ] + [
                {"kind": "book", **asdict(item), "count": count}
                for item, count in sorted(rejected_books.items(), key=lambda row: (row[0].venue or "", row[0].reason))
            ],
        })
    doc["plan_sha256"] = sha256(_canonical(doc)).hexdigest()
    return doc


def verify_sor_plan(doc: dict) -> bool:
    """Verify the schema marker and the SHA-256 of the canonical JSON body."""
    if (not isinstance(doc, dict) or doc.get("schema") != SCHEMA
            or doc.get("paper_shadow_only") is not True or doc.get("live_order_capable") is not False):
        return False
    body = {key: value for key, value in doc.items() if key != "plan_sha256"}
    try:
        return doc.get("plan_sha256") == sha256(_canonical(body)).hexdigest()
    except (TypeError, ValueError, RecursionError):
        return False


def sor_digest_series(frames: Sequence[Mapping], cfg: SORConfig | None = None) -> list[int]:
    """Hash each independent as-of frame. Invalid envelopes emit zero."""
    digests = []
    watermark = 0
    for frame in frames:
        if not isinstance(frame, Mapping):
            digests.append(0)
            continue
        now_ms = frame.get("now_ms")
        try:
            _time(now_ms, "now_ms", minimum=watermark)
            doc = build_sor_plan(frame.get("orders"), frame.get("books"), now_ms, cfg)
        except ValueError:
            digests.append(0)
            continue
        watermark = now_ms
        digests.append(int(doc["plan_sha256"], 16))
    return digests


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write an offline SOR sample plan")
    parser.add_argument("--offline-sample", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)

    from apex.fsutil import write_durable

    now_ms = 1_000_000
    order = ParentOrder("sample-parent", "BTC", "buy", Decimal(2))
    books = [
        VenueQuoteBook(venue, "BTC", ((Decimal(bid), Decimal(3)),), ((Decimal(ask), Decimal(3)),),
                       now_ms, Decimal(fee), Decimal(1), Decimal("0.001"), Decimal(1), Decimal(10))
        for venue, bid, ask, fee in (
            ("hyperliquid", 49_999, 50_001, "4.5"),
            ("intafaced", 49_996, 50_004, "7"),
            ("binance", 49_995, 50_005, "5"),
        )
    ]
    write_durable(args.out, _canonical(build_sor_plan([order], books, now_ms)) + b"\n", backup=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
