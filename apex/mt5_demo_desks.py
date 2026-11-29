"""IC Markets demo candidate sizing and causal CFD strategy replay.

The registered clocks, cash-flow signs, execution costs and controls are in
docs/pending/cfd_triple_swap_mt5_demo.md. Inputs are normalized observations.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import stat
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Context, Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext
from functools import wraps
from itertools import product
from pathlib import Path
from zoneinfo import ZoneInfo

PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
MT5_DEMO_ONLY = True
LIVE_MT5_FORBIDDEN = True

NY = ZoneInfo("America/New_York")
DECIMAL_CONTEXT = Context(prec=50)
D = Decimal
ZERO = D(0)
ONE = D(1)
BP = D("0.0001")
FRESH = timedelta(seconds=30)
HALT_PATH = Path("state/mt5_demo/HALT")
DEMO_SERVER = re.compile(r"IC ?Markets(?:SC|EU|AU|Global)?[ -]Demo[0-9]*", re.ASCII | re.IGNORECASE)
SESSION_SYMBOLS = frozenset({"US500", "USTEC", "US30", "XAUUSD", "XAGUSD"})
FX_CURRENCIES = frozenset({"AUD", "CAD", "CHF", "EUR", "GBP", "JPY", "NZD", "USD"})
FX_SYMBOLS = frozenset(a + b for a, b in product(FX_CURRENCIES, repeat=2) if a != b)
HL_XYZ_FUNDING = D(".101")
S2_LOOKBACK = 252
V1_GRID = tuple(product((D(".10"), D(".20")), (D(".02"), D(".05")), (3, None)))


class Mt5DeskValidationError(ValueError):
    """An observation is incomplete, invalid or out of time."""


class Mt5LiveAccountBlockedError(Mt5DeskValidationError):
    """The supplied account cannot be verified as an IC Markets demo account."""


class Mt5DemoRiskBlockedError(Mt5DeskValidationError):
    """The demo entry gate lacks valid risk telemetry or room for new risk."""


@dataclass(frozen=True)
class DemoAccount:
    trade_mode: str | int
    server: str
    currency: str
    as_of: datetime
    risk_day: date
    equity_usd: Decimal
    day_start_equity_usd: Decimal
    daily_pnl_usd: Decimal
    open_lots: Decimal
    open_notional_usd: Decimal
    used_margin_usd: Decimal


@dataclass(frozen=True)
class Contract:
    symbol: str
    contract_size: Decimal
    tick_size: Decimal
    min_lots: Decimal
    lot_step: Decimal
    max_lots: Decimal
    commission_usd_per_side: Decimal
    margin_fraction: Decimal


@dataclass(frozen=True)
class Quote:
    at: datetime
    bid: Decimal
    ask: Decimal
    usd_per_quote_currency: Decimal


@dataclass(frozen=True)
class Rollover:
    at: datetime
    known_at: datetime
    multiplier: int
    long_usd_per_lot: Decimal
    short_usd_per_lot: Decimal


@dataclass(frozen=True)
class CarryMarket:
    contract: Contract
    quote: Quote
    rollover: Rollover


@dataclass(frozen=True)
class CarryFrame:
    as_of: datetime
    account: DemoAccount
    markets: Sequence[CarryMarket]
    hedges: Sequence[tuple[str, str]] = ()
    halted: bool = False


@dataclass(frozen=True)
class SessionDay:
    day: date
    prior_cash_day: date | None
    opening: Quote | None
    closing: Quote | None
    overnight_swap_usd_per_lot: Decimal | None


@dataclass(frozen=True)
class DailyBar:
    opening: Quote
    session_open_at: datetime
    close_at: datetime
    high: Decimal
    low: Decimal
    close: Decimal
    swap_since_previous_open_usd_per_lot: Decimal


def _decimal_context(function):
    @wraps(function)
    def run(*args, **kwargs):
        with localcontext(DECIMAL_CONTEXT):
            return function(*args, **kwargs)
    return run


def _number(value, name, *, minimum=None, maximum=None):
    if (type(value) is not Decimal or not value.is_finite()
            or value.adjusted() > 15 or value.as_tuple().exponent < -24):
        raise Mt5DeskValidationError(f"{name} requires a bounded finite Decimal")
    if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
        raise Mt5DeskValidationError(f"{name} is outside its permitted range")
    return value


def _positive(value, name):
    if _number(value, name) <= ZERO:
        raise Mt5DeskValidationError(f"{name} must be positive")
    return value


def _utc(value):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise Mt5DeskValidationError("an explicit time zone is required")
    return value.astimezone(UTC)


def _fresh(value, as_of, limit, name):
    age = as_of - _utc(value)
    if not timedelta(0) <= age <= limit:
        raise Mt5DeskValidationError(f"stale or future {name}")


def _rounded(value, step, direction):
    return (value / step).to_integral_value(rounding=direction) * step


def _cash_years(start, end):
    duration = _utc(end) - _utc(start)
    seconds = D(duration.days * 86400 + duration.seconds) + D(duration.microseconds).scaleb(-6)
    return seconds / (360 * 86400)


def _contract(spec, universe):
    if not isinstance(spec, Contract) or spec.symbol not in universe:
        raise Mt5DeskValidationError("unsupported CFD contract")
    _positive(spec.contract_size, "contract size")
    _positive(spec.tick_size, "tick size")
    _positive(spec.lot_step, "volume step")
    _positive(spec.min_lots, "min lots")
    _number(spec.max_lots, "max lots", minimum=spec.min_lots)
    if spec.min_lots % spec.lot_step or spec.max_lots % spec.lot_step:
        raise Mt5DeskValidationError("lot bounds must lie on the volume step")
    _number(spec.commission_usd_per_side, "commission", minimum=ZERO)
    if _positive(spec.margin_fraction, "margin fraction") > ONE:
        raise Mt5DeskValidationError("margin fraction exceeds one")


def _check_quote(quote, spec):
    _positive(quote.bid, "bid")
    _number(quote.ask, "ask", minimum=quote.bid)
    _positive(quote.usd_per_quote_currency, "USD conversion")
    if quote.bid % spec.tick_size or quote.ask % spec.tick_size:
        raise Mt5DeskValidationError("bid and ask must lie on the price tick")


def _mid(quote):
    return (quote.bid + quote.ask) / 2


def _notional(quote, spec):
    return _mid(quote) * spec.contract_size * quote.usd_per_quote_currency


def _fills(quote, spec):
    slip = _mid(quote) * BP
    bid = _rounded(quote.bid - slip, spec.tick_size, ROUND_FLOOR)
    ask = _rounded(quote.ask + slip, spec.tick_size, ROUND_CEILING)
    if bid <= ZERO:
        raise Mt5DeskValidationError("modeled sale price is nonpositive")
    return bid, ask


def _round_trip(spec, entry, exit_quote, side, swap):
    direction = 1 if side == "long" else -1
    entry_bid, entry_ask = _fills(entry, spec)
    exit_bid, exit_ask = _fills(exit_quote, spec)
    entry_price, exit_price = (entry_ask, exit_bid) if direction == 1 else (entry_bid, exit_ask)
    observed_entry, observed_exit = (
        (entry.ask, exit_quote.bid) if direction == 1 else (entry.bid, exit_quote.ask)
    )
    units = spec.contract_size * exit_quote.usd_per_quote_currency
    gross = direction * (_mid(exit_quote) - _mid(entry)) * units
    spread = direction * ((observed_entry - _mid(entry)) + (_mid(exit_quote) - observed_exit)) * units
    slippage = direction * ((entry_price - observed_entry) + (observed_exit - exit_price)) * units
    commission = 2 * spec.commission_usd_per_side
    notional = _notional(entry, spec)
    before_financing = gross - spread - slippage - commission
    return {
        "symbol": spec.symbol, "side": side, "entry_at": _utc(entry.at), "exit_at": _utc(exit_quote.at),
        "entry_price": entry_price, "exit_price": exit_price, "notional_usd": notional,
        "gross_usd": gross, "spread_usd": spread, "slippage_usd": slippage,
        "commission_usd": commission, "swap_usd": swap, "net_usd": before_financing + swap,
        "gross_return": gross / notional, "before_financing_return": before_financing / notional,
        "net_return": (before_financing + swap) / notional,
    }


def _field(account, field):
    return account.get(field) if isinstance(account, Mapping) else getattr(account, field, None)


def _demo_identity(account):
    mode, server = _field(account, "trade_mode"), _field(account, "server")
    if not ((type(mode) is int and mode == 0) or (type(mode) is str and mode == "DEMO")):
        raise Mt5LiveAccountBlockedError("exact MT5 demo trade mode required")
    if type(server) is not str or DEMO_SERVER.fullmatch(server) is None:
        raise Mt5LiveAccountBlockedError("unambiguous IC Markets demo server required")


def _halt_present(path):
    try:
        marker = Path(path)
        try:
            marker.lstat()
        except FileNotFoundError:
            # Windows can report ENOENT for a child of a regular file.
            for ancestor in marker.parents:
                try:
                    mode = ancestor.lstat().st_mode
                except FileNotFoundError:
                    continue
                if not stat.S_ISDIR(mode):
                    raise Mt5DemoRiskBlockedError("HALT marker parent is not a directory")
                break
            return False
    except (OSError, TypeError, ValueError) as error:
        raise Mt5DemoRiskBlockedError("unable to read HALT marker") from error
    return True


@dataclass(frozen=True)
class _EntryBudget:
    lots: Decimal
    notional_usd: Decimal
    margin_usd: Decimal
    loss_usd: Decimal


def _entry_budget(account, as_of, halted):
    if halted:
        raise Mt5DemoRiskBlockedError("HALT marker present")
    if _field(account, "currency") != "USD" or _field(account, "risk_day") != as_of.date():
        raise Mt5DemoRiskBlockedError("current UTC-day USD risk telemetry required")
    try:
        observed = _utc(_field(account, "as_of"))
        _fresh(observed, as_of, FRESH, "account observation")
        if observed.date() != as_of.date():
            raise Mt5DeskValidationError("account observation belongs to a different UTC day")
        equity = _positive(_field(account, "equity_usd"), "equity")
        day_start = _positive(_field(account, "day_start_equity_usd"), "day-start equity")
        pnl = _number(_field(account, "daily_pnl_usd"), "daily P&L")
        open_lots = _number(_field(account, "open_lots"), "open lots", minimum=ZERO)
        notional = _number(_field(account, "open_notional_usd"), "open notional", minimum=ZERO)
        margin = _number(_field(account, "used_margin_usd"), "used margin", minimum=ZERO)
    except Mt5DeskValidationError as error:
        raise Mt5DemoRiskBlockedError(str(error)) from error
    if bool(open_lots) != bool(notional) or (open_lots and not margin):
        raise Mt5DemoRiskBlockedError("inconsistent open-position telemetry")
    budget = _EntryBudget(ONE - open_lots, equity - notional, equity * D(".20") - margin,
                          day_start * D(".01") + min(ZERO, pnl, equity - day_start))
    if min(budget.lots, budget.notional_usd, budget.margin_usd, budget.loss_usd) <= ZERO:
        raise Mt5DemoRiskBlockedError("daily loss, gross volume, notional or margin cap reached")
    return budget


@_decimal_context
def assert_mt5_demo_account(account_info, *, as_of=None, halt_path=HALT_PATH):
    """Validate a normalized account observation and return the remaining entry budget."""
    _demo_identity(account_info)
    cutoff = datetime.now(UTC) if as_of is None else _utc(as_of)
    return _entry_budget(account_info, cutoff, _halt_present(halt_path))


@dataclass(frozen=True)
class _CarryLeg:
    spec: Contract
    side: str
    at: datetime
    multiplier: int
    notional: Decimal
    spread: Decimal
    slippage: Decimal
    commission: Decimal
    widening: Decimal
    swap: Decimal

    @property
    def cost(self):
        return self.spread + self.slippage + self.commission + self.widening

    def report(self, lots):
        return {
            "symbol": self.spec.symbol, "side": self.side, "rollover_at": self.at,
            "multiplier": self.multiplier, "lots": lots, "notional_usd": lots * self.notional,
            "margin_usd": lots * self.notional * self.spec.margin_fraction,
            "spread_usd": lots * self.spread, "slippage_usd": lots * self.slippage,
            "commission_usd": lots * self.commission, "widening_usd": lots * self.widening,
            "swap_usd": lots * self.swap, "net_usd": lots * (self.swap - self.cost),
        }


def _carry_legs(market, as_of, widening_bp):
    spec, quote, event = market.contract, market.quote, market.rollover
    _contract(spec, FX_SYMBOLS | SESSION_SYMBOLS)
    _fresh(quote.at, as_of, FRESH, "carry quote")
    _check_quote(quote, spec)
    _fresh(event.known_at, as_of, timedelta(days=1), "rollover terms")
    stamp = _utc(event.at)
    local = stamp.astimezone(NY)
    if local.weekday() >= 5 or local.time() != time(17):
        raise Mt5DeskValidationError("rollover must be at 17:00 New York on a weekday")
    if type(event.multiplier) is not int or not 0 <= event.multiplier <= 7:
        raise Mt5DeskValidationError("invalid rollover multiplier")
    _number(event.long_usd_per_lot, "long swap")
    _number(event.short_usd_per_lot, "short swap")
    if not event.multiplier or not timedelta(0) < stamp - as_of <= timedelta(minutes=15):
        return {}
    trade = _round_trip(spec, quote, quote, "long", ZERO)
    notional = trade["notional_usd"]
    return {
        side: _CarryLeg(spec, side, stamp, event.multiplier, notional, trade["spread_usd"],
                        trade["slippage_usd"], trade["commission_usd"], notional * widening_bp * BP,
                        swap * event.multiplier)
        for side, swap in (("long", event.long_usd_per_lot), ("short", event.short_usd_per_lot))
    }


def _min_ratio(budget, amounts):
    return min(
        remaining / amount for remaining, amount in zip(
            (budget.lots, budget.notional_usd, budget.margin_usd, budget.loss_usd), amounts
        ) if amount
    )


def _size_carry(legs, budget):
    # Work in common per-leg USD exposure so the hedge uses notionals rather than lots.
    limit = min(min(leg.spec.max_lots, D(".25")) * leg.notional for leg in legs)
    limit = min(limit, _min_ratio(budget, (
        sum(ONE / leg.notional for leg in legs), D(len(legs)),
        sum(leg.spec.margin_fraction for leg in legs), sum(leg.cost / leg.notional for leg in legs),
    )))
    # Align the hedge to the coarser USD lot step before rounding each leg down.
    if len(legs) > 1:
        limit = _rounded(limit, max(leg.spec.lot_step * leg.notional for leg in legs), ROUND_FLOOR)
    reports = []
    for leg in legs:
        lots = _rounded(limit / leg.notional, leg.spec.lot_step, ROUND_FLOOR)
        if lots < leg.spec.min_lots:
            return None
        reports.append(leg.report(lots))
    net = sum(row["net_usd"] for row in reports)
    largest = max(row["notional_usd"] for row in reports)
    residual = largest - min(row["notional_usd"] for row in reports)
    lots = sum(row["lots"] for row in reports)
    notional = sum(row["notional_usd"] for row in reports)
    margin = sum(row["margin_usd"] for row in reports)
    cost = sum(leg.cost * row["lots"] for leg, row in zip(legs, reports))
    if (net <= ZERO or residual > largest * D(".05") or lots > budget.lots
            or notional > budget.notional_usd or margin > budget.margin_usd or cost > budget.loss_usd):
        return None
    return {"legs": reports, "lots": lots, "net_usd": net, "gross_notional_usd": notional,
            "margin_usd": margin, "reserved_cost_usd": cost, "residual_notional_usd": residual}


def _evaluate_carry(markets, as_of, budget, hedges, widening_bp):
    _number(widening_bp, "widening bp", minimum=ZERO)
    by_symbol = {}
    for market in markets:
        symbol = market.contract.symbol
        if symbol in by_symbol:
            raise Mt5DeskValidationError("duplicate carry market")
        by_symbol[symbol] = _carry_legs(market, as_of, widening_bp)
    alternatives = [(leg,) for sides in by_symbol.values() for leg in sides.values()]
    for long, short in sorted(set(hedges)):
        if (long == short or long not in FX_SYMBOLS or short not in FX_SYMBOLS
                or long not in by_symbol or short not in by_symbol
                or (long[:3] != short[:3] and long[3:] != short[3:])):
            raise Mt5DeskValidationError("hedge requires observed distinct FX legs with offsetting currency")
        if by_symbol[long] and by_symbol[short]:
            alternatives.append((by_symbol[long]["long"], by_symbol[short]["short"]))
    sized = [row for legs in alternatives if (row := _size_carry(legs, budget)) is not None]
    return sorted(sized, key=lambda row: (
        -row["net_usd"], tuple((leg["symbol"], leg["side"]) for leg in row["legs"])
    ))


@_decimal_context
def evaluate_cfd_triple_swap(account_info, markets, *, as_of, hedges=(), widening_bp=D(5),
                             halt_path=HALT_PATH):
    """Rank individually affordable, mutually exclusive demo carry candidates."""
    budget = assert_mt5_demo_account(account_info, as_of=as_of, halt_path=halt_path)
    return _evaluate_carry(markets, _utc(as_of), budget, hedges, widening_bp)


def _check_universe(contracts, history, supported):
    for symbol, spec in contracts.items():
        _contract(spec, supported)
        if symbol != spec.symbol:
            raise Mt5DeskValidationError("contract symbol does not match its key")
    if history.keys() - contracts.keys():
        raise Mt5DeskValidationError("history is missing its contract specification")


def _session_time(day, local_time):
    return datetime.combine(day, local_time, NY).astimezone(UTC)


def _boundary_quote(quote, boundary, as_of, spec):
    if quote is None or _utc(quote.at) > as_of:
        return None
    if not timedelta(0) <= _utc(quote.at) - boundary <= FRESH:
        raise Mt5DeskValidationError("quote is outside the executable session boundary")
    _check_quote(quote, spec)
    return quote


def _compound(returns):
    level = ONE
    for value in returns:
        level *= ONE + value
    return level - ONE


def _rank_session(day, histories):
    ranks = []
    for symbol, values in histories.items():
        if len(values) == S2_LOOKBACK:
            overnight = _compound(pair[0] for pair in values)
            intraday = _compound(pair[1] for pair in values)
            ranks.append((symbol, overnight, intraday))
    if len(ranks) < 2:
        return None
    ranks.sort(key=lambda row: (-row[1], row[0]))
    leaders = ranks[:(len(ranks) + 3) // 4]
    return {"day": day, "decision_at": _session_time(day, time(16)),
            "ranks": ranks, "long": [row[0] for row in leaders],
            "short": [row[0] for row in leaders if row[2] < ZERO]}


def _session_financing(overnight, intraday, rate):
    before = sum((row["before_financing_return"] for row in overnight), ZERO)
    exposure = sum((row["exposure_years"] for row in overnight), ZERO)
    horizon = {(row["symbol"], row["day"]): row for row in overnight}
    paired = [(horizon[key], row) for row in intraday
              if (key := (row["symbol"], row["day"])) in horizon]
    paired_exposure = sum((row["exposure_years"] for row, _ in paired), ZERO)
    paired_diff = sum((on["before_financing_return"] - day["net_return"] for on, day in paired), ZERO)
    breakeven = before / exposure if exposure else None
    return {
        "before_financing": before, "exposure_years": exposure,
        "actual_broker_net": sum((row["net_return"] for row in overnight), ZERO),
        "sofr_plus_markup_annual_rate": rate, "net_at_sofr_plus_markup": before - rate * exposure,
        "hl_xyz_annual_rate": HL_XYZ_FUNDING,
        "net_at_hl_xyz_funding": before - HL_XYZ_FUNDING * exposure,
        "zero_net_annual_rate": breakeven,
        "rate_headroom_vs_hl_xyz": breakeven - HL_XYZ_FUNDING if exposure else None,
        "paired_intraday_parity_rate": paired_diff / paired_exposure if paired_exposure else None,
    }


def _session_rows(contracts, history, cutoff):
    calendar = {}
    for symbol in sorted(history):
        for row in history[symbol]:
            if type(row.day) is not date or row.day.weekday() >= 5:
                raise Mt5DeskValidationError("invalid cash session date")
            if _session_time(row.day, time(9, 30)) > cutoff:
                continue
            if row.prior_cash_day is not None and (
                type(row.prior_cash_day) is not date or row.prior_cash_day >= row.day
                or row.prior_cash_day.weekday() >= 5
            ):
                raise Mt5DeskValidationError("invalid prior cash session")
            by_symbol = calendar.setdefault(row.day, {})
            if symbol in by_symbol:
                raise Mt5DeskValidationError("duplicate cash session")
            spec = contracts[symbol]
            opened = _boundary_quote(row.opening, _session_time(row.day, time(9, 30)), cutoff, spec)
            closed = _boundary_quote(row.closing, _session_time(row.day, time(16)), cutoff, spec)
            swap = row.overnight_swap_usd_per_lot if opened is not None else None
            if swap is not None:
                _number(swap, "realized overnight swap")
            by_symbol[symbol] = (row.prior_cash_day, opened, closed, swap)
    return calendar


def _buy_and_hold(contracts, calendar):
    marks = []
    for symbol, spec in sorted(contracts.items()):
        start = end = previous_day = None
        accrued = ZERO
        for day, rows in sorted(calendar.items()):
            if symbol not in rows:
                continue
            prior, opened, closed, swap = rows[symbol]
            continues = start is not None and prior == previous_day and opened is not None and closed is not None
            if continues:
                accrued += swap
                end = closed
            else:
                if start is not None:
                    marks.append(_round_trip(spec, start, end, "long", accrued))
                start, end = (opened, closed) if opened is not None and closed is not None else (None, None)
                accrued = ZERO
            previous_day = day
        if start is not None:
            marks.append(_round_trip(spec, start, end, "long", accrued))
    return marks


@_decimal_context
def evaluate_mt5_session_s1_s2(contracts, history, *, as_of, sofr_rate=D(".03"), broker_markup=D(".025")):
    """Evaluate observed S1 round trips and rank S2 at each cash close."""
    cutoff = _utc(as_of)
    _check_universe(contracts, history, SESSION_SYMBOLS)
    _number(sofr_rate, "SOFR rate", minimum=ZERO)
    _number(broker_markup, "broker markup", minimum=ZERO)
    calendar = _session_rows(contracts, history, cutoff)
    overnight, intraday, s2_overnight, s2_intraday = [], [], [], []
    decisions = {}
    trailing = {symbol: deque(maxlen=S2_LOOKBACK) for symbol in contracts}
    latest_day = {}
    for day, rows in sorted(calendar.items()):
        today_pairs = {}
        eligible = {}
        for symbol, (prior_day, opened, closed, swap) in rows.items():
            spec = contracts[symbol]
            prior = calendar.get(prior_day, {}).get(symbol)
            last_close = prior[2] if prior is not None else None
            prior_rank = decisions.get(prior_day)
            on_row = day_row = None
            previous_day = latest_day.get(symbol)
            if previous_day is not None and (prior_day is None or prior_day < previous_day):
                raise Mt5DeskValidationError("cash calendar backtracks over an observed session")
            if prior_day != previous_day:
                trailing[symbol].clear()
            eligible[symbol] = trailing[symbol]
            if opened is not None and last_close is not None:
                if swap is None:
                    raise Mt5DeskValidationError("missing realized overnight swap")
                on_row = _round_trip(spec, last_close, opened, "long", swap)
                on_row.update(day=day, exposure_years=_cash_years(last_close.at, opened.at))
                overnight.append(on_row)
                if prior_rank and symbol in prior_rank["long"]:
                    s2_overnight.append(dict(on_row, allocation=ONE / len(prior_rank["long"])))
            if opened is not None and closed is not None:
                day_row = _round_trip(spec, opened, closed, "long", ZERO)
                day_row["day"] = day
                intraday.append(day_row)
                if prior_rank and last_close is not None and symbol in prior_rank["short"]:
                    short = _round_trip(spec, opened, closed, "short", ZERO)
                    short.update(day=day, allocation=ONE / len(prior_rank["long"]))
                    s2_intraday.append(short)
            if on_row is not None and day_row is not None:
                today_pairs[symbol] = (on_row["gross_return"], day_row["gross_return"])
            latest_day[symbol] = day
        if _session_time(day, time(16)) <= cutoff and (decision := _rank_session(day, eligible)):
            decisions[day] = decision
        for symbol in rows:
            if symbol in today_pairs:
                trailing[symbol].append(today_pairs[symbol])
            else:
                trailing[symbol].clear()
    s2_net = sum((row["net_return"] * row["allocation"] for row in s2_overnight + s2_intraday), ZERO)
    return {
        "s1": {"overnight": overnight, "intraday": intraday, "buy_and_hold": _buy_and_hold(contracts, calendar),
               "financing": _session_financing(overnight, intraday, sofr_rate + broker_markup)},
        "s2": {"decisions": list(decisions.values()), "overnight": s2_overnight,
               "intraday": s2_intraday, "sum_net_returns": s2_net},
    }


def _mean(values):
    return sum(values, ZERO) / len(values)


def _sample_sd(values):
    mean = _mean(values)
    return (sum(((value - mean) ** 2 for value in values), ZERO) / (len(values) - 1)).sqrt()


def _visible_bars(bars, as_of, spec):
    visible = []
    previous_close = None
    for bar in sorted(bars, key=lambda row: _utc(row.session_open_at)):
        scheduled, opening, closing = map(_utc, (bar.session_open_at, bar.opening.at, bar.close_at))
        if scheduled > as_of or opening > as_of:
            continue
        if not timedelta(0) <= opening - scheduled <= FRESH:
            raise Mt5DeskValidationError("ROC opening quote is outside the executable boundary")
        if closing <= opening or (previous_close is not None and opening <= previous_close):
            raise Mt5DeskValidationError("daily bars overlap or are duplicated")
        _check_quote(bar.opening, spec)
        _number(bar.swap_since_previous_open_usd_per_lot, "realized daily swap")
        if closing <= as_of:
            _positive(bar.low, "daily low")
            _number(bar.high, "daily high", minimum=bar.low)
            _number(bar.close, "daily close", minimum=bar.low, maximum=bar.high)
            if not bar.low <= _mid(bar.opening) <= bar.high:
                raise Mt5DeskValidationError("daily range excludes the opening midpoint")
        visible.append(bar)
        previous_close = closing
    return visible


@dataclass(frozen=True)
class _RocFeatures:
    roc: Decimal
    peak: Decimal
    ma: Decimal
    rising: bool
    atr: Decimal
    scale: Decimal
    annual_vol: Decimal


def _roc_features(bars, cutoff):
    closes, changes, rocs, averages, true_ranges = [], [], [], [], []
    features = []
    sigma_reference = D(".16") * (D(50) / 252).sqrt()
    for i, bar in enumerate(bars):
        if _utc(bar.close_at) > cutoff:
            break
        close = bar.close
        if i:
            prior = closes[-1]
            changes.append(close / prior - ONE)
            true_ranges.append(max(bar.high - bar.low, abs(bar.high - prior), abs(bar.low - prior)))
        closes.append(close)
        rocs.append(close / closes[i - 50] - ONE if i >= 50 else None)
        averages.append(_mean(closes[-200:]) if i >= 199 else None)
        feature = None
        if i >= 219:
            sigma = _sample_sd(rocs[max(50, i - 251):])
            vol = _sample_sd(changes[-90:]) * D(252).sqrt()
            feature = _RocFeatures(rocs[i], max(rocs[-60:]), averages[i],
                                   averages[i] > averages[i - 20], _mean(true_ranges[-20:]),
                                   sigma / sigma_reference, vol)
        features.append(feature)
    return features


def _spell_trade(spec, bars, start, end, weight, swap_prefix):
    swap = swap_prefix[end + 1] - swap_prefix[start + 1]
    result = _round_trip(spec, bars[start].opening, bars[end].opening, "long", swap)
    result.update(held_sessions=end - start, weight=weight)
    return result


def _spell_controls(spec, bars, start, end, weight, swap_prefix, draws, seed, cell_id):
    length = end - start
    rng = random.Random(f"{seed}:{cell_id}:{spec.symbol}:{_utc(bars[start].opening.at).isoformat()}")
    samples = []
    # Index zero has no prior decision. The endpoint must have an observed opening quote.
    for _ in range(draws):
        entry = rng.randrange(1, len(bars) - length)
        mark = _spell_trade(spec, bars, entry, entry + length, weight, swap_prefix)
        samples.append({key: mark[key] for key in (
            "symbol", "side", "entry_at", "exit_at", "held_sessions", "weight", "net_return", "swap_usd"
        )})
    return samples


def _exit_reason(close, feature, scaled_stop, held, peak, trail):
    if close < feature.ma:
        return "below_ma200"
    if feature.roc <= -scaled_stop:
        return "roc_stop"
    if held >= 63:
        return "max_hold"
    if trail is not None and close < peak - trail * feature.atr:
        return "trail_atr"
    return None


def _roc_cell(spec, bars, features, params, universe_size, draws, seed, cell_id):
    peak_min, reset_band, trail = params
    signals, trades = [], []
    start = pending_entry = pending_exit = None
    swap_prefix = [ZERO]
    for bar in bars:
        swap_prefix.append(swap_prefix[-1] + bar.swap_since_previous_open_usd_per_lot)
    for i, bar in enumerate(bars):
        if pending_exit is not None:
            trade = _spell_trade(spec, bars, start, i, weight, swap_prefix)
            trade.update(entry_decision_at=signals[entry_signal]["at"],
                         exit_decision_at=signals[-1]["at"], exit_reason=pending_exit)
            trade["controls"] = _spell_controls(spec, bars, start, i, weight, swap_prefix, draws, seed, cell_id)
            trades.append(trade)
            pending_exit = start = None
        if pending_entry is not None:
            start, peak, entry_signal = i, None, len(signals) - 1
            weight, scaled_stop = pending_entry
            pending_entry = None
        if i >= len(features) or (feature := features[i]) is None:
            continue
        close = bar.close
        decision_at = _utc(bar.close_at)
        if start is not None:
            peak = close if peak is None else max(peak, close)
            pending_exit = _exit_reason(close, feature, scaled_stop, i - start + 1, peak, trail)
            if pending_exit:
                signals.append({"symbol": spec.symbol, "at": decision_at, "action": "exit",
                                "reason": pending_exit})
        elif (feature.scale > ZERO and feature.annual_vol > ZERO and feature.rising and close > feature.ma
              and feature.peak >= peak_min * feature.scale and abs(feature.roc) <= reset_band * feature.scale):
            target = min(D(".50"), D(".10") / feature.annual_vol) / universe_size
            pending_entry = (target, D(".10") * feature.scale)
            signals.append({"symbol": spec.symbol, "at": decision_at, "action": "enter", "weight": target,
                            "roc": feature.roc, "peak_roc": feature.peak, "roc_scale": feature.scale,
                            "annual_vol": feature.annual_vol, "stop_roc": pending_entry[1]})
    open_spell = {"symbol": spec.symbol, "entry_at": _utc(bars[start].opening.at), "weight": weight,
                  "pending_exit": pending_exit} if start is not None else None
    return signals, trades, open_spell


@_decimal_context
def evaluate_mt5_roc_reset(contracts, history, *, as_of, control_draws=100, seed=20261129):
    """Replay all eight fixed V1 cells and a date-randomized control per closed spell."""
    cutoff = _utc(as_of)
    _check_universe(contracts, history, FX_SYMBOLS | SESSION_SYMBOLS)
    if type(control_draws) is not int or not 1 <= control_draws <= 100 or type(seed) is not int:
        raise Mt5DeskValidationError("control requires 1 to 100 draws and an integer seed")
    inputs = {}
    for symbol in sorted(history):
        bars = _visible_bars(history[symbol], cutoff, contracts[symbol])
        inputs[symbol] = (bars, _roc_features(bars, cutoff))
    cells = []
    for cell_id, params in enumerate(V1_GRID):
        decisions, trades, open_spells = [], [], []
        for symbol, (bars, features) in inputs.items():
            signal, closed, opened = _roc_cell(contracts[symbol], bars, features, params, len(contracts),
                                              control_draws, seed, cell_id)
            decisions.extend(signal)
            trades.extend(closed)
            if opened is not None:
                open_spells.append(opened)
        controls = [sum((row["controls"][draw]["net_return"] * row["weight"] for row in trades), ZERO)
                    for draw in range(control_draws)]
        cells.append({
            "peak_min": params[0], "reset_band": params[1], "trail_atr": params[2],
            "decisions": sorted(decisions, key=lambda row: (row["at"], row["symbol"])),
            "trades": sorted(trades, key=lambda row: (row["exit_at"], row["symbol"])),
            "open_spells": open_spells, "control_net_returns": controls,
            "sum_net_returns": sum((row["net_return"] * row["weight"] for row in trades), ZERO),
        })
    return {
        "cells": cells, "blend_sum_net_returns": _mean([cell["sum_net_returns"] for cell in cells]),
        "blend_control_net_returns": [_mean([cell["control_net_returns"][i] for cell in cells])
                                      for i in range(control_draws)],
    }


def _wire(value):
    if isinstance(value, Decimal):
        if not value:
            return "0"
        result = format(value, "f")
        return result.rstrip("0").rstrip(".") if "." in result else result
    if isinstance(value, datetime):
        return _utc(value).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _wire(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_wire(item) for item in value]
    return value


def _digest(payload):
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _desk_replay(contracts, sessions, bars, as_of, sofr_rate, broker_markup, draws, seed):
    session_specs = {symbol: spec for symbol, spec in contracts.items() if symbol in SESSION_SYMBOLS}
    return {
        "session": evaluate_mt5_session_s1_s2(session_specs, sessions, as_of=as_of,
                                             sofr_rate=sofr_rate, broker_markup=broker_markup),
        "roc_reset": evaluate_mt5_roc_reset(contracts, bars, as_of=as_of, control_draws=draws, seed=seed),
    }


@_decimal_context
def build_mt5_demo_desks_snapshot(account_info, *, as_of, contracts=None, carry_markets=(),
                                  session_history=None, roc_history=None, hedges=(), widening_bp=D(5),
                                  sofr_rate=D(".03"), broker_markup=D(".025"), halt_path=HALT_PATH,
                                  control_draws=100, seed=20261129):
    """Produce a JSON-safe snapshot after gating the account once."""
    cutoff = _utc(as_of)
    budget = assert_mt5_demo_account(account_info, as_of=cutoff, halt_path=halt_path)
    replay = _desk_replay(contracts or {}, session_history or {}, roc_history or {}, cutoff,
                          sofr_rate, broker_markup, control_draws, seed)
    snapshot = _wire({
        "schema": "apex.mt5_demo_desks.v1", "as_of": cutoff,
        "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
        "mt5_demo_only": MT5_DEMO_ONLY, "live_mt5_forbidden": LIVE_MT5_FORBIDDEN,
        "mutually_exclusive_carry_candidates": _evaluate_carry(carry_markets, cutoff, budget, hedges, widening_bp),
        **replay,
    })
    return {**snapshot, "snapshot_sha256": _digest(snapshot)}


def _carry_replay(history, cutoff, widening_bp):
    seen = set()
    results = []
    for frame in sorted(history, key=lambda row: _utc(row.as_of)):
        at = _utc(frame.as_of)
        if at > cutoff:
            break
        if at in seen or type(frame.halted) is not bool:
            raise Mt5DeskValidationError("invalid or duplicate carry replay frame")
        seen.add(at)
        try:
            _demo_identity(frame.account)
            budget = _entry_budget(frame.account, at, frame.halted)
        except (Mt5LiveAccountBlockedError, Mt5DemoRiskBlockedError) as error:
            results.append({"at": at, "blocked": str(error)})
        else:
            results.append({"at": at, "candidates": _evaluate_carry(frame.markets, at, budget,
                                                                     frame.hedges, widening_bp)})
    return results


def _future_quote(quote, cutoff):
    return quote is not None and _utc(quote.at) > cutoff


def _shuffle(values, rng):
    ordered = list(values)
    shuffled = list(ordered)
    rng.shuffle(shuffled)
    return iter(shuffled)


def _moved_quote(quote, donor, tick):
    # Preserve timestamps. Force a perturbation when all observed suffix quotes match.
    if _mid(quote) == _mid(donor):
        return replace(quote, bid=quote.bid + tick, ask=quote.ask + tick)
    return replace(quote, bid=donor.bid, ask=donor.ask,
                   usd_per_quote_currency=donor.usd_per_quote_currency)


def _session_suffix(contracts, history, cutoff, rng):
    truncated, shuffled, changed = {}, {}, 0
    for symbol, rows in sorted(history.items()):
        rows = sorted(rows, key=lambda row: row.day)
        opens = _shuffle((row.opening for row in rows if _future_quote(row.opening, cutoff)), rng)
        closes = _shuffle((row.closing for row in rows if _future_quote(row.closing, cutoff)), rng)
        truncated[symbol], shuffled[symbol] = [], []
        for row in rows:
            before = row
            after = row
            if _future_quote(row.opening, cutoff):
                before = replace(before, opening=None, overnight_swap_usd_per_lot=None)
                changed_swap = (row.overnight_swap_usd_per_lot or ZERO) + ONE
                after = replace(after, opening=_moved_quote(row.opening, next(opens), contracts[symbol].tick_size),
                                overnight_swap_usd_per_lot=changed_swap)
            if _future_quote(row.closing, cutoff):
                before = replace(before, closing=None)
                after = replace(after, closing=_moved_quote(row.closing, next(closes), contracts[symbol].tick_size))
            if _session_time(row.day, time(9, 30)) <= cutoff:
                truncated[symbol].append(before)
            shuffled[symbol].append(after)
            changed += after != row
    return truncated, shuffled, changed


def _roc_suffix(contracts, history, cutoff, rng):
    truncated, shuffled, changed = {}, {}, 0
    for symbol, rows in sorted(history.items()):
        rows = sorted(rows, key=lambda row: _utc(row.session_open_at))
        opens = _shuffle((row.opening for row in rows if _future_quote(row.opening, cutoff)), rng)
        closes = _shuffle((row for row in rows if _utc(row.close_at) > cutoff), rng)
        truncated[symbol], shuffled[symbol] = [], []
        for row in rows:
            after = row
            if _future_quote(row.opening, cutoff):
                after = replace(after, opening=_moved_quote(row.opening, next(opens), contracts[symbol].tick_size),
                                swap_since_previous_open_usd_per_lot=row.swap_since_previous_open_usd_per_lot + ONE)
            if _utc(row.close_at) > cutoff:
                donor = next(closes)
                # Widen the perturbed future range to contain its executable open and its new close.
                new_close = donor.close if donor.close != row.close else row.close + contracts[symbol].tick_size
                after = replace(after, close=new_close, high=max(donor.high, _mid(after.opening), new_close),
                                low=min(donor.low, _mid(after.opening), new_close))
            if _utc(row.session_open_at) <= cutoff and _utc(row.opening.at) <= cutoff:
                truncated[symbol].append(row if _utc(row.close_at) <= cutoff else
                                         replace(row, high=None, low=None, close=None))
            shuffled[symbol].append(after)
            changed += after != row
    return truncated, shuffled, changed


@_decimal_context
def prove_causality(cutoff, *, contracts=None, carry_history=(), session_history=None, roc_history=None,
                    widening_bp=D(5), sofr_rate=D(".03"), broker_markup=D(".025"),
                    control_draws=100, seed=20261129):
    """Compare original, physically truncated and future-payload-shuffled replay prefixes."""
    cutoff = _utc(cutoff)
    contracts, sessions, bars = contracts or {}, session_history or {}, roc_history or {}

    def prefix(carry, session_history, roc_history):
        replay = _desk_replay(contracts, session_history, roc_history, cutoff, sofr_rate,
                              broker_markup, control_draws, seed)
        return _digest(_wire({"as_of": cutoff, "carry": _carry_replay(carry, cutoff, widening_bp), **replay}))

    observed = prefix(carry_history, sessions, bars)
    rng = random.Random(seed)
    truncated_sessions, shuffled_sessions, changed_sessions = _session_suffix(contracts, sessions, cutoff, rng)
    truncated_bars, shuffled_bars, changed_bars = _roc_suffix(contracts, bars, cutoff, rng)
    past_carry = [row for row in carry_history if _utc(row.as_of) <= cutoff]
    future_carry = [row for row in carry_history if _utc(row.as_of) > cutoff]
    payloads = _shuffle(future_carry, rng)
    shuffled_carry = list(past_carry)
    for row, donor in zip(future_carry, payloads):
        shifted = replace(donor, as_of=row.as_of, halted=not row.halted)
        shuffled_carry.append(shifted)
    truncated = prefix(past_carry, truncated_sessions, truncated_bars)
    shuffled = prefix(shuffled_carry, shuffled_sessions, shuffled_bars)
    changed = {"carry": len(future_carry), "session": changed_sessions, "roc": changed_bars}
    return {
        "invariant": any(changed.values()) and observed == truncated == shuffled,
        "prefix_sha256": observed, "truncated_prefix_sha256": truncated,
        "shuffled_prefix_sha256": shuffled, "perturbed_payloads": changed,
    }
