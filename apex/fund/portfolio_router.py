"""Pure paper portfolio planning from explicit proprietary-account snapshots."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from decimal import MAX_EMAX, MIN_EMIN, Context, Decimal, Inexact

from apex.institutional_exec_fusion import (
    FusionControls,
    ORDER_TYPE_ADAPTIVE_TWAP,
    ORDER_TYPE_ALO_POST_ONLY,
    ORDER_TYPE_CROSS_INTERNAL,
    ORDER_TYPE_IOC_REDUCE_ONLY,
    ThreePlaneIsolationError as _FusionIsolationError,
    controls_for_market,
    scan_three_plane,
)


PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
STANDARD_SLEEVES = ("prop_mm", "cross_venue_arb", "hip3_arb", "hedge_fund_core", "mev_evm")
FRONTIER_SLEEVES = (
    "frontier_f01", "frontier_f02", "frontier_f03", "frontier_f04",
    "frontier_f05", "frontier_f06", "frontier_f07", "frontier_f08",
)
ALL_CENTER_BOOK_SLEEVES = STANDARD_SLEEVES + FRONTIER_SLEEVES

_ZERO = Decimal("0")
_ONE = Decimal("1")
_TWO = Decimal("2")
_ADDRESS = re.compile(r"0x[0-9a-f]{40}")
_FORBIDDEN_KEYS = (
    "customerorder", "clientorder", "retailorder", "retailflow", "userorder", "enduserorder",
    "customerfund", "clientfund", "retailfund", "userfund", "enduserfund",
    "custodialfund", "custodialwallet", "custodialaccount", "thirdpartyfund",
    "customeraccount", "clientaccount", "retailaccount", "useraccount",
    "customerbalance", "clientbalance", "customerdeposit", "clientdeposit",
    "customerwithdrawal", "clientwithdrawal", "intafacedcustomer", "intafaceduser", "builderclient",
    "privatekey", "privkey", "secret", "seed", "mnemonic", "password", "passphrase",
    "apikey", "accesstoken", "authtoken", "refreshtoken", "credential", "signingkey",
)


class ThreePlaneIsolationError(ValueError):
    """Isolation failure identified by field or key path only."""


@dataclass(frozen=True)
class PlaneIsolationConfig:
    apex_trading_address: str = field(repr=False)
    apex_account_mode: str = "unified"
    intafaced_builder_address: str = field(default="", repr=False)
    intafaced_builder_mode: str = "standard"


@dataclass(frozen=True)
class SleeveBudget:
    sleeve: str
    capital_usd: Decimal
    max_gross_usd: Decimal
    max_net_usd: Decimal
    max_drawdown_pct: Decimal
    allowed_venues: Collection[str]
    mode: str = "NORMAL"


@dataclass(frozen=True)
class SleeveIntent:
    intent_id: str
    sleeve: str
    venue: str
    symbol: str
    side: str
    qty: Decimal
    limit_px: Decimal
    mid_px: Decimal
    reduce_only: bool = False
    reason: str = field(default="", repr=False)
    metadata: Mapping[str, object] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class VenueState:
    venue: str
    equity_usd: Decimal
    margin_used_usd: Decimal
    margin_tier: str = "GREEN"
    health: str = "up"
    max_margin_use: Decimal = Decimal("0.80")
    positions_usd: Mapping[str, Decimal] | None = None


@dataclass(frozen=True)
class InternalCrossFill:
    venue: str
    symbol: str
    buy_sleeve: str
    sell_sleeve: str
    buy_intent_id: str
    sell_intent_id: str
    qty: Decimal
    exec_px: Decimal
    notional_usd: Decimal
    saved_fee_usd: Decimal


@dataclass(frozen=True)
class ExternalRouteOrder:
    route_id: str
    venue: str
    symbol: str
    side: str
    qty: Decimal
    limit_px: Decimal
    reduce_only: bool
    contributing_sleeves: tuple[str, ...]
    source_intent_ids: tuple[str, ...]


@dataclass(frozen=True)
class RejectedIntent:
    intent_id: str | None
    reason: str


@dataclass(frozen=True)
class PortfolioPlan:
    now_ms: int
    accepted_intents: tuple[SleeveIntent, ...]
    internal_fills: tuple[InternalCrossFill, ...]
    external_orders: tuple[ExternalRouteOrder, ...]
    rejections: tuple[RejectedIntent, ...]
    plan_sha256: str


def _scan_payload(value: object, path: str, ancestors: set[int]) -> None:
    if isinstance(value, (Mapping, list, tuple)):
        if id(value) in ancestors:
            raise ThreePlaneIsolationError(path)
        ancestors.add(id(value))
        try:
            if isinstance(value, Mapping):
                for key, child in value.items():
                    if not isinstance(key, str):
                        raise ThreePlaneIsolationError(path)
                    key_path = f"{path}.{key}"
                    normalized = re.sub(r"[^a-z0-9]", "", key.casefold())
                    if any(term in normalized for term in _FORBIDDEN_KEYS):
                        raise ThreePlaneIsolationError(key_path)
                    _scan_payload(child, key_path, ancestors)
            else:
                for index, child in enumerate(value):
                    _scan_payload(child, f"{path}[{index}]", ancestors)
        finally:
            ancestors.remove(id(value))
    elif value is None or isinstance(value, (str, int)):
        return
    elif isinstance(value, Decimal) and value.is_finite():
        return
    elif isinstance(value, float) and math.isfinite(value):
        return
    else:
        raise ThreePlaneIsolationError(path)


def _assert_payload(value: object, path: str) -> None:
    try:
        _scan_payload(value, path, set())
    except RecursionError:
        raise ThreePlaneIsolationError(path) from None


def assert_three_plane_isolation(config: PlaneIsolationConfig, payload: object = None) -> None:
    """Validate account boundaries and scan a JSON-like routing payload."""
    if not isinstance(config, PlaneIsolationConfig):
        raise ThreePlaneIsolationError("isolation")
    if config.apex_account_mode != "unified":
        raise ThreePlaneIsolationError("apex_account_mode")
    if config.intafaced_builder_mode != "standard":
        raise ThreePlaneIsolationError("intafaced_builder_mode")
    if not isinstance(config.apex_trading_address, str):
        raise ThreePlaneIsolationError("apex_trading_address")
    apex = config.apex_trading_address.strip().lower()
    if not _ADDRESS.fullmatch(apex):
        raise ThreePlaneIsolationError("apex_trading_address")
    if not isinstance(config.intafaced_builder_address, str):
        raise ThreePlaneIsolationError("intafaced_builder_address")
    builder = config.intafaced_builder_address.strip().lower()
    if builder and (not _ADDRESS.fullmatch(builder) or builder == apex):
        raise ThreePlaneIsolationError("intafaced_builder_address")
    _assert_payload(payload, "payload")


def _finite(value: object) -> bool:
    return isinstance(value, Decimal) and value.is_finite()


def _nonnegative(value: object) -> bool:
    return _finite(value) and value >= _ZERO


def _name(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


# Size each operation for its operands and trap rounding that would change value.
# No operation inherits the caller's Decimal precision, exponent limits or traps.
def _exact_context(precision: int) -> Context:
    return Context(prec=precision, Emax=MAX_EMAX, Emin=MIN_EMIN, traps=[Inexact])


def _add(left: Decimal, right: Decimal) -> Decimal:
    if not left:
        return right
    if not right:
        return left
    units = min(left.as_tuple().exponent, right.as_tuple().exponent)
    digits = max(left.adjusted(), right.adjusted()) - units + 2
    return _exact_context(digits).add(left, right)


def _multiply(left: Decimal, right: Decimal) -> Decimal:
    if not left or not right:
        return _ZERO
    digits = len(left.as_tuple().digits) + len(right.as_tuple().digits)
    return _exact_context(digits).multiply(left, right)


def _total(values: Iterable[Decimal]) -> Decimal:
    total = _ZERO
    for value in values:
        total = _add(total, value)
    return total


def _signed(side: str, amount: Decimal) -> Decimal:
    return amount if side == "buy" else amount.copy_negate()


def _valid_intent(intent: SleeveIntent) -> bool:
    return (
        all(_name(value) for value in (intent.intent_id, intent.sleeve, intent.venue, intent.symbol))
        and intent.side in ("buy", "sell")
        and type(intent.reduce_only) is bool
        and isinstance(intent.reason, str)
        and all(_finite(value) and value > _ZERO for value in (intent.qty, intent.limit_px, intent.mid_px))
    )


def _opening_gate(
    intent: SleeveIntent,
    budget: SleeveBudget | None,
    venue: VenueState | None,
    drawdown: Decimal | None,
    positions: Mapping[tuple[str, str], Decimal] | None,
    amber_scale: Decimal,
) -> str | None:
    if not isinstance(budget, SleeveBudget) or budget.sleeve != intent.sleeve or not all(
        _nonnegative(value)
        for value in (budget.capital_usd, budget.max_gross_usd, budget.max_net_usd, budget.max_drawdown_pct)
    ):
        return "sleeve_budget"
    if (
        not isinstance(budget.allowed_venues, Collection)
        or isinstance(budget.allowed_venues, (str, bytes))
        or not all(_name(name) for name in budget.allowed_venues)
    ):
        return "sleeve_budget"
    if budget.mode != "NORMAL":
        return "sleeve_mode"
    if intent.venue not in budget.allowed_venues:
        return "venue_not_allowed"
    if not _nonnegative(drawdown) or not isinstance(positions, Mapping):
        return "sleeve_telemetry"
    if not all(
        isinstance(market, tuple) and len(market) == 2
        and all(_name(part) for part in market) and _finite(exposure)
        for market, exposure in positions.items()
    ):
        return "sleeve_telemetry"
    if drawdown > budget.max_drawdown_pct:
        return "drawdown"
    if not isinstance(venue, VenueState) or venue.venue != intent.venue or not all(
        _nonnegative(value) for value in (venue.equity_usd, venue.margin_used_usd, venue.max_margin_use)
    ):
        return "venue_telemetry"
    if venue.equity_usd == _ZERO or venue.max_margin_use > _ONE:
        return "venue_telemetry"
    if venue.positions_usd is not None and (
        not isinstance(venue.positions_usd, Mapping)
        or not all(_name(symbol) and _finite(value) for symbol, value in venue.positions_usd.items())
    ):
        return "venue_telemetry"
    if venue.health != "up":
        return "venue_health"
    if venue.margin_tier not in ("GREEN", "AMBER"):
        return "margin_tier"
    if venue.margin_used_usd > _multiply(venue.equity_usd, venue.max_margin_use):
        return "venue_margin"
    if venue.margin_tier == "AMBER" and amber_scale == _ZERO:
        return "amber_no_openings"
    return None


def _reserve_opening(
    intent: SleeveIntent, budget: SleeveBudget, positions: dict[tuple[str, str], Decimal],
) -> str | None:
    market = (intent.venue, intent.symbol)
    delta = _signed(intent.side, _multiply(intent.qty, intent.mid_px))
    updated = _add(positions.get(market, _ZERO), delta)
    other = [exposure for key, exposure in positions.items() if key != market]
    if _total([updated.copy_abs(), *(exposure.copy_abs() for exposure in other)]) > budget.max_gross_usd:
        return "gross_cap"
    if _total([updated, *other]).copy_abs() > budget.max_net_usd:
        return "net_cap"
    positions[market] = updated
    return None


def _priority(intent: SleeveIntent) -> tuple[bool, str, str]:
    return (not intent.reduce_only, intent.sleeve, intent.intent_id)


def _hash(payload: object) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _match_market(
    legs: list[SleeveIntent], remaining: dict[str, Decimal], fee_rate: Decimal,
) -> list[InternalCrossFill]:
    fills = []
    mid = legs[0].mid_px
    bids = [leg for leg in legs if leg.side == "buy" and leg.limit_px >= mid]
    offers = [leg for leg in legs if leg.side == "sell" and leg.limit_px <= mid]
    for buy in bids:
        for sell in offers:
            if not remaining[buy.intent_id]:
                break
            if buy.sleeve == sell.sleeve or not remaining[sell.intent_id]:
                continue
            qty = min(remaining[buy.intent_id], remaining[sell.intent_id])
            remaining[buy.intent_id] = _add(remaining[buy.intent_id], qty.copy_negate())
            remaining[sell.intent_id] = _add(remaining[sell.intent_id], qty.copy_negate())
            notional = _multiply(qty, mid)
            fills.append(InternalCrossFill(
                buy.venue, buy.symbol, buy.sleeve, sell.sleeve, buy.intent_id, sell.intent_id,
                qty, mid, notional, _multiply(_multiply(notional, fee_rate), _TWO),
            ))
    return fills


def _external_orders(
    accepted: list[SleeveIntent], remaining: Mapping[str, Decimal], now_ms: int,
) -> tuple[ExternalRouteOrder, ...]:
    groups: dict[tuple[str, str, str, Decimal, bool], list[SleeveIntent]] = {}
    for intent in accepted:
        if remaining[intent.intent_id]:
            key = (intent.venue, intent.symbol, intent.side, intent.limit_px, intent.reduce_only)
            groups.setdefault(key, []).append(intent)
    orders = []
    for (venue, symbol, side, limit_px, reduce_only), legs in groups.items():
        sleeves = tuple(sorted({leg.sleeve for leg in legs}))
        source_ids = tuple(leg.intent_id for leg in legs)
        allocations = tuple((source_id, remaining[source_id]) for source_id in source_ids)
        qty = _total(amount for _, amount in allocations)
        route_id = _hash((now_ms, venue, symbol, side, limit_px, reduce_only, allocations))
        orders.append(ExternalRouteOrder(
            route_id, venue, symbol, side, qty, limit_px, reduce_only, sleeves, source_ids,
        ))
    return tuple(orders)


def _verify_conservation(
    markets: Mapping[tuple[str, str], list[SleeveIntent]], fills: Iterable[InternalCrossFill],
    orders: Iterable[ExternalRouteOrder], remaining: Mapping[str, Decimal],
) -> None:
    crossed: dict[str, Decimal] = {}
    for fill in fills:
        for intent_id in (fill.buy_intent_id, fill.sell_intent_id):
            crossed[intent_id] = _add(crossed.get(intent_id, _ZERO), fill.qty)

    routed: dict[str, Decimal] = {}
    external_net: dict[tuple[str, str], Decimal] = {}
    for order in orders:
        market = (order.venue, order.symbol)
        external_net[market] = _add(external_net.get(market, _ZERO), _signed(order.side, order.qty))
        for intent_id in order.source_intent_ids:
            if intent_id in routed:
                raise RuntimeError("duplicate external allocation")
            routed[intent_id] = remaining[intent_id]
        if _total(routed[intent_id] for intent_id in order.source_intent_ids) != order.qty:
            raise RuntimeError("external order quantity is not conserved")

    for market, legs in markets.items():
        for leg in legs:
            internal = crossed.get(leg.intent_id, _ZERO)
            external = routed.get(leg.intent_id, _ZERO)
            if _add(internal, external) != leg.qty:
                raise RuntimeError("intent quantity is not conserved")
        if external_net.get(market, _ZERO) != _total(_signed(leg.side, leg.qty) for leg in legs):
            raise RuntimeError("market net flow is not conserved")


def route_portfolio_cycle(
    intents: Iterable[SleeveIntent],
    *,
    isolation: PlaneIsolationConfig,
    now_ms: int,
    budgets: Mapping[str, SleeveBudget],
    venues: Mapping[str, VenueState],
    sleeve_positions_usd: Mapping[str, Mapping[tuple[str, str], Decimal]] | None = None,
    sleeve_drawdowns_pct: Mapping[str, Decimal] | None = None,
    fee_rates: Mapping[str, Decimal] | None = None,
    amber_opening_scale: Decimal = Decimal("0.50"),
    payload: object = None,
) -> PortfolioPlan:
    """Plan a cycle without mutating its inputs.

    Sleeve positions are signed USD marks by (venue, symbol). Openings reserve
    capacity at the supplied mid against those marks and earlier accepted
    openings. Reductions do not release opening capacity in the same cycle.
    Markets with conflicting mids are dropped and exposure is recalculated
    without their orders.
    Margin limits apply to each venue's reported snapshot. The caller supplies
    causal mids and telemetry for now_ms. Drawdowns use percentage points, and
    fee rates are per-leg decimal fractions (missing rates imply no fee saving).
    Accepted quantities reflect AMBER scaling. Diagnostics stay out of plans.
    """
    assert_three_plane_isolation(isolation, payload)
    if type(now_ms) is not int or now_ms < 0:
        raise ValueError("invalid now_ms")
    if not _nonnegative(amber_opening_scale) or amber_opening_scale > _ONE:
        raise ValueError("invalid amber_opening_scale")
    fee_rates = fee_rates or {}
    if not all(_nonnegative(rate) for rate in fee_rates.values()):
        raise ValueError("invalid fee_rates")
    sleeve_positions_usd = sleeve_positions_usd or {}
    sleeve_drawdowns_pct = sleeve_drawdowns_pct or {}

    valid = []
    rejected = []
    ids = set()
    for index, intent in enumerate(intents):
        path = f"intents[{index}]"
        if not isinstance(intent, SleeveIntent):
            if isinstance(intent, (Mapping, list, tuple)):
                _assert_payload(intent, path)
            rejected.append(RejectedIntent(None, "invalid_intent"))
            continue
        _assert_payload(intent.metadata, f"{path}.metadata")
        intent_id = intent.intent_id if _name(intent.intent_id) else None
        if intent_id is not None:
            if intent_id in ids:
                raise ValueError("duplicate intent ID")
            ids.add(intent_id)
        if _valid_intent(intent):
            valid.append(replace(intent, reason="", metadata=None))
        else:
            rejected.append(RejectedIntent(intent_id, "invalid_intent"))

    candidates = []
    for intent in sorted(valid, key=_priority):
        if not intent.reduce_only:
            venue = venues.get(intent.venue)
            reason = _opening_gate(
                intent, budgets.get(intent.sleeve), venue,
                sleeve_drawdowns_pct.get(intent.sleeve), sleeve_positions_usd.get(intent.sleeve),
                amber_opening_scale,
            )
            if reason is not None:
                rejected.append(RejectedIntent(intent.intent_id, reason))
                continue
            if venue.margin_tier == "AMBER":
                intent = replace(intent, qty=_multiply(intent.qty, amber_opening_scale))
        candidates.append(intent)

    # Removing a market can revoke a net offset used by another opening.
    # Each retry removes at least one market and starts from the input marks.
    while True:
        accepted = []
        cap_rejections = []
        markets: dict[tuple[str, str], list[SleeveIntent]] = {}
        projected: dict[str, dict[tuple[str, str], Decimal]] = {}
        for intent in candidates:
            if not intent.reduce_only:
                if intent.sleeve not in projected:
                    projected[intent.sleeve] = dict(sleeve_positions_usd[intent.sleeve])
                reason = _reserve_opening(intent, budgets[intent.sleeve], projected[intent.sleeve])
                if reason is not None:
                    cap_rejections.append(RejectedIntent(intent.intent_id, reason))
                    continue
            accepted.append(intent)
            markets.setdefault((intent.venue, intent.symbol), []).append(intent)

        conflicting_markets = {
            market for market, legs in markets.items()
            if any(leg.mid_px != legs[0].mid_px for leg in legs)
        }
        if not conflicting_markets:
            rejected.extend(cap_rejections)
            break
        remaining_candidates = []
        for intent in candidates:
            if (intent.venue, intent.symbol) in conflicting_markets:
                rejected.append(RejectedIntent(intent.intent_id, "mid_mismatch"))
            else:
                remaining_candidates.append(intent)
        candidates = remaining_candidates

    remaining = {intent.intent_id: intent.qty for intent in accepted}
    fills = []
    for market, legs in sorted(markets.items()):
        fills.extend(_match_market(legs, remaining, fee_rates.get(market[0], _ZERO)))
    orders = _external_orders(accepted, remaining, now_ms)
    _verify_conservation(markets, fills, orders, remaining)
    rejections = tuple(sorted(rejected, key=lambda reject: (reject.intent_id or "", reject.reason)))
    plan = PortfolioPlan(now_ms, tuple(accepted), tuple(fills), orders, rejections, "")
    canonical = asdict(plan)
    del canonical["plan_sha256"]
    return replace(plan, plan_sha256=_hash(canonical))


# ---------------------------------------------------------------------------
# Opt-in microstructure fusion hook (Wave 28-B). route_portfolio_cycle is unchanged.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FusionSuppression:
    """Opening quantity withheld from the external send by the fusion overlay."""

    intent_id: str
    venue: str
    symbol: str
    side: str
    qty: Decimal
    reason: str


@dataclass(frozen=True)
class RoutedOrderDirective:
    """Institutional execution directive attached to each external routed ticket."""

    route_id: str
    venue: str
    symbol: str
    side: str
    reduce_only: bool
    optimal_order_type: str
    urgency: str
    participation_cap_pct: Decimal
    clip_size_multiplier: Decimal
    regime: str


@dataclass(frozen=True)
class FusionPortfolioPlan:
    """A sealed :class:`PortfolioPlan` plus the exact quantity the overlay withheld.

    Conservation per accepted intent: crossed + routed + suppressed == accepted qty.
    """

    plan: PortfolioPlan
    suppressions: tuple[FusionSuppression, ...]
    controls: tuple[tuple[str, str, str], ...]
    three_plane_isolated: bool
    fusion_sha256: str
    order_directives: tuple[RoutedOrderDirective, ...] = ()
    internal_crossed_notional_usd: Decimal = _ZERO


def _verify_fusion_conservation(
    base: PortfolioPlan, sealed: PortfolioPlan, suppressions: Iterable[FusionSuppression],
) -> None:
    """Prove the overlay only removed opening residual and accounted for every unit."""
    if [o for o in sealed.external_orders if o.reduce_only] != [o for o in base.external_orders if o.reduce_only]:
        raise RuntimeError("fusion changed a risk reduction")
    if sealed.internal_fills != base.internal_fills or sealed.accepted_intents != base.accepted_intents:
        raise RuntimeError("fusion changed internal crossing")
    withheld: dict[str, Decimal] = {}
    withheld_net: dict[tuple[str, str], Decimal] = {}
    for item in suppressions:
        if item.qty <= _ZERO:
            raise RuntimeError("fusion suppression must be positive")
        withheld[item.intent_id] = _add(withheld.get(item.intent_id, _ZERO), item.qty)
        market = (item.venue, item.symbol)
        withheld_net[market] = _add(withheld_net.get(market, _ZERO), _signed(item.side, item.qty))
    after = {order.source_intent_ids: order for order in sealed.external_orders}
    if not set(after) <= {order.source_intent_ids for order in base.external_orders}:
        raise RuntimeError("fusion invented an external order")
    net_before: dict[tuple[str, str], Decimal] = {}
    net_after: dict[tuple[str, str], Decimal] = {}
    for order in base.external_orders:
        market = (order.venue, order.symbol)
        net_before[market] = _add(net_before.get(market, _ZERO), _signed(order.side, order.qty))
        kept = after.get(order.source_intent_ids)
        kept_qty = kept.qty if kept is not None else _ZERO
        removed = _total(withheld.get(intent_id, _ZERO) for intent_id in order.source_intent_ids)
        if kept_qty > order.qty or _add(kept_qty, removed) != order.qty:
            raise RuntimeError("fusion opening residual is not conserved")
    for order in sealed.external_orders:
        market = (order.venue, order.symbol)
        net_after[market] = _add(net_after.get(market, _ZERO), _signed(order.side, order.qty))
    for market, before in net_before.items():
        if _add(net_after.get(market, _ZERO), withheld_net.get(market, _ZERO)) != before:
            raise RuntimeError("fusion market net flow is not conserved")


def route_with_microstructure_fusion(
    intents: Iterable[SleeveIntent],
    fusion_ctrl: FusionControls | Mapping[str, FusionControls],
    *,
    isolation: PlaneIsolationConfig,
    now_ms: int,
    budgets: Mapping[str, SleeveBudget],
    venues: Mapping[str, VenueState],
    sleeve_positions_usd: Mapping[str, Mapping[tuple[str, str], Decimal]] | None = None,
    sleeve_drawdowns_pct: Mapping[str, Decimal] | None = None,
    fee_rates: Mapping[str, Decimal] | None = None,
    amber_opening_scale: Decimal = Decimal("0.50"),
    payload: object = None,
) -> FusionPortfolioPlan:
    """Route a cycle with the microstructure overlay applied to opening residuals only.

    Internal crossing runs first inside :func:`route_portfolio_cycle` at the
    intents' common mid, so zero-fee crosses precede every external send. Then,
    per market, the fusion controls act on the **net opening residual**: a
    ``clip_size_multiplier`` below 1 scales it exactly (``route_id`` is
    recomputed from the clipped allocations) and ``block_fresh_opens`` withholds
    it. Reduction-first (``reduce_only``) intents and orders are never touched,
    delayed or re-sized, whatever the controls say, and a corrupt control
    object yields defensive controls (fresh opens stop) instead of raising.
    Withheld quantity is reported in ``suppressions`` so conservation holds
    exactly: crossed + routed + suppressed == accepted for every intent.
    Clipped quantities are exact products; venue lot rounding stays with the
    executor.

    A market whose controls disable internal crossing (O4 defence or stale
    telemetry, ``internal_cross_priority=False``) has its opening intents
    rejected before routing with reason ``fusion_block_fresh_opens``: an
    untrusted mark must not move PnL between sleeves. ``fusion_ctrl`` is one
    :class:`FusionControls` (for its own underlying, or ``"*"``) or a mapping
    keyed by underlying; a market without controls is treated defensively.
    """
    assert_three_plane_isolation(isolation, payload)
    if type(now_ms) is not int or now_ms < 0:
        raise ValueError("invalid now_ms")
    try:  # keys only: a corrupt control object must degrade to defensive controls, never raise
        scan_three_plane(fusion_ctrl)
    except _FusionIsolationError:
        raise ThreePlaneIsolationError("fusion_ctrl") from None

    cache: dict[object, FusionControls] = {}

    def controls(symbol: object) -> FusionControls:
        key = symbol if isinstance(symbol, str) else None
        if key not in cache:
            try:
                cache[key] = controls_for_market(fusion_ctrl, symbol, now_ms)
            except _FusionIsolationError:
                raise ThreePlaneIsolationError("fusion_ctrl") from None
        return cache[key]

    seen: set[str] = set()
    kept_items: list[object] = []
    pre_rejected: list[RejectedIntent] = []
    for index, item in enumerate(intents):
        if not isinstance(item, SleeveIntent):
            kept_items.append(item)
            continue
        _assert_payload(item.metadata, f"intents[{index}].metadata")
        if _name(item.intent_id):
            if item.intent_id in seen:
                raise ValueError("duplicate intent ID")
            seen.add(item.intent_id)
        if _valid_intent(item) and not item.reduce_only:
            ctrl = controls(item.symbol)
            if ctrl.block_fresh_opens and not ctrl.internal_cross_priority:
                pre_rejected.append(RejectedIntent(item.intent_id, "fusion_block_fresh_opens"))
                continue
        kept_items.append(item)

    base = route_portfolio_cycle(
        kept_items, isolation=isolation, now_ms=now_ms, budgets=budgets, venues=venues,
        sleeve_positions_usd=sleeve_positions_usd, sleeve_drawdowns_pct=sleeve_drawdowns_pct,
        fee_rates=fee_rates, amber_opening_scale=amber_opening_scale, payload=payload,
    )

    crossed: dict[str, Decimal] = {}
    for fill in base.internal_fills:
        for intent_id in (fill.buy_intent_id, fill.sell_intent_id):
            crossed[intent_id] = _add(crossed.get(intent_id, _ZERO), fill.qty)
    accepted = {intent.intent_id: intent for intent in base.accepted_intents}

    orders: list[ExternalRouteOrder] = []
    suppressions: list[FusionSuppression] = []
    for order in base.external_orders:
        factor = _ONE
        if not order.reduce_only:
            ctrl = controls(order.symbol)
            factor = _ZERO if ctrl.block_fresh_opens else min(_ONE, ctrl.clip_size_multiplier)
        if factor == _ONE:
            orders.append(order)
            continue
        allocations = []
        for intent_id in order.source_intent_ids:
            remaining = _add(accepted[intent_id].qty, crossed.get(intent_id, _ZERO).copy_negate())
            routed = _multiply(remaining, factor)
            withheld = _add(remaining, routed.copy_negate())
            allocations.append((intent_id, routed))
            if withheld:
                suppressions.append(FusionSuppression(
                    intent_id, order.venue, order.symbol, order.side, withheld,
                    "fusion_clip" if factor else "fusion_block_fresh_opens",
                ))
        qty = _total(amount for _, amount in allocations)
        if qty:
            route_id = _hash((now_ms, order.venue, order.symbol, order.side, order.limit_px,
                              order.reduce_only, tuple(allocations)))
            orders.append(replace(order, qty=qty, route_id=route_id))

    if pre_rejected or orders != list(base.external_orders):
        rejections = tuple(sorted([*base.rejections, *pre_rejected],
                                  key=lambda reject: (reject.intent_id or "", reject.reason)))
        sealed = replace(base, external_orders=tuple(orders), rejections=rejections, plan_sha256="")
        canonical = asdict(sealed)
        del canonical["plan_sha256"]
        sealed = replace(sealed, plan_sha256=_hash(canonical))
    else:
        sealed = base
    suppressions.sort(key=lambda item: (item.intent_id, item.reason))
    _verify_fusion_conservation(base, sealed, suppressions)

    directives: list[RoutedOrderDirective] = []
    for order in sealed.external_orders:
        if order.reduce_only:
            directives.append(RoutedOrderDirective(
                order.route_id, order.venue, order.symbol, order.side, True,
                ORDER_TYPE_IOC_REDUCE_ONLY, "IMMEDIATE", Decimal("100"), _ONE,
                "RISK_REDUCTION_IMMUNE",
            ))
        else:
            ctrl = controls(order.symbol)
            ext_order_type = ctrl.optimal_order_type
            if ext_order_type == ORDER_TYPE_CROSS_INTERNAL:
                ext_order_type = ORDER_TYPE_ALO_POST_ONLY if ctrl.force_alo_passive else ORDER_TYPE_ADAPTIVE_TWAP
            urgency = "PASSIVE_DEFENSIVE" if ctrl.force_alo_passive else "NORMAL"
            directives.append(RoutedOrderDirective(
                order.route_id, order.venue, order.symbol, order.side, False,
                ext_order_type, urgency, ctrl.participation_cap_pct, ctrl.clip_size_multiplier,
                ctrl.regime,
            ))
    crossed_notional = _total(fill.notional_usd for fill in sealed.internal_fills)

    summary = tuple(sorted({(ctrl.symbol, ctrl.regime, ctrl.controls_sha256) for ctrl in cache.values()}))
    digest = _hash({
        "plan": sealed.plan_sha256, "controls": summary,
        "suppressions": [asdict(item) for item in suppressions],
        "order_directives": [asdict(item) for item in directives],
        "internal_crossed_notional_usd": crossed_notional,
    })
    return FusionPortfolioPlan(
        sealed, tuple(suppressions), summary, True, digest,
        order_directives=tuple(directives),
        internal_crossed_notional_usd=crossed_notional,
    )


# ---------------------------------------------------------------------------
# Wave 49-S5 (Pure Lane A): Center Book Internal Crossing (P13) across all
# active sleeves + F01-F08 frontier signals under BOCPD/Conformal risk scaling.
# ---------------------------------------------------------------------------

BOCPD_DEFENSIVE_SCALE = Decimal("0.15")
BOCPD_VALID_REGIMES = frozenset({
    "STABLE", "TRANSITION_WATCH", "CHANGEPOINT_TRIGGER", "POST_SHOCK_STABILIZING",
})


@dataclass(frozen=True)
class BocpdConformalRiskScale:
    """Causal BOCPD + Adaptive Conformal sizing telemetry for one sleeve (or '*' global default)."""

    sleeve: str
    changepoint_prob: Decimal
    conformal_uncertainty_ratio: Decimal
    size_multiplier: Decimal
    regime_state: str
    as_of_ms: int
    max_age_ms: int = 3_600_000


@dataclass(frozen=True)
class BocpdScaleAdjustment:
    """Exact opening quantity trimmed by BOCPD/Conformal scaling prior to internal crossing."""

    intent_id: str
    sleeve: str
    original_qty: Decimal
    scaled_qty: Decimal
    trimmed_qty: Decimal
    applied_multiplier: Decimal
    regime_state: str
    degraded_fail_closed: bool


@dataclass(frozen=True)
class CenterBookCrossingPlan:
    """Sealed Center Book (P13) plan uniting standard sleeves + F01-F08 under BOCPD/Conformal scaling."""

    plan: PortfolioPlan
    bocpd_adjustments: tuple[BocpdScaleAdjustment, ...]
    standard_sleeves_active: tuple[str, ...]
    frontier_sleeves_active: tuple[str, ...]
    gross_accepted_notional_usd: Decimal
    internal_crossed_side_notional_usd: Decimal
    internal_matched_notional_usd: Decimal
    external_routed_notional_usd: Decimal
    estimated_fee_savings_usd: Decimal
    crossing_efficiency_pct: Decimal
    three_plane_isolated: bool
    center_book_sha256: str


def _resolve_bocpd_scale(
    scales: Mapping[str, BocpdConformalRiskScale] | None,
    sleeve: str,
    now_ms: int,
) -> tuple[Decimal, str, bool]:
    """Return (multiplier, regime_label, degraded_fail_closed). Never blocks reductions (caller checks reduce_only)."""
    if not scales:
        return (_ONE, "UNSCALED", False)
    entry = scales.get(sleeve) if sleeve in scales else scales.get("*")
    if entry is None:
        return (_ONE, "UNSCALED", False)
    if not isinstance(entry, BocpdConformalRiskScale):
        return (BOCPD_DEFENSIVE_SCALE, "BOCPD_FAIL_CLOSED_MALFORMED", True)
    if (
        not _finite(entry.changepoint_prob) or entry.changepoint_prob < _ZERO or entry.changepoint_prob > _ONE
        or not _finite(entry.conformal_uncertainty_ratio) or entry.conformal_uncertainty_ratio < _ZERO
        or not _finite(entry.size_multiplier) or entry.size_multiplier < _ZERO or entry.size_multiplier > _ONE
        or entry.regime_state not in BOCPD_VALID_REGIMES
        or type(entry.as_of_ms) is not int or entry.as_of_ms < 0
        or type(entry.max_age_ms) is not int or entry.max_age_ms <= 0
    ):
        return (BOCPD_DEFENSIVE_SCALE, "BOCPD_FAIL_CLOSED_INVALID", True)
    age_ms = now_ms - entry.as_of_ms
    if age_ms < -60_000 or age_ms > entry.max_age_ms:
        return (BOCPD_DEFENSIVE_SCALE, "BOCPD_FAIL_CLOSED_STALE", True)

    mult = entry.size_multiplier
    if entry.regime_state == "CHANGEPOINT_TRIGGER" or entry.changepoint_prob >= Decimal("0.70"):
        mult = min(mult, Decimal("0.25"))
    elif (
        entry.regime_state == "TRANSITION_WATCH"
        or entry.changepoint_prob >= Decimal("0.40")
        or entry.conformal_uncertainty_ratio >= Decimal("1.50")
    ):
        mult = min(mult, Decimal("0.50"))
    elif entry.regime_state == "POST_SHOCK_STABILIZING":
        mult = min(mult, Decimal("0.75"))
    return (max(_ZERO, min(_ONE, mult)), entry.regime_state, False)


def _ratio_pct_q4(numerator: Decimal, denominator: Decimal) -> Decimal:
    if denominator <= _ZERO:
        return Decimal("0.0000")
    ctx = Context(prec=50, Emax=MAX_EMAX, Emin=MIN_EMIN)
    val = ctx.multiply(ctx.divide(numerator, denominator), Decimal("100"))
    return val.quantize(Decimal("0.0001"))


def route_center_book_cycle(
    intents: Iterable[SleeveIntent],
    *,
    isolation: PlaneIsolationConfig,
    now_ms: int,
    budgets: Mapping[str, SleeveBudget],
    venues: Mapping[str, VenueState],
    sleeve_positions_usd: Mapping[str, Mapping[tuple[str, str], Decimal]] | None = None,
    sleeve_drawdowns_pct: Mapping[str, Decimal] | None = None,
    fee_rates: Mapping[str, Decimal] | None = None,
    amber_opening_scale: Decimal = Decimal("0.50"),
    bocpd_scales: Mapping[str, BocpdConformalRiskScale] | None = None,
    payload: object = None,
) -> CenterBookCrossingPlan:
    """Plan a Center Book (P13) internal crossing cycle across all active sleeves + F01-F08 under BOCPD/Conformal scaling.

    Invariants:
      1. Mechanical ``assert_three_plane_isolation(isolation, payload)`` runs first (Intafaced Plane 1/2
         customer-order and customer-fund keys are unconditionally rejected).
      2. BOCPD/Conformal risk scaling acts ONLY on opening intents (`reduce_only=False`). Stale or malformed
         BOCPD telemetry fails closed to defensive ``0.15x`` sizing for openings; risk reductions are 100% immune.
      3. Opposing intents from any distinct sleeves (standard sleeves + ``frontier_f01``..``frontier_f08``) on
         the same ``(venue, symbol)`` cross internally at ``mid_px`` with zero fee before any external send.
      4. Exact Decimal conservation verified on both quantity (`original == scaled + trimmed`,
         `accepted == crossed + routed`) and notional (`gross == crossed_side + external`).
    """
    assert_three_plane_isolation(isolation, payload)
    if type(now_ms) is not int or now_ms < 0:
        raise ValueError("invalid now_ms")
    if bocpd_scales is not None and not isinstance(bocpd_scales, Mapping):
        raise ValueError("bocpd_scales must be a mapping")
    if bocpd_scales:
        for key, val in bocpd_scales.items():
            if not isinstance(key, str):
                raise ThreePlaneIsolationError("bocpd_scales")
            _assert_payload({key: None}, "bocpd_scales")
            if isinstance(val, Mapping):
                _assert_payload(val, f"bocpd_scales.{key}")

    scaled_items: list[object] = []
    adjustments: list[BocpdScaleAdjustment] = []
    bocpd_zero_rejected: list[RejectedIntent] = []

    for index, item in enumerate(intents):
        if not isinstance(item, SleeveIntent):
            scaled_items.append(item)
            continue
        _assert_payload(item.metadata, f"intents[{index}].metadata")
        if _valid_intent(item) and not item.reduce_only and bocpd_scales:
            mult, regime, degraded = _resolve_bocpd_scale(bocpd_scales, item.sleeve, now_ms)
            if mult < _ONE:
                new_qty = _multiply(item.qty, mult)
                trimmed = _add(item.qty, new_qty.copy_negate())
                if _add(new_qty, trimmed) != item.qty:
                    raise RuntimeError("BOCPD scaling quantity is not conserved")
                adjustments.append(
                    BocpdScaleAdjustment(
                        intent_id=item.intent_id,
                        sleeve=item.sleeve,
                        original_qty=item.qty,
                        scaled_qty=new_qty,
                        trimmed_qty=trimmed,
                        applied_multiplier=mult,
                        regime_state=regime,
                        degraded_fail_closed=degraded,
                    )
                )
                if new_qty == _ZERO:
                    bocpd_zero_rejected.append(RejectedIntent(item.intent_id, "bocpd_zero_scale"))
                    continue
                item = replace(item, qty=new_qty)
        scaled_items.append(item)

    plan = route_portfolio_cycle(
        scaled_items,
        isolation=isolation,
        now_ms=now_ms,
        budgets=budgets,
        venues=venues,
        sleeve_positions_usd=sleeve_positions_usd,
        sleeve_drawdowns_pct=sleeve_drawdowns_pct,
        fee_rates=fee_rates,
        amber_opening_scale=amber_opening_scale,
        payload=payload,
    )
    if bocpd_zero_rejected:
        rejections = tuple(sorted([*plan.rejections, *bocpd_zero_rejected], key=lambda r: (r.intent_id or "", r.reason)))
        plan = replace(plan, rejections=rejections, plan_sha256="")
        canonical = asdict(plan)
        del canonical["plan_sha256"]
        plan = replace(plan, plan_sha256=_hash(canonical))

    mids = {(leg.venue, leg.symbol): leg.mid_px for leg in plan.accepted_intents}
    gross = _total(_multiply(leg.qty, leg.mid_px) for leg in plan.accepted_intents)
    matched = _total(fill.notional_usd for fill in plan.internal_fills)
    crossed_side = _multiply(matched, _TWO)
    external = _total(_multiply(order.qty, mids[(order.venue, order.symbol)]) for order in plan.external_orders)
    if _add(crossed_side, external) != gross:
        raise RuntimeError("center book notional is not conserved")
    savings = _total(fill.saved_fee_usd for fill in plan.internal_fills)
    eff_pct = _ratio_pct_q4(crossed_side, gross)

    active_sleeves = {leg.sleeve for leg in plan.accepted_intents}
    std_active = tuple(sorted(s for s in active_sleeves if s in STANDARD_SLEEVES))
    fr_active = tuple(sorted(s for s in active_sleeves if s in FRONTIER_SLEEVES))
    adjustments.sort(key=lambda a: (a.sleeve, a.intent_id))

    digest = _hash({
        "plan_sha256": plan.plan_sha256,
        "bocpd_adjustments": [asdict(a) for a in adjustments],
        "standard_sleeves_active": std_active,
        "frontier_sleeves_active": fr_active,
        "gross_accepted_notional_usd": gross,
        "internal_crossed_side_notional_usd": crossed_side,
        "external_routed_notional_usd": external,
        "estimated_fee_savings_usd": savings,
        "crossing_efficiency_pct": eff_pct,
        "three_plane_isolated": True,
    })
    return CenterBookCrossingPlan(
        plan=plan,
        bocpd_adjustments=tuple(adjustments),
        standard_sleeves_active=std_active,
        frontier_sleeves_active=fr_active,
        gross_accepted_notional_usd=gross,
        internal_crossed_side_notional_usd=crossed_side,
        internal_matched_notional_usd=matched,
        external_routed_notional_usd=external,
        estimated_fee_savings_usd=savings,
        crossing_efficiency_pct=eff_pct,
        three_plane_isolated=True,
        center_book_sha256=digest,
    )
