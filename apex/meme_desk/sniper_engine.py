"""M1/M2/M7 paper entry plans and executable exit policies."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from apex.meme_shield import (
    D, ZERO, Authority, Buy, Holders, Instrument, Observation, Sell, ShieldSnapshot, Stamp,
    evaluate_exit_triggers, evaluate_fast_gate, factory_identities, number, require_causal,
)

LAUNCHPADS = frozenset({
    ("solana", "pump.fun"), ("solana", "letsbonk"),
    ("base", "zora"), ("base", "clanker"), ("bsc", "four.meme"),
})
_FACTORY_FLAGS = frozenset({"deployer_history", "network_membership", "same_block_bundle"})


@dataclass(frozen=True)
class TradeSignal:
    strategy: str
    market: Instrument
    decision: Stamp
    side: str = "long"
    last_entry_slot: int | None = None
    entry_timeout_ms: int = 5_000
    close_at_ms: int | None = None
    max_hold_ms: int | None = None
    stop_fraction: Decimal | None = None
    wallet: str | None = None
    size_multiplier: Decimal = D(1)
    tip_budget_sol: Decimal | None = None
    shield_exemptions: tuple[str, ...] = ()

    def __post_init__(self):
        if self.side not in {"long", "short"} or self.entry_timeout_ms < 0:
            raise ValueError("invalid trade side or entry timeout")
        if self.last_entry_slot is not None and self.last_entry_slot < self.decision.slot:
            raise ValueError("entry slot window has passed")
        if self.close_at_ms is not None and self.close_at_ms <= self.decision.ms:
            raise ValueError("scheduled exit must follow the decision")
        number(self.size_multiplier, positive=True)
        if self.tip_budget_sol is not None:
            number(self.tip_budget_sol)
        if self.stop_fraction is not None and number(self.stop_fraction, positive=True) >= 1:
            raise ValueError("invalid stop fraction")
        if self.shield_exemptions and (
            self.strategy != "M2" or set(self.shield_exemptions) - _FACTORY_FLAGS
        ):
            raise ValueError("invalid shield exemptions")


@dataclass(frozen=True)
class TipFloor(Observation):
    minimum_sol: Decimal


def _tip_budget(decision: Stamp, floor: TipFloor | None, ceiling: Decimal) -> Decimal:
    number(ceiling)
    if floor is None:
        return ceiling
    require_causal(decision, floor)
    return min(ceiling, number(floor.minimum_sol) * D("1.15"))


def normalize_launchpad(chain: str, venue: str) -> tuple[str, str]:
    chain, venue = chain.strip().lower(), venue.strip().lower()
    venue = {"bonk.fun": "letsbonk", "zora.co": "zora"}.get(venue, venue)
    if (chain, venue) not in LAUNCHPADS:
        raise ValueError("unsupported launchpad")
    return chain, venue


def plan_sniper(
    view: ShieldSnapshot, *, factory_blacklist: frozenset[str] = frozenset(),
    tip_floor: TipFloor | None = None, max_tip_sol: Decimal = D(".02"),
) -> TradeSignal | None:
    launch = view.launch
    chain, venue = normalize_launchpad(launch.chain, launch.venue)
    report = evaluate_fast_gate(view)
    if (not report.allowed or launch.deployer in factory_blacklist or not launch.earlier_success
            or not launch.socials_present or number(launch.metadata_quality) < D(".70")
            or report.metrics["deployer_self_buy"] >= D(".08")
            or view.decision.slot > launch.at.slot + 1):
        return None
    tip = _tip_budget(view.decision, tip_floor, max_tip_sol) if chain == "solana" else None
    return TradeSignal(
        "M1" if venue == "pump.fun" else "M7",
        Instrument(chain, venue, launch.asset), view.decision,
        last_entry_slot=launch.at.slot + 1, tip_budget_sol=tip,
    )


@dataclass(frozen=True)
class FactoryLatency(Observation):
    exit_ms: tuple[int, ...]
    factory_dump_ms: tuple[int, ...]


def _median(samples: tuple[int, ...]) -> Decimal | None:
    if any(type(item) is not int or item <= 0 for item in samples):
        raise ValueError("latency samples must be positive integer milliseconds")
    if not samples:
        return None
    ordered = sorted(samples)
    middle = len(ordered) // 2
    return (D(ordered[(len(ordered) - 1) // 2]) + D(ordered[middle])) / 2


@dataclass(frozen=True)
class FactoryPlan:
    entry: TradeSignal | None
    blacklist: frozenset[str]
    median_exit_ms: Decimal | None
    median_factory_dump_ms: Decimal | None

    @property
    def speed_qualified(self) -> bool:
        return (self.median_exit_ms is not None and self.median_factory_dump_ms is not None
                and self.median_exit_ms < self.median_factory_dump_ms)


def plan_factory_ride(
    view: ShieldSnapshot, latency: FactoryLatency, *,
    tip_floor: TipFloor | None = None, max_tip_sol: Decimal = D(".02"),
) -> FactoryPlan:
    require_causal(view.decision, latency)
    exit_ms, dump_ms = _median(latency.exit_ms), _median(latency.factory_dump_ms)
    report = evaluate_fast_gate(view)
    launch = view.launch
    risks = set(report.flags) - {"social_timing"}
    factory = bool(risks & {"deployer_history", "network_membership"})
    bundled = any(
        isinstance(event, Buy) and event.bundle and not event.own_fill and event.at.slot == launch.at.slot
        for event in view.events
    ) and "same_block_bundle" in risks
    slower = exit_ms is None or dump_ms is None or exit_ms >= dump_ms
    blacklist = factory_identities(view) if factory and bundled and slower else frozenset()
    entry = None
    if (factory and bundled and not slower and not risks - _FACTORY_FLAGS and view.complete
            and any(isinstance(event, Authority) for event in view.events)
            and (launch.chain, launch.venue) == ("solana", "pump.fun")
            and view.decision.slot == launch.at.slot):
        entry = TradeSignal(
            "M2", launch.instrument, view.decision, last_entry_slot=launch.at.slot,
            tip_budget_sol=_tip_budget(view.decision, tip_floor, max_tip_sol),
            shield_exemptions=tuple(sorted(risks)),
        )
    return FactoryPlan(entry, blacklist, exit_ms, dump_ms)


@dataclass(frozen=True)
class ExitAction:
    fraction_of_original: Decimal
    reason: str
    peak: Decimal


def exit_ladder(
    signal: TradeSignal, view: ShieldSnapshot, *, entered: Stamp, entry_price: Decimal,
    mark: Decimal, peak: Decimal, half_taken: bool, graduated: bool = False,
    force_exit: str | None = None,
) -> ExitAction:
    """A fraction of one means flatten all remaining tokens."""
    require_causal(view.decision, view.launch, *view.events)
    number(entry_price, positive=True)
    number(mark, positive=True)
    number(peak, positive=True)
    if not entered.available_by(view.decision):
        raise ValueError("position entry is in the future")
    peak = max(peak, mark)
    if force_exit:
        return ExitAction(D(1), force_exit, peak)
    launch = view.launch
    age_ms = view.decision.ms - entered.ms
    if signal.side == "long":
        report = evaluate_exit_triggers(view)
        allowed_flags = set(signal.shield_exemptions)
        if set(report.flags) - {"social_timing"} - allowed_flags:
            return ExitAction(D(1), "shield", peak)
        sales = [
            sale for sale in view.events if isinstance(sale, Sell)
            and not sale.available.available_by(entered)
        ]
        frames = sorted((event for event in view.events if isinstance(event, Holders)), key=lambda frame: frame.at)
        for sale in sales:
            prior = next((frame for frame in reversed(frames) if frame.available.available_by(sale.at)), None)
            top_five = {wallet for wallet, _ in prior.ranked()[:5]} if prior else set()
            if sale.seller == signal.wallet:
                return ExitAction(D(1), "copied_wallet_sell", peak)
            if sale.seller == launch.deployer or sale.seller in top_five:
                return ExitAction(D(1), "dev_or_top5_sell", peak)
    if signal.strategy == "M2" and view.decision.slot >= launch.at.slot + 1:
        reason = "factory_exit_late" if view.decision.slot > launch.at.slot + 3 else "factory_exit"
        return ExitAction(D(1), reason, peak)
    if signal.close_at_ms is not None and view.decision.ms >= signal.close_at_ms:
        return ExitAction(D(1), "scheduled_exit", peak)
    if signal.max_hold_ms is not None and age_ms >= signal.max_hold_ms:
        return ExitAction(D(1), "holding_window", peak)
    if signal.stop_fraction is not None:
        move = (mark - entry_price) if signal.side == "short" else (entry_price - mark)
        if move >= entry_price * signal.stop_fraction:
            return ExitAction(D(1), "price_stop", peak)
    if signal.strategy in {"M1", "M3", "M7", "M9", "CONTROL"}:
        if not graduated and age_ms >= 600_000:
            return ExitAction(D(1), "time_stop", peak)
        if mark <= peak * D(".65"):
            return ExitAction(D(1), "trailing_stop", peak)
        if not half_taken and mark >= entry_price * 2:
            return ExitAction(D(".5"), "take_profit", peak)
    if signal.strategy == "M4" and mark <= peak * D(".65"):
        return ExitAction(D(1), "trailing_stop", peak)
    return ExitAction(ZERO, "hold", peak)
