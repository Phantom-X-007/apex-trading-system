"""Single-writer shadow replay using point-in-time public quotes and depth.

Module kill rule (W62): a one-sided CUSUM per module on net P&L per trade against the module's registered expectation and sd, with a
one-day cooldown (apex/meme_desk/kill_rule.py has the math and the calibration). It replaced a five-losses-in-a-row latch that held
for the whole run, which at a 35 % win rate kills a module performing as expected with probability 0.995 over 100 trades. The daily
loss cap is unchanged. `consecutive_losses` is still counted and reported, for display only.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal

from apex.meme_desk import LIVE_ORDER_CAPABLE, MEME_DESK_LIVE_ARMED, PAPER_SHADOW_ONLY
from apex.meme_desk.kill_rule import DEFAULT_RULE, CusumRule, ModuleExpectation, ModuleMonitor
from apex.meme_desk.sniper_engine import (
    FactoryLatency, TipFloor, TradeSignal, exit_ladder, plan_factory_ride, plan_sniper,
)
from apex.meme_shield import (
    D, ZERO, BundlerReport, Instrument, Observation, Sell, ShieldSnapshot, Stamp, WashReport,
    copy_excluded_wallets, digest, evaluate_exit_triggers, evaluate_fast_gate, number, require_causal,
)

_DAY = 86_400_000
_LAUNCH_STRATEGIES = {"M1", "M2", "M7"}


@dataclass(frozen=True)
class ExecutableQuote(Observation):
    bid: Decimal
    ask: Decimal
    bid_depth: Decimal
    ask_depth: Decimal
    lot_size: Decimal
    priority_fee_sol: Decimal = ZERO
    jito_tip_sol: Decimal = ZERO
    venue_fee_fraction: Decimal = ZERO
    buy_impact_fraction: Decimal = ZERO
    sell_impact_fraction: Decimal = ZERO

    def __post_init__(self):
        super().__post_init__()
        for value in (self.bid, self.ask, self.lot_size):
            number(value, positive=True)
        for value in (self.bid_depth, self.ask_depth, self.priority_fee_sol, self.jito_tip_sol):
            number(value)
        if self.bid > self.ask or any(number(value) >= 1 for value in (
            self.venue_fee_fraction, self.buy_impact_fraction, self.sell_impact_fraction,
        )):
            raise ValueError("invalid executable quote or fee")

    def price_and_depth(self, buy: bool) -> tuple[Decimal, Decimal]:
        return (self.ask, self.ask_depth) if buy else (self.bid, self.bid_depth)

    def costs(self, buy: bool, notional: Decimal) -> Decimal:
        impact = self.buy_impact_fraction if buy else self.sell_impact_fraction
        return self.priority_fee_sol + self.jito_tip_sol + notional * (self.venue_fee_fraction + impact)


@dataclass(frozen=True)
class FundingCashflow(Observation):
    long_sol_per_token: Decimal

    def __post_init__(self):
        super().__post_init__()
        number(abs(self.long_sol_per_token))


@dataclass(frozen=True)
class MarketTick:
    market: Instrument
    view: ShieldSnapshot
    quote: ExecutableQuote | None = None
    signals: tuple[TradeSignal, ...] = ()
    graduated: bool = False
    liquidity_drained: bool = False
    factory_latency: FactoryLatency | None = None
    tip_floor: TipFloor | None = None
    wash: WashReport | None = None
    bundler: BundlerReport | None = None
    funding: tuple[FundingCashflow, ...] = ()

    def __post_init__(self):
        decision = self.view.decision
        if self.market.asset != self.view.launch.asset:
            raise ValueError("market and shield asset differ")
        optional = (self.quote, self.factory_latency, self.tip_floor)
        require_causal(decision, *(item for item in optional if item is not None), *self.funding)
        if self.quote is not None and self.quote.available != decision:
            raise ValueError("execution quote must arrive at the tick watermark")
        if any(signal.market != self.market or signal.decision != decision for signal in self.signals):
            raise ValueError("signal does not match market or decision watermark")
        if any(report is not None and report.decision != decision for report in (self.wash, self.bundler)):
            raise ValueError("forensic report does not match decision watermark")


@dataclass(frozen=True)
class ReplayBatch:
    ms: int
    ticks: tuple[MarketTick, ...]


@dataclass(frozen=True)
class DeskLimits:
    stake_sol: Decimal = D(".2")
    daily_loss_cap_sol: Decimal = D(2)
    max_concurrent: int = 3

    def __post_init__(self):
        if (not D(".2") <= number(self.stake_sol) <= D(".5")
                or type(self.max_concurrent) is not int or self.max_concurrent < 1):
            raise ValueError("invalid base stake or concurrent position limit")
        number(self.daily_loss_cap_sol, positive=True)


@dataclass(frozen=True)
class PaperFill:
    intent_id: str
    strategy: str
    market: Instrument
    at: Stamp
    reason: str
    quantity: Decimal
    price: Decimal
    costs_sol: Decimal
    pnl_delta_sol: Decimal


@dataclass(frozen=True)
class ClosedTrade:
    intent_id: str
    strategy: str
    market: Instrument
    net_sol: Decimal


@dataclass
class _Intent:
    signal: TradeSignal
    budget_sol: Decimal
    control: TradeSignal | None = None

    @property
    def id(self) -> str:
        return digest(self.signal)


@dataclass
class _Position:
    intent: _Intent
    entered: Stamp
    entry_price: Decimal
    original: Decimal
    remaining: Decimal
    peak: Decimal
    pnl: Decimal
    half_remaining: Decimal
    exit_reason: str | None = None
    funding_refs: set[str] = field(default_factory=set)
    reductions: list[tuple[Stamp, Decimal]] = field(default_factory=list)

    @property
    def reserve_sol(self) -> Decimal:
        return self.entry_price * self.remaining


@dataclass
class _Book:
    pending: dict[Instrument, _Intent] = field(default_factory=dict)
    open: dict[Instrument, _Position] = field(default_factory=dict)
    realized: dict[int, Decimal] = field(default_factory=dict)
    stopped_days: set[int] = field(default_factory=set)
    losses: int = 0                                   # display only (summary); the kill rule is `monitor`
    monitor: ModuleMonitor | None = None

    @property
    def reserved(self) -> Decimal:
        return (sum((intent.budget_sol for intent in self.pending.values()), ZERO)
                + sum((position.reserve_sol for position in self.open.values()), ZERO))


def _lots(quantity: Decimal, lot_size: Decimal) -> Decimal:
    return (quantity // lot_size) * lot_size


STP_REFUSAL = "self_trade"


class DeskSelfTradeGuard:
    """Desk-wide self-trade prevention (W62 A5, hard line 1: no wash volume between our own books).

    One guard is shared by every ShadowRunner of the meme desk (each strategy family / wallet runs its own runner and passes the
    same guard); a runner built without one gets a private guard, which still nets its own markets. Our trades are netted per
    TOKEN (chain, asset) per SLOT across every venue and book: an ENTRY whose side (long entry = buy, short entry = sell) is
    opposite to a trade any of our books already made on that token in that slot is refused and logged; it never fills. Exits
    are risk reductions and are never refused; they are recorded so a later entry in the same slot cannot cross them. The matched
    control book is a counterfactual benchmark, not a trading book, and is neither checked nor recorded.
    """

    def __init__(self, keep_slots: int = 256):
        if type(keep_slots) is not int or keep_slots < 1:
            raise ValueError("keep_slots must be a positive int")
        self.keep_slots = keep_slots
        self._trades: dict[tuple[str, str, int], dict[str, set[str]]] = {}
        self._max_slot = -1
        self.refusals: list[tuple[str, str, str, int, str, tuple[str, ...]]] = []

    @staticmethod
    def _key(market: Instrument, slot: int) -> tuple[str, str, int]:
        return market.chain, market.asset, slot

    def opposite_books(self, market: Instrument, slot: int, side: str) -> tuple[str, ...]:
        other = "sell" if side == "buy" else "buy"
        return tuple(sorted(self._trades.get(self._key(market, slot), {}).get(other, ())))

    def record(self, market: Instrument, slot: int, side: str, book: str) -> None:
        if side not in ("buy", "sell"):
            raise ValueError("side must be buy or sell")
        self._trades.setdefault(self._key(market, slot), {}).setdefault(side, set()).add(book)
        if slot > self._max_slot:
            self._max_slot = slot
            floor = slot - self.keep_slots
            for key in [k for k in self._trades if k[2] < floor]:
                del self._trades[key]

    def refuse(self, market: Instrument, slot: int, side: str, book: str, against: tuple[str, ...]) -> None:
        self.refusals.append((book, market.chain, market.asset, slot, side, against))


class ShadowRunner:
    def __init__(self, limits: DeskLimits = DeskLimits(), *, control_seed: str = "wave21-b", book_id: str = "meme",
                 stp_guard: DeskSelfTradeGuard | None = None,
                 expectations: dict[str, ModuleExpectation] | None = None, kill_rule: CusumRule = DEFAULT_RULE):
        if not isinstance(book_id, str) or not book_id:
            raise ValueError("book_id must be a non-empty string")
        if stp_guard is not None and not isinstance(stp_guard, DeskSelfTradeGuard):
            raise ValueError("stp_guard must be a DeskSelfTradeGuard")
        self.limits = limits
        self.control_seed = control_seed
        self.book_id = book_id
        self.stp_guard = stp_guard if stp_guard is not None else DeskSelfTradeGuard()
        if not isinstance(kill_rule, CusumRule) or any(not isinstance(v, ModuleExpectation) for v in (expectations or {}).values()):
            raise ValueError("kill_rule must be a CusumRule and expectations ModuleExpectation values")
        self.expectations = dict(sorted((expectations or {}).items()))
        self.kill_rule = kill_rule
        self._strategy = _Book(monitor=ModuleMonitor(self.expectations, kill_rule))
        self._control = _Book(monitor=ModuleMonitor(self.expectations, kill_rule))
        self._last_ms = -1
        self._watermarks: dict[Instrument, Stamp] = {}
        self._launch_attempts: set[Instrument] = set()
        self._factory_blacklist: set[str] = set()
        self._wash_blacklist: set[str] = set()
        self._pairings: dict[str, str] = {}
        self.fills: list[PaperFill] = []
        self.closed: list[ClosedTrade] = []
        self.misses: list[tuple[str, str]] = []
        self._prefix_sha256 = digest(("meme-desk.v2-cusum", limits, control_seed, kill_rule, tuple(self.expectations.items())))

    @property
    def prefix_sha256(self) -> str:
        return self._prefix_sha256

    @property
    def killed(self) -> bool:
        """True while any strategy module is in its cooldown at the newest replayed time (the rule no longer kills for the run)."""
        return self._strategy.monitor.any_blocked(self._last_ms)

    def module_blocked(self, module: str, at_ms: int) -> bool:
        return self._strategy.monitor.blocked(module, at_ms)

    @property
    def factory_blacklist(self) -> frozenset[str]:
        return frozenset(self._factory_blacklist)

    def _can_enter(self, book: _Book, signal: TradeSignal, budget: Decimal) -> bool:
        day = signal.decision.ms // _DAY
        loss = max(ZERO, -book.realized.get(day, ZERO))
        return (
            not book.monitor.blocked(signal.strategy, signal.decision.ms) and day not in book.stopped_days
            and len(book.pending) + len(book.open) < self.limits.max_concurrent
            and signal.market not in book.pending and signal.market not in book.open
            and loss + book.reserved + budget <= self.limits.daily_loss_cap_sol
        )

    def _post(self, book: _Book, at: Stamp, delta: Decimal) -> None:
        day = at.ms // _DAY
        book.realized[day] = book.realized.get(day, ZERO) + delta
        if book.realized[day] <= -self.limits.daily_loss_cap_sol:
            book.stopped_days.add(day)

    def _record_fill(self, position: _Position, at: Stamp, reason: str, quantity: Decimal,
                     price: Decimal, costs: Decimal, delta: Decimal) -> None:
        signal = position.intent.signal
        self.fills.append(PaperFill(position.intent.id, signal.strategy, signal.market, at,
                                    reason, quantity, price, costs, delta))

    def _advance_entry(self, book: _Book, tick: MarketTick, *, factory_too_slow=False) -> _Position | None:
        intent = book.pending.get(tick.market)
        if intent is None:
            return None
        signal, now, quote = intent.signal, tick.view.decision, tick.quote
        day = now.ms // _DAY
        expired = now.ms > signal.decision.ms + signal.entry_timeout_ms or (
            signal.close_at_ms is not None and now.ms >= signal.close_at_ms
        )
        blocked = book.monitor.blocked(signal.strategy, now.ms) or day in book.stopped_days or (
            max(ZERO, -book.realized.get(day, ZERO)) + book.reserved > self.limits.daily_loss_cap_sol
        )
        if signal.side == "long":
            exit_report = evaluate_exit_triggers(tick.view)
            blocked |= bool(set(exit_report.flags) - {"social_timing"} - set(signal.shield_exemptions))
            blocked |= tick.liquidity_drained or signal.market.asset in self._wash_blacklist
            if signal.strategy != "M2":
                blocked |= tick.view.launch.deployer in self._factory_blacklist
            else:
                blocked |= factory_too_slow
            if signal.wallet is not None:
                blocked |= signal.wallet in self._factory_blacklist or signal.wallet in copy_excluded_wallets(tick.view) or any(
                    isinstance(event, Sell) and event.seller == signal.wallet
                    and not event.available.available_by(signal.decision) for event in tick.view.events
                )
        if blocked or expired or (
            signal.last_entry_slot is not None and now.slot > signal.last_entry_slot
        ):
            del book.pending[tick.market]
            self.misses.append((intent.id, "risk" if blocked else "expired"))
            return None
        if quote is None or not signal.decision.available_by(quote.at) or quote.at == signal.decision:
            return None
        if signal.tip_budget_sol is not None and quote.jito_tip_sol > signal.tip_budget_sol:
            return None
        buy = signal.side == "long"
        price, depth = quote.price_and_depth(buy)
        fixed_cost = quote.costs(buy, ZERO)
        unit_cost = price + quote.costs(buy, price) - fixed_cost
        qty = _lots(max(ZERO, intent.budget_sol - fixed_cost) / unit_cost, quote.lot_size)
        if not qty or qty > depth:
            return None
        trader = f"{self.book_id}:{signal.strategy}"
        if book is self._strategy:
            side = "buy" if buy else "sell"
            crossing = self.stp_guard.opposite_books(signal.market, now.slot, side)
            if crossing:
                del book.pending[tick.market]
                self.misses.append((intent.id, STP_REFUSAL))
                self.stp_guard.refuse(signal.market, now.slot, side, trader, crossing)
                return None
            self.stp_guard.record(signal.market, now.slot, side, trader)
        cost = quote.costs(buy, qty * price)
        position = _Position(intent, now, price, qty, qty, price, -cost,
                             _lots(qty / 2, quote.lot_size))
        del book.pending[tick.market]
        book.open[tick.market] = position
        self._post(book, now, -cost)
        self._record_fill(position, now, "entry", qty, price, cost, -cost)
        return position

    def _advance_exit(self, book: _Book, tick: MarketTick, *, factory_too_slow=False) -> None:
        position = book.open.get(tick.market)
        if position is None:
            return
        signal, now, quote = position.intent.signal, tick.view.decision, tick.quote
        for cashflow in tick.funding:
            if cashflow.ref not in position.funding_refs and not cashflow.at.available_by(position.entered):
                amount = cashflow.long_sol_per_token
                settled_quantity = position.original - sum(
                    (quantity for at, quantity in position.reductions if at.available_by(cashflow.at)), ZERO,
                )
                delta = settled_quantity * (amount if signal.side == "long" else -amount)
                position.funding_refs.add(cashflow.ref)
                position.pnl += delta
                self._post(book, now, delta)
                self._record_fill(position, now, "funding", settled_quantity, ZERO, ZERO, delta)
        buy = signal.side == "short"
        mark, depth = quote.price_and_depth(buy) if quote else (position.peak, ZERO)
        force_exit = None
        if signal.side == "long" and (tick.liquidity_drained or tick.market.asset in self._wash_blacklist):
            force_exit = "liquidity_drained" if tick.liquidity_drained else "wash_blacklist"
        if signal.strategy == "H2" and tick.bundler and tick.bundler.cover_signal:
            force_exit = "bundler_cover"
        if signal.strategy == "M2" and factory_too_slow:
            force_exit = "factory_latency"
        action = exit_ladder(
            signal, tick.view, entered=position.entered, entry_price=position.entry_price,
            mark=mark, peak=position.peak, half_taken=not position.half_remaining,
            graduated=tick.graduated, force_exit=force_exit,
        )
        position.peak = action.peak
        if action.fraction_of_original == 1:
            position.exit_reason = action.reason
        if quote is None:
            return
        if position.exit_reason:
            target, reason = position.remaining, position.exit_reason
        elif action.reason == "take_profit":
            target, reason = position.half_remaining, action.reason
        else:
            return
        # A full reduction intent remains active across thin books and price recovery.
        qty = _lots(min(target, depth), quote.lot_size)
        if not qty:
            return
        if book is self._strategy:                       # exits are never refused, only recorded for netting
            self.stp_guard.record(tick.market, now.slot, "buy" if buy else "sell", f"{self.book_id}:{signal.strategy}")
        cost = quote.costs(buy, qty * mark)
        move = (position.entry_price - mark) if buy else (mark - position.entry_price)
        delta = qty * move - cost
        position.remaining -= qty
        position.reductions.append((now, qty))
        if reason == "take_profit":
            position.half_remaining -= qty
        position.pnl += delta
        self._post(book, now, delta)
        self._record_fill(position, now, reason, qty, mark, cost, delta)
        if not position.remaining:
            self.closed.append(ClosedTrade(position.intent.id, signal.strategy, tick.market, position.pnl))
            del book.open[tick.market]
            book.losses = book.losses + 1 if position.pnl < ZERO else 0
            book.monitor.record(signal.strategy, position.pnl, position.intent.budget_sol, now.ms)

    def _choose_control(self, tick: MarketTick, signal: TradeSignal, ticks: tuple[MarketTick, ...]) -> MarketTick | None:
        candidates = []
        age = signal.decision.slot - tick.view.launch.at.slot
        for other in ticks:
            launch = other.view.launch
            if (
                other.market != signal.market and other.market.asset != signal.market.asset
                and (other.market.chain, other.market.venue) == (signal.market.chain, signal.market.venue)
                and other.view.decision.slot - launch.at.slot == age
                and launch.deployer not in self._factory_blacklist
                and other.market.asset not in self._wash_blacklist
                and not other.liquidity_drained and evaluate_fast_gate(other.view).allowed
            ):
                candidates.append(other)
        return min(candidates, default=None, key=lambda row: digest(
            (self.control_seed, signal, row.market)
        ))

    def _matched_control(self, position: _Position, original: MarketTick, ticks: tuple[MarketTick, ...]) -> None:
        strategy_intent = position.intent
        benchmark = strategy_intent.control
        if benchmark is None:
            return
        control = next((row for row in ticks if row.market == benchmark.market), None)
        if control is None:
            return
        signal = strategy_intent.signal
        decision = control.view.decision
        elapsed_slots = original.view.decision.slot - signal.decision.slot
        if decision.slot - benchmark.decision.slot != elapsed_slots:
            return
        budget = strategy_intent.budget_sol
        if self._can_enter(self._control, benchmark, budget):
            intent = _Intent(benchmark, budget)
            self._control.pending[control.market] = intent
            if self._advance_entry(self._control, control) is not None:
                self._pairings[strategy_intent.id] = intent.id
            else:
                self._control.pending.pop(control.market, None)

    def _submit(self, tick: MarketTick, signal: TradeSignal, ticks: tuple[MarketTick, ...]) -> bool:
        if signal.side not in {"long", "short"} or signal.strategy == "CONTROL":
            raise ValueError("invalid paper trade signal")
        if signal.side == "long":
            report = evaluate_exit_triggers(tick.view)
            if (not tick.view.complete or not (report.allowed or (
                signal.strategy == "M2" and not set(report.flags) - {"social_timing"} - set(signal.shield_exemptions)
            )) or tick.liquidity_drained or signal.market.asset in self._wash_blacklist
                or (signal.strategy != "M2" and tick.view.launch.deployer in self._factory_blacklist)
                or (signal.wallet is not None and (
                    signal.wallet in self._factory_blacklist or signal.wallet in copy_excluded_wallets(tick.view)
                ))):
                return False
        budget = self.limits.stake_sol * number(signal.size_multiplier, positive=True)
        if not self._can_enter(self._strategy, signal, budget):
            return False
        control = self._choose_control(tick, signal, ticks) if signal.strategy in {"M1", "M7"} else None
        benchmark = None
        if control is not None:
            benchmark = replace(signal, strategy="CONTROL", market=control.market, decision=control.view.decision,
                                last_entry_slot=control.view.launch.at.slot + 1)
        self._strategy.pending[signal.market] = _Intent(signal, budget, benchmark)
        return True

    def step(self, batch: ReplayBatch) -> None:
        """Process exits, eligible fills and new decisions at one receipt timestamp."""
        if batch.ms <= self._last_ms or len({tick.market for tick in batch.ticks}) != len(batch.ticks):
            raise ValueError("non-increasing or duplicate replay batch")
        ticks = tuple(sorted(batch.ticks, key=lambda tick: tick.market))
        factory_plans = {}
        for tick in ticks:
            now = tick.view.decision
            prior = self._watermarks.get(tick.market)
            if now.ms != batch.ms or (prior is not None and not prior.available_by(now)):
                raise ValueError("replay tick watermark mismatch")
            evaluate_exit_triggers(tick.view)
            if tick.factory_latency:
                factory_plans[tick.market] = plan_factory_ride(tick.view, tick.factory_latency,
                                                              tip_floor=tick.tip_floor)
        for tick in ticks:
            self._watermarks[tick.market] = tick.view.decision
            if tick.market in factory_plans:
                self._factory_blacklist.update(factory_plans[tick.market].blacklist)
            if tick.wash and tick.wash.blacklist:
                self._wash_blacklist.add(tick.market.asset)
        for market, intent in tuple(self._strategy.pending.items()):
            if batch.ms > intent.signal.decision.ms + intent.signal.entry_timeout_ms:
                del self._strategy.pending[market]
                self.misses.append((intent.id, "expired"))
        for tick in ticks:
            factory = factory_plans.get(tick.market)
            self._advance_exit(self._strategy, tick, factory_too_slow=bool(factory and not factory.speed_qualified))
            self._advance_exit(self._control, tick)
        for tick in ticks:
            factory = factory_plans.get(tick.market)
            position = self._advance_entry(self._strategy, tick,
                                           factory_too_slow=bool(factory and not factory.speed_qualified))
            if position is not None and position.intent.control:
                self._matched_control(position, tick, ticks)
        for tick in ticks:
            signals = list(tick.signals)
            factory = factory_plans.get(tick.market)
            if factory and factory.entry:
                signals.insert(0, factory.entry)
            if (tick.market == tick.view.launch.instrument and tick.market not in self._launch_attempts
                    and tick.view.decision.slot <= tick.view.launch.at.slot + 1):
                snipe = plan_sniper(tick.view, factory_blacklist=self.factory_blacklist, tip_floor=tick.tip_floor)
                if snipe:
                    confluence = any(signal.strategy == "M3" and signal.wallet not in self._factory_blacklist
                                     for signal in tick.signals)
                    signals.insert(0, replace(snipe, size_multiplier=D(2)) if confluence else snipe)
            for signal in signals:
                if signal.market != tick.market:
                    raise ValueError("generated signal market differs from quote market")
                if signal.strategy in _LAUNCH_STRATEGIES and tick.market in self._launch_attempts:
                    continue
                if self._submit(tick, signal, ticks):
                    if signal.strategy in _LAUNCH_STRATEGIES:
                        self._launch_attempts.add(tick.market)
                    break
        self._last_ms = batch.ms
        self._prefix_sha256 = digest((self._prefix_sha256, ReplayBatch(batch.ms, ticks)))

    def summary(self) -> dict:
        trades = {trade.intent_id: trade for trade in self.closed}
        complete = [(trades[entry], trades[control]) for entry, control in self._pairings.items()
                    if entry in trades and control in trades]
        return {
            "net_sol": sum(self._strategy.realized.values(), ZERO),
            "control_net_sol": sum(self._control.realized.values(), ZERO),
            "matched_net_sol": sum((trade.net_sol for trade, _ in complete), ZERO),
            "matched_control_net_sol": sum((control.net_sol for _, control in complete), ZERO),
            "matched_pairs": len(complete),
            "unmatched_launches": sum(
                trade.strategy in {"M1", "M7"} and trade.intent_id not in self._pairings for trade in self.closed
            ),
            "open_positions": len(self._strategy.open),
            "pending_entries": len(self._strategy.pending),
            "missed_entries": len(self.misses),
            "consecutive_losses": self._strategy.losses,
            "killed": self.killed,
            "kill_rule": self._strategy.monitor.snapshot(self._last_ms),
            "prefix_sha256": self.prefix_sha256,
        }


def replay(batches, *, through_ms: int | None = None, limits: DeskLimits = DeskLimits(),
           control_seed: str = "wave21-b", book_id: str = "meme",
           stp_guard: DeskSelfTradeGuard | None = None,
           expectations: dict[str, ModuleExpectation] | None = None, kill_rule: CusumRule = DEFAULT_RULE) -> ShadowRunner:
    runner = ShadowRunner(limits, control_seed=control_seed, book_id=book_id, stp_guard=stp_guard,
                          expectations=expectations, kill_rule=kill_rule)
    for batch in batches:
        if through_ms is None or batch.ms <= through_ms:
            runner.step(batch)
    return runner
