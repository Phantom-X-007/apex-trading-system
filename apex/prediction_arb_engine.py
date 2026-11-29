"""Screen public prediction-market books and model event hedges offline.

All inputs are as-of the supplied UTC clock. A quote's depth is the shared USD
liquidity budget at the displayed touch. Baskets use equal whole contracts,
pay order-level fees, and reserve no more than the thinnest leg's USD depth.
Sizing assumes simultaneous fills and uses a $1 payout per complete bundle.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Context, Decimal, ROUND_CEILING, ROUND_FLOOR, localcontext
from itertools import combinations


PAPER_SHADOW_ONLY = True
LIVE_ORDER_CAPABLE = False
SCHEMA = "apex.prediction_arb.v1"

_ZERO = Decimal(0)
_ONE = Decimal(1)
_CENT = Decimal("0.01")
_BPS = Decimal(10_000)
_DAY_MS = 86_400_000
_INPUT_STEP = Decimal("1e-18")
# Retain exact fixed-point products, including squared moves times variance.
_ARITHMETIC = Context(prec=128)
_VENUES = frozenset({"polymarket", "kalshi", "limitless"})


@dataclass(frozen=True)
class BinaryOutcomeQuote:
    market_id: str
    event_group: str
    outcome_label: str
    venue: str
    yes_bid: Decimal
    yes_ask: Decimal
    no_bid: Decimal
    no_ask: Decimal
    depth_usd: Decimal
    resolution_ts_ms: int
    ts_ms: int
    resolution_source: str = ""


@dataclass(frozen=True)
class CategoricalEvent:
    """A caller-attested set in which exactly one outcome pays $1."""

    event_group: str
    outcomes: tuple[BinaryOutcomeQuote, ...]
    mutually_exclusive: bool = True
    exhaustive: bool = True


@dataclass(frozen=True)
class EventPerpHedge:
    """Signed dollar exposure to an underlying and YES/NO moves in percent units."""

    quote: BinaryOutcomeQuote
    underlying: str
    up_move_pct: Decimal
    down_move_pct: Decimal
    portfolio_delta_usd: Decimal


@dataclass(frozen=True)
class PredictionArbConfig:
    max_quote_age_ms: int = 30_000
    polymarket_taker_fee_bp: Decimal = _ZERO
    polymarket_gas_usd: Decimal = _ZERO
    kalshi_fee_coeff: Decimal = Decimal("0.07")
    limitless_taker_fee_bp: Decimal | None = None
    resolution_risk_buffer_bp: Decimal = Decimal(150)
    perp_hedge_ratio: Decimal = _ONE


def _number(value: object, field: str) -> Decimal:
    """Accept exact fixed-point input with up to 18 digits on either side."""
    if type(value) not in (Decimal, int, str):
        raise ValueError(f"invalid_{field}")
    try:
        number = Decimal(value, context=_ARITHMETIC.copy())
    except ArithmeticError:
        raise ValueError(f"invalid_{field}") from None
    if not number.is_finite():
        raise ValueError(f"invalid_{field}")
    if not number:
        return _ZERO
    if number.adjusted() >= 18:
        raise ValueError(f"invalid_{field}")
    if number.as_tuple().exponent < -18:
        reduced = number.quantize(_INPUT_STEP, context=_ARITHMETIC.copy())
        if reduced != number:
            raise ValueError(f"invalid_{field}")
        return reduced
    return number


def _bounded(value: object, field: str, low: Decimal, high: Decimal) -> Decimal:
    number = _number(value, field)
    if not low <= number <= high:
        raise ValueError(f"invalid_{field}")
    return number


def _clock(value: object, field: str) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError(f"invalid_{field}")
    return value


def _config(cfg: PredictionArbConfig | Mapping | None) -> PredictionArbConfig:
    cfg = PredictionArbConfig(**cfg) if isinstance(cfg, Mapping) else cfg
    cfg = PredictionArbConfig() if cfg is None else cfg
    if not isinstance(cfg, PredictionArbConfig):
        raise ValueError("invalid_config")
    _clock(cfg.max_quote_age_ms, "max_quote_age_ms")
    buffer = _bounded(cfg.resolution_risk_buffer_bp, "resolution_risk_buffer_bp", _INPUT_STEP, _BPS)
    gas = _number(cfg.polymarket_gas_usd, "polymarket_gas_usd")
    if gas < 0:
        raise ValueError("invalid_polymarket_gas_usd")
    limitless_fee = cfg.limitless_taker_fee_bp
    if limitless_fee is not None:
        limitless_fee = _bounded(limitless_fee, "limitless_taker_fee_bp", _ZERO, _BPS)
    return replace(
        cfg,
        polymarket_taker_fee_bp=_bounded(cfg.polymarket_taker_fee_bp, "polymarket_taker_fee_bp", _ZERO, _BPS),
        polymarket_gas_usd=gas,
        kalshi_fee_coeff=_bounded(cfg.kalshi_fee_coeff, "kalshi_fee_coeff", _ZERO, _ONE),
        limitless_taker_fee_bp=limitless_fee,
        resolution_risk_buffer_bp=buffer,
        perp_hedge_ratio=_bounded(cfg.perp_hedge_ratio, "perp_hedge_ratio", _ZERO, _ONE),
    )


def _text(value: object, field: str, *, optional: bool = False) -> str:
    if not isinstance(value, str) or len(value) > 256:
        raise ValueError(f"invalid_{field}")
    value = value.strip()
    if (not value and not optional) or (value and not value.isprintable()):
        raise ValueError(f"invalid_{field}")
    return value


def _record(record_type, row):
    """Accept typed records and the equivalent plain mappings used by replay."""
    if isinstance(row, record_type):
        return row
    try:
        return record_type(**row)
    except TypeError:
        raise ValueError(f"invalid_{record_type.__name__}") from None


def _quote_key(quote: BinaryOutcomeQuote) -> tuple[str, str]:
    return _text(quote.venue, "venue"), _text(quote.market_id, "market_id")


def _validate_quote(quote: BinaryOutcomeQuote, now_ms: int, cfg: PredictionArbConfig) -> BinaryOutcomeQuote:
    venue, market_id = _quote_key(quote)
    if venue not in _VENUES:
        raise ValueError("unsupported_venue")
    ts_ms = _clock(quote.ts_ms, "ts_ms")
    if ts_ms > now_ms:
        raise ValueError("future_quote")
    if now_ms - ts_ms > cfg.max_quote_age_ms:
        raise ValueError("stale_quote")
    if _clock(quote.resolution_ts_ms, "resolution_ts_ms") <= now_ms:
        raise ValueError("expired_event")
    prices = {field: _number(getattr(quote, field), field) for field in ("yes_bid", "yes_ask", "no_bid", "no_ask")}
    if any(not 0 < price < 1 for price in prices.values()):
        raise ValueError("price_out_of_bounds")
    if prices["yes_bid"] >= prices["yes_ask"] or prices["no_bid"] >= prices["no_ask"]:
        raise ValueError("crossed_or_locked_book")
    depth = _number(quote.depth_usd, "depth_usd")
    if depth <= 0:
        raise ValueError("invalid_depth_usd")
    return replace(
        quote, venue=venue, market_id=market_id, depth_usd=depth,
        event_group=_text(quote.event_group, "event_group"),
        outcome_label=_text(quote.outcome_label, "outcome_label"),
        resolution_source=_text(quote.resolution_source, "resolution_source", optional=True),
        **prices,
    )


def _books(quotes: Iterable, now_ms: int, cfg: PredictionArbConfig, rejected: Counter) -> list[BinaryOutcomeQuote]:
    by_market = defaultdict(list)
    for row in quotes:
        try:
            quote = _record(BinaryOutcomeQuote, row)
            by_market[_quote_key(quote)].append(quote)
        except ValueError as exc:
            rejected["quote", str(exc)] += 1

    usable = []
    for _, books in sorted(by_market.items()):
        if len(books) != 1:
            rejected["quote", "duplicate_market_book"] += len(books)
            continue
        try:
            usable.append(_validate_quote(books[0], now_ms, cfg))
        except ValueError as exc:
            rejected["quote", str(exc)] += 1
    return usable


def _kalshi_fee(price: Decimal, qty: Decimal, coeff: Decimal) -> Decimal:
    return (coeff * qty * price * (1 - price)).quantize(_CENT, rounding=ROUND_CEILING)


def kalshi_fee_usd(price: Decimal, qty: Decimal, coeff: Decimal = Decimal("0.07")) -> Decimal:
    """Round the modeled quadratic fee up to cents once per order."""
    price = _bounded(price, "price", _ZERO, _ONE)
    qty = _number(qty, "qty")
    coeff = _bounded(coeff, "kalshi_fee_coeff", _ZERO, _ONE)
    if qty < 0:
        raise ValueError("invalid_qty")
    with localcontext(_ARITHMETIC):
        return _kalshi_fee(price, qty, coeff)


def _notional_fee(notional: Decimal, fee_bp: Decimal, gas_usd: Decimal = _ZERO) -> Decimal:
    return notional * fee_bp / _BPS + gas_usd if notional else _ZERO


def polymarket_fee_usd(notional: Decimal, fee_bp: Decimal, gas_usd: Decimal = _ZERO) -> Decimal:
    """Calculate the configured notional fee and flat gas estimate per order."""
    notional = _number(notional, "notional")
    gas_usd = _number(gas_usd, "gas_usd")
    fee_bp = _bounded(fee_bp, "fee_bp", _ZERO, _BPS)
    if min(notional, gas_usd) < 0:
        raise ValueError("negative_notional_or_gas")
    with localcontext(_ARITHMETIC):
        return _notional_fee(notional, fee_bp, gas_usd)


@dataclass(frozen=True)
class _Leg:
    quote: BinaryOutcomeQuote
    outcome: str
    price: Decimal

    def fee(self, qty: Decimal, cfg: PredictionArbConfig) -> Decimal:
        if self.quote.venue == "kalshi":
            return _kalshi_fee(self.price, qty, cfg.kalshi_fee_coeff)
        if self.quote.venue == "polymarket":
            return _notional_fee(self.price * qty, cfg.polymarket_taker_fee_bp, cfg.polymarket_gas_usd)
        assert cfg.limitless_taker_fee_bp is not None
        return _notional_fee(self.price * qty, cfg.limitless_taker_fee_bp)


def _fee_configured(quote: BinaryOutcomeQuote, cfg: PredictionArbConfig) -> bool:
    return quote.venue != "limitless" or cfg.limitless_taker_fee_bp is not None


def _basket(kind: str, legs: tuple[_Leg, ...], now_ms: int, cfg: PredictionArbConfig, *, sell=False) -> dict | None:
    gross = sum(leg.price for leg in legs)
    gross_profit_per_contract = gross - 1 if sell else 1 - gross
    if gross_profit_per_contract <= 0:
        return None

    # Reserve the whole basket against the thinnest leg. Also cap total
    # execution notional (mint/sell receives more than its collateral).
    depth = min(leg.quote.depth_usd for leg in legs)
    capital_per_contract = _ONE if sell else gross
    upper = int((depth / gross).to_integral_value(rounding=ROUND_FLOOR))
    lower = 0
    while lower < upper:
        mid = (lower + upper + 1) // 2
        qty = Decimal(mid)
        capital = qty * capital_per_contract + sum(leg.fee(qty, cfg) for leg in legs)
        if capital <= depth:
            lower = mid
        else:
            upper = mid - 1

    qty = Decimal(lower)
    if not qty:
        return None
    fees = [leg.fee(qty, cfg) for leg in legs]
    total_fee = sum(fees)
    capital = qty * capital_per_contract + total_fee
    profit = qty * gross_profit_per_contract - total_fee
    if profit <= 0:
        return None

    end = max(leg.quote.resolution_ts_ms for leg in legs)
    days = Decimal(end - now_ms) / _DAY_MS
    sources = {leg.quote.resolution_source for leg in legs}
    cross_venue = kind == "cross_venue_buy_complement"
    timing_differs = len({leg.quote.resolution_ts_ms for leg in legs}) > 1
    unknown_source = "" in sources
    divergence = cross_venue and (len(sources) > 1 or unknown_source or timing_differs)
    buffer = cfg.resolution_risk_buffer_bp if divergence else _ZERO
    # A buffer can absorb a modeled haircut. Unknown terms or timing require
    # a human settlement check, and split/mint capability is unverified.
    advisory = sell or (cross_venue and (unknown_source or timing_differs or profit * _BPS < buffer * qty))
    return {
        "kind": kind, "event_group": legs[0].quote.event_group,
        "legs": [
            {"venue": leg.quote.venue, "market_id": leg.quote.market_id, "outcome_label": leg.quote.outcome_label,
             "outcome": leg.outcome, "side": "sell" if sell else "buy", "price": leg.price,
             "notional_usd": qty * leg.price, "fee_usd": fee}
            for leg, fee in zip(legs, fees)
        ],
        "contracts": qty, "total_fee_usd": total_fee, "max_deployable_usd": capital,
        "net_profit_usd": profit, "net_edge_bp": profit * _BPS / capital,
        "resolution_ts_ms": end, "days_to_resolution": days,
        "annualized_yield_pct": profit * (36_500 * _DAY_MS) / (capital * (end - now_ms)),
        "resolution_divergence_risk": divergence, "resolution_risk_buffer_bp": buffer,
        "advisory_only": advisory,
    }


def _categorical(row, now_ms: int, cfg: PredictionArbConfig) -> list[BinaryOutcomeQuote]:
    event = _record(CategoricalEvent, row)
    group = _text(event.event_group, "event_group")
    if event.exhaustive is not True or event.mutually_exclusive is not True:
        raise ValueError("categorical_outcomes_not_exclusive_and_exhaustive")
    if not isinstance(event.outcomes, (list, tuple)) or len(event.outcomes) < 3:
        raise ValueError("categorical_outcomes_required")
    try:
        books = [_validate_quote(_record(BinaryOutcomeQuote, leg), now_ms, cfg) for leg in event.outcomes]
    except ValueError:
        raise ValueError("invalid_categorical_quote") from None
    if any(book.event_group != group for book in books):
        raise ValueError("categorical_event_group_mismatch")
    if len({(book.venue, book.resolution_ts_ms, book.resolution_source) for book in books}) != 1:
        raise ValueError("categorical_settlement_mismatch")
    if min(len({_quote_key(book) for book in books}), len({book.outcome_label.casefold() for book in books})) != len(books):
        raise ValueError("duplicate_categorical_outcome")
    return sorted(books, key=_quote_key)


def _dutch(books, events, now_ms, cfg, rejected, monitored) -> list[dict]:
    opportunities = []
    for quote in books:
        if not _fee_configured(quote, cfg):
            rejected["quote", "missing_venue_fee_model"] += 1
            continue
        asks = (_Leg(quote, "yes", quote.yes_ask), _Leg(quote, "no", quote.no_ask))
        bids = (_Leg(quote, "yes", quote.yes_bid), _Leg(quote, "no", quote.no_bid))
        opportunities.append(_basket("binary_buy_complement", asks, now_ms, cfg))
        opportunities.append(_basket("binary_mint_sell_complement", bids, now_ms, cfg, sell=True))
    for row in events:
        try:
            outcomes = _categorical(row, now_ms, cfg)
            monitored.update(map(_quote_key, outcomes))
            if not _fee_configured(outcomes[0], cfg):
                raise ValueError("missing_venue_fee_model")
        except ValueError as exc:
            rejected["categorical_event", str(exc)] += 1
            continue
        legs = tuple(_Leg(book, "yes", book.yes_ask) for book in outcomes)
        opportunities.append(_basket("categorical_buy_yes", legs, now_ms, cfg))
    return _rank(opportunities)


def _cross_venue(books, now_ms, cfg) -> list[dict]:
    groups = defaultdict(list)
    for book in books:
        if _fee_configured(book, cfg):
            groups[book.event_group, book.outcome_label.casefold()].append(book)

    opportunities = []
    for grouped in groups.values():
        for left, right in combinations(grouped, 2):
            if left.venue == right.venue:
                continue
            for yes, no in ((left, right), (right, left)):
                legs = (_Leg(yes, "yes", yes.yes_ask), _Leg(no, "no", no.no_ask))
                opportunities.append(_basket("cross_venue_buy_complement", legs, now_ms, cfg))
    return _rank(opportunities)


def _rank(opportunities: Iterable[dict | None]) -> list[dict]:
    return sorted((opp for opp in opportunities if opp is not None),
                  key=lambda opp: (opp["advisory_only"], -opp["net_edge_bp"], _json(opp)))


def _hedges(events, now_ms, cfg, rejected, monitored) -> list[dict]:
    hedges = []
    for row in events:
        try:
            event = _record(EventPerpHedge, row)
            quote = _validate_quote(_record(BinaryOutcomeQuote, event.quote), now_ms, cfg)
            asset = _text(event.underlying, "underlying")
            up = _number(event.up_move_pct, "up_move_pct")
            down = _number(event.down_move_pct, "down_move_pct")
            delta = _number(event.portfolio_delta_usd, "portfolio_delta_usd")
            if up < down or down < -100:
                raise ValueError("invalid_scenario_moves")
        except ValueError as exc:
            rejected["event_hedge", str(exc)] += 1
            continue
        monitored.add(_quote_key(quote))
        p = (quote.yes_bid + quote.yes_ask) / 2
        variance = p * (1 - p) * (up - down)**2
        up_pnl, down_pnl = delta * up / 100, delta * down / 100
        ratio = cfg.perp_hedge_ratio if variance and delta else _ZERO
        hedges.append({
            "venue": quote.venue, "market_id": quote.market_id, "event_group": quote.event_group,
            "outcome_label": quote.outcome_label, "underlying": asset, "resolution_ts_ms": quote.resolution_ts_ms,
            "implied_prob": p, "expected_event_variance_pct2": variance,
            "up_move_pct": up, "down_move_pct": down, "portfolio_delta_usd": delta,
            "up_shock_usd": up_pnl, "down_shock_usd": down_pnl,
            "conditional_tail_shock_usd": max(_ZERO, -up_pnl, -down_pnl),
            "recommended_perp_hedge_ratio": ratio, "recommended_perp_notional_usd": -delta * ratio,
            "advisory_only": True,
        })
    return sorted(hedges, key=_json)


def scan_dutch_book(quotes, categorical_events, now_ms: int, cfg=None) -> list[dict]:
    """Screen binary and categorical baskets at their depth-limited size."""
    cfg, now_ms = _config(cfg), _clock(now_ms, "now_ms")
    with localcontext(_ARITHMETIC):
        rejected = Counter()
        books = _books(quotes, now_ms, cfg, rejected)
        return _dutch(books, categorical_events, now_ms, cfg, rejected, set())


def scan_cross_venue_parity(quotes, now_ms: int, cfg=None) -> list[dict]:
    """Screen opposing claims and measure the resolution buffer against payout."""
    cfg, now_ms = _config(cfg), _clock(now_ms, "now_ms")
    with localcontext(_ARITHMETIC):
        return _cross_venue(_books(quotes, now_ms, cfg, Counter()), now_ms, cfg)


def map_event_perp_hedges(event_hedges, now_ms: int, cfg=None) -> list[dict]:
    """Size a linear offset to a configurable fraction of the event delta.

    This model assumes one-for-one perp exposure to the requested underlying.
    The worst conditional dollar loss is reported before applying the hedge.
    """
    cfg, now_ms = _config(cfg), _clock(now_ms, "now_ms")
    with localcontext(_ARITHMETIC):
        return _hedges(event_hedges, now_ms, cfg, Counter(), set())


def _decimal_json(value: Decimal) -> str:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise TypeError("expected finite Decimal")
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _json(data: object) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=_decimal_json, allow_nan=False)


def _digest(data: object) -> str:
    return hashlib.sha256(_json(data).encode("utf-8")).hexdigest()


def build_prediction_arb_snapshot(quotes, categorical_events, event_hedges, now_ms: int, cfg=None) -> dict:
    """Build a deterministic JSON-ready snapshot, with money encoded as strings."""
    cfg = _config(cfg)
    rejected = Counter()
    monitored = set()
    dutch, cross, hedges = [], [], []
    with localcontext(_ARITHMETIC):
        try:
            _clock(now_ms, "now_ms")
        except ValueError:
            rejected["snapshot", "invalid_now_ms"] += 1
            now_ms = None
        else:
            books = _books(quotes, now_ms, cfg, rejected)
            monitored.update(map(_quote_key, books))
            dutch = _dutch(books, categorical_events, now_ms, cfg, rejected, monitored)
            cross = _cross_venue(books, now_ms, cfg)
            hedges = _hedges(event_hedges, now_ms, cfg, rejected, monitored)

        actionable = [opp for opp in dutch + cross if not opp["advisory_only"]]
        snapshot = {
            "schema": SCHEMA, "paper_shadow_only": PAPER_SHADOW_ONLY, "live_order_capable": LIVE_ORDER_CAPABLE,
            "now_ms": now_ms, "dutch_book_opps": dutch, "cross_venue_opps": cross, "event_hedges": hedges,
            "summary": {
                "status": "ok" if monitored else "no_usable_markets",
                "markets_monitored": len(monitored), "actionable_arb_count": len(actionable),
                "best_net_edge_bp": max((opp["net_edge_bp"] for opp in actionable), default=_ZERO),
                "resolution_divergence_warnings": sum(opp["resolution_divergence_risk"] for opp in cross),
                "max_event_tail_shock_usd": max((hedge["conditional_tail_shock_usd"] for hedge in hedges), default=_ZERO),
                "rejections": [
                    {"component": component, "reason": reason, "count": count}
                    for (component, reason), count in sorted(rejected.items())
                ],
            },
        }
    return json.loads(_json({**snapshot, "snapshot_sha256": _digest(snapshot)}))


def verify_prediction_arb_snapshot(snapshot: Mapping) -> bool:
    """Verify the schema, paper-only flags, and canonical content hash."""
    if not isinstance(snapshot, Mapping) or snapshot.get("schema") != SCHEMA:
        return False
    if snapshot.get("paper_shadow_only") is not True or snapshot.get("live_order_capable") is not False:
        return False
    content = dict(snapshot)
    checksum = content.pop("snapshot_sha256", None)
    try:
        return isinstance(checksum, str) and checksum == _digest(content)
    except (TypeError, ValueError, RecursionError):
        return False


def prediction_digest_series(frames: Iterable[Mapping], cfg=None) -> list[int]:
    """Encode one full snapshot digest per frame for prefix-shuffling replay."""
    digests = []
    for frame in frames:
        snapshot = build_prediction_arb_snapshot(
            frame.get("quotes", ()), frame.get("categorical_events", ()), frame.get("event_hedges", ()),
            frame.get("now_ms"), cfg,
        )
        digests.append(int(snapshot["snapshot_sha256"], 16))
    return digests


# ---------------------------------------------------------------------------
# Wave 30-B opt-in cross-asset mesh hook (100% backwards-compatible)
# ---------------------------------------------------------------------------

with localcontext(_ARITHMETIC):
    _LN2 = Decimal(2).ln()

_CENTRAL_BANK_TOKENS = (
    "fomc", "fed", "ecb", "boj", "boe", "rba", "snb", "central_bank", "central-bank",
    "rate_decision", "rate-decision", "rate_cut", "rate_hike", "policy_rate", "powell",
)
_MACRO_PRINT_TOKENS = (
    "cpi", "pce", "nfp", "payroll", "gdp", "inflation", "pmi", "unemployment", "jobs",
)
_REG_GEO_TOKENS = (
    "sec", "cftc", "etf", "regulat", "tariff", "sanction", "ban", "war", "geopolit",
    "election", "shutdown", "default", "debt_ceiling",
)


def _classify_event_category(event_group: str, outcome_label: str) -> str:
    hay = f"{event_group} {outcome_label}".lower()
    if any(tok in hay for tok in _CENTRAL_BANK_TOKENS):
        return "CENTRAL_BANK"
    if any(tok in hay for tok in _MACRO_PRINT_TOKENS):
        return "MACRO_PRINT"
    if any(tok in hay for tok in _REG_GEO_TOKENS):
        return "REGULATORY_GEOPOLITICAL"
    return "OTHER_EVENT"


def _binary_shannon_entropy(prob: Decimal) -> Decimal:
    """Exact normalized binary Shannon entropy H_2(p) in [0, 1] using Decimal.ln()."""
    if prob <= _ZERO or prob >= _ONE:
        return _ZERO
    h = -(prob * prob.ln() + (_ONE - prob) * (_ONE - prob).ln()) / _LN2
    if h < _ZERO:
        return _ZERO
    if h > _ONE:
        return _ONE
    return h


def compute_prediction_event_entropy(
    quotes: Iterable,
    event_hedges: Iterable = (),
    *,
    now_ms: int,
    cfg: PredictionArbConfig | Mapping | None = None,
    event_horizon_ms: int = 7 * _DAY_MS,
    central_bank_entropy_threshold: Decimal = Decimal("0.75"),
) -> dict:
    """Opt-in Wave 30-B mesh hook: extract causal binary event entropy and shock risk.

    Uses exact Decimal arithmetic and existing fail-closed quote validation (`_books` /
    `_hedges`). Never modifies live state or existing prediction arb snapshots.
    """
    cfg = _config(cfg)
    now_ms = _clock(now_ms, "now_ms")
    horizon_ms = _clock(event_horizon_ms, "event_horizon_ms")
    if horizon_ms <= 0:
        raise ValueError("invalid_event_horizon_ms")
    cb_thresh = _bounded(central_bank_entropy_threshold, "central_bank_entropy_threshold", _ZERO, _ONE)

    rejected = Counter()
    monitored: set[tuple[str, str]] = set()
    with localcontext(_ARITHMETIC):
        books = _books(quotes, now_ms, cfg, rejected)
        monitored.update(map(_quote_key, books))
        hedges = _hedges(event_hedges, now_ms, cfg, rejected, monitored)

        markets = []
        categories: set[str] = set()
        cb_entropies: list[Decimal] = []
        cb_shock_active = False

        for quote in books:
            p = (quote.yes_bid + quote.yes_ask) / Decimal(2)
            h2 = _binary_shannon_entropy(p)
            dt_ms = quote.resolution_ts_ms - now_ms
            is_imminent = dt_ms <= horizon_ms
            if is_imminent:
                w_prox = _ONE - (Decimal(dt_ms) / Decimal(horizon_ms)) * Decimal("0.5")
            else:
                w_prox = Decimal("0.25")
            weighted = min(_ONE, h2 * w_prox)
            category = _classify_event_category(quote.event_group, quote.outcome_label)
            categories.add(category)
            if category in ("CENTRAL_BANK", "MACRO_PRINT"):
                cb_entropies.append(weighted)
                if is_imminent and h2 >= cb_thresh:
                    cb_shock_active = True
            markets.append({
                "venue": quote.venue,
                "market_id": quote.market_id,
                "event_group": quote.event_group,
                "outcome_label": quote.outcome_label,
                "event_category": category,
                "implied_prob": p,
                "binary_entropy": h2,
                "imminence_weight": w_prox,
                "weighted_entropy": weighted,
                "hours_to_resolution": Decimal(dt_ms) / Decimal(3_600_000),
                "is_imminent": is_imminent,
            })

        if markets:
            max_h = max(m["binary_entropy"] for m in markets)
            mean_h = sum((m["binary_entropy"] for m in markets), _ZERO) / Decimal(len(markets))
            max_w = max(m["weighted_entropy"] for m in markets)
            mean_w = sum((m["weighted_entropy"] for m in markets), _ZERO) / Decimal(len(markets))
            # Conservative blend: a single imminent contested event is not diluted away.
            weighted_event_entropy = min(_ONE, max(max_w, Decimal("0.65") * max_w + Decimal("0.35") * mean_w))
        else:
            max_h = mean_h = weighted_event_entropy = _ZERO

        cb_entropy = max(cb_entropies, default=_ZERO)
        max_var = max((h["expected_event_variance_pct2"] for h in hedges), default=_ZERO)
        max_tail_usd = max((h["conditional_tail_shock_usd"] for h in hedges), default=_ZERO)
        rej_rows = [
            {"component": comp, "reason": reason, "count": count}
            for (comp, reason), count in sorted(rejected.items())
        ]
        rej_total = sum(rejected.values())

    return {
        "schema": SCHEMA,
        "paper_shadow_only": PAPER_SHADOW_ONLY,
        "live_order_capable": LIVE_ORDER_CAPABLE,
        "now_ms": now_ms,
        "usable_market_count": len(markets),
        "rejected_count": rej_total,
        "has_telemetry_errors": rej_total > 0,
        "max_binary_entropy": max_h,
        "mean_binary_entropy": mean_h,
        "weighted_event_entropy": weighted_event_entropy,
        "central_bank_entropy": cb_entropy,
        "central_bank_shock_active": cb_shock_active,
        "max_expected_event_variance_pct2": max_var,
        "max_conditional_tail_shock_usd": max_tail_usd,
        "active_categories": sorted(categories),
        "markets": markets,
        "rejections": rej_rows,
    }


def _offline_sample(now_ms: int) -> dict:
    end = now_ms + 7 * _DAY_MS
    poly = BinaryOutcomeQuote("sample-poly", "sample-policy", "policy change", "polymarket",
                              Decimal(".35"), Decimal(".40"), Decimal(".46"), Decimal(".50"),
                              Decimal(100), end, now_ms, "sample-oracle")
    kalshi = replace(poly, market_id="sample-kalshi", venue="kalshi", resolution_source="sample-release")
    hedge = EventPerpHedge(poly, "BTC", Decimal(8), Decimal(-5), Decimal(10_000))
    return build_prediction_arb_snapshot([poly, kalshi], [], [hedge], now_ms)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--offline-sample", required=True, action="store_true", help="Use a fixed synthetic event")
    parser.add_argument("--out", help="Atomically write JSON to this path. Defaults to stdout.")
    args = parser.parse_args()
    payload = _json(_offline_sample(now_ms=1_800_000_000_000))
    if args.out:
        from apex.fsutil import write_durable

        write_durable(args.out, payload + "\n", backup=False)
    else:
        print(payload)


if __name__ == "__main__":
    main()
